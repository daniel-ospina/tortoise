"""The record-write seam's contract, made executable (#9187, epic #7879).

WHAT THIS PINS. #9187's indicators are four claims about the boundary between the
journal and the Postgres record, and each one is a test here rather than a
sentence in a design doc:

1. **The seam emits the record's plan — and nothing of its own.** For a fixed
   record set the executed statement set equals the tenant prologue
   (``record_projection.TENANT_GUC_SQL``, one statement, R6) followed by
   ``record_projection.replay_plan(records, …)``. That equality is also the
   duplication pin: a second, hand-written Postgres writer would drift from the
   fold, and it would show up here as an extra or missing statement. These
   plan-equality expectations are built with the SAME `derived` map the seam
   threads (`_plan` calls the seam's own `derived_embedding_columns`); the
   `_no_embedder` fixture keeps that derivation deterministic — with a cold or
   warm embedder in play the statement set followed the runner's embedder cache,
   so this file would read as green on a cold box and red on a warm one. With no
   embedder only a `PointRevised` content edit still produces a derived column
   (an explicit CLEAR, the graph's own revise-failure behaviour, #15975). The
   ONE test that stubs the derivation
   (`test_the_derived_columns_are_the_plans_own_binding`) builds its expectation
   with the SAME ``derived`` map the seam threads (#13220). The seam
   issues TWO statements outside the plan — the prologue, and the
   ``TENANT_SCOPE_SQL`` verify that reads the GUC back and the connecting role's
   posture; ``FakeConnection.statements()`` filters the latter because it is a
   ``current_setting`` query, while ``executed`` holds both (hence ``_context =
   2`` in the count assertion). The prologue is named rather than tolerated, and
   it is the reason RLS can be the record's tenancy boundary at all (see
   ``test_record_tenancy_guc.py`` for its own pins).
2. **Idempotent.** Replaying the same records twice emits the same statement
   set, and the second run adds no ``journal_event`` row for an already-applied
   position (``#5285``'s rule, moved to the record).
3. **Totality survives the seam.** An undeclared record type raises and **zero**
   statements were executed.
4. **Unarmed is NAMED.** No DSN ⇒ ``NOT_ARMED`` returned, zero statements, no
   connection attempt, no exception — and the caller can tell it apart from
   success (`.applied`) and from failure (a failure raises).

Plus the three properties the epic's own decisions impose: the seam **never
commits or rolls back** (§3 point 8 — the caller owns the transaction); a
**configured-but-unreachable** record FAILS rather than reading as unarmed
(the recorded ``degraded``/``unconfigured`` split, on the write side); and the
**tenant pair is the CALLER's, never the process's** (#9192 ask 3) — two
tenants through this seam never cross-write, and the environment cannot stand
in for a pair the caller supplied.

NO DATABASE, NO DRIVER. Every connection here is a fake DB-API object that
records what it was asked to execute — the same shape
``record_projection.replay`` requires (``conn.cursor()`` →
``cursor.execute(sql, params)``), so this file runs in every Python lane and the
live-engine half stays where it belongs (#9188).
"""

from __future__ import annotations

import inspect
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from tests._record_driver_doubles import Psycopg2ConnectionDouble
from tests.test_record_projection import _assert_binds
from tortoise import record_projection as rp
from tortoise import record_writer as rw
from tortoise import status_vocabulary

#: A small, valid journal segment — three record types that between them emit a
#: node upsert, an identity row, a relation and a journal position. Small on
#: purpose: the claim under test is "the seam's set EQUALS the plan's", which is
#: exact for any size, and a wide fixture would only hide a divergence.
RECORDS: list[dict[str, Any]] = [
    {"type": "PointAdded", "ts": "2026-10-14T00:00:00Z", "id": "p1",
     "point": {"id": "p1", "content": "a claim", "pointKind": "claim",
               "ep_alpha": 1.0, "ep_beta": 1.0}},
    {"type": "ObjectRegistered", "ts": "2026-10-14T00:00:01Z", "id": "o1",
     "name": "a document", "objectKind": "document"},
    {"type": "PointRevised", "ts": "2026-10-14T00:00:02Z", "id": "p1",
     "new_content": "a revised claim"},
]

ORG, GRAPH = "org-1", "graph-1"

#: Default-position plan originally captured before #9187 added `start_seq`.
#: The snapshot records intentional schema changes while pinning the order,
#: parameter bindings, and journal positions independently of `replay_plan`.
_PRE_9187_PLAN = (Path(__file__).parent / "fixtures"
                  / "record_projection_plan_pre_9187.json")


# ════════════════════════════════════════════════════════════════════════════
# A DB-API fake — the only connection this file is allowed to have
# ════════════════════════════════════════════════════════════════════════════


class FakeCursor:
    """Executes nothing; records everything, and honours `ON CONFLICT DO NOTHING`."""

    def __init__(self, conn: FakeConnection) -> None:
        self._conn = conn

    def fetchone(self) -> tuple[Any, ...]:
        # `replay()` reads the tenant GUC back after setting it (#9600 review
        # cycle 1) AND, on the same statement, the connecting role's posture
        # (#9600 review cycle 2). This fake is a connection that KEEPS its
        # transaction-local set and runs as the decision's NON-BYPASS role, so
        # both answers mirror what the reconnect would really see.
        if self._conn.last_sql == rp.TENANT_SCOPE_SQL:
            return (self._conn.guc_set, False)
        # #9190: the replay asks whether this graph's positions are ISSUED before
        # it enumerates them. This connection models the PRE-CUTOVER shape (the
        # counter table exists and holds no row for the graph) — every graph
        # before `record_allocator.arm`, and every graph the seam's own pins
        # write to. The cut-over fake and its refusal live in
        # `tests/test_12894_record_cursor.py`.
        if self._conn.last_sql == rp.CURSOR_PRESENCE_SQL:
            return None
        return (self._conn.guc_set,)

    def execute(self, sql: str, params: Any = None) -> None:
        values = list(params) if params is not None else None
        self._conn.executed.append((sql, values))
        self._conn.last_sql = sql
        if sql in rp.TENANT_GUC_PROLOGUE_SQLS:
            self._conn.guc_set = params[0] if params else None
        if not sql.startswith(rp._JOURNAL_INSERT_PREFIX):
            return
        # The real table is append-only by TRIGGER and keyed on
        # `(org_id, graph_id, seq)`; `ON CONFLICT … DO NOTHING` is what makes a
        # second replay of the same position a no-op. Model exactly that, so
        # "no duplicate row for an applied position" is a real assertion.
        assert values is not None
        key = (values[0], values[1], values[2])
        if key in self._conn.journal_positions:
            self._conn.absorbed.append(key)
            return
        self._conn.journal_positions.add(key)

    # — context-manager fidelity —
    # psycopg2's cursor IS a context manager (`with conn.cursor() as cur:`), and
    # the record seam enters one on the SKOS Type Scheme seed path
    # (`skos_type_seeder.backfill_kind_concept_relations`, #15783). A fake that
    # cannot `__enter__` turns a CORRECT write into `RecordWriteError: TypeError:
    # 'FakeCursor' object does not support the context manager protocol` — a
    # fidelity gap in the double, not a defect in the product (measured on the
    # `test-record-postgres` legs of #9558 / #10620 / #9664). `__exit__` closes
    # where the double models a cursor that can close (`ScriptedCursor`), which
    # is the driver's own behaviour; the base class has no `close()` and no-ops.
    def __enter__(self) -> FakeCursor:
        return self

    def __exit__(self, *exc_info: Any) -> bool:
        close = getattr(self, "close", None)
        if close is not None:
            close()
        return False


class FakeConnection(Psycopg2ConnectionDouble):
    """A recording DB-API connection that forbids nothing but remembers all.

    `commits`/`rollbacks` are counted rather than raised so a test can assert
    "the seam never called it" — raising would be swallowed by the seam's own
    failure wrapper and the assertion would become untestable.
    """

    def __init__(self) -> None:
        self.executed: list[tuple[str, list[Any] | None]] = []
        self.guc_set: Any = None
        self.last_sql: str | None = None
        self.journal_positions: set[tuple[Any, Any, Any]] = set()
        self.absorbed: list[tuple[Any, Any, Any]] = []
        self.commits = 0
        self.rollbacks = 0
        self.closed = 0

    # — the DB-API surface `record_projection.replay` uses —
    def cursor(self) -> FakeCursor:
        return FakeCursor(self)

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1

    def close(self) -> None:
        self.closed += 1

    # — assertions' helpers —
    def statements(self) -> list[tuple[str, list[Any] | None]]:
        # The tenant prologue and its read-back are CONTEXT, not the plan: the
        # plan comparisons below are equality over the plan, so the read-back
        # (`SELECT current_setting(...)`, #9600 review cycle 1) is filtered here
        # rather than pinned into every expected list. Its presence and order
        # are asserted separately.
        # Filtered by IDENTITY, not by substring: a substring filter would
        # also hide any hand-written statement that happened to mention
        # `current_setting`, which is the drift this equality exists to catch
        # (#9600 review cycle 5, P3).
        #
        # ⛔ AND THE #9190 COUNTER READ IS THE SAME KIND OF STATEMENT: an
        # ENUMERATED replay asks `CURSOR_PRESENCE_SQL` whether this graph's
        # positions are already ISSUED before it numbers anything, so it sits
        # between the read-back and the plan. It is prologue, not plan — the
        # plan is still exactly `replay_plan`'s declaration — and its presence
        # and position are asserted where the prologue is
        # (`tests/test_9558_record_write_cost.py` pins the prologue order and
        # that a reused handle executes the same sequence as a fresh one).
        # ⛔ AND THE POST-WRITE BYTE METER IS THE SAME KIND OF STATEMENT, plus
        # its savepoint: `postgres_bytes.measure_written_rows` wraps the
        # `journal_event_bytes_for_rows` RPC in `SAVEPOINT tortoise_byte_meter`
        # so a meter failure cannot abort the caller's transaction (#12781). It
        # MEASURES what the plan just wrote; it is not part of the plan, and the
        # plan equality below is `replay_plan`'s declaration. Named by IDENTITY
        # from the meter module's own constants, for the reason above.
        # (It only reaches `executed` at all because `FakeCursor` now honours the
        # context-manager protocol, as the driver does; its absence before that
        # was the fake's `TypeError` being swallowed as a meter failure, not the
        # seam skipping the meter.)
        from tortoise import postgres_bytes as _pb

        context = (
            rp.TENANT_SCOPE_SQL,
            rp.CURSOR_PRESENCE_SQL,
            f"SAVEPOINT {_pb._METER_SAVEPOINT}",
            f"ROLLBACK TO SAVEPOINT {_pb._METER_SAVEPOINT}",
            f"RELEASE SAVEPOINT {_pb._METER_SAVEPOINT}",
            f"SELECT public.{_pb.ROWS_RPC}(%s, %s, %s)",
        )
        return [r for r in self.executed if r[0] not in context]


def _plan(records: list[dict[str, Any]] | None = None, *,
          first_seq: int = 1) -> list[tuple[str, list[Any]]]:
    """The contract's own statement set, as ``(sql, params)`` pairs.

    The seam threads whatever `derived_embedding_columns` answers as `derived`,
    so the expectation is built through the SAME function: the claim under test
    is that the seam emits the plan ITSELF and adds nothing of its own. With the
    `_no_embedder` pin below (`EmbeddingModel.get() -> None`) the
    only column that survives is a `PointRevised` content edit's explicit CLEAR
    (#15975) — the graph's revise arm wipes on an encode failure too, so the
    record mirrors that clear rather than deriving nothing.
    """
    recs = RECORDS if records is None else records
    derived: dict[int, Mapping[str, Any]] = {}
    for index, record in enumerate(recs):
        won = rw.derived_embedding_columns(record)
        if won.columns:
            derived[index] = won.columns
    return [(s.sql, list(s.params)) for s in rp.replay_plan(
        recs, org_id=ORG, graph_id=GRAPH, start_seq=first_seq, derived=derived,
    )]


def _tenant_statement(org: str = ORG, graph: str | None = GRAPH) -> tuple[str, list[Any]]:
    """The seam's PROLOGUE — the first of its statements outside the plan.

    The others are ``TENANT_SCOPE_SQL`` (the read-back plus the role posture)
    and, on an ENUMERATED replay, ``CURSOR_PRESENCE_SQL`` (#9190 — whether this
    graph's positions are already ISSUED); ``FakeConnection.statements()``
    filters both out as context while ``executed`` keeps them.

    Named rather than filtered out of the log, so "the seam adds exactly these
    statements of its own, and the first is the tenant" is the assertion instead
    of "the seam's statements minus whatever it happens to add".
    """
    return (rp.TENANT_GUC_SQL, [org, graph])


def _executed(records: list[dict[str, Any]] | None = None, *,
              first_seq: int = 1, org: str = ORG) -> list[tuple[str, list[Any]]]:
    """What a write must execute, in order: the tenant, then the plan."""
    return [*[_tenant_statement(org)], *_plan(records, first_seq=first_seq)]


def _armed(conn: FakeConnection | None = None, **kwargs: Any) -> rw.RecordWriter:
    """A writer armed with a fixed DSN whose driver hook yields `conn`."""
    target = conn if conn is not None else FakeConnection()
    return rw.RecordWriter(dsn="postgresql://record/db",
                           connect=lambda _dsn: target, **kwargs)


@pytest.fixture(autouse=True)
def _no_ambient_dsn(monkeypatch: pytest.MonkeyPatch) -> None:
    """A test must never inherit the developer's real record DSN."""
    monkeypatch.delenv(rw.RECORD_DSN_ENV, raising=False)


@pytest.fixture(autouse=True)
def _no_embedder(monkeypatch: pytest.MonkeyPatch) -> None:
    """No embedder, so the seam emits EXACTLY the plan's columns.

    ⛔ TWO lanes met here with the SAME fix and different mechanisms, and the
    newer one is kept (`#13447`, `origin/main`): the seam enriches a
    derived-entity row with the record's `embedding` column
    (`record_writer.derived_embedding_columns`, `#13220`) and `rp.replay_plan` —
    the ONE declaration this file holds the seam to — does not, because the
    column is an ENRICHMENT derived from an embedder that may be absent. So
    "the seam emits exactly the record plan" is only measurable with the
    derivation OFF, and without a pin the five equality assertions below pass on
    a lane with no model and FAIL on any lane that has one (measured on the
    sibling cut of this same file: GREEN cold, RED warm, 5 failures — the one
    thing a contract pin must never be, a verdict about the runner's cache).

    `EmbeddingModel.get()` → `None` is the documented "uninstalled embedder" arm
    (`compute_embeddings` then answers one `None` per text), so nothing private
    is patched. The threading itself is pinned by
    `test_the_derived_columns_are_the_plans_own_binding` below, with a STUBBED
    derivation — the real encoder's values are
    `tests/test_13220_record_label_embeddings.py`'s subject, not this file's.
    """
    from tortoise import embeddings

    monkeypatch.setattr(embeddings.EmbeddingModel, "get",
                        classmethod(lambda cls, *a, **k: None))


# ════════════════════════════════════════════════════════════════════════════
# 1. THE SEAM EMITS THE RECORD'S PLAN — exactly, and nothing of its own
# ════════════════════════════════════════════════════════════════════════════


def test_the_derived_columns_are_the_plans_own_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A value the RECORD derives rides the PLAN — it is not a second writer.

    `record_writer.write` computes the values the journal cannot carry (#13220:
    an `object` row's vector) and passes them to the plan as ``derived``. Two
    ways that can be wrong, and both are silent: the seam can STOP threading
    them (the row lands with a NULL/graph-only vector — the #13220 gap this
    table exists to document) or it can write them itself, as an extra statement
    (the second fold this whole file refuses). One assertion rules out both,
    because the comparison is equality against `replay_plan` FED THE SAME MAP in
    the same position order.

    The derivation is STUBBED, so the expected column belongs to this test and
    not to whatever embedder the runner happens to have cached: the real
    encoder's values are `tests/test_13220_record_label_embeddings.py`'s
    subject.
    """
    vector = "[0.125, -0.5, 1.0]"

    def _stub(record: Mapping[str, Any]) -> Any:
        if record.get("type") == "ObjectRegistered":
            return rw._DerivedEmbedding(columns={"embedding": vector})
        return rw._DerivedEmbedding()

    monkeypatch.setattr(rw, "derived_embedding_columns", _stub)
    conn = FakeConnection()
    _armed(conn).write(RECORDS, org_id=ORG, graph_id=GRAPH)

    object_index = next(
        i for i, record in enumerate(RECORDS)
        if record["type"] == "ObjectRegistered")
    derived = {object_index: {"embedding": vector}}
    expected = [
        _tenant_statement(),
        *[(s.sql, list(s.params)) for s in rp.replay_plan(
            RECORDS, org_id=ORG, graph_id=GRAPH, start_seq=1, derived=derived)],
    ]
    assert conn.statements() == expected

    # …and the derived value really reached the object's own row, in its own
    # column. ⛔ The equality above cannot carry this: its expectation IS
    # `replay_plan`'s output — the same function the product calls — so a plan
    # that ALSO dropped the column would satisfy the equality while the vector
    # was lost. These three asserts are the anti-loss power: they go RED on a
    # dropped column or a `props`-merged vector, and deleting them re-vacuums
    # this test.
    object_upsert = next(
        (sql, params) for sql, params in conn.statements()
        if sql.startswith("INSERT INTO public.object"))
    assert "object_kind, embedding, props" in object_upsert[0]
    assert object_upsert[1][-2] is not None
    # …and it is NOT merged into `props` (record_projection's "bound AFTER the
    # split" rule): the column carries it, the snapshot does not.
    assert object_upsert[1][-1] == "{}"


def test_the_seam_emits_exactly_the_record_plan() -> None:
    """`replay_plan` is the ONE declaration of journal→record; the seam adds none.

    An extra statement here is a second fold; a missing one is a record the
    boundary silently drops. The assertion is equality over the WHOLE set — the
    tenant prologue first (R6), then the plan, nothing else. (The seam's context
    statements — the ``TENANT_SCOPE_SQL`` verify, and ``CURSOR_PRESENCE_SQL``,
    the #9190 "are this graph's positions already ISSUED" read an ENUMERATED
    replay makes before it numbers anything — are absent from ``statements()`` by
    that identity filter, not by omission.)
    """
    conn = FakeConnection()
    result = _armed(conn).write(RECORDS, org_id=ORG, graph_id=GRAPH)

    assert conn.statements() == _executed()
    assert result.events == len(RECORDS)
    # `statements` counts RECORD mutations (the projection's own definition:
    # every executed statement that is not a journal-position write). Derived
    # from the connection's log, not from the plan, so the count is pinned
    # independently of the number it is compared against. The tenant prologue
    # is not a record mutation, so it is subtracted — exactly one of it.
    assert conn.statements().count(_tenant_statement()) == 1
    # The context statements are outside the plan — and the set is COUNTED from
    # the log here, not restated as a magic number, because it grows when the
    # seam gains a context statement and a stale integer turns this pin into a
    # wrong-arithmetic failure instead of a contract one. The members are the
    # tenant prologue (which `statements()` KEEPS — `_tenant_statement()` is its
    # first expected entry — but which is not a record mutation), the GUC
    # read-back (#9600 review cycle 1), the #9190 counter read an enumerated
    # replay makes first, and the POST-WRITE byte meter's four (`SAVEPOINT` /
    # RPC / `ROLLBACK TO` / `RELEASE`, #12781).
    _context = len(conn.executed) - len(conn.statements()) + 1
    assert _context == 7, (
        "the seam's own statements are the tenant prologue, the GUC read-back, "
        "the #9190 counter read, and the byte meter's four (savepoint, RPC, "
        f"rollback, release) — got {_context}")
    assert result.statements == (
        len(conn.executed) - len(conn.journal_positions) - _context)
    assert result.statements > 0
    # The plan is one journal position per record, always.
    assert len(conn.journal_positions) == len(RECORDS)


def test_every_executed_statement_is_the_tenant_or_the_plan_in_order() -> None:
    """No statement the seam invented beyond the prologue, none reordered."""
    conn = FakeConnection()
    _armed(conn).write(RECORDS, org_id=ORG, graph_id=GRAPH)
    expected = [sql for sql, _ in _executed()]
    assert [sql for sql, _ in conn.statements()] == expected
    # …and the prologue is FIRST, before anything the plan would scope.
    assert conn.statements()[0][0] == rp.TENANT_GUC_SQL


# ════════════════════════════════════════════════════════════════════════════
# 2. IDEMPOTENCE — the same records twice
# ════════════════════════════════════════════════════════════════════════════


def test_replaying_twice_emits_the_same_statements() -> None:
    conn = FakeConnection()
    writer = _armed(conn)
    writer.write(RECORDS, org_id=ORG, graph_id=GRAPH)
    first = conn.statements()
    writer.write(RECORDS, org_id=ORG, graph_id=GRAPH)
    second = conn.statements()[len(first):]
    assert second == first


def test_a_second_replay_adds_no_journal_event_for_an_applied_position() -> None:
    """`#5285`'s rule, moved to the record: replay twice, compare the record.

    The second run EMITS the position insert (the plan is deterministic) and the
    record absorbs it — no duplicate `journal_event` row for a position already
    consumed. Both halves are asserted: emitting nothing would mean the plan had
    changed, and a duplicate row would mean the key had.
    """
    conn = FakeConnection()
    writer = _armed(conn)
    writer.write(RECORDS, org_id=ORG, graph_id=GRAPH)
    positions_after_first = set(conn.journal_positions)
    rows_after_first = len(conn.executed)

    writer.write(RECORDS, org_id=ORG, graph_id=GRAPH)

    assert set(conn.journal_positions) == positions_after_first
    second_run = [p for sql, p in conn.executed[rows_after_first:]
                  if sql.startswith(rp._JOURNAL_INSERT_PREFIX)]
    assert {(p[0], p[1], p[2]) for p in second_run} == positions_after_first
    assert set(conn.absorbed) == positions_after_first


# ════════════════════════════════════════════════════════════════════════════
# 3. TOTALITY SURVIVES THE SEAM
# ════════════════════════════════════════════════════════════════════════════


def test_an_undeclared_record_type_raises_and_executes_no_statement() -> None:
    """A record type with no declared mutation fails the write, untouched.

    The seam wraps every armed-path failure in ONE catchable class so a caller
    has one thing to roll back on; `__cause__` keeps the projection's own type,
    so "totality refused this" stays machine-checkable.
    """
    conn = FakeConnection()
    poison = [{"type": "SomethingNobodyDeclared", "ts": "T", "id": "x"}]

    with pytest.raises(rw.RecordWriteError) as excinfo:
        _armed(conn).write(poison, org_id=ORG, graph_id=GRAPH)

    assert isinstance(excinfo.value.__cause__, rp.UnknownJournalRecordType)
    assert conn.statements() == []
    assert conn.commits == 0 and conn.rollbacks == 0


def test_a_refused_operation_raises_and_executes_no_statement() -> None:
    """A REFUSAL is a failure, not a skip — through the seam too.

    The refusal named here is `EntityMutated op=rename` **with no `id`**: a
    rename names its entity by the stable id (#3590/#9881), so a record carrying
    only a name cannot say WHICH of two same-name entities moved, and patching by
    name would touch 0 rows — or the wrong one — in silence. It is refused where
    the record is known.

    ⚠️ This leg used to stand on the DECLARED refusal (`refused_ops["rename"]`,
    `#3377`/`#4769`) — the record cannot express a rename while `node_key` is the
    name. #9881 removed that premise, so `refused_ops` is now EMPTY and the
    mechanism is pinned separately (`tests/test_record_projection.py::
    test_the_declared_refusal_mechanism_still_refuses`). What this leg still
    proves, unchanged, is the seam's half: the raise is a `RecordWriteError` and
    NOTHING was executed.
    """
    conn = FakeConnection()
    refused = [{"type": "EntityMutated", "ts": "T", "id": None,
                "label": "Object", "op": "rename", "state": {"name": "n2"}}]

    with pytest.raises(rw.RecordWriteError) as excinfo:
        _armed(conn).write(refused, org_id=ORG, graph_id=GRAPH)

    assert isinstance(excinfo.value.__cause__, rp.RecordProjectionError)
    assert conn.statements() == []


def test_a_partial_batch_is_all_or_nothing() -> None:
    """One poison record in the middle of a good batch executes nothing."""
    conn = FakeConnection()
    batch = [*RECORDS[:2], {"type": "SomethingNobodyDeclared", "ts": "T", "id": "x"}]
    with pytest.raises(rw.RecordWriteError):
        _armed(conn).write(batch, org_id=ORG, graph_id=GRAPH)
    assert conn.statements() == []


# ════════════════════════════════════════════════════════════════════════════
# 4. UNARMED IS NAMED — never a silent no-op, never an exception
# ════════════════════════════════════════════════════════════════════════════


def test_not_armed_returns_a_named_outcome_and_touches_nothing() -> None:
    """The default deployment: zero statements, zero connections, no exception.

    §2.0 requires capture to be byte-identical for a deployment that has not
    armed the record, so the seam must not even materialize the plan.
    """
    opened: list[str] = []
    writer = rw.RecordWriter(connect=lambda dsn: opened.append(dsn))

    result = writer.write(RECORDS, org_id=ORG, graph_id=GRAPH)

    assert result.outcome is rw.RecordWriteOutcome.NOT_ARMED
    assert result.applied is False
    assert result.events == 0 and result.statements == 0
    assert result.connection is None
    assert opened == []


def test_a_not_armed_call_reports_the_position_it_did_NOT_consume() -> None:
    """`last_seq` is `first_seq - 1` when nothing was written — never `0`.

    The production shape (#9188) is a caller mid-journal: `first_seq=41` with an
    unarmed record. A `last_seq` of 0 there makes `next_offset = last_seq + 1`
    rewind the caller's watermark to journal position 1 — re-consuming positions
    it had already recorded, which is the renumbering decision 5 forbids.
    The dataclass default hid this for the only offset any test used.
    """
    result = rw.RecordWriter().write(RECORDS, org_id=ORG, graph_id=GRAPH,
                                     first_seq=41)

    assert result.outcome is rw.RecordWriteOutcome.NOT_ARMED
    assert (result.first_seq, result.last_seq) == (41, 40)
    assert result.last_seq + 1 == result.first_seq     # no rewind, no skip


def test_not_armed_is_distinguishable_from_success_and_carries_the_recorded_term() -> None:
    """The caller can tell it apart, and the word is the RECORDED one.

    `not-armed` is a *seam* outcome name; the status word a client-facing
    surface reads is `status_vocabulary`'s `unconfigured` — "off by policy".
    This asserts the two agree with the recorded classifier rather than being
    restated, so the write side cannot drift from the read side.
    """
    unarmed = rw.RecordWriter().write(RECORDS, org_id=ORG, graph_id=GRAPH)
    armed = _armed().write(RECORDS, org_id=ORG, graph_id=GRAPH)

    assert unarmed.status == status_vocabulary.STATUS_UNCONFIGURED
    assert unarmed.status == status_vocabulary.classify(configured=False,
                                                       reached=False)
    assert armed.status == status_vocabulary.STATUS_AVAILABLE
    assert armed.applied is True and unarmed.applied is False
    # No fifth term was minted by the seam.
    assert unarmed.status in status_vocabulary.CLIENT_STATUS_TERMS
    assert armed.status in status_vocabulary.CLIENT_STATUS_TERMS


def test_an_unarmed_seam_does_not_fail_a_capture_over_a_poison_record() -> None:
    """Unarmed must not pay the fold: a type it is not writing cannot fail it."""
    result = rw.RecordWriter().write(
        [{"type": "SomethingNobodyDeclared", "ts": "T", "id": "x"}],
        org_id=ORG, graph_id=GRAPH,
    )
    assert result.outcome is rw.RecordWriteOutcome.NOT_ARMED


def test_a_blank_dsn_is_unarmed_not_malformed() -> None:
    """Unset and blank are the same statement: nothing was declared."""
    assert rw.record_dsn("") is None
    assert rw.record_dsn("   ") is None
    assert rw.RecordWriter(dsn="   ").armed is False


def test_the_dsn_is_resolved_per_call_so_a_late_arming_is_seen(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A process started before the record was armed picks it up (#9187 dec. 2)."""
    writer = rw.RecordWriter(connect=lambda _dsn: FakeConnection())
    assert writer.armed is False

    monkeypatch.setenv(rw.RECORD_DSN_ENV, "postgresql://record/db")
    assert writer.armed is True
    assert writer.write(RECORDS, org_id=ORG, graph_id=GRAPH).applied is True


def test_a_malformed_dsn_raises_and_never_reads_as_unarmed() -> None:
    """A typo must not be silently 'not configured' — and must not leak itself."""
    secret = "mysql://user:hunter2@host/db"
    with pytest.raises(rw.RecordWriteError) as excinfo:
        rw.RecordWriter(dsn=secret).write(RECORDS, org_id=ORG, graph_id=GRAPH)

    message = str(excinfo.value)
    assert "hunter2" not in message
    assert "postgresql://" in message          # the fix is named
    assert "mysql://user" not in message


# ════════════════════════════════════════════════════════════════════════════
# 5. THE SEAM OWNS NO TRANSACTION
# ════════════════════════════════════════════════════════════════════════════


def test_the_seam_never_commits_or_rolls_back() -> None:
    """§3 point 8: a `commit()` here would commit the projection ALONE.

    One transaction spans the journal append (the chokepoint) and this
    projection, so only the caller can own the boundary. Asserted on a
    connection the seam OPENED as well as one that was injected — the hook is
    the same, and a helper that committed "because it opened the connection" is
    exactly the dual write §3 forbids.
    """
    opened = FakeConnection()
    _armed(opened).write(RECORDS, org_id=ORG, graph_id=GRAPH)
    assert (opened.commits, opened.rollbacks) == (0, 0)

    injected = FakeConnection()
    _armed().write(RECORDS, org_id=ORG, graph_id=GRAPH, conn=injected)
    assert (injected.commits, injected.rollbacks) == (0, 0)


def test_an_injected_connection_is_the_callers_to_close() -> None:
    """The seam neither closes nor returns a connection it did not open."""
    injected = FakeConnection()
    result = _armed().write(RECORDS, org_id=ORG, graph_id=GRAPH, conn=injected)
    assert result.connection is None
    assert injected.closed == 0
    assert injected.statements() == _executed()


def test_a_seam_opened_connection_is_handed_back_for_the_caller_to_commit() -> None:
    """The seam resolves the connection; the caller still owns the boundary."""
    conn = FakeConnection()
    result = _armed(conn).write(RECORDS, org_id=ORG, graph_id=GRAPH)
    assert result.connection is conn
    assert conn.commits == 0                   # handed back UNcommitted
    assert conn.closed == 0


# ════════════════════════════════════════════════════════════════════════════
# 6. ARMED-BUT-UNREACHABLE FAILS — it never reads as unarmed
# ════════════════════════════════════════════════════════════════════════════


def test_an_unreachable_record_fails_the_write_instead_of_reading_as_unarmed() -> None:
    """`degraded` (configured, down) must never collapse into `unconfigured`.

    Truth-first (§3/§17.1): a capture that reports success while the record is
    unreachable claims a durability that did not happen. The failure is loud,
    it is the seam's one catchable class, and the cause is preserved unchanged.
    """
    def refuse(_dsn: str) -> Any:
        raise OSError("connection refused")

    writer = rw.RecordWriter(dsn="postgresql://record/db", connect=refuse)

    with pytest.raises(rw.RecordWriteError) as excinfo:
        writer.write(RECORDS, org_id=ORG, graph_id=GRAPH)

    assert isinstance(excinfo.value.__cause__, OSError)
    # And the condition is the recorded OUTAGE term, not the set-up gap.
    assert status_vocabulary.classify(configured=True, reached=False) == (
        status_vocabulary.STATUS_DEGRADED)


def test_an_execution_failure_propagates_wrapped_with_the_cause_intact() -> None:
    """A Postgres error mid-plan is a failed write, not a partial success."""
    class Exploding(FakeConnection):
        def cursor(self) -> FakeCursor:
            raise RuntimeError("server closed the connection unexpectedly")

    with pytest.raises(rw.RecordWriteError) as excinfo:
        _armed(Exploding()).write(RECORDS, org_id=ORG, graph_id=GRAPH)
    assert isinstance(excinfo.value.__cause__, RuntimeError)


def test_a_failed_write_disposes_of_the_connection_the_seam_opened() -> None:
    """The seam closed what it opened and could not use — the caller has no handle.

    On failure the caller receives an exception, never `RecordWrite.connection`,
    so it can neither roll back nor close the connection the seam opened for
    itself. Leaving it open orphans a live connection, its aborted server-side
    transaction and its backend slot for as long as the exception is held (which
    is exactly what `exc_info` logging, telemetry and retry wrappers do) — and
    on a degraded record this repeats per capture. Closing aborts the
    transaction, the only outcome left once nobody can see it.
    """
    class Exploding(FakeConnection):
        def cursor(self) -> FakeCursor:
            raise RuntimeError("server closed the connection unexpectedly")

    conn = Exploding()
    with pytest.raises(rw.RecordWriteError):
        _armed(conn).write(RECORDS, org_id=ORG, graph_id=GRAPH)

    assert conn.closed == 1
    assert (conn.commits, conn.rollbacks) == (0, 0)   # disposal is a close only


def test_a_failed_write_never_closes_the_callers_injected_connection() -> None:
    """An injected connection outlives the failure: the caller still owns it.

    The counterpart pin. Closing a handle the caller is mid-transaction on would
    abort work the seam knows nothing about — and would silently discard the
    journal append that shares that transaction.
    """
    class Exploding(FakeConnection):
        def cursor(self) -> FakeCursor:
            raise RuntimeError("deadlock detected")

    injected = Exploding()
    with pytest.raises(rw.RecordWriteError):
        _armed().write(RECORDS, org_id=ORG, graph_id=GRAPH, conn=injected)

    assert injected.closed == 0
    assert (injected.commits, injected.rollbacks) == (0, 0)


def test_a_refused_batch_also_disposes_of_the_opened_connection() -> None:
    """Totality refuses BEFORE any statement — the connection is still the seam's.

    A refusal is the common armed-path failure on a bad record type, and it must
    not leak the connection either.
    """
    conn = FakeConnection()
    batch = [*RECORDS[:2], {"type": "SomethingNobodyDeclared", "ts": "T",
                            "id": "x"}]

    with pytest.raises(rw.RecordWriteError) as excinfo:
        _armed(conn).write(batch, org_id=ORG, graph_id=GRAPH)

    assert isinstance(excinfo.value.__cause__, rp.RecordProjectionError)
    assert conn.statements() == []
    assert conn.closed == 1


# ════════════════════════════════════════════════════════════════════════════
# 7. THE POSITION WATERMARK IS THE CALLER'S
# ════════════════════════════════════════════════════════════════════════════


def test_the_watermark_is_the_callers_journal_offset() -> None:
    """A later segment keeps its own positions — it is not renumbered to 1..N.

    Renumbering is how a record would claim to have consumed positions it never
    saw: `ON CONFLICT DO NOTHING` on `(org_id, graph_id, seq)` would absorb the
    writes and the position log would lie.
    """
    conn = FakeConnection()
    result = _armed(conn).write(RECORDS, org_id=ORG, graph_id=GRAPH, first_seq=41)

    assert conn.statements() == _executed(first_seq=41)
    assert sorted(p[2] for p in conn.journal_positions) == [41, 42, 43]
    assert result.first_seq == 41
    assert result.last_seq == 43


def test_two_segments_do_not_overwrite_each_others_positions() -> None:
    """The 9187 failure mode, made executable: batches never collide."""
    conn = FakeConnection()
    writer = _armed(conn)
    writer.write(RECORDS, org_id=ORG, graph_id=GRAPH, first_seq=1)
    writer.write(RECORDS, org_id=ORG, graph_id=GRAPH,
                 first_seq=1 + len(RECORDS))
    assert sorted(p[2] for p in conn.journal_positions) == [1, 2, 3, 4, 5, 6]
    assert conn.absorbed == []


def test_a_re_run_after_a_crash_repays_the_same_positions() -> None:
    """Same offset ⇒ same positions ⇒ the retry is absorbed, not duplicated."""
    conn = FakeConnection()
    writer = _armed(conn)
    writer.write(RECORDS, org_id=ORG, graph_id=GRAPH, first_seq=41)
    # A crash between the two calls commits nothing and loses nothing durable:
    # the journal is append-only, so the retry re-derives the same offset.
    writer.write(RECORDS, org_id=ORG, graph_id=GRAPH, first_seq=41)
    assert len(conn.journal_positions) == len(RECORDS)
    assert set(conn.absorbed) == {(ORG, GRAPH, seq)
                                  for seq in range(41, 41 + len(RECORDS))}


def test_the_default_position_reproduces_the_previous_plan() -> None:
    """Preserve the original journal positions and the order of their writes.

    The checked-in snapshot started with the plan emitted by ``ecc7bc8ca``
    before #9187 added ``start_seq``. Entity columns have evolved since then.
    Compare entity inserts by destination and key, and keep the full journal
    entries to catch changes to offsets, payloads, and conflict policies.
    """
    pinned = json.loads(_PRE_9187_PLAN.read_text())
    assert pinned["generated_from_commit"] == "ecc7bc8ca"
    assert pinned["records"] == RECORDS
    assert pinned["plan"]

    def position_contract(sql, params):
        if sql.startswith("INSERT INTO public.node_identity "):
            return "identity", list(params), sql.partition(" ON CONFLICT ")[2]
        if sql.startswith("INSERT INTO public.point "):
            return "point", list(params[:4]), sql.partition(" ON CONFLICT ")[2].partition(" DO ")[0]
        return sql, list(params)

    expected = [position_contract(sql, params) for sql, params in pinned["plan"]]
    for kwargs in ({}, {"start_seq": 1}):
        plan = rp.replay_plan(RECORDS, org_id=ORG, graph_id=GRAPH, **kwargs)
        assert [position_contract(s.sql, s.params) for s in plan] == expected


def test_a_position_below_one_is_refused() -> None:
    """Position 0 is not a journal position; the contract refuses it."""
    with pytest.raises(rw.RecordWriteError) as excinfo:
        _armed().write(RECORDS, org_id=ORG, graph_id=GRAPH, first_seq=0)
    assert isinstance(excinfo.value.__cause__, rp.RecordProjectionError)


# ════════════════════════════════════════════════════════════════════════════
# 8. THE SEAM IS CHEAP WHEN THERE IS NOTHING TO DO, AND DB-FREE BY IMPORT
# ════════════════════════════════════════════════════════════════════════════


def test_an_empty_batch_is_applied_without_opening_a_connection() -> None:
    """Armed with nothing to write must not cost a round trip."""
    opened: list[str] = []
    result = rw.RecordWriter(dsn="postgresql://record/db",
                             connect=lambda dsn: opened.append(dsn)).write(
        [], org_id=ORG, graph_id=GRAPH)

    assert result.outcome is rw.RecordWriteOutcome.APPLIED
    assert (result.events, result.statements) == (0, 0)
    assert result.last_seq == result.first_seq - 1
    assert opened == []
    # `.status` is `available` here — recorded as a DECISION, not as an observed
    # reachability: nothing was required of the store, so no probe happened, and
    # `empty` ("a read returned no rows") would be equally untrue. Pinned so the
    # term cannot drift into a claim that the store was reached.
    assert result.status == status_vocabulary.STATUS_AVAILABLE


def test_importing_the_seam_pulls_in_no_database_driver() -> None:
    """The driver lives inside `_default_connect` — that is the DB-free pin.

    `record_projection` is stdlib-only by design; the seam is where a driver
    choice is ALLOWED to live, and it must not become a driver import that every
    capture lane pays for.
    """
    assert not hasattr(rw, "psycopg2")
    assert "psycopg2" not in vars(rw)


def test_the_one_call_form_is_the_same_contract() -> None:
    """`write_records` is a spelling of the seam, not a second implementation."""
    conn = FakeConnection()
    writer = rw.RecordWriter(dsn="postgresql://record/db", connect=lambda _d: conn)
    result = rw.write_records(RECORDS, org_id=ORG, graph_id=GRAPH, writer=writer)
    assert result.applied is True
    assert conn.statements() == _executed()
    assert (conn.commits, conn.rollbacks) == (0, 0)



def test_the_seam_refuses_a_call_that_cannot_name_its_tenant() -> None:
    """#9192 ask 2 one layer up: the SEAM's signature cannot lose the pair.

    The fold's refusal leg covers `mutations_for`/`replay_plan`/`replay`. What a
    production caller actually touches is `RecordWriter.write` /
    `write_records`, and no leg in this tree calls either one without a tenant —
    so before this leg, a signature default added HERE was caught by nothing:
    measured, `org_id: str = "a-literal-default"` on `RecordWriter.write` left
    every other leg green.

    Each coordinate on its own, for the reason the fold's leg states: a default
    on one leaves the other required, so a check that only drops the pair
    together stays green. Binding is done on the SIGNATURE, not by calling and
    catching a bare `TypeError` — that would also pass on `unexpected keyword
    argument` if a coordinate were RENAMED (measured), so the both-present
    `bind` above is the control. Nothing is called, so no connection is needed
    and nothing is written.
    """
    for target, args in (
        (rw.RecordWriter.write, (None, RECORDS)),
        (rw.write_records, (RECORDS,)),
    ):
        signature = inspect.signature(target)
        # The positive control, so a renamed coordinate cannot pass this leg:
        # `bind` only succeeds if BOTH are present under those names.
        signature.bind(*args, org_id="org_a", graph_id="graph_a")
        for drop in ("org_id", "graph_id"):
            kwargs: dict[str, Any] = {"org_id": "org_a", "graph_id": "graph_a"}
            del kwargs[drop]
            with pytest.raises(TypeError):
                signature.bind(*args, **kwargs)

# ════════════════════════════════════════════════════════════════════════════
# 9. TENANCY AT THE WRITE SITE — the pair is the CALLER's, never the process's
# ════════════════════════════════════════════════════════════════════════════


def _flat(statements: list[tuple[str, list[Any] | None]]) -> list[Any]:
    """Every bound parameter of an executed statement set, flattened."""
    return [value for _sql, params in statements for value in (params or [])]


def _assert_binds_tenant(statements: list[tuple[str, list[Any] | None]],
                         tenant: tuple[str, str]) -> None:
    """Every executed statement binds `tenant` at every tenant binding site.

    ONE definition of "this statement is scoped to that tenant": the fold's own
    `tests/test_record_projection.py::_assert_binds`, applied to the statements
    this seam executed. Restating it here would be a second rule, and the
    obvious restatement — find the pair adjacent in the parameters — is not the
    contract: a legitimate `WHERE graph_id = %s AND org_id = %s` (the same two
    values in a different predicate order) satisfies tenancy and would be
    accused of escaping it. `_assert_binds` maps each column to its own site,
    so PREDICATE order is not part of the rule (a layer INSERT's column-list
    order is pinned separately, positionally).

    The tenant prologue (R6) is excluded from that fold rule and pinned on its
    OWN terms instead: it is not a layer statement and names no column, because
    the tenant IS the value it binds — `set_config('app.current_org_id', <org>)`.
    So the rule it must satisfy is different and stricter: present exactly once,
    first, carrying THIS call's org id and no other. Filtering it out silently
    would be the hole; asserting it explicitly is why the seam cannot set a GUC
    that disagrees with the rows it is about to write.
    """
    _assert_binds(
        [rp.Statement(sql, tuple(params or ()))
         for sql, params in statements if sql != rp.TENANT_GUC_SQL],
        tenant,
    )
    prologue = [list(params or ()) for sql, params in statements
                if sql == rp.TENANT_GUC_SQL]
    assert prologue == [[tenant[0], tenant[1]]], (
        "the tenant prologue must appear exactly once and bind THIS call's org "
        f"id (then its graph id for the cursor probe) — got {prologue!r} for "
        f"tenant {tenant!r}"
    )


def test_two_tenants_through_the_seam_never_cross_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#9192 ask 3, at the layer a caller names its tenant at.

    Two tenants in ONE process, writing the same journal segment on the same
    connection, in sequence — the shape the hosted lane produces (one SDK per
    tenant graph, one process-wide capture executor). The environment is
    pointed at a THIRD tenant for both calls, which is what makes the leg more
    than a restatement of the call: an env fallback has one value for every
    tenant the process serves, so if it ever outranked the caller, one of these
    two assertions must fail.

    ⚠️ Scope, stated so the pin is not over-read: this proves the pair cannot be
    SUBSTITUTED for a call's own. It does not prove a multi-tenant process
    cannot ARM from env — this module has no tenant env pair and no ContextVar
    to arm from, so pinning it belongs to #9192's own ask 2.
    """
    monkeypatch.setenv("TORTOISE_RECORD_ORG_ID", "env_org")
    monkeypatch.setenv("TORTOISE_RECORD_GRAPH_ID", "env_graph")

    conn = FakeConnection()
    writer = _armed(conn)

    writer.write(RECORDS, org_id="org_a", graph_id="graph_a")
    written_for_a = conn.statements()
    writer.write(RECORDS, org_id="org_b", graph_id="graph_b")
    written_for_b = conn.statements()[len(written_for_a):]

    assert written_for_a and written_for_b, "a call executed nothing — vacuous"
    for statements, tenant, other in (
        (written_for_a, ("org_a", "graph_a"), ("org_b", "graph_b")),
        (written_for_b, ("org_b", "graph_b"), ("org_a", "graph_a")),
    ):
        _assert_binds_tenant(statements, tenant)
        values = _flat(statements)
        assert other[0] not in values and other[1] not in values, (
            f"{other} leaked into the statements written for {tenant}"
        )
        assert "env_org" not in values and "env_graph" not in values, (
            f"the environment's tenant reached the statements written for "
            f"{tenant} — an ambient tenant outranked the call"
        )
