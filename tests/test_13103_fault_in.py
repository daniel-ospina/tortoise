"""#13103 — the fault-in path: a demoted node is findable, has content, and is labelled.

WHAT THESE TESTS ARE, AND WHAT THEY ARE NOT
===========================================
They are the CONTENT half of the acceptance, pinned so a refactor cannot quietly
re-break it: *a search whose only match is record-only returns that node (with
content), labelled as faulted in.*

The MEASUREMENT half — the real latency before/after, the real plan, the real
index — is `tools/fault_in_13103.py`, and the numbers it produced are recorded on
`#13103`. ⛔ Neither half substitutes for the other: a stubbed test cannot show
what the index buys, and a measurement cannot run in CI. One file, one assertion
per behaviour, no shape-pinning (owner ruling on test grain: ten granular tests
for one behaviour are worse than one). ⛔ NO COUNT IS STATED: a count in prose
outlives the file it describes (an earlier "four" was already wrong when it was
written), so this header states one nowhere.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from tortoise import record_lexical
from tortoise.record_serve import (
    FALLBACK_NOT_RESIDENT,
    RECORD_ANSWERED_REASONS,
)
from tortoise.residency import RESIDENCY_FAULTED_IN
from tortoise.search_engine import SearchResult, SearchScores, run_fts_query

REPO_ROOT = Path(__file__).resolve().parent.parent


class _Result:
    def __init__(self, rows):
        self.result_set = rows


class _GraphHoldingNothing:
    """A graph whose window demoted everything this query wanted.

    The shape the residency window produces: the node still exists (the record
    has it), and a `db.idx.fulltext` index cannot mint an id for a node it does
    not index (`SEARCH-ARCHITECTURE.md` §9.1).
    """

    def query(self, cypher, params=None, timeout=None):
        return _Result([])


def _searcher(rows, *, calls=None, raises=None):
    def _search(entity_type, query, limit, excluded_statuses=None, *,
                keep_numeric=False, expansion_terms=None):
        if calls is not None:
            calls.append((entity_type, query, limit, excluded_statuses,
                          keep_numeric, expansion_terms))
        if raises is not None:
            raise raises
        return rows

    return _search


def _routed(rows, **kw):
    """A searcher carrying what the DOOR attaches, so the trace's own fields are
    measured rather than assumed (`sdk._record_lexical_searcher`)."""
    fn = _searcher(rows, **kw)
    fn.residency_reason = "residency-miss"
    fn.residency_source = "arming:TORTOISE_RECORD_TEXT_LEG"
    fn.residency_declaration_read = "malformed:'partal'"
    return fn


def test_the_record_answers_first_and_the_graph_is_the_fallback():
    """The whole behaviour since #15597: the RECORD is primary, the graph a fallback.

    ⛔ The inversion is the point of the move: the text index lives in Postgres, so
    the leg that can answer over EVERY row in the tenant — resident or demoted by
    a residency window — runs first. The graph answers only when the record could
    not (unarmed, unreachable, declining, or empty for a node the write path has
    not projected yet).

    ⛔ AND THAT IS WHY THE `#15546` TAIL IS GONE RATHER THAN KEPT: *"a saturated
    resident answer must not hide a record-only match"* was a FUSION rule — the
    record's rows had to be rank-fused into a full graph page, capped at
    `FAULT_IN_TAIL_MAX_ROWS`, to be seen at all. Asking the record FIRST satisfies
    the same guarantee structurally: there is no resident page yet for a record
    hit to hide behind. A full graph answer is the FALLBACK's answer, so it can no
    longer truncate a record hit — and no record score can displace a resident
    one, because the two lists are never merged.
    """
    # Unarmed → the graph branch, exactly as before.
    unarmed = run_fts_query(_GraphHoldingNothing(), "dhow charter",
                            entity_type="point", limit=3)
    assert unarmed == []

    # Armed and answering → the record's page IS the answer; the graph is never
    # asked (the graph here holds nothing, so reaching it would return []).
    calls: list = []
    trace: list[dict] = []
    # ⛔ `_routed`, not a bare stub: the ANSWERING path must carry the router's own
    # provenance onto the trace entry exactly as the declining path does, and the
    # only way to pin that is to hand the leg a searcher the door would build
    # (#15597 review round 3 — deleting the three kwargs from the success entry
    # left the suite green while this test used a stub with no route attributes).
    rows = run_fts_query(
        _GraphHoldingNothing(), "dhow charter", entity_type="point", limit=3,
        leg_trace=trace,
        pg_text=_routed([("pNEEDLE", 0.42)], calls=calls))
    assert rows == [("pNEEDLE", 0.42)], (
        "a demoted node is only findable if the record's page is returned — the "
        "defect #13103 exists to fix")
    assert calls and calls[0][:3] == ("point", "dhow charter", 3)
    answered = [e for e in trace if e.get("provenance") == "record_lexical"]
    assert answered, (
        "the record's contribution must be attributable by PROVENANCE, not by "
        "the leg slot it shares with the graph's own answer")
    assert answered[0].get("reason") == "record_text"
    assert answered[0].get("residency") == "residency-miss", (
        "the trace must say WHY the record was asked — `residency-miss` and "
        "`cache-unreachable` have different repairs")
    assert answered[0].get("residencySource") == "arming:TORTOISE_RECORD_TEXT_LEG"
    assert answered[0].get("residencyDeclaration") == "malformed:'partal'"

    # ⛔ A SATURATED GRAPH CANNOT HIDE A RECORD HIT ANY MORE — `#15546`'s defect,
    # now closed structurally instead of by a capped fusion. The graph here holds
    # a FULL page of rows the record does not have, and the answer is still the
    # record's.
    class _Full(_GraphHoldingNothing):
        def query(self, cypher, params=None, timeout=None):
            return _Result([[f"p{i}", 7.0] for i in range(3)])

    calls.clear()
    rows = run_fts_query(_Full(), "dhow charter", entity_type="point", limit=3,
                         pg_text=_searcher([("n0", 0.5)], calls=calls))
    assert [pid for pid, _s in rows] == ["n0"], (
        "the record answers first, so a saturated resident page is never "
        "consulted — this is the guarantee `#15546` built a fused tail for")
    assert len(calls) == 1, "the record is asked once, not once per leg"

    # A record that answers EMPTY hands the read to the graph — a projection lag
    # must not become an invisible miss — and it is asked ONCE, not twice.
    calls.clear()

    class _One(_GraphHoldingNothing):
        def query(self, cypher, params=None, timeout=None):
            return _Result([["p1", 7.0]])

    rows = run_fts_query(_One(), "dhow charter", entity_type="point", limit=3,
                         pg_text=_searcher([], calls=calls))
    assert rows == [("p1", 7.0)], "an empty record answer falls back to the graph"
    assert len(calls) == 1, (
        "the primary read is issued once — nothing may ask the same statement a "
        f"second time (asked {len(calls)} times)")


def test_the_callers_tokeniser_policy_reaches_the_record_leg():
    """`keep_numeric`/`expansion_terms` are THREADED, never re-decided.

    The graph leg is called with the CALLER's policy (``build_or_query``), so a
    record leg left on the module defaults tokenises the same query two ways —
    and since `#15597` the record is the leg that ANSWERS, i.e. the coarser
    policy would be the one that ships (the review's P2).
    """
    calls: list = []
    run_fts_query(_GraphHoldingNothing(), "bike 40", entity_type="point",
                  limit=3, keep_numeric=True, expansion_terms=["dhows"],
                  pg_text=_searcher([("p1", 0.5)], calls=calls))
    assert calls, "the record leg was not asked at all"
    assert calls[0][4:] == (True, ["dhows"]), (
        f"the caller's tokeniser policy did not reach the record leg: {calls[0]}")


def test_the_real_searcher_forwards_the_policy_and_the_statement_changes(
        monkeypatch):
    """The pin above stops at a hand-written stub — so pin the REAL callable.

    A stub declares the keywords because the TEST declares them: reverting the
    forwarding in `record_lexical.searcher`/`text_search`/`text_statement` leaves
    it green, and in production the resulting `TypeError` is swallowed by
    `_record_primary`'s catch-all — the read quietly degrades to the graph and
    nothing reds (#15597 review round 2). Both halves are asserted here: the
    callable forwards, and the statement the record runs actually CHANGES.
    """
    import inspect
    from types import SimpleNamespace

    from tortoise import record_lexical as rt

    scope = SimpleNamespace(org_id="o", graph_id="g")
    default = rt.text_statement("point", scope, "bike 40", 5)
    kept = rt.text_statement("point", scope, "bike 40", 5, keep_numeric=True,
                             expansion_terms=["dhows"])
    assert default is not None and kept is not None
    assert default[1] != kept[1], (
        "the caller's policy must change the statement's terms: without "
        "`keep_numeric` the bare `40` is dropped, with it the term survives")
    assert "dhows" in kept[1], "the expansion terms must reach the tsquery"

    seen: dict = {}

    def _fake_text_search(*args, **kwargs):
        seen.update(kwargs)
        return []

    monkeypatch.setattr(rt, "armed", lambda *a, **k: True)
    monkeypatch.setattr(rt, "_resolve_scope", lambda carried=None: scope)
    monkeypatch.setattr(rt, "text_search", _fake_text_search)
    search = rt.searcher()
    assert search is not None, (
        "the searcher must be armed for this pin to mean anything")
    search("point", "bike 40", 5, ("retracted",), keep_numeric=True,
           expansion_terms=["dhows"])
    assert seen.get("keep_numeric") is True, (
        "`searcher()`'s callable must forward `keep_numeric` to `text_search`")
    assert seen.get("expansion_terms") == ["dhows"], (
        "`searcher()`'s callable must forward `expansion_terms` to `text_search`")
    assert "keep_numeric" in inspect.signature(search).parameters, (
        "the contract the caller passes through must name the policy")


def test_the_search_door_routes_through_the_residency_router(monkeypatch):
    """Whether the record is asked is the ROUTER's decision, not a row count.

    `#15546`. The marker for a SET read is `ResidencyDeclaration.covers(None)` —
    a search names no `label:key`, so the per-key question is unaskable and "we
    hold a subset" is not a claim about any node the query wants.

    ⛔ AND AN ABSENT DECLARATION IS NOT `hot`, in BOTH flag positions. That arm is
    the one a reviewer caught the first version of this change getting wrong: with
    `TORTOISE_RESIDENCY` on and no `:Meta` node, `read_declaration` fails safe to
    `complete`, `covers(None)` is True, the route was `serve` and the armed leg
    was silently INERT — the `#13610` failure mode, in the one configuration where
    the declaration could ever say `partial`. The arming flag is therefore
    expressed as a PARTIAL DECLARATION whose `source` names it, not as a
    synthesised `not-hot` marker (which would stamp `residency-miss` on a cache
    nobody assessed).
    """
    from tortoise import record_lexical as rl
    from tortoise import residency
    from tortoise.sdk import _record_lexical_searcher

    def _declaration(coverage, source):
        return residency.ResidencyDeclaration(coverage=coverage, source=source)

    ABSENT = residency.ResidencyDeclaration()  # source=None — no :Meta node
    META = f"meta:{residency.DECLARATION_META_KEY}"

    class _Projection:
        def __init__(self, graph=None):
            self.g = graph or object()

    # ⛔ THE SDK IS NOT DECORATION, IT IS WHAT MAKES THE `serve` ASSERTION
    # FALSIFIABLE (#15546 review). `_record_lexical_searcher` reads the tenant off
    # the CARRIED handle and `record_lexical.searcher` returns `None` when it
    # cannot resolve one — so a door call with NO sdk returns `None` whatever the
    # route says, and deleting the route guard (`if route is not None and not
    # route.fetches_record: return None`) left this test green. With a tenant the
    # ONLY reason the door can return `None` is the route.
    class _Sdk:
        _record_tenant = ("org1", "graph1")

    def _declare(monkeypatch, declaration):
        # ⛔ THE SEAM, NOT ITS SQL: patching `read_declaration` itself keeps this
        # test off the `MATCH (n:Meta …) RETURN n.coverage, n.hot_keys` column
        # order — a shape pin that would red on a legitimate change to that
        # statement while the routed behaviour was unchanged.
        monkeypatch.setattr(residency, "read_declaration",
                            lambda g, **kw: declaration)

    monkeypatch.setenv("TORTOISE_RECORD_TEXT_LEG", "1")
    monkeypatch.setenv("TORTOISE_RECORD_DSN", "postgresql://record/tortoise")
    # ⛔ AND THE GRAPH INDEX IS PINNED ON (#15597 review round 3). Arming this leg
    # RETIRES the store's graph fulltext indexes, and a `serve` route's premise is
    # that the graph index covers everything — so a stand-down is only coherent on
    # a store that still carries it. `TORTOISE_GRAPH_FULLTEXT_INDEX=1` is that
    # state, and the door now declines the stand-down without it.
    monkeypatch.setenv("TORTOISE_GRAPH_FULLTEXT_INDEX", "1")

    # 1. Armed, no :Meta node — the arming flag IS the declaration, whatever the
    #    residency flag says. Both positions, because only one of them was tested.
    for flag in (None, "1"):
        if flag is None:
            monkeypatch.delenv("TORTOISE_RESIDENCY", raising=False)
        else:
            monkeypatch.setenv("TORTOISE_RESIDENCY", flag)
        _declare(monkeypatch, ABSENT)
        sink: dict = {}
        route = rl.set_read_route(object(), sink)
        assert route.fetches_record, (
            f"an ABSENT declaration must not read as `hot` (flag={flag!r}): the "
            "leg would be armed and inert")
        assert route.reason == "residency-miss"
        assert route.coordinate is None, "a set read names no label:key coordinate"
        # ⛔ The sentinel follows the FLAG POSITION, and the difference is the
        # whole point: with the marker read, a graph with no `:Meta` node reports
        # `absent:no-meta-node`; with it unread, `unread:TORTOISE_RESIDENCY`.
        # (`read_declaration` returns a ResidencyDeclaration whose `source` is
        # None when there is no `:Meta` node, so keying the first sentinel on the
        # OBJECT being None left it unreachable and folded it back into None.)
        expected = ("absent:no-meta-node" if flag else "unread:TORTOISE_RESIDENCY")
        assert sink["declaration_read"] == expected, (
            f"flag={flag!r}")

    # 2. An explicit COMPLETE declaration says the cache can see everything, so
    #    the record adds nothing — and the DOOR supplies no searcher at all.
    monkeypatch.setenv("TORTOISE_RESIDENCY", "1")
    _declare(monkeypatch, _declaration(residency.COVERAGE_COMPLETE, META))
    assert rl.set_read_route(object()).serves
    stood_down: dict = {}
    assert _record_lexical_searcher(
        _Sdk(), projection=_Projection(), out=stood_down) is None, (
        "a `serve` route must not leave a record searcher for the leg to use — "
        "otherwise the declaration that turned the leg off is ignored")
    # ⛔ AND THE STAND-DOWN IS NAMED. `None` alone is indistinguishable from a
    # never-armed deployment in `leg_trace` — an armed leg turned OFF by a
    # COMPLETE declaration (a residency decision, repaired by a `:Meta` node) read
    # exactly like one nobody ever built (repaired by `TORTOISE_RECORD_TEXT_LEG`).
    assert stood_down.get("declined_reason") == "residency-serve", (
        "the door must hand the caller the route's verdict: the trace entry is "
        "written from this sink")
    assert stood_down.get("declaration_source") == META, (
        "and WHICH declaration stood it down — `meta:residency` here, never the "
        "leg's own arming")

    # 3. A PARTIAL declaration is a residency miss for a SET read, whatever it
    #    enumerates: it covers exactly the keys it lists — and the DOOR's
    #    POSITIVE arm must hand back a searcher that knows WHY it was asked.
    _declare(monkeypatch, _declaration(residency.COVERAGE_PARTIAL, META))
    assert rl.set_read_route(object()).fetches_record

    routed = _record_lexical_searcher(_Sdk(), projection=_Projection())
    assert routed is not None, (
        "a `fetch-record` route MUST leave a searcher — a door that returned "
        "None here would silently restore the defect this change exists to fix")
    assert routed.residency_reason == "residency-miss"
    assert routed.residency_source == META, (
        "the provenance rides beside the reason, so a measurement can tell an "
        "operator's declaration from this leg's own arming")
    assert routed.residency_declaration_read == META, (
        "the marker's OWN source must ride beside the deciding one all the way "
        "from the door to the trace — without it a broken `:Meta` read is "
        "indistinguishable from no `:Meta` node at all")

    # 4. Neither signal — NOT ASSESSED, never a verdict. The router's own rule:
    #    `marker=None` means nobody measured, so no claim is stamped.
    monkeypatch.delenv("TORTOISE_RESIDENCY", raising=False)
    monkeypatch.delenv("TORTOISE_RECORD_TEXT_LEG", raising=False)
    _declare(monkeypatch, ABSENT)
    sink: dict = {}
    unassessed = rl.set_read_route(object(), sink)
    assert unassessed.serves and unassessed.reason == "unassessed"
    assert sink == {"declaration_source": None,
                    "declaration_read": rl.MARKER_NOT_READ}, (
        "NOT ASSESSED must leave the sink EXPLICITLY filled: a caller that found "
        "no key could not tell 'nothing was read' from 'the sink was never "
        "filled' — and `unread:TORTOISE_RESIDENCY` is NOT `absent:no-meta-node`, "
        "because one is repaired by a flag and the other by writing a `:Meta` "
        "node")

    # 4b. A MALFORMED `:Meta` read falls to the arming (ask the record rather than
    #     stay silent) — but the sink must still say a declaration EXISTED and was
    #     broken, or an operator's typo reads as "nothing was ever declared".
    monkeypatch.setenv("TORTOISE_RECORD_TEXT_LEG", "1")
    # ⛔ BOTH flags, and that is the point of the arm: with `TORTOISE_RESIDENCY`
    # off no declaration is read ANYWHERE, so the malformed `:Meta` node is not
    # seen at all — and `declaration_read` then reports
    # `unread:TORTOISE_RESIDENCY`, NOT `absent:no-meta-node`: the marker was
    # never asked. The broken-declaration case only exists with the marker armed.
    monkeypatch.setenv("TORTOISE_RESIDENCY", "1")
    _declare(monkeypatch, _declaration(residency.COVERAGE_COMPLETE,
                                       "malformed:'partal'"))
    broken: dict = {}
    assert rl.set_read_route(object(), broken).fetches_record
    assert broken == {"declaration_source": "arming:TORTOISE_RECORD_TEXT_LEG",
                      "declaration_read": "malformed:'partal'"}, (
        "the deciding source and the marker's own source are different facts; "
        "collapsing them makes a broken declaration invisible")

    # 5. ⛔ UNARMED — THE DEFAULT DEPLOYMENT, AND THE GUARD THAT KEEPS IT SILENT.
    #    An unarmed leg was never asked anything, so the door must return no
    #    searcher AND leave the sink EMPTY. Without the `armed()` precondition the
    #    door asks the router anyway, the router answers `serve / unassessed` (it
    #    must — nobody assessed the cache), and the sink fills with
    #    `declined_reason='residency-serve'`, which `_tortoise_fts_query` writes
    #    into `leg_trace` as `declined=True`: a RESIDENCY VERDICT ON A CACHE NOBODY
    #    ASSESSED, on EVERY default read, and `longmem_eval` lists that reason as
    #    BENIGN so it would stay silent. Asserting only `is None` here would leave
    #    that open — `searcher` also returns `None` unarmed, so the two paths are
    #    told apart by the SINK, not by the return value.
    monkeypatch.delenv("TORTOISE_RECORD_TEXT_LEG", raising=False)
    monkeypatch.delenv("TORTOISE_RECORD_DSN", raising=False)
    monkeypatch.delenv("TORTOISE_RESIDENCY", raising=False)
    unarmed_sink: dict = {}
    assert _record_lexical_searcher(
        _Sdk(), projection=_Projection(), out=unarmed_sink) is None
    assert unarmed_sink == {}, (
        "an unarmed leg assessed nothing, so it may name no decline: "
        f"the sink says {unarmed_sink!r}")


def test_the_residency_flag_is_read_once_per_route(monkeypatch):
    """One decision per read: the flag is asked ONCE, then passed down.

    `set_read_route` reads `TORTOISE_RESIDENCY` at the top and hands the answer to
    `_marker_read`. Asking it twice is not a micro-optimisation: if the two reads
    disagreed the sink would report `absent:no-meta-node` — *"the marker was read
    and held nothing"* — for a call that never read it, which is a fabricated
    diagnosis in the module whose subject is not doing that.
    """
    from tortoise import record_lexical as rl
    from tortoise import residency

    calls = []
    monkeypatch.setattr(residency, "residency_enabled",
                        lambda: (calls.append(1), True)[1])
    monkeypatch.setattr(residency, "read_declaration",
                        lambda g, **kw: residency.ResidencyDeclaration())
    monkeypatch.setattr(residency, "mark_residency",
                        lambda *a, **kw: residency.RESIDENCY_NOT_HOT)
    monkeypatch.setenv("TORTOISE_RECORD_TEXT_LEG", "1")
    sink: dict = {}
    rl.set_read_route(object(), sink)
    assert len(calls) == 1, (
        f"the flag was read {len(calls)}x in one route — a second read can "
        "disagree with the first and fabricate a diagnosis")
    assert sink["declaration_read"] == "absent:no-meta-node"

    # ⛔ BOTH arms. The armed-declaration branch is one of TWO `_marker_read` call
    # sites, and a re-derivation planted at the other one (the NOT-ASSESSED branch)
    # left this test green. (`residency_enabled` is patched above, so the marker IS
    # read here and the sentinel is `absent:no-meta-node` — the arm is the ROUTER's
    # NOT-ASSESSED path, which is what the second call site serves.)
    calls.clear()
    monkeypatch.delenv("TORTOISE_RECORD_TEXT_LEG", raising=False)
    unarmed: dict = {}
    rl.set_read_route(object(), unarmed)
    assert len(calls) == 1, (
        f"the NOT-ASSESSED arm read the flag {len(calls)}x — the second call site "
        "was left unpinned")
    assert unarmed["declaration_read"] == "absent:no-meta-node"


def test_a_failing_record_leg_never_costs_the_graphs_answer():
    """An accelerator that breaks must not degrade the branch that always answered."""

    class _One(_GraphHoldingNothing):
        def query(self, cypher, params=None, timeout=None):
            return _Result([["p1", 7.0]])

    for exc in (record_lexical.RecordTextError("record down"),
                record_lexical.RecordTextDeclined("label not served")):
        rows = run_fts_query(_One(), "dhow charter", entity_type="point",
                             limit=3, pg_text=_searcher([], raises=exc))
        assert rows == [("p1", 7.0)]

    # The DECLINED arm is the third `_trace_entry` call site and carries the same
    # three fields; a decline still says WHY the leg was asked.
    declined: list[dict] = []
    run_fts_query(_One(), "dhow charter", entity_type="point", limit=3,
                  leg_trace=declined,
                  pg_text=_routed([], raises=record_lexical.RecordTextDeclined(
                      "label not served")))
    entry = next(e for e in declined if e.get("provenance") == "record_lexical")
    assert entry.get("reason") == "record_text_declined"
    assert entry.get("residency") == "residency-miss", (
        "a DECLINE still says why the leg was asked — the two have different "
        "repairs, and this site is a different call from the appending one")
    assert entry.get("residencySource") == "arming:TORTOISE_RECORD_TEXT_LEG"
    assert entry.get("residencyDeclaration") == "malformed:'partal'"


def test_a_stand_down_is_not_honoured_once_the_graph_index_is_retired(monkeypatch):
    """The router's `serve` premise dies with the graph index (#15597 round 3).

    `route.serves` means *"the graph's index covers everything the query can
    match"*, so the door supplies no searcher. ⛔ And `#15597`'s placement RETIRES
    that index on exactly the store where this leg is armed — so honouring the
    stand-down there hands the read to a graph branch whose
    `CALL db.idx.fulltext.queryNodes` answers `index_missing` → [] at INFO, for
    every query on all five labels, silently. The stand-down is therefore
    conditional on the index still being present.
    """
    from tortoise import graph_text_index, residency
    from tortoise import record_lexical as rl
    from tortoise.sdk import _record_lexical_searcher

    monkeypatch.setenv("TORTOISE_RECORD_TEXT_LEG", "1")
    monkeypatch.setenv("TORTOISE_RECORD_DSN", "postgresql://record.invalid/tortoise")
    monkeypatch.setenv("TORTOISE_RESIDENCY", "1")
    monkeypatch.setattr(
        residency, "read_declaration",
        lambda g, **kw: residency.ResidencyDeclaration(
            coverage=residency.COVERAGE_COMPLETE,
            source=f"meta:{residency.DECLARATION_META_KEY}"))
    monkeypatch.setattr(rl, "searcher", lambda **kw: (lambda *a, **k: []))

    class _Sdk:
        _record_tenant = ("org1", "graph1")

    class _Projection:
        def __init__(self):
            self.g = object()

    # The index is RETIRED ⇒ the record must answer, whatever the declaration
    # says about the cache being complete.
    monkeypatch.setattr(graph_text_index, "enabled", lambda: False)
    sink: dict = {}
    assert _record_lexical_searcher(
        _Sdk(), projection=_Projection(), out=sink) is not None, (
        "a retired graph index must not leave the read with no reader at all")
    assert "declined_reason" not in sink, (
        "the stand-down was overridden, so there is no stand-down to report")

    # The index is PRESENT ⇒ the route's stand-down stands, unchanged.
    monkeypatch.setattr(graph_text_index, "enabled", lambda: True)
    sink.clear()
    assert _record_lexical_searcher(
        _Sdk(), projection=_Projection(), out=sink) is None
    assert sink.get("declined_reason") == "residency-serve"


def test_the_retirement_pass_marks_a_REFUSED_drop_and_stops_retrying(
        monkeypatch, caplog):
    """A refused pass is marked, not retried at request rate (#15597 round 3).

    The re-validation retires again whenever the store still carries an index —
    which is exactly the `refused` case, so without a second mark an engine that
    registers neither drop name would re-issue five failing drops AND a WARNING on
    every setup, and the terminal INFO would still claim the indexes were gone.
    """
    import logging

    from tortoise.graph_text_index import REFUSED_MARKER_KEY
    from tortoise.projection import FalkorProjection

    class _Refusing:
        def __init__(self):
            self.queries: list[tuple[str, dict]] = []
            self.markers: set[str] = set()

        def query(self, cypher, params=None, timeout=None):
            self.queries.append((cypher, params or {}))
            if "RETURN m.v" in cypher:
                return _Result([(True,)] if params.get("k") in self.markers else [])
            if "MERGE (m:Meta" in cypher:
                self.markers.add(params.get("k"))
                return _Result([])
            if "CALL db.indexes()" in cypher:
                return _Result([["Point", ["content"], {"content": ["FULLTEXT"]}]])
            raise RuntimeError("Procedure `db.idx.fulltext.drop` not found")

    graph = _Refusing()
    proj = object.__new__(FalkorProjection)
    proj.g = graph
    proj._retire_fulltext_indexes()

    assert REFUSED_MARKER_KEY in graph.markers, (
        "a refused pass must be marked, or the next setup retries five failing "
        "drops")
    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert warnings, "a refused drop must reach the operator at WARNING"
    assert not [r for r in caplog.records
                if r.levelno == logging.INFO and "retired (#15597)" in r.getMessage()], (
        "the terminal line says the indexes are gone — it may not print over a "
        "pass where they are still there")

    # Second setup: the mark stops the retry.
    graph.queries.clear()
    caplog.clear()
    proj._retire_fulltext_indexes()
    assert not [q for q, _p in graph.queries if "fulltext.drop" in q], (
        "a marked-refused store must not re-issue the drops on every setup")
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]



def test_the_fault_in_label_is_present_only_and_never_reads_as_an_absence():
    """The wire contract for a faulted-in answer — and its two hard negatives.

    ⛔ NEGATIVE 1: a resident hit must stay BYTE-IDENTICAL. The label is additive,
    so the key is absent unless the content actually came from the record.
    ⛔ NEGATIVE 2: the reason must be countable and must NEVER be a member of
    `RECORD_ANSWERED_REASONS` — that tuple is what makes an EMPTY answer an
    ESTABLISHED absence (#7952), and this reason accompanies a NON-EMPTY one.
    Putting it there would turn "we served it" into "it does not exist", the one
    wrong answer that is indistinguishable from a right one.
    """
    resident = SearchResult(id="p1", content="x", point_kind="fact",
                            scores=SearchScores(rrf=0.5)).to_dict()
    assert "residency" not in resident and "servedFrom" not in resident

    faulted = SearchResult(id="pNEEDLE", content="Zanzibari dhow charter",
                           point_kind="fact", scores=SearchScores(rrf=0.5),
                           residency=RESIDENCY_FAULTED_IN).to_dict()
    assert faulted["residency"] == "faulted-in"
    assert faulted["servedFrom"] == "record"
    assert faulted["fallbackReason"] == FALLBACK_NOT_RESIDENT
    assert FALLBACK_NOT_RESIDENT not in RECORD_ANSWERED_REASONS


def test_the_gin_index_expression_is_the_one_the_read_actually_asks():
    """The migration's index must be built on the module's own expression.

    ⛔ This is a PERFORMANCE invariant with a silent failure mode, not a doc pin.
    The planner uses a GIN expression index only when the indexed expression is
    byte-identical to the one in the predicate; a mismatch degrades the read to a
    sequential scan over the tenant's whole population with no error anywhere
    (measured at 30,003 rows: 139.7 ms without the index usable vs 0.7 ms with
    it). So the two declarations are asserted equal here, and an edit to one that
    forgets the other reds instead of quietly costing a seq scan.

    ⛔ `ANALYZE` is asserted too, and for the same measured reason: with the index
    present but the table unanalysed the planner costs the GIN scan at 2159 and
    prefers the tenant-key index — 146.8 ms, SLOWER than having no index at all.
    """
    migrations = [
        REPO_ROOT / "supabase/migrations/20261206000001_record_text_search_index.sql",
        REPO_ROOT / "supabase/migrations/20261209000001_record_text_search_all_labels.sql",
        REPO_ROOT / "supabase/migrations/20261209000002_record_point_text_includes_quote.sql",
        # #15708: the alias mirror joins every entity label's expression, and the
        # index is re-cut on it (the supersede-by-drop pattern above).
        REPO_ROOT / "supabase/migrations/20261211000001_record_text_aliases.sql",
    ]
    ddl = "\n".join(m.read_text() for m in migrations)

    def _norm(text: str) -> str:
        return re.sub(r"\s+", " ", text).strip().lower()

    # A later migration may SUPERSEDE an index (drop + recreate on a corrected
    # expression — how `:Point` gained `quote` without mutating a shipped file),
    # so the EFFECTIVE index is the one whose name no `DROP INDEX` names.
    dropped = {name.lower() for name in re.findall(
        r"DROP INDEX IF EXISTS public\.(\w+)", ddl, re.I)}

    # `document` shares `:Source`'s table and index by design (D10) — the index
    # name follows the TABLE, not the caller-facing entity_type.
    index_for = {"source": "source", "document": "source"}
    for entity_type, (table, _key, text_expr, _rec, _extra) in (
            record_lexical.LABEL_SERVED.items()):
        index_name = index_for.get(entity_type, entity_type)
        blocks = [
            (name, expr) for name, expr in re.findall(
                rf"CREATE INDEX IF NOT EXISTS ({index_name}_text_fts_\d+)\s*"
                rf"ON public\.{table}\s*USING gin \(to_tsvector\('simple',\s*"
                rf"(.*?)\)\);", ddl, re.S)
            if name.lower() not in dropped]
        assert blocks, f"the migration builds no live GIN index for `{entity_type}`"
        assert len(blocks) == 1, (
            f"`{entity_type}` has {len(blocks)} live GIN indexes "
            f"({[n for n, _e in blocks]}) — a superseded one must be DROPPED, "
            "or every write maintains two indexes over near-identical text")
        indexed = _norm(blocks[0][1])
        # The module's expression, with the `t.` alias stripped (the index has none).
        asked = _norm(text_expr.replace("t.", ""))
        assert indexed == asked, (
            f"the `{entity_type}` GIN index is built on a DIFFERENT expression "
            f"than the read asks for:\n  index:  {indexed}\n  read:   {asked}\n"
            f"The planner will not use it, and the read silently becomes a "
            f"sequential scan over the tenant's whole population.")
    assert re.search(r"^\s*ANALYZE public\.point;", ddl, re.M), (
        "the migration must ANALYZE — measured, the index WITHOUT statistics is "
        "slower than no index (146.8 ms vs 139.7 ms at 30,003 rows)")


# ── end-to-end: the STAND-DOWN reaches `leg_trace` ───────────────────────────
#
# Everything above drives the door and the tail directly. This pair drives the
# READ (`_tortoise_fts_query`), because the door's sink and the trace entry it
# feeds live on opposite sides of that call — the one place a wiring mistake is
# invisible to a unit test of either half.

@pytest.fixture()
def sdk(tmp_path, monkeypatch):
    """A real SDK over a throwaway store, with a RECORD leg that never connects.

    ⛔ The record DSN is a URL nothing listens on: the deck is that the leg stands
    DOWN before any statement, so a passing test cannot be passing on a
    connection it never should have opened.
    """
    monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
    monkeypatch.delenv("TORTOISE_POOL_FLOOR", raising=False)
    monkeypatch.setenv("TORTOISE_DB_PATH", str(tmp_path / "standdown.db"))
    from tortoise.sdk import TortoiseSDK

    engine = TortoiseSDK()
    try:
        yield engine
    finally:
        engine.close()


def _complete_declaration(monkeypatch):
    from tortoise import residency

    monkeypatch.setenv("TORTOISE_RESIDENCY", "1")
    monkeypatch.setenv("TORTOISE_RECORD_TEXT_LEG", "1")
    monkeypatch.setenv("TORTOISE_RECORD_DSN", "postgresql://record.invalid/tortoise")
    # ⛔ The graph index must still be there for a stand-down to mean anything
    # (#15597 review round 3): arming the leg retires it, and `serve`'s premise is
    # that the graph index covers the query. Pinned ON here.
    monkeypatch.setenv("TORTOISE_GRAPH_FULLTEXT_INDEX", "1")
    monkeypatch.setattr(
        residency, "read_declaration",
        lambda g, **kw: residency.ResidencyDeclaration(
            coverage=residency.COVERAGE_COMPLETE,
            source=f"meta:{residency.DECLARATION_META_KEY}"))


def test_an_armed_leg_stood_down_by_a_declaration_says_so_in_the_trace(
        sdk, monkeypatch):
    """A `serve` route must be DISTINGUISHABLE from a never-armed deployment.

    `#15546` review: the door returned `None` with the route and its reason
    dropped, and the tail returned before writing an entry, so an armed leg a
    COMPLETE declaration turned off left a trace IDENTICAL to one where nobody
    ever set `TORTOISE_RECORD_TEXT_LEG`. Those two have different repairs (a
    `:Meta` declaration vs a flag), which is the whole of `#4999`'s rule.
    """
    from tortoise.search_engine import LEG_PROVENANCE_KEY, LEXICAL_DECLINED_KEY

    _complete_declaration(monkeypatch)
    sdk._create_point(kind="statement", content="zanzibari dhow charter",
                      entity_type="point")
    trace: list[dict] = []
    sdk._tortoise_fts_query("dhow charter", entity_type="point", limit=3,
                            leg_trace=trace)
    stood = [e for e in trace if e.get(LEG_PROVENANCE_KEY) == "record_lexical"]
    assert len(stood) == 1, trace
    entry = stood[0]
    assert entry["ran"] is False, "nothing ran: the declaration stood the leg down"
    assert entry["reason"] == "residency-serve", entry
    assert entry[LEXICAL_DECLINED_KEY] is True, (
        "a decline, not a degradation: `degraded` here would report a COMPLETE "
        "cache's correct read as an impaired one")
    assert entry["degraded"] is False
    # The router's own reason, beside the route's name — `resident` is what a hot
    # marker carries, and the two answer different questions.
    assert entry.get("residency") == "resident", entry
    assert entry.get("residencySource").startswith("meta:"), (
        "the DECIDING declaration, so an operator's `:Meta` node is not confused "
        "with this leg's own arming")
    assert entry.get("count") == 0, (
        "the record contributed nothing — `count` is rows in the answer")


def test_a_query_less_full_scan_does_not_get_an_fts_entry_from_the_record_leg(
        sdk, monkeypatch):
    """⛔ A leg that was never ASKED has nothing to stand down.

    `tortoise_fts_query(None, kind=…)` activates `structural` alone, yet the door
    is called unconditionally — so an ungated entry would put an `fts` row on a
    structural-only trace. That trace then escapes `#12382`'s hatch
    (`declared_degraded_read`'s `all(leg == "structural")`, which filters
    NON-leg entries only) and a correct full scan is declared
    `degraded_read`/`vector_leg_unavailable`/`leg_absent` — blaming an embedder
    the read never consulted. Measured here, not asserted from the comment.
    """
    from tortoise.search_engine import (
        LEG_PROVENANCE_KEY,
        declared_degraded_read,
    )

    _complete_declaration(monkeypatch)
    sdk._create_point(kind="statement", content="zanzibari dhow charter",
                      entity_type="point")
    trace: list[dict] = []
    rows = sdk._tortoise_fts_query(None, kind="statement", entity_type="point",
                                   limit=3, leg_trace=trace)
    assert len(rows) == 1
    assert [e for e in trace if e.get(LEG_PROVENANCE_KEY) == "record_lexical"] == [], (
        f"the full scan asked no text leg, so there is nothing to decline: {trace}")
    assert declared_degraded_read(trace) is None, (
        "a correct structural-only read must not be declared degraded")


def test_fault_in_lexical_explain_runs_under_rls_read_door_not_owner(monkeypatch):
    """#16597: `tools/fault_in_13103._measure_index` must EXPLAIN as the RLS role.

    Planning on `seed_dsn` (the table owner) bypasses RLS and hides Postgres's
    non-LEAKPROOF pushdown barrier (`to_tsvector`, `@@`, `props->>'_aliasText'`),
    so `_measure_index` must keep DDL on `seed_dsn`, close it, and run
    `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)` through `open_record(record_dsn)`
    + `scope_connection(conn, org_id)`, reporting the role, RLS posture, and
    whether `point_text_fts_15708` was actually scanned vs a fallback.
    """
    import sys
    from types import ModuleType, SimpleNamespace

    from tools import fault_in_13103 as fi
    from tortoise import record_projection, record_serve, record_writer

    owner_dsn = "postgresql://postgres:pw@127.0.0.1:5432/tortoise"
    app_dsn = "postgresql://tortoise_record_app:pw@127.0.0.1:5432/tortoise"
    scope = SimpleNamespace(org_id="org1", graph_id="g1")

    owner_sql: list[str] = []
    owner_closed: list[bool] = []
    app_sql: list[str] = []
    opened_dsns: list[str | None] = []
    scoped_orgs: list[str] = []
    app_closed: list[bool] = []

    class _OwnerCur:
        def execute(self, sql, params=None):
            owner_sql.append(sql)

        def close(self):
            pass

    class _OwnerConn:
        autocommit = False

        def cursor(self):
            return _OwnerCur()

        def close(self):
            owner_closed.append(True)

    fake_pg = ModuleType("psycopg2")
    fake_pg.connect = lambda dsn: _OwnerConn()
    monkeypatch.setitem(sys.modules, "psycopg2", fake_pg)

    gin_plan = [{
        "Plan": {
            "Node Type": "Limit",
            "Actual Total Time": 0.13,
            "Actual Rows": 1,
            "Plans": [{
                "Node Type": "Bitmap Heap Scan",
                "Relation Name": "point",
                "Actual Total Time": 0.11,
                "Actual Rows": 1,
                "Plans": [{
                    "Node Type": "Bitmap Index Scan",
                    "Index Name": "point_text_fts_15708",
                    "Actual Total Time": 0.025,
                    "Actual Rows": 1,
                    "Shared Hit Blocks": 17,
                }],
            }],
        },
        "Planning Time": 0.51,
        "Execution Time": 0.18,
    }]

    class _AppCur:
        def __init__(self, plan_payload):
            self._plan = plan_payload
            self._last = ""

        def execute(self, sql, params=None):
            self._last = sql
            app_sql.append(sql)

        def fetchone(self):
            if "EXPLAIN" in self._last.upper():
                return (self._plan,)
            return ("tortoise_record_app", False, False, True, "org1")

    class _AppConn:
        def __init__(self, plan_payload):
            self.cur = _AppCur(plan_payload)

        def rollback(self):
            pass

        def close(self):
            app_closed.append(True)

    def _fake_open_record(dsn=None, **kw):
        opened_dsns.append(dsn)
        return _AppConn(gin_plan)

    def _fake_scope_connection(conn, org_id):
        scoped_orgs.append(org_id)
        return conn.cur

    text_search_dsns: list[str | None] = []
    monkeypatch.setattr(record_serve, "open_record", _fake_open_record)
    monkeypatch.setattr(record_projection, "scope_connection", _fake_scope_connection)
    monkeypatch.setattr(record_writer, "_release_pooled_connections", lambda: None)
    monkeypatch.setattr(
        record_lexical,
        "text_search",
        lambda _s, _et, _q, _lim, *, record_dsn=None, **kw: (
            text_search_dsns.append(record_dsn),
            [],
        )[1],
    )

    measured = fi._measure_index(
        scope, fi.NEEDLE_QUERY, 10, owner_dsn, samples=2, record_dsn=app_dsn
    )

    # DDL runs on the owner connection and it is closed; EXPLAIN never runs there.
    assert owner_closed and app_closed
    assert any("CREATE INDEX" in s.upper() for s in owner_sql)
    assert any("DROP INDEX" in s.upper() for s in owner_sql)
    assert not any("EXPLAIN" in s.upper() for s in owner_sql), owner_sql

    # EXPLAIN + reads run through the non-bypassing read door + scope_connection.
    assert opened_dsns and all(d == app_dsn for d in opened_dsns)
    assert text_search_dsns and all(d == app_dsn for d in text_search_dsns)
    assert scoped_orgs == ["org1"]
    assert any("EXPLAIN" in s.upper() for s in app_sql)

    explain = measured["explain"]
    assert explain["role"] == "tortoise_record_app"
    assert explain["rls_posture"]["rls_enforced"] is True
    assert explain["rls_posture"]["table_rls_enabled"] is True
    assert explain["rls_posture"]["scoped_org_id"] == "org1"
    assert explain["uses_expected_index"] is True
    assert explain["fallback_scan"] is None
    assert fi.POINT_FTS_INDEX_NAME in explain["verdict"]
    assert fi.POINT_FTS_INDEX_NAME in "\n".join(measured["plan"])

    # RLS-induced fallback plans (Seq Scan and tenant pkey scan) are flagged clearly.
    seq_fallback = fi._analyze_lexical_plan(
        [{
            "Plan": {
                "Node Type": "Result",
                "One-Time Filter": "(current_setting('app.current_org_id'::text, true) = 'org1'::text)",
                "Plans": [{
                    "Node Type": "Seq Scan",
                    "Relation Name": "point",
                    "Actual Rows": 1,
                    "Rows Removed by Filter": 400,
                    "Actual Total Time": 4.15,
                }],
            },
            "Execution Time": 4.34,
        }],
        role="tortoise_record_app",
        rls_posture=explain["rls_posture"],
    )
    assert seq_fallback["uses_expected_index"] is False
    assert "Seq Scan" in (seq_fallback["fallback_scan"] or "")
    assert "FALLBACK" in seq_fallback["verdict"]

    pkey_fallback = fi._analyze_lexical_plan(
        [{
            "Plan": {
                "Node Type": "Bitmap Heap Scan",
                "Relation Name": "point",
                "Actual Rows": 1,
                "Rows Removed by Filter": 20400,
                "Plans": [{
                    "Node Type": "Bitmap Index Scan",
                    "Index Name": "point_pkey",
                    "Actual Rows": 20401,
                }],
            },
            "Execution Time": 242.79,
        }],
        role="tortoise_record_app",
        rls_posture=explain["rls_posture"],
    )
    assert pkey_fallback["uses_expected_index"] is False
    assert "point_pkey" in (pkey_fallback["fallback_scan"] or "")
    assert "FALLBACK" in pkey_fallback["verdict"]

    # Fail closed if scope_connection refuses a bypassing role, and still close conn.
    app_closed.clear()
    monkeypatch.setattr(
        record_projection,
        "scope_connection",
        lambda _c, _o: (_ for _ in ()).throw(
            record_projection.RecordProjectionError("BYPASSRLS refused")
        ),
    )
    with pytest.raises(record_projection.RecordProjectionError):
        fi._explain_lexical_plan(scope, fi.NEEDLE_QUERY, 10, record_dsn=owner_dsn)
    assert app_closed


def test_fault_in_seed_record_is_rls_enforced_and_migrates_legacy_fixture(monkeypatch):
    """The self-contained bare-Postgres fixture seeds RLS + tenant policy.

    Without them `tortoise_record_app` reads unscoped and `main()`'s
    `explain_ran_as_non_bypassing_rls_role` can never pass (#16597 review P1);
    an existing fixture from the previous version also needs the `quote` column
    before the index migration chain names it.
    """
    import sys
    from types import ModuleType

    from tools import fault_in_13103 as fi

    executed: list[str] = []

    class _Cur:
        def execute(self, statement, params=None):
            executed.append(statement)

        def fetchone(self):
            return (fi.RESIDENT_COUNT + 1,)

        def executemany(self, statement, rows):
            executed.append(statement)
            list(rows)

        def close(self):
            pass

    class _Conn:
        autocommit = False

        def cursor(self):
            return _Cur()

        def close(self):
            pass

    fake_pg = ModuleType("psycopg2")
    fake_pg.connect = lambda dsn: _Conn()
    monkeypatch.setitem(sys.modules, "psycopg2", fake_pg)

    fi._seed_record("postgresql://owner@127.0.0.1/db", "org1", "g1")

    joined = "\n".join(executed).upper()
    assert "ADD COLUMN IF NOT EXISTS QUOTE" in joined
    assert "ALTER TABLE PUBLIC.POINT ENABLE ROW LEVEL SECURITY" in joined
    assert "CREATE POLICY POINT_APP_TENANT ON PUBLIC.POINT" in joined
