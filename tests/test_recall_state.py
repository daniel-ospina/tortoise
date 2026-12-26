"""Tests for UC1 "state" recall (#898 Wave A) — multiplicative confidence gate.

Unit coverage: StateRanker math (golden-set ordering, centrality weak-boost
bound, multiplicative gate, neutral fallback for uncalibrated points, tunable
a/b/w_c params, contestation never demotes).

Integration coverage (embedded FalkorDBLite): recall_state golden set
(well-supported > low-support > contradicted-flagged), contested surfacing
with counter-evidence, state filter (superseded/deprecated excluded by
default; include_superseded brings them back; retracted always excluded),
object-centric ranking, MCP tortoise_recall mode wiring.

Regression: existing GraphRanker (order_by=graph) and default RRF paths are
unchanged — covered by the existing test_ranking.py / test_search_engine.py
suites (run alongside).
"""
from __future__ import annotations

import os
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tortoise.ranking import (  # noqa: E402, I001, RUF100
    StateRanker,
    DEFAULT_RELEVANCE_EXP, DEFAULT_CONFIDENCE_EXP, DEFAULT_CENTRALITY_WEIGHT,  # noqa: F401
)
from tortoise.sdk import TortoiseSDK  # noqa: E402, RUF100


# ── Unit: StateRanker math (no DB) ─────────────────────────────────────────

def _ranked(results, **kw):
    return {r["id"]: r["recall_ranking"] for r in StateRanker().rerank(results, **kw)}


def test_golden_set_well_supported_outranks_low_support_and_contradicted():
    """Golden set (unit): equally relevant claims separate by epistemic
    confidence — well-supported (posterior 0.923) > low-support (0.667) >
    contradicted (0.5, contested). The contested claim is NOT buried and is
    flagged."""
    results = [
        {"id": "well", "scores": {"rrf": 0.05}, "state_confidence": 12 / 13,
         "state_has_ep": True, "state_degree": 3},
        {"id": "low", "scores": {"rrf": 0.05}, "state_confidence": 2 / 3,
         "state_has_ep": True, "state_degree": 1},
        {"id": "cont", "scores": {"rrf": 0.05}, "state_confidence": 0.5,
         "state_has_ep": True, "state_degree": 2,
         "state_variance": 0.05, "state_contested": True},
    ]
    out = StateRanker().rerank(results)
    ids = [r["id"] for r in out]
    assert ids[0] == "well"
    assert ids.index("low") < ids.index("cont")  # low-support not buried either
    by_id = _ranked(results)
    assert by_id["cont"]["contested"] is True
    assert by_id["well"]["confidence"] > by_id["low"]["confidence"] > by_id["cont"]["confidence"]


def test_contested_never_demotes():
    """Contestation is a FLAG, never a score input: identical confidence +
    relevance → identical final score whether contested or not."""
    ranker = StateRanker()
    clean = ranker.rerank([{"id": "a", "scores": {"rrf": 0.05}, "state_confidence": 0.9,
                            "state_has_ep": True, "state_variance": 0.01, "state_contested": False}])
    flagged = ranker.rerank([{"id": "b", "scores": {"rrf": 0.05}, "state_confidence": 0.9,
                              "state_has_ep": True, "state_variance": 0.05, "state_contested": True}])
    assert clean[0]["recall_ranking"]["final_score"] == flagged[0]["recall_ranking"]["final_score"]
    assert flagged[0]["recall_ranking"]["contested"] is True


def test_centrality_weak_boost_never_outranks_confidence():
    """A high-centrality low-confidence point must NOT outrank a
    higher-confidence point (the whole centrality boost is at most +10% —
    subordinate to the multiplicative confidence term)."""
    out = StateRanker().rerank([
        {"id": "hiconf", "scores": {"rrf": 0.05}, "state_confidence": 0.9,
         "state_has_ep": True, "state_degree": 0},
        {"id": "hicent", "scores": {"rrf": 0.05}, "state_confidence": 0.6,
         "state_has_ep": True, "state_degree": 8},
    ])
    assert out[0]["id"] == "hiconf"
    assert out[0]["recall_ranking"]["final_score"] > out[1]["recall_ranking"]["final_score"]
    # Bound: centrality multiplier never exceeds (1 + w_c).
    assert out[1]["recall_ranking"]["final_score"] <= 0.5 * 0.6 * (1 + DEFAULT_CENTRALITY_WEIGHT) + 1e-9


def test_multiplicative_gate_relevance_alone_cannot_rescue_low_confidence():
    """The gate is multiplicative: top relevance × 0.05 confidence loses to
    mid relevance × 0.9 confidence (an additive ranker would do the reverse)."""
    out = StateRanker().rerank([
        {"id": "rel_top_conf_lo", "scores": {"rrf": 0.06}, "state_confidence": 0.05,
         "state_has_ep": True},
        {"id": "rel_mid_conf_hi", "scores": {"rrf": 0.055}, "state_confidence": 0.9,
         "state_has_ep": True},
        {"id": "rel_bot_conf_hi", "scores": {"rrf": 0.05}, "state_confidence": 0.9,
         "state_has_ep": True},
    ])
    assert out[0]["id"] == "rel_mid_conf_hi"


def test_zero_confidence_hard_suppresses():
    """A zero-confidence claim scores 0 regardless of relevance (multiplicative)."""
    out = StateRanker().rerank([
        {"id": "zero", "scores": {"rrf": 0.06}, "state_confidence": 0.0, "state_has_ep": True},
        {"id": "pos", "scores": {"rrf": 0.055}, "state_confidence": 0.8, "state_has_ep": True},
        {"id": "fill", "scores": {"rrf": 0.05}, "state_confidence": 0.9, "state_has_ep": True},
    ])
    by_id = {r["id"]: r["recall_ranking"] for r in out}
    # Zero confidence → 0.0 even at the TOP relevance (the whole point of
    # the multiplicative gate); a positive-confidence claim outranks it.
    assert by_id["zero"]["relevance_norm"] == 1.0
    assert by_id["zero"]["final_score"] == 0.0
    assert out[0]["id"] == "pos"


def test_uncalibrated_points_are_absent_not_neutral():
    """#11702 (flips this test's pre-#11702 pin): uncalibrated points (no
    persisted α/β, no mirror) have NO belief — ``confidence: None`` +
    ``ep_state: "absent"``, never the neutral 0.5 that was indistinguishable
    from a measured symmetric coin flip. "Absence is not low support" still
    holds: the confidence term does not participate at all (see
    test_11702_absent_belief_state.py), it is simply not a number."""
    out = StateRanker().rerank([{"id": "u", "scores": {"rrf": 0.05}}])
    rr = out[0]["recall_ranking"]
    assert rr["confidence"] is None
    assert rr["confidence_source"] == "absent"
    assert rr["ep_state"] == "absent"


def test_all_equal_degree_gets_no_centrality_boost():
    """All-equal degree → centrality_norm 0.0 (no differentiation → no boost),
    unlike relevance's midpoint convention."""
    out = StateRanker().rerank([
        {"id": "a", "scores": {"rrf": 0.05}, "state_confidence": 0.8, "state_has_ep": True},
        {"id": "b", "scores": {"rrf": 0.05}, "state_confidence": 0.7, "state_has_ep": True},
    ])
    assert out[0]["recall_ranking"]["centrality_norm"] == 0.0
    assert out[0]["recall_ranking"]["final_score"] == out[0]["recall_ranking"]["base_score"]


def test_state_ranker_params_tunable():
    """a/b/w_c are constructor params: confidence_exp=2 stretches the
    confidence gap; centrality_weight=0 removes the boost entirely."""
    results = [
        {"id": "hi", "scores": {"rrf": 0.05}, "state_confidence": 0.9, "state_has_ep": True, "state_degree": 0},
        {"id": "lo", "scores": {"rrf": 0.05}, "state_confidence": 0.5, "state_has_ep": True, "state_degree": 0},
    ]
    plain = StateRanker().rerank(results)
    squared = StateRanker(confidence_exp=2.0).rerank(results)
    ratio_plain = plain[0]["recall_ranking"]["base_score"] / plain[1]["recall_ranking"]["base_score"]
    ratio_squared = squared[0]["recall_ranking"]["base_score"] / squared[1]["recall_ranking"]["base_score"]
    assert ratio_squared > ratio_plain  # 0.9²/0.5² > 0.9/0.5
    # centrality_weight=0 → boost factor exactly 1.0.
    zero_cent = StateRanker(centrality_weight=0.0).rerank([
        {"id": "a", "scores": {"rrf": 0.05}, "state_confidence": 0.8, "state_has_ep": True, "state_degree": 5},
        {"id": "b", "scores": {"rrf": 0.05}, "state_confidence": 0.6, "state_has_ep": True, "state_degree": 0},
    ])
    assert zero_cent[0]["recall_ranking"]["final_score"] == zero_cent[0]["recall_ranking"]["base_score"]


def test_state_ranker_param_validation():
    with pytest.raises(ValueError):
        StateRanker(relevance_exp=0.0)
    with pytest.raises(ValueError):
        StateRanker(confidence_exp=-1.0)
    with pytest.raises(ValueError):
        StateRanker(centrality_weight=1.5)


def test_state_ranker_inputs_not_mutated():
    results = [{"id": "a", "scores": {"rrf": 0.03}, "state_confidence": 0.8, "state_has_ep": True}]
    original = dict(results[0])
    StateRanker().rerank(results)
    assert results[0] == original


# ── Unit: the `limit` door (#15109 review P2 — no DB) ─────────────────────

def _recall_state_container(monkeypatch, rows):
    """A `_recall_state` container with its STORAGE seams stubbed out.

    `TortoiseSDK.__new__` is the container with no constructor run — the posture
    `tests/test_11609_confidence_arms.py` already takes — because the read under
    test is the DOOR and the served-page cut, never persistence. The ranker is
    the real `StateRanker` with no projection: its documented embedded-signal
    contract ranks the seeded row dicts without a graph.
    """
    monkeypatch.setattr(TortoiseSDK, "_get_proj", lambda self: None, raising=True)
    monkeypatch.setattr(
        TortoiseSDK, "_tortoise_fts_query",
        lambda self, *a, **kw: (
            [dict(r) for r in rows] if kw.get("entity_type") == "point" else []),
        raising=True)
    # Written out one by one rather than in a loop: a closure built inside a loop
    # closes over the LOOP VARIABLE (`ruff` B023), so every stub would return the
    # last shape and `_state_arguments`' 2-tuple would arrive as `{}`.
    monkeypatch.setattr(TortoiseSDK, "_state_counter_evidence",
                        lambda self, *a, **kw: {}, raising=True)
    monkeypatch.setattr(TortoiseSDK, "_state_arguments",
                        lambda self, *a, **kw: ({}, {}), raising=True)
    monkeypatch.setattr(TortoiseSDK, "_state_mitigations",
                        lambda self, *a, **kw: {}, raising=True)
    monkeypatch.setattr(TortoiseSDK, "_state_related_objects",
                        lambda self, *a, **kw: {}, raising=True)
    monkeypatch.setattr(TortoiseSDK, "_state_related_points",
                        lambda self, *a, **kw: {}, raising=True)
    return TortoiseSDK.__new__(TortoiseSDK)


def test_a_float_limit_serves_its_page_at_the_recall_state_door(monkeypatch):
    """#15109 review P2: `limit=2.0` must SERVE, not fail the whole read.

    The MCP/JSON door does NOT deliver a float: `tortoise_recall` declares
    `limit: int | None` and FastMCP validates arguments with pydantic, so `2.0` is
    COERCED to `2` and `2.5`/`inf`/`nan` are rejected before the handler runs
    (measured, pydantic 2.x). An earlier revision of this docstring claimed the
    opposite — JSON Schema 2020-12 §4.2.1 admits `2.0` for an `integer`-typed
    property, so "the door sends a float" — and #15109's review FALSIFIED it. What
    matters is unchanged: the `limit < 1 or limit > 10000` gate is a COMPARISON,
    not a coercion, so on a DIRECT PYTHON call (`check_confidence(recall=True,
    limit=2.0)`, a public method) the float survived into three sites that need
    a real int. The last of them, `[...][:limit]`, raises `TypeError: slice
    indices must be integers or None or have an __index__ method`, which aborts
    the read rather than degrading one row: `check_confidence(recall=True,
    limit=2.0)` — a public method — failed exactly there.

    So this asserts the SERVED PAGE, not `page_limit`: the #15076 placement fix
    was correct and still left THIS line failing, one line later.
    """
    rows = [{"id": f"p{i}", "content": f"claim {i}", "scores": {"rrf": 0.05},
             "state_confidence": 0.9 - i * 0.1, "state_has_ep": True,
             "state_degree": 0} for i in range(5)]
    sdk = _recall_state_container(monkeypatch, rows)
    out = sdk._recall_state("anything", limit=2.0)
    assert [r["id"] for r in out] == ["p0", "p1"]


def test_a_non_integral_limit_is_refused_not_truncated(monkeypatch):
    """`limit=2.5` asks for a page of two-and-a-half rows; no rounding of it is
    that page, so the door REFUSES instead of silently serving 2 (truncating)
    or 3 (ceiling). Pinned here because the normalisation is the one place that
    could turn a refusal into a silently wrong page size."""
    rows = [{"id": f"p{i}", "content": f"claim {i}", "scores": {"rrf": 0.05},
             "state_confidence": 0.9, "state_has_ep": True, "state_degree": 0}
            for i in range(5)]
    sdk = _recall_state_container(monkeypatch, rows)
    with pytest.raises(ValueError, match="whole number"):
        sdk._recall_state("anything", limit=2.5)


def test_a_non_integral_limit_is_refused_at_the_recall_gaps_door():
    """`_recall_gaps` has the SAME `[:limit]` cut, so it shares `_whole_limit`.

    No stub container is needed: the door gate runs BEFORE `_get_proj()`, so a
    bare `__new__` container is enough — and that ordering is the point. Before
    the gate, `limit=2.5` fell through to storage and failed there (or, on a
    float that got past `_get_proj`, died as a slice bound).
    """
    sdk = TortoiseSDK.__new__(TortoiseSDK)
    with pytest.raises(ValueError, match="whole number"):
        sdk._recall_gaps(None, kind="statement", limit=2.5)


# ── Unit: #2598 draft honesty (no DB) ──────────────────────────────────────

def test_draft_at_equal_relevance_sorts_after_low_confidence_live():
    """#2598 repro, pinned. At EQUAL relevance a draft's fabricated neutral 0.5
    used to OUTRANK a genuinely measured live claim at 0.29 (0.5 > 0.29) — the
    "neutral-0.5 does NOT sort below contested live claims for free" defect. The
    ordering is now an EXPLICIT status tiebreaker, not a side effect of the
    numbers, so the live row wins whatever the scores say."""
    out = StateRanker().rerank([
        {"id": "draft", "scores": {"rrf": 0.05}, "status": "draft",
         "state_confidence": 0.5, "state_has_ep": False},
        {"id": "live_low", "scores": {"rrf": 0.05}, "status": "live",
         "state_confidence": 2 / 7, "state_has_ep": True},
    ])
    assert [r["id"] for r in out] == ["live_low", "draft"]
    # The demotion is NOT a score effect — the draft's score is still higher.
    by_id = _ranked(out)
    assert by_id["draft"]["final_score"] > by_id["live_low"]["final_score"]


def test_draft_without_measured_belief_renders_uncomputed():
    """#2598 (c): a draft EP has not measured shows NO computed belief —
    ``confidence: None`` + ``confidence_source: "uncomputed"`` + the additive
    ``draft: True`` badge — never the neutral 0.5 that reads as a measurement."""
    out = StateRanker().rerank([
        {"id": "d", "scores": {"rrf": 0.05}, "status": "draft",
         "state_confidence": 0.5, "state_has_ep": False},
    ])
    rr = out[0]["recall_ranking"]
    assert rr["confidence"] is None
    assert rr["confidence_source"] == "uncomputed"
    assert rr["draft"] is True


def test_measured_draft_keeps_its_measured_number():
    """A draft that DOES carry a persisted posterior (demoted after a real EP
    run) keeps the measured number: the number is real, only the STAGING is the
    news. It is still badged and still demoted below live."""
    out = StateRanker().rerank([
        {"id": "d", "scores": {"rrf": 0.05}, "status": "draft",
         "state_confidence": 0.95, "state_has_ep": True},
        {"id": "l", "scores": {"rrf": 0.05}, "status": "live",
         "state_confidence": 0.4, "state_has_ep": True},
    ])
    assert [r["id"] for r in out] == ["l", "d"]
    rr = _ranked(out)["d"]
    assert rr["confidence"] == 0.95
    assert rr["confidence_source"] == "posterior"
    assert rr["draft"] is True


def test_live_rows_render_byte_identically():
    """No live row changes: no ``draft`` key, the same numeric confidence, the
    same source, and the same relative order (live rows keep the stable order
    they had under the pre-#2598 reverse-score sort)."""
    results = [
        {"id": "a", "scores": {"rrf": 0.05}, "state_confidence": 0.8,
         "state_has_ep": True, "state_degree": 1},
        {"id": "b", "scores": {"rrf": 0.05}, "state_confidence": 0.7,
         "state_has_ep": True, "state_degree": 3},
        {"id": "c", "scores": {"rrf": 0.04}, "state_confidence": 0.9,
         "state_has_ep": True, "state_degree": 0},
    ]
    out = StateRanker().rerank(results)
    assert [r["id"] for r in out] == ["a", "b", "c"]
    for r in out:
        assert "draft" not in r["recall_ranking"], r
        assert isinstance(r["recall_ranking"]["confidence"], float)
        assert r["recall_ranking"]["confidence_source"] == "posterior"
    # #11702: an uncalibrated LIVE row is now ABSENT too (the #898 neutral 0.5
    # is superseded for the absence case). It is still not a draft — that
    # badge separates "staged" from "unmeasured".
    live_uncalibrated = StateRanker().rerank([
        {"id": "u", "scores": {"rrf": 0.05}, "status": "live"},
    ])[0]["recall_ranking"]
    assert live_uncalibrated["confidence"] is None
    assert live_uncalibrated["confidence_source"] == "absent"
    assert live_uncalibrated["ep_state"] == "absent"
    assert "draft" not in live_uncalibrated


# ── Integration: embedded FalkorDBLite ─────────────────────────────────────

@pytest.fixture(autouse=True)
def _use_shared_embedded_db(shared_embedded_db):
    pass


def _fresh_sdk():
    db_path = os.path.join(tempfile.mkdtemp(prefix="tortoise_recall_state_"), "test.db")
    sdk = TortoiseSDK(db_path)
    try:  # noqa: SIM105
        _raw(sdk, "MATCH (n) DETACH DELETE n")
    except Exception:
        pass
    return sdk


def _raw(sdk, cypher: str, **params):
    """Run one raw statement (the probe below and the fixtures' own bookkeeping).

    ONE site for every raw write in this file: `surface-guard`'s untyped-receiver
    ratchet counts each `.query(` receiver, and the #14721 page-size test needs a
    raw `CORRECTS` edge (the product door that writes one also decays the old
    row's belief, which would decide that test's order for the wrong reason).
    """
    return sdk._get_proj().g.query(
        cypher, params=params or None, confirm_destructive=True).result_set


def _set_posterior(sdk, pid: str, alpha: float, beta: float):
    """Persist EP posterior params the way compute_confidence does (n.confidence
    = posterior mean α/(α+β); posterior_alpha/beta for variance/contested)."""
    mean = round(alpha / (alpha + beta), 4) if (alpha + beta) > 0 else 0.5
    _raw(sdk, "MATCH (n:Point {id:$id}) SET n.confidence = $c, "
              "n.posterior_alpha = $a, n.posterior_beta = $b",
         id=pid, a=alpha, b=beta, c=mean)


def _build_golden_graph(sdk):
    """(i) well-supported: 2 IMPL operators, posterior 12/1 ≈ 0.923.
    (ii) low-support: 1 IMPL operator, posterior 3/1 = 0.75 (variance
    3/80 ≈ 0.0375 < CONTESTED_VARIANCE_THRESHOLD → NOT contested — a
    weakly-measured claim with no competing evidence must not read as
    disputed).
    (iii) contradicted: 1 IMPL + 1 NAND operator, posterior 2/2 = 0.5
    (variance 0.05 → contested). Evidence sources use pointKind="evidence"
    so the kind="statement" full-scan retrieves ONLY the three claims
    (equally relevant). Returns dict of {role: point_id}."""
    ev = [sdk._create_point("evidence", f"golden evidence source {i}") for i in range(3)]
    well = sdk._create_point("statement", "zephyr launch date is q3 2026")
    low = sdk._create_point("statement", "zephyr launch delayed by supply chain")
    cont = sdk._create_point("statement", "zephyr launch cancelled outright")
    # well-supported: two supporting IMPL operators.
    sdk._create_operator("IMPL", ev[0]["id"], [well["id"]])
    sdk._create_operator("IMPL", ev[1]["id"], [well["id"]])
    # low-support: one IMPL operator.
    sdk._create_operator("IMPL", ev[2]["id"], [low["id"]])
    # contradicted: one IMPL (support) + one NAND (contradiction).
    sdk._create_operator("IMPL", ev[0]["id"], [cont["id"]])
    sdk._create_operator("NAND", ev[1]["id"], [cont["id"]])
    _set_posterior(sdk, well["id"], 12.0, 1.0)
    _set_posterior(sdk, low["id"], 3.0, 1.0)
    _set_posterior(sdk, cont["id"], 2.0, 2.0)
    return {"well": well["id"], "low": low["id"], "cont": cont["id"]}


def test_golden_set_integration():
    """Golden set end-to-end: full-scan retrieval of the three equally-relevant
    claims → multiplicative gate ranks well-supported first, low-support below,
    and the contradicted claim surfaces (not buried) with contested:true."""
    sdk = _fresh_sdk()
    try:
        g = _build_golden_graph(sdk)
        results = sdk._recall_state(kind="statement", limit=10)
        ids = [r["id"] for r in results]
        assert g["well"] in ids and g["low"] in ids and g["cont"] in ids
        assert ids[0] == g["well"]
        assert ids.index(g["low"]) < ids.index(g["cont"])  # low-support above contradicted
        by_id = {r["id"]: r for r in results}
        # Contested surfacing: EXACTLY the contradicted claim is flagged — a
        # weakly-measured low-support claim (no competing evidence) is NOT
        # contested (review ISSUE-2).
        flagged = [pid for pid in ids if by_id[pid]["contested"]]
        assert flagged == [g["cont"]]
        assert by_id[g["cont"]]["ep"]["contested"] is True
        assert by_id[g["low"]]["contested"] is False
        rr = by_id[g["cont"]]["recall_ranking"]
        assert rr["confidence_source"] == "posterior"
        # Well-supported strictly outranks low-support on the gate score.
        assert by_id[g["well"]]["recall_ranking"]["final_score"] > \
               by_id[g["low"]]["recall_ranking"]["final_score"] > \
               by_id[g["cont"]]["recall_ranking"]["final_score"]
    finally:
        sdk.close()


def test_draft_recalled_after_live_uncomputed_end_to_end():
    """#2598 indicator 2, end-to-end on the real graph: an explicit
    ``status="draft"`` Point is RECALLED alongside live Points (never hidden),
    is badged (row ``status`` + ``recall_ranking.draft``), shows "no belief
    computed" (``confidence`` None / ``confidence_source`` "uncomputed") instead
    of a 0.5, and is ranked AFTER every live row even though its own gate score
    is the highest of the three."""
    sdk = _fresh_sdk()
    try:
        live_low = sdk._create_point("statement", "zephyr launch window alpha")
        draft = sdk._create_point("statement", "zephyr launch window beta",
                                 status="draft")
        live_high = sdk._create_point("statement", "zephyr launch window gamma")
        # live_low is measured BELOW the draft's fabricated neutral 0.5; both
        # live claims are MEASURED while the draft is EP-inert. The 10x
        # confidence gap keeps the "not score-driven" assertion below robust to
        # ordinary FTS relevance jitter.
        _set_posterior(sdk, live_low["id"], 1.0, 19.0)   # 0.05
        _set_posterior(sdk, live_high["id"], 14.0, 1.0)  # 0.933

        results = sdk._recall_state("zephyr launch window", kind="statement",
                                   limit=10)
        ids = [r["id"] for r in results]
        by_id = {r["id"]: r for r in results}
        assert set(ids) == {live_low["id"], draft["id"], live_high["id"]}

        # (b) ranked after EVERY live row — a status tiebreaker, not a score
        # coincidence (the draft's own final_score outranks live_low's here, and
        # the draft is still placed below it).
        assert ids[-1] == draft["id"]
        assert by_id[draft["id"]]["recall_ranking"]["final_score"] > \
            by_id[live_low["id"]]["recall_ranking"]["final_score"]

        # (a) visibly badged draft.
        assert by_id[draft["id"]]["status"] == "draft"
        assert by_id[draft["id"]]["recall_ranking"]["draft"] is True

        # (c) no computed belief — never the neutral 0.5.
        draft_rr = by_id[draft["id"]]["recall_ranking"]
        assert draft_rr["confidence"] is None
        assert draft_rr["confidence_source"] == "uncomputed"

        # Live rows are untouched: numeric posterior + no draft badge.
        live_rr = by_id[live_low["id"]]["recall_ranking"]
        assert live_rr["confidence_source"] == "posterior"
        assert live_rr["confidence"] == pytest.approx(0.05, abs=1e-6)
        assert "draft" not in live_rr

        # The min_confidence floor: a POSITIVE floor cannot be met by a row with
        # no measured belief, so the draft drops (and so does the 0.40 live
        # claim); the default 0.0 floor is "no floor" and keeps it recallable.
        assert len(sdk._recall_state("zephyr launch window", kind="statement",
                                    limit=10, min_confidence=0.0)) == 3
        floored = sdk._recall_state("zephyr launch window", kind="statement",
                                  limit=10, min_confidence=0.5)
        assert [r["id"] for r in floored] == [live_high["id"]]
    finally:
        sdk.close()


def test_contested_surfaces_with_counter_evidence():
    """A contradicted claim with significant support is returned with
    contested:true AND the NANDing point attached as counter-evidence — it is
    surfaced, not buried."""
    sdk = _fresh_sdk()
    try:
        g = _build_golden_graph(sdk)
        results = sdk._recall_state(kind="statement", limit=10)
        by_id = {r["id"]: r for r in results}
        cont = by_id[g["cont"]]
        assert cont["contested"] is True
        assert cont.get("counter_evidence"), "counter-evidence must be attached"
        # The NAND operator that contradicts it is present in counter-evidence.
        assert any(ce["is_operator"] for ce in cont["counter_evidence"])
        assert any(ce["content"] or ce["id"] for ce in cont["counter_evidence"])
        # High-contention NAND surfaced too.
        assert any(n["mechanism"] == "NAND" for n in cont.get("nands", []))
        # Arguments (IMPL operators) attached to the well-supported claim.
        assert any(a["mechanism"] == "IMPL" for a in by_id[g["well"]].get("arguments", []))
    finally:
        sdk.close()


def test_state_filter_excludes_superseded_deprecated():
    """UC1 state semantics: superseded/deprecated claims are excluded by
    default; include_superseded=True brings them back. Retracted stays
    excluded either way (#689)."""
    sdk = _fresh_sdk()
    try:
        live = sdk._create_point("statement", "nova engine coolant spec is q3 target")
        superseded = sdk._create_point("statement", "nova engine coolant spec superseded old")
        deprecated = sdk._create_point("statement", "nova engine coolant deprecated old")
        retracted = sdk._create_point("statement", "nova engine coolant retracted old")
        proj = sdk._get_proj()
        proj.g.query("MATCH (n:Point {id:$id}) SET n.status = 'superseded'",
                     params={"id": superseded["id"]})
        proj.g.query("MATCH (n:Point {id:$id}) SET n.status = 'deprecated'",
                     params={"id": deprecated["id"]})
        proj.g.query("MATCH (n:Point {id:$id}) SET n.status = 'retracted'",
                     params={"id": retracted["id"]})

        default_ids = {r["id"] for r in sdk._recall_state(kind="statement", limit=10)}
        assert live["id"] in default_ids
        assert superseded["id"] not in default_ids
        assert deprecated["id"] not in default_ids
        assert retracted["id"] not in default_ids

        include_ids = {r["id"] for r in sdk._recall_state(kind="statement", limit=10,
                                                         include_superseded=True)}
        assert superseded["id"] in include_ids
        assert deprecated["id"] in include_ids
        assert retracted["id"] not in include_ids  # retracted is hard-excluded (#689)
    finally:
        sdk.close()


def test_state_filter_does_not_shrink_pool_behind_superseded():
    """Review P1 (#898): the status filter runs BEFORE pool truncation — when
    superseded claims dominate the top of the retrieval pool, live claims
    ranked behind them must still surface (the state view stays complete)."""
    sdk = _fresh_sdk()
    try:
        proj = sdk._get_proj()
        # 30 superseded high-relevance claims + 5 live claims, same kind.
        superseded_ids = []
        for i in range(30):
            p = sdk._create_point("statement", f"nova engine coolant spec revision {i} old")
            proj.g.query("MATCH (n:Point {id:$id}) SET n.status = 'superseded'",
                         params={"id": p["id"]})
            superseded_ids.append(p["id"])
        live = [sdk._create_point(
            "statement", f"nova engine coolant spec current target {i}")["id"]
            for i in range(5)]
        results = sdk._recall_state(kind="statement", limit=10)
        ids = [r["id"] for r in results]
        # Pool not shrunk by the status filter: ALL 5 live claims surface even
        # though 30 superseded claims dominated the candidate pool.
        assert len(ids) == 5
        assert all(pid in ids for pid in live)
        assert not (set(superseded_ids) & set(ids))
        # include_superseded → superseded claims flow back into the pool.
        inc = sdk._recall_state(kind="statement", limit=10, include_superseded=True)
        assert len(inc) == 10
        assert any(pid in superseded_ids for r in inc for pid in [r["id"]])
    finally:
        sdk.close()


def test_state_read_tells_the_ranker_the_page_size():
    """#14721 (review F2): the SDK's ``page_limit=limit`` is load-bearing.

    Deleting that one keyword at the ranker call leaves every other suite green:
    the page-edge guard in ``_superseded_below_successor`` then becomes
    unreachable from production, and a replaced claim whose successor sits past
    the page edge is dragged out of the page behind it — hiding BOTH rows, which
    is the silent omission the pairwise design exists to avoid. The ranker's own
    page test passes ``page_limit`` itself, so only a read THROUGH the SDK can
    observe the value production actually supplies.
    """
    sdk = _fresh_sdk()
    try:
        old = sdk._create_point("statement", "zephyr coldpath holds a validated certificate")
        fillers = [sdk._create_point("statement", f"zephyr coldpath logistics note {i}")
                   for i in range(6)]
        new = sdk._create_point("statement",
                                "zephyr coldpath does not hold a validated certificate")
        # A raw CORRECTS edge, not `supersede_knowledge`: that door also decays
        # the old row's belief (#2884 A3), which would decide this order for the
        # wrong reason. The edge alone is what builds `superseded_by`.
        _raw(sdk, "MATCH (o:Point {id:$o}), (n:Point {id:$n}) "
                  "CREATE (n)-[:CORRECTS]->(o)", o=old["id"], n=new["id"])
        _set_posterior(sdk, old["id"], 19.0, 1.0)      # rank 0 by confidence
        for i, filler in enumerate(fillers):
            _set_posterior(sdk, filler["id"], 12.0 - i * 0.2, 1.0)
        _set_posterior(sdk, new["id"], 2.0, 1.0)       # last: past a page of 4

        page = sdk._recall_state(kind="statement", limit=4, include_superseded=True)
        ids = [r["id"] for r in page]
        assert len(page) == 4, ids
        assert old["id"] in ids, (
            "the replaced claim was dragged out of the page behind a successor "
            "the page does not serve — the SDK stopped telling the ranker the "
            "page size (`page_limit=limit`)")
        assert new["id"] not in ids

        # …and when the page DOES hold the successor, the constraint applies.
        full = [r["id"] for r in sdk._recall_state(
            kind="statement", limit=8, include_superseded=True)]
        assert full.index(new["id"]) < full.index(old["id"]), full
    finally:
        sdk.close()


def test_a_confidence_floor_cannot_hide_a_superseded_claim_above_its_successor():
    """#14721 (final-review P2): the floor CUT, not just the page, can hide the pair.

    ``page_limit=limit`` is handed to the ranker over the PRE-floor pool, so the
    page-edge guard in ``_superseded_below_successor`` compares the successor's
    POOL index against ``limit``. The served page is cut AFTER ``_passes_floor``
    drops rows, so every dropped row shifts a later row INTO the page: a
    successor sitting past the pool's page edge is skipped by the guard ("its
    replacement will not be served") and then served anyway, leaving the
    replaced claim above it — the exact defect the pairwise constraint exists to
    remove, one confidence floor away.

    The geometry is the measured one: the query terms select the OLD claim and
    the fillers (which fail the floor), while the successor answers none of them
    and therefore scores last in the pool despite passing the floor.
    """
    sdk = _fresh_sdk()
    try:
        old = sdk._create_point(
            "statement", "zebra quantum coldpath holds a validated certificate")
        fillers = [sdk._create_point(
            "statement", f"zebra quantum coldpath logistics note {i}")
            for i in range(6)]
        new = sdk._create_point(
            "statement", "coldpath does not hold a validated certificate")
        _raw(sdk, "MATCH (o:Point {id:$o}), (n:Point {id:$n}) "
                  "CREATE (n)-[:CORRECTS]->(o)", o=old["id"], n=new["id"])
        _set_posterior(sdk, old["id"], 9.0, 1.0)          # conf 0.90 — served
        for filler in fillers:
            _set_posterior(sdk, filler["id"], 9.0, 11.0)  # conf 0.45 — dropped
        _set_posterior(sdk, new["id"], 6.0, 4.0)          # conf 0.60 — served

        page = [r["id"] for r in sdk._recall_state(
            "zebra quantum", kind="statement", limit=4,
            include_superseded=True, min_confidence=0.5)]
        assert old["id"] in page and new["id"] in page, page
        assert page.index(new["id"]) < page.index(old["id"]), (
            "the floor dropped the rows that kept the successor past the page "
            f"edge, so the served page leads with the claim it refutes: {page}")
    finally:
        sdk.close()


def test_mitigation_on_nand_operator_surfaced():
    """Review P2 (#898): a mitigation on the very NAND that contradicts a
    surfaced claim is attached (high-contention NANDs/mitigations context)."""
    sdk = _fresh_sdk()
    try:
        g = _build_golden_graph(sdk)
        # Find the NAND operator attached to the contradicted claim.
        proj = sdk._get_proj()
        rows = proj.g.query(
            "MATCH (op:Point {is_operator:true, op_type:'NAND'})-[r:NAND]->(n:Point {id:$id}) "
            "RETURN op.id",
            params={"id": g["cont"]},
        ).result_set
        assert rows, "golden graph must have a NAND operator on the contradicted claim"
        nand_op_id = rows[0][0]
        sdk._mitigate_operator(nand_op_id, "source credibility disputed", strength=0.3)

        results = sdk._recall_state(kind="statement", limit=10)
        cont = next(r for r in results if r["id"] == g["cont"])
        mit = cont.get("mitigations", [])
        assert mit, "mitigation on the NAND operator must be surfaced"
        assert any(m["operator_id"] == nand_op_id for m in mit)
        assert any("source credibility" in (m.get("content") or "") for m in mit)
    finally:
        sdk.close()


def test_mixed_pool_points_and_objects_ranked_together():
    """Object-centric: a Point and the Object about it compete in ONE ranked
    list when both are retrieved (not just objects alone). Embedded FTS cannot
    retrieve Objects (no TF-IDF fallback), so retrieval is mocked deterministi-
    cally (same pattern as test_suggest_entry_points_with_graph_ranker)."""
    sdk = _fresh_sdk()
    try:
        obj = sdk._create_object("atlas launcher", "product")
        claim = sdk._create_point("statement", "atlas launcher reuses vega avionics")
        _set_posterior(sdk, claim["id"], 8.0, 1.0)  # ≈0.889
        proj = sdk._get_proj()
        proj.create_about_edge(claim["id"], obj["id"], "aboutObject")

        sdk._tortoise_fts_query = lambda q, **kw: (
            [{"id": claim["id"], "content": "atlas launcher reuses vega avionics",
              "point_kind": "statement", "scores": {"rrf": 0.05}}]
            if kw.get("entity_type") == "point"
            else [{"id": obj["id"], "content": "atlas launcher",
                   "point_kind": "product", "scores": {"rrf": 0.05}}]
        )
        results = sdk._recall_state("atlas launcher", limit=10, object_centric=True)
        types = [r.get("entity_type") for r in results]
        assert "object" in types and "point" in types
        obj_res = next(r for r in results if r.get("entity_type") == "object")
        assert obj_res["id"] == obj["id"]
        # Object confidence = mean posterior of its about-Point.
        assert obj_res["recall_ranking"]["confidence"] == pytest.approx(8.0 / 9.0, abs=1e-3)
        # Object surfacing: related points attached.
        rp = {p["id"] for p in obj_res.get("related_points", [])}
        assert claim["id"] in rp
        # Point surfacing: related objects attached.
        pt = next(r for r in results if r.get("entity_type") == "point")
        ro = {o["id"] for o in pt.get("related_objects", [])}
        assert obj["id"] in ro
    finally:
        sdk.close()


def test_min_confidence_floor_applies():
    """min_confidence is an explicit floor orthogonal to the multiplicative
    gate: claims below it are dropped from the state view."""
    sdk = _fresh_sdk()
    try:
        g = _build_golden_graph(sdk)
        results = sdk._recall_state(kind="statement", limit=10, min_confidence=0.6)
        ids = [r["id"] for r in results]
        assert g["well"] in ids and g["low"] in ids  # 0.923, 0.75 ≥ 0.6
        assert g["cont"] not in ids  # 0.5 < 0.6 — dropped
    finally:
        sdk.close()


def test_object_centric_ranking():
    """Objects and the Points about them are ranked together; the object's
    confidence is the mean EP posterior of its about-Points."""
    sdk = _fresh_sdk()
    try:
        obj = sdk._create_object("zephyr", "product")
        p_hi = sdk._create_point("statement", "zephyr supports orbital refueling")
        p_lo = sdk._create_point("statement", "zephyr supports crew rotation")
        _set_posterior(sdk, p_hi["id"], 10.0, 1.0)  # ≈0.909
        _set_posterior(sdk, p_lo["id"], 1.0, 1.0)   # 0.5 neutral-ish
        proj = sdk._get_proj()
        proj.create_about_edge(p_hi["id"], obj["id"], "aboutObject")
        proj.create_about_edge(p_lo["id"], obj["id"], "aboutObject")

        results = sdk._recall_state(kind="product", limit=10, object_centric=True)
        obj_ids = [r["id"] for r in results if r.get("entity_type") == "object"]
        assert obj["id"] in obj_ids
        obj_res = next(r for r in results if r["id"] == obj["id"])
        assert obj_res["entity_type"] == "object"
        # Object confidence = mean posterior of about-points ≈ (0.909+0.5)/2.
        assert obj_res["recall_ranking"]["confidence"] == pytest.approx(
            (10.0 / 11.0 + 0.5) / 2.0, abs=1e-3)
        # Related points attached (object-centric surfacing).
        rp = {p["id"]: p for p in obj_res.get("related_points", [])}
        assert p_hi["id"] in rp and p_lo["id"] in rp
        # object_centric=False → no objects in the pool.
        no_obj = sdk._recall_state(kind="product", limit=10, object_centric=False)
        assert not any(r.get("entity_type") == "object" for r in no_obj)
    finally:
        sdk.close()


def test_recall_state_default_rrf_and_graph_paths_untouched(monkeypatch):
    """Regression anchor: recall_state is a NEW path — the default RRF path
    carries no recall_ranking annotation, and order_by='graph' still works
    (GraphRanker)."""
    # #2573-cached bge guard: the two seed points are ANAGRAMS — the test
    # premises a relevance TIE so persisted EP decides the order (the AC1
    # premise of sibling test_ranking::test_order_by_graph_ranks_high_ep_above_low_ep).
    # Under bge the vector leg scores word order (anagrams embed ~2.5%
    # apart), and min-max normalization over the 2-result set amplifies that
    # into a 1.0/0.0 similarity swing that swamps the EP term. Pin
    # EmbeddingModel.get to None so similarity is a true tie and the test
    # verifies what it claims (same treatment as the oracle tfidf arms).
    from tortoise import embeddings
    monkeypatch.setattr(embeddings.EmbeddingModel, "get", classmethod(
        lambda cls, load_timeout=None: None,
    ))
    sdk = _fresh_sdk()
    try:
        p1 = sdk._create_point("statement", "orca echolocation frequency range unique analysis")
        p2 = sdk._create_point("statement", "orca echolocation unique frequency analysis range")
        _set_posterior(sdk, p1["id"], 9.0, 1.0)
        _set_posterior(sdk, p2["id"], 1.0, 9.0)
        # Default path unchanged: no recall_ranking key, plain RRF order.
        plain = sdk._tortoise_fts_query("orca echolocation", limit=10)
        assert plain, "seeded points must be retrievable by the default path"
        assert "recall_ranking" not in plain[0]
        assert "graph_ranking" not in plain[0]
        # Graph path unchanged: still annotates graph_ranking and ranks by EP.
        graph = sdk._tortoise_fts_query("orca echolocation", limit=10, order_by="graph")
        assert "graph_ranking" in graph[0]
        by_id = {r["id"]: r for r in graph}
        assert by_id[p1["id"]]["graph_ranking"]["final_score"] > \
               by_id[p2["id"]]["graph_ranking"]["final_score"]
    finally:
        sdk.close()


# ── MCP tool wiring (epic #898) ────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _transport_context():
    """MCP tools require an initialized transport mode (#236 auth gate)."""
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


def test_tortoise_recall_mode_state_shape():
    from tortoise.mcp_server import tortoise_recall
    result = tortoise_recall("nova engine", limit=5)
    assert isinstance(result, dict)
    assert result["mode"] == "state"
    assert isinstance(result["results"], list)


def test_tortoise_recall_scaffolds_wave_b_modes():
    """gaps/subgraph landed in Wave B: they route to their real intents now
    (previously scaffolded with a "Wave B" error). state/custom still route."""
    from tortoise import mcp_server as mcp_mod
    from tortoise.mcp_server import tortoise_recall
    sdk = _fresh_sdk()
    orig_sdk = mcp_mod.sdk
    mcp_mod.sdk = sdk
    try:
        _build_golden_graph(sdk)
        # gaps: returns a results list (content assertions live in
        # test_recall_gaps_subgraph.py; here we pin the routing shape).
        r = tortoise_recall(mode="gaps", kind="statement")
        assert r["mode"] == "gaps"
        assert isinstance(r.get("results"), list)
        # subgraph: flat {nodes, edges, stats} shape.
        r = tortoise_recall(mode="subgraph", seed="any-seed", depth=1)
        assert r["mode"] == "subgraph"
        assert "nodes" in r and "edges" in r and "stats" in r
        # Invalid modes still error loudly (never silently fall back to state).
        r = tortoise_recall(mode="nope")
        assert "error" in r
    finally:
        mcp_mod.sdk = orig_sdk
        sdk.close()


def test_tortoise_recall_state_returns_ranked_results():
    """MCP surface end-to-end: tortoise_recall(mode='state') returns the
    golden-set ranking with contested surfacing (module-level SDK swap pattern,
    tests/test_enumeration_surfaces.py:310)."""
    from tortoise import mcp_server as mcp_mod
    from tortoise.mcp_server import tortoise_recall
    sdk = _fresh_sdk()
    orig_sdk = mcp_mod.sdk
    mcp_mod.sdk = sdk
    try:
        g = _build_golden_graph(sdk)
        result = tortoise_recall(kind="statement", limit=10)
        assert result["mode"] == "state"
        ids = [r["id"] for r in result["results"]]
        assert g["well"] in ids and g["low"] in ids and g["cont"] in ids
        assert ids[0] == g["well"]
        cont = next(r for r in result["results"] if r["id"] == g["cont"])
        assert cont["contested"] is True
    finally:
        mcp_mod.sdk = orig_sdk
        sdk.close()
