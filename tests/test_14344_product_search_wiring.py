"""Cohesive behavioural tests for #14344 product-path wiring of coverage_loop and temporal_leg."""
from __future__ import annotations

from unittest.mock import patch

import pytest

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
    assert all(e.get("leg") not in ("coverage_loop", "temporal_leg")
               for e in trace_explicit)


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


def test_temporal_leg_promotes_comparison_anchor_and_fails_open(tmp_path):
    assert extract_ordering_anchors(
        "Which item did I purchase first, the dog bed for Max or the training pads?"
    ) == ("the dog bed for max", "the training pads")

    sdk = _make_sdk(tmp_path, "tl_anchor")
    proj = sdk._get_proj()
    # The rare-term "training pads" docs fill the base page; the first
    # anchor's ("dog bed Max") docs sit deeper in the base ranking, so a
    # promoted anchor pick is observable as a new id entering the page.
    for i in range(4):
        pid = sdk._create_point(
            "statement",
            f"ordered replacement training pads from pet supplier note {i}",
        )["id"]
        proj.g._query(
            "MATCH (p:Point {id: $id}) SET p.validFrom = $d, p.sessionId = $sid",
            params={"id": pid, "d": f"2026-06-0{i + 1}", "sid": f"s_pads_{i}"},
        )
    beds: list[str] = []
    for i in range(4):
        pid = sdk._create_point(
            "statement",
            f"routine kennel note {i} about dog bed Max schedule",
        )["id"]
        proj.g._query(
            "MATCH (p:Point {id: $id}) SET p.validFrom = $d, p.sessionId = $sid",
            params={"id": pid, "d": f"2026-06-0{i + 8}", "sid": f"s_bed_{i}"},
        )
        beds.append(pid)

    query = "Which item did I purchase first, dog bed for Max or training pads?"
    base_ids = [
        r["id"] for r in sdk._tortoise_fts_query(
            query, limit=4, pool_size=20,
        )
    ]
    assert beds and set(beds) - set(base_ids), (
        "premise: at least one dog-bed anchor candidate must sit outside "
        f"the base page (beds={beds}, base_ids={base_ids})")

    trace_tl: list[dict] = []
    rows = sdk._tortoise_fts_query(
        query, limit=4, pool_size=20, temporal_leg=True, leg_trace=trace_tl,
    )
    fired_ids = [r["id"] for r in rows]
    assert set(fired_ids) & (set(beds) - set(base_ids)), (
        "the anchor promotion must lift a dog-bed candidate that the base "
        f"page did not contain (base={base_ids}, armed={fired_ids})")
    tl_entries = [e for e in trace_tl if e.get("leg") == "temporal_leg"]
    assert len(tl_entries) == 1
    assert tl_entries[0]["ran"] is True
    assert tl_entries[0]["degraded"] is False
    assert tl_entries[0]["reason"] == "ok"
    assert tl_entries[0]["count"] == 1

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
    assert tl_after_fail[0]["reason"] == "ok"


def test_coverage_loop_skips_when_threshold_or_filters_set(tmp_path):
    sdk = _make_sdk(tmp_path, "cl_filtered")
    sdk._create_point("statement", "alpha beta gamma claim", session_id="s1")
    for kwargs in (
        {"threshold": 0.01},
        {"exclude_status": ["retracted"]},
        {"exclude_turn_echo_session": "sess_other"},
    ):
        trace: list[dict] = []
        sdk._tortoise_fts_query(
            "alpha beta", limit=5, coverage_loop=True, leg_trace=trace, **kwargs)
        cl_entries = [e for e in trace if e.get("leg") == "coverage_loop"]
        assert len(cl_entries) == 1, kwargs
        assert cl_entries[0]["ran"] is False, kwargs
        assert cl_entries[0]["reason"] == "skipped_filtered_query", kwargs


def test_new_retrieval_knobs_are_classified_in_closed_list(tmp_path):
    sdk = _make_sdk(tmp_path, "knobs")
    sdk._create_point("statement", "alpha beta claim", session_id="s1")
    for knob in ("coverage_loop", "temporal_leg"):
        out: dict = {}
        rows = sdk._tortoise_fts_query(
            "what has ended recently", _state_question_out=out, **{knob: True})
        assert isinstance(rows, list), knob
        assert out == {}, (
            f"a call supplying {knob} is a relevance read; the state router "
            f"must not fire, but it wrote {out.get('state_question')!r}")
        with pytest.raises(ValueError) as exc:
            sdk._tortoise_fts_query(
                None, entity_type="point", ended_scope=True, **{knob: True})
        assert knob in str(exc.value), (knob, str(exc.value))


def test_temporal_leg_guard_receives_run_cap_and_point_kind(tmp_path, monkeypatch):
    import tortoise.temporal_leg as _tl
    from tortoise.retrieval import DEFAULT_MAX_CHUNKS_PER_SESSION

    sdk = _make_sdk(tmp_path, "tl_guard_geom")
    sdk._create_point(
        "statement", "ordered replacement training pads note",
        session_id="s1", valid_from="2026-06-01")
    seen: dict = {}
    real = _tl.temporal_leg_fusion_order

    def spy(candidates, **kwargs):
        seen["kwargs"] = dict(kwargs)
        seen["candidates"] = [dict(c) for c in candidates]
        return real(candidates, **kwargs)

    monkeypatch.setattr(_tl, "temporal_leg_fusion_order", spy)
    sdk._tortoise_fts_query(
        "Which item did I purchase first, dog bed for Max or training pads?",
        limit=4, temporal_leg=True)
    assert seen, "premise: the temporal leg must call temporal_leg_fusion_order"
    assert seen["kwargs"]["max_chunks_per_session"] == DEFAULT_MAX_CHUNKS_PER_SESSION
    assert seen["candidates"]
    assert all(c.get("point_kind") == "statement" for c in seen["candidates"])


def _seed_contains_fixture(sdk, *, other_kind: str = "observation"):
    """Session A points + an expansion-only point in session B (other kind)."""
    proj = sdk._get_proj()
    proj._upsert_object({"id": "obj_harbor", "name": "harbor", "object_kind": "core:other"})
    proj.g._query("MERGE (:Session {id: 'sess_a', created_at: '2026-05-01T10:00:00Z'})")
    proj.g._query("MERGE (:Session {id: 'sess_b', created_at: '2026-05-05T10:00:00Z'})")
    p1 = sdk._create_point("statement", "harbor deployment checklist requires blue green rollout")["id"]
    p2 = sdk._create_point("statement", "harbor latency spike came from cold pool connections")["id"]
    p3 = sdk._create_point(other_kind, "coldstart canary fallback metric alert verified in staging")["id"]
    proj.g._query(
        "MATCH (sa:Session {id: 'sess_a'}), (sb:Session {id: 'sess_b'}), "
        "(o:Object {id: 'obj_harbor'}), "
        "(p1:Point {id: $p1}), (p2:Point {id: $p2}), (p3:Point {id: $p3}) "
        "MERGE (sa)-[:CONTAINS]->(p1) MERGE (sa)-[:CONTAINS]->(p2) "
        "MERGE (sb)-[:CONTAINS]->(p3) MERGE (p1)-[:aboutObject]->(o) "
        "MERGE (p2)-[:aboutObject]->(o) MERGE (p3)-[:aboutObject]->(o) "
        "SET p3.search_keys = 'harbor-canary coldstart canary'",
        params={"p1": p1, "p2": p2, "p3": p3},
    )
    return p1, p2, p3


def test_coverage_loop_skips_kind_filtered_query(tmp_path):
    sdk = _make_sdk(tmp_path, "cl_kind_filtered")
    _p1, _p2, other = _seed_contains_fixture(sdk, other_kind="observation")
    for kwargs in ({"kind": "statement"}, {"_kinds": ("statement",)}):
        trace: list[dict] = []
        rows = sdk._tortoise_fts_query(
            "harbor deployment latency", limit=2,
            coverage_loop=True, leg_trace=trace, **kwargs,
        )
        assert other not in [r["id"] for r in rows], kwargs
        cl_entries = [e for e in trace if e.get("leg") == "coverage_loop"]
        assert len(cl_entries) == 1
        assert cl_entries[0]["ran"] is False
        assert cl_entries[0]["reason"] == "skipped_filtered_query"


def test_coverage_loop_expansion_uses_read_leg_budget(tmp_path, monkeypatch):
    import tortoise.search_engine as _se
    sdk = _make_sdk(tmp_path, "cl_timeout")
    _seed_contains_fixture(sdk, other_kind="statement")
    seen: list[tuple] = []
    real = _se.run_fts_query

    def spy(*args, **kwargs):
        seen.append((kwargs.get("timeout_ms"), kwargs.get("expansion_terms")))
        return real(*args, **kwargs)

    monkeypatch.setattr(_se, "run_fts_query", spy)
    trace: list[dict] = []
    rows = sdk._tortoise_fts_query(
        "harbor deployment latency", limit=2, coverage_loop=True,
        _elevated_timeout_ms=1234, leg_trace=trace,
    )
    assert len(rows) == 2
    expansion_calls = [t for t, terms in seen if terms]
    assert expansion_calls, "premise: the loop expansion pass must have run"
    assert expansion_calls == [1234]


def test_coverage_loop_trace_count_includes_new_ids_and_promotions(tmp_path, monkeypatch):
    import tortoise.coverage_loop as _cl
    sdk = _make_sdk(tmp_path, "cl_count")
    for i in range(4):
        sdk._create_point(
            "statement", f"alpha beta gamma note {i}",
            session_id=f"s{i}", valid_from=f"2026-06-0{i + 1}",
        )
    new_id = sdk._create_point(
        "statement", "zzz qqq expansion only", session_id="s_new",
    )["id"]
    base_ids = [r["id"] for r in sdk._tortoise_fts_query(
        "alpha beta gamma", limit=4, _lexical_only=True)]
    assert len(base_ids) == 4
    assert new_id not in base_ids
    tail_id = base_ids[2]  # outside the limit=2 page before the loop

    monkeypatch.setattr(_cl, "facet_census", lambda *a, **k: [object()])
    monkeypatch.setattr(_cl, "coverage_gap", lambda *a, **k: [object()])
    monkeypatch.setattr(
        _cl, "loop_expansion_pass",
        lambda *a, **k: {"expanded_ids": [new_id, *base_ids], "iterations": 1},
    )

    def _order(items, **kwargs):
        by_id = {h["id"]: h for h in items}
        order = [new_id, tail_id] + [h["id"] for h in items if h["id"] not in (new_id, tail_id)]
        return [by_id[pid] for pid in order if pid in by_id]

    monkeypatch.setattr(_cl, "session_diverse_order", _order)
    trace: list[dict] = []
    rows = sdk._tortoise_fts_query(
        "alpha beta gamma", limit=2, coverage_loop=True, _lexical_only=True,
        leg_trace=trace,
    )
    assert [r["id"] for r in rows][:2] == [new_id, tail_id]
    cl_entries = [e for e in trace if e.get("leg") == "coverage_loop"]
    assert len(cl_entries) == 1
    assert cl_entries[0]["reason"] == "ok"
    assert cl_entries[0]["count"] == 2


def test_coverage_loop_count_ignores_promotions_outside_guard_window(
        tmp_path, monkeypatch):
    import tortoise.coverage_loop as _cl
    sdk = _make_sdk(tmp_path, "cl_count_window")
    for i in range(12):
        sdk._create_point(
            "statement", f"alpha beta gamma note {i}", session_id=f"s{i % 3}")
    base_ids = [r["id"] for r in sdk._tortoise_fts_query(
        "alpha beta gamma", limit=12, _lexical_only=True)]
    assert len(base_ids) == 12

    monkeypatch.setattr(_cl, "facet_census", lambda *a, **k: [object()])
    monkeypatch.setattr(_cl, "coverage_gap", lambda *a, **k: [object()])
    monkeypatch.setattr(
        _cl, "loop_expansion_pass",
        lambda *a, **k: {"expanded_ids": list(base_ids), "iterations": 1},
    )

    def _order(items, **kwargs):
        by_id = {h["id"]: h for h in items}
        ids = [h["id"] for h in items]
        ids[9], ids[11] = ids[11], ids[9]
        return [by_id[pid] for pid in ids]

    monkeypatch.setattr(_cl, "session_diverse_order", _order)
    trace: list[dict] = []
    sdk._tortoise_fts_query(
        "alpha beta gamma", limit=10, coverage_loop=True, _lexical_only=True,
        leg_trace=trace,
    )
    cl_entries = [e for e in trace if e.get("leg") == "coverage_loop"]
    assert len(cl_entries) == 1
    assert cl_entries[0]["count"] == 0
    assert cl_entries[0]["reason"] == "no_new_hits"


def test_temporal_leg_trace_reason_empty_and_guard_rejected(tmp_path, monkeypatch):
    import tortoise.temporal_leg as _tl
    sdk = _make_sdk(tmp_path, "tl_reason")
    for i in range(3):
        sdk._create_point(
            "statement", f"prefer zeta option note {i}",
            session_id=f"s{i}", valid_from=f"2026-06-0{i + 1}",
        )
    base = sdk._tortoise_fts_query("prefer zeta option", limit=3)
    assert base

    # Anchors present, none of their tokens exist in the pool.
    trace_empty: list[dict] = []
    sdk._tortoise_fts_query(
        "Which did I prefer, quark alpha or quark beta?", limit=3,
        temporal_leg=True, leg_trace=trace_empty,
    )
    entries = [e for e in trace_empty if e.get("leg") == "temporal_leg"]
    assert len(entries) == 1
    assert entries[0]["reason"] == "no_promotable_anchor_match"

    # Guard rejects every pick: the reason must say so, not name the target.
    def _rejected(candidates, **kwargs):
        gt = kwargs.get("guard_trace")
        if gt is not None:
            for k, v in {
                "on": True, "applied": False, "targeting": "window",
                "rejected": [{"id": candidates[0]["id"], "session": "s0",
                              "reason": "evicts:s0"}],
                "accepted": [],
            }.items():
                gt[k] = v
        return [c["id"] for c in candidates], []

    monkeypatch.setattr(_tl, "temporal_leg_fusion_order", _rejected)
    trace_guard: list[dict] = []
    sdk._tortoise_fts_query(
        "Which did I prefer, zeta note or option letter?", limit=3,
        temporal_leg=True, leg_trace=trace_guard,
    )
    entries = [e for e in trace_guard if e.get("leg") == "temporal_leg"]
    assert len(entries) == 1
    assert entries[0]["reason"] == "non_eviction_guard"


def test_coverage_loop_date_qualified_span_uses_haystack_session_dates(tmp_path):
    """A date-bounded query must qualify the span against the HAYSTACK's
    session dates, not only the retrieved head: the in-window cross-session
    evidence sitting outside the pool must still be recoverable."""
    sdk = _make_sdk(tmp_path, "cl_date_haystack")
    proj = sdk._get_proj()
    proj._upsert_object({"id": "obj_harbor", "name": "harbor", "object_kind": "core:other"})
    proj.g._query("MERGE (:Session {id: 'sess_a', created_at: '2026-05-01T10:00:00Z'})")
    proj.g._query("MERGE (:Session {id: 'sess_b', created_at: '2026-05-05T10:00:00Z'})")
    p1 = sdk._create_point("statement", "harbor deployment checklist requires blue green rollout")["id"]
    p2 = sdk._create_point("statement", "harbor latency spike came from cold pool connections")["id"]
    p3 = sdk._create_point(
        "statement", "coldstart canary fallback metric alert verified in staging")["id"]
    proj.g._query(
        "MATCH (sa:Session {id: 'sess_a'}), (sb:Session {id: 'sess_b'}), "
        "(o:Object {id: 'obj_harbor'}), "
        "(p1:Point {id: $p1}), (p2:Point {id: $p2}), (p3:Point {id: $p3}) "
        "MERGE (sa)-[:CONTAINS]->(p1) MERGE (sa)-[:CONTAINS]->(p2) "
        "MERGE (sb)-[:CONTAINS]->(p3) MERGE (p1)-[:aboutObject]->(o) "
        "MERGE (p2)-[:aboutObject]->(o) MERGE (p3)-[:aboutObject]->(o) "
        "SET p3.search_keys = 'harbor-canary coldstart canary'",
        params={"p1": p1, "p2": p2, "p3": p3},
    )
    query = "between 2026-05-01 and 2026-05-31 harbor deployment latency"
    base_ids = [r["id"] for r in sdk._tortoise_fts_query(query, limit=2)]
    assert p3 not in base_ids, "premise: the recovery point sits outside the base page"
    trace: list[dict] = []
    armed = sdk._tortoise_fts_query(
        query, limit=2, coverage_loop=True, leg_trace=trace)
    cl_entries = [e for e in trace if e.get("leg") == "coverage_loop"]
    assert len(cl_entries) == 1
    assert cl_entries[0]["reason"] == "ok"
    assert p3 in [r["id"] for r in armed]


def test_coverage_loop_expansion_failure_is_reported_as_failed(tmp_path, monkeypatch):
    """An expansion pass that fails -- raises or answers with a degraded FTS
    leg -- is a failure trace, not a genuine no-new-hit run."""
    import tortoise.search_engine as _se
    sdk = _make_sdk(tmp_path, "cl_exp_fail")
    _seed_contains_fixture(sdk, other_kind="statement")
    real = _se.run_fts_query

    def denied(g, query, *args, **kwargs):
        if kwargs.get("expansion_terms"):
            raise RuntimeError("expansion boom")
        return real(g, query, *args, **kwargs)

    monkeypatch.setattr(_se, "run_fts_query", denied)
    trace: list[dict] = []
    rows = sdk._tortoise_fts_query(
        "harbor deployment latency", limit=2, coverage_loop=True, leg_trace=trace)
    assert len(rows) == 2
    cl_entries = [e for e in trace if e.get("leg") == "coverage_loop"]
    assert len(cl_entries) == 1
    assert cl_entries[0]["ran"] is False
    assert cl_entries[0]["reason"] == "failed"

    def degraded(g, query, *args, **kwargs):
        if kwargs.get("expansion_terms"):
            lt = kwargs.get("leg_trace")
            if lt is not None:
                lt.append(_se._trace_entry(
                    "fts", ran=True, degraded=True, reason="query_failed", count=0))
            return []
        return real(g, query, *args, **kwargs)

    monkeypatch.setattr(_se, "run_fts_query", degraded)
    trace2: list[dict] = []
    sdk._tortoise_fts_query(
        "harbor deployment latency", limit=2, coverage_loop=True, leg_trace=trace2)
    cl_entries2 = [e for e in trace2 if e.get("leg") == "coverage_loop"]
    assert len(cl_entries2) == 1
    assert cl_entries2[0]["reason"] == "failed"


def test_temporal_leg_reads_record_metadata_for_cold_hits(tmp_path, monkeypatch):
    """On the record-backed point read a graph-absent (cold) hit's session,
    date and content come from the record, so the temporal leg can target it."""
    import tortoise.record_lexical as _rl
    sdk = _make_sdk(tmp_path, "tl_record_meta")
    cold = [f"cold_{i}" for i in range(4)]
    contents = [
        "unrelated filler note zero",
        "unrelated filler note one",
        "unrelated filler note two",
        "routine kennel note about dog bed Max schedule",
    ]
    props = {
        cid: {
            "content": contents[i],
            "pointKind": "statement",
            "sessionId": f"sess_cold_{i}",
            "session_id": None,
            "validFrom": f"2026-06-0{i + 1}",
        }
        for i, cid in enumerate(cold)
    }

    def searcher(entity_type, query, limit, excluded_statuses=None, *,
                 keep_numeric=False, expansion_terms=None):
        return [(cid, 1.0) for cid in cold]

    searcher.residency_reason = "residency-miss"
    searcher.residency_source = "arming:TORTOISE_RECORD_TEXT_LEG"
    searcher.residency_declaration_read = "unassessed"
    monkeypatch.setattr("tortoise.sdk._record_lexical_searcher",
                        lambda *a, **k: searcher)
    monkeypatch.setattr(
        _rl, "_read_hit_props",
        lambda entity_type, ids, *, carried=None, timeout_ms=None: {
            pid: props[pid] for pid in ids if pid in props})

    trace: list[dict] = []
    sdk._tortoise_fts_query(
        "Which item did I purchase first, the dog bed for Max or the training pads?",
        limit=2, temporal_leg=True, leg_trace=trace)
    tl = [e for e in trace if e.get("leg") == "temporal_leg"]
    assert len(tl) == 1
    assert tl[0]["reason"] == "ok", tl
    assert tl[0]["count"] == 1


@pytest.mark.parametrize("lookup_error", [False, True])
def test_temporal_pool_excludes_withheld_record_hits(tmp_path, monkeypatch, lookup_error):
    """#16973: a filtered resident must not count even as an empty candidate."""
    import tortoise.temporal_leg as tl

    sdk = _make_sdk(tmp_path, "tl_hybrid")
    graph = sdk._get_proj().g
    graph._query(
        "CREATE (:Point:Source {id:'hybrid', content:'private'}), "
        "(:Point {id:'hot', content:'graph body', sessionId:'graph session'})",
        read_only=False,
    )

    def searcher(_sdk, hit_props=None, **kwargs):
        def search(*args, **kwargs):
            for pid in ("hybrid", "hot", "cold"):
                hit_props[pid] = {"content": pid, "sessionId": f"record_{pid}"}
            return [("hybrid", 1.0), ("hot", 0.9), ("cold", 0.8)]

        return search

    monkeypatch.setattr("tortoise.sdk._record_lexical_searcher", searcher)
    monkeypatch.setattr("tortoise.sdk._record_vector_searcher", lambda *a, **kw: None)
    monkeypatch.setenv("TORTOISE_BM25_LEXICAL", "0")
    if lookup_error:
        original = graph.ro_query

        def fail_labels(self, cypher, *args, **kwargs):
            if "RETURN n.id, labels(n)" in cypher and not rank.called:
                raise RuntimeError("label read failed")
            return original(cypher, *args, **kwargs)

        monkeypatch.setattr(type(graph), "ro_query", fail_labels)

    trunc = {}
    with patch.object(tl, "temporal_leg_fusion_order", wraps=tl.temporal_leg_fusion_order) as rank:
        sdk._tortoise_fts_query(
            "Which item did I purchase first, dog bed for Max or training pads?",
            temporal_leg=True,
            _truncation_out=trunc if lookup_error else None,
        )
    rank.assert_called_once()
    pool = {h["id"]: (h["content"], h["session_id"]) for h in rank.call_args.args[0]}
    expected = {"hot": ("graph body", "graph session")}
    if lookup_error:
        assert trunc["truncated"] and not trunc["_exact"]
    else:
        expected["cold"] = ("cold", "record_cold")
    assert pool == expected


@pytest.mark.parametrize("lookup_error", [False, True])
def test_coverage_reads_and_counts_only_eligible_expansion_hits(
    tmp_path, monkeypatch, lookup_error
):
    import tortoise.coverage_loop as cl

    sdk = _make_sdk(tmp_path, "cl_eligibility")
    graph = sdk._get_proj().g
    graph._query(
        "CREATE (:Point:Source {id:'hybrid', content:'private'}), "
        "(:Point {id:'hot', content:'graph body'})",
        read_only=False,
    )

    def search(*args, **kwargs):
        return [("hot", 1.0)]

    monkeypatch.setattr("tortoise.sdk._record_lexical_searcher", lambda *a, **kw: search)
    monkeypatch.setattr("tortoise.sdk._record_vector_searcher", lambda *a, **kw: None)
    monkeypatch.setenv("TORTOISE_BM25_LEXICAL", "0")
    monkeypatch.setattr(cl, "facet_census", lambda *a, **kw: [object()])
    monkeypatch.setattr(cl, "coverage_gap", lambda *a, **kw: [object()])
    expanded = ["cold"] if lookup_error else ["hybrid", "cold"]
    monkeypatch.setattr(cl, "loop_expansion_pass", lambda *a, **kw: {"expanded_ids": expanded})
    if lookup_error:
        original = graph.ro_query

        def fail_labels(self, cypher, *args, **kwargs):
            if "RETURN n.id, labels(n)" in cypher:
                raise RuntimeError("label read failed")
            return original(cypher, *args, **kwargs)

        monkeypatch.setattr(type(graph), "ro_query", fail_labels)

    reads = []

    def read_props(entity_type, ids, **kwargs):
        reads.extend(ids)
        return {pid: {"content": pid} for pid in ids}

    monkeypatch.setattr("tortoise.record_lexical._read_hit_props", read_props)
    trace = []
    sdk._tortoise_fts_query("graph body", coverage_loop=True, leg_trace=trace)
    assert reads == ([] if lookup_error else ["cold"])
    coverage = [(e["count"], e["reason"]) for e in trace if e["leg"] == "coverage_loop"]
    assert coverage == ([(0, "no_new_hits")] if lookup_error else [(1, "ok")])
