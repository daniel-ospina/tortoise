"""Tests for #16914 Option A explicit-search relevance filtering wiring."""
from __future__ import annotations

import os

from fastapi.testclient import TestClient

from tortoise import s2_decision_seam as seam
from tortoise.embeddings import EmbeddingModel
from tortoise.hosted_api import app, get_current_org_gated
from tortoise.sdk import TortoiseSDK
from tortoise.truncation import mark_truncation


def test_relevance_defaults_and_env_helpers(monkeypatch):
    assert seam.DEFAULT_RELEVANCE_CUTOFF == 2.0
    assert seam.DEFAULT_SEARCH_RELEVANCE_POOL == 25

    monkeypatch.delenv(seam.SEARCH_RELEVANCE_FILTER_ENV, raising=False)
    assert seam.search_relevance_filter_enabled() is False
    assert seam.search_relevance_filter_enabled(True) is True

    monkeypatch.setenv(seam.SEARCH_RELEVANCE_FILTER_ENV, "1")
    assert seam.search_relevance_filter_enabled() is True
    assert seam.search_relevance_filter_enabled(False) is False

    monkeypatch.setenv(seam.SEARCH_RELEVANCE_FILTER_ENV, "0")
    assert seam.search_relevance_filter_enabled() is False

    monkeypatch.delenv(seam.SEARCH_RELEVANCE_POOL_ENV, raising=False)
    assert seam.search_relevance_pool_width(10) == 25
    assert seam.search_relevance_pool_width(40) == 40
    monkeypatch.setenv(seam.SEARCH_RELEVANCE_POOL_ENV, "15")
    assert seam.search_relevance_pool_width(10) == 15
    assert seam.search_relevance_pool_width(20) == 20
    monkeypatch.setenv(seam.SEARCH_RELEVANCE_POOL_ENV, "bad")
    assert seam.search_relevance_pool_width(10) == 25
    monkeypatch.setenv(seam.SEARCH_RELEVANCE_POOL_ENV, "0")
    assert seam.search_relevance_pool_width(10) == 25
    monkeypatch.setenv(seam.SEARCH_RELEVANCE_POOL_ENV, "500")
    assert seam.search_relevance_pool_width(10) == seam.SEARCH_RELEVANCE_MAX_POOL

    monkeypatch.delenv(seam.SEARCH_RELEVANCE_CUTOFF_ENV, raising=False)
    assert seam.search_relevance_cutoff() == 2.0
    monkeypatch.setenv(seam.SEARCH_RELEVANCE_CUTOFF_ENV, "2.25")
    assert seam.search_relevance_cutoff() == 2.25
    for bad in ("nan", "inf", "-1", "4.5", "not-a-float"):
        monkeypatch.setenv(seam.SEARCH_RELEVANCE_CUTOFF_ENV, bad)
        assert seam.search_relevance_cutoff() == 2.0


def test_search_knowledge_passes_relevance_filter_only_for_hybrid_queries():
    sdk = object.__new__(TortoiseSDK)
    calls: list[dict] = []

    def fake_fts(**kwargs):
        calls.append(kwargs)
        return []

    sdk._tortoise_fts_query = fake_fts  # type: ignore[method-assign]
    sdk.list_knowledge = lambda *a, **kw: {"results": [], "total": 0, "hasMore": False}  # type: ignore[method-assign]
    sdk._query_points_by_tag = lambda *a, **kw: []  # type: ignore[method-assign]

    sdk.search_knowledge("EU residency", mode="hybrid", limit=5)
    sdk.search_knowledge(None, mode="hybrid", kind="fact", limit=5)
    sdk.search_knowledge("   ", mode="hybrid", limit=5)
    sdk.search_knowledge(None, mode="hybrid", scope="history", limit=5)
    sdk.search_knowledge(None, mode="full_text", limit=5)
    sdk.search_knowledge(None, mode="tag", tag="infra", limit=5)

    assert len(calls) == 4
    assert calls[0]["_relevance_filter"] is True
    assert calls[1]["_relevance_filter"] is False
    assert calls[2]["_relevance_filter"] is False
    assert calls[3]["_relevance_filter"] is False


def test_relevance_filter_widens_pool_promotes_hit_rejects_offtopic_and_fails_open(
    tmp_path, monkeypatch
):
    """Direct seam test on _tortoise_fts_query's 5d2 wiring via monkeypatched helpers."""
    monkeypatch.setattr(
        EmbeddingModel, "get", classmethod(lambda cls, *a, **k: None)
    )
    monkeypatch.setenv("TORTOISE_BM25_LEXICAL", "0")
    sdk = TortoiseSDK(
        str(tmp_path / "rel.db"),
        namespace=f"rel_{os.urandom(6).hex()}",
        _skip_embed_warmup=True,
    )
    try:
        # Seed 25 Points: p01..p24 distractors sharing "storage" and p25 as the true target,
        # plus 1 Decision Event sharing "storage".
        for i in range(1, 25):
            sdk._create_point(
                "statement", f"storage distractor note {i:02d} about system architecture"
            )
        target = sdk._create_point("statement", "storage target note unique_needle_answer_42")
        target_id = target["id"] if isinstance(target, dict) else target
        sdk.create_entity("event", "storage decision candidate", eventKind="decision")

        monkeypatch.setenv(seam.SEARCH_RELEVANCE_FILTER_ENV, "1")
        monkeypatch.delenv(seam.SEARCH_RELEVANCE_POOL_ENV, raising=False)
        monkeypatch.delenv(seam.SEARCH_RELEVANCE_CUTOFF_ENV, raising=False)

        # 1. Disabled via internal default (_relevance_filter=False, e.g. _volunteer_context).
        seen_calls: list[tuple[str, list[str], float]] = []

        def fake_filter(query, docs, *, threshold=seam.DEFAULT_RELEVANCE_CUTOFF, **_kw):
            seen_calls.append((query, list(docs), threshold))
            scores = [2.9 if "unique_needle_answer_42" in d else 0.4 for d in docs]
            kept = [idx for idx, s in enumerate(scores) if s >= threshold]
            return kept, scores, {"degraded_reason": None, "calls": 1}

        monkeypatch.setattr(seam, "filter_off_topic_docs", fake_filter)
        sdk._tortoise_fts_query("storage", limit=5)  # default _relevance_filter=False
        assert seen_calls == []

        # 2. Enabled via search_knowledge(mode="hybrid", limit=5): widens to 25 and promotes target.
        trace: list[dict] = []
        hits = sdk._tortoise_fts_query(
            "storage", limit=5, leg_trace=trace, _relevance_filter=True,
        )
        assert len(seen_calls) == 1
        assert seen_calls[0][2] == 2.0
        assert len(seen_calls[0][1]) == 25
        hit_ids = [h["id"] if isinstance(h, dict) else h.id for h in hits]
        assert hit_ids == [target_id]
        rel_entries = [e for e in trace if e.get("leg") == "relevance_filter"]
        assert rel_entries and rel_entries[0]["ran"] is True and rel_entries[0]["count"] == 1

        # 3. All scores below cutoff -> honest empty list, not falsely truncated,
        #    and Decision Event leg is filtered too when _include_decisions=True.
        reject_calls: list[list[str]] = []

        def reject_all(_q, docs, *, threshold=2.0, **_kw):
            reject_calls.append(list(docs))
            return [], [0.2] * len(docs), {"degraded_reason": None, "calls": 1}

        monkeypatch.setattr(seam, "filter_off_topic_docs", reject_all)
        trunc_out: dict = {}
        empty_hits = sdk._tortoise_fts_query(
            "storage",
            limit=5,
            _include_decisions=True,
            _truncation_out=trunc_out,
            _relevance_filter=True,
        )
        assert empty_hits == []
        assert trunc_out.get("truncated") is not True
        assert any("storage decision candidate" in d for call in reject_calls for d in call)

        # 4. Outage / missing key -> fail open with full RRF page intact.
        def degraded_filter(_q, docs, *, threshold=2.0, **_kw):
            return list(range(len(docs))), None, {"degraded_reason": seam.RULE_UNAVAILABLE}

        monkeypatch.setattr(seam, "filter_off_topic_docs", degraded_filter)
        trace_deg: list[dict] = []
        fallback_hits = sdk._tortoise_fts_query(
            "storage", limit=5, leg_trace=trace_deg, _relevance_filter=True,
        )
        assert len(fallback_hits) == 5
        rel_deg = [e for e in trace_deg if e.get("leg") == "relevance_filter"]
        assert rel_deg and rel_deg[0]["ran"] is False and rel_deg[0]["degraded"] is False

        # 5. Env flag OFF -> zero calls even with _relevance_filter=True.
        monkeypatch.setenv(seam.SEARCH_RELEVANCE_FILTER_ENV, "0")
        called_off = False

        def fail_if_called(*_a, **_kw):
            nonlocal called_off
            called_off = True
            return [], [], {}

        monkeypatch.setattr(seam, "filter_off_topic_docs", fail_if_called)
        off_hits = sdk._tortoise_fts_query("storage", limit=5, _relevance_filter=True)
        assert len(off_hits) == 5
        assert called_off is False

        # 6. Contract test: _volunteer_context never triggers relevance filtering even when armed.
        monkeypatch.setenv(seam.SEARCH_RELEVANCE_FILTER_ENV, "1")
        sdk._volunteer_context([{"role": "user", "content": "storage"}])
        assert called_off is False
    finally:
        sdk.close()


def test_rest_v1_search_passes_relevance_filter(monkeypatch):
    captured: list[dict] = []

    class FakeSDK:
        def _tortoise_fts_query(self, q, **kwargs):
            captured.append({"q": q, **kwargs})
            if kwargs.get("_truncation_out") is not None:
                mark_truncation(
                    kwargs["_truncation_out"],
                    returned=0,
                    candidates=0,
                    exact=True,
                    incomplete=False,
                )
            return []

        def close(self):
            pass

    app.dependency_overrides[get_current_org_gated] = lambda: {
        "org_id": "org_test",
        "graph_id": "g_test",
        "scopes": ["graphs:read"],
    }
    try:
        import tortoise.hosted_api as api_mod

        async def fake_offload(_org, attach_projection=False):
            return FakeSDK()

        monkeypatch.setattr(api_mod, "_data_sdk_offloaded", fake_offload)
        client = TestClient(app)
        resp = client.get("/v1/search", params={"q": "EU residency", "limit": 5})
        assert resp.status_code == 200
        assert len(captured) == 1
        assert captured[0]["_relevance_filter"] is True
    finally:
        app.dependency_overrides.pop(get_current_org_gated, None)
