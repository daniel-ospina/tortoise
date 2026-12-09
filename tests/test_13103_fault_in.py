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
    def _search(entity_type, query, limit, excluded_statuses=None):
        if calls is not None:
            calls.append((entity_type, query, limit, excluded_statuses))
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


def test_a_record_only_match_is_returned_and_the_tail_asks_when_the_router_says_so():
    """The whole behaviour, once: no searcher → nothing; routed searcher → the node.

    ⛔ THE SECOND HALF USED TO PIN THE OPPOSITE, and it pinned the defect. It
    asserted that a FULL graph answer (``len(rows) == limit``) must not pay a
    record round trip — reading a row count as "the window hid nothing". On a
    partial cache that is false (`#13082` P0-a keeps ``cache_tier='record_only'``
    rows out of the graph by construction), and it is exactly how a record-only
    node whose words are IN the query stayed unfindable (#15546). Whether the
    record is asked is now ``residency_router.route_residency``'s decision, taken
    by the DOOR (``sdk._record_lexical_searcher`` → ``record_lexical.set_read_route``),
    which is what this test pins: a ``serve`` route supplies no searcher at all.
    """
    unarmed = run_fts_query(_GraphHoldingNothing(), "dhow charter",
                            entity_type="point", limit=3)
    assert unarmed == []

    calls: list = []
    trace: list[dict] = []

    rows = run_fts_query(
        _GraphHoldingNothing(), "dhow charter", entity_type="point", limit=3,
        leg_trace=trace,
        pg_text=_routed([("pNEEDLE", 0.42)], calls=calls))
    assert rows == [("pNEEDLE", 0.42)], (
        "the record's candidate must reach the fused pool — otherwise a demoted "
        "node is unfindable by search, which is the defect #13103 exists to fix")
    assert calls and calls[0][:3] == ("point", "dhow charter", 3)
    assert any(e.get("provenance") == "record_lexical" for e in trace), (
        "the tail's contribution must be attributable by PROVENANCE, not by the "
        "leg slot it shares with the graph's own answer")
    routed = next(e for e in trace if e.get("provenance") == "record_lexical")
    assert routed.get("residency") == "residency-miss", (
        "the trace must say WHY the record was asked — `residency-miss` and "
        "`cache-unreachable` have different repairs")
    assert routed.get("residencySource") == "arming:TORTOISE_RECORD_TEXT_LEG"
    assert routed.get("residencyDeclaration") == "malformed:'partal'", (
        "a broken `:Meta` read must stay visible in the trace: the deciding "
        "source alone makes it read as 'nothing was ever declared'")

    # A SATURATED graph answer is where a partial cache hides everything: the
    # record-only node must still come back (#15546), and the record's share of
    # the pool must be CAPPED so a cold population cannot take the pool over.
    class _Full(_GraphHoldingNothing):
        """A graph that answers IN FULL for whatever page size is asked."""

        def __init__(self, n):
            self._n = n

        def query(self, cypher, params=None, timeout=None):
            return _Result([[f"p{i}", 1.0 - i / 100] for i in range(self._n)])

    calls.clear()
    sat_trace: list[dict] = []
    rows = run_fts_query(
        _Full(3), "dhow charter", entity_type="point", limit=3,
        leg_trace=sat_trace,
        pg_text=_routed([("pNEEDLE", 0.42)], calls=calls))
    sat_entry = next(e for e in sat_trace
                     if e.get("provenance") == "record_lexical")
    assert (sat_entry.get("residency"), sat_entry.get("residencySource")) == (
        "residency-miss", "arming:TORTOISE_RECORD_TEXT_LEG"), (
        "the FUSED arm is a different call site from the appending one and must "
        "carry the same provenance — deleting its kwargs is invisible otherwise")
    assert sat_entry.get("residencyDeclaration") == "malformed:'partal'"
    ids = [r[0] for r in rows]
    assert "pNEEDLE" in ids, (
        "a saturated resident answer must not hide a record-only match: appending "
        "it at rank > limit is why the probe returned only resident hits")
    assert len(rows) == 3, "the leg still answers exactly `limit` rows"
    assert ids[0] == "p0", (
        "the graph's TOP hit keeps its lead — equal rank resolves resident-first")

    # ⛔ THE CAP, MEASURED WHERE IT CAN FAIL (#15546 review). The first version
    # of this assertion used limit=3 with FAULT_IN_TAIL_MAX_ROWS=32, so `min(3,
    # 32)` was 3 and the list was already bounded by its own slice — it passed
    # with the cap deleted. The page must be BIGGER than the cap for the cap to
    # be the thing under test.
    from tortoise.search_engine import FAULT_IN_TAIL_MAX_ROWS
    calls.clear()
    # ⛔ AND THE PAGE MUST BE MORE THAN TWICE THE CAP. Rank-fusing two equal
    # lists interleaves them, so an emitted page of N rows holds N/2 record rows
    # WHATEVER the cap says — at limit=64 with cap=32 the assertion passed with
    # the cap deleted (found by mutation, not by reading it). At the shipped pool
    # depth (120) the cap is the binding constraint: 32 capped, 60 uncapped.
    many = run_fts_query(
        _Full(120), "dhow charter", entity_type="point", limit=120,
        pg_text=_searcher([(f"n{i}", 0.5) for i in range(500)], calls=calls))
    assert len(many) == 120, "the leg still answers exactly `limit` rows"
    assert sum(1 for pid, _s in many if pid.startswith("n")) <= \
        FAULT_IN_TAIL_MAX_ROWS, (
        "the record's share of a saturated pool is capped per query, so a cold "
        "population cannot take the pool over")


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


def test_a_resident_hit_wins_over_the_records_copy_of_it():
    """The record's SCORE never replaces a resident hit's — on either arm.

    The two sides are scored by different scorers (the graph's fulltext scorer vs
    Postgres `ts_rank_cd`), so letting the record's score stand in for a resident
    hit's would re-value a node the resident read found, on a scale the caller
    never saw. ⚠️ That is the only sense in which this tail is still "additive":
    on a SATURATED answer it rank-fuses and therefore DOES move a resident hit's
    RANK (up to `FAULT_IN_TAIL_MAX_ROWS` of the graph's lowest-ranked rows leave
    the pool) — see `test_a_record_only_match_is_returned_and_the_tail_asks_when_the_router_says_so`.
    This arm is the SHORT answer, where the record only fills a gap.
    """

    class _One(_GraphHoldingNothing):
        def query(self, cypher, params=None, timeout=None):
            return _Result([["p1", 7.0]])

    rows = run_fts_query(
        _One(), "dhow charter", entity_type="point", limit=3,
        pg_text=_searcher([("p1", 0.01), ("pNEEDLE", 0.42)]))
    assert rows == [("p1", 7.0), ("pNEEDLE", 0.42)], (
        "the resident row keeps the graph's own SCORE (and, on a short answer, "
        "its rank); the record supplies only what the graph did not have")
    # ⛔ A REPEATED ID IN THE RECORD'S ANSWER IS DROPPED, not fused twice: two
    # terms would let it out-rank a row it ties with. `record_lexical` cannot emit
    # one today, but `pg_text` is an exported parameter of `run_fts_query` and the
    # pre-#15546 code defended the contract.
    dupes = run_fts_query(
        _One(), "dhow charter", entity_type="point", limit=5,
        pg_text=_searcher([("pNEEDLE", 0.42), ("pNEEDLE", 0.11)]))
    assert [r[0] for r in dupes] == ["p1", "pNEEDLE"]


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
    ddl = (REPO_ROOT / "supabase/migrations/20261206000001_record_text_search_index.sql"
           ).read_text()

    def _norm(text: str) -> str:
        return re.sub(r"\s+", " ", text).strip().lower()

    for entity_type, (table, _key, text_expr, _rec) in record_lexical.LABEL_SERVED.items():
        # The index's inner expression, whitespace-normalised.
        block = re.search(
            rf"CREATE INDEX IF NOT EXISTS {entity_type}_text_fts_13103\s*"
            rf"ON public\.{table}\s*USING gin \(to_tsvector\('simple',\s*(.*?)\)\);",
            ddl, re.S)
        assert block, f"the migration builds no GIN index for `{entity_type}`"
        indexed = _norm(block.group(1))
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
