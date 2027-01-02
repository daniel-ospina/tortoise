"""#17644 (#16956): capstone — one daily observation window verified against an
independent roster of eligible graphs, coverage buckets, and the accountable
overdue action after one daily window.

Covers: restarts, concurrent + stale workers, coalesced missed windows,
per-tenant graph-identity change (default-graph promotion), partial roster
enumeration, unavailable/empty/capped/failed work, zero graph effects / model
spend / customer messages in observation mode, the independent roster
reconciliation, and the overdue action's owner + next retry.
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import UTC, datetime, timedelta

from tests.fake_control_plane import FakeControlPlane
from tortoise import consolidation_scheduler as cs
from tortoise import supabase_control as sc

T0 = datetime(2026, 12, 29, tzinfo=UTC)
WINDOW = 86400


def _seed_tenant(cp, org: str, graph: str, namespace: str, *,
                 kind: str = "default", extra_graphs: list[dict] | None = None):
    cp.seed("organizations", [{
        "id": org, "name": org, "graph_name": namespace, "deleted_at": None,
    }])
    graphs = [{
        "id": graph, "org_id": org, "name": "default", "kind": kind,
        "namespace": namespace, "status": "active", "deleted_at": None,
    }]
    graphs.extend(extra_graphs or [])
    cp.seed("graphs", graphs)
    return cs.EligibleGraph(org, graph, namespace)


def _row(cp, graph_id):
    return next(r for r in cp.tables["memory_consolidation_schedule"]
                if r["graph_id"] == graph_id)


def test_capstone_daily_window_coverage_and_accountable_overdue_action(caplog):
    caplog.set_level(logging.INFO, logger="tortoise.consolidation_scheduler")
    cp = FakeControlPlane()
    a = _seed_tenant(cp, "org-a", "g_a", "ns_a")
    b = _seed_tenant(cp, "org-b", "g_b", "ns_b")
    c = _seed_tenant(cp, "org-c", "g_c", "ns_c")
    _seed_tenant(cp, "org-d", "g_d", "ns_d")   # omitted by the sweep roster
    e = _seed_tenant(cp, "org-e", "g_e", "ns_e")
    # A tenant whose only graph is custom is NOT eligible.
    _seed_tenant(cp, "org-f", "g_f", "ns_f", kind="custom")

    def observe(graph, now, control):
        if graph.graph_id == "g_a":
            return cs.Observation("completed_empty")
        if graph.graph_id == "g_b":
            return cs.Observation("completed_observed")
        if graph.graph_id == "g_c":
            raise RuntimeError("probe failed")
        if graph.graph_id == "g_e":
            return cs.Observation("capped")
        return cs.Observation("completed_observed")

    # Partial sweep roster: the sweep enumerates a,b,c,e but misses d.
    summary = cs.run_due_sweep(
        cp=cp, roster=[a, b, c, e], observe=observe,         now=T0, window_seconds=WINDOW, worker_id="w1",
        mode=cs.OBSERVATION_MODE, env={})

    cov = summary["coverage"]
    assert cov["roster_size"] == 5
    assert cov["roster_complete"] is True
    assert cov["coverage_known"] is True
    assert cov["reconciled"] is True
    assert cov["counts"] == {
        "completed_empty": 1, "completed_observed": 1, "capped": 1,
        "failed": 1, "unknown": 1,
    }
    by_graph = {e["graph_id"]: e for e in cov["entries"]}
    assert by_graph["g_a"]["bucket"] == "completed_empty"
    assert by_graph["g_b"]["bucket"] == "completed_observed"
    assert by_graph["g_e"]["bucket"] == "capped"
    assert by_graph["g_c"]["bucket"] == "failed"
    assert by_graph["g_c"]["reason"] == "failed"
    assert by_graph["g_c"]["last_error_class"] == "RuntimeError"
    # d has no schedule row -> unknown coverage, eligibility anchored durably
    # from the independent roster at T0. NOT overdue at T0: one full window
    # past due is required (#17644).
    assert by_graph["g_d"]["bucket"] == "unknown"
    assert by_graph["g_d"]["scheduled"] is False
    assert by_graph["g_d"]["eligible_since"] == T0.isoformat()
    assert by_graph["g_d"]["overdue_after"] == (T0 + timedelta(seconds=WINDOW)).isoformat()
    assert by_graph["g_d"]["overdue"] is False
    assert by_graph["g_d"]["owner"] is None
    assert cov["overdue"] == []
    assert "g_d" in [u["graph_id"] for u in cov["unknown_coverage"]]
    assert cov["stale_schedule_rows"] == 0
    # Observation recorded scheduling outcomes without applied changes.
    assert summary["mode"] == cs.OBSERVATION_MODE
    assert summary["applied"] is False
    for gid in ("g_a", "g_b", "g_c", "g_e"):
        assert _row(cp, gid)["last_applied"] is False

    # No alert at T0 for the fresh graph deferred by budget.
    action = summary["overdue_action"]
    assert action["actioned"] is False
    assert action["overdue_total"] == 0
    assert [r for r in caplog.records if "OVERDUE" in r.getMessage()] == []
    # Eligibility anchor for every roster graph is durable.
    anchors = {r["graph_id"]: r for r in cp.tables["memory_consolidation_eligibility"]}
    assert set(anchors) == {"g_a", "g_b", "g_c", "g_d", "g_e"}
    for row in anchors.values():
        assert row["first_seen_at"] == T0.isoformat()

    # Repeat in the same window: still no alert, no log.
    again = cs.run_due_sweep(
        cp=cp, roster=[a, b, c, e], observe=observe,         now=T0, window_seconds=WINDOW, worker_id="w2",
        mode=cs.OBSERVATION_MODE, env={})
    assert again["overdue_action"]["actioned"] is False
    assert len([r for r in caplog.records if "OVERDUE" in r.getMessage()]) == 0

    # One full window later with NO worker running: every graph is unknown
    # coverage. a/b had successful observations at T0 -> next deadline T0+W,
    # overdue_after T0+2W. c failed and e capped at T0 without a successful
    # observation (#17957): their missed deadline stays T0, so they are overdue
    # at T0+W alongside d (never scheduled, eligible T0).
    caplog.clear()
    later = cs.run_due_sweep(
        cp=cp, roster=[], observe=observe,         now=T0 + timedelta(seconds=WINDOW + 1), window_seconds=WINDOW,
        worker_id="w3", mode=cs.OBSERVATION_MODE, env={})
    cov2 = later["coverage"]
    assert cov2["counts"] == {
        "completed_empty": 0, "completed_observed": 0, "capped": 0,
        "failed": 0, "unknown": 5,
    }
    assert [e["graph_id"] for e in cov2["overdue"]] == [
        "g_c", "g_d", "g_e"]
    assert all(e["owner"] == cs.DEFAULT_OWNER for e in cov2["overdue"])
    assert all(e["next_retry_at"] == (
        T0 + timedelta(seconds=WINDOW + 1)).isoformat()
        for e in cov2["overdue"])
    act2 = later["overdue_action"]
    assert act2["actioned"] is True
    assert act2["overdue_total"] == 3
    assert [e["graph_id"] for e in act2["entries"]] == [
        "g_c", "g_d", "g_e"]
    assert all(e["owner"] == cs.DEFAULT_OWNER for e in act2["entries"])
    assert all(e["next_retry_at"] == (
        T0 + timedelta(seconds=WINDOW + 1)).isoformat()
        for e in act2["entries"])
    durable2 = {r["graph_id"]: r for r in act2["durable"]}
    assert set(durable2) == {"g_c", "g_e"}  # d has no row to flag
    assert all(r["flagged"] is True for r in durable2.values())
    logs2 = [r for r in caplog.records if "OVERDUE" in r.getMessage()]
    assert len(logs2) == 1
    for gid in ("g_c", "g_d", "g_e"):
        assert gid in logs2[0].getMessage()
    assert cs.DEFAULT_OWNER in logs2[0].getMessage()

    # Two full windows later, still no worker: all five are now one full window
    # PAST DUE; scheduled rows get durable flags (owner + next retry). c/e were
    # flagged in the prior window so this new window increments their count.
    caplog.clear()
    later2 = cs.run_due_sweep(
        cp=cp, roster=[], observe=observe,         now=T0 + timedelta(seconds=2 * WINDOW + 2), window_seconds=WINDOW,
        worker_id="w4", mode=cs.OBSERVATION_MODE, env={})
    cov3 = later2["coverage"]
    assert cov3["counts"]["unknown"] == 5
    assert sorted(e["graph_id"] for e in cov3["overdue"]) == [
        "g_a", "g_b", "g_c", "g_d", "g_e"]
    act3 = later2["overdue_action"]
    assert act3["actioned"] is True
    assert act3["overdue_total"] == 5
    durable = {r["graph_id"]: r for r in act3["durable"]}
    for gid in ("g_a", "g_b", "g_c", "g_e"):
        assert durable[gid]["flagged"] is True
        assert durable[gid]["owner"] == cs.DEFAULT_OWNER
        assert durable[gid]["next_retry_at"]
        row = _row(cp, gid)
        assert row["overdue_owner"] == cs.DEFAULT_OWNER
        assert row["overdue_count"] == (2 if gid in ("g_c", "g_e") else 1)
        assert row["overdue_flagged_at"] is not None
    assert "g_d" not in durable
    logs3 = [r for r in caplog.records if "OVERDUE" in r.getMessage()]
    assert len(logs3) == 1
    for gid in ("g_a", "g_b", "g_c", "g_d", "g_e"):
        assert gid in logs3[0].getMessage()
    assert cs.DEFAULT_OWNER in logs3[0].getMessage()

    # Same-window repeat is throttled (durable already_flagged + operator
    # dedupe): no duplicate flag count, no new operator ERROR.
    caplog.clear()
    repeat = cs.run_due_sweep(
        cp=cp, roster=[], observe=observe,         now=T0 + timedelta(seconds=2 * WINDOW + 2 + 3600),
        window_seconds=WINDOW, worker_id="w5", mode=cs.OBSERVATION_MODE, env={})
    assert repeat["overdue_action"]["actioned"] is False
    assert [r for r in caplog.records if "OVERDUE" in r.getMessage()] == []
    for gid in ("g_a", "g_b", "g_c", "g_e"):
        assert _row(cp, gid)["overdue_count"] == (
            2 if gid in ("g_c", "g_e") else 1)


def test_capstone_restart_concurrent_stale_and_coalescing():
    cp = FakeControlPlane()
    a = _seed_tenant(cp, "org-a", "g_a", "ns_a")
    roster = [a]

    def observe(graph, now, control):
        return cs.Observation("completed_empty")

    # Restart reproduction: 20 lifetimes of 4320 s -> 1 observation (old loop: 0).
    observed_before = sum(
        1 for r in cp.tables.get("memory_consolidation_schedule", [])
        if r.get("last_outcome"))
    for lifetime in range(20):
        cs.run_due_sweep(
            cp=cp, roster=roster, observe=observe, now=T0 + timedelta(seconds=4320 * lifetime),
            window_seconds=WINDOW, worker_id=f"lifetime-{lifetime}",
            mode=cs.OBSERVATION_MODE, env={})
    row = _row(cp, "g_a")
    assert row["last_outcome"] == "completed_empty"
    assert observed_before == 0

    # Concurrent workers at the next due window: only one claims/observes.
    due_at = T0 + timedelta(seconds=WINDOW)
    barrier = threading.Barrier(2)
    observed = []
    lock = threading.Lock()

    def slow_observe(graph, now, control):
        with lock:
            observed.append(now)
        time.sleep(0.15)
        return cs.Observation("completed_observed")

    results = {}

    def worker(name):
        barrier.wait()
        results[name] = cs.run_due_sweep(
            cp=cp, roster=roster, observe=slow_observe, now=due_at,
            window_seconds=WINDOW, worker_id=name, mode=cs.OBSERVATION_MODE, env={})

    threads = [threading.Thread(target=worker, args=(f"w{i}",)) for i in (1, 2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(observed) == 1
    refused = [r["graphs"][0]["reason"] for r in results.values()
               if r["graphs"][0]["claimed"] is False]
    assert len(refused) == 1 and refused[0] in ("lease_held", "not_due")

    # Stale/replaced worker: claim with short ttl, let it expire, a live sweep
    # takes over and completes; the replaced worker's completion is refused.
    next_due = due_at + timedelta(seconds=WINDOW)
    claim = sc.memory_consolidation_window_claim(
        cp, org_id="org-a", graph_id="g_a", graph_namespace="ns_a",
        worker_id="replaced", claim_token="tok-old", ttl_seconds=60,
        window_seconds=WINDOW, now=next_due)
    assert claim["claimed"] is True
    takeover = cs.run_due_sweep(
        cp=cp, roster=roster, observe=observe, now=next_due + timedelta(seconds=61),
        window_seconds=WINDOW, worker_id="live", mode=cs.OBSERVATION_MODE, env={})
    assert takeover["graphs"][0]["claimed"] is True
    assert takeover["graphs"][0]["outcome"] == "completed_empty"
    stale = sc.memory_consolidation_window_complete(
        cp, org_id="org-a", graph_id="g_a", graph_namespace="ns_a",
        claim_token="tok-old", outcome="completed_observed",
        now=next_due + timedelta(seconds=62))
    assert stale["completed"] is False and stale["reason"] == "stale_claim"
    assert _row(cp, "g_a")["last_outcome"] == "completed_empty"

    # Coalescing: 4 days pass; one claim covers the 3 whole missed windows.
    late_at = next_due + timedelta(seconds=61) + timedelta(days=4)
    late = cs.run_due_sweep(
        cp=cp, roster=roster, observe=observe, now=late_at,
        window_seconds=WINDOW, worker_id="late", mode=cs.OBSERVATION_MODE, env={})
    assert late["graphs"][0]["claimed"] is True
    assert late["graphs"][0]["coalesced_windows"] == 3


def test_capstone_identity_change_on_graph_promotion_and_stale_rows(monkeypatch):
    cp = _seed_promo = FakeControlPlane()
    a_old = _seed_tenant(cp, "org-a", "g_a", "ns_a", extra_graphs=[{
        "id": "g_b", "org_id": "org-a", "name": "promoted", "kind": "custom",
        "namespace": "ns_b", "status": "active", "deleted_at": None,
    }])
    a_new = cs.EligibleGraph("org-a", "g_b", "ns_b")

    first = cs.run_due_sweep(
        cp=cp, roster=[a_old], observe=lambda g, n, c: cs.Observation("completed_empty"),
        now=T0, window_seconds=WINDOW, worker_id="w1",
        mode=cs.OBSERVATION_MODE, env={})
    assert first["coverage"]["roster_size"] == 1
    assert first["coverage"]["counts"]["completed_empty"] == 1

    # Promote g_b to default (what POST /v1/graphs/{id}/promote moves). The
    # real migration 20261229030000 trigger discards the old eligibility period
    # (schedule + anchor rows) inside the promotion transaction; emulate that
    # transactionally-bound reset here for the fake.
    for g in cp.tables["graphs"]:
        if g["id"] == "g_a":
            g["kind"] = "custom"
        elif g["id"] == "g_b":
            g["kind"] = "default"
    for o in cp.tables["organizations"]:
        if o["id"] == "org-a":
            o["graph_name"] = "ns_b"
    cp.tables["memory_consolidation_schedule"] = [
        r for r in cp.tables.get("memory_consolidation_schedule", [])
        if r["graph_id"] not in ("g_a", "g_b")]
    cp.tables["memory_consolidation_eligibility"] = [
        r for r in cp.tables.get("memory_consolidation_eligibility", [])
        if r["graph_id"] not in ("g_a", "g_b")]

    # The old identity's observation reports identity_changed (production
    # probe revalidates the default-graph row before opening).
    monkeypatch.setattr(cs, "_list_graph_names_write_free", lambda: {"ns_a"})
    monkeypatch.setattr(sc, "_default_graph_row_with_status",
                        lambda _cp, _org, **_kw: ({"id": "g_b", "namespace": "ns_b"}, False))
    assert cs.observe_graph_readonly(a_old, T0 + timedelta(seconds=10), cp) == (
        cs.Observation("identity_changed", "default_graph_changed"))

    # A sweep with the stale old roster entry is refused by current
    # eligibility (demoted graph is graph_unlisted; no schedule row created).
    changed = cs.run_due_sweep(
        cp=cp, roster=[a_old], observe=lambda g, n, c: cs.Observation(
            "completed_observed"),
        now=T0 + timedelta(seconds=WINDOW), window_seconds=WINDOW,
        worker_id="w2", mode=cs.OBSERVATION_MODE, env={})
    assert changed["graphs"][0]["claimed"] is False
    assert changed["graphs"][0]["reason"] == "graph_unlisted"
    assert "g_a" not in [r["graph_id"] for r in
                         cp.tables.get("memory_consolidation_schedule", [])]

    # The promoted default is now the eligible graph: fresh anchor + schedule
    # row in a new eligibility period; the old row no longer exists (trigger),
    # so there is no stale row counted.
    promoted = cs.run_due_sweep(
        cp=cp, roster=[a_new], observe=lambda g, n, c: cs.Observation("completed_observed"),
        now=T0 + timedelta(seconds=WINDOW + 5), window_seconds=WINDOW,
        worker_id="w3", mode=cs.OBSERVATION_MODE, env={})
    cov = promoted["coverage"]
    assert cov["roster_size"] == 1
    assert [e["graph_id"] for e in cov["entries"]] == ["g_b"]
    assert cov["counts"]["completed_observed"] == 1
    assert cov["counts"]["unknown"] == 0
    assert cov["overdue"] == []
    assert cov["stale_schedule_rows"] == 0
    assert _row(cp, "g_b")["last_outcome"] == "completed_observed"
    assert _row(cp, "g_b")["last_completed_at"] is not None


def test_capstone_partial_unavailable_empty_capped_and_no_spend(monkeypatch):
    cp = FakeControlPlane()
    a = _seed_tenant(cp, "org-a", "g_a", "ns_a")
    b = _seed_tenant(cp, "org-b", "g_b", "ns_b")

    # Independent roster is unavailable -> coverage unknown, never green.
    real_query_all = cp.query_all

    def broken_roster(table, **kw):
        if table == "organizations":
            raise RuntimeError("control plane down")
        return real_query_all(table, **kw)

    class _Rec:
        def __init__(self):
            self.records = []

        def error(self, msg, *args):
            self.records.append(msg % args if args else msg)

    monkeypatch.setattr(cp, "query_all", broken_roster)
    down = cs.observation_window_report(cp, now=T0, window_seconds=WINDOW)
    assert down["coverage_known"] is False
    assert down["reconciled"] is False
    assert down["roster_reason"] == "roster_unavailable:RuntimeError"
    assert down["overdue"] == []
    # Unknown coverage from an unreadable roster is NOT operationally silent:
    # the overdue action emits one operator alert naming the reason + owner.
    rec = _Rec()
    alert1 = cs.run_overdue_action(down, cp=cp, now=T0, log=rec)
    assert alert1["actioned"] is True and alert1["coverage_alert"] is True
    assert alert1["coverage_reason"] == "roster_unavailable:RuntimeError"
    assert any("coverage=unknown" in m and cs.DEFAULT_OWNER in m
               for m in rec.records)
    alert_again = cs.run_overdue_action(down, cp=cp, now=T0, log=rec)
    assert alert_again["actioned"] is False  # throttled once per window
    monkeypatch.setattr(cp, "query_all", real_query_all)

    # Partial roster enumeration (complete=False) is never reported reconciled.
    def partial_roster(table, **kw):
        rows, complete = real_query_all(table, **kw)
        if table == "organizations":
            return rows, False
        return rows, complete

    monkeypatch.setattr(cp, "query_all", partial_roster)
    partial = cs.observation_window_report(cp, now=T0, window_seconds=WINDOW)
    assert partial["roster_complete"] is False
    assert partial["roster_reason"] == "roster_incomplete"
    assert partial["coverage_known"] is False
    assert partial["reconciled"] is False
    rec_partial = _Rec()
    alert_partial = cs.run_overdue_action(partial, cp=cp, now=T0, log=rec_partial)
    assert alert_partial["actioned"] is True
    assert alert_partial["coverage_reason"] == "roster_incomplete"
    assert any("roster_incomplete" in m for m in rec_partial.records)
    monkeypatch.setattr(cp, "query_all", real_query_all)

    # A failed durable overdue flag still emits the operator alert (never a
    # silent no-op when the flag RPC is unavailable).
    class _FailCp:
        def rpc_value(self, fn, body):
            raise RuntimeError("flag rpc unavailable")

    rec_flag = _Rec()
    overdue_report = {
        "owner": cs.DEFAULT_OWNER,
        "window_seconds": WINDOW,
        "window_end": T0.isoformat(),
        "coverage_known": True,
        "overdue": [{
            "org_id": "org-flagfail", "graph_id": "g_flagfail",
            "graph_namespace": "ns_flagfail", "scheduled": True,
            "owner": cs.DEFAULT_OWNER, "next_retry_at": T0.isoformat(),
            "bucket": "unknown", "reason": "no_observation_in_window",
        }],
    }
    flag_action = cs.run_overdue_action(
        overdue_report, cp=_FailCp(), now=T0, log=rec_flag)
    assert flag_action["actioned"] is True
    assert flag_action["count"] == 1
    assert any("flag_error:RuntimeError" in m and "g_flagfail" in m
               for m in rec_flag.records)

    # Mixed outcomes in observation: unavailable + empty + capped; one graph's
    # failure/unavailability does not block the rest; zero spend/no writes.
    def observe(graph, now, control):
        if graph.org_id == "org-a":
            return cs.Observation("unavailable", "graph_unlisted")
        return cs.Observation("capped")

    summary = cs.run_due_sweep(
        cp=cp, roster=[a, b], observe=observe,         now=T0, window_seconds=WINDOW, worker_id="w1",
        mode=cs.OBSERVATION_MODE, env={})
    assert summary["outcomes"] == {"unavailable": 1, "capped": 1}
    cov = summary["coverage"]
    assert cov["counts"] == {
        "completed_empty": 0, "completed_observed": 0, "capped": 1,
        "failed": 1, "unknown": 0,
    }
    by_graph = {e["graph_id"]: e for e in cov["entries"]}
    assert by_graph["g_a"]["bucket"] == "failed"
    assert by_graph["g_a"]["reason"] == "unavailable"
    assert by_graph["g_a"]["last_completed_at"] is None
    assert by_graph["g_b"]["bucket"] == "capped"
    assert by_graph["g_b"]["last_applied"] is False
    assert summary["applied"] is False
    assert cov["overdue"] == []


def test_capstone_coverage_rejects_schedule_row_with_wrong_namespace():
    cp = FakeControlPlane()
    a = _seed_tenant(cp, "org-a", "g_a", "ns_a")
    cp.seed("memory_consolidation_schedule", [{
        "org_id": "org-a", "graph_id": "g_a", "graph_namespace": "ns_wrong",
        "due_at": T0.isoformat(), "window_seconds": WINDOW, "claim_token": None,
        "claimed_by": None, "lease_expires_at": None, "attempts": 0,
        "coalesced_windows": 0, "last_outcome": "completed_observed",
        "last_outcome_at": T0.isoformat(), "last_error_class": None,
        "last_attempt_at": None, "last_completed_at": T0.isoformat(),
        "last_applied": False, "overdue_flagged_at": None,
        "overdue_owner": None, "overdue_count": 0, "updated_at": T0.isoformat(),
    }])
    report = cs.observation_window_report(
        cp, now=T0, window_seconds=WINDOW, roster=([a], True, None))
    assert report["roster_size"] == 1
    assert report["counts"]["completed_observed"] == 0
    assert report["counts"]["unknown"] == 1
    entry = report["entries"][0]
    assert entry["bucket"] == "unknown"
    assert entry["reason"] == "identity_mismatch"
    # Anchored at first sighting T0 -> not overdue until one full window later.
    assert entry["eligible_since"] == T0.isoformat()
    assert entry["overdue_after"] == (T0 + timedelta(seconds=WINDOW)).isoformat()
    assert entry["overdue"] is False
    assert entry["scheduled"] is False
    assert report["stale_schedule_rows"] == 1
    assert report["reconciled"] is True
    # One full window later it IS overdue (already reported, not green).
    later = cs.observation_window_report(
        cp, now=T0 + timedelta(seconds=WINDOW + 1),
        window_seconds=WINDOW, roster=([a], True, None))
    assert later["entries"][0]["overdue"] is True
    assert later["entries"][0]["owner"] == cs.DEFAULT_OWNER
