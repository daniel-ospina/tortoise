"""Exact cold Points must reach the scorer with their evidence (#17664)."""
from __future__ import annotations

import pytest

from tortoise import record_lexical, search_engine
from tortoise import s2_decision_seam as seam
from tortoise.embeddings import EmbeddingModel
from tortoise.ep_visibility import ep_visibility_scope

_QUERY = "ZirconAnchor"
_LONG = "ordinary\n   background " * 50


@pytest.mark.parametrize(
    ("vector_count", "target"),
    [
        pytest.param(25, {"content": "Answer: ZirconAnchor"}, id="crowded"),
        pytest.param(1, {"content": _LONG + "Answer: ZirconAnchor"}, id="late"),
        pytest.param(1, {"content": "A note", "quote": _LONG + "Answer: ZirconAnchor"}, id="quote"),
        pytest.param(1, {"content": "A note", "_aliasText": "Answer: ZirconAnchor"}, id="alias"),
    ],
)
def test_cold_exact_relevance(sdk_factory, monkeypatch, vector_count, target):
    monkeypatch.setenv(seam.SEARCH_RELEVANCE_FILTER_ENV, "1")
    monkeypatch.setenv(seam.PROVIDER_ENV, "typesafe")
    for name in (seam.SEARCH_RELEVANCE_POOL_ENV, seam.SEARCH_RELEVANCE_CUTOFF_ENV,
                 "TORTOISE_FUSION_WEIGHTS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TORTOISE_BM25_LEXICAL", "0")
    monkeypatch.setattr(EmbeddingModel, "get", classmethod(lambda cls, *a, **kw: None))
    sdk = sdk_factory()
    sdk._record_tenant = ("test_org", "test_graph")
    vectors = [(f"v{i}", 1.0 - i / 100) for i in range(vector_count)]
    records = {
        **{pid: {"content": f"Unrelated {pid}"} for pid, _ in vectors},
        "target": target,
        "partial": {"content": "LongerZirconAnchorName"},
        "trap": {"content": "ZirconAnchor is only mentioned here"},
        "extra": {"content": "Excess ZirconAnchor"},
        "excluded": {"content": "Excluded ZirconAnchor", "status": "retracted"},
    }

    def retrieve(*args, **kwargs):
        return {"vector": vectors, "fts": [
            ("target", 1.0), ("partial", 0.9), ("excluded", 0.8), ("trap", 0.7), ("extra", 0.6),
        ]}

    def load(_kind, ids, **kwargs):
        return {pid: {"pointKind": "statement", **records[pid]} for pid in ids}

    monkeypatch.setattr("tortoise.sdk._record_lexical_searcher", lambda *a, **kw: retrieve)
    monkeypatch.setattr(search_engine, "degradation_chain", retrieve)
    monkeypatch.setattr(record_lexical, "_read_hit_props", load)
    seen = []

    def score(payload, **kwargs):
        docs = [row["text"] for row in payload["state"][1:]]
        seen.extend(docs)
        return {"answers": {
            f"rel_{i}": {"type": "score", "score": 2.5 if "Answer: ZirconAnchor" in doc else 0.5}
            for i, doc in enumerate(docs)
        }}

    monkeypatch.setattr(seam, "_http_post", score)
    try:
        trace = []
        hits = sdk._tortoise_fts_query(_QUERY, limit=2, leg_trace=trace)
        assert any("Answer: ZirconAnchor" in doc for doc in seen), seen
        assert all(len(doc) <= 600 and "Excluded" not in doc for doc in seen)
        assert [(hit["id"], hit["content"]) for hit in hits] == [("target", target["content"])]
        if vector_count == 25:
            assert seen == [f"Unrelated v{i}" for i in range(23)] + [
                target["content"], records["trap"]["content"],
            ]
            assert hits[0]["scores"]["rrf"] == pytest.approx(1 / 61)
            stats = next(entry for entry in trace if entry["leg"] == "relevance_filter")
            assert (stats["pool_excluded"], stats["rejected"]) == (4, 24)

            monkeypatch.setenv(seam.SEARCH_RELEVANCE_CUTOFF_ENV, "2.6")
            assert sdk._tortoise_fts_query(_QUERY, limit=2) == []

            def outage(*args, **kwargs):
                raise seam.Unavailable("unavailable")

            monkeypatch.setattr(seam, "_http_post", outage)
            fallback = sdk._tortoise_fts_query(_QUERY, limit=25)
            assert [hit["id"] for hit in fallback] == [pid for pid, _ in vectors]
        if "_aliasText" in target:
            # Even if an upstream leg admits this ID, the scorer cannot see unowned aliases.
            monkeypatch.setattr("tortoise.sdk._filter_scoped_entity_search_ids",
                                lambda graph, label, ids, *args, **kwargs: ids)
            seen.clear()
            with ep_visibility_scope({"target", "v0"}):
                assert sdk._tortoise_fts_query(_QUERY, limit=2) == []
            assert "A note" in seen and all(_QUERY not in doc for doc in seen)
    finally:
        sdk.close()
