"""Tests for tortoise semantic search (#6990) — SDK + embeddings.search_points.

Runnable with: .venv/bin/python -m pytest tests/test_tortoise_search.py -v
Also runnable directly: python3 tests/test_tortoise_search.py

Uses TF-IDF fallback (sklearn) — no sentence_transformers dependency.
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: I001

from tortoise.embeddings import search_points
from tortoise.sdk import TortoiseSDK


# ── Helpers ──────────────────────────────────────────────────────────

# #4096: every `_new_sdk()` call site registers its SDK here. This module's SDK
# tests declare `sdk=None` with an in-body fallback (so the module stays
# direct-run compatible), which means pytest never injects a `sdk` fixture — so
# ownership of the temp tree has to sit with the call sites, not with a fixture
# that never runs. `_reclaim_registered_sdks` drains this: **close first**, then
# reclaim (never remove a tree under a live redislite server — #3685/#4068).
_NEW_SDKS: list[TortoiseSDK] = []


def _reclaim_registered_sdks():
    """Close + reclaim every `_new_sdk()` tree registered since the last drain.

    Called by the autouse pytest reclaimer AND by `_run_all()` — the direct-run
    entrypoint executes no fixtures, so without the second call site every
    `python3 tests/test_tortoise_search.py` run would leak its trees and pin the
    SDKs/servers alive until interpreter exit.
    """
    while _NEW_SDKS:
        sdk = _NEW_SDKS.pop()
        try:  # noqa: SIM105
            sdk.close()
        except Exception:
            pass
        tree = os.path.dirname(sdk._db_path) if sdk._db_path else None
        if tree:
            shutil.rmtree(tree, ignore_errors=True)


@pytest.fixture(autouse=True)
def _reclaim_search_trees():
    """#4096: close + reclaim every `_new_sdk()` tree this test created."""
    yield
    _reclaim_registered_sdks()


def _new_sdk():
    db_path = os.path.join(tempfile.mkdtemp(prefix="tortoise_search_test_"), "test.db")
    # A fresh `db_path` alone does NOT isolate this SDK on the embedded lane.
    # With no TORTOISE_DB_URI every embedded store keeps the SDK's DEFAULT
    # graph name ("tortoise"), and the degraded-fallback corpus cache
    # (tortoise/fallback_snapshot.py::_store) is a PROCESS-GLOBAL dict keyed by
    # `(graph_name, namespace)` — so a snapshot built from one test's embedded
    # DB is served to the next one. `test_sdk_fts_query_empty` then asserts "no
    # earlier file in this shard wrote a point" instead of "a fresh graph has
    # no points", which is why the file passed alone and failed as a function
    # of shard composition. `namespace` is the SDK's ONE per-graph name
    # derivation (`sdk.py::_derive_graph_name`) and the second element of that
    # cache key, so a unique namespace partitions the embedded lane and the
    # shared docker-lane graph alike — the declared mechanism, reused, rather
    # than a parallel isolation seam. Same idiom as
    # `tests/conftest.py::sdk_factory` and `tests/test_commit_schema.py`.
    # (hex = 12 chars / 48 bits, matching the suite's other nonce widths.)
    sdk = TortoiseSDK(db_path, namespace=f"test_search_{os.urandom(6).hex()}")
    _NEW_SDKS.append(sdk)
    return sdk


# ── search_points (unit — no DB) ─────────────────────────────────────

def test_search_points_empty():
    assert search_points("hello", []) == []


def test_search_points_single_match():
    pts = [
        {"id": "a", "content": "quantum physics research papers"},
        {"id": "b", "content": "chocolate chip cookie recipes"},
    ]
    results = search_points("quantum mechanics", pts, threshold=0.1)
    assert len(results) > 0
    assert results[0]["id"] == "a"  # closest to quantum query


def test_search_points_ranking():
    pts = [
        {"id": "a", "content": "cookie recipes"},
        {"id": "b", "content": "quantum field theory"},
        {"id": "c", "content": "quantum computing basics"},
    ]
    results = search_points("quantum mechanics", pts, threshold=0.1)
    assert len(results) >= 2
    # "quantum field theory" and "quantum computing basics" should rank above "cookie recipes"
    ids = [r["id"] for r in results]
    assert ids[0] in ("b", "c")
    assert ids[1] in ("b", "c")
    assert "a" not in ids[:2]  # cookie recipes shouldn't be top


def test_search_points_threshold():
    pts = [
        {"id": "a", "content": "quantum physics quantum mechanics wave function"},
        {"id": "b", "content": "cookie recipes baking dessert chocolate chip"},
    ]
    # Lower threshold (0.05) — TF-IDF needs low bar for short text
    results = search_points("baking cookies dessert", pts, threshold=0.05)
    ids = [r["id"] for r in results]
    assert "b" in ids
    # Zero threshold includes everything
    results_low = search_points("baking cookies dessert", pts, threshold=0.0)
    assert len(results_low) >= len(results)


def test_search_points_snippet():
    content = "test " + "x" * 295  # 300 chars, positive similarity for "test"
    pts = [{"id": "a", "content": content}]
    results = search_points("test", pts, threshold=0.0)
    assert len(results) == 1
    assert len(results[0]["snippet"]) <= 200
    assert results[0]["snippet"] == content[:200]


# ── SDK integration (with DB, Phase 0: tortoise_fts_query) ─────────

def test_sdk_fts_query_empty(sdk=None):
    if sdk is None:
        sdk = _new_sdk()
    results = sdk._tortoise_fts_query("hello")
    assert results == []


def test_sdk_fts_query_kind_filter(sdk=None):
    if sdk is None:
        sdk = _new_sdk()
    sdk._create_point("statement", "quantum computing breakthroughs")
    sdk._create_point("hypothesis", "quantum decoherence effects")
    sdk._create_point("statement", "cookie recipe collection")

    results = sdk._tortoise_fts_query("quantum", kind="hypothesis")
    assert len(results) == 1
    assert results[0]["point_kind"] == "hypothesis"


def test_sdk_fts_query_text_matches_all(sdk=None):
    """P2 #49: context filter removed — FTS text query returns all matches."""
    if sdk is None:
        sdk = _new_sdk()
    sdk._create_point("statement", "quantum computing")
    sdk._create_point("statement", "quantum gravity")
    sdk._create_point("statement", "quantum of solace")

    results = sdk._tortoise_fts_query("quantum")
    assert len(results) >= 2, f"Expected >=2 quantum results, got {len(results)}"


def test_sdk_fts_query_ranking_order(sdk=None):
    if sdk is None:
        sdk = _new_sdk()
    sdk._create_point("statement", "puppies and kittens care")
    sdk._create_point("statement", "quantum entanglement theory")
    sdk._create_point("statement", "quantum field theory basics")

    results = sdk._tortoise_fts_query("quantum physics")
    if len(results) >= 2:
        top_content = results[0]["content"]
        assert "quantum" in top_content, f"top result should be quantum-related, got: {top_content}"


def test_sdk_fts_query_limit(sdk=None):
    if sdk is None:
        sdk = _new_sdk()
    for i in range(20):
        sdk._create_point("statement", f"quantum topic number {i}")

    results = sdk._tortoise_fts_query("quantum", limit=5)
    assert len(results) == 5


def test_sdk_fts_query_invalid_limit(sdk=None):
    if sdk is None:
        sdk = _new_sdk()
    with pytest.raises(ValueError, match="limit"):
        sdk._tortoise_fts_query("test", limit=0)
    with pytest.raises(ValueError, match="limit"):
        sdk._tortoise_fts_query("test", limit=-1)


def test_sdk_fts_query_invalid_threshold(sdk=None):
    if sdk is None:
        sdk = _new_sdk()
    with pytest.raises(ValueError, match="threshold"):
        sdk._tortoise_fts_query("test", threshold=-0.1)
    with pytest.raises(ValueError, match="threshold"):
        sdk._tortoise_fts_query("test", threshold=1.1)


# ── #1348 pool floor ────────────────────────────────────────────────

def test_sdk_fts_query_pool_size_invalid(sdk=None):
    """pool_size < 1 must raise (#1348)."""
    if sdk is None:
        sdk = _new_sdk()
    sdk._create_point("statement", "quantum physics test content")
    with pytest.raises(ValueError, match="pool_size"):
        sdk._tortoise_fts_query("quantum", limit=5, pool_size=0)
    with pytest.raises(ValueError, match="pool_size"):
        sdk._tortoise_fts_query("quantum", limit=5, pool_size=-3)
    # #1348 upper bound (code-review P2): 1-10000 inclusive, any mode.
    with pytest.raises(ValueError, match="pool_size"):
        sdk._tortoise_fts_query("quantum", limit=5, pool_size=10001)
    # Boundary: 10000 is valid.
    sdk._tortoise_fts_query("quantum", limit=5, pool_size=10000)
    # Full-scan mode also validates (no silent ignore).
    with pytest.raises(ValueError, match="pool_size"):
        sdk._tortoise_fts_query(kind="statement", pool_size=0)


def test_sdk_fts_query_pool_size_exact_override(sdk=None):
    """pool_size is an EXACT override: str_limit = pool_size regardless of
    limit*2 or the env floor (#1348). Returned list = min(limit, pool)
    when pool_size < limit (cannot return more than the pool holds).

    R3 (#1542) Task 5: pinned to the SPARSE leg — with the embedder present
    (vector-enabled env) RRF fuses fts+vector, each capped at pool_size, so
    the union can exceed pool_size (returned = min(limit, union)). These
    tests assert the #1348 pool-floor contract on the FTS path
    deterministically; the vector leg owns its own tests (the R3 block in
    tests/test_longmem_runner.py + test_sdk_fts_query_vector_scores_populated)."""
    if sdk is None:
        sdk = _new_sdk()
    _orig = _pin_sparse_leg()
    try:
        _env_clear_floor()
        for i in range(20):
            sdk._create_point("statement", f"quantum topic number {i}")
        # pool_size above limit*2: pool is larger than limit → returned = limit (5).
        results = sdk._tortoise_fts_query("quantum", limit=5, pool_size=12)
        assert len(results) == 5
        # pool_size below limit*2 is an EXACT override (lowers): a 4-item pool
        # can return at most 4 results — NOT limit=5.
        results = sdk._tortoise_fts_query("quantum", limit=5, pool_size=4)
        assert len(results) == 4, f"exact pool_size=4 should cap results at 4, got {len(results)}"
    finally:
        _restore_embedder_get(_orig)


def _env_clear_floor():
    """Remove TORTOISE_POOL_FLOOR from the environment (pytest-safe)."""
    os.environ.pop("TORTOISE_POOL_FLOOR", None)


def _pin_sparse_leg():
    """R3 (#1542) Task 5: pin the sparse (TF-IDF/FTS) leg — the tests that
    assert single-leg pool semantics are deterministic regardless of the
    dev env's embedder state. With the vector leg active (embedder
    present), RRF fuses both legs and the returned list can exceed
    pool_size — the vector leg owns its own tests instead (the R3 block in
    tests/test_longmem_runner.py + test_sdk_fts_query_vector_scores_populated).

    Manual patch (returns the original to restore via _restore_embedder_get):
    pytest does NOT inject fixtures into parameters with default values
    (this module's ``sdk=None`` pattern is direct-run compatible for that
    reason), so the pin must not depend on the monkeypatch fixture — it
    works under pytest AND the module's ``python3 tests/test_tortoise_search.py``
    direct-run path."""
    from tortoise.embeddings import EmbeddingModel
    orig = EmbeddingModel.get
    EmbeddingModel.get = staticmethod(lambda load_timeout=None: None)
    return orig


def _restore_embedder_get(orig) -> None:
    """Restore EmbeddingModel.get after a manual sparse-leg pin."""
    if orig is not None:
        from tortoise.embeddings import EmbeddingModel
        EmbeddingModel.get = orig


def test_sdk_fts_query_env_floor_raises_pool(sdk=None):
    """TORTOISE_POOL_FLOOR env sets the per-strategy candidate floor;
    returned list length is unchanged (#1348)."""
    if sdk is None:
        sdk = _new_sdk()
    for i in range(20):
        sdk._create_point("statement", f"quantum topic number {i}")
    try:
        os.environ["TORTOISE_POOL_FLOOR"] = "80"
        results = sdk._tortoise_fts_query("quantum", limit=5)
        assert len(results) == 5
        # Garbage env value falls back to the product's baked floor (120,
        # #1947/G2) — the returned list is still the caller's limit.
        os.environ["TORTOISE_POOL_FLOOR"] = "not-a-number"
        results = sdk._tortoise_fts_query("quantum", limit=5)
        assert len(results) == 5
    finally:
        _env_clear_floor()


def test_sdk_fts_query_no_env_default_is_baked_120(sdk=None):
    """#1947 (audit G2): the PRODUCT owns the pool-depth number — with
    TORTOISE_POOL_FLOOR unset, the candidate window (str_limit) is
    max(limit*2, 120), the baked floor (the historical "no baked default"
    semantics — limit*2 — were inverted into the product by
    fix/invert-retrieval-to-product). The RETURNED list is still the
    caller's limit; pool_size below limit*2 is an EXACT override (lowers).

    R3 (#1542) Task 5: pinned to the SPARSE leg (see
    test_sdk_fts_query_pool_size_exact_override — RRF union vs pool_size)."""
    if sdk is None:
        sdk = _new_sdk()
    _orig = _pin_sparse_leg()
    try:
        _env_clear_floor()
        for i in range(20):
            sdk._create_point("statement", f"quantum topic number {i}")
        # No env → baked floor 120 candidate window (limit*2 = 10 at
        # limit=5 is below it); the returned list is still the caller's limit.
        results = sdk._tortoise_fts_query("quantum", limit=5)
        assert len(results) == 5
        # pool_size exact override below limit*2 LOWERS the pool (exact, not floor)
        # → at most 4 results from a 4-item pool.
        results = sdk._tortoise_fts_query("quantum", limit=5, pool_size=4)
        assert len(results) == 4
    finally:
        _restore_embedder_get(_orig)


def test_sdk_fts_query_baked_floor_candidate_window(sdk=None):
    """#1947 (audit G2): the baked floor 120 raises the candidate window
    (str_limit) to max(limit*2, 120) — at the hosted/MCP default limit=10
    the fusion window is 120 candidates, not the historical 20. The floor
    is the product's ``tortoise.retrieval.DEFAULT_POOL_SIZE``; the env
    override (TORTOISE_POOL_FLOOR) still raises it, and pool_size remains
    an exact override. The returned list is always the caller's limit
    (measured via the captured degradation_chain limit)."""
    if sdk is None:
        sdk = _new_sdk()
    from tortoise import search_engine
    captured: dict[str, int] = {}
    orig = search_engine.degradation_chain

    def _fake(graph, query, struct_kind, query_vec, strategies, *, limit=None,
              **kw):
        captured["limit"] = limit
        # ⛔ ``{}``, not ``[]``: ``degradation_chain`` returns
        # ``dict[str, list[tuple[str, float]]]`` and the caller reads it as a
        # dict (``raw_results.values()`` for the #8447 per-leg window). A
        # list-typed double models a return the real function cannot produce,
        # so it only ever exercised the pre-#8447 "falsy ⇒ return early" path
        # and turned the marker's per-leg read into an AttributeError (#10500
        # CI: `'list' object has no attribute 'values'`). An empty DICT is the
        # falsy value that means what this test wants: no leg produced rows.
        return {}

    search_engine.degradation_chain = _fake
    try:
        _env_clear_floor()
        # unset env → baked floor 120: max(limit*2, 120)
        sdk._tortoise_fts_query("quantum", limit=10)
        assert captured["limit"] == 120
        sdk._tortoise_fts_query("quantum", limit=50)
        assert captured["limit"] == 120
        # limit*2 above the floor wins
        sdk._tortoise_fts_query("quantum", limit=100)
        assert captured["limit"] == 200
        # env override still raises (and can exceed the baked floor)
        os.environ["TORTOISE_POOL_FLOOR"] = "300"
        sdk._tortoise_fts_query("quantum", limit=10)
        assert captured["limit"] == 300
        # pool_size remains an EXACT override (lowers below the floor)
        sdk._tortoise_fts_query("quantum", limit=10, pool_size=4)
        assert captured["limit"] == 4
    finally:
        search_engine.degradation_chain = orig
        _env_clear_floor()


def test_sdk_fts_query_full_scan_exempts_floor(sdk=None):
    """Full-scan mode (query=None, kind set) must NOT have its retrieval pool
    floored/truncated by the #1348 candidate floor — completeness (#7811)
    wins; the RETURNED list is still bounded by the caller's `limit`."""
    if sdk is None:
        sdk = _new_sdk()
    sdk._create_point("statement", "quantum alpha")
    sdk._create_point("statement", "quantum beta")
    sdk._create_point("statement", "quantum gamma")
    try:
        os.environ["TORTOISE_POOL_FLOOR"] = "1"
        # limit=2 returned list is 2 (caller's limit wins), NOT capped by the
        # floor=1 (which would return 1 if the floor truncated the pool) and NOT
        # 100000 — the returned list respects the caller's limit.
        results = sdk._tortoise_fts_query(kind="statement", limit=2)
        assert len(results) == 2
        # The floor never reduces the retrieval pool: limit=5 still returns 3
        # (all points) even with a floor of 1 — full-scan pool is exempt.
        results = sdk._tortoise_fts_query(kind="statement", limit=5)
        assert len(results) == 3
    finally:
        _env_clear_floor()


def test_sdk_fts_query_min_confidence(sdk=None):
    if sdk is None:
        sdk = _new_sdk()
    with pytest.raises(ValueError, match="min_confidence"):
        sdk._tortoise_fts_query("test", min_confidence=-0.1)
    with pytest.raises(ValueError, match="min_confidence"):
        sdk._tortoise_fts_query("test", min_confidence=1.1)


def test_sdk_fts_query_invalid_order_by(sdk=None):
    if sdk is None:
        sdk = _new_sdk()
    with pytest.raises(ValueError, match="order_by"):
        sdk._tortoise_fts_query("test", order_by="invalid")


def test_sdk_fts_query_full_scan(sdk=None):
    if sdk is None:
        sdk = _new_sdk()
    sdk._create_point("statement", "point a")
    sdk._create_point("statement", "point b")
    sdk._create_point("hypothesis", "point c")

    results = sdk._tortoise_fts_query(kind="statement")
    assert len(results) >= 2
    # Full-scan returns all of the kind, match_source should be structural
    if results:
        assert results[0]["match_source"] == "structural"


def test_sdk_fts_query_vector_scores_populated():
    """#160: Verify scores.vector is populated when vector participates.

    Uses a mock degradation_chain that returns vector results, then
    verifies the SDK correctly populates scores.vector on SearchResult.
    This is the O/I/T vector indicator — if scores.vector is None when
    vector participated, the indicator can't verify fusion.
    """
    from unittest import mock  # noqa: I001
    from tortoise.search_engine import SearchResult, SearchScores  # noqa: F401

    sdk = _new_sdk()
    pid = sdk._create_point("statement", "quantum physics research")["id"]

    # Mock degradation_chain to return vector + FTS fusion
    mock_raw = {
        "fts": [("other", 0.85)],
        "vector": [(pid, 0.92), ("other", 0.78)],
    }

    with mock.patch(
        "tortoise.search_engine.degradation_chain", return_value=mock_raw
    ):
        results = sdk._tortoise_fts_query("quantum")

    assert len(results) >= 1, f"Expected at least 1 result, got {len(results)}"
    pid_result = next((r for r in results if r["id"] == pid), None)
    assert pid_result is not None, f"Point {pid} not found in results"

    # O/I/T Indicator 3: verify scores.vector is populated
    scores = pid_result.get("scores", {})
    assert scores.get("vector") is not None, (
        f"scores.vector should be populated when vector participates, "
        f"got scores={scores}"
    )
    # RRF fusion should produce match_source="rrf"
    assert pid_result["match_source"] == "rrf", (
        f"Expected match_source='rrf' for FTS+vector fusion, "
        f"got {pid_result['match_source']}"
    )


def test_new_sdk_trees_are_reclaimed():
    """#4096: `_new_sdk()` registers its tree, and the reclaimer removes it +
    empties the registry. Drives the fixture's own generator the way pytest does
    (setup, then teardown) so it is deterministic and fails if `_new_sdk`
    stops registering or `_reclaim_registered_sdks` stops reclaiming."""
    sdk = _new_sdk()
    tree = os.path.dirname(sdk._db_path)
    assert os.path.isdir(tree), "_new_sdk did not create its tree"
    assert sdk in _NEW_SDKS, "_new_sdk did not register its SDK for reclamation"
    gen = _reclaim_search_trees.__wrapped__()
    next(gen)  # fixture setup
    with pytest.raises(StopIteration):
        next(gen)  # fixture teardown
    assert not os.path.exists(tree), f"_new_sdk tree left behind: {tree}"
    assert _NEW_SDKS == []


# ── runner ───────────────────────────────────────────────────────────

def _run_all():
    try:
        for name, fn in sorted(globals().items()):
            if name.startswith("test_") and callable(fn):
                fn()
    finally:
        # #4096: the direct-run entrypoint executes no pytest fixtures, so drain
        # here too — otherwise a direct run leaks its trees and pins the
        # SDKs/servers alive until interpreter exit.
        _reclaim_registered_sdks()
    print("\nall tortoise_search tests passed")


if __name__ == "__main__":
    _run_all()
