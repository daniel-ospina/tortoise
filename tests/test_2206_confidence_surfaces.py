"""Issue #2206 — cross-surface confidence agreement after EP convergence.

Regression targets (issue O/I/T): after EP converges, EVERY surface that
exposes a point's confidence returns the same, correct posterior — and none
of them return the 0.5 prior (the pre-fix get_confidence behavior) or an
edge ratio (the pre-fix search confidence_mean: 0.0 for a point whose
posterior was 0.88).

One contract: a point's confidence = the belief mean α/(α+β) of the
PERSISTED posterior when EP has run (posterior_alpha/beta), else the
persisted prior mean (ep_alpha/beta), else the neutral Beta(1,1) mean 0.5
(unmeasured). Surfaces under test, all for the SAME claim:
  * sdk.get_confidence()  → TortoiseEP.compute_confidence (posterior read)
  * annotate_ep_batch()   → the search annotation primitive (confidence_mean)
  * sdk.tortoise_fts_query() ep.confidence_mean (search surface)
  * sdk.recall_state() ep.confidence_mean + recall_ranking.confidence
  * the persisted n.confidence graph property

MUST run against a live FalkorDB (Docker). Test-prefixed isolated graph.
"""
from __future__ import annotations

import operator
import os
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest

from tests import _live_utils
from tortoise.sdk import TortoiseSDK
from tortoise.search_engine import annotate_ep_batch

# Requires live FalkorDB (Docker). Skip gracefully when unavailable.
_GRAPH = f"tortoise_test_2206conf_{uuid.uuid4().hex[:8]}"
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


def _make_point(sdk, content, kind="statement"):
    # #943: the #780 draft filter strips draft inputs (mirrors
    # test_ep_directional's sweep) — status="live" is explicit for intent;
    # create_point's implicit status is live since #1088 (it was draft from
    # #943).
    return sdk._create_point(kind, content, status="live")


def _run_ep(sdk):
    """Run EP to convergence over the graph's operators (no-arg path: local
    EP over the dirty roots, exactly what a self-hosted 'dream' would do)."""
    result = sdk._compute_confidence()
    assert result["converged"] is True, f"EP did not converge: {result}"
    assert result["iterations"] > 0, f"EP ran zero iterations: {result}"


def _claim_surfaces(sdk, pid, query_text):
    """Read every confidence surface for one claim and return the numbers.

    All reads are belief reads post-#2206; get_confidence passes
    require_calibration=False because the calibration gate (#1157) is a
    SEPARATE fail-closed posture — this test targets surface AGREEMENT, and
    the test's decision-kind claims carry no explicit baseline.
    """
    proj = sdk._get_proj()
    graph = proj.g
    # (1) get_confidence → TortoiseEP posterior read.
    gc = sdk._get_confidence(pid, require_calibration=False)
    # (2) annotate_ep_batch — the search annotation primitive.
    ann = annotate_ep_batch(graph, [pid])[pid]
    # (3) search surface (full-scan by kind + by-query, w4 off so the raw
    #     annotate number is what rides; W4 projects the same belief anyway).
    hits = sdk._tortoise_fts_query(
        query_text, entity_type="point", limit=50, w4_enrich=False)
    search_hit = next((h for h in hits if h.get("id") == pid), None)
    # (4) recall surface.
    recall = sdk._recall_state(query_text, limit=50)
    recall_hit = next((r for r in recall if r.get("id") == pid), None)
    # (5) persisted n.confidence property.
    rows = graph.query(
        "MATCH (n:Point {id:$id}) RETURN n.confidence, n.posterior_alpha, "
        "n.posterior_beta, n.ep_alpha, n.ep_beta",
        params={"id": pid},
    ).result_set
    stored = rows[0] if rows else None
    return {
        "get_confidence": gc["mean"],
        "annotate": ann.confidence_mean,
        "search_ep": (search_hit or {}).get("ep", {}).get("confidence_mean"),
        "recall_ep": (recall_hit or {}).get("ep", {}).get("confidence_mean"),
        "recall_ranking": (recall_hit or {}).get("recall_ranking", {}).get("confidence"),
        "stored_confidence": float(stored[0]) if stored and stored[0] is not None else None,
        "posterior_persisted": stored is not None and stored[1] is not None,
        # #11702: ANY persisted belief (posterior, prior, or the EP-flush
        # mirror) makes the row "present" rather than the absent case.
        "stored_belief_present": bool(
            stored and (stored[0] is not None or stored[1] is not None
                        or stored[3] is not None)),
    }


class TestCrossSurfaceAgreement:
    """Every read surface returns the same posterior after EP converges."""

    def test_high_posterior_claim_agrees_everywhere(self):
        """The issue's first reproduce: a point EP converged high reads the
        SAME high posterior on get_confidence / search / recall — never the
        0.5 prior, never an edge-ratio 0.0."""
        sdk = _fresh_sdk()
        try:
            # Source with a strong true baseline (T0: 10:1 → mean ~0.909).
            src = _make_point(sdk, "Quokka patrol source one zzqx")
            sdk._set_point_baseline(src["id"], 10.0, 1.0)
            # The decided option (decision kind → outside the #1157 gate).
            opt = _make_point(sdk, "Quokka patrol schedule approved zzqx", kind="decision")
            sdk._create_operator("IMPL", src["id"], [opt["id"]],
                                direction="unidirectional")
            _run_ep(sdk)

            pid = opt["id"]
            surf = _claim_surfaces(sdk, pid, "quokka patrol schedule approved")
            mean = surf["get_confidence"]
            # Converged high — NOT the 0.5 prior (issue indicator 1).
            assert mean > 0.55, f"claim posterior unexpectedly low: {mean}"
            assert mean != pytest.approx(0.5, abs=1e-6)
            assert surf["posterior_persisted"], \
                "EP must persist posterior_alpha/beta for the claim"
            # Every surface carries the same belief (rounding ≤ 4dp).
            for key in ("annotate", "search_ep", "recall_ep",
                        "recall_ranking", "stored_confidence"):
                got = surf[key]
                assert got is not None, f"{key} missing for converged claim"
                assert got == pytest.approx(mean, abs=1e-3), (
                    f"{key}={got} disagrees with get_confidence={mean} "
                    f"(posterior {surf.get('stored_confidence')})")
        finally:
            sdk.close()

    def test_low_posterior_claim_agrees_everywhere(self):
        """The issue's second reproduce: a decided option EP dragged low
        (≈0.16-class) reads the same LOW posterior everywhere — get_confidence
        must NOT fall back to the 0.5 prior."""
        sdk = _fresh_sdk()
        try:
            # Attacker with a strong true baseline NANDs the option down.
            attacker = _make_point(sdk, "Quokka patrol attacker source zzqx")
            sdk._set_point_baseline(attacker["id"], 10.0, 1.0)
            # Mild support so the option starts near neutral before the NAND.
            weak = _make_point(sdk, "Quokka patrol weak support zzqx")
            sdk._set_point_baseline(weak["id"], 1.1, 1.0)
            opt = _make_point(sdk, "Quokka patrol budget expanded zzqx", kind="decision")
            sdk._create_operator("IMPL", weak["id"], [opt["id"]],
                                direction="unidirectional")
            sdk._create_operator("NAND", attacker["id"], [opt["id"]])
            _run_ep(sdk)

            pid = opt["id"]
            surf = _claim_surfaces(sdk, pid, "quokka patrol budget")
            mean = surf["get_confidence"]
            # Converged LOW — a posterior well below the 0.5 prior.
            assert mean < 0.45, f"claim posterior unexpectedly high: {mean}"
            assert mean != pytest.approx(0.5, abs=1e-6)
            assert surf["posterior_persisted"], \
                "EP must persist posterior_alpha/beta for the claim"
            for key in ("annotate", "search_ep", "recall_ep",
                        "recall_ranking", "stored_confidence"):
                got = surf[key]
                assert got is not None, f"{key} missing for converged claim"
                assert got == pytest.approx(mean, abs=1e-3), (
                    f"{key}={got} disagrees with get_confidence={mean} "
                    f"(posterior {surf.get('stored_confidence')})")
        finally:
            sdk.close()

    def test_unmeasured_point_is_absent_everywhere(self):
        """Pre-measurement agreement (#11702, superseding this test's 0.5 pin):
        a claim nobody measured has NO belief, and every READ surface that
        reports a belief says so — ``null``, never the neutral 0.5.

        The old contract read 0.5 on all five surfaces and called that
        "neutral is not low support". It was also indistinguishable from a
        measured symmetric coin flip, which is the defect #11702 fixes; the
        "not low support" concern survives because absence is not scored as
        0.0 either — it is simply not a number.

        ``get_confidence`` is the ONE surface that still answers the
        Beta(1,1) prior mean: it is the EP read under an explicit
        ``require_calibration=False`` (the prior, not a measurement claim),
        and it is outside #11702's read/rank scope.
        """
        sdk = _fresh_sdk()
        try:
            u = _make_point(sdk, "Quokka patrol unmeasured claim zzqx", kind="decision")
            pid = u["id"]
            surf = _claim_surfaces(sdk, pid, "quokka patrol unmeasured")
            assert surf["get_confidence"] == pytest.approx(0.5, abs=1e-6)
            assert surf["posterior_persisted"] is False
            # Not a skip: this fixture is CONSTRUCTED to carry no belief, so a
            # stored belief appearing here means the fixture (or
            # `create_point`'s #2199 auto-baseline rule) changed under the test
            # — that must go red, not quietly disable the five-surface
            # agreement assertion this test exists for.
            assert not surf["stored_belief_present"], (
                "precondition broken: the fixture point must carry no persisted "
                "belief, but it now does — the absent case is no longer being "
                "tested")
            for key in ("annotate", "search_ep", "recall_ep",
                        "recall_ranking"):
                got = surf[key]
                assert got is None, (
                    f"{key}={got!r} must be null for a claim with no belief "
                    "(the old 0.5 was indistinguishable from a measured 0.5)")
            stored = surf["stored_confidence"]
            assert stored is None or stored == pytest.approx(0.5, abs=1e-3)
        finally:
            sdk.close()


class TestGraphRankerPriorOnlyParity:
    """Post-batch regression (#2286 contract × #2262 exposure): a point that
    carries a persisted PRIOR but has never been flushed by an EP run (the
    #2199/#2262 auto-baselined decide part — ep_alpha/ep_beta written in the
    CREATE, n.confidence NULL until the first flush) must read its prior mean
    on EVERY confidence surface — including the ranking ones.

    GraphRanker._fetch_point_signals (and therefore order_by="confidence")
    previously read the raw n.confidence property: absent until an EP flush,
    the coalesce(n.confidence, 0.5) fell to neutral 0.5 while
    annotate_ep_batch / EpBreakdown read the posterior→prior coalesce mean
    0.75 — one search response displayed 0.75 while ranking the claim as
    unmeasured 0.5.
    """

    def _baseline_only_decision(self, sdk, content):
        # Under ONTOLOGY v3.47 (P1), create_point no longer auto-stamps the
        # retired #2199 Beta(3,1) default. Seed a prior-only Beta(3,1) (mean
        # 0.75) with n.confidence absent so the pre-flush parity regression
        # shape is still exercised directly.
        pid = sdk._create_point("decision", content)["id"]
        sdk._set_point_baseline(pid, 3.0, 1.0, source="system-default")
        operator.attrgetter("query")(sdk._get_proj().g)(
            "MATCH (n:Point {id:$id}) REMOVE n.confidence",
            params={"id": pid},
        )
        return pid

    def test_graphranker_signal_reads_prior_mean_before_any_flush(self):
        """GraphRanker's signal read (the order_by='confidence' sort key and
        order_by='graph' boost source) returns the persisted prior mean 0.75
        for a never-EP'd auto-baselined decision — NOT the raw-property 0.5."""
        sdk = _fresh_sdk()
        try:
            pid = self._baseline_only_decision(
                sdk, "Quokka patrol prioronly zzqx")
            proj = sdk._get_proj()
            # Fixture shape: persisted prior, NEVER flushed (no n.confidence,
            # no posterior), status live.
            stored = proj.g.query(
                "MATCH (n:Point {id:$id}) RETURN n.confidence, n.ep_alpha, "
                "n.ep_beta, n.posterior_alpha, n.status",
                params={"id": pid},
            ).result_set[0]
            assert stored[1] == pytest.approx(3.0), "auto-baseline ep_alpha"
            assert stored[2] == pytest.approx(1.0), "auto-baseline ep_beta"
            assert stored[0] is None, \
                "no EP flush → n.confidence must be absent (regression shape)"
            assert stored[3] is None, "no EP flush → no posterior"
            assert stored[4] == "live"
            # (1) Annotation read — the parity oracle (posterior→prior mean).
            ann = annotate_ep_batch(proj.g, [pid])[pid]
            assert ann.confidence_mean == pytest.approx(0.75, abs=1e-4)
            # (2) GraphRanker signal — THE regression: pre-fix 0.5.
            from tortoise.ranking import GraphRanker
            sig = GraphRanker(proj)._fetch_signals([pid], "point")[pid]
            assert sig["confidence"] == pytest.approx(0.75, abs=1e-6), (
                f"GraphRanker read {sig['confidence']} for a 0.75-prior claim")
            # Prior-only (has_ep) but far below the contestation variance
            # threshold — reads as a calm, believed claim.
            assert sig["contested"] is False
        finally:
            sdk.close()

    def test_order_by_confidence_ranks_prior_only_claim_by_prior_mean(self):
        """order_by='confidence' must lift the 0.75 prior-only decision ABOVE
        a 0.5-neutral decision even when the neutral claim is strictly MORE
        relevant — the sort key (0.75) and the annotated ep.confidence_mean
        (0.75) must agree inside one API response (pre-fix the claim sorted
        as unmeasured 0.5 despite displaying 0.75)."""
        sdk = _fresh_sdk()
        try:
            high = self._baseline_only_decision(
                sdk, "Quokka patrol prioronly zzqx")
            # Explicit status → no #2199 auto-baseline → Beta(1,1) neutral
            # (0.5). Repeated query tokens make it strictly more relevant, so
            # the relevance base-order puts it first — only the confidence
            # sort can lift the prior-only claim above it.
            low = sdk._create_point(
                "decision",
                "quokka patrol prioronly zzqx quokka patrol prioronly zzqx "
                "quokka patrol prioronly zzqx neutral",
                status="live",
            )["id"]
            proj = sdk._get_proj()
            from tortoise.ranking import GraphRanker
            signals = GraphRanker(proj)._fetch_signals([high, low], "point")
            assert signals[high]["confidence"] == pytest.approx(0.75, abs=1e-6)
            # #11702: the comparator decision carries NO persisted belief, so
            # it is absent (None) — it used to read the neutral 0.5, which is
            # what made "no belief" and "a measured 0.5" the same sort key.
            assert signals[low]["confidence"] is None
            assert signals[low]["ep_state"] == "absent"
            hits = sdk._tortoise_fts_query(
                "quokka patrol prioronly zzqx", entity_type="point",
                limit=50, order_by="confidence", w4_enrich=False,
            )
            ids = [h.get("id") for h in hits]
            assert high in ids and low in ids, f"both claims must surface: {ids}"
            assert ids.index(high) < ids.index(low), (
                "prior-only 0.75 claim ranked at/below the unmeasured claim: "
                f"order={ids}")
            by_id = {h.get("id"): h for h in hits}
            # The displayed annotation agrees with the rank order on the SAME
            # response (parity contract the pre-fix sort violated).
            assert by_id[high]["ep"]["confidence_mean"] == pytest.approx(
                0.75, abs=1e-4)
            # #11702: the unmeasured comparator reports NO belief, and the
            # rank order agrees with the annotation on the same response.
            assert by_id[low]["ep"]["confidence_mean"] is None
            assert by_id[low]["ep"]["ep_state"] == "absent"
        finally:
            sdk.close()


class TestAnalyzePriorOnlyParity:
    """#3415 — the residual #2206-class surface: analyze's ``most_uncertain``
    and ``trends`` templates reported ``coalesce(c.confidence, 0.5)``, so a
    prior-only claim whose own α=3/β=1 columns say 0.75 printed ``conf: 0.50``
    on analyze while annotate_ep_batch / GraphRanker / why read 0.75.

    The WHERE in those templates is deliberately NOT changed: it selects
    claims that carry persisted EP state (a prior-only baseline legitimately
    qualifies — its variance is real and worth ranking), it is not a
    measurement claim. The reported belief is what had to agree.
    """

    def _prior_only_decision(self, sdk, content):
        # Under ONTOLOGY v3.47 (P1), create_point no longer auto-stamps the
        # retired #2199 Beta(3,1) default. Seed a prior-only Beta(3,1) (mean
        # 0.75) with n.confidence absent so the analyze prior-only parity
        # contract is still exercised directly.
        pid = sdk._create_point("decision", content)["id"]
        sdk._set_point_baseline(pid, 3.0, 1.0, source="system-default")
        operator.attrgetter("query")(sdk._get_proj().g)(
            "MATCH (n:Point {id:$id}) REMOVE n.confidence",
            params={"id": pid},
        )
        return pid

    def test_most_uncertain_reports_prior_mean_not_neutral(self):
        sdk = _fresh_sdk()
        try:
            pid = self._prior_only_decision(
                sdk, "Quokka patrol prioronly zzqx")
            proj = sdk._get_proj()
            # Fixture shape: persisted prior, never flushed.
            stored = proj.g.query(
                "MATCH (n:Point {id:$id}) RETURN n.confidence, n.ep_alpha, "
                "n.ep_beta, n.posterior_alpha",
                params={"id": pid},
            ).result_set[0]
            assert stored[0] is None, stored
            assert stored[1] == pytest.approx(3.0), stored
            assert stored[2] == pytest.approx(1.0), stored
            assert stored[3] is None, stored
            # The parity oracle.
            assert annotate_ep_batch(proj.g, [pid])[pid].confidence_mean == \
                pytest.approx(0.75, abs=1e-4)

            from tortoise.analyze import analyze
            # entity_subgraph_ids pins the result set to this claim — the
            # template's own LIMIT 20 would otherwise be filled by the rest
            # of this file's shared graph.
            res = analyze("weakest", proj=proj,
                          entity_subgraph_ids={pid}, use_llm=False)
            assert res["pattern"] == "most_uncertain", res
            rows = [r for r in res["raw"] if r[0] == pid]
            assert rows, f"claim missing from most_uncertain raw: {res['raw']}"
            # THE regression: pre-fix this was "0.5" (the neutral fallback).
            assert float(rows[0][2]) == pytest.approx(0.75, abs=1e-4), rows[0]
            assert "conf: 0.75" in res["answer"], res["answer"]
        finally:
            sdk.close()

    def test_trends_reports_prior_mean_not_neutral(self):
        sdk = _fresh_sdk()
        try:
            pid = self._prior_only_decision(
                sdk, "Quokka prioronly timeline zzqx")
            proj = sdk._get_proj()
            from tortoise.analyze import analyze
            res = analyze("how has prioronly changed", proj=proj,
                          entity_subgraph_ids={pid}, use_llm=False)
            assert res["pattern"] == "trends", res
            rows = [r for r in res["raw"] if r[0] == pid]
            assert rows, f"claim missing from trends raw: {res['raw']}"
            assert float(rows[0][2]) == pytest.approx(0.75, abs=1e-4), rows[0]
            assert "conf=0.75" in res["answer"], res["answer"]
        finally:
            sdk.close()

    def test_most_uncertain_reports_float_div_for_integer_baseline(self):
        """FalkorDB ``/`` is INTEGER division when both operands are ints
        (unlike Python's ``/``), so a prior persisted as ints — e.g.
        ``set_point_baseline(2, 1)``, or the legacy ``tier_map`` written by
        commit 49705bf6e — must not truncate to ``conf: 0.00`` on analyze.
        The belief expression coerces with ``toFloat`` exactly as
        ``annotate_ep_batch`` does for its contention ratio. Pre-fix
        ``a / (a + b)`` reported 0 beside α=2/β=1; the parity oracle
        (annotate_ep_batch, Python float division) says 0.6667."""
        sdk = _fresh_sdk()
        try:
            pid = _make_point(sdk, "Quokka integerprior weakest zzqx")["id"]
            sdk._set_point_baseline(pid, 2, 1)  # ints — no float cast
            proj = sdk._get_proj()
            stored = proj.g.query(
                "MATCH (n:Point {id:$id}) RETURN n.ep_alpha, n.ep_beta, "
                "n.posterior_alpha, n.confidence",
                params={"id": pid},
            ).result_set[0]
            assert int(stored[0]) == 2 and int(stored[1]) == 1, stored
            # #11702: `set_point_baseline` nulls the posterior AND refreshes
            # the `n.confidence` flush-mirror to THIS prior's mean. The mirror
            # is the served belief, so leaving it at the old posterior would
            # make the claim report two different numbers for one belief
            # (measured: 0.9 from the ranking beside 0.75 from the `ep` block).
            # It must agree with the α/β mean, not merely be non-None.
            assert stored[2] is None and stored[3] is not None, stored
            assert float(stored[3]) == pytest.approx(2 / 3, abs=1e-4), stored
            # Parity oracle — Python float division, never truncating.
            expected = annotate_ep_batch(proj.g, [pid])[pid].confidence_mean
            assert expected == pytest.approx(2 / 3, abs=1e-4), expected

            from tortoise.analyze import analyze
            res = analyze("weakest", proj=proj,
                          entity_subgraph_ids={pid}, use_llm=False)
            assert res["pattern"] == "most_uncertain", res
            rows = [r for r in res["raw"] if r[0] == pid]
            assert rows, f"claim missing from most_uncertain raw: {res['raw']}"
            got = float(rows[0][2])
            # THE regression: integer division truncated 2/3 to 0.
            assert got != 0.0, rows[0]
            assert got == pytest.approx(expected, abs=1e-4), rows[0]
        finally:
            sdk.close()

    def test_trends_reports_float_div_for_integer_baseline(self):
        """The identical integer-division defect in ``trends`` (see
        test_most_uncertain_reports_float_div_for_integer_baseline)."""
        sdk = _fresh_sdk()
        try:
            pid = _make_point(sdk, "Quokka integerprior timeline zzqx")["id"]
            sdk._set_point_baseline(pid, 2, 1)
            proj = sdk._get_proj()
            expected = annotate_ep_batch(proj.g, [pid])[pid].confidence_mean
            assert expected == pytest.approx(2 / 3, abs=1e-4), expected
            from tortoise.analyze import analyze
            res = analyze("how has integerprior changed", proj=proj,
                          entity_subgraph_ids={pid}, use_llm=False)
            assert res["pattern"] == "trends", res
            rows = [r for r in res["raw"] if r[0] == pid]
            assert rows, f"claim missing from trends raw: {res['raw']}"
            got = float(rows[0][2])
            assert got != 0.0, rows[0]
            assert got == pytest.approx(expected, abs=1e-4), rows[0]
        finally:
            sdk.close()
