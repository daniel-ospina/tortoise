"""#11642 — the Postgres dense leg, and the erasure residual scan.

Two subjects, and they are one file because they are one DECISION's two halves:
the move puts an ANN leg in Postgres (`tortoise/record_vector.py`) and therefore
puts a copy of every vector in two stores, which is why the erasure attestation
had to grow a second store (`tortoise/embedding_residual_scan.py`).

⛔ NOTHING HERE NEEDS A LIVE POSTGRES. That is deliberate rather than convenient:
the repo's record legs that DO need one (`tests/test_record_serve_live.py`) skip
in every CI leg today, so a pin written only there would be green because it
never ran. What is pinnable without a database is the part that has been wrong
before: which labels are served, what an unserved label does, what a failure
does, when the leg is armed, and the difference between "the store holds
nothing" and "nobody looked".
"""
from __future__ import annotations

import pytest

from tortoise import record_vector
from tortoise.embedding_residual_scan import (
    CLEAN,
    EXIT_CLEAN,
    EXIT_RESIDUE,
    EXIT_UNAVAILABLE,
    RESIDUE,
    UNAVAILABLE,
    ResidualScan,
)

# ── the served set ──────────────────────────────────────────────────────────

def test_only_the_labels_whose_vector_the_record_carries_are_served():
    """Seven entity types, five labels — and `object`/`subject` are now among them.

    ⛔ THE HISTORY, restated so it is not re-derived from a false starting point.
    `object`/`subject` were withheld while their vector had no record column
    (#13220 says why that premise is retired: `20261117000001_…` gives both
    tables `embedding` + a generated `embedding_vec` + an HNSW index, and the
    write seam fills them). What still blocked the READ was `#689`'s
    TERMINAL-STATUS CAGE — `search_engine._STATUS_FILTERED_LABELS` drops
    superseded/deprecated/archived/retracted entities from the dense leg, and the
    record holds no `status` COLUMN for these two labels to filter on.

    `#13422` pays that cage from the RECORD'S OWN FOLD
    (`record_vector._folded_terminal_keys` → `cache_projection.apply_event_stream_folds`
    over `public.journal_event`) rather than from a column or from the two-value
    SQL view, so both labels are served with the exclusion applied. ⚠️ A lane that
    re-reads "the record has no status column" as "the label is unserved" will
    re-withhold them and re-open the issue: the column arm and the folded arm are
    two ways to apply ONE cage, and `_STATUS_COLUMN` names which one a label
    takes.
    """
    assert set(record_vector.LABEL_SERVED) == {
        "point", "operator", "source", "document", "event",
        "object", "subject"}


def test_every_served_label_is_a_real_entity_type():
    """The map must not invent a vocabulary the runner would reject.

    `run_vector_query` validates `entity_type` against
    `tortoise.security.VALID_ENTITY_TYPES` before it does anything, so a key
    here that is not in that set can never be reached — a dead entry that reads
    as coverage.
    """
    from tortoise.security import VALID_ENTITY_TYPES

    assert set(record_vector.LABEL_SERVED) <= set(VALID_ENTITY_TYPES)


def test_an_unserved_label_answers_None_not_empty():
    """⛔ `None` ≠ `[]` — the arm that decides whether the graph answers at all.

    `vector_search`'s THREE outcomes are a contract, not a detail: `None` means
    "no record table serves this label — the caller MUST take its graph branch",
    while `[]` is a genuine empty answer from a served label. Collapsing the two
    turns every unserved label's real path into an empty dense result, which
    renders as "the corpus holds nothing" (`#4999`).

    ⛔ THIS PIN IS RE-ESTABLISHED HERE (`#13466` cycle 5, P3). This file's
    docstring advertises "what an unserved label does" as pinned without a
    database, and the test that did it —
    `test_an_unserved_label_answers_None_not_empty`, deleted when `object`/
    `subject` became served — left `vector_search`'s `mapping is None` arm
    (cited by SYMBOL, not a line range: the range this pin first named had
    already moved twice — once by `fbfb6f6a98` itself — and landed on prose)
    with ZERO witnesses. `LABEL_SERVED` is now
    exactly the seven `security.VALID_ENTITY_TYPES`, so `None` is reachable only
    for a label OUTSIDE that set — which is what this asks for.

    No DSN, no driver: the arm returns before any connection is opened, so a
    regression there would be caught here rather than as a mystery timeout.
    """
    scope = record_vector._Scope(org_id="o", graph_id="g")
    # `session` is a real entity type the runner knows and the record does not
    # serve, so this is the exact shape a caller hits today.
    assert record_vector.vector_search(scope, "session", [0.0] * 384, 10) is None, (
        "an unserved label must answer None (take your graph branch) and "
        "never an empty list, which reads as 'the store holds nothing'")
    # …and the served arm still answers a LIST, so the two are distinguishable.
    assert isinstance(
        record_vector.vector_search(scope, "point", [0.0] * 384, 0), list), (
        "a served label must never answer None — the caller would take its "
        "graph branch for a label the record serves")


def test_the_id_column_matches_the_runners_id_field():
    """#448's three-way `id_field` derivation, restated in SQL.

    `source`/`document` answer the canonical key `url`, `event` answers
    `event_id`, everything else `id`. A divergence here would return a node key
    the caller cannot join back to the graph — a silent empty dense leg.
    """
    assert record_vector.LABEL_SERVED["source"][1] == "url"
    assert record_vector.LABEL_SERVED["document"][1] == "url"
    assert record_vector.LABEL_SERVED["event"][1] == "event_id"
    assert record_vector.LABEL_SERVED["point"][1] == "id"
    assert record_vector.LABEL_SERVED["operator"][1] == "id"


def test_operator_and_document_are_the_two_discriminated_rows():
    """One table can hold two served entities; the filter is what separates them.

    Operators are Points (#172) and a Document IS a Source (D10, §4.4), so an
    unfiltered read of either table would fuse two entity types into one leg.
    `point`/`source` must therefore carry NO filter while their twins do.
    """
    assert record_vector.LABEL_SERVED["point"][2] == ""
    assert record_vector.LABEL_SERVED["source"][2] == "document_kind IS NULL"
    assert "is_operator" in record_vector.LABEL_SERVED["operator"][2]
    assert "IS NOT NULL" in record_vector.LABEL_SERVED["document"][2]


def test_the_scan_cannot_return_a_short_answer_silently():
    """The measured pgvector hazard, pinned as behaviour.

    On pgvector 0.8.7 with the DEFAULT `hnsw.iterative_scan = off`, a filtered
    ANN over a 20,000-row corpus returned **0 rows** where 152 matched
    (`LIMIT 500`); `strict_order` returned 150. The leg therefore sets the scan
    explicitly on every read — and this constant is what the SQL uses, so a
    "cleanup" that drops the SET re-opens the hole.
    """
    assert record_vector.HNSW_ITERATIVE_SCAN == "strict_order"


def test_the_shortfall_compares_strictly_and_only_on_the_short_path(monkeypatch):
    """The comparison itself, pinned — the review's "invert `>` to `>=`" lane.

    ⛔ LIVE POSTGRES CANNOT PIN THIS, and that is why it lives here. The shortfall
    fires when the filter selects MORE material than the scan returned, and
    `hnsw.iterative_scan = strict_order` is the fix for exactly that — so a
    correct server will not produce a short answer on demand. What can be pinned
    without one is the COMPARISON, and it has three arms which a single
    assertion cannot cover:

      * `available > len(rows)`  -> raise (a filter that owes more than it gave)
      * `available == len(rows)` -> NO raise (a complete answer on a small
        tenant; `>=` here would report a shortfall on a correct read)
      * `len(rows) == limit`     -> the count is never executed at all (the cost
        rule: every answer for a tenant smaller than `limit` pays one aggregate,
        a FULL window pays none)

    Drives `vector_search` over a stub cursor, so the SQL is not executed and
    the three arms are decided by the code under test alone.
    """
    class _Cursor:
        def __init__(self, rows, available):
            self._rows, self._available = rows, available
            self.executed: list[str] = []

        def execute(self, sql, params=None):
            self.executed.append(sql)

        def fetchall(self):
            return self._rows

        def fetchone(self):
            return (self._available,)

        def close(self):
            pass

    class _Conn:
        def __init__(self, cursor):
            self._cursor = cursor

        def cursor(self):
            return self._cursor

        def close(self):
            pass

    def _drive(rows, available, limit):
        # Both seams are imported INSIDE `vector_search`, so patching the MODULE
        # attributes is what the call site resolves — the stub never touches a
        # driver, and the only code under test is the comparison.
        import tortoise.record_projection as rp
        import tortoise.record_serve as rs

        cursor = _Cursor(rows, available)

        monkeypatch.setattr(rs, "open_record", lambda dsn: _Conn(cursor))
        monkeypatch.setattr(rp, "scope_connection",
                            lambda conn, org: conn.cursor())
        scope = record_vector._Scope(org_id="o", graph_id="g")
        try:
            return record_vector.vector_search(
                scope, "point", [0.0] * 384, limit, record_dsn="postgresql://x/y"
            ), cursor.executed
        finally:
            monkeypatch.undo()

    rows = [("p1", 0.1, "2026-01-01"), ("p2", 0.2, "2026-01-02")]

    # (1) the filter owes more than the scan gave -> NAMED, never returned.
    with pytest.raises(record_vector.VectorShortfall):
        _drive(rows, available=3, limit=5)

    # (2) a COMPLETE short answer -> no raise. This is the arm an inverted `>=`
    #     reds, and it is the common case for a tenant smaller than the limit.
    got, executed = _drive(rows, available=2, limit=5)
    assert len(got) == 2, got
    assert any("count(*)" in sql for sql in executed), (
        "the short path must ask the filter how much material it selects")

    # (3) a FULL window pays NO aggregate — the per-read cost rule.
    got, executed = _drive(rows, available=99, limit=2)
    assert len(got) == 2, got
    assert not any("count(*)" in sql for sql in executed), (
        "a full window must not pay the count: every answer for a tenant "
        f"smaller than the limit already pays one (executed: {executed})")


# ── the pg_vector contract: the PROSE states the arity the CALL uses ──────

def test_the_pg_vector_docstring_names_every_argument_the_call_passes():
    """The contract text is derived from the call, not re-typed beside it.

    ⛔ THIRD RECURRENCE OF THE SAME DRIFT (#11660 round 6 P3-7, round 4 N3, and
    round 8 P3-1). `run_vector_query`'s docstring described the `pg_vector`
    callable as ``(entity_type, query_vec, limit)`` while its own annotation
    and its call site pass a FOURTH argument, `excluded_statuses` (the `#689`
    terminal-status exclusion this PR threads end-to-end).

    Why a sentence is worth a pin: a caller who writes a searcher to that
    three-argument description gets `TypeError`, and `run_vector_query` catches
    it with `except Exception` — so every dense read silently becomes an
    unnamed `scan_fallback` to the graph, which is exactly the `#4999` "a
    fallback must report the fallback" invisibility this branch exists to
    avoid. A docstring cannot red on its own, so this pin reads the CALL and
    requires the paragraph to name every argument it passes: reflowing or
    rewording the prose stays green, dropping a parameter reds.
    """
    import inspect

    from tortoise import search_engine

    src = inspect.getsource(search_engine.run_vector_query)
    call = src.split("pg_rows = pg_vector(", 1)[1].split(")", 1)[0]
    passed = [part.strip() for part in call.split(",") if part.strip()]
    assert passed == [
        "entity_type", "query_vec", "limit", "excluded_statuses"], (
        f"the call site is the contract the docstring has to state: {passed}")

    doc = search_engine.run_vector_query.__doc__ or ""
    assert "pg_vector (#11642" in doc, "the parameter's own paragraph is gone"
    para = doc.split("pg_vector (#11642", 1)[1].split("\n\n", 1)[0]
    missing = [name for name in passed if name not in para]
    assert not missing, (
        f"the pg_vector paragraph documents {len(passed) - len(missing)} of the "
        f"{len(passed)} arguments the function actually passes; missing "
        f"{missing}. A caller who follows the prose writes a searcher that "
        f"raises TypeError on the missing one, and `except Exception` turns "
        f"every dense read into an unnamed scan_fallback (#11660 P3).")


# ── arming ─────────────────────────────────────────────────────────────────

def test_no_tenant_means_no_searcher(monkeypatch):
    """The scope comes from the ONE declaration both credential lanes install.

    An unarmed request must produce no searcher at all — not a searcher that
    guesses. RLS renders an unscoped read as ZERO ROWS, so a guess would present
    a total loss of the dense leg as "no matches".
    """
    monkeypatch.setenv("TORTOISE_RECORD_DSN", "postgresql://localhost/record")
    # ⛔ ARM THE CUTOVER FIRST, or this pin is VACUOUS (#11660 review round 4,
    # P3): `searcher()` returns at the cutover gate before `_resolve_scope` is
    # ever reached, so deleting the tenant guard would leave it green.
    monkeypatch.setenv(record_vector.ARMING_ENV, "1")
    monkeypatch.setattr("tortoise.record_writer.record_tenant", lambda: None,
                        raising=False)
    assert record_vector.searcher() is None, (
        "an armed cutover with NO tenant must still refuse — an unscoped read "
        "returns zero rows under RLS, which is a silent empty dense leg")


def test_a_half_tenant_is_not_a_tenant():
    """`(None, g)`, `(o, "")`, `"og"`, `(o,)` are all refused, never half-used.

    A mis-scoped read under RLS returns ZERO rows with no error, so the one
    input that produces a silent empty dense leg is a tenant the record cannot
    be scoped to — it must be refused HERE, before any SQL runs.
    """
    import tortoise.record_writer as rw

    original = rw.record_tenant
    try:
        for bad in ((None, "g"), ("", "g"), ("o", None), ("o", ""), "og", ("o",),
                    ("o", "g", "extra"), 3, None):
            rw.record_tenant = lambda b=bad: b
            assert record_vector._resolve_scope() is None, bad
        rw.record_tenant = lambda: ("o", "g")
        resolved = record_vector._resolve_scope()
        assert resolved is not None
        assert (resolved.org_id, resolved.graph_id) == ("o", "g")
    finally:
        rw.record_tenant = original


def test_the_carried_tenant_arms_the_leg_without_a_contextvar(monkeypatch):
    """The BY-VALUE door (#11642 review round 2, P1) — the hosted REST lane.

    Two lanes deliver a tenant by two different doors: the MCP lane installs the
    `use_record_tenant` ContextVar, while `hosted_api._data_sdk` carries it BY
    VALUE on the SDK it opens (`sdk._bind_record_tenant`, "the auth seam is a
    plain dependency … holds no `with`"). A resolver that read only the
    ContextVar would answer "no tenant" on every `/v1/search`, so `pg_vector`
    would be `None` there and — because this change retires the in-graph index —
    every hosted dense read would silently become a brute-force `:Point` scan.

    `record_tenant_effective(carried=…)` is the ONE resolver that knows the
    precedence (carried > scope > env pair), and it exists because `#10067`
    already paid for this exact split on the write path.
    """
    import tortoise.record_writer as rw

    monkeypatch.setenv("TORTOISE_RECORD_DSN", "postgresql://localhost/record")
    # The CUTOVER must be armed for the tenant half to be observable at all —
    # it is OFF by default and has its own pin (`test_the_cutover_is_OFF_by_default`).
    monkeypatch.setenv(record_vector.ARMING_ENV, "1")
    monkeypatch.setattr(rw, "record_tenant", lambda: None, raising=False)

    assert record_vector.searcher() is None, (
        "with NO tenant from either door the leg must be unarmed")
    armed = record_vector.searcher(carried=("org_1", "graph_1"))
    assert armed is not None, (
        "the carried tenant did not arm the leg — the hosted REST lane would "
        "never read Postgres, on the change that retired the in-graph index")


def test_the_sdk_searcher_passes_its_carried_tenant(monkeypatch):
    """`sdk._record_vector_searcher(sdk)` threads `sdk._record_tenant` down.

    The SDK resolves the searcher on the REQUEST thread, where the instance —
    and therefore the by-value tenant — is in reach. A module-level helper that
    ignored the handle is how the hosted lane goes unserved.
    """
    from tortoise import sdk as sdk_mod

    monkeypatch.setenv("TORTOISE_RECORD_DSN", "postgresql://localhost/record")
    monkeypatch.setenv(record_vector.ARMING_ENV, "1")
    import tortoise.record_writer as rw

    monkeypatch.setattr(rw, "record_tenant", lambda: None, raising=False)

    class _WithTenant:
        _record_tenant = ("org_9", "graph_9")

    assert sdk_mod._record_vector_searcher(_WithTenant()) is not None, (
        "the SDK's carried tenant was not consulted")
    assert sdk_mod._record_vector_searcher() is None


def test_an_unarmed_box_reports_unarmed_rather_than_raising():
    """`armed()` is a fact, not an exception — the SDK calls it per read."""
    assert record_vector.armed("") is False


# ── the width is ONE declaration, and the migration is the second copy ─────

def test_the_migration_declares_the_one_embedding_width():
    """`EMBEDDING_DIM` and the migration's `vector(384)` must be the same number.

    ⛔ THIS IS THE TRAP `#4194`/`#4280` ALREADY PAID FOR, one store over. The code
    this change deletes read `embeddings.EMBEDDING_DIM` explicitly so that a
    fresh index and the write path could not disagree — "a bare literal here plus
    a rotated `EMBEDDING_DIM` would bless vectors the index cannot hold". The
    Postgres column and the converter's `jsonb_array_length(doc) = 384` are
    HAND-TYPED literals, and on a width rotation they would go on answering for
    the old width: the converter would return NULL for every row (stored, not
    indexed) and every record dense read would silently degrade to the
    brute-force graph leg — with the move's cost already paid. Nothing else in
    the suite connects the two, so this pin is the connection.
    """
    import re
    from pathlib import Path

    from tortoise.embeddings import EMBEDDING_DIM

    sql = (Path(record_vector.__file__).parent.parent
           / "supabase/migrations/20261109000001_record_embedding_vector.sql")
    text = sql.read_text(encoding="utf-8")
    declared = {int(m) for m in re.findall(r"public\.vector\((\d+)\)", text)}
    declared |= {int(m) for m in re.findall(r"jsonb_array_length\(doc\) <> (\d+)",
                                            text)}
    declared |= {int(m) for m in re.findall(r"[^_\w]vector\((\d+)\)", text)}
    assert declared, "the migration declares no vector width at all"
    assert declared == {EMBEDDING_DIM}, (
        f"the migration declares width(s) {sorted(declared)} but "
        f"`embeddings.EMBEDDING_DIM` is {EMBEDDING_DIM} — rotating the width "
        "would leave the Postgres column and the converter answering for the "
        "old one, and every record dense read would degrade to the graph "
        "silently")


# ── the arming surface ─────────────────────────────────────────────────────

def test_the_cutover_is_ON_by_default_and_an_explicit_OFF_is_the_rollback(monkeypatch):
    """#13610: the arm is the DEFAULT; an explicit falsy is the way back.

    ⛔ THIS PIN USED TO ASSERT THE OPPOSITE, AND THE INVERSION IS THE ISSUE, not a
    settled question re-opened by a lane. While the arm was opt-in the target
    design was reachable only by an env var a customer had to discover, so every
    deployment that had not discovered it kept storing AND serving the graph's own
    copy — the move was deployed and never taken (`#13610`). The old pin's REASON
    still holds and is now answered where it belongs:

    * it said *"the record is a fold with NO backfill, so it cannot be the only
      source"* — true, and it is why the default is paired with
      :func:`record_vector.coverage`: the gated labels are only served from the
      record once a COUNT proves the record holds a vector for every vector-bearing
      node the graph has, and until then the graph branch answers and the graph
      write is retained (`mirror_required`). The default decides WHICH STORE
      ANSWERS first, never WHICH ONE IS TRUSTED;
    * it said a default-on move *"would silently drop every vector the record does
      not yet hold"* — it would, if the arm were unconditional. It is not: with no
      `graph_population` the count cannot be taken, coverage is UNVERIFIED, and the
      gated labels decline to the graph. See
      `tests/test_13610_graph_vector_copy.py::
      test_unverified_coverage_answers_from_the_graph_and_not_a_short_record`.

    ⛔ AND #11660's requirement is kept by the switch's OTHER direction being a real
    rollback: an explicit `0` restores the pre-#13610 posture whole — the graph arms
    answer again AND the graph write resumes — without dropping a stored vector.
    """
    monkeypatch.setenv("TORTOISE_RECORD_DSN", "postgresql://localhost/record")
    monkeypatch.delenv("TORTOISE_RECORD_JOURNAL", raising=False)
    monkeypatch.delenv(record_vector.ARMING_ENV, raising=False)
    # A record DSN and a tenant but NO arming variable: the default is ON.
    assert record_vector.cutover_armed() is True
    assert record_vector.searcher(carried=("o", "g")) is not None, (
        "the cutover is the default again — an unset deployment is meant to serve "
        "goals/people from the record")

    # The ROLLBACK: explicit falsy, every spelling the one resolver accepts.
    for spelling in ("0", "false", "no", "off"):
        monkeypatch.setenv(record_vector.ARMING_ENV, spelling)
        assert record_vector.cutover_armed() is False, spelling
        assert record_vector.searcher(carried=("o", "g")) is None, spelling

    monkeypatch.setenv(record_vector.ARMING_ENV, "1")
    assert record_vector.searcher(carried=("o", "g")) is not None


def test_the_gap_level_follows_the_cutover_not_the_dsn(monkeypatch):
    """A record DSN is NOT a replacement, so it must not mute the `#4997` warning.

    ⛔ THIS IS THE MUTED-ALARM DEFECT (#11660 review round 6, P1-3). Round 3 made
    the dense leg's cutover a second, stronger condition and left
    `projection.vector_index_retired()` on the weaker one (a DSN resolving). On
    the posture that makes the DEFAULT for every hosted store — DSN set, cutover
    unset — the in-graph index is dropped, the record does NOT answer the dense
    read, every served label really does full-scan, and the predicate said the
    elevation was earned, so the gap report was downgraded to an INFO whose text
    says the read *is* served from Postgres. The one line an operator reads in
    an incident said the opposite of the truth.

    Falsifiable: the pre-fix predicate returned True on the rollback case below,
    so the middle assertion fails.

    ⛔ #13610 MOVED THE FIRST CASE'S SPELLING, NOT ITS MEANING. "DSN set, cutover
    unset" is now the ARMED posture (the default), so the unarmed store this pin is
    about is written ``TORTOISE_RECORD_VECTOR_LEG=0`` — the rollback. The claim is
    unchanged and still falsifiable in the same direction: a DSN alone must not earn
    the exemption, and on the rollback posture it still does not.
    """
    from tortoise import projection

    assert projection.VECTOR_INDEX_RETIRED is True, (
        "this pin is about the retired posture; if the rollback ship-wide flag "
        "moved, the three cases below answer False for a different reason")

    monkeypatch.setenv("TORTOISE_RECORD_DSN", "postgresql://localhost/record")
    monkeypatch.setenv(record_vector.ARMING_ENV, "0")
    assert projection.vector_index_retired() is False, (
        "a DSN alone muted #4997's WARNING on a ROLLED-BACK store — the index is "
        "dropped and nothing replaced it, which is the state the warning is FOR")

    # ⛔ #13610'S THIRD CONDITION, and it is the OPERATOR'S WORD, not the request's
    # tenant (#13631). `#13610` made the arm the DEFAULT, which collapsed
    # `DSN ∧ armed` back to "a DSN resolves" — the false "yes" #11660 round 6 P1-3
    # is about — because `_ensure_indexes()` runs at construction, BEFORE any
    # coverage can exist, and at that moment every served label is declining to the
    # GRAPH. So the DROP asks a question knowable at setup and store-scoped: did the
    # deployment SPELL the arm? An unset switch is armed for the READ and silent for
    # the DROP.
    monkeypatch.delenv(record_vector.ARMING_ENV, raising=False)
    assert projection.vector_index_retired() is False, (
        "an ARMED-BY-DEFAULT store retired its in-graph index — at setup no coverage "
        "exists, every gated label is still answering from the GRAPH, and the move "
        "takes the index off the answering leg (#4997's defect with its alarm "
        "muted). The drop is an operator statement: spell the arm (#13631)")

    monkeypatch.setenv(record_vector.ARMING_ENV, "0")
    assert projection.vector_index_retired() is False, (
        "the explicit rollback retired the index")

    monkeypatch.setenv(record_vector.ARMING_ENV, "1")
    assert projection.vector_index_retired() is True, (
        "an EXPLICITLY armed cutover with a DSN is the operator saying the record "
        "serves the dense read — the exemption is earned, so the line may be an INFO")

    monkeypatch.delenv("TORTOISE_RECORD_DSN")
    assert projection.vector_index_retired() is False, (
        "an armed cutover with no record to read is not a replacement either")


# ── the residual scan's verdict algebra ────────────────────────────────────

def test_clean_requires_BOTH_stores_to_have_been_read():
    """The whole point: a one-store scan is never CLEAN.

    `None` is "nobody looked", never zero — the distinction the tool exists to
    keep, and the one a `count()`-shaped API loses by default.
    """
    partial = ResidualScan(org_id="o", graph_id="g", record_vectors=0,
                           graph_vectors=None,
                           refusals=["graph: no handle supplied"])
    assert partial.verdict == UNAVAILABLE
    assert partial.exit_code == EXIT_UNAVAILABLE

    both = ResidualScan(org_id="o", graph_id="g", record_vectors=0,
                        graph_vectors=0)
    assert both.verdict == CLEAN
    assert both.exit_code == EXIT_CLEAN


def test_the_none_arm_decides_on_its_own_with_no_refusal_present():
    """`None` is not zero **even when no refusal accompanies it** (#11660 R7 P3-4).

    The two pins above cannot see the `None` arm: both carry a non-empty
    `refusals`, so `if self.refusals` answers for them and DELETING the
    `record_vectors is None or graph_vectors is None` guard leaves them green.
    `scan()` always appends a refusal for an unread store, so the guard is only
    reachable by a DIRECT caller — which is exactly why the code comment claims
    the algebra is safe for one. This is that caller, and it is the pin that reds
    when the guard goes: without it the verdict falls through to CLEAN for a
    store nobody read.
    """
    unread_graph = ResidualScan(org_id="o", graph_id="g", record_vectors=0,
                                graph_vectors=None)
    assert unread_graph.verdict == UNAVAILABLE, (
        "a store that was never read must not be folded into a CLEAN — this is "
        "the `or 0` bug the guard exists to stop")
    assert unread_graph.exit_code == EXIT_UNAVAILABLE

    unread_record = ResidualScan(org_id="o", graph_id="g",
                                 record_vectors=None, graph_vectors=0)
    assert unread_record.verdict == UNAVAILABLE


@pytest.mark.parametrize("record,graph", [(3, 0), (0, 3), (2, 2)])
def test_residue_in_EITHER_store_is_a_finding(record, graph):
    """Erased means erased in both. A leftover in one store is not "mostly fine".

    This is the assertion that would have caught the reason the scan exists: a
    delete that reached the graph and not the record (or the reverse) leaves a
    vector readable by exactly the leg the customer cannot see.
    """
    outcome = ResidualScan(org_id="o", graph_id="g", record_vectors=record,
                           graph_vectors=graph)
    assert outcome.verdict == RESIDUE
    assert outcome.exit_code == EXIT_RESIDUE


def test_a_refusal_outranks_a_count_even_a_zero_one():
    """A store that could not be read may not contribute a clean zero.

    A record that refuses while the graph reads 0 must NOT be RESIDUE and must
    not be CLEAN — it is no verdict, because the unread store is exactly where
    the residue would be.
    """
    outcome = ResidualScan(org_id="o", graph_id="g", record_vectors=None,
                           graph_vectors=0,
                           refusals=["record: could not be opened"])
    assert outcome.verdict == UNAVAILABLE


def test_the_outcome_names_the_scope_it_measured():
    """A CLEAN about the wrong scope is a true statement about nothing asked.

    The dict carries the scope and what "scope" MEANS in each store, so a reader
    quoting a CLEAN cannot mistake a graph-name scope for an org-wide one.
    """
    payload = ResidualScan(org_id="o", graph_id="g", record_vectors=0,
                           graph_vectors=0).as_dict()
    assert payload["org_id"] == "o" and payload["graph_id"] == "g"
    assert "org_id+graph_id" in payload["scope"]
    assert "graph NAME" in payload["scope"]
    # ⛔ TWO namespaces, never one (#11660 review round 3, P1): the record's
    # `graph_id` is a `public.graphs.id`, the graph's name is that row's
    # `namespace`. A reader quoting this CLEAN must be able to see that the two
    # halves were scoped by DIFFERENT identifiers.
    # ⛔ AND THIS LINE USED TO BE A TAUTOLOGY (#11660 review round 6, P2-4):
    # `in payload["scope"] or "record" in payload["scope"]` is satisfied by the
    # word "record" alone, so it passed against the PRE-fix wording too and
    # pinned nothing. It now names the identifier, which the pre-fix string did
    # not contain.
    assert "public.graphs.id" in payload["scope"], (
        "the scope must name the record's identifier by its real namespace — "
        "'graph_id' alone is what made one value look interchangeable with the "
        "FalkorDB graph name")


def test_the_unindexed_split_is_counted_apart_from_the_residue(monkeypatch):
    """A vector the ANN index cannot see is COUNTED, not silently excluded.

    `embedding_vec` is GENERATED, and the converter returns NULL for a width the
    store cannot hold (non-384, an object, `[]`, a `null` element). The dense
    leg's `WHERE embedding_vec IS NOT NULL` then excludes that row with no
    counter anywhere, which reads exactly like "this tenant has no vectors"
    (#11660 review round 6, P2-6). `record_unindexed_by_table` is that counter.

    Falsifiable: before this field existed there was no second query at all, so
    both the attribute and the key are absent.
    """
    import tortoise.record_projection as rp
    import tortoise.record_serve as rs
    from tortoise.embedding_residual_scan import _count_record

    executed: list[str] = []

    class _Cur:
        sql = ""

        def execute(self, sql, params):
            self.sql = sql
            executed.append(sql)

        def fetchone(self):
            # 4 unindexed of 10 held, per table — the exact split the ANN leg
            # cannot serve, so a swapped pair is observable.
            return (4 if "embedding_vec IS NULL" in self.sql else 10,)

        def close(self):
            return None

    class _Conn:
        def close(self):
            return None

    monkeypatch.setattr(rs, "open_record", lambda dsn: _Conn())
    monkeypatch.setattr(rp, "scope_connection", lambda conn, org: _Cur())

    outcome = ResidualScan(org_id="o", graph_id="g")
    _count_record(outcome, "postgresql://localhost/record")

    assert outcome.record_vectors == 30
    assert outcome.record_by_table == {"point": 10, "source": 10, "event": 10}
    assert outcome.record_unindexed_by_table == {
        "point": 4, "source": 4, "event": 4}
    assert any("embedding IS NOT NULL AND embedding_vec IS NULL" in sql
               for sql in executed), (
        "the split is counted by the database, not inferred from the total")
    payload = outcome.as_dict()
    assert payload["record_unindexed_total"] == 12
    assert payload["record_vectors"] == 30, (
        "the split is counted APART, not added: double-counting would inflate "
        "every residue report by the number of rows the index cannot see")
    assert payload["verdict"] == RESIDUE, (
        "an unindexed vector is still a vector IN the record — if the scope was "
        "meant to be erased it is residue whether or not the ANN can see it. "
        "The counter answers a different question (\"why did the dense leg not "
        "return this row\"), and it must not change the erasure verdict.")


def test_the_record_half_counts_both_the_payload_and_the_indexed_projection():
    """A residual can survive in `embedding` OR in `embedding_vec`.

    The indexed projection is GENERATED from the payload, so today they cannot
    disagree — but an erasure that nulls one and not the other is precisely the
    shape a `delete`-based attestation misses, and counting only the payload
    would report it clean.
    """
    import inspect

    src = inspect.getsource(
        __import__("tortoise.embedding_residual_scan", fromlist=["x"])._count_record)
    assert "embedding IS NOT NULL" in src
    assert "embedding_vec IS NOT NULL" in src


# ── the CLI must not read a graph the engine does not hold ─────────────────

def _fake_falkordb(monkeypatch, names, *, listing_raises=False):
    """Stand-in `FalkorDB`; returns (names asked for, how the client was BUILT).

    ⛔ THE CONSTRUCTOR KWARGS ARE THE EVIDENCE (#11660 review round 7, P1-1).
    The pre-fix handle was `FalkorDB.from_url(uri)`, which hands the raw URI to
    redis-py and lets ITS defaults pick the port — the divergence from the
    product's `resolve_db_endpoint` (#2974) these pins exist to keep closed. A
    fake that only recorded `select_graph` could not tell the two derivations
    apart, so `from_url` records itself as `{"from_url": uri}` while the resolver
    path records the endpoint kwargs: a revert to the old derivation reds on the
    kwargs assertion instead of passing.
    """
    import falkordb

    selected: list[str] = []
    constructed: list[dict] = []

    class _DB:
        def __init__(self, **kwargs):
            constructed.append(kwargs)
            if listing_raises:
                raise RuntimeError("the listing is down")

        @classmethod
        def from_url(cls, uri):
            constructed.append({"from_url": uri})
            if listing_raises:
                raise RuntimeError("the listing is down")
            return cls()

        def list_graphs(self):
            return list(names)

        def select_graph(self, name):
            selected.append(name)
            return ("handle", name)

    monkeypatch.setattr(falkordb, "FalkorDB", _DB)
    return selected, constructed


#: A URI the PRODUCT accepts — `.env.example`'s canonical value, and the one
#: `tools/test_lane.py` prints for a private lane.
_DOCKER_URI = "docker://:falkordb@localhost:6379/org_acme"


def test_the_graph_uri_goes_through_the_repos_ONE_endpoint_derivation(monkeypatch):
    """`docker://` must dial the documented deployment (#11660 review round 7, P1-1).

    Before the fix the handle was `FalkorDB.from_url(uri)`, and that client
    rewrites only `falkor(s)://` before deferring to `redis.from_url`, which does
    not understand `docker://` at all — so the tool's OWN usage block (which
    passes `$TORTOISE_DB_URI`) could never attest on this repo's default local
    URI: the graph half was refused and the verdict was always UNAVAILABLE.
    `resolve_db_endpoint` accepts it (`config.SUPPORTED_URI_SCHEMES`), so the
    documented command works and dials the PRODUCT's endpoint.
    """
    import tools.embedding_residual_scan as cli

    selected, constructed = _fake_falkordb(monkeypatch, names=["org_acme"])
    assert cli._graph_handle(_DOCKER_URI, "org_acme") == ("handle", "org_acme")
    assert selected == ["org_acme"]
    assert len(constructed) == 1 and "from_url" not in constructed[0], (
        "the client must be built from resolved fields, not handed the raw URI: "
        f"{constructed!r}")
    endpoint = constructed[0]
    assert (endpoint["host"], endpoint["port"], endpoint["password"],
            endpoint["ssl"]) == ("localhost", 6379, "falkordb", False), (
        "the handle must carry the endpoint `resolve_db_endpoint` resolved: "
        f"{endpoint!r}")
    assert "socket_timeout" in endpoint and "socket_connect_timeout" in endpoint, (
        "the client must carry the product's BOUNDED socket policy (#8118): "
        "`falkordb.FalkorDB` defaults `socket_timeout=None`, so an unbounded "
        f"client parks an attestation in recv() forever: {endpoint!r}")


def test_a_PORTLESS_uri_gets_the_products_default_port_not_redis_pys(monkeypatch):
    """`redis://localhost/tortoise` is 16379 to the product and 6379 to redis-py.

    That gap is the fail-OPEN half of P1-1: dial a different FalkorDB that
    happens to hold a graph of the same name and every label counts 0, the record
    half answers in scope, and the tool prints **CLEAN, exit 0** about an
    instance nobody asked about (the `GRAPH.LIST` check does not cover it — the
    wrong instance really does hold that name).
    """
    import tools.embedding_residual_scan as cli

    _selected, constructed = _fake_falkordb(monkeypatch, names=["org_acme"])
    assert cli._graph_handle("redis://localhost/org_acme", "org_acme") == (
        "handle", "org_acme")
    assert constructed and constructed[0].get("port") == 16379, (
        "a port-less URI must resolve to the PRODUCT's default port (16379); "
        "dialing redis-py's 6379 reads a different server and can attest "
        f"CLEAN about it: {constructed!r}")


def test_a_scheme_the_PRODUCT_refuses_is_a_REFUSAL_not_a_handle(monkeypatch):
    """`falkor://` is refused by the product, so it must be refused here.

    `from_url` ACCEPTED it (it is the scheme that client rewrites), so the tool
    could measure an instance the product can never connect to. Refused means no
    handle, the graph half is unmeasured, and the verdict is not CLEAN.
    """
    import tools.embedding_residual_scan as cli

    selected, constructed = _fake_falkordb(monkeypatch, names=["org_acme"])
    assert cli._graph_handle("falkor://localhost:6379/org_acme",
                             "org_acme") is None
    assert selected == [] and constructed == [], (
        "a refused URI must not build a client at all")


def test_a_graph_name_the_engine_does_not_hold_is_REFUSED_not_read(monkeypatch):
    """`--graph-name org_typo` must be UNAVAILABLE, never CLEAN (#11660 P1-4).

    An aggregate over a name the engine does not hold answers `[[0]]`, which is
    the same number a genuinely empty tenant answers — so the old code recorded
    no refusal and printed a false erasure attestation. Worse, a Cypher read on
    an unknown name CREATES an empty graph (verified on FalkorDB 4.20.4; see
    `tortoise/hosted_backup.py`), which is why the check runs BEFORE any query.

    Falsifiable: the pre-fix `_graph_handle` went straight to `select_graph` and
    returned a handle, so `is None` and the empty `selected` list both fail.
    """
    import tools.embedding_residual_scan as cli

    selected, _construct = _fake_falkordb(monkeypatch, names=["org_acme"])
    assert cli._graph_handle("redis://localhost:6379", "org_typo") is None, (
        "a name the engine does not hold must not produce a handle — a scan "
        "over it would answer 0 and report CLEAN")
    assert selected == [], (
        "nothing may be SELECTED for an unverified name: a Cypher read on it "
        "creates an empty graph as a side effect")


def test_a_graph_name_the_engine_holds_is_still_read(monkeypatch):
    """The refusal is not an over-block: a real name produces its handle."""
    import tools.embedding_residual_scan as cli

    selected, _construct = _fake_falkordb(monkeypatch, names=["org_acme",
                                                              "org_other"])
    assert cli._graph_handle("redis://localhost:6379", "org_acme") == (
        "handle", "org_acme")
    assert selected == ["org_acme"]


def test_an_unreadable_graph_listing_is_a_refusal_not_a_CLEAN(monkeypatch):
    """`GRAPH.LIST` failing is "not measured", never "nothing there"."""
    import tools.embedding_residual_scan as cli

    _fake_falkordb(monkeypatch, names=[], listing_raises=True)
    assert cli._graph_handle("redis://localhost:6379", "org_acme") is None


def test_halfvec_expand_preserves_float32_and_matches_online_builds():
    from pathlib import Path

    from tortoise.record_projection import RECORD_MIGRATIONS

    name = "20261226010000_record_embedding_halfvec_hnsw.sql"
    assert name in RECORD_MIGRATIONS
    raw = (Path(__file__).resolve().parents[1] / "supabase/migrations" / name).read_text()
    sql = " ".join(" ".join(line.partition("--")[0] for line in raw.splitlines()).split())
    assert "CREATE EXTENSION IF NOT EXISTS vector;" in sql
    assert "FUNCTION public.record_embedding_halfvec(v public.vector(384)) RETURNS public.halfvec" in sql
    assert "LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE" in sql
    assert "SET search_path = pg_catalog, public" in sql
    assert "SELECT public.l2_normalize(v)::public.halfvec(384)" in sql
    assert "COMMENT ON FUNCTION public.record_embedding_halfvec(public.vector)" in sql
    for forbidden in ("DROP INDEX", "ALTER TABLE", "CONCURRENTLY", "statement_timeout"):
        assert forbidden.lower() not in sql.lower()
    for table in ("point", "event", "object", "source", "subject"):
        ddl = (
            f"CREATE INDEX IF NOT EXISTS idx_{table}_embedding_vec_halfvec_hnsw "
            f"ON public.{table} USING hnsw "
            "((public.record_embedding_halfvec(embedding_vec)::public.halfvec(384)) "
            "public.halfvec_cosine_ops);"
        )
        assert ddl in sql
        assert "-- " + ddl.replace("INDEX IF", "INDEX CONCURRENTLY IF") in raw


def test_halfvec_knn_filters_before_overfetch_and_returns_exact_distances(monkeypatch):
    monkeypatch.delenv("TORTOISE_RECORD_VECTOR_HALFVEC", raising=False)
    args = ("object", record_vector._Scope("org", "graph"), [1.0] * 384, 7)
    kwargs = dict(where=["t.embedding_vec IS NOT NULL", "t.id <> ALL(%s)"],
                  key_params=[["seen"]])
    sql, params = record_vector.knn_statement(*args, **kwargs)
    assert ("CASE WHEN public.vector_norm(t.embedding_vec) BETWEEN 1e-18 AND 1e18 "
            "AND public.vector_norm(q.vec) BETWEEN 1e-18 AND 1e18 "
            "THEN t.embedding_vec <=> q.vec "
            "ELSE public.l2_normalize(t.embedding_vec) <=> public.l2_normalize(q.vec) "
            "END AS distance") in sql
    assert "FROM (SELECT %s::public.vector AS vec) AS q CROSS JOIN (" in sql
    assert "t.id <> ALL(%s) ORDER BY (public.record_embedding_halfvec(t.embedding_vec)::public.halfvec(384))" in sql
    assert "<=> (public.record_embedding_halfvec(%s::public.vector(384))::public.halfvec(384))" in sql
    assert sql.endswith("LIMIT %s) AS t ORDER BY distance LIMIT %s")
    assert params[1:] == ("org", "graph", ["seen"], params[0], 14, 7)

    monkeypatch.setenv("TORTOISE_RECORD_VECTOR_HALFVEC", "0")
    legacy, binds = record_vector.knn_statement(*args, **kwargs)
    assert "halfvec" not in legacy
    assert "t.id <> ALL(%s) ORDER BY t.embedding_vec <=> %s::public.vector LIMIT %s" in legacy
    assert binds[1:] == ("org", "graph", ["seen"], binds[0], 7)


@pytest.mark.parametrize("label", ["point", "object"])
@pytest.mark.parametrize(("code", "message", "retry"), [
    ("42883", "function public.record_embedding_halfvec(vector) does not exist", True),
    ("42883", "function record_embedding_halfvec(vector) does not exist", True),
    ("42883", "function public.record_embedding_halfvec_aux(vector) does not exist", False),
    ("42883", "unknown operator\nLINE 1: public.record_embedding_halfvec", False),
    ("42501", "permission denied for public.record_embedding_halfvec", False),
    ("42501", "function public.record_embedding_halfvec(vector) does not exist", False),
])
def test_halfvec_savepoint_retries_only_the_missing_function(monkeypatch, label, code, message, retry):
    from unittest.mock import Mock

    from tortoise import record_projection, record_serve

    monkeypatch.delenv("TORTOISE_RECORD_VECTOR_HALFVEC", raising=False)
    statements = []

    def execute(sql, params=None):
        statements.append(sql)
        if "public.record_embedding_halfvec" in sql:
            error = RuntimeError(message)
            error.pgcode = code
            raise error

    cur = Mock()
    cur.execute.side_effect = execute
    cur.fetchall.return_value = [("id", 0.123, "date")]
    monkeypatch.setattr(record_serve, "open_record", Mock(return_value=Mock()))
    monkeypatch.setattr(record_projection, "scope_connection", Mock(return_value=cur))

    def search():
        return record_vector.vector_search(
            record_vector._Scope("org", "graph"), label, [1.0] * 384, 1, excluded_statuses=())

    if not retry:
        with pytest.raises(record_vector.RecordVectorError) as error:
            search()
        assert error.value.__cause__.pgcode == code
        assert sum("<=>" in q for q in statements) == 1
        return
    assert search() == cur.fetchall.return_value
    reads = [i for i, q in enumerate(statements) if "<=>" in q]
    first, second = reads
    assert "SAVEPOINT record_vector_halfvec" in statements[:first]
    assert statements[first + 1:first + 3] == [
        "ROLLBACK TO SAVEPOINT record_vector_halfvec", "RELEASE SAVEPOINT record_vector_halfvec"]
    assert "halfvec" not in statements[second]
    monkeypatch.setenv("TORTOISE_RECORD_VECTOR_HALFVEC", "0")
    statements.clear()
    assert search() == cur.fetchall.return_value
    assert all("halfvec" not in q for q in statements)


def test_halfvec_contract_drops_only_legacy_float32_hnsw_with_preflight_guard():
    from pathlib import Path

    from tortoise.record_projection import RECORD_MIGRATIONS

    expand_name = "20261226010000_record_embedding_halfvec_hnsw.sql"
    contract_name = "20261227015000_record_drop_legacy_float32_hnsw.sql"
    assert contract_name in RECORD_MIGRATIONS
    assert RECORD_MIGRATIONS.index(contract_name) > RECORD_MIGRATIONS.index(expand_name)

    raw = (Path(__file__).resolve().parents[1] / "supabase/migrations" / contract_name).read_text()
    sql = " ".join(" ".join(line.partition("--")[0] for line in raw.splitlines()).split())
    assert "CREATE EXTENSION IF NOT EXISTS vector;" in sql
    assert "pg_catalog.to_regprocedure('public.record_embedding_halfvec(public.vector)')" in sql
    assert "PERFORM pg_catalog.set_config('search_path', 'pg_catalog', true);" in sql
    assert "PERFORM pg_catalog.set_config('search_path', saved_search_path, true);" in sql
    assert "WHERE n.nspname = 'public' AND t.relname = req.tbl_name AND i.relname = req.halfvec_idx" in sql
    assert "AND ix.indisvalid AND ix.indisready AND ix.indpred IS NULL" in sql
    assert "AND am.amname = 'hnsw' AND opcn.nspname = 'public' AND opc.opcname = 'halfvec_cosine_ops'" in sql
    assert (
        "pg_catalog.pg_get_expr(ix.indexprs, ix.indrelid) = "
        "'(public.record_embedding_halfvec(embedding_vec))::public.halfvec(384)'"
    ) in sql
    assert "INTO unexpected_targets" in sql
    assert "AND am.amname = 'hnsw' AND opcn.nspname = 'public' AND opc.opcname = 'vector_cosine_ops'" in sql
    assert "AND a.attname = 'embedding_vec'" in sql
    assert sql.index("END $$;") < sql.index("DROP INDEX IF EXISTS")
    assert "Before running any concurrent drop" in " ".join(
        line.lstrip("- ").strip() for line in raw.splitlines()
    )

    for forbidden in ("ALTER TABLE", "DROP COLUMN", "CONCURRENTLY", "idx_concept_embedding_vec_hnsw"):
        assert forbidden.lower() not in sql.lower()

    for table in ("point", "event", "object", "source", "subject"):
        drop_stmt = f"DROP INDEX IF EXISTS public.idx_{table}_embedding_vec_hnsw;"
        assert drop_stmt in sql
        assert "-- " + drop_stmt.replace("INDEX IF", "INDEX CONCURRENTLY IF") in raw
        assert f"idx_{table}_embedding_vec_halfvec_hnsw" in sql
        assert f"DROP INDEX IF EXISTS public.idx_{table}_embedding_vec_halfvec_hnsw" not in sql
