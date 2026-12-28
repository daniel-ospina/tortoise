"""Tests for #17441 / #2081: volunteer lean search decoration, parallel why+ontology, and :WhySnapshot read-through."""
from __future__ import annotations

from types import SimpleNamespace

from tortoise import volunteer, why, why_snapshot
from tortoise.sdk import TortoiseSDK


def test_sdk_volunteer_lean_flags_skip_unused_point_decoration_and_preserve_default(tmp_path, monkeypatch):
    """_skip_relationships=True and _skip_epistemic_state=True must skip
    get_relationships_bounded, fetch_point_epistemic_state, and
    subject_binding_available, while default calls (False) still run them.
    """
    from tortoise.embeddings import EmbeddingModel

    fake_model = SimpleNamespace(
        encode_query=lambda _q: [1.0, 0.0, 0.0, 0.0],
        encode=lambda _texts: [[1.0, 0.0, 0.0, 0.0] for _ in _texts],
    )
    monkeypatch.setattr(EmbeddingModel, "get", classmethod(lambda cls, *a, **kw: fake_model))

    sdk = TortoiseSDK(db_path=str(tmp_path / "lean_flags"), graph_name="lean_flags")
    try:
        pt = sdk._create_point("decision", "Postgres is the authoritative system of record for Tortoise")
        pid = pt["id"]

        rel_calls: list[list[str]] = []
        state_calls: list[list[str]] = []
        subj_calls: list[int] = []
        orig_rel = __import__("tortoise.search_engine", fromlist=["get_relationships_bounded"]).get_relationships_bounded
        orig_state = __import__("tortoise.search_engine", fromlist=["fetch_point_epistemic_state"]).fetch_point_epistemic_state
        orig_subj = __import__("tortoise.search_engine", fromlist=["subject_binding_available"]).subject_binding_available

        monkeypatch.setattr(
            "tortoise.search_engine.get_relationships_bounded",
            lambda g, ids, **kw: (rel_calls.append(list(ids)) or orig_rel(g, ids, **kw)),
        )
        monkeypatch.setattr(
            "tortoise.search_engine.fetch_point_epistemic_state",
            lambda g, ids, **kw: (state_calls.append(list(ids)) or orig_state(g, ids, **kw)),
        )
        monkeypatch.setattr(
            "tortoise.search_engine.subject_binding_available",
            lambda g: (subj_calls.append(1) or orig_subj(g)),
        )
        monkeypatch.setattr("tortoise.search_engine.run_fts_query", lambda *a, **kw: [(pid, 10.0)])
        monkeypatch.setattr("tortoise.search_engine.run_vector_query", lambda *a, **kw: [])

        # 1. Lean volunteer flags without exclude_status skip all 3 decoration helpers
        lean_hits = sdk._tortoise_fts_query(
            "Postgres system of record",
            entity_type="point",
            limit=5,
            _skip_relationships=True,
            _skip_epistemic_state=True,
        )
        assert any(h["id"] == pid for h in lean_hits)
        assert rel_calls == []
        assert state_calls == []
        assert subj_calls == []

        # 2. Non-record graph WITH exclude_status still skips relationships +
        #    subject_binding_available, while retaining epistemic_state so
        #    exclude_status filtering remains lossless.
        lean_filtered = sdk._tortoise_fts_query(
            "Postgres system of record",
            entity_type="point",
            limit=5,
            exclude_status=["superseded"],
            _skip_relationships=True,
            _skip_epistemic_state=True,
        )
        assert any(h["id"] == pid for h in lean_filtered)
        assert rel_calls == []
        assert len(state_calls) == 1
        assert subj_calls == []

        # 3. Default flags (search_knowledge / LongMemEval) still run all helpers
        state_calls.clear()
        default_hits = sdk._tortoise_fts_query(
            "Postgres system of record",
            entity_type="point",
            limit=5,
        )
        assert any(h["id"] == pid for h in default_hits)
        assert len(rel_calls) == 1
        assert len(state_calls) == 1
    finally:
        sdk.close()


def test_sdk_volunteer_context_passes_lean_decoration_flags(tmp_path, monkeypatch):
    """sdk._volunteer_context must thread _skip_relationships=True and
    _skip_epistemic_state=True into run_volunteer_pipeline's _search_kwargs.
    """
    sdk = TortoiseSDK(db_path=str(tmp_path / "vol_ctx_flags"), graph_name="vol_ctx_flags")
    captured: dict = {}
    try:
        def _fake_pipeline(proj, window, **kw):
            captured.update(kw)
            return {"pointers": [], "why": [], "surfaced": [], "block": "", "degraded_reason": None}

        monkeypatch.setattr("tortoise.volunteer.run_volunteer_pipeline", _fake_pipeline)
        sdk._volunteer_context([{"role": "user", "content": "check Postgres vector latency"}])
        sk = captured.get("_search_kwargs") or {}
        assert sk.get("_skip_relationships") is True
        assert sk.get("_skip_epistemic_state") is True
    finally:
        sdk.close()


def test_volunteer_uses_why_snapshot_read_through_only_when_visibility_inactive(monkeypatch):
    """#2081 / #17441: volunteer must serve :WhySnapshot hits for :Point finalists
    when visible_ids is None (calling live assemble_why_blocks only for cache
    misses), and MUST NOT read :WhySnapshot when visible_ids is active (#16596).
    """
    snap_calls: list[list[str]] = []
    live_calls: list[list[str]] = []
    ont_calls: list[list[str]] = []

    snap_block = {
        "point_id": "pt_cached",
        "support_chain": [],
        "ep": {
            "confidence_mean": 0.9,
            "variance": 0.01,
            "contested": False,
            "has_ep": True,
            "ep_state": "measured",
        },
    }
    live_block = {
        "point_id": "pt_miss",
        "support_chain": [],
        "ep": {
            "confidence_mean": 0.85,
            "variance": 0.02,
            "contested": False,
            "has_ep": True,
            "ep_state": "measured",
        },
    }

    monkeypatch.setattr(
        why_snapshot,
        "read_blocks",
        lambda proj, ids: (snap_calls.append(list(ids)) or ({"pt_cached": snap_block} if "pt_cached" in ids else {})),
    )

    def _fake_assemble(proj, ids, **kw):
        live_calls.append(list(ids))
        out = {}
        if "pt_cached" in ids:
            out["pt_cached"] = snap_block
        if "pt_miss" in ids:
            out["pt_miss"] = live_block
        return out

    monkeypatch.setattr(volunteer, "assemble_why_blocks", _fake_assemble)
    monkeypatch.setattr(
        volunteer,
        "_fetch_ontology_links",
        lambda proj, selected, visible_ids=None: (ont_calls.append([s["id"] for s in selected]) or {}),
    )

    class _FakeGraph:
        def query(self, *a, **kw):
            return SimpleNamespace(result_set=[])

    def _fake_search(q, *, entity_type="point", **kw):
        if entity_type != "point":
            return []
        return [
            {
                "id": "pt_cached",
                "content": "Postgres vector search architecture decision",
                "point_kind": "decision",
                "status": "live",
                "match_source": "vector",
                "scores": {"vector": 0.8},
                "ep": snap_block["ep"],
            },
            {
                "id": "pt_miss",
                "content": "Postgres lexical RPC architecture decision",
                "point_kind": "decision",
                "status": "live",
                "match_source": "vector",
                "scores": {"vector": 0.78},
                "ep": live_block["ep"],
            },
        ]

    # 1. vis=None on remote: reads snapshot for both, calls live assemble ONLY for pt_miss,
    #    and prefetches ontology links in parallel over finalists (single call).
    remote_proj = SimpleNamespace(_is_embedded=False, g=_FakeGraph())
    res1 = volunteer.run_volunteer_pipeline(
        remote_proj,
        [{"role": "user", "content": "What is our Postgres vector search architecture decision?"}],
        _search_fn=_fake_search,
    )
    assert snap_calls == [["pt_cached", "pt_miss"]]
    assert live_calls == [["pt_miss"]]
    assert len(ont_calls) == 1
    assert {p["id"] for p in res1["pointers"]} == {"pt_cached", "pt_miss"}

    # 2. vis active (#16596): MUST NOT read :WhySnapshot; both go to live assemble_why_blocks
    snap_calls.clear()
    live_calls.clear()
    monkeypatch.setattr(
        "tortoise.search_engine.annotate_ep_batch",
        lambda g, ids, visible_ids=None: {},
    )
    res2 = volunteer.run_volunteer_pipeline(
        remote_proj,
        [{"role": "user", "content": "What is our Postgres vector search architecture decision?"}],
        visible_ids={"pt_cached", "pt_miss"},
        _search_fn=_fake_search,
    )
    assert snap_calls == []
    assert live_calls == [["pt_cached", "pt_miss"]]
    assert res2["degraded_reason"] is None


def test_why_assemble_parallel_hinted_probes_on_remote(monkeypatch):
    """When all unresolved IDs have label hints across multiple labels on a
    remote graph, assemble_why_blocks probes all hinted labels and merges
    deterministically.
    """
    probed_cyphers: list[str] = []

    class _FakeG:
        def query(self, cypher, params=None, **kw):
            probed_cyphers.append(cypher)
            return SimpleNamespace(result_set=[])

        ro_query = query

    remote_proj = SimpleNamespace(_is_embedded=False, g=_FakeG())
    out = why.assemble_why_blocks(
        remote_proj,
        ["pt_1", "obj_1", "ev_1"],
        labels_by_id={"pt_1": "Point", "obj_1": "Object", "ev_1": "Event"},
        compact_non_point=True,
    )
    assert out == {}
    # All 3 hinted labels were probed (Point, Object, Event)
    assert any(":Point" in c for c in probed_cyphers)
    assert any(":Object" in c for c in probed_cyphers)
    assert any(":Event" in c for c in probed_cyphers)


def test_why_snapshot_empty_result_is_negatively_cached(monkeypatch):
    """A graph without :WhySnapshot precompute must not pay a graph RTT on
    every injection turn: an empty read is remembered briefly, then retried."""
    volunteer._clear_why_snapshot_negative_cache()
    snap_calls: list[list[str]] = []
    monkeypatch.setattr(
        why_snapshot,
        "read_blocks",
        lambda proj, ids: (snap_calls.append(list(ids)) or {}),
    )
    live_block = {
        "point_id": "pt_1",
        "support_chain": [],
        "ep": {
            "confidence_mean": 0.9,
            "variance": 0.01,
            "contested": False,
            "has_ep": True,
            "ep_state": "measured",
        },
    }
    monkeypatch.setattr(
        volunteer, "assemble_why_blocks", lambda proj, ids, **kw: {"pt_1": live_block}
    )
    monkeypatch.setattr(volunteer, "_fetch_ontology_links", lambda *a, **kw: {})

    def _fake_search(q, *, entity_type="point", **kw):
        if entity_type != "point":
            return []
        return [{
            "id": "pt_1",
            "content": "Postgres vector search architecture decision",
            "point_kind": "decision",
            "status": "live",
            "match_source": "vector",
            "scores": {"vector": 0.8},
            "ep": live_block["ep"],
        }]

    remote_proj = SimpleNamespace(_is_embedded=False, g=SimpleNamespace())
    window = [{"role": "user", "content": "What is our Postgres vector search architecture decision?"}]
    first = volunteer.run_volunteer_pipeline(remote_proj, window, _search_fn=_fake_search)
    assert first["degraded_reason"] is None
    assert len(snap_calls) == 1
    second = volunteer.run_volunteer_pipeline(remote_proj, window, _search_fn=_fake_search)
    assert second["degraded_reason"] is None
    assert len(snap_calls) == 1, "empty snapshot read must be cached for the TTL"

    # Expiry: after the TTL elapses another attempt is made.
    monkeypatch.setattr(volunteer, "_WHY_SNAPSHOT_NEGATIVE_TTL_S", -1.0)
    volunteer.run_volunteer_pipeline(remote_proj, window, _search_fn=_fake_search)
    assert len(snap_calls) == 2
    volunteer._clear_why_snapshot_negative_cache()


def test_pipeline_deadline_degrades_immediately_when_expired(monkeypatch):
    """An expired request budget returns degraded timeout without starting
    retrieval, releasing the bounded worker instead of running past the route
    ceiling."""
    called: list[int] = []

    def _fake_search(*a, **kw):
        called.append(1)
        return []

    with volunteer.pipeline_deadline_scope(0.0):
        out = volunteer.run_volunteer_pipeline(
            SimpleNamespace(_is_embedded=False, g=SimpleNamespace()),
            [{"role": "user", "content": "What changed in the release plan?"}],
            _search_fn=_fake_search,
        )
    assert out["degraded_reason"] == volunteer.DEGRADED_TIMEOUT
    assert out["pointers"] == []
    assert called == []


def test_pipeline_deadline_clamps_leg_budget_and_skips_optional_ontology(monkeypatch):
    """When little budget remains, the parallel search legs are clamped below
    the 1200 ms elevated default and the optional ontology hop is dropped while
    the why-block read still produces the injection."""
    seen_kwargs: dict[str, list[dict]] = {}
    ont_calls: list[int] = []

    block = {
        "point_id": "pt_1",
        "support_chain": [],
        "ep": {
            "confidence_mean": 0.9,
            "variance": 0.01,
            "contested": False,
            "has_ep": True,
            "ep_state": "measured",
        },
    }

    def _tortoise_fts_query(q, *, entity_type="point", **kw):
        seen_kwargs.setdefault(entity_type, []).append(dict(kw))
        if entity_type != "point":
            return []
        return [{
            "id": "pt_1",
            "content": "Postgres vector search architecture decision",
            "point_kind": "decision",
            "status": "live",
            "match_source": "vector",
            "scores": {"vector": 0.8},
            "ep": block["ep"],
        }]

    monkeypatch.setattr(volunteer, "_remaining_budget_ms", lambda: 100.0)
    monkeypatch.setattr(why_snapshot, "read_blocks", lambda proj, ids: {})
    monkeypatch.setattr(
        volunteer, "assemble_why_blocks", lambda proj, ids, **kw: {"pt_1": block}
    )
    monkeypatch.setattr(
        volunteer,
        "_fetch_ontology_links",
        lambda proj, selected, visible_ids=None: (ont_calls.append(1) or {}),
    )

    out = volunteer.run_volunteer_pipeline(
        SimpleNamespace(_is_embedded=False, g=SimpleNamespace()),
        [{"role": "user", "content": "What is our Postgres vector search architecture decision?"}],
        _search_fn=_tortoise_fts_query,
    )
    assert out["degraded_reason"] is None
    assert [p["id"] for p in out["pointers"]] == ["pt_1"]
    point_legs = seen_kwargs["point"]
    assert point_legs and point_legs[0].get("_elevated_timeout_ms") == 150
    assert ont_calls == []
    volunteer._clear_why_snapshot_negative_cache()
