"""Read repair observes cached graph-storage headroom at both admission points."""

from datetime import UTC, datetime
from types import SimpleNamespace

from tortoise import allowance_gate, cache_rehydrate, graph_storage


def test_read_repair_respects_gate_thresholds_and_fresher_storage(monkeypatch):
    org = "rehydration-headroom-17485"
    monkeypatch.setattr(cache_rehydrate, "enabled", lambda: True)
    allowance_gate.reset_signal_state_for_tests()
    try:
        allowance_gate.enforce_allowances(
            {"org_id": org, "tier": "pro", "max_graph_storage_mb": 100},
            resource="points", truth_carried=True,
            meters={"graph_storage": lambda _: allowance_gate.MeterReading(
                used=162, measured_at=datetime.now(UTC).isoformat(),
            )},
        )
        assert allowance_gate.peek_org_graph_storage_headroom(org) == (100, 100, 150, 162)
        before = cache_rehydrate.rehydrate_counts()["skipped_over_budget"]
        assert cache_rehydrate.enqueue_rehydration(
            object(), org_id=org, graph_id="g", items=[("Point", "p")],
        ) == 0
        result = cache_rehydrate.hydrate_node_closure(
            object(), org_id=org, graph_id="g", label="Point", key="p",
        )
        assert result.reason == "over_budget"
        assert cache_rehydrate.rehydrate_counts()["skipped_over_budget"] == before + 2

        allowance_gate.record_org_graph_storage_usage(org, float("nan"))
        assert cache_rehydrate._org_over_rehydration_budget(org)
        allowance_gate.record_org_graph_storage_usage(org, 99)
        assert not cache_rehydrate._org_over_rehydration_budget(org)
        monkeypatch.setattr(graph_storage, "peek_org_live_storage", lambda _: (
            SimpleNamespace(ok=True, total_mb=100), {},
        ))
        assert cache_rehydrate._org_over_rehydration_budget(org)
    finally:
        allowance_gate.reset_signal_state_for_tests()
        allowance_gate.clear_cache_fold_denial()
