"""#13103 — the fault-in path: a demoted node is findable, has content, and is labelled.

WHAT THESE TESTS ARE, AND WHAT THEY ARE NOT
===========================================
They are the CONTENT half of the acceptance, pinned so a refactor cannot quietly
re-break it: *a search whose only match is record-only returns that node (with
content), labelled as faulted in.*

The MEASUREMENT half — the real latency before/after, the real plan, the real
index — is `tools/fault_in_13103.py`, and the numbers it produced are recorded on
`#13103`. ⛔ Neither half substitutes for the other: a stubbed test cannot show
what the index buys, and a measurement cannot run in CI. One file, four
functionality-level assertions, no shape-pinning (owner ruling on test grain: ten
granular tests for one behaviour are worse than one).
"""
from __future__ import annotations

import re
from pathlib import Path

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
        leg_trace=trace, pg_text=_searcher([("pNEEDLE", 0.42)], calls=calls))
    assert rows == [("pNEEDLE", 0.42)], (
        "the record's candidate must reach the fused pool — otherwise a demoted "
        "node is unfindable by search, which is the defect #13103 exists to fix")
    assert calls and calls[0][:3] == ("point", "dhow charter", 3)
    assert any(e.get("provenance") == "record_lexical" for e in trace), (
        "the tail's contribution must be attributable by PROVENANCE, not by the "
        "leg slot it shares with the graph's own answer")

    # A SATURATED graph answer is where a partial cache hides everything: the
    # record-only node must still come back (#15546), and the record's share of
    # the pool must be CAPPED so a cold population cannot take the pool over.
    class _Full(_GraphHoldingNothing):
        def query(self, cypher, params=None, timeout=None):
            return _Result([[f"p{i}", 1.0 - i / 100] for i in range(3)])

    calls.clear()
    rows = run_fts_query(
        _Full(), "dhow charter", entity_type="point", limit=3,
        pg_text=_searcher([("pNEEDLE", 0.42)], calls=calls))
    ids = [r[0] for r in rows]
    assert "pNEEDLE" in ids, (
        "a saturated resident answer must not hide a record-only match: appending "
        "it at rank > limit is why the probe returned only resident hits")
    assert len(rows) == 3
    assert "p0" in ids, (
        "the graph's top hit keeps its lead — the union is additive, nothing the "
        "graph returned is dropped for the record's top row")
    # The tail is capped per query (FAULT_IN_TAIL_MAX_ROWS), measured at the leg.
    from tortoise.search_engine import FAULT_IN_TAIL_MAX_ROWS
    calls.clear()
    many = run_fts_query(
        _Full(), "dhow charter", entity_type="point", limit=3,
        pg_text=_searcher([(f"n{i}", 0.5) for i in range(500)], calls=calls))
    assert sum(1 for pid, _s in many if pid.startswith("n")) <= min(
        3, FAULT_IN_TAIL_MAX_ROWS)


def test_the_search_door_routes_through_the_residency_router(monkeypatch):
    """Whether the record is asked is the ROUTER's decision, not a row count.

    `#15546`. Three arms, one behaviour. The marker for a SET read is
    `ResidencyDeclaration.covers(None)` — a search names no `label:key`, so the
    per-key question is unaskable and "we hold a subset" is not a claim about any
    node the query wants. And ⛔ no `:Meta` declaration is NOT `hot` here: arming
    the record text leg IS this leg's declaration, or the leg would be built,
    deployed, armed and inert (the `#13610` failure mode).
    """
    from tortoise import record_lexical as rl
    from tortoise.sdk import _record_lexical_searcher

    class _Graph:
        def __init__(self, coverage):
            self._coverage = coverage

        def query(self, cypher, params=None, timeout=None):
            return _Result([[self._coverage, []]] if self._coverage else [])

    class _Projection:
        def __init__(self, graph):
            self.g = graph

    monkeypatch.setenv("TORTOISE_RECORD_TEXT_LEG", "1")
    monkeypatch.setenv("TORTOISE_RECORD_DSN", "postgresql://record/tortoise")

    # 1. Armed, no :Meta node — the arming flag is the declaration.
    monkeypatch.delenv("TORTOISE_RESIDENCY", raising=False)
    route = rl.set_read_route(_Graph(None))
    assert route.fetches_record and route.reason == "residency-miss"
    assert route.coordinate is None, "a set read names no label:key coordinate"

    # 2. An explicit COMPLETE declaration says the cache can see everything, so
    #    the record adds nothing — and the DOOR supplies no searcher at all.
    monkeypatch.setenv("TORTOISE_RESIDENCY", "1")
    assert rl.set_read_route(_Graph("complete")).serves
    assert _record_lexical_searcher(
        projection=_Projection(_Graph("complete"))) is None, (
        "a `serve` route must not leave a record searcher for the leg to use — "
        "otherwise the declaration that turned the leg off is ignored")

    # 3. A PARTIAL declaration is a residency miss for a SET read, whatever it
    #    enumerates: it covers exactly the keys it lists.
    assert rl.set_read_route(_Graph("partial")).fetches_record


def test_a_resident_hit_wins_over_the_records_copy_of_it():
    """The tail is ADDITIVE: it may add reachability, never re-rank a found hit.

    The two sides are scored by different scorers (the graph's fulltext scorer vs
    Postgres `ts_rank_cd`), so letting the record's score replace a resident hit's
    would move a node the resident read already found — on a scale the caller
    never saw.
    """

    class _One(_GraphHoldingNothing):
        def query(self, cypher, params=None, timeout=None):
            return _Result([["p1", 7.0]])

    rows = run_fts_query(
        _One(), "dhow charter", entity_type="point", limit=3,
        pg_text=_searcher([("p1", 0.01), ("pNEEDLE", 0.42)]))
    assert rows == [("p1", 7.0), ("pNEEDLE", 0.42)], (
        "the resident row keeps the graph's own score and its rank; the record "
        "only appends what the graph did not have")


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
