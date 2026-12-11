"""#13094 PR 1 — the RUNTIME CUTOVER ladder, proven at the coarsest sensible grain.

The question this file answers is the product question, not the design's: **when
the feed's home moves, does the product still work, and do the two P0 hazards
stay closed?** Five behaviours, one test each (AGENTS.md's test ruling: one test
per functionality at the largest sensible grain — the code IS the design, so
nothing here pins a helper's signature or a statement's shape).

1. The full ``record_only`` lifecycle: writes land in the record and NOT in the
   graph, and every serving reader (`read_after`, `latest_for_node`, the choice
   set journal, the org export's snapshot) answers from the record — including
   **falsifier (b)**, a payload-only emit (no JSONL half) still being served.
2. `#9208` degraded LATCHING when the record is the only home and refuses the
   write — versus a clean duplicate, which loses nothing and must not latch.
3. **P0 hazard 1**: retention purges must not raise `first_seq` off an empty
   label and 410 every subscriber cursor.
4. **Falsifier (c)**: a rebuild-shaped watermark re-establishment in
   ``record_only`` carries `:GraphEventMeta.last_seq` and writes ZERO
   `:GraphEvent` nodes (`#4664` unchanged).
5. **P0 hazard 2**: the backup sweep accepts the cutover's planned
   `GraphEvent → 0` without weakening any other label's guard.

A shared in-memory Postgres double stands in for `public.graph_event`. It speaks
only the statements this module issues, dispatched by their distinctive clause,
so a new statement fails loudly here rather than silently answering nothing.
"""
from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from tortoise import backup_sweep, choice_sets, event_store, webhook_delivery
from tortoise import event_record as er


# ── the record double ───────────────────────────────────────────────────────
class _Rows:
    def __init__(self, rows):
        self.result_set = list(rows)


class _Store:
    """In-memory `public.graph_event`, keyed by (org_id, graph_id)."""

    def __init__(self):
        self.rows: dict[tuple[str, str], list[dict]] = {}
        self.statements: list[tuple[str, tuple | None]] = []
        self.tenant: str | None = None
        self.fail_insert: BaseException | None = None
        self.closed = 0

    # — statements —
    def _bucket(self, org: str, graph: str) -> list[dict]:
        return self.rows.setdefault((org, graph), [])

    def insert(self, params) -> int:
        org, graph, seq, ts, type_, event_id, payload = params
        bucket = self._bucket(org, graph)
        if any(r["event_id"] == event_id for r in bucket):
            return 0  # ON CONFLICT (org_id, graph_id, event_id) DO NOTHING
        bucket.append({"seq": int(seq), "ts": ts, "type": type_,
                       "event_id": event_id, "payload": json.loads(payload)})
        return 1

    def select(self, sql: str, params) -> list[tuple]:
        if "GROUP BY type" in sql:
            org, graph = params[0], params[1]
            types = params[2] if "ANY(%s)" in sql else None
            out: dict[str, list[int]] = {}
            for r in self._bucket(org, graph):
                if types is not None and r["type"] not in types:
                    continue
                agg = out.setdefault(r["type"], [0, None, None])
                agg[0] += 1
                agg[1] = r["seq"] if agg[1] is None else max(agg[1], r["seq"])
                agg[2] = r["seq"] if agg[2] is None else min(agg[2], r["seq"])
            return [(t, a[0], a[1], a[2]) for t, a in out.items()]
        if "count(*) OVER ()" in sql:
            org, graph, limit = params[0], params[1], params[2]
            bucket = sorted(self._bucket(org, graph),
                            key=lambda r: (r["seq"], r["event_id"]), reverse=True)
            total = len(bucket)
            return [(r["seq"], r["ts"], r["type"], r["event_id"], r["payload"], total)
                    for r in bucket[:limit]]
        if "(seq, event_id) > (%s, %s)" in sql:
            org, graph, types, last_seq, last_id, page = params
            bucket = sorted(
                (r for r in self._bucket(org, graph)
                 if r["type"] in types
                 and (r["seq"], r["event_id"]) > (int(last_seq), last_id)),
                key=lambda r: (r["seq"], r["event_id"]))
            return [(r["seq"], r["event_id"], r["type"], r["payload"])
                    for r in bucket[:page]]
        if "ORDER BY seq DESC, event_id DESC LIMIT %s" in sql:
            org, graph = params[0], params[1]
            if "AND type = %s" in sql:                      # latest_for_node
                type_, scan = params[2], params[3]
                bucket = sorted(
                    (r for r in self._bucket(org, graph) if r["type"] == type_),
                    key=lambda r: (r["seq"], r["event_id"]), reverse=True)
                return [(r["seq"], r["ts"], r["type"], r["event_id"], r["payload"])
                        for r in bucket[:scan]]
            raise AssertionError(f"unhandled DESC page: {sql}")   # pragma: no cover
        if "seq > %s" in sql:
            org, graph, after = params[0], params[1], params[2]
            types = params[3] if "ANY(%s)" in sql else None
            limit = params[-1]
            bucket = sorted(
                (r for r in self._bucket(org, graph)
                 if r["seq"] > int(after)
                 and (types is None or r["type"] in types)),
                key=lambda r: (r["seq"], r["event_id"]))
            return [(r["seq"], r["ts"], r["type"], r["event_id"], r["payload"])
                    for r in bucket[:limit]]
        raise AssertionError(f"unhandled record SELECT: {sql}")     # pragma: no cover

    # — DB-API —
    def cursor(self):
        return _Cursor(self)

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        self.closed += 1


class _Cursor:
    def __init__(self, store: _Store):
        self.store = store
        self.rowcount = 0
        self._out: list[tuple] = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.store.statements.append((sql, params))
        self._out = []
        self.rowcount = 0
        if "set_config('app.current_org_id'" in sql:
            self.store.tenant = params[0]
            return
        if "FROM pg_roles" in sql:
            return
        if sql.startswith(("SAVEPOINT", "ROLLBACK TO SAVEPOINT",
                           "RELEASE SAVEPOINT")):
            return
        if sql.lstrip().upper().startswith("INSERT INTO PUBLIC.GRAPH_EVENT"):
            if self.store.fail_insert is not None:
                raise self.store.fail_insert
            self.rowcount = self.store.insert(params)
            return
        if sql.lstrip().startswith("SELECT"):
            self._out = self.store.select(sql, params)
            return
        raise AssertionError(f"unhandled record statement: {sql}")   # pragma: no cover

    def fetchone(self):
        # `scope_connection`'s read-back: the tenant it set, and a role that
        # does not bypass RLS (the shape the record's app role has).
        return (self.store.tenant, False)

    def fetchall(self):
        return list(self._out)


class _Graph:
    """The minimum graph handle the cutover's paths touch — and it remembers."""

    def __init__(self, *, meta_last_seq=3, meta_first_seq=1, events=()):
        self.queries: list[str] = []
        self.meta_last_seq = meta_last_seq
        self.meta_first_seq = meta_first_seq
        self.events = list(events)
        self.created_graph_events = 0

    def _rows(self, sql: str, params: dict | None = None):
        if "MATCH (m:GraphEventMeta) RETURN max(m.last_seq)" in sql:
            return [(self.meta_last_seq,)]
        if "MATCH (m:GraphEventMeta) RETURN max(m.last_seq), min(m.first_seq)" in sql:
            return [(self.meta_last_seq, self.meta_first_seq)]
        if "RETURN m.first_seq" in sql:
            # `poll_events`' expired-cursor guard reads the watermark directly.
            return [(self.meta_first_seq,)]
        if "RETURN max(e.seq), min(e.seq)" in sql:
            seqs = [e["seq"] for e in self.events]
            return [(max(seqs) if seqs else None, min(seqs) if seqs else None)]
        if "MATCH (e:GraphEvent) RETURN max(e.seq)" in sql:
            seqs = [e["seq"] for e in self.events]
            return [(max(seqs) if seqs else None,)]
        if "MATCH (n:GraphEvent) RETURN count(n)" in sql:
            return [(len(self.events),)]
        if "MATCH (e:GraphEvent {event_id:$id}) RETURN count(e)" in sql:
            return [(0,)]
        if "SET m.first_seq" in sql:
            # ⛔ THE FLOOR WRITE IS APPLIED, NOT MERELY RECORDED (review P2). A
            # double that answers `[(None,)]` and forgets the SET makes every
            # assertion about the resulting floor vacuous — `first_seq` cannot
            # move under it — so the only thing a test can then check is that a
            # statement was ISSUED, which is a shape pin: a legitimate rewrite of
            # the statement reds it with the behaviour intact. Applying the SET
            # lets the cutover tests assert the FLOOR ITSELF (the record's
            # minimum, never `last_seq + 1`).
            if self.meta_last_seq < 0 or self.meta_last_seq + 1 < 0:
                nxt = event_store.MAX_INT64
            else:
                nxt = self.meta_last_seq + 1
            mn = (params or {}).get("mn")
            # `coalesce(gmn, $mn, nxt)` — the graph's own surviving minimum wins
            # when the arm asks for it (the record-read shape). The discriminator
            # is the STRUCTURAL token (does this arm match the graph's rows at
            # all), never the alias: keying on `gmn` made a rename red this test
            # with the behaviour intact — the shape pin the comment above forbids.
            gmn = None
            if "OPTIONAL MATCH (e:GraphEvent)" in sql:
                seqs = [e["seq"] for e in self.events]
                gmn = min(seqs) if seqs else None
            floor = gmn if gmn is not None else (
                int(mn) if mn is not None else nxt)
            floor = 0 if floor < 0 else floor
            # RAISE-ONLY, as `_refresh_first_seq`'s record arm writes it.
            self.meta_first_seq = max(int(self.meta_first_seq or 0), floor)
            return [(None,)]
        if "MERGE (m:GraphEventMeta)" in sql:
            return [(self.meta_last_seq,)]
        return []

    def query(self, cypher, params=None, timeout=None):
        self.queries.append(cypher)
        if cypher.lstrip().startswith("CREATE (e:GraphEvent"):
            self.created_graph_events += 1
            self.events.append({"seq": params["seq"], "event_id": params["event_id"],
                                "type": params["type"], "ts": params["ts"],
                                "payload": params["payload"]})
            return _Rows([])
        return _Rows(self._rows(cypher, params))

    ro_query = query


def _proj(graph: _Graph | None = None, name: str = "cutover-graph"):
    fake = graph or _Graph()
    proj = SimpleNamespace(graph_name=name, _path=f"/tmp/{name}.db", _host=None,
                           db=None, g=fake, _record_tenant=("org-13094", "graph-13094"))
    setattr(proj, event_store._SCHEMA_ATTR, True)
    return proj


@pytest.fixture()
def store(monkeypatch):
    """A record double wired into BOTH record doors, on the `record_only` rung."""
    st = _Store()
    monkeypatch.setenv(er.MODE_ENV, er.MODE_RECORD_ONLY)
    monkeypatch.setattr(er, "open_record_for_read", lambda dsn=None: st)
    from tortoise import record_writer as rw

    monkeypatch.setattr(rw, "_default_connect", lambda dsn, **kw: st)
    monkeypatch.setenv(rw.RECORD_DSN_ENV, "postgresql://u:p@127.0.0.1:5432/record")
    # The single-tenant pair the `record_only` write door resolves the tenant
    # from when nothing carries one (`append_event`'s `mirror_tenant` default).
    # …and the DECLARATION that makes that pair a valid answer: without it the
    # process is multi-tenant (the fail-closed default) and the pair is ignored.
    monkeypatch.setenv(rw.RECORD_ORG_ENV, "org-13094")
    monkeypatch.setenv(rw.RECORD_GRAPH_ENV, "graph-13094")
    monkeypatch.setenv(rw.RECORD_SINGLE_TENANT_ENV, "1")
    event_store.clear_degraded()
    er.clear_deficits()
    yield st
    event_store.clear_degraded()
    er.clear_deficits()


def _emit(proj, seq, type_, payload, event_id):
    return event_store.append_event(proj, seq, type_, payload, event_id)


TS = datetime(2026, 12, 10, 12, 0, tzinfo=UTC).isoformat()


# ── 1. the full lifecycle, record_only ──────────────────────────────────────
def test_the_record_only_lifecycle_serves_every_reader_from_the_record(
        store, monkeypatch):
    """One test, the whole rung: writes, feed, per-node belief, choice sets,
    export — and the graph is left with ZERO `:GraphEvent` nodes.

    **Falsifier (b)** lives here: the third emit is PAYLOAD-ONLY (no JSONL
    half, the turn hard-delete lane's shape), and it must still be served — the
    failure this falsifies is a cutover that re-points the feed at
    `public.journal_event`, where such an emit has no row at all.
    """
    proj = _proj()
    assert _emit(proj, 1, "PointAdded",
                 {"id": "p-1", "actor": "u-1"}, "ev-1") is True
    assert _emit(proj, 2, "ConfidenceChanged",
                 {"id": "p-1", "confidence": 0.7}, "ev-2") is True
    # payload-only: no `point`, no `id`-carrying journal record — the store still
    # holds it, and on this rung the STORE is the only home there is.
    assert _emit(proj, 3, "PointRetracted", {"retracted": True}, "ev-3") is True
    assert proj.g.created_graph_events == 0, (
        "record_only must not write a `:GraphEvent` node — the graph is not the "
        "home on this rung")

    # the feed reader `poll_events` answers from — all three, in seq order
    page = event_store.read_after(proj, 0)
    assert [row["event_id"] for row in page] == ["ev-1", "ev-2", "ev-3"]
    assert page[0]["payload"] == {"id": "p-1", "actor": "u-1"}
    assert isinstance(page[0]["ts"], str), (
        "the record's `timestamptz` must come back in the FEED's ISO-8601 wire "
        "shape, or a consumer that string-slices `ts` breaks on the cutover")
    # …and a cursor mid-feed pages forward, not from the start
    assert [r["event_id"] for r in event_store.read_after(proj, 1)] == ["ev-2", "ev-3"]
    # …and a type filter is a page, not a full read
    assert [r["event_id"] for r in event_store.read_after(
        proj, 0, types=["ConfidenceChanged"])] == ["ev-2"]

    # the OBSERVER's question: a node's newest transition
    latest = event_store.latest_for_node(proj, "ConfidenceChanged", "p-1")
    assert latest is not None and latest["event_id"] == "ev-2"
    assert latest["payload"]["confidence"] == 0.7
    assert event_store.latest_for_node(proj, "ConfidenceChanged", "p-other") is None

    # the choice-set journal: a full fold, read from the record
    _emit(proj, 4, choice_sets.SET_CREATED,
          {"id": "set-1", "members": []}, "ev-4")
    rows = choice_sets.read_journal(proj)
    assert [r.event_id for r in rows] == ["ev-4"], (
        "the choice-set journal must see its own rows on the record home — an "
        "empty fold would report every set as empty")

    # the org export's snapshot: events from the record, residual graph nodes
    # not double-counted
    from tortoise import hosted_api

    fake_sdk = SimpleNamespace(
        _get_proj=lambda: proj,
        close=lambda: None,
    )
    monkeypatch.setattr(hosted_api, "_make_sdk",
                        lambda **kw: fake_sdk)
    monkeypatch.setattr(proj.g, "query", _export_graph_query(proj.g))
    summary, _points, _entities, events, _edges = \
        hosted_api._export_graph_snapshot("cutover-graph")
    assert [e["event_id"] for e in events] == ["ev-4", "ev-3", "ev-2", "ev-1"], (
        "the export must ship the record's newest-first window")
    assert summary["events"] == 4
    assert "GraphEvent" not in summary, "events_total must not appear when nothing was cut"


def _export_graph_query(graph: _Graph):
    """The export walks `MATCH (n)` / `MATCH (a)-[r]->(b)`; answer both, with a
    RESIDUAL `:GraphEvent` node present to prove it is not double-counted."""
    def query(cypher, params=None, timeout=None):
        if cypher.strip().startswith("MATCH (n) RETURN labels(n), properties(n)"):
            return _Rows([
                (["Point"], {"id": "p-1", "pointKind": "statement"}),
                # a pre-strip leftover: the record already answered the events
                (["GraphEvent"], {"seq": 1, "event_id": "ev-1",
                                  "type": "PointAdded", "payload": "{}"}),
                (["GraphEventMeta"], {"last_seq": 4}),
            ])
        if cypher.startswith("MATCH (a)-[r]->(b)"):
            return _Rows([])
        return graph.query(cypher, params=params, timeout=timeout)
    return query


# ── 1b. the ladder's WRITE half: every mirroring rung really mirrors ───────
def test_each_write_rung_writes_the_home_it_names(store, monkeypatch):
    """A rung selected by `TORTOISE_RECORD_GRAPH_EVENT_MODE` ALONE must act.

    ⛔ THE REGRESSION THIS PINS (review P0). The mirror gate used to read the LEGACY
    flag only, so `MODE=mirror`/`MODE=record_read` returned before the record write
    was ever attempted: the graph was written, no record row appeared, no deficit
    was recorded, nothing latched, and `append_event` returned True — while every
    reader on those rungs asks the record. The feed then served EMPTY, silently,
    on the two rungs whose entire job is to fill the record before the switch.

    One test, all four rungs, because the property is a TABLE: which home receives
    the write is a function of the rung and nothing else.
    """
    def rows():
        return list(store.rows.get(("org-13094", "graph-13094"), []))

    cases = {
        # mode          graph rows written?   record rows written?
        er.MODE_GRAPH: (1, 0),
        er.MODE_MIRROR: (1, 1),
        er.MODE_RECORD_READ: (1, 1),
        er.MODE_RECORD_ONLY: (0, 1),
    }
    for mode, (graph_writes, record_rows) in cases.items():
        monkeypatch.setenv(er.MODE_ENV, mode)
        store.rows.clear()
        proj = _proj()
        assert _emit(proj, 1, "PointAdded", {"id": "p-1"}, "ev-1") is True, mode
        assert proj.g.created_graph_events == graph_writes, (
            f"{mode}: the graph home received {proj.g.created_graph_events} "
            f"write(s), expected {graph_writes}")
        assert len(rows()) == record_rows, (
            f"{mode}: the record home received {len(rows())} row(s), expected "
            f"{record_rows} — a rung that names the record and does not fill it "
            f"serves an empty feed to every reader")
        assert event_store.degraded(proj) is None, mode


# ── 1c. `record_read` is not exempt from P0 hazard 1 ───────────────────────═
def test_the_record_floor_holds_on_the_record_READ_rung_too(store, monkeypatch):
    """`record_read` keeps writing the graph, so its purges still run.

    ⛔ THE SECOND HALF OF P0 HAZARD 1 (review P2). Guarding only `record_only` left
    this rung exposed: a retention purge that empties the label makes
    `min(:GraphEvent.seq)` NULL, so the floor would be raised to `last_seq + 1`
    and `poll_events` would answer 410 for cursors whose events `read_after`
    serves from the RECORD. The floor must follow the READ home.
    """
    monkeypatch.setenv(er.MODE_ENV, er.MODE_RECORD_READ)
    proj = _proj()
    _emit(proj, 1, "PointAdded", {"id": "p-1"}, "ev-1")
    _emit(proj, 2, "PointAdded", {"id": "p-2"}, "ev-2")

    # the purges DO run on this rung (the graph copy is still trimmed) — the
    # contrast with `record_only`, whose purge arms return 0.
    assert event_store.purge_expired(proj, retention_days=30) == 0
    # …and here is the purge that emptied the label, which is the hazard's shape:
    # the record is append-only, so its rows survive a graph retention sweep.
    # ⛔ THE LABEL MUST BE EMPTY FOR THIS PIN TO DISCRIMINATE (mutation M3): with
    # rows still in the graph the graph arm derives the same floor by accident,
    # so reverting the gate to `is_record_only()` left this test GREEN. Empty,
    # the graph arm can only answer `last_seq + 1` (3) while the record answers 1.
    proj.g.events.clear()
    event_store._refresh_first_seq(proj)
    assert proj.g.meta_first_seq == 1, (
        "the floor must land on the RECORD's own minimum, not on the emptied "
        "label's `last_seq + 1` — which is the false 410 this hazard is about")
    # …and the serving read answers from the record, not from the emptied label
    assert [r["event_id"] for r in event_store.read_after(proj, 0)] == \
        ["ev-1", "ev-2"]


# ── 2. the degraded latch vs the clean duplicate ───────────────────────────═
def test_the_9208_latch_fires_on_a_refused_record_write_only(store, monkeypatch):
    """`#9208`: when the record is the ONLY home, a refusal is a LOST event.

    The distinction this pins is the one the whole route turns on: on the
    graph-writing rungs a refused mirror loses nothing (the graph holds the row),
    so it is a named deficit. Here there is no other copy — so the same refusal
    must latch the state `poll_events` refuses to answer over, and a DUPLICATE
    must not (the row is already there).
    """
    proj = _proj()
    assert _emit(proj, 1, "PointAdded", {"id": "p-1"}, "ev-1") is True
    assert event_store.degraded(proj) is None, "a clean write must not latch"

    # a retried event_id: the record's PK says it is already there
    store.statements.clear()
    assert _emit(proj, 1, "PointAdded", {"id": "p-1"}, "ev-1") is False
    state = event_store.degraded(proj)
    assert state is None, (
        "a DUPLICATE lost nothing and must NOT latch the feed degraded")

    # ⛔ …AND ON `record_read` A REFUSAL *IS* A LOST EVENT (review P1). That rung
    # writes both homes but reads the RECORD, so a refused mirror leaves the event
    # in the one home no reader consults: a short page and a cursor past the hole,
    # with no 410 and nothing latched — the silent subscriber gap #4653/#8447.
    # On `mirror` the same refusal loses nothing (the graph is also the read home),
    # which is the distinction this pair pins.
    from tortoise import event_store as _es

    for mode, latches in ((er.MODE_RECORD_READ, True), (er.MODE_MIRROR, False)):
        monkeypatch.setenv(er.MODE_ENV, mode)
        _es.clear_degraded("cutover-graph")
        fresh = _proj()
        store.rows.clear()
        store.fail_insert = RuntimeError("record unavailable")
        try:
            _emit(fresh, 1, "PointAdded", {"id": "p-1"}, "ev-1")
        finally:
            store.fail_insert = None
        state = event_store.degraded(fresh)
        assert (state is not None) is latches, (
            f"{mode}: a refused record write latched={state is not None}, "
            f"expected {latches} — the read home decides whether the event was "
            f"lost, not the write home")
    monkeypatch.setenv(er.MODE_ENV, er.MODE_RECORD_ONLY)

    store.fail_insert = RuntimeError("new row violates row-level security policy")
    assert _emit(proj, 2, "PointAdded", {"id": "p-2"}, "ev-2") is False
    state = event_store.degraded(proj)
    assert state is not None, (
        "a refused write in record_only lost the event entirely — it MUST latch")
    assert state["stage"] == "record-write"
    assert state["lost"] == 1
    assert "row-level security" in state["error"]


# ── 2b. the webhook dispatch binds the tenant its TARGET names ─────────────
def test_a_dispatch_never_guesses_a_tenant_for_a_graph_it_only_knows_by_name(
        monkeypatch):
    """The dispatch opens its SDK from a graph NAME, so it carries no credential.

    ⛔ THE SHAPE THIS REFUSES (review P1). The dream drain dispatches for the graph
    it just drained — which can be a CUSTOM graph whose `(org_id, graph_id)` it
    holds (`_DREAM_RECORD_TENANTS`). Falling through to the org's DEFAULT row
    there would serve the default graph's events to the custom graph's
    subscriptions and advance their cursors with the wrong `seq`s. So: the
    caller's tenant wins; a known graph id is resolved; a graph known only by NAME
    binds NOTHING (a record rung then refuses per subscription, which is the
    fail-closed direction); and only a target with neither takes the default arm.
    """
    import types as _types

    from tortoise import hosted_api

    bound: list[tuple] = []
    sdk = _types.SimpleNamespace(_bind_record_tenant=lambda *a: bound.append(a))
    default_calls: list[tuple] = []
    monkeypatch.setattr(hosted_api, "_bind_default_graph_record_tenant",
                        lambda _sdk, org: default_calls.append(org))
    monkeypatch.setattr(hosted_api, "_resolve_record_tenant",
                        lambda org: (org.get("org_id"), org.get("graph_id")))

    # the caller's own pair wins, verbatim
    hosted_api._bind_dispatch_record_tenant(
        sdk, "org-13094", "g_custom", record_tenant=("org-13094", "g_other"))
    assert bound == [("org-13094", "g_other")]
    assert default_calls == []

    # a real control-plane graph id is resolved from the row
    hosted_api._bind_dispatch_record_tenant(sdk, "org-13094", "g_custom")
    assert bound[-1] == ("org-13094", "g_custom")

    # a graph known only by NAME binds NOTHING — never the org default
    before, defaults_before = len(bound), len(default_calls)
    hosted_api._bind_dispatch_record_tenant(
        sdk, "org-13094", None, by_name=True)
    assert len(bound) == before, (
        "a by-name target bound a tenant — the only one it could reach is the "
        "org default, which is a DIFFERENT graph")
    assert len(default_calls) == defaults_before

    # the retry sweep's DEFAULT target carries the "default" SENTINEL *and* a
    # name (review P1): it must take the default row, not the by-name refusal —
    # otherwise the one graph the helper exists to serve binds nothing and every
    # delivery read refuses per subscription while the gate still passes.
    before, defaults_before = len(bound), len(default_calls)
    hosted_api._bind_dispatch_record_tenant(
        sdk, "org-13094", "default", by_name=True)
    assert len(bound) == before
    assert default_calls == ["org-13094"], (
        "the synthesized default target bound no tenant — the silent stall")

    # …and the default arm still answers for the org-wide target
    hosted_api._bind_dispatch_record_tenant(sdk, "org-13094", None)
    assert default_calls == ["org-13094", "org-13094"]


# ── 3. P0 hazard 1: retention must not 410 every cursor ────────────────────
def test_retention_purges_cannot_410_a_subscriber_on_the_record_home(store):
    """P0 hazard 1, executed.

    After the strip the graph holds no `:GraphEvent` nodes. The old purge path
    called `_refresh_first_seq`, whose `min(:GraphEvent.seq)` is NULL on an empty
    label → `first_seq = last_seq + 1` → `poll_events` answers 410 for EVERY
    cursor, permanently. Both purges must therefore be no-ops on this rung, and
    the floor must stay at the record's own minimum.
    """
    proj = _proj()
    _emit(proj, 5, "PointAdded", {"id": "p-1"}, "ev-1")
    _emit(proj, 6, "PointAdded", {"id": "p-2"}, "ev-2")

    before = proj.g.meta_first_seq
    assert event_store.purge_expired(proj, retention_days=30) == 0
    # ⛔ THE FLOOR MOVES TO THE RECORD'S MINIMUM (review P1). A purge deletes
    # nothing on this rung, but it is the only production caller that would ever
    # re-derive the floor, so it now does — from the RECORD (5), never from the
    # emptied label (`last_seq + 1` = 4, the false-410 derivation).
    assert proj.g.meta_first_seq == 5, (
        "the purge arm must re-derive the floor from the record's minimum, not "
        "leave a stale graph floor and not derive one from an empty label")
    proj.g.meta_first_seq = before
    assert event_store.purge_overflow(proj, max_events=1) == 0
    assert proj.g.meta_first_seq == 5, (
        "the size-cap purge arm must converge on the same record floor")

    # …and the floor the RECORD implies is the record's own minimum (5), so a
    # subscriber parked below the head is served rather than expired. ⛔ The
    # OUTCOME is asserted, not that a statement mentioning `first_seq` was
    # issued: `meta_last_seq` is 3 here, so the old empty-label derivation would
    # land on 4 and a correct one on 5.
    event_store._refresh_first_seq(proj)
    assert proj.g.meta_first_seq == 5, (
        "the record rung must derive the floor from the record span's minimum")
    assert store.rows[("org-13094", "graph-13094")], "the feed is intact"
    assert [r["event_id"] for r in event_store.read_after(proj, 0)] == ["ev-1", "ev-2"]


# ── 3a2. an EMPTY record must not raise the floor off the graph ─────────────
def test_the_record_floor_never_rises_off_an_EMPTY_record(store, monkeypatch):
    """The floor's FIRST source is the graph's surviving rows (review P1).

    `record_read` still PURGES the graph, so both of this arm's inputs matter. With
    an EMPTY record (`span["min_seq"] is None`) the coalesce used to fall straight
    to `last_seq + 1` — a floor above every row the graph holds, which the ladder's
    documented rollback to `mirror` would then enforce as a permanent 410 storm.
    """
    monkeypatch.setenv(er.MODE_ENV, er.MODE_GRAPH)
    proj = _proj(_Graph(meta_last_seq=2, meta_first_seq=1))
    _emit(proj, 1, "PointAdded", {"id": "p-1"}, "ev-1")
    _emit(proj, 2, "PointAdded", {"id": "p-2"}, "ev-2")
    store.rows.clear()                      # nothing mirrored yet

    monkeypatch.setenv(er.MODE_ENV, er.MODE_RECORD_READ)
    event_store._refresh_first_seq(proj)
    assert proj.g.meta_first_seq == 1, (
        "an empty record raised the floor to `last_seq + 1` — the graph still "
        "holds seqs 1..2 and a rollback would 410 every cursor below it")


# ── 3b. the 410 check follows the READ home ────────────────────────────────
def test_poll_events_does_not_410_a_cursor_the_record_still_serves(store):
    """P0 hazard 1 at the ENFORCEMENT point, not at the floor write (review P1).

    `poll_events` raised "cursor expired" off `:GraphEventMeta.first_seq`. On a
    record-reading rung the page comes from the append-only record, which nothing
    truncates — so a floor raised by an EARLIER graph-rung retention (the shape a
    box that flips modes actually has) 410'd a cursor whose events the record still
    held, for as long as nobody re-derived the node.
    """
    from tortoise.sdk import TortoiseSDK

    proj = _proj(_Graph(meta_last_seq=99, meta_first_seq=100))
    _emit(proj, 1, "PointAdded", {"id": "p-1"}, "ev-1")
    _emit(proj, 2, "PointAdded", {"id": "p-2"}, "ev-2")

    stub = SimpleNamespace(_get_proj=lambda: proj,
                           _decode_cursor=lambda cursor: 1,
                           _encode_cursor=lambda seq: str(seq),
                           _maybe_purge_events=lambda _p: None)

    served = TortoiseSDK.poll_events(stub, after="1")
    assert [e["event_id"] for e in served["events"]] == ["ev-2"], (
        "a cursor below the GRAPH floor was expired even though the record — the "
        "home this rung reads — still serves it")

    # …and the guard still fires on the rung where the graph IS the read home
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setenv(er.MODE_ENV, er.MODE_GRAPH)
    try:
        with pytest.raises(ValueError, match="cursor expired"):
            TortoiseSDK.poll_events(stub, after="1")
    finally:
        monkeypatch.undo()


# ── 4. falsifier (c): a rebuild leaves the shape EMPTY, watermark carried ───
def test_a_rebuild_leaves_zero_graph_events_and_carries_the_watermark(store):
    """`#4664` unchanged by the cutover.

    A rebuild must not RESURRECT `:GraphEvent` (that is why the table is not in
    `NODE_TABLES`), and the counter it carries in `:GraphEventMeta` must survive:
    on the record rung the events are in `public.graph_event`, so the watermark
    is re-derived from the RECORD's span — never from an empty graph label, which
    would be `last_seq + 1` and a fabricated truncation.
    """
    g = _Graph(meta_last_seq=9, events=())      # a post-strip graph: no rows
    proj = _proj(g)
    _emit(proj, 7, "PointAdded", {"id": "p-7"}, "ev-7")
    _emit(proj, 9, "PointAdded", {"id": "p-9"}, "ev-9")

    carried = event_store.reestablish_watermark(proj, 9)
    assert carried == 9, (
        "the watermark must carry `:GraphEventMeta.last_seq` / the record's max "
        "— not be reset, which would 410 and re-issue used seqs")
    assert g.created_graph_events == 0, (
        "a rebuild-shaped pass must not write the shape it is supposed to leave "
        "empty (#4664)")
    # the schema DDL is not issued on this rung either: there is no label to index
    g.queries.clear()
    event_store.ensure_event_schema(SimpleNamespace(graph_name="x", g=g,
                                                    db=None, _host=None))
    assert g.queries == [], (
        "ensure_event_schema must be a no-op in record_only — three CREATE "
        "statements for a retired label are the cost the cutover removes")


# ── 4b. the fail-closed arm of every record-read door ──────────────────────
def test_every_record_read_door_refuses_when_no_tenant_resolves(store, monkeypatch):
    """A read that cannot know must RAISE — `[]`/`None`/`0` is the silent gap.

    ⛔ THE ONE PROPERTY THIS WHOLE ROUTE IS ORDERED AROUND, and until this test
    none of it was executed (review P2): on a record-reading rung the graph holds
    no feed, so a door that answered an empty page would claim "the stream
    ended", one that answered `None` would claim "this node never changed", and
    a head of `0` would starve EVERY webhook subscription — each indistinguishable
    from a quiet stream. One test for all five doors because the property is the
    same one everywhere, and because five granular tests would be five copies of
    the same assertion.

    The positive half of the webhook head (`max_seq` from the record, not the
    empty label's 0) is pinned here too: it is the other side of the same read.
    """
    from tortoise import hosted_api
    from tortoise import record_writer as rw

    # no tenant ANYWHERE: no projection binding, no scope, no single-tenant pair
    monkeypatch.delenv(rw.RECORD_SINGLE_TENANT_ENV, raising=False)
    monkeypatch.delenv(rw.RECORD_ORG_ENV, raising=False)
    monkeypatch.delenv(rw.RECORD_GRAPH_ENV, raising=False)
    proj = _proj()
    proj._record_tenant = None

    with pytest.raises(RuntimeError, match="#13094"):
        event_store.read_after(proj, 0)
    with pytest.raises(RuntimeError, match="#13094"):
        event_store.latest_for_node(proj, "PointAdded", "p-1")
    with pytest.raises(RuntimeError, match="#13094"):
        choice_sets.read_journal(proj)
    # ⚠️ The webhook head asks the record only when `:GraphEventMeta` is ABSENT or
    # untrustworthy — a healthy counter IS the head, and that is the steady state
    # (it is a graph-metadata node, not feed content, so the strip keeps it). The
    # fail-closed arm is therefore the no-counter graph, which is the rebuild /
    # pre-counter fixture shape: a `0` there starves every subscription forever.
    with pytest.raises(RuntimeError, match="#13094"):
        webhook_delivery.event_head_seq(_Graph(meta_last_seq=None))

    # the export builds its own SDK from a NAME, so its refusal is the same rule
    monkeypatch.setattr(hosted_api, "_make_sdk",
                        lambda **_: SimpleNamespace(_get_proj=lambda: proj))
    with pytest.raises(RuntimeError, match="#13094"):
        hosted_api._export_graph_snapshot("cutover-graph", None)

    # …and WITH a tenant the same door answers the record's head, not the empty
    # label's 0 (a head of 0 makes every subscription "not due", forever). The
    # graph here carries NO counter, which is the shape that reaches the record.
    with_counterless = _proj(_Graph(meta_last_seq=None))
    _emit(with_counterless, 1, "PointAdded", {"id": "p-1"}, "ev-1")
    _emit(with_counterless, 2, "PointAdded", {"id": "p-2"}, "ev-2")
    assert webhook_delivery.event_head_seq(
        with_counterless.g, tenant=("org-13094", "graph-13094")) == 2


# ── 5. P0 hazard 2: the backup sweep's transition guard ────────────────────
def test_the_backup_sweep_accepts_the_planned_collapse_and_keeps_every_other_guard(
        monkeypatch):
    """P0 hazard 2, executed at the decision the guard actually makes.

    The strip removes 42–61% of a graph's nodes and 100% of `:GraphEvent`, which
    would trip BOTH loss guards and make the sweep delete a good backup on the
    one night the graph legitimately shrank. The exemption must be exactly the
    planned shape — and `Point` must stay guarded in the same sweep.
    """
    prev = {"GraphEvent": 600, "Point": 400, "Object": 40}
    now = {"Point": 100, "Object": 40}          # GraphEvent retired, Point wiped

    # (a) not on the rung: nothing is exempt, the drop is a finding
    monkeypatch.setenv(er.MODE_ENV, er.MODE_MIRROR)
    assert backup_sweep._graph_events_retired_by_cutover(prev, now) == 0

    # (b) on the rung, the planned collapse is exempt
    monkeypatch.setenv(er.MODE_ENV, er.MODE_RECORD_ONLY)
    retired = backup_sweep._graph_events_retired_by_cutover(prev, now)
    assert retired == 600

    # ⛔ THE ARITHMETIC IS NO LONGER RE-TESTED HERE. It used to be asserted over
    # LITERALS (`effective_prev = 1000 - retired; assert effective_prev == 400`
    # and `assert 400 * 0.5 > 140`), which cannot fail under any mutation of the
    # production line it was standing in for — final review, P2: reverting
    # `effective_prev_count = prev_node_count - retired_graph_events` to
    # `= prev_node_count` in `backup_sweep._backup_graph` left this file GREEN.
    # Whether the sweep APPLIES the exemption is now driven end-to-end through
    # `run_backup_sweep` in
    # `tests/test_backup_sweep.py::test_the_cutover_collapse_is_not_a_data_loss_candidate_but_a_wipe_still_is`
    # (the cutover alone is NOT a candidate; a real wipe alongside it still is).

    # (c) EVERY other label keeps its guard — a real Point wipe still fires
    breaches = backup_sweep._check_per_label_drift(
        prev_counts={"Point": 400}, current_counts={"Point": 100})
    assert breaches and "Point" in breaches, (
        "the exemption is scoped to :GraphEvent — a genuine wipe of another "
        "label in the same sweep must still be a data-loss candidate")

    # (d) a graph whose WHOLE population was the change feed reaches node_count
    # == 0, and that is the planned collapse too — not a `drop_pct: 100` wipe
    all_feed_prev = {"GraphEvent": 600}
    assert backup_sweep._graph_events_retired_by_cutover(all_feed_prev, {}) == 0, (
        "an UNPROVEN empty census is a failed count, never a retirement")
    assert backup_sweep._graph_events_retired_by_cutover(
        all_feed_prev, {}, census_ok=True) == 600, (
        "a MEASURED-empty census on an all-feed graph IS the cutover — the "
        "`drop_pct: 100` false accusation this guard exists to avoid")
    assert backup_sweep._graph_events_retired_by_cutover(all_feed_prev, {"Meta": 1}) == 600, (
        "a graph whose content was the change feed must explain its own collapse")

    # (e) the exemption refuses a shape it cannot prove: a FAILED census must not
    # read as "everything was retired"
    assert backup_sweep._graph_events_retired_by_cutover(prev, {}) == 0
    assert backup_sweep._graph_events_retired_by_cutover(prev, {"GraphEvent": 5}) == 0
    assert backup_sweep._graph_events_retired_by_cutover({}, now) == 0


# ─— the ladder itself, as one behavioural table ─────────────────────────────
def test_the_mode_ladder_resolves_one_way_and_refuses_a_typo(monkeypatch):
    """Which home answers, per rung — the flag is the ONLY thing that moves it.

    An unrecognised rung is REFUSED rather than defaulted: a typo that quietly
    stayed on `graph` would leave an operator believing a cutover happened.
    """
    cases = {
        er.MODE_GRAPH: (False, False, False),
        er.MODE_MIRROR: (True, False, False),
        er.MODE_RECORD_READ: (True, True, False),
        er.MODE_RECORD_ONLY: (False, True, True),
    }
    for mode, (mirrors, reads, only) in cases.items():
        env = {er.MODE_ENV: mode}
        assert er.mirrors_to_record(env=env) is mirrors, mode
        assert er.reads_from_record(env=env) is reads, mode
        assert er.is_record_only(env=env) is only, mode
    # the pre-existing switch keeps working on its own (backwards compatibility)
    assert er.event_store_mode(env={er.MIRROR_ENV: "1"}) == er.MODE_MIRROR
    # an explicit rung beats the legacy switch
    assert er.event_store_mode(
        env={er.MIRROR_ENV: "1", er.MODE_ENV: er.MODE_GRAPH}) == er.MODE_GRAPH
    with pytest.raises(ValueError, match="must be one of"):
        er.event_store_mode(env={er.MODE_ENV: "record-read"})


# ── 6. the journal door: the whole population, in pages, and its domain guard ─
def test_the_journal_door_pages_the_whole_population_and_refuses_a_zero_page(
        store):
    """`record_journal_rows` is a FOLD's input, so a page is never a result cap.

    ⛔ IT HAD NO TEST AT ALL (review P3): no test referenced the symbol, and its
    only production caller (`choice_sets.read_journal`) passes no `page`, so the
    default `MAX_PAGE` batch and the keyset walk never took a second page. Two
    behaviours are pinned here, at the grain that matters — the SET a fold sees:

    * a small `page` still returns the WHOLE population, in `(seq, event_id)`
      order and exactly once (a keyset that used a non-total order, or an
      offset page shifted by a concurrent append, would drop or repeat a row
      and silently change the fold's answer);
    * `page=0` is REFUSED BY NAME, because `LIMIT 0` renders an empty batch this
      function reads as "the population ended" — which would make every choice
      set look empty rather than raising.
    """
    proj = _proj()
    types = ["ChoiceSetDeclared"]
    for i in range(5):
        assert _emit(proj, i + 1, types[0], {"id": f"c-{i}"}, f"ev-{i}") is True

    rows = er.record_journal_rows(
        store, org_id="org-13094", graph_id="graph-13094", types=types, page=2)

    assert [r["event_id"] for r in rows] == [f"ev-{i}" for i in range(5)], (
        "a paged journal read must return the whole population, in order, once")
    assert [r["seq"] for r in rows] == [1, 2, 3, 4, 5]

    for bad in (0, -1, True):
        with pytest.raises(ValueError):
            er.record_journal_rows(
                store, org_id="org-13094", graph_id="graph-13094",
                types=types, page=bad)
