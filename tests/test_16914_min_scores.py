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

from tortoise import search_engine as se
from tortoise.embeddings import search_points
from tortoise.fallback_snapshot import search_snapshot
from tortoise.search_engine import (
    apply_min_scores,
    fallback_tfidf,
    filter_fallback_min_scores,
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

    def test_search_points_and_snapshot_prune_zero_before_limit(
            self, force_sparse_tfidf):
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


class _FakeEmbedder:
    """Deterministic 2-d embedder: query → [1, 0]; strong → cos ~0.99, weak → ~0.20."""

    model_id = "fake-dense"

    def encode(self, texts, show_progress_bar=False):
        import numpy as np
        rows = []
        for text in texts:
            tl = text.lower()
            if "strong" in tl:
                rows.append([0.99, 0.14])
            elif "weak" in tl:
                rows.append([0.2, 0.98])
            else:
                rows.append([1.0, 0.0])
        return np.asarray(rows, dtype=np.float64)


class TestDenseEmbedderFallbackArm:
    """#16914: embedder-backed fallback scores ride the vector arm and floor
    only by min_scores["vector"]; sparse lexical fallback keeps the fts arm."""

    def test_dense_tfidf_fallback_uses_vector_arm(self, monkeypatch):
        from tortoise.embeddings import EmbeddingModel
        monkeypatch.setattr(
            EmbeddingModel, "get",
            classmethod(lambda cls, *a, **k: _FakeEmbedder()))
        points = [
            {"id": "strong", "content": "strong dense candidate",
             "pointKind": "statement"},
            {"id": "weak", "content": "weak dense candidate",
             "pointKind": "statement"},
        ]
        hits = fallback_tfidf("query", points, limit=5)
        by_id = {h["id"]: h for h in hits}
        assert set(by_id) == {"strong", "weak"}
        for h in hits:
            assert h["scores"]["fts"] is None
            assert h["scores"]["vector"] == pytest.approx(h["similarity"])
        assert by_id["strong"]["scores"]["vector"] > (
            by_id["weak"]["scores"]["vector"])

        vector_floor = by_id["weak"]["scores"]["vector"] + 0.1
        assert [h["id"] for h in filter_fallback_min_scores(
            hits, {"vector": vector_floor})] == ["strong"]
        assert filter_fallback_min_scores(hits, {"fts": 2.0}) == hits

        # sparse lexical fallback still exposes the fts arm
        sparse = fallback_tfidf("strong", points, limit=5, force_sparse=True)
        assert [h["id"] for h in sparse] == ["strong"]
        assert sparse[0]["scores"]["vector"] is None
        assert sparse[0]["scores"]["fts"] == pytest.approx(
            sparse[0]["similarity"])

    def test_dense_snapshot_uses_vector_arm(self, monkeypatch):
        import numpy as np

        from tortoise.embeddings import EmbeddingModel
        monkeypatch.setattr(
            EmbeddingModel, "get",
            classmethod(lambda cls, *a, **k: _FakeEmbedder()))
        snap = {
            "points": [
                {"id": "strong", "content": "strong dense candidate",
                 "pointKind": "statement", "status": "live"},
                {"id": "weak", "content": "weak dense candidate",
                 "pointKind": "statement", "status": "live"},
            ],
            "model_id": "fake-dense",
            "vectorizer": None,
            "doc_vecs": np.asarray([[0.99, 0.14], [0.2, 0.98]],
                                   dtype=np.float64),
        }
        hits = search_snapshot("query", snap, limit=5)
        by_id = {h["id"]: h for h in hits}
        assert set(by_id) == {"strong", "weak"}
        for h in hits:
            assert h["scores"]["fts"] is None
            assert h["scores"]["vector"] == pytest.approx(h["similarity"])
        vector_floor = by_id["weak"]["scores"]["vector"] + 0.1
        assert [h["id"] for h in filter_fallback_min_scores(
            hits, {"vector": vector_floor})] == ["strong"]
        assert filter_fallback_min_scores(hits, {"fts": 2.0}) == hits

    def test_degraded_read_floors_dense_fallback_by_vector_arm(
            self, tmp_path, monkeypatch):
        from tortoise.embeddings import EmbeddingModel
        from tortoise.sdk import TortoiseSDK

        monkeypatch.setattr(
            EmbeddingModel, "get",
            classmethod(lambda cls, *a, **k: _FakeEmbedder()))
        monkeypatch.setenv("TORTOISE_BM25_LEXICAL", "0")
        monkeypatch.setattr(se, "degradation_chain", lambda *a, **k: {})
        sdk = TortoiseSDK(
            str(tmp_path / "ms_dense.db"),
            namespace=f"msd_{os.urandom(6).hex()}",
            _skip_embed_warmup=True,
        )
        try:
            strong = sdk._create_point("statement", "strong dense candidate")
            weak = sdk._create_point("statement", "weak dense candidate")
            baseline = sdk._tortoise_fts_query("query", limit=5)
            by_id = {h["id"]: h for h in baseline}
            assert {strong["id"], weak["id"]} <= set(by_id)
            assert by_id[strong["id"]]["scores"]["fts"] is None
            assert by_id[strong["id"]]["scores"]["vector"] is not None

            floor = by_id[weak["id"]]["scores"]["vector"] + 0.1
            hits = sdk._tortoise_fts_query(
                "query", limit=5, min_scores={"vector": floor})
            assert [h["id"] for h in hits] == [strong["id"]]

            # a lexical floor does not prune a dense-vector fallback row
            fts_floor = sdk._tortoise_fts_query(
                "query", limit=5, min_scores={"fts": 2.0})
            assert {h["id"] for h in fts_floor} == {
                strong["id"], weak["id"]}
        finally:
            sdk.close()


class TestMinScoresDecisionLeg:
    def test_include_decisions_applies_min_scores_and_consistent_empty(
            self, tmp_path, monkeypatch):
        from tortoise.embeddings import EmbeddingModel
        from tortoise.sdk import TortoiseSDK

        monkeypatch.setattr(
            EmbeddingModel, "get", classmethod(lambda cls, *a, **k: None))
        monkeypatch.setenv("TORTOISE_BM25_LEXICAL", "0")
        sdk = TortoiseSDK(
            str(tmp_path / "ms_dec.db"),
            namespace=f"msdec_{os.urandom(6).hex()}",
            _skip_embed_warmup=True,
        )
        try:
            decision = sdk.create_entity(
                "event", "decision candidate", eventKind="decision")["node"]
            dec_id = decision.get("eventId") or decision.get("id")
            strong = sdk._create_point("statement", "strong point candidate")

            event_raw: dict = {}
            point_raw: dict = {}

            def fake_chain(*_a, entity_type="point", **_kw):
                raw = event_raw if entity_type == "event" else point_raw
                return {k: list(v) for k, v in raw.items()}

            monkeypatch.setattr(se, "degradation_chain", fake_chain)

            # min_scores reaches the supplemental decision leg (0.40 < 0.50)
            event_raw["fts"] = [(dec_id, 0.40)]
            point_raw["vector"] = [(strong["id"], 0.90)]
            hits = sdk._tortoise_fts_query(
                "candidate", limit=5, _include_decisions=True,
                min_scores={"fts": 0.50})
            ids = [h["id"] for h in hits]
            assert dec_id not in ids
            assert strong["id"] in ids

            # early all-floored return serves the surviving decision row
            event_raw["fts"] = [(dec_id, 0.60)]
            point_raw["vector"] = [(strong["id"], 0.90)]
            hits = sdk._tortoise_fts_query(
                "candidate", limit=5, _include_decisions=True,
                min_scores={"vector": 0.95})
            assert [h["id"] for h in hits] == [dec_id]

            # post-expansion all-floored return agrees: expansion rows below
            # the floor are pruned, the floor-compliant decision row remains
            point_raw["vector"] = []
            point_raw["fts"] = [(strong["id"], 1.0)]
            monkeypatch.setattr(
                sdk, "_search_keys_prf_expansion",
                lambda *a, **k: [(strong["id"], 0.10)])
            hits = sdk._tortoise_fts_query(
                "candidate", limit=5, _include_decisions=True,
                search_keys_prf=True, min_scores={"fts": 0.50})
            assert [h["id"] for h in hits] == [dec_id]
        finally:
            sdk.close()
