"""#16914 — per-arm raw score floors (min_scores) and zero-score fallback pruning.

Covers the internal contract:
* validation rejects unsupported floor keys strictly (ValueError);
* floors prune each raw arm before RRF fusion, each arm only its own list;
* returned hits carry the raw per-arm scores (``scores.vector``/``scores.fts``);
* ``min_scores=None`` keeps the prior behaviour;
* zero-score lexical/TF-IDF fallback rows are pruned before the limit cut
  (#15555 coordination), and a genuine miss returns no rows.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tortoise import search_engine as se  # noqa: E402
from tortoise.embeddings import search_points  # noqa: E402
from tortoise.fallback_snapshot import search_snapshot  # noqa: E402
from tortoise.search_engine import (  # noqa: E402
    apply_min_scores,
    fallback_tfidf,
    validate_min_scores,
)


class TestMinScoresValidation:
    def test_none_is_backward_compatible_and_unknown_keys_fail_loud(self):
        assert validate_min_scores(None) == {}
        assert validate_min_scores({"vector": 0.5, "fts": 1.0}) == {
            "vector": 0.5, "fts": 1.0}
        for bad in (
            {"reranker": 0.1},
            {"final": 0.5},
            {"rrf": 0.02},
            {"structural": 1.0},
            {"semantic": 0.5},
            {"vector": -0.1},
            {"fts": float("nan")},
            {"vector": "0.5"},
            {"vector": True},
        ):
            with pytest.raises(ValueError):
                validate_min_scores(bad)
        with pytest.raises(ValueError):
            validate_min_scores(["vector"])  # type: ignore[arg-type]

    def test_per_arm_pruning_pre_rrf_keeps_other_arm_and_drops_empty_arm(self):
        raw = {
            "vector": [("a", 0.9), ("b", 0.2)],
            "fts": [("b", 3.0), ("c", 0.1)],
            "structural": [("c", 1.0)],
        }
        kept, pruned = apply_min_scores(raw, {"vector": 0.5, "fts": 0.5})
        assert kept == {
            "vector": [("a", 0.9)],
            "fts": [("b", 3.0)],
            "structural": [("c", 1.0)],
        }
        assert pruned == set()
        assert [pid for pid, _ in kept["vector"]] == ["a"]
        # b was pruned from vector only, and still survives through fts
        assert "b" in [pid for pid, _ in kept["fts"]]
        # an arm floored to empty is dropped (non-empty-leg invariant)
        emptied, pruned2 = apply_min_scores(raw, {"vector": 0.99})
        assert "vector" not in emptied and "vector" in pruned2
        assert emptied["fts"] == raw["fts"]


class TestZeroScorePruning:
    def test_tfidf_fallback_prunes_zero_rows_before_limit(self):
        points = [
            {"id": "match", "content": "alpha beta gamma", "pointKind": "statement"},
            {"id": "zero1", "content": "delta epsilon", "pointKind": "statement"},
            {"id": "zero2", "content": "zeta eta", "pointKind": "statement"},
        ]
        hits = fallback_tfidf("alpha", points, limit=1, force_sparse=True)
        assert [h["id"] for h in hits] == ["match"]
        assert hits[0]["scores"]["fts"] == pytest.approx(hits[0]["similarity"])
        assert hits[0]["scores"]["fts"] > 0.0
        # genuine miss: every zero-score row is pruned, never padded to limit
        assert fallback_tfidf("qqqzxwv", points, limit=2, force_sparse=True) == []

    def test_search_points_and_snapshot_prune_zero_before_limit(self):
        points = [
            {"id": "match", "content": "alpha beta gamma"},
            {"id": "zero", "content": "delta epsilon"},
        ]
        direct = search_points("alpha", points, threshold=0.0, limit=1)
        assert [r["id"] for r in direct] == ["match"]
        assert search_points("qqqzxwv", points, threshold=0.0, limit=1) == []

        snap = {
            "points": [
                {"id": "match", "content": "alpha beta gamma",
                 "pointKind": "statement", "status": "live"},
                {"id": "zero", "content": "delta epsilon",
                 "pointKind": "statement", "status": "live"},
            ],
            "model_id": None,
            "vectorizer": None,
            "doc_vecs": None,
        }
        hits = search_snapshot("alpha", snap, limit=1)
        assert [h["id"] for h in hits] == ["match"]
        assert hits[0]["scores"]["fts"] > 0.0
        assert search_snapshot("qqqzxwv", snap, limit=2) == []


class TestMinScoresInSearchRead:
    def test_per_arm_floors_apply_before_fusion_and_scores_are_exposed(
            self, tmp_path, monkeypatch):
        from tortoise.embeddings import EmbeddingModel
        from tortoise.sdk import TortoiseSDK

        monkeypatch.setattr(
            EmbeddingModel, "get", classmethod(lambda cls, *a, **k: None))
        monkeypatch.setenv("TORTOISE_BM25_LEXICAL", "0")
        sdk = TortoiseSDK(
            str(tmp_path / "ms.db"),
            namespace=f"ms_{os.urandom(6).hex()}",
            _skip_embed_warmup=True,
        )
        try:
            weak = sdk._create_point("statement", "weak vector candidate")
            strong = sdk._create_point("statement", "strong vector candidate")
            kw = sdk._create_point("statement", "keyword candidate")

            def fake_chain(*_a, **_kw):
                return {
                    "vector": [(weak["id"], 0.20), (strong["id"], 0.90)],
                    "fts": [(kw["id"], 0.50)],
                }

            monkeypatch.setattr(se, "degradation_chain", fake_chain)
            with pytest.raises(ValueError):
                sdk._tortoise_fts_query(
                    "candidate", limit=5, min_scores={"reranker": 0.5})

            baseline = sdk._tortoise_fts_query("candidate", limit=5)
            assert weak["id"] in [h["id"] for h in baseline]

            hits = sdk._tortoise_fts_query(
                "candidate", limit=5, min_scores={"vector": 0.5})
            by_id = {h["id"]: h for h in hits}
            assert weak["id"] not in by_id
            assert strong["id"] in by_id
            assert kw["id"] in by_id
            assert by_id[strong["id"]]["scores"]["vector"] == pytest.approx(0.90)
            assert by_id[kw["id"]]["scores"]["fts"] == pytest.approx(0.50)

            fts_hits = sdk._tortoise_fts_query(
                "candidate", limit=5, min_scores={"fts": 1.0})
            assert kw["id"] not in [h["id"] for h in fts_hits]
            assert strong["id"] in [h["id"] for h in fts_hits]

            assert sdk._tortoise_fts_query(
                "candidate", limit=5,
                min_scores={"vector": 2.0, "fts": 2.0}) == []
        finally:
            sdk.close()
