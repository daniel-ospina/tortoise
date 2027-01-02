"""#16417 — choice-set journal records must project into the record.

Regression: canonical MCP decision-wiring verbs (`tortoise_choices` and
`tortoise_link_entities(..., relation='IMPL'|'NAND', operator=True)`) emit
`SetCreated` / `MemberAdded` / `MemberRetired` journal records. Before the fix
those three types were missing from `record_projection.RECORD_MUTATIONS` /
`JOURNAL_EVENT_TYPES`, so a record-armed deployment refused the write at replay
time with `UnknownJournalRecordType` (`plan_refused`).

The test drives REAL live writes through the SDK, takes the journal records the
SDK actually emitted, replays them through `RecordWriter.write(...,
allocate=True)` and `record_projection.replay_plan(..., allocate=True)`, and
folds the persisted record payloads back through
`choice_sets.fold_journal` to prove the projection is faithful.

Runnable:
  uv run python tools/test_lane.py run -- tests/test_16417_choice_sets_record_projection.py -q
"""
from __future__ import annotations

import json

import pytest

from tests._record_driver_doubles import Psycopg2ConnectionDouble
from tortoise import choice_sets as cs
from tortoise import event_record
from tortoise import record_allocator as ra
from tortoise import record_projection as rp
from tortoise import record_writer as rw
from tortoise.sdk import TortoiseSDK


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the lane deterministic: no embedder, and graph-mode journal reads."""
    from tortoise import embeddings

    monkeypatch.setattr(embeddings.EmbeddingModel, "get",
                        classmethod(lambda cls, *a, **k: None))
    # `choice_sets.read_journal` switches to the record reader when this is set;
    # an ambient override would make this lane depend on the host's cutover mode.
    monkeypatch.delenv(event_record.MODE_ENV, raising=False)


class _RecordingCursor:
    """A DB-API cursor that records statements and answers the replay prologue."""

    def __init__(self, conn: _RecordingConnection) -> None:
        self._conn = conn
        self._last_sql = ""
        self._last_params: tuple | list | None = None

    def execute(self, sql: str, params=None) -> None:
        values = list(params) if params is not None else None
        self._conn.executed.append((sql, values))
        self._last_sql = sql
        self._last_params = values
        if sql in rp.TENANT_GUC_PROLOGUE_SQLS and params:
            self._conn.guc = params[0]

    def fetchone(self):
        if self._last_sql == ra.ISOLATION_SQL:
            return (ra.READ_COMMITTED,)
        if self._last_sql == rp.TENANT_SCOPE_SQL:
            return (self._conn.guc, False)
        return (self._conn.guc,)

    def fetchall(self):
        if self._last_sql.startswith(ra.ALLOCATION_STATEMENT_PREFIX):
            n = int(self._last_params[3])
            return [(i,) for i in range(1, n + 1)]
        return []

    def close(self) -> None:
        pass

    def __enter__(self) -> _RecordingCursor:
        return self

    def __exit__(self, *exc_info) -> bool:
        self.close()
        return False


class _RecordingConnection(Psycopg2ConnectionDouble):
    """A connection that records what the armed seam executed."""

    def __init__(self) -> None:
        self.executed: list[tuple[str, list | None]] = []
        self.guc = None

    def cursor(self) -> _RecordingCursor:
        return _RecordingCursor(self)


def _drive_live_choice_set_writes(tmp_path):
    """Run the canonical decision-wiring verbs on a real embedded SDK lane."""
    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "choice_sets.db"),
        event_log_path=str(events / "events.jsonl"),
    )
    try:
        source = sdk._create_point("statement", "Source claim")["id"]
        alt_a = sdk._create_point("statement", "Alternative A")["id"]
        alt_b = sdk._create_point("statement", "Alternative B")["id"]
        draft = sdk._create_point("statement", "Draft member",
                                  status="draft")["id"]
        extra = sdk._create_point("statement", "Extra claim")["id"]

        created = sdk._choice_set_write(
            operation="add", word="mutuallyExclusive",
            source=source, members=[alt_a, alt_b, draft],
        )
        assert created["ok"], created
        set_id = created["set_id"]
        retired = sdk._choice_set_write(
            operation="retire", set=set_id, retire=[alt_a],
        )
        assert retired["ok"], retired

        # Operator wiring through the two canonical doors, including
        # promote_source=True on a choice-set member (`alt_b`), on pairs the
        # set itself has not priced (the set's pairs carry NAND already).
        created_op = sdk._create_operator(
            "IMPL", draft, [extra], label="hasPart", promote_source=True,
        )
        assert created_op
        linked_impl = sdk.link_entities(
            relation="IMPL", from_id=alt_b, to_id=extra, operator=True,
            promote_source=True,
        )
        assert linked_impl
        linked_nand = sdk.link_entities(
            relation="NAND", from_id=alt_b, to_id=draft, operator=True,
            promote_source=True,
        )
        assert linked_nand
        operator_ids = {
            str(op["id"]) for op in (created_op, linked_impl, linked_nand)
        }

        proj = sdk._get_proj()
        live = cs.fold_journal(cs.read_journal(proj))
        records = [
            json.loads(line)
            for line in (events / "events.jsonl").read_text().splitlines()
            if line.strip()
        ]
    finally:
        sdk.close()
    return (records, live, set_id, source, alt_a, alt_b, draft, operator_ids)


def test_choice_set_and_operator_writes_replay_without_unknown_types(tmp_path):
    """Every emitted record replays; the persisted journal reproduces live state."""
    (records, live, set_id, source, alt_a, alt_b, draft,
     operator_ids) = _drive_live_choice_set_writes(tmp_path)
    emitted_types = {record["type"] for record in records}
    assert set(cs.JOURNAL_TYPES) <= emitted_types, (
        f"the live writes did not emit every choice-set record kind: "
        f"{sorted(emitted_types)}"
    )
    operator_added_ids = {
        (record.get("point") or {}).get("id")
        for record in records if record["type"] == "OperatorAdded"
    }
    assert operator_ids <= operator_added_ids, (
        "the canonical operator-wiring calls did not reach the journal as "
        "OperatorAdded records"
    )

    # ── replay_plan(allocate=True): totality + one journal allocation row ────
    plan = rp.replay_plan(records, org_id="org_16417", graph_id="graph_16417",
                         allocate=True)
    allocation = [
        statement for statement in plan
        if statement.sql.startswith(ra.ALLOCATION_STATEMENT_PREFIX)
    ]
    assert len(allocation) == 1, "the allocated plan must end in one allocation"
    assert allocation[0] is plan[-1], (
        "the allocation statement must be LAST in the plan"
    )
    assert "INSERT INTO public.journal_event" in allocation[0].sql

    # No choice-set record produces a layer-table statement: membership lives
    # in :GraphEvent rows (`public.graph_event`), not a record layer table.
    for choice_set_type in cs.JOURNAL_TYPES:
        sample = next(r for r in records if r["type"] == choice_set_type)
        assert rp.mutations_for(sample, org_id="org_16417",
                                graph_id="graph_16417") == [], (
            f"{choice_set_type} declared a record-layer mutation"
        )

    # Every emitted choice-set record lands in public.journal_event with its
    # full payload.
    event_types, payloads = allocation[0].params[0], allocation[0].params[1]
    assert event_types == [r["type"] for r in records]
    expected_journal: dict[str, list[tuple[dict, dict]]] = {
        r["type"]: [] for r in records if r["type"] in cs.JOURNAL_TYPES
    }
    for index, record in enumerate(records):
        if record["type"] not in cs.JOURNAL_TYPES:
            continue
        persisted = json.loads(payloads[index])
        assert persisted == json.loads(rp.journal_payload(record))
        expected_journal[record["type"]].append((record, persisted))
        assert persisted["id"] == set_id
        assert persisted["setId"] == set_id
        assert persisted["recordKind"] == cs.RECORD_KIND[record["type"]]
    assert all(expected_journal[t] for t in cs.JOURNAL_TYPES), expected_journal
    set_created = [payload for _, payload in expected_journal["SetCreated"]]
    assert any(
        payload["source"] == source
        and payload["word"] == "mutuallyExclusive"
        and payload["charge"] == "NAND"
        for payload in set_created
    ), set_created
    added_members = {
        payload["member"] for _, payload in expected_journal["MemberAdded"]
    }
    assert {alt_a, alt_b, draft} <= added_members, added_members
    assert all(
        isinstance(payload.get("operator_ids"), list)
        for _, payload in expected_journal["MemberAdded"]
    )
    retired_members = {
        payload["member"] for _, payload in expected_journal["MemberRetired"]
    }
    assert alt_a in retired_members, retired_members

    # ── the armed seam: RecordWriter + allocate=True applies with 0 refusals ─
    conn = _RecordingConnection()
    result = rw.RecordWriter(dsn="postgresql://record/db").write(
        records, org_id="org_16417", graph_id="graph_16417",
        conn=conn, allocate=True,
    )
    assert result.outcome is rw.RecordWriteOutcome.APPLIED, result
    assert result.events == len(records)

    executed_allocation = [
        params for sql, params in conn.executed
        if sql.startswith(ra.ALLOCATION_STATEMENT_PREFIX)
    ]
    assert len(executed_allocation) == 1
    executed_types, executed_payloads = (
        executed_allocation[0][0], executed_allocation[0][1],
    )
    assert executed_types == [r["type"] for r in records]

    # ── persisted journal_event rows fold to the exact live choice-set state ─
    persisted_rows = [
        cs.JournalRow(seq=seq, event_id=f"e{seq}", type=event_type,
                      payload=json.loads(payload))
        for seq, (event_type, payload) in enumerate(
            zip(executed_types, executed_payloads, strict=True), start=1)
        if event_type in cs.JOURNAL_TYPES
    ]
    folded = cs.fold_journal(persisted_rows)
    assert set(folded) == set(live)
    state = folded[set_id]
    live_state = live[set_id]
    assert state.source == source and live_state.source == source
    assert state.word == "mutuallyExclusive"
    assert state.charge == "NAND"
    assert alt_a in state.retired, "the retired member must fold as retired"
    assert alt_b in state.live and draft in state.live
    assert state.live == live_state.live
    assert state.retired == live_state.retired
    assert state.snapshot_for(alt_b) == live_state.snapshot_for(alt_b)
    assert sorted(state.inventory) == sorted(live_state.inventory)
    assert state.inventory, "the live set should own at least one pair operator"


def test_removing_a_choice_set_record_type_reddens_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mutation sensitivity: each of the three types is load-bearing."""
    samples = {
        "SetCreated": {
            "type": "SetCreated", "ts": "2026-12-16T00:00:00Z", "id": "cs_1",
            "setId": "cs_1", "recordKind": "setCreated", "source": "p1",
            "word": "mutuallyExclusive", "charge": "NAND",
        },
        "MemberAdded": {
            "type": "MemberAdded", "ts": "2026-12-16T00:00:00Z", "id": "cs_1",
            "setId": "cs_1", "recordKind": "memberAdded", "member": "p1",
            "operator_ids": ["op1"],
        },
        "MemberRetired": {
            "type": "MemberRetired", "ts": "2026-12-16T00:00:00Z", "id": "cs_1",
            "setId": "cs_1", "recordKind": "memberRetired", "member": "p1",
        },
    }
    for record_type, record in samples.items():
        with monkeypatch.context() as patch:
            patch.delitem(rp.RECORD_MUTATIONS, record_type)
            with pytest.raises(rp.UnknownJournalRecordType) as excinfo:
                rp.replay_plan([record], org_id="o", graph_id="g",
                               allocate=True)
            assert record_type in str(excinfo.value), (
                f"the refusal did not name the missing type {record_type}"
            )
