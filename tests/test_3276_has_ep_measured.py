"""Issue #3276 — ``has_ep`` must mean "EP MEASURED this claim".

Pre-fix, the serialized ``has_ep`` predicate was
``posterior_alpha IS NOT NULL OR ep_alpha IS NOT NULL`` — "a persisted prior
exists". #2199 stamps a kind-derived baseline (``ep_alpha=3, ep_beta=1``,
``baseline_set=true``, ``baseline_source='system-default'``) on every decide
part created without an explicit status, so a NEVER-measured ``decision``
read:

    {'confidence_mean': 0.75, 'has_ep': True, 'evidence': {'total': 0}}

while an equally unmeasured ``observation`` read the neutral Beta(1,1)
0.5 / has_ep False. The #2206 relevance gate
(``has_ep AND confidence_mean >= 0.5``) therefore counted every
never-measured decision as "we already decided this".

The honest contract under test (three-state, unambiguous):

    measured=True                    → EP measured (real posterior flushed)
    measured=False, baseline=True    → prior-only (declared baseline; the
                                       confidence_mean is the PRIOR mean —
                                       never presented as measured)
    measured=False, baseline=False   → unmeasured (neutral 0.5)

MUST run against a live FalkorDB (Docker). Test-prefixed isolated graph.
"""
from __future__ import annotations

import os
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest

from tests import _live_utils
from tortoise.sdk import TortoiseSDK
from tortoise.search_engine import (
    annotate_ep_batch,
    ep_measurement_state,
)

# Requires live FalkorDB (Docker). Skip gracefully when unavailable.
_GRAPH = f"tortoise_test_3276hasep_{uuid.uuid4().hex[:8]}"
_DB_URI = _live_utils.docker_uri(_GRAPH)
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
    pass
finally:
    if _OLD_URI is not None:
        os.environ["TORTOISE_DB_URI"] = _OLD_URI
    else:
        os.environ.pop("TORTOISE_DB_URI", None)

pytestmark = pytest.mark.skipif(
    not FALKORDB_AVAILABLE, reason="Live FalkorDB (Docker) not available")


@pytest.fixture(autouse=True)
def _isolated_db_uri():
    """Point THIS test at its own uniquely-named docker graph (#176 leak guard)."""
    _old = os.environ.get("TORTOISE_DB_URI")
    os.environ["TORTOISE_DB_URI"] = _DB_URI
    yield
    if _old is not None:
        os.environ["TORTOISE_DB_URI"] = _old
    else:
        os.environ.pop("TORTOISE_DB_URI", None)


def _fresh_sdk():
    """SDK bound to the isolated docker graph."""
    sdk = TortoiseSDK(db_path=None, namespace=None)
    sdk._db_uri = _DB_URI
    sdk._proj = None  # force re-init on first use
    return sdk


def _raw(sdk, pid):
    return sdk._get_proj().g.query(
        "MATCH (n:Point {id:$id}) RETURN n.ep_alpha, n.ep_beta, "
        "  coalesce(n.baseline_set, false), n.baseline_source, "
        "  n.posterior_alpha, n.posterior_beta, n.status, n.pointKind",
        params={"id": pid},
    ).result_set[0]


def _system_default_decision(sdk, content):
    """Prior-only decision carrying an explicit Beta(3, 1) baseline (mean 0.75)
    with no EP posterior. Under ONTOLOGY v3.47 (P1), decide parts no longer
    auto-stamp the retired #2199 default at creation, so we seed the prior-only
    fixture explicitly to keep the #3276 measurement-state tests exercising the
    exact baseline-vs-measured contract."""
    pid = sdk._create_point(kind="decision", content=content)["id"]
    sdk._set_point_baseline(pid, 3.0, 1.0, source="system-default")
    return pid


class TestMeasurementStateHelper:
    """The pure Python twin matches the Cypher predicate."""

    def test_three_states(self):
        assert ep_measurement_state(
            posterior_alpha=22.0, ep_alpha=None, baseline_set=False) == "measured"
        # legacy EP prior (no baseline flag) is a measurement (back-compat)
        assert ep_measurement_state(
            posterior_alpha=None, ep_alpha=9.0, baseline_set=False) == "measured"
        # #2199 baseline, never EP'd → prior-only
        assert ep_measurement_state(
            posterior_alpha=None, ep_alpha=3.0, baseline_set=True) == "baseline"
        assert ep_measurement_state(
            posterior_alpha=None, ep_alpha=None, baseline_set=False) == "unmeasured"


class TestUnmeasuredBaselineDecision:
    """The bug: a never-measured decide part must NOT read has_ep=True."""

    def test_system_default_baseline_decision_is_not_measured(self):
        sdk = _fresh_sdk()
        try:
            pid = _system_default_decision(
                sdk, "Quokka patrol unmeasured decision zzqx")
            g = sdk._get_proj().g
            ep = annotate_ep_batch(g, [pid])[pid]

            # THE regression: pre-fix has_ep was True at 0.75.
            assert ep.has_ep is False, f"unmeasured decision read has_ep=True: {ep}"
            assert ep.measured is False, ep
            assert ep.baseline is True, ep
            # exact issue shape: zero evidence
            assert ep.evidence.total == 0, ep
            assert ep.evidence.impl_count == 0 and ep.evidence.nand_count == 0
            # 0.75 is the DECLARED baseline prior — not a measured confidence.
            assert ep.confidence_mean == pytest.approx(0.75, abs=1e-4)
            assert ep.contested is False

            # Raw graph: the baseline is a creation-time prior, no posterior.
            ea, eb, bl_set, bl_src, pa, _pb, status, kind = _raw(sdk, pid)
            assert (ea, eb) == (3.0, 1.0), (ea, eb)
            assert bl_set is True and bl_src == "system-default", (bl_set, bl_src)
            assert pa is None, "system-default decision must have no EP posterior"
            assert status == "live" and kind == "decision"
        finally:
            sdk.close()

    def test_unmeasured_observation_is_absent_not_baseline(self):
        """The contrast case from the issue: an unmeasured observation has no
        belief at all — has_ep False, no baseline, and (#11702) a NULL
        ``confidence_mean`` named ``ep_state: "absent"``. The 0.5 this used to
        pin was the neutral Beta(1,1) mean, indistinguishable from a measured
        symmetric coin flip; #3276's point still stands — it is not a BASELINE
        prior either, and that is what the three state flags below pin."""
        sdk = _fresh_sdk()
        try:
            pid = sdk._create_point(
                "observation", "Quokka patrol unmeasured observation zzqx",
                status="live")["id"]
            ep = annotate_ep_batch(sdk._get_proj().g, [pid])[pid]
            assert ep.has_ep is False and ep.measured is False and ep.baseline is False, ep
            assert ep.evidence.total == 0
            assert ep.confidence_mean is None
            assert ep.ep_state == "absent"
        finally:
            sdk.close()

    def test_measuring_a_prior_only_decision_flips_it_to_measured(self):
        """Preserve the true positive: once EP actually runs on a baseline'd
        decision, it reads measured with the REAL posterior (not 0.75)."""
        sdk = _fresh_sdk()
        try:
            src = sdk._create_point(
                "statement", "Quokka patrol source zzqx", status="live")["id"]
            sdk._set_point_baseline(src, 10.0, 1.0)
            pid = _system_default_decision(
                sdk, "Quokka patrol approved decision zzqx")
            sdk._create_operator("IMPL", src, [pid], direction="unidirectional")

            g = sdk._get_proj().g
            before = annotate_ep_batch(g, [pid])[pid]
            assert before.has_ep is False and before.baseline is True, before

            # require_calibration=False: the #1157 calibration gate is a
            # separate fail-closed posture; this test targets measurement
            # state (sibling tests on the shared graph may leave an
            # uncalibrated observation behind — #176).
            result = sdk._compute_confidence(require_calibration=False)
            assert result["converged"] is True, result

            after = annotate_ep_batch(g, [pid])[pid]
            assert after.has_ep is True and after.measured is True, after
            assert after.baseline is False, after
            assert after.evidence.total == 1
            # The real posterior, NOT the 0.75 kind-default.
            assert after.confidence_mean != pytest.approx(0.75, abs=1e-4), after
            assert after.confidence_mean == pytest.approx(
                sdk._get_confidence(pid, require_calibration=False)["mean"],
                abs=1e-3)
            # Posterior persisted (the column only a real EP run writes).
            assert _raw(sdk, pid)[4] is not None
        finally:
            sdk.close()


class TestGateReadsRealGraph:
    """The #2206 relevance gate on REAL search hits (issue verification
    checklist: it must not be exercised only on hand-built ``ep`` dicts)."""

    def test_unmeasured_baseline_decision_does_not_clear_ep_gate(self):
        sdk = _fresh_sdk()
        try:
            pid = _system_default_decision(
                sdk, "Quokka patrol unmeasured decision zzqx")
            # One shared token with the query ("unmeasured") → below the
            # 2-token floor, so ONLY the EP branch can clear the gate.
            hits = sdk._tortoise_fts_query(
                "unmeasured quagga", entity_type="point", limit=50,
                w4_enrich=False)
            hit = next((h for h in hits if h.get("id") == pid), None)
            assert hit is not None, "the decision must surface for the gate test"
            assert hit["ep"]["has_ep"] is False, hit["ep"]
            assert hit["ep"]["measured"] is False, hit["ep"]
            assert hit["ep"]["baseline"] is True, hit["ep"]
            assert sdk._issue_insight_relevant(hit, "unmeasured quagga") is False, hit
        finally:
            sdk.close()

    def test_measured_decision_clears_ep_gate(self):
        sdk = _fresh_sdk()
        try:
            src = sdk._create_point(
                "statement", "Quokka patrol source zzqx", status="live")["id"]
            sdk._set_point_baseline(src, 10.0, 1.0)
            pid = _system_default_decision(
                sdk, "Quokka patrol approved decision zzqx")
            sdk._create_operator("IMPL", src, [pid], direction="unidirectional")
            assert sdk._compute_confidence(require_calibration=False)["converged"] is True

            hits = sdk._tortoise_fts_query(
                "approved quagga", entity_type="point", limit=50,
                w4_enrich=False)
            hit = next((h for h in hits if h.get("id") == pid), None)
            assert hit is not None
            assert hit["ep"]["measured"] is True and hit["ep"]["has_ep"] is True
            # EP branch fires despite the single-token lexical overlap.
            assert sdk._issue_insight_relevant(hit, "approved quagga") is True, hit
        finally:
            sdk.close()


class TestCrossSurfaceHonesty:
    """Ranker + why surfaces agree with the annotation on the prior-only state."""

    def test_rankers_and_why_agree_on_prior_only(self):
        sdk = _fresh_sdk()
        try:
            pid = _system_default_decision(
                sdk, "Quokka patrol prioronly decision zzqx")
            proj = sdk._get_proj()
            from tortoise.ranking import GapsRanker, StateRanker
            from tortoise.why import assemble_why_blocks

            ss = StateRanker(proj)._fetch_point_signals([pid])[pid]
            gaps = GapsRanker(proj)._fetch_confidence_signals([pid])[pid]
            assert ss["has_ep"] is False, ss
            assert gaps["has_ep"] is False, gaps
            # Prior mean preserved for ranking (#2199/#2262), never contested.
            assert ss["confidence"] == pytest.approx(0.75, abs=1e-6), ss
            assert ss["contested"] is False and gaps["contested"] is False

            ep = assemble_why_blocks(proj, [pid])[pid]["ep"]
            assert ep["has_ep"] is False, ep
            assert ep["measured"] is False and ep["baseline"] is True, ep
            assert ep["confidence_mean"] == pytest.approx(0.75, abs=1e-4), ep
        finally:
            sdk.close()

    def test_prior_only_low_credibility_not_contested_in_review_prune(self):
        """#3276 review fix: `_review_prune`'s variance scan must use the same
        measured predicate. A prior-only decision with a LOW-credibility author
        baseline whose variance exceeds the 0.04 threshold used to read
        `contested` on review_connections while annotate_ep_batch read it
        unmeasured — a fresh #2206-class disagreement.

        CHANGED (#398 owner ruling 2026-10-12): the declared word is a validated
        LABEL and ONE weak evidence body, not the ladder prior it names. A
        BORN-LIVE decide part therefore starts at the #2199 system default
        Beta(3,1) PLUS the weak body (Beta(3.1,1), variance 0.03616) — BELOW
        this test's 0.04 threshold, so the assertion no longer exercised its
        subject. The test's intent is a *weak* prior that is not contested, so
        it takes the documented route (the same one used in
        ``test_battery_ep_outcome.py::test_contested_non_decisive_even_when_
        converged``): pass an EXPLICIT ``status="live"`` so the born-live
        #2199 default is NOT granted and the word is the weak body ALONE —
        Beta(1.1,1), variance 0.08046 > 0.04 (measured). The point is still a
        prior-only decision (unmeasured, set-by-author baseline)."""
        sdk = _fresh_sdk()
        try:
            src = sdk._create_point(
                "statement", "Quokka prune source zzqx", status="live")["id"]
            pid = sdk._create_point(
                "decision", "Quokka prioronly lowcred zzqx",
                credibility="low", status="live")["id"]
            sdk._create_operator("IMPL", src, [pid], direction="unidirectional")

            ep = annotate_ep_batch(sdk._get_proj().g, [pid])[pid]
            assert ep.measured is False and ep.baseline is True, ep
            # The low-credibility prior's variance is above the threshold, but
            # an unmeasured claim is never contested. (Explicit status ⇒ no
            # #2199 default ⇒ the weak body alone, Beta(1.1,1), var 0.08046.)
            assert ep.variance > 0.04 and ep.contested is False, ep

            out = sdk._review_connections(mode="prune", scope=None, prune_limit=50)
            contested = [e for e in out["prune"] if e["issue"] == "contested"]
            assert not any(
                e["detail"].get("contested_endpoint") == pid for e in contested
            ), f"prior-only point surfaced contested: {contested}"
        finally:
            sdk.close()


def _supersede_measured_decision(sdk):
    """A measured decision (EP posterior) that is then terminalized."""
    src = sdk._create_point(
        "statement", "Quokka terminal source zzqx", status="live")["id"]
    sdk._set_point_baseline(src, 10.0, 1.0)
    pid = _system_default_decision(
        sdk, "Quokka measured terminal decision zzqx")
    sdk._create_operator("IMPL", src, [pid], direction="unidirectional")
    assert sdk._compute_confidence(require_calibration=False)["converged"] is True
    succ = sdk._create_point(
        "statement", "Quokka successor zzqx", status="live")["id"]
    sdk._supersede_point(pid, succ)
    return pid


class TestTerminalBaselineNotPriorOnly:
    """#3276 review fix: a TERMINAL claim that was measured-and-baseline'd is
    neither measured nor prior-only — its 0.5 is the #2490 decayed vacuity
    posterior, not the 0.75 prior. `baseline` must not lie on terminal rows."""

    def test_terminal_measured_baseline_clears_baseline_flag(self):
        sdk = _fresh_sdk()
        try:
            pid = _supersede_measured_decision(sdk)
            ep = annotate_ep_batch(sdk._get_proj().g, [pid])[pid]
            assert ep.has_ep is False and ep.measured is False, ep
            assert ep.baseline is False, (
                f"terminal claim mislabelled prior-only: {ep}")
            assert ep.confidence_mean == pytest.approx(0.5, abs=1e-4), ep

            from tortoise.why import assemble_why_blocks
            wep = assemble_why_blocks(sdk._get_proj(), [pid])[pid]["ep"]
            assert wep["measured"] is False and wep["baseline"] is False, wep
        finally:
            sdk.close()


class TestPriorOnlyCypherMatchesPythonTwin:
    """#3415: the Cypher predicate naming the canonical 'baseline' state must
    agree with ``ep_measurement_state`` on every combination of the three
    columns. They are ONE vocabulary (a drift between them is precisely the
    #2206/#3276 bug class), so the agreement is pinned here rather than left
    to the two spellings happening to stay in step."""

    def test_all_eight_column_combinations(self):
        from tortoise.search_engine import (
            ep_measurement_state,
            ep_prior_only_cypher,
        )
        sdk = _fresh_sdk()
        try:
            g = sdk._get_proj().g
            pid = sdk._create_point(
                "statement", "Quokka twin probe zzqx", status="live")["id"]
            predicate = ep_prior_only_cypher("n")
            for posterior_alpha in (None, 22.0):
                for ep_alpha in (None, 3.0):
                    for baseline_set in (None, True):
                        g.query(
                            "MATCH (n:Point {id:$id}) "
                            "SET n.posterior_alpha = $pa, "
                            "    n.ep_alpha = $ea, n.baseline_set = $bs",
                            params={"id": pid, "pa": posterior_alpha,
                                    "ea": ep_alpha, "bs": baseline_set},
                        )
                        cypher = bool(g.query(
                            f"MATCH (n:Point {{id:$id}}) RETURN {predicate}",
                            params={"id": pid},
                        ).result_set[0][0])
                        twin = ep_measurement_state(
                            posterior_alpha=posterior_alpha,
                            ep_alpha=ep_alpha,
                            baseline_set=bool(baseline_set)) == "baseline"
                        assert cypher is twin, (
                            f"{predicate} disagrees with ep_measurement_state "
                            f"for pa={posterior_alpha} ea={ep_alpha} "
                            f"bs={baseline_set}: cypher={cypher} twin={twin}")
        finally:
            sdk.close()


class TestContestedClaimsMeasurementState:
    """#3415 — the residual #2206/#3276 cross-surface disagreement:
    ``get_contested_claims`` applied the 0.04 POSTERIOR bar to a prior's
    WIDTH, so a declared #2199 baseline listed as contested while
    annotate_ep_batch / why / rankers / ``_review_prune`` read the very same
    node unmeasured (contested=False).

    The rule under test: the canonical 'baseline' state is excluded; an
    UNMEASURED (no persisted prior at all) LIVE claim STILL lists — the
    deliberate listing pinned by the supersede path must survive, so the fix
    narrows the no-``has_ep``-gate exception rather than harmonizing the two
    scans."""

    def test_prior_only_low_credibility_baseline_not_listed(self):
        sdk = _fresh_sdk()
        try:
            pid = sdk._create_point(
                "decision", "Quokka prioronly lowcred contested zzqx",
                credibility="low")["id"]
            # #6151 (now an ancestor via main): the authored word is ONE weak
            # body (AUTHOR_ASSERTION_WEAK_PC = 0.1) on top of the #2199
            # default, so credibility='low' alone is Beta(3.1, 1) v=0.03616 —
            # UNDER the 0.04 bar, so no longer the discriminating shape this
            # test exists for. Widen the DECLARED prior explicitly to
            # Beta(2,1) v=0.0556 (> 0.04) so the exclusion under test is the
            # #3415 prior-only gate, not the variance bar (pre-#3415 this
            # listed as contested).
            sdk._set_point_baseline(pid, 2, 1)
            ep = annotate_ep_batch(sdk._get_proj().g, [pid])[pid]
            assert ep.measured is False and ep.baseline is True, ep
            # The discriminating shape: the DECLARED prior's variance clears
            # the bar (Beta(2,1) -> 0.0556) while the canonical contested
            # flag — the one every other surface reads — does not.
            assert ep.variance > 0.04 and ep.contested is False, ep

            contested = {
                c["id"]: c for c in sdk._get_ep().get_contested_claims()}
            assert pid not in contested, (
                f"prior-only baseline listed as contested: {contested.get(pid)}")
        finally:
            sdk.close()

    def test_system_default_baseline_decision_not_listed(self):
        """The #2199 repro shape (mean 0.75, variance 0.0375 — under the bar)
        must not list either; the low-credibility case above is the one that
        actually discriminated pre-fix."""
        sdk = _fresh_sdk()
        try:
            pid = _system_default_decision(
                sdk, "Quokka prioronly systemdefault zzqx")
            ep = annotate_ep_batch(sdk._get_proj().g, [pid])[pid]
            assert ep.baseline is True and ep.measured is False, ep
            contested = {
                c["id"]: c for c in sdk._get_ep().get_contested_claims()}
            assert pid not in contested, contested.get(pid)
        finally:
            sdk.close()

    def test_unmeasured_live_claim_still_listed(self):
        """The deliberate listing (:169 pin) survives the narrowing: an
        unmeasured claim with NO persisted prior coalesces to Beta(1,1),
        variance 1/12 > 0.04, and MUST list."""
        sdk = _fresh_sdk()
        try:
            pid = sdk._create_point(
                "statement", "Quokka unmeasured still contested zzqx",
                status="live")["id"]
            ep = annotate_ep_batch(sdk._get_proj().g, [pid])[pid]
            assert ep.measured is False and ep.baseline is False, ep
            contested = {
                c["id"]: c for c in sdk._get_ep().get_contested_claims()}
            assert pid in contested, f"unmeasured live claim dropped: {pid}"
            assert contested[pid]["variance"] > 0.04, contested[pid]
        finally:
            sdk.close()

    def test_legacy_measured_high_variance_prior_still_listed(self):
        """The exclusion is the BASELINE state, not 'any persisted prior': a
        legacy (pre-#2199) measured ep_alpha with no baseline flag is a
        measurement (#3276 back-compat) and keeps listing."""
        sdk = _fresh_sdk()
        try:
            pid = sdk._create_point(
                "statement", "Quokka legacy measured contested zzqx",
                status="live")["id"]
            sdk._get_proj().g.query(
                "MATCH (n:Point {id:$id}) SET n.ep_alpha = 2.0, "
                "    n.ep_beta = 2.0, n.baseline_set = false, "
                "    n.posterior_alpha = null, n.posterior_beta = null",
                params={"id": pid})
            ep = annotate_ep_batch(sdk._get_proj().g, [pid])[pid]
            assert ep.measured is True and ep.baseline is False, ep
            assert ep.variance > 0.04, ep
            contested = {
                c["id"]: c for c in sdk._get_ep().get_contested_claims()}
            assert pid in contested, f"legacy measured claim dropped: {pid}"
        finally:
            sdk.close()
