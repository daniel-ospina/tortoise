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


class _DummyConn:
    """A pooled-connection stand-in: ``session_turns`` is mocked and never reads
    it, but the helper still closes whatever ``_open_record`` returned."""

    def close(self) -> None:
        return None


@pytest.fixture
def record_only_relink(monkeypatch):
    """A unique org whose relink seam is record-armed WITHOUT a real Postgres.

    ``_org_default_graph`` returns a nameable default-graph tenant (the answer
    that gates the record read); ``record_holds_turns`` answers True; the pooled
    open and the turn read are mocked so no ``TORTOISE_RECORD_DSN`` is needed.
    Yields ``(org, state)`` — flip ``state["answered"]`` to make the record
    answer PARTIAL (the rows are still carried, the whole transcript is not).
    """
    org = f"test-1843-relink-{uuid.uuid4().hex[:10]}"
    state = {"answered": True}

    monkeypatch.setattr(
        ha, "_org_default_graph",
        lambda org_id: (None, "g_18430000abcdef01"))
    monkeypatch.setattr(
        _record_writer, "record_holds_turns",
        lambda *, journal_configured, durable=True, tenant=None,
               consult_breaker=True: True)
    monkeypatch.setattr(ha, "_open_record", lambda: _DummyConn())

    def _fake_session_turns(conn, *, org_id, graph_id, session_id,
                            turn_max_index=None):
        # The relink must hand the record read the `:Session`'s own mark —
        # inclusive, so a one-turn session (index 0) reads 0 here.
        assert turn_max_index == 0, (
            f"the relink must read the `:Session` turn_max_index (0 for the "
            f"one-turn session this fixture builds), got {turn_max_index!r}")
        turn = _record_read.Turn(
            turn_id=f"{session_id}_t0", index=0,
            content="[user] ship github.com/test/repo/issues/42 today")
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


def _record_only_session(org: str):
    """A fresh graph holding ONE ``record_only`` session: a ``:Session`` node
    with ``turn_max_index=0`` (one turn, inclusive end) and NO turn ``:Point``
    — plus the WorkItem Object the index minted."""
    sdk = ha._make_sdk(namespace=org)
    proj = sdk._get_proj()
    proj.g.query(
        "MERGE (s:Session {id: 's-rec-only'}) "
        "SET s.turn_max_index = 0")
    # The index lands → the WorkItem Object materializes.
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
