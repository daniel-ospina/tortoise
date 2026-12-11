"""#14560 — where an operator's vector actually lives, MEASURED on a real graph.

THE ISSUE, AND THE THREE CAUSES IT NAMED. On the production record, 17,899 rows of
`public.point` with `is_operator = true` carried NO `embedding_vec`, while 51,221
non-operator rows did. The issue offered three explanations: (a) the entity folds
skip operators, (b) a key mismatch between the record's operator rows and the
graph's `:Point` operator nodes, (c) `operator` is not addressable by the backfill's
label set.

WHAT IS TRUE, and each line below is executed rather than argued:

* **(a), in a sharper form than the issue states.** No fold ever gives a pure
  operator a vector IN EITHER STORE. `create_operator` writes
  `{id, is_operator, op_type, direction, …}` and no `embedding`; operators store no
  CONTENT (`#548`), so there is nothing to embed; and `_upsert_point_props` guards
  BOTH the restore arm and the compute arm on `not op`. The journal snapshot the
  write emits is the graph read-back, so it carries no VECTOR either — and the column
  is not absent: `sdk._emit_event` forces `embedding` present on every snapshot it
  journals (`sdk.py` → `clean.setdefault("embedding", None)`, `#5004` "presence is
  ownership"), so the record's INSERT for that row binds `embedding` to NULL. ⛔ THAT
  NULL IS THE MECHANISM, not a lost value: the vector was never produced, so there was
  nothing for the write to drop.
* **(b) is DISPROVED.** Both legs key the same `id`: `LABEL_SERVED["operator"]` is
  `("point", "id", …)` and the backfill's `:Point` population is `("point", "Point",
  "id")`. Nothing is mis-keyed; there is simply nothing on the graph side to pair.
* **(c) is TRUE BUT NOT THE CAUSE of the zero,** and it is not a fill gap either: an
  operator IS a `:Point` node in `public.point`, so the EXISTING `--label Point`
  population already copies every vector-bearing operator — measured here as the
  hybrid case. `--label operator` is not selectable, which is a REPORTING gap only.

WHAT THE ZERO ACTUALLY EXPOSED is the fourth thing: `operator`'s coverage gate was
UNSATISFIABLE. The record numerator applies the operator predicate (`#13630`) while
the graph denominator counted the whole `:Point` label, so 17,899 operator rows could
never be `>= 39,662` vector-bearing Points — no backfill could ever close it, and
`operator` gates `:Point`'s strip through `label_write_gate`. `#14560`'s fix is
`record_vector.GRAPH_KIND_FILTER`: one declaration, the Cypher twin of the SQL
predicate, applied by `projection._label_vector_count` — so the comparison is
like-for-like and the empty slice verifies as TRIVIAL with its reason naming why
there is nothing to copy. The denominator half is pinned there
(`tests/test_13610_graph_vector_copy.py`); THIS file pins the POPULATION half on a
real engine, because the denominator claim is only as good as the fact that a real
`create_operator` write carries no vector.

Run (docker lane — provides `TORTOISE_DB_URI`)::

    uv run python tools/test_lane.py run -- tests/test_14560_operator_vectors.py -v
"""
from __future__ import annotations

import json
import uuid

import pytest

from tests._live_utils import _skip_unless_live_uri
from tortoise import record_projection, record_vector
from tortoise.sdk import TortoiseSDK
from tortoise.search_engine import reset_circuit_breakers

_DIM = 384
_OPERATOR_KIND = "(n.is_operator = true OR n.op_type IS NOT NULL)"


# ── plumbing ───────────────────────────────────────────────────────────────

@pytest.fixture()
def sdk():
    """A fresh docker graph per test (unique name → no cross-test bleed)."""
    _skip_unless_live_uri()
    reset_circuit_breakers()
    s = TortoiseSDK(graph_name=f"test_14560_operator_{uuid.uuid4().hex[:8]}")
    try:
        yield s
    finally:
        reset_circuit_breakers()
        s.close()


@pytest.fixture()
def journalled_sdk(tmp_path):
    """The same fresh graph, but with a REAL journal configured.

    ⛔ EVERY ARM ABOUT THE RECORD'S SHAPE RUNS HERE, because a hook CANNOT answer it.
    `_emit_event` receives the CALLER's dict, COPIES it, and forces `embedding` present
    before journalling (`tortoise/sdk.py` → `clean.setdefault("embedding", None)`,
    `#5004`). An arm that grades the argument therefore measures the caller's INTENT: a
    MUTANT that deletes the forcing — or that strips the vector on the way into the
    journal — leaves it GREEN. The default `sdk` fixture has NO journal
    (`event_log_path=None`), which is exactly why that chokepoint is unreachable there,
    so the arm that makes a claim about the RECORD runs here instead, against the JSONL
    the production write actually appends.
    """
    _skip_unless_live_uri()
    reset_circuit_breakers()
    s = TortoiseSDK(graph_name=f"test_14560_operator_{uuid.uuid4().hex[:8]}",
                    event_log_path=str(tmp_path / "events.jsonl"))
    try:
        yield s, tmp_path / "events.jsonl"
    finally:
        reset_circuit_breakers()
        s.close()


def _journalled_record(path, type_: str) -> dict:
    """The LAST record of ``type_`` in the JSONL the SDK actually appended.

    Read back off disk rather than reconstructed: the point of the arm that calls this is
    to grade what the production write JOURNALLED, so anything assembled in the test would
    certify itself.
    """
    for line in reversed(path.read_text(encoding="utf-8").splitlines()):
        if not line.strip():
            continue
        record = json.loads(line)
        if record.get("type") == type_:
            return record
    raise AssertionError(
        f"no `{type_}` record was journalled to {path} — the journal is not being written, "
        "so this arm would otherwise assert against nothing")


def _vector(hot: int = 3) -> list[float]:
    """A unit-basis vector: a value nobody could confuse for a computed one."""
    values = [0.0] * _DIM
    values[hot] = 1.0
    return values


def _graph_vector_counts(sdk) -> tuple[int, int]:
    """``(whole :Point label, operator-kind subset)``, both vector-bearing.

    Read through the guarded handle's ``ro_query`` rather than its ``query``: the
    statement is a READ, and ``ro_query`` says so at the call site. Both spellings were proposed by
    the two lanes that had to repair `#14548`'s residue RATCHET here, and this one wins because the
    census stays INDEPENDENT — `_label_vector_count` is the production door these very tests grade,
    so counting with it would make the population claim and the thing it measures the same call.
    ⛔ Never by naming an untyped handle ``sdk_g``: that satisfies the sweep's spelling heuristic and
    then REWRITES ``sdk_g.query(`` into the SDK's private name, which is wrong for a FalkorDB handle.
    """
    proj = sdk._get_proj()
    whole = proj.g.ro_query("MATCH (n:Point) WHERE n.embedding IS NOT NULL "
                            "RETURN count(n)").result_set[0][0]
    kinded = proj.g.ro_query(f"MATCH (n:Point) WHERE n.embedding IS NOT NULL "
                             f"AND {_OPERATOR_KIND} RETURN count(n)").result_set[0][0]
    return int(whole), int(kinded)


def _point_insert_columns(record: dict) -> str:
    """The COLUMN LIST of the `public.point` INSERT a journal record produces.

    Read out of the statement rather than inferred from a row: the record is a fold,
    so the columns it writes are the whole of what the record can hold.
    """
    statements = record_projection.mutations_for(
        record, org_id="org_14560", graph_id="graph_14560")
    for statement in statements:
        sql = getattr(statement, "sql", None) or (
            statement[0] if isinstance(statement, (tuple, list)) else str(statement))
        if sql.startswith("INSERT INTO public.point "):
            return sql.split("(", 1)[1].split(")", 1)[0]
    raise AssertionError(
        "no `public.point` INSERT was produced — the record projection's shape has "
        f"moved, so this measurement would pass vacuously ({len(statements)} "
        "statement(s))")


# ── the measurement ────────────────────────────────────────────────────────

def test_the_point_table_CAN_hold_a_vector_so_the_absence_below_means_something(
        journalled_sdk):
    """The control the operator arm rests on: a vector-bearing Point lands its vector.

    ⛔ THE CONTROL'S JOB is to separate "the operator's column is bound to NULL" from
    "no INSERT ever carries an `embedding` column" — the distinction the operator arm's
    two halves assert. So it must FAIL if a vector is lost on the way into the record,
    which means it grades the JOURNALLED snapshot (`journalled_sdk`), not the dict the
    caller handed `_emit_event`: that dict already carries the vector, so an arm reading
    it stays GREEN under a write that strips the vector from the journalled copy.
    """
    columns = record_projection.table_columns()["point"]
    assert "embedding" in columns, sorted(columns)
    assert "embedding_vec" in columns, sorted(columns)

    sdk, journal_path = journalled_sdk
    vector = _vector()
    sdk._create_point("statement", "a plain claim carries a vector", embedding=vector)
    record = _journalled_record(journal_path, "PointAdded")
    snapshot = record.get("point") or {}
    assert snapshot.get("embedding") == pytest.approx(vector), (
        "a plain Point's vector did not survive into the JOURNALLED record — then the "
        "operator arm below is vacuously green and grades nothing: "
        f"{sorted(snapshot)}")
    assert "embedding" in _point_insert_columns(record).split(", "), (
        "a plain Point's JOURNALLED vector did not reach the record's INSERT — then the "
        "operator arm below is vacuously green and grades nothing")
    # ⛔ THE ASSERTIONS ABOVE ARE THE CONTROL'S TEETH. An `assert point["id"]` stood
    # here and could not red under any mutation of this diff (the SDK always returns an
    # id), so it was dead weight rather than a third grade — #14560 review, advisory 2.


def test_a_pure_operator_carries_no_vector_in_either_store(journalled_sdk):
    """THE MEASURED FACT the diagnosis rests on: nothing is lost, because nothing exists.

    A `create_operator` Point lands on the graph with NO `embedding` (operators store
    no content, `#548`), its read-back carries none, and the record the journal holds
    carries `embedding: None` — the column present (`#5004`'s presence contract) and
    bound to NULL, never a vector the write dropped. That is the whole of the "17,899
    operator rows with 0 vectors": there is no vector in either store to lose, and
    `mirror_required('operator')` therefore cannot be protecting one.

    ⛔ BOTH HALVES ARE GRADED ON THE OBJECT THEY ARE ABOUT, which is why this arm takes
    the JOURNALLED fixture rather than a hook on `_emit_event`: the graph read-back is
    asserted off `_get_point`, and the record's shape off the JSONL the production write
    appended. An arm that read the INSERT off the CALLER's dict — the one `_emit_event`
    RECEIVES — would assert about a record the journal never holds, and would stay GREEN
    if the `setdefault` that forces the key were deleted — a false grade over the exact
    mechanism this whole diagnosis rests on.
    """
    sdk, journal_path = journalled_sdk
    a = sdk._create_point("statement", "anchor one", embedding=_vector(1))
    b = sdk._create_point("statement", "anchor two", embedding=_vector(2))
    operator = sdk._create_operator("IMPL", a["id"], [b["id"]], label="supports")

    whole, kinded = _graph_vector_counts(sdk)
    assert (whole, kinded) == (2, 0), (
        "the measurement moved: expected the two plain anchors to be the only "
        f"vector-bearing Points and NO operator among them, got {whole}/{kinded}")

    readback = sdk._get_point(operator["id"])
    assert "embedding" not in readback, sorted(readback)
    assert readback.get("is_operator") is True, readback

    # ── the RECORD's row, read off the journal the write actually appended ──
    record = _journalled_record(journal_path, "OperatorAdded")
    snapshot = record.get("point") or {}
    # ⛔ NO VECTOR IS PRODUCED FOR THIS SHAPE (operators store no content, `#548`), and
    # `_get_point` omits a NULL property — so the CALLER's dict carries no `embedding`
    # key at all. That is asserted on the read-back above, where it is true.
    assert snapshot.get("embedding", "<absent>") is None, (
        "the operator's JOURNALLED record does not carry `embedding: None` — `#5004`'s "
        "presence contract (`clean.setdefault(\"embedding\", None)` in `_emit_event`) is "
        f"not in force, so a replay would read this record as legacy and INVENT a vector: "
        f"{sorted(snapshot)}")
    # ⛔ AND THE RECORD'S ROW IS NOT COLUMN-LESS. `embedding` is present on the journalled
    # snapshot and bound to NULL, so the INSERT HAS the column. The earlier cut asserted
    # the column was ABSENT — false about the production row — because it graded
    # the CALLER's argument, a dict the journal never holds.
    columns = _point_insert_columns(record).split(", ")
    assert "embedding" in columns, (
        "the operator's record row carries no `embedding` column even though the "
        f"journalled snapshot binds it to NULL: {columns}")


def test_a_hybrid_operator_carries_its_vector_in_BOTH_stores(journalled_sdk):
    """The one operator shape WITH a vector, and it never needs a copy.

    `create_point(op_type=…)` writes `is_operator = false` WITH an `op_type` — the
    hybrid the canonical identity (`is_operator = true OR op_type IS NOT NULL`)
    counts as an operator. It has content, so it is embedded, and its `PointAdded`
    snapshot carries the vector — so the record's row is filled by the SAME write.

    ⛔ WHY THIS KILLS THE "extend the backfill with an `operator` slice" REPAIR: a
    per-kind copy would have exactly this population to copy, and it is never
    short — the write already lands it on both sides. The measured `fillable` for
    such a slice is zero by construction, not by luck.
    """
    sdk, journal_path = journalled_sdk
    vector = _vector()
    hybrid = sdk._create_point("statement", "a hybrid operator claim",
                               op_type="IMPL", embedding=vector)
    whole, kinded = _graph_vector_counts(sdk)
    assert (whole, kinded) == (1, 1), (whole, kinded)

    # ⛔ THE RECORD HALF IS READ OFF THE JOURNAL, not off a hook on `_emit_event`: the
    # hook sees the CALLER's dict, so it would stay green even if the write stripped the
    # vector out of the copy it journalled — and the claim made here is about the record.
    record = _journalled_record(journal_path, "PointAdded")
    assert (record.get("point") or {}).get("embedding") == pytest.approx(vector), (
        "the hybrid operator's vector did not survive into the JOURNALLED record: "
        f"{sorted(record.get('point') or {})}")
    assert "embedding" in _point_insert_columns(record).split(", "), (
        "the hybrid operator's JOURNALLED vector did not reach the record's INSERT")
    assert hybrid.get("is_operator") is False and hybrid.get("op_type") == "IMPL", hybrid


def test_the_operator_denominator_counts_the_SLICE_not_the_whole_label(sdk, monkeypatch):
    """The denominator fix, executed against a real engine and a real population.

    Two plain Points plus one hybrid operator: the OLD denominator would have read 3
    for `operator` (the whole `:Point` label) and no numerator could ever reach it.
    The kind-aware one reads 1, the slice the record's predicate actually counts — so
    the gate is satisfiable, and a record that holds the slice verifies
    SUBSTANTIVELY while a record that holds none stays UNVERIFIED with the repair
    named.
    """
    sdk._create_point("statement", "plain one", embedding=_vector(1))
    sdk._create_point("statement", "plain two", embedding=_vector(2))
    sdk._create_point("statement", "hybrid", op_type="IMPL", embedding=_vector(3))
    proj = sdk._get_proj()

    assert proj._label_vector_count("point") == 3
    assert proj._label_vector_count("operator") == 1, (
        "the denominator is still the whole `:Point` label — `operator` is "
        "unsatisfiable by arithmetic again")

    # The record side is STUBBED here (`_record_vector_count` below), so the tenant is
    # a literal: what this test measures is the GRAPH denominator, not the door.
    scope = record_vector._Scope("org_14560", "graph_14560")
    record_vector.reset_coverage_cache()
    try:
        for numerator, verified in ((1, True), (0, False)):
            monkeypatch.setattr(record_vector, "_record_vector_count",
                                lambda *a, _n=numerator, **k: _n, raising=True)
            record_vector.reset_coverage_cache()
            verdict = record_vector.coverage(
                "operator", scope, graph_population=proj._label_vector_count,
                record_dsn=None, now=0.0)
            assert verdict.verified is verified, verdict.as_dict()
            assert verdict.graph_vectors == 1, verdict.as_dict()
            assert verdict.record_vectors == numerator, verdict.as_dict()
    finally:
        record_vector.reset_coverage_cache()


# ── the consequence for a DESTRUCTIVE consumer (⚠️ one arm needs a URI) ────

def test_a_TRIVIAL_verdict_cannot_license_the_restore_drop(monkeypatch):
    """⛔ THE SIDE EFFECT THIS CHANGE HAD TO CLOSE, pinned without a database.

    `operator` was never the only thing standing between a DR restore and a dropped
    `:Point` vector — it just LOOKED that way, because its denominator could never
    verify. Making the denominator kind-aware makes the empty operator slice verify
    (``0 >= 0``, marked ``trivial``), and `hosted_backup._restore_retires_vector`
    drops a restored vector when every gated label of the node answers stop. A
    dropped restored vector has no other copy and `#5004` forbids re-encoding it, so
    a count that compared two zeroes must not license the drop: that door now asks
    with ``require_substantive=True``.

    Both directions are driven — a NON-trivial verified verdict still answers stop (so
    this is not an always-keep stub; asserted on `:Object`, whose drop is NOT held),
    a trivial one keeps the copy — and the plain `mirror_required` answer is asserted
    to be ``False`` in both, which is the issue's own acceptance condition and the
    reason the keyword could not simply be the default.
    """
    from tortoise.hosted_backup import _restore_retires_vector
    from tortoise.record_writer import use_record_tenant

    scope = ("org_14560", "graph_14560")
    monkeypatch.setenv("TORTOISE_RECORD_DSN", "postgresql://localhost/record_14560")

    with use_record_tenant(*scope):
        def _seat(record: int, graph: int) -> None:
            monkeypatch.setattr(record_vector, "_record_vector_count",
                                lambda *a, **k: record, raising=True)
            record_vector.reset_coverage_cache()
            for entity_type in ("point", "operator", "object"):
                verdict = record_vector.coverage(
                    entity_type, record_vector._Scope(*scope), graph_vectors=graph)
                assert verdict.verified is True, verdict.as_dict()

        try:
            # (1) TRIVIAL: the operator slice is empty in BOTH stores.
            _seat(0, 0)
            assert record_vector.mirror_required("operator") is False, (
                "the issue's acceptance condition: an empty operator slice must not "
                "keep a graph copy that does not exist")
            assert record_vector.mirror_required(
                "operator", require_substantive=True) is True, (
                "a TRIVIAL verdict licensed a DELETION — `0 >= 0` proves nothing about "
                "the row a restore would drop")
            assert _restore_retires_vector(
                ["Point"], node_id="pt-14560",
                record_point_ids=frozenset({"pt-14560"})) is False, (
                "the DR restore would drop a `:Point` vector on a vacuous count; that "
                "vector has no other copy and `#5004` forbids re-encoding it. ⚠️ THE "
                "ROW IS HELD BY THE RECORD in this call, so the ONLY thing keeping the "
                "vector is the vacuity rule — a plain `mirror_required` pair would "
                "open the door")
            assert _restore_retires_vector(["Object"]) is False, (
                "the `require_substantive` rule is `:Point`-specific above only in "
                "WHERE it is hit; a vacuous `:Object` count may not license a drop "
                "either")

            # (2) SUBSTANTIVE: the same answer minus the vacuity stops the writer for
            # the labels the door may still act on — which is what makes (1) a rule
            # rather than an always-keep stub.
            _seat(2, 2)
            assert record_vector.mirror_required("operator") is False
            assert record_vector.mirror_required(
                "operator", require_substantive=True) is False
            assert _restore_retires_vector(["Object"]) is True, (
                "a substantively verified pair no longer retires the restored vector "
                "— the restore door was closed, not taught to ask")
            assert _restore_retires_vector(
                ["Point"], node_id="pt-14560",
                record_point_ids=frozenset({"pt-14560"})) is True, (
                "a substantively verified pair AND a record-held row no longer retire "
                "the restored vector — the door was closed, not taught to ask")
            assert _restore_retires_vector(
                ["Point"], node_id="pt-14560-graph-only",
                record_point_ids=frozenset()) is False, (
                "a graph-only `:Point` id lost its only copy: the record holds no row "
                "for it, so the per-ID ask must keep the vector whatever the counters "
                "say")
        finally:
            record_vector.reset_coverage_cache()


def test_the_Point_restore_drop_requires_the_PER_ID_ask(monkeypatch):
    """`#13971`: the hold is LIFTED, and the per-ID ask is what replaced it.

    `require_substantive` refuses a VACUOUS aggregate; the SUFFICIENT aggregate is still
    an aggregate, and before `#14560` it could never reach `:Point` (the `operator`
    conjunct counted a different population, so it was never stop). Once it could, the
    label whose ~39.6k vectors are the reason this gate exists would begin retiring
    restored vectors on evidence that says nothing about the ROW being deleted — while
    `#5004` forbids re-encoding what is dropped.

    So the door does not merely hold the label (`#14560`'s stopgap): it ASKS the record
    whether it holds THIS id, and the hold is empty because that question is now
    answerable. All three conjuncts are graded here: the aggregate gate (True when it
    keeps), a record answer that omits the id, and a record answer that was never taken.
    """
    from tortoise import hosted_backup

    assert frozenset() == hosted_backup._RESTORE_DROP_HELD, (
        "the hold is still populated on a tree where the per-ID ask landed — the label "
        "would be permanently un-strippable on the DR door")
    assert "Point" in hosted_backup._GATED_RESTORE_LABELS, (
        "lifting the hold must not un-gate the label: the strip's writer census asks "
        "that set, so a `:Point` removed from it is an ungated writer again")

    monkeypatch.setattr(
        "tortoise.projection.entities._derived_mirror_required",
        lambda entity_type, **kw: False, raising=True)
    monkeypatch.setattr(hosted_backup, "_GATED_RESTORE_LABELS", ("Point",))

    # The row the record HOLDS: both counters stop and the id is in the answer — retire.
    assert hosted_backup._restore_retires_vector(
        ["Point"], node_id="pt-held-14560",
        record_point_ids=frozenset({"pt-held-14560"})) is True, (
        "a record-held `:Point` id was kept after both counters answered stop — the "
        "per-ID ask was added as a blanket refusal instead of evidence")

    # A GRAPH-ONLY id (the record answers none of the dump's ids): keep the sole copy.
    assert hosted_backup._restore_retires_vector(
        ["Point"], node_id="pt-graph-only-14560",
        record_point_ids=frozenset()) is False, (
        "a graph-only `:Point` vector was dropped on aggregate evidence — the record "
        "holds no row, so the graph copy is the only one and `#5004` forbids re-encoding")

    # NOT ASKED (`None`) — a gate answer flipped mid-pass, or a direct predicate call.
    assert hosted_backup._restore_retires_vector(
        ["Point"], node_id="pt-held-14560", record_point_ids=None) is False
    # A malformed / absent id is not evidence either.
    assert hosted_backup._restore_retires_vector(
        ["Point"], node_id=None,
        record_point_ids=frozenset({"pt-held-14560"})) is False

    # And the aggregate gate still short-circuits before any of it: a KEEP answer keeps.
    monkeypatch.setattr(
        "tortoise.projection.entities._derived_mirror_required",
        lambda entity_type, **kw: True, raising=True)
    assert hosted_backup._restore_retires_vector(
        ["Point"], node_id="pt-held-14560",
        record_point_ids=frozenset({"pt-held-14560"})) is False


def test_the_sdk_UPDATE_door_asks_the_PER_ID_record_read(sdk, monkeypatch):
    """`#13971`: the SDK door's pop is gated on the ROW, not only on the aggregates.

    `sdk::_update_entity`'s `:Point` branch pops `embedding` out of the props it applies.
    `#14560` made the `operator` conjunct VERIFY on an empty slice (TRIVIAL, read as stop),
    so this pop — unreachable for its whole life by ARITHMETIC — became reachable on an
    AGGREGATE. This door journals NO embedding record (`#4094`), so a caller-supplied
    vector that is popped reaches NEITHER store while the call still returns success.

    Both directions, so the per-ID ask is evidence and not a blanket refusal: with the
    record answering YES the vector is dropped; with NO (the graph-only shape) it lands.
    """
    from tortoise import sdk as sdk_module

    point = sdk._create_point("statement", "the caller will revise this", embedding=_vector(1))
    pid = point["id"]
    assert sdk._get_point(pid)["embedding"], "the fixture point carries no vector to replace"

    # The aggregates are FORCED to stop for both `:Point` types — that is the state
    # `#14560` makes reachable, and stubbing it keeps this arm about the PER-ID ask.
    monkeypatch.setattr(sdk_module, "_derived_mirror_required",
                        lambda entity_type, *a, **kw: False, raising=True)
    asked: list[str] = []

    def _answer(self, point_id):
        asked.append(point_id)
        return False

    monkeypatch.setattr(sdk_module.TortoiseSDK, "_record_holds_point_vector", _answer,
                        raising=True)
    sdk._update_entity(pid, embedding=_vector(5))
    landed = sdk._get_point(pid).get("embedding")
    assert landed and abs(float(landed[5]) - 1.0) < 1e-9, (
        "the record answered NO for this id and the caller's vector was popped anyway — "
        "this door journals no embedding record, so the write reached NEITHER store")
    assert pid in asked, (
        f"the per-ID ask was not made for the row being written: {asked}")

    # …AND THE OTHER DIRECTION: the record HOLDS the row, so the mirror is redundant.
    monkeypatch.setattr(sdk_module.TortoiseSDK, "_record_holds_point_vector",
                        lambda self, point_id: True, raising=True)
    sdk._update_entity(pid, embedding=_vector(7))
    after = sdk._get_point(pid).get("embedding")
    assert after and abs(float(after[5]) - 1.0) < 1e-9, (
        "the record holds this row and both counters stop, so the graph copy is the "
        "redundant mirror — the pop did not happen")
