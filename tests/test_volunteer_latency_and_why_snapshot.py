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


def test_pipeline_deadline_degrades_immediately_when_expired(monkeypatch):
    """An expired or sub-embed-budget request returns degraded timeout without
    starting retrieval, releasing the bounded worker instead of running past the
    route ceiling with unclamped leg-level embeds."""
    called: list[int] = []

    def _fake_search(*a, **kw):
        called.append(1)
        return []

    for seconds in (0.0, 0.05):
        with volunteer.pipeline_deadline_scope(seconds):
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
    state = {"search_ran": False}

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
        state["search_ran"] = True
        return [{
            "id": "pt_1",
            "content": "Postgres vector search architecture decision",
            "point_kind": "decision",
            "status": "live",
            "match_source": "vector",
            "scores": {"vector": 0.8},
            "ep": block["ep"],
        }]

    # 400 ms before retrieval (embed budget 400-300=100 ms, leg budget
    # 400-300=100), 220 ms after it (>=200 ms why gate, <250 ms ontology hop
    # dropped, <350 ms superseded arm skipped).
    monkeypatch.setattr(
        volunteer, "_remaining_budget_ms",
        lambda: 220.0 if state["search_ran"] else 400.0,
    )
    embed_budgets: list[float | None] = []
    monkeypatch.setattr(
        volunteer, "_preencode_shared_query_vec_once",
        lambda q, cache, *, skip_cold=False, budget_s=None: embed_budgets.append(budget_s),
    )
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
    assert len(point_legs) == 1, "superseded arm must be skipped below 350 ms"
    assert point_legs[0].get("_elevated_timeout_ms") == 100
    assert embed_budgets == [0.1]
    assert ont_calls == []


def test_pipeline_degrades_before_why_when_below_why_min_budget(monkeypatch):
    """Below _WHY_MIN_BUDGET_MS the pipeline returns degraded timeout before
    starting the expensive why-block assembly."""
    why_calls: list[int] = []
    state = {"search_ran": False}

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
        if entity_type != "point":
            return []
        state["search_ran"] = True
        return [{
            "id": "pt_1",
            "content": "Postgres vector search architecture decision",
            "point_kind": "decision",
            "status": "live",
            "match_source": "vector",
            "scores": {"vector": 0.8},
            "ep": block["ep"],
        }]

    # 400 ms before retrieval, 150 ms after (<200 why gate, >0).
    monkeypatch.setattr(
        volunteer, "_remaining_budget_ms",
        lambda: 150.0 if state["search_ran"] else 400.0,
    )
    monkeypatch.setattr(
        volunteer, "_preencode_shared_query_vec_once",
        lambda *a, **kw: None,
    )
    monkeypatch.setattr(
        volunteer, "assemble_why_blocks",
        lambda *a, **kw: (why_calls.append(1) or {"pt_1": block}),
    )
    out = volunteer.run_volunteer_pipeline(
        SimpleNamespace(_is_embedded=False, g=SimpleNamespace()),
        [{"role": "user", "content": "What is our Postgres vector search architecture decision?"}],
        _search_fn=_tortoise_fts_query,
    )
    assert out["degraded_reason"] == volunteer.DEGRADED_TIMEOUT
    assert why_calls == []


def test_pipeline_deadline_skips_optional_ontology_when_unprefetched(monkeypatch):
    """Below _ONTOLOGY_MIN_BUDGET_MS the optional ontology hop is dropped on
    the unprefetched path too (embedded graph / empty why_ids)."""
    ont_calls: list[int] = []
    state = {"search_ran": False}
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
        if entity_type != "point":
            return []
        state["search_ran"] = True
        return [{
            "id": "pt_1",
            "content": "Postgres vector search architecture decision",
            "point_kind": "decision",
            "status": "live",
            "match_source": "vector",
            "scores": {"vector": 0.8},
            "ep": block["ep"],
        }]

    # 400 ms before retrieval, 220 ms after (>=200 why gate, <250 ontology hop).
    monkeypatch.setattr(
        volunteer, "_remaining_budget_ms",
        lambda: 220.0 if state["search_ran"] else 400.0,
    )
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
        SimpleNamespace(_is_embedded=True, g=SimpleNamespace()),
        [{"role": "user", "content": "What is our Postgres vector search architecture decision?"}],
        _search_fn=_tortoise_fts_query,
    )
    assert out["degraded_reason"] is None
    assert [p["id"] for p in out["pointers"]] == ["pt_1"]
    assert ont_calls == []


def test_remote_leg_budget_preserves_caller_override_without_deadline():
    """Without an active deadline the remote leg budget uses setdefault, so a
    caller-supplied override above 1200 ms is kept verbatim."""
    seen: list[dict] = []

    def _tortoise_fts_query(q, *, entity_type="point", **kw):
        seen.append(dict(kw))
        return []

    out = volunteer.run_volunteer_pipeline(
        SimpleNamespace(_is_embedded=False, g=SimpleNamespace()),
        [{"role": "user", "content": "What changed in the release plan?"}],
        _search_fn=_tortoise_fts_query,
        _search_kwargs={"_elevated_timeout_ms": 2000},
    )
    assert out["degraded_reason"] is None
    assert seen and all(kw.get("_elevated_timeout_ms") == 2000 for kw in seen)


def test_embedded_pipeline_applies_deadline_clamp_and_gate(monkeypatch):
    """The embedded lane clamps the query-embed/leg budget and gates the why
    stage under a deadline too (not only the remote parallel branch)."""
    seen: list[dict] = []
    state = {"search_ran": False}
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
        if entity_type != "point":
            return []
        seen.append(dict(kw))
        state["search_ran"] = True
        return [{
            "id": "pt_1",
            "content": "Postgres vector search architecture decision",
            "point_kind": "decision",
            "status": "live",
            "match_source": "vector",
            "scores": {"vector": 0.8},
            "ep": block["ep"],
        }]

    # 400 ms before retrieval (embed reserve 300 -> leg budget 100),
    # 150 ms after it (below _WHY_MIN_BUDGET_MS=200 -> degraded timeout).
    monkeypatch.setattr(
        volunteer, "_remaining_budget_ms",
        lambda: 150.0 if state["search_ran"] else 400.0,
    )
    embed_budgets: list[float | None] = []
    monkeypatch.setattr(
        volunteer, "_preencode_shared_query_vec_once",
        lambda q, cache, *, skip_cold=False, budget_s=None: embed_budgets.append(budget_s),
    )
    out = volunteer.run_volunteer_pipeline(
        SimpleNamespace(_is_embedded=True, g=SimpleNamespace()),
        [{"role": "user", "content": "What is our Postgres vector search architecture decision?"}],
        _search_fn=_tortoise_fts_query,
    )
    assert out["degraded_reason"] == volunteer.DEGRADED_TIMEOUT
    assert embed_budgets == [0.1]
    assert seen and seen[0].get("_elevated_timeout_ms") == 100


def test_embedded_no_deadline_does_not_preencode_with_capped_budget(monkeypatch):
    """Without a deadline the embedded lane keeps its original encoding path
    (no VOLUNTEER_QUERY_EMBED_BUDGET_S pre-encode cap)."""
    calls: list[int] = []
    monkeypatch.setattr(
        volunteer, "_preencode_shared_query_vec_once",
        lambda *a, **kw: calls.append(1),
    )

    def _tortoise_fts_query(q, *, entity_type="point", **kw):
        return []

    out = volunteer.run_volunteer_pipeline(
        SimpleNamespace(_is_embedded=True, g=SimpleNamespace()),
        [{"role": "user", "content": "What changed in the release plan?"}],
        _search_fn=_tortoise_fts_query,
    )
    assert out["degraded_reason"] is None
    assert calls == []


def test_embedded_deadline_preserves_tighter_caller_timeout(monkeypatch):
    """A caller-supplied timeout below the 50 ms deadline floor stays intact."""
    seen: list[dict] = []

    def _tortoise_fts_query(q, *, entity_type="point", **kw):
        seen.append(dict(kw))
        return []

    monkeypatch.setattr(volunteer, "_remaining_budget_ms", lambda: 400.0)
    monkeypatch.setattr(volunteer, "_preencode_shared_query_vec_once", lambda *a, **kw: None)
    out = volunteer.run_volunteer_pipeline(
        SimpleNamespace(_is_embedded=True, g=SimpleNamespace()),
        [{"role": "user", "content": "What changed in the release plan?"}],
        _search_fn=_tortoise_fts_query,
        _search_kwargs={"_elevated_timeout_ms": 20},
    )
    assert out["degraded_reason"] is None
    assert seen and seen[0].get("_elevated_timeout_ms") == 20


def test_sdk_close_defers_teardown_until_detached_volunteer_side_leg_finishes(tmp_path, monkeypatch):
    """When a remote volunteer side-leg exceeds its grace window and stays
    detached after `_volunteer_context` returns, `sdk.close()` must defer
    tearing down `self._proj` until that worker completes, then close cleanly."""
    import threading
    import time

    sdk = TortoiseSDK(db_path=str(tmp_path / "vol_defer"), graph_name="vol_defer")
    proj_closed = threading.Event()
    obj_entered = threading.Event()
    release_obj = threading.Event()
    obj_saw_proj_open = {"value": False}

    class _FakeRemoteProj:
        _is_embedded = False
        g = SimpleNamespace()

        def close(self):
            proj_closed.set()

    fake_proj = _FakeRemoteProj()
    sdk._proj = fake_proj

    block = {
        "point_id": "pt-defer-1",
        "support_chain": [{"id": "s-1", "content": "evidence", "type": "IMPL"}],
        "ep": {
            "confidence_mean": 0.9,
            "ep_state": "measured",
            "evidence": {"impl_count": 1, "nand_count": 0, "total": 1},
            "contested": False,
            "has_ep": True,
            "measured": True,
            "baseline": False,
        },
        "conflicts": {"nands": []},
        "supersession": {"status": "live"},
    }

    def _tortoise_fts_query(q, *, entity_type="point", **kw):
        if entity_type == "object":
            obj_entered.set()
            release_obj.wait(timeout=2.0)
            obj_saw_proj_open["value"] = (not proj_closed.is_set() and sdk._proj is fake_proj)
            return []
        if entity_type == "event":
            return []
        return [{
            "id": "pt-defer-1",
            "content": "Postgres volunteer deferred teardown protects detached side-legs",
            "point_kind": "decision",
            "status": "live",
            "match_source": "vector",
            "scores": {"vector": 0.89},
            "ep": block["ep"],
        }]

    monkeypatch.setattr(sdk, "_tortoise_fts_query", _tortoise_fts_query)
    monkeypatch.setattr(volunteer, "_preencode_shared_query_vec_once", lambda q, cache, **kw: cache.__setitem__(q, [0.1, 0.2]))
    monkeypatch.setattr(volunteer, "VOLUNTEER_SIDE_LEG_GRACE_S", 0.03)
    monkeypatch.setattr(why_snapshot, "read_blocks", lambda proj, ids: {"pt-defer-1": block})
    monkeypatch.setattr(volunteer, "_fetch_ontology_links", lambda *a, **kw: {})

    try:
        with volunteer.pipeline_deadline_scope(2.0):
            out = sdk._volunteer_context(
                [{"role": "user", "content": "How does Postgres volunteer deferred teardown work?"}],
            )
        assert out["degraded_reason"] is None
        assert [p["id"] for p in out["pointers"]] == ["pt-defer-1"]
        assert obj_entered.wait(timeout=0.5)

        # Simulate hosted_api.py's finally: sdk.close() immediately on return.
        sdk.close()
        assert not proj_closed.is_set(), "sdk.close() tore down proj while detached side-leg was still running"
        assert sdk._t_closed is False
        assert sdk._proj is fake_proj
    finally:
        release_obj.set()

    assert proj_closed.wait(timeout=1.5), "deferred sdk.close() never ran after detached side-leg finished"
    # Give _done's close() a tiny tick to finish clearing fields after proj.close().
    deadline = time.monotonic() + 1.0
    while sdk._proj is not None and time.monotonic() < deadline:
        time.sleep(0.01)
    assert obj_saw_proj_open["value"] is True
    assert sdk._t_closed is True
    assert sdk._proj is None


def test_remote_parallel_overlaps_lexical_object_leg_and_bounds_side_leg_budgets(monkeypatch):
    """On remote graphs, the lexical-only :Object leg starts before query
    embedding completes, caps struct-leg pool_size and timeout, and drops a
    hung side-leg without timing out healthy :Point recall."""
    import threading
    import time

    obj_started = threading.Event()
    release_obj = threading.Event()
    obj_overlapped_embed = {"value": False}
    seen_by_type: dict[str, dict] = {}

    block = {
        "point_id": "pt-fast-1",
        "support_chain": [{"id": "s-1", "content": "evidence", "type": "IMPL"}],
        "ep": {
            "confidence_mean": 0.91,
            "ep_state": "measured",
            "evidence": {"impl_count": 1, "nand_count": 0, "total": 1},
            "contested": False,
            "has_ep": True,
            "measured": True,
            "baseline": False,
        },
        "conflicts": {"nands": []},
        "supersession": {"status": "live"},
    }

    def _fake_preencode(q, cache, *, skip_cold=False, budget_s=None):
        # Object leg must already be running before embedding finishes.
        obj_overlapped_embed["value"] = obj_started.wait(timeout=0.5)
        cache[q] = [0.1, 0.2, 0.3, 0.4]

    def _tortoise_fts_query(q, *, entity_type="point", **kw):
        seen_by_type[entity_type] = dict(kw)
        if entity_type == "object":
            obj_started.set()
            # Simulate a stalled folded-lifecycle object query (> grace window).
            release_obj.wait(timeout=2.0)
            return []
        if entity_type == "event":
            return []
        return [{
            "id": "pt-fast-1",
            "content": "Postgres volunteer latency stays under 1s with bounded side-legs",
            "point_kind": "decision",
            "status": "live",
            "match_source": "vector",
            "scores": {"vector": 0.88},
            "ep": block["ep"],
        }]

    monkeypatch.setattr(volunteer, "_preencode_shared_query_vec_once", _fake_preencode)
    monkeypatch.setattr(volunteer, "VOLUNTEER_SIDE_LEG_GRACE_S", 0.05)
    monkeypatch.setattr(why_snapshot, "read_blocks", lambda proj, ids: {"pt-fast-1": block})
    monkeypatch.setattr(volunteer, "_fetch_ontology_links", lambda *a, **kw: {})

    t0 = time.monotonic()
    try:
        with volunteer.pipeline_deadline_scope(2.2):
            out = volunteer.run_volunteer_pipeline(
                SimpleNamespace(_is_embedded=False, g=SimpleNamespace()),
                [{"role": "user", "content": "How does Postgres volunteer latency stay under 1s?"}],
                _search_fn=_tortoise_fts_query,
                _search_kwargs={"pool_size": 18},
            )
        elapsed_s = time.monotonic() - t0
    finally:
        release_obj.set()

    assert obj_overlapped_embed["value"] is True, ":Object leg did not overlap with query embedding"
    assert out["degraded_reason"] is None
    assert [p["id"] for p in out["pointers"]] == ["pt-fast-1"]
    assert elapsed_s < 0.8, f"hung side-leg stalled pipeline for {elapsed_s:.2f}s"
    assert seen_by_type["object"].get("_lexical_only") is True
    assert seen_by_type["object"]["pool_size"] == 16
    assert seen_by_type["object"]["_elevated_timeout_ms"] <= volunteer.VOLUNTEER_REMOTE_STRUCT_LEG_BUDGET_MS
    assert seen_by_type["event"]["pool_size"] == 12
    assert seen_by_type["event"]["_elevated_timeout_ms"] <= volunteer.VOLUNTEER_REMOTE_STRUCT_LEG_BUDGET_MS
    assert "_lexical_only" not in seen_by_type["event"]

