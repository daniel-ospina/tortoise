"""#14712 — the capture intake queue is RECORD-backed and survives a graph wipe.

`tests/test_capture_intake.py` pins the queue policy on a memory/graph store.
This file pins the two defects #14712 owns:

* an accepted capture row lives in Postgres (`public.capture_intake`), not in
  the derived FalkorDB cache, so a graph wipe/rebuild cannot drop it — and
  `RecordIntakeStore` issues zero mutating `proj.g.query` calls;
* a recovered-tenant drain binds `sdk._record_tenant` when the record is armed
  (so the drained turn lands in the system of record) and leaves an unarmed
  graph-only deployment unchanged.

The Postgres adapter below is an in-memory fake implementing the exact SQL
statements `RecordIntakeStore` issues (plus the tenant-scope prologue), so the
suite runs without a live Postgres in the cell. The migration's own fail-closed
RLS clauses and the claim index are asserted statically; the live-Postgres
execution of the same statements lives in `tests/test_9567_record_capstone.py`
(`test_capture_intake_record_store_round_trips_on_the_armed_record`), which runs
in the armed `test-record-postgres` job.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

import pytest

import tortoise.hosted_api as ha
from tortoise import capture_intake as ci
from tortoise import record_serve

ORG_ID = "org_14712"
GRAPH_ID = "g_14712_0123456789abcdef"
GRAPH_NAME = "org_14712_g_14712"
# A valid DSN shape (host present) — never connected because `open_record` is
# replaced by the in-memory fake in these tests.
RECORD_DSN = "postgresql://tortoise_record_app:pw@db.example.test:5432/record"

_ROW_KEYS = (
    "item_id", "org_id", "graph", "session_id", "staged_path",
    "content_sha256", "enqueued_at", "attempts", "state", "last_error",
    "failed_at", "rearms",
)


class _FakeCursor:
    def __init__(self, db: _FakeDB, conn: _FakeConn) -> None:
        self.db = db
        self.conn = conn
        self._rows: list | None = None
        self._one: tuple | None = None

    def execute(self, sql: str, params=()) -> None:
        sql = " ".join(str(sql).split())
        params = tuple(params or ())
        self.db.executed.append((sql, params))
        self._rows = None
        self._one = None

        if "set_config('app.current_org_id'" in sql:
            self.conn.scope_org = params[0]
            return
        if "AS bypassing" in sql:
            self._one = (self.conn.scope_org, False)
            return
        if sql.startswith("INSERT INTO public.capture_intake"):
            (org_id, graph_id, item_id, graph, session_id, staged_path,
             content_sha256, enqueued_at, attempts, state, last_error,
             failed_at, rearms, claimed_at, next_attempt_at) = params
            self._enforce_scope(org_id)
            key = (org_id, graph_id, item_id)
            if key not in self.db.rows:
                self.db.rows[key] = {
                    "org_id": org_id, "graph_id": graph_id, "item_id": item_id,
                    "graph": graph, "session_id": session_id,
                    "staged_path": staged_path, "content_sha256": content_sha256,
                    "enqueued_at": enqueued_at, "attempts": attempts,
                    "state": state, "last_error": last_error,
                    "failed_at": failed_at, "rearms": rearms,
                    "claimed_at": claimed_at, "next_attempt_at": next_attempt_at,
                    "last_rearmed_at": None,
                }
            return
        if "WITH next_item AS" in sql:
            (org_id, graph_id, queued, now, excluded, extracting, _now2,
             org2, graph2) = params
            self._enforce_scope(org_id)
            candidates = [
                row for row in self.db.rows.values()
                if row["org_id"] == org2 and row["graph_id"] == graph2
                and row["state"] == queued and row["session_id"] not in excluded
                and (row["next_attempt_at"] is None
                     or row["next_attempt_at"] <= now)
            ]
            candidates.sort(key=lambda r: (r["enqueued_at"], r["item_id"]))
            if not candidates:
                return
            row = candidates[0]
            row["state"] = extracting
            row["claimed_at"] = now
            row["attempts"] = int(row["attempts"] or 0) + 1
            self._one = tuple(row.get(name) for name in _ROW_KEYS)
            return
        if sql.startswith("DELETE FROM public.capture_intake"):
            org_id, graph_id, item_id = params
            self._enforce_scope(org_id)
            self.db.rows.pop((org_id, graph_id, item_id), None)
            return
        if "CASE WHEN %s::boolean" in sql:
            (state, error, next_attempt_at, failed_at, refund,
             org_id, graph_id, item_id) = params
            self._enforce_scope(org_id)
            row = self.db.rows.get((org_id, graph_id, item_id))
            if row is not None:
                row["state"] = state
                row["last_error"] = error
                row["claimed_at"] = None
                row["next_attempt_at"] = next_attempt_at
                row["failed_at"] = failed_at
                if refund and int(row["attempts"] or 0) > 0:
                    row["attempts"] = int(row["attempts"]) - 1
            return
        if "FROM reclaimed" in sql:
            queued, error, org_id, graph_id, extracting, cutoff, excluded = params
            self._enforce_scope(org_id)
            count = 0
            for row in self.db.rows.values():
                if (row["org_id"] == org_id and row["graph_id"] == graph_id
                        and row["state"] == extracting and row["session_id"] not in excluded
                        and row["claimed_at"] is not None
                        and row["claimed_at"] <= cutoff):
                    row["state"] = queued
                    row["claimed_at"] = None
                    row["next_attempt_at"] = None
                    row["failed_at"] = None
                    row["last_error"] = error
                    count += 1
            self._one = (count,)
            return
        if "WITH eligible AS" in sql:
            base = params[:7]
            (org_id, graph_id, failed, fast_tiers, cutoff_fast,
             _fast_tiers_2, cutoff_slow) = base
            limit = params[7] if "LIMIT %s" in sql else None
            tail = params[8:] if limit is not None else params[7:]
            queued, now, now2, org2, graph2 = tail[:5]
            self._enforce_scope(org_id)
            eligible = []
            for row in self.db.rows.values():
                if (row["org_id"] != org2 or row["graph_id"] != graph2
                        or row["state"] != failed or row["failed_at"] is None):
                    continue
                rearms = int(row["rearms"] or 0)
                cutoff = cutoff_slow if rearms >= fast_tiers else cutoff_fast
                if float(row["failed_at"]) <= cutoff:
                    eligible.append(row)
            eligible.sort(key=lambda r: (r["failed_at"], r["item_id"]))
            if limit is not None:
                eligible = eligible[:max(0, int(limit))]
            for row in eligible:
                row["state"] = queued
                row["attempts"] = 0
                row["claimed_at"] = None
                row["next_attempt_at"] = now
                row["failed_at"] = None
                row["rearms"] = int(row["rearms"] or 0) + 1
                row["last_rearmed_at"] = now2
            self._one = (len(eligible),)
            return
        if "SELECT count(*) FROM public.capture_intake" in sql:
            org_id, graph_id, queued = params
            self._enforce_scope(org_id)
            count = sum(
                1 for row in self.db.rows.values()
                if row["org_id"] == org_id and row["graph_id"] == graph_id
                and row["state"] == queued
            )
            self._one = (count,)
            return
        if "SELECT min(enqueued_at)" in sql:
            org_id, graph_id, queued = params
            self._enforce_scope(org_id)
            values = [
                row["enqueued_at"] for row in self.db.rows.values()
                if row["org_id"] == org_id and row["graph_id"] == graph_id
                and row["state"] == queued
            ]
            self._one = (min(values) if values else None,)
            return
        if sql.startswith("SELECT item_id FROM public.capture_intake"):
            # #17817 (AT4): `item_ids(limit=...)` is the same query with a
            # bounded LIMIT — this fake honours it so a truncated prefetch is
            # exercised exactly as the production store answers it.
            if len(params) == 3:
                org_id, graph_id, limit = params
            else:
                org_id, graph_id = params
                limit = None
            self._enforce_scope(org_id)
            ids = sorted(
                row["item_id"] for row in self.db.rows.values()
                if row["org_id"] == org_id and row["graph_id"] == graph_id
            )
            if limit is not None:
                ids = ids[:max(0, int(limit))]
            self._rows = [(item_id,) for item_id in ids]
            return
        if sql.startswith("SELECT 1 FROM public.capture_intake"):
            # #17817 (AT4): bounded membership / presence probes.
            if "item_id = %s" in sql:
                org_id, graph_id, item_id = params
                self._enforce_scope(org_id)
                self._one = (1,) if any(
                    row["org_id"] == org_id and row["graph_id"] == graph_id
                    and row["item_id"] == item_id
                    for row in self.db.rows.values()) else None
            else:
                org_id, graph_id = params
                self._enforce_scope(org_id)
                self._one = (1,) if any(
                    row["org_id"] == org_id and row["graph_id"] == graph_id
                    for row in self.db.rows.values()) else None
            return
        if "ORDER BY CASE WHEN i.state = %s" in sql:
            org_id, graph_id, session_id, failed = params
            self._enforce_scope(org_id)
            candidates = [
                row for row in self.db.rows.values()
                if row["org_id"] == org_id and row["graph_id"] == graph_id
                and row["session_id"] == session_id
            ]
            candidates.sort(
                key=lambda r: (1 if r["state"] == failed else 0, r["item_id"]))
            if candidates:
                self._one = tuple(candidates[0].get(n) for n in _ROW_KEYS)
            return
        if "FROM public.capture_intake AS i" in sql:
            if "AND i.state = %s" in sql:
                org_id, graph_id, state, limit = params
            else:
                org_id, graph_id, limit = params
                state = None
            self._enforce_scope(org_id)
            rows = [
                row for row in self.db.rows.values()
                if row["org_id"] == org_id and row["graph_id"] == graph_id
                and (state is None or row["state"] == state)
            ]
            rows.sort(key=lambda r: r["item_id"])
            self._rows = [
                tuple(row.get(n) for n in _ROW_KEYS)
                for row in rows[:max(0, int(limit))]
            ]
            return
        raise AssertionError(f"fake record DB did not understand SQL: {sql}")

    def _enforce_scope(self, org_id: str) -> None:
        if self.conn.scope_org != org_id:
            raise RuntimeError(
                f"RLS scope mismatch: connection scoped to "
                f"{self.conn.scope_org!r}, row for {org_id!r}"
            )

    def fetchall(self) -> list:
        return list(self._rows or [])

    def fetchone(self):
        return self._one

    def close(self) -> None:
        pass


class _FakeConn:
    def __init__(self, db: _FakeDB) -> None:
        self.db = db
        self.scope_org: str | None = None

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self.db, self)

    def commit(self) -> None:
        self.db.commits += 1

    def rollback(self) -> None:
        pass

    def close(self) -> None:
        pass


class _FakeDB:
    def __init__(self) -> None:
        self.rows: dict[tuple[str, str, str], dict] = {}
        self.executed: list[tuple[str, tuple]] = []
        self.commits = 0
        self._conn = _FakeConn(self)

    def connect(self) -> _FakeConn:
        return self._conn


class _Clock:
    def __init__(self, t: float = 1_800_000_000.0) -> None:
        self.t = t
        self._step = 0

    def __call__(self) -> float:
        # Strictly increasing so FIFO order is deterministic per item_id.
        self._step += 1
        return self.t + self._step * 0.001

    def advance(self, dt: float) -> None:
        self.t += dt


class _FakeSDK:
    _record_tenant = None

    def __init__(self, **kw) -> None:
        self.opened = kw
        self._proj = _Proj()
        # A freshly opened SDK carries NO record tenant until bound.
        self._proj._record_tenant = None

    def _bind_record_tenant(self, org_id: str, graph_id: str) -> None:
        self._record_tenant = (org_id, graph_id)
        self._proj._record_tenant = (org_id, graph_id)

    def _get_proj(self):
        return self._proj

    def close(self) -> None:
        pass


def _fake_recovered_sdk(org: dict) -> _FakeSDK:
    """A fake SDK the way `_capture_intake_open_sdk` really builds one."""
    sdk = _FakeSDK()
    if org.get("graph_id"):
        sdk._bind_record_tenant(str(org["org_id"]), str(org["graph_id"]))
    return sdk


def _record_store(db: _FakeDB) -> ci.RecordIntakeStore:
    return ci.RecordIntakeStore(
        ORG_ID, GRAPH_ID, connect=db.connect, scope_fn=None)


# ── (a) N=8 accepted → graph wipe → N/N drained, record tenant bound ────────

def test_eight_over_capacity_captures_survive_graph_wipe_and_drain(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import tortoise.supabase_control as supabase_control

    monkeypatch.setenv("TORTOISE_RECORD_DSN", RECORD_DSN)
    monkeypatch.setattr(supabase_control, "is_supabase_enabled", lambda: True)

    db = _FakeDB()
    clock = _Clock()
    staging = tmp_path / "staging"
    store = _record_store(db)
    queue = ci.CaptureIntake(
        store=store, now=clock, stage_root=(lambda: str(staging)))

    n = 8
    for i in range(n):
        acceptance = queue.accept(
            org_id=ORG_ID, graph=GRAPH_NAME, session_id=f"s{i}",
            payload={
                "session_id": f"s{i}",
                "harness": "pi",
                "conversation": [{"role": "user", "content": f"turn-{i}"}],
            },
            graph_id=GRAPH_ID,
        )
        assert acceptance.item_id
    assert len(db.rows) == n
    assert store.depth() == n

    # Simulate a graph rebuild: the record is the system of record, so a wipe of
    # the derived FalkorDB cache leaves the rows untouched — and even a LOST
    # record index is rebuilt from the staged bodies (`enrol_staged_bodies`, the
    # recovery half #14712 owns). Drop the rows to prove the bodies alone rebuild
    # the index, then drain from a fresh queue over the rebuilt index.
    monkeypatch.setenv("TORTOISE_CAPTURE_INTAKE_STAGE_DIR", str(staging))
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_ENROL_GRACE_S", 0.0)
    monkeypatch.setattr(record_serve, "open_record",
                        lambda record_dsn=None, *a, **kw: db.connect())
    real_open_sdk = ha._capture_intake_open_sdk
    monkeypatch.setattr(ha, "_capture_intake_open_sdk",
                        lambda org: _fake_recovered_sdk(org))
    db.rows.clear()
    assert ha._capture_intake_enrol_sync() == n, (
        "the staged bodies did not rebuild the lost intake index")
    assert len(db.rows) == n
    monkeypatch.setattr(ha, "_capture_intake_open_sdk", real_open_sdk)
    fresh_store = _record_store(db)
    queue = ci.CaptureIntake(
        store=fresh_store, now=clock, stage_root=(lambda: str(staging)))

    # A recovered-tenant drain opens an SDK whose record tenant is bound from
    # the envelope's resolved graph id.
    monkeypatch.setattr(ha, "_make_sdk", lambda **kw: _FakeSDK(**kw))
    recovered = ha._capture_intake_recovered_org(
        ORG_ID, GRAPH_NAME, {"graph_id": GRAPH_ID})
    sdk = ha._capture_intake_open_sdk(recovered)
    assert sdk._record_tenant == (ORG_ID, GRAPH_ID)

    processed: list[tuple[str, str, tuple[str, str]]] = []
    while True:
        item = queue.next_item()
        if item is None:
            break
        body = queue.body(item)
        processed.append((
            item.session_id,
            body["conversation"][0]["content"],
            sdk._record_tenant,
        ))
        queue.finish(item)

    assert len(processed) == n, f"processed {len(processed)}/{n}"
    assert sorted(sid for sid, _text, _tenant in processed) == \
        sorted(f"s{i}" for i in range(n))
    assert {text for _sid, text, _tenant in processed} == \
        {f"turn-{i}" for i in range(n)}
    assert db.rows == {}
    assert queue.stats()["completed"] == n


# ── (b) zero mutating graph queries from RecordIntakeStore / accept path ────

class _RecordingGraph:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    def query(self, cypher: str, params=None):
        self.calls.append((cypher, dict(params or {})))

        class _Result:
            def __init__(self) -> None:
                self.result_set: list = []

        return _Result()


class _Proj:
    def __init__(self) -> None:
        self._record_tenant = (ORG_ID, GRAPH_ID)
        self.g = _RecordingGraph()


def test_record_store_and_accept_path_issue_zero_mutating_graph_queries(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("TORTOISE_RECORD_DSN", RECORD_DSN)
    db = _FakeDB()
    monkeypatch.setattr(record_serve, "open_record",
                        lambda record_dsn=None, *a, **kw: db.connect())

    proj = _Proj()
    queue = ha._capture_intake_for_proj(proj)
    assert isinstance(queue.store, ci.RecordIntakeStore)
    clock = _Clock()
    queue.now = clock
    queue.stage_root = lambda: str(tmp_path / "staging")

    queue.accept(
        org_id=ORG_ID, graph=GRAPH_NAME, session_id="s1",
        payload={"session_id": "s1",
                 "conversation": [{"role": "user", "content": "hi"}]},
        graph_id=GRAPH_ID,
    )
    item = queue.next_item()
    assert item is not None
    queue.defer(item, "capacity", delay_s=30)
    assert queue.reclaim() == 0
    clock.advance(60)
    item = queue.next_item()
    assert item is not None and item.attempts == 1
    assert queue.store.reclaim_stale(clock() + 10_000) == 1
    item = queue.next_item()
    assert item is not None
    queue.park(item, "quota")
    assert queue.store.session_item("s1") is not None
    clock.advance(ci.CAPTURE_INTAKE_REARM_AFTER_S + 1)
    assert queue.rearm() == 1
    item = queue.next_item()
    assert item is not None
    queue.finish(item)

    assert proj.g.calls == [], (
        "the record-backed intake path issued a graph query — the row must not "
        f"touch proj.g.query: {proj.g.calls}")


# ── header pre-pass resolves the tenant before the enrolment walk ──────────

def test_enrolment_enrolls_legacy_body_once_a_later_body_names_tenant(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A legacy (graph_id-less) body must not block OR be dropped from enrolment.

    On an armed record deployment the index read needs the record tenant, which
    the oldest body may not name. The header pre-pass must let a later body that
    carries `graph_id` resolve the tenant for the whole walk — the oldest legacy
    body is enrolled too, not skipped forever — and an unresolved index read is
    cached once per tenant per pass, never retried per body.
    """
    import tortoise.supabase_control as supabase_control

    monkeypatch.setenv("TORTOISE_RECORD_DSN", RECORD_DSN)
    monkeypatch.setattr(supabase_control, "is_supabase_enabled", lambda: True)
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_ENROL_GRACE_S", 0.0)
    monkeypatch.setattr(ha, "_make_sdk", lambda **kw: _FakeSDK(**kw))
    db = _FakeDB()
    monkeypatch.setattr(record_serve, "open_record",
                        lambda record_dsn=None, *a, **kw: db.connect())

    staging = tmp_path / "staging"
    monkeypatch.setenv("TORTOISE_CAPTURE_INTAKE_STAGE_DIR", str(staging))
    clock = _Clock()
    payload = {"conversation": [{"role": "user", "content": "turn"}]}
    legacy_path, _sha = ci.stage_body(
        str(staging), item_id="item_legacy", org_id=ORG_ID, graph=GRAPH_NAME,
        session_id="s_legacy", enqueued_at=clock(), payload=payload)
    ci.stage_body(
        str(staging), item_id="item_named", org_id=ORG_ID, graph=GRAPH_NAME,
        session_id="s_named", enqueued_at=clock(), payload=payload,
        graph_id=GRAPH_ID)
    # The legacy body is the OLDER one, so the oldest-first walk reads it first.
    os.utime(legacy_path, (os.path.getmtime(legacy_path) - 100,) * 2)

    assert ha._capture_intake_enrol_sync() == 2, (
        "the flagged bodies were not both enrolled — the legacy body's tenant "
        "binding failure blocked or dropped accepted work")
    assert set(db.rows) == {
        (ORG_ID, GRAPH_ID, "item_legacy"),
        (ORG_ID, GRAPH_ID, "item_named"),
    }, "the oldest legacy body was dropped instead of enrolled once the tenant was named"


def test_legacy_body_without_ids_resolves_graph_from_control_plane(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A lone legacy (graph_id-less) body is resolved, not stranded forever."""
    import tortoise.supabase_control as supabase_control

    monkeypatch.setenv("TORTOISE_RECORD_DSN", RECORD_DSN)
    monkeypatch.setattr(supabase_control, "is_supabase_enabled", lambda: True)

    class _CP:
        def query_with_total(self, table, select=None, filters=None,
                             count_exact=False, limit=None):
            assert table == "graphs"
            assert ("org_id", "eq", ORG_ID) in filters
            assert ("namespace", "eq", GRAPH_NAME) in filters
            assert ("status", "eq", "active") in filters
            assert count_exact is True and limit == 2
            return ([{"id": GRAPH_ID, "namespace": GRAPH_NAME,
                      "status": "active"}], 1)

    monkeypatch.setattr(supabase_control, "get_control_plane", lambda: _CP())
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_ENROL_GRACE_S", 0.0)
    monkeypatch.setattr(ha, "_make_sdk", lambda **kw: _FakeSDK(**kw))
    db = _FakeDB()
    monkeypatch.setattr(record_serve, "open_record",
                        lambda record_dsn=None, *a, **kw: db.connect())
    staging = tmp_path / "staging"
    monkeypatch.setenv("TORTOISE_CAPTURE_INTAKE_STAGE_DIR", str(staging))
    clock = _Clock()
    ci.stage_body(
        str(staging), item_id="item_legacy", org_id=ORG_ID, graph=GRAPH_NAME,
        session_id="s_legacy", enqueued_at=clock(),
        payload={"conversation": [{"role": "user", "content": "turn"}]})

    assert ha._capture_intake_enrol_sync() == 1
    assert set(db.rows) == {(ORG_ID, GRAPH_ID, "item_legacy")}


def test_legacy_graph_lookup_refuses_duplicate_or_retired_namespace(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """A namespace with != 1 active owner must not bind a record tenant."""
    import tortoise.supabase_control as supabase_control

    class _CP:
        def query_with_total(self, table, select=None, filters=None,
                             count_exact=False, limit=None):
            return ([{"id": GRAPH_ID, "namespace": "ns_dup",
                      "status": "active"},
                     {"id": "g_other", "namespace": "ns_dup",
                      "status": "active"}], 2)

    monkeypatch.setattr(supabase_control, "is_supabase_enabled", lambda: True)
    monkeypatch.setattr(supabase_control, "get_control_plane", lambda: _CP())
    assert ha._capture_intake_legacy_graph_ids("org_dup", "ns_dup") == {}


def test_graph_less_legacy_body_keeps_promoted_default_namespace(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """A graph-less legacy body resolves the org default's id AND namespace."""
    import tortoise.supabase_control as supabase_control

    promoted_ns = f"org_{ORG_ID}_{GRAPH_ID}"
    monkeypatch.setattr(supabase_control, "is_supabase_enabled", lambda: True)
    monkeypatch.setattr(supabase_control, "get_control_plane", lambda: object())
    monkeypatch.setattr(
        supabase_control, "default_graph_row_for",
        lambda cp, org_id: {"id": GRAPH_ID, "namespace": promoted_ns})

    resolved = ha._capture_intake_legacy_graph_ids(ORG_ID, None)
    assert resolved == {
        "default_graph_id": GRAPH_ID, "graph_namespace": promoted_ns}
    recovered = ha._capture_intake_recovered_org(ORG_ID, None, resolved)
    assert recovered["default_graph_id"] == GRAPH_ID
    assert recovered["graph_namespace"] == promoted_ns


def test_note_tenant_upgrades_recovered_entry_when_ids_arrive() -> None:
    """Admission must upgrade an id-less recovered tenant, never a request one."""
    org_recovered = "org_upgrade_14712"
    org_request = "org_request_14712"
    key_rec = f"{org_recovered}:gname"
    key_req = f"{org_request}:gname"
    try:
        ha._capture_intake_note_tenant(
            {"org_id": org_recovered, "_intake_graph_name": "gname"},
            "gname", keep_existing=True)
        assert ha._CAPTURE_INTAKE_TENANTS[key_rec][0].get("graph_id") is None
        ha._capture_intake_note_tenant(
            {"org_id": org_recovered, "_intake_graph_name": "gname",
             "graph_id": GRAPH_ID}, "gname", keep_existing=True)
        assert ha._CAPTURE_INTAKE_TENANTS[key_rec][0]["graph_id"] == GRAPH_ID

        ha._capture_intake_note_tenant(
            {"org_id": org_request, "graph_id": "g_request"}, "gname")
        ha._capture_intake_note_tenant(
            {"org_id": org_request, "_intake_graph_name": "gname"},
            "gname", keep_existing=True)
        assert ha._CAPTURE_INTAKE_TENANTS[key_req][0]["graph_id"] == "g_request"
    finally:
        for key in (key_rec, key_req):
            ha._CAPTURE_INTAKE_TENANTS.pop(key, None)
            ha._CAPTURE_INTAKE_GENERATION.pop(key, None)
            ha._CAPTURE_INTAKE_LAST_DRAIN.pop(key, None)


# ── (c) recovered drain binds _record_tenant only when record is armed ──────

def test_recovered_drain_binds_record_tenant_only_when_record_is_armed(
        monkeypatch: pytest.MonkeyPatch) -> None:
    import tortoise.supabase_control as supabase_control

    monkeypatch.setattr(supabase_control, "is_supabase_enabled", lambda: True)
    monkeypatch.setattr(ha, "_make_sdk", lambda **kw: _FakeSDK(**kw))
    recovered = ha._capture_intake_recovered_org(
        ORG_ID, GRAPH_NAME, {"graph_id": GRAPH_ID})

    # Unarmed graph-only deployment: no bind, no change from pre-#14712.
    monkeypatch.delenv("TORTOISE_RECORD_DSN", raising=False)
    unarmed_sdk = ha._capture_intake_open_sdk(recovered)
    assert unarmed_sdk._record_tenant is None, (
        "an unarmed graph-only deployment had _record_tenant bound — its "
        "behaviour must stay unchanged")
    unarmed_proj = _Proj()
    unarmed_store = ha._capture_intake_store_for_proj(unarmed_proj)
    assert isinstance(unarmed_store, ci.GraphIntakeStore)

    # Armed record deployment: recovered drain binds the request's tenant.
    monkeypatch.setenv("TORTOISE_RECORD_DSN", RECORD_DSN)
    armed_sdk = ha._capture_intake_open_sdk(recovered)
    assert armed_sdk._record_tenant == (ORG_ID, GRAPH_ID), (
        "an armed recovered-tenant drain did not bind _record_tenant — its "
        "turn would land in FalkorDB and never in the record")
    armed_proj = _Proj()
    armed_store = ha._capture_intake_store_for_proj(armed_proj)
    assert isinstance(armed_store, ci.RecordIntakeStore)
    assert (armed_store.org_id, armed_store.graph_id) == (ORG_ID, GRAPH_ID)


# ── armed store fails closed on an unusable DSN or an unbound tenant ───────

def test_armed_store_fails_closed_on_a_malformed_dsn_or_missing_tenant(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """An armed record that cannot name its DSN/tenant refuses — never writes graph."""
    proj = _Proj()
    monkeypatch.setenv("TORTOISE_RECORD_DSN", "not-a-postgres-dsn")
    with pytest.raises(ci.IntakeStoreUnavailable):
        ha._capture_intake_store_for_proj(proj)

    monkeypatch.setenv("TORTOISE_RECORD_DSN", RECORD_DSN)
    proj._record_tenant = None
    with pytest.raises(ci.IntakeStoreUnavailable):
        ha._capture_intake_store_for_proj(proj)


def test_armed_status_reads_the_record_store(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The 202's status_url answers from the RECORD when the record is armed."""
    monkeypatch.setenv("TORTOISE_RECORD_DSN", RECORD_DSN)
    db = _FakeDB()
    monkeypatch.setattr(record_serve, "open_record",
                        lambda record_dsn=None, *a, **kw: db.connect())

    clock = _Clock()
    staging = tmp_path / "staging"
    queue = ci.CaptureIntake(
        store=_record_store(db), now=clock, stage_root=(lambda: str(staging)))
    acceptance = queue.accept(
        org_id=ORG_ID, graph=GRAPH_NAME, session_id="s-status",
        payload={"session_id": "s-status",
                 "conversation": [{"role": "user", "content": "hi"}]},
        graph_id=GRAPH_ID)

    sdk = _FakeSDK()
    sdk._bind_record_tenant(ORG_ID, GRAPH_ID)
    monkeypatch.setattr(ha, "_data_sdk", lambda org: sdk)
    status = ha._capture_intake_status_sync({"org_id": ORG_ID}, "s-status")
    assert status is not None
    assert status["item_id"] == acceptance.item_id
    assert status["state"] == ci.IntakeState.QUEUED.value
    assert status["body"]["home"] == "staged"


# ── migration syntax / fail-closed RLS / claim index ────────────────────────

def test_migration_declares_fail_closed_rls_and_claim_index() -> None:
    root = Path(__file__).resolve().parent.parent
    name = "20261218000100_record_capture_intake.sql"
    path = root / "supabase" / "migrations" / name
    text = path.read_text(encoding="utf-8")

    assert "CREATE TABLE IF NOT EXISTS public.capture_intake" in text
    # Read the columns from the CREATE TABLE BODY, not the whole file: a bare
    # substring is satisfied by an index, a CHECK or the COMMENT even when the
    # column itself is gone (`failed_at` in the rearm index, `org_id` in the PK).
    body = re.search(
        r"CREATE TABLE IF NOT EXISTS public\.capture_intake \((.*?)\n\);",
        text, re.S,
    )
    assert body is not None, "no CREATE TABLE body for public.capture_intake"
    for column in (
        "org_id", "graph_id", "item_id", "graph", "session_id", "staged_path",
        "content_sha256", "enqueued_at", "attempts", "state", "last_error",
        "failed_at", "rearms", "claimed_at", "next_attempt_at",
    ):
        assert re.search(rf"^\s*{column}\s", body.group(1), re.M), (
            f"migration missing column {column}")
    assert "PRIMARY KEY (org_id, graph_id, item_id)" in body.group(0)
    assert "ENABLE ROW LEVEL SECURITY" in text
    assert "FORCE ROW LEVEL SECURITY" in text
    assert "REVOKE ALL ON public.capture_intake FROM PUBLIC, anon, authenticated" \
        in text
    assert "GRANT SELECT ON public.capture_intake TO authenticated" in text
    assert "GRANT SELECT, INSERT, UPDATE, DELETE ON public.capture_intake " \
        "TO tortoise_record_app" in text
    assert f"Migration {name.split('_', 1)[0]}:" in text
    assert "WHERE state = 'queued'" in text
    app_policy = text.split(
        "CREATE POLICY capture_intake_app_tenant ON public.capture_intake", 1)[1]
    assert "USING (" in app_policy and "WITH CHECK (" in app_policy
    # The NULLIF spelling is pinned INSIDE the app-role policy (a file-wide
    # substring is satisfied by `capture_intake_read_org` alone, so the app-role
    # policy could revert to a bare `current_setting` and stay green).
    assert app_policy.count(
        "NULLIF(pg_catalog.current_setting('app.current_org_id', true), '')") >= 2

