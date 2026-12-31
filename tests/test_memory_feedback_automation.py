"""Tests for #17224 Phase 2: automated memory-feedback sweep, idempotent Tier-2, and internal API."""
from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from tortoise import ep_visibility
from tortoise import memory_feedback as mf


class _FakeFeedbackCursor:
    def __init__(self, *, events_by_sid=None, pending_sids=None, existing_tier2=None,
                 has_parent_rpc=True):
        self.events_by_sid = dict(events_by_sid or {})
        self.pending_sids = list(pending_sids or [])
        self.existing_tier2 = set(existing_tier2 or ())
        self.has_parent_rpc = has_parent_rpc
        self.executed: list[tuple[str, tuple]] = []
        self._last_rows: list[tuple] = []

    def execute(self, sql: str, params=()):
        self.executed.append((sql, tuple(params) if params is not None else ()))
        s = sql.upper()
        if "TO_REGPROCEDURE" in s:
            self._last_rows = [(12345 if self.has_parent_rpc else None,)]
        elif "FROM PUBLIC.MEMORY_INJECTION_EVENTS AS E" in s and "NOT EXISTS" in s:
            self._last_rows = [(sid, datetime.now(UTC)) for sid in self.pending_sids]
        elif "SELECT DISTINCT EVENT_ID FROM PUBLIC.MEMORY_FEEDBACK_JUDGEMENTS" in s:
            wanted = set(params[2] or ()) if len(params) >= 3 else set()
            self._last_rows = [(eid,) for eid in sorted(self.existing_tier2 & wanted)]
        elif "FROM PUBLIC.MEMORY_INJECTION_EVENTS" in s and "SESSION_ID = %S" in s:
            sid = params[2]
            self._last_rows = list(self.events_by_sid.get(sid, ()))
        elif "GROUP BY SESSION_ID" in s:
            self._last_rows = [(sid, datetime.now(UTC)) for sid in self.events_by_sid]
        else:
            self._last_rows = []

    def fetchall(self):
        return list(self._last_rows)

    def fetchone(self):
        return self._last_rows[0] if self._last_rows else None


class _FakeConn:
    def __init__(self, cur: _FakeFeedbackCursor):
        self._cur = cur
        self.committed = 0
        self.rolled_back = 0
        self.closed = False

    def cursor(self):
        return self._cur

    def commit(self):
        self.committed += 1

    def rollback(self):
        self.rolled_back += 1

    def close(self):
        self.closed = True


def _sample_event_row(event_id: int, sid: str, surfaced: list[str]):
    return (
        event_id,
        sid,
        1,
        "turn_recall",
        surfaced,
        "balanced",
        180,
        None,
        datetime.now(UTC),
    )


def test_correlate_session_marks_no_signal_events_skipped_clear(monkeypatch):
    """A quiet event with no deterministic signal records a tier1_implicit row
    once captured turns exist; without captured evidence it writes nothing."""
    cur = _FakeFeedbackCursor(
        events_by_sid={"sess_q": [_sample_event_row(201, "sess_q", ["point/pt_q"])]},
    )
    conn = _FakeConn(cur)
    monkeypatch.setattr("tortoise.record_projection.scope_connection", lambda c, org: cur)
    monkeypatch.setattr(mf, "_fetch_entity_labels", lambda *a, **kw: {})
    written: list[dict] = []
    monkeypatch.setattr(mf, "write_judgement", lambda *a, **kw: (written.append(kw) or 1))

    # Capture has not landed yet: no evidence, no verdict.
    monkeypatch.setattr(mf, "_session_turn_texts", lambda *a, **kw: [])
    deferred = mf.correlate_session(
        conn, org_id="org_test_1234", graph_id="g_test_1234", session_id="sess_q",
    )
    assert deferred == {"events": 0, "signals": 0, "written": 0} and written == []

    # Captured turns exist: no-signal event drains as skipped_clear.
    monkeypatch.setattr(
        mf, "_session_turn_texts", lambda *a, **kw: [(1, "[assistant] hello", None)])
    out = mf.correlate_session(
        conn, org_id="org_test_1234", graph_id="g_test_1234", session_id="sess_q",
    )

    assert out["signals"] == 0 and out["written"] == 1
    assert written == [{
        "org_id": "org_test_1234", "graph_id": "g_test_1234",
        "event_id": 201, "tier": "tier1_implicit", "verdict": "skipped_clear",
        "confidence": 1.0,
    }]


def test_sweep_leaves_events_without_captured_followup_turn_pending(monkeypatch):
    """An event whose captured transcript has no later turn yet gets no verdict
    (Tier-1 write nor Tier-2 judge) so capture that lands later is still seen."""
    cur = _FakeFeedbackCursor(
        events_by_sid={
            "sess_late": [
                _sample_event_row(301, "sess_late", ["point/pt_late"]),
            ]
        },
    )
    conn = _FakeConn(cur)
    monkeypatch.setattr("tortoise.record_projection.scope_connection", lambda c, org: cur)
    monkeypatch.setattr(mf, "tier2_opt_in_allowed", lambda *a, **kw: True)
    monkeypatch.setattr(mf, "_fetch_entity_labels", lambda *a, **kw: {})
    written: list[dict] = []
    monkeypatch.setattr(mf, "write_judgement", lambda *a, **kw: (written.append(kw) or 1))
    # Only the user prompt of turn 1 is captured; the turn's assistant reply is not.
    monkeypatch.setattr(
        mf, "_session_turn_texts", lambda *a, **kw: [(1, "[user] hi", None)])

    out = mf.correlate_session(
        conn, org_id="org_test_1234", graph_id="g_test_1234", session_id="sess_late",
    )
    assert out["signals"] == 0 and out["written"] == 0 and written == []

    prev_resolver = ep_visibility.get_ep_visibility_resolver()
    ep_visibility.set_ep_visibility_resolver(lambda ctx: None)
    try:
        calls: list[str] = []
        report = mf.run_tier2_judge(
            conn, org_id="org_test_1234", graph_id="g_test_1234",
            session_ids=["sess_late"],
            judge_callable=lambda *, system, user: (calls.append(user) or "{}"),
        )
    finally:
        ep_visibility.set_ep_visibility_resolver(prev_resolver)

    assert calls == [] and written == []
    assert report["judged"] == 0 and report["judge_calls"] == 0


def test_run_tier2_judge_skip_existing_tier2_avoids_rejudging_and_respects_budget(monkeypatch):
    """Scheduled sweeps (`skip_existing_tier2=True`) must:
    - select sessions via `_pending_tier2_session_ids` (ignoring already-judged `sess_done`),
    - skip uncaptured sessions (`sess_uncaptured` with no turn_texts) without writing rows,
    - skip events that already have a `tier2_judge` row before calling the LLM,
    - leave visibility-suppressed events pending (incrementing `visibility_suppressed`,
      writing no `skipped_clear` row),
    - honor `max_judge_calls`.
    """
    cur = _FakeFeedbackCursor(
        events_by_sid={
            "sess_done": [
                _sample_event_row(100, "sess_done", ["point/pt_done"]),
            ],
            "sess_uncaptured": [
                _sample_event_row(104, "sess_uncaptured", ["point/pt_uncap"]),
            ],
            "sess_1": [
                _sample_event_row(101, "sess_1", ["point/pt_a"]),
                _sample_event_row(102, "sess_1", ["point/pt_b"]),
                _sample_event_row(103, "sess_1", ["point/pt_c"]),
            ],
        },
        pending_sids=["sess_uncaptured", "sess_1"],
        existing_tier2={101},
    )
    conn = _FakeConn(cur)
    monkeypatch.setattr("tortoise.record_projection.scope_connection", lambda c, org: cur)
    monkeypatch.setattr(mf, "tier2_opt_in_allowed", lambda *a, **kw: True)
    visited_sids: list[str] = []

    def _turn_texts(_conn, *, session_id: str, **kw):
        visited_sids.append(session_id)
        if session_id == "sess_uncaptured":
            return []
        return [(1, "[assistant] hello", None)]

    monkeypatch.setattr(mf, "_session_turn_texts", _turn_texts)
    monkeypatch.setattr(mf, "_fetch_entity_labels", lambda *a, **kw: {"point/pt_a": ["A"], "point/pt_b": ["B"], "point/pt_c": ["C"]})

    written: list[dict] = []
    monkeypatch.setattr(mf, "write_judgement", lambda *a, **kw: (written.append(kw) or 1))

    prev_resolver = ep_visibility.get_ep_visibility_resolver()
    ep_visibility.set_ep_visibility_resolver(lambda ctx: None)
    try:
        calls: list[str] = []

        def _fake_judge(*, system: str, user: str) -> str:
            calls.append(user)
            return '{"verdict": "silently_useful", "miss_cause": null, "entity_id": null, "confidence": 0.9}'

        report = mf.run_tier2_judge(
            conn,
            org_id="org_test_1234",
            graph_id="g_test_1234",
            judge_callable=_fake_judge,
            skip_existing_tier2=True,
            max_judge_calls=1,
        )
    finally:
        ep_visibility.set_ep_visibility_resolver(prev_resolver)

    assert report["gated"] is False
    # `sess_done` was excluded by `_pending_tier2_session_ids`; `sess_uncaptured`
    # had no turn evidence and was skipped without sealing any row.
    assert "sess_done" not in visited_sids
    assert not any(w["event_id"] == 104 for w in written)
    # Event 101 skipped before LLM; event 102 judged; event 103 stopped by max_judge_calls=1
    assert report["skipped_existing"] == 1
    assert report["judged"] == 1
    assert report["judge_calls"] == 1
    assert report["budget_exhausted"] is True
    assert len(calls) == 1
    assert any(w["event_id"] == 102 and w["tier"] == "tier2_judge" for w in written)
    assert not any(w["event_id"] == 101 for w in written)

    # Visibility-suppressed events must increment `visibility_suppressed` and stay
    # pending (NEVER sealed with a `skipped_clear` row).
    vis_cur = _FakeFeedbackCursor(
        events_by_sid={"sess_vis": [_sample_event_row(201, "sess_vis", ["point/pt_hidden"])]},
        pending_sids=["sess_vis"],
    )
    vis_conn = _FakeConn(vis_cur)
    monkeypatch.setattr("tortoise.record_projection.scope_connection", lambda c, org: vis_cur)
    vis_written: list[dict] = []
    monkeypatch.setattr(mf, "write_judgement", lambda *a, **kw: (vis_written.append(kw) or 1))
    prev_resolver = ep_visibility.get_ep_visibility_resolver()
    ep_visibility.set_ep_visibility_resolver(lambda ctx: frozenset())
    try:
        vis_report = mf.run_tier2_judge(
            vis_conn,
            org_id="org_test_1234",
            graph_id="g_test_1234",
            judge_callable=lambda **kw: (_ for _ in ()).throw(AssertionError("must not call LLM")),
            skip_existing_tier2=True,
        )
    finally:
        ep_visibility.set_ep_visibility_resolver(prev_resolver)
    assert vis_report["visibility_suppressed"] == 1
    assert vis_report["judged"] == 0
    assert vis_report["skipped_clear"] == 0
    assert vis_written == []


def test_correlate_pending_sessions_runs_only_unjudged_sessions(monkeypatch):
    cur = _FakeFeedbackCursor(pending_sids=["sess_a", "sess_b"])
    conn = _FakeConn(cur)
    scoped_orgs: list[str] = []
    monkeypatch.setattr(
        "tortoise.record_projection.scope_connection",
        lambda c, org: (scoped_orgs.append(org) or cur),
    )

    correlated: list[str] = []

    def _fake_corr(_conn, *, org_id, graph_id, session_id, lookahead_turns=3):
        correlated.append(session_id)
        return {"events": 2, "signals": 1, "written": 1}

    monkeypatch.setattr(mf, "correlate_session", _fake_corr)

    out = mf.correlate_pending_sessions(
        conn, org_id="org_test_1234", graph_id="g_test_1234", since_days=7, max_sessions=10,
    )
    assert scoped_orgs == ["org_test_1234"]
    assert correlated == ["sess_a", "sess_b"]
    assert out == {"sessions_scanned": 2, "events": 4, "signals": 2, "written": 2}


def test_run_feedback_sweep_surfaces_visibility_unavailable_loudly(monkeypatch):
    """When EP visibility resolver is unregistered, run_feedback_sweep still runs
    Tier-1 deterministic correlation and reports Tier-2 gated=True reason=visibility_unavailable,
    unless the deployment explicitly opts into unfiltered visibility.
    """
    cur = _FakeFeedbackCursor(pending_sids=[])
    conn = _FakeConn(cur)
    monkeypatch.setattr("tortoise.record_projection.scope_connection", lambda c, org: cur)
    monkeypatch.setattr(mf, "tier2_opt_in_allowed", lambda *a, **kw: True)
    monkeypatch.setattr(mf, "compute_metrics", lambda *a, **kw: {"events_total": 5})

    prev_resolver = ep_visibility.get_ep_visibility_resolver()
    ep_visibility.set_ep_visibility_resolver(None)
    try:
        res = mf.run_feedback_sweep(
            conn, org_id="org_test_1234", graph_id="g_test_1234", run_tier2=True,
        )
        optin = mf.run_feedback_sweep(
            conn, org_id="org_test_1234", graph_id="g_test_1234", run_tier2=True,
            allow_unfiltered_visibility=True,
        )
    finally:
        ep_visibility.set_ep_visibility_resolver(prev_resolver)

    assert res["gated"] is False
    assert res["tier1"]["sessions_scanned"] == 0
    assert res["tier2"] == {"gated": True, "reason": "visibility_unavailable"}
    assert res["metrics"] == {"events_total": 5}
    assert optin["tier2"]["gated"] is False


def test_hosted_fleet_feedback_sweep_tracks_budget_and_isolates_graph_failures(monkeypatch):
    from tortoise import hosted_api

    class _FakeCP:
        def __init__(self, complete: bool = True):
            self.complete = complete

        def query_all(self, table, *, select=None, filters=None, cursor="id", **kw):
            assert table == "graphs"
            assert select is not None and cursor in select, (
                f"SupabaseControlPlane.query_all requires cursor {cursor!r} in select={select!r}"
            )
            rows = [
                {"id": "g_1", "org_id": "org_1", "recording": True},
                {"id": "g_2", "org_id": "org_2", "recording": True},
                {"id": "g_3", "org_id": "org_3", "recording": True},
            ]
            after = next(
                (val for col, op, val in (filters or [])
                 if col == "id" and op == "gt"),
                None,
            )
            if after:
                rows = [r for r in rows if r["id"] > after]
            return rows, self.complete

    opened: list[_FakeConn] = []

    def _fake_open(**kw):
        c = _FakeConn(_FakeFeedbackCursor())
        opened.append(c)
        return c

    monkeypatch.setattr("tortoise.supabase_control.is_supabase_enabled", lambda: True)
    monkeypatch.setattr("tortoise.supabase_control.get_control_plane", lambda: _FakeCP())
    monkeypatch.setattr("tortoise.record_serve.open_record", _fake_open)

    calls: list[tuple[str, str, bool, int]] = []

    def _fake_sweep(
        conn, *, org_id, graph_id, run_tier2=True, max_judge_calls=40,
        judge_callable=None, **kw,
    ):
        calls.append((org_id, graph_id, run_tier2, max_judge_calls))
        if org_id == "org_1":
            if judge_callable is not None:
                judge_callable(system="s", user="u")
                judge_callable(system="s", user="u")
            return {
                "tier1": {"sessions_scanned": 2, "written": 3},
                "tier2": {
                    "gated": False, "judged": 2, "skipped_clear": 1,
                    "skipped_existing": 4, "visibility_suppressed": 2,
                    "failed": 0, "judge_calls": 2,
                    "budget_exhausted": False,
                    "verdict_counts": {"silently_useful": 2},
                },
            }
        if org_id == "org_2":
            if judge_callable is not None:
                judge_callable(system="s", user="u")
            raise RuntimeError("transient db error")
        return {
            "tier1": {"sessions_scanned": 1, "written": 1},
            "tier2": {"gated": True, "reason": "visibility_unavailable"},
        }

    monkeypatch.setattr(mf, "run_feedback_sweep", _fake_sweep)
    monkeypatch.setattr(
        mf, "_default_judge_callable",
        lambda model_id=None: (lambda *, system, user: "{}"),
    )

    summary = hosted_api._run_fleet_memory_feedback_sweep(
        since_days=7, max_graphs=10, max_judge_calls=3, run_tier2=True,
    )

    assert summary["graphs_scanned"] == 3
    assert summary["graphs_complete"] is True
    assert summary["graphs_truncated"] is False
    assert summary["tier1_sessions_scanned"] == 3
    assert summary["tier1_signals_written"] == 4
    assert summary["tier2_judged"] == 2
    assert summary["tier2_skipped_existing"] == 4
    assert summary["tier2_visibility_suppressed"] == 2
    assert summary["tier2_judge_calls"] == 3
    assert summary["verdict_counts"] == {"silently_useful": 2}
    assert len(summary["failed"]) == 1
    assert summary["failed"][0]["org_id"] == "org_2"
    assert summary["budget_exhausted"] is True
    # org_1 used 2 calls, org_2 used 1 then failed (still charged), so org_3 gets none
    assert calls == [
        ("org_1", "g_1", True, 3),
        ("org_2", "g_2", True, 1),
        ("org_3", "g_3", False, 0),
    ]
    assert all(c.closed for c in opened)
    assert opened[0].committed == 1 and opened[1].rolled_back == 1 and opened[2].committed == 1

    # A bounded walk that stops at max_graphs must not claim the fleet was complete,
    # and yields the cursor for the next page so the tail is still reachable.
    truncated = hosted_api._run_fleet_memory_feedback_sweep(
        since_days=7, max_graphs=2, max_judge_calls=0, run_tier2=False,
    )
    assert truncated["graphs_scanned"] == 2
    assert truncated["graphs_truncated"] is True
    assert truncated["graphs_complete"] is False
    assert truncated["next_after_graph_id"] == "g_2"
    tail = hosted_api._run_fleet_memory_feedback_sweep(
        since_days=7, max_graphs=2, max_judge_calls=0, run_tier2=False,
        after_graph_id=truncated["next_after_graph_id"],
    )
    assert tail["graphs_scanned"] == 1 and tail["graphs_truncated"] is False
    assert tail["next_after_graph_id"] is None

    # Fail closed when the walk cannot be certified or the control plane is off.
    monkeypatch.setattr(
        "tortoise.supabase_control.get_control_plane", lambda: _FakeCP(complete=False))
    with pytest.raises(hosted_api.FeedbackEnumerationError):
        hosted_api._run_fleet_memory_feedback_sweep(since_days=7, max_graphs=10)
    monkeypatch.setattr("tortoise.supabase_control.is_supabase_enabled", lambda: False)
    with pytest.raises(hosted_api.FeedbackEnumerationError):
        hosted_api._run_fleet_memory_feedback_sweep(since_days=7, max_graphs=10)

@pytest.mark.asyncio
async def test_internal_memory_feedback_endpoints_enforce_auth_and_single_flight(monkeypatch):
    from fastapi import HTTPException
    from starlette.requests import Request

    from tortoise import hosted_api

    def _req(path: str = "/v1/internal/memory-feedback/sweep") -> Request:
        return Request({"type": "http", "headers": [], "method": "POST", "path": path})

    # 1. Missing internal key must fail closed (401/403/503)
    with pytest.raises(HTTPException):
        await hosted_api.internal_memory_feedback_sweep(_req())
    with pytest.raises(HTTPException):
        await hosted_api.internal_memory_feedback_metrics(
            _req("/v1/internal/memory-feedback/metrics"), org_id="o", graph_id="g",
        )

    # 2. Single-flight lock returns 202 already_running while held & fresh
    import time

    monkeypatch.setattr(hosted_api, "_check_internal", lambda req: None)
    await hosted_api._FEEDBACK_SWEEP_INFLIGHT.acquire()
    hosted_api._FEEDBACK_SWEEP_STARTED_AT = time.monotonic()  # recent
    try:
        resp = await hosted_api.internal_memory_feedback_sweep(_req())
        assert resp.status_code == 202
        # 3. Stale single-flight lock past _FEEDBACK_SWEEP_STALE_S returns 503 sweep_stuck
        #    (relative to time.monotonic() so fresh Linux CI VMs with uptime < 1800s pass)
        hosted_api._FEEDBACK_SWEEP_STARTED_AT = (
            time.monotonic() - (hosted_api._FEEDBACK_SWEEP_STALE_S + 1.0)
        )
        resp_stuck = await hosted_api.internal_memory_feedback_sweep(_req())
        assert resp_stuck.status_code == 503
    finally:
        hosted_api._FEEDBACK_SWEEP_STARTED_AT = None
        hosted_api._FEEDBACK_SWEEP_INFLIGHT.release()

    # 3b. FeedbackEnumerationError returns 503 enumeration_incomplete (static reason,
    #     never leaking raw exception text) and releases lock
    def _raise_enum(**kw):
        raise hosted_api.FeedbackEnumerationError(
            "internal_secret_trace_marker",
            code="control_plane_unavailable",
        )

    monkeypatch.setattr(hosted_api, "_run_fleet_memory_feedback_sweep", _raise_enum)
    resp_enum = await hosted_api.internal_memory_feedback_sweep(_req())
    assert resp_enum.status_code == 503
    enum_body = json.loads(resp_enum.body)
    assert enum_body["status"] == "enumeration_incomplete"
    assert enum_body["reason"] == hosted_api._FEEDBACK_ENUM_REASONS["control_plane_unavailable"]
    assert "internal_secret_trace_marker" not in resp_enum.body.decode("utf-8")
    assert not hosted_api._FEEDBACK_SWEEP_INFLIGHT.locked()
    assert hosted_api._FEEDBACK_SWEEP_STARTED_AT is None

    # 4. Happy-path 200 sweep forwards cursor/visibility flags via to_thread and releases lock
    forwarded: dict = {}

    def _capture_sweep(**kw):
        forwarded.update(kw)
        return {"graphs_scanned": 1, "failed": []}

    monkeypatch.setattr(hosted_api, "_run_fleet_memory_feedback_sweep", _capture_sweep)
    ok_resp = await hosted_api.internal_memory_feedback_sweep(
        _req(),
        since_days=3,
        after_graph_id="g_prev",
        allow_unfiltered_visibility=True,
    )
    assert ok_resp == {"graphs_scanned": 1, "failed": []}
    assert forwarded["since_days"] == 3
    assert forwarded["after_graph_id"] == "g_prev"
    assert forwarded["allow_unfiltered_visibility"] is True
    assert not hosted_api._FEEDBACK_SWEEP_INFLIGHT.locked()
    assert hosted_api._FEEDBACK_SWEEP_STARTED_AT is None

    # 5. Internal metrics happy paths (raw + anonymized) close DB connections
    opened: list[_FakeConn] = []

    def _fake_open(**kw):
        c = _FakeConn(_FakeFeedbackCursor())
        opened.append(c)
        return c

    monkeypatch.setattr("tortoise.record_serve.open_record", _fake_open)
    monkeypatch.setattr(mf, "compute_metrics", lambda conn, **kw: {"mode": "raw", "events_total": 7})
    monkeypatch.setattr(
        mf, "export_anonymized_summary", lambda conn, **kw: {"mode": "anon", "events_total": 7},
    )
    raw_m = await hosted_api.internal_memory_feedback_metrics(
        _req("/v1/internal/memory-feedback/metrics"), org_id="org_1", graph_id="g_1", anonymized=False,
    )
    anon_m = await hosted_api.internal_memory_feedback_metrics(
        _req("/v1/internal/memory-feedback/metrics"), org_id="org_1", graph_id="g_1", anonymized=True,
    )
    assert raw_m == {"mode": "raw", "events_total": 7}
    assert anon_m == {"mode": "anon", "events_total": 7}
    assert len(opened) == 2 and all(c.closed for c in opened)


def test_cli_sweep_subcommand_invokes_run_feedback_sweep_and_commits(monkeypatch, capsys):
    import json

    from tools import memory_feedback as cli_mf

    conn = _FakeConn(_FakeFeedbackCursor())
    captured: dict = {}

    def _fake_sweep(c, **kw):
        captured.update(kw)
        return {"gated": False, "tier1": {"written": 1}, "tier2": {"judged": 1}}

    monkeypatch.setattr(cli_mf, "_open_record", lambda: conn)
    monkeypatch.setattr(mf, "run_feedback_sweep", _fake_sweep)

    rc = cli_mf.main([
        "sweep", "--org", "org_cli_1", "--graph", "g_cli_1",
        "--since-days", "5", "--max-sessions", "10", "--max-judge-calls", "7",
    ])
    assert rc == 0
    assert conn.committed == 1 and conn.closed is True
    assert captured["org_id"] == "org_cli_1"
    assert captured["graph_id"] == "g_cli_1"
    assert captured["since_days"] == 5
    assert captured["max_sessions"] == 10
    assert captured["max_judge_calls"] == 7
    out = json.loads(capsys.readouterr().out)
    assert out["gated"] is False


def test_pending_selectors_return_pending_ids_and_scope_tenant():
    """Both pending selectors return the cursor's pending session ids and pass
    tenant/graph/window/limit parameters (the captured-evidence predicate itself
    is pinned behaviorally by the live Postgres test in
    tests/test_memory_injection_feedback_17224.py)."""
    cur = _FakeFeedbackCursor(pending_sids=["sess_captured"])
    conn = _FakeConn(cur)

    for selector in (mf._pending_tier1_session_ids, mf._pending_tier2_session_ids):
        out = selector(
            conn, org_id="org_1", graph_id="g_1", since_days=7, limit=25,
        )
        assert out == ["sess_captured"]
        _sql, params = cur.executed[-1]
        assert params == ("org_1", "g_1", 7, 25)


def test_pending_selectors_degrade_without_parent_rpc_migration():
    """Migration skew (record_child_sessions_by_parent absent) falls back to
    direct evidence instead of failing every sweep with 42883."""
    for has_rpc in (True, False):
        cur = _FakeFeedbackCursor(
            pending_sids=["sess_captured"], has_parent_rpc=has_rpc)
        conn = _FakeConn(cur)
        for selector in (mf._pending_tier1_session_ids, mf._pending_tier2_session_ids):
            out = selector(
                conn, org_id="org_1", graph_id="g_1", since_days=7, limit=25,
            )
            assert out == ["sess_captured"]
            sql, _params = cur.executed[-1]
            assert ("record_child_sessions_by_parent" in sql) is has_rpc
            if not has_rpc:
                # Migration skew omits the correlated public.session child scan
                # (RLS/non-LEAKPROOF) and keeps direct row/narrative/turn arms.
                assert "record_child_sessions_by_parent" not in sql
                assert "props->>'parent_session_id'" not in sql
                assert "s.node_key = e.session_id" in sql


def test_parent_source_candidates_include_known_harness_prefixes():
    """The parent/child correlate resolver must carry the same prefixes the
    pending-evidence SQL matches, so an Antigravity/Codex/Claude-style raw
    conversation id resolves to its derived captured Session."""
    prefixes = mf._PARENT_SOURCE_PREFIXES
    assert "t3-antigravity-" in prefixes
    assert "t3-codex-" in prefixes
    assert "t3-claude-" in prefixes
    cands = mf._parent_source_candidates("conv_1234")
    assert cands[0] == "t3-antigravity-conv_1234"
    assert cands[-1] == "conv_1234"
    assert "t3-claude-conv_1234" in cands
    assert len(cands) == len(prefixes) + 1


def test_retention_workflow_runs_on_ipv6_self_hosted_x64_without_pr_trigger():
    """memory-feedback-retention.yml connects to Supabase's IPv6-only direct
    Postgres host via TORTOISE_RECORD_BACKUP_DSN, so it must target the
    IPv6-capable self-hosted-x64 pool and never trigger on pull_request (#17224)."""
    from pathlib import Path

    import yaml

    wf_path = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "memory-feedback-retention.yml"
    doc = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
    triggers = doc.get("on") or doc.get(True) or {}
    assert "pull_request" not in triggers and "pull_request_target" not in triggers
    assert "schedule" in triggers and "workflow_dispatch" in triggers
    assert doc["jobs"]["purge"]["runs-on"] == ["self-hosted", "self-hosted-x64"]


def test_surfaced_scores_sanitization_migration_and_skew_fallback():
    """Per-pointer retrieval scores (#17224 Phase 3) must:
    - drop prose, non-finite values, and refs outside surfaced_ids;
    - compute canonical dense cosine bands matching volunteer.py floors;
    - write surfaced_scores when present and fall back cleanly on SQLSTATE 42703."""
    from pathlib import Path

    from tortoise import record_projection as rp
    from tortoise import volunteer as vol

    assert vol.dense_score_band(None) == "unembedded"
    assert vol.dense_score_band(float("inf")) == "unembedded"
    assert vol.dense_score_band(float("-inf")) == "unembedded"
    assert vol.dense_score_band(0.39) == "<0.42"
    assert vol.dense_score_band(0.42) == "0.42-0.52"
    assert vol.dense_score_band(0.52) == "0.52-0.58"
    assert vol.dense_score_band(0.58) == "0.58-0.70"
    assert vol.dense_score_band(0.70) == ">=0.70"

    ev = mf.build_injection_event(
        surface="turn_recall",
        surfaced_ids=["event/ev_1", "point/pt_2", "point/pt_3", "event/ev_4"],
        surfaced_scores={
            "event/ev_1": {
                "vec": 0.61234,
                "score": 0.04567,
                "ep": 0.85,
                "band": "0.58-0.70",
                "rank": 0,
                "label": "secret prose must be dropped",
            },
            "point/pt_2": {"vec": float("nan"), "band": "bogus", "rank": 1},
            "point/pt_3": {"vec": 0.30, "rank": 2},
            "event/ev_4": {"vec": 0.10, "band": ">=0.70", "rank": 3},
            "object/unlisted": {"vec": 0.9, "rank": 4},
        },
        session_id="sess_score",
        turn_index=2,
        strategy="balanced",
        latency_ms=140,
    )
    assert ev is not None
    assert ev["surfaced_scores"] == {
        "event/ev_1": {
            "vec": 0.6123,
            "score": 0.0457,
            "ep": 0.85,
            "band": "0.58-0.70",
            "rank": 0,
        },
        "point/pt_2": {"band": "unembedded", "rank": 1},
        "point/pt_3": {"vec": 0.3, "band": "<0.42", "rank": 2},
        "event/ev_4": {"vec": 0.1, "band": "<0.42", "rank": 3},
    }

    # Migration-skew fallback: 42703 on surfaced_scores falls back to 9-col insert.
    class _SkewErr(Exception):
        pgcode = "42703"

    class _SkewCur:
        def __init__(self):
            self.sqls: list[str] = []

        def execute(self, sql: str, params=()):
            self.sqls.append(sql)
            if "surfaced_scores" in sql and "INSERT INTO" in sql:
                raise _SkewErr('column "surfaced_scores" does not exist')

        def fetchone(self):
            return (77,)

        def fetchall(self):
            return []

    class _SkewConn:
        def __init__(self, cur):
            self._cur = cur

        def cursor(self):
            return self._cur

    skew_cur = _SkewCur()
    orig_scope = rp.scope_connection
    rp.scope_connection = lambda c, org: skew_cur  # type: ignore[assignment]
    try:
        ev_id = mf._insert_injection_event(_SkewConn(skew_cur), "org_1", "g_1", ev)
    finally:
        rp.scope_connection = orig_scope  # type: ignore[assignment]
    assert ev_id == 77
    inserts = [s for s in skew_cur.sqls if "INSERT INTO" in s]
    assert len(inserts) == 2
    assert "surfaced_scores" in inserts[0]
    assert "surfaced_scores" not in inserts[1]

    # Happy path on a psycopg2-like cursor: a cursor holds ONE result set, so a
    # subsequent execute() (the RELEASE SAVEPOINT) discards the INSERT's RETURNING
    # row. fetchone() must therefore run BEFORE the release, or the insert raises
    # "no results to fetch" and the caller rolls the event back.
    class _ClobberCur:
        def __init__(self):
            self.events: list[str] = []
            self._pending = None

        def execute(self, sql: str, params=()):
            if "RETURNING id" in sql:
                self.events.append("insert")
                self._pending = (77,)
            elif "RELEASE SAVEPOINT" in sql:
                self.events.append("release")
                self._pending = None
            else:
                self.events.append(sql.split()[0].lower())

        def fetchone(self):
            self.events.append("fetch")
            if self._pending is None:
                raise RuntimeError("no results to fetch")
            row, self._pending = self._pending, None
            return row

    clobber = _ClobberCur()
    orig_scope = rp.scope_connection
    rp.scope_connection = lambda c, org: clobber  # type: ignore[assignment]
    try:
        happy_id = mf._insert_injection_event(_SkewConn(clobber), "org_1", "g_1", ev)
    finally:
        rp.scope_connection = orig_scope  # type: ignore[assignment]
    assert happy_id == 77
    assert clobber.events.index("insert") < clobber.events.index("fetch")
    assert clobber.events.index("fetch") < clobber.events.index("release")

    # Migration file & RECORD_MIGRATIONS registration check.
    mig_name = "20261230183000_record_memory_feedback_scores.sql"
    assert mig_name in rp.RECORD_MIGRATIONS
    sql = (Path(__file__).resolve().parents[1] / "supabase" / "migrations" / mig_name).read_text()
    assert "ADD COLUMN IF NOT EXISTS surfaced_scores jsonb" in sql
    assert "jsonb_typeof(surfaced_scores) = 'object'" in sql


def test_volunteer_telemetry_scores_scope_captures_scores_without_mutating_contract(
    monkeypatch,
):
    """telemetry_scores_scope captures per-pointer dense/hybrid/EP scores while
    keeping run_volunteer_pipeline()'s published return keys identical."""
    from tortoise import volunteer as vol

    class _StubProj:
        _is_embedded = True

        def query(self, *a, **kw):
            return []

    def _search_fn(_query, **_kw):
        return [
            {
                "id": "pt_dec_1",
                "entity_type": "point",
                "point_kind": "statement",
                "content": "Postgres feedback telemetry retention is 180 days",
                "match_source": "rrf",
                "similarity": 0.0321,
                "scores": {"vector": 0.6425, "fts": 0.4},
                "ep": {"confidence_mean": 0.88},
            },
        ]

    def _why_fn(_proj, ids, **_kw):
        return {
            pid: {
                "point_id": pid,
                "ep": {"confidence_mean": 0.88, "contested": False},
                "conflicts": {"nands": []},
                "supersession": {"status": "live"},
                "support_chain": [],
                "tradeoffs": [],
            }
            for pid in ids
        }

    monkeypatch.setattr(vol, "assemble_why_blocks", _why_fn)
    monkeypatch.setattr(vol, "_fetch_ontology_links", lambda *a, **kw: {})

    with vol.telemetry_scores_scope() as scores_sink:
        out = vol.run_volunteer_pipeline(
            _StubProj(),
            [{"role": "user", "content": "What did we decide about Postgres feedback telemetry retention?"}],
            _search_fn=_search_fn,
        )

    assert list(out) == ["pointers", "why", "surfaced", "block", "degraded_reason"]
    assert "point/pt_dec_1" in scores_sink
    entry = scores_sink["point/pt_dec_1"]
    assert entry["vec"] == 0.6425
    assert entry["score"] == 0.0321
    assert entry["ep"] == 0.88
    assert entry["band"] == "0.58-0.70"
    assert entry["rank"] == 0


def test_stale_no_followup_events_drain_while_fresh_events_stay_pending(monkeypatch):
    """Trailing events >= 48h old whose session has captured turns ending earlier
    must drain as skipped_clear (confidence=0.0) so they cannot pin the pending
    sweep window forever, while fresh events (<48h) still wait for capture."""
    from datetime import timedelta

    stale_ts = datetime.now(UTC) - timedelta(hours=mf.STALE_NO_FOLLOWUP_HOURS + 2)
    stale_row = (
        401, "sess_stale", 3, "turn_recall", ["event/ev_1"],
        "balanced", 150, None, stale_ts,
    )
    cur = _FakeFeedbackCursor(events_by_sid={"sess_stale": [stale_row]})
    conn = _FakeConn(cur)
    monkeypatch.setattr("tortoise.record_projection.scope_connection", lambda c, org: cur)
    monkeypatch.setattr(mf, "tier2_opt_in_allowed", lambda *a, **kw: True)
    monkeypatch.setattr(mf, "_fetch_entity_labels", lambda *a, **kw: {})
    written: list[dict] = []
    monkeypatch.setattr(mf, "write_judgement", lambda *a, **kw: (written.append(kw) or 1))
    # Capture exists for turn 1 only -> _later_texts returns [] for turn 3.
    monkeypatch.setattr(
        mf, "_session_turn_texts", lambda *a, **kw: [(1, "[user] hi", None)])

    t1 = mf.correlate_session(
        conn, org_id="org_1", graph_id="g_1", session_id="sess_stale",
    )
    assert t1["written"] == 1
    assert written[-1]["tier"] == "tier1_implicit"
    assert written[-1]["verdict"] == "skipped_clear"
    assert written[-1]["confidence"] == 0.0

    prev_resolver = ep_visibility.get_ep_visibility_resolver()
    ep_visibility.set_ep_visibility_resolver(lambda ctx: None)
    try:
        calls: list[str] = []
        t2 = mf.run_tier2_judge(
            conn, org_id="org_1", graph_id="g_1",
            session_ids=["sess_stale"],
            judge_callable=lambda *, system, user: (calls.append(user) or "{}"),
        )
    finally:
        ep_visibility.set_ep_visibility_resolver(prev_resolver)
    assert calls == []
    assert t2["skipped_clear"] == 1
    assert written[-1]["tier"] == "tier2_judge"
    assert written[-1]["verdict"] == "skipped_clear"
    assert written[-1]["confidence"] == 0.0


def test_judge_prompt_requests_primary_entity_attribution_and_metrics_tolerates_score_skew():
    """Tier-2 judge prompt must ask for entity_id attribution on multi-pointer
    bundles, and compute_metrics must return score_band_counts (degrading to {}
    on pre-migration SQLSTATE 42703)."""
    prompt = mf.build_judge_prompt(
        event={
            "surface": "turn_recall",
            "turn_index": 2,
            "degraded_reason": None,
            "surfaced_ids": ["event/ev_1", "object/obj_2"],
        },
        later_turn_texts=["[assistant] unrelated response"],
        suspect_kind="touched",
    )
    assert "primary offending pointer" in prompt

    class _SkewErr(Exception):
        pgcode = "42703"

    class _MetricsSkewCur:
        def __init__(self):
            self._rows = []

        def execute(self, sql: str, params=()):
            s = sql.upper()
            if "SURFACED_SCORES" in s:
                raise _SkewErr('column e.surfaced_scores does not exist')
            if "COUNT(*) AS TOTAL" in s:
                self._rows = [(5, 4, 1, 1, 0)]
            else:
                self._rows = []

        def fetchone(self):
            return self._rows[0] if self._rows else None

        def fetchall(self):
            return list(self._rows)

    class _MetricsConn:
        def __init__(self, cur):
            self._cur = cur

        def cursor(self):
            return self._cur

    from tortoise import record_projection as rp

    mcur = _MetricsSkewCur()
    orig_scope = rp.scope_connection
    rp.scope_connection = lambda c, org: mcur  # type: ignore[assignment]
    try:
        metrics = mf.compute_metrics(_MetricsConn(mcur), org_id="org_1", graph_id="g_1")
    finally:
        rp.scope_connection = orig_scope  # type: ignore[assignment]
    assert metrics["events_total"] == 5
    assert metrics["score_band_counts"] == {}
