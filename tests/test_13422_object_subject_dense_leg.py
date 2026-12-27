"""#13422 — `object`/`subject` are SERVED, and the `#689` cage is what serves them.

THE ISSUE THIS FILE IS THE PIN FOR, in one sentence: `#13220`'s step 2 had a
write half (the embedding column/index, landed) and a READ half
(`record_vector.LABEL_SERVED` carrying `object`/`subject`, which closed
unlanded) — and the read half is not "add two dict entries", because
`search_engine._STATUS_FILTERED_LABELS` drops superseded / deprecated / archived
/ retracted entities from BOTH graph branches while the record has no `status`
COLUMN to filter on (`#13335`, `chk_object_props_no_derived`). Adding the labels
without the cage returns exactly the rows `#689` exists to hide, and it reports
as BETTER RECALL, which is why the gate had to be paid rather than waived.

WHAT THIS FILE PINS (DB-FREE — the live arm is
`tests/test_11642_vector_move_live.py::test_object_and_subject_*`):

1. both labels are in `LABEL_SERVED`, with the key column and recency slot the
   record's schema actually has;
2. **every** label the graph leg terminal-filters has a record-side status
   source, so a family added to `_STATUS_FILTERED_LABELS` cannot silently skip
   the cage on the record leg — the structural half of indicator 1;
3. the folded arm reads its vocabulary from `search_engine._status_vocab_for`
   (the ONE dispatcher) rather than carrying a list of its own, and it reads the
   fold from `cache_projection` rather than restating it;
4. the over-budget bounds decline the RECORD's turn and never degrade the
   answer — they RAISE `RecordVectorDeclined`, so the caller NAMES the fallback
   (`#4999`) and hands the graph only what is left of the read (`#11691`). There
   are three of them: the terminal-key BIND budget, and the two prefetch budgets
   (rows, journal events) that bound the part of the fold `statement_timeout`
   cannot reach, because it runs in Python;
5. the folded arm is WIRED — `vector_search` asks the fold and its keys reach the
   statement — so a `if False:` on the folded-arm branch cannot leave this file
   green (`ast` pins alone cannot see that).
"""
from __future__ import annotations

import ast
from pathlib import Path
from typing import ClassVar

import pytest

from tortoise import record_vector

MODULE = Path(__file__).resolve().parent.parent / "tortoise" / "record_vector.py"


# ── 1. the served set ──────────────────────────────────────────────────────

def test_object_and_subject_are_served_from_the_record():
    """The read half of `#13220` step 2, at this head.

    ⛔ Falsifiable in the direction that matters: deleting either key returns
    both labels to the brute-force graph scan and re-opens the issue, and no
    other pin in the tree would say so.
    """
    assert "object" in record_vector.LABEL_SERVED
    assert "subject" in record_vector.LABEL_SERVED


def test_their_key_and_recency_match_the_record_schema():
    """`id` is the join key; `created_at` is the ONLY recency column they have.

    `table_columns()` is the record's own column census (it reads the
    migrations), so this cannot be satisfied by a column that does not exist —
    and it reds if a future migration adds `updated_at` without moving the slot,
    which would silently sort every Object as oldest.
    """
    from tortoise.record_projection import table_columns

    columns = table_columns()
    for label, table in (("object", "object"), ("subject", "subject")):
        served = record_vector.LABEL_SERVED[label]
        assert served[0] == table
        assert served[1] == "id"
        assert served[2] == "", "one table holds one served entity here"
        assert "updated_at" not in columns[table], (
            f"public.{table} gained `updated_at` — the recency pair is "
            "('created_at', None) and must be re-decided, not left to emit a "
            "key the graph leg does not")
        assert served[3] == ("created_at", None), served[3]
        assert "embedding_vec" in columns[table], (
            f"public.{table} lost its generated vector — the leg would read "
            "`embedding_vec` and error on every read")


# ── 2. the cage is TOTAL over the graph's filtered labels ──────────────────

def test_every_graph_terminal_filtered_label_has_a_record_status_source():
    """⛔ THE STRUCTURAL PIN. `_STATUS_FILTERED_LABELS` and `_STATUS_COLUMN` are
    two declarations of one thing — WHICH families get the `#689` exclusion — and
    a family added to the first without the second would serve terminal rows from
    the record with nothing going red.

    Before `#13422` this test could not exist: `object`/`subject` were filtered
    on the graph and absent from `_STATUS_COLUMN`, so the assertion would have
    failed — which is exactly the defect the issue describes, restated as a
    property instead of a warning in a docstring.
    """
    from tortoise.search_engine import _STATUS_FILTERED_LABELS

    for label in _STATUS_FILTERED_LABELS:
        entity_type = label.lower()
        assert entity_type in record_vector._STATUS_COLUMN, (
            f"{label} is terminal-filtered on the graph leg "
            f"(`search_engine._STATUS_FILTERED_LABELS`) but has no record-side "
            "status source — the record leg would serve the rows #689 hides")
        # …and a label carrying a source must be one the leg can actually reach,
        # or the entry is coverage on paper and nothing else.
        assert entity_type in record_vector.LABEL_SERVED


def test_the_column_arm_cannot_be_mistaken_for_no_cage():
    """`_status_predicates` emits NO clause for a folded label — on purpose.

    ⛔ THE TRAP THIS PINS: an empty predicate list is also what "nothing to
    exclude" looks like, so a lane adding `_STATUS_COLUMN['object']` without the
    folded arm in `vector_search` would get a green, silently uncaged leg. The
    predicate function therefore returns `[]` for the folded sentinel *and* the
    caller keys off the sentinel, not off the empty list.
    """
    assert record_vector._STATUS_COLUMN["object"][0] == record_vector._FOLDED_STATUS
    assert record_vector._STATUS_COLUMN["subject"][0] == record_vector._FOLDED_STATUS
    assert record_vector._status_predicates("object", None) == []
    # …while the column arm still answers, so the two are distinguishable.
    assert record_vector._status_predicates("point", None)


class _FakeCursor:
    """A cursor that RECORDS every statement and answers the kNN with no rows.

    ⛔ The DB half of the folded arm (`_folded_terminal_keys`) is stubbed below on
    purpose: what these pins are for is the WIRING — which arm of `vector_search`
    runs, and what statement reaches the server — and neither question needs a
    server. The behavioural half (a real fold excluding a real terminal row) is
    the live arm, `tests/test_11642_vector_move_live.py`.
    """

    def __init__(self):
        self.statements: list[tuple[str, tuple]] = []
        self.description = [("id",), ("distance",), ("recency",)]

    def execute(self, sql, params=None):
        self.statements.append((sql, tuple(params or ())))

    def fetchall(self):
        return []

    def fetchone(self):
        return (0,)

    def close(self):
        return None


class _FakeConn:
    def close(self):
        return None


def _run_folded_read(monkeypatch, fold_answer, *, excluded_statuses=None,
                     entity_type="object", timeout_ms=None, knn_batches=None,
                     count_answer=0):
    """One `vector_search` with the candidate fold's DB half stubbed.

    Returns ``(fold_calls, knn_statement, door)`` — the wiring pins assert on the
    first two, and ``door`` is what reached `record_serve.open_record`, which is
    the ONLY place the arm's budget is observable
    (``door["kwargs"]["statement_timeout_ms"]``).
    """
    import tortoise.record_projection as rp
    import tortoise.record_serve as rs

    cur = _FakeCursor()
    batches = list(knn_batches) if knn_batches is not None else []
    batch_idx = 0

    def _fetchall():
        nonlocal batch_idx
        if "<=>" in cur.statements[-1][0] and batch_idx < len(batches):
            rows = batches[batch_idx]
            batch_idx += 1
            return rows
        return []

    cur.fetchall = _fetchall
    cur.fetchone = lambda: (count_answer,)
    conn = _FakeConn()
    door: dict = {}

    def _open(*args, **kwargs):
        door["args"] = args
        door["kwargs"] = kwargs
        return conn

    monkeypatch.setattr(rs, "open_record", _open, raising=True)
    monkeypatch.setattr(rp, "scope_connection", lambda c, org: cur, raising=True)
    calls: list[tuple[str, tuple[str, ...], object]] = []

    def _fold(conn_, cur_, scope, entity_type_, candidate_ids, excluded,
              **_kwargs):
        calls.append((entity_type_, tuple(candidate_ids), excluded))
        return fold_answer

    monkeypatch.setattr(record_vector, "_folded_candidate_terminal_keys", _fold,
                        raising=True)
    record_vector.vector_search(
        record_vector._Scope(org_id="org_13422", graph_id="graph_13422"),
        entity_type, [0.0] * 8, 10,
        record_dsn="postgresql://localhost/record",
        excluded_statuses=excluded_statuses, timeout_ms=timeout_ms)
    knn = [s for s in cur.statements if "<=>" in s[0]]
    assert knn, cur.statements
    return calls, knn[0], door


def test_the_folded_arm_is_wired_and_its_keys_reach_the_statement(monkeypatch):
    """Witness that candidate-scoped post-folding runs and excludes prior ids (#13629)."""
    round1 = [(f"o_13422_{i}", 0.01 * i, None) for i in range(40)]
    calls, _first_knn, _door = _run_folded_read(
        monkeypatch, {"o_13422_0"}, knn_batches=[round1], count_answer=40)
    assert len(calls) == 1, calls
    assert calls[0][0] == "object" and calls[0][2] is None, calls
    assert "o_13422_0" in calls[0][1]


def test_the_audit_opt_in_reaches_the_folded_arm_and_emits_no_clause(monkeypatch):
    """`excluded_statuses=()` skips candidate post-folding and emits no exclusion."""
    calls, (sql, _params), _door = _run_folded_read(monkeypatch, set(),
                                                   excluded_statuses=())
    assert calls == [], (
        "the audit opt-in must skip candidate post-folding entirely: "
        f"{calls}")
    assert "<> ALL(%s)" not in sql, (
        "the audit opt-in still emitted an exclusion clause — the record leg "
        f"would disagree with both graph branches on the same request: {sql}")


def test_the_folded_keys_are_the_columns_the_leg_returns():
    """Both candidate exclusion and PK fetch preserve the canonical `id` coordinate."""
    tree = ast.parse(MODULE.read_text())
    func = next(node for node in ast.walk(tree)
                if isinstance(node, ast.FunctionDef)
                and node.name == "_folded_vector_search")
    exclusion = [
        node for node in ast.walk(func)
        if isinstance(node, ast.If)
        and "seen_ids" in ast.unparse(node.test)
        and "round_key_params.append" in ast.unparse(node)
    ]
    assert len(exclusion) == 1, "the folded exclusion clause is gone or duplicated"
    body = ast.unparse(exclusion[0])
    assert "id_column} <> ALL" in body, (
        f"the folded exclusion does not use `id_column` ({body}) — a list of "
        "`node_key` values excludes nothing, because the leg SELECTs `id`")
    assert "node_key" not in body, body
    cand_func = next(node for node in ast.walk(tree)
                     if isinstance(node, ast.FunctionDef)
                     and node.name == "_folded_candidate_terminal_keys")
    assert "t.node_key = ANY(%s)" in ast.unparse(cand_func)
    assert record_vector.LABEL_SERVED["object"][1] == "id"
    assert record_vector.LABEL_SERVED["subject"][1] == "id"


def test_the_fold_key_coordinate_is_the_legs_id_column():
    """⛔ THE ACTUAL INVARIANT: `node.key` must BE the column the leg SELECTs.

    `_folded_terminal_keys` appends `node.key`, and `node_from_row` derives that
    from `cache_projection.KEY_PROPERTY` — `id` for both labels at this head. The
    textual pin above cannot see a `node.props["name"]` substitution, and every
    LIVE test seeds `id == name == node_key`, so THIS ROW — which compares the two
    DECLARATIONS — is what reds when the coordinate moves.

    ⚠️ It is NOT the only witness, and an earlier version of this docstring
    claimed it was ("no behavioural test can tell either") — that was FALSE and a
    fresh-context review measured it: `node_key = id` is forced by
    `20261027000001`'s `chk_*_node_key_is_contract_key`, but `name = id` is NOT
    (that migration says *"A name is a LOOKUP key now, not an identity"*), so a
    row with `id != name` is legal and DOES distinguish. The behavioural pin is
    `test_the_fold_appends_the_LEGS_id_and_not_the_name` below, which is the one
    that reds if the code starts appending a name (`#13466` review, mutation
    survivor: `keys.append(node.key)` -> `node.props.get("name")` left 206 DB-free
    tests green before it existed).
    """
    from tortoise.cache_projection import KEY_PROPERTY, node_from_row

    for label, entity_type in (("Object", "object"), ("Subject", "subject")):
        assert KEY_PROPERTY[label] == "id", (
            f"`{label}` folds by `{KEY_PROPERTY[label]}`, but the dense leg "
            f"SELECTs `{record_vector.LABEL_SERVED[entity_type][1]}` — the two "
            "coordinates have diverged and the cage excludes nothing")
        assert record_vector.LABEL_SERVED[entity_type][1] == KEY_PROPERTY[label]
        node = node_from_row(label, {"node_key": "n", "name": "n",
                                    "id": "i"})
        assert node.key == "i", (
            f"`{label}`'s RecordNode key is {node.key!r} — the exclusion list "
            "would carry names where the SELECT returns ids")


# ── 3. one home each for the vocabulary and the fold ───────────────────────

def _folded_source() -> str:
    """`_folded_terminal_keys` as CODE — docstring and comments stripped.

    ⛔ It must be the code, not the prose: the docstring discusses
    `NOT IN ('archived', …)` and the hide-a-live-name direction, so a raw text
    scan would red on the very explanation that documents the rule. `ast.unparse`
    keeps the executable shape and drops both.
    """
    tree = ast.parse(MODULE.read_text())
    func = next(node for node in ast.walk(tree)
                if isinstance(node, ast.FunctionDef)
                and node.name == "_folded_candidate_terminal_keys")
    if (func.body and isinstance(func.body[0], ast.Expr)
            and isinstance(func.body[0].value, ast.Constant)
            and isinstance(func.body[0].value.value, str)):
        func.body = func.body[1:]
    return ast.unparse(func)


def test_the_folded_arm_reads_the_ONE_vocabulary_dispatcher():
    body = _folded_source()
    assert "from .search_engine import _status_vocab_for" in body, (
        "the folded arm must ask `_status_vocab_for` for the terminal words — a "
        "literal set here would be a second declaration of the Object/Subject "
        "lifecycle vocabulary (#1423/#2729) and could drift from the graph leg")


def test_the_folded_arm_does_not_restate_the_fold():
    """⛔ The fold is `cache_projection`'s, and this leg must not re-derive it.

    A restatement is not a style problem: `apply_event_stream_folds` replays a
    GUARDED state machine in `seq` order (a terminal fold is never overwritten),
    and `node_from_row` applies the carrier derivation (`superseded_by`/
    `superseded_at` → `superseded`) first. A hand-rolled "latest event wins"
    here would resurrect a terminal Object on the branch that carries production
    traffic — the #2164/#3309 defect, re-opened.
    """
    body = _folded_source()
    for required in ("apply_event_stream_folds", "node_from_row",
                     "read_lifecycle_events"):
        assert required in body, (
            f"the folded arm no longer uses cache_projection.{required} — it is "
            "re-deriving the record's status fold instead of replaying it")
    # Nothing here may name a lifecycle word of its own.
    for word in ("superseded", "deprecated", "archived", "retracted"):
        assert f'"{word}"' not in body and f"'{word}'" not in body, (
            f"the folded arm names {word!r} literally — that is a second "
            "declaration of the terminal vocabulary")


def test_the_folded_comparison_is_exact_and_case_sensitive():
    """The graph clause is `NOT IN ('archived', …)` — case-SENSITIVE.

    A case-folding comparison here would hide a name the graph leg still returns
    (a stored `Archived`), i.e. the hide-a-live-name direction #9974 refused.
    """
    body = _folded_source()
    assert "status in excluded" in body, body
    assert ".lower()" not in body, (
        "case-folding the record's status makes the leg hide names the graph "
        "leg returns — the graph clause is an exact NOT IN")


# ── 4. the over-budget bound declines, never degrades ─────────────────────

def test_the_bind_budget_DECLINES_rather_than_answering_None():
    """⛔ Past the budget the leg RAISES `RecordVectorDeclined`, never returns `[]`.

    `[]` would report an empty corpus and a FILTERED-IN list would serve
    `#689`'s rows; `None` was the first cut and the review caught why it is wrong
    (`#13466` review P3): `None` is the contract's *"no record table serves this
    label"*, which the caller takes SILENTLY, while a DECLINED leg has already
    spent this read's prefetch and must NAME the fallback (`#4999`) and hand the
    graph only the remainder of the budget (`#11691`).
    """
    assert issubclass(record_vector.RecordVectorDeclined,
                      record_vector.RecordVectorError), (
        "a caller that does not know the subclass must still take the graph "
        "branch, so Declined has to be a RecordVectorError")
    tree = ast.parse(MODULE.read_text())
    func = next(node for node in ast.walk(tree)
                if isinstance(node, ast.FunctionDef)
                and node.name == "_folded_vector_search")
    over_budget = [
        node for node in ast.walk(func)
        if isinstance(node, ast.If)
        and "_FOLDED_TERMINAL_KEY_BUDGET" in ast.unparse(node.test)
    ]
    assert len(over_budget) == 1, (
        "the bind-budget guard is gone or duplicated — the folded arm would "
        "bind an unbounded text array into every read")
    body = over_budget[0].body
    assert any(isinstance(node, ast.Raise) for node in body), (
        "the over-budget arm must RAISE RecordVectorDeclined, never return "
        "`None` (silent, unnamed fallback) or a list (empty corpus, or #689's "
        "rows filtered IN)")
    assert not any(isinstance(node, ast.Return) for node in body), body


def test_the_budget_is_a_bound_and_it_is_positive():
    assert isinstance(record_vector._FOLDED_TERMINAL_KEY_BUDGET, int)
    assert record_vector._FOLDED_TERMINAL_KEY_BUDGET > 0


def test_the_bind_budget_is_DRIVEN_and_the_decline_is_NAMED(monkeypatch):
    """The budget bounds every statement array the candidate arm binds, round 1 included."""
    monkeypatch.setattr(record_vector, "_FOLDED_TERMINAL_KEY_BUDGET", 8, raising=True)
    batches = [
        [(f"o_13422_{i}", 0.01 * i, None) for i in range(0, 8)],
        [(f"o_13422_{i}", 0.01 * i, None) for i in range(8, 16)],
    ]
    fold_sizes: list[int] = []

    def _fold(_conn, _cur, _scope, _et, candidate_ids, _exc, **_kwargs):
        fold_sizes.append(len(candidate_ids))
        return set()

    statements = _stub_candidate_db(
        monkeypatch, batches=batches, total_with_vec=16, fold_fn=_fold)
    hits = record_vector.vector_search(
        record_vector._Scope(org_id="org", graph_id="g"),
        "object", [0.1] * 8, 10, record_dsn="postgresql://localhost/record")
    assert len(hits) == 10
    windows = [params[-1] for sql, params in statements if "<=>" in sql]
    assert windows and all(w <= 8 for w in windows), windows
    assert all(n <= 8 for n in fold_sizes), fold_sizes

    # Keys past the budget decline naming it, rather than binding the array.
    _stub_candidate_db(
        monkeypatch, batches=batches, total_with_vec=16,
        fold_fn=lambda _c, _cur, _s, _et, ids, _exc, **_k: set(ids))
    with pytest.raises(record_vector.RecordVectorDeclined) as declined:
        record_vector.vector_search(
            record_vector._Scope(org_id="org", graph_id="g"),
            "object", [0.1] * 8, 10, record_dsn="postgresql://localhost/record")
    message = str(declined.value)
    assert "8" in message, message
    assert "bind budget" in message, message


# ── 5. the folded arm leaves the graph its #11691 reserve ────────────────

def _folded_path_statement_sites() -> int:
    """Count data statement sites PER ROUND on the candidate-scoped folded path.

    `_folded_candidate_terminal_keys` issues the candidate PK fetch (`cur.execute`),
    `read_lifecycle_events`, and the `#16224` `carrier_population_nodes` fetch;
    `_folded_vector_search`'s caged loop issues the kNN (`cur.execute(sql,
    params)`). `set_config` and the short-path `count(*)` probe are excluded
    here (unlike the column arm, whose `COLUMN_ARM_STATEMENTS` counts its probe);
    the probe is bounded by `_FoldedArmBudget.guard()`. The arm may run several
    rounds, so the budget invariant is not `rounds * sites`; `_FoldedArmBudget`
    guards the graph's reserve across rounds
    (see `test_candidate_postfold_declines_before_spending_the_graphs_budget_reserve`).
    """
    tree = ast.parse(MODULE.read_text())
    functions = {node.name: node for node in ast.walk(tree)
                 if isinstance(node, ast.FunctionDef)}

    def _calls(node: ast.AST, attr: str) -> int:
        return sum(
            1 for child in ast.walk(node)
            if isinstance(child, ast.Call)
            and ((isinstance(child.func, ast.Attribute)
                  and child.func.attr == attr)
                 or (isinstance(child.func, ast.Name)
                     and child.func.id == attr)))

    fold = functions["_folded_candidate_terminal_keys"]
    pk_and_journal = (_calls(fold, "execute")
                      + _calls(fold, "read_lifecycle_events")
                      + _calls(fold, "carrier_population_nodes"))

    search_fn = functions["_folded_vector_search"]
    knn = 0
    for child in ast.walk(search_fn):
        if not isinstance(child, ast.While):
            continue
        for inner in ast.walk(child):
            if not (isinstance(inner, ast.Call)
                    and isinstance(inner.func, ast.Attribute)
                    and inner.func.attr == "execute"):
                continue
            sql = ast.unparse(inner.args[0]) if inner.args else ""
            if "set_config" in sql or "count(*)" in sql:
                continue
            knn += 1
    return pk_and_journal + knn


def test_the_folded_arm_divides_the_budget_by_one_MORE_than_it_issues():
    """⛔ THE `#11691` RESERVE, for a leg that issues four statements per round.

    The column arm issues two data statements and divides by
    `RECORD_LEG_STATEMENTS_PER_READ` (3), leaving the third as the graph branch's
    reserve. The folded arm issues FOUR per round (kNN, candidate PK fetch,
    carrier population, lifecycle events), so dividing by the same 3 lets it spend
    the whole read and hand the graph a floored `1 ms` — turning these two labels'
    real path into an empty result.
    `#13466` review P3 measured that the old pin
    (`test_11691_vector_leg_budget.py`) asserts the COLUMN arm's arithmetic and
    stays green for the folded one.

    ⛔ THE COUNT IS MEASURED, NOT DECLARED (`#13466` cycle 5, P2). Three cycles
    of this pin read the statement count back out of a constant that was itself
    spelled `divisor - 1`, so the reserve inequality was a tautology for every
    divisor and a fourth data statement left it green. `statements` below comes
    from the folded path's STATEMENT SITES; `FOLD_ARM_STATEMENTS` is a written
    literal; and the reserve is computed from the measured count. Each of the
    three can now fail independently.
    """
    budget = 500
    column_share = record_vector.record_statement_ms(budget)
    assert column_share * 2 < budget, (
        "the column arm's two statements must fit strictly inside the read")
    # ⛔ THE ACTUAL SIDE, measured from the code path…
    statements = _folded_path_statement_sites()
    assert statements == record_vector.FOLD_ARM_STATEMENTS, (
        "the folded arm no longer issues the number of data statements its "
        f"declaration names: measured {statements} site(s) per round in "
        f"_folded_candidate_terminal_keys + vector_search, declared "
        f"{record_vector.FOLD_ARM_STATEMENTS}. Update the declaration AND the "
        "divisor's reserve arithmetic together, or the graph branch loses the "
        "read's remainder")
    # …and the EXPECTED side, from an independent written literal.
    divisor = record_vector.FOLD_ARM_DIVISOR
    assert divisor == statements + 1, (
        f"the folded arm issues {statements} statements and divides by {divisor} "
        "— the divisor must be exactly one more, or the reserve below is "
        "arithmetic over a count the arm does not actually run")
    folded_share = record_vector.record_statement_ms(budget, divisor)
    # ⛔ THE RESERVE'S SIZE, over the MEASURED per-round count. A fifth data
    # statement per round with the divisor left at 4 now spends the whole read
    # (`500 - 125*5 = -125`) and this reds — the mutation the two previous
    # versions of this pin missed. The multi-round loop's total is bounded by
    # `_FoldedArmBudget` (see the guard pin below).
    reserve = budget - folded_share * statements
    assert reserve >= folded_share, (
        f"the folded arm leaves only {reserve} ms of a {budget} ms read for the "
        f"graph branch after {statements} × {folded_share} ms statements — less "
        "than one full share, so a cancelled kNN hands the label's real path a "
        "floored timeout and it returns nothing")
    # ⛔ WHICH DIVISOR THE ARM *USES* IS PINNED IN ANOTHER ROW, AND ONLY BY
    # OBSERVATION — see `test_each_arm_states_its_own_divisor_at_the_door` below,
    # which reads the bound the leg hands `open_record`. It used to be pinned
    # HERE as ``"FOLD_ARM_DIVISOR" in ast.unparse(vector_search)``, and that
    # assertion was VACUOUS: `ast.unparse` includes the DOCSTRING, and the
    # docstring names the constant — so it answered "does this function mention
    # it", never "does it use it". Measured at `2a29894bc41f`: with the folded
    # branch's selection mutated to `RECORD_LEG_STATEMENTS_PER_READ` — the
    # divisor-equals-the-count defect `FOLD_ARM_DIVISOR` exists to prevent — the
    # whole file stayed GREEN (`#13466` cycle 8, P2, fifth recurrence).


def test_each_arm_states_its_own_divisor_at_the_door(monkeypatch):
    """⛔ THE `#11691` RESERVE, OBSERVED AT THE VALUE — not in the function's PROSE.

    `vector_search` decides the divisor per arm and hands the quotient to
    `record_serve.open_record` as `statement_timeout_ms`; that value IS the
    reserve policy, so it is what this row asserts:

    * a folded label (`object`/`subject`) issues FOUR data statements per round
      and must get a FIFTH of the read (`FOLD_ARM_DIVISOR`, 5) — 100 ms of 500;
    * the column arm issues TWO and must get a THIRD
      (`RECORD_LEG_STATEMENTS_PER_READ`, 3) — 166 ms of 500.

    Both arms are asserted in ONE test on purpose: the failure this guards is the
    folded arm silently falling back to the column arm's divisor, and only a
    comparison between the two bounds can see that.

    ⛔ NON-VACUITY (measured, `#13466` cycle 8): mutate
    ``record_vector.py``'s ``statements = (FOLD_ARM_DIVISOR if folded else …)``
    to use `RECORD_LEG_STATEMENTS_PER_READ` in the folded branch and this reds on
    the first assert (166 ≠ 100) AND on the last (the two bounds collapse). The
    AST assertion it replaces stayed green under exactly that mutant.
    """
    budget = 500
    _, _, folded_door = _run_folded_read(
        monkeypatch, (["o_13422_term"], 0), timeout_ms=budget)
    _, _, column_door = _run_folded_read(
        monkeypatch, None, entity_type="point", timeout_ms=budget)

    expected_folded = record_vector.record_statement_ms(
        budget, record_vector.FOLD_ARM_DIVISOR)
    expected_column = record_vector.record_statement_ms(
        budget, record_vector.RECORD_LEG_STATEMENTS_PER_READ)
    folded_bound = folded_door["kwargs"].get("statement_timeout_ms")
    column_bound = column_door["kwargs"].get("statement_timeout_ms")

    assert folded_bound == expected_folded, (
        "the folded arm did not hand the door the bound its OWN divisor "
        f"produces: got {folded_bound} ms, expected {expected_folded} ms "
        f"({budget} / {record_vector.FOLD_ARM_DIVISOR}). Dividing by "
        f"RECORD_LEG_STATEMENTS_PER_READ "
        f"({record_vector.RECORD_LEG_STATEMENTS_PER_READ}) instead spends the "
        "whole read across its statements and hands the graph branch a "
        "floored timeout, which is the defect #13466 cycle 4 fixed")
    assert column_bound == expected_column, (
        "the column arm's bound moved: got "
        f"{column_bound} ms, expected {expected_column} ms "
        f"({budget} / {record_vector.RECORD_LEG_STATEMENTS_PER_READ})")
    assert folded_bound != column_bound, (
        "both arms divided the read by the same figure — the folded arm spent "
        "the whole read and the graph reserve `#11691` requires is gone")


def test_the_prefetch_does_not_select_the_payload_columns():
    """⛔ `SELECT *` ON THE PREFETCH IS A MEASURED ~2.0 s -> ~0.19 s (`#13466` P2).

    The fold reads no VECTOR payload, but `SELECT *` materialises both payload
    columns — `embedding` (the jsonb vector array) and `embedding_vec` (the
    generated `vector(384)`) — for every row of the label. ⚠️ It DOES read `props`
    (jsonb): `node_from_row` needs it, so `props` is NOT in the dropped set; an
    earlier version of this sentence said "no vector and no jsonb", which is false
    at this head and is exactly the sentence a lane would act on when widening
    `_fold_prefetch_dropped()` (`#13466` review P3). Per-row sizes, measured with `pg_column_size` on
    `pgvector/pgvector:pg16`: `embedding_vec` is a FIXED `vector(384)` =
    **1,544 B** (fixed-width, so it cannot be larger), and `embedding` jsonb for a
    384-element array is **4.6–7.7 KB** depending on whether the floats are
    short-repr or full-precision. Measured on 8,000 rows: **~2.0 s** with the
    payload, **~0.19 s** without, against the **125 ms** per-statement share a
    500 ms read gives four folded statements plus the graph's reserve.

    ⚠️ Keep the three numbers distinct — they are three DIFFERENT measurements and
    an earlier version of this docstring merged two of them (`#13466` cycle 4, P3):
    **27–47 ms** is the payload-free SELECT alone, **~0.19 s** is the whole
    prefetch-plus-fold STEP, and **~2.0 s** is that same step with `SELECT *`. So
    the payload-free step sits ~1.5x OVER its 125 ms share, not 4x under it: the
    step is what must be materialised, which is the follow-up the module docstring
    names. ⚠️ What the share IS, exactly: `FOLD_ARM_DIVISOR` = 5 and the arm ISSUES
    **four** statements per round, so a 500 ms read gives each statement 500 / 5 =
    **100 ms** and the fifth share is the graph branch's reserve — "five folded
    statements" conflates the DIVISOR with the COUNT, the
    defect `FOLD_ARM_STATEMENTS`/`FOLD_ARM_DIVISOR` were split to stop (`#13466`
    review P3). The jsonb floor is written 4.6 KB, not 4.8: 4,616 B was measured for a
    short-repr 384-element array and 4,845 B for this lane's real `object` rows, so
    the lower bound is the honest one to quote.

    ⚠️ The first version of this docstring carried the two figures REVERSED
    ("jsonb ~2.5 KB, `embedding_vec` ~7 KB") and the COLUMN arm's 166 ms share
    (`#13466` cycle 3, P3). Both are corrected here rather than left, because this
    is the test that defends the narrowing and a wrong cost model here is how the
    next lane re-derives the wrong fix.
    """
    from tortoise.cache_projection import GENERATED_COLUMNS
    from tortoise.record_projection import table_columns
    from tortoise.stored_form import STORED_VECTOR_PROPS

    # ⛔ The dropped set comes from the DECLARED homes, not a literal in this test
    # either (`#13466` cycle 2, P3): the first cut hardcoded the two names while its
    # docstring claimed to read those declarations.
    assert record_vector._fold_prefetch_dropped() == (
        frozenset(STORED_VECTOR_PROPS) | frozenset(GENERATED_COLUMNS))
    assert "embedding" in STORED_VECTOR_PROPS
    assert "embedding_vec" in GENERATED_COLUMNS

    columns = table_columns()
    for table in ("object", "subject"):
        rendered = record_vector._fold_prefetch_select(table)
        assert "embedding" not in rendered.replace(" ", ""), rendered
        assert "embedding_vec" not in rendered, rendered
        # …and it is the census minus exactly the two payload columns, so a
        # migration that adds a column is read without an edit here.
        expected = set(columns[table]) - record_vector._fold_prefetch_dropped()
        named = {part.strip().removeprefix("t.") for part in rendered.split(",")}
        assert named == expected, (sorted(expected - named), sorted(named - expected))
# ── 6. the prefetch's PYTHON half is bounded, and the decline is NAMED ────

def _drive_fold(monkeypatch, rows, excluded_statuses=None):
    """Run `_folded_terminal_keys` over REALISTIC rows and return what it built.

    `id` and `name` are DIFFERENT in these rows on purpose — see
    `test_the_fold_appends_the_LEGS_id_and_not_the_name`. The projection double
    mirrors what `node_from_row` really does: the key comes from
    `KEY_PROPERTY` (`id`) and the rest becomes `props`.

    `excluded_statuses` is threaded through because ``()`` is not "the default" —
    it is the caller's terminal-rows-IN opt-in, and the cage's two axes are gated
    on it together (see `test_the_audit_opt_in_drops_the_POSITION_axis_too`).
    """
    import tortoise.cache_projection as cp

    class _Node:
        """The attributes the fold reads (a RecordNode carries its label too)."""

        def __init__(self, row, label="Object"):
            self.label = label
            self.key = row.get("id")
            self.props = {key: value for key, value in row.items()
                          if key not in ("id", "has_embedding_vec")}

    monkeypatch.setattr(record_vector, "_rows_as_dicts", lambda cur: rows)
    monkeypatch.setattr(cp, "node_from_row", lambda label, row: _Node(row, label))
    monkeypatch.setattr(cp, "read_lifecycle_events", lambda conn, **kwargs: [])

    class _NoopCursor:
        def execute(self, sql, params=None):
            pass

    return record_vector._folded_terminal_keys(
        object(), _NoopCursor(),
        record_vector._Scope(org_id="org", graph_id="graph"), "object",
        excluded_statuses)


def test_an_object_ended_only_by_the_POSITION_axis_is_not_served(monkeypatch):
    """⛔ THE CAGE IS TWO AXES (`#13034`, design §6), NOT THE STATUS WORD ALONE.

    Both graph dense branches cage with `search_engine._exclude_status_clause` →
    `live._terminal_excluded`, which excludes a row whose STATUS word is terminal
    **and** a row the POSITION axis records as ended: `isClosed`, or a stage in
    the `terminal` slot. `_terminal_excluded`'s own docstring forbids a reader
    opting out of the position axis. The connector/pack stage fold writes that
    marker, and `apply_event_stream_folds` has already put both props on
    `node.props` — so a row ended ONLY by the position axis (`status` absent or
    `live`, flag set) is HIDDEN by the graph leg and was SERVED by this one: the
    `#689` fail-OPEN direction, silently, and it read as better recall. It also
    inflated `available`, so the shortfall assertion was measured against an
    uncaged population.

    RED on the status-only cage: `keys == []` for the two ended rows. The live
    row is asserted PRESENT and COUNTED on purpose (the vacuity guard every other
    terminal case in this file carries): a fold that excluded everything, or one
    that counted nothing, cannot pass this row.
    """
    keys, available = _drive_fold(monkeypatch, [
        # ended by `isClosed` alone — the connector/pack stage fold's marker
        {"id": "obj-closed", "name": "closedco", "status": None,
         "isClosed": True, "has_embedding_vec": True},
        # ended by a TERMINAL SLOT alone (the marker was never written)
        {"id": "obj-term-slot", "name": "slotco", "status": "live",
         "pipelineSlot": "terminal", "has_embedding_vec": True},
        # live on BOTH axes — must be SERVED and COUNTED (the vacuity guard)
        {"id": "obj-live", "name": "liveco", "status": "live",
         "isClosed": False, "pipelineSlot": "active",
         "has_embedding_vec": True},
    ])
    assert keys == ["obj-closed", "obj-term-slot"], (
        "a row the POSITION axis records as ended must join the fold's exclusion "
        f"set, exactly as the graph leg's `_terminal_excluded` hides it; got {keys} "
        "— a status-only cage SERVES what #689 hides, with no error")
    assert available == 1, (
        "`available` is the population the SHORTFALL assertion counts, so it must "
        f"drop the position-ended rows too; got {available}")


def test_the_audit_opt_in_drops_the_POSITION_axis_too(monkeypatch):
    """``excluded_statuses == ()`` is the caller's TERMINAL-ROWS-IN opt-in.

    The graph honours it by emitting NO clause at all — `_exclude_status_clause`
    returns the empty string for a falsy vocabulary — and that takes the position
    axis with it, because the whole clause is the one predicate. A record leg that
    dropped only the status half would disagree with the graph about the same
    request, which is the second way the two legs can serve different answers.

    RED if the position-axis test is applied unconditionally.
    """
    keys, available = _drive_fold(monkeypatch, [
        {"id": "obj-closed", "name": "closedco", "status": None,
         "isClosed": True, "has_embedding_vec": True},
        {"id": "obj-archived", "name": "acme-2", "status": "archived",
         "has_embedding_vec": True},
    ], excluded_statuses=())
    assert keys == [], (
        "the audit opt-in asks for TERMINAL ROWS IN, so neither axis may exclude "
        f"— the graph emits no clause at all; got {keys}")
    assert available == 2, (
        f"both rows are served under the opt-in; got available={available}")


def test_the_fold_appends_the_LEGS_id_and_not_the_name(monkeypatch):
    """⛔ THE CAGE'S EXCLUSION VALUE MUST BE THE COLUMN THE SELECT EMITS.

    The fold appends `node.key` and the kNN SELECTs `id`; `<> ALL(keys)` is a
    comparison of ONE coordinate against the SAME coordinate. Append a name
    instead and the clause compares NAMES to the `id` column — it excludes
    NOTHING, and terminal `Object`/`Subject` rows are served and reported as
    better recall, which is the `#689` fail-OPEN this PR exists to prevent.

    Mutation survivor this pins (`#13466` review): `keys.append(node.key)` ->
    `keys.append(node.props.get("name"))` left **206 DB-free tests green** — and
    the row that claimed to cover it (`test_the_fold_key_coordinate_is_the_legs_id_column`)
    only compares the two DECLARATIONS, so it cannot see a name substitution
    either. Its premise that "no behavioural test can tell" was false:
    `20261027000001` forces `node_key = id`, but `name = id` is NOT forced
    ("A name is a LOOKUP key now, not an identity"), so `id != name` is legal —
    which is exactly what these rows model.
    """
    keys, _available = _drive_fold(monkeypatch, [
        {"id": "obj-1-uuid", "name": "acme-2", "status": "archived",
         "has_embedding_vec": True},
        {"id": "obj-2-uuid", "name": "liveco", "status": None,
         "has_embedding_vec": True},
    ])
    assert keys == ["obj-1-uuid"], (
        "the terminal key must be the LEG's id (the column the SELECT emits and "
        f"`<> ALL` compares); got {keys} — a NAME here excludes nothing and "
        "serves the rows #689 hides")


def test_the_available_count_is_only_VECTOR_BEARING_non_terminal_rows(monkeypatch):
    """⛔ `available` FEEDS THE SHORTFALL ASSERTION, SO ITS CONJUNCTS MATTER.

    `available` is what the leg reports as the rows the filter selects; the
    shortfall assertion compares it with the rows the kNN returned, and a short
    answer raises `VectorShortfall` → `scan_fallback`. Counting a row that carries
    NO VECTOR inflates it and turns a complete read into a spurious shortfall.
    That is the NORMAL state, not an edge: `#13220`'s column "ARRIVES EMPTY" and
    every re-folded row stays NULL, so the folded arm would collapse to a graph
    scan for ordinary tenants.

    Mutation survivor this pins (`#13466` review):
    `if has_vector.get(node.key):` -> `if True:` left **175 DB-free tests green**.
    """
    keys, available = _drive_fold(monkeypatch, [
        {"id": "obj-live-vec", "name": "liveco", "status": None,
         "has_embedding_vec": True},
        {"id": "obj-live-novec", "name": "otherco", "status": None,
         "has_embedding_vec": False},
        {"id": "obj-term-vec", "name": "acme-2", "status": "archived",
         "has_embedding_vec": True},
    ])
    assert keys == ["obj-term-vec"], keys
    assert available == 1, (
        "`available` must count only VECTOR-BEARING non-terminal rows: the "
        f"vectorless live row and the terminal row do not count; got {available} "
        "— an inflated count makes a complete read look short and raises a "
        "spurious VectorShortfall (scan_fallback for the normal state)")


def test_the_prefetch_row_budget_declines_instead_of_truncating(monkeypatch):
    """⛔ `statement_timeout` CANNOT BOUND THE PYTHON FOLD, so this must.

    `_folded_terminal_keys` reads every row of the label and runs
    `node_from_row` over each in the CLIENT process, where no server-side timeout
    can cancel it. Past `_FOLDED_PREFETCH_ROW_BUDGET` it returns `None` (the
    caller then RAISES `RecordVectorDeclined`, so the fallback is named) and NEVER
    a truncated row set — a dropped row is a terminal key this leg would then
    SERVE, which is the `#689` fail-OPEN direction.

    RED if the budget check is removed (the fold would go on to project
    `budget + 1` rows), and RED if the `LIMIT` stops reaching the statement.
    """
    budget = record_vector._FOLDED_PREFETCH_ROW_BUDGET
    assert isinstance(budget, int) and budget > 0

    # ⛔ THE FIXTURE MUST LET THE FOLD COMPLETE, or this row reds on whatever the
    # runaway path hits next (`AttributeError: 'NoneType' object has no attribute
    # 'cursor'`, then `KeyError: 'has_embedding_vec'`) instead of on its own
    # assertion — the right row with the wrong diagnosis (`#13466` review P3).
    # The journal half and the projection are therefore stubbed here too: with the
    # bound removed the fold RETURNS `([], budget + 1)` and the `is None` below
    # fails with the message that names the behaviour.
    import tortoise.cache_projection as cp

    class _Node:
        label = "Object"
        key = "o_13422_row"
        props: ClassVar[dict] = {}

    monkeypatch.setattr(cp, "read_lifecycle_events", lambda conn, **kwargs: [])
    monkeypatch.setattr(cp, "node_from_row", lambda label, row: _Node())

    class _OverBudgetCursor:
        """`budget + 1` rows, WITH the probe column a real prefetch always selects.

        ⚠️ The probe column is part of the fixture on purpose (`#13466` review P3):
        the first version returned `("id",)`-shaped rows, so the over-budget mutant
        red as `KeyError: 'has_embedding_vec'` from the pop instead of this row's
        own message — the right row, the wrong diagnosis. A row shape a real
        prefetch cannot produce is not a fixture.
        """

        description: ClassVar[list[tuple[str]]] = [("id",), ("has_embedding_vec",)]

        def __init__(self):
            self.sql = ""
            self.params: tuple = ()

        def execute(self, sql, params=None):
            self.sql, self.params = sql, tuple(params or ())

        def fetchall(self):
            return [("o_13422_row", True)] * (budget + 1)

    cur = _OverBudgetCursor()
    assert record_vector._folded_terminal_keys(
        None, cur, record_vector._Scope(org_id="org", graph_id="graph"),
        "object", None) is None, (
        "an over-budget `object` prefetch must decline, never fold a TRUNCATED "
        "row set")
    assert "LIMIT %s" in cur.sql, cur.sql
    assert cur.params[-1] == budget + 1, cur.params


def test_the_probe_column_is_POPPED_before_the_projection(monkeypatch):
    """⛔ THE POP IS LOAD-BEARING, AND NOTHING PINNED IT (`#13466` review).

    `node_from_row` refuses an unclassified column by design, so handing it the
    prefetch's `has_embedding_vec` probe makes EVERY read of these two labels
    raise `UnknownRecordColumn` — i.e. a silent graph fallback for `object` and
    `subject` on every read, the exact `#689`-cage-not-being-served failure this
    PR exists to remove.

    Mutation survivor that made this test necessary: `row.pop("has_embedding_vec")`
    to `row.get("has_embedding_vec")` left **71 tests green** in this file,
    `test_13220` and `test_11691` — every DB-free pin either stubs
    `node_from_row` (so the extra key is invisible) or returns before the pop.

    Written as a spy on the row the projection RECEIVES, not as a call into the
    real projection: the claim is about the row's SHAPE, and a realistic
    `object` row would make this pin depend on the placement table instead of on
    the pop it is here to protect.
    """
    import tortoise.cache_projection as cp

    seen: list[dict] = []

    class _Node:
        """The attributes the fold reads — a double, not a projection."""

        def __init__(self, key, label="Object"):
            self.label = label
            self.key = key
            self.props: dict = {}

    def _spy(label, row):
        seen.append(dict(row))
        return _Node(row.get("id"), label)

    monkeypatch.setattr(record_vector, "_rows_as_dicts",
                        lambda cur: [{"id": "o_13422_probe",
                                      "has_embedding_vec": True}])
    monkeypatch.setattr(cp, "node_from_row", _spy)
    monkeypatch.setattr(cp, "read_lifecycle_events", lambda conn, **kwargs: [])

    class _NoopCursor:
        """The prefetch's `execute` — the rows it returns are stubbed above."""

        def execute(self, sql, params=None):
            pass

    record_vector._folded_terminal_keys(
        object(), _NoopCursor(),
        record_vector._Scope(org_id="org", graph_id="graph"), "object", None)

    assert seen, "the projection was never reached — the fold returned early"
    assert "has_embedding_vec" not in seen[0], (
        "the probe column reached `node_from_row`, which refuses an "
        "unclassified column: every `object`/`subject` read would raise "
        "`UnknownRecordColumn` and fall back to the graph, silently")
    assert "id" in seen[0], seen[0]


def test_the_prefetch_event_budget_declines_and_bounds_the_event_read(monkeypatch):
    """The journal half of the same bound, and it is asked for BOUNDED.

    `read_lifecycle_events` with no `target` returns the tenant's whole
    status-bearing stream and `apply_event_stream_folds` then builds two dicts
    over it — Python, uncancellable. The leg must ASK for `budget + 1` events (so
    "exactly at" and "one past" are distinguishable) and decline on the overflow.
    """
    import tortoise.cache_projection as cp

    budget = record_vector._FOLDED_PREFETCH_EVENT_BUDGET
    assert isinstance(budget, int) and budget > 0
    asked: dict = {}

    def _events(conn, **kwargs):
        asked.update(kwargs)
        # ⛔ The READER owns the overflow verdict — see the pin below. The LIMIT
        # bounds ROWS while the parse loop DROPS rows, so a count the caller can
        # take would under-count the stream by the number of drops. Returning a
        # `budget + 1`-long tuple here (the previous pin) could not see that gap.
        raise cp.LifecycleEventStreamTruncated(budget + 1)

    # The ROWS half of the prefetch is replaced rather than faked column by
    # column: its SELECT is `_fold_prefetch_select`'s business (pinned above) and
    # this pin is about the EVENT bound, so the row shape must not be able to
    # red it.
    monkeypatch.setattr(record_vector, "_rows_as_dicts",
                        lambda cur: [{"id": "o_13422_row",
                                      "has_embedding_vec": True}])
    class _NoopCursor:
        """The prefetch's `execute` — the rows it returns are stubbed above."""

        def execute(self, sql, params=None):
            pass

    monkeypatch.setattr(cp, "node_from_row", lambda label, row: object())
    monkeypatch.setattr(cp, "read_lifecycle_events", _events)
    assert record_vector._folded_terminal_keys(
        object(), _NoopCursor(),
        record_vector._Scope(org_id="org", graph_id="graph"),
        "object", None) is None, (
        "an over-budget journal prefetch must decline, never fold a TRUNCATED "
        "event stream (an unapplied terminal fold serves the row)")
    assert asked.get("limit") == budget + 1, asked


def test_a_dropped_row_cannot_hide_an_over_budget_event_stream():
    """⛔ THE WITNESS IS THE ROW COUNT, NOT THE EVENT COUNT (`#13466` review P2).

    `_lifecycle_events` applies its `LIMIT` to RAW rows and then DROPS the rows
    its parse loop cannot use (a non-int `seq`, a creation record with no
    `node_id`, a payload with no `eventKind`). So `len(events)` under-counts the
    stream by exactly the number of drops, and a caller that fetches `budget + 1`
    and compares `len(events) > budget` CANNOT see truncation once one row is
    dropped: the guard passes, the fold replays a truncated stream, terminal
    folds go unapplied, and the leg SERVES rows the record calls terminal — the
    `#689` fail-OPEN direction the budget exists to prevent.

    This drives the REAL reader over a fake cursor: `budget + 1` raw rows of
    which exactly ONE is unparseable. Reproduced before the fix as 50,001 raw
    rows -> 50,000 parsed events -> `len(events) > 50_000` false -> no decline,
    with 10,000 events never seen.
    """
    import tortoise.cache_projection as cp

    budget = record_vector._FOLDED_PREFETCH_EVENT_BUDGET
    assert isinstance(budget, int) and budget > 0

    rows = [{"seq": i, "event_type": "EntityRecorded",
             "event_kind": "EntityRecorded", "restatus_status": None,
             "node_id": f"n_{i}", "label": "Object"}
            for i in range(budget + 1)]
    # ONE row the parse loop drops: `int(row.get("seq"))` raises -> `continue`.
    rows[7]["seq"] = "not-an-int"

    class _Cur:
        """Only `execute`/`fetchall` are reached — dict rows bypass `description`."""

        def execute(self, sql, params=None):
            self.sql, self.params = sql, tuple(params or ())

        def fetchall(self):
            return rows

    cur = _Cur()
    with pytest.raises(cp.LifecycleEventStreamTruncated):
        cp._lifecycle_events(cur, org_id="org", graph_id="graph",
                             limit=budget + 1)
    assert cur.params[-1] == budget + 1, cur.params
    # ⛔ THE CLAUSE, NOT JUST THE PARAMETER (`#13466` review P3). Pinning
    # `params[-1]` alone left `tail = ""` alive: the read then carries the bound
    # in its param tuple and NONE in its SQL, so it fetches the tenant's whole
    # status-bearing journal into the uncancellable client-side fold that
    # `_FOLDED_PREFETCH_EVENT_BUDGET` exists to bound — with every DB-free row
    # green (measured: 24/24).
    assert " LIMIT %s" in cur.sql, (
        "the event bound reached the PARAMS but not the STATEMENT — the leg then "
        f"folds the tenant's whole journal in Python: {cur.sql}")
    # …and the unbounded path stays byte-identical: no clause, no param, so the
    # bound cannot change a pre-existing read's plan (`limit=None` is the default
    # every other caller uses).
    unbounded = _Cur()
    cp._lifecycle_events(unbounded, org_id="org", graph_id="graph")
    assert " LIMIT " not in unbounded.sql, unbounded.sql
    assert unbounded.params == ("org", "graph"), unbounded.params

    # Control: the same corpus with the skip repaired still raises. A FULL page
    # is the verdict — `LIMIT budget + 1` cannot tell "exactly at" from "one
    # past", and declining is the safe side of that ambiguity. This half keeps
    # the pin honest about WHAT it is testing (the witness), rather than turning
    # one malformed row into a special case.
    rows[7]["seq"] = 7
    with pytest.raises(cp.LifecycleEventStreamTruncated):
        cp._lifecycle_events(_Cur(), org_id="org", graph_id="graph",
                             limit=budget + 1)

    # And an UNDER-budget page does NOT raise: the bound must not decline the
    # ordinary small-tenant read the leg exists to serve.
    assert cp._lifecycle_events(_Cur(), org_id="org", graph_id="graph",
                                limit=budget + 2)[0].seq == 0


def test_an_over_budget_prefetch_raises_the_NAMED_decline(monkeypatch):
    """`_folded_candidate_terminal_keys` returning `None` raises `RecordVectorDeclined`."""
    round1 = [(f"o_13422_{i}", 0.01 * i, None) for i in range(40)]
    with pytest.raises(record_vector.RecordVectorDeclined):
        _run_folded_read(monkeypatch, None, knn_batches=[round1])


# ── 7. #13629 candidate-scoped HNSW post-folding regressions ────────────────

def _stub_candidate_db(monkeypatch, *, batches, total_with_vec=0,
                       rows_by_id=None, fold_fn=None, events=(),
                       events_exc=None):
    """Wire `vector_search` to controllable HNSW candidate batches + PK rows."""
    import tortoise.cache_projection as cp
    import tortoise.record_projection as rp
    import tortoise.record_serve as rs

    statements: list[tuple[str, tuple]] = []
    batch_idx = 0
    last_sql = ""
    last_params: tuple = ()

    class _Cur:
        description = (("id",), ("distance",), ("recency",))

        def execute(self, sql, params=None):
            nonlocal last_sql, last_params
            last_sql = sql
            last_params = tuple(params or ())
            statements.append((sql, last_params))

        def fetchall(self):
            nonlocal batch_idx
            if "<=>" in last_sql:
                if batch_idx < len(batches):
                    out = batches[batch_idx]
                    batch_idx += 1
                    return out
                return []
            if "t.node_key = ANY(%s)" in last_sql and rows_by_id is not None:
                wanted = last_params[2]
                return [rows_by_id[k] for k in wanted if k in rows_by_id]
            return []

        def fetchone(self):
            if "count(*)" in last_sql:
                return (total_with_vec,)
            return (0,)

        def close(self):
            return None

    class _Conn:
        def close(self):
            return None

    cur = _Cur()
    monkeypatch.setattr(rs, "open_record", lambda *a, **k: _Conn(), raising=True)
    monkeypatch.setattr(rp, "scope_connection", lambda c, org: cur, raising=True)
    if fold_fn is not None:
        monkeypatch.setattr(
            record_vector, "_folded_candidate_terminal_keys", fold_fn, raising=True)
    else:
        class _Node:
            def __init__(self, label, row):
                self.label = label
                self.key = row["id"]
                self.props = {k: v for k, v in row.items() if k != "id"}

        monkeypatch.setattr(
            record_vector, "_rows_as_dicts",
            lambda c: list(c.fetchall()), raising=True)
        monkeypatch.setattr(cp, "node_from_row", _Node, raising=True)
        if events_exc is not None:
            def _raise_events(conn, **kwargs):
                raise events_exc
            monkeypatch.setattr(cp, "read_lifecycle_events", _raise_events, raising=True)
        else:
            monkeypatch.setattr(
                cp, "read_lifecycle_events",
                lambda conn, **kwargs: tuple(events), raising=True)
    return statements


def test_candidate_postfold_handles_large_corpus_without_full_table_prefetch(monkeypatch):
    """Over 10k rows (`_folded_terminal_keys` forbidden) still returns top-K live objects."""
    def _forbid(*_a, **_k):
        raise AssertionError("dense object read must never call _folded_terminal_keys")

    monkeypatch.setattr(record_vector, "_folded_terminal_keys", _forbid, raising=True)
    # Simulate a 43k-object corpus where round 1 returns 40 nearest HNSW candidates.
    round1 = [(f"obj_{i}", 0.01 * i, f"2026-12-23T00:00:{i % 60:02d}Z") for i in range(40)]
    rows_by_id = {f"obj_{i}": {"id": f"obj_{i}", "name": f"Obj {i}", "status": "live"}
                  for i in range(40)}
    rows_by_id["obj_0"]["status"] = "archived"
    rows_by_id["obj_2"]["isClosed"] = True
    statements = _stub_candidate_db(
        monkeypatch, batches=[round1], total_with_vec=43364, rows_by_id=rows_by_id)
    hits = record_vector.vector_search(
        record_vector._Scope(org_id="org_big", graph_id="g_big"),
        "object", [0.1] * 8, 5, record_dsn="postgresql://localhost/record")
    assert [h[0] for h in hits] == ["obj_1", "obj_3", "obj_4", "obj_5", "obj_6"]
    pk_sqls = [sql for sql, _ in statements if "t.node_key = ANY(%s)" in sql]
    assert len(pk_sqls) == 1


def test_candidate_postfold_expands_across_rounds_and_excludes_seen_ids(monkeypatch):
    """When round 1 is mostly terminal, round 2 excludes seen ids and keeps distance order."""
    round1 = [(f"o1_{i}", 0.01 * i, None) for i in range(32)]
    round2 = [(f"o2_{i}", 0.50 + 0.01 * i, None) for i in range(40)]
    terminal_set = {f"o1_{i}" for i in range(30)}  # only o1_30 and o1_31 survive
    seen_calls: list[list[str]] = []

    def _fold(_conn, _cur, _scope, _et, candidate_ids, _exc, **_kwargs):
        seen_calls.append(list(candidate_ids))
        return terminal_set & set(candidate_ids)

    statements = _stub_candidate_db(
        monkeypatch, batches=[round1, round2], total_with_vec=500, fold_fn=_fold)
    hits = record_vector.vector_search(
        record_vector._Scope(org_id="org", graph_id="g"),
        "object", [0.1] * 8, 5, record_dsn="postgresql://localhost/record")
    assert [h[0] for h in hits] == ["o1_30", "o1_31", "o2_0", "o2_1", "o2_2"]
    assert len(seen_calls) == 2
    knn_sqls = [(sql, params) for sql, params in statements if "<=>" in sql]
    assert len(knn_sqls) == 2
    assert "<> ALL(%s)" not in knn_sqls[0][0]
    assert "<> ALL(%s)" in knn_sqls[1][0]
    excluded_arg = next(p for p in knn_sqls[1][1] if isinstance(p, (list, tuple)))
    assert set(excluded_arg) == {f"o1_{i}" for i in range(32)}


def test_candidate_postfold_breaks_cross_round_ties_before_trimming(monkeypatch):
    terminal = [(f"dead{i}", 0.0, None) for i in range(31)]
    first = [*terminal, ("z", 0.2, "2026-01-01")]
    second = [
        ("nearest", 0.1, None),
        ("a", 0.2, "2026-01-02"),
        ("b", 0.2, "2026-01-02"),
        ("zero", float("nan"), "2026-01-03"),
    ]
    statements = _stub_candidate_db(
        monkeypatch, batches=[first, second],
        fold_fn=lambda *_a, **_k: {row[0] for row in terminal})
    hits = record_vector.vector_search(
        record_vector._Scope(org_id="org", graph_id="g"),
        "object", [0.1] * 8, 2, record_dsn="postgresql://localhost/record")
    assert hits == [second[0], second[2]]
    assert sum("<=>" in sql for sql, _ in statements) == 2


def test_candidate_postfold_raises_shortfall_when_hnsw_stops_short(monkeypatch):
    """A short HNSW batch while more vector-bearing rows exist raises VectorShortfall."""
    short_batch = [("obj_0", 0.1, None), ("obj_1", 0.2, None)]
    _stub_candidate_db(
        monkeypatch, batches=[short_batch], total_with_vec=10,
        fold_fn=lambda *_a, **_k: set())
    with pytest.raises(record_vector.VectorShortfall):
        record_vector.vector_search(
            record_vector._Scope(org_id="org", graph_id="g"),
            "object", [0.1] * 8, 5, record_dsn="postgresql://localhost/record")


def test_candidate_postfold_small_corpus_with_terminal_rows_does_not_shortfall(monkeypatch):
    """When HNSW returns every vector-bearing row, filtering terminal rows is honest."""
    batch = [("obj_live", 0.1, None), ("obj_term", 0.2, None)]
    _stub_candidate_db(
        monkeypatch, batches=[batch], total_with_vec=2,
        fold_fn=lambda *_a, **_k: {"obj_term"})
    hits = record_vector.vector_search(
        record_vector._Scope(org_id="org", graph_id="g"),
        "object", [0.1] * 8, 5, record_dsn="postgresql://localhost/record")
    assert [h[0] for h in hits] == ["obj_live"]


def test_candidate_postfold_audit_opt_in_skips_fold_and_returns_terminal(monkeypatch):
    """`excluded_statuses=()` runs direct kNN with zero candidate PK/fold queries."""
    batch = [("obj_term", 0.1, None), ("obj_live", 0.2, None)]
    statements = _stub_candidate_db(
        monkeypatch, batches=[batch], total_with_vec=2,
        fold_fn=lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("must not fold on ()")))
    hits = record_vector.vector_search(
        record_vector._Scope(org_id="org", graph_id="g"),
        "object", [0.1] * 8, 2, excluded_statuses=(),
        record_dsn="postgresql://localhost/record")
    assert [h[0] for h in hits] == ["obj_term", "obj_live"]
    assert not any("t.node_key = ANY(%s)" in sql for sql, _ in statements)


def test_candidate_postfold_event_truncation_declines_and_missing_row_fails_closed(monkeypatch):
    """Truncated lifecycle stream declines; vanished candidate row is excluded fail-closed."""
    import tortoise.cache_projection as cp

    # (a) Truncated lifecycle stream -> RecordVectorDeclined
    round1 = [(f"obj_{i}", 0.01 * i, None) for i in range(4)]
    rows_by_id = {f"obj_{i}": {"id": f"obj_{i}", "name": f"Obj {i}"} for i in range(4)}
    _stub_candidate_db(
        monkeypatch, batches=[round1], total_with_vec=4, rows_by_id=rows_by_id,
        events_exc=cp.LifecycleEventStreamTruncated(50001))
    with pytest.raises(record_vector.RecordVectorDeclined, match="event budget"):
        record_vector.vector_search(
            record_vector._Scope(org_id="org", graph_id="g"),
            "object", [0.1] * 8, 2, record_dsn="postgresql://localhost/record")

    # (b) Candidate returned by HNSW but missing from PK lookup -> excluded (fail-closed)
    rows_missing = {"obj_0": {"id": "obj_0", "name": "Obj 0"},
                    "obj_2": {"id": "obj_2", "name": "Obj 2"}}
    _stub_candidate_db(
        monkeypatch, batches=[round1], total_with_vec=4, rows_by_id=rows_missing)
    hits = record_vector.vector_search(
        record_vector._Scope(org_id="org", graph_id="g"),
        "object", [0.1] * 8, 2, record_dsn="postgresql://localhost/record")
    assert [h[0] for h in hits] == ["obj_0", "obj_2"]



def test_candidate_postfold_folds_id_pinned_event_on_the_carrier_population(monkeypatch):
    """`#16224`: a candidate window must not re-key an id-pinned event onto a
    same-named manual carrier outside the authoritative population's decision."""
    import tortoise.cache_projection as cp

    manual = {"id": "manual-1", "name": "example/widgets-2#7",
              "object_kind": "pm:issue", "props": {}}
    imported = {"id": "github-issue-example/widgets-2-7",
                "name": "example/widgets-2#7",
                "object_kind": "pm:issue", "props": {}}
    population = [manual, imported]
    statements: list[str] = []

    class _Cur:
        _last = ""

        def execute(self, sql, params=None):
            statements.append(sql)
            self._last = sql

        def fetchall(self):
            if "name = ANY(%s)" in self._last and "node_key = ANY(%s)" in self._last:
                return list(population)
            if "t.node_key = ANY(%s)" in self._last:
                return [manual]
            return []

        def close(self):
            return None

    close_event = cp.LifecycleEvent(
        seq=1, event_kind="github.issue.closed",
        object_name="example/widgets-2#7",
        target_object_id="github-issue-example/widgets-2-7")
    monkeypatch.setattr(cp, "read_lifecycle_events",
                        lambda conn, **kwargs: (close_event,), raising=True)
    monkeypatch.setattr(record_vector, "_rows_as_dicts",
                        lambda c: list(c.fetchall()), raising=True)

    terminal = record_vector._folded_candidate_terminal_keys(
        object(), _Cur(),
        record_vector._Scope(org_id="org", graph_id="g"),
        "object", ["manual-1"], None)
    assert terminal == set(), (
        "the candidate window folded an id-pinned event onto the same-named "
        f"manual carrier: {terminal}")
    pop_sqls = [sql for sql in statements
                if "t.name = ANY(%s) OR t.node_key = ANY(%s)" in sql]
    assert pop_sqls, (
        "the fold never consulted the #16224 carrier population via indexed node_key")
    assert all("SELECT *" not in sql and "embedding" not in sql for sql in pop_sqls), (
        f"carrier_population_nodes must omit vector payloads on dense leg: {pop_sqls}")


def test_the_carrier_population_bind_is_bounded_by_the_budget(monkeypatch):
    """An event-derived carrier array past the bind budget declines the read."""
    import tortoise.cache_projection as cp

    class _Cur:
        _last = ""

        def execute(self, sql, params=None):
            self._last = sql

        def fetchall(self):
            if "t.node_key = ANY(%s)" in self._last:
                return [{"id": "cand-1", "name": "widget",
                         "object_kind": "pm:issue", "props": {}}]
            return []

        def close(self):
            return None

    monkeypatch.setattr(record_vector, "_FOLDED_TERMINAL_KEY_BUDGET", 8,
                        raising=True)
    wide_event = cp.LifecycleEvent(
        seq=1, event_kind="event.recorded",
        about_names=tuple(f"about-{i}" for i in range(20)))
    monkeypatch.setattr(cp, "read_lifecycle_events",
                        lambda conn, **kwargs: (wide_event,), raising=True)
    monkeypatch.setattr(record_vector, "_rows_as_dicts",
                        lambda c: list(c.fetchall()), raising=True)
    with pytest.raises(record_vector.RecordVectorDeclined) as declined:
        record_vector._folded_candidate_terminal_keys(
            object(), _Cur(),
            record_vector._Scope(org_id="org", graph_id="g"),
            "object", ["cand-1"], None)
    message = str(declined.value)
    assert "8" in message, message
    assert "bind budget" in message, message


def test_candidate_postfold_declines_before_spending_the_graphs_budget_reserve(monkeypatch):
    """The multi-round arm stops before it would consume the read's reserve (`#11691`)."""
    import types

    b1 = [(f"t1_{i}", 0.01 * i, None) for i in range(32)]
    b2 = [(f"t2_{i}", 1.0 + 0.01 * i, None) for i in range(32)]
    b3 = [(f"t3_{i}", 2.0 + 0.01 * i, None) for i in range(32)]
    all_terminal = {r[0] for b in (b1, b2, b3) for r in b}
    clock = {"t": 0.0}

    def _slow_fold(*_a, **_k):
        clock["t"] += 0.2  # each round's folded work is slow
        return all_terminal

    statements = _stub_candidate_db(
        monkeypatch, batches=[b1, b2, b3], total_with_vec=1000,
        fold_fn=_slow_fold)
    monkeypatch.setattr(
        record_vector, "time",
        types.SimpleNamespace(monotonic=lambda: clock["t"]), raising=True)
    with pytest.raises(record_vector.RecordVectorDeclined,
                       match="exhausted its share"):
        record_vector.vector_search(
            record_vector._Scope(org_id="org", graph_id="g"),
            "object", [0.1] * 8, 5, record_dsn="postgresql://localhost/record",
            timeout_ms=500)
    knn = [s for s in statements if "<=>" in s[0]]
    assert len(knn) == 2, (
        f"the arm issued {len(knn)} kNN rounds past its budget share; the "
        "graph's reserve was spent")

def test_candidate_postfold_serves_a_limit_above_the_per_round_window_cap(monkeypatch):
    """A caller limit above `MAX_WINDOW * MAX_ROUNDS` is served, not declined."""
    batch = [(f"o_{i}", 0.01 * i, None) for i in range(1600)]
    _stub_candidate_db(
        monkeypatch, batches=[batch], total_with_vec=1600,
        fold_fn=lambda *_a, **_k: set())
    hits = record_vector.vector_search(
        record_vector._Scope(org_id="org", graph_id="g"),
        "object", [0.1] * 8, 1600, record_dsn="postgresql://localhost/record")
    assert len(hits) == 1600
    assert [h[0] for h in hits[:2]] == ["o_0", "o_1"]

def test_candidate_postfold_serves_a_large_limit_in_budget_clamped_rounds(monkeypatch):
    """A limit above the budget is served across rounds, each bind within it."""
    batch1 = [(f"o_{i}", 0.01 * i, None) for i in range(0, 4000)]
    batch2 = [(f"o_{i}", 0.01 * i, None) for i in range(4000, 5001)]

    def _fold(_conn, _cur, _scope, _et, ids, _exc, **_kwargs):
        return {"o_0"} & set(ids)

    statements = _stub_candidate_db(
        monkeypatch, batches=[batch1, batch2], total_with_vec=5001,
        fold_fn=_fold)
    hits = record_vector.vector_search(
        record_vector._Scope(org_id="org", graph_id="g"),
        "object", [0.1] * 8, 5000, record_dsn="postgresql://localhost/record")
    ids = [h[0] for h in hits]
    assert len(ids) == 5000, ids[:3]
    assert "o_0" not in ids and "o_5000" in ids
    windows = [params[-1] for sql, params in statements if "<=>" in sql]
    assert windows and all(w <= 4000 for w in windows), windows


def test_candidate_postfold_scans_past_the_first_window_when_candidates_are_terminal(monkeypatch):
    """A small limit with >280 terminal candidates still finds live rows."""
    b1 = [(f"t0_{i}", 0.01 * i, None) for i in range(40)]
    b2 = [(f"t1_{i}", 1.0 + 0.01 * i, None) for i in range(80)]
    b3 = [(f"t2_{i}", 2.0 + 0.01 * i, None) for i in range(160)]
    b4 = ([(f"live_{i}", 4.0 + 0.01 * i, None) for i in range(10)]
          + [(f"t3_{i}", 5.0 + 0.01 * i, None) for i in range(310)])
    folds = []

    def _fold(*args, **_kwargs):
        cands = list(args[4])
        folds.append(cands)
        return {c for c in cands if c.startswith("t")}

    _stub_candidate_db(
        monkeypatch, batches=[b1, b2, b3, b4], total_with_vec=1000,
        fold_fn=_fold)
    hits = record_vector.vector_search(
        record_vector._Scope(org_id="org", graph_id="g"),
        "object", [0.1] * 8, 10, record_dsn="postgresql://localhost/record")
    assert [h[0] for h in hits] == [f"live_{i}" for i in range(10)]
    assert len(folds) == 4
