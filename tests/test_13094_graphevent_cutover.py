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
import time
from datetime import UTC, datetime
from pathlib import Path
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
        if "SELECT seq, event_id, type FROM public.graph_event" in sql:
            # `record_coverage_rows`' census walk (#15857): the WHOLE population,
            # no type predicate — the arm below carries `type = ANY(%s)`.
            org, graph, last_seq, last_id, page = params
            bucket = sorted(
                (r for r in self._bucket(org, graph)
                 if (r["seq"], r["event_id"]) > (int(last_seq), last_id)),
                key=lambda r: (r["seq"], r["event_id"]))
            return [(r["seq"], r["event_id"], r["type"])
                    for r in bucket[:page]]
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
        self.name = None
        #: A VENDOR-SHAPED client, because `event_store.coverage_store_key`'s raw
        #: arm derives the store identity from `graph.client` through
        #: `cypher_guard._client_store_key` (the repo's ONE raw-handle derivation).
        #: A double without one is UNCACHEABLE by design (measured: the first cut
        #: read `graph.connection`, which no real handle has), so leaving it out
        #: would make the O(1) cache test pass over the wrong path.
        self.client = SimpleNamespace(
            connection=SimpleNamespace(connection_pool=SimpleNamespace(
                connection_kwargs={"host": "127.0.0.1", "port": 6379, "db": 0})))

    def _rows(self, sql: str, params: dict | None = None):
        if "RETURN properties(e) ORDER BY e.seq ASC LIMIT $limit" in sql:
            # `event_store.read_after`'s GRAPH arm — the rung the coverage gate
            # must never touch, and the one this file has to be able to serve so
            # "mirror still answers" is asserted against the real reader.
            after = int((params or {}).get("after") or 0)
            limit = int((params or {}).get("limit") or 100)
            rows = sorted((e for e in self.events if e["seq"] > after),
                          key=lambda e: (e["seq"], e["event_id"]))
            return [(dict(e),) for e in rows[:limit]]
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
        if "MATCH (e:GraphEvent) RETURN count(e)" in sql:
            # the coverage gate's O(1) fast path (#15857)
            return [(len(self.events),)]
        if "WHERE e.seq > $seq OR (e.seq = $seq AND e.event_id > $id)" in sql:
            # `event_store.graph_events_for_compare` — the census walk
            seq, eid, page = params["seq"], params["id"], params["page"]
            rows = sorted(
                (e for e in self.events
                 if e["seq"] > seq or (e["seq"] == seq and e["event_id"] > eid)),
                key=lambda e: (e["seq"], e["event_id"]))
            return [(e["seq"], e["event_id"], e["type"]) for e in rows[:page]]
        if "WHERE e.seq > $after OR (e.seq = $after AND e.event_id > $last_id)" in sql:
            # `tools/graphevent_cutover.graph_event_rows` — five properties
            after, last_id, page = (params["after"], params["last_id"],
                                    params["limit"])
            rows = sorted(
                (e for e in self.events
                 if e["seq"] > after
                 or (e["seq"] == after and e["event_id"] > last_id)),
                key=lambda e: (e["seq"], e["event_id"]))
            return [(e["seq"], e.get("ts"), e["type"], e["event_id"],
                     e.get("payload")) for e in rows[:page]]
        if "MATCH (e:GraphEvent) " \
                "RETURN e.seq, e.ts, e.type, e.event_id, e.payload" in sql:
            # the cutover tool's FIRST page (no cursor yet)
            rows = sorted(self.events, key=lambda e: (e["seq"], e["event_id"]))
            return [(e["seq"], e.get("ts"), e["type"], e["event_id"],
                     e.get("payload")) for e in rows[:params["limit"]]]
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

    #: ⛔ A HOOK, NOT A `monkeypatch.setattr(graph, "query", …)` IN A TEST. The
    #: privatisation ratchet (`tools/sdk_privatise.py --check`) reds on any ADDED
    #: untyped `.query(`/string-`"query"` receiver, and a test double cannot be
    #: typed — so the double exposes the WINDOW as a seam a subclass overrides
    #: instead, which patches nothing and reads no attribute.
    def before_delete(self) -> None:
        """Called immediately before the strip's first delete statement."""

    def query(self, cypher, params=None, timeout=None):
        self.queries.append(cypher)
        if cypher.lstrip().startswith("CREATE (e:GraphEvent"):
            self.created_graph_events += 1
            self.events.append({"seq": params["seq"], "event_id": params["event_id"],
                                "type": params["type"], "ts": params["ts"],
                                "payload": params["payload"]})
            return _Rows([])
        if "DETACH DELETE e RETURN count(*)" in cypher:
            self.before_delete()
            # the strip's delete. `:GraphEventMeta` is a different label and is NOT
            # in `events`, so "never touched" is a property of the double too, not
            # only of the statement.
            if "event_id IN $ids" in cypher:
                wanted = set(params["ids"])
                keep = [e for e in self.events if e["event_id"] not in wanted]
                removed = len(self.events) - len(keep)
                self.events = keep
                return _Rows([(removed,)])
            batch = int(params["batch"])
            taken, self.events = self.events[:batch], self.events[batch:]
            return _Rows([(len(taken),)])
        return _Rows(self._rows(cypher, params))

    ro_query = query


def _proj(graph: _Graph | None = None, name: str = "cutover-graph"):
    fake = graph or _Graph()
    fake.name = name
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


# ═══════════════════════════════════════════════════════════════════════════
# #15857 — the RUNTIME COVERAGE GATE (`#13094` PR 2)
#
# One test per behaviour, at the coarsest grain that still fails when the
# behaviour is removed (AGENTS.md's test ruling: the code IS the design).
# ═══════════════════════════════════════════════════════════════════════════

ORG = "org-13094"
GRAPH_ID = "graph-13094"


def _seed(store, graph, graph_rows, record_rows):
    """Point both doubles at one population pair.

    ``graph_rows`` / ``record_rows`` are ``(seq, event_id, type)`` triples. The
    graph's rows carry the same `ts` and an empty payload: `compare()` decides on
    `seq`/`event_id`/`type` only.
    """
    graph.events = [{"seq": seq, "event_id": eid, "type": type_, "ts": TS,
                     "payload": "{}"} for seq, eid, type_ in graph_rows]
    store.rows[(ORG, GRAPH_ID)] = [
        {"seq": seq, "ts": TS, "type": type_, "event_id": eid, "payload": {}}
        for seq, eid, type_ in record_rows]
    er.reset_coverage_cache()
    er.reset_coverage_refusals()


def _payload_triple(seq):
    return (seq, f"ev-{seq}", "PointAdded")

def _peer_claim(key: tuple, *, age: float = 0.0) -> int:
    """Take a FELLOW caller's in-flight census claim on ``key``, as the code does.

    Goes through the real `_claim_census` so the test cannot drift from the claim's
    own shape; ``age`` back-dates it to simulate a lease that lapsed without ever
    releasing (a killed walk), which is the state the lease exists for.

    Returned token is what a release must match — a superseded walker's release must
    NOT free the current owner's slot (`#15857` review round 7).
    """
    token = er._claim_census(key)
    assert token is not None, "the key was already claimed"
    if age:
        with er._COVERAGE_LOCK:
            er._COVERAGE_INFLIGHT[key] = (time.monotonic() - age, token)
    return token


# ── 1. the gate: short record → every record reader refuses; backfill heals ──
def test_record_read_and_record_only_refuse_when_record_is_short_and_self_heal_after_backfill(
        store, monkeypatch):
    """The product question: can a rung selected over an UNCOVERED record serve?

    Five behaviours, and each would be a silent wrong answer without the gate —
    not an error, a SHORT PAGE. (1) the `mirror` rung keeps serving the graph
    through the same shortfall, which is the `#9208` falsification made
    executable: latching `mirrors_to_record()` would 503 a healthy rung. (2) On
    `record_read` every serving reader refuses. (3) The detector is the CENSUS,
    not the process-local deficit map. (4) A retention-MASKED hole is refused
    even though it is invisible to a count/`max_seq` check. (5) Backfilling heals
    it with NO restart, inside the TTL.
    """
    graph = _Graph()
    proj = _proj(graph)
    _seed(store, graph, [_payload_triple(1), _payload_triple(2), _payload_triple(3)],
          [_payload_triple(1), _payload_triple(2)])

    # 1. `mirror` still serves the graph — the record's shortfall is not its business
    monkeypatch.setenv(er.MODE_ENV, er.MODE_MIRROR)
    assert event_store.degraded(proj) is None, (
        "a short record must not latch #9208 on the mirror rung — that latch is "
        "the rejected proposal: it would 503 a graph-honest tenant because a COPY "
        "of its feed is broken")
    assert [r["event_id"] for r in event_store.read_after(proj, 0)] == \
        ["ev-1", "ev-2", "ev-3"]

    # 2. flip to record_read: EVERY serving record reader refuses, as a 503-able
    monkeypatch.setenv(er.MODE_ENV, er.MODE_RECORD_READ)
    er.reset_coverage_cache()
    with pytest.raises(event_store.RecordCoverageRefused) as refused:
        event_store.read_after(proj, 0)
    assert isinstance(refused.value, event_store.ChangeFeedDegraded), (
        "the refusal must be a ChangeFeedDegraded so /v1/events answers 503 with "
        "the diagnosis rather than a bare 500")
    assert "ev-3" not in str(refused.value)  # a count, never a row's identity
    for door in (
        lambda: event_store.latest_for_node(proj, "PointAdded", "p-1"),
        lambda: choice_sets.read_journal(proj),
    ):
        with pytest.raises(event_store.RecordCoverageRefused):
            door()
    # the webhook HEAD is the fifth door, and it reaches the record only as a
    # FALLBACK: a healthy `:GraphEventMeta` counter answers from the graph (it is
    # the allocator's own `last_seq`, authoritative on every rung), so the gate is
    # not on that path — correctly. The record arm is what needs the gate, and it
    # is reached when the counter is absent or not a position.
    graph.meta_last_seq = None
    with pytest.raises(event_store.RecordCoverageRefused):
        webhook_delivery.event_head_seq(proj.g, tenant=(ORG, GRAPH_ID))
    graph.meta_last_seq = 3
    from tortoise import hosted_api

    monkeypatch.setattr(hosted_api, "_make_sdk",
                        lambda **kw: SimpleNamespace(_get_proj=lambda: proj,
                                                     close=lambda: None))
    with pytest.raises(event_store.RecordCoverageRefused):
        hosted_api._export_graph_snapshot("cutover-graph")

    # 3. the CENSUS is the detector, not the deficit map: a restart clears the
    #    deficits and the tenant is STILL uncovered
    er.clear_deficits()
    er.reset_coverage_cache()
    with pytest.raises(event_store.RecordCoverageRefused):
        event_store.read_after(proj, 0)

    # 4. a RETENTION-MASKED hole: equal count (4), equal max_seq (5), one gap
    _seed(store, graph,
          [_payload_triple(2), _payload_triple(3), _payload_triple(4),
           _payload_triple(5)],
          [_payload_triple(1), _payload_triple(2), _payload_triple(4),
           _payload_triple(5)])
    with pytest.raises(event_store.RecordCoverageRefused):
        event_store.read_after(proj, 0)
    # ⛔ ASSERT THE JUDGEMENT THE GATE REACHED, NOT THE SENTENCE (`#15857` review,
    # P2 + note). The 503 body is operator-facing prose, so pinning its wording reds a
    # legitimate rewording with the behaviour intact — and asserting a hand-built
    # `compare()` pair would be decoupled from the path this test justifies. So ask
    # the GATE: equal COUNT (4) and equal `max_seq` (5), and still one `event_id` the
    # graph holds and the record does not, refused. `force=True` re-measures instead
    # of returning the refusal the door above cached.
    masked_gate = er.verify_record_coverage(proj, force=True)
    assert (masked_gate.verified, masked_gate.verdict,
            masked_gate.missing_event_ids, masked_gate.reordered_event_ids,
            masked_gate.graph_rows, masked_gate.record_rows) == (
        False, er.SHORT, 1, 0, 4, 4), (
        "the masked hole must be seen as a MISSING id — a count/max_seq gate would "
        f"certify this population as covered: {masked_gate}")

    # 5. backfill ev-3 → cached refusal still refuses within TTL, then self-heals
    #    once COVERAGE_TTL_SECONDS expires with NO worker restart
    _seed(store, graph, [_payload_triple(1), _payload_triple(2), _payload_triple(3)],
          [_payload_triple(1), _payload_triple(2)])
    with pytest.raises(event_store.RecordCoverageRefused):
        event_store.read_after(proj, 0)
    # Populate ev-3 while the cached refusal is still fresh — still refused within TTL
    store.rows[(ORG, GRAPH_ID)].append(
        {"seq": 3, "ts": TS, "type": "PointAdded", "event_id": "ev-3",
         "payload": {}})
    with pytest.raises(event_store.RecordCoverageRefused):
        event_store.read_after(proj, 0)
    # Expire the refusal TTL → next read re-measures and serves all 3 with NO restart
    monkeypatch.setattr(er, "COVERAGE_TTL_SECONDS", 0.0)
    assert [r["event_id"] for r in event_store.read_after(proj, 0)] == \
        ["ev-1", "ev-2", "ev-3"]


# ── 2. the four verified edge cases the naive gate gets wrong ──────────────
def test_coverage_gate_accepts_post_strip_empty_graph_fresh_tenant_and_retention_purged_superset(
        store, monkeypatch):
    """Each arm is a population where a literal `verdict == COVERED` check is WRONG.

    * a fresh tenant and a post-strip `record_only` one both have ZERO graph rows,
      and `compare([], rows)` answers `no_verdict` — a literal check would 503
      both FOREVER (the permanent-503 bug). The O(1) `count(e)` fast path is what
      keeps those at ZERO Postgres round trips.
    * with an in-process DEFICIT recorded, the same ZERO must REFUSE: a mirror
      hole that a strip then emptied the graph over is the silent short page.
    * a retention-purged graph is a legitimate SUBSET of the append-only record
      (`record_only_reading`), and accepting it does not soften the detector.
    """
    graph = _Graph()
    proj = _proj(graph)

    # fresh tenant: 0 graph rows, 0 record rows — and NO record statement at all
    _seed(store, graph, [], [])
    store.statements.clear()
    verdict = er.require_record_coverage(proj)
    assert verdict.verified and verdict.verdict == er.COVERAGE_GRAPH_EMPTY
    assert not [s for s in store.statements
                if "public.graph_event" in s[0].lower()], (
        "the graph_empty fast path must not open the record: 0 Postgres round "
        f"trips per poll, got {[s[0] for s in store.statements]}")

    # post-strip `record_only`: 0 graph rows, 3 record rows
    _seed(store, graph, [],
          [_payload_triple(1), _payload_triple(2), _payload_triple(3)])
    assert er.require_record_coverage(proj).verified, (
        "a post-strip box has nothing left to cover — refusing it here would 503 "
        "every poll on it forever")

    # …but a ZERO graph WITH an in-process deficit REFUSES (the deficit is what
    # invalidates the cached pass, so no explicit reset is needed)
    er._record_deficit("cutover-graph", "connect", "PointAdded", "ev-9",
                       "record unreachable")
    with pytest.raises(event_store.RecordCoverageRefused):
        er.require_record_coverage(proj)
    er.clear_deficits()

    # retention-purged superset: every graph row present, two extra record rows
    _seed(store, graph, [_payload_triple(3), _payload_triple(4)],
          [_payload_triple(1), _payload_triple(2), _payload_triple(3),
           _payload_triple(4)])
    verdict = er.require_record_coverage(proj)
    assert verdict.verified and verdict.verdict == er.SHORT, (
        "the retention reading is `short` + `record_only_reading`, and it must "
        "PASS — backfilling a purge would write rows the purge removed")
    assert verdict.extra_event_ids == 2


# ── 3. the cache is O(1) once verified, and a refusal invalidates it ───────
def test_coverage_cache_is_o1_after_verification_and_invalidates_on_mirror_refusal(
        store, monkeypatch):
    """A census per poll would put two whole-feed walks on the serving path.

    The verified verdict is reused between censuses (bounded by the window and by
    the invalidation below), and the ONE WRITE-SIDE event that can falsify it at
    the source — a refused mirror write — clears it immediately, so a new hole
    cannot hide behind a pass taken before it. (The other falsifier, the graph
    growing without a mirror, is what `COVERAGE_VERIFIED_TTL_SECONDS` bounds —
    pinned by `test_a_verified_verdict_is_re_measured_after_its_window`; the
    `graph_empty` arm has the shorter TTL, pinned by
    `test_a_graph_empty_pass_expires_so_a_graph_that_gains_rows_is_re_measured`.)
    """
    graph = _Graph()
    proj = _proj(graph)
    _seed(store, graph, [_payload_triple(1), _payload_triple(2)],
          [_payload_triple(1), _payload_triple(2)])
    er.require_record_coverage(proj)

    store.statements.clear()
    graph.queries.clear()
    for _ in range(3):
        er.require_record_coverage(proj)
    assert not [s for s in store.statements if "public.graph_event" in s[0].lower()], (
        "a verified tenant must take NO record statement on the serving path")
    assert not [q for q in graph.queries if "RETURN count(e)" in q], (
        "a verified tenant must take NO graph count on the serving path")

    # a refused mirror write invalidates IMMEDIATELY — the next read re-measures
    graph.queries.clear()
    er._record_deficit("cutover-graph", "connect", "PointAdded", "ev-9", "boom")
    er.require_record_coverage(proj)
    assert [q for q in graph.queries if "RETURN count(e)" in q], (
        "a new deficit must invalidate the verification: otherwise the hole it "
        "records is served through until `COVERAGE_VERIFIED_TTL_SECONDS` elapses")
    er.clear_deficits()

    # ⛔ AN UNCACHEABLE HANDLE IS MEASURED, NEVER CACHED (#15857 review, P2).
    # `coverage_store_key` answers `None` for a raw graph handle (`proj=None`)
    # that cannot name its STORE, and `None` must mean "do not cache".
    er.reset_coverage_cache()
    graph.client = None
    graph.queries.clear()
    er.require_record_coverage(graph=graph, tenant=(ORG, GRAPH_ID))
    counts_after_first = len([q for q in graph.queries if "RETURN count(e)" in q])
    assert counts_after_first >= 1
    assert not er._COVERAGE, "an unnameable raw graph handle must never populate _COVERAGE"
    er.require_record_coverage(graph=graph, tenant=(ORG, GRAPH_ID))
    counts_after_second = len([q for q in graph.queries if "RETURN count(e)" in q])
    assert counts_after_second == counts_after_first * 2, (
        "an unnameable store must be re-measured on every call: a cached verdict "
        "keyed on the handle cannot be shared safely, because one `id()` may be "
        "reused by a different store after a GC")

    # ⛔ CONCURRENT TTL EXPIRY TOCTOU: if a peer claims the refresh right between
    # `_cached_coverage` and `_claim_census`, losing the claim re-checks the cache
    # and serves the stale verified verdict instead of raising a spurious 503.
    er.reset_coverage_cache()
    er.require_record_coverage(proj)
    key = next(iter(er._COVERAGE))
    checked_at, prev_verdict = er._COVERAGE[key]
    er._COVERAGE[key] = (checked_at - er.COVERAGE_VERIFIED_TTL_SECONDS - 1.0, prev_verdict)
    orig_claim = er._claim_census
    def _peer_wins_claim(k):
        if k == key:
            orig_claim(k)  # simulate Thread A taking the in-flight claim first
            return None    # Thread B loses the claim race
        return orig_claim(k)
    monkeypatch.setattr(er, "_claim_census", _peer_wins_claim)
    res = er.require_record_coverage(proj)
    assert res.verified, f"concurrent TTL-expiry loser must reuse stale verified verdict, got {res}"


# ── 4. /health reports the gate's state without leaking a tenant name ──────
def test_health_reports_mirror_deficits_and_coverage_refusals_without_leaking_graph_names(
        store, monkeypatch):
    """The gate is process memory, so without this block it is invisible from
    outside — the same reason the `#9208` stages are published. ⛔ It is NOT
    folded into `status` (a health route must not restart-loop a worker over one
    tenant), and it carries COUNTS: this route is unauthenticated, and tenant
    graph names are not ours to publish.
    """
    from tortoise import hosted_api

    graph = _Graph()
    proj = _proj(graph, name="secret-tenant-graph")
    _seed(store, graph, [_payload_triple(1), _payload_triple(2)],
          [_payload_triple(1)])
    er._record_deficit("secret-tenant-graph", "connect", "PointAdded", "ev-9", "x")
    with pytest.raises(event_store.RecordCoverageRefused):
        er.require_record_coverage(proj)

    health = hosted_api._change_feed_health()
    assert health["mode"] == er.MODE_RECORD_ONLY
    assert health["mirror_deficits"] == 1
    assert health["coverage_refusals"]["total"] >= 1
    assert health["coverage_refusals"]["reasons"], (
        "the reasons are what tell an operator WHICH refusal this is — a total "
        "alone cannot distinguish a short record from an unreadable census")
    assert health["degraded"] is False, (
        "a coverage refusal is a RE-MEASURABLE verdict, not the #9208 latch: "
        "publishing it as `degraded` would make a 30-second self-healing "
        "condition look permanent")
    assert "secret-tenant-graph" not in json.dumps(health), (
        "/health is unauthenticated — a tenant graph name must not reach it")
    # ⛔ EVERY RETURN CARRIES THE THREE KEYS (#15857 review, P2): the latch read
    # happens AFTER them, so the error path cannot `KeyError` a monitor indexing
    # `coverage_refusals` on exactly the degraded path it is reading.
    from tortoise import event_store as _es
    real = _es.degraded_graphs
    monkeypatch.setattr(_es, "degraded_graphs",
                        lambda: (_ for _ in ()).throw(RuntimeError("store down")))
    try:
        broken = hosted_api._change_feed_health()
    finally:
        monkeypatch.setattr(_es, "degraded_graphs", real)
    assert set(broken) == set(health), (
        f"the error return drops {sorted(set(health) - set(broken))} — a monitor "
        "reading a documented key gets a `KeyError` on the degraded path")
    er.clear_deficits()


# ── 5. the operator instrument: verify / backfill / strip ─────────────────
class _CutoverDB:
    """The `db` handle `tools/graphevent_cutover` uses: GRAPH.LIST + select_graph."""

    def __init__(self, graph, names=("cutover-graph",)):
        self._graph = graph
        self.names = list(names)
        self.connection = SimpleNamespace(
            execute_command=lambda *a, **kw: list(self.names))

    def select_graph(self, name):
        assert name in self.names, f"the double does not hold {name!r}"
        return self._graph


def _cutover_module(monkeypatch, store, graph):
    """Load the CLI with both connections swapped for the doubles."""
    from tools import graphevent_cutover as cutover

    monkeypatch.setattr(cutover, "_graph_connection",
                        lambda uri: _CutoverDB(graph))
    monkeypatch.setattr(cutover, "_record_connection",
                        lambda dsn, org: store)
    return cutover


def test_graphevent_cutover_cli_refuses_short_strip_and_completes_backfill_then_strip(
        store, monkeypatch, tmp_path):
    """The operator's whole path, in the order it is run — and every refusal is
    exit 2 with ZERO writes.

    `verify` is a produced verdict (1 = short). `backfill` previews by default and
    writes `(seq, ts, type, event_id, payload)` with the record's own ON CONFLICT
    insert. `strip` is digest-bound, refuses a non-`record_only` rung, a stale
    digest, an edited plan and a live shortfall, then deletes `:GraphEvent` and
    leaves `:GraphEventMeta` alone.
    """
    graph = _Graph(meta_last_seq=3, meta_first_seq=1)
    _seed(store, graph, [_payload_triple(1), _payload_triple(2), _payload_triple(3)],
          [_payload_triple(1), _payload_triple(2)])
    cutover = _cutover_module(monkeypatch, store, graph)
    common = ["--graph-uri", "redis://127.0.0.1:6379", "--graph", "cutover-graph",
              "--record-dsn", "postgresql://u:p@127.0.0.1:5432/record",
              "--org-id", ORG, "--graph-id", GRAPH_ID]

    # verify: a PRODUCED short verdict is exit 1, never 2
    assert cutover.main(["verify", *common]) == 1

    # backfill preview: nothing is written, exit 0
    store.statements.clear()
    assert cutover.main(["backfill", *common]) == 0
    assert not [s for s in store.statements if s[0].lstrip().upper().startswith(
        "INSERT INTO PUBLIC.GRAPH_EVENT")]
    assert len(store.rows[(ORG, GRAPH_ID)]) == 2

    # backfill --execute: the missing row lands, and verify then says covered
    assert cutover.main(["backfill", "--execute", *common]) == 0
    assert [r["event_id"] for r in store.rows[(ORG, GRAPH_ID)]] == \
        ["ev-1", "ev-2", "ev-3"]
    assert cutover.main(["verify", *common]) == 0

    # …and the SAME census carrying a record-only extra row is the RETENTION
    # reading: `backfill`'s post-write census must accept it too (`#15857` review,
    # blocking) — the ordinary state of an established tenant, whose graph has
    # been trimmed by `purge_overflow` while the record kept every row.
    covered_rows = list(store.rows[(ORG, GRAPH_ID)])
    store.rows[(ORG, GRAPH_ID)] = [
        *covered_rows,
        {"seq": 4, "ts": TS, "type": "PointAdded", "event_id": "ev-4",
         "payload": {}}]
    er.reset_coverage_cache()
    assert cutover.main(["backfill", "--execute", *common]) == 0, (
        "a purge-matured tenant must not be reported as a failed backfill")
    store.rows[(ORG, GRAPH_ID)] = covered_rows
    er.reset_coverage_cache()

    # ── strip: --plan, then --execute under its refusals ──
    plan_path = str(tmp_path / "plan.json")
    assert cutover.main(["strip", "--plan", plan_path, *common]) == 0
    plan = json.loads(Path(plan_path).read_text())
    digest = plan["digest"]
    assert plan["nodes"] == ["1:ev-1", "2:ev-2", "3:ev-3"]

    def _execute_strip(token):
        graph.queries.clear()
        cutover.main(["strip", "--execute", "--plan", plan_path,
                      "--confirm-plan-digest", token, *common])
        return [q for q in graph.queries if "DETACH DELETE e" in q]

    # (a) not `record_only` → refuse, zero deletes
    monkeypatch.setenv(er.MODE_ENV, er.MODE_RECORD_READ)
    er.reset_coverage_cache()
    assert not _execute_strip(digest), (
        "the strip must refuse on record_read — the graph is still a WRITE home "
        "there, so a strip would delete rows the writer re-creates and the "
        "readers still consult")
    assert len(graph.events) == 3

    # (b) a wrong token → refuse, zero deletes
    monkeypatch.setenv(er.MODE_ENV, er.MODE_RECORD_ONLY)
    er.reset_coverage_cache()
    assert not _execute_strip("0" * 64)
    assert len(graph.events) == 3

    # (c) an edited plan → refuse (its own recorded digest disagrees)
    edited = str(tmp_path / "edited.json")
    plan["nodes"] = plan["nodes"][:1]
    Path(edited).write_text(json.dumps(plan))
    assert cutover.main(["strip", "--execute", "--plan", edited,
                         "--confirm-plan-digest", digest, *common]) == 2
    assert len(graph.events) == 3

    # (d) a LIVE shortfall → refuse, even with a valid plan and rung
    store.rows[(ORG, GRAPH_ID)] = [
        {"seq": 1, "ts": TS, "type": "PointAdded", "event_id": "ev-1",
         "payload": {}}]
    er.reset_coverage_cache()
    assert not _execute_strip(digest), (
        "falsifier (a): the census is taken SAME-PROCESS, at the moment of the "
        "strip — a plan that was covered when it was printed is not coverage now")
    assert len(graph.events) == 3

    # (e) covered again → the strip runs, and :GraphEventMeta survives
    _seed(store, graph, [_payload_triple(1), _payload_triple(2),
                         _payload_triple(3)],
          [_payload_triple(1), _payload_triple(2), _payload_triple(3)])
    assert cutover.main(["strip", "--plan", plan_path, *common]) == 0
    digest = json.loads(Path(plan_path).read_text())["digest"]
    assert cutover.main(["strip", "--execute", "--plan", plan_path,
                         "--confirm-plan-digest", digest, *common]) == 0
    assert graph.events == [], "every `:GraphEvent` node must be gone"
    assert (graph.meta_last_seq, graph.meta_first_seq) == (3, 1), (
        "`:GraphEventMeta` must NEVER be touched (#12894): the allocator's "
        "last_seq/first_seq are not part of the feed, and deleting them would "
        "re-mint `seq`s existing subscribers hold as cursors")


# ── 6. review-cycle findings: the retry, the type arm, the two write guards ─
def test_a_no_verdict_census_refuses_the_strip_instead_of_crashing(store, monkeypatch,
                                                                   tmp_path):
    """A tenant with NOTHING to cover is refused by name, never crashed.

    `#15857` review round 6, P1: `compare()` published `reordered_event_ids` only
    on its full path, so every EARLY return left the key ABSENT — and the strip's
    refusal reads it. An already-stripped or mis-addressed tenant (the empty-graph
    arm, where a re-run or a wrong `--graph-id` lands) therefore raised `KeyError`
    instead of naming the reason, and `main()` then reported *"a store could not be
    read"* about two stores it had read perfectly.

    The behaviour asserted is the operator's: every no-verdict shape publishes the
    key, and the strip exits 2 with ZERO deletes on such a tenant.
    """
    # Both early-return arms, not just the one this test drives: the whole class
    # (empty graph, empty record, unreadable total, unorderable seq) was reachable.
    empty_graph = er.compare([], [], graph_total=0)
    empty_record = er.compare(
        [{"seq": 1, "event_id": "ev-1", "type": "PointAdded", "ts": TS}], [])
    for census in (empty_graph, empty_record):
        assert census["verdict"] == er.NO_VERDICT
        assert census["reordered_event_ids"] == 0, (
            "a no-verdict census has no reorder EVIDENCE, and 0 states that "
            "absence rather than omitting the key for a consumer to trip over")

    graph = _Graph(meta_last_seq=0, meta_first_seq=0)
    _seed(store, graph, [], [])
    cutover = _cutover_module(monkeypatch, store, graph)
    common = ["--graph-uri", "redis://127.0.0.1:6379", "--graph", "cutover-graph",
              "--record-dsn", "postgresql://u:p@127.0.0.1:5432/record",
              "--org-id", ORG, "--graph-id", GRAPH_ID]
    monkeypatch.setenv(er.MODE_ENV, er.MODE_RECORD_ONLY)
    er.reset_coverage_cache()

    plan_path = str(tmp_path / "plan.json")
    assert cutover.main(["strip", "--plan", plan_path, *common]) == 0
    token = json.loads(Path(plan_path).read_text())["digest"]
    graph.queries.clear()
    assert cutover.main(["strip", "--execute", "--plan", plan_path,
                         "--confirm-plan-digest", token, *common]) == 2, (
        "an empty graph proves nothing about coverage, so the strip must REFUSE — "
        "exit 2 with a named reason, never a KeyError")
    assert not [q for q in graph.queries if "DETACH DELETE e" in q]


def test_the_live_write_race_is_retried_once_and_a_mid_feed_gap_is_not(store, monkeypatch):
    """The tail-only retry, EXECUTED (`#15857` review, non-blocking note).

    `append_event` writes the graph row and mirrors it immediately after, so a
    census taken between the two sees the graph one row ahead. That gap is at the
    TAIL and arrives; a gap ANYWHERE lower is a real hole and is never retried
    into a pass.
    """
    graph = _Graph()
    proj = _proj(graph)
    _seed(store, graph, [_payload_triple(1), _payload_triple(2), _payload_triple(3)],
          [_payload_triple(1), _payload_triple(2)])
    real = er.record_coverage_rows_iter
    calls: list[int] = []

    def racing(conn, **kw):
        calls.append(1)
        if len(calls) == 2:
            # the mirror write lands between the two attempts
            store.rows[(ORG, GRAPH_ID)].append(
                {"seq": 3, "ts": TS, "type": "PointAdded", "event_id": "ev-3",
                 "payload": {}})
        yield from real(conn, **kw)

    monkeypatch.setattr(er, "record_coverage_rows_iter", racing)
    verdict = er.require_record_coverage(proj)
    assert verdict.verified and len(calls) == 2, (
        f"the tail-only race must be retried and then pass; got {verdict} "
        f"after {len(calls)} attempt(s)")

    # a gap in the MIDDLE is not a race: ONE attempt, then refused. The gap has to
    # be BELOW `graph_max - 1` to be outside the tail tolerance at all.
    er.reset_coverage_cache()
    _seed(store, graph, [_payload_triple(1), _payload_triple(2),
                         _payload_triple(3), _payload_triple(4),
                         _payload_triple(5)],
          [_payload_triple(1), _payload_triple(2), _payload_triple(4),
           _payload_triple(5)])
    calls.clear()
    monkeypatch.setattr(
        er, "record_coverage_rows_iter",
        lambda conn, **kw: (calls.append(1) or real(conn, **kw)))
    with pytest.raises(event_store.RecordCoverageRefused):
        er.require_record_coverage(proj)
    assert len(calls) == 1, (
        "a mid-feed gap must NOT be retried: a shortfall that is not at the tail is "
        "a hole, and retrying it would only delay the refusal")


def test_the_retention_arm_refuses_a_record_row_carrying_a_DIFFERENT_type(
        store, monkeypatch):
    """`short + record_only_reading` is not enough on its own (#15857 review, F4).

    `compare()` checks that the graph's types are each PRESENT in the record; it
    never checks that one `event_id` carries the SAME type in both populations. So
    without this conjunct a record row re-typed in place passes the gate, and a
    type-filtered read (`read_after(types=…)`) then serves the WRONG row while
    `latest_for_node(<that type>)` answers "never changed".

    ⛔ AND THE SAME HOLES ON THE `covered` ARM (#15857 review, P1): a population
    whose two rows SWAPPED types has equal counts, equal per-type counts, equal
    `event_id`s and equal `seq`s — so `compare()` says `covered` and a literal
    `verdict == covered` check certifies it. Both arms are asserted here because
    they are one behaviour ("the record may not re-type an event") reached through
    two verdicts, and the second is the one the earlier cut missed.
    """
    graph = _Graph()
    proj = _proj(graph)
    # (a) the retention arm: a re-typed row beside a record-only extra
    _seed(store, graph, [(1, "ev-1", "PointAdded"), (2, "ev-2", "PointAdded")],
          [(1, "ev-1", "PointAdded"), (2, "ev-2", "OperatorAdded"),
           (3, "ev-3", "OperatorAdded")])
    # ⛔ ASSERTED AS THE JUDGEMENT, NOT AS THE WORDING (#15857 review, P2): the
    # refusal's sentence lives in the 503 body, and pinning its text reds a
    # legitimate rewording with the behaviour intact. `record_covers` is the
    # predicate both the gate and the cutover tool answer to.
    with pytest.raises(event_store.RecordCoverageRefused):
        er.require_record_coverage(proj)

    # (b) the `covered` arm: a same-size population whose two types are SWAPPED.
    # Equal counts, equal per-type counts, equal ids, equal seqs — `compare()`
    # answers `covered`, and ONLY `type_mismatched` says otherwise.
    er.reset_coverage_cache()
    _seed(store, graph, [(1, "ev-1", "PointAdded"), (2, "ev-2", "OperatorAdded")],
          [(1, "ev-1", "OperatorAdded"), (2, "ev-2", "PointAdded")])
    with pytest.raises(event_store.RecordCoverageRefused):
        er.require_record_coverage(proj)
    # …and the refusals come from the TYPE arm, not from some other refusal that
    # happens to fire here: the census says `covered` and the predicate says no.
    swapped = er.compare(
        [{"seq": 1, "event_id": "ev-1", "type": "PointAdded"},
         {"seq": 2, "event_id": "ev-2", "type": "OperatorAdded"}],
        [{"seq": 1, "event_id": "ev-1", "type": "OperatorAdded"},
         {"seq": 2, "event_id": "ev-2", "type": "PointAdded"}])
    assert swapped["verdict"] == er.COVERED, swapped
    assert swapped["type_mismatched"] == 2 and not er.record_covers(swapped)

    # ⛔ AND THE TOOL'S EXIT CONTRACT ON BOTH ARMS (`#15857` review, blocking):
    # `verify` exits 0 on the RETENTION reading the gate accepts, and exits **1**
    # on this produced negative — never the exit-2 "NO VERDICT was produced" arm,
    # whose message is false here (stdout carries the verdict) and which an
    # operator or a `verify || backfill` wire reads as an infrastructure retry.
    # The type-swap shape is the one that used to fall through: it is `covered`,
    # and the verb only tested for `short`.
    cutover = _cutover_module(monkeypatch, store, graph)
    common = ["--graph-uri", "redis://127.0.0.1:6379", "--graph", "cutover-graph",
              "--record-dsn", "postgresql://u:p@127.0.0.1:5432/record",
              "--org-id", ORG, "--graph-id", GRAPH_ID]
    assert cutover.main(["verify", *common]) == 1, (
        "the swapped population is a PRODUCED negative: exit 1, not 2")

    er.reset_coverage_cache()
    _seed(store, graph, [(1, "ev-1", "PointAdded")],
          [(1, "ev-1", "PointAdded"), (2, "ev-2", "OperatorAdded")])
    assert cutover.main(["verify", *common]) == 0, (
        "the record-only extra row is the retention reading — every graph row is "
        "present at its own seq, so the tool accepts what the gate serves")


def test_the_coverage_gate_can_measure_any_population_the_store_permits(store):
    """The census bound must never sit BELOW the store's own retention cap.

    `#15857` review, P1: the bound was a flat 250 000 while `sdk.py`'s
    `purge_overflow(proj, max_events=int(TORTOISE_EVENT_MAX_PER_TEAM))` defaults the
    cap to 500 000 — so every tenant in the 250k–500k band was refused FOREVER
    (503 on the feed) and the remedy the refusal named (`graphevent_cutover verify`)
    inherited the same bound and answered `NO VERDICT`. One number governs both now.
    """
    cap_env = event_store._EVENT_CAP_ENV
    for cap in (500_000, 1_200_000):
        assert event_store.coverage_max_rows({cap_env: str(cap)}) >= cap, (
            f"a {cap}-event tenant is permitted by the store's own cap, so the "
            "census must be able to walk it")
    # the floor still applies where the store's cap is smaller …
    assert event_store.coverage_max_rows(
        {cap_env: "10"}) == event_store.COVERAGE_MAX_ROWS_FLOOR
    # … and an unreadable cap must not become a bound of ZERO, which would refuse
    # every tenant alive
    assert event_store.coverage_max_rows(
        {cap_env: "not-a-number"}) >= event_store.COVERAGE_MAX_ROWS_FLOOR


def test_a_graph_empty_pass_expires_so_a_graph_that_gains_rows_is_re_measured(
        store, monkeypatch):
    """`graph_empty` may not be cached stickily (`#15857` review, P1).

    "the graph holds no `:GraphEvent` rows" is a statement about a population that
    can GROW — `record_read` still writes the graph, and a box on the `graph` rung
    during a staged rollout writes it with no mirror at all. Cached as a verified
    pass, it certifies "nothing to cover" over a record that has meanwhile fallen
    behind, with no refused write anywhere to invalidate it: the silent short page
    this gate exists to refuse, delivered by a verdict the process never re-took.
    """
    graph = _Graph()
    proj = _proj(graph)
    _seed(store, graph, [], [])
    assert er.require_record_coverage(proj).verdict == er.COVERAGE_GRAPH_EMPTY

    # a peer writer fills the graph; the record does not have the row
    graph.events = [{"seq": 1, "event_id": "ev-1", "type": "PointAdded", "ts": TS,
                     "payload": "{}"}]
    monkeypatch.setattr(er, "COVERAGE_TTL_SECONDS", -1.0)   # the empty arm expires
    with pytest.raises(event_store.RecordCoverageRefused):
        er.require_record_coverage(proj)


def test_a_census_straddling_an_invalidation_is_never_cached(store, monkeypatch):
    """A pass measured ACROSS a refused mirror write must not be written back.

    `#15857` review, P2: the walk takes long enough for a peer thread's refusal to
    invalidate the key, and storing unconditionally afterwards puts the STALE PASS
    back — a verified pass is re-measured only when its window
    (`COVERAGE_VERIFIED_TTL_SECONDS`) elapses — so one interleaving serves the new
    hole for that whole window with nothing else to catch it.
    """
    graph = _Graph()
    proj = _proj(graph)
    _seed(store, graph, [_payload_triple(1), _payload_triple(2)],
          [_payload_triple(1), _payload_triple(2)])
    real = er.record_coverage_rows_iter

    def racing(conn, **kw):
        er.reset_coverage_cache()      # the peer's invalidation lands mid-walk
        yield from real(conn, **kw)

    monkeypatch.setattr(er, "record_coverage_rows_iter", racing)
    assert er.require_record_coverage(proj).verified
    monkeypatch.setattr(er, "record_coverage_rows_iter", real)

    # the record is short NOW; a written-back stale pass would serve it
    store.rows[(ORG, GRAPH_ID)] = store.rows[(ORG, GRAPH_ID)][:1]
    with pytest.raises(event_store.RecordCoverageRefused):
        er.require_record_coverage(proj)


def test_graphevent_cutover_refuses_a_fractional_seq_and_deletes_only_the_plans_ids(
        store, monkeypatch, tmp_path):
    """The two write guards the review found missing (#15857 review, F5 + F6).

    `event_record._write_event` FLOORS `int(seq)`, so a fractional graph `seq`
    copied by `backfill` would land at a coordinate the graph does not have —
    permanently, since the record is append-only with `ON CONFLICT DO NOTHING`.
    And a strip that deletes by LABEL deletes whatever the label holds when the
    loop runs, including a row written after the plan was approved.
    """
    inject = {"seq": 9, "event_id": "ev-intruder", "type": "PointAdded", "ts": TS,
              "payload": "{}"}

    class _IntruderGraph(_Graph):
        """`_Graph` that lands a row between the digest check and the first delete."""

        def before_delete(self) -> None:
            if inject not in self.events:
                self.events.append(inject)

    graph = _IntruderGraph()
    _proj(graph)
    cutover = _cutover_module(monkeypatch, store, graph)
    common = ["--graph-uri", "redis://127.0.0.1:6379", "--graph", "cutover-graph",
              "--record-dsn", "postgresql://u:p@127.0.0.1:5432/record",
              "--org-id", ORG, "--graph-id", GRAPH_ID]

    # (F5) a fractional `seq` refuses the WHOLE backfill, before any write
    graph.events = [
        {"seq": 1, "event_id": "ev-1", "type": "PointAdded", "ts": TS,
         "payload": "{}"},
        {"seq": 3.5, "event_id": "ev-x", "type": "PointAdded", "ts": TS,
         "payload": "{}"},
    ]
    store.rows[(ORG, GRAPH_ID)] = [
        {"seq": 1, "ts": TS, "type": "PointAdded", "event_id": "ev-1",
         "payload": {}}]
    er.reset_coverage_cache()
    store.statements.clear()
    assert cutover.main(["backfill", "--execute", *common]) == 2
    assert not [s for s in store.statements if s[0].lstrip().upper().startswith(
        "INSERT INTO PUBLIC.GRAPH_EVENT")], (
        "a refused backfill must write NOTHING — a half-backfilled tenant is worse "
        "than an un-backfilled one")
    assert len(store.rows[(ORG, GRAPH_ID)]) == 1

    # …and an UNPARSEABLE payload refuses too, before any write (`#15857` review,
    # P2): copying `{}` would write a DIFFERENT row, `compare()` never compares
    # payloads, and the strip would then delete the graph's only real copy.
    graph.events = [
        {"seq": 1, "event_id": "ev-1", "type": "PointAdded", "ts": TS,
         "payload": "{}"},
        {"seq": 2, "event_id": "ev-2", "type": "PointAdded", "ts": TS,
         "payload": "not-json"},
    ]
    er.reset_coverage_cache()
    store.statements.clear()
    assert cutover.main(["backfill", "--execute", *common]) == 2
    assert not [s for s in store.statements if s[0].lstrip().upper().startswith(
        "INSERT INTO PUBLIC.GRAPH_EVENT")], (
        "an unreadable payload must not be replaced with `{}` and written")
    assert len(store.rows[(ORG, GRAPH_ID)]) == 1

    # (F6) the strip deletes the PLAN's ids, so a row written in the window survives
    _seed(store, graph, [_payload_triple(1), _payload_triple(2)],
          [_payload_triple(1), _payload_triple(2)])
    plan_path = str(tmp_path / "plan.json")
    assert cutover.main(["strip", "--plan", plan_path, *common]) == 0
    digest = json.loads(Path(plan_path).read_text())["digest"]
    #: A concurrent writer lands a row between the digest check and the first batch —
    #: the window a label-wide delete would swallow. It arrives through the DOUBLE'S
    #: OWN hook, never by patching the handle: the privatisation ratchet reds on an
    #: added untyped `"query"` receiver, and `monkeypatch.setattr(graph, "query", …)`
    #: is exactly that.
    assert cutover.main(["strip", "--execute", "--plan", plan_path,
                         "--confirm-plan-digest", digest, *common]) == 0
    assert [e["event_id"] for e in graph.events] == ["ev-intruder"], (
        "a row that was NOT in the reviewed plan must survive the strip — deleting "
        "by label would have taken the graph's only copy of an unmirrored event")


def test_a_record_longer_than_the_census_bound_is_measured_not_refused(
        store, monkeypatch):
    """The RECORD is the longer-lived population and the census may not bound it.

    `#15857` review, P1: the record walk used to refuse above the GRAPH's own
    retention cap (`TORTOISE_EVENT_MAX_PER_TEAM`). `public.graph_event` is
    append-only and untruncated (#13084/#9025 own any cap) while the graph is trimmed,
    so a tenant whose LIFETIME events exceed the cap has `graph <= cap < record` —
    and that tenant was refused FOREVER (503 on every record reader), while the
    remedy the 503 named (`graphevent_cutover verify`) ran the same walk and answered
    `NO VERDICT`. The census streams the record and keeps only what the graph needs,
    so the record's length is COUNTED, never bounded.
    """
    graph = _Graph()
    proj = _proj(graph)
    _seed(store, graph, [_payload_triple(3), _payload_triple(4)],
          [_payload_triple(1), _payload_triple(2), _payload_triple(3),
           _payload_triple(4)])
    # the census bound still governs the GRAPH walk (2 rows, exactly at it) …
    monkeypatch.setattr(event_store, "coverage_max_rows", lambda env=None: 2)
    # … and the RECORD, twice that size, is measured rather than refused
    verdict = er.require_record_coverage(proj)
    assert verdict.verified and verdict.verdict == er.SHORT, verdict
    assert (verdict.record_rows, verdict.extra_event_ids) == (4, 2), verdict


def test_a_verified_verdict_is_re_measured_after_its_window(store, monkeypatch):
    """A verified pass may not outlive the graph's growth (`#15857` review, P1).

    Only a refused mirror write IN THIS PROCESS invalidates the cache at the
    source. A peer box on the `graph` rung appends a `:GraphEvent` row and mirrors
    NOTHING, and records no deficit anywhere — so without a bound, the
    `record_read` worker serves its pre-growth pass until the process restarts,
    advancing every subscriber's cursor past the hole. The window is what bounds it.
    """
    graph = _Graph()
    proj = _proj(graph)
    _seed(store, graph, [_payload_triple(1)], [_payload_triple(1)])
    assert er.require_record_coverage(proj).verified

    # a PEER appends to the graph without mirroring: no deficit, no invalidation
    graph.events.append({"seq": 2, "event_id": "ev-2", "type": "PointAdded",
                         "ts": TS, "payload": "{}"})
    graph.queries.clear()
    assert er.require_record_coverage(proj).verified, (
        "inside the window the verified pass is reused — the serving path stays O(1)")
    assert not [q for q in graph.queries if "RETURN count(e)" in q]

    # …and past the window it is re-taken, which finds the hole
    monkeypatch.setattr(er, "COVERAGE_VERIFIED_TTL_SECONDS", -1.0)
    with pytest.raises(event_store.RecordCoverageRefused):
        er.require_record_coverage(proj)


def test_a_live_census_slot_serves_the_last_verdict_instead_of_a_second_walk(
        store, monkeypatch):
    """ONE walk per tenant at a time (`#15857` review, P2).

    Without a claim, every poll that arrives at the same expiry instant starts its
    own whole-feed two-store census — so the published cost ("once per window per
    worker") was false exactly when it mattered, and a tenant at the store's cap
    paid N x a few hundred MB on the serving path. A follower serves the LAST
    verdict, whose staleness is bounded by the peer's walk. The claim is
    TIME-BOUNDED, so a walk that dies cannot pin a verdict for ever.
    """
    graph = _Graph()
    proj = _proj(graph)
    _seed(store, graph, [_payload_triple(1)], [_payload_triple(1)])
    assert er.require_record_coverage(proj).verified
    key = next(iter(er._COVERAGE))

    # the window elapses while a PEER is walking. AGE THE ENTRY, not the constant:
    # the claim's own liveness is bounded by the same window on purpose, so
    # monkeypatching it would expire the peer's claim too and measure the wrong thing.
    checked_at, verdict = er._COVERAGE[key]
    er._COVERAGE[key] = (checked_at - 10_000.0, verdict)
    graph.queries.clear()
    peer = _peer_claim(key)
    try:
        assert er.require_record_coverage(proj).verified, (
            "a live claim means a peer is already re-measuring: the answer must be "
            "the last verdict, not a refusal and not a second walk")
        assert not [q for q in graph.queries if "RETURN count(e)" in q], (
            "the follower started its own census")
    finally:
        er._release_census(key, peer)

    # …and once that claim is gone, the expired verdict IS re-taken
    checked_at, verdict = er._COVERAGE[key]
    er._COVERAGE[key] = (checked_at - 10_000.0, verdict)
    graph.queries.clear()
    assert er.require_record_coverage(proj).verified
    assert [q for q in graph.queries if "RETURN count(e)" in q], (
        "a spent claim must not suppress the re-measurement for ever")


class _GrowingGraph(_Graph):
    """The graph gains a row BETWEEN the pre-count and the keyset walk.

    The shape a `record_read` graph has by definition: it is still a write home, so
    a cutover runs while the feed is being appended to.
    """

    def __init__(self, **kw):
        super().__init__(**kw)
        self._grew = False

    # ⛔ OVERRIDE `ro_query` (the read verb the walk uses) and delegate by the SAME
    # spelling: the privatisation ratchet counts every untyped `.query(`/`.update(`/
    # `.delete(` receiver, and `super().query(...)` or `_Graph.query(...)` is one. The
    # count query has no `LIMIT`, so it is never the call that grows the feed.
    def ro_query(self, cypher, params=None, timeout=None):
        if "LIMIT $limit" in cypher and not self._grew:
            self._grew = True
            self.events.append({"seq": 2, "event_id": "ev-2",
                                "type": "PointAdded", "ts": TS, "payload": "{}"})
        return _Graph.ro_query(self, cypher, params, timeout)


def test_a_row_appended_during_the_walk_is_measured_not_refused_as_unreachable(
        store, monkeypatch):
    """`len(rows) < total`, not `!=` (`#15857` review, P2).

    The count is taken BEFORE the keyset walk and the cursor is ASC, so a row
    appended while the walk runs is REACHED: the walk sees MORE than the pre-count.
    `!=` refused that with "the remaining rows are unreachable by this cursor" — on
    `record_read`, the one rung a cutover is meaningful on and the only remedy the
    runtime 503 names. The verdict is then a PRODUCED negative (exit 1), never the
    exit-2 "no verdict was produced" that sends an operator to an infrastructure
    retry.
    """
    graph = _GrowingGraph(meta_last_seq=1, meta_first_seq=1)
    _seed(store, graph, [_payload_triple(1)], [_payload_triple(1)])
    cutover = _cutover_module(monkeypatch, store, graph)
    common = ["--graph-uri", "redis://127.0.0.1:6379", "--graph", "cutover-graph",
              "--record-dsn", "postgresql://u:p@127.0.0.1:5432/record",
              "--org-id", ORG, "--graph-id", GRAPH_ID]
    assert cutover.main(["verify", *common]) == 1, (
        "a row appended mid-walk must be MEASURED: the walk reached every row the "
        "pre-count saw, plus the one that arrived after it")


def test_backfill_writes_to_the_record_dsn_it_was_given_not_the_ambient_one(
        store, monkeypatch):
    """`--record-dsn` names the WRITE's destination, not only the read's.

    `#15857` review, P1, measured: the census READ the store `--record-dsn` named
    while `write_event` resolved `TORTOISE_RECORD_DSN` from the environment, so
    `backfill --execute` INSERTed into a different database than the operator
    authorised — with the env unset it refused every row `unarmed` while the flag
    was correct. Two doubles, one per DSN: the row must land in the NAMED one.
    """
    named_dsn = "postgresql://u:p@127.0.0.1:5432/named"
    graph = _Graph(meta_last_seq=1, meta_first_seq=1)
    named = _Store()
    _seed(named, graph, [_payload_triple(1)], [])
    cutover = _cutover_module(monkeypatch, named, graph)

    from tortoise import record_writer as rw

    ambient = _Store()
    seen: list[str] = []

    def _connect(dsn, **kw):
        seen.append(dsn)
        return named if dsn == named_dsn else ambient

    monkeypatch.setattr(rw, "_default_connect", _connect)
    monkeypatch.setenv(rw.RECORD_DSN_ENV,
                       "postgresql://u:p@127.0.0.1:5432/ambient")

    assert cutover.main(["backfill", "--execute",
                         "--graph-uri", "redis://127.0.0.1:6379",
                         "--graph", "cutover-graph",
                         "--record-dsn", named_dsn,
                         "--org-id", ORG, "--graph-id", GRAPH_ID]) == 0
    assert [r["event_id"] for r in named.rows.get((ORG, GRAPH_ID), [])] == ["ev-1"], (
        "the row did not land in the store the census read")
    assert not ambient.rows, "the rows landed in the AMBIENT record, not the named one"
    assert seen and all(dsn == named_dsn for dsn in seen), (
        f"the write opened {seen} — it must open the DSN this run named")


def test_a_live_census_with_nothing_servable_refuses_instead_of_walking_again(
        store):
    """The claim is the serialiser, not the cache check (`#15857` review, P2).

    Measured before the fix: with NO cached entry — a cold start, or the instant
    after a refused mirror write invalidated it, which is exactly when traffic is
    still arriving — every concurrent caller fell through the (empty) cache and ran
    its own whole-graph walk plus full record stream. At the store's cap that is
    N x O(graph) on the serving path, the OOM the worker was meant to avoid.
    """

    graph = _Graph()
    proj = _proj(graph)
    _seed(store, graph, [_payload_triple(1)], [_payload_triple(1)])
    assert er.require_record_coverage(proj).verified
    key = next(iter(er._COVERAGE))

    # an invalidation clears BOTH maps, then a peer claims the census
    er.reset_coverage_cache()
    assert not er._COVERAGE
    peer = _peer_claim(key)
    try:
        graph.queries.clear()
        with pytest.raises(event_store.RecordCoverageRefused):
            er.require_record_coverage(proj)
        assert not [q for q in graph.queries if "RETURN count(e)" in q], (
            "the follower ran its own whole-feed census instead of refusing")
    finally:
        er._release_census(key, peer)

    # the lease is what makes the refusal BOUNDED: a claim that never released
    # (a killed walk) must not wedge the tenant beyond it
    peer = _peer_claim(key, age=er.COVERAGE_CENSUS_LEASE_SECONDS + 1.0)
    try:
        assert er.require_record_coverage(proj).verified, (
            "a lapsed lease must be reclaimable — otherwise one dead walk would "
            "refuse the tenant for the life of the process")
    finally:
        er._release_census(key, peer)


def test_a_superseded_walk_releasing_its_slot_does_not_free_the_new_owner(
        store):
    """A release belongs to the CLAIM that took it (`#15857` review round 7).

    The slot is reclaimed after a lease lapse (and revoked outright by
    `reset_coverage_cache`), but the ORIGINAL walker keeps running with its own
    "I am the owner" flag. An unconditional release let that late `finally` delete
    the NEW owner's claim, so each completion freed a slot it did not hold and the
    concurrency climbed past the bound the map exists to enforce — the N-walk
    stampede, reached through the mechanism meant to prevent it.
    """
    graph = _Graph()
    proj = _proj(graph)
    _seed(store, graph, [_payload_triple(1)], [_payload_triple(1)])
    assert er.require_record_coverage(proj).verified
    key = next(iter(er._COVERAGE))

    # A walk claims, its lease lapses, a SECOND walk claims the same key.
    first = _peer_claim(key, age=er.COVERAGE_CENSUS_LEASE_SECONDS + 1.0)
    second = er._claim_census(key)
    assert second is not None and second != first

    # The superseded walker finishes LAST. Its release must be a no-op.
    er._release_census(key, first)
    assert er._COVERAGE_INFLIGHT.get(key, (0.0, None))[1] == second, (
        "the superseded walker freed the CURRENT owner's claim, so a third walker "
        "would now be admitted")

    # …and the owner's own release still works.
    er._release_census(key, second)
    assert key not in er._COVERAGE_INFLIGHT


def test_backfill_copies_an_absent_payload_as_absent_never_as_an_empty_dict(
        store, monkeypatch):
    """`raw is None` is a VALUE, not a hole to fill (`#15857` review, P2).

    The graph reader serves an absent `payload` as `None` (`_feed_payload` passes a
    non-string through), so writing `{}` would put a DIFFERENT value in the record
    under the same argument that makes an unparseable payload a refusal — and
    `compare()` never compares payloads, so the strip would then delete the graph's
    only copy of the real value.
    """
    graph = _Graph(meta_last_seq=1, meta_first_seq=1)
    graph.events = [{"seq": 1, "event_id": "ev-1", "type": "PointAdded",
                     "ts": TS, "payload": None}]
    _seed(store, graph, [], [])
    graph.events = [{"seq": 1, "event_id": "ev-1", "type": "PointAdded",
                     "ts": TS, "payload": None}]
    er.reset_coverage_cache()
    cutover = _cutover_module(monkeypatch, store, graph)
    assert cutover.main(["backfill", "--execute",
                         "--graph-uri", "redis://127.0.0.1:6379",
                         "--graph", "cutover-graph",
                         "--record-dsn", "postgresql://u:p@127.0.0.1:5432/record",
                         "--org-id", ORG, "--graph-id", GRAPH_ID]) == 0
    written = store.rows[(ORG, GRAPH_ID)]
    assert [r["event_id"] for r in written] == ["ev-1"]
    assert written[0]["payload"] is None, (
        f"an absent payload must be copied as absent, got {written[0]['payload']!r}")


def test_the_503_names_a_remedy_that_can_actually_clear_the_verdict(store):
    """Operator guidance is branch-selected by verdict (`#15857` review, P2).

    `backfill` repairs exactly ONE shape: a graph row whose `event_id` the record
    does not hold. A reordered id or a same-`seq` type swap is a row the record DOES
    hold, so `backfill` writes nothing, the census returns the same verdict, and a
    503 naming it would send an operator to run a command that cannot help — after
    promising the refusal self-clears in 30 s.
    """
    graph = _Graph()
    proj = _proj(graph)
    command = "graphevent_cutover backfill"

    # (a) a genuine missing id — the backfill IS the remedy
    _seed(store, graph, [_payload_triple(1), _payload_triple(2)],
          [_payload_triple(1)])
    with pytest.raises(event_store.RecordCoverageRefused) as gap:
        er.require_record_coverage(proj)
    assert command in str(gap.value)

    # (b) same ids, different `seq`s — reordering, which a backfill never touches
    _seed(store, graph, [_payload_triple(1), _payload_triple(2)],
          [(2, "ev-1", "PointAdded"), (1, "ev-2", "PointAdded")])
    with pytest.raises(event_store.RecordCoverageRefused) as reordered:
        er.require_record_coverage(proj)
    assert command not in str(reordered.value), (
        "a reordered tenant cannot be repaired by backfilling any row")

    # (c) same ids at the same `seq`s, SWAPPED types — `compare()` says covered, the
    #     gate refuses, and again no row is missing to write
    _seed(store, graph, [(1, "ev-1", "PointAdded")],
          [(1, "ev-1", "ConfidenceChanged")])
    with pytest.raises(event_store.RecordCoverageRefused) as swapped:
        er.require_record_coverage(proj)
    assert command not in str(swapped.value), (
        "a type swap is a reconciliation, not a missing row")
