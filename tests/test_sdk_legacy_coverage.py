"""Coverage expansion for pre-existing TortoiseSDK methods (#257).

Targets the untested method families listed in issue #257:
supersede_point / invalidate_point, annotate_operator /
mitigate_operator, team_create, set_point_baseline /
calibrate_summary. Each family gets a happy-path + error-path test
where applicable, running against embedded FalkorDBLite (temp dir —
no Docker needed, per AGENTS.md).
"""
from __future__ import annotations

import os
import sys
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from tortoise.exceptions import ControlPlaneError
from tortoise.sdk import TortoiseSDK


@pytest.fixture
def sdk(shared_embedded_db):
    """One shared embedded FalkorDBLite server for the whole session (#176).

    Per-test isolation via a unique test_* namespace graph (the bulk-wipe
    guard requires test-prefixed graph names), so the subprocess count stays
    at 1 instead of one redislite server per test.
    """
    ns = f"test_sdkcov_{uuid.uuid4().hex[:8]}"
    sdk = TortoiseSDK(db_path=shared_embedded_db, namespace=ns)
    yield sdk
    sdk.close()


def _make_operator(sdk: TortoiseSDK, name: str = "op-1") -> str:
    return sdk._create_point("operator", name, is_operator=True)["id"]


def _make_claim(sdk: TortoiseSDK, content: str = "claim content") -> str:
    return sdk._create_point("statement", content)["id"]


# ── supersede_point ────────────────────────────────────────────────────


class TestSupersedePoint:
    def test_supersede_marks_old_outdated_and_links_corrects(self, sdk):
        old = _make_claim(sdk, "old claim")
        new = _make_claim(sdk, "new claim")

        result = sdk._supersede_point(old, new)

        assert result["invalidated"] is True
        assert result["id"] == old
        assert result["corrected_by"] == new
        assert sdk._get_point(old)["outdated"] is True

        proj = sdk._get_proj()
        rows = proj.g.query(
            "MATCH (a:Point {id:$new})-[:CORRECTS]->(b:Point {id:$old}) RETURN 1",
            params={"new": new, "old": old},
        ).result_set
        assert rows, "CORRECTS edge missing after supersede"

    def test_supersede_transfers_edges(self, sdk):
        old = _make_claim(sdk, "old with edge")
        target = _make_claim(sdk, "target")
        sdk._create_operator("IMPL", old, [target])
        new = _make_claim(sdk, "new claim")

        sdk._supersede_point(old, new)

        # The IMPL edge should now point at the new point, not the old one
        proj = sdk._get_proj()
        rows = proj.g.query(
            "MATCH (op:Point {is_operator:true})-[:IMPL]->(n:Point {id:$new}) RETURN 1",
            params={"new": new},
        ).result_set
        assert rows, "IMPL edge not transferred to new point"
        stale = proj.g.query(
            "MATCH (op:Point {is_operator:true})-[:IMPL]->(n:Point {id:$old}) RETURN 1",
            params={"old": old},
        ).result_set
        assert not stale, "IMPL edge still points at superseded point"


# ── invalidate_point ───────────────────────────────────────────────────


class TestInvalidatePoint:
    def test_invalidate_marks_outdated(self, sdk):
        pid = _make_claim(sdk, "to invalidate")
        replacement = _make_claim(sdk, "replacement")

        result = sdk._invalidate_point(pid, replacement)

        assert result == {"invalidated": True, "id": pid, "corrected_by": replacement}
        assert sdk._get_point(pid)["outdated"] is True


# ── annotate_operator ──────────────────────────────────────────────────


class TestAnnotateOperator:
    def test_annotate_happy_path(self, sdk):
        op = _make_operator(sdk)

        result = sdk._annotate_operator(op, 0.3, 0.8, 0.9, 0.4)

        assert result["annotator_bias"] == 0.3
        assert result["annotator_precision"] == 0.8
        assert result["annotator_consistency"] == 0.9
        assert result["annotator_directness"] == 0.4

    def test_annotate_rejects_missing_operator(self, sdk):
        with pytest.raises(ValueError, match="not found"):
            sdk._annotate_operator("no-such-op", 0.5, 0.5, 0.5, 0.5)

    def test_annotate_rejects_non_operator(self, sdk):
        pid = _make_claim(sdk)
        with pytest.raises(ValueError, match="not an operator"):
            sdk._annotate_operator(pid, 0.5, 0.5, 0.5, 0.5)

    @pytest.mark.parametrize("bad", [(1.5, 0.5, 0.5, 0.5), (-0.1, 0.5, 0.5, 0.5),
                                     (0.5, 1.1, 0.5, 0.5), (0.5, 0.5, 0.5, -0.2)])
    def test_annotate_rejects_out_of_range_dims(self, sdk, bad):
        op = _make_operator(sdk)
        with pytest.raises(ValueError):
            sdk._annotate_operator(op, *bad)


# ── mitigate_operator ──────────────────────────────────────────────────


class TestMitigateOperator:
    def test_mitigate_happy_path(self, sdk):
        op = _make_operator(sdk)

        result = sdk._mitigate_operator(op, "outdated source", strength=0.3)

        assert result["id"]
        assert result["mitigation_strength"] == 0.3

    def test_mitigate_is_idempotent(self, sdk):
        op = _make_operator(sdk)

        # #16545 (ONTOLOGY v3.47 P14): retrying the SAME reason updates
        # idempotently; distinct reasons create independent relevance modifiers.
        first = sdk._mitigate_operator(op, "reason A", strength=0.3)
        second = sdk._mitigate_operator(op, "reason A", strength=0.7)

        # Same mitigation point updated, not duplicated
        assert first["id"] == second["id"]
        assert second["mitigation_strength"] == 0.7

        distinct = sdk._mitigate_operator(op, "reason B", strength=0.5)
        assert distinct["id"] != first["id"]

    def test_mitigate_rejects_bad_strength(self, sdk):
        op = _make_operator(sdk)
        with pytest.raises(ValueError, match="strength"):
            sdk._mitigate_operator(op, "reason", strength=1.5)

    def test_mitigate_rejects_missing(self, sdk):
        with pytest.raises(ValueError, match="not found"):
            sdk._mitigate_operator("ghost", "reason")


# ── team_create (multi-tenancy) ────────────────────────────────────────


class TestTeamCreate:
    def test_team_create_returns_team(self, sdk):
        result = sdk._org_create("team-alpha")

        assert result["name"] == "team-alpha"
        # #16812: namespace derives from the opaque minted id, not the name
        assert result["graph_name"] == f"org_{result['id']}"
        assert result["api_key"].startswith("tt_")

    def test_team_create_namespaces_graph(self, sdk):
        sdk._org_create("team-beta")

        # A team-scoped SDK reads its own namespace graph (same embedded DB)
        org_sdk = TortoiseSDK(db_path=sdk._db_path, namespace="team-beta")
        try:
            proj = org_sdk._get_proj()
            # Epic #1647 (PR #1684 CI-fix): the embedded lane's namespace
            # graph is the raw team_team-beta; the docker lane's redirect
            # derives a per-path test_<stem>_<hash> graph. Both isolate the
            # team's namespace — the assertion is the ISOLATION property
            # (team-scoped SDK lands on ITS graph), not a lane-specific
            # literal.
            if os.environ.get("TORTOISE_DB_URI"):
                assert proj.graph_name.startswith("test_"), (
                    f"docker lane must derive a test_ graph, got {proj.graph_name}")
                # isolation: the team-beta SDK's graph differs from the base
                # sdk's graph (per-path derivation folds the explicit name —
                # team_team-beta vs the base namespace's name)
                base_name = sdk._get_proj().graph_name
                assert proj.graph_name != base_name, (
                    f"team graph {proj.graph_name} collides with base {base_name}")
            else:
                assert proj.graph_name == "org_team-beta"
        finally:
            org_sdk.close()

    @pytest.mark.parametrize("bad", ["Bad\x00Name", "", "x" * 65])
    def test_team_create_rejects_bad_names(self, sdk, bad):
        with pytest.raises(ControlPlaneError):
            sdk._org_create(bad)


# ── set_point_baseline / calibrate_summary ─────────────────────────────


class TestBaselineCalibration:
    def test_set_point_baseline_persists_to_graph(self, sdk):
        pid = _make_claim(sdk, "baselined claim")

        sdk._set_point_baseline(pid, 5.0, 2.0)

        # Persisted to the graph (survives a fresh SDK over the same DB,
        # same namespace graph)
        fresh = TortoiseSDK(db_path=sdk._db_path, namespace=sdk._namespace)
        try:
            point = fresh._get_point(pid)
            assert point["baseline_set"] is True
            assert point["baseline_source"] == "set-by-author"
            assert point["ep_alpha"] == 5.0
            assert point["ep_beta"] == 2.0
        finally:
            fresh.close()

    def test_calibrate_summary_reports_calibrated_and_suggested(self, sdk):
        calibrated = _make_claim(sdk, "calibrated claim")
        sdk._set_point_baseline(calibrated, 5.0, 2.0)
        uncalibrated = _make_claim(sdk, "uncalibrated claim")

        result = {item["id"]: item for item in sdk._calibrate_summary()}

        assert calibrated in result
        assert result[calibrated]["calibrated"] is True
        assert uncalibrated in result
        assert result[uncalibrated]["calibrated"] is False
        assert "suggestion" in result[uncalibrated]
