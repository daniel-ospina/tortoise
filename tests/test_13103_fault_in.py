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


def test_the_record_answers_first_and_the_graph_is_the_fallback():
    """The whole behaviour since #15597: the RECORD is primary, the graph a fallback.

    ⛔ The inversion is the point of the move: the text index lives in Postgres,
    so the leg that can answer over EVERY row in the tenant — resident or demoted
    by a residency window — runs first. The graph answers only when the record
    could not (unarmed, unreachable, declining, or empty for a node the write path
    has not projected yet), and when the record DOES answer the graph is not
    consulted at all.
    """
    # Unarmed → the graph branch, exactly as before.
    unarmed = run_fts_query(_GraphHoldingNothing(), "dhow charter",
                            entity_type="point", limit=3)
    assert unarmed == []

    # Armed and answering → the record's page IS the answer; the graph is never
    # asked (the graph here holds nothing, so reaching it would return []).
    calls: list = []
    trace: list[dict] = []
    rows = run_fts_query(
        _GraphHoldingNothing(), "dhow charter", entity_type="point", limit=3,
        leg_trace=trace, pg_text=_searcher([("pNEEDLE", 0.42)], calls=calls))
    assert rows == [("pNEEDLE", 0.42)], (
        "a demoted node is only findable if the record's page is returned — the "
        "defect #13103 exists to fix")
    assert calls and calls[0][:3] == ("point", "dhow charter", 3)
    assert any(e.get("provenance") == "record_lexical" for e in trace), (
        "the record's contribution must be attributable by PROVENANCE, not by "
        "the leg slot it shares with the graph's own answer")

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
        "the primary read is issued once — the fault-in tail must not ask the "
        f"same statement again (asked {len(calls)} times)")


def test_the_record_is_never_asked_for_an_operator():
    """An operator's surface is its epistemic scalars, which the record refuses.

    `record_lexical.LABEL_SERVED` does not serve `operator`, and the operator
    branch is structural (label CONTAINS) — routing it to a store that cannot
    answer would turn a working read into a decline on every call.
    """
    calls: list = []

    class _Ops(_GraphHoldingNothing):
        def query(self, cypher, params=None, timeout=None):
            return _Result([["op1", 1.0]])

    rows = run_fts_query(_Ops(), "dhow charter", entity_type="operator",
                         limit=3, pg_text=_searcher([("x", 0.1)], calls=calls))
    assert rows == [("op1", 1.0)]
    assert calls == [], "the operator branch must not reach the record text leg"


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
    migrations = [
        REPO_ROOT / "supabase/migrations/20261206000001_record_text_search_index.sql",
        REPO_ROOT / "supabase/migrations/20261209000001_record_text_search_all_labels.sql",
    ]
    ddl = "\n".join(m.read_text() for m in migrations)

    def _norm(text: str) -> str:
        return re.sub(r"\s+", " ", text).strip().lower()

    # `document` shares `:Source`'s table and index by design (D10) — the index
    # name follows the TABLE, not the caller-facing entity_type.
    index_for = {"source": "source", "document": "source"}
    for entity_type, (table, _key, text_expr, _rec, _extra) in (
            record_lexical.LABEL_SERVED.items()):
        index_name = index_for.get(entity_type, entity_type)
        # The index's inner expression, whitespace-normalised.
        block = re.search(
            rf"CREATE INDEX IF NOT EXISTS {index_name}_text_fts_\d+\s*"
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
