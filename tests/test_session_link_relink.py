"""#1843 Slice 1a(ii) — the index-completion relink pass for ``record_only`` sessions.

The defect (pre-fix): ``hosted_api._relink_sessions_after_index`` found its work
by walking ``(s:Session)-[:CONTAINS]->(t:Point {pointKind:'event'})``. On a
``record_only`` deployment the capture writes NO graph turn node (the turns live
in Postgres, ``record_read.session_turns``), so that walk returned nothing and
the pass was a silent no-op for exactly the sessions it exists to re-link —
``(Session)-[:aboutObject]->(Object)`` was never written after the index landed.

Slice 1a(ii) fixes it in two halves:

* the pass now ALSO enumerates every ``:Session`` (``id`` + ``turn_max_index``)
  and, for a session with ZERO graph turn ``:Point``s, reads its turn texts from
  the record (tenant-scoped ``_record_read.session_turns``, one pooled read per
  session, fail-soft so one bad session cannot break the rest); and
* it links such a session with ``turn_ids=None``, so
  ``link_session_entities`` mints the Session edge only and does NOT attempt a
  doomed per-``Point`` link (the turn Points do not exist in the graph) — the
  doomed attempts are what inflated ``entity_links_attempted`` past the one real
  Session link.

The record arming is mocked (``record_holds_turns`` / ``_open_record`` /
``session_turns``) because a real armed Postgres record is not available in the
test lane; the graph, the SDK construction and the real
``link_session_entities``/``link_entity`` writer all run unmocked, which is the
half that matters for the behavioural assertion.

⛔ The completion hook's off-the-loop execution is NOT pinned here. Off-loading
``_relink_sessions_after_index``'s call site carries the tortoise#7500
constraint (it constructs its own SDK, and a pooled-worker construction resolves
a stale embedded store path), and ``tests/test_read_routes_loop_responsiveness.py::
test_run_indexing_residual_is_named_head_on`` pins the pass as a declared inline
residual. That off-load is a separate change, outside this slice's file scope.
"""
from __future__ import annotations

import contextlib
import uuid

import pytest

from tests._embedded import _wipe_or
from tortoise import hosted_api as ha
from tortoise import record_read as _record_read
from tortoise import record_writer as _record_writer


class _DummyCursor:
    """Models the one Postgres transaction fact the shared-connection code has
    to respect: a statement failure ABORTS the transaction (25P02) — after
    which NO statement (not even ``RELEASE SAVEPOINT``) is accepted on the
    handle — until a ``ROLLBACK`` (``ROLLBACK TO SAVEPOINT`` included)."""

    def __init__(self, conn):
        self._conn = conn

    def execute(self, sql, params=None):
        if self._conn.aborted:
            if not sql.startswith("ROLLBACK"):
                raise RuntimeError(
                    "current transaction is aborted, commands ignored until "
                    "end of transaction block")
            self._conn.aborted = False
        return None

    def close(self) -> None:
        return None


class _DummyConn:
    """A pooled-connection stand-in: ``session_turns`` is mocked and never reads
    it, but the helper still opens savepoints on it and rolls back/closes
    whatever ``_open_record`` returned (tracked in ``state["open_conns"]``)."""

    autocommit = False

    def __init__(self, state=None):
        self._state = state
        self.aborted = False
        if state is not None:
            state["open_conns"].add(self)

    def cursor(self):
        return _DummyCursor(self)

    def rollback(self) -> None:
        self.aborted = False

    def close(self) -> None:
        if self._state is not None:
            self._state["open_conns"].discard(self)
        return None


@pytest.fixture
def record_only_relink(monkeypatch, tmp_path):
    """A unique org whose relink seam is record-armed WITHOUT a real Postgres.

    ``_org_default_graph`` returns a nameable default-graph tenant (the answer
    that gates the record read); ``record_holds_turns`` answers True; the pooled
    open and the turn read are mocked so no ``TORTOISE_RECORD_DSN`` is needed.
    Yields ``(org, state)`` — flip ``state["answered"]`` to make the record
    answer PARTIAL (the rows are still carried, the whole transcript is not).
    """
    org = f"test-1843-relink-{uuid.uuid4().hex[:10]}"
    graph = "g_18430000abcdef01"
    state = {"answered": True, "mark": 0,
             "text": "[user] ship github.com/test/repo/issues/42 today",
             "org": org, "graph": graph,
             "fail_calls": set(), "calls": 0,
             "open_conns": set()}

    # The record can hold turns only when the SDK this pass builds carries a
    # journal (`TORTOISE_EVENT_LOG_BASE_DIR` → `_event_log_path`). Without it
    # the production arming predicate passes `journal_configured=False` — a
    # state in which the real `record_holds_turns` answers False — so the fake
    # must not answer True for it either.
    monkeypatch.setenv("TORTOISE_EVENT_LOG_BASE_DIR", str(tmp_path))
    monkeypatch.setattr(ha, "_org_default_graph",
                        lambda org_id: (None, graph))

    def _fake_holds_turns(*, journal_configured, durable=True, tenant=None,
                          consult_breaker=True):
        # A reader asks the ONE declaration the READ doors ask, with the
        # breaker NOT consulted (a reader must not inherit a write-side
        # breaker state), scoped to the tenant it resolved for this org, and
        # only when the journal it holds is a durable one. A wrong call answers
        # False, so it shows up as a record-only session that never links
        # rather than only a mock-argument assertion.
        return (journal_configured is True
                and durable is True
                and not consult_breaker
                and tenant == (state["org"], state["graph"]))

    monkeypatch.setattr(_record_writer, "record_holds_turns",
                        _fake_holds_turns)
    def _open_record():
        return _DummyConn(state)

    monkeypatch.setattr(ha, "_open_record", _open_record)

    def _fake_session_turns(conn, *, org_id, graph_id, session_id,
                            turn_max_index=None):
        call = state["calls"]
        state["calls"] += 1
        if getattr(conn, "aborted", False):
            # A previous read failed without a savepoint: Postgres refuses
            # every statement until ROLLBACK (25P02).
            raise _record_read.RecordReadError(
                "current transaction is aborted, commands ignored until end "
                "of transaction block")
        # A read scoped to the wrong tenant sees zero rows (row-level security,
        # the #10000 review P0-1), and a wrong mark reads the wrong id-space: an
        # empty answer exposes both as a missing aboutObject edge.
        if ((org_id, graph_id) != (state["org"], state["graph"])
                or turn_max_index != state["mark"]):
            return _record_read.TurnAnswer(
                answered=True, turns=(), turn_count=0, reason="wrong scope",
                kind=_record_read.TurnAnswer.COMPLETE)
        if call in state["fail_calls"]:
            # A statement-level failure on the shared connection: without a
            # savepoint the enclosing transaction is ABORTED (25P02) and every
            # later session's read on this handle fails too.
            conn.aborted = True
            raise _record_read.RecordReadError(
                f"statement failed for session {session_id}")
        turn = _record_read.Turn(
            turn_id=f"{session_id}_t{state['mark']}",
            index=state["mark"], content=state["text"])
        answered = state["answered"]
        turns = (turn,)
        if not answered:
            # A PARTIAL answer: the record carries fewer than the session's
            # transcript AND a row ABOVE the session's live end (index 2 vs the
            # mark 0) — the residue a refused surplus delete leaves behind.
            turns = (turn, _record_read.Turn(
                turn_id=f"{session_id}_t2", index=2,
                content="[user] also github.com/test/repo/issues/99 yesterday"))
        return _record_read.TurnAnswer(
            answered=answered, turns=turns, turn_count=1,
            reason="turn rows",
            kind=(_record_read.TurnAnswer.COMPLETE if answered
                  else _record_read.TurnAnswer.PARTIAL))

    monkeypatch.setattr(ha._record_read, "session_turns", _fake_session_turns)
    return org, state


def _record_only_session(org: str, *, sid: str = "s-rec-only", mark: int = 0,
                         graph_turn0: str | None = None,
                         graph_turn2: str | None = None,
                         turn0_id: str | None = None,
                         create_object: bool = True):
    """A fresh graph holding ONE ``record_only`` session: a ``:Session`` node
    with ``turn_max_index=mark`` (inclusive end) and, by default, NO turn
    ``:Point`` — plus the WorkItem Object the index minted.

    With ``graph_turn0`` / ``graph_turn2`` the session ALSO carries a graph turn
    ``:Point`` ``{sid}_t0`` / ``{sid}_t2`` holding that text: the
    SPLIT-store shape (some turns in the graph, the rest in the record) and,
    for ``t2`` above the mark, a GRAPH-SIDE residue row.

    ONE query site on purpose: the `sdk_privatise` untyped-receiver ratchet
    counts every `.query(` receiver (baseline `74f8c908e7d9`)."""
    sdk = ha._make_sdk(namespace=org)
    proj = sdk._get_proj()
    proj.g.query(
        "MERGE (s:Session {id: $sid}) "
        "SET s.turn_max_index = $mark "
        "FOREACH (_ IN CASE WHEN $t0 IS NULL THEN [] ELSE [1] END | "
        "  MERGE (s)-[:CONTAINS]->(p0:Point {id: $t0_id}) "
        "  SET p0.pointKind = 'event', p0.content = $t0) "
        "FOREACH (_ IN CASE WHEN $t2 IS NULL THEN [] ELSE [1] END | "
        "  MERGE (s)-[:CONTAINS]->(p2:Point {id: $t2_id}) "
        "  SET p2.pointKind = 'event', p2.content = $t2)",
        params={"sid": sid, "mark": mark, "t0": graph_turn0,
                "t2": graph_turn2,
                "t0_id": turn0_id or f"{sid}_t0", "t2_id": f"{sid}_t2"})
    # The index lands → the WorkItem Object materializes.
    if create_object:
        sdk._create_object("test/repo#42", objectKind="pm:issue")
    return sdk, proj


def _teardown(sdk, org: str) -> None:
    """Close the test's SDK and drop its graph so a shared container does not
    accumulate leaked nodes."""
    sdk.close()
    with contextlib.suppress(Exception):
        drop = ha._make_sdk(namespace=org)
        try:
            _wipe_or(drop._get_proj())
        finally:
            drop.close()


def test_a_turn_id_with_an_unparseable_index_is_kept(record_only_relink):
    """A graph turn id whose `_tN` suffix cannot be parsed as an int (a digit
    run past CPython's 4300-digit conversion limit) is KEPT and the session
    still relinks from it — it must not raise a bare ValueError and abort the
    pass. The record carries no reference, so only the kept graph turn can link."""
    org, state = record_only_relink
    state["mark"] = 0
    state["text"] = "[user] no reference in the record turn"
    sdk, proj = _record_only_session(
        org, sid="s-bad-id", mark=0,
        graph_turn0="[user] ship github.com/test/repo/issues/42 today",
        turn0_id="s-bad-id_t" + "9" * 5000)
    try:
        ha._relink_sessions_after_index(org)

        edges = proj.g.ro_query(
            "MATCH (s:Session {id: 's-bad-id'})-[:aboutObject]->(o:Object) "
            "RETURN o.id").result_set
        assert edges, (
            "the unparseable turn id must be KEPT and its Object linked — a "
            "bare ValueError aborts the whole pass and leaves no edge")
    finally:
        _teardown(sdk, org)


def test_record_only_session_relinks_aboutobject_without_inflating(
        record_only_relink):
    """A record_only session (zero graph turn Points) links
    ``(Session)-[:aboutObject]->(Object)`` after the index lands, with
    ``entity_links_attempted == 1`` — the one real Session link, no doomed
    per-Point attempt.

    Mutation that reddens this: passing the (graph-absent) turn Point ids to
    ``link_session_entities`` — i.e. reverting to ``turn_ids=<fake tids>`` —
    makes the linker attempt a per-Point link whose MERGE finds no ``:Point``
    endpoint, so ``entity_links_attempted`` reads 2 while ``entity_links_created``
    stays 1. The ``attempted == 1`` assertion is the no-inflation pin.
    """
    org, _state = record_only_relink
    sdk, proj = _record_only_session(org)
    try:
        ha._relink_sessions_after_index(org)

        edges = proj.g.ro_query(
            "MATCH (s:Session {id: 's-rec-only'})-[:aboutObject]->(o:Object) "
            "RETURN o.id").result_set
        assert edges, (
            "the record_only session must relink to the now-present Object — "
            "the pre-fix pass walked only graph turn Points and never saw it")
        # The generic `_create_object` mints a ULID id, so the URL ref resolves
        # through the name-suffix arm (name `test/repo#42` ends with `repo#42`)
        # rather than the deterministic `github-issue-…` id the indexer would
        # have minted. The edge EXISTS and its target is an `:Object` — that is
        # the behaviour under test; the exact id is not.

        counters = proj.g.ro_query(
            "MATCH (s:Session {id: 's-rec-only'}) "
            "RETURN s.entity_links_attempted, s.entity_links_created"
        ).result_set
        assert counters, "relink counters must be written for a resolved link"
        assert counters[0][0] == 1, (
            f"entity_links_attempted must be 1 (the Session link only), got "
            f"{counters[0][0]} — a doomed per-Point attempt inflated it")
        assert counters[0][1] == 1, (
            f"entity_links_created must be 1, got {counters[0][1]}")
    finally:
        _teardown(sdk, org)


def test_partial_record_answer_still_relinks(record_only_relink):
    """A PARTIAL record answer carries the turn rows the record DOES hold, and
    on this lane they are the only evidence there is (the session has zero
    graph turn Points). Dropping them returns the pass to a silent no-op for
    the split-store session — the exact class of defect this slice removes.

    The residue turn in the fake's PARTIAL answer (index 2 against the
    session's live end 0) is the mirror pin: a row ABOVE ``turn_max_index`` is
    a turn the session no longer owns, so it must NOT be linked from — the
    same rows ``record_read.merge_turn_payloads`` refuses to serve."""
    org, state = record_only_relink
    state["answered"] = False  # the fake answers PARTIAL: turns 0 and 2, mark 0
    sdk, proj = _record_only_session(org)
    try:
        # The residue turn's ref resolves too — so linking from it is possible
        # and only the filter stops it.
        sdk._create_object("test/repo#99", objectKind="pm:issue")

        ha._relink_sessions_after_index(org)

        linked = [row[0] for row in proj.g.ro_query(
            "MATCH (s:Session {id: 's-rec-only'})-[:aboutObject]->(o:Object) "
            "RETURN o.name").result_set]
        assert linked == ["test/repo#42"], (
            "the session must relink from the PARTIAL answer's landed turn "
            "(test/repo#42) and NOT from the residue turn above the session's "
            f"turn_max_index (test/repo#99); linked={linked}")
    finally:
        _teardown(sdk, org)


def test_single_tenant_env_tenant_arms_the_record_read(record_only_relink,
                                                       monkeypatch):
    """A declared single-tenant deployment (self-host / no `public.graphs` row)
    arms the record through the env pair `record_tenant()`, NOT a control-plane
    default-graph id. `_org_default_graph` answers `(None, None)` there, and the
    write door (`record_tenant_effective`) and the serving read door
    (`_record_tenant_for_read`) both fall back to `record_tenant()` — so the
    relink must too, or it decides "the record holds nothing" where the capture
    actually put the turns, and stays the silent no-op this slice removes.

    Mutation that reddens this: gating `_record_armed` on `tenant is not None`
    alone (reading only `_org_default_graph`) — the record_only session then
    never links."""
    org, _state = record_only_relink
    monkeypatch.setattr(ha, "_org_default_graph", lambda org_id: (None, None))
    monkeypatch.setattr(_record_writer, "record_tenant",
                        lambda: (org, "g_18430000abcdef01"))
    sdk, proj = _record_only_session(org)
    try:
        ha._relink_sessions_after_index(org)

        edges = proj.g.ro_query(
            "MATCH (s:Session {id: 's-rec-only'})-[:aboutObject]->(o:Object) "
            "RETURN o.id").result_set
        assert edges, (
            "on the single-tenant env-armed lane the record_only session must "
            "still relink — the tenant resolves through record_tenant() the "
            "way the write and serving-read doors resolve it")
    finally:
        _teardown(sdk, org)


def test_split_store_session_links_from_both_stores(record_only_relink):
    """The writer's store decision is per TURN while this pass's is per session:
    a SPLIT session (turn 0 in the graph, turn 1 in the record) exists. The
    serving read door serves the UNION of the two stores for that session
    (``record_read.merge_turn_payloads``, #10000 review P0), so the Session link
    must extract references from BOTH — linking from the graph-side turns alone
    silently misses every reference that appears only in the record-held turn.

    Mutation that reddens this: consulting the record only when a session has
    ZERO graph turn Points (`if tids: ... elif _record_armed:`) — the
    record-side Object (test/repo#77) then never links."""
    org, state = record_only_relink
    # The record's answer for this state is the realistic PARTIAL one: turn 1
    # is held, turn 0 is missing (it lives in the graph), plus a residue row
    # above the mark.
    state["answered"] = False
    state["mark"] = 1
    state["text"] = "[user] also github.com/test/repo/issues/77 today"
    sdk, proj = _record_only_session(
        org, mark=1,
        graph_turn0="[user] ship github.com/test/repo/issues/42 today",
        # ABOVE the session's live end (mark 1): a residue graph turn the
        # shorter re-capture no longer owns — it must NOT be linked from.
        graph_turn2="[user] github.com/test/repo/issues/99 yesterday")
    try:
        sdk._create_object("test/repo#77", objectKind="pm:issue")
        sdk._create_object("test/repo#99", objectKind="pm:issue")

        ha._relink_sessions_after_index(org)

        linked = sorted(row[0] for row in proj.g.ro_query(
            "MATCH (s:Session {id: 's-rec-only'})-[:aboutObject]->(o:Object) "
            "RETURN o.name").result_set)
        assert linked == ["test/repo#42", "test/repo#77"], (
            "the split-store session must link references from BOTH the graph "
            f"turn and the record turn; linked={linked}")
    finally:
        _teardown(sdk, org)


def test_record_text_supersedes_a_stale_graph_turn(record_only_relink):
    """The record is the store of record (§9.1/D1): for a turn id BOTH stores
    hold, the record's text wins — the precedence
    ``record_read.merge_turn_payloads`` applies, and what the serving read door
    serves.

    The shape: a session captured before arming keeps its graph turn Point
    ``s-rec-only_t0``, and a same-length re-capture on the armed lane wrote the
    record without rewriting the graph (the record-first capture skips the
    graph turn batch, and the sweep only deletes ids at or beyond the window's
    end). The graph row's text is therefore STALE.

    Mutation that reddens this: concatenating the two stores' texts with no
    per-id merge — the stale graph turn's Object (test/repo#42) then links
    beside the record's (test/repo#77)."""
    org, state = record_only_relink
    state["mark"] = 0
    state["text"] = "[user] ship github.com/test/repo/issues/77 today"
    sdk, proj = _record_only_session(
        org, mark=0,
        graph_turn0="[user] ship github.com/test/repo/issues/42 today")
    try:
        sdk._create_object("test/repo#77", objectKind="pm:issue")

        ha._relink_sessions_after_index(org)

        linked = sorted(row[0] for row in proj.g.ro_query(
            "MATCH (s:Session {id: 's-rec-only'})-[:aboutObject]->(o:Object) "
            "RETURN o.name").result_set)
        assert linked == ["test/repo#77"], (
            "the record's text for a shared turn id supersedes the stale graph "
            f"turn (test/repo#42); linked={linked}")
    finally:
        _teardown(sdk, org)


def test_a_failed_record_read_does_not_poison_the_rest_of_the_pass(
        record_only_relink):
    """The pass reads every session on ONE shared connection (autocommit off).
    A statement-level failure on one session's read aborts the enclosing
    transaction (25P02) unless it runs under a SAVEPOINT — so without the
    recovery, every later session's read on that handle fails and the remaining
    record-only sessions are silently skipped (the exact no-op this slice
    removes).

    Mutation that reddens this: dropping the SAVEPOINT / ROLLBACK TO SAVEPOINT
    around `session_turns` — the handle stays ABORTED (25P02) and the second
    session's record turn (test/repo#42) then never links. ⚠️ The fake does
    NOT model the other half of the production choice (that a plain
    `conn.rollback()` would drop `open_record`'s transaction-local
    statement_timeout bound) — a rollback-based recovery would still let the
    second session link here, so that bound loss is not asserted by this test."""
    org, state = record_only_relink
    state["mark"] = 0
    state["text"] = "[user] ship github.com/test/repo/issues/42 today"
    # The FIRST read fails, whichever session that is (the session scan has no
    # ORDER BY) — so the assertion is order-independent.
    state["fail_calls"] = {0}
    sdk, proj = _record_only_session(org, sid="s-a")
    sdk_b, _ = _record_only_session(org, sid="s-b", create_object=False)
    try:
        sdk_b.close()
        ha._relink_sessions_after_index(org)

        linked = sorted(row[0] for row in proj.g.ro_query(
            "MATCH (s:Session)-[:aboutObject]->(o:Object) "
            "RETURN s.id").result_set)
        assert len(linked) == 1, (
            "one session's read failed mid-pass; the OTHER record-only "
            "session must still relink — without the savepoint recovery "
            f"neither does; linked={linked}")
        assert not state["open_conns"], (
            "the shared record connection must be closed (no leaked handle)")
    finally:
        _teardown(sdk, org)


def test_unopenable_record_degrades_to_the_graph_turn_points(
        record_only_relink, monkeypatch):
    """A record connect failure is paid ONCE for the pass and does not abort
    it: the graph-resident sessions are still relinked from their graph turn
    Points, and nothing escapes the pass."""
    org, state = record_only_relink
    state["mark"] = 0
    sdk, proj = _record_only_session(
        org, mark=0,
        graph_turn0="[user] ship github.com/test/repo/issues/42 today")
    try:
        def _boom():
            raise RuntimeError("record is down")
        monkeypatch.setattr(ha, "_open_record", _boom)

        ha._relink_sessions_after_index(org)

        linked = [row[0] for row in proj.g.ro_query(
            "MATCH (s:Session {id: 's-rec-only'})-[:aboutObject]->(o:Object) "
            "RETURN o.name").result_set]
        assert linked == ["test/repo#42"], (
            "with the record connect refused, the graph-resident turn must "
            f"still relink; linked={linked}")
    finally:
        _teardown(sdk, org)
