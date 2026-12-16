"""Black-box behavioral property tests for Tortoise's epistemic engine (P1–P16).

Every test asserts an observable end-to-end property through the real SDK, EP
engine, choice-set writer, ranking scenario, and retrieval (`why`) surfaces —
never internal formulas, private potential functions, or arbitrary constants.

Specification: Epistemic System Desired Properties (P1–P16, approved 2026-12-16).
Tracking issues: #16507, #16525, #15638, #15195, #16506, #12067, #12072.

Run against embedded backend:
    TORTOISE_TEST_CARVE_OUT=1 uv run pytest tests/test_epistemic_properties.py -v
"""
from __future__ import annotations

import pytest

from tortoise.ep import TortoiseEP
from tortoise.sdk import TortoiseSDK
from tortoise.why import assemble_why_blocks, enrich_items

# ── Shared test helpers (real SDK + real EP, zero formula mocks) ──────────


@pytest.fixture()
def sdk(tmp_path):
    events = tmp_path / "events"
    events.mkdir()
    s = TortoiseSDK(
        db_path=str(tmp_path / "epistemic_props.db"),
        event_log_path=str(events / "events.jsonl"),
    )
    yield s
    s.close()


def _claim(sdk: TortoiseSDK, text: str, *, kind: str = "statement",
           status: str | None = None, **kwargs) -> str:
    extra = {"dedup": False, **kwargs}
    if status is not None:
        extra["status"] = status
    return sdk._create_point(kind, text, **extra)["id"]


def _set_prior(sdk: TortoiseSDK, pid: str, alpha: float, beta: float) -> None:
    """Seed an explicit prior (representing external source strength)."""
    sdk._set_point_baseline(pid, alpha, beta)


def _run_all(sdk: TortoiseSDK) -> tuple[dict[str, float], bool]:
    """Run EP over every live operator in the graph; return ({id: conf}, converged)."""
    proj = sdk._get_proj()
    sdk._apply_source_inheritance(recompute_interval=0)
    op_ids = [
        r[0]
        for r in proj.g.ro_query(
            "MATCH (o:Point) WHERE o.is_operator = true "
            "AND (o.status IS NULL OR o.status = 'live') RETURN o.id"
        ).result_set
    ]
    ev = {
        r[0]: (float(r[1]), float(r[2]))
        for r in proj.g.ro_query(
            "MATCH (n) WHERE (n:Point OR n:Object OR n:Subject OR n:Event) "
            "AND n.baseline_set = true AND n.ep_alpha IS NOT NULL "
            "AND n.ep_beta IS NOT NULL "
            "RETURN n.id, n.ep_alpha, n.ep_beta"
        ).result_set
    }
    ep = TortoiseEP(proj, damping=0.5, n_quad=8, max_iter=50, tol=1e-4, evidence=ev)
    if op_ids:
        _iters, converged = ep.run(op_ids, max_hops=None)
    else:
        converged = True
    confs = {}
    for row in proj.g.ro_query(
        "MATCH (n) WHERE (n:Point OR n:Object OR n:Subject OR n:Event) "
        "AND (n.is_operator IS NULL OR n.is_operator = false) "
        "RETURN n.id, n.confidence, n.posterior_alpha, n.posterior_beta, "
        "n.ep_alpha, n.ep_beta"
    ).result_set:
        nid, conf, pa, pb, ea, eb = row
        if conf is not None:
            confs[nid] = float(conf)
        elif pa is not None and pb is not None and (float(pa) + float(pb)) > 0:
            confs[nid] = float(pa) / (float(pa) + float(pb))
        elif ea is not None and eb is not None and (float(ea) + float(eb)) > 0:
            confs[nid] = float(ea) / (float(ea) + float(eb))
        else:
            confs[nid] = 0.5
    return confs, converged


def _prior_mean(sdk: TortoiseSDK, pid: str) -> float:
    """Read a newly created point's starting confidence before any arguments."""
    row = sdk._get_proj().g.ro_query(
        "MATCH (n:Point {id:$id}) "
        "RETURN n.confidence, n.ep_alpha, n.ep_beta",
        params={"id": pid},
    ).result_set[0]
    conf, ea, eb = row
    if ea is not None and eb is not None and (float(ea) + float(eb)) > 0:
        return float(ea) / (float(ea) + float(eb))
    if conf is not None:
        return float(conf)
    return 0.5


# ═══════════════════════════════════════════════════════════════════════════
# 1. STARTING CONFIDENCE (P1–P3)
# ═══════════════════════════════════════════════════════════════════════════


def test_p1_neutral_unsourced_default(sdk):
    """P1: Any claim, entity, decision part, authored claim, or relevance
    modifier with no real :Source starts at exact 50% (no 75% or 52.4%
    exceptions)."""
    stmt = _claim(sdk, "unsourced plain statement")
    authored = _claim(sdk, "unsourced authored statement", credibility="medium")
    option = _claim(sdk, "unsourced option point", kind="option")
    criterion = _claim(sdk, "unsourced criterion point", kind="criterion")
    entity_obj = sdk._create_object("unsourced object entity", objectKind="WorkItem")["id"]

    a = _claim(sdk, "link source")
    b = _claim(sdk, "link target")
    op_id = sdk._create_operator("IMPL", a, [b], direction="->")["id"]
    mit_id = sdk._mitigate_operator(
        op_id, "relevance reason with no source",
        charge="decrease", magnitude="moderate",
    )["id"]

    sdk._apply_source_inheritance(recompute_interval=0)

    for label, pid in [
        ("statement", stmt),
        ("authored(medium)", authored),
        ("option", option),
        ("criterion", criterion),
        ("relevance modifier", mit_id),
    ]:
        start = _prior_mean(sdk, pid)
        assert abs(start - 0.5) < 1e-3, (
            f"P1 violated: unsourced {label} started at {start:.4f} instead of 0.50"
        )

    ent_row = sdk._get_proj().g.ro_query(
        "MATCH (o:Object {id:$id}) RETURN o.confidence, o.ep_alpha, o.ep_beta",
        params={"id": entity_obj},
    ).result_set[0]
    e_conf, e_a, e_b = ent_row
    ent_start = (
        float(e_a) / (float(e_a) + float(e_b))
        if e_a is not None and e_b is not None and (float(e_a) + float(e_b)) > 0
        else (float(e_conf) if e_conf is not None else 0.5)
    )
    assert abs(ent_start - 0.5) < 1e-3, (
        f"P1 violated: unsourced Object entity started at {ent_start:.4f} instead of 0.50"
    )


def test_p2_source_tiers_and_anti_sybil(sdk):
    """P2: Real :Source nodes lift starting confidence strictly above 50% in
    tier order (T4 < T3 < T2 < T1 < T0), and quality beats quantity."""
    tier_claims = {}
    for tier in ("T4", "T3", "T2", "T1", "T0"):
        url = f"https://example.org/source-{tier}"
        sdk._create_source(url, "document", tier=tier)
        tier_claims[tier] = _claim(
            sdk, f"claim backed by {tier}", extractedFrom=url,
        )

    # Anti-Sybil: 50 distinct T4 sources vs 1 T3 source
    sybil_urls = []
    for i in range(50):
        url = f"https://example.org/weak-{i}"
        sdk._create_source(url, "document", tier="T4")
        sybil_urls.append(url)
    sybil_claim = _claim(sdk, "claim backed by 50 T4 sources", extractedFrom=sybil_urls)

    sdk._apply_source_inheritance(recompute_interval=0)

    means = {t: _prior_mean(sdk, pid) for t, pid in tier_claims.items()}
    assert 0.5 < means["T4"] < means["T3"] < means["T2"] < means["T1"] < means["T0"] < 1.0, (
        f"P2 violated: tier ordering broken: {means}"
    )
    sybil_mean = _prior_mean(sdk, sybil_claim)
    assert sybil_mean < means["T3"], (
        f"P2 violated (anti-Sybil): 50x T4 ({sybil_mean:.4f}) beat 1x T3 ({means['T3']:.4f})"
    )


def test_p3_strong_prior_resists_weak_argument(sdk):
    """P3: A gold-sourced claim moves strictly less from one unargued 50%
    attack than an unsourced 50% claim does."""
    gold_claim = _claim(sdk, "gold backed claim")
    _set_prior(sdk, gold_claim, 10.0, 1.0)
    neutral_claim = _claim(sdk, "unsourced claim")
    _set_prior(sdk, neutral_claim, 1.0, 1.0)

    atk_gold = _claim(sdk, "unargued attacker on gold")
    atk_neut = _claim(sdk, "unargued attacker on neutral")
    _set_prior(sdk, atk_gold, 1.0, 1.0)
    _set_prior(sdk, atk_neut, 1.0, 1.0)

    sdk._create_operator("NAND", atk_gold, [gold_claim], direction="->")
    sdk._create_operator("NAND", atk_neut, [neutral_claim], direction="->")

    confs, conv = _run_all(sdk)
    assert conv
    gold_drop = (10.0 / 11.0) - confs[gold_claim]
    neutral_drop = 0.5 - confs[neutral_claim]
    assert gold_drop > 0 and neutral_drop > 0
    assert gold_drop < neutral_drop, (
        f"P3 violated: gold drop ({gold_drop:.4f}) >= neutral drop ({neutral_drop:.4f})"
    )


# ═══════════════════════════════════════════════════════════════════════════
# 2. SUPPORT & ATTACK (P4–P8)
# ═══════════════════════════════════════════════════════════════════════════


def test_p4_exact_symmetric_cancellation(sdk):
    """P4: Equal pro and con arguments cancel cleanly back to the starting
    confidence — for 1 pair, 10 pairs, at 50% prior and at a non-neutral prior."""
    # Case A: 1x 50% pro + 1x 50% con on 50% target
    o1 = _claim(sdk, "option 1-pair")
    p1 = _claim(sdk, "pro 1")
    c1 = _claim(sdk, "con 1")
    for pid in (o1, p1, c1):
        _set_prior(sdk, pid, 1.0, 1.0)
    sdk._create_operator("IMPL", p1, [o1], direction="->")
    sdk._create_operator("NAND", c1, [o1], direction="->")

    # Case B: 10x 91% pro + 10x 91% con on 50% target (catches Beta-EP divergence!)
    o10 = _claim(sdk, "option 10-pairs")
    _set_prior(sdk, o10, 1.0, 1.0)
    for i in range(10):
        pi = _claim(sdk, f"strong pro {i}")
        ci = _claim(sdk, f"strong con {i}")
        _set_prior(sdk, pi, 10.0, 1.0)
        _set_prior(sdk, ci, 10.0, 1.0)
        sdk._create_operator("IMPL", pi, [o10], direction="->")
        sdk._create_operator("NAND", ci, [o10], direction="->")

    # Case C: 1x 91% pro + 1x 91% con on 75% prior target
    o75 = _claim(sdk, "option 75-prior")
    _set_prior(sdk, o75, 3.0, 1.0)
    p75 = _claim(sdk, "pro on 75")
    c75 = _claim(sdk, "con on 75")
    _set_prior(sdk, p75, 10.0, 1.0)
    _set_prior(sdk, c75, 10.0, 1.0)
    sdk._create_operator("IMPL", p75, [o75], direction="->")
    sdk._create_operator("NAND", c75, [o75], direction="->")

    confs, conv = _run_all(sdk)
    assert conv, "P4/P12 violated: EP failed to converge on balanced pro/con pairs"
    assert abs(confs[o1] - 0.5) < 1e-3, f"P4 violated (1 pair @ 50%): got {confs[o1]:.6f}"
    assert abs(confs[o10] - 0.5) < 1e-3, f"P4 violated (10 pairs @ 50%): got {confs[o10]:.6f}"
    assert abs(confs[o75] - 0.75) < 0.01, f"P4 violated (1 pair @ 75%): got {confs[o75]:.6f}"


def test_p5_support_only_lifts_and_disproven_removes_lift(sdk):
    """P5: Any supporter > 0% (including 50%) lifts a 50% target > 50%; stronger
    supporters lift more; a disproven (~0%) supporter contributes ~0 and never
    drags a higher-confidence target below its baseline."""
    # Monotone lift on 50% targets
    t50 = _claim(sdk, "target with 50% supporter")
    t91 = _claim(sdk, "target with 91% supporter")
    s50 = _claim(sdk, "50% supporter")
    s91 = _claim(sdk, "91% supporter")
    _set_prior(sdk, t50, 1.0, 1.0)
    _set_prior(sdk, t91, 1.0, 1.0)
    _set_prior(sdk, s50, 1.0, 1.0)
    _set_prior(sdk, s91, 10.0, 1.0)
    sdk._create_operator("IMPL", s50, [t50], direction="->")
    sdk._create_operator("IMPL", s91, [t91], direction="->")

    # Disproven supporter on a 75% target must NEVER drag it below 75%
    t_high_disproven = _claim(sdk, "75% claim with disproven supporter")
    s_disproven = _claim(sdk, "disproven supporter")
    _set_prior(sdk, t_high_disproven, 3.0, 1.0)
    _set_prior(sdk, s_disproven, 0.1, 10.0)  # ~1% disproven
    sdk._create_operator("IMPL", s_disproven, [t_high_disproven], direction="->")

    # Weak 50% supporter on a 75% target must ALSO never drag it below 75%
    t_high_weak = _claim(sdk, "75% claim with 50% supporter")
    s_weak = _claim(sdk, "50% supporter on 75% target")
    _set_prior(sdk, t_high_weak, 3.0, 1.0)
    _set_prior(sdk, s_weak, 1.0, 1.0)
    sdk._create_operator("IMPL", s_weak, [t_high_weak], direction="->")

    confs, conv = _run_all(sdk)
    assert conv
    assert 0.5 < confs[t50] < confs[t91], (
        f"P5 violated: expected 0.5 < t50 ({confs[t50]:.4f}) < t91 ({confs[t91]:.4f})"
    )
    assert confs[t_high_disproven] >= 0.75 - 1e-3, (
        f"P5 violated: disproven supporter dragged 75% target down to {confs[t_high_disproven]:.4f}"
    )
    assert confs[t_high_disproven] < 0.77, (
        f"P5 violated: disproven (~1%) supporter still gave big lift: {confs[t_high_disproven]:.4f}"
    )
    assert confs[t_high_weak] >= 0.75, (
        f"P5 violated: 50% supporter dragged 75% target down to {confs[t_high_weak]:.4f}"
    )


def test_p6_attack_only_lowers_and_disproven_removes_penalty(sdk):
    """P6: Mirror of P5 — any attacker > 0% lowers target, stronger lowers more,
    disproven (~0%) attacker contributes ~0 and never lifts target."""
    t50 = _claim(sdk, "target with 50% attacker")
    t91 = _claim(sdk, "target with 91% attacker")
    a50 = _claim(sdk, "50% attacker")
    a91 = _claim(sdk, "91% attacker")
    _set_prior(sdk, t50, 1.0, 1.0)
    _set_prior(sdk, t91, 1.0, 1.0)
    _set_prior(sdk, a50, 1.0, 1.0)
    _set_prior(sdk, a91, 10.0, 1.0)
    sdk._create_operator("NAND", a50, [t50], direction="->")
    sdk._create_operator("NAND", a91, [t91], direction="->")

    t_low_disproven = _claim(sdk, "25% claim with disproven attacker")
    a_disproven = _claim(sdk, "disproven attacker")
    _set_prior(sdk, t_low_disproven, 1.0, 3.0)
    _set_prior(sdk, a_disproven, 0.1, 10.0)
    sdk._create_operator("NAND", a_disproven, [t_low_disproven], direction="->")

    confs, conv = _run_all(sdk)
    assert conv
    assert confs[t91] < confs[t50] < 0.5, (
        f"P6 violated: expected t91 ({confs[t91]:.4f}) < t50 ({confs[t50]:.4f}) < 0.5"
    )
    assert abs(confs[t_low_disproven] - 0.25) < 0.02 and confs[t_low_disproven] <= 0.25 + 1e-3, (
        f"P6 violated: disproven attacker distorted 25% target to {confs[t_low_disproven]:.4f}"
    )


def test_p7_diminishing_returns_no_artificial_ceiling(sdk):
    """P7: Stacking 1, 3, 5, 10 unargued 50% supporters climbs well above 50%
    with diminishing marginal returns and stays strictly inside (0, 1)."""
    targets = {}
    for k in (1, 3, 5, 10):
        t = _claim(sdk, f"option with {k} supporters")
        _set_prior(sdk, t, 1.0, 1.0)
        for i in range(k):
            s = _claim(sdk, f"supporter {k}-{i}")
            _set_prior(sdk, s, 1.0, 1.0)
            sdk._create_operator("IMPL", s, [t], direction="->")
        targets[k] = t

    confs, conv = _run_all(sdk)
    assert conv
    c1, c3, c5, c10 = (confs[targets[k]] for k in (1, 3, 5, 10))
    assert 0.5 < c1 < c3 < c5 < c10 < 1.0, (
        f"P7 violated: non-monotone stacking: 1={c1:.4f}, 3={c3:.4f}, 5={c5:.4f}, 10={c10:.4f}"
    )
    assert c5 > 0.70, f"P7 violated: 5x 50% supporters capped too low ({c5:.4f})"
    # Diminishing marginal return per supporter
    gain_first = c1 - 0.5
    gain_per_sup_late = (c10 - c5) / 5.0
    assert gain_per_sup_late < gain_first, (
        f"P7 violated: no diminishing returns ({gain_per_sup_late:.4f} >= {gain_first:.4f})"
    )


def test_p8_qualitative_single_argument_magnitude(sdk):
    """P8: Noticeable single-argument movement, stronger argument moves further,
    and gold-vs-gold contradiction lowers meaningfully without collapsing."""
    t_unarg = _claim(sdk, "neutral + unargued support")
    s_unarg = _claim(sdk, "unargued supporter")
    t_gold = _claim(sdk, "neutral + gold support")
    s_gold = _claim(sdk, "gold supporter")
    g1 = _claim(sdk, "gold fact 1")
    g2 = _claim(sdk, "gold fact 2 contradicting 1")
    for pid, ab in [
        (t_unarg, (1.0, 1.0)), (s_unarg, (1.0, 1.0)),
        (t_gold, (1.0, 1.0)), (s_gold, (10.0, 1.0)),
        (g1, (10.0, 1.0)), (g2, (10.0, 1.0)),
    ]:
        _set_prior(sdk, pid, *ab)
    sdk._create_operator("IMPL", s_unarg, [t_unarg], direction="->")
    sdk._create_operator("IMPL", s_gold, [t_gold], direction="->")
    sdk._create_operator("NAND", g1, [g2], direction="<->")

    confs, conv = _run_all(sdk)
    assert conv
    assert confs[t_unarg] - 0.5 > 0.05, f"P8 violated: unargued move too tiny ({confs[t_unarg]:.4f})"
    assert confs[t_gold] - confs[t_unarg] > 0.03, (
        f"P8 violated: gold ({confs[t_gold]:.4f}) barely beat unargued ({confs[t_unarg]:.4f})"
    )
    gold_base = 10.0 / 11.0
    assert 0.5 < confs[g1] < gold_base - 0.015, (
        f"P8 violated: gold<->gold settled at {confs[g1]:.4f} (base {gold_base:.4f})"
    )


# ═══════════════════════════════════════════════════════════════════════════
# 3. CHAINS, REINSTATEMENT, DIRECTION, AND CYCLES (P9–P12)
# ═══════════════════════════════════════════════════════════════════════════


def test_p9_attack_on_supporter_removes_lift_never_attacks(sdk):
    """P9: In B attacks A, A supports O (with independent C supporting O),
    disproving A removes A's lift cleanly and leaves O at or above C-only
    control — B never turns into an attack on O."""
    # Control: only C -> O
    o_ctrl = _claim(sdk, "O control")
    c_ctrl = _claim(sdk, "C control")
    _set_prior(sdk, o_ctrl, 1.0, 1.0)
    _set_prior(sdk, c_ctrl, 10.0, 1.0)
    sdk._create_operator("IMPL", c_ctrl, [o_ctrl], direction="->")

    # Test: B1..B4 crush A, A -> O, plus independent C -> O
    o_test = _claim(sdk, "O with attacked supporter A and C")
    c_test = _claim(sdk, "C independent")
    a_defeated = _claim(sdk, "A heavily attacked")
    _set_prior(sdk, o_test, 1.0, 1.0)
    _set_prior(sdk, c_test, 10.0, 1.0)
    _set_prior(sdk, a_defeated, 1.0, 1.0)
    for i in range(4):
        bi = _claim(sdk, f"strong attacker B{i}")
        _set_prior(sdk, bi, 10.0, 1.0)
        sdk._create_operator("NAND", bi, [a_defeated], direction="->")
    sdk._create_operator("IMPL", a_defeated, [o_test], direction="->")
    sdk._create_operator("IMPL", c_test, [o_test], direction="->")

    confs, conv = _run_all(sdk)
    assert conv
    assert confs[a_defeated] < 0.15, f"Setup error: A not defeated ({confs[a_defeated]:.4f})"
    assert confs[o_test] >= confs[o_ctrl] - 1e-3, (
        f"P9 violated: defeated supporter dragged O ({confs[o_test]:.4f}) "
        f"BELOW C-only control ({confs[o_ctrl]:.4f})"
    )


def test_p10_dung_reinstatement(sdk):
    """P10: In C attacks B, B attacks A — attacking B allows A to recover."""
    # Without C
    a_atk = _claim(sdk, "A attacked by B")
    b_atk = _claim(sdk, "B unattacked")
    _set_prior(sdk, a_atk, 1.0, 1.0)
    _set_prior(sdk, b_atk, 1.0, 1.0)
    sdk._create_operator("NAND", b_atk, [a_atk], direction="->")

    # With strong C attacking B
    a_rein = _claim(sdk, "A reinstated")
    b_rein = _claim(sdk, "B attacked by C")
    c_rein = _claim(sdk, "C strong defender")
    _set_prior(sdk, a_rein, 1.0, 1.0)
    _set_prior(sdk, b_rein, 1.0, 1.0)
    _set_prior(sdk, c_rein, 10.0, 1.0)
    sdk._create_operator("NAND", c_rein, [b_rein], direction="->")
    sdk._create_operator("NAND", b_rein, [a_rein], direction="->")

    confs, conv = _run_all(sdk)
    assert conv
    assert confs[b_rein] < confs[b_atk]
    assert confs[a_rein] > confs[a_atk] + 0.02, (
        f"P10 violated: A did not recover ({confs[a_atk]:.4f} -> {confs[a_rein]:.4f})"
    )


def test_p11_direction_and_neutral_edges(sdk):
    """P11: One-way links move only the receiving end; neutral/structural edges
    move neither; two-way links move both without blowing up to 1.0."""
    # One-way ->
    s_fwd = _claim(sdk, "fwd source")
    t_fwd = _claim(sdk, "fwd target")
    _set_prior(sdk, s_fwd, 10.0, 1.0)
    _set_prior(sdk, t_fwd, 1.0, 1.0)
    sdk._create_operator("IMPL", s_fwd, [t_fwd], direction="->")

    # One-way <-
    s_bwd = _claim(sdk, "bwd slot0 receiver")
    t_bwd = _claim(sdk, "bwd slot1 sender")
    _set_prior(sdk, s_bwd, 1.0, 1.0)
    _set_prior(sdk, t_bwd, 10.0, 1.0)
    sdk._create_operator("IMPL", s_bwd, [t_bwd], direction="<-")

    # Neutral '-' and 'related'
    n1 = _claim(sdk, "neutral 1")
    n2 = _claim(sdk, "neutral 2")
    _set_prior(sdk, n1, 10.0, 1.0)
    _set_prior(sdk, n2, 1.0, 1.0)
    sdk._create_operator("IMPL", n1, [n2], direction="-")
    r1 = _claim(sdk, "related 1")
    r2 = _claim(sdk, "related 2")
    _set_prior(sdk, r1, 10.0, 1.0)
    _set_prior(sdk, r2, 1.0, 1.0)
    sdk.link_entities("related", r1, r2)

    # Bidirectional <->
    m1 = _claim(sdk, "mutual 1")
    m2 = _claim(sdk, "mutual 2")
    _set_prior(sdk, m1, 1.0, 1.0)
    _set_prior(sdk, m2, 1.0, 1.0)
    sdk._create_operator("IMPL", m1, [m2], direction="<->")

    confs, conv = _run_all(sdk)
    assert conv
    assert abs(confs[s_fwd] - 10.0 / 11.0) < 1e-4, f"P11 violated: -> moved source ({confs[s_fwd]:.4f})"
    assert confs[t_fwd] > 0.55
    assert abs(confs[t_bwd] - 10.0 / 11.0) < 1e-4, f"P11 violated: <- moved sender ({confs[t_bwd]:.4f})"
    assert confs[s_bwd] > 0.55, f"P11 violated: <- did not move receiver ({confs[s_bwd]:.4f})"
    assert abs(confs[n2] - 0.5) < 1e-4, f"P11 violated: '-' moved target ({confs[n2]:.4f})"
    assert abs(confs[r2] - 0.5) < 1e-4, f"P11 violated: 'related' moved target ({confs[r2]:.4f})"
    assert 0.5 < confs[m1] < 0.9 and abs(confs[m1] - confs[m2]) < 1e-3, (
        f"P11 violated: <-> unstable/asymmetric ({confs[m1]:.4f}, {confs[m2]:.4f})"
    )


def test_p12_cycle_and_heavy_debate_stability(sdk):
    """P12: 3-node support cycle and 3-node opposing (attack) cycle converge
    cleanly to bounded, symmetric outcomes."""
    c1, c2, c3 = (_claim(sdk, f"impl cycle {i}") for i in range(3))
    for pid in (c1, c2, c3):
        _set_prior(sdk, pid, 1.0, 1.0)
    sdk._create_operator("IMPL", c1, [c2], direction="->")
    sdk._create_operator("IMPL", c2, [c3], direction="->")
    sdk._create_operator("IMPL", c3, [c1], direction="->")

    n1, n2, n3 = (_claim(sdk, f"nand cycle {i}") for i in range(3))
    for pid in (n1, n2, n3):
        _set_prior(sdk, pid, 1.0, 1.0)
    sdk._create_operator("NAND", n1, [n2], direction="->")
    sdk._create_operator("NAND", n2, [n3], direction="->")
    sdk._create_operator("NAND", n3, [n1], direction="->")

    confs, conv = _run_all(sdk)
    assert conv, "P12 violated: 3-cycles failed to converge"
    vals = [confs[c1], confs[c2], confs[c3]]
    assert max(vals) - min(vals) < 1e-2, f"P12 violated: symmetric IMPL 3-cycle broke symmetry: {vals}"
    assert all(0.5 < v < 0.9 for v in vals), f"P12 violated: IMPL 3-cycle out of sane bounds: {vals}"
    nvals = [confs[n1], confs[n2], confs[n3]]
    assert max(nvals) - min(nvals) < 1e-2, f"P12 violated: symmetric NAND 3-cycle broke symmetry: {nvals}"
    assert all(0.1 < v < 0.5 for v in nvals), f"P12 violated: NAND 3-cycle out of sane bounds: {nvals}"


# ═══════════════════════════════════════════════════════════════════════════
# 4. DEPENDENCY DIMENSION: PREREQUISITES, PARTS, MUTUAL DEPENDENCY (P13a–d)
# ═══════════════════════════════════════════════════════════════════════════


def test_p13a_default_dependency_is_neutral(sdk):
    """P13a: Wiring a default 50% dependency (dependsOn or hasPart) does NOT
    penalize or inflate the target — no documentation penalty."""
    launch = _claim(sdk, "launch mobile app")
    approval = _claim(sdk, "app store approval")
    _set_prior(sdk, launch, 1.0, 1.0)
    _set_prior(sdk, approval, 1.0, 1.0)
    sdk._create_operator("coherence", launch, [approval], semantics="dependsOn")

    product = _claim(sdk, "enterprise product")
    part1 = _claim(sdk, "sso part")
    part2 = _claim(sdk, "audit log part")
    for pid in (product, part1, part2):
        _set_prior(sdk, pid, 1.0, 1.0)
    res_hp = sdk._choice_set_write(word="hasPart", source=product, members=[part1, part2])
    assert res_hp.get("ok"), res_hp

    confs, conv = _run_all(sdk)
    assert conv
    assert abs(confs[launch] - 0.5) < 1e-3 and abs(confs[approval] - 0.5) < 1e-3, (
        f"P13a violated: un-attacked 50% dependsOn drifted endpoints: "
        f"launch={confs[launch]:.4f}, approval={confs[approval]:.4f}"
    )
    assert abs(confs[product] - 0.5) < 1e-3 and abs(confs[part1] - 0.5) < 1e-3, (
        f"P13a violated: un-attacked 50% hasPart drifted endpoints: "
        f"product={confs[product]:.4f}, part1={confs[part1]:.4f}"
    )


def test_p13b_one_way_prerequisite_and_part_downside(sdk):
    """P13b: For `A dependsOn B` and `Whole hasPart Part`:
      - Attacking/weakening B (or Part) below 50% pulls A (or Whole) down
        (and does NOT pull B down).
      - Confirming B (or Part) above 50% does NOT inflate A (or Whole)."""
    # dependsOn: launch depends on approval
    launch_fail = _claim(sdk, "launch with failing approval")
    approval_fail = _claim(sdk, "rejected approval")
    _set_prior(sdk, launch_fail, 1.0, 1.0)
    _set_prior(sdk, approval_fail, 0.5, 9.5)  # 5% failing
    sdk._create_operator("coherence", launch_fail, [approval_fail], semantics="dependsOn")

    launch_ok = _claim(sdk, "launch with confirmed approval")
    approval_ok = _claim(sdk, "confirmed approval")
    _set_prior(sdk, launch_ok, 1.0, 1.0)
    _set_prior(sdk, approval_ok, 10.0, 1.0)  # 91% confirmed
    sdk._create_operator("coherence", launch_ok, [approval_ok], semantics="dependsOn")

    # hasPart via choice sets
    whole_fail = _claim(sdk, "whole with failing part")
    part_fail = _claim(sdk, "broken part")
    _set_prior(sdk, whole_fail, 1.0, 1.0)
    _set_prior(sdk, part_fail, 0.5, 9.5)
    assert sdk._choice_set_write(word="hasPart", source=whole_fail, members=[part_fail]).get("ok")

    whole_ok = _claim(sdk, "whole with confirmed part")
    part_ok = _claim(sdk, "confirmed part")
    _set_prior(sdk, whole_ok, 1.0, 1.0)
    _set_prior(sdk, part_ok, 10.0, 1.0)
    assert sdk._choice_set_write(word="hasPart", source=whole_ok, members=[part_ok]).get("ok")

    confs, conv = _run_all(sdk)
    assert conv
    assert confs[launch_fail] < 0.42, (
        f"P13b violated: failing dependsOn target did not lower dependent ({confs[launch_fail]:.4f})"
    )
    assert abs(confs[approval_fail] - 0.05) < 1e-3, (
        f"P13b violated: one-way dependsOn flowed backwards onto prerequisite ({confs[approval_fail]:.4f})"
    )
    assert abs(confs[launch_ok] - 0.5) < 1e-2, (
        f"P13b violated: confirmed dependsOn inflated dependent ({confs[launch_ok]:.4f})"
    )
    assert confs[whole_fail] < 0.42, (
        f"P13b violated: failing hasPart member did not lower whole ({confs[whole_fail]:.4f})"
    )
    assert abs(confs[whole_ok] - 0.5) < 1e-2, (
        f"P13b violated: confirmed hasPart member inflated whole ({confs[whole_ok]:.4f})"
    )


def test_p13c_mutual_dependency_converges_from_neutral(sdk):
    """P13c: Mutual dependency (`coherence <->`) stays neutral at 50% <-> 50%,
    pulls UP when one rises above the other, and pulls DOWN when one drops."""
    # Neutral pair stays 50%
    a_eq = _claim(sdk, "mutual dep neutral A")
    b_eq = _claim(sdk, "mutual dep neutral B")
    _set_prior(sdk, a_eq, 1.0, 1.0)
    _set_prior(sdk, b_eq, 1.0, 1.0)
    sdk._create_operator("coherence", a_eq, [b_eq], direction="<->")

    # High pulls neutral up
    a_hi = _claim(sdk, "mutual dep high A")
    b_hi = _claim(sdk, "mutual dep neutral partner B_hi")
    _set_prior(sdk, a_hi, 10.0, 1.0)
    _set_prior(sdk, b_hi, 1.0, 1.0)
    sdk._create_operator("coherence", a_hi, [b_hi], direction="<->")

    # Low pulls neutral down
    a_lo = _claim(sdk, "mutual dep low A")
    b_lo = _claim(sdk, "mutual dep neutral partner B_lo")
    _set_prior(sdk, a_lo, 0.5, 9.5)
    _set_prior(sdk, b_lo, 1.0, 1.0)
    sdk._create_operator("coherence", a_lo, [b_lo], direction="<->")

    confs, conv = _run_all(sdk)
    assert conv
    assert abs(confs[a_eq] - 0.5) < 1e-3 and abs(confs[b_eq] - 0.5) < 1e-3, (
        f"P13c violated: 50%<->50% mutual dep drifted: ({confs[a_eq]:.4f}, {confs[b_eq]:.4f})"
    )
    assert confs[b_hi] > 0.55, (
        f"P13c violated: high mutual dep did not lift partner ({confs[b_hi]:.4f})"
    )
    assert confs[b_lo] < 0.45, (
        f"P13c violated: low mutual dep did not lower partner ({confs[b_lo]:.4f})"
    )


def test_p13d_support_and_dependency_coexist_and_mitigate_separately(sdk):
    """P13d: Support and Dependency can coexist on one pair and be mitigated
    independently, while Support + Attack on the exact same pair is refused."""
    # Conflicting Support + Attack on one pair stays refused
    x = _claim(sdk, "conflict pair X")
    y = _claim(sdk, "conflict pair Y")
    sdk._create_operator("IMPL", x, [y], direction="->")
    with pytest.raises(ValueError):
        sdk._create_operator("NAND", x, [y], direction="->")

    # Acme deal supports Q2 revenue AND Q2 revenue depends on Acme — unmitigated vs mitigated dependency
    acme_unmit = _claim(sdk, "close acme (unmitigated dep)")
    rev_unmit = _claim(sdk, "hit Q2 revenue (unmitigated dep)")
    _set_prior(sdk, acme_unmit, 0.5, 9.5)  # Acme falls through (5%)
    _set_prior(sdk, rev_unmit, 1.0, 1.0)
    sdk._create_operator("IMPL", acme_unmit, [rev_unmit], direction="->")
    sdk._create_operator("coherence", rev_unmit, [acme_unmit], semantics="dependsOn")

    acme_mit = _claim(sdk, "close acme (mitigated dep)")
    rev_mit = _claim(sdk, "hit Q2 revenue (mitigated dep)")
    _set_prior(sdk, acme_mit, 0.5, 9.5)
    _set_prior(sdk, rev_mit, 1.0, 1.0)
    sdk._create_operator("IMPL", acme_mit, [rev_mit], direction="->")
    dep_op = sdk._create_operator("coherence", rev_mit, [acme_mit], semantics="dependsOn")["id"]
    sdk._mitigate_operator(
        dep_op, "backup mid-market pipeline cushions losing Acme",
        charge="decrease", magnitude="decisive",
    )

    # Independent modulation check: mitigating dependency leaves IMPL lift intact when Acme is strong (91%)
    acme_hi_unmit = _claim(sdk, "close acme high (unmitigated dep)")
    rev_hi_unmit = _claim(sdk, "hit Q2 revenue high (unmitigated dep)")
    _set_prior(sdk, acme_hi_unmit, 10.0, 1.0)
    _set_prior(sdk, rev_hi_unmit, 1.0, 1.0)
    sdk._create_operator("IMPL", acme_hi_unmit, [rev_hi_unmit], direction="->")
    sdk._create_operator("coherence", rev_hi_unmit, [acme_hi_unmit], semantics="dependsOn")

    acme_hi_mit = _claim(sdk, "close acme high (mitigated dep)")
    rev_hi_mit = _claim(sdk, "hit Q2 revenue high (mitigated dep)")
    _set_prior(sdk, acme_hi_mit, 10.0, 1.0)
    _set_prior(sdk, rev_hi_mit, 1.0, 1.0)
    sdk._create_operator("IMPL", acme_hi_mit, [rev_hi_mit], direction="->")
    dep_hi_op = sdk._create_operator("coherence", rev_hi_mit, [acme_hi_mit], semantics="dependsOn")["id"]
    sdk._mitigate_operator(
        dep_hi_op, "backup pipeline still leaves direct IMPL revenue lift intact",
        charge="decrease", magnitude="decisive",
    )

    confs, conv = _run_all(sdk)
    assert conv
    assert confs[rev_unmit] < confs[rev_mit], (
        f"P13d violated: mitigating dependency did not cushion downside "
        f"({confs[rev_unmit]:.4f} vs {confs[rev_mit]:.4f})"
    )
    assert confs[rev_hi_mit] > 0.60 and abs(confs[rev_hi_mit] - confs[rev_hi_unmit]) < 1e-3, (
        f"P13d violated: mitigating dependency distorted independent IMPL lift "
        f"({confs[rev_hi_mit]:.4f} vs {confs[rev_hi_unmit]:.4f})"
    )


# ═══════════════════════════════════════════════════════════════════════════
# 5. RELEVANCE ARGUMENTS / MODULATORS (P14)
# ═══════════════════════════════════════════════════════════════════════════


def test_p14_relevance_modulators_cancel_and_scale(sdk):
    """P14: Multiple relevance arguments attach without overwriting; equal
    pro/con cancel to neutral (1.0x); proven (90%) beats unargued (50%);
    disproven (0%) has zero effect; stacking stays bounded."""
    # Baseline: plain unmitigated IMPL
    s_base = _claim(sdk, "base supporter")
    t_base = _claim(sdk, "base target")
    _set_prior(sdk, s_base, 10.0, 1.0)
    _set_prior(sdk, t_base, 1.0, 1.0)
    sdk._create_operator("IMPL", s_base, [t_base], direction="->")

    # Equal pro + con relevance arguments must cancel back to baseline
    s_can = _claim(sdk, "cancel supporter")
    t_can = _claim(sdk, "cancel target")
    _set_prior(sdk, s_can, 10.0, 1.0)
    _set_prior(sdk, t_can, 1.0, 1.0)
    op_can = sdk._create_operator("IMPL", s_can, [t_can], direction="->")["id"]
    m_up = sdk._mitigate_operator(
        op_can, "directly in regulated core", charge="increase", magnitude="strong",
    )["id"]
    m_dn = sdk._mitigate_operator(
        op_can, "only applies to legacy tier", charge="decrease", magnitude="strong",
    )["id"]
    assert m_up != m_dn, "P14 violated: second mitigation overwrote first instead of adding"
    _set_prior(sdk, m_up, 1.0, 1.0)
    _set_prior(sdk, m_dn, 1.0, 1.0)

    # Proven (91%) pro-relevance beats unargued (50%) con-relevance
    s_win = _claim(sdk, "proven-wins supporter")
    t_win = _claim(sdk, "proven-wins target")
    _set_prior(sdk, s_win, 10.0, 1.0)
    _set_prior(sdk, t_win, 1.0, 1.0)
    op_win = sdk._create_operator("IMPL", s_win, [t_win], direction="->")["id"]
    m_win_up = sdk._mitigate_operator(
        op_win, "proven core impact", charge="increase", magnitude="strong",
    )["id"]
    m_win_dn = sdk._mitigate_operator(
        op_win, "unargued minor objection", charge="decrease", magnitude="strong",
    )["id"]
    _set_prior(sdk, m_win_up, 10.0, 1.0)
    _set_prior(sdk, m_win_dn, 1.0, 1.0)

    # Disproven (~1%) decisive down-mitigation has ~zero effect (returns to baseline)
    s_ref = _claim(sdk, "refuted-mit supporter")
    t_ref = _claim(sdk, "refuted-mit target")
    _set_prior(sdk, s_ref, 10.0, 1.0)
    _set_prior(sdk, t_ref, 1.0, 1.0)
    op_ref = sdk._create_operator("IMPL", s_ref, [t_ref], direction="->")["id"]
    m_ref = sdk._mitigate_operator(
        op_ref, "claimed irrelevant (later disproven)",
        charge="decrease", magnitude="decisive",
    )["id"]
    _set_prior(sdk, m_ref, 0.05, 10.0)  # ~0.5% disproven

    # Bounded same-side stacking: 4x strong upward modifiers stay bounded (no explosion)
    s_stack = _claim(sdk, "stacked-mit supporter")
    t_stack = _claim(sdk, "stacked-mit target")
    _set_prior(sdk, s_stack, 10.0, 1.0)
    _set_prior(sdk, t_stack, 1.0, 1.0)
    op_stack = sdk._create_operator("IMPL", s_stack, [t_stack], direction="->")["id"]
    for i in range(4):
        m_st = sdk._mitigate_operator(
            op_stack, f"stacked relevance boost {i}",
            charge="increase", magnitude="strong",
        )["id"]
        _set_prior(sdk, m_st, 10.0, 1.0)

    confs, conv = _run_all(sdk)
    assert conv
    base = confs[t_base]
    assert abs(confs[t_can] - base) < 1e-3, (
        f"P14 violated: equal pro/con mitigations did not cancel ({confs[t_can]:.4f} vs base {base:.4f})"
    )
    assert confs[t_win] > base + 0.005, (
        f"P14 violated: 91% pro-relevance did not beat 50% con-relevance "
        f"({confs[t_win]:.4f} vs base {base:.4f})"
    )
    assert abs(confs[t_ref] - base) < 0.01, (
        f"P14 violated: disproven mitigation still distorted target ({confs[t_ref]:.4f} vs base {base:.4f})"
    )
    assert base < confs[t_stack] < 0.95, (
        f"P14 violated: stacked upward modifiers unbounded or inert ({confs[t_stack]:.4f} vs base {base:.4f})"
    )


# ═══════════════════════════════════════════════════════════════════════════
# 6. COMPETING OPTIONS / CHOICE SETS & RANKING (P15)
# ═══════════════════════════════════════════════════════════════════════════


def test_p15_choice_sets_fair_scaling_and_draft_ranking(sdk):
    """P15:
      - 10-option mutuallyExclusive set with 9 unargued fillers never crushes
        a supported winner below 50%.
      - Unargued tied options drop lower with 10 options than with 2.
      - Draft decision options stay inert in committed belief, but actively
        compete inside read-only tortoise_rank_options."""
    # Part A: Live 2-option tied vs 10-option tied, and 10-option with 1 winner
    src2 = _claim(sdk, "2-way market")
    opts2 = [_claim(sdk, f"tie2-{i}") for i in range(2)]
    for pid in opts2:
        _set_prior(sdk, pid, 1.0, 1.0)
    assert sdk._choice_set_write(word="mutuallyExclusive", source=src2, members=opts2).get("ok")

    src10_tie = _claim(sdk, "10-way tied market")
    opts10_tie = [_claim(sdk, f"tie10-{i}") for i in range(10)]
    for pid in opts10_tie:
        _set_prior(sdk, pid, 1.0, 1.0)
    assert sdk._choice_set_write(word="mutuallyExclusive", source=src10_tie, members=opts10_tie).get("ok")

    src10_win = _claim(sdk, "10-way winner market")
    opts10_win = [_claim(sdk, f"win10-{i}") for i in range(10)]
    for pid in opts10_win:
        _set_prior(sdk, pid, 1.0, 1.0)
    for k in range(2):
        sup = _claim(sdk, f"strong reason for winner {k}")
        _set_prior(sdk, sup, 3.0, 1.0)
        sdk._create_operator("IMPL", sup, [opts10_win[0]], direction="->")
    assert sdk._choice_set_write(word="mutuallyExclusive", source=src10_win, members=opts10_win).get("ok")

    confs, conv = _run_all(sdk)
    assert conv
    assert confs[opts10_tie[0]] < confs[opts2[0]], (
        f"P15 violated: 10-way tie ({confs[opts10_tie[0]]:.4f}) not lower than 2-way ({confs[opts2[0]]:.4f})"
    )
    assert confs[opts10_win[0]] > 0.60, (
        f"P15 violated: 9 filler options crushed supported winner down to {confs[opts10_win[0]]:.4f}"
    )

    # Part B: Open decision with two genuine status="draft" options — inert in
    # committed belief, actively competing inside read-only tortoise_rank_options
    dec = sdk._create_event("Open protocol choice", "decision")
    decision_id = dec["id"]
    opt_a = sdk._create_object("draft option A", objectKind="WorkItem", status="draft")["id"]
    opt_b = sdk._create_object("draft option B", objectKind="WorkItem", status="draft")["id"]
    sdk.link_entities("consideredIn", opt_a, decision_id)
    sdk.link_entities("consideredIn", opt_b, decision_id)
    ev_a = _claim(sdk, "strong evidence for draft option A")
    _set_prior(sdk, ev_a, 10.0, 1.0)
    sdk._create_operator("IMPL", ev_a, [opt_a], direction="->")
    assert sdk._choice_set_write(word="mutuallyExclusive", source=decision_id, members=[opt_a, opt_b]).get("ok")

    confs_after, conv_after = _run_all(sdk)
    assert conv_after
    assert abs(confs_after[opt_a] - 0.5) < 1e-3 and abs(confs_after[opt_b] - 0.5) < 1e-3, (
        f"P15 violated: draft options leaked into committed belief: "
        f"A={confs_after[opt_a]:.4f}, B={confs_after[opt_b]:.4f}"
    )

    ranked = sdk._rank_options(decision_id)
    by_opt = {row["option_id"]: row["confidence"] for row in ranked["options"]}
    assert by_opt[opt_a] > 0.5 > by_opt[opt_b], (
        f"P15 violated: draft options did not compete in rank_options: "
        f"A={by_opt[opt_a]}, B={by_opt[opt_b]}"
    )


# ═══════════════════════════════════════════════════════════════════════════
# 7. VISIBILITY OF DEBATE ON RETRIEVAL (P16)
# ═══════════════════════════════════════════════════════════════════════════


def test_p16_conflict_vs_ignorance_surfaced_on_retrieval(sdk, monkeypatch):
    """P16: An unargued 50% claim is NOT flagged contested on retrieval, while
    a heavily debated 50% claim (5 strong pro + 5 strong con) IS explicitly
    flagged as contested/conflicted in why/retrieval output."""
    monkeypatch.setenv("TORTOISE_W4_ENRICHMENT", "1")
    fresh = _claim(sdk, "fresh unargued claim")
    _set_prior(sdk, fresh, 1.0, 1.0)

    debated = _claim(sdk, "heavily debated claim")
    _set_prior(sdk, debated, 1.0, 1.0)
    for i in range(5):
        p = _claim(sdk, f"debate pro {i}")
        c = _claim(sdk, f"debate con {i}")
        _set_prior(sdk, p, 10.0, 1.0)
        _set_prior(sdk, c, 10.0, 1.0)
        sdk._create_operator("IMPL", p, [debated], direction="->")
        sdk._create_operator("NAND", c, [debated], direction="->")

    confs, conv = _run_all(sdk)
    assert conv
    assert abs(confs[debated] - 0.5) < 1e-2

    proj = sdk._get_proj()
    blocks = assemble_why_blocks(proj, [fresh, debated])
    enriched = enrich_items(
        proj,
        [
            {"id": fresh, "content": "fresh unargued claim"},
            {"id": debated, "content": "heavily debated claim"},
        ],
    )
    by_id = {item["id"]: item for item in enriched}

    # Unargued claim: NOT contested, no false alarm
    assert not blocks[fresh]["ep"]["contested"], (
        f"P16 violated: fresh unargued 50% claim flagged contested: {blocks[fresh]['ep']}"
    )
    assert "contested" not in (by_id[fresh].get("warnings") or []), by_id[fresh]

    # Debated claim: EXPLICITLY surfaced as contested on retrieval
    assert blocks[debated]["ep"]["contested"], (
        f"P16 violated: 5-pro vs 5-con claim NOT flagged contested in why block: {blocks[debated]['ep']}"
    )
    assert "contested" in (by_id[debated].get("warnings") or []), (
        f"P16 violated: contested warning missing on retrieval item: {by_id[debated]}"
    )
    assert by_id[debated].get("conflicts"), (
        f"P16 violated: conflicts section missing on retrieval item: {by_id[debated]}"
    )


# ═══════════════════════════════════════════════════════════════════════════
# 8. ENGINE REVIEW REGRESSION INVARIANTS (scenario, retrieval, rebuild, n-ary)
# ═══════════════════════════════════════════════════════════════════════════


def test_scenario_boundary_cavity_parity_and_coherence_recovery(sdk):
    """Scenario boundary clamping must subtract cut-edge own_msg (no echo on
    bidirectional cut edges) and mark cleared non-zero messages touched so a
    recovered dependency restores a penalized target back to 50%."""
    a = _claim(sdk, "bidir A")
    b = _claim(sdk, "bidir B")
    sdk._create_operator("IMPL", a, [b], direction="<->")

    whole = _claim(sdk, "dependent whole")
    req = _claim(sdk, "failing prerequisite")
    _set_prior(sdk, req, 1.0, 20.0)
    sdk._create_operator("coherence", whole, [req], direction="<-")

    confs, conv = _run_all(sdk)
    assert conv
    committed_a = confs[a]
    assert confs[whole] < 0.30, f"failing req should pull whole down, got {confs[whole]:.4f}"

    ep = sdk._get_ep()
    # 1) Bidirectional cut edge: B on boundary must not double-count A->B tilt
    sc_cut = ep.scenario([a])
    sc_a = sc_cut["nodes"][a]["confidence"]
    assert abs(sc_a - committed_a) < 2e-3, (
        f"scenario cut-edge echo: committed A={committed_a:.4f}, scenario([A])={sc_a:.4f}"
    )

    # 2) What-if refuting A on bidirectional A<->B: boundary B's cavity stays
    # frozen at its committed cavity (0.5), never echoing A's old belief back
    a_hi = _claim(sdk, "whatif strong A")
    b_neu = _claim(sdk, "whatif neutral B")
    _set_prior(sdk, a_hi, 20.0, 1.0)
    sdk._create_operator("IMPL", a_hi, [b_neu], direction="<->")
    _confs2, conv2 = _run_all(sdk)
    assert conv2
    ep_refute = TortoiseEP(sdk._get_proj(), evidence={a_hi: (1.0, 20.0)})
    sc_refute = ep_refute.scenario([a_hi])
    # Exact cavity of B is 0.5 -> tilt on A is +4.0 * 0.5 = +2.0 (NOT +3.0 from echo)
    from tortoise.quadrature import tilted_beta_moments
    expected_a, _ = tilted_beta_moments(1.0, 20.0, 2.0)
    assert abs(sc_refute["nodes"][a_hi]["confidence"] - expected_a) < 2e-3, (
        f"what-if boundary echo: got {sc_refute['nodes'][a_hi]['confidence']:.4f}, expected {expected_a:.4f}"
    )

    # 3) Coherence recovery: lifting req from 0.05 -> 0.91 clears persisted pull
    ep_rec = TortoiseEP(sdk._get_proj(), evidence={req: (10.0, 1.0)})
    sc_rec = ep_rec.scenario([whole, req])
    rec_whole = sc_rec["nodes"][whole]["confidence"]
    assert abs(rec_whole - 0.5) < 1e-2, (
        f"coherence recovery stuck at {rec_whole:.4f} instead of 0.50"
    )


def test_p16_retrieval_surfaces_agree_across_search_why_and_ep(sdk, monkeypatch):
    """annotate_ep_batch, why.enrich_items (with item['ep'] populated), and
    ep.get_contested_claims must all agree on P16 conflict semantics:
    measured conflict-free 50% claim = NOT contested; debated high-prior T0
    claim = CONTESTED."""
    monkeypatch.setenv("TORTOISE_W4_ENRICHMENT", "1")
    from dataclasses import asdict

    from tortoise.search_engine import annotate_ep_batch
    from tortoise.why import enrich_items

    # Measured conflict-free 50% claim (wired to neutral 50% dependency)
    neutral = _claim(sdk, "measured neutral claim")
    neutral_req = _claim(sdk, "unattacked 50% dependency")
    sdk._create_operator("coherence", neutral, [neutral_req], direction="<-")

    # Debated high-prior T0 claim (low variance, high opposing conflict)
    t0_debated = _claim(sdk, "debated high-prior T0 claim")
    _set_prior(sdk, t0_debated, 10.0, 1.0)
    for i in range(4):
        p = _claim(sdk, f"t0 pro {i}")
        c = _claim(sdk, f"t0 con {i}")
        _set_prior(sdk, p, 10.0, 1.0)
        _set_prior(sdk, c, 10.0, 1.0)
        sdk._create_operator("IMPL", p, [t0_debated], direction="->")
        sdk._create_operator("NAND", c, [t0_debated], direction="->")

    _confs, conv = _run_all(sdk)
    assert conv

    proj = sdk._get_proj()
    ann = annotate_ep_batch(proj.g, [neutral, t0_debated])
    assert not ann[neutral].contested, f"annotate_ep_batch false-alarmed neutral: {ann[neutral]}"
    assert ann[t0_debated].contested, f"annotate_ep_batch missed debated T0: {ann[t0_debated]}"

    enriched = enrich_items(
        proj,
        [
            {"id": neutral, "content": "measured neutral claim", "ep": asdict(ann[neutral])},
            {"id": t0_debated, "content": "debated high-prior T0 claim", "ep": asdict(ann[t0_debated])},
        ],
    )
    by_id = {item["id"]: item for item in enriched}
    assert "contested" not in (by_id[neutral].get("warnings") or []), by_id[neutral]
    assert "contested" in (by_id[t0_debated].get("warnings") or []), by_id[t0_debated]

    contested_ids = {r["id"] for r in sdk._get_ep().get_contested_claims()}
    assert neutral not in contested_ids, f"get_contested_claims false-alarmed neutral: {contested_ids}"
    assert t0_debated in contested_ids, f"get_contested_claims missed debated T0: {contested_ids}"


def test_nary_mutual_coherence_is_symmetric_clique_and_order_invariant(sdk):
    """3-node mutual coherence (<->) must behave as an order-invariant clique,
    not a hub-star keyed on input_ids[0]."""
    a1, b1, c1 = _claim(sdk, "coh1 A"), _claim(sdk, "coh1 B"), _claim(sdk, "coh1 C")
    _set_prior(sdk, b1, 10.0, 1.0)
    sdk._create_operator("coherence", a1, [b1, c1], direction="<->")

    a2, b2, c2 = _claim(sdk, "coh2 A"), _claim(sdk, "coh2 B"), _claim(sdk, "coh2 C")
    _set_prior(sdk, b2, 10.0, 1.0)
    sdk._create_operator("coherence", b2, [a2, c2], direction="<->")

    confs, conv = _run_all(sdk)
    assert conv
    assert confs[c1] > 0.53 and confs[a1] > 0.53, (
        f"strong partner B must lift both A and C in mutual clique: A={confs[a1]:.4f}, C={confs[c1]:.4f}"
    )
    assert abs(confs[c1] - confs[c2]) < 1e-3, (
        f"mutual coherence depended on input ordering: {confs[c1]:.4f} vs {confs[c2]:.4f}"
    )


def test_rank_options_draft_choice_set_excludes_terminal_option(sdk):
    """A terminal (cancelled/closed) option in a decision menu + choice set must
    not compete as a live rival in _rank_options' draft choice-set projection."""
    dec_id = sdk._create_event("Decision with terminal option", "decision")["id"]
    opt_live = sdk._create_object("Live option", objectKind="WorkItem", status="draft")["id"]
    opt_dead = sdk._create_object("Dead option", objectKind="WorkItem", status="draft")["id"]
    sdk.link_entities("consideredIn", opt_live, dec_id)
    sdk.link_entities("consideredIn", opt_dead, dec_id)
    assert sdk._choice_set_write(
        word="mutuallyExclusive", source=dec_id, members=[opt_live, opt_dead],
    ).get("ok")
    # Terminalize opt_dead after recording the choice set (as happens when an
    # option is abandoned/cancelled while the decision stays open).
    sdk.update_knowledge(opt_dead, status="deprecated")

    ranked = sdk._rank_options(dec_id)
    by_id = {o["option_id"]: o for o in ranked["options"]}
    live_conf = by_id[opt_live]["confidence"]
    assert abs(live_conf - 0.5) < 1e-2, (
        f"terminal option penalized live option in _rank_options: got {live_conf:.4f}"
    )


def test_tilted_beta_moments_handles_nan_and_extreme_tilts():
    """tilted_beta_moments must stay finite on NaN/inf and avoid top-node
    quadrature saturation at extreme fan-in tilts (lam=1000)."""
    import math

    from tortoise.quadrature import moments_to_beta, tilted_beta_moments

    m1_nan, m2_nan = tilted_beta_moments(1.0, 1.0, float("nan"))
    assert math.isfinite(m1_nan) and abs(m1_nan - 0.5) < 1e-9
    assert math.isfinite(m2_nan) and abs(m2_nan - 1.0 / 3.0) < 1e-9

    m1_hi, m2_hi = tilted_beta_moments(1.0, 1.0, 1000.0)
    assert m1_hi > 0.998 and m1_hi < 1.0
    a, b = moments_to_beta(m1_hi, m2_hi)
    assert math.isfinite(a) and math.isfinite(b) and a > 0 and b > 0 and a < 1e7

    # High-concentration prior continuity across lam=200 -> 201 (no premature asymptote)
    m_200, _ = tilted_beta_moments(1.0, 500.0, 200.0)
    m_201, _ = tilted_beta_moments(1.0, 500.0, 201.0)
    assert abs(m_201 - m_200) < 1e-4, f"discontinuity at (1,500): {m_200} -> {m_201}"

    # Non-finite alpha/beta guard
    m1_bad, m2_bad = tilted_beta_moments(float("nan"), 1.0, 2.0)
    assert math.isfinite(m1_bad) and math.isfinite(m2_bad)
