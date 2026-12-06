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


def test_a_record_only_match_is_returned_and_the_tail_is_only_asked_when_the_graph_is_short():
    """The whole behaviour, once: unarmed → nothing; armed → the node, appended.

    ⛔ The second half is not a detail. `pg_text` is asked ONLY when the graph
    came up short, and that is what makes the leg affordable: M5 measures 5.7 %
    `:Object` / 1.4 % `:Point` fault-in at pro's window on a 150 MB graph, so a
    resident query must not pay a record round trip. Asserting it here is the
    difference between "the leg works" and "the leg works without costing every
    read".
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

    # A FULL graph answer means the window hid nothing → no record statement.
    calls.clear()

    class _Full(_GraphHoldingNothing):
        def query(self, cypher, params=None, timeout=None):
            return _Result([["p1", 1.0], ["p2", 0.9], ["p3", 0.8]])

    rows = run_fts_query(_Full(), "dhow charter", entity_type="point", limit=3,
                         pg_text=_searcher([("pNEEDLE", 0.42)], calls=calls))
    assert [r[0] for r in rows] == ["p1", "p2", "p3"]
    assert calls == [], "a saturated graph answer must not pay a record round trip"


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
