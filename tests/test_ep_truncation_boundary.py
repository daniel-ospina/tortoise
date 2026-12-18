"""#16801 / SEARCH-ARCHITECTURE §7 — EP truncation boundary markers.

A confidence computed over a PARTIAL-residency graph must say what the
boundary cost it: within 2 hops of a truncated boundary the claim is REFUSED
(`degraded: "insufficient_graph"`, `residency: "not-hot"`); beyond 2 hops the
confidence is returned annotated `degraded: "truncated_boundary"`. On a
COMPLETE graph the answer is byte-identical and carries no `degraded` key.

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


def _chain(sdk, length: int = 4) -> list[str]:
    """A live IMPL chain c0 -> c1 -> c2 -> c3 (one operator-mediated claim-hop per link)."""
    ids = [
        sdk._create_point("statement", f"boundary claim {i}", status="live")["id"]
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


class TestClassifier:
    def test_the_reason_strings_are_attached_to_degraded_not_a_fifth_term(self):
        assert EP_BOUNDARY_DEGRADATIONS == (
            DEGRADED_TRUNCATED_BOUNDARY,
            DEGRADED_INSUFFICIENT_GRAPH,
        )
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


class TestConfidenceDoors:
    def test_complete_graph_is_byte_identical_and_unannotated(self, sdk_factory):
        sdk = sdk_factory()
        try:
            ids = _chain(sdk)
            ep = sdk._get_ep()
            # Settle any lazy-consistency dream before taking the baseline.
            sdk.check_confidence(ids[0], require_calibration=False)
            before_ep = ep.compute_confidence(ids[0])
            before_sdk = sdk.check_confidence(ids[0], require_calibration=False)
            declare_residency(
                sdk._get_proj().g,
                ResidencyDeclaration(coverage=COVERAGE_COMPLETE),
            )
            after_ep = ep.compute_confidence(ids[0])
            after_sdk = sdk.check_confidence(ids[0], require_calibration=False)
            assert before_ep == after_ep == before_sdk == after_sdk
            assert set(after_ep) == {
                "mean", "variance", "alpha", "beta", "effective_n",
            }
            assert "degraded" not in after_ep
            assert "degraded" not in after_sdk
        finally:
            sdk.close()

    def test_non_resident_and_near_boundary_claims_are_refused(self, sdk_factory):
        sdk = sdk_factory()
        try:
            ids = _chain(sdk)
            g = sdk._get_proj().g
            ep = sdk._get_ep()

            # 0 hops: the target claim is not resident at all.
            _declare(sdk, hot_keys=None)
            _assert_refused(ep.compute_confidence("missing-claim"))
            _assert_refused(
                sdk.check_confidence("missing-claim", require_calibration=False))

            # 1 hop: only the target is declared hot; its neighbour is not.
            _declare(sdk, hot_keys=frozenset({f"Point:{ids[0]}"}))
            _assert_refused(ep.compute_confidence(ids[0]))
            _assert_refused(
                sdk.check_confidence(ids[0], require_calibration=False))

            # 2 hops: target + 1-hop neighbour are hot; the 2-hop node is not.
            _declare(sdk, hot_keys=frozenset({
                f"Point:{ids[0]}", f"Point:{ids[1]}",
            }))
            _assert_refused(ep.compute_confidence(ids[0]))
            _assert_refused(
                sdk.check_confidence(ids[0], require_calibration=False))

            # An unmaterialised/evicted node marker inside 2 hops refuses too.
            _declare(sdk, hot_keys=None)
            g.query(
                "MATCH (n:Point {id:$id}) SET n.evicted = true",
                params={"id": ids[1]},
            )
            _assert_refused(ep.compute_confidence(ids[0]))
            g.query(
                "MATCH (n:Point {id:$id}) REMOVE n.evicted",
                params={"id": ids[1]},
            )
        finally:
            sdk.close()

    def test_intact_two_hop_closure_with_distant_truncation_is_degraded_return(
            self, sdk_factory):
        sdk = sdk_factory()
        try:
            ids = _chain(sdk, length=4)
            ep = sdk._get_ep()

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

            ep_view = ep.compute_confidence(ids[0])
            sdk_view = sdk.check_confidence(ids[0], require_calibration=False)
            for view in (ep_view, sdk_view):
                assert view["degraded"] == DEGRADED_TRUNCATED_BOUNDARY
                assert isinstance(view["mean"], float)
                assert view["alpha"] + view["beta"] > 0

            # An unenumerated partial declaration (the eviction pass shape)
            # with an intact 2-hop closure is the same degraded RETURN.
            _declare(sdk, hot_keys=None)
            ep_view = ep.compute_confidence(ids[0])
            sdk_view = sdk.check_confidence(ids[0], require_calibration=False)
            assert ep_view["degraded"] == DEGRADED_TRUNCATED_BOUNDARY
            assert sdk_view["degraded"] == DEGRADED_TRUNCATED_BOUNDARY
            assert isinstance(sdk_view["mean"], float)
        finally:
            sdk.close()
