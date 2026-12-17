"""#3815 — a mitigation must MOVE the operator's EP weight, not merely exist.

Objective 6's conjunct (*"no mitigation edge is attached to something that is
not an operator — with the mitigation **actually moving the weight**, not
merely existing"*) has, as its natural test, the very assertion directive §8
forbids: *"a mitigation edge exists between the mitigation and its target"* is
**source-text grade**. A mitigation attached to a non-operator, or one whose
strength was never applied, keeps an edge-existence assertion GREEN — so the
gate is defeated by code that changes nothing observable.

This module asserts the **resolved behaviour** instead. The mitigation's effect
is an EP-weight delta on the operator it is attached to:

    w_eff = w * prod(M ** eps)        # v3.47 P14; tortoise/weights.py

Every assertion below therefore reads an observable the propagation path
PRODUCES: the tuple ``TortoiseEP._affected_factors`` returns (the same list
``run()`` folds), the posterior propagation settles, or the graph's own
node/edge counts being unchanged across a read-only resolution. The two AC3
``pytest.raises`` assertions read a different observable — the *writer's*
refusal contract — because that case is decided before any propagation runs.
No assertion here asserts that a mitigation edge exists — an edge-existence assertion would
stay green for a mitigation whose strength was never applied, which is exactly
the defeat this module exists to prevent.

MUTATION THAT MUST RED THE CORE ASSERTION (AC1/AC2/AC5): neuter the strength
application in ``tortoise/weights.py::compute_operator_weight`` — keep the
attached edge, apply nothing (factor := 1.0). Every ``w_eff`` assertion then
sees the undecayed weight and fails; the edge was never the observable.

MUTATION THAT MUST RED AC3: make ``TortoiseSDK.mitigate_operator`` accept a
plain (non-operator) Point instead of raising — ``pytest.raises`` then fails.

Owner decision already recorded (#3857, ontology §3.9 hard rule #2315): the
non-operator case is **REFUSE** (the writer raises), not accept-and-flag; and
no EP factor reads a non-operator edge, so it could not move the weight even if
forced in. The AC3 assertions pin the decided behaviour, not a new choice.

Single-writer discipline (#2315): this instrument only READS the weight; no
test here writes a competing value to the same weight (AC4).
"""

import os
import uuid

import pytest

from tests import _live_utils
from tortoise.ep import TortoiseEP
from tortoise.live import same_mitigation_assertion
from tortoise.sdk import TortoiseSDK
from tortoise.weights import (
    MITIGATION_STRENGTH_DEFAULT,
    compute_operator_weight,
    mitigation_factor_for_strength,
)

# Requires live FalkorDB (Docker). Skip gracefully when unavailable so the
# no-Docker embedded suite stays green (AGENTS.md). Mirrors
# tests/test_ep_mitigation.py / tests/test_ep_directional.py.
_DB_URI = _live_utils.docker_uri("tortoise_test_ep_mit3815")
FALKORDB_AVAILABLE = False
_OLD_URI = os.environ.get("TORTOISE_DB_URI")
try:
    os.environ["TORTOISE_DB_URI"] = _DB_URI
    from tortoise.sdk import TortoiseSDK as _ProbeSDK

    _probe = _ProbeSDK()
    _probe._get_proj().g.query("RETURN 1")
    _probe.close()
    FALKORDB_AVAILABLE = True
    # ⛔ ⛔ A rename or typo in a seam this probe touches must NOT be read as
    #   "storage unavailable": that is exactly how #13899's retirement hid for a
    #   whole wave — the probe's own `except Exception` turned an AttributeError
    #   into a SKIP locally and a hard refusal in CI that names no retired door
    #   (#14114 class 2, #14125). `AttributeError`/`NameError`/`TypeError`/`ImportError` are
    #   PROGRAMMING errors and are re-raised; only genuine transport/driver
    #   failures fall through to the unavailable arm.
except (AttributeError, NameError, TypeError, ImportError):
    raise
except Exception:
    FALKORDB_AVAILABLE = False
finally:
    if _OLD_URI is not None:
        os.environ["TORTOISE_DB_URI"] = _OLD_URI
    else:
        os.environ.pop("TORTOISE_DB_URI", None)

pytestmark = pytest.mark.skipif(
    not FALKORDB_AVAILABLE, reason="Live FalkorDB (Docker) not available"
)


@pytest.fixture(autouse=True)
def _set_docker_uri(monkeypatch):
    """Point SDK constructions at the isolated docker test graph per-test."""
    monkeypatch.setenv("TORTOISE_DB_URI", _DB_URI)


TIER_MAP = {"T0": (10, 1), "T1": (5, 1), "T2": (3, 1), "T3": (2, 1), "T4": (1.1, 1)}
# A plain IMPL operator's base weight is the unified OPERATOR_BASE_WEIGHT, 4.0
# (ONTOLOGY v3.47; was 1.0 pre-#16545). Pinned rather than re-derived so the
# expected decay is an unambiguous literal.
IMPL_BASE_WEIGHT = 4.0


def _modulated(base, strength):
    """The operator weight after one live mitigation of ``strength``.

    v3.47 P14: the declared effect is scaled smoothly by the modifier Point's
    own confidence (``m = M ** eps``) and a fresh, unargued mitigation Point
    carries the universal 50% confidence (eps = 0.5) — not the pre-v3.47
    ``eps = clamp(2 x confidence, 0, 1)`` that priced 0.5 as full effect.
    """
    return base * mitigation_factor_for_strength(strength) ** 0.5
# Confidence delta the strong (0.50) mitigation must produce downstream
# (~0.064 was measured on the pre-v3.47 basis; on the v3.47 basis the delta is
# ~0.058, ~1.9x the 0.03 threshold).
STRONG_DELTA_MIN = 0.03

SANCTIONED_STRENGTHS = (0.10, 0.30, 0.50)


def fresh_sdk(graph_name=None):
    ns = graph_name or f"test_mit3815_{uuid.uuid4().hex[:8]}"
    return TortoiseSDK(db_path=None, namespace=ns)


def make_point(sdk, content, kind="statement", tier=None):
    p = sdk._create_point(kind, content, status="live", dedup=False)
    if tier is not None:
        sdk._set_point_baseline(p["id"], *tier)
    return p


def make_impl_chain(sdk, label="C"):
    """T0 source S -[IMPL]-> unevidenced claim C. Returns (src, claim, op_id)."""
    src = make_point(sdk, f"T0 source supporting {label}", tier=TIER_MAP["T0"])
    claim = make_point(sdk, f"Downstream claim {label}")
    op = sdk._create_operator("IMPL", src["id"], [claim["id"]])
    return src, claim, op["id"]


def resolved_weight(sdk, op_id, affected_claim_id):
    """The weight the propagation path ACTUALLY consumes for ``op_id``.

    Runs the real factor-extraction path (``_affected_factors`` — the list
    ``TortoiseEP.run`` folds into factors) over the real graph and returns the
    weight tuple entry. Raises (never returns a default) when the operator has
    no resolved factor — a vanished factor must RED, not silently read the
    undecayed base weight (4.0).
    """
    factors = TortoiseEP(sdk._get_proj())._affected_factors({affected_claim_id})
    for factor in factors:
        if factor[0] == op_id:
            return factor[3]
    raise AssertionError(
        f"operator {op_id!r} has no resolved factor for claim "
        f"{affected_claim_id!r} — factors={factors!r}"
    )


def run_ep(sdk):
    """Run EP to convergence over every operator; return {id: confidence}."""
    proj = sdk._get_proj()
    rows = proj.g.query("MATCH (o:Point) WHERE o.is_operator = true RETURN o.id").result_set
    op_ids = [r[0] for r in rows] if rows else []
    ev_rows = proj.g.query(
        "MATCH (n:Point) WHERE n.baseline_set = true AND n.ep_alpha IS NOT NULL "
        "RETURN n.id, n.ep_alpha, n.ep_beta"
    ).result_set
    evidence = {r[0]: (r[1], r[2]) for r in ev_rows} if ev_rows else {}
    ep = TortoiseEP(proj, damping=0.5, n_quad=12, max_iter=50, tol=1e-3, evidence=evidence)
    ep.run(op_ids, max_hops=2)
    rows = proj.g.query(
        "MATCH (n:Point) WHERE n.confidence IS NOT NULL RETURN n.id, n.confidence"
    ).result_set
    return {r[0]: r[1] for r in rows} if rows else {}


def get_conf(result, point_id):
    return result.get(point_id, 0.5)


class TestWeightMovesByDeclaredDecay:
    """AC1 — the resolved weight moves by the computed decay, not by an edge."""

    @pytest.mark.parametrize("strength", SANCTIONED_STRENGTHS)
    def test_resolved_weight_equals_computed_decay(self, strength):
        """w_eff == w * M(strength)**0.5 on the path EP consumes.

        Failing state: the resolved weight equals the undecayed base (4.0)
        instead of ``base * M**0.5`` — i.e. 4.0 != 3.578 (0.10 grades ×0.80,
        sqrt ≈ 0.894) at the weakest sanctioned strength (the first
        parametrisation to RED).
        Reachable: ``mitigate_operator`` writes a real
        ``(op)-[:mitigated_by]->(m)`` edge with ``mitigation_strength`` on a
        real operator; ``_affected_factors`` reads it on this graph.
        Mutation (RED): neutralize the mitigation modulator
        (``mitigation_modulator_for_row``/``_combine_modulators``) in
        ``tortoise/weights.py`` — the edge remains, the weight does not move.
        """
        sdk = fresh_sdk()
        _src, claim, op_id = make_impl_chain(sdk)

        base = resolved_weight(sdk, op_id, claim["id"])
        assert base == pytest.approx(IMPL_BASE_WEIGHT)

        sdk._mitigate_operator(op_id, f"mitigation at {strength}", strength)
        observed = resolved_weight(sdk, op_id, claim["id"])

        expected = _modulated(base, strength)
        assert observed == pytest.approx(expected), (
            f"resolved w_eff must move by the declared decay: "
            f"w={base}, strength={strength}, expected={expected}, "
            f"observed={observed} (edge exists — the weight must MOVE)"
        )
        # The delta is a real numeric decay, not the presence of an edge.
        assert observed < base

    def test_downstream_confidence_moves_with_the_weight(self):
        """The resolved weight delta reaches the propagated posterior (§8).

        Failing state: the mitigated run settles the SAME confidence as the
        unmitigated run (delta below STRONG_DELTA_MIN), because the weight was
        never applied.
        Reachable: the T0 source drives a real EP cascade onto the unevidenced
        downstream claim (the ~0.064 figure was measured pre-v3.47; on the
        v3.47 basis the delta is ~0.058, ~1.9x the conservative 0.03
        threshold).
        Mutation (RED): neuter the strength application — the two runs become
        identical and the delta assertion fails.
        """
        sdk = fresh_sdk()
        _src, claim, op_id = make_impl_chain(sdk)

        conf_unmitigated = get_conf(run_ep(sdk), claim["id"])
        sdk._mitigate_operator(op_id, "major counter-evidence", 0.50)
        conf_mitigated = get_conf(run_ep(sdk), claim["id"])

        assert conf_mitigated < conf_unmitigated, (
            f"strong mitigation must lower downstream confidence: "
            f"unmitigated={conf_unmitigated:.4f}, mitigated={conf_mitigated:.4f}"
        )
        delta = conf_unmitigated - conf_mitigated
        assert delta >= STRONG_DELTA_MIN, (
            f"weight move did not reach the posterior: delta {delta:.4f} < {STRONG_DELTA_MIN}"
        )


class TestNegativeControl:
    """AC2 — with the mitigation removed the weight is undecayed again."""

    def test_removing_the_mitigation_restores_the_undecayed_weight(self):
        """Attribution: the delta is the mitigation's, on the SAME fixture.

        Failing state (two distinct ways):
        (a) ``w_mitigated`` equals the base — the strength was attached but
            never applied → the first assertion fails;
        (b) ``w_restored`` differs from the base — a weight that moved for some
            OTHER reason is not restored by removing only this edge → the
            second assertion fails.
        Reachable: the edge is created by ``mitigate_operator`` and deleted
        here by predicate, touching no node; the operator and claim persist.
        Mutation (RED): neuter the strength application → (a) fails.
        """
        sdk = fresh_sdk()
        _src, claim, op_id = make_impl_chain(sdk)

        base = resolved_weight(sdk, op_id, claim["id"])
        assert base == pytest.approx(IMPL_BASE_WEIGHT)

        sdk._mitigate_operator(op_id, "significant limitation", 0.30)
        w_mitigated = resolved_weight(sdk, op_id, claim["id"])
        expected = _modulated(base, 0.30)
        assert w_mitigated == pytest.approx(expected), (
            f"mitigation did not move the weight: expected {expected}, observed {w_mitigated}"
        )

        # Remove ONLY the ancillary edge; the mitigation Point and the operator
        # stay. A weight that moved for another reason would not return.
        sdk._get_proj().g.query("MATCH (:Point)-[r:mitigated_by]->(:Point) DELETE r")
        w_restored = resolved_weight(sdk, op_id, claim["id"])
        assert w_restored == pytest.approx(base), (
            f"removing the mitigation must restore the undecayed weight: "
            f"base={base}, restored={w_restored} — the delta was not "
            f"attributable to this mitigation"
        )


class TestNonOperatorTargetRefused:
    """AC3 — a mitigation onto a non-operator produces NO weight change and is reported."""

    def test_writer_refuses_non_operator_and_moves_nothing(self):
        """The guard's subject is the edge target; the observable is refusal.

        Failing state: ``mitigate_operator`` returns instead of raising for a
        plain Point — ``pytest.raises`` fails. (A silent accept would leave a
        dead ``mitigated_by`` edge that no EP factor reads, which is exactly
        the "merely exists" failure.)
        Reachable: ``plain`` is a real live Point with ``is_operator`` falsy;
        the call reaches the writer's guard. ``other_op`` is a real operator
        whose resolved weight must be untouched by the refused call.
        Mutation (RED): drop the ``is_operator`` guard in
        ``TortoiseSDK.mitigate_operator``.
        """
        sdk = fresh_sdk()
        plain = make_point(sdk, "A plain claim — not an operator")
        _src, claim, other_op = make_impl_chain(sdk, label="other")

        base = resolved_weight(sdk, other_op, claim["id"])

        with pytest.raises(ValueError, match="not an operator"):
            sdk._mitigate_operator(plain["id"], "must be refused", 0.30)

        # No weight moved.
        after = resolved_weight(sdk, other_op, claim["id"])
        assert after == pytest.approx(base), (
            f"a refused non-operator mitigation moved an operator weight: {base} -> {after}"
        )

    def test_missing_operator_is_reported(self):
        """A missing id is reported, and moves no weight.

        Failing state: ``mitigate_operator`` does not raise for an unknown id.
        Reachable: ``does-not-exist`` resolves to no Point; the writer's
        not-found guard is reached.
        Mutation (RED): drop the not-found guard.
        """
        sdk = fresh_sdk()
        with pytest.raises(ValueError, match="not found"):
            sdk._mitigate_operator("does-not-exist", "nope", 0.30)


class TestBatchComposition:
    """AC5 — a batch of mitigations composes by the declared rule; none nukes the weights."""

    def test_batch_of_mitigated_operators_each_keeps_its_decay(self):
        """3 mitigated operators in one graph: each resolves to its own decay.

        Failing state: every operator resolves to the undecayed base (4.0)
        because the strengths were never applied in the batch.
        Reachable: three independent IMPL chains, each with a real
        ``mitigated_by`` edge at a distinct sanctioned strength; one
        ``_affected_factors`` pass resolves all three.
        Mutation (RED): neuter the strength application.
        """
        sdk = fresh_sdk()
        strengths = {0.10: "a", 0.30: "b", 0.50: "c"}
        chains = {}
        for strength, label in strengths.items():
            _src, claim, op_id = make_impl_chain(sdk, label=label)
            sdk._mitigate_operator(op_id, f"mitigation {label}", strength)
            chains[op_id] = (claim["id"], strength)

        for op_id, (claim_id, strength) in chains.items():
            observed = resolved_weight(sdk, op_id, claim_id)
            expected = _modulated(IMPL_BASE_WEIGHT, strength)
            assert observed == pytest.approx(expected), (
                f"operator {op_id!r} lost its declared decay in the batch: "
                f"strength={strength}, expected={expected}, observed={observed}"
            )

    def test_multiple_mitigation_points_compose_log_additively(self):
        """3 mitigation points compose LOG-ADDITIVELY (ONTOLOGY v3.47 P14).

        The declared rule (weights.py docstring, #16545): modifiers combine
        as the product of each ``M ** eps``, clamped to [0.1, 2.0] — so
        same-side dampeners stack (bounded) and equal pro/con cancel cleanly
        to 1.0. The failing states that must RED this are therefore
        (i) last-wins (the LAST point created carries 0.30) and (ii) the
        superseded pre-v3.47 max-governs rule (strongest alone: 0.50), which
        would give the wrong price for the three live mitigations.
        Reachable: three real mitigation Points with real ``mitigated_by``
        edges on ONE operator, read by the real propagation path.
        Mutation (RED): neuter the strength application (modulator → 1.0,
        weight → 4.0).
        """
        sdk = fresh_sdk()
        _src, claim, op_id = make_impl_chain(sdk)
        proj = sdk._get_proj()
        # Created strongest-first so "last-wins" (0.30) is distinguishable
        # from the declared log-additive composition.
        for strength, mid in ((0.50, "raw-mit-a"), (0.10, "raw-mit-b"), (0.30, "raw-mit-c")):
            proj.g.query(
                "CREATE (m:Point {id:$mid, content:$c, "
                "pointKind:'statement', mitigation_strength:$s, "
                "is_operator:false})",
                params={"mid": mid, "c": f"[MITIGATION] {mid}", "s": strength},
            )
            proj.g.query(
                "MATCH (m:Point {id:$mid}), (o:Point {id:$o}) "
                "CREATE (m)-[:IMPL]->(o), (o)-[:mitigated_by]->(m)",
                params={"mid": mid, "o": op_id},
            )

        observed = resolved_weight(sdk, op_id, claim["id"])

        # v3.47 P14: relevance modifiers combine LOG-ADDITIVELY — the product
        # of each modifier's M ** eps, clamped to [0.1, 2.0] — so same-side
        # dampeners stack (bounded) instead of the pre-v3.47 max-governs rule.
        composed = IMPL_BASE_WEIGHT * (
            (mitigation_factor_for_strength(0.10)
             * mitigation_factor_for_strength(0.30)
             * mitigation_factor_for_strength(0.50)) ** 0.5
        )
        last_wins = _modulated(IMPL_BASE_WEIGHT, 0.30)
        assert observed == pytest.approx(composed), (
            f"batch mitigations must compose by the declared log-additive rule: "
            f"expected {composed}, observed {observed} "
            f"(last-wins would be {last_wins})"
        )
        assert observed != pytest.approx(last_wins)
        # Dampened, never refuted: the composed factor stays inside the band.
        assert observed >= IMPL_BASE_WEIGHT * 0.1

    def test_batch_mitigations_do_not_nuke_downstream_confidence(self):
        """The failure this clause exists to prevent: a batch nuking EP weights.

        Failing state: a downstream confidence collapses to ~0 (or a factor's
        resolved weight falls below the v3.47 band floor, base × 0.1) when
        three mitigations arrive together — the overwrite/nuke failure.
        Reachable: three mitigated operators propagate in one ``run_ep`` pass.
        Mutation (RED): neuter the strength application → the resolved weights
        return to the undecayed base (4.0), so the band-floor pin still passes
        but the per-operator decay pin in the sibling test fails; this test
        REDs when the batch collapses the weights below the band floor.
        """
        sdk = fresh_sdk()
        claims = []
        for strength, label in ((0.10, "a"), (0.30, "b"), (0.50, "c")):
            _src, claim, op_id = make_impl_chain(sdk, label=label)
            sdk._mitigate_operator(op_id, f"mitigation {label}", strength)
            claims.append((claim["id"], op_id))

        confidences = run_ep(sdk)
        for claim_id, op_id in claims:
            w = resolved_weight(sdk, op_id, claim_id)
            assert w >= IMPL_BASE_WEIGHT * 0.1, (
                f"batch mitigation nuked operator {op_id!r}: w={w} fell below "
                f"the band floor {IMPL_BASE_WEIGHT * 0.1}"
            )
            conf = get_conf(confidences, claim_id)
            assert conf > 0.05, (
                f"batch mitigation nuked downstream confidence for {claim_id!r}: {conf:.4f}"
            )


class TestSingleWriterReadOnlyInstrument:
    """AC4 — the instrument READS the weight; it does not race a second writer."""

    def test_resolving_the_weight_is_read_only(self):
        """Repeated resolutions mutate nothing and are stable.

        Failing state: the node/edge counts change across the read, or the
        resolved weight is unstable — which would mean the instrument writes a
        competing value to the same weight (a second writer).
        Reachable: a real operator with a real mitigation edge; the read path
        is ``_affected_factors`` + ``compute_operator_weight``.
        Mutation (RED): make the read path persist a cached weight (a write).
        """
        sdk = fresh_sdk()
        _src, claim, op_id = make_impl_chain(sdk)
        sdk._mitigate_operator(op_id, "significant limitation", 0.30)
        proj = sdk._get_proj()

        def snapshot():
            nodes = proj.g.query("MATCH (n) RETURN count(n)").result_set[0][0]
            edges = proj.g.query("MATCH ()-[r]->() RETURN count(r)").result_set[0][0]
            return nodes, edges

        before = snapshot()
        readings = {resolved_weight(sdk, op_id, claim["id"]) for _ in range(3)}
        readings.add(compute_operator_weight(proj, op_id))
        after = snapshot()

        assert before == after, f"resolving the weight mutated the graph: {before} -> {after}"
        assert len(readings) == 1, (
            f"repeated reads disagreed (a second writer raced the instrument): {readings}"
        )
        assert next(iter(readings)) == pytest.approx(
            _modulated(IMPL_BASE_WEIGHT, 0.30)
        )

    def test_legacy_mitigation_without_strength_uses_the_documented_default(self):
        """A mitigation with no stored strength falls back to the mid-band default.

        Failing state: a legacy mitigation Point (no ``mitigation_strength``)
        leaves the weight undecayed (4.0) instead of the documented default
        (0.30 → ×0.625, sqrt ≈ 0.791 → ~3.162 on the 4.0 base).
        Reachable: a real ``mitigated_by`` edge from a Point that carries no
        strength property, read by the real path.
        Mutation (RED): drop the ``MITIGATION_STRENGTH_DEFAULT`` fallback in
        ``mitigation_factor_for_strength``.
        """
        sdk = fresh_sdk()
        _src, claim, op_id = make_impl_chain(sdk)
        proj = sdk._get_proj()
        proj.g.query(
            "CREATE (m:Point {id:'legacy-mit', content:'[MITIGATION] legacy', "
            "pointKind:'statement', is_operator:false})"
        )
        proj.g.query(
            "MATCH (m:Point {id:'legacy-mit'}), (o:Point {id:$o}) "
            "CREATE (m)-[:IMPL]->(o), (o)-[:mitigated_by]->(m)",
            params={"o": op_id},
        )

        observed = resolved_weight(sdk, op_id, claim["id"])
        expected = _modulated(IMPL_BASE_WEIGHT, MITIGATION_STRENGTH_DEFAULT)
        assert observed == pytest.approx(expected), (
            f"legacy mitigation without strength must use the documented "
            f"default: expected {expected}, observed {observed}"
        )


class TestRetractionStopsTheDampener:
    """#9962 — a mitigation prices the operator from its LIVE state.

    The dampener is read from ``(op)-[:mitigated_by]->(m)``. Until #9962 that
    read had **no status predicate**, so ``retract_point(m)`` changed the node
    and nothing else: the operator kept its mitigation modulator and only
    ``delete_point`` — the tool the terminal-state contract says NOT to use —
    restored the weight. A retracted mitigation that keeps dampening is worse
    than a missing one: the graph reports a confidence nobody can justify and
    nothing discloses it (#9675 step 5, the write pipeline's premise).

    The readers these tests cover, and why they are the RIGHT ones:

    * the WEIGHT — ``compute_operator_weight`` is the only place an operator
      weight is priced (``ep.py`` consumes it through ``_affected_factors``;
      there is no second derivation), so a predicate there covers every EP
      consumer by construction;
    * the POSTERIOR — the retracted state must reach a re-run, not just the
      read, which is why the round-trip asserts the propagated confidence;
    * the WRITE — a mitigation must be born a CURRENT point (#5089), or the
      status predicate has nothing to read on the very nodes it prices.

    MUTATIONS THAT MUST RED:
    * drop the status predicate from the ``mitigated_by`` read → the
      retracted/draft arms keep the damped weight (4.0 != ~2.828 at 0.50);
    * replace the canonical predicate with ``m.status <> 'retracted'`` → the
      draft arm still dampens (a hand-rolled subset is the defect class
      ``tortoise/live.py`` exists to stop);
    * drop ``status:'live'`` from ``mitigate_operator``'s CREATE → the born
      status is absent, not current (#5089).
    """

    def test_retracting_a_mitigation_restores_the_weight(self):
        """The named #9962 test: mitigate → retract → the weight is undamped.

        Failing state (measured on origin/main@4c797596d, 2026-10-25, on the
        pre-v3.47 base-1.0 basis): ``w_eff`` stays 0.5000 after
        ``retract_point`` because the ``mitigated_by`` read has no status
        predicate.
        Reachable: a real ``mitigate_operator`` write on a real IMPL operator,
        then the real ``retract_point`` door, read back by the real
        factor-extraction path.
        """
        sdk = fresh_sdk()
        _src, claim, op_id = make_impl_chain(sdk)

        base = resolved_weight(sdk, op_id, claim["id"])
        assert base == pytest.approx(IMPL_BASE_WEIGHT)

        mid = sdk._mitigate_operator(
            op_id, "the lift was from a leaked test set", strength=0.5)["id"]
        assert resolved_weight(sdk, op_id, claim["id"]) == pytest.approx(
            _modulated(base, 0.5))

        sdk._retract_point(mid)
        assert sdk._get_point(mid)["status"] == "retracted"

        after = resolved_weight(sdk, op_id, claim["id"])
        assert after == pytest.approx(base), (
            f"a RETRACTED mitigation still dampens: base={base}, "
            f"after retraction={after}"
        )

    def test_retraction_restores_the_downstream_posterior(self):
        """O/I/T 2: the round-trip returns the claim to its pre-mitigation belief.

        Failing state: the post-retraction run settles the mitigated
        confidence, because the retracted mitigation still dampens.
        Reachable: three ``run_ep`` passes over the same chain — unmitigated,
        mitigated, post-retraction. ``retract_point`` marks the operator's
        inputs dirty through ``_reverse_bfs_neighbors``' back-link branch, so
        the third pass is a real recompute, not a cached number.
        """
        sdk = fresh_sdk()
        _src, claim, op_id = make_impl_chain(sdk)

        conf_before = get_conf(run_ep(sdk), claim["id"])
        mid = sdk._mitigate_operator(op_id, "major counter-evidence", strength=0.50)["id"]
        conf_mitigated = get_conf(run_ep(sdk), claim["id"])
        assert conf_mitigated < conf_before, (
            f"mitigation must lower the posterior: {conf_before:.4f} -> {conf_mitigated:.4f}"
        )

        sdk._retract_point(mid)
        conf_after = get_conf(run_ep(sdk), claim["id"])
        assert conf_after == pytest.approx(conf_before, abs=1e-3), (
            f"retracting the mitigation must restore the pre-mitigation "
            f"posterior: before={conf_before:.6f}, mitigated={conf_mitigated:.6f}, "
            f"after retraction={conf_after:.6f}"
        )

    def test_a_draft_mitigation_does_not_dampen(self):
        """The SAME predicate's other half: a draft never prices a live posterior.

        Failing state: a draft mitigation dampens, because the read has no
        status predicate at all. This is the arm that distinguishes the
        canonical ``_live_only`` predicate from a hand-rolled
        ``status <> 'retracted'`` — #780's rule is that drafts never
        contribute to live belief, and a mitigation is a contribution.
        Reachable: ``mitigate_operator`` writes a real mitigation; the graph
        then records it as ``draft`` exactly as a staged extraction would.
        """
        sdk = fresh_sdk()
        _src, claim, op_id = make_impl_chain(sdk)
        base = resolved_weight(sdk, op_id, claim["id"])
        mid = sdk._mitigate_operator(op_id, "staged, not yet reviewed", strength=0.50)["id"]

        proj = sdk._get_proj()
        proj.g.query(
            "MATCH (m:Point {id:$mid}) SET m.status = 'draft'", params={"mid": mid})
        observed = resolved_weight(sdk, op_id, claim["id"])
        assert observed == pytest.approx(base), (
            f"a DRAFT mitigation dampens a live operator: base={base}, "
            f"observed={observed}"
        )

    @pytest.mark.parametrize("terminal", ["superseded", "archived", "deprecated"])
    def test_every_terminal_status_stops_dampening(self, terminal):
        """The read pins the WHOLE vocabulary, not just ``retracted``.

        Failing state pre-#9962: no predicate at all, so every arm damped. What
        this arm adds is the discrimination a hand-rolled subset cannot pass:
        ``live._terminal_excluded`` is the canonical set, and a fix written as
        ``m.status <> 'retracted'`` would leave this arm green for the wrong
        reason while ``superseded``/``archived``/``deprecated`` kept dampening
        (the #2901 defect class ``live.py`` exists to stop).
        """
        sdk = fresh_sdk()
        _src, claim, op_id = make_impl_chain(sdk)
        base = resolved_weight(sdk, op_id, claim["id"])
        mid = sdk._mitigate_operator(op_id, f"{terminal} mitigation", 0.50)["id"]
        assert resolved_weight(sdk, op_id, claim["id"]) == pytest.approx(
            _modulated(base, 0.50))

        sdk._get_proj().g.query(
            "MATCH (m:Point {id:$m}) SET m.status = $st",
            params={"m": mid, "st": terminal})
        assert resolved_weight(sdk, op_id, claim["id"]) == pytest.approx(base), (
            f"a {terminal} mitigation still dampens: the dampener read is not "
            "using the canonical terminal vocabulary")

    def test_the_legacy_outdated_flag_stops_dampening(self):
        """``invalidate_point`` writes ``outdated=true`` and leaves status.

        The second dead-marker arm of the canonical predicate; a status-only
        predicate (``m.status <> 'retracted'``, or even a full status SET) would
        keep damping a node invalidated the legacy way.
        """
        sdk = fresh_sdk()
        _src, claim, op_id = make_impl_chain(sdk)
        base = resolved_weight(sdk, op_id, claim["id"])
        sdk._mitigate_operator(op_id, "legacy invalidated", 0.50)
        assert resolved_weight(sdk, op_id, claim["id"]) == pytest.approx(
            _modulated(base, 0.50))

        sdk._get_proj().g.query(
            "MATCH (m:Point)-[:mitigated_by]-(:Point {id:$op}) "
            "SET m.outdated = true", params={"op": op_id})
        assert resolved_weight(sdk, op_id, claim["id"]) == pytest.approx(base), (
            "an outdated=true mitigation still dampens: the dampener read "
            "dropped the legacy flag arm of the terminal predicate")


class TestMitigationIsBornCurrent:
    """#9962 target 2 / #5089 — the mitigation write must produce a live Point.

    Measured before the fix: ``mitigate_operator``'s reply has no ``status``
    key and ``get_point(mid)['status'] is None`` — neither ``draft`` nor
    ``live``, so the point is unclassified for every surface that reads
    ``status`` (#6107's root, on the mitigation door this time).
    """

    def test_mitigate_operator_reports_a_current_status(self):
        """Failing state: ``status`` is absent (``None``) on the created node.

        Reachable: the real ``mitigate_operator`` create path; the assertion
        reads the WRITER's reply and the NODE, so a reply-only patch cannot
        fake it.
        """
        sdk = fresh_sdk()
        _src, _claim, op_id = make_impl_chain(sdk)

        reply = sdk._mitigate_operator(op_id, "significant limitation", 0.30)
        assert reply.get("status") in ("draft", "live"), (
            f"mitigate_operator's reply must carry a current status, got "
            f"{reply.get('status')!r}"
        )
        assert sdk._get_point(reply["id"])["status"] == reply["status"]

    def test_re_mitigating_a_retracted_mitigation_dampens_again(self):
        """The WRITER's idempotency lookup honours the same terminal state.

        This is the second reader of ``mitigated_by`` and the one the retraction
        tests above leave uncovered: ``mitigate_operator`` re-uses an existing
        mitigation instead of minting a duplicate. Once the read prices
        ``m.status``, updating a RETRACTED node in place would report success
        and dampen nothing (measured before this guard on the pre-v3.47
        base-1.0 basis: weight stayed 1.0000 with the node still
        ``retracted``) — the same silent no-op the missing
        status caused. Retraction is terminal, so the node is not revived: the
        re-assertion is a NEW mitigation Point and the retracted one keeps its
        history, which the live log-additive read then ignores.
        """
        sdk = fresh_sdk()
        _src, claim, op_id = make_impl_chain(sdk)
        base = resolved_weight(sdk, op_id, claim["id"])

        first = sdk._mitigate_operator(op_id, "the lift was from a leaked test set", 0.50)
        sdk._retract_point(first["id"])
        assert resolved_weight(sdk, op_id, claim["id"]) == pytest.approx(base)

        again = sdk._mitigate_operator(op_id, "a clean re-run reproduced the lift", 0.30)
        assert again["id"] != first["id"], (
            "a re-assertion must mint a new mitigation — reviving a retracted "
            "one in place would reverse the terminal-state contract"
        )
        assert sdk._get_point(first["id"])["status"] == "retracted"
        assert again["status"] in ("draft", "live")
        observed = resolved_weight(sdk, op_id, claim["id"])
        assert observed == pytest.approx(
            _modulated(base, 0.30)), (
            f"re-mitigating after a retraction dampened nothing: base={base}, "
            f"observed={observed}"
        )


# ── #9962 round 2: the retraction must be durable on EVERY route ──────
#
# The predicate in ``weights.py`` (and the writer's "mint, never revive"
# lookup) settled the SDK caller's view. These four read the routes that
# bypass a caller — a bundle redelivery, the hosted commit reconcile, and the
# two display surfaces — because a guarantee that holds on the direct-call
# door only is not the guarantee #9962 states ("retract_point and delete_point
# differ only in what they remove").

def _ingest_mitigation_bundle(strength: float = 0.50,
                              reason: str = "p1 is unreliable") -> dict:
    """The crash-retry / redelivery shape (INGEST_CONTRACT §7): one connection
    carrying a mitigation."""
    return {
        "points": [
            {"ref": "p1", "kind": "claim", "content": "A implies B."},
            {"ref": "p2", "kind": "claim", "content": "B."},
        ],
        "entities": [], "sources": [],
        "connections": [
            {"from": "p1", "to": "p2", "operator": "IMPL",
             "mitigation": {"reason": reason, "strength": strength}},
        ],
    }


def _ingest_mitigation_rows(sdk, op_id: str):
    """(id, status, strength) of every mitigation attached to ``op_id``."""
    return sdk._get_proj().g.query(
        "MATCH (op:Point {id:$op})-[:mitigated_by]->(m:Point) "
        "RETURN m.id, m.status, m.mitigation_strength ORDER BY m.id",
        params={"op": op_id},
    ).result_set


def _mitigates_payload(src_id: str, dst_id: str, strength: float):
    """A commit payload whose only record is a MITIGATES re-assertion."""
    from tortoise.commit_schema import (
        CommitPayload,
        ExtractorInfo,
        Operator,
        OperatorTarget,
        Telemetry,
        TelemetryExtractor,
        TelemetryModel,
    )

    session = f"s-9962-{uuid.uuid4().hex[:8]}"
    return CommitPayload(
        session_id=session,
        client_commit_id=f"ccid-{session}",
        captured_at="2026-01-01T00:00:00Z",
        extractor=ExtractorInfo(
            version="value@1.0.0", mode="byok", calibration_version="v3"),
        operators=[Operator(
            src=src_id, dst=dst_id, op_type="MITIGATES",
            target=OperatorTarget(src=src_id, dst=dst_id), strength=strength)],
        telemetry=Telemetry(
            extractor=TelemetryExtractor(version="value@1.0.0", mode="byok"),
            model=TelemetryModel(provider="anthropic", id="claude-3-7"),
        ),
    )


class TestTheRetractionIsDurableOnEveryRoute:
    """#9962 — a WITHDRAWN mitigation stays withdrawn, and NEW evidence still lands.

    Two opposite halves, and every test here holds one of them: a machine
    REDELIVERY of the assertion a withdrawn node already records writes nothing
    on either route, while a DIFFERENT assertion is new evidence and must reach
    the writer (so the guard cannot be "fixed" by suppressing writes). Each
    test reads an observable the pre-#9962 code path cannot produce, on a route
    a direct SDK caller does not go through.

    MUTATIONS THAT MUST RED:
    * drop the terminal arm from ``_apply_ingest_mitigation``'s ``prior`` read
      → the redelivery re-mints a live mitigation (2 rows, weight ~2.828, silent);
    * make the guard fire on "everything attached is terminal" alone (round 2's
      defect) → a DIFFERENT assertion is swallowed and
      ``test_a_new_assertion_on_a_withdrawn_operator_is_written`` reds;
    * read an ABSENT stored strength as "different" (the predicate before this
      round) → a redelivery against a strength-less legacy mitigation mints a
      duplicate beside the withdrawn node (``test_a_redelivery_of_a_
      strengthless_legacy_mitigation_is_a_redelivery``);
    * drop the liveness predicate from ``_load_commit_graph_state``'s MITIGATES
      count → the record reconciles ``merge`` and the operator stays undamped;
    * key that count on a CURRENT mitigation only (round 2's other mutation) → a
      redelivery re-mints on the hosted route
      (``test_hosted_commit_redelivery_does_not_reinstate_a_retraction``);
    * drop ``_live_only`` from ``why.py``'s optional mitigation leg → the
      why-block names the retracted node (lowest ULID wins the tie-break);
    * drop it from ``_state_mitigations`` → the state view reports a dampening
      the engine no longer applies.

    NOT pinned here, stated so a reader does not assume otherwise: the hosted
    key's arm 1 is satisfied by ANY current mitigation, so a DIFFERENT assertion
    against an operator that still carries a live mitigation reconciles
    ``merge`` with no write there while ``ingest`` rewrites the live node in
    place. That divergence predates #9962 (see ``live.same_mitigation_
    assertion``'s scope note).
    """

    def test_ingest_redelivery_does_not_reinstate_a_retraction(self):
        """A redelivery is NOT a re-assertion: no revive, no duplicate, no write.

        Failing state (measured pre-fix): after ``retract_point``, a second
        ``ingest`` of the same bundle minted a second, LIVE mitigation — the
        operator was damped back to ~2.828 by a machine retry, with
        ``warnings == []`` because the change-warning compares against the
        (identical) retracted row. That also falsified INGEST_CONTRACT §3.2
        key 6's "never duplicated".
        """
        sdk = fresh_sdk()
        first = sdk._ingest(_ingest_mitigation_bundle())
        op_id = first["ids"]["connections"][0]
        assert isinstance(op_id, str), first["ids"]["connections"]
        # The dampener READ, not the factor-extraction path: ingest creates its
        # points `draft`-or-live per promotion policy, and a draft claim strips
        # the operator's factor entirely (`_affected_factors`, #780) — the
        # dampener read is the observable that isolates this route.
        proj = sdk._get_proj()
        rows = _ingest_mitigation_rows(sdk, op_id)
        assert len(rows) == 1, rows
        mid = rows[0][0]
        assert compute_operator_weight(proj, op_id) == pytest.approx(
            _modulated(IMPL_BASE_WEIGHT, 0.50))

        sdk._retract_point(mid)
        assert sdk._get_point(mid)["status"] == "retracted"
        assert compute_operator_weight(proj, op_id) == pytest.approx(IMPL_BASE_WEIGHT)

        second = sdk._ingest(_ingest_mitigation_bundle())
        assert second["ids"]["connections"] == [op_id], (
            "the operator must dedup — the mitigation is applied to the SAME "
            f"operator: {second['ids']['connections']}")

        rows_after = _ingest_mitigation_rows(sdk, op_id)
        assert len(rows_after) == 1, (
            "a redelivery after a retraction must not duplicate the "
            f"mitigation Point: {rows_after}")
        assert rows_after[0][0] == mid
        assert rows_after[0][1] == "retracted", (
            f"a redelivery revived a withdrawn mitigation: {rows_after}")
        after = compute_operator_weight(proj, op_id)
        assert after == pytest.approx(IMPL_BASE_WEIGHT), (
            "a crash-retry reinstated a retraction a human made: "
            f"undamped={IMPL_BASE_WEIGHT}, after redelivery={after}")
        assert second["warnings"] == [], second["warnings"]

    def test_a_redelivery_of_a_strengthless_legacy_mitigation_is_a_redelivery(
            self):
        """An ABSENT stored strength IS the documented 0.30 — not "unknown".

        A pre-convention / imported mitigation may carry no
        ``mitigation_strength``, and ``weights.mitigation_factor_for_strength``
        prices that at ``MITIGATION_STRENGTH_DEFAULT`` (0.30) — so the assertion
        the withdrawn node records is ``(reason, 0.30)`` and a redelivery at
        0.30 matches it.

        Failing state (measured at the predicate before this arm): a NULL stored
        strength compared as "different", the guard fell through,
        ``mitigate_operator`` minted a LIVE duplicate beside the withdrawn node,
        and a machine redelivery reinstated the retraction — the one hole left
        in "a human ``retract_point`` is never undone by a redelivery". The
        observable is the ROW SET, not the weight: a duplicate at the same
        strength would re-damp by exactly what the withdrawn node priced, so
        only the row count and the surviving id discriminate.
        """
        sdk = fresh_sdk()
        first = sdk._ingest(_ingest_mitigation_bundle())
        op_id = first["ids"]["connections"][0]
        assert isinstance(op_id, str), first["ids"]["connections"]
        proj = sdk._get_proj()
        reason = "p1 is unreliable"
        # Remove the mitigation the ingest wrote and plant the LEGACY shape this
        # case is about: a mitigation Point with no `mitigation_strength` at
        # all (the shape pre-convention imports carry, #9262's neighbour).
        for written, _status, _strength in _ingest_mitigation_rows(sdk, op_id):
            sdk._delete_point(written)
        legacy_id = f"legacy-mit-{uuid.uuid4().hex[:10]}"
        proj.g.query(
            "MATCH (op:Point {id:$op}) "
            "CREATE (m:Point {id:$mid, content:$c, pointKind:'statement', "
            "is_operator:false, status:'live'}), "
            "(m)-[:IMPL]->(op), (op)-[:mitigated_by]->(m)",
            params={"op": op_id, "mid": legacy_id,
                    "c": f"[MITIGATION] {reason}"},
        )
        rows = _ingest_mitigation_rows(sdk, op_id)
        assert [(r[0], r[2]) for r in rows] == [(legacy_id, None)], rows
        assert compute_operator_weight(proj, op_id) == pytest.approx(
            _modulated(IMPL_BASE_WEIGHT, MITIGATION_STRENGTH_DEFAULT)), (
            "the dampener must price the strength-less mitigation at the "
            "documented default — that reading is what makes 0.30 its "
            "assertion")

        sdk._retract_point(legacy_id)
        assert compute_operator_weight(proj, op_id) == pytest.approx(IMPL_BASE_WEIGHT)

        sdk._ingest(_ingest_mitigation_bundle(
            strength=MITIGATION_STRENGTH_DEFAULT, reason=reason))
        rows_after = _ingest_mitigation_rows(sdk, op_id)
        assert len(rows_after) == 1, (
            "a redelivery at the documented default strength must not mint a "
            f"duplicate beside the withdrawn mitigation: {rows_after}")
        assert rows_after[0][0] == legacy_id
        assert rows_after[0][1] == "retracted", (
            f"a redelivery revived a withdrawn mitigation: {rows_after}")
        assert compute_operator_weight(proj, op_id) == pytest.approx(IMPL_BASE_WEIGHT), (
            "a redelivery reinstated a retraction on a legacy mitigation")

    def test_hosted_commit_re_assertion_reaches_the_mitigation_writer(self):
        """The hosted route must not swallow a re-assertion as ``merge``.

        Failing state (measured pre-fix): the MITIGATES key was satisfied by
        the RETRACTED node (``count(m)`` had no status predicate), so
        ``reconcile_payload`` classified the record ``merge``, only
        ``action == "new"`` records reach ``apply_payload_operators``, and the
        caller got a 200 with zero writes and an undamped operator.
        """
        from tortoise.commit_ops import apply_payload_operators
        from tortoise.commit_schema import reconcile_payload
        from tortoise.hosted_api import _load_commit_graph_state

        sdk = fresh_sdk()
        src, claim, op_id = make_impl_chain(sdk)
        base = resolved_weight(sdk, op_id, claim["id"])
        mid = sdk._mitigate_operator(
            op_id, "the lift was from a leaked test set", 0.50)["id"]
        sdk._retract_point(mid)
        assert resolved_weight(sdk, op_id, claim["id"]) == pytest.approx(base)

        payload = _mitigates_payload(src["id"], claim["id"], 0.30)
        state = _load_commit_graph_state(sdk, payload)
        assert (src["id"], claim["id"], "MITIGATES") not in state.operators, (
            "a WITHDRAWN mitigation satisfies the MITIGATES MERGE key: "
            f"{state.operators}")

        reconciled = reconcile_payload(payload, state)
        new_ops = [r.operator for r in reconciled.operators if r.action == "new"]
        assert [o.op_type for o in new_ops] == ["MITIGATES"], (
            "the re-assertion never reached the writer: "
            f"{[(r.operator.op_type, r.action) for r in reconciled.operators]}")

        apply_payload_operators(
            sdk._get_proj(), sdk, new_ops,
            point_content_by_id=lambda _pid: "a clean re-run reproduced the lift")
        damped = resolved_weight(sdk, op_id, claim["id"])
        assert damped == pytest.approx(_modulated(base, 0.30)), (
            "the hosted commit dropped the re-asserted mitigation: "
            f"base={base}, after re-assertion={damped}")
        assert sdk._get_point(mid)["status"] == "retracted", (
            "the re-assertion revived the withdrawn node instead of minting")

    def test_why_block_names_the_live_mitigation_not_the_withdrawn_one(self):
        """The explanation must match the arithmetic.

        Failing state (measured pre-fix): ``assemble_why_blocks`` reported
        ``mitigation: "the lift was from a leaked test set"`` — the RETRACTED
        node — while ``compute_operator_weight`` priced the live one, because
        the optional ``mitigated_by`` leg had no status predicate and the
        tie-break takes the LOWEST id (ULIDs ascend, so the oldest = the dead
        one).
        """
        from tortoise.why import assemble_why_blocks

        sdk = fresh_sdk()
        _src, claim, op_id = make_impl_chain(sdk)
        base = resolved_weight(sdk, op_id, claim["id"])
        first = sdk._mitigate_operator(
            op_id, "the lift was from a leaked test set", 0.50)["id"]
        sdk._retract_point(first)
        second = sdk._mitigate_operator(
            op_id, "a clean re-run reproduced the lift", 0.30)["id"]
        assert second != first
        assert resolved_weight(sdk, op_id, claim["id"]) == pytest.approx(
            _modulated(base, 0.30)), "the live mitigation must price"

        blocks = assemble_why_blocks(sdk._get_proj(), [claim["id"]])
        chain = blocks.get(claim["id"], {}).get("support_chain") or []
        assert chain, "the support chain must be assembled for this assertion"
        named = [s.get("mitigation") for s in chain]
        assert named == ["a clean re-run reproduced the lift"], (
            "the why layer names a mitigation the dampener does not price "
            f"(retracted text first): {named}")

    def test_state_view_does_not_present_a_withdrawn_mitigation(self):
        """``recall_state``'s mitigation context is the DAMPENING set.

        Failing state (measured pre-fix): ``_state_mitigations`` returned the
        retracted mitigation at its live strength (no status predicate, no
        ``status`` key), so the state view disclosed a dampening the engine no
        longer applies — the mirror of the defect #9962 fixes in the weight.
        The draft arm pins ``_live_only`` (not a terminal-only predicate):
        ``search_engine`` publishes ``m.status``, so the two display surfaces
        must agree on what counts as live.
        """
        sdk = fresh_sdk()
        _src, claim, op_id = make_impl_chain(sdk)
        mid = sdk._mitigate_operator(op_id, "leaked test set", 0.50)["id"]

        def shown():
            return [m["id"] for m in
                    sdk._state_mitigations({claim["id"]: [{"id": op_id}]}).get(
                        claim["id"], [])]

        assert shown() == [mid], "a live mitigation must still be surfaced"

        sdk._retract_point(mid)
        assert shown() == [], "the state view surfaced a RETRACTED mitigation"

        staged = sdk._mitigate_operator(op_id, "staged, not yet reviewed", 0.50)["id"]
        assert shown() == [staged], "the re-assertion's live mitigation is hidden"
        sdk._get_proj().g.query(
            "MATCH (m:Point {id:$m}) SET m.status = 'draft'", params={"m": staged})
        assert shown() == [], "the state view surfaced a DRAFT mitigation"

    def test_a_new_assertion_on_a_withdrawn_operator_is_written(self):
        """A redelivery is skipped by ASSERTION, never by arrival.

        Failing state at the round-2 head: the "every attachment is terminal"
        arm returned BEFORE the writer whatever the submission said, so a
        LATER bundle carrying a DIFFERENT mitigation for the same operator
        (different reason AND strength — the shape INGEST_CONTRACT §13 row 8
        promises is written) produced no Point, no edge, no batch stamp and no
        warning. A warned update became a silent no-op.
        """
        sdk = fresh_sdk()
        first = sdk._ingest(_ingest_mitigation_bundle())
        op_id = first["ids"]["connections"][0]
        proj = sdk._get_proj()
        mid = _ingest_mitigation_rows(sdk, op_id)[0][0]
        assert compute_operator_weight(proj, op_id) == pytest.approx(
            _modulated(IMPL_BASE_WEIGHT, 0.50))
        sdk._retract_point(mid)
        assert compute_operator_weight(proj, op_id) == pytest.approx(IMPL_BASE_WEIGHT)

        second = sdk._ingest(_ingest_mitigation_bundle(
            strength=0.30, reason="the audit found p1 reliable after all"))
        assert second["ids"]["connections"] == [op_id]

        rows = _ingest_mitigation_rows(sdk, op_id)
        assert len(rows) == 2, (
            "a DIFFERENT assertion on a withdrawn operator was dropped: " f"{rows}")
        live = [r for r in rows if r[1] == "live"]
        assert len(live) == 1, rows
        assert compute_operator_weight(proj, op_id) == pytest.approx(
            _modulated(IMPL_BASE_WEIGHT, 0.30)), (
            "the new bundle's mitigation never priced the operator")
        assert any(w.startswith("mitigation_strength_change:") and w.endswith("->0.3")
                   for w in second["warnings"]), (
            "the divergence from the withdrawn mitigation was not disclosed: "
            f"{second['warnings']}")

    def test_hosted_commit_redelivery_does_not_reinstate_a_retraction(self):
        """The hosted door decides on the assertion too — a re-extraction is not
        a human re-assertion.

        Failing state at the round-2 head: the MITIGATES key counted only
        CURRENT mitigations, so after a retraction the IDENTICAL record
        reconciled ``new`` and ``mitigate_operator`` minted a fresh live
        mitigation. A re-extraction of the same corpus (same record, new
        ``client_commit_id``, so the L1 dedup does not cover it) therefore
        silently reinstated a dampening a human withdrew — the exact harm the
        ingest guard exists to prevent, and the opposite of what ingest does
        with the same record. A DIFFERENT assertion is still new evidence and
        must still be written.
        """
        from tortoise.commit_ops import apply_payload_operators
        from tortoise.commit_schema import reconcile_payload
        from tortoise.hosted_api import _load_commit_graph_state

        sdk = fresh_sdk()
        proj = sdk._get_proj()
        src, claim, op_id = make_impl_chain(sdk)
        base = resolved_weight(sdk, op_id, claim["id"])

        def land(payload):
            state = _load_commit_graph_state(sdk, payload)
            new_ops = [r.operator for r in reconcile_payload(payload, state).operators
                       if r.action == "new"]
            apply_payload_operators(proj, sdk, new_ops)
            return state

        def mitigation_rows():
            return proj.g.query(
                "MATCH (op:Point {id:$op})-[:mitigated_by]->(m:Point) "
                "RETURN m.id, m.status", params={"op": op_id},
            ).result_set

        land(_mitigates_payload(src["id"], claim["id"], 0.50))
        rows = mitigation_rows()
        assert len(rows) == 1, rows
        mid = rows[0][0]
        assert resolved_weight(sdk, op_id, claim["id"]) == pytest.approx(
            _modulated(base, 0.50))

        sdk._retract_point(mid)
        assert resolved_weight(sdk, op_id, claim["id"]) == pytest.approx(base)

        # (a) the SAME assertion arrives again: a re-delivery, not a re-assertion.
        redelivery = _mitigates_payload(src["id"], claim["id"], 0.50)
        state = _load_commit_graph_state(sdk, redelivery)
        assert (src["id"], claim["id"], "MITIGATES") in state.operators, (
            "an assertion the graph already records must reconcile as applied: "
            f"{state.operators}")
        land(redelivery)
        assert len(mitigation_rows()) == 1, (
            "a re-extraction duplicated the mitigation: " f"{mitigation_rows()}")
        assert resolved_weight(sdk, op_id, claim["id"]) == pytest.approx(base), (
            "a re-extraction reinstated a retraction a human made")

        # (b) a DIFFERENT assertion is new evidence and still reaches the writer.
        assert (src["id"], claim["id"], "MITIGATES") not in (
            _load_commit_graph_state(
                sdk, _mitigates_payload(src["id"], claim["id"], 0.30)
            ).operators), "a DIFFERENT strength must not be treated as applied"
        land(_mitigates_payload(src["id"], claim["id"], 0.30))
        assert len(mitigation_rows()) == 2, mitigation_rows()
        assert resolved_weight(sdk, op_id, claim["id"]) == pytest.approx(
            _modulated(base, 0.30)), (
            "the re-assertion's mitigation never priced the operator")

    def test_why_tradeoffs_leg_hides_a_withdrawn_mitigation(self):
        """The SECOND ``mitigated_by`` leg in ``why.py`` had no predicate either.

        Failing state pre-fix: ``_TRADEOFFS_CYPHER``'s ``OPTIONAL MATCH
        (op)-[:mitigated_by]->(m:Point)`` read any status, so a decision
        point's ``tradeoffs[]`` presented a WITHDRAWN mitigation as the
        alternative's explanation — the same block whose ``support_chain`` the
        parallel test above proves is filtered, so one response could state two
        different things about the same operator.
        """
        from tortoise.why import assemble_why_blocks

        sdk = fresh_sdk()
        proj = sdk._get_proj()
        dec = make_point(sdk, "Re-raise the price or hold it?", kind="decision")
        opt1 = make_point(sdk, "alternative: re-raise", kind="option")
        opt2 = make_point(sdk, "alternative: hold", kind="option")
        op1 = sdk._create_operator("IMPL", dec["id"], [opt1["id"]])["id"]
        sdk._create_operator("IMPL", dec["id"], [opt2["id"]])
        mid = sdk._mitigate_operator(op1, "QA gate + staged rollout", 0.50)["id"]

        def named():
            blocks = assemble_why_blocks(proj, [dec["id"]])
            tradeoffs = blocks.get(dec["id"], {}).get("tradeoffs") or []
            assert len(tradeoffs) >= 2, tradeoffs
            return {t["point_id"]: t.get("mitigation") for t in tradeoffs}

        assert named()[opt1["id"]] == "QA gate + staged rollout", (
            "a live mitigation must still explain its alternative: "
            f"{named()}")

        sdk._retract_point(mid)
        assert named()[opt1["id"]] is None, (
            "the tradeoffs leg presents a WITHDRAWN mitigation as the "
            f"alternative's explanation: {named()}")

        sdk._mitigate_operator(op1, "communicate the delay", 0.30)
        assert named()[opt1["id"]] == "communicate the delay", (
            "the tradeoffs leg must surface the CURRENT mitigation: " f"{named()}")


class TestTheAssertionIdentity:
    """``live.same_mitigation_assertion`` — the pair, and the absent-strength rule.

    Pure (no graph), so it pins the predicate the two write doors share without
    going through either of them. The end-to-end consequence lives in
    ``TestTheRetractionIsDurableOnEveryRoute::test_a_redelivery_of_a_
    strengthless_legacy_mitigation_is_a_redelivery``.
    """

    def test_an_absent_stored_strength_is_the_documented_default(self):
        """NO stored strength reads as ``MITIGATION_STRENGTH_DEFAULT`` (0.30).

        Failing state (pre-fix): the predicate required
        ``stored_strength is not None``, so the first two assertions returned
        False and the third/fourth were green for the wrong reason.
        """
        assert same_mitigation_assertion("[MITIGATION] R", None, "R", 0.30)
        assert same_mitigation_assertion(
            "[MITIGATION] R", None, "R", MITIGATION_STRENGTH_DEFAULT)
        assert not same_mitigation_assertion("[MITIGATION] R", None, "R", 0.40)
        assert not same_mitigation_assertion(
            "[MITIGATION] R", None, "OTHER", 0.30)

    def test_an_unrepresentable_stored_strength_is_never_a_silent_match(self):
        """"Absent" has a documented reading; "uncoercible" does not."""
        assert not same_mitigation_assertion("[MITIGATION] R", "n/a", "R", 0.30)
        assert not same_mitigation_assertion(
            "[MITIGATION] R", object(), "R", 0.30)
