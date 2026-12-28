"""#17642 (#16956): durable memory-consolidation schedule + fenced expiring claim.

Exercises the Python wrappers in ``tortoise.supabase_control`` against the
FakeControlPlane emulation of ``claim_memory_consolidation_window`` /
``complete_memory_consolidation_window`` (migration 20261229000000). The SQL
semantics themselves are asserted on the real migration in
``supabase/tests/20261229000000_memory_consolidation_schedule.sql``.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from tests.fake_control_plane import FakeControlPlane
from tortoise import supabase_control as sc

ORG = "org-17642"
T0 = datetime(2026, 12, 29, tzinfo=UTC)


def _cp() -> FakeControlPlane:
    cp = FakeControlPlane()
    cp.seed("organizations", [
        {"id": ORG, "name": ORG, "graph_name": "org_17642_a", "deleted_at": None},
    ])
    cp.seed("graphs", [
        {"id": "g_17642_a", "org_id": ORG, "name": "default", "kind": "default",
         "namespace": "org_17642_a", "status": "active", "deleted_at": None},
        {"id": "g_17642_b", "org_id": ORG, "name": "second", "kind": "default",
         "namespace": "org_17642_b", "status": "active", "deleted_at": None},
        {"id": "g_17642_deleted", "org_id": ORG, "name": "gone", "kind": "custom",
         "namespace": "org_17642_gone", "status": "deleted", "deleted_at": T0},
    ])
    return cp


def _claim(cp, *, graph="g_17642_a", ns="org_17642_a", worker="w1",
           token="tok-a", at=T0, ttl=300, window=86400):
    return sc.memory_consolidation_window_claim(
        cp, org_id=ORG, graph_id=graph, graph_namespace=ns, worker_id=worker,
        claim_token=token, ttl_seconds=ttl, window_seconds=window, now=at)


def _complete(cp, *, graph="g_17642_a", ns="org_17642_a", token="tok-a",
              outcome="completed_empty", at=T0, window=86400, retry=None,
              applied=False, error_class=None):
    return sc.memory_consolidation_window_complete(
        cp, org_id=ORG, graph_id=graph, graph_namespace=ns, claim_token=token,
        outcome=outcome, error_class=error_class, window_seconds=window,
        retry_seconds=retry, applied=applied, now=at)


def test_claim_lease_fence_and_outcome_lifecycle():
    cp = _cp()

    # First claim is due immediately.
    first = _claim(cp)
    assert first["claimed"] is True
    assert first["attempt"] == 1
    assert first["coalesced_windows"] == 0

    # Another worker is refused while the lease is live.
    held = _claim(cp, worker="w2", token="tok-b", at=T0 + timedelta(seconds=60))
    assert held == {**held, "claimed": False, "reason": "lease_held"}

    # After expiry the second worker takes over (interrupted work retried).
    takeover = _claim(cp, worker="w2", token="tok-b", at=T0 + timedelta(seconds=301))
    assert takeover["claimed"] is True
    assert takeover["attempt"] == 2

    # The replaced worker's completion is fenced: refused and no row change.
    stale = _complete(cp, token="tok-a", at=T0 + timedelta(seconds=302))
    assert stale["completed"] is False
    assert stale["reason"] == "stale_claim"
    row = cp.tables["memory_consolidation_schedule"][0]
    assert row["claim_token"] == "tok-b"
    assert row["last_outcome"] is None

    # The current claim completes and advances due by the window.
    done = _complete(cp, token="tok-b", outcome="completed_empty",
                     at=T0 + timedelta(seconds=302))
    assert done["completed"] is True
    assert done["next_due_at"] == (T0 + timedelta(seconds=302 + 86400)).isoformat()
    assert done["attempts"] == 0
    assert row["last_outcome"] == "completed_empty"
    assert row["last_applied"] is False
    assert row["last_completed_at"] == (T0 + timedelta(seconds=302)).isoformat()

    # Before the next window the graph is not due.
    early = _claim(cp, at=T0 + timedelta(seconds=3600))
    assert early["reason"] == "not_due"

    # A graph due 3 whole windows late is claimed once and coalesced.
    late_at = T0 + timedelta(seconds=302 + 4 * 86400)
    late = _claim(cp, token="tok-d", at=late_at)
    assert late["claimed"] is True
    assert late["coalesced_windows"] == 3

    # Failed outcome keeps attempts, uses retry delay, leaves last_completed_at.
    failed = _complete(cp, token="tok-d", outcome="failed", error_class="graph_timeout",
                       retry=900, at=late_at + timedelta(seconds=10))
    assert failed["completed"] is True
    assert failed["attempts"] == 1
    assert row["last_outcome"] == "failed"
    assert row["last_error_class"] == "graph_timeout"
    assert row["due_at"] == (late_at + timedelta(seconds=10 + 900)).isoformat()
    assert row["last_completed_at"] == (T0 + timedelta(seconds=302)).isoformat()

    # Retry claim increments attempts; a capped pass resets attempts but is not
    # a completed pass.
    retry_claim = _claim(cp, token="tok-e", at=late_at + timedelta(seconds=910))
    assert retry_claim["attempt"] == 2
    capped = _complete(cp, token="tok-e", outcome="capped",
                       at=late_at + timedelta(seconds=920))
    assert capped["completed"] is True
    assert row["last_outcome"] == "capped"
    assert row["attempts"] == 0
    assert row["last_completed_at"] == (T0 + timedelta(seconds=302)).isoformat()


def test_claim_revalidates_graph_identity_and_applied_flag_is_separate():
    cp = _cp()

    # Unknown or deleted graph is not claimed; no schedule row is seeded.
    assert _claim(cp, graph="g_missing", ns="org_missing")["reason"] == "graph_unlisted"
    assert _claim(cp, graph="g_17642_deleted", ns="org_17642_gone")["reason"] == "graph_unlisted"
    assert cp.tables.get("memory_consolidation_schedule", []) == []

    # Wrong namespace for a listed graph is an identity mismatch and seeds no row.
    wrong = _claim(cp, ns="org_WRONG")
    assert wrong["reason"] == "identity_mismatch"
    assert cp.tables.get("memory_consolidation_schedule", []) == []

    # Claim graph B, then refuse a completion whose namespace no longer matches
    # (default-graph promotion): claim cleared, no outcome recorded.
    assert _claim(cp, graph="g_17642_b", ns="org_17642_b", token="tok-b1")["claimed"] is True
    mismatch = _complete(cp, graph="g_17642_b", ns="org_other", token="tok-b1")
    assert mismatch == {**mismatch, "completed": False, "reason": "identity_mismatch"}
    row = next(r for r in cp.tables["memory_consolidation_schedule"]
               if r["graph_id"] == "g_17642_b")
    assert row["claim_token"] is None
    assert row["last_outcome"] is None

    # Applied changes are recorded separately from the scheduling outcome.
    assert _claim(cp, graph="g_17642_b", ns="org_17642_b",
                  token="tok-b2", at=T0 + timedelta(minutes=2))["claimed"] is True
    observed = _complete(cp, graph="g_17642_b", ns="org_17642_b", token="tok-b2",
                         outcome="completed_observed", applied=True,
                         at=T0 + timedelta(minutes=3))
    assert observed["applied"] is True
    assert observed["outcome"] == "completed_observed"


def test_wrapper_validates_inputs_before_rpc():
    cp = _cp()
    with pytest.raises(ValueError, match="claim_token"):
        sc.memory_consolidation_window_claim(
            cp, org_id=ORG, graph_id="g_17642_a", graph_namespace="org_17642_a",
            worker_id="w1", claim_token="", now=T0)
    with pytest.raises(ValueError, match="ttl_seconds"):
        sc.memory_consolidation_window_claim(
            cp, org_id=ORG, graph_id="g_17642_a", graph_namespace="org_17642_a",
            worker_id="w1", claim_token="tok", ttl_seconds=0, now=T0)
    with pytest.raises(ValueError, match="window_seconds"):
        sc.memory_consolidation_window_complete(
            cp, org_id=ORG, graph_id="g_17642_a", graph_namespace="org_17642_a",
            claim_token="tok", outcome="completed_empty", window_seconds=10, now=T0)
    with pytest.raises(ValueError, match="outcome"):
        sc.memory_consolidation_window_complete(
            cp, org_id=ORG, graph_id="g_17642_a", graph_namespace="org_17642_a",
            claim_token="tok", outcome="bogus", now=T0)
    with pytest.raises(ValueError, match="retry_seconds"):
        sc.memory_consolidation_window_complete(
            cp, org_id=ORG, graph_id="g_17642_a", graph_namespace="org_17642_a",
            claim_token="tok", outcome="failed", retry_seconds=0, now=T0)
    assert cp.rpc_calls == []
