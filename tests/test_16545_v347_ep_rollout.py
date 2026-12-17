"""Tests for graph-scripts/16545_rollout_v347_ep_messages.py (v3.47 EP rollout).

Verifies:
  1. Dry-run detects pre-v3.47 dual-positive and single-sided persisted edge
     messages without mutating any edge slot or claim confidence.
  2. Apply clears persisted edge messages (journaled via invalidate_messages),
     runs a cold full dream, eliminates dual-positive pre-v3.47 slots, and
     recovers exact v3.47 Tilted-Beta beliefs matching a clean from-scratch graph
     — including for claims in disconnected components outside a local 2-hop window.
  3. Idempotent re-run on an already-migrated graph and clean no-op on an
     operator-less graph.
  4. Non-test graph safety guard refuses writes without --yes.
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from tortoise.sdk import TortoiseSDK

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SCRIPT_PATH = _REPO_ROOT / "graph-scripts" / "16545_rollout_v347_ep_messages.py"


def _load_script():
    spec = importlib.util.spec_from_file_location(
        "rollout_v347_ep_messages", _SCRIPT_PATH
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_sdk(tmp_path: Path, name: str) -> TortoiseSDK:
    events = tmp_path / f"{name}_events"
    events.mkdir()
    return TortoiseSDK(
        db_path=str(tmp_path / f"{name}.db"),
        event_log_path=str(events / "events.jsonl"),
    )


def _read_conf(sdk: TortoiseSDK, pid: str) -> float:
    row = sdk._get_proj().g.ro_query(
        "MATCH (n:Point {id: $id}) RETURN n.confidence",
        params={"id": pid},
    ).result_set[0]
    return float(row[0])


def _build_two_component_graph(sdk: TortoiseSDK) -> dict[str, str]:
    """Two disconnected components so a local 2-hop pass on component 1
    would leave pre-v3.47 messages stranded on component 2."""
    # Component 1: strong support A -> B
    a = sdk._create_point("statement", "A: observed premise", dedup=False)["id"]
    b = sdk._create_point("statement", "B: derived conclusion", dedup=False)["id"]
    sdk._set_point_baseline(a, 10.0, 1.0)
    op1 = sdk._create_operator("IMPL", a, [b], label="supports", direction="->")["id"]

    # Component 2 (unconnected to component 1): equal opposing C -> E and D -| E
    c = sdk._create_point("statement", "C: pro argument", dedup=False)["id"]
    d = sdk._create_point("statement", "D: con argument", dedup=False)["id"]
    e = sdk._create_point("statement", "E: contested target", dedup=False)["id"]
    sdk._set_point_baseline(c, 10.0, 1.0)
    sdk._set_point_baseline(d, 10.0, 1.0)
    op2 = sdk._create_operator("IMPL", c, [e], label="supports", direction="->")["id"]
    op3 = sdk._create_operator("NAND", d, [e], label="refutes", direction="->")["id"]

    return {"a": a, "b": b, "c": c, "d": d, "e": e, "op1": op1, "op2": op2, "op3": op3}


def test_rollout_clears_pre_v347_messages_and_matches_clean_v347_beliefs(tmp_path: Path):
    mod = _load_script()

    # Build a clean reference graph with exact v3.47 Tilted-Beta beliefs.
    ref_sdk = _make_sdk(tmp_path, "ref")
    try:
        ref_ids = _build_two_component_graph(ref_sdk)
        ref_sdk._dream(mode="full", warm_start=False, require_calibration=False)
        ref_confs = {
            k: _read_conf(ref_sdk, ref_ids[k])
            for k in ("a", "b", "c", "d", "e")
        }
    finally:
        ref_sdk.close()

    # Build a graph contaminated with pre-v3.47 Beta natural-parameter messages:
    # - dual-positive (msg_alpha=5.0, msg_beta=2.0) on component 1
    # - skewed pre-v3.47 NAND weight (msg_beta=9.0) + dual-positive back_msg on component 2
    sdk = _make_sdk(tmp_path, "migrated")
    try:
        ids = _build_two_component_graph(sdk)
        ep = sdk._get_ep()
        # Plant pre-v3.47 legacy message slots directly (simulating a persisted pre-v3.47 DB):
        # - dual-positive (msg_alpha=5.0, msg_beta=2.0) on component 1
        # - negative msg_alpha (-0.34, 0.33) + dual-positive back_msg on component 2
        ep._write_message(ids["op1"], ids["b"], 5.0, 2.0, rel_type="IMPL")
        ep._write_message(ids["op3"], ids["e"], -0.34, 9.0, rel_type="NAND")
        ep._write_back_message(ids["op3"], ids["e"], 3.0, 1.5, rel_type="NAND")

        # Dry-run must detect both dual-positive edges and the negative slot without writing.
        dry = mod.rollout_v347_ep_messages(sdk, dry_run=True)
        assert dry["dry_run"] is True
        assert dry["converged"] is True
        assert dry["cleared_edges"] == 0
        assert dry["before"]["dual_positive_edges"] == 2
        assert dry["before"]["negative_slot_edges"] == 1
        assert dry["before"]["edges_with_messages"] == 2
        assert dry["after"] == dry["before"]

        # Verify dry-run left the planted slots untouched.
        check_rows = sdk._get_proj().g.ro_query(
            "MATCH (op:Point {id: $op1})-[r:IMPL]->(t:Point {id: $b}) "
            "RETURN r.msg_alpha, r.msg_beta",
            params={"op1": ids["op1"], "b": ids["b"]},
        ).result_set
        assert check_rows == [[5.0, 2.0]]

        # Apply rollout: clears all edge messages + runs cold full dream.
        applied = mod.rollout_v347_ep_messages(sdk, dry_run=False)
        assert applied["dry_run"] is False
        assert applied["converged"] is True
        assert applied["cleared_edges"] == 6  # 3 binary operators × 2 edges each
        assert applied["after"]["dual_positive_edges"] == 0
        assert applied["after"]["negative_slot_edges"] == 0

        # Every node in BOTH components now matches the clean v3.47 reference exactly.
        for key in ("a", "b", "c", "d", "e"):
            got = _read_conf(sdk, ids[key])
            assert got == pytest.approx(ref_confs[key], abs=1e-4), (
                f"mismatch on {key}: got={got} expected={ref_confs[key]}"
            )
        # Symmetric pro/con on E must cancel cleanly to 0.50 (not dragged by stale msg_beta=9.0).
        assert _read_conf(sdk, ids["e"]) == pytest.approx(0.5, abs=1e-3)

        # Idempotent re-run converges cleanly with identical beliefs and 0 dual-positive edges.
        rerun = mod.rollout_v347_ep_messages(sdk, dry_run=False)
        assert rerun["converged"] is True
        assert rerun["after"]["dual_positive_edges"] == 0
        for key in ("a", "b", "c", "d", "e"):
            got = _read_conf(sdk, ids[key])
            assert got == pytest.approx(ref_confs[key], abs=1e-4)
    finally:
        sdk.close()


def test_rollout_handles_empty_and_operatorless_graphs(tmp_path: Path):
    mod = _load_script()
    sdk = _make_sdk(tmp_path, "empty")
    try:
        sdk._create_point("statement", "Standalone claim without operators", dedup=False)
        report = mod.rollout_v347_ep_messages(sdk, dry_run=False)
        assert report["converged"] is True
        assert report["cleared_edges"] == 0
        assert report["before"]["total_ep_edges"] == 0
        assert report["after"]["dual_positive_edges"] == 0
    finally:
        sdk.close()


def test_guard_blocks_non_test_graph_without_yes():
    mod = _load_script()
    # Test-prefixed graphs pass without --yes.
    mod.guard_target_graph("tortoise_test_ci", yes=False)
    mod.guard_target_graph("test_local", yes=False)
    # Non-test graphs pass with --yes.
    mod.guard_target_graph("org_prod_123", yes=True)
    # Non-test graphs fail closed without --yes.
    with pytest.raises(SystemExit) as exc_info:
        mod.guard_target_graph("org_prod_123", yes=False)
    assert exc_info.value.code == 1


def test_cli_dry_run_and_apply_over_embedded_db_path(tmp_path: Path, capsys):
    mod = _load_script()
    db_file = tmp_path / "cli_rollout.db"
    events = tmp_path / "cli_events"
    events.mkdir()
    sdk = TortoiseSDK(db_path=str(db_file), event_log_path=str(events / "events.jsonl"))
    try:
        ids = _build_two_component_graph(sdk)
        ep = sdk._get_ep()
        ep._write_message(ids["op1"], ids["b"], 4.0, 1.5, rel_type="IMPL")
    finally:
        sdk.close()

    # Dry-run CLI returns 0 and reports the dual-positive pre-v3.47 edge without writing.
    rc_dry = mod.main(["--db-path", str(db_file), "--json"])
    assert rc_dry == 0
    dry_payload = json.loads(capsys.readouterr().out)
    assert dry_payload["ok"] is True
    assert dry_payload["dry_run"] is True
    assert dry_payload["reports"][0]["before"]["dual_positive_edges"] == 1

    # Apply CLI clears edge messages and re-dreams cleanly.
    rc_apply = mod.main(["--db-path", str(db_file), "--apply", "--yes", "--json"])
    assert rc_apply == 0
    apply_payload = json.loads(capsys.readouterr().out)
    assert apply_payload["ok"] is True
    assert apply_payload["dry_run"] is False
    assert apply_payload["reports"][0]["converged"] is True
    assert apply_payload["reports"][0]["after"]["dual_positive_edges"] == 0


def test_iter_orgs_unpacks_query_all_tuple_and_checks_complete(monkeypatch):
    import tortoise.supabase_control as sc

    mod = _load_script()

    class _FakeCP:
        def __init__(self, complete: bool):
            self._complete = complete

        def query_all(self, table, *, select=None, filters=None):
            assert table == "organizations"
            assert "id" in (select or [])
            return ([{"id": "org_alpha", "graph_name": "org_org_alpha"}], self._complete)

    def _fake_graph_metadata(_cp, org_id):
        assert org_id == "org_alpha"
        return [
            {
                "graph_id": "default",
                "stable_id": "g_def1",
                "namespace": "org_org_alpha",
                "kind": "default",
            },
            {
                "graph_id": "g_custom2",
                "stable_id": "g_custom2",
                "namespace": "org_org_alpha_g_custom2",
                "kind": "custom",
            },
        ]

    monkeypatch.setattr(sc, "is_supabase_enabled", lambda: True)
    monkeypatch.setattr(sc, "get_control_plane", lambda: _FakeCP(True))
    monkeypatch.setattr(sc, "graph_metadata", _fake_graph_metadata)
    graphs = mod._iter_org_graphs()
    assert graphs == [
        {
            "org_id": "org_alpha",
            "graph_id": "g_def1",
            "graph_name": "org_org_alpha",
            "kind": "default",
        },
        {
            "org_id": "org_alpha",
            "graph_id": "g_custom2",
            "graph_name": "org_org_alpha_g_custom2",
            "kind": "custom",
        },
    ]

    # Incomplete pagination must fail closed rather than silently falling back or partial-rolling.
    monkeypatch.setattr(sc, "get_control_plane", lambda: _FakeCP(False))
    with pytest.raises(RuntimeError, match="incomplete"):
        mod._iter_org_graphs()


def test_rollout_succeeds_when_full_dream_converges_with_partial_coverage(tmp_path: Path):
    """Graphs with mitigation/passive claims naturally report coverage < 1.0
    even after mode='full' converges across 100% of live operators; rollout
    must trust converged_all rather than spinning stale-first loops."""
    mod = _load_script()
    sdk = _make_sdk(tmp_path, "partial_cov")
    try:
        ids = _build_two_component_graph(sdk)
        # Attach a relevance modifier point via the SDK so reachable claims > affected claims.
        sdk._mitigate_operator(
            ids["op1"],
            "relevance modifier context",
            charge="decrease",
            magnitude="slight",
        )
        report = mod.rollout_v347_ep_messages(sdk, dry_run=False)
        assert report["converged"] is True
        assert report["followup_passes"] == 0
        assert report["after"]["dual_positive_edges"] == 0
        assert report["after"]["negative_slot_edges"] == 0
    finally:
        sdk.close()
