"""Cohesive behavioural tests for #14344 product-path wiring of coverage_loop and temporal_leg."""
from __future__ import annotations

from unittest.mock import patch

from tortoise.coverage_loop import COVERAGE_LOOP_ENV, coverage_loop_enabled
from tortoise.sdk import TortoiseSDK
from tortoise.temporal_leg import (
    TEMPORAL_LEG_ENV,
    extract_ordering_anchors,
    temporal_leg_enabled,
)


def _make_sdk(tmp_path, name: str) -> TortoiseSDK:
    return TortoiseSDK(db_path=str(tmp_path / f"{name}.db"), namespace=f"ns_{name}")


def test_default_off_byte_identical_and_env_resolution(tmp_path, monkeypatch):
    monkeypatch.delenv(COVERAGE_LOOP_ENV, raising=False)
    monkeypatch.delenv(TEMPORAL_LEG_ENV, raising=False)
    assert coverage_loop_enabled() is False
    assert temporal_leg_enabled() is False
    monkeypatch.setenv(COVERAGE_LOOP_ENV, "1")
    monkeypatch.setenv(TEMPORAL_LEG_ENV, "true")
    assert coverage_loop_enabled() is True
    assert temporal_leg_enabled() is True
    assert coverage_loop_enabled(False) is False
    assert temporal_leg_enabled(False) is False

    monkeypatch.delenv(COVERAGE_LOOP_ENV, raising=False)
    monkeypatch.delenv(TEMPORAL_LEG_ENV, raising=False)
    sdk = _make_sdk(tmp_path, "off")
    sdk._create_point("statement", "Project Aurora uses Postgres for durable history.", session_id="s1")
    trace_off: list[dict] = []
    rows_off = sdk._tortoise_fts_query("Project Aurora Postgres", limit=5, leg_trace=trace_off)
    assert rows_off
    assert all(e.get("leg") not in ("coverage_loop", "temporal_leg") for e in trace_off)

    trace_explicit: list[dict] = []
    rows_explicit = sdk._tortoise_fts_query(
        "Project Aurora Postgres", limit=5, leg_trace=trace_explicit,
        coverage_loop=False, temporal_leg=False,
    )
    assert [r["id"] for r in rows_explicit] == [r["id"] for r in rows_off]


def test_coverage_loop_recovers_cross_session_evidence_via_contains_edge(tmp_path, monkeypatch):
    """Capture-shaped graph: turn Points have NO session_id/sessionId prop — only (:Session)-[:CONTAINS]->(:Point)."""
    monkeypatch.delenv(COVERAGE_LOOP_ENV, raising=False)
    sdk = _make_sdk(tmp_path, "cl_contains")
    proj = sdk._get_proj()

    # Create Object anchor "harbor" and 2 Sessions connected solely via CONTAINS
    proj._upsert_object({"id": "obj_harbor", "name": "harbor", "object_kind": "core:other"})
    proj.g._query("MERGE (:Session {id: 'sess_a', created_at: '2026-05-01T10:00:00Z'})")
    proj.g._query("MERGE (:Session {id: 'sess_b', created_at: '2026-05-05T10:00:00Z'})")

    p1 = sdk._create_point("statement", "harbor deployment checklist requires blue green rollout")["id"]
    p2 = sdk._create_point("statement", "harbor latency spike came from cold pool connections")["id"]
    p3 = sdk._create_point("statement", "coldstart canary fallback metric alert verified in staging")["id"]

    # Attach CONTAINS edges (NO session_id / sessionId property on points!) and aboutObject links
    proj.g._query(
        "MATCH (sa:Session {id: 'sess_a'}), (sb:Session {id: 'sess_b'}), "
        "(o:Object {id: 'obj_harbor'}), "
        "(p1:Point {id: $p1}), (p2:Point {id: $p2}), (p3:Point {id: $p3}) "
        "MERGE (sa)-[:CONTAINS]->(p1) "
        "MERGE (sa)-[:CONTAINS]->(p2) "
        "MERGE (sb)-[:CONTAINS]->(p3) "
        "MERGE (p1)-[:aboutObject]->(o) "
        "MERGE (p2)-[:aboutObject]->(o) "
        "MERGE (p3)-[:aboutObject]->(o) "
        "SET p3.search_keys = 'harbor-canary coldstart canary'",
        params={"p1": p1, "p2": p2, "p3": p3},
    )

    trace_base: list[dict] = []
    base = sdk._tortoise_fts_query("harbor deployment latency", limit=2, leg_trace=trace_base)
    base_ids = [r["id"] for r in base]
    assert p3 not in base_ids

    trace_cl: list[dict] = []
    armed = sdk._tortoise_fts_query(
        "harbor deployment latency", limit=2, leg_trace=trace_cl,
        coverage_loop=True,
    )
    cl_entries = [e for e in trace_cl if e.get("leg") == "coverage_loop"]
    assert len(cl_entries) == 1
    assert cl_entries[0]["ran"] is True
    assert cl_entries[0]["degraded"] is False
    assert cl_entries[0]["reason"] == "ok"
    assert p3 in [r["id"] for r in armed]


def test_temporal_leg_promotes_comparison_anchor_without_evicting_and_fails_open(tmp_path):
    assert extract_ordering_anchors(
        "Which item did I purchase first, the dog bed for Max or the training pads?"
    ) == ("the dog bed for max", "the training pads")

    sdk = _make_sdk(tmp_path, "tl_anchor")
    proj = sdk._get_proj()
    for i in range(6):
        pid = sdk._create_point(
            "statement",
            f"routine kennel note {i} about dog bed Max schedule",
        )["id"]
        proj.g._query(
            "MATCH (p:Point {id: $id}) SET p.validFrom = $d, p.sessionId = $sid",
            params={"id": pid, "d": f"2026-06-0{i + 1}", "sid": f"s_noise_{i}"},
        )
    target = sdk._create_point(
        "statement",
        "ordered replacement training pads from pet supplier yesterday",
    )["id"]
    proj.g._query(
        "MATCH (p:Point {id: $id}) SET p.validFrom = '2026-06-09', p.sessionId = 's_pads'",
        params={"id": target},
    )

    query = "Which item did I purchase first, dog bed for Max or training pads?"
    trace_tl: list[dict] = []
    rows = sdk._tortoise_fts_query(
        query, limit=4, pool_size=20, temporal_leg=True, leg_trace=trace_tl,
    )
    tl_entries = [e for e in trace_tl if e.get("leg") == "temporal_leg"]
    assert len(tl_entries) == 1
    assert tl_entries[0]["ran"] is True
    assert tl_entries[0]["degraded"] is False
    assert target in [r["id"] for r in rows]

    # Independent fail-open: an exception inside coverage_loop must NOT break
    # search, must NOT mark degraded=True, and must NOT block temporal_leg.
    trace_fail: list[dict] = []
    with patch("tortoise.coverage_loop.facet_census", side_effect=RuntimeError("boom")):
        rows_fail = sdk._tortoise_fts_query(
            query, limit=4, coverage_loop=True, temporal_leg=True, leg_trace=trace_fail,
        )
    assert len(rows_fail) == 4
    fail_entries = [e for e in trace_fail if e.get("leg") == "coverage_loop"]
    assert len(fail_entries) == 1
    assert fail_entries[0]["degraded"] is False
    assert fail_entries[0]["reason"] == "failed"
    tl_after_fail = [e for e in trace_fail if e.get("leg") == "temporal_leg"]
    assert len(tl_after_fail) == 1
    assert tl_after_fail[0]["ran"] is True
    assert tl_after_fail[0]["degraded"] is False


def test_coverage_loop_skips_when_threshold_or_filters_set(tmp_path):
    sdk = _make_sdk(tmp_path, "cl_filtered")
    sdk._create_point("statement", "alpha beta gamma claim", session_id="s1")
    trace: list[dict] = []
    sdk._tortoise_fts_query("alpha beta", limit=5, threshold=0.01, coverage_loop=True, leg_trace=trace)
    cl_entries = [e for e in trace if e.get("leg") == "coverage_loop"]
    assert len(cl_entries) == 1
    assert cl_entries[0]["ran"] is False
    assert cl_entries[0]["reason"] == "skipped_filtered_query"
