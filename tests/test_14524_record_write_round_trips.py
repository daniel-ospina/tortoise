"""#14524 — the live record write's blocking server round trips, counted.

The issue's baseline (measured on `origin/main` before this change, one live
record, pooled connection):

| record type | prologue | presence probe | plan statements | commit | total |
|---|---|---|---|---|---|
| `PointRevised` | 2 | 1 | 2 | 1 | **6** |
| `PointAdded` | 2 | 1 | 3 | 1 | **7** |

The fixture here matches the issue's three-statement `PointAdded` shape (no
`pointKind`), so its baseline is the quoted 7. A kind-carrying `PointAdded`
adds the `#16839` kind-edge pair: on the pre-#14524 tree that fixture emitted
5 plan statements and cost 3 prologue + 5 plan + 1 commit = **9** round trips;
this head emits one combined CTE statement and costs **6**.

WHAT THIS FILE PINS, and what would red if it regressed:

1. **The counted calls moved.** One instrumented cursor drives
   `record_projection.replay` with a real-driver-shaped combined-prologue row
   and counts every `execute` plus the caller's `commit` for one record. The
   assertion is against the issue's baseline numbers, so re-splitting the
   prologue, re-adding the separate cursor probe, or re-emitting the kind-edge
   DELETE and INSERT as two round trips reddens it.
2. **No reordering rode along.** For a multi-record batch the executed sequence
   equals `replay_plan`'s declaration byte for byte, journal positions stay the
   contiguous enumeration (`start_seq + index`), and each record's own mutations
   still precede its position row. This is the "fewer round trips, not a batch"
   arm the issue explicitly allows — invariants (1)-(5) of the issue stay
   per-record and are untouched by construction; the per-record divergence-guard
   outcome is exercised on real Postgres in
   `tests/test_12894_record_cursor_live.py`.
"""
from __future__ import annotations

import json

import pytest

from tests._record_driver_doubles import Psycopg2ConnectionDouble
from tortoise import record_projection as rp

ORG = "org-14524"
GRAPH = "graph-14524"

#: The issue's measured baseline (pooled), one record, including its commit.
_BASELINE_14524 = {"PointRevised": 6, "PointAdded": 7}
#: The pre-#14524 cost of the kind-carrying PointAdded fixture below: 3
#: prologue + 5 plan statements (identity, point, kind DELETE, kind INSERT,
#: journal) + 1 commit = 9.
_BASELINE_KIND_POINT_ADDED = 9


class _InstrumentedCursor:
    """Answers the combined prologue like a real driver, records every call."""

    def __init__(self, conn: _InstrumentedConnection) -> None:
        self._conn = conn
        self._sql = ""
        self.rowcount = 1

    def execute(self, sql: str, params=None) -> None:
        self._sql = sql
        values = list(params) if params is not None else None
        self._conn.executed.append((sql, values))
        if sql == rp.TENANT_GUC_SQL and values:
            self._conn.guc = values[0]
        if sql.startswith(rp._JOURNAL_INSERT_PREFIX):
            self._conn.journals.append(values)

    def fetchone(self):
        if self._sql == rp.TENANT_GUC_SQL:
            # tenant, bypassing, cursor_seq, cursor_mode — the COLD combined row.
            return (self._conn.guc, False, self._conn.cursor_seq,
                    self._conn.cursor_mode)
        return (self._conn.guc,)

    def fetchall(self):
        return []

    def close(self) -> None:
        pass


class _InstrumentedConnection(Psycopg2ConnectionDouble):
    """A pooled-shaped connection: no connect count, one commit per record."""

    autocommit = False

    def __init__(self) -> None:
        self.executed: list[tuple[str, list | None]] = []
        self.journals: list[list | None] = []
        self.guc = None
        self.cursor_seq = None
        self.cursor_mode = None
        self.commit_calls = 0

    def cursor(self) -> _InstrumentedCursor:
        return _InstrumentedCursor(self)

    def commit(self) -> None:
        self.commit_calls += 1


def _record(kind: str, point_id: str, *, point_kind: str | None = None) -> dict:
    if kind == "PointAdded":
        point = {"id": point_id, "content": f"claim {point_id}"}
        if point_kind is not None:
            point["pointKind"] = point_kind
        return {
            "type": "PointAdded",
            "ts": "2026-01-01T00:00:00Z",
            "id": point_id,
            "point": point,
        }
    return {
        "type": "PointRevised",
        "ts": "2026-01-01T00:00:00Z",
        "id": point_id,
        "new_content": f"revised {point_id}",
    }


def _count_one_record(record: dict):
    conn = _InstrumentedConnection()
    report = rp.replay([record], conn, org_id=ORG, graph_id=GRAPH,
                       start_seq=1, position=True, live_write=True)
    conn.commit()
    calls = len(conn.executed) + conn.commit_calls
    return calls, report, conn


def test_one_record_write_beats_the_14524_round_trip_baseline() -> None:
    for kind in ("PointRevised", "PointAdded"):
        calls, report, conn = _count_one_record(_record(kind, f"p-{kind}"))

        assert calls < _BASELINE_14524[kind], (
            f"{kind}: {calls} blocking server calls is not below the #14524 "
            f"baseline of {_BASELINE_14524[kind]} — the prologue / presence "
            f"probe / plan statements were not collapsed: "
            f"{[sql[:70] for sql, _ in conn.executed]}")
        # The exact new counts: 1 combined prologue + plan + 1 commit.
        expected_plan = 2 if kind == "PointRevised" else 3
        assert calls == expected_plan + 2, (
            f"{kind}: expected 1 prologue + {expected_plan} plan + 1 commit, "
            f"got {calls}: {[sql[:70] for sql, _ in conn.executed]}")
        # The two legacy prologue/probe statements are GONE on this shape.
        executed_sql = [sql for sql, _ in conn.executed]
        assert rp.TENANT_SCOPE_SQL not in executed_sql
        assert rp.CURSOR_PRESENCE_SQL not in executed_sql
        assert executed_sql[0] == rp.TENANT_GUC_SQL
        assert report.events == 1
        assert len(conn.journals) == 1

    # PointAdded's kind-edge DELETE+INSERT is one round trip carrying both
    # statements, not two. This fixture carries `pointKind`, so it has 4 plan
    # statements (6 calls) against a pre-#14524 cost of 9 calls.
    kind_calls_total, _, conn = _count_one_record(
        _record("PointAdded", "p-kind", point_kind="statement"))
    assert kind_calls_total < _BASELINE_KIND_POINT_ADDED
    assert kind_calls_total == 6, kind_calls_total
    kind_calls = [sql for sql, _ in conn.executed
                  if "HAS_KIND" in sql or "WITH deleted AS (" in sql]
    assert len(kind_calls) == 1, kind_calls
    assert "DELETE FROM public.relation" in kind_calls[0]
    assert "INSERT INTO public.relation" in kind_calls[0]
    # A failure in the combined CTE keeps #10620 attribution.
    from tortoise import record_projection as _rp
    plan = _rp.replay_plan(
        [_record("PointAdded", "p-kind-attr", point_kind="statement")],
        org_id=ORG, graph_id=GRAPH, live_write=True)
    combined = next(s for s in plan if s.sql.startswith("WITH deleted AS ("))
    attribution = _rp._statement_attribution(combined, 1, len(plan))
    assert "DELETE + INSERT" in attribution and "public.relation" in attribution
    assert "columns(" in attribution and "params=" in attribution


def test_scope_only_paths_never_reference_the_allocator_table() -> None:
    """A pre-allocator-migration record database must keep reading/writing.

    #14524's combined prologue once joined `public.record_cursor` on EVERY
    `scope_connection` call (read doors and `position=False`/SKOS-seed writes
    included), so a database that had not reached
    `20261116000001_record_cursor_allocator.sql` raised `42P01` before a single
    record row could be read — paths that never touched the allocator table
    before. The scope-only spelling carries set_config + the read-back/posture
    in one round trip with a single `(org_id,)` bind and no such reference;
    only an enumerated replay that consumes the presence row uses the joined
    form.
    """
    for sql in (rp.TENANT_GUC_SCOPE_SQL, rp.TENANT_GUC_SCOPE_WARM_SQL):
        assert f"public.{rp.RECORD_CURSOR_TABLE}" not in sql, sql
        assert sql.count("%s") == 1, sql
    for sql in (rp.TENANT_GUC_SQL, rp.TENANT_GUC_WARM_SQL):
        assert f"public.{rp.RECORD_CURSOR_TABLE}" in sql, sql

    class _PreMigrationCursor:
        rowcount = 1

        def __init__(self, conn):
            self._conn = conn
            self._sql = ""

        def execute(self, sql, params=None) -> None:
            if f"public.{rp.RECORD_CURSOR_TABLE}" in sql:
                exc = RuntimeError(
                    'relation "public.record_cursor" does not exist')
                exc.pgcode = "42P01"
                raise exc
            self._conn.executed.append((sql, list(params or ())))
            self._sql = sql

        def fetchone(self):
            if self._sql == rp.TENANT_GUC_SCOPE_SQL:
                return (ORG, False)
            return None

        def fetchall(self):
            return []

        def close(self) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    class _PreMigrationConnection(Psycopg2ConnectionDouble):
        autocommit = False

        def __init__(self):
            self.executed: list[tuple[str, list]] = []

        def cursor(self):
            return _PreMigrationCursor(self)

    conn = _PreMigrationConnection()
    rp.scope_connection(conn, ORG)
    assert conn.executed[0][0] == rp.TENANT_GUC_SCOPE_SQL
    assert conn.executed[0][1] == [ORG]

    conn.executed.clear()
    report = rp.replay([_record("PointAdded", "p-no-position")], conn,
                       org_id=ORG, graph_id=GRAPH, start_seq=1,
                       position=False, live_write=True)
    assert report.events == 1
    assert conn.executed[0][0] == rp.TENANT_GUC_SCOPE_SQL
    assert conn.executed[0][1] == [ORG]

    # An EMPTY enumerated replay is a no-op: it consumes no cursor presence row,
    # so it must not pay the presence probe either — a zero-record call would
    # otherwise raise `42P01` on this same pre-migration database.
    conn.executed.clear()
    report = rp.replay([], conn, org_id=ORG, graph_id=GRAPH, start_seq=1,
                       position=True, live_write=True)
    assert report.events == 0
    assert conn.executed, "an empty replay issued no scope statement at all"
    assert conn.executed[0][0] == rp.TENANT_GUC_SCOPE_SQL
    assert conn.executed[0][1] == [ORG]


def test_multi_record_batch_keeps_contiguous_positions_and_execution_order() -> None:
    records = [
        _record("PointAdded", "p-batch-1"),
        _record("PointAdded", "p-batch-2"),
        _record("PointRevised", "p-batch-1"),
    ]
    conn = _InstrumentedConnection()
    rp.replay(records, conn, org_id=ORG, graph_id=GRAPH, start_seq=10,
              position=True, live_write=True)

    plan = rp.replay_plan(records, org_id=ORG, graph_id=GRAPH, start_seq=10,
                          live_write=True)
    # Exactly the prologue followed by the declared plan: no statement moved,
    # none was dropped, none was invented.
    assert conn.executed[1:] == [
        (statement.sql, list(statement.params)) for statement in plan]
    # Journal positions are the caller's contiguous watermark in order.
    assert [journal[2] for journal in conn.journals] == [10, 11, 12]
    # ⛔ INDEPENDENT PER-RECORD ANCHOR (#18007). The equality above is
    # circular on ORDER: both sides come from `replay_plan`, so moving one
    # record's journal row ahead of its own node writes keeps both lists equal.
    # This assertion reads only the executed stream: each record's own node
    # mutations must sit in the segment before THAT record's journal row, with
    # its key taken from the executed journal payload — not from the plan.
    journal_entries = [
        (index, params)
        for index, (sql, params) in enumerate(conn.executed)
        if sql.startswith(rp._JOURNAL_INSERT_PREFIX)
    ]
    assert [params[2] for _, params in journal_entries] == [10, 11, 12]
    for record, (journal_index, journal_params) in zip(
            records, journal_entries, strict=True):
        payload = json.loads(journal_params[4])
        assert payload["id"] == record["id"], (
            f"journal row seq={journal_params[2]} belongs to {payload['id']!r} "
            f"but record order says {record['id']!r}")
        # Locate THIS record's node writes in the WHOLE executed stream by the
        # record's own unique content marker (not by a segment boundary, which
        # would miss a journal row slipped between two of its node writes).
        marker = (record.get("new_content")
                  or record["point"]["content"])
        node_writes = [
            index
            for index, (sql, params) in enumerate(conn.executed)
            if not sql.startswith(rp._JOURNAL_INSERT_PREFIX)
            and ("public.node_identity" in sql or "public.point" in sql)
            and (
                marker in " ".join(str(p) for p in (params or []))
                or (record["type"] == "PointAdded"
                    and sql.startswith((
                        "INSERT INTO public.node_identity",
                        "INSERT INTO public.point"))
                    and record["id"] in (params or []))
            )
        ]
        assert node_writes, (
            f"record {record['id']!r} (seq={journal_params[2]}) has NO node "
            f"write at all: {[sql[:60] for sql, _ in conn.executed]}")
        assert max(node_writes) < journal_index, (
            f"record {record['id']!r} journal row at {journal_index} precedes "
            f"its own node writes at {node_writes}")


def test_live_timeout_bounds_are_one_round_trip_with_ordered_params() -> None:
    """#14524: `_bound_live_transaction` sends both bounds in one SELECT.

    A fake with `info` (driver identity) makes `_seed_savepoint_supported` true,
    so the real `_bound_live_transaction` code path runs. Reverting to two
    executes or swapping the parameter order reds this.
    """
    from tortoise import record_writer as rw

    class _Cursor:
        def __init__(self, conn):
            self._conn = conn

        def execute(self, sql, params=None):
            self._conn.executed.append((sql, list(params) if params else None))

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    class _Conn:
        info = object()
        autocommit = False

        def __init__(self):
            self.executed = []

        def cursor(self):
            return _Cursor(self)

    conn = _Conn()
    rw._bound_live_transaction(conn, statement_timeout_ms=5000, lock_timeout_ms=2500)
    assert len(conn.executed) == 1, conn.executed
    sql, params = conn.executed[0]
    assert sql == (
        "SELECT set_config('lock_timeout', %s, true), "
        "set_config('statement_timeout', %s, true)")
    assert params == ["2500", "5000"]


def test_psycopg3_subclass_keeps_the_two_statement_prologue() -> None:
    """psycopg3's extended protocol rejects multi-statement + binds (42601).

    The combined one-round-trip prologue is psycopg2-only; a psycopg v3
    connection — including an application-defined subclass whose own module is
    NOT `psycopg` — must still scope through the two legacy statements, and
    its autocommit flag must still be refused (#18007).
    """
    class _Cursor:
        def __init__(self, conn):
            self._conn = conn
            self._sql = ""

        def execute(self, sql, params=None):
            self._conn.executed.append((sql, list(params) if params else None))
            self._sql = sql

        def fetchone(self):
            if self._sql == rp.TENANT_SCOPE_SQL:
                return (self._conn.tenant, False)
            return None

    class _Psycopg3Base:
        """Stand-in for `psycopg.Connection`; the subclass lives in tests."""

    _Psycopg3Base.__module__ = "psycopg"
    _Psycopg3Base.__name__ = "Connection"

    class _AppPsycopg3Connection(_Psycopg3Base):
        autocommit = False

        def __init__(self):
            self.tenant = ORG
            self.executed = []

        def cursor(self):
            return _Cursor(self)

    conn = _AppPsycopg3Connection()
    assert type(conn).__module__ != "psycopg", (
        "the fixture must model an APPLICATION subclass, not a class whose "
        "own module was renamed")
    rp.scope_connection(conn, ORG)
    sqls = [sql for sql, _ in conn.executed]
    assert sqls == [rp._TENANT_SET_SQL, rp.TENANT_SCOPE_SQL], sqls

    class _AutoPsycopg3Connection(_AppPsycopg3Connection):
        autocommit = True

    auto = _AutoPsycopg3Connection()
    with pytest.raises(rp.RecordProjectionError, match="AUTOCOMMIT"):
        rp.scope_connection(auto, ORG)
    assert auto.executed == [], (
        "an autocommit psycopg3 subclass reached a statement before refusing")


def test_application_defined_psycopg2_subclass_keeps_combined_prologue_and_refusal() -> None:
    """#18007: an application `connection_factory` subclass is still psycopg2.

    The concrete class lives in the application module, but its MRO names
    `psycopg2.extensions.connection`. The combined one-round-trip prologue
    must still be chosen (psycopg2 simple-query interpolates), and an
    autocommit handle must still be refused before any statement.
    """
    import psycopg2.extensions

    class _Cursor:
        def __init__(self, conn):
            self._conn = conn
            self._sql = ""

        def execute(self, sql, params=None):
            self._conn.executed.append((sql, list(params) if params else None))
            self._sql = sql

        def fetchone(self):
            if self._sql == rp.TENANT_GUC_SCOPE_SQL:
                return (self._conn.tenant, False)
            if self._sql == rp.TENANT_GUC_SQL:
                return (self._conn.tenant, False, None, None)
            return None

    class _AppConnection(psycopg2.extensions.connection):
        @property
        def autocommit(self) -> bool:
            return self._autocommit

        @autocommit.setter
        def autocommit(self, value: bool) -> None:
            self._autocommit = bool(value)

        def __init__(self) -> None:
            self._autocommit = False
            self.tenant = ORG
            self.executed: list[tuple[str, list | None]] = []

        def cursor(self):
            return _Cursor(self)

    conn = _AppConnection()
    assert isinstance(conn, psycopg2.extensions.connection)
    assert type(conn).__module__ != "psycopg2.extensions", (
        "the fixture must model an APPLICATION subclass, not the driver class")
    rp.scope_connection(conn, ORG)
    assert conn.executed == [(rp.TENANT_GUC_SCOPE_SQL, [ORG])], (
        "an app-defined psycopg2 subclass lost the combined prologue: "
        f"{conn.executed!r}")

    auto = _AppConnection()
    auto.autocommit = True
    with pytest.raises(rp.RecordProjectionError, match="AUTOCOMMIT"):
        rp.scope_connection(auto, ORG)
    assert auto.executed == [], (
        "an app-defined psycopg2 subclass bypassed the autocommit refusal: "
        f"{auto.executed!r}")


def test_single_statement_bridge_declares_no_combined_prologue() -> None:
    """#18008: a bridge declaring single-statement semantics takes the two-statement prologue.

    PGlite's prepared `query` RPC rejects multi-statement + binds, like
    psycopg3's extended protocol. A connection can declare that capability and
    must scope correctly through the legacy cold and warm statements while the
    real psycopg2 driver keeps the combined one-round-trip prologue.
    """
    import psycopg2.extensions

    class _Cursor:
        def __init__(self, conn):
            self._conn = conn
            self._sql = ""

        def execute(self, sql, params=None):
            self._conn.executed.append((sql, list(params) if params else None))
            self._sql = sql

        def fetchone(self):
            if self._sql == rp.TENANT_SCOPE_SQL:
                return (self._conn.tenant, False)
            if self._sql == rp.TENANT_SCOPE_VERIFY_SQL:
                return (self._conn.tenant,)
            return None

    class _SingleStatementBridge(psycopg2.extensions.connection):
        autocommit = False
        supports_multi_statement_simple_query = False

        def __init__(self):
            self.tenant = ORG
            self.executed = []

        def cursor(self):
            return _Cursor(self)

    conn = _SingleStatementBridge()
    rp.scope_connection(conn, ORG)
    sqls = [sql for sql, _ in conn.executed]
    assert sqls == [rp._TENANT_SET_SQL, rp.TENANT_SCOPE_SQL], sqls
    assert rp.TENANT_GUC_SQL not in sqls

    # An explicit declaration also wins on the warm path (cached posture);
    # the bridge is a real psycopg2 connection so the posture cache engages.
    warm_conn = _SingleStatementBridge()
    rp.scope_connection(warm_conn, ORG)
    warm_conn.executed.clear()
    rp.scope_connection(warm_conn, ORG)
    assert [sql for sql, _ in warm_conn.executed] == [
        rp._TENANT_SET_SQL, rp.TENANT_SCOPE_VERIFY_SQL]

    # A psycopg2 connection (positive inheritance, no declaration) still takes
    # the combined one-round-trip prologue.
    class _Psycopg2Connection(psycopg2.extensions.connection):
        autocommit = False

        def __init__(self):
            pass

    assert rp._supports_combined_prologue(_Psycopg2Connection()) is True


def test_unknown_driver_keeps_the_two_statement_prologue() -> None:
    """#18007: the default is POSITIVE inheritance, not "not psycopg3".

    A driver the module does not recognise — a wrapper, a new driver family, a
    plain DB-API object — executes one parameterized statement per call and
    rejects the combined message with `42601 cannot insert multiple commands
    into a prepared statement`. Reverting the default to a permissive `return
    True` would leave every other test in the suite green, so this pins it.
    """
    class _Cursor:
        def __init__(self, conn):
            self._conn = conn
            self._sql = ""

        def execute(self, sql, params=None):
            self._conn.executed.append((sql, list(params) if params else None))
            self._sql = sql

        def fetchone(self):
            if self._sql == rp.TENANT_SCOPE_SQL:
                return (self._conn.tenant, False)
            if self._sql == rp.TENANT_SCOPE_VERIFY_SQL:
                return (self._conn.tenant,)
            return None

    class _UnknownDriver:
        autocommit = False

        def __init__(self):
            self.tenant = ORG
            self.executed = []

        def cursor(self):
            return _Cursor(self)

    conn = _UnknownDriver()
    assert rp._supports_combined_prologue(conn) is False
    rp.scope_connection(conn, ORG)
    sqls = [sql for sql, _ in conn.executed]
    assert sqls == [rp._TENANT_SET_SQL, rp.TENANT_SCOPE_SQL], sqls
    assert rp.TENANT_GUC_SCOPE_SQL not in sqls


def test_warm_scope_only_prologue_is_the_one_a_pooled_handle_pays() -> None:
    """#18007: the scope-only WARM form runs on a real driver's second call.

    `TENANT_GUC_SCOPE_WARM_SQL` selects only `tenant` (no `pg_roles` join, no
    `record_cursor`), so the decoder supplies the cached posture and reports
    `cursor_checked=False`. Only a real psycopg2 connection is memoized, which
    is why a double's second call has to be modelled on the driver class
    instead of `Psycopg2ConnectionDouble`.
    """
    import psycopg2.extensions

    assert rp._decode_scope_row(("o",), warm=True, with_cursor=False) == (
        "o", rp._POSTURE_NEEDS_LEGACY, False, None)

    class _Cursor:
        def __init__(self, conn):
            self._conn = conn
            self._sql = ""

        def execute(self, sql, params=None):
            self._conn.executed.append((sql, list(params) if params else None))
            self._sql = sql

        def fetchone(self):
            if self._sql == rp.TENANT_GUC_SCOPE_SQL:
                return (self._conn.tenant, False)
            if self._sql == rp.TENANT_GUC_SCOPE_WARM_SQL:
                return (self._conn.tenant,)
            return None

    class _CombinedPsycopg2Connection(psycopg2.extensions.connection):
        autocommit = False

        def __init__(self):
            self.tenant = ORG
            self.executed = []

        def cursor(self):
            return _Cursor(self)

    conn = _CombinedPsycopg2Connection()
    rp.scope_connection(conn, ORG)
    assert conn.executed == [(rp.TENANT_GUC_SCOPE_SQL, [ORG])], conn.executed
    conn.executed.clear()
    rp.scope_connection(conn, ORG)
    assert conn.executed == [
        (rp.TENANT_GUC_SCOPE_WARM_SQL, [ORG])], conn.executed
    assert rp.TENANT_SCOPE_SQL not in [sql for sql, _ in conn.executed]


def test_autocommit_is_refused_on_a_handle_declaring_the_combined_capability() -> None:
    """#18007: the refusal uses the SAME predicate that picks the prologue.

    A non-psycopg handle that declares `supports_multi_statement_simple_query`
    would be sent the combined message — whose read-back runs in one implicit
    transaction — while the driver-only refusal let it through, so autocommit
    would silently lose the GUC for every following plan statement.
    """
    class _Cursor:
        def __init__(self, conn):
            self._conn = conn

        def execute(self, sql, params=None):
            self._conn.executed.append((sql, params))

        def fetchone(self):
            raise AssertionError("an autocommit handle reached a fetch")

    class _DeclaringHandle:
        autocommit = True
        supports_multi_statement_simple_query = True

        def __init__(self):
            self.executed = []

        def cursor(self):
            return _Cursor(self)

    conn = _DeclaringHandle()
    with pytest.raises(rp.RecordProjectionError, match="AUTOCOMMIT"):
        rp.scope_connection(conn, ORG)
    assert conn.executed == [], (
        f"an autocommit handle reached a statement: {conn.executed!r}")
