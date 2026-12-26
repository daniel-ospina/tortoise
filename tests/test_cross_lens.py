"""Tests for tortoise.cross_lens — embedding-based cross-lens candidate generation (#399).

Deterministic via injected encode (fixed vectors); three real-embedder e2e
tests guarded by sentence_transformers + local model-cache availability.

Runnable without pytest:  python3 tests/test_cross_lens.py
"""
from __future__ import annotations

import os
import sys
import time

import numpy as np
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests import _live_utils
from tortoise.cross_lens import (  # noqa: E402, I001, RUF100
    DEFAULT_THRESHOLD,
    NEAR_DUPLICATE_THRESHOLD,
    find_cross_lens_matches,
)

pytestmark = pytest.mark.timeout(600)  # real-embedder tests load bge-small (~57s load) — #1349 swap


# ── deterministic fake encoder ────────────────────────────────────────

# Fixed vectors: a≈b (cross-lens in-band), c≈p3 mid, x/p4 orthogonal noise.
# Content doubles as the point id; the map is the deterministic encoder.
_V = {
    "p1": np.array([1.0, 0.0, 0.0]),
    "p2": np.array([0.9, 0.1, 0.0]),
    "p3": np.array([0.0, 1.0, 0.0]),
    "p4": np.array([0.0, 0.0, 1.0]),
    "a": np.array([1.0, 0.0, 0.0]),
    "b": np.array([0.9, 0.1, 0.0]),
    "c": np.array([0.0, 1.0, 0.0]),
    "x": np.array([0.0, 0.0, 1.0]),
}


def _fake_encode(texts: list[str]) -> np.ndarray:
    return np.stack([_V[t] for t in texts])


def _pts(**kw):
    d = {
        "p1": {"content": "p1", "lens": "l1"},
        "p2": {"content": "p2", "lens": "l2"},
        "p3": {"content": "p3", "lens": "l2"},
        "p4": {"content": "p4", "lens": "l1"},
    }
    d.update(kw)
    return d


# ── 1. same-lens pairs excluded ──────────────────────────────────────

def test_same_lens_excluded():
    pts = _pts(p2={"content": "p2", "lens": "l1"})  # p1,p2 same lens, similar vecs
    cands = find_cross_lens_matches(pts, encode=_fake_encode)
    assert all({c["src"], c["dst"]} != {"p1", "p2"} for c in cands)
    print("PASS test_same_lens_excluded")


# ── 2. cross-lens pairing + candidate shape ───────────────────────────

def test_cross_lens_pairing_and_shape():
    cands = find_cross_lens_matches(_pts(), encode=_fake_encode)
    by = {(c["src"], c["dst"]): c for c in cands}
    assert ("p1", "p2") in by and by[("p1", "p2")]["similarity"] >= 0.9
    c = by[("p1", "p2")]
    assert set(c) == {"src", "dst", "similarity", "lenses", "speakers", "degraded"}
    assert c["lenses"] == ["l1", "l2"]
    assert c["degraded"] is False
    print("PASS test_cross_lens_pairing_and_shape")


# ── 3. threshold monotonicity ─────────────────────────────────────────

def test_threshold_monotonicity():
    low = find_cross_lens_matches(_pts(), threshold=0.1, encode=_fake_encode)
    high = find_cross_lens_matches(_pts(), threshold=0.999, encode=_fake_encode)
    assert len(low) >= len(high)
    # p1-p2 (cosine 0.994) must survive at 0.1 but not at 0.999.
    assert any({c["src"], c["dst"]} == {"p1", "p2"} for c in low)
    assert not any({c["src"], c["dst"]} == {"p1", "p2"} for c in high)  # cosine 0.994 < 0.999
    print("PASS test_threshold_monotonicity")


# ── 4. lens derivation chain ──────────────────────────────────────────

def test_lens_derivation_chain():
    # no lens field → source → provenance.source_id → speaker → unknown
    pts = {
        "a": {"content": "a", "source": "s1"},
        "b": {"content": "b", "provenance": {"source_id": "s2"}},
    }
    cands = find_cross_lens_matches(pts, encode=_fake_encode)
    assert cands and {tuple(c["lenses"]) for c in cands} == {("s1", "s2")}

    pts2 = {"a": {"content": "a", "speaker": "alice"},
            "b": {"content": "b", "speaker": "bob"}}
    cands2 = find_cross_lens_matches(pts2, encode=_fake_encode)  # speaker fallback
    assert cands2 and {tuple(c["lenses"]) for c in cands2} == {("alice", "bob")}

    pts3 = {"a": {"content": "a"}, "b": {"content": "b"}}  # both unknown → same lens
    assert find_cross_lens_matches(pts3, encode=_fake_encode) == []

    # Empty-string lens values must NOT collapse distinct points into one lens
    # (code-review P3, #399) — fall through to provenance.source_id.
    pts4 = {"a": {"content": "a", "source": "", "provenance": {"source_id": "s1"}},
            "b": {"content": "b", "source": "", "provenance": {"source_id": "s2"}}}
    cands4 = find_cross_lens_matches(pts4, encode=_fake_encode)
    assert cands4 and {tuple(c["lenses"]) for c in cands4} == {("s1", "s2")}
    print("PASS test_lens_derivation_chain")


# ── 5. explicit lens_key ──────────────────────────────────────────────

def test_lens_key_explicit():
    pts = {"a": {"content": "a", "sector": "x"}, "b": {"content": "b", "sector": "x"}}
    assert find_cross_lens_matches(pts, lens_key="sector", encode=_fake_encode) == []
    pts2 = {"a": {"content": "a", "sector": "x"}, "b": {"content": "b", "sector": "y"}}
    assert find_cross_lens_matches(pts2, lens_key="sector", encode=_fake_encode)
    print("PASS test_lens_key_explicit")


# ── 6. sorted by similarity desc ──────────────────────────────────────

def test_sorted_by_similarity_desc():
    pts = {"a": {"content": "a", "lens": "l1"}, "b": {"content": "b", "lens": "l2"},
           "c": {"content": "c", "lens": "l1"}}
    # threshold 0.05 → TWO cross-lens candidates survive: a-b (cosine 0.994) and
    # b-c (cosine 0.110 — b=(0.9,0.1,0), c=(0,1,0)). a-c is same-lens (excluded).
    # Sort must be descending.
    cands = find_cross_lens_matches(pts, threshold=0.05, encode=_fake_encode)
    assert len(cands) == 2, f"expected 2 candidates, got {len(cands)}"
    sims = [c["similarity"] for c in cands]
    assert sims == sorted(sims, reverse=True)
    assert cands[0]["similarity"] >= cands[1]["similarity"]
    print("PASS test_sorted_by_similarity_desc")


# ── 7. empty / single-point inputs ────────────────────────────────────

def test_empty_and_single_point():
    assert find_cross_lens_matches({}, encode=_fake_encode) == []
    assert find_cross_lens_matches({"a": {"content": "a", "lens": "l1"}},
                                   encode=_fake_encode) == []
    print("PASS test_empty_and_single_point")


# ── 8. degraded flag on TF-IDF fallback ───────────────────────────────

def test_degraded_flag_on_tfidf_fallback():
    pytest.importorskip("sklearn")
    from unittest.mock import patch

    from tortoise.embeddings import EmbeddingModel
    # Near-identical texts so TF-IDF cosine clears the default threshold.
    pts = {"a": {"content": "the cat sat on the mat", "lens": "l1"},
           "b": {"content": "the cat sat on a mat", "lens": "l2"}}
    with patch.object(EmbeddingModel, "get", return_value=None):
        cands = find_cross_lens_matches(pts)
    assert cands and all(c["degraded"] for c in cands)
    print("PASS test_degraded_flag_on_tfidf_fallback")


# ── 9. encode param is honored ────────────────────────────────────────

def test_encode_param_used():
    from unittest.mock import MagicMock

    enc = MagicMock(side_effect=_fake_encode)
    find_cross_lens_matches(_pts(), encode=enc)
    enc.assert_called_once()
    print("PASS test_encode_param_used")


# ── 9b. encoder row-count mismatch surfaces a clear error ───────────────

def test_encode_wrong_shape_raises():
    import pytest

    def _bad_encode(texts):
        return np.zeros((1, 3))  # always 1 row

    with pytest.raises(ValueError, match="rows"):
        find_cross_lens_matches({"a": {"content": "a", "lens": "l1"},
                                 "b": {"content": "b", "lens": "l2"}},
                                encode=_bad_encode)
    print("PASS test_encode_wrong_shape_raises")


# ── 10. constants ─────────────────────────────────────────────────────

def test_constants():
    # Single source of truth: cross_lens re-exports the bge-small calibrated
    # bands from tortoise.embeddings (#1349 T14) — no hand-synced copies.
    assert DEFAULT_THRESHOLD == 0.72
    assert NEAR_DUPLICATE_THRESHOLD == 0.89
    print("PASS test_constants")


# ── 11. singleton reuse (regression: per-call 90MB model reload) ──────

def test_singleton_reused_across_calls():
    """#399: _encode must route through ONE model instance — the per-call
    SentenceTransformer instantiation bug (embeddings.py) is fixed."""
    from unittest.mock import MagicMock

    from tortoise.embeddings import EmbeddingModel, _encode

    EmbeddingModel._reset()
    fake = MagicMock()
    fake.encode.return_value = np.array([[1.0, 0.0], [0.9, 0.1]])
    orig_get = EmbeddingModel.get
    EmbeddingModel.get = lambda: fake  # noqa: E731, RUF100
    try:
        v1, d1 = _encode(["a"])
        v2, d2 = _encode(["b"])  # noqa: RUF059
    finally:
        EmbeddingModel.get = orig_get
        EmbeddingModel._reset()
    assert fake.encode.call_count == 2, "two _encode calls must reuse ONE model"
    assert not d1 and not d2
    assert v1.shape == (2, 2)
    print("PASS test_singleton_reused_across_calls")


# ── 11b. search_points TF-IDF legacy fit semantics (code-review P2, #399) ──

def test_search_points_tfidf_legacy_fit_semantics():
    """Degraded search must fit TF-IDF on DOCUMENTS ONLY and transform the
    query separately (legacy). Joint fit on [query]+texts shifts idf and
    silently reorders results — pinned here so a revert fails CI."""
    from unittest.mock import patch

    from tortoise.embeddings import EmbeddingModel, search_points

    docs = [
        {"id": "d1", "content": "reliability mvp launch"},
        {"id": "d2", "content": "cost launch market distribution growth"},
        {"id": "d3", "content": "distribution partners reliability scale"},
    ]
    query = "reliability variable deployment retention"

    # Reference: legacy semantics — fit on documents only, transform query.
    from sklearn.feature_extraction.text import TfidfVectorizer
    tv = TfidfVectorizer()
    doc_vecs = tv.fit_transform([d["content"] for d in docs]).toarray()
    q_vec = tv.transform([query]).toarray()[0]
    qn = np.linalg.norm(q_vec)
    q_vec_n = q_vec / qn if qn > 0 else q_vec
    dn = np.linalg.norm(doc_vecs, axis=1, keepdims=True)
    dn[dn == 0] = 1
    doc_n = doc_vecs / dn
    sims = doc_n @ q_vec_n.T
    # #16914/#15555: zero-similarity rows are non-matches, pruned before the
    # result list is built — the reference keeps only positive sims.
    expected = sorted(
        [(docs[i]["id"], float(sims[i])) for i in range(len(docs))
         if sims[i] > 0.0],
        key=lambda r: r[1], reverse=True,
    )

    with patch.object(EmbeddingModel, "get", return_value=None):
        res = search_points(query, docs, threshold=0.0)
    got = [(r["id"], r["similarity"]) for r in res]
    assert [g[0] for g in got] == [e[0] for e in expected], \
        f"ranking drifted from legacy semantics: {[g[0] for g in got]} vs {[e[0] for e in expected]}"
    for (gid, gsim), (eid, esim) in zip(got, expected):  # noqa: B905
        assert gid == eid and abs(gsim - esim) < 1e-9, \
            f"{gid}: {gsim} != {esim}"
    print("PASS test_search_points_tfidf_legacy_fit_semantics")


# ── 12. EmbeddingModel failure cooldown (code-review P2, #399) ─────────

def test_failed_load_cooldown():
    """A failed load must not stall every request: get() returns None during
    the cooldown window WITHOUT re-attempting the load (code-review P2, #399).

    ⛔ #13674 review F5: the retry half used to start a REAL loader thread
    (`import_sentence_transformer` + `pin_embed_threads`, measured 24.1 s +
    132.4 s cold) and abandon it after 1 ms. Pre-#13674 that was harmless —
    the next `get()` simply started its own load. Post-#13674 the abandoned
    thread is exactly what the reclaim guard refuses, so the leak was that the
    guard stayed armed for the rest of the worker: `_require_model()` reads
    `get() is None` as "model unavailable" and SKIPS, so the three real-embedder
    tests below it silently stopped running.

    Two fixes, both here or in the shared seam: the loader is PATCHED (this test
    is about the cooldown clock, never about whether torch imports), and the
    attempted thread is JOINED in `finally` so it cannot outlive the test.
    """
    from unittest.mock import patch

    from tortoise import embeddings as embeddings_mod
    from tortoise.embeddings import EmbeddingModel

    EmbeddingModel._reset()

    def _slow_build(*_a, **_k):
        # SLOWER than the 1 ms join below, so the worker cannot finish inside it:
        # the retry half must take the TIMEOUT arm (which re-arms the failure
        # timestamp), not the success arm. An instant fake would let `get()`
        # return a model and the assertion below would fail for the wrong reason.
        time.sleep(0.25)
        return object()

    try:
        with patch.object(embeddings_mod, "pin_embed_threads", lambda: None), \
                patch.object(embeddings_mod, "import_sentence_transformer",
                             lambda: _slow_build):
            with patch("tortoise.embeddings.time.monotonic", return_value=1000.0):
                EmbeddingModel._last_failed_at = 950.0  # load failed 50s ago
                assert EmbeddingModel.get() is None, "cooldown must return None"
                assert EmbeddingModel._instance is None, "cooldown must not create an instance"
            with patch("tortoise.embeddings.time.monotonic", return_value=2000.0):
                # 1050s elapsed — past the 60s cooldown → retry path runs (the tiny
                # load_timeout makes the worker-thread load time out, so get()
                # re-arms the failure timestamp instead of returning early).
                EmbeddingModel.get(load_timeout=0.001)
                assert EmbeddingModel._last_failed_at == 2000.0, \
                    "past cooldown must retry the load (re-arm failure timestamp)"
    finally:
        # Do not leave the attempt thread behind: while it is alive the reclaim
        # guard refuses the next attempt, which is what F5 caught.
        attempt = EmbeddingModel._load_attempt_thread
        if attempt is not None:
            attempt.join(timeout=30)
        EmbeddingModel._reset()
    assert EmbeddingModel._last_failed_at is None, "reset clears the cooldown"
    assert EmbeddingModel._load_attempt_thread is None, (
        "this test must not leave a load attempt behind — a live one makes the "
        "reclaim guard refuse every later get() in this worker, which turns the "
        "real-embedder tests below into silent skips (#13674 F5)"
    )
    print("PASS test_failed_load_cooldown")


# ── real-embedder e2e (guarded; model cached locally) ─────────────────

def test_real_embedder_cross_vocab_in_band_and_noise():
    pytest.importorskip("sentence_transformers")
    _require_model()
    pts = {
        "p1": {"content": "Growth depends on distribution channels and partnerships",
               "lens": "contemporary"},
        "p2": {"content": "Winning requires strong go to market and channel partners",
               "lens": "practitioner"},
        "p3": {"content": "quantum physics research papers", "lens": "lens-a"},
        "p4": {"content": "chocolate chip cookie recipes", "lens": "lens-b"},
    }
    cands = find_cross_lens_matches(pts)  # default threshold 0.72 (bge-small)
    pair12 = next(c for c in cands if {c["src"], c["dst"]} == {"p1", "p2"})
    assert pair12["similarity"] >= 0.72  # measured 0.733 (bge-small, 2026-08-21)
    assert pair12["degraded"] is False
    assert not any({c["src"], c["dst"]} == {"p3", "p4"} for c in cands)  # 0.464 noise < 0.72
    print("PASS test_real_embedder_cross_vocab_in_band_and_noise")


def test_real_embedder_motivating_pair_below_default():
    pytest.importorskip("sentence_transformers")
    _require_model()
    pts = {
        "a": {"content": "Cost inversion from fixed to variable", "lens": "contemporary"},
        "b": {"content": "MVP now costs ~$100", "lens": "practitioner"},
    }
    # 0.576 < 0.72 (measured under bge-small, 2026-08-21) — recall-only
    # boundary: candidates are recall-oriented, verification decides. Topical
    # similarity is NOT logical implication — the bge compression toward 1.0
    # narrowed the margin vs MiniLM (0.291), but the default band still
    # correctly EXCLUDES it.
    assert find_cross_lens_matches(pts) == []
    print("PASS test_real_embedder_motivating_pair_below_default")


def test_real_embedder_near_duplicate_above_near_dup_threshold():
    pytest.importorskip("sentence_transformers")
    _require_model()
    pts = {
        "a": {"content": "Deployments must be automated for reliability", "lens": "l1"},
        "b": {"content": "Automating deployments is required for reliability", "lens": "l2"},
    }
    cands = find_cross_lens_matches(pts, threshold=NEAR_DUPLICATE_THRESHOLD)
    assert len(cands) == 1 and cands[0]["similarity"] >= 0.9  # measured 0.955 (bge)
    print("PASS test_real_embedder_near_duplicate_above_near_dup_threshold")


# ── epic #1647 T8 (D9): docker-calibrated cross-lens band ──────────────

def _docker_uri() -> str | None:
    """A live docker FalkorDB URI, or None when unreachable (skip reason)."""
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(1.0)
    try:
        s.connect((_live_utils.service_host(), _live_utils.docker_port()))
    except OSError:
        return None
    finally:
        s.close()
    return os.environ.get("TORTOISE_DB_URI") \
        or _live_utils.docker_uri("tortoise_test_xlens")


def test_docker_lane_cross_lens_calibrated(monkeypatch):
    """Epic #1647 T8 (D9): docker-calibrated cross-lens expectation.

    The SDK-level cross-lens surface (get_cross_lens_candidates) reads stored
    embeddings through run_vector_query — HNSW on docker/server, brute-force
    on embedded. The candidate similarity is the exact cosine RECOMPUTE from
    stored embeddings on BOTH lanes (the ANN only bounds which neighbors are
    pulled); docker recall ordering CAN differ from brute-force on larger
    graphs (the D9 divergence class — recorded, not pinned, in the
    conformance spec). This test pins the docker-calibrated band on a
    deterministic seed: the cross-vocab in-band pair (p1≈p2, cosine 0.994)
    must surface above the default band on the SERVER lane.

    The URI is SETENV'd (the conformance leg-fixture pattern) so the SDK
    constructs server-mode — the lane is guarded by an explicit
    `_is_embedded is False` assert (a URI-unset run would silently test
    embedded — review P2).
    """
    uri = _docker_uri()
    if uri is None:
        pytest.skip(f"live FalkorDB (localhost:{_live_utils.docker_port()})"
                    " not reachable")
    from urllib.parse import urlparse
    if not urlparse(uri).path.lstrip("/").startswith(("test_", "tortoise_test")):
        pytest.skip(f"resolved URI {uri!r} is not a test graph "
                    "(graph name must start with 'test_')")
    monkeypatch.setenv("TORTOISE_DB_URI", uri)
    monkeypatch.setenv("TORTOISE_TEST_MODE", "1")
    from tortoise.sdk import TortoiseSDK
    sdk = TortoiseSDK(namespace=f"test_cross_lens_docker_{os.urandom(4).hex()}")
    try:
        proj = sdk._get_proj()
        assert proj._is_embedded is False, \
            "lane guard: this test must run server-mode (docker lane)"
        g = proj.g
        g.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        for pid, vec, ts in (("p1", [1.0, 0.0, 0.0], "2026-08-24T00:00:00+00:00"),
                             ("p2", [0.9, 0.1, 0.0], "2026-08-24T00:00:01+00:00"),
                             ("p3", [0.0, 0.0, 1.0], "2026-08-24T00:00:02+00:00")):
            g.query("CREATE (p:Point {id:$pid, content:'c', is_operator:false, "
                    "embedding: vecf32($vec), updatedAt:$ts})",
                    params={"pid": pid, "vec": vec, "ts": ts})
        g.query("CREATE (s1:Source {id:'http://s1', url:'http://s1', "
                "sourceKind:'T1'})")
        g.query("CREATE (s2:Source {id:'http://s2', url:'http://s2', "
                "sourceKind:'T2'})")
        g.query("MATCH (p:Point {id:'p1'}), (s:Source {id:'http://s1'}) "
                "CREATE (p)-[:extractedFrom]->(s)")
        g.query("MATCH (p:Point {id:'p2'}), (s:Source {id:'http://s2'}) "
                "CREATE (p)-[:extractedFrom]->(s)")
        g.query("MATCH (p:Point {id:'p3'}), (s:Source {id:'http://s1'}) "
                "CREATE (p)-[:extractedFrom]->(s)")
        res = sdk._get_cross_lens_candidates(threshold=DEFAULT_THRESHOLD, top_k=10)
        by = {(c["src"], c["dst"]): c for c in res["candidates"]}
        assert ("p1", "p2") in by, (
            "docker cross-lens must surface the cross-vocab in-band pair: "
            f"{res}")
        assert abs(by[("p1", "p2")]["similarity"] - 0.9939) < 1e-3, (
            "docker-calibrated similarity drift: "
            f"{by[('p1', 'p2')]['similarity']}")
    finally:
        try:
            proj = sdk._get_proj()
            proj.db.select_graph(proj.graph_name).delete()  # tidy (review P2)
        except Exception:
            pass
        sdk.close()


# ── runner ────────────────────────────────────────────────────────────

_MODEL_CACHE_DIR = os.path.expanduser(
    "~/.cache/huggingface/hub/models--BAAI--bge-small-en-v1.5"
)


def _require_model():
    """Skip unless the real embedder is available.

    Pre-checks the local HF cache so CI (no cache, possibly offline) skips FAST
    instead of triggering a 90MB download or burning the 30s load timeout per
    test (code-review P3, #399)."""
    from tortoise.embeddings import EmbeddingModel

    if not os.path.isdir(_MODEL_CACHE_DIR):
        pytest.skip("bge-small-en-v1.5 not cached locally — skipping real-embedder test")
    if EmbeddingModel.get() is None:
        pytest.skip("bge-small-en-v1.5 unavailable — model load timed out")


def _run_all():
    import inspect
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            if inspect.signature(fn).parameters:
                # Fixture-taking tests (e.g. the epic #1647 docker-lane test's
                # monkeypatch) are pytest-only surfaces — skip in the
                # standalone runner (a no-arg call would TypeError).
                print(f"SKIP {name} (pytest fixture surface)")
                continue
            try:
                fn()
            except pytest.skip.Exception:
                print(f"SKIP {name}")


if __name__ == "__main__":
    _run_all()
