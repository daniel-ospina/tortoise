"""#16801 / SEARCH-ARCHITECTURE §7 — EP truncation boundary markers.

A confidence computed over a PARTIAL-residency graph must say what the
boundary cost it: within 2 hops of a truncated boundary the claim is REFUSED
(`degraded: "insufficient_graph"`, `residency: "not-hot"`); beyond 2 hops the
confidence is returned annotated `degraded: "truncated_boundary"`. On a
COMPLETE graph (or with the marker DISARMED) the answer is byte-identical
and carries no `degraded` key.

The reason strings attach to the recorded ``degraded`` term — they are NOT a
fifth status term (``tortoise/status_vocabulary.py`` is untouched).
"""
from __future__ import annotations

import itertools

import pytest

from tortoise import status_vocabulary
from tortoise.residency import (
    COVERAGE_COMPLETE,
    COVERAGE_PARTIAL,
    DEGRADED_INSUFFICIENT_GRAPH,
    DEGRADED_TRUNCATED_BOUNDARY,
    EP_BOUNDARY_DEGRADATIONS,
    ResidencyDeclaration,
    declare_residency,
    ep_boundary_degradation,
)
from tortoise.review_verdicts import DECISION_QUEUED, VerdictLayer


@pytest.fixture(autouse=True)
def _residency_armed(monkeypatch):
    """The marker is OFF BY DEFAULT (`residency.residency_enabled`).

    Every test here except the flag-contract one exercises the ARMED read path,
    so the flag is set explicitly rather than assumed ambient (a runner that
    exports TORTOISE_RESIDENCY=0 must not silently make these pass).
    """
    monkeypatch.setenv("TORTOISE_RESIDENCY", "1")


def _chain(sdk, length: int = 4, *, evicted: int | None = None) -> list[str]:
    """A live IMPL chain c0 -> c1 -> c2 -> c3 (one operator-mediated claim-hop per link)."""
    ids = [
        sdk._create_point(
            "statement", f"boundary claim {i}", status="live",
            **({"evicted": True} if i == evicted else {}),
        )["id"]
        for i in range(length)
    ]
    for source_id, target_id in itertools.pairwise(ids):
        sdk._create_operator("IMPL", source_id, [target_id])
    return ids


def _declare(sdk, *, hot_keys: frozenset[str] | None) -> None:
    declare_residency(
        sdk._get_proj().g,
        ResidencyDeclaration(coverage=COVERAGE_PARTIAL, hot_keys=hot_keys),
    )


def _assert_refused(view: dict) -> None:
    assert view["confidence"] is None
    assert view["degraded"] == DEGRADED_INSUFFICIENT_GRAPH
    assert view["residency"] == "not-hot"
    assert view["reason"]


class _RecordingGraph:
    """A graph proxy that records every cypher it is asked to run."""

    def __init__(self, inner):
        # `_ro_query` is the repo's own reader resolution — the proxy borrows it
        # so the test adds no untyped-receiver reference of its own.
        from tortoise.concept_cache import _ro_query

        self.inner = inner
        self.seen: list[str] = []
        self._read = _ro_query(inner)

    def query(self, cypher, *args, **kwargs):
        self.seen.append(cypher)
        return self._read(cypher, *args, **kwargs)

    def ro_query(self, cypher, *args, **kwargs):
        self.seen.append(cypher)
        return self._read(cypher, *args, **kwargs)


class _FailingGraph:
    """Raise ``exc`` for every cypher carrying ``needle``, pass the rest through."""

    def __init__(self, inner, needle: str, exc: BaseException):
        from tortoise.concept_cache import _ro_query

        self.inner = inner
        self.needle = needle
        self.exc = exc
        self._read = _ro_query(inner)

    def _run(self, cypher, *args, **kwargs):
        if self.needle in cypher:
            raise self.exc
        return self._read(cypher, *args, **kwargs)

    def query(self, cypher, *args, **kwargs):
        return self._run(cypher, *args, **kwargs)

    def ro_query(self, cypher, *args, **kwargs):
        return self._run(cypher, *args, **kwargs)


class TestClassifier:
    def test_the_reason_strings_are_attached_to_degraded_not_a_fifth_term(self):
        assert status_vocabulary.CLIENT_STATUS_TERMS == (
            "available", "empty", "degraded", "unconfigured",
        )
        for reason in EP_BOUNDARY_DEGRADATIONS:
            assert reason not in status_vocabulary.CLIENT_STATUS_TERMS

    def test_complete_or_absent_declaration_has_no_degradation(self):
        assert ep_boundary_degradation(None) is None
        assert ep_boundary_degradation(ResidencyDeclaration()) is None
        assert ep_boundary_degradation(
            ResidencyDeclaration(coverage=COVERAGE_COMPLETE),
            min_truncation_hop=0,
        ) is None

    @pytest.mark.parametrize("hop", [0, 1, 2])
    def test_within_two_hops_is_refused(self, hop):
        assert ep_boundary_degradation(
            ResidencyDeclaration(coverage=COVERAGE_PARTIAL),
            min_truncation_hop=hop,
        ) == DEGRADED_INSUFFICIENT_GRAPH

    @pytest.mark.parametrize("hop", [None, 3, 4])
    def test_beyond_two_hops_or_distant_partial_is_degraded_return(self, hop):
        assert ep_boundary_degradation(
            ResidencyDeclaration(coverage=COVERAGE_PARTIAL),
            min_truncation_hop=hop,
        ) == DEGRADED_TRUNCATED_BOUNDARY


class TestFlagContract:
    """`residency.py`'s OFF-BY-DEFAULT contract: with `TORTOISE_RESIDENCY` unset
    the read path issues NO declaration query and every response is byte-identical."""

    def test_disarmed_marker_issues_no_declaration_query_and_changes_nothing(
            self, sdk_factory, monkeypatch):
        from tortoise.ep import inspect_ep_truncation_boundary

        monkeypatch.delenv("TORTOISE_RESIDENCY", raising=False)
        sdk = sdk_factory()
        try:
            ids = _chain(sdk)
            # Settle any lazy-consistency dream before taking the baseline.
            sdk._check_confidence(ids[0], require_calibration=False)
            baseline = sdk._check_confidence(ids[0], require_calibration=False)

            _declare(sdk, hot_keys=None)
            recording = _RecordingGraph(sdk._get_proj().g)
            assert inspect_ep_truncation_boundary(recording, ids[0]) is None
            assert recording.seen == [], (
                "the declaration query was issued although TORTOISE_RESIDENCY is "
                f"unset: {recording.seen}")

            after = sdk._check_confidence(ids[0], require_calibration=False)
            assert after == baseline
            assert "degraded" not in after
        finally:
            sdk.close()

    def test_armed_marker_is_what_arms_the_inspection(self, sdk_factory):
        sdk = sdk_factory()
        try:
            ids = _chain(sdk)
            sdk._check_confidence(ids[0], require_calibration=False)
            _declare(sdk, hot_keys=None)
            assert (sdk._check_confidence(ids[0], require_calibration=False)
                    ["degraded"] == DEGRADED_TRUNCATED_BOUNDARY)
        finally:
            sdk.close()


class TestConfidenceDoors:
    def test_complete_graph_is_byte_identical_and_unannotated(self, sdk_factory):
        sdk = sdk_factory()
        try:
            ids = _chain(sdk)
            # Settle any lazy-consistency dream before taking the baseline.
            sdk._check_confidence(ids[0], require_calibration=False)
            before = sdk._check_confidence(ids[0], require_calibration=False)
            declare_residency(
                sdk._get_proj().g,
                ResidencyDeclaration(coverage=COVERAGE_COMPLETE),
            )
            after = sdk._check_confidence(ids[0], require_calibration=False)
            assert before == after
            assert set(after) == {
                "mean", "variance", "alpha", "beta", "effective_n",
            }
            assert "degraded" not in after
        finally:
            sdk.close()

    def test_non_resident_and_near_boundary_claims_are_refused(self, sdk_factory):
        sdk = sdk_factory()
        try:
            ids = _chain(sdk)

            # 0 hops: the target claim is not resident at all.
            _declare(sdk, hot_keys=None)
            _assert_refused(
                sdk._check_confidence("missing-claim", require_calibration=False))

            # 1 hop: only the target is declared hot; its neighbour is not.
            _declare(sdk, hot_keys=frozenset({f"Point:{ids[0]}"}))
            _assert_refused(
                sdk._check_confidence(ids[0], require_calibration=False))

            # 2 hops: target + 1-hop neighbour are hot; the 2-hop node is not.
            _declare(sdk, hot_keys=frozenset({
                f"Point:{ids[0]}", f"Point:{ids[1]}",
            }))
            _assert_refused(
                sdk._check_confidence(ids[0], require_calibration=False))
        finally:
            sdk.close()

    def test_an_evicted_node_marker_inside_two_hops_refuses(self, sdk_factory):
        sdk = sdk_factory()
        try:
            ids = _chain(sdk, evicted=1)
            # An unenumerated partial declaration (no per-key claim) with an
            # evicted node marker at hop 1 refuses.
            _declare(sdk, hot_keys=None)
            _assert_refused(
                sdk._check_confidence(ids[0], require_calibration=False))
        finally:
            sdk.close()

    def test_intact_two_hop_closure_with_distant_truncation_is_degraded_return(
            self, sdk_factory):
        sdk = sdk_factory()
        try:
            ids = _chain(sdk, length=4)

            # Intact 2-hop closure (c0, c1, c2 hot); truncation only at hop 3.
            _declare(sdk, hot_keys=frozenset({
                f"Point:{ids[0]}", f"Point:{ids[1]}", f"Point:{ids[2]}",
            }))
            from tortoise.ep import inspect_ep_truncation_boundary
            inspection = inspect_ep_truncation_boundary(
                sdk._get_proj().g, ids[0], max_hops=3)
            assert inspection is not None
            assert inspection.min_truncation_hop == 3
            assert inspection.degradation == DEGRADED_TRUNCATED_BOUNDARY

            sdk_view = sdk._check_confidence(ids[0], require_calibration=False)
            assert sdk_view["degraded"] == DEGRADED_TRUNCATED_BOUNDARY
            assert isinstance(sdk_view["mean"], float)
            assert sdk_view["alpha"] + sdk_view["beta"] > 0

            # An unenumerated partial declaration (the eviction pass shape)
            # with an intact 2-hop closure is the same degraded RETURN.
            _declare(sdk, hot_keys=None)
            sdk_view = sdk._check_confidence(ids[0], require_calibration=False)
            assert sdk_view["degraded"] == DEGRADED_TRUNCATED_BOUNDARY
            assert isinstance(sdk_view["mean"], float)
        finally:
            sdk.close()


class TestNeighbourClosure:
    """#16808 review P2/P3: what the hop walk must NOT count as an EP edge."""

    def test_definitional_measurement_predicate_is_not_an_ep_hop(self, sdk_factory):
        """A `measuredBy` bridge carries no EP factor (ONTOLOGY §8), so a
        non-resident far endpoint reached only through it is NOT truncation."""
        from tortoise.ep import inspect_ep_truncation_boundary

        sdk = sdk_factory()
        try:
            ids = _chain(sdk, length=2)
            other = sdk._create_point(
                "statement", "measured target", status="live")["id"]
            # The ONLY link from ids[0] to `other` is a definitional
            # measurement operator — EP's closure skips it, so the walk must too.
            sdk._create_operator("IMPL", ids[0], [other], label="measuredBy")

            _declare(sdk, hot_keys=frozenset({f"Point:{ids[0]}"}))
            inspection = inspect_ep_truncation_boundary(
                sdk._get_proj().g, ids[0], max_hops=2)
            assert inspection is not None
            # ids[1] is a REAL EP neighbour and is not hot -> truncation at 1.
            # Drop it from the picture and the measuredBy bridge alone must
            # leave the 2-hop closure intact.
            assert inspection.min_truncation_hop == 1

            _declare(sdk, hot_keys=frozenset({
                f"Point:{ids[0]}", f"Point:{ids[1]}",
            }))
            inspection = inspect_ep_truncation_boundary(
                sdk._get_proj().g, ids[0], max_hops=2)
            assert inspection is not None
            assert inspection.min_truncation_hop is None, (
                "the measuredBy bridge was walked as an EP hop — `other` is not "
                "hot, so it was counted as a truncation")
        finally:
            sdk.close()

    def test_a_multi_labelled_node_is_covered_by_any_of_its_labels(self):
        """`:Point:Object` declared hot as `Object:<id>` is resident (P3)."""
        from tortoise.ep import (
            _ep_declared_key_hot,
            _ep_labels_of_row,
        )

        decl = ResidencyDeclaration(
            coverage=COVERAGE_PARTIAL,
            hot_keys=frozenset({"Object:abc", "scoped:Subject:def"}),
        )
        labels = _ep_labels_of_row(["Object", "Point"])
        # BOTH epistemic labels survive — not only the first in label order.
        assert set(labels) == {"Point", "Object"}
        assert _ep_declared_key_hot(decl, labels, "abc") is True
        assert _ep_declared_key_hot(decl, labels, "def") is False
        assert _ep_declared_key_hot(
            decl, ("Point", "Subject"), "def") is True
        assert _ep_declared_key_hot(decl, labels, "missing") is False

    def test_engine_hop_failure_is_a_boundary_and_a_bug_is_not(self, sdk_factory):
        """A `ResponseError` (timeout / refused query) at a hop is the boundary
        signal; a programming error PROPAGATES instead of being laundered into
        an `insufficient_graph` verdict (P3)."""
        from redis.exceptions import ResponseError

        from tortoise.ep import ep_boundary_refusal, inspect_ep_truncation_boundary

        sdk = sdk_factory()
        try:
            ids = _chain(sdk, length=2)
            decl = ResidencyDeclaration(
                coverage=COVERAGE_PARTIAL,
                hot_keys=frozenset({f"Point:{ids[0]}", f"Point:{ids[1]}"}))
            inner = sdk._get_proj().g

            failing = _FailingGraph(
                inner, "IMPL|NAND", ResponseError("Query timed out"))
            inspection = inspect_ep_truncation_boundary(
                failing, ids[0], max_hops=2, declaration=decl)
            assert inspection is not None
            assert inspection.hop_failure is True
            assert inspection.min_truncation_hop == 1
            payload = ep_boundary_refusal(ids[0], inspection)
            assert payload["degraded"] == DEGRADED_INSUFFICIENT_GRAPH
            assert "hop read failed at hop 1" in payload["reason"]

            buggy = _FailingGraph(
                inner, "IMPL|NAND", ValueError("this is a bug, not a boundary"))
            with pytest.raises(ValueError, match="this is a bug"):
                inspect_ep_truncation_boundary(
                    buggy, ids[0], max_hops=2, declaration=decl)
        finally:
            sdk.close()


class TestEvictionPathDelivery:
    """What the REAL eviction declaration delivers — and what it cannot.

    `projection_eviction._declare_partial_residency` writes
    `coverage='partial', hot_keys=[]` and `cache_evictor` deletes with a bare
    `DETACH DELETE`, so:
      * an EVICTED CLAIM (`absent`, hop 0) IS refused — the delivered half;
      * an evicted hop-1/2 DEPENDENCY leaves no node and no edge to walk, so the
        closure reads intact and the answer is the `truncated_boundary` degraded
        return — the declared residual (see `inspect_ep_truncation_boundary`).
    """

    def test_the_eviction_declaration_shape_refuses_an_absent_claim(
            self, sdk_factory):
        sdk = sdk_factory()
        try:
            ids = _chain(sdk)
            # The exact shape _declare_partial_residency writes.
            declare_residency(
                sdk._get_proj().g,
                ResidencyDeclaration(
                    coverage=COVERAGE_PARTIAL, hot_keys=frozenset(),
                    source="eviction:make_room"))
            _assert_refused(
                sdk._check_confidence("evicted-claim", require_calibration=False))

            # …and an INTACT present claim under that same declaration is the
            # degraded RETURN, not a refusal.
            view = sdk._check_confidence(ids[0], require_calibration=False)
            assert view["degraded"] == DEGRADED_TRUNCATED_BOUNDARY
            assert isinstance(view["mean"], float)
        finally:
            sdk.close()


class TestConsumersHandleARefusedPosterior:
    """#16808 review: the EP door itself, and the review layer that reads it."""

    def _candidate(self, sdk, prior_id: str) -> str:
        return sdk._create_point(
            "statement", "conflicting belief", status="live",
            temporal_candidate=True, temporal_target_id=prior_id,
            temporal_target_ids=[prior_id])["id"]

    def test_ep_door_refuses_and_the_review_layer_queues_without_raising(
            self, sdk_factory):
        sdk = sdk_factory()
        try:
            prior = sdk._create_point(
                "statement", "prior belief", status="live")["id"]
            cand = self._candidate(sdk, prior)
            _declare(sdk, hot_keys=frozenset({"Point:not-resident"}))

            layer = VerdictLayer(sdk, auto_accept=True, ep=sdk._get_ep())
            # `VerdictLayer.ep_posterior` calls TortoiseEP.compute_confidence
            # DIRECTLY (the SDK door short-circuits before EP for a refusal, so
            # this is the EP-level guard's coverage).
            post = layer.ep_posterior(cand)
            assert post["mean"] is None
            assert post["degraded"] == DEGRADED_INSUFFICIENT_GRAPH

            # A refused posterior never raises on compare/format and is never
            # auto-accepted — it is queued for a human.
            report = layer.sweep(candidate_ids=[cand])
            assert report["auto_accepted"] == 0
            assert report["queued"] == 1
            assert sdk._get_point(cand)["reviewDecision"] == DECISION_QUEUED
        finally:
            sdk.close()

    def test_ep_door_annotates_a_distant_boundary(self, sdk_factory):
        sdk = sdk_factory()
        try:
            prior = sdk._create_point(
                "statement", "prior belief", status="live")["id"]
            cand = self._candidate(sdk, prior)
            # Enumerated partial covering every node the candidate's closure
            # touches -> intact, but the declaration is partial (distant).
            _declare(sdk, hot_keys=frozenset({
                f"Point:{cand}", f"Point:{prior}",
            }))
            layer = VerdictLayer(sdk, ep=sdk._get_ep())
            post = layer.ep_posterior(cand)
            assert isinstance(post["mean"], float)
            assert post["degraded"] == DEGRADED_TRUNCATED_BOUNDARY
        finally:
            sdk.close()

    def test_hidden_mean_view_keeps_the_degraded_annotation(self, sdk_factory):
        """The `visible_ids` hidden-mean shape (F2) carries `degraded` too."""
        sdk = sdk_factory()
        try:
            ids = _chain(sdk, length=4)
            _declare(sdk, hot_keys=frozenset({
                f"Point:{ids[0]}", f"Point:{ids[1]}", f"Point:{ids[2]}",
            }))
            view = sdk._get_confidence(
                ids[0], require_calibration=False, visible_ids=frozenset())
            assert set(view) == {"mean", "degraded"}
            assert isinstance(view["mean"], float)
            assert view["degraded"] == DEGRADED_TRUNCATED_BOUNDARY
        finally:
            sdk.close()


class TestDreamRefusedPassIsNotASilentNoOp:
    """#16808 review: a dream pass whose affected claims were ALL refused wrote
    nothing ON PURPOSE — `_guard_dream_progress` must not raise DreamNoOpError."""

    def test_all_refused_pass_records_the_reason_and_does_not_raise(
            self, sdk_factory):
        sdk = sdk_factory()
        try:
            ids = _chain(sdk, length=3)
            # Nothing is resident: every affected claim is refused at hop 0.
            _declare(sdk, hot_keys=frozenset({"Point:not-resident"}))
            # The guard's other arm ("no_ep_factors") must NOT be what saves
            # this pass: the chain has EP factors, so without the
            # truncation_boundary arm `_guard_dream_progress` raises.
            assert sdk._count_ep_factors(ids) > 0

            before = {
                cid: sdk._get_point(cid).get("confidence") for cid in ids}
            result = sdk._dream(mode="local", require_calibration=False)

            assert result["converged"] is True
            assert sdk._dream_metrics["last_pass_no_op_reason"] == "truncation_boundary"
            assert sdk._dream_metrics["last_belief_write_count"] == 0
            # No confidence was OVERWRITTEN BY THE DREAM WRITE-BACK: the pass
            # skipped every refused (mean None) claim instead of writing
            # confidence=NULL over it.
            for cid in ids:
                assert sdk._get_point(cid).get("confidence") is not None
                assert cid in before
            # …and the claims still read as refused at the boundary.
            _assert_refused(
                sdk._check_confidence(ids[0], require_calibration=False))
        finally:
            sdk.close()
