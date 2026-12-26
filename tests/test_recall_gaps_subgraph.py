"""Tests for UC2 "gaps" recall + UC3 "subgraph" recall (#898 Wave B).

Unit coverage: GapsRanker math (load/support formula, zero-load is not a gap,
high support collapses the score, embedded-signal contract, input immutability,
and the #2598 draft-honesty contract: a draft gap is badged, uncomputed, ranked
after live) and SubgraphExpander validation + empty-seed behavior.

Integration coverage (embedded FalkorDBLite): gaps golden set (a
load-bearing-but-unsourced claim IS returned; a well-supported claim is NOT;
an isolated no-load claim is NOT), the reification rule (operator-less direct
IMPL/NAND edges count as load/support), topic-scoped gaps, subgraph
completeness (seeded topic returns the connected subgraph with nodes + edges,
completeness over precision), depth + completeness=core behavior, seed-by-id
and seed-by-topic resolution.

MCP wiring: tortoise_recall mode routing — state/gaps/subgraph/custom all
route correctly; invalid mode errors; missing seed errors.

Regression: existing recall(mode='state') tests still pass (run
tests/test_recall_state.py alongside) and default RRF/GraphRanker paths are
untouched (tests/test_ranking.py).
"""
from __future__ import annotations

import json
import os
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tortoise.ranking import (  # noqa: E402, I001, RUF100
    GapsRanker, SubgraphExpander,
)
from tortoise.sdk import TortoiseSDK  # noqa: E402, RUF100


# ── Unit: GapsRanker math (no DB) ─────────────────────────────────────────

def _gapped(results, **kw):
    return {r["id"]: r["gaps_ranking"] for r in GapsRanker().rerank(results, **kw)}


def test_gap_formula_load_high_support_low():
    """score = load / (1 + support): a load-bearing unsourced claim scores
    1.0; equal load with support collapses the score; zero load → 0."""
    out = GapsRanker().rerank([
        {"id": "gap", "gaps_outgoing_impl": 1, "gaps_outgoing_nand": 0,
         "gaps_incoming_impl": 0, "gaps_source_count": 0},
        {"id": "supported", "gaps_outgoing_impl": 1, "gaps_incoming_impl": 3,
         "gaps_source_count": 1},
        {"id": "isolated", "gaps_outgoing_impl": 0, "gaps_incoming_impl": 0,
         "gaps_source_count": 0},
        {"id": "heavy", "gaps_outgoing_impl": 3, "gaps_outgoing_nand": 1,
         "gaps_incoming_impl": 0, "gaps_source_count": 0},
    ])
    by_id = {r["id"]: r["gaps_ranking"] for r in out}
    assert by_id["gap"]["score"] == pytest.approx(1.0)
    assert by_id["supported"]["score"] == pytest.approx(1.0 / 5.0)  # 1/(1+4)
    assert by_id["isolated"]["score"] == 0.0       # nothing leans on it
    assert by_id["heavy"]["score"] == pytest.approx(4.0)  # 4/(1+0)
    # Heavy load outranks light load at equal support.
    assert out[0]["id"] == "heavy"


def test_gap_breakdown_fields():
    """Breakdown exposes the decomposed load/support signals, not just the
    aggregate score (transparency for agents deciding what to research)."""
    out = GapsRanker().rerank([
        {"id": "x", "gaps_outgoing_impl": 2, "gaps_outgoing_nand": 1,
         "gaps_incoming_impl": 1, "gaps_incoming_nand": 2,
         "gaps_source_count": 0, "gaps_confidence": 0.9, "gaps_has_ep": True},
    ])
    rr = out[0]["gaps_ranking"]
    assert rr["outgoing_impl"] == 2 and rr["outgoing_nand"] == 1
    assert rr["load"] == 3
    assert rr["incoming_impl"] == 1 and rr["incoming_nand"] == 2
    assert rr["source_count"] == 0
    assert rr["support"] == 1  # incoming IMPL + source — NAND is NOT support
    assert rr["confidence"] == 0.9 and rr["confidence_source"] == "posterior"


def test_incoming_nand_is_never_support():
    """Incoming NAND is contention, not support — a heavily-attacked claim
    still reads as a gap if it is load-bearing with no incoming IMPL/Source."""
    out = GapsRanker().rerank([
        {"id": "attacked", "gaps_outgoing_impl": 1,
         "gaps_incoming_impl": 0, "gaps_incoming_nand": 5,
         "gaps_source_count": 0, "gaps_variance": 0.05,
         "gaps_has_ep": True, "gaps_contested": True},
    ])
    rr = out[0]["gaps_ranking"]
    assert rr["support"] == 0
    assert rr["score"] == 1.0
    assert rr["incoming_nand"] == 5
    assert rr["contested"] is True  # contested surfaced, never hidden


def test_gap_uncalibrated_confidence_absent():
    """#11702 (flips this test's pre-#11702 pin): an uncalibrated claim has NO
    belief — ``confidence`` is ``None`` with ``ep_state: "absent"``, never the
    neutral 0.5 that was indistinguishable from a measured coin flip. The
    STRUCTURE (load vs support) is what makes a gap, and the structural
    ``score`` is untouched by this."""
    out = GapsRanker().rerank([{"id": "u", "gaps_outgoing_impl": 1}])
    rr = out[0]["gaps_ranking"]
    assert rr["confidence"] is None
    assert rr["ep_state"] == "absent"
    assert rr["confidence_source"] == "absent"
    assert rr["score"] == 1.0  # structure, not belief


# ── Unit: #2598 draft honesty on the gaps surface (no DB) ─────────────────


def test_gaps_draft_without_measured_belief_renders_uncomputed():
    """#2598: a DRAFT is EP-inert, so a gaps breakdown must show "no belief
    computed" — never the fabricated neutral 0.5 that reads as a measurement.
    The consumer need not know the status vocabulary: the row carries the
    explicit ``draft: True`` badge."""
    out = GapsRanker().rerank([
        {"id": "d", "status": "draft", "gaps_outgoing_impl": 1},
    ])
    rr = out[0]["gaps_ranking"]
    assert rr["confidence"] is None
    assert rr["confidence_source"] == "uncomputed"
    assert rr["draft"] is True


def test_gaps_measured_draft_keeps_its_measured_number():
    """A draft that DOES carry a persisted posterior (demoted after a real EP
    run) keeps its measured number: the number is real, only the staging is
    the news. It is still badged and still demoted below live."""
    out = GapsRanker().rerank([
        {"id": "d", "status": "draft", "gaps_outgoing_impl": 1,
         "gaps_confidence": 0.75, "gaps_has_ep": True},
    ])
    rr = out[0]["gaps_ranking"]
    assert rr["confidence"] == 0.75
    assert rr["confidence_source"] == "posterior"
    assert rr["draft"] is True


def test_gaps_live_rows_unchanged_by_the_draft_gate():
    """No live row gets a ``draft`` badge. #11702 SUPERSEDES the #898 neutral
    0.5 this test used to pin: an uncalibrated LIVE claim now also reads
    ``confidence: None`` + ``ep_state: "absent"``, because that 0.5 was
    indistinguishable from a measured coin flip. The draft gate itself is
    unchanged — the badge is what separates "staged" from "unmeasured"."""
    out = GapsRanker().rerank([
        {"id": "live", "status": "live", "gaps_outgoing_impl": 1},
    ])
    rr = out[0]["gaps_ranking"]
    assert rr["confidence"] is None
    assert rr["ep_state"] == "absent"
    assert "draft" not in rr


def test_gaps_draft_sorts_after_live_regardless_of_score():
    """#2598 ordering: drafts sort AFTER every live gap by an EXPLICIT status
    tiebreaker. The second assertion pins that this is NOT a score effect —
    the draft's own structural score is the HIGHER of the two."""
    out = GapsRanker().rerank([
        {"id": "draft", "status": "draft", "gaps_outgoing_impl": 3},
        {"id": "live", "status": "live", "gaps_outgoing_impl": 1},
    ])
    assert [r["id"] for r in out] == ["live", "draft"]
    by_id = {r["id"]: r["gaps_ranking"] for r in out}
    assert by_id["draft"]["score"] > by_id["live"]["score"]


def test_gaps_ranker_inputs_not_mutated():
    results = [{"id": "a", "gaps_outgoing_impl": 1, "gaps_incoming_impl": 0}]
    original = dict(results[0])
    GapsRanker().rerank(results)
    assert results[0] == original


def test_subgraph_expander_validation():
    ex = SubgraphExpander(projection=None)
    with pytest.raises(ValueError):
        ex.expand(["x"], depth=0)
    with pytest.raises(ValueError):
        ex.expand(["x"], depth=6)
    with pytest.raises(ValueError):
        ex.expand(["x"], completeness="bogus")
    with pytest.raises(ValueError):
        ex.expand(["x"], max_nodes=5)
    empty = ex.expand([])
    assert empty["nodes"] == [] and empty["edges"] == []
    assert empty["stats"]["node_count"] == 0


# ── Integration: embedded FalkorDBLite ─────────────────────────────────────

@pytest.fixture(autouse=True)
def _use_shared_embedded_db(shared_embedded_db):
    pass


def _fresh_sdk():
    db_path = os.path.join(tempfile.mkdtemp(prefix="tortoise_recall_gaps_"), "test.db")
    sdk = TortoiseSDK(db_path)
    try:  # noqa: SIM105
        sdk._get_proj().g.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
    except Exception:
        pass
    return sdk


def _set_posterior(sdk, pid: str, alpha: float, beta: float):
    mean = round(alpha / (alpha + beta), 4) if (alpha + beta) > 0 else 0.5
    sdk._get_proj().g.query(
        "MATCH (n:Point {id:$id}) SET n.confidence = $c, "
        "n.posterior_alpha = $a, n.posterior_beta = $b",
        params={"id": pid, "a": alpha, "b": beta, "c": mean},
    )


def _link_source(sdk, pid: str, url: str):
    """Attach a Source to a Point via extractedFrom (reification-era graphs
    attach provenance directly, no operator involved)."""
    sdk.register_source(url, "T1")
    sdk._get_proj().g.query(
        "MATCH (n:Point {id:$id}), (s:Source {url:$u}) CREATE (n)-[:extractedFrom]->(s)",
        params={"id": pid, "u": url},
    )


def _build_gaps_golden_graph(sdk):
    """(i) ``gap``: load-bearing (outgoing IMPL to ``other``) but completely
    unsupported — no incoming IMPL, no Source, uncalibrated. A gap.
    (ii) ``well``: equally load-bearing but WELL supported (3 incoming IMPL
    operators + a Source) — not a gap.
    (iii) ``isolated``: no load at all — not a gap (nothing leans on it).
    (iv) ``other``: pure support target — has incoming IMPL but no outgoing
    load — not a gap.
    Returns dict of {role: point_id}."""
    ev = [sdk._create_point("evidence", f"gaps golden evidence {i}") for i in range(3)]
    gap = sdk._create_point("statement", "zephyr q3 launch is load-bearing gap")
    other = sdk._create_point("statement", "zephyr launch derivative requirement")
    well = sdk._create_point("statement", "zephyr supply chain resolved well-supported")
    isolated = sdk._create_point("statement", "nova engine coolant spec is q3 target")
    # gap is load-bearing: it supports `other` (operator-mediated).
    sdk._create_operator("IMPL", gap["id"], [other["id"]])
    # well is equally load-bearing (supports `other` directly via reification
    # rule — operator-less IMPL edge) BUT well-supported: 3 incoming IMPL
    # operators + a Source.
    sdk._get_proj().g.query(
        "MATCH (a:Point {id:$s}), (b:Point {id:$t}) CREATE (a)-[:IMPL]->(b)",
        params={"s": well["id"], "t": other["id"]},
    )
    for e in ev:
        sdk._create_operator("IMPL", e["id"], [well["id"]])
    _link_source(sdk, well["id"], "https://example.com/supply-chain")
    _set_posterior(sdk, well["id"], 10.0, 1.0)
    return {"gap": gap["id"], "well": well["id"],
            "isolated": isolated["id"], "other": other["id"]}


def test_gaps_golden_set_integration():
    """Golden set end-to-end: the load-bearing-but-unsourced claim IS
    returned (and ranks first); the well-supported claim is NOT; the
    no-load claim is NOT; the pure support target is NOT."""
    sdk = _fresh_sdk()
    try:
        g = _build_gaps_golden_graph(sdk)
        results = sdk._recall_gaps(kind="statement", limit=20)
        ids = [r["id"] for r in results]
        assert g["gap"] in ids, "load-bearing unsourced claim must be returned"
        assert g["well"] not in ids, "well-supported claim must NOT be returned"
        assert g["isolated"] not in ids, "no-load claim must NOT be returned"
        assert g["other"] not in ids, "pure support target must NOT be returned"
        assert ids[0] == g["gap"], "the gap ranks first"
        by_id = {r["id"]: r for r in results}
        rr = by_id[g["gap"]]["gaps_ranking"]
        assert rr["load"] == 1 and rr["support"] == 0
        assert rr["score"] == pytest.approx(1.0)
        # #11702: uncalibrated ⇒ absent (no belief), still LIVE not staged.
        assert rr["confidence"] is None
        assert rr["ep_state"] == "absent"
        assert "draft" not in rr  # ...and LIVE, not staged
    finally:
        sdk.close()


def test_gaps_draft_recalled_after_live_uncomputed_end_to_end():
    """#2598 indicator 2 on the gaps surface, end-to-end on the real graph:
    ``recall_gaps`` does NOT exclude drafts, so a DRAFT gap is RECALLED (never
    hidden), badged (row ``status`` + ``gaps_ranking.draft``), shows "no belief
    computed" (``confidence`` None / ``confidence_source`` "uncomputed") instead
    of a 0.5, and is ranked AFTER the live gap even though its own structural
    score is the higher of the two."""
    sdk = _fresh_sdk()
    try:
        other = sdk._create_point("statement", "zephyr launch derivative requirement")
        live_gap = sdk._create_point("statement", "zephyr q3 launch load-bearing live gap")
        draft_gap = sdk._create_point(
            "statement", "zephyr q3 launch load-bearing draft gap", status="draft")
        # live_gap: load 1, support 1 (the draft's operator targets it).
        # draft_gap: load 2, support 0 — it out-SCORES the live gap (2.0 > 0.5).
        sdk._create_operator("IMPL", live_gap["id"], [other["id"]])
        sdk._create_operator("IMPL", draft_gap["id"], [live_gap["id"]])
        sdk._create_operator("IMPL", draft_gap["id"], [other["id"]])

        results = sdk._recall_gaps(kind="statement", limit=20)
        ids = [r["id"] for r in results]
        by_id = {r["id"]: r for r in results}
        assert live_gap["id"] in ids and draft_gap["id"] in ids

        # (b) ranked after every live gap — a status tiebreaker, not a score
        # coincidence (the draft's own score is higher, pinned below).
        assert ids[-1] == draft_gap["id"]
        assert by_id[draft_gap["id"]]["gaps_ranking"]["score"] > \
            by_id[live_gap["id"]]["gaps_ranking"]["score"]

        # (a) visibly badged draft.
        assert by_id[draft_gap["id"]]["status"] == "draft"
        assert by_id[draft_gap["id"]]["gaps_ranking"]["draft"] is True

        # (c) no computed belief — never the neutral 0.5.
        draft_rr = by_id[draft_gap["id"]]["gaps_ranking"]
        assert draft_rr["confidence"] is None
        assert draft_rr["confidence_source"] == "uncomputed"

        # #11702: a live row with no persisted belief is now ALSO absent —
        # `None` + the state NAME, never the fabricated neutral 0.5. The draft
        # badge stays the distinguishing marker ("staged", not "unmeasured").
        live_rr = by_id[live_gap["id"]]["gaps_ranking"]
        assert live_rr["confidence"] is None
        assert live_rr["ep_state"] == "absent"
        assert "draft" not in live_rr
    finally:
        sdk.close()


def test_gaps_reification_rule_direct_edges():
    """Reification rule (ontology v3.5): operator-less IMPL edges count —
    a direct (a)-[:IMPL]->(b) edge is load for a and support for b. The
    golden graph above already exercises this for `well`; this test pins the
    direct-edge path explicitly for a claim whose ONLY load is direct."""
    sdk = _fresh_sdk()
    try:
        proj = sdk._get_proj()
        src = sdk._create_point("statement", "direct source claim")
        dst = sdk._create_point("statement", "direct target claim")
        proj.g.query(
            "MATCH (a:Point {id:$s}), (b:Point {id:$t}) CREATE (a)-[:IMPL]->(b)",
            params={"s": src["id"], "t": dst["id"]},
        )
        results = sdk._recall_gaps(kind="statement", limit=20)
        by_id = {r["id"]: r for r in results}
        assert src["id"] in by_id
        rr = by_id[src["id"]]["gaps_ranking"]
        assert rr["outgoing_impl"] == 1 and rr["load"] == 1
        assert rr["support"] == 0
        # dst has incoming IMPL (support) and no load — NOT a gap.
        assert dst["id"] not in by_id
    finally:
        sdk.close()


def test_gaps_mixed_edges_count_twice():
    """P0 regression: a claim that is BOTH operator-source (idx=0) AND has a
    direct outgoing IMPL edge is load-bearing twice — the cross-product must
    not collapse the two same-type edges into one count."""
    sdk = _fresh_sdk()
    try:
        proj = sdk._get_proj()
        a = sdk._create_point("statement", "mixed load claim")
        c = sdk._create_point("statement", "mixed load target")
        sdk._create_operator("IMPL", a["id"], [c["id"]])          # op idx=0
        proj.g.query(
            "MATCH (x:Point {id:$s}), (y:Point {id:$t}) CREATE (x)-[:IMPL]->(y)",
            params={"s": a["id"], "t": c["id"]},
        )                                                            # direct
        results = sdk._recall_gaps(kind="statement", limit=20)
        rr = next(r for r in results if r["id"] == a["id"])["gaps_ranking"]
        assert rr["outgoing_impl"] == 2 and rr["load"] == 2
        assert rr["score"] == pytest.approx(2.0)
    finally:
        sdk.close()


def test_gaps_direct_nand_incoming_surfaced():
    """P1 regression: a direct (reification) operator-less NAND edge into a
    claim is contention — surfaced as incoming_nand, never support."""
    sdk = _fresh_sdk()
    try:
        proj = sdk._get_proj()
        a = sdk._create_point("statement", "directly attacked claim")
        b = sdk._create_point("statement", "direct attacker")
        c = sdk._create_point("statement", "load target")
        # a is load-bearing (supports c) AND directly NANDed by b.
        proj.g.query(
            "MATCH (x:Point {id:$s}), (y:Point {id:$t}) CREATE (x)-[:IMPL]->(y)",
            params={"s": a["id"], "t": c["id"]},
        )
        proj.g.query(
            "MATCH (x:Point {id:$s}), (y:Point {id:$t}) CREATE (x)-[:NAND]->(y)",
            params={"s": b["id"], "t": a["id"]},
        )
        results = sdk._recall_gaps(kind="statement", limit=20)
        rr = next(r for r in results if r["id"] == a["id"])["gaps_ranking"]
        assert rr["incoming_nand"] == 1
        assert rr["support"] == 0  # NAND never counts as support
    finally:
        sdk.close()


def test_gaps_topic_scope_uses_hybrid_pool():
    """Topic-scoped gaps: retrieval pool scoped by query (mocked
    deterministically, same pattern as test_recall_state's mixed-pool test)
    — operators surfaced by point retrieval are filtered out of the pool."""
    sdk = _fresh_sdk()
    try:
        g = _build_gaps_golden_graph(sdk)
        sdk._tortoise_fts_query = lambda q, **kw: [
            {"id": g["gap"], "content": "zephyr q3 launch is load-bearing gap",
             "point_kind": "statement", "scores": {"rrf": 0.05}},
            {"id": g["well"], "content": "zephyr supply chain resolved well-supported",
             "point_kind": "statement", "scores": {"rrf": 0.05}},
            # An operator sneaking into point retrieval must be filtered out.
            {"id": "op-1", "content": "", "point_kind": "statement",
             "scores": {"rrf": 0.03}},
        ]
        # Operator node so the batch exclusion query can see it.
        op = sdk._get_proj().g.query(
            "CREATE (o:Point {id:'op-1', is_operator:true, op_type:'IMPL'}) RETURN o.id",
        ).result_set
        assert op, "operator fixture must be created"
        results = sdk._recall_gaps("zephyr", kind="statement", limit=20)
        ids = [r["id"] for r in results]
        assert "op-1" not in ids
        assert g["gap"] in ids and g["well"] not in ids
    finally:
        sdk.close()


def test_gaps_requires_pool_definition():
    sdk = _fresh_sdk()
    try:
        with pytest.raises(ValueError):
            sdk._recall_gaps(limit=10)  # no query, no kind
        with pytest.raises(ValueError):
            sdk._recall_gaps(kind="statement", min_load=-1)
        with pytest.raises(ValueError):
            sdk._recall_gaps(kind="statement", max_support=-1)
        with pytest.raises(ValueError):
            sdk._recall_gaps(kind="statement", limit=0)
    finally:
        sdk.close()


def test_gaps_superseded_excluded_by_default():
    sdk = _fresh_sdk()
    try:
        g = _build_gaps_golden_graph(sdk)
        sdk._get_proj().g.query(
            "MATCH (n:Point {id:$id}) SET n.status = 'superseded'",
            params={"id": g["gap"]},
        )
        default_ids = {r["id"] for r in sdk._recall_gaps(kind="statement", limit=20)}
        assert g["gap"] not in default_ids
        inc = {r["id"] for r in sdk._recall_gaps(
            kind="statement", limit=20, include_superseded=True)}
        assert g["gap"] in inc
    finally:
        sdk.close()


# ── Integration: subgraph (UC3) ───────────────────────────────────────────

def _build_subgraph_graph(sdk):
    """A topic cluster + an unrelated island:
    zephyr cluster: claim1 --IMPL--> claim2 (operator-mediated), both
    aboutObject→zephyr, claim1 extractedFrom→source.
    atlas island: claim3 (unrelated — must NOT appear)."""
    c1 = sdk._create_point("statement", "zephyr supports orbital refueling")
    c2 = sdk._create_point("statement", "zephyr supports crew rotation")
    c3 = sdk._create_point("statement", "atlas launcher reuses vega avionics")
    sdk._create_operator("IMPL", c1["id"], [c2["id"]])
    obj = sdk._create_object("zephyr", "product")
    proj = sdk._get_proj()
    proj.create_about_edge(c1["id"], obj["id"], "aboutObject")
    proj.create_about_edge(c2["id"], obj["id"], "aboutObject")
    _link_source(sdk, c1["id"], "https://example.com/zephyr")
    return {"c1": c1["id"], "c2": c2["id"], "c3": c3["id"], "obj": obj["id"]}


def test_subgraph_completeness_over_precision():
    """UC3: seeded topic returns the CONNECTED subgraph (nodes + edges
    between them), completeness-optimized — the unrelated island is absent,
    but every reachable node (claims, operator, object, source) is present
    with its edges."""
    sdk = _fresh_sdk()
    try:
        g = _build_subgraph_graph(sdk)
        res = sdk._recall_subgraph(g["c1"], depth=2, completeness="full")
        node_ids = {n["id"] for n in res["nodes"]}
        assert g["c1"] in node_ids and g["c2"] in node_ids
        assert g["obj"] in node_ids
        assert any(n["type"] == "source" for n in res["nodes"])
        assert g["c3"] not in node_ids, "unrelated claim must not leak in"
        # The operator node is part of the epistemic structure.
        assert any(n.get("is_operator") for n in res["nodes"])
        # Edges: closed over the node set, both endpoints present.
        edge_types = {(e["type"],) for e in res["edges"]}
        assert ("IMPL",) in edge_types
        assert ("aboutObject",) in edge_types
        assert ("extractedFrom",) in edge_types
        node_set = set(node_ids)
        assert all(e["source"] in node_set and e["target"] in node_set
                   for e in res["edges"])
        assert res["stats"]["node_count"] == len(res["nodes"])
        assert res["stats"]["edge_count"] == len(res["edges"])
    finally:
        sdk.close()


def test_subgraph_depth_bounds_expansion():
    """depth controls reach: depth=1 stops at the first-hop neighborhood
    (c2 unreachable — the IMPL is operator-mediated and needs 2 hops)."""
    sdk = _fresh_sdk()
    try:
        g = _build_subgraph_graph(sdk)
        d1 = sdk._recall_subgraph(g["c1"], depth=1)
        ids1 = {n["id"] for n in d1["nodes"]}
        assert g["c2"] not in ids1  # operator-mediated IMPL needs hop 2
        d2 = sdk._recall_subgraph(g["c1"], depth=2)
        ids2 = {n["id"] for n in d2["nodes"]}
        assert g["c2"] in ids2
    finally:
        sdk.close()


def test_subgraph_completeness_core():
    """completeness='core' → epistemic core only (IMPL|NAND edges); about*
    and extractedFrom edges (and their entity nodes) are excluded."""
    sdk = _fresh_sdk()
    try:
        g = _build_subgraph_graph(sdk)
        res = sdk._recall_subgraph(g["c1"], depth=2, completeness="core")
        assert all(e["type"] in ("IMPL", "NAND") for e in res["edges"])
        assert not any(n.get("type") == "object" for n in res["nodes"])
        assert not any(n.get("type") == "source" for n in res["nodes"])
        # c2 still reachable via the operator's IMPL edge.
        assert g["c2"] in {n["id"] for n in res["nodes"]}
    finally:
        sdk.close()


def test_subgraph_seed_by_topic_text():
    """Seed may be a topic TEXT (resolved via retrieval, mocked
    deterministically) — the expansion then pulls in the entities the seed
    points touch."""
    sdk = _fresh_sdk()
    try:
        g = _build_subgraph_graph(sdk)
        sdk._tortoise_fts_query = lambda q, **kw: [
            {"id": g["c1"], "content": "zephyr supports orbital refueling",
             "point_kind": "statement", "scores": {"rrf": 0.05}},
        ]
        res = sdk._recall_subgraph("zephyr orbital refueling", depth=2)
        assert g["c1"] in {n["id"] for n in res["nodes"]}
        assert g["obj"] in {n["id"] for n in res["nodes"]}
        assert res["stats"]["node_count"] >= 3
    finally:
        sdk.close()


def test_subgraph_unresolvable_seed_returns_empty():
    sdk = _fresh_sdk()
    try:
        res = sdk._recall_subgraph("no-such-id-anywhere")
        assert res["nodes"] == [] and res["edges"] == []
        assert res["stats"]["node_count"] == 0
        assert res["stats"]["depth"] == 0
        with pytest.raises(ValueError):
            sdk._recall_subgraph("")
        # Bounds validated even when the seed does not resolve (P2).
        with pytest.raises(ValueError):
            sdk._recall_subgraph("no-such-id-anywhere", depth=6)
        with pytest.raises(ValueError):
            sdk._recall_subgraph("no-such-id-anywhere", completeness="bogus")
        with pytest.raises(ValueError):
            sdk._recall_subgraph("no-such-id-anywhere", max_nodes=5)
    finally:
        sdk.close()


def test_subgraph_max_nodes_truncation():
    """max_nodes bounds the expansion and reports truncated — bounded, not
    exhaustive-until-crash (UC3 completeness with a safety valve)."""
    sdk = _fresh_sdk()
    try:
        proj = sdk._get_proj()  # noqa: F841
        hub = sdk._create_point("statement", "hub claim")
        for i in range(8):
            leaf = sdk._create_point("statement", f"leaf claim {i}")
            sdk._create_operator("IMPL", hub["id"], [leaf["id"]])
        res = sdk._recall_subgraph(hub["id"], depth=2, max_nodes=10)
        assert res["stats"]["truncated"] is True
        assert res["stats"]["node_count"] <= 10
        # A comfortable cap gets everything (hub + 8 leaves + 8 ops).
        res2 = sdk._recall_subgraph(hub["id"], depth=2, max_nodes=50)
        assert res2["stats"]["truncated"] is False
        assert res2["stats"]["node_count"] == 17
    finally:
        sdk.close()


# ── MCP tool wiring (epic #898) ────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _transport_context():
    from tortoise.mcp_auth import (  # noqa: I001
        _current_org_id, _current_org_limits, _transport_mode,
    )
    _transport_mode.set("stdio")
    _current_org_id.set(None)
    _current_org_limits.set(None)
    yield
    _transport_mode.set(None)
    _current_org_id.set(None)
    _current_org_limits.set(None)


def test_tortoise_recall_mode_routing():
    """state/gaps/subgraph/custom route to their intent; invalid mode errors
    with a clear message."""
    from tortoise import mcp_server as mcp_mod
    from tortoise.mcp_server import tortoise_recall
    sdk = _fresh_sdk()
    orig_sdk = mcp_mod.sdk
    mcp_mod.sdk = sdk
    try:
        g = _build_gaps_golden_graph(sdk)
        # state
        r = tortoise_recall(mode="state", kind="statement")
        assert r["mode"] == "state" and isinstance(r["results"], list)
        # gaps
        r = tortoise_recall(mode="gaps", kind="statement")
        assert r["mode"] == "gaps"
        ids = [x["id"] for x in r["results"]]
        assert g["gap"] in ids and g["well"] not in ids
        # subgraph (flat {nodes, edges, stats} shape)
        r = tortoise_recall(mode="subgraph", seed=g["gap"])
        assert r["mode"] == "subgraph"
        assert "nodes" in r and "edges" in r and "stats" in r
        assert g["gap"] in {n["id"] for n in r["nodes"]}
        # custom
        r = tortoise_recall(mode="custom", kind="statement", limit=3)
        assert r["mode"] == "custom" and len(r["results"]) <= 3
        # invalid mode
        r = tortoise_recall(mode="nonsense")
        assert r["mode"] == "nonsense" and "error" in r
        # subgraph without a seed → error dict, not a crash
        r = tortoise_recall(mode="subgraph")
        assert "error" in r
    finally:
        mcp_mod.sdk = orig_sdk
        sdk.close()


def test_tortoise_recall_gaps_defaults_overridable():
    """Per-mode preset defaults are individually overridable (preset +
    override pattern): min_load=2 excludes the single-load claim."""
    from tortoise import mcp_server as mcp_mod
    from tortoise.mcp_server import tortoise_recall
    sdk = _fresh_sdk()
    orig_sdk = mcp_mod.sdk
    mcp_mod.sdk = sdk
    try:
        g = _build_gaps_golden_graph(sdk)
        r = tortoise_recall(mode="gaps", kind="statement", min_load=2)
        ids = [x["id"] for x in r["results"]]
        assert g["gap"] not in ids  # load=1 < min_load=2 override
        # Custom depth override on subgraph.
        r = tortoise_recall(mode="subgraph", seed=g["gap"], depth=1)
        assert r["stats"]["depth"] == 1
        # max_nodes override passes through (P2: subgraph cap overridable).
        r = tortoise_recall(mode="subgraph", seed=g["gap"], max_nodes=50)
        assert "error" not in r
    finally:
        mcp_mod.sdk = orig_sdk
        sdk.close()


def test_tortoise_recall_gaps_preset_limit_is_20():
    """P1 regression: mode='gaps' without an explicit limit must use the
    gaps preset (limit=20), not the state default (10)."""
    from tortoise import mcp_server as mcp_mod
    from tortoise.mcp_server import tortoise_recall
    sdk = _fresh_sdk()
    orig_sdk = mcp_mod.sdk
    mcp_mod.sdk = sdk
    try:
        # 12 load-bearing-unsupported claims (each supports a shared target).
        target = sdk._create_point("statement", "shared load target")
        for i in range(12):
            c = sdk._create_point("statement", f"gap claim {i} unsupported")
            sdk._create_operator("IMPL", c["id"], [target["id"]])
        r = tortoise_recall(mode="gaps", kind="statement")
        assert r["mode"] == "gaps"
        assert len(r["results"]) == 12, "gaps preset must not truncate at 10"
        # Explicit limit override still wins.
        r = tortoise_recall(mode="gaps", kind="statement", limit=5)
        assert len(r["results"]) == 5
    finally:
        mcp_mod.sdk = orig_sdk
        sdk.close()


# ── #15546: the residency ROUTER decides the seed's repair ─────────────────

def test_a_cold_seed_is_repaired_by_the_router_and_the_census_can_see_it(
        monkeypatch, tmp_path):
    """§17.3 through the real door: a seed the CACHE cannot see is the RECORD's.

    ONE behaviour, two consequences, because they are the same decision read at
    two layers:

    * **the answer** — `_recall_subgraph` on a node that is in the record and not
      in the graph returns that node, WITH its content, labelled `faulted-in`
      (it used to return an EMPTY subgraph, which is `"no such node"`);
    * **the measurement** — the door records its own START key, so the census's
      seed hit rate stops reading `n/a` and becomes a number.

    The decision is `residency_router`'s, asserted from both sides: with the
    marker ARMED over a PARTIAL declaration the door fetches, and with the
    marker UNARMED (the default) the very same call is byte-identical to what
    shipped before — no declaration read, no record read, an empty answer.
    """
    from tortoise import read_ledger, record_serve, record_writer
    from tortoise.residency import (
        COVERAGE_COMPLETE,
        COVERAGE_PARTIAL,
        ResidencyDeclaration,
        declare_residency,
    )

    sdk = _fresh_sdk()
    try:
        g = _build_subgraph_graph(sdk)
        cold_key = "p-cold-15546"
        # The seed resolves by NEITHER door the cache has: it is in no graph node
        # (it was demoted) and it is an id, not a phrase, so the topic fallback
        # must not rescue it. Pinned, so the branch under test is the one taken.
        monkeypatch.setattr(sdk, "_tortoise_fts_query", lambda q, **k: [])

        # ── arm 1: the marker is OFF (the default) — nothing changes ────────
        import tortoise.residency as _residency
        with monkeypatch.context() as m:  # scoped: arm 3 must still read it
            m.delenv("TORTOISE_RESIDENCY", raising=False)
            m.setattr(record_serve, "open_record", lambda *a, **k: pytest.fail(
                "unarmed: the record must not be opened"))
            # …and the DECLARATION is not read either: "byte-identical" is a
            # claim about the whole seam, and the record read is only half of
            # it. `_fault_in_seed` imports it at call time, so the patch bites.
            m.setattr(_residency, "read_declaration", lambda *a, **k: pytest.fail(
                "unarmed: nothing is assessed"))
            unarmed = sdk._recall_subgraph(cold_key)
        # The door keeps its pre-#15546 answer EXACTLY: the graph answers, the
        # record is never asked, and no node is labelled from it.
        assert unarmed["nodes"] == [] and unarmed["edges"] == []

        # ── arm 2: ARMED but the cache declares itself COMPLETE ─────────────
        # The fault-in is licensed by the MARKER's verdict, and a complete
        # declaration says "this cache is not a projection, so a miss here is a
        # real absence" (§17.2). That is the boundary #13989's eviction has to
        # keep truthful by re-declaring after a sweep — pinned here so the
        # precondition is visible rather than assumed, and so no later change
        # makes the record answer on a cache that never claimed partiality.
        # ⛔ **AND THE ARM HAS TO REACH THE DECISION TO PROVE IT**: `_fault_in_seed`
        # computes the ROUTE first and then returns `None` at the TENANT guard
        # before the record is OPENED, so with no tenant in scope this arm never
        # reaches the patched `open_record`/`read_node` seams — a future change
        # that routed a COMPLETE declaration to `fetch-record` would leave it
        # green (the answer is `[]` either way). The scope is entered and those
        # seams are made to FAIL if reached, so a `serve` verdict is what the
        # green assertion MEANS.
        monkeypatch.setenv("TORTOISE_RESIDENCY", "1")
        declare_residency(sdk._get_proj().g,
                          ResidencyDeclaration(coverage=COVERAGE_COMPLETE))
        with monkeypatch.context() as m:   # scoped: arm 3 patches the same seams
            m.setattr(record_serve, "open_record", lambda *a, **k: pytest.fail(
                "a COMPLETE declaration must not open the record"))
            m.setattr(record_serve, "read_node", lambda *a, **k: pytest.fail(
                "a COMPLETE declaration must not read the record"))
            with record_writer.use_record_tenant("org1", "g1"):
                complete = sdk._recall_subgraph(cold_key)
        assert complete["nodes"] == [], (
            "a COMPLETE declaration must keep the cache's answer: the router's "
            "`serve` branch, not the record's")

        # ── arm 3: a PARTIAL declaration — the router routes to the record ──
        monkeypatch.setenv("TORTOISE_RESIDENCY", "1")
        declare_residency(sdk._get_proj().g,
                          ResidencyDeclaration(coverage=COVERAGE_PARTIAL))
        opened = []

        class _Cold:
            """The record's answer for one cold Point — a DB seam, not product."""
            closed = False

            def cursor(self, *a, **k):
                raise AssertionError("read_node opens its own cursor")

            def close(self):
                self.closed = True

        real_read_node = record_serve.read_node

        def _read_node(conn, *, org_id, graph_id, label, key):
            if key == cold_key:
                return {"id": cold_key, "content": "the demoted claim's words",
                        "pointKind": "statement"}
            return real_read_node(conn, org_id=org_id, graph_id=graph_id,
                                  label=label, key=key)

        def _open(*a, **k):
            opened.append(1)
            return _Cold()

        monkeypatch.setattr(record_serve, "open_record", _open)
        monkeypatch.setattr(record_serve, "read_node", _read_node)
        record_serve.reset_fallback_counts()
        # The ledger is armed for BOTH arms below, so the cold traversal is
        # recorded as the call it was.
        ledger = tmp_path / "ledger.jsonl"
        monkeypatch.setenv("TORTOISE_READ_LEDGER", "1")
        monkeypatch.setenv("TORTOISE_READ_LEDGER_PATH", str(ledger))
        with record_writer.use_record_tenant("org1", "g1"):
            res = sdk._recall_subgraph(cold_key)

        assert opened, "the router's fetch-record route must reach the record"
        assert len(res["nodes"]) == 1, "a cold seed must not answer an empty map"
        node = res["nodes"][0]
        assert node["id"] == cold_key
        assert node["content"] == "the demoted claim's words"
        assert node["residency"] == "faulted-in"
        assert node["servedFrom"] == "record"
        assert node["fallbackReason"] == "record-not-resident"
        # NOT an escalation: residency outranks sufficiency (§17.3 rule 2), so
        # the route carries no measured verdict and no tier was bought.
        assert res["stats"]["seed_count"] == 1
        assert res["stats"]["residency"] == "faulted-in"
        assert record_serve.fallback_counts() == {"record-not-resident": 1}
        # …and the label is a COMPLETE answer, not the recorded `degraded` term.
        assert "degraded" not in res["stats"].values()

        # ── the census: the door's start key makes the rate a NUMBER ────────
        # What an operator's stock census registers (`--record-stock`), and what a
        # prior SEARCH of the same node records as a read — the two facts the
        # seed question joins on.
        read_ledger.record_stock("Point", g["c1"], path=ledger)
        read_ledger.record_rows("Point", [{"id": g["c1"]}], path=ledger)
        # ⛔ #15702 slice 2 CHANGED THE EXPECTATION HERE, and in the direction the
        # slice is for. `read_ledger.KEY_FIELDS["Source"]` was `url`; it is `id`
        # now, and every Source a door writes CARRIES one — so a served
        # `:Source` row is an ADDRESSABLE read under its own label, not a
        # counted hole. Before this the row was unresolvable against the ledger
        # coordinate by construction. The unresolved-hole class itself is
        # unchanged and still pinned by `tests/test_read_ledger.py`, where the
        # row genuinely lacks its contract key.
        # A RESIDENT seed → a trial. `completeness="full"` on purpose: the answer
        # then spans LABELS (a Point seed reaches its `:Object` and `:Source`),
        # which is the shape the per-row label grouping exists for.
        served = sdk._recall_subgraph(g["c1"], completeness="full")
        assert any(n["type"] == "object" for n in served["nodes"]), (
            "the fixture must serve a mixed-label answer for the assertion "
            "below to have a subject")
        folded = read_ledger.fold(ledger)
        rate = read_ledger.seed_hit_rate(folded)
        assert rate.trials == 1, "the door must record its START key"
        assert rate.rate == 1.0, "the seed hit rate must stop reading n/a"
        # The cold seed is NOT stock (it left the cache) — named as a hole, never
        # counted as a miss (§17.4.6: "not stock" is not "stock but cold").
        assert rate.unstocked == 1
        # ⛔ EVERY ROW UNDER ITS OWN LABEL. `read_ledger.row_key` applies the one
        # label it is handed to every row, so recording the whole batch under the
        # seed's `Point` would write `("Point", <object id>)` — a coordinate no
        # stock line can join — while the `(Object, id)` read that happened goes
        # unrecorded and `f`'s numerator reads short.
        events = [json.loads(line) for line in ledger.read_text().splitlines()]
        reads = {(e.get("label"), e.get("key")) for e in events
                 if e.get("event") == "read"}
        assert ("Object", g["obj"]) in reads, (
            "the :Object node's read must be recorded under `Object`")
        assert ("Point", g["obj"]) not in reads, (
            "the seed's label must not be applied to a row carrying another one")
        # ⛔ AND A SERVED `:Source` ROW IS RECORDED UNDER ITS OWN LABEL AND ITS
        # CONTRACT KEY — `read_ledger.KEY_FIELDS["Source"]` is `id` since #15702
        # slice 2, and every door-written `:Source` carries one. The coordinate
        # must therefore be the node's `id` (not its url, which no longer keys
        # `node_identity`), and it must join: a fabricated coordinate would read
        # as a READ of a key that was not read.
        assert any(label == "Source" for label, _key in reads), (
            "a served `:Source` row is an addressable read, not a silent drop")
        assert all(
            isinstance(_key, str) and _key.startswith("src_")
            for label, _key in reads if label == "Source"), (
            "the Source read must be filed under its canonical `id`")
        # …and the mixed answer is still ONE question: a per-group query event
        # would inflate the mix's denominator.
        queries = [e for e in events if e.get("event") == "query"
                   and e.get("kind") == "traversal"]
        assert [q["seed"] for q in queries] == [cold_key, g["c1"]], (
            "one traversal question per door call, keyed by the real start key")
        # ⛔ AND A FIRST-TOUCH STOCK SEED MUST READ COLD. `fold` answers "was the
        # seed already resident" from the reads ABOVE the query line, and a
        # traversal's seed is always among the rows it served — so recording the
        # rows first would make the seed count ITSELF and report 1.0 for every
        # seeded traversal, which measures nothing. This arm is green only if the
        # question really does precede the served rows.
        fresh = tmp_path / "ledger-fresh.jsonl"
        read_ledger.record_stock("Point", g["c2"], path=fresh)
        monkeypatch.setenv("TORTOISE_READ_LEDGER_PATH", str(fresh))
        sdk._recall_subgraph(g["c2"])
        cold = read_ledger.seed_hit_rate(read_ledger.fold(fresh))
        assert (cold.trials, cold.hot, cold.rate) == (1, 0, 0.0), (
            "a stock seed with no EARLIER read is a MISS, not a hit by "
            "construction")
        # ⛔ AND IT STAYS COLD ON REPEAT. A record-repaired node must not be
        # recorded as a cache READ: the cache could not see it, so counting the
        # repair as a serve would make the SECOND call on the same cold seed read
        # `hot` — the seed rate would then report residency for a node that is
        # provably NOT resident, and `f` would count it as a cache touch.
        twice = tmp_path / "ledger-cold-twice.jsonl"
        read_ledger.record_stock("Point", cold_key, path=twice)
        monkeypatch.setenv("TORTOISE_READ_LEDGER_PATH", str(twice))
        with record_writer.use_record_tenant("org1", "g1"):
            sdk._recall_subgraph(cold_key)
            sdk._recall_subgraph(cold_key)
        repaired = read_ledger.seed_hit_rate(read_ledger.fold(twice))
        assert (repaired.trials, repaired.hot) == (2, 0), (
            "a repaired seed is not RESIDENT: two cold trials are two misses, "
            f"got {repaired.as_dict()}")
        assert ("Point", cold_key) not in {
            (e.get("label"), e.get("key"))
            for e in (json.loads(line)
                      for line in twice.read_text().splitlines())
            if e.get("event") == "read"}, (
            "the record's answer must not be recorded as a cache read")
        # …while the CALL still counts as one traversal that served a node.
        assert [q["returned"] for q in (
            json.loads(line) for line in twice.read_text().splitlines())
            if q.get("event") == "query" and q.get("kind") == "traversal"] \
            == [1, 1], "the mix counts what was served"
    finally:
        sdk.close()


def test_the_seed_query_names_its_labels_as_a_LITERAL():
    """§17.1's write-handle census proves this statement read-only BY READING its
    text through the AST, so a runtime-formatted label list is not cosmetic: an
    f-string with a formatted value resolves to `<unresolved>`, which the census
    counts as a MUTATING write with no declared lane and no inventory entry — a
    change that cannot write reds `tests/test_9124_declared_live_doors`.

    So the five labels are spelled into the statement, `_SUBGRAPH_SEED_LABELS`
    stays the ONE Python-side spelling, and this test pins the LITERAL equal to
    the tuple (and refuses a re-introduced interpolation) so the two cannot
    drift.
    """
    import ast
    import inspect
    import re
    import textwrap

    from tortoise.sdk import _SUBGRAPH_SEED_LABELS, TortoiseSDK

    source = textwrap.dedent(
        inspect.getsource(TortoiseSDK._resolve_subgraph_seed))
    tree = ast.parse(source)
    interpolations = [n for n in ast.walk(tree)
                      if isinstance(n, ast.JoinedStr)]
    assert not interpolations, (
        "the seed query must not interpolate: an f-string resolves to "
        "`<unresolved>` for §17.1's write-handle census")
    literals = [n.value for n in ast.walk(tree)
                if isinstance(n, ast.Constant) and isinstance(n.value, str)
                and "labels(n)[0] IN [" in n.value]
    assert len(literals) == 1, literals
    found = re.search(r"labels\(n\)\[0\] IN \[(.*?)\]", literals[0])
    assert found, literals[0]
    assert tuple(ast.literal_eval("[" + found.group(1) + "]")) == \
        _SUBGRAPH_SEED_LABELS


def test_the_ledger_label_mirror_agrees_with_the_ledgers_own_map():
    """`_ledger_label_for_type` mirrors `read_ledger.label_for_entity_type`
    because the ledger module is not imported when the ledger is off — the
    mirror is only safe while the two agree.
    """
    from tortoise import read_ledger
    from tortoise.sdk import _ledger_label_for_type

    types = sorted(set(read_ledger.KEY_FIELDS)
                   | set(read_ledger.ENTITY_TYPE_TO_LABEL)
                   | {"point", "object", "subject", "event", "source"})
    # ⛔ PER TYPE, not the two IMAGES: a set comparison of the images cannot see
    # the drift the mirror exists to prevent — swapping the two aliases
    # (`document`/`operator`) leaves the image identical, so a `:Source` row
    # would record as `("Point", <url>)` with this pin still green.
    assert {t: _ledger_label_for_type(t) for t in types} == {
        t: read_ledger.label_for_entity_type(t) for t in types}


def test_a_hot_ALTERNATIVE_label_keeps_the_seed_out_of_the_record(monkeypatch):
    """The marker over ALTERNATIVE labels follows the ALTERNATIVE rule.

    A bare seed names one node but not its LABEL, so `_fault_in_seed` marks each
    served label's coordinate and coalesces them. At most ONE of
    `Point:<seed>` / `Object:<seed>` / `Subject:<seed>` can be a projection row,
    so the composite rule ("a miss when ANY leg missed") would read `not-hot` on
    every PARTIAL declaration — including for a seed the declaration covers —
    and fault in from the record a node the cache holds. Fail-safe, but the
    per-key marker it was handed buys nothing. So: hot when ANY leg is hot.
    """
    from tortoise import record_serve, record_writer
    from tortoise.cache_projection import declared_key
    from tortoise.residency import (
        COVERAGE_PARTIAL,
        ResidencyDeclaration,
        declare_residency,
    )

    sdk = _fresh_sdk()
    try:
        g = _build_subgraph_graph(sdk)
        # A node the CACHE cannot see, whose `Point` coordinate the declaration
        # DOES cover — exactly the case the composite rule got wrong.
        cold_key = "p-covered-15546"
        monkeypatch.setattr(sdk, "_tortoise_fts_query", lambda q, **k: [])
        monkeypatch.setenv("TORTOISE_RESIDENCY", "1")
        declare_residency(
            sdk._get_proj().g,
            ResidencyDeclaration(
                coverage=COVERAGE_PARTIAL,
                hot_keys=frozenset({declared_key("Point", cold_key)})))
        opened = []
        monkeypatch.setattr(record_serve, "open_record", lambda *a, **k: (
            opened.append(1) or pytest.fail(
                "the declaration covers this seed's Point coordinate: the "
                "router must answer `serve`, not fetch the record")))
        # ⛔ THE TENANT SCOPE IS PART OF THE SETUP: the route is computed, but
        # `_fault_in_seed` returns `None` at the TENANT guard before the record is
        # OPENED when no record tenant is in scope, so without one this test is
        # green whether the marker said `hot` or `not-hot` — the same
        # non-discriminating shape the arm-2 review finding named one arm over.
        with record_writer.use_record_tenant("org1", "g1"):
            res = sdk._recall_subgraph(cold_key)
        assert res["nodes"] == [], (
            "a covered seed keeps the cache's answer — hot, not repaired")
        assert not opened
        assert g["c1"]  # the fixture is the ordinary one; nothing else needed
    finally:
        sdk.close()
