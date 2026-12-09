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
    def _search(entity_type, query, limit, excluded_statuses=None, *,
                keep_numeric=False, expansion_terms=None):
        if calls is not None:
            calls.append((entity_type, query, limit, excluded_statuses,
                          keep_numeric, expansion_terms))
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
    assert search is not None, "the searcher must be armed for this pin to mean anything"
    search("point", "bike 40", 5, ("retracted",), keep_numeric=True,
           expansion_terms=["dhows"])
    assert seen.get("keep_numeric") is True, (
        "`searcher()`'s callable must forward `keep_numeric` to `text_search`")
    assert seen.get("expansion_terms") == ["dhows"], (
        "`searcher()`'s callable must forward `expansion_terms` to `text_search`")
    assert "keep_numeric" in inspect.signature(search).parameters, (
        "the contract the caller passes through must name the policy")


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
        REPO_ROOT / "supabase/migrations/20261209000002_record_point_text_includes_quote.sql",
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
        # Every CREATE for this table's index, in file order; whitespace-normalised
        # expression captured per statement.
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
