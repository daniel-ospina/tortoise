"""#14721 — a superseded claim must never outrank the claim that superseded it.

THE MEASURED DEFECT THIS PINS
-----------------------------
On the committed #14592 corpus (``docs/evidence/14721-superseded-ranking``),
the corpus's contradiction question — *"Did ColdPath fail its cold-chain audit,
and what did we do about it?"* — returned the claim doc-05 REFUTES as its best
hit, and the refutation was not in the top 8:

    rank 1  [superseded] "ColdPath Logistics holds a validated cold-chain certificate"
            (FTS similarity 5.0 — higher than every current row)
    rank 10 [live]       "Two of ColdPath's vehicles could not show a validated
                          cold-chain certificate, so ColdPath does not hold a
                          validated cold-chain certificate"   <- its successor

The score is a statement about relevance, and a claim's relevance does not fall
when a later document refutes it. So the order was decided by an accident of
similarity, and the row the caller must not be told is the one the product led
with.

WHY THE ASSERTIONS ARE ABOUT ORDER, NOT ABOUT A SCORE
-----------------------------------------------------
"Not outrank" is a constraint on the SEQUENCE. A score nudge cannot express it
(a stale row can always out-score its successor on lexical overlap) and a
global "ended rows sort last" tier was tried and measured — it fixes the order
and pushes the replaced claim past the page edge, which breaks the historical
read the caller asked for (``test_a_history_read_keeps_the_replaced_claim``).
These tests therefore assert positions.

The rows below carry the corpus's SHAPE and its measured numbers (the stale
claim's similarity 5.0 against its successor's 2.11), not a synthetic tie.
"""

from __future__ import annotations

import math
import os
import random
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import tortoise.ranking as ranking
from tortoise.ranking import StateRanker

STALE = "pt_fc8b3e47bb7e0599328d968073671eef8c9cecbc376ca2bbd6e05476f2c078"
SUCCESSOR = "pt_b44d17132b7b0f1a4e0a3b0b0e3892f16fe98ea53bd3a808d6363442b36607"


def _row(pid: str, rrf: float, **extra: object) -> dict:
    """One recall row with everything StateRanker needs and nothing else.

    The extra keys are SPREAD into the literal rather than applied with
    ``row.update(extra)``: an ordinary-word method call on an untyped dict is
    residue the `surface-guard` privatisation ratchet counts, and this helper
    would otherwise add one to a tree-wide pin it has nothing to do with.
    """
    return {
        "id": pid,
        "content": pid,
        "scores": {"rrf": rrf},
        "state_confidence": 0.5,
        "state_has_ep": True,
        "state_degree": 0,
        "status": "live",
        **extra,
    }


def _ids(rows: list[dict]) -> list[str]:
    return [r["id"] for r in rows]


def test_the_superseded_claim_never_outranks_its_successor():
    """The corpus's measured shape: the refuted claim scores HIGHER.

    Pre-#14721 the order was the input order (stale first, because 5.0 > 2.11),
    which is exactly the reported defect.
    """
    rows = [
        _row(STALE, 5.0, status="superseded", outdated=True,
             superseded_by={"id": SUCCESSOR,
                            "content_snippet": "Two of ColdPath's vehicles could not show…",
                            "created_at": "2026-11-26T15:06:41.006129+00:00",
                            "superseded_at": "2026-11-26T15:06:41.006129+00:00",
                            "source": "doc-05"}),
        _row("pt_licence", 3.0),
        _row(SUCCESSOR, 2.11),
        _row("pt_coldchain", 2.4),
    ]
    out = _ids(StateRanker().rerank(rows))
    assert out.index(SUCCESSOR) < out.index(STALE), out
    # Only the stale row is displaced, and only as far as its successor: the
    # rows that are not it keep the order the score gave them, so the
    # replacement reads immediately above the claim it replaced.
    assert out == ["pt_licence", "pt_coldchain", SUCCESSOR, STALE], out


def test_a_history_read_keeps_the_replaced_claim():
    """The replaced claim is still SERVED — ranked, never dropped.

    ⛔ This is the half a global "ended sorts last" tier broke: measured on the
    corpus, the replaced claim fell out of a ``limit=20`` page entirely (see
    ``_superseded_below_successor``'s docstring). §2.0 makes the record the
    truth, so the historical read must still return it — labelled.
    """
    rows = [
        _row(STALE, 5.0, status="superseded", outdated=True,
             superseded_by={"id": SUCCESSOR, "content_snippet": "…",
                            "created_at": "2026-11-26T15:06:41+00:00"}),
        _row(SUCCESSOR, 2.11),
    ]
    out = StateRanker().rerank(rows)
    assert len(out) == 2, "the replaced claim must not be filtered out here"
    stale = next(r for r in out if r["id"] == STALE)
    assert stale["status"] == "superseded"
    assert stale["superseded_by"]["id"] == SUCCESSOR
    # …and it is the LAST row, i.e. never the current answer.
    assert out[-1]["id"] == STALE


def test_a_superseded_claim_whose_successor_is_absent_keeps_its_rank():
    """No successor in the result set ⇒ nothing to outrank ⇒ no reordering.

    A page from a narrow query may hold the replaced claim without the claim
    that replaced it; demoting on that basis would be a silent penalty.
    """
    rows = [_row(STALE, 5.0, status="superseded", outdated=True,
                 superseded_by={"id": "pt_not_in_page", "content_snippet": "…",
                                "created_at": "2026-11-26T15:06:41+00:00"}),
            _row("pt_other", 2.0)]
    out = _ids(StateRanker().rerank(rows))
    assert out == [STALE, "pt_other"], out


def test_a_supersession_chain_resolves_to_the_newest_claim():
    """``A <- B <- C``: A was replaced by B, and B by C. C is the answer.

    The pass repeats until no violation remains; the chain must not leave A
    above B merely because one pass moved B below C.
    """
    a, b, c = "pt_a", "pt_b", "pt_c"
    rows = [
        _row(a, 9.0, status="superseded", outdated=True,
             superseded_by={"id": b, "content_snippet": "…", "created_at": "t1"}),
        _row(b, 8.0, status="superseded", outdated=True,
             superseded_by={"id": c, "content_snippet": "…", "created_at": "t2"}),
        _row(c, 1.0),
    ]
    out = _ids(StateRanker().rerank(rows))
    assert out == [c, b, a], out


def test_a_four_link_chain_resolves_too():
    """A ``k``-link chain needs ``k(k-1)/2`` moves, not ``k``.

    REGRESSION PIN (review P1). The first version bounded the loop by the PASS
    count with one move per pass, so three links resolved and four did not:
    ``A<-B<-C<-D`` came out ``B, A, D, C`` — B left ABOVE the claim that replaced
    it, i.e. the defect this module exists to remove, on a longer chain.
    ``supersede_point`` called three times produces exactly this shape, because
    ``CORRECTS`` is not in the structural rels a supersede transfers.
    """
    ids = ["pt_a", "pt_b", "pt_c", "pt_d"]
    a, b, c, d = ids
    rows = [
        _row(a, 9.0, status="superseded", outdated=True,
             superseded_by={"id": b, "content_snippet": "…", "created_at": "t1"}),
        _row(b, 8.0, status="superseded", outdated=True,
             superseded_by={"id": c, "content_snippet": "…", "created_at": "t2"}),
        _row(c, 7.0, status="superseded", outdated=True,
             superseded_by={"id": d, "content_snippet": "…", "created_at": "t3"}),
        _row(d, 1.0),
    ]
    out = _ids(StateRanker().rerank(rows))
    assert out == [d, c, b, a], out


def test_two_unidentifiable_rows_are_never_reordered_by_each_other():
    """REGRESSION PIN (review P2): a row with no unique id is NEVER MOVED.

    The index this pass moves by is only usable when it is injective, so a row
    with no id (or an empty one) is unaddressable and the constraint does not
    apply to it. What a broken index does is measured, not asserted: drop the
    ``rid not in where`` guard and the pass re-locates the row by
    ``list.index("")`` — the FIRST id-less row — so it pops and relocates the
    row ABOVE the one it inspected (``no id at all``, here the innocent
    bystander) and leaves the id-less row that carries ``superseded_by`` where
    it was. Row COUNT alone cannot see that: ``pop`` + ``insert`` of one object
    preserves the multiset either way, which is why this asserts POSITIONS.
    """
    rows = [
        {"content": "no id at all", "scores": {"rrf": 5.0}},
        {"id": "", "content": "empty id", "scores": {"rrf": 3.0}},
        {"content": "no id but superseded", "scores": {"rrf": 2.0},
         "superseded_by": {"id": "pt_s", "content_snippet": "…",
                           "created_at": "t1"}},
        {"id": "pt_s", "content": "pt_s", "scores": {"rrf": 1.0}},
    ]
    out = StateRanker().rerank(rows)
    assert [r.get("content") for r in out] == [
        "no id at all", "empty id", "no id but superseded", "pt_s"], \
        [r.get("content") for r in out]


def test_rows_sharing_one_non_empty_id_are_never_dropped_or_duplicated():
    """REGRESSION PIN (review C2): the SHARED-id half of the injectivity guard.

    ``test_two_unidentifiable_rows_are_never_reordered_by_each_other`` above
    exercises only EMPTY ids, and both the fixed code and the pre-fix line skip
    an empty id, so a shared NON-EMPTY id is the reachable shape for the
    ``counts[rid] == 1`` half of the gate.

    ⛔ WHAT A BROKEN INDEX DOES HERE IS MEASURED, AND IT IS NOT LOSS. An earlier
    draft of this docstring claimed ``A, pt_s, A`` — one row duplicated, one
    lost. That cannot happen in this shape and never could: the pass moves one
    row with ``pop`` + ``insert`` of the SAME object, so the multiset is
    invariant under every mutation of it. What the ungated map (``if rid``)
    really does is pop the row at ``index("dup")`` — the FIRST ``dup``, i.e.
    the innocent ``A`` — and re-insert it after ``pt_s``: ``B`` stays ABOVE its
    own successor, and a row that was in no violation is relocated instead.
    Count and multiset are blind to that, so this asserts ORDER.
    """
    rows = [
        {"id": "dup", "content": "A", "scores": {"rrf": 5.0}},
        {"id": "dup", "content": "B", "scores": {"rrf": 3.0},
         "superseded_by": {"id": "pt_s", "content_snippet": "…",
                           "created_at": "t1"}},
        {"id": "pt_s", "content": "pt_s", "scores": {"rrf": 1.0}},
    ]
    out = StateRanker().rerank(rows)
    assert len(out) == 3, [r.get("content") for r in out]
    assert [r.get("content") for r in out] == ["A", "B", "pt_s"], \
        [r.get("content") for r in out]


def test_a_row_that_names_itself_as_its_successor_keeps_its_rank():
    """REGRESSION PIN (review C4): the self-supersede guard is load-bearing.

    A row whose ``superseded_by.id`` is its OWN id is not a violation, and
    without the guard the move pops the row and then looks for the id it just
    removed — which raises, and NOT in a contained way: on the previous shape
    the ``next(...)`` raised ``StopIteration`` (reproduced), on the depth
    placement it is ``list.index`` raising ``ValueError`` (measured). Either
    propagates out of ``StateRanker.rerank`` into ``_recall_state``, so the
    whole state read fails rather than one row being mis-ordered.
    """
    rows = [
        _row("pt_self", 5.0, status="superseded", outdated=True,
             superseded_by={"id": "pt_self", "content_snippet": "…",
                            "created_at": "t1"}),
        _row("pt_other", 2.0),
    ]
    out = _ids(StateRanker().rerank(rows))
    assert out == ["pt_self", "pt_other"], out


def test_a_successor_beyond_the_page_does_not_drag_the_pair_out_of_it():
    """REGRESSION PIN (review P2): the page edge is a bound, not a detail.

    Moving the replaced row to its successor's position is only safe when THAT
    position is inside the served page. When the successor sits at or past the
    page edge, the move would push the replaced row out too and hide BOTH — the
    silent omission this design rejects the global tier for. On the corpus that
    is the difference between a ``limit=8`` history read returning the labelled
    stale claim and returning nothing.
    """
    rows = [_row(STALE, 100.0, status="superseded", outdated=True,
                 superseded_by={"id": SUCCESSOR, "content_snippet": "…",
                                "created_at": "t1"})]
    rows += [_row(f"pt_filler{i}", 50.0 - i) for i in range(6)]
    rows.append(_row(SUCCESSOR, 1.0))          # rank 8 — outside a page of 4
    out = StateRanker().rerank(rows, page_limit=4)
    page = _ids(out)[:4]
    assert STALE in page, page               # still served, still labelled
    assert SUCCESSOR not in page
    # With a page that DOES hold the successor, the constraint applies again.
    out2 = _ids(StateRanker().rerank(rows, page_limit=9))
    assert out2.index(SUCCESSOR) < out2.index(STALE), out2



def test_the_order_is_deterministic_for_rows_that_are_not_in_violation():
    """Same input, same output — the constraint must not leak plan order.

    The move is a STABLE insertion after the successor, so rows that were never
    in violation keep their relative order and a repeated call is identical.
    """
    rows = [
        _row(STALE, 5.0, status="superseded", outdated=True,
             superseded_by={"id": SUCCESSOR, "content_snippet": "…",
                            "created_at": "2026-11-26T15:06:41+00:00"}),
        _row("pt_x", 3.0),
        _row(SUCCESSOR, 2.11),
        _row("pt_y", 2.0),
    ]
    first = _ids(StateRanker().rerank(list(rows)))
    second = _ids(StateRanker().rerank(list(rows)))
    assert first == second
    assert first == ["pt_x", SUCCESSOR, STALE, "pt_y"], first


def test_a_cycle_keeps_its_rows_in_place():
    """A cycle has NO valid order, so its rows are not moved (review C1).

    The previous shape spent the whole move budget oscillating the pair and
    returned the input order anyway — 146 s at n=320 for an answer it could
    state. Naming the cycle is the same answer, and it is what the placement
    pass now does.
    """
    rows = [
        _row("pt_x", 5.0, status="superseded", outdated=True,
             superseded_by={"id": "pt_y", "content_snippet": "…",
                            "created_at": "t1"}),
        _row("pt_y", 3.0, status="superseded", outdated=True,
             superseded_by={"id": "pt_x", "content_snippet": "…",
                            "created_at": "t2"}),
        _row("pt_z", 1.0),
    ]
    out = _ids(StateRanker().rerank(rows))
    assert out == ["pt_x", "pt_y", "pt_z"], out


def test_a_longer_cycle_is_left_alone_too():
    """REGRESSION PIN (review P3): a THREE-cycle is not moved either.

    The 2-cycle above passes for the wrong reason on the previous shape: two
    placements that cancel make the input order reappear, so the row cannot tell
    "left alone" from "moved twice". A 3-cycle can: with the members placed like
    any other row they come back ``x, z, y`` — moved, with two of the three
    edges still inverted — while the contract (and ``_successor_depths``'s own
    docstring) says a cycle has no order that satisfies its edges and its
    members are therefore not placed at all.
    """
    rows = [
        _row("pt_x", 5.0, status="superseded", outdated=True,
             superseded_by={"id": "pt_y", "content_snippet": "…",
                            "created_at": "t1"}),
        _row("pt_y", 3.0, status="superseded", outdated=True,
             superseded_by={"id": "pt_z", "content_snippet": "…",
                            "created_at": "t2"}),
        _row("pt_z", 1.0, status="superseded", outdated=True,
             superseded_by={"id": "pt_x", "content_snippet": "…",
                            "created_at": "t3"}),
    ]
    out = _ids(StateRanker().rerank(rows))
    assert out == ["pt_x", "pt_y", "pt_z"], out


def test_a_row_feeding_a_cycle_is_still_held_below_it():
    """A cycle is left alone; the chain that FEEDS it is not (review P3).

    Leaving cycle members unplaced must not degenerate into "skip anything that
    touches a cycle": ``pt_feed`` names ``pt_x`` (a cycle member), so
    ``pt_feed`` must still come out BELOW ``pt_x`` — it is placed directly after
    it, not last, because the rows of the cycle itself are unordered.

    ⛔ This is a CONTROL, not a proof of the cycle fix: the old
    place-everything shape reaches this same order by accident. It reds on the
    over-broad mutant that drops every row downstream of a cycle instead.
    """
    rows = [
        _row("pt_feed", 9.0, status="superseded", outdated=True,
             superseded_by={"id": "pt_x", "content_snippet": "…",
                            "created_at": "t0"}),
        _row("pt_x", 5.0, status="superseded", outdated=True,
             superseded_by={"id": "pt_y", "content_snippet": "…",
                            "created_at": "t1"}),
        _row("pt_y", 3.0, status="superseded", outdated=True,
             superseded_by={"id": "pt_x", "content_snippet": "…",
                            "created_at": "t2"}),
    ]
    out = _ids(StateRanker().rerank(rows))
    assert out == ["pt_x", "pt_feed", "pt_y"], out


def test_a_large_pool_resolves_within_the_wait_bound():
    """REGRESSION PIN (review C1): the pass is O(n²), not O(n⁴).

    Measured on the previous shape, which re-indexed with ``ids.count(rid)`` on
    every one of up to ``n·(n-1)`` passes: a 160-link chain took 4.2 s here and
    the review measured 67 s at 320 links and 146 s for a 320-row pool holding
    one cyclic pair. ``n`` is not exotic — ``_recall_state`` reads a pool of
    ``max(limit * 3, 30)``, so ``limit=100`` is 300 rows — and #3834 pins a 10 s
    wait bound, so the cost IS the defect. The chain also has to come out fully
    resolved, not merely fast.
    """
    n = 300
    rows = [_row(f"pt_c{i:03d}", float(n - i),
                 status="superseded", outdated=True,
                 superseded_by={"id": f"pt_c{i + 1:03d}",
                                "content_snippet": "…", "created_at": f"t{i}"})
            for i in range(n - 1)]
    rows.append(_row(f"pt_c{n - 1:03d}", 1.0))
    started = time.perf_counter()
    out = _ids(StateRanker().rerank(rows))
    elapsed = time.perf_counter() - started
    assert out == [f"pt_c{i:03d}" for i in reversed(range(n))], out[:5]
    assert elapsed < 10.0, (
        f"a {n}-row supersession chain took {elapsed:.1f}s — the #3834 wait "
        "bound is 10 s, and this shape used to spend it in a re-index per move")


def test_the_evidence_probe_lands_on_the_row_it_names_not_a_quote_of_it():
    """The probe's verdict must name the claim it is about, not a row quoting it.

    PR #14737's final review (P3): ``probe.py``'s ``landed()`` returned the
    FIRST row containing the needle, and on this corpus the doc-01 stale claim
    ("ColdPath Logistics holds a validated cold-chain certificate") is quoted
    verbatim by a live doc-02 licence row. So ``verdict.stale_in_currency``
    named a row that was neither stale nor superseded — a wrong-row instrument,
    not a wrong number (no published figure quoted it). The fix matches on the
    needle AND the row's own source, so this test pins both halves: the doc-01
    row is found, and the earlier doc-02 quote of the same phrase is not.

    ``landed`` is imported from the evidence script itself — the artifact under
    measurement, not a copy of it — so a future edit that drops the source arm
    reds here.
    """
    import importlib.util
    from pathlib import Path

    probe_path = (Path(__file__).resolve().parent.parent
                  / "docs/evidence/14721-superseded-ranking/probe.py")
    spec = importlib.util.spec_from_file_location("_probe_14721", probe_path)
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)

    rows = [
        {"rank": 1, "source": "doc-02",
         "content": "The wholesale licence forbids subcontracting the delivery "
                    "of chilled goods to a partner that does not hold a validated "
                    "cold-chain certificate",
         "status": "live", "superseded_by": None},
        {"rank": 2, "source": "doc-01",
         "content": "ColdPath Logistics holds a validated cold-chain certificate",
         "status": "superseded", "superseded_by": {"id": "pt_succ"}},
    ]
    hit = probe.landed(rows, *probe.STALE_EXPECT)
    assert hit["rank"] == 2, (
        f"landed() reported rank {hit['rank']} — the needle-only match takes the "
        "doc-02 licence row that merely quotes the phrase")
    assert hit["source"] == "doc-01"
    assert hit["status"] == "superseded"

    # A needle-only expectation (source=None) keeps the old behaviour, so the
    # two-argument form is an opt-in rather than a silent contract change.
    assert probe.landed(rows, probe.STALE_EXPECT[0])["rank"] == 1
    # And an absent pair is reported absent, never as the nearest neighbour.
    assert probe.landed(rows, "validated cold-chain certificate", "doc-99")["rank"] is None

    # ⛔ The EXTRACTION is pinned too, not only the matcher. `landed` can only
    # discriminate on a source that `_brief` actually captures, and dropping
    # that one line made every verdict field `null` on a real run while the
    # assertions above stayed green (measured by mutating a copy). So the
    # brief's `source` key is asserted against a raw MCP row shape.
    brief = probe._brief({"results": [
        {"id": "pt_stale", "sessionId": "doc-01",
         "content": "ColdPath Logistics holds a validated cold-chain certificate"}]})
    for row in brief["rank_order"]:
        assert row["source"] == "doc-01", (
            "_brief dropped the row's sessionId — `landed`'s source arm would "
            f"then see None and every verdict field would be null (row {row!r})")
    assert probe.landed(brief["rank_order"], *probe.STALE_EXPECT)["rank"] == 1


# ─── #15076 — the same ORDER, at O(n) instead of O(n²) in PAGE WIDTH ──────────
#
# The placement used to re-derive the id list and scan it positionally on every
# move (three `list.index` calls per row), so the widest REACHABLE page —
# `_recall_state` reads `max(limit * 3, 30)` with `limit <= 10000` (`sdk.py`),
# i.e. 30 000 rows — spent 160.96 s on a single chain against #3834's 10 s wait
# bound. It now walks a doubly linked list over the row indices and compares
# integer ORDER TAGS, with the page edge tracked as a ROW. These tests pin three
# different things, and the difference matters:
#
#   * the ORDER is unchanged — a differential against the shipped body, kept
#     here verbatim, because the production function can no longer be its own
#     comparison target;
#   * the two defects that are ORDER-SILENT are still caught: a tail insertion
#     that reads `tag[-1]` instead of adding SPACE, and a build that ignores the
#     gap-exhaustion signal. Measured in a mutated copy: the relabel-ignoring
#     build keeps the SAME order on all 20 000 generated pages (0 mismatches)
#     and the tail-branch mutant keeps it too (0 order mismatches over 2 000
#     pages) — but the tail mutant raises on ~19% of those pages, because the
#     exhausted retry trips a fail-closed guard. So no ORDER assertion pins
#     either defect reliably; they are pinned by direct unit pins and by a
#     relabel CALL COUNT, and that is deliberate;
#   * the COST is gone at the width where it was spent — by wall clock at
#     30 000 rows, and deterministically by two work bounds that no faster
#     machine can satisfy.

SPACE = 1 << 64
RANDOM_SEED = 20261203
RANDOM_PAGES = 20_000


def _reference_placement(ann: list[dict], *, page_limit: int | None = None) -> list[dict]:
    """The SHIPPED body verbatim (``tortoise/ranking.py`` at 6da99c4b8).

    Kept in the test so the equivalence claim has a fixed authority: the
    production function no longer contains this algorithm, so a differential
    that compared it to itself would be vacuous.
    """
    n = len(ann)
    if n < 2:
        return ann
    ids = [ranking._row_id(r) for r in ann]
    counts: dict[str, int] = {}
    for rid in ids:
        counts[rid] = counts.get(rid, 0) + 1
    where = {rid: i for i, rid in enumerate(ids) if rid and counts[rid] == 1}
    succ_of: list[str | None] = []
    for row, rid in zip(ann, ids, strict=True):
        succ = row.get("superseded_by")
        succ_id = str(succ.get("id")) if isinstance(succ, dict) and succ.get("id") else None
        if (succ_id is None or succ_id == rid
                or rid not in where or succ_id not in where):
            succ_of.append(None)
            continue
        succ_of.append(succ_id)
    depths, in_cycle = ranking._successor_depths(succ_of, where)
    by_depth: dict[int, list[int]] = {}
    for k, d in enumerate(depths):
        if succ_of[k] is not None and k not in in_cycle:
            by_depth.setdefault(d, []).append(k)
    if not by_depth:
        return ann
    order = list(ann)
    for depth in sorted(by_depth):
        for k in by_depth[depth]:
            now = [ranking._row_id(r) for r in order]
            here = now.index(ids[k])
            there = now.index(succ_of[k])
            if here > there:
                continue
            if page_limit is not None and there >= page_limit:
                continue
            row = order.pop(here)
            order.insert([ranking._row_id(r) for r in order].index(succ_of[k]) + 1, row)
    return order


def _page(n: int, *, shape: str) -> list[dict]:
    """A page of ``n`` rows in one of the shapes the placement must agree on."""
    rows: list[dict] = []
    if shape == "chain":
        for i in range(n - 1):
            rows.append(_row(f"pt_c{i:04d}", float(n - i), status="superseded",
                             outdated=True,
                             superseded_by={"id": f"pt_c{i + 1:04d}",
                                            "content_snippet": "…",
                                            "created_at": f"t{i}"}))
        rows.append(_row(f"pt_c{n - 1:04d}", 1.0))
        return rows
    if shape == "scattered":
        pairs = n // 2
        for i in range(pairs):
            rows.append(_row(f"pt_a{i:04d}", float(n - i), status="superseded",
                             outdated=True,
                             superseded_by={"id": f"pt_b{i:04d}",
                                            "content_snippet": "…",
                                            "created_at": f"t{i}"}))
            rows.append(_row(f"pt_b{i:04d}", 1.0))
        return rows
    if shape == "fan_in":
        hub = "pt_hub"
        rows = [_row(f"pt_r{i:04d}", float(n - i), status="superseded", outdated=True,
                     superseded_by={"id": hub, "content_snippet": "…",
                                    "created_at": f"t{i}"})
                for i in range(n - 1)]
        rows.insert(n // 2, _row(hub, 1.0))
        return rows
    raise AssertionError(shape)


def _random_page(rng: random.Random) -> tuple[list[dict], int | None]:
    """One adversarial page: chains, cycles, self-naming, absent, dup/empty ids."""
    n = rng.randint(2, 40)
    rows: list[dict] = []
    for i in range(n):
        roll = rng.random()
        if roll < 0.06:
            pid = None
        elif roll < 0.12:
            pid = "dup"
        else:
            pid = f"r{i}"
        row: dict = {"content": f"row {i}"}
        if pid is not None:
            row["id"] = pid
        rows.append(row)
    ids = [str(r.get("id") or "") for r in rows]
    shape = rng.random()
    for i, row in enumerate(rows):
        if not ids[i] or rng.random() < 0.30:
            continue                              # terminal row
        if shape < 0.25:
            target = ids[i + 1] if i + 1 < n and ids[i + 1] else None
        elif shape < 0.40:
            target = ids[(i + 1) % n] if ids[(i + 1) % n] else None
        elif shape < 0.50:
            target = ids[i]                        # names ITSELF
        elif shape < 0.60:
            target = "absent"
        else:
            target = rng.choice(ids) or None
        if target is None:
            continue
        roll = rng.random()
        if roll < 0.04:
            row["superseded_by"] = None           # carrier present but empty
        elif roll < 0.07:
            row["superseded_by"] = {}             # carrier with no id
        else:
            row["superseded_by"] = {"id": target, "content_snippet": "…"}
    roll = rng.random()
    page_limit = None if roll < 0.45 else rng.randint(-1, n + 1)
    return rows, page_limit


def test_the_new_placement_is_order_identical_on_random_pages():
    """R1: the replacement produces the SAME sequence on every page shape.

    The generator is fixed rather than sampled loosely — constant seed, `n`
    capped at 40 (the authority is the shipped `O(n²)` loop), and a page-count
    FLOOR asserted below — so a shrunken generator reds instead of quietly
    weakening the only mechanical proof of order-equivalence.
    """
    rng = random.Random(RANDOM_SEED)
    pages = 0
    with_page_limit = 0
    at_the_edge = 0
    beyond_the_edge = 0
    for _ in range(RANDOM_PAGES):
        rows, page_limit = _random_page(rng)
        if page_limit is not None:
            with_page_limit += 1
            if page_limit == len(rows):
                at_the_edge += 1
            elif page_limit > len(rows):
                beyond_the_edge += 1
        want = [r["content"] for r in
                _reference_placement([dict(r) for r in rows], page_limit=page_limit)]
        got = [r["content"] for r in
               ranking._superseded_below_successor([dict(r) for r in rows],
                                                   page_limit=page_limit)]
        assert got == want, (page_limit, want, got)
        pages += 1
    # An ABSOLUTE floor, deliberately NOT `pages >= RANDOM_PAGES`: the loop runs exactly
    # `RANDOM_PAGES` times, so comparing the counter against the constant it iterates
    # could never fail and would not notice that constant being LOWERED — an inert
    # assertion standing where this docstring promises a gate. A literal cannot be
    # satisfied by shrinking the generator (#15107 review, P2).
    assert pages >= 20_000, pages
    assert with_page_limit > 1000, with_page_limit
    # The two `page_limit` cases the first design got WRONG must be generated,
    # not assumed: a sentinel at the edge mismatched only when a page was cut.
    assert at_the_edge > 100, at_the_edge
    assert beyond_the_edge > 50, beyond_the_edge


def _tag_between_spy(real, seen: list, entered: list, at_tail: list, label: str):
    """A passthrough around `_tag_between` that records the LIVE tag list.

    Defined outside the loop that installs it: a closure built inside the loop
    closes over the loop variables, which `ruff` (B023) reads as late binding.
    `label` is a PARAMETER for the same reason — read from the failure message
    below, it would otherwise be an unbound loop name.

    ⛔ THE TAIL BRANCH IS GRADED HERE, AT THE CALL THAT TAKES IT — and the
    final key set CANNOT do this job. The tail cause is TRANSIENT: `tag[-1]`
    equals `tag[s]`, the duplicate trips the next bisection into that slot
    (which answers `None`), `_relabel_tags` re-spaces the list, and the
    collision is erased — so a final-state uniqueness check stays GREEN under a
    literal `return tag[-1]` mutant (measured on THIS fixture at hub_at = n - 1:
    the final-set check passes; only the assertion below reds). Grading it here
    also makes the message name the branch that actually produced the value,
    instead of sending the next debugger at code the fixture never entered.
    """

    def spy(tag: list[int], s: int, nx: int) -> int | None:
        seen.append(tag)
        entered.append(1)
        if nx == -1:
            at_tail.append(1)
        new = real(tag, s, nx)
        if nx == -1:
            # `tag[-1]` answers `tag[s]` (a duplicate) and a skipped tail branch
            # answers `None`; both fail HERE and nowhere else.
            assert new is not None and new > tag[s], (
                f"a tail insertion ({label}) answered {new!r} for tag[s] = "
                f"{tag[s]}, not tag[s] + SPACE — reading tag[-1] re-uses the "
                "LAST row's key, and None means the tail branch was exhausted "
                "instead of taken")
        return new

    return spy


def test_a_fan_in_page_can_never_hand_two_rows_the_same_order_key():
    """R4: the tail branch and the relabel response, at page level.

    A row inserted AFTER the list tail must take `tag[s] + SPACE`; reading
    `tag[-1]` there silently re-uses the LAST row's key. Measured on a mutated
    copy, that defect changes NO order (0 mismatches over 2 000 generated
    pages) — it raises instead on ~19% of them, when the exhausted retry trips
    the fail-closed guard. So the differential above cannot be relied on to pin
    it; the two checks below can, and each is placed where it can SEE its cause:

      * the TAIL branch is checked AT THE CALL THAT TAKES IT (`nx == -1`, in
        `_tag_between_spy`): the key it returns must be strictly greater than
        `tag[s]`. Reading `tag[-1]` returns `tag[s]` itself and an exhausted gap
        returns `None`, so both fail THERE, with a message naming the branch.
        THE FINAL KEY SET CANNOT PIN THIS: the tail duplicate is TRANSIENT —
        `_relabel_tags` re-spaces the list and erases the collision — so a
        literal `return tag[-1]` mutant leaves the final-set check GREEN
        (measured on this fixture).
      * the RELABEL response is checked on the FINAL key set: neutralising it
        emits a duplicate key that survives to the end.

    ⛔ WHY NOT CHECK GLOBAL UNIQUENESS AT EVERY INSTANT — it is a FALSE RED on
    correct code, measured then reverted: a row being moved is UNLINKED before
    it is re-tagged, so while `_relabel_tags` re-spaces the list that row still
    holds its stale key and can collide with a node the relabel re-spaced onto
    it (measured: duplicate at indices 35/64 after 65 placements on the
    unmutated code, gone by the next call). The transient is legitimate; the
    invariant is "unique once the placement COMPLETES", which is what the final
    check reads.

    ⛔ The fixture is PARAMETERISED over the successor's position, because with
    the successor mid-page the tail branch is NEVER REACHED (measured: 0 of 101
    `_tag_between` calls) — a mid-page-only fixture would leave this pin
    vacuous for the very defect its name is about, and the plan's Task 2
    requires BOTH positions. Each arm that reaches the tail RECORDS it, and the
    assertion is made AFTER the loop over that accumulation — never inside the
    arm it guards, where removing the arm would remove the assertion too.

    The keys are read through a passthrough around `_tag_between`, which is
    handed the LIVE tag list; the object survives the call, so its contents are
    the final keys. (The relabel-path twin is pinned by the call count in the
    next test, and the relabel's OWN effect by the unit pin after it.)
    """
    n = 200
    # Accumulated ACROSS both arms and asserted after the loop: an `assert
    # at_tail` nested inside `if hub_at == n - 1:` is removed TOGETHER with the
    # arm it guards, so `for hub_at in (n // 2,)` — the edit that reverts the P2
    # fix — left the suite GREEN (#15109 review F2). Accumulating here reds on
    # that edit whichever order the arms are listed in.
    tail_entered: list[int] = []
    for hub_at in (n // 2, n - 1):
        rows = [r for r in _page(n, shape="fan_in") if r["id"] != "pt_hub"]
        rows.insert(hub_at, _row("pt_hub", 1.0))
        assert next(i for i, r in enumerate(rows) if r["id"] == "pt_hub") == hub_at
        real = ranking._tag_between
        seen: list[list[int]] = []
        entered: list[int] = []
        at_tail: list[int] = []
        ranking._tag_between = _tag_between_spy(real, seen, entered, at_tail, hub_at)
        try:
            out = ranking._superseded_below_successor([dict(r) for r in rows])
        finally:
            ranking._tag_between = real
        tail_entered.extend(at_tail)
        assert entered, "the placement never called _tag_between — nothing was pinned"
        assert len(out) == n and {r["id"] for r in out} == {r["id"] for r in rows}
        assert [r["content"] for r in out] == [
            r["content"] for r in _reference_placement([dict(r) for r in rows])]
        keys = seen[-1]
        assert len(keys) == n, keys
        assert len(set(keys)) == n, (
            f"two rows share an order key with the successor at {hub_at} — the "
            "final key set is unique only if the gap-exhaustion signal reaches "
            "`_relabel_tags` (measured: an ARRAY-order relabel is what reds THIS "
            "check), so a duplicate here means that signal was ignored rather "
            "than acted on. The TAIL branch is graded at its own call, above. "
            f"Duplicates: {sorted(k for k in set(keys) if keys.count(k) > 1)}")
    assert tail_entered, (
        "the tail branch was never entered on any arm — with the successor LAST "
        "it must be, so a fixture or arm that stopped covering it would "
        "otherwise leave this pin vacuous for the very defect it names")



def test_the_relabel_branch_is_entered_when_a_gap_closes():
    """R4: ignoring the gap-exhaustion signal is ORDER-SILENT, so count calls.

    `_tag_between` returns `None` when the midpoint equals `tag[s]`; the loop
    must then call `_relabel_tags` and retry. A build that ignores the signal
    and emits a duplicate key anyway produces the SAME order on 60 000 random
    pages AND on the 200- and 30 000-row fan-in pages (measured), so the
    differential cannot see it. The call count can: nothing but that branch
    increments it.
    """
    n = 200
    real = ranking._relabel_tags
    calls: list[int] = []

    def spy(tag: list[int], head: int, nxt: list[int]) -> None:
        calls.append(1)
        real(tag, head, nxt)

    for hub_at, label in ((n // 2, "mid-page"), (n - 1, "as the list tail")):
        rows = [r for r in _page(n, shape="fan_in") if r["id"] != "pt_hub"]
        rows.insert(hub_at, _row("pt_hub", 1.0))
        calls.clear()
        ranking._relabel_tags = spy
        try:
            out = ranking._superseded_below_successor([dict(r) for r in rows])
        finally:
            ranking._relabel_tags = real
        assert len(out) == n
        assert [r["content"] for r in out] == [
            r["content"] for r in _reference_placement([dict(r) for r in rows])]
        assert len(calls) >= 1, (
            f"no relabel with the common successor {label} — the gap-exhaustion "
            "signal was ignored (its effect is order-silent)")


def test_the_tail_branch_adds_space_instead_of_reading_the_last_tag():
    """R4: the unit pin, on a fixture where the MUTANT CANNOT PASS.

    ⛔ The obvious form — `_tag_between(tag, s, -1) > tag[s]` on any fixture —
    does not discriminate: the mutant's `(tag[s] + tag[-1]) // 2` is ALSO
    greater than `tag[s]` whenever `s` is not the last index (asserted below
    with the real numbers). The fixture must therefore put `s` AT the tail, so
    `tag[-1] is tag[s]`, and the pin must be an EQUALITY against `tag[s] +
    SPACE`.
    """
    tag = [0, SPACE, 2 * SPACE]
    s = len(tag) - 1                                # tag[-1] IS tag[s] here
    assert ranking._tag_between(tag, s, -1) == tag[s] + SPACE
    # What the mutant would answer with `s` NOT at the tail, and why the naive
    # form `> tag[s]` would have missed it: it returns exactly the same value
    # the correct branch does, which is trivially `> tag[s]`.
    assert (tag[0] + tag[-1]) // 2 == tag[0] + SPACE == ranking._tag_between(tag, 0, -1)
    assert (tag[0] + tag[-1]) // 2 > tag[0]


def test_the_tag_arithmetic_bisects_and_signals_an_exhausted_gap():
    """The other two branches of `_tag_between`, which the tail pin cannot see."""
    tag = [0, SPACE, 2 * SPACE]
    mid = ranking._tag_between(tag, 0, 2)
    assert mid is not None and tag[0] < mid < tag[2]
    # A gap of 1 cannot be bisected: signal (None), never a duplicate key.
    tight = [0, 1]
    assert ranking._tag_between(tight, 0, 1) is None


def test_the_relabel_re_spaces_in_LIST_order_not_array_order():
    """R4: WHAT the relabel writes — the property a call count cannot see.

    `_relabel_tags` must walk `nxt` from `head`, not the tag array's own order.
    After placements the two orders DIVERGE, and an array-order relabel leaves a
    replaced row ABOVE its own successor on a page where they diverge enough —
    while being invisible to every order assertion when they are close.

    ⛔ Measured states, kept apart on purpose: BEFORE this round's two additions
    the array-order mutant passed every pin (all 23 cases, the mid-page fan-in
    permutation being close to identity: 0 duplicate keys there). At THIS head
    the mutant reds **2** — this pin and the fan-in key pin's hub-LAST arm
    (62 duplicate keys of 200). So this pin is not the only detector, but it is
    the only one that names array-vs-list order directly, and the only one that
    still reds on a fixture where the permutation is nearly identity.
    """
    tag = [0, 0, 0, 0]
    nxt = [3, -1, 0, 1]                     # list order: 2 -> 0 -> 3 -> 1
    ranking._relabel_tags(tag, 2, nxt)
    assert tag == [SPACE, 3 * SPACE, 0, 2 * SPACE], (
        f"relabel wrote {tag} — array order, not list order (the list walks "
        "2 -> 0 -> 3 -> 1, so index 2 takes 0 and index 1 takes 3 * SPACE)")


def test_a_real_valued_page_limit_is_served_like_the_shipped_guard():
    """`page_limit` may be a REAL, and the route is in-process, NOT the MCP door.

    The shipped guard compared a POSITION against `page_limit` (`there >=
    page_limit`), so any real was accepted. `edge` is an INDEX, so a real must
    be normalised with `ceil`, never truncated: for `2.5` the last SERVED
    position is 2. Without that, the tagged loop raised `TypeError: list
    indices must be integers or slices, not float` where the shipped code
    answered.

    ⛔ THE ROUTE IS THE IN-PROCESS ONE, not JSON-RPC: `tortoise_recall`
    annotates `limit: int | None` and `FunctionTool.from_function` validates with
    pydantic, which coerces `2.0` to `2` and REFUSES `2.5` (`int_from_float`).
    Its gate is the `1 … 10000` range check, which admitted `2.5` until this
    branch put `_whole_limit` (`sdk.py`) in front of that door: it now REFUSES a
    non-integral limit, so `_recall_state(limit=2.5)` no longer reaches this
    placement at all — the route whose behaviour this fix changes is a direct
    `StateRanker.rerank(page_limit=…)` caller, and the float-slice crash that
    used to sit ~30 lines later in that read is closed by the same door.
    Defensive on today's call sites, and cheap; the alternative is a crash the
    shipped code did not have.
    """
    rows = _page(6, shape="chain")
    for page_limit in (0.5, 2.0, 2.5, 3.0, 5.5):
        want = [r["content"] for r in
                _reference_placement([dict(r) for r in rows], page_limit=page_limit)]
        got = [r["content"] for r in
               ranking._superseded_below_successor([dict(r) for r in rows],
                                                   page_limit=page_limit)]
        assert got == want, (page_limit, want, got)


def test_an_infinite_page_limit_is_served_like_the_shipped_guard():
    """`±inf` is a real the shipped guard ANSWERED, so it must not raise.

    `math.ceil(inf)` raises `OverflowError` (and `math.ceil(nan)` a `ValueError`),
    so normalising unconditionally is a regression AGAINST `origin/main` in the
    very hunk that set out to accept any real: the shipped guard compares a
    POSITION against the limit, so `inf >= n` served the WHOLE page and
    `-inf <= 0` served NONE. Both arms are pinned against the shipped body, which
    is this file's authority for the equivalence claim — a pin on our own new
    guard would only restate it.

    `nan` is NOT pinned HERE — it has its own pin,
    `test_an_unordered_page_limit_is_refused_rather_than_served`, because it is a
    stated DEVIATION from this file's own
    reference: the shipped body's SINGLE `there >= page_limit` guard falls
    through for `nan` (measured: `_reference_placement(page_limit=nan)` does not
    raise and returns the SAME order as `page_limit=None` — the whole page
    served), so its "whole page" answer is an accident of an unordered
    comparison, not a rule. The pre-#15113 body (#15107's placement, measured at
    `0e99134287d`) raised `TypeError` there instead (`tag[nan]`); `origin/main`
    after #15113 and this branch both raise `ValueError`: an unordered limit is
    REFUSED rather than given a meaning, so
    no pin asserts a *meaning* for it — the separate pin asserts the refusal.
    """
    rows = _page(6, shape="chain")
    for page_limit in (math.inf, -math.inf):
        want = [r["content"] for r in
                _reference_placement([dict(r) for r in rows], page_limit=page_limit)]
        got = [r["content"] for r in
               ranking._superseded_below_successor([dict(r) for r in rows],
                                                   page_limit=page_limit)]
        assert got == want, (page_limit, want, got)


def test_a_page_limit_beyond_float_range_is_served_like_the_shipped_guard():
    """An `int` of ANY magnitude is a limit the shipped guard answered.

    ⛔ THE REGRESSION THIS PINS: a normalisation that converts the limit to a
    float BEFORE comparing it against the page re-opens the `±inf` bug one value
    class over. `math.isinf()`, `math.isfinite()` and `float()` convert through
    `PyFloat_AsDouble`, so `10**400` — a perfectly ordinary `int`, and the
    declared type of `StateRanker.rerank(page_limit=…)` — raises `OverflowError`
    where the PRE-#15113 body's `page_limit >= n` (an int↔int comparison)
    answered (measured at `0e99134287d`, #15107's placement; `origin/main` after
    #15113 carries that `OverflowError`, which is the regression this branch
    closes).

    ⛔ `math.ceil()` IS NOT IN THAT FAMILY, and this docstring said it was in an
    earlier revision — a false statement a reader would act on. Measured
    (Python 3.12):

        math.ceil(10**400)   -> 10**400 as an int, NO error (`int.__ceil__`)
        math.isinf(10**400)  -> OverflowError
        float(10**400)       -> OverflowError

    So a `ceil`-ONLY body does NOT raise here — the round-2 head passed this pin,
    and only the `±inf` pin reded on it. What breaks is `isinf`/`float`, which is
    why a `float()` guard added "to protect `ceil`" is the exact way to
    reintroduce the bug. The lesson is ORDERING (bounds first), not the choice of
    normaliser.

    Pinned against the shipped body (this file's reference), not against our own
    guard — a pin on our own arithmetic would only restate it. The mutant that
    reds this is "convert the limit with `float()`/`isinf()` before comparing the
    bounds" (measured: 1 red, and this is the only pin that catches it).
    """
    rows = _page(6, shape="chain")
    for page_limit in (10**400, -(10**400)):
        want = [r["content"] for r in
                _reference_placement([dict(r) for r in rows], page_limit=page_limit)]
        got = [r["content"] for r in
               ranking._superseded_below_successor([dict(r) for r in rows],
                                                   page_limit=page_limit)]
        assert got == want, (page_limit, want, got)


def test_an_unordered_page_limit_is_refused_rather_than_served():
    """`nan` is REFUSED — a stated deviation, so it needs its own pin.

    The deviation is stated in four places (`tortoise/ranking.py`'s comment, the
    `±inf` pin's docstring above, the plan, and REPORT.md §5) and was enforced by
    NO test: a later refactor that restored "whole page for `nan`" — by
    reordering the guard arms, which is exactly the change
    `test_a_page_limit_beyond_float_range_is_served_like_the_shipped_guard`
    invites — would pass every other test while silently reversing a decision.

    The three behaviours, all measured:
      * `_reference_placement(page_limit=nan)` does NOT raise and returns the SAME
        order as `page_limit=None` — the whole page served. That is an accident of
        an unordered comparison (`there >= nan` is False everywhere), not a rule;
      * the pre-#15113 body (#15107's placement, `0e99134287d`) raised
        `TypeError` from `tag[nan]`;
      * this body raises `ValueError` from `math.ceil(nan)` — and so does
        `origin/main` after #15113, which carries the same `ceil`.
    Refusing is the documented choice; this pin is what makes it a choice rather
    than a drift.
    """
    rows = _page(6, shape="chain")
    with pytest.raises(ValueError):
        ranking._superseded_below_successor([dict(r) for r in rows],
                                            page_limit=math.nan)


def test_the_widest_reachable_pool_resolves_within_the_wait_bound():
    """R3: the perf pin at the WIDTH WHERE THE COST LIVES, not at n = 300.

    `_recall_state` reads a pool of `max(limit * 3, 30)` and `limit <= 10000`,
    so 30 000 rows is reachable and a single chain there spent **160.96 s**
    (16× the #3834 bound) — while the previous pin stopped at 300, where the
    quadratic term is invisible. All three worst shapes are measured, and each
    must come out fully RESOLVED, not merely fast.
    """
    n = 30_000
    for shape in ("chain", "scattered", "fan_in"):
        rows = _page(n, shape=shape)
        started = time.perf_counter()
        out = _ids(StateRanker().rerank([dict(r) for r in rows]))
        elapsed = time.perf_counter() - started
        assert len(out) == n, (shape, len(out))
        assert len(set(out)) == n, (shape, "a row was duplicated or dropped")
        if shape == "chain":
            assert out == [f"pt_c{i:04d}" for i in reversed(range(n))], out[:5]
        else:
            # The hub of a fan-in page is the only row no superseded row may
            # lead, and a scattered pair must keep each successor above its own
            # predecessor — checked through the position map, not by eye.
            pos = {rid: i for i, rid in enumerate(out)}
            for row in rows:
                carrier = row.get("superseded_by")
                if not carrier:
                    continue
                assert pos[carrier["id"]] < pos[row["id"]], (shape, row["id"])
        assert elapsed < 10.0, (
            f"a {n}-row {shape} page took {elapsed:.1f}s — the #3834 wait bound "
            "is 10 s, and this shape used to spend it re-indexing per move")


def test_the_id_spelling_is_derived_once_per_row_not_once_per_move():
    """R3: a deterministic bound, so a fast box cannot hide the quadratic term.

    The shipped loop derives the id list twice per placement — 19 801 calls for
    a 100-row chain. The replacement derives it ONCE, up front, so the bound is
    `3n` with room for the guard work. Asserted AFTER the ordering assertion so
    a vacuous pass is impossible.
    """
    n = 100
    rows = _page(n, shape="chain")
    out = _ids(ranking._superseded_below_successor([dict(r) for r in rows]))
    assert out == [f"pt_c{i:04d}" for i in reversed(range(n))], out[:5]
    real = ranking._row_id
    calls: list[int] = []

    def spy(row: dict) -> str:
        calls.append(1)
        return real(row)

    ranking._row_id = spy
    try:
        ranking._superseded_below_successor([dict(r) for r in rows])
    finally:
        ranking._row_id = real
    assert calls, "no _row_id call was counted — the spy was never reached"
    assert len(calls) <= 3 * n, (
        f"{len(calls)} _row_id calls for {n} rows — the shipped loop made 19 801 "
        "here (two id lists per placement); the bound is 3n")


def test_the_placement_never_scans_the_list_positionally():
    """R3: the structural bound the `_row_id` count alone cannot give.

    The "hoist the re-derivation" variant makes `n` `_row_id` calls (passes
    `3n`) and still spends 22.4 s at 30 000 rows, because it keeps
    `index`/`pop`/`insert` per placement — and on a machine ~2.3× faster than
    the measurement box that would ship green on wall clock alone. So count the
    POSITIONAL calls: the shipped loop makes 995 for a 200-row chain (5.0 per
    placement), the hoist-only variant 1 393 (7.0), the tagged design 0.
    """
    n = 200
    rows = _page(n, shape="chain")
    counts = {"index": 0, "pop": 0, "insert": 0}

    def profiler(frame: object, event: str, arg: object) -> None:
        # ⛔ A bound `list.index` call reports the BOUND METHOD as `arg`, not
        # `list.index` — so an identity set of the descriptors matches NOTHING
        # and the pin passes on the shipped loop (measured: 0 counted of 995
        # actually made). Match on the name plus a list owner instead.
        if event != "c_call":
            return
        name = getattr(arg, "__name__", "")
        if name not in counts:
            return
        owner = getattr(arg, "__self__", None)
        if owner is not None and not isinstance(owner, list):
            return                       # a str/tuple/dict `.index`/.pop: not a page scan
        counts[name] += 1

    sys.setprofile(profiler)
    try:
        out = _ids(ranking._superseded_below_successor([dict(r) for r in rows]))
    finally:
        sys.setprofile(None)
    assert out == [f"pt_c{i:04d}" for i in reversed(range(n))], out[:5]
    assert sum(counts.values()) <= 5, (
        f"{counts} — the placement still locates rows by POSITION; the bound is 5 "
        "watched calls in total for a 200-row chain (shipped: 995)")
