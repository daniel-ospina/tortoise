"""Unit tests for search_engine failure paths and error handling.

Covers:
- fallback_tfidf: empty/malformed points, graceful degradation
- degradation_chain: parallel strategy execution, partial failure, timeout
- run_vector_query: HNSW fallback, embedded vs Docker, index not found
- run_fts_query: graph errors, index-not-found
- run_structural_query: scoring, error paths
"""
from __future__ import annotations

import logging
import os
import sys
import time
import unittest.mock as mock
from typing import ClassVar

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: I001
from tests import _live_utils
from tortoise.live import EPISTEMIC_LABELS  # #6976: the per-label anchor sweep
from tortoise.search_engine import (
    fallback_tfidf,
    degradation_chain,
    filter_by_relationship,
    filter_by_traversal_predicate,
    get_relationships,
    run_fts_query,
    run_vector_query,
    run_structural_query,
    expand_structural_hops,
    reset_circuit_breakers,
    _breaker,
    _breaker_allow,
    MECHANISM_INDEX,
    MECHANISM_PGVECTOR,
    MECHANISM_SCAN_FALLBACK,
    VECTOR_MECHANISM_KEY,
    VECTOR_SHORTFALL_KEY,
    declared_degraded_read,
    require_hybrid_read,
)


@pytest.fixture(autouse=True)
def _reset_breakers():
    """Circuit-breaker state is module-level — isolate every test from it.

    A test that triggers failures (slow query, DB exception) counts toward
    tripping the per-strategy breaker; without a reset, later tests in the
    same module would silently short-circuit.
    """
    reset_circuit_breakers()
    yield
    reset_circuit_breakers()


# ── FalkorDB availability check (#174) ─────────────────────────────────────
# The #125 document-FTS tests below need a LIVE FalkorDB server: FTS indexes
# are version-gated (>= 4.x) and are not supported by the embedded FalkorDBLite
# backend, so graceful skip is the right semantic instead of an embedded swap.
# Probe the env URI and common local defaults once at import time; when no
# server is reachable the tests skip so the documented no-Docker command
# `python3 -m pytest tests/` passes (AGENTS.md: FalkorDBLite embedded, no
# Docker needed). Mirrors tests/test_integration_search.py's probe pattern,
# but records the working URI in _WORKING_URI instead of mutating
# os.environ, so other test files in the same session are unaffected.
FALKORDB_AVAILABLE = False
_WORKING_URI: str | None = None


def _probe_falkordb(candidates: list[str | None]) -> tuple[bool, str | None]:
    """Probe candidate URIs for a live FalkorDB, returning (available, uri).

    #196: if an env-specified URI is unreachable, stop probing — do NOT
    fall through to localhost defaults (which could be an unrelated DB).
    """
    _env_uri = os.environ.get("TORTOISE_DB_URI")
    for _uri in candidates:
        if not _uri:
            continue
        _proj = None
        # ⛔ A rename or typo in a seam this probe touches must NOT be read as
        #   "storage unavailable": that is exactly how #13899's retirement hid for
        #   a whole wave — the probe's own `except Exception` turned an AttributeError
        #   into a SKIP locally and a hard refusal in CI (#14114 class 2, #14125).
        #   `AttributeError`/`NameError`/`TypeError`/`ImportError` are PROGRAMMING errors and are
        #   re-raised; only genuine transport/driver failures fall through.
        try:
            from tortoise.projection import FalkorProjection
            _proj = FalkorProjection.from_uri(_uri)
            _proj.g.query("RETURN 1")
            return True, _uri
        except (AttributeError, NameError, TypeError, ImportError):
            raise
        except Exception:
            if _uri == _env_uri and _uri:
                # env-specified DB unreachable — don't fall through to localhost (#196)
                break
            continue
        finally:
            if _proj is not None:
                try:  # noqa: SIM105
                    _proj.close()
                except Exception:
                    pass
    return False, None


_uri_candidates = [
    os.environ.get("TORTOISE_DB_URI"),
    _live_utils.docker_uri("tortoise_test_fts125"),
    _live_utils.legacy_uri("tortoise_test_fts125"),
]
FALKORDB_AVAILABLE, _WORKING_URI = _probe_falkordb(_uri_candidates)


def _current_uri() -> str:
    """R4 (#221): resolve the URI at CALL time.

    Prefers the live TORTOISE_DB_URI (which the conftest per-test fixture
    recomposes to a unique per-test graph) so these integration tests get
    per-test isolation. Falls back to the module-probe _WORKING_URI only if
    the env var is unset.
    """
    return os.environ.get("TORTOISE_DB_URI") or (_WORKING_URI or _live_utils.docker_uri(
        "tortoise_test_fts125", password=None))


# ── Mock helpers ────────────────────────────────────────────────────────────

class MockResultSet:
    """Simulates FalkorDB query result with a .result_set attribute."""

    def __init__(self, result_set: list):
        self.result_set = result_set


class SimpleMockGraph:
    """Graph that returns a fixed result_set, or raises on query()."""

    def __init__(self, result_set=None, raise_on_query=None):
        self._result_set = result_set or []
        self._raise_on_query = raise_on_query
        self.query_calls: list[tuple[str, dict, dict]] = []

    def query(self, cypher, params=None, timeout=None):
        self.query_calls.append((cypher, params or {}, {"timeout": timeout}))
        if self._raise_on_query:
            raise self._raise_on_query
        return MockResultSet(self._result_set)


class MultiCallGraph:
    """Graph returning different results per call — for testing fallback chains.

    call_responses: list of (result_set, exception_or_None) tuples.
    After exhausting planned responses, returns empty.
    """

    def __init__(self, call_responses: list):
        self._responses = call_responses
        self._index = 0
        self.query_calls: list[tuple[str, dict, dict]] = []

    def query(self, cypher, params=None, timeout=None):
        self.query_calls.append((cypher, params or {}, {"timeout": timeout}))
        if self._index >= len(self._responses):
            return MockResultSet([])
        result_set, exc = self._responses[self._index]
        self._index += 1
        if exc:
            raise exc
        return MockResultSet(result_set or [])


class StrategyControlledGraph:
    """Graph that returns different results based on the Cypher query content.

    cypher_map: dict of substring → (result_set, exception_or_None).
    First matching substring wins.
    """

    def __init__(self, cypher_map: dict[str, tuple] = None):  # noqa: RUF013
        self._map = cypher_map or {}
        self.query_calls: list[tuple[str, dict, dict]] = []

    def query(self, cypher, params=None, timeout=None):
        self.query_calls.append((cypher, params or {}, {"timeout": timeout}))
        for pattern, (result_set, exc) in self._map.items():
            if pattern in cypher:
                if exc:
                    raise exc
                return MockResultSet(result_set or [])
        # Default: empty
        return MockResultSet([])


# ── _probe_falkordb unit tests (#196) ───────────────────────────────────────


class TestProbeFalkordb:
    """Unit tests for _probe_falkordb — the FalkorDB availability probe.

    #196: verifies that when TORTOISE_DB_URI is explicitly set but the
    connection fails, the probe stops and does NOT fall through to
    localhost defaults (preventing tests from mutating an unrelated DB).
    """

    def test_env_uri_reachable_returns_true(self, monkeypatch):
        """#196: when TORTOISE_DB_URI is set and reachable, return (True, uri)."""
        import tortoise.projection as _tp
        original_from_uri = _tp.FalkorProjection.from_uri

        good_uri = "docker://:falkordb@test-host:6379/tortoise_test"
        monkeypatch.setenv("TORTOISE_DB_URI", good_uri)

        # Mock from_uri to simulate a working connection
        class _FakeProj:
            class g:
                @staticmethod
                def query(_cypher, **_kw):
                    return None  # RETURN 1 succeeds

            @staticmethod
            def close():
                pass

        _tp.FalkorProjection.from_uri = staticmethod(lambda uri: _FakeProj())
        try:
            candidates = [
                os.environ.get("TORTOISE_DB_URI"),
                _live_utils.docker_uri("tortoise_test_fts125"),
                _live_utils.legacy_uri("tortoise_test_fts125"),
            ]
            available, working_uri = _probe_falkordb(candidates)
            assert available is True
            assert working_uri == good_uri
        finally:
            _tp.FalkorProjection.from_uri = original_from_uri

    def test_env_uri_unset_falls_through_to_localhost(self, monkeypatch):
        """When TORTOISE_DB_URI is unset, localhost candidates are still probed.

        Existing behaviour preserved. Since localhost may not have FalkorDB,
        we just verify the probe doesn't crash and returns a bool.
        """
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        candidates = [
            None,  # os.environ.get returns None
            _live_utils.docker_uri("tortoise_test_fts125"),
            _live_utils.legacy_uri("tortoise_test_fts125"),
        ]
        available, working_uri = _probe_falkordb(candidates)
        # Either available (if a localhost FalkorDB is running) or not —
        # the key assertion is that we don't crash and return a proper tuple
        assert isinstance(available, bool)
        assert working_uri is None or isinstance(working_uri, str)

    def test_candidates_all_none_skips_gracefully(self):
        """All-None candidates → (False, None) without any connection attempt."""
        candidates = [None, None]
        available, working_uri = _probe_falkordb(candidates)
        assert available is False
        assert working_uri is None

    def test_env_uri_gate_matches_exact_uri_only(self, monkeypatch):
        """#196: the break guard only fires for the exact env URI, not localhost."""
        env_uri = "docker://:user@some-host:6380/tortoise_test"
        monkeypatch.setenv("TORTOISE_DB_URI", env_uri)

        import tortoise.projection as _tp
        original_from_uri = _tp.FalkorProjection.from_uri

        call_order: list[str] = []

        def _fake_from_uri(uri: str):
            call_order.append(uri)
            if uri == env_uri:
                raise ConnectionError("mock unreachable")
            # localhost URIs should NOT be called (break fires first)
            raise AssertionError(f"unexpected probe: {uri}")

        _tp.FalkorProjection.from_uri = _fake_from_uri
        try:
            candidates = [
                os.environ.get("TORTOISE_DB_URI"),
                _live_utils.docker_uri("tortoise_test_fts125"),
                _live_utils.legacy_uri("tortoise_test_fts125"),
            ]
            available, working_uri = _probe_falkordb(candidates)
            assert available is False
            assert working_uri is None
            # Only the env URI was attempted — localhost was never touched
            assert call_order == [env_uri]
        finally:
            _tp.FalkorProjection.from_uri = original_from_uri


# ── fallback_tfidf ──────────────────────────────────────────────────────────

class TestFallbackTfidf:
    """fallback_tfidf — last-resort in-memory TF-IDF fallback."""

    def test_empty_points_returns_empty(self):
        """Empty points list → [] (search_points also returns [])."""
        result = fallback_tfidf("query", [])
        assert result == []

    def test_points_missing_id_key(self):
        """Points without 'id' → graceful [].

        Points missing 'id' are filtered from meta dict (p.get("id") is
        falsy), but still in the list passed to search_points(), which
        does p["id"] and raises KeyError. fallback_tfidf catches → [].
        """
        points = [
            {"content": "point with no id", "pointKind": "statement", "context": "ctx"},
        ]
        result = fallback_tfidf("query", points)
        assert result == []

    def test_normal_search_returns_search_result_dicts(self):
        """Mock search_points → valid SearchResult.to_dict() output."""
        mock_results = [
            {"id": "p1", "content": "alpha", "similarity": 0.9, "snippet": "alpha"},
            {"id": "p2", "content": "beta", "similarity": 0.7, "snippet": "beta"},
        ]
        points = [
            {"id": "p1", "content": "alpha", "pointKind": "statement", "context": "ctx"},
            {"id": "p2", "content": "beta", "pointKind": "question", "context": None},
        ]
        # search_points is imported locally inside fallback_tfidf from tortoise.embeddings
        with mock.patch("tortoise.embeddings.search_points", return_value=mock_results):
            result = fallback_tfidf("test query", points, limit=2)

        assert len(result) == 2
        assert result[0]["id"] == "p1"
        assert result[0]["content"] == "alpha"
        assert result[0]["match_source"] == "tfidf"
        assert result[0]["scores"]["rrf"] == 0.9
        # #16914: the TF-IDF score is the lexical arm score and is exposed
        # consistently on the hit (it also carries min_scores.fts semantics).
        assert result[0]["scores"]["fts"] == 0.9
        assert result[1]["id"] == "p2"
        assert "context" not in result[1]  # context field removed (#49)
        assert result[1]["point_kind"] == "question"

    def test_search_points_raises_returns_empty(self):
        """search_points throws → fallback_tfidf catches and returns []."""
        points = [{"id": "p1", "content": "test", "pointKind": "statement"}]
        with mock.patch(
            "tortoise.embeddings.search_points",
            side_effect=RuntimeError("TF-IDF engine failure"),
        ):
            result = fallback_tfidf("query", points)
        assert result == []

    def test_point_kind_missing_in_meta_falls_back_to_empty_string(self):
        """When meta dict entry has no pointKind key → ''."""
        mock_results = [
            {"id": "p1", "content": "test", "similarity": 0.5, "snippet": "test"},
        ]
        points = [{"id": "p1", "content": "test"}]  # no pointKind
        with mock.patch("tortoise.embeddings.search_points", return_value=mock_results):
            result = fallback_tfidf("query", points)
        assert len(result) == 1
        assert result[0]["point_kind"] == ""

    def test_limit_is_passed_through(self):
        """limit param reaches search_points call."""
        points = [{"id": f"p{i}", "content": f"c{i}", "pointKind": "stmt"} for i in range(10)]
        mock_results = [{"id": "p0", "content": "c0", "similarity": 0.5, "snippet": "c0"}]
        with mock.patch("tortoise.embeddings.search_points", return_value=mock_results) as sp:
            fallback_tfidf("query", points, limit=3)
            sp.assert_called_once_with("query", points, threshold=0.0, limit=3,
                                       force_sparse=False)

    def test_heavy_imports_are_serialized(self, monkeypatch):
        """#5718: the sparse sklearn import and the embedder's torch import
        cannot overlap.

        scipy's array-API dispatch peeks ``sys.modules['torch']`` and then does
        an UNGUARDED ``getattr(mod, 'Tensor')``, so a torch that is mid-import
        in another thread breaks a *cold* sklearn import with
        ``AttributeError: partially initialized module 'torch' ...`` — which
        ``fallback_tfidf`` then swallows, returning no hits. Both heavy imports
        take the one lock in ``tortoise.heavy_imports``; this pins that the
        sparse side AND the load side actually do, which is what closes the
        race. The lock itself has a single home in that leaf module; the two
        helpers ``embeddings`` itself calls stay importable from ``embeddings``,
        and the cross-encoder helper is taken from the leaf.
        """
        import sys as _sys
        import threading as _threading
        import types as _types

        from tortoise import embeddings as _emb
        from tortoise import heavy_imports as _hi

        acquired: list[str] = []

        class _SpyLock:
            def __enter__(self):
                acquired.append(_threading.current_thread().name)
                return self

            def __exit__(self, *exc):
                return False

        # Keep the load-side call fast and deterministic — only the LOCK
        # behaviour is pinned here, not the import itself.
        fake_st = _types.ModuleType("sentence_transformers")
        fake_st.SentenceTransformer = object
        fake_st.CrossEncoder = object
        monkeypatch.setitem(_sys.modules, "sentence_transformers", fake_st)
        # Patch the LOCK AT ITS ONE HOME (the leaf module): the helpers read
        # ``heavy_imports._HEAVY_IMPORT_LOCK`` at call time.
        monkeypatch.setattr(_hi, "_HEAVY_IMPORT_LOCK", _SpyLock())

        assert _emb.import_tfidf_vectorizer() is not None
        assert _emb.import_sentence_transformer() is fake_st.SentenceTransformer
        assert _hi.import_cross_encoder() is fake_st.CrossEncoder

        assert acquired == [_threading.current_thread().name] * 3, (
            "a heavy import ran outside the shared heavy-import lock — the "
            "cold-sklearn vs mid-import-torch race is open again"
        )


# ── degradation_chain ───────────────────────────────────────────────────────

class TestDegradationChain:
    """degradation_chain — parallel strategies, graceful partial failure.

    Uses StrategyControlledGraph to control what each strategy sees
    from graph.query(), avoiding nondeterministic thread-completion
    ordering issues.
    """

    STRATEGIES_ALL = {"fts": True, "vector": True, "structural": True}  # noqa: RUF012
    QUERY_VEC = [0.1] * 384

    def test_one_strategy_succeeds_others_return_empty(self):
        """FTS returns results, vector + structural return [] → partial dict."""
        # brute-force vector uses vec.euclideanDistance in Cypher
        graph = StrategyControlledGraph({
            "fulltext": (          [("f1", 0.9)], None),
            "euclideanDistance": ( [], None),
            "pointKind": (         [], None),
        })

        result = degradation_chain(
            graph, query="test", kind=None, query_vec=self.QUERY_VEC, strategies=self.STRATEGIES_ALL,
            entity_type="point", limit=20, is_embedded=True,
        )

        # Only FTS produced non-empty results
        assert "fts" in result
        assert result["fts"] == [("f1", 0.9)]
        assert "vector" not in result
        assert "structural" not in result

    def test_all_strategies_fail_returns_empty_dict(self):
        """Every strategy's graph.query raises → {}."""
        graph = StrategyControlledGraph({
            "fulltext": (          None, Exception("FTS index unavailable")),
            "euclideanDistance": ( None, Exception("Vector index not found")),
            "pointKind": (         None, Exception("Structural down")),
        })

        result = degradation_chain(
            graph, query="test", kind=None, query_vec=self.QUERY_VEC, strategies=self.STRATEGIES_ALL,
        )

        assert result == {}

    def test_mixed_success_fts_and_vector(self):
        """FTS + vector return results, structural returns [] → 2 entries."""
        # brute-force vector query uses vec.euclideanDistance in the Cypher
        graph = StrategyControlledGraph({
            "fulltext": (        [("f1", 0.9)], None),
            "euclideanDistance": ([("v1", 0.8)], None),
            "pointKind": (       [], None),
        })

        result = degradation_chain(
            graph, query="test", kind=None, query_vec=self.QUERY_VEC, strategies=self.STRATEGIES_ALL,
        )

        assert "fts" in result
        assert "vector" in result
        assert "structural" not in result
        assert len(result) == 2

    def test_strategy_disabled_not_called(self):
        """Disabled strategies are skipped entirely."""
        graph = StrategyControlledGraph({
            "pointKind": ([("s1", )], None),
        })
        only_struct = {"fts": False, "vector": False, "structural": True}

        result = degradation_chain(
            graph, query="test", kind="stmt", query_vec=None, strategies=only_struct,
        )

        # kind="stmt" → score=1.0 (exact kind match)
        assert result == {"structural": [("s1", 1.0)]}
        # Verify only structural was queried
        assert len(graph.query_calls) == 1
        assert "pointKind" in graph.query_calls[0][0]

    def test_no_query_skips_fts(self):
        """query=None → FTS not submitted even if enabled."""
        # brute-force vector uses vec.euclideanDistance in Cypher
        graph = StrategyControlledGraph({
            "euclideanDistance": ([("v1", 0.5)], None),
            "pointKind": (       [], None),
        })
        strategies = {"fts": True, "vector": True, "structural": True}

        result = degradation_chain(
            graph, query=None, kind=None, query_vec=self.QUERY_VEC, strategies=strategies,
        )

        assert "vector" in result
        assert "fts" not in result
        # No fulltext call issued
        for cypher, _params, _kw in graph.query_calls:
            assert "fulltext" not in cypher

    def test_no_vector_query_vec_skips_vector(self):
        """query_vec is None → vector not submitted even if enabled."""
        graph = StrategyControlledGraph({
            "fulltext": (  [("f1", 0.9)], None),
            "pointKind": ( [], None),
        })
        strategies = {"fts": True, "vector": True, "structural": True}

        result = degradation_chain(
            graph, query="test", kind=None, query_vec=None, strategies=strategies,
        )

        assert "fts" in result
        assert "vector" not in result

    def test_vector_only_strategy_sets_vector_in_raw_results(self):
        """#160: When only vector strategy succeeds, 'vector' key is in raw_results.

        The O/I/T vector indicator checks scores.vector is not None. This test
        verifies the degradation_chain correctly returns the 'vector' key, which
        the SDK then uses to populate scores.vector in SearchResult.
        """
        graph = StrategyControlledGraph({
            "euclideanDistance": ([("v1", 0.85), ("v2", 0.72)], None),
        })
        strategies = {"fts": False, "vector": True, "structural": False}

        result = degradation_chain(
            graph, query="test", kind=None, query_vec=self.QUERY_VEC,
            strategies=strategies,
        )

        assert "vector" in result, (
            "vector key must be in raw_results so scores.vector is populated"
        )
        assert len(result["vector"]) == 2
        assert result["vector"][0][0] == "v1"

    def test_vector_fts_fusion_both_keys_present(self):
        """#160: RRF fusion with FTS+vector → both 'fts' and 'vector' keys
        present in raw_results. The SDK uses these to populate both
        scores.fts and scores.vector on each SearchResult.
        """
        graph = StrategyControlledGraph({
            "fulltext": (        [("f1", 0.9)], None),
            "euclideanDistance": ([("v1", 0.8)], None),
            "pointKind": (       [], None),
        })
        strategies = {"fts": True, "vector": True, "structural": True}

        result = degradation_chain(
            graph, query="test", kind=None, query_vec=self.QUERY_VEC,
            strategies=strategies,
        )

        assert "fts" in result
        assert "vector" in result
        # RRF fusion needs both strategies to produce match_source="rrf"
        # with scores.vector populated per-point.


# ── run_vector_query ────────────────────────────────────────────────────────

class QueryNodesSim:
    """A `db.idx.vector.queryNodes` double with the ONE behaviour that matters (#13911).

    The engine picks its `$limit` candidate rows FIRST (nearest first) and the read's
    own `#689` predicate is applied to that WINDOW afterwards — so a terminal row
    inside the window shrinks the post-filter answer below `k`. That is the defect
    `#13911` is about, and a double that hands back a fixed row list cannot express it
    (it cannot answer differently for `$limit=10` and `$limit=20`).

    ``cohort`` is ``[(pid, distance, is_terminal)]`` ordered nearest-first.
    ``widen_from`` models the read's budget: an attempt at a WIDER window than this
    raises, exactly as ``remaining_read_ms`` flooring at 1 ms makes a near-deadline
    attempt raise on a real store — the shape that ABANDONS the widening with an
    answer in hand. ``None`` = unlimited.

    The `_window` column is what the engine yielded BEFORE the predicate, which is
    what lets the leg tell "the filter ate two" from "the cohort holds eight".
    """

    def __init__(self, cohort: list, *, widen_from: int | None = None):
        self.cohort = cohort
        self.widen_from = widen_from
        self.calls: list[str] = []

    #: The `#4199` dense-scope probe's answer: nodes in scope, NONE of them embedded.
    #: A hollow scope, which must clear any shortfall the leg measured.
    HOLLOW_SCOPE_TOTAL = 2

    def query(self, cypher, params=None, timeout=None):
        self.calls.append(cypher)
        if "count(n.embedding)" in cypher:
            return MockResultSet([[self.HOLLOW_SCOPE_TOTAL, 0]])
        k = int((params or {}).get("limit") or 0)
        if self.widen_from is not None and k > self.widen_from:
            raise RuntimeError(
                "connection reset by peer (models remaining_read_ms flooring at 1 ms)")
        window = self.cohort[:k]
        # ⛔ THE PREDICATE IS PART OF THE STATEMENT in the real leg (it rides between
        # YIELD and RETURN), so the double applies it only where the statement carries
        # the STATUS exclusion it models. It must not key on a bare `WHERE`: the
        # `_index_yields_any_node` probe carries the #16965 publishable-label filter
        # (a `WHERE` that says nothing about this cohort's `_terminal` rows) and is
        # still an unfiltered k=1 read of the cohort's status.
        filtered = "node.status" in cypher
        survivors = [row for row in window if not (filtered and row[2])]
        return MockResultSet([
            [pid, distance, "2026-01-01T00:00:00", len(window)]
            for pid, distance, _terminal in survivors
        ])


class TestRunVectorQuery:
    """run_vector_query — HNSW index-accelerated vs brute-force paths."""

    QUERY_VEC = [0.1] * 384

    # ── Empty input ──────────────────────────────────────────────────

    def test_empty_query_vec_returns_empty(self):
        """Empty query_vec → [] — early return before any DB call."""
        graph = SimpleMockGraph()
        result = run_vector_query(graph, [])
        assert result == []
        assert graph.query_calls == []

    # ── Embedded mode (brute-force) ──────────────────────────────────

    def test_embedded_mode_uses_brute_force(self):
        """is_embedded=True → skips HNSW, goes straight to brute-force.

        Brute-force returns rows as (id, score) — 2-element tuples.
        """
        graph = SimpleMockGraph(result_set=[("a", 0.9), ("b", 0.7)])

        result = run_vector_query(graph, self.QUERY_VEC, limit=10, is_embedded=True)

        assert len(result) == 2
        assert result[0] == ("a", 0.9)
        assert result[1] == ("b", 0.7)
        cypher = graph.query_calls[0][0]
        assert "vec.euclideanDistance" in cypher
        assert "CALL db.idx.vector.queryNodes" not in cypher

    def test_embedded_mode_empty_db_returns_empty(self):
        """Brute-force with no matching embeddings → []."""
        graph = SimpleMockGraph(result_set=[])

        result = run_vector_query(graph, self.QUERY_VEC, limit=10, is_embedded=True)

        assert result == []

    # ── Docker mode (HNSW) ───────────────────────────────────────────

    def test_docker_mode_uses_hnsw_index(self):
        """is_embedded=False → tries HNSW. HNSW returns just IDs, scores computed."""
        graph = SimpleMockGraph(result_set=[("a",), ("b",)])

        result = run_vector_query(graph, self.QUERY_VEC, limit=10, is_embedded=False)

        assert len(result) == 2
        cypher = graph.query_calls[0][0]
        assert "CALL db.idx.vector.queryNodes" in cypher
        assert "vec.euclideanDistance" not in cypher

    def test_docker_mode_index_not_found_falls_back_to_brute_force(self):
        """HNSW fails 'index not found' → brute-force fallback succeeds."""
        graph = MultiCallGraph([
            (None, Exception("vector index not found")),   # HNSW fails
            ([("a", 0.9), ("b", 0.7)], None),              # brute-force succeeds
        ])

        result = run_vector_query(graph, self.QUERY_VEC, limit=10, is_embedded=False)

        assert len(result) == 2
        assert result[0][0] == "a"
        assert len(graph.query_calls) == 2
        assert "CALL db.idx.vector.queryNodes" in graph.query_calls[0][0]
        assert "vec.euclideanDistance" in graph.query_calls[1][0]

    # ── #13911: the caller's `k` is not the engine's window ──────────

    @staticmethod
    def _windowed(rows: int, window: int, prefix: str = "w") -> list:
        """`rows` survivors, each carrying the engine's PRE-predicate window as row[3].

        The 4th column is what `_window_size` reads; a row shape WITHOUT it is the
        pre-#13911 shape, and the leg must not widen on it (`None` is not `0`).
        """
        return [[f"{prefix}{i}", 0.01 * i, "2026-01-01T00:00:00", window]
                for i in range(rows)]

    def test_the_index_window_widens_only_when_the_engine_filled_it(self):
        """#13911: a FULL window widens; a short one IS the cohort; a failed widen keeps the rows.

        `$limit` in `_sig_cypher` is a CANDIDATE WINDOW, not the caller's `k`: the
        status / `documentKind` predicate lands AFTER the engine picked its rows, so
        a window sized `k` answers fewer than `k` and used to record
        `mechanism=index, reason=ok` (measured on v4.20.6: `k=10` over a 54-row
        cohort with two terminal neighbours answered 8, while the scan leg for the
        SAME query answered 10).

        Each arm is the discriminator for one revert: the loop deleted (arm 1
        returns 8 and never makes a second call), the condition loosened to
        `_window <= _fetch` or `>=` (arms 1 and 2 stop telling a full window from a
        short one), and the widened attempt's failure left unguarded (arm 3
        unwinds into the branch's `except`, discards the proved window and pays a
        full label scan), the `out[:limit]` truncation removed (arm 4 returns 20
        rows for a caller who asked for 10), and an EMPTY widened answer assigned
        over the proved window instead of keeping it (arm 5 returns 0 rows).
        """
        # ARM 1 — the window was FULL (10 of 10) and 8 survived the predicate: the
        # engine PROVED there are rows behind it, so widen to 20; stop once the
        # caller's `k` is filled.
        graph = MultiCallGraph([
            (self._windowed(8, 10), None),
            (self._windowed(10, 20), None),
        ])
        out = run_vector_query(graph, self.QUERY_VEC, limit=10, is_embedded=False)
        assert [p for p, _s in out] == [f"w{i}" for i in range(10)], (
            "the leg kept the short window instead of widening: a full window "
            f"proves rows sit behind it (got {[p for p, _s in out]})")
        assert [c[1]["limit"] for c in graph.query_calls] == [10, 20], (
            "expected one wider window after the full one, got "
            f"{[c[1]['limit'] for c in graph.query_calls]} — a wider window "
            "REPLACES the narrower one and never appends to it")

        # ARM 2 — the window was SHORT (3 of the 10 asked): the engine could not
        # fill it, so those 3 ARE the cohort and another round trip buys nothing.
        graph = MultiCallGraph([(self._windowed(3, 3), None)])
        out = run_vector_query(graph, self.QUERY_VEC, limit=10, is_embedded=False)
        assert len(out) == 3 and len(graph.query_calls) == 1, (
            "a window the engine could not fill is the COHORT, not a shortfall — "
            f"no widening was due (got {len(out)} rows over "
            f"{len(graph.query_calls)} call(s))")

        # ARM 3 — the widened attempt FAILS (`remaining_read_ms` floors at 1 ms, so
        # this is reachable on a slow store): keep the window already proved, and
        # do NOT fall through to the label scan.
        graph = MultiCallGraph([
            (self._windowed(8, 10), None),
            (None, RuntimeError("connection reset by peer")),
        ])
        out = run_vector_query(graph, self.QUERY_VEC, limit=10, is_embedded=False)
        assert len(out) == 8 and len(graph.query_calls) == 2, (
            "a failed widened attempt must keep the rows the engine already "
            f"returned (got {len(out)} rows over {len(graph.query_calls)} call(s))")
        assert all("queryNodes" in c[0] for c in graph.query_calls), (
            "the failed widen fell through to the brute-force SCAN instead of "
            "returning the window in hand")

        # ARM 4 — the widened window OVER-FILLS (`_window == $limit` with 20
        # survivors for a caller who asked for 10): the sort below is by distance,
        # so truncating after it keeps the NEAREST ones. `#6214`'s tie case cannot
        # see this — it ties three rows at `limit=10`, so no window ever widens
        # there (review round 3 measured the truncation as UNPINNED: deleting it
        # red not one of 463 tests across nine files).
        graph = MultiCallGraph([
            (self._windowed(8, 10), None),
            (self._windowed(20, 20, prefix="v"), None),
        ])
        out = run_vector_query(graph, self.QUERY_VEC, limit=10, is_embedded=False)
        assert [p for p, _s in out] == [f"v{i}" for i in range(10)], (
            "a widened window that over-fills must be truncated to the caller's "
            f"`k`, keeping the nearest rows (got {[p for p, _s in out]})")

        # ARM 5 — the wider window answers NOTHING while the narrower one held
        # rows. Survivors are monotone in the window, so that cannot happen on a
        # healthy engine: it is an anomaly, never evidence the proved rows are
        # wrong. Assigning it over them handed the read to the zero-row path and
        # returned 0 where 8 answers were already in hand.
        graph = MultiCallGraph([
            (self._windowed(8, 10), None),
            (None, None),
        ])
        out = run_vector_query(graph, self.QUERY_VEC, limit=10, is_embedded=False)
        assert len(out) == 8, (
            "an EMPTY widened answer must keep the window already proved, not "
            f"hand the read to the zero-row path (got {len(out)} rows)")

    def test_the_abandoned_widen_DECLARES_the_shortfall(self):
        """#13911 M1 §4: a short answer the leg MEASURED is declared, not just counted.

        `count < k` alone cannot say WHY, and the pre-fix trace recorded
        `mechanism=index, reason=ok` over an 8-of-10 answer — the `#5090` Q2 class on
        the leg the vector move keeps as its fallback. The widening loop recovers the
        rows while it can; this pins what the leg SAYS when it cannot (the answer in
        hand is kept rather than handed to the scan, but the caller is told the answer
        is short, by how much, and how many rows the engine held behind it).

        ⛔ AND IT IS NOT `degraded` (`#4999`'s recorded decision): a partial answer
        still CONTRIBUTED semantic rows, so flipping `degraded` would make
        `require_hybrid_read` refuse a read that did fuse them and `classify_leg_trace`
        report `degraded` for a read that answered. Arms 1-2 assert the declaration
        leaves that dimension alone, and arms 3-4 assert the key is ABSENT where there
        is nothing to declare — a declaration that fires everywhere measures nothing.
        """
        # ARM 1 — the widened attempt RAISES: keep the 8 proved rows AND declare.
        trace: list[dict] = []
        graph = MultiCallGraph([
            (self._windowed(8, 10), None),
            (None, RuntimeError("connection reset by peer")),
        ])
        out = run_vector_query(graph, self.QUERY_VEC, limit=10, is_embedded=False,
                               leg_trace=trace)
        assert len(out) == 8, f"the proved window must be kept (got {len(out)} rows)"
        entry = [e for e in trace if e.get("leg") == "vector"][-1]
        assert entry.get(VECTOR_SHORTFALL_KEY) == {
            "asked": 10, "returned": 8, "window": 10, "cause": "widen_failed",
        }, f"expected a MEASURED shortfall, got {entry.get(VECTOR_SHORTFALL_KEY)!r}"
        assert entry["degraded"] is False, (
            "a partial answer is not a degraded leg (#4999): flipping `degraded` would "
            "make require_hybrid_read refuse a read that DID fuse rows")
        assert declared_degraded_read(trace) is None, (
            "the read must not be declared vector-unavailable over a short answer")
        assert require_hybrid_read(trace) == {"hybrid": True,
                                             "vector_leg_unavailable": False}

        # ARM 2 — the wider window answers NOTHING while the narrow one held rows: the
        # same abandonment, named as the anomaly it is.
        trace = []
        graph = MultiCallGraph([
            (self._windowed(8, 10), None),
            (None, None),
        ])
        run_vector_query(graph, self.QUERY_VEC, limit=10, is_embedded=False,
                         leg_trace=trace)
        entry = [e for e in trace if e.get("leg") == "vector"][-1]
        assert entry.get(VECTOR_SHORTFALL_KEY, {}).get("cause") == "widen_empty", (
            f"expected the empty-widen cause, got {entry.get(VECTOR_SHORTFALL_KEY)!r}")

        # ARM 3 — a window the engine could not fill IS the cohort: 3 rows is the true
        # answer, so declaring a shortfall here would send an operator to repair a
        # filter that is not eating anything.
        trace = []
        graph = MultiCallGraph([(self._windowed(3, 3), None)])
        run_vector_query(graph, self.QUERY_VEC, limit=10, is_embedded=False,
                         leg_trace=trace)
        entry = [e for e in trace if e.get("leg") == "vector"][-1]
        assert VECTOR_SHORTFALL_KEY not in entry, (
            "an exhausted cohort is not a shortfall — the short list IS the answer: "
            f"{entry}")

        # ARM 4 — the widening FILLED the caller's `k`: nothing is missing.
        trace = []
        graph = MultiCallGraph([
            (self._windowed(8, 10), None),
            (self._windowed(10, 20), None),
        ])
        out = run_vector_query(graph, self.QUERY_VEC, limit=10, is_embedded=False,
                               leg_trace=trace)
        assert len(out) == 10
        entry = [e for e in trace if e.get("leg") == "vector"][-1]
        assert VECTOR_SHORTFALL_KEY not in entry, (
            f"a filled `k` carries no shortfall: {entry}")

    @staticmethod
    def _sim_cohort(size: int, terminal: int, *, nearest: bool = False) -> list:
        """`size` rows, nearest first, `terminal` of them carrying the `#689` status.

        Spread EVENLY by default (every `size // terminal`-th row), because an evenly
        spread population is what makes a window hold SOME terminal rows — the
        partial-eaten shape this issue reports. `nearest=True` puts them all at the
        front, the worst case where the predicate eats the WHOLE window.
        """
        marked = (set(range(terminal)) if nearest else
                  {i * (size // max(1, terminal)) for i in range(terminal)})
        return [(f"t{i}" if i in marked else f"l{i}", 0.0001 * i, i in marked)
                for i in range(size)]

    @pytest.mark.parametrize("entity_type", ["point", "object", "subject", "event"])
    @pytest.mark.parametrize("cohort,terminal,selectivity", [
        (2000, 2, "0.1%"),      # the known-boundary band M1 §3 names
        (1000, 10, "1%"),
        (100, 10, "10%"),
        (100, 50, "50%"),
    ])
    def test_every_status_filtered_label_returns_k_or_declares_the_shortfall(
            self, entity_type, cohort, terminal, selectivity):
        """#13911 M1 §2/§3 — the issue's counter-test, PER LABEL and across selectivity.

        The issue's own counter-test: *"with a known-terminal row planted in the
        candidate set, the leg must either exclude it AND still return `k`, or declare
        a shortfall. If the fixture cannot produce either branch, the test is not
        measuring the bug."* Both branches are exercised: the unlimited-budget arm must
        return `k` (never fewer, never a terminal row), the starved-budget arm must
        DECLARE. `Point` alone says nothing about the labels whose mechanism is the
        point of the move (`SEARCH-ARCHITECTURE.md` §9 M1), so all four
        status-filtered families are graded, and the `0.1 %` band is one of them.
        """
        # Every arm must be a label the `#689` predicate actually filters — otherwise
        # the parametrization would silently grade a label with no window to widen.
        # ⛔ The discrimination is the leak assertion below plus the leg's own
        # label→filter dispatch — dropping `Event` from `_STATUS_FILTERED_LABELS` reds
        # the four `event` arms at that assertion. A `_status_vocab_for(label)` probe
        # was tried here and could not fail: that function has NO raise path (a family
        # with no arm falls back to the Object vocabulary), and the call's return was
        # discarded, so it graded nothing while its comment claimed otherwise.
        from tortoise.search_engine import entity_label
        label = entity_label(entity_type)
        assert label in ("Point", "Object", "Subject", "Event"), label

        def _vectors(trace):
            return [e for e in trace if e.get("leg") == "vector"]

        # ARM A — enough budget: widening must RECOVER the caller's `k`.
        trace: list[dict] = []
        sim = QueryNodesSim(self._sim_cohort(cohort, terminal))
        out = run_vector_query(sim, self.QUERY_VEC, limit=10, is_embedded=False,
                               entity_type=entity_type, leg_trace=trace)
        ids = [pid for pid, _score in out]
        assert not any(pid.startswith("t") for pid in ids), (
            f"{label} @ {selectivity}: a terminal row leaked into the answer ({ids})")
        entry = _vectors(trace)[-1]
        assert len(out) == 10 or VECTOR_SHORTFALL_KEY in entry, (
            f"{label} @ {selectivity}: the leg returned {len(out)} of 10 and declared "
            f"nothing — the `#5090` Q2 class (trace entry: {entry})")
        assert len(out) == 10, (
            f"{label} @ {selectivity}: an UNLIMITED budget must widen until `k` is "
            f"filled (got {len(out)} over {len(sim.calls)} window(s))")

        # ARM B — the budget dies after the first window: the leg must DECLARE, and
        # keep what it had rather than pass the short list off as complete.
        trace = []
        sim = QueryNodesSim(self._sim_cohort(cohort, terminal), widen_from=10)
        out = run_vector_query(sim, self.QUERY_VEC, limit=10, is_embedded=False,
                               entity_type=entity_type, leg_trace=trace)
        ids = [pid for pid, _score in out]
        assert not any(pid.startswith("t") for pid in ids), (
            f"{label} @ {selectivity}: a terminal row leaked into the answer ({ids})")
        assert len(out) < 10, (
            f"{label} @ {selectivity}: the starved arm was supposed to be short (got "
            f"{len(out)}) — the fixture is not measuring the bug")
        entry = _vectors(trace)[-1]
        assert entry.get(VECTOR_SHORTFALL_KEY) == {
            "asked": 10, "returned": len(out), "window": 10,
            "cause": "widen_failed",
        }, (
            f"{label} @ {selectivity}: an abandoned widen must DECLARE the shortfall, "
            f"got {entry.get(VECTOR_SHORTFALL_KEY)!r} in {entry}")

    def test_the_predicate_eating_the_whole_window_is_declared(self):
        """#13911 M1 §4: 0-of-`k` over a POPULATED cohort is a shortfall, not `ok`.

        `#8429` review F2's branch (populated cohort, the predicate excluded the whole
        window) returns `ok`/0 and pays NO scan — a recorded verdict this change does
        not reopen. What is added is the DECLARATION: the leg's own probe just proved
        the engine holds rows for this label, so 0 rows is a gap rather than an empty
        corpus, and `count=0` with `reason=ok` was the last place `#13911` could still
        pass a short answer off as a complete one.
        """
        trace: list[dict] = []
        sim = QueryNodesSim(self._sim_cohort(100, 50, nearest=True))
        out = run_vector_query(sim, self.QUERY_VEC, limit=10, is_embedded=False,
                               leg_trace=trace)
        assert out == [], f"no live row is inside the first window (got {out})"
        entry = [e for e in trace if e.get("leg") == "vector"][-1]
        assert entry["reason"] == "ok" and entry["degraded"] is False, (
            "#8429 review F2's recorded verdict is preserved: the index DID answer, "
            f"so this is not scan_fallback (entry: {entry})")
        assert entry.get(VECTOR_SHORTFALL_KEY) == {
            "asked": 10, "returned": 0, "window": None,
            "cause": "predicate_ate_all",
        }, f"a fully-eaten window must be declared (entry: {entry})"
        assert not any("vec.euclideanDistance" in c for c in sim.calls), (
            "the declaration must not turn the no-scan verdict into a label scan")

    def test_an_all_terminal_cohort_declares_the_unmeasured_window(self):
        """#13911: `predicate_ate_all` over a cohort SMALLER than `k`, pinned.

        The zero-survivor branch cannot read a window at all: its evidence is the
        pre-existing UNFILTERED k=1 probe, which proves the index holds a node for
        the label — not that rows sit behind the window. So the payload is identical
        for "the predicate ate a full window" and "the cohort holds three rows and
        every one is terminal", and `window: None` means UNMEASURED
        (``VECTOR_SHORTFALL_KEY``'s named exception). Pinned rather than left as prose:
        if the branch ever grows a real window measurement, this arm must move with it.
        """
        trace: list[dict] = []
        sim = QueryNodesSim(self._sim_cohort(3, 3, nearest=True))
        out = run_vector_query(sim, self.QUERY_VEC, limit=10, is_embedded=False,
                               entity_type="point", leg_trace=trace)
        assert out == [], f"every row in this cohort is terminal (got {out})"
        entry = [e for e in trace if e.get("leg") == "vector"][-1]
        assert entry["reason"] == "ok" and entry["degraded"] is False, (
            f"the #8429 review-F2 verdict is preserved (entry: {entry})")
        assert entry.get(VECTOR_SHORTFALL_KEY) == {
            "asked": 10, "returned": 0, "window": None,
            "cause": "predicate_ate_all",
        }, (
            "an all-terminal cohort cannot be told apart from an eaten window, so "
            f"the declaration must carry no measured window (entry: {entry})")

    def test_a_floor_trimmed_full_window_is_a_relevance_verdict_not_a_shortfall(self):
        """#13911: a `min_similarity` floor over a FULL window is not a corpus shortfall.

        The `cause` vocabulary is about the CORPUS (a filter ate rows, a widen was
        abandoned). A relevance floor trimming a window the engine DID fill is
        `BELOW_RELEVANCE_FLOOR`'s axis — the caller asked for neighbours at least that
        similar and fewer qualify — so declaring "6 of 10" there would send an
        operator to repair a cohort that is not short. The widening loop never runs
        (the first window is already full), so the leg has measured nothing to
        declare; this pins that reading rather than the accident of a variable never
        being set.
        """
        trace: list[dict] = []
        sim = QueryNodesSim(self._sim_cohort(40, 0))
        out = run_vector_query(sim, self.QUERY_VEC, limit=10, is_embedded=False,
                               min_similarity=0.9995, leg_trace=trace)
        entry = [e for e in trace if e.get("leg") == "vector"][-1]
        assert 0 < len(out) < 10, (
            f"the fixture must TRIM a full window, not empty it (got {len(out)})")
        assert VECTOR_SHORTFALL_KEY not in entry, (
            "a relevance floor is not a corpus shortfall — the engine filled the "
            f"window the floor then trimmed: {entry}")

    def test_a_hollow_scope_clears_the_measured_shortfall(self):
        """#13911 R4: the payload cannot contradict the entry it rides on (`#4199`).

        A hollow scope (the label holds nodes, none of them embedded) relabels the
        record to `no_embeddings`/count 0, so a payload saying "9 of 10 returned"
        would contradict its own row. The clear rides `_record`'s existing `#4199`
        branch — the reason the payload must not survive — and nothing else exercises
        the pair, so the guard was unpinned (measured: deleting it reddened nothing).
        """
        trace: list[dict] = []
        sim = QueryNodesSim(self._sim_cohort(100, 10), widen_from=10)
        run_vector_query(sim, self.QUERY_VEC, limit=10, is_embedded=False,
                         entity_type="point", scope_kinds=("event",),
                         leg_trace=trace)
        entry = [e for e in trace if e.get("leg") == "vector"][-1]
        assert entry["reason"] == "no_embeddings" and entry["count"] == 0, (
            f"the hollow scope must keep its #4199 relabelling: {entry}")
        assert VECTOR_SHORTFALL_KEY not in entry, (
            "a shortfall payload contradicts a no_embeddings/0 row: "
            f"{entry.get(VECTOR_SHORTFALL_KEY)!r}")

    def test_both_index_signatures_project_the_window_column(self):
        """#13911: the window measurement rides BOTH `_sig_cypher` forms.

        The widening decision reads `row[3]`. A signature that stops projecting
        `_window` does not break: `_window_size` answers `None` and the leg keeps
        its short answer, so the loss is SILENT — the shape the `#10121` recency
        pin below exists for. Sig A (the default preference) and sig B (the
        signature-failure retry) are both exercised.

        ⛔ GRADE THE **RETURN PROJECTION**, not the whole statement (verification
        found the first version vacuous): `_window` is also the name the head binds
        (`size(_nodes) AS _window` and `WITH …, _window`), so a bare
        `"_window" in cypher` stays true after the projection is deleted — measured:
        stripping it from signature B's RETURN red NOTHING in this file. Both forms
        project `_window` as the LAST column, immediately before `LIMIT`, which is
        the only position that reaches the caller's row tuple.
        """
        graph = MultiCallGraph([
            (None, Exception(
                "Invalid arguments for procedure 'db.idx.vector.queryNodes'")),
            (self._windowed(1, 1), None),
        ])

        run_vector_query(graph, self.QUERY_VEC, limit=10, is_embedded=False)

        assert len(graph.query_calls) == 2, (
            "expected the sig-A attempt and its sig-B retry, got "
            f"{len(graph.query_calls)} call(s)")
        for index, call in enumerate(graph.query_calls):
            signature = "A" if index == 0 else "B"
            assert call[0].rstrip().endswith("_window LIMIT $limit"), (
                f"index signature {signature} stopped projecting `_window` as its "
                "LAST column (#13911): `_window_size` reads `row[3]`, so the widen "
                "decision silently reads None and every filtered label keeps its "
                f"short answer. Statement tail: {call[0][-120:]!r}")

    # ── #10121: the recency column, and the tie it feeds ────────────

    def test_both_index_signatures_carry_the_recency_column(self):
        """#10121: BOTH `_sig_cypher` forms must project the recency column.

        The Python sort reads the recency column as ``row[2]`` and falls back to
        ``''`` (oldest) when a row shape has none. That fallback is what makes a
        missing projection SILENT: the leg keeps working and every row that
        signature returns degrades to the id-only tie — the exact two-branch
        disagreement #10121 fixed (the index branch sorting ``(distance, id
        ASC)`` while the scan branch used the recency tie).

        Nothing else in the suite can see it: the ``#6214`` cases above and the
        docker-lane tie pin all return 2-COLUMN rows, so ``len(row) > 2`` is
        false there and the column is never read. Measured (round-8 review):
        deleting ``AS recency`` from signature A alone red NO test.

        So this asserts the projection in the STRINGS — sig A (the default
        preference) and sig B via the signature-failure retry.
        """
        graph = MultiCallGraph([
            (None, Exception(
                "Invalid arguments for procedure 'db.idx.vector.queryNodes'")),
            # a list of ROWS, not of scalars: `MockResultSet` hands `result_set`
            # back verbatim, so a flat `["a", 0.5, "…"]` makes `run_vector_query`
            # iterate three scalars as if each were a row — `len(0.5)` then
            # raises OUTSIDE the inner try, the outer `except Exception` demotes
            # the call to brute-force, and the `== 2` below reds unconditionally
            # (round-9 review P1).
            ([["a", 0.5, "2026-01-01T00:00:00"]], None),
        ])

        run_vector_query(graph, self.QUERY_VEC, limit=10, is_embedded=False)

        assert len(graph.query_calls) == 2, (
            "expected the sig-A attempt and its sig-B retry, got "
            f"{len(graph.query_calls)} call(s)")
        for index, call in enumerate(graph.query_calls):
            cypher = call[0]
            signature = "A" if index == 0 else "B"
            assert "CALL db.idx.vector.queryNodes" in cypher
            assert "AS recency" in cypher, (
                f"index signature {signature} stopped projecting the recency "
                "column (#10121): the Python tie then silently degrades to "
                f"id-only for every row this signature returns: {cypher}")

    @pytest.mark.parametrize("rows,expected,reversing_rule", [
        # the newest row holds the LARGEST id, so an `id ASC` tie — the rule
        # #10121 removed — puts the OLD row first and this case reds on it.
        ([("z-new", 0.5, "2026-01-01T00:00:00"),
          ("a-old", 0.5, "2020-01-01T00:00:00")],
         ["z-new", "a-old"], "id ASC (the pre-#10121 tie)"),
        # mirrored: the newest row holds the SMALLEST id, so an `id DESC` tie
        # inverts it. TWO cases because one cannot cover both directions: with
        # two rows, `id ASC` and `id DESC` are the only two possible orders, so
        # any single fixture's recency order must COINCIDE with one of them
        # (round-9 review P2 — the first version's ids made an `id ASC` revert
        # produce the same order as the recency tie, so it stayed green).
        ([("a-new", 0.5, "2026-01-01T00:00:00"),
          ("z-old", 0.5, "2020-01-01T00:00:00")],
         ["a-new", "z-old"], "id DESC"),
    ])
    def test_index_branch_tie_follows_the_recency_column_not_the_id(
            self, rows, expected, reversing_rule):
        """#10121: equal distances are tied by RECENCY, then id.

        Each case is built so that ONE id-only tie produces the opposite order,
        which is the only way this pin can tell the two rules apart; the two
        cases together reject an id-only tie in EITHER direction. Measured
        against the shipped code (`recency_tie_key` + `reverse=True`): both
        cases pass, and an `id ASC` tie reds case 1 while an `id DESC` tie reds
        case 2.
        """
        graph = SimpleMockGraph(result_set=rows)

        out = run_vector_query(graph, self.QUERY_VEC, limit=10, is_embedded=False)

        assert [pid for pid, _score in out] == expected, (
            f"the index branch ignored the recency column and tied on the id "
            f"key instead ({reversing_rule}) — that is the two-branch "
            f"disagreement #10121 fixed (got {[pid for pid, _score in out]})")

    # ── #1359: dual queryNodes signatures ────────────────────────────

    def test_docker_mode_signature_a_fails_signature_b_succeeds(self):
        """#1359: queryNodes arg order varies by engine — sig A
        (label, attr, vec, k) fails with 'Invalid arguments' on
        Cypher-native engines → retry sig B (label, attr, k, vecf32(vec))
        which returns engine-native (node, score) rows."""
        graph = MultiCallGraph([
            (None, Exception(
                "Invalid arguments for procedure 'db.idx.vector.queryNodes'")),
            # Sig B's rows carry the engine's DISTANCE (#5583), so these are
            # distances: 0.05 is a near row, 0.8 a far one.
            ([("a", 0.05), ("b", 0.8)], None),
        ])

        result = run_vector_query(graph, self.QUERY_VEC, limit=10, is_embedded=False)

        assert [pid for pid, _ in result] == ["a", "b"]
        assert [s for _, s in result] == pytest.approx([0.95, 0.2])
        assert len(graph.query_calls) == 2
        sig_b = graph.query_calls[1][0]
        assert "YIELD node, score" in sig_b
        assert "vecf32($query_vec)" in sig_b
        assert "vec.euclideanDistance" not in sig_b

    def test_docker_mode_signature_b_scores_clamped_to_non_negative(self):
        """#1359 / #5583 / #6214: sig B's engine value is a DISTANCE, and the
        similarity derived from it is clamped to [0, 1] so RRF and
        single-strategy ordering stay sane.

        A cosine distance lives in [0, 2]: 0.0 is a perfect match
        (similarity 1.0), and 1.0 or beyond is unrelated or opposed
        (similarity 0.0). The clamp therefore bites at the FAR end. The
        pre-#5583 fixture used ``-0.2``, which is not a distance at all — it
        was written against the (unmeasured) belief that the engine returns a
        similarity.

        #6214: THE ORDER IS PART OF THE CONTRACT AND THE ENGINE'S IS NOT.
        Both rows tie on distance (2.4), and the engine mock hands them back
        with ``alpha`` FIRST — deliberately the reverse of the expected answer,
        so "no secondary sort at all" fails this test rather than passing it by
        agreeing with the mock's order (#10121 review). The leg must return
        ``zulu`` first: the tie is recency-then-id DESC and neither row carries
        a timestamp, so the id key decides.
        """
        graph = MultiCallGraph([
            (None, Exception("Type mismatch: expected Integer, Float, or Null but was List")),
            ([("alpha", 2.4), ("zulu", 2.4)], None),
        ])

        result = run_vector_query(graph, self.QUERY_VEC, limit=10, is_embedded=False)

        # #10121: the equal-distance tie is recency-then-id DESC, so the
        # HIGHER id leads. (This pin asserted the pre-#10121 oldest-first order.)
        assert result == [("zulu", 0.0), ("alpha", 0.0)]

    def test_docker_mode_both_signatures_fail_falls_back_to_brute_force(self):
        """#1359: sig A 'not registered' AND sig B fails → brute-force is
        the guaranteed-correct safety net."""
        graph = MultiCallGraph([
            (None, Exception(
                "Procedure `db.idx.vector.queryNodes` is not registered")),
            (None, Exception("vector index does not exist for label Point")),
            ([("c", 0.85)], None),
        ])

        result = run_vector_query(graph, self.QUERY_VEC, limit=10, is_embedded=False)

        assert result == [("c", 0.85)]
        assert len(graph.query_calls) == 3
        assert "vec.euclideanDistance" in graph.query_calls[2][0]

    def test_docker_mode_unknown_procedure_retries_signature_b(self):
        """#1359: 'not registered' on sig A triggers the sig B retry, not a
        straight brute-force detour."""
        graph = MultiCallGraph([
            (None, Exception(
                "Procedure `db.idx.vector.queryNodes` is not registered")),
            ([("evt-1", 0.9)], None),      # a DISTANCE (#5583)
        ])

        result = run_vector_query(
            graph, self.QUERY_VEC, entity_type="event", is_embedded=False)

        assert [pid for pid, _ in result] == ["evt-1"]
        assert [s for _, s in result] == pytest.approx([0.1])
        assert len(graph.query_calls) == 2
        assert "queryNodes('Event'," in graph.query_calls[0][0]
        assert "queryNodes('Event'," in graph.query_calls[1][0]

    # ── #1359: recorded _vector_index_api consumption ────────────────

    def test_cypher_api_queries_signature_b_first(self):
        """vector_index_api='cypher' → sig B attempted directly; sig A is
        NOT attempted (index creation recorded the Cypher-native API — the
        failed sig-A round trip is skipped)."""
        graph = SimpleMockGraph(result_set=[("a", 0.05), ("b", 0.8)])  # distances (#5583)

        result = run_vector_query(
            graph, self.QUERY_VEC, limit=10, is_embedded=False,
            vector_index_api="cypher")

        assert [pid for pid, _ in result] == ["a", "b"]
        assert [s for _, s in result] == pytest.approx([0.95, 0.2])
        assert len(graph.query_calls) == 1  # no failed sig-A attempt
        only = graph.query_calls[0][0]
        assert "YIELD node, score" in only
        assert "vecf32($query_vec)" in only

    def test_cypher_api_retries_signature_a_on_signature_failure(self):
        """vector_index_api='cypher' but sig B fails with a signature error
        → retries sig A before brute-force."""
        graph = MultiCallGraph([
            (None, Exception(
                "Invalid arguments for procedure 'db.idx.vector.queryNodes'")),
            ([("a",), ("b",)], None),
        ])

        result = run_vector_query(
            graph, self.QUERY_VEC, limit=10, is_embedded=False,
            vector_index_api="cypher")

        assert len(result) == 2
        assert len(graph.query_calls) == 2
        assert "vecf32($query_vec)" in graph.query_calls[0][0]  # sig B first
        # #6214: sig A now also contains vecf32($query_vec) — for the
        # vec.cosineDistance() it RETURNs, not for the query vector argument.
        # The A/B distinction is the CALL's argument ORDER, so assert that.
        assert "'embedding', $query_vec, $limit)" in graph.query_calls[1][0]

    def test_procedure_api_queries_signature_a_first(self):
        """vector_index_api='procedure' → sig A attempted first (unchanged)."""
        graph = SimpleMockGraph(result_set=[("a",), ("b",)])

        result = run_vector_query(
            graph, self.QUERY_VEC, limit=10, is_embedded=False,
            vector_index_api="procedure")

        assert len(result) == 2
        assert len(graph.query_calls) == 1
        first = graph.query_calls[0][0]
        assert "$query_vec, $limit" in first
        assert "YIELD node, score" not in first

    def test_none_api_keeps_probe_behavior(self):
        """vector_index_api=None → sig A first, retry sig B on signature
        failure (historical probe behavior).

        Sig B's rows are DISTANCES and come back as similarities (#5583).

        #6214: the returned ORDER is now contractual. The two rows tie on
        distance (0.0 — perfect matches), so the secondary keys are the only
        thing that can order them. The mock hands them back ``alpha`` FIRST —
        deliberately the reverse of the expected answer, so a leg that applies
        NO sort fails instead of agreeing with the mock (#10121 review).
        """
        graph = MultiCallGraph([
            (None, Exception(
                "Type mismatch: expected Integer, Float, or Null but was List")),
            ([("alpha", 0.0), ("zulu", 0.0)], None),
        ])

        result = run_vector_query(
            graph, self.QUERY_VEC, limit=10, is_embedded=False,
            vector_index_api=None)

        # #10121: recency-then-id DESC — the higher id leads (oldest-first was
        # the pre-#10121 policy).
        assert result == [("zulu", 1.0), ("alpha", 1.0)]
        assert len(graph.query_calls) == 2

    def test_docker_mode_signature_a_carries_a_distance_and_ties_by_id(self):
        """#6214: signature A yields NO score column, so its query must
        COMPUTE a cosine distance from the yielded node (``vec.cosineDistance``).
        Without it the shared ``(distance, id)`` ordering pass has no
        comparable value and could only order by the row POSITION — which is
        not a ranking and reverses under a re-sort (the reason the pre-#6214
        code could not be fixed by sorting alone).

        Two rows tie on distance (0.0). The engine mock hands them back
        ``alpha`` FIRST — deliberately the reverse of the expected answer, so a
        leg that applies NO secondary sort keeps the mock's order and FAILS
        (#10121 review: the earlier version's expectation matched the mock, so
        deleting the sort stayed green). The tie is recency-then-id DESC; no
        row carries a timestamp, so ``zulu`` leads on the id key.
        """
        graph = MultiCallGraph([
            ([("alpha", 0.0), ("zulu", 0.0)], None),   # sig A succeeds
        ])

        result = run_vector_query(
            graph, self.QUERY_VEC, limit=10, is_embedded=False,
            vector_index_api="procedure")

        # #10121: recency-then-id DESC — the higher id leads (oldest-first was
        # the pre-#10121 policy).
        assert result == [("zulu", 1.0), ("alpha", 1.0)]
        assert len(graph.query_calls) == 1
        sig_a = graph.query_calls[0][0]
        assert "'embedding', $query_vec, $limit)" in sig_a   # A's argument order
        assert "vec.cosineDistance" in sig_a                 # distance obtained
        assert "YIELD node, score" not in sig_a              # A yields no score

    def test_docker_mode_generic_error_falls_back_to_brute_force(self):
        """HNSW fails with generic error → brute-force fallback."""
        graph = MultiCallGraph([
            (None, RuntimeError("Connection refused")),     # HNSW fails
            ([("c", 0.85)], None),                           # brute-force succeeds
        ])

        result = run_vector_query(graph, self.QUERY_VEC, limit=10, is_embedded=False)

        assert len(result) == 1
        assert result[0] == ("c", 0.85)
        assert len(graph.query_calls) == 2

    def test_both_hnsw_and_brute_force_fail_returns_empty(self):
        """Both HNSW and brute-force fail → []."""
        graph = MultiCallGraph([
            (None, Exception("vector index does not exist")),  # HNSW fails
            (None, Exception("index not found")),               # brute-force also fails
        ])

        result = run_vector_query(graph, self.QUERY_VEC, limit=10, is_embedded=False)

        assert result == []
        assert len(graph.query_calls) == 2

    # ── Entity type routing ──────────────────────────────────────────

    def test_entity_type_event_uses_eventid_field(self):
        """entity_type='event' → Cypher uses Event label + eventId."""
        graph = SimpleMockGraph(result_set=[("evt-1", 0.9)])

        result = run_vector_query(graph, self.QUERY_VEC, entity_type="event", is_embedded=True)

        assert len(result) == 1
        assert result[0][0] == "evt-1"
        cypher = graph.query_calls[0][0]
        assert "n.eventId" in cypher
        assert "MATCH (n:Event)" in cypher

    def test_entity_type_object_uses_object_label(self):
        """entity_type='object' → Object label."""
        graph = SimpleMockGraph(result_set=[("obj-1", 0.9)])

        result = run_vector_query(graph, self.QUERY_VEC, entity_type="object", is_embedded=True)

        assert len(result) == 1
        cypher = graph.query_calls[0][0]
        assert "MATCH (n:Object)" in cypher

    # ── Source entity type → url field (#448) ──────────────────────────

    def test_entity_type_source_uses_url_brute_force(self):
        """#448: entity_type='source' brute-force path → Source label + n.url."""
        graph = SimpleMockGraph(result_set=[("https://example.com/doc.pdf", 0.9)])

        result = run_vector_query(
            graph, self.QUERY_VEC, entity_type="source", is_embedded=True,
        )

        assert len(result) == 1
        assert result[0][0] == "https://example.com/doc.pdf"
        cypher = graph.query_calls[0][0]
        assert "MATCH (n:Source)" in cypher
        assert "n.url" in cypher
        assert "vec.euclideanDistance" in cypher

    def test_entity_type_source_uses_url_hnsw(self):
        """#448: entity_type='source' HNSW path → queryNodes('Source') + node.url."""
        graph = SimpleMockGraph(result_set=[("https://example.com/doc.pdf",)])

        result = run_vector_query(
            graph, self.QUERY_VEC, entity_type="source", is_embedded=False,
        )

        assert len(result) == 1
        assert result[0][0] == "https://example.com/doc.pdf"
        cypher = graph.query_calls[0][0]
        assert "CALL db.idx.vector.queryNodes" in cypher
        assert "queryNodes('Source'" in cypher
        assert "node.url" in cypher
        assert "vec.euclideanDistance" not in cypher

    # ── Timeout ──────────────────────────────────────────────────────

    def test_brute_force_timeout_logs_but_returns_results(self):
        """#561: brute-force query exceeding timeout_ms returns its results
        (latency warning only — discarding rows we already waited for threw
        away good data; real hangs are bounded by socket_timeout)."""
        graph = SimpleMockGraph(result_set=[("a", 0.9)])

        with mock.patch("time.monotonic", side_effect=[0.0, 2.0, 3.0]):
            result = run_vector_query(graph, self.QUERY_VEC, timeout_ms=500, is_embedded=True)

        assert result == [("a", 0.9)]

    def test_hnsw_timeout_logs_but_returns_results(self):
        """#561: HNSW query exceeding timeout_ms returns its results.

        #6214: signature A now RETURN a distance (sig B always did), so the
        fixture carries one; a 1-tuple would report ``None`` — an unreadable
        distance — rather than a score.
        """
        graph = SimpleMockGraph(result_set=[("a", 0.1)])

        with mock.patch("time.monotonic", side_effect=[0.0, 2.0, 3.0]):
            result = run_vector_query(graph, self.QUERY_VEC, timeout_ms=500, is_embedded=False)

        assert result == [("a", pytest.approx(0.9))]

    # ── Scoring ──────────────────────────────────────────────────────

    def test_vector_scores_follow_the_engine_distance_not_row_position(self):
        """Docker-mode scores come from the DISTANCE, not the row position.

        #6214: the pre-#6214 signature-A branch fabricated `1.0 - i/N` from
        the row's POSITION. That is exactly why re-sorting A by id would have
        reversed its ranking, and why the shared ordering pass needed A to
        carry a real distance first. Scores are now `1 - distance` clamped
        (the same conversion signature B uses), and the returned sequence is
        still monotonically decreasing — now because distance orders it.
        """
        graph = SimpleMockGraph(result_set=[("a", 0.0), ("b", 0.25), ("c", 0.5)])

        result = run_vector_query(graph, self.QUERY_VEC, is_embedded=False, limit=10)

        assert len(result) == 3
        assert result[0] == ("a", 1.0)
        assert result[1] == ("b", pytest.approx(0.75))
        assert result[2] == ("c", pytest.approx(0.5))

    def test_entity_type_operator_uses_point_label(self):
        """#193: entity_type='operator' → label='Point' in vector (brute-force) path."""
        graph = SimpleMockGraph(result_set=[("op-1", 0.9)])

        result = run_vector_query(
            graph, self.QUERY_VEC, entity_type="operator", is_embedded=True,
        )

        assert len(result) == 1
        assert result[0][0] == "op-1"
        cypher = graph.query_calls[0][0]
        assert "MATCH (n:Point)" in cypher
        assert "vec.euclideanDistance" in cypher

    def test_hnsw_event_entity_type_uses_querynodes_event(self):
        """#193: HNSW path (is_embedded=False) with entity_type='event'
        → CALL db.idx.vector.queryNodes('Event', ...)."""
        graph = SimpleMockGraph(result_set=[("evt-1",)])

        result = run_vector_query(
            graph, self.QUERY_VEC, entity_type="event", is_embedded=False,
        )

        assert len(result) == 1
        assert result[0][0] == "evt-1"
        cypher = graph.query_calls[0][0]
        assert "CALL db.idx.vector.queryNodes" in cypher
        assert "queryNodes('Event'," in cypher
        assert "node.eventId" in cypher
        assert "vec.euclideanDistance" not in cypher


def test_index_branch_survives_an_id_less_row():
    """#10121 review P1: a NULL pid must not raise inside the sort.

    ``:Object`` nodes are written id-less, so ``row[0]`` can be ``None``. An
    unconditional ``sort(key=lambda item: item[2])`` compares those ``None``
    keys for EVERY pair (not only on a distance tie), raises
    ``TypeError: '<' not supported``, and the branch's ``except Exception``
    swallows it — silently demoting every such read to a full scan with the
    mechanism mislabelled and the score unit flipped. The shared
    ``recency_tie_key`` normalises ``None`` to ``''`` so the sort is total.
    """
    graph = MultiCallGraph([
        # The id-less row comes back FIRST from the engine, so `alpha` reaching
        # the lead is reachable only through the sort — the assertion is not
        # satisfied by the mock's own order (#10121 round-4 review). The third
        # column is the recency projection, so the projected value is
        # exercised rather than silently absent.
        ([(None, 0.5, ""), ("alpha", 0.5, "2026-01-01T00:00:00Z")], None),
    ])

    trace: list[dict] = []
    result = run_vector_query(
        graph, [0.1] * 384, limit=10, is_embedded=False,
        vector_index_api="procedure", excluded_statuses=(), leg_trace=trace)

    assert len(result) == 2, f"both rows must survive the sort: {result}"
    assert result == [("alpha", pytest.approx(0.5)), (None, pytest.approx(0.5))], (
        "an id-less row must sort as the LAST identity, not raise: "
        f"{result}"
    )
    mechanism = next(
        (e.get(VECTOR_MECHANISM_KEY) for e in trace if e["leg"] == "vector"),
        None)
    assert mechanism == MECHANISM_INDEX, (
        "the leg must still answer from the INDEX — a swallowed sort error "
        f"silently demotes it to a scan, which is the defect this pins: {trace}"
    )


def test_6214_vector_leg_orders_equal_distance_rows_by_recency_then_id():
    """#6214 acceptance 3 / #10121: the DENSE leg returns equal-distance rows in
    a stable, recency-then-id-determined order — NON-VACUOUSLY.

    ⛔ THIS PIN MOVED WITH THE INDEX (#11642). It used to drive the in-graph
    ``CALL db.idx.vector.queryNodes`` path and assert ``mechanism == index``.
    The owner's 2026-11-07 decision retired that index: the dense leg is served
    from the Postgres record (``pgvector``), so the ordering rule is asserted
    against THE LEG THAT NOW ANSWERS. Deleting the pin instead would have left
    the ONE requirement it encodes — "an equal-distance tie must not fall through
    to store row order" — with no reader at all, in the branch that now carries
    production traffic.

    The fixture is deliberately hostile to the id key alone: ``alpha`` is the
    LOWEST id and the NEWEST stamp, so recency and id DISAGREE and only the
    recency key can produce ``[alpha, mike, zulu]``. A leg that dropped the
    recency column (or that returned the store's own order) fails.
    """
    vec = [0.0] * 8

    def _pg(entity_type, query_vec, limit, excluded_statuses=None):
        assert entity_type == "point", entity_type
        return [
            # (id, cosine DISTANCE, recency) — the shape the Cypher YIELD
            # produced, and all three tie on distance.
            ("tie6214_zulu", 0.25, "2026-01-01T00:00:00Z"),
            ("tie6214_mike", 0.25, "2026-06-01T00:00:00Z"),
            ("tie6214_alpha", 0.25, "2026-12-01T00:00:00Z"),
        ]

    trace: list[dict] = []
    out = run_vector_query(
        SimpleMockGraph(), vec, limit=10, is_embedded=False,
        excluded_statuses=(), leg_trace=trace, pg_vector=_pg)
    got = [pid for pid, _ in out]

    assert len(got) == 3, f"FIXTURE NOT REACHED: expected 3 rows, got {got}"
    mechanism = next(
        (e.get(VECTOR_MECHANISM_KEY) for e in trace if e["leg"] == "vector"),
        None)
    assert mechanism == MECHANISM_PGVECTOR, (
        "the vector leg did not answer from the record, so the tie-order "
        f"assertion below would not be about the pgvector path: {trace}")
    assert got == ["tie6214_alpha", "tie6214_mike", "tie6214_zulu"], (
        "equal-distance rows are not RECENCY-then-id ordered on the pgvector "
        "path (#10121) — recency and id disagree in this fixture, so the id "
        f"key alone would return the inverse: {got}")


def test_11642_an_empty_record_answer_is_not_a_complete_one():
    """Zero rows from the record falls THROUGH to the graph — measured reason.

    The record is a journal fold with NO backfill, so a live tenant's record
    legitimately holds zero rows while the graph holds the entire payload
    (`docs/00_index.md`'s #11469 row: *"the tenant's Postgres record holds 0
    rows, so the graph is the ONLY copy"*). A leg that returned `[]` and
    recorded `ok` would leave every dense read for such a tenant reporting "no
    results, healthy" while the payload sat in the graph.

    The fallback must also be NAMED: `scan_fallback`, not a silent `scan`.
    """
    class _Graph:
        # A class attribute on a FAKE, read off the instance and never mutated.
        # Annotated `ClassVar` — rather than a noqa suppression — so the
        # exemption states what it is.
        result_set: ClassVar[list[tuple[str, float]]] = [("from_the_graph", 0.8)]

        def query(self, cypher, params=None, timeout=None):
            if "CALL db.idx.vector.queryNodes" in cypher:
                raise RuntimeError(
                    "Procedure `db.idx.vector.queryNodes` is not registered")
            return self

    def _pg(entity_type, query_vec, limit, excluded_statuses=None):
        return []  # the record answered, and it holds nothing

    trace: list[dict] = []
    out = run_vector_query(
        _Graph(), [0.0] * 8, limit=5, is_embedded=False,
        entity_type="point", leg_trace=trace, pg_vector=_pg)
    assert [pid for pid, _ in out] == ["from_the_graph"], (
        f"an empty record answer suppressed the graph's payload: {out}")
    mechanism = next(
        (e.get(VECTOR_MECHANISM_KEY) for e in trace if e["leg"] == "vector"),
        None)
    assert mechanism == MECHANISM_SCAN_FALLBACK, (
        f"an empty record answer must be a NAMED fallback, got {mechanism}: "
        f"{trace}")


def test_11642_the_record_leg_receives_the_status_filter():
    """`excluded_statuses` reaches the Postgres leg — `#689` must not be bypassed.

    Both graph branches filter retracted/superseded Points out of the dense leg,
    and nothing downstream re-filters them, so a record leg that dropped the
    parameter would return exactly the rows `#689` exists to hide on the branch
    that now carries production traffic. The moved `#6214` pin passes
    `excluded_statuses=()` (the audit opt-in), so it cannot see this.
    """
    seen: list[object] = []

    class _Graph:
        result_set: ClassVar[list[tuple[str, float]]] = []

        def query(self, cypher, params=None, timeout=None):
            return self

    def _pg(entity_type, query_vec, limit, excluded_statuses=None):
        seen.append(excluded_statuses)
        return [("p1", 0.1, "2026-01-01")]

    run_vector_query(_Graph(), [0.0] * 8, limit=5, is_embedded=False,
                     entity_type="point", excluded_statuses=("retracted",),
                     pg_vector=_pg)
    assert seen == [("retracted",)], (
        "the record leg was not told which statuses to exclude, so a retracted "
        f"Point would be returned by it: {seen}")


def test_11642_an_unserved_label_falls_through_to_the_graph():
    """``object``/``subject`` are NOT served from the record, and the leg must
    take its graph branch rather than report an empty record answer.

    The searcher signals "not served" with ``None`` — the one value that cannot
    be confused with "asked and found nothing" (``[]``). A leg that folded the
    two would silently drop every Object and Subject candidate out of the dense
    pool, which is the ``#5090`` Q2 class ("nothing is silently invisible").
    """
    class _Graph:
        def __init__(self):
            self.query_calls = []

        def query(self, cypher, params=None, timeout=None):
            self.query_calls.append(cypher)
            return type("R", (), {"result_set": []})()

    graph = _Graph()

    def _pg(entity_type, query_vec, limit, excluded_statuses=None):
        return None  # not served from the record

    trace: list[dict] = []
    run_vector_query(graph, [0.0] * 8, limit=5, is_embedded=False,
                     entity_type="object", leg_trace=trace, pg_vector=_pg)
    assert graph.query_calls, (
        "the leg never consulted the graph at all for an unserved label — an "
        "Object read would return nothing from the dense leg, because the "
        "record has no `embedding_vec` column for it")
    assert not any(
        e.get("mechanism") == MECHANISM_PGVECTOR
        for e in trace if e["leg"] == "vector"), (
        f"an unserved label must not record a pgvector answer: {trace}")


def test_11642_a_pgvector_failure_is_a_named_scan_fallback():
    """A record that does not answer is the NAMED fallback, not a silent empty.

    ``#4999``'s whole subject: a leg that keeps working more expensively while
    nothing says so. The Postgres leg failing must record ``scan_fallback`` and
    let the graph answer — the payload is still in the graph, so the rows are
    still there to be found.
    """
    class _Graph:
        """No in-graph vector index — which is a post-#11642 store's real state
        (`_ensure_vector_index_api` retires it), so the INDEX attempt fails and
        the brute-force scan is the branch that answers."""

        # A class attribute on a FAKE, not a mutable default anyone shares: the
        # `_record_vector`/`run_vector_query` seam reads it off the instance and
        # never mutates it. Annotated `ClassVar` — rather than a noqa
        # suppression — so the exemption states what it is.
        result_set: ClassVar[list[tuple[str, float]]] = [("p1", 0.9)]

        def query(self, cypher, params=None, timeout=None):
            if "CALL db.idx.vector.queryNodes" in cypher:
                raise RuntimeError(
                    "Procedure `db.idx.vector.queryNodes` is not registered")
            return self

    def _pg(entity_type, query_vec, limit, excluded_statuses=None):
        raise RuntimeError("the record did not answer")

    trace: list[dict] = []
    out = run_vector_query(
        _Graph(), [0.0] * 8, limit=5, is_embedded=False,
        entity_type="point", leg_trace=trace, pg_vector=_pg)
    assert [pid for pid, _ in out] == ["p1"], out
    mechanism = next(
        (e.get(VECTOR_MECHANISM_KEY) for e in trace if e["leg"] == "vector"),
        None)
    assert mechanism == MECHANISM_SCAN_FALLBACK, (
        f"a failed record leg must announce the fallback, got {mechanism}: "
        f"{trace}")


# ── run_fts_query ───────────────────────────────────────────────────────────

class TestRunFtsQuery:
    """run_fts_query — full-text search via FalkorDB FTS index."""

    def test_graph_raises_returns_empty(self):
        """graph.query raises → [] with no crash."""
        graph = SimpleMockGraph(raise_on_query=RuntimeError("Connection refused"))
        result = run_fts_query(graph, "test query")
        assert result == []

    def test_index_not_found_returns_empty(self):
        """Index missing → graceful []."""
        graph = SimpleMockGraph(raise_on_query=Exception("FTS index not found"))
        result = run_fts_query(graph, "test query")
        assert result == []

    def test_index_does_not_exist_returns_empty(self):
        """Alternate phrasing 'does not exist' → graceful []."""
        graph = SimpleMockGraph(
            raise_on_query=Exception("vector index does not exist for label Point")
        )
        result = run_fts_query(graph, "test query")
        assert result == []

    def test_normal_fts_query_returns_ranked_results(self):
        """Valid FTS results → list of (id, float_score) tuples."""
        graph = SimpleMockGraph(result_set=[("p1", 0.95), ("p2", 0.80), ("p3", 0.60)])

        result = run_fts_query(graph, "test", limit=5)

        assert len(result) == 3
        assert result[0] == ("p1", 0.95)
        assert result[1] == ("p2", 0.80)
        assert result[2] == ("p3", 0.60)

    def test_fts_query_timeout_logs_but_returns_results(self):
        """#561: query exceeding timeout_ms returns its results (latency
        warning only, not a discard)."""
        graph = SimpleMockGraph(result_set=[("p1", 0.9)])

        with mock.patch("time.monotonic", side_effect=[0.0, 2.0, 3.0]):
            result = run_fts_query(graph, "test", timeout_ms=500)

        assert result == [("p1", 0.9)]

    def test_entity_type_event_uses_eventid(self):
        """entity_type='event' → Event label + eventId field."""
        graph = SimpleMockGraph(result_set=[("evt-1", 0.9)])

        result = run_fts_query(graph, "test", entity_type="event")

        assert len(result) == 1
        assert result[0][0] == "evt-1"
        cypher = graph.query_calls[0][0]
        assert "node.eventId" in cypher
        assert "Event" in cypher

    def test_entity_type_subject_uses_id(self):
        """entity_type='subject' → Subject + id field."""
        graph = SimpleMockGraph(result_set=[("sub-1", 0.8)])

        result = run_fts_query(graph, "test", entity_type="subject")  # noqa: F841

        cypher = graph.query_calls[0][0]
        assert "node.id" in cypher
        assert "Subject" in cypher

    def test_entity_type_operator_uses_contains(self):
        """entity_type='operator' → Point label + is_operator CONTAINS branch."""
        graph = SimpleMockGraph(result_set=[("op-1", 1.0)])

        result = run_fts_query(graph, "label", entity_type="operator")

        assert len(result) == 1
        assert result[0] == ("op-1", 1.0)
        cypher = graph.query_calls[0][0]
        assert "MATCH (n:Point)" in cypher
        assert "n.is_operator = true" in cypher
        assert "CONTAINS" in cypher

    def test_empty_result_set_returns_empty(self):
        """FTS returns zero rows → []."""
        graph = SimpleMockGraph(result_set=[])

        result = run_fts_query(graph, "test")

        assert result == []

    def test_entity_type_document_uses_source_label_and_url(self):
        """D10 (#5026): a document is a :Source, so entity_type='document'
        queries queryNodes('Source') and returns node.url."""
        graph = SimpleMockGraph(result_set=[("doc-1", 0.9)])

        result = run_fts_query(graph, "test", entity_type="document")

        assert len(result) == 1
        assert result[0][0] == "doc-1"
        cypher = graph.query_calls[0][0]
        assert "queryNodes('Source'" in cypher
        assert "node.url" in cypher

    def test_entity_type_object_uses_object_label(self):
        """#193: entity_type='object' → queryNodes('Object') + node.id."""
        graph = SimpleMockGraph(result_set=[("obj-1", 0.8)])

        result = run_fts_query(graph, "test", entity_type="object")

        assert len(result) == 1
        assert result[0][0] == "obj-1"
        cypher = graph.query_calls[0][0]
        assert "queryNodes('Object'" in cypher
        assert "node.id" in cypher

    def test_entity_type_source_uses_source_label_and_url(self):
        """#193 + #448: entity_type='source' → queryNodes('Source') + node.url."""
        graph = SimpleMockGraph(result_set=[("src-1", 0.7)])

        result = run_fts_query(graph, "test", entity_type="source")

        assert len(result) == 1
        assert result[0][0] == "src-1"
        cypher = graph.query_calls[0][0]
        assert "queryNodes('Source'" in cypher
        assert "node.url" in cypher


# ── run_structural_query ────────────────────────────────────────────────────

class TestRunStructuralQuery:
    """run_structural_query — kind/context filtering via range indexes."""

    def test_kind_and_context_gives_full_score(self):
        """Both kind and context match → score=1.0."""
        graph = SimpleMockGraph(result_set=[("p1",), ("p2",)])

        result = run_structural_query(graph, kind="statement")

        assert len(result) == 2
        assert result[0][1] == 1.0
        assert result[1][1] == 1.0

    def test_kind_match_scores_exact(self):
        """Kind filter → score=1.0 (exact match; structural runs only with a
        kind — the no-kind broad-scan 0.5 branch is unreachable, the query
        returns [] when no conditions exist)."""
        graph = SimpleMockGraph(result_set=[("p1",)])

        result = run_structural_query(graph, kind="decision")

        assert result[0][1] == 1.0

    def test_no_kind_returns_empty(self):
        """P2 #49: context removed — no kind → [] (no filters to apply)."""
        graph = SimpleMockGraph(result_set=[("p1",)])

        result = run_structural_query(graph, kind=None)

        assert result == []

    def test_no_kind_and_no_context_returns_empty(self):
        """Neither kind nor context → [] (no filters to apply)."""
        graph = SimpleMockGraph()

        result = run_structural_query(graph, kind=None)

        assert result == []

    def test_graph_raises_returns_empty(self):
        """graph.query raises → []."""
        graph = SimpleMockGraph(raise_on_query=RuntimeError("DB connection lost"))
        result = run_structural_query(graph, kind="statement")
        assert result == []


    def test_entity_type_source_uses_url(self):
        """#149: entity_type='source' → RETURN n.url (url is canonical key)."""
        graph = SimpleMockGraph(result_set=[("https://example.com/doc.pdf",)])

        result = run_structural_query(
            graph, kind="pdf", entity_type="source",
        )

        assert result[0][0] == "https://example.com/doc.pdf"
        cypher = graph.query_calls[0][0]
        assert "RETURN n.url" in cypher
        assert "n.sourceKind" in cypher
        assert "MATCH (n:Source)" in cypher

    def test_entity_type_event_uses_eventkind(self):
        """entity_type='event' → eventKind + eventId."""
        graph = SimpleMockGraph(result_set=[("evt-1",)])

        result = run_structural_query(
            graph, kind="transcript", entity_type="event",
        )

        assert result[0][0] == "evt-1"
        cypher = graph.query_calls[0][0]
        assert "n.eventKind" in cypher
        assert "n.eventId" in cypher
        assert "MATCH (n:Event)" in cypher

    def test_entity_type_point_kind_is_factored_in(self):
        """P2 #49: for points, kind is included in WHERE clause (context removed)."""
        graph = SimpleMockGraph(result_set=[("p1",)])

        result = run_structural_query(
            graph, kind="statement", entity_type="point",
        )

        cypher = graph.query_calls[0][0]
        assert "n.pointKind" in cypher
        assert "n.context" not in cypher
        assert result[0][1] == 1.0

    def test_entity_type_subject_ignores_context_for_filtering_but_not_score(self):
        """For subject, context is NOT in the Cypher WHERE, but score is 1.0.

        Because run_structural_query checks truthiness of (kind and context)
        for scoring, not whether context was applied to the query. For subject
        with kind="person", context="ignored-context": both are truthy → 1.0.
        """
        graph = SimpleMockGraph(result_set=[("sub-1",)])

        result = run_structural_query(
            graph, kind="person", entity_type="subject",
        )

        cypher = graph.query_calls[0][0]
        assert "context" not in cypher
        # Score is 1.0 because both kind + context are truthy, even though
        # context filter wasn't applied to the query (non-point type).
        assert result[0][1] == 1.0

    def test_limit_param_is_passed_to_query(self):
        """limit is passed as a Cypher param."""
        graph = SimpleMockGraph(result_set=[("p1",), ("p2",)])

        run_structural_query(graph, kind="statement", limit=5)

        assert graph.query_calls[0][1]["limit"] == 5

    def test_entity_type_operator_uses_point_label_and_is_operator(self):
        """#193: entity_type='operator' → MATCH (n:Point) + is_operator=true + op_type."""
        graph = SimpleMockGraph(result_set=[("op-1",)])

        result = run_structural_query(graph, kind="IMPL", entity_type="operator")

        assert result[0][0] == "op-1"
        assert result[0][1] == 1.0
        cypher = graph.query_calls[0][0]
        assert "MATCH (n:Point)" in cypher
        assert "n.is_operator = true" in cypher
        assert "n.op_type" in cypher
        assert "RETURN n.id" in cypher


class TestExpandStructuralHops:
    """R4 — 1-2 hop IMPL/NAND expansion on text hits (graph as recall
    amplifier). Hop-1 = 1.0, hop-2 = 0.5 (the run_structural_query
    exact/partial-match convention)."""

    def test_hop1_direct_neighbor_full_score(self):
        graph = SimpleMockGraph(result_set=[("p-peer", 1)])
        result = expand_structural_hops(graph, ["p-seed"])
        assert result == [("p-peer", 1.0)]
        cypher = graph.query_calls[0][0]
        assert "[:IMPL|NAND*1..2]" in cypher
        assert "n.is_operator <> true" in cypher
        assert "ORDER BY hops" in cypher
        assert "LIMIT $limit" in cypher

    def test_hop2_via_operator_partial_score(self):
        graph = SimpleMockGraph(result_set=[("p-peer", 2)])
        result = expand_structural_hops(graph, ["p-seed"])
        assert result == [("p-peer", 0.5)]

    def test_empty_seeds_short_circuits(self):
        graph = SimpleMockGraph(result_set=[("p1", 1)])
        assert expand_structural_hops(graph, []) == []
        assert graph.query_calls == []  # no graph round-trip

    def test_graph_raises_returns_empty(self):
        graph = SimpleMockGraph(raise_on_query=RuntimeError("DB connection lost"))
        assert expand_structural_hops(graph, ["p-seed"]) == []

    def test_terminal_status_clause_present_by_default(self):
        graph = SimpleMockGraph(result_set=[("p1", 1)])
        expand_structural_hops(graph, ["p-seed"])
        cypher = graph.query_calls[0][0]
        assert "n.status" in cypher

    def test_include_terminal_omits_status_clause(self):
        graph = SimpleMockGraph(result_set=[("p1", 1)])
        expand_structural_hops(graph, ["p-seed"], excluded_statuses=())
        cypher = graph.query_calls[0][0]
        assert "n.status" not in cypher

    def test_limit_param_passed(self):
        graph = SimpleMockGraph(result_set=[("p1", 1)])
        expand_structural_hops(graph, ["p-seed"], limit=5)
        assert graph.query_calls[0][1]["limit"] == 5

    def test_seeds_param_passed(self):
        graph = SimpleMockGraph(result_set=[("p1", 1)])
        expand_structural_hops(graph, ["p-a", "p-b"])
        assert graph.query_calls[0][1]["seeds"] == ["p-a", "p-b"]


# ── Cross-cutting edge cases ────────────────────────────────────────────────

class TestCrossCutting:
    """Edge cases spanning multiple engine functions."""

    def test_empty_query_vec_plus_no_query_skips_fts_and_vector(self):
        """Neither query nor query_vec → only structural runs."""
        graph = StrategyControlledGraph({
            "pointKind": ([("s1",)], None),
        })

        result = degradation_chain(
            graph, query=None, kind="statement", query_vec=[], strategies={"fts": True, "vector": True, "structural": True},
        )

        assert "structural" in result
        assert "fts" not in result
        assert "vector" not in result

    def test_run_fts_query_empty_string_query(self):
        """Empty string query still sent to FTS (classification is upstream)."""
        graph = SimpleMockGraph(result_set=[])

        result = run_fts_query(graph, "")

        assert result == []
        assert len(graph.query_calls) == 1

    def test_structural_only_strategy_ignores_fts_vector_flags(self):
        """When only structural is enabled, FTS+vector are not called."""
        graph = SimpleMockGraph(result_set=[("p1",)])

        result = degradation_chain(
            graph, query="test", kind="stmt", query_vec=[0.1] * 384,
            strategies={"fts": False, "vector": False, "structural": True},
        )

        # kind="stmt" → score=1.0 (exact kind match)
        assert result == {"structural": [("p1", 1.0)]}


# ── get_relationships ──────────────────────────────────────────────────────

class TestGetRelationships:
    """get_relationships — operator-edge batch fetch for Points (#141).

    Handles direction inference, multiple operator types, predicate/
    mechanism/operator_id fields, error handling, empty inputs.
    """

    # Row shape from the Cypher RETURN clause (9 columns):
    # n.id, mechanism, predicate, operator_id, related_id, related_kind,
    # related_content, n_idx, other_idx
    OUTGOING_ROW = (
        "p1", "IMPL", "supports", "op-1", "p2", "statement",
        "related content", 0, 0,
    )
    INCOMING_ROW = (
        "p1", "NAND", "contradicts", "op-2", "p3", "hypothesis",
        "other content", 1, 0,
    )

    def test_empty_input_returns_empty_dict(self):
        """No point_ids → {} and no DB query is issued."""
        graph = SimpleMockGraph()
        result = get_relationships(graph, [])
        assert result == {}
        assert graph.query_calls == []

    def test_point_with_no_operators_returns_empty_list(self):
        """Graph returns no rows → every requested point maps to [] ."""
        graph = SimpleMockGraph(result_set=[])
        result = get_relationships(graph, ["p1", "p2"])
        assert result == {"p1": [], "p2": []}

    def test_outgoing_impl_direction(self):
        """n_idx=0 → direction='outgoing'; full output shape is populated."""
        graph = SimpleMockGraph(result_set=[self.OUTGOING_ROW])
        result = get_relationships(graph, ["p1"])
        assert result["p1"] == [{
            "predicate": "supports",
            "mechanism": "IMPL",
            "related_id": "p2",
            "related_kind": "statement",
            "related_content": "related content",
            "direction": "outgoing",
            "operator_id": "op-1",
        }]

    def test_incoming_nand_direction(self):
        """n_idx>0 → direction='incoming'; mechanism/operator_id preserved."""
        graph = SimpleMockGraph(result_set=[self.INCOMING_ROW])
        result = get_relationships(graph, ["p1"])
        assert result["p1"][0]["direction"] == "incoming"
        assert result["p1"][0]["mechanism"] == "NAND"
        assert result["p1"][0]["operator_id"] == "op-2"
        assert result["p1"][0]["related_id"] == "p3"

    def test_hasp_part_edge(self):
        """hasPart composition edges are surfaced with their mechanism."""
        row = ("p1", "hasPart", "contains", "op-3", "p4", "statement", "child", 0, 0)
        graph = SimpleMockGraph(result_set=[row])
        result = get_relationships(graph, ["p1"])
        assert result["p1"][0]["mechanism"] == "hasPart"
        assert result["p1"][0]["direction"] == "outgoing"
        assert result["p1"][0]["predicate"] == "contains"

    def test_multiple_points_in_batch(self):
        """Each point in the batch gets its own relationship list."""
        rows = [
            ("p1", "IMPL", "supports", "op-1", "p2", "statement", "c1", 0, 0),
            ("p2", "NAND", "contradicts", "op-2", "p3", "hypothesis", "c2", 1, 0),
        ]
        graph = SimpleMockGraph(result_set=rows)
        result = get_relationships(graph, ["p1", "p2"])
        assert len(result["p1"]) == 1
        assert len(result["p2"]) == 1
        assert result["p1"][0]["related_id"] == "p2"
        assert result["p1"][0]["direction"] == "outgoing"
        assert result["p2"][0]["related_id"] == "p3"
        assert result["p2"][0]["direction"] == "incoming"

    def test_graph_failure_returns_empty_lists_gracefully(self):
        """graph.query raises → per-point empty lists, no crash."""
        graph = SimpleMockGraph(raise_on_query=RuntimeError("Connection refused"))
        result = get_relationships(graph, ["p1", "p2"])
        assert result == {"p1": [], "p2": []}

    def test_mechanism_defaults_to_impl_when_missing(self):
        """None mechanism/predicate/kind/content → safe defaults."""
        row = ("p1", None, None, "op-1", "p2", None, None, 0, 0)
        graph = SimpleMockGraph(result_set=[row])
        result = get_relationships(graph, ["p1"])
        entry = result["p1"][0]
        assert entry["mechanism"] == "IMPL"
        assert entry["predicate"] == ""
        assert entry["related_kind"] == ""
        assert entry["related_content"] == ""

    def test_related_content_truncated_to_200_chars(self):
        """related_content longer than 200 chars is truncated."""
        row = ("p1", "IMPL", "supports", "op-1", "p2", "statement", "x" * 500, 0, 0)
        graph = SimpleMockGraph(result_set=[row])
        result = get_relationships(graph, ["p1"])
        assert len(result["p1"][0]["related_content"]) == 200

    def test_row_missing_index_columns_defaults_to_incoming(self):
        """Short row (no idx columns) → n_idx=None → direction='incoming'."""
        row = ("p1", "IMPL", "supports", "op-1", "p2", "statement", "content")
        graph = SimpleMockGraph(result_set=[row])
        result = get_relationships(graph, ["p1"])
        assert result["p1"][0]["direction"] == "incoming"

    def test_row_for_unrequested_point_is_dropped(self):
        """Rows whose pid was not requested are filtered out."""
        graph = SimpleMockGraph(result_set=[self.OUTGOING_ROW])  # row is for "p1"
        result = get_relationships(graph, ["p9"])
        assert result == {"p9": []}

    def test_query_receives_ids_param_and_operator_edge_patterns(self):
        """Cypher covers IMPL|NAND|hasPart operator edges + ids param.

        #6976: the anchor is swept ONCE PER EPISTEMIC LABEL (id-anchored, so
        each keeps its (label, id) range index) and neither endpoint of the
        expansion is narrowed to `:Point` — a re-typed endpoint or a hub on its
        own layer must not read as isolated.
        """
        graph = SimpleMockGraph(result_set=[])
        get_relationships(graph, ["p1", "p2"])
        assert len(graph.query_calls) == len(EPISTEMIC_LABELS)
        for label, (cypher, params, _kw) in zip(EPISTEMIC_LABELS,
                                               graph.query_calls, strict=False):
            assert f"MATCH (n:{label})" in cypher
            assert params == {"ids": ["p1", "p2"]}
            assert "IMPL|NAND|hasPart" in cypher
            assert "(other:Point)" not in cypher
            assert "is_operator:true" not in cypher
            assert "WITH n" in cypher


# ── filter_by_relationship / filter_by_traversal_predicate (#148) ───────────
# Operators are stored as :Point {is_operator:true} — no Operator label exists.
# Both filters must map operator→Point label + is_operator=true WHERE clause,
# and bail early with a warning for non-Point entity types.

class TestFilterByRelationshipEntityType:
    """entity_type handling in filter_by_relationship (#148)."""

    def test_operator_entity_type_maps_to_point_label(self):
        """operator → MATCH (n:Point) + is_operator=true, never :Operator."""
        graph = SimpleMockGraph(result_set=[("op1",), ("op3",)])

        result = filter_by_relationship(
            graph, ["op1", "op2", "op3"], "contains", "t1", entity_type="operator",
        )

        assert result == ["op1", "op3"]
        cypher = graph.query_calls[0][0]
        assert "MATCH (n:Point)" in cypher
        assert "n.is_operator = true" in cypher
        assert ":Operator" not in cypher

    def test_point_entity_type_unchanged(self):
        """point → MATCH (n:Point) without is_operator clause (regression guard)."""
        graph = SimpleMockGraph(result_set=[("p1",)])

        result = filter_by_relationship(graph, ["p1"], "contains", "t1")

        assert result == ["p1"]
        cypher = graph.query_calls[0][0]
        assert "MATCH (n:Point)" in cypher
        assert "n.is_operator = true" not in cypher

    def test_operator_entity_type_keeps_target_map(self):
        """operator target node t matches the Point label by id."""
        graph = SimpleMockGraph(result_set=[("op1",)])

        filter_by_relationship(
            graph, ["op1"], "contains", "op9", entity_type="operator",
        )

        cypher = graph.query_calls[0][0]
        assert "t:Point {id: $tid}" in cypher

    @pytest.mark.parametrize("bad_type", ["event", "subject", "source", "document", "object"])
    def test_unsupported_types_return_empty_with_warning(self, bad_type, caplog):
        """Non-Point entity types → [] + warning, no DB round-trip."""
        graph = SimpleMockGraph(result_set=[("p1",)])

        with caplog.at_level(logging.WARNING, logger="tortoise.search_engine"):
            result = filter_by_relationship(
                graph, ["p1"], "contains", "t1", entity_type=bad_type,
            )

        assert result == []
        assert graph.query_calls == [], "should bail before hitting the graph"
        assert any("not supported" in r.message for r in caplog.records)


class TestFilterByTraversalPredicateEntityType:
    """entity_type handling in filter_by_traversal_predicate (#148)."""

    def test_operator_entity_type_maps_to_point_label(self):
        """operator → MATCH (n:Point) + is_operator=true, never :Operator."""
        graph = SimpleMockGraph(result_set=[("op2",), ("op4",)])

        result = filter_by_traversal_predicate(
            graph, ["op1", "op2", "op3", "op4"], "contains", entity_type="operator",
        )

        assert result == ["op2", "op4"]
        cypher = graph.query_calls[0][0]
        assert "MATCH (n:Point)" in cypher
        assert "n.is_operator = true" in cypher
        assert ":Operator" not in cypher

    def test_point_entity_type_unchanged(self):
        """point → MATCH (n:Point) without is_operator clause (regression guard)."""
        graph = SimpleMockGraph(result_set=[("p1",)])

        result = filter_by_traversal_predicate(graph, ["p1"], "contains")

        assert result == ["p1"]
        cypher = graph.query_calls[0][0]
        assert "MATCH (n:Point)" in cypher
        assert "n.is_operator = true" not in cypher

    @pytest.mark.parametrize("bad_type", ["event", "subject", "source", "document", "object"])
    def test_unsupported_types_return_empty_with_warning(self, bad_type, caplog):
        """Non-Point entity types → [] + warning, no DB round-trip."""
        graph = SimpleMockGraph(result_set=[("p1",)])

        with caplog.at_level(logging.WARNING, logger="tortoise.search_engine"):
            result = filter_by_traversal_predicate(
                graph, ["p1"], "contains", entity_type=bad_type,
            )

        assert result == []
        assert graph.query_calls == [], "should bail before hitting the graph"
        assert any("not supported" in r.message for r in caplog.records)


# ------------------------------------------------------------------ #125 Document FTS + backfill


@pytest.mark.skipif(not FALKORDB_AVAILABLE, reason="FalkorDB not available")
def test_document_fts_index_created():
    """#125 / D10: the document _searchText FTS index exists after projection
    init. D10 (ONTOLOGY v3.15 §4.4): a document is a :Source, so the FTS leg
    rides the Source label (the :Document label is retired)."""
    from tortoise.projection import FalkorProjection
    proj = FalkorProjection.from_uri(
        _current_uri(), graph_name=f"test_seg_fts_{os.urandom(4).hex()}")
    proj.g.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
    proj._ensure_indexes()
    # db.indexes() output: [label, properties, ...] — label is col 0, props col 1
    rows = proj.g.query("CALL db.indexes()").result_set
    found = any(r[0] == "Source" and "_searchText" in r[1] for r in rows)
    proj.close()
    assert found, f"Source _searchText FTS index missing: {rows[:3]}"


@pytest.mark.skipif(not FALKORDB_AVAILABLE, reason="FalkorDB not available")
def test_backfill_document_search_text():
    """#125 / D10: backfill sets _searchText=title on pre-existing document
    Sources. D10 (ONTOLOGY v3.15 §4.4): the document node is a :Source keyed
    ``url``, so the fixture creates a doc Source and the backfill (which
    targets Sources with ``documentKind IS NOT NULL``) picks it up."""
    from tortoise.projection import FalkorProjection
    proj = FalkorProjection.from_uri(
        _current_uri(), graph_name=f"test_seg_fts_{os.urandom(4).hex()}")
    proj.g.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
    # Create a document Source WITHOUT _searchText (simulating pre-125)
    proj.g.query(
        "CREATE (s:Source {url:'old-1', id:'old-1', title:'Old Doc', "
        "documentKind:'transcript'})"
    )
    n = proj.backfill_document_search_text()
    rows = proj.g.query("MATCH (s:Source {url:'old-1'}) RETURN s._searchText").result_set
    proj.close()
    assert n >= 1, f"backfill returned {n}"
    assert rows and rows[0][0] == "Old Doc", rows


@pytest.mark.skipif(not FALKORDB_AVAILABLE, reason="FalkorDB not available")
def test_document_fts_search_by_topic():
    """#125 / D10: document FTS on _searchText returns docs matching a topic.
    D10 (ONTOLOGY v3.15 §4.4): the document node is a :Source keyed ``url``,
    so the fixture creates a doc Source; the ``document`` entity_type is still
    the surface under test (a document is a Source, not a separate label)."""
    from tortoise.projection import FalkorProjection  # noqa: I001
    import tortoise.search_engine as se
    proj = FalkorProjection.from_uri(
        _current_uri(), graph_name=f"test_seg_fts_{os.urandom(4).hex()}")
    proj.g.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
    proj._ensure_indexes()
    proj.g.query(
        "CREATE (s:Source {url:'doc-t1', id:'doc-t1', title:'Licensing Talk', "
        "documentKind:'transcript', _searchText:'Licensing Talk Compared AGPL licenses'})"
    )
    try:
        # FTS query by topic word (in _searchText)
        hits = se.run_fts_query(proj.g, "AGPL", entity_type="document")
        ids = [h[0] for h in hits]
        assert "doc-t1" in ids, f"FTS did not return doc-t1: {hits}"
        # Structural query by documentKind
        s_hits = se.run_structural_query(proj.g, kind="transcript", context=None, entity_type="document")
        assert any(h[0] == "doc-t1" for h in s_hits), f"structural miss: {s_hits}"
    finally:
        proj.close()


@pytest.mark.skipif(not FALKORDB_AVAILABLE, reason="FalkorDB not available")
def test_document_structural_topic_any():
    """#125 + D10 (#5026): any() list filter matches topics on document Sources."""
    from tortoise.projection import FalkorProjection
    proj = FalkorProjection.from_uri(
        _current_uri(), graph_name=f"test_seg_fts_{os.urandom(4).hex()}")
    proj.g.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
    proj.g.query(
        "CREATE (d:Source {url:'doc-a', id:'doc-a', topics:['licensing','AGPL'], documentKind:'transcript'})"
    )
    try:
        rows = proj.g.query(
            "MATCH (d:Source) WHERE any(t IN d.topics WHERE t = 'licensing') RETURN d.url"
        ).result_set
        assert any(r[0] == "doc-a" for r in rows), rows
    finally:
        proj.close()


# ── EP variance / contestation (#contested-flag) ────────────────────────────

class TestAnnotateEpContestation:
    def test_variance_and_contested_from_persisted_alpha_beta(self):
        """annotate_ep_batch computes the TRUE EP posterior variance from
        persisted ep_alpha/ep_beta (not the structural nand-ratio) and flags
        contested claims — but only when EP actually ran."""
        from tortoise.search_engine import annotate_ep_batch, _beta_variance  # noqa: I001
        graph = SimpleMockGraph(result_set=[
            # heavily contested: α=β=2 → v = 4/(16·5) = 0.05 > 0.04
            ("c1", 2, 2, 0.5, 2.0, 2.0, True),
            # tight posterior: α=β=10 → v ≈ 0.0119 < 0.04
            ("c2", 2, 0, 0.0, 10.0, 10.0, True),
            # uncalibrated (no persisted α/β): defaults 1/1 → v = 1/12, but
            # has_ep=False → NOT contested (unmeasured ≠ contested)
            ("c3", 0, 0, 0.0, 1.0, 1.0, False),
        ])
        out = annotate_ep_batch(graph, ["c1", "c2", "c3"])

        assert out["c1"].variance == round(_beta_variance(2.0, 2.0), 6) == 0.05
        assert out["c1"].contested is True
        # structural ratio is still reported separately (backward compat)
        assert out["c1"].contention == 0.5

        assert out["c2"].variance == round(_beta_variance(10.0, 10.0), 6)
        assert out["c2"].contested is False

        # uncalibrated: variance math is computed but the flag stays off
        assert out["c3"].variance == round(1 / 12, 6)
        assert out["c3"].contested is False

    def test_search_result_dict_exposes_variance_and_contested(self):
        """SearchResult.to_dict() surfaces ep.variance + ep.contested so
        agents get a first-class 'this claim is contested' flag."""
        from tortoise.search_engine import SearchResult, SearchScores, EpBreakdown, EpEvidence  # noqa: I001
        r = SearchResult(
            id="p1", content="x", point_kind="statement",
            scores=SearchScores(rrf=0.03),
            ep=EpBreakdown(confidence_mean=0.6,
                           evidence=EpEvidence(impl_count=2, nand_count=2, total=4),
                           contention=0.5, variance=0.05, contested=True),
        )
        d = r.to_dict()
        assert d["ep"]["variance"] == 0.05
        assert d["ep"]["contested"] is True
        assert d["ep"]["contention"] == 0.5  # structural ratio still present


# ── #249: connection-level timeout + circuit breaker ────────────────────────


class TestConnectionTimeoutAndCircuitBreaker:
    """#249 — real connection-level timeout + per-strategy circuit breaker."""

    QUERY_VEC = [0.1] * 384

    # ── Driver-level timeout is actually passed ─────────────────────

    def test_fts_query_passes_timeout_to_driver(self):
        """run_fts_query forwards timeout_ms to graph.query(timeout=...)."""
        graph = SimpleMockGraph(result_set=[("p1", 0.9)])

        run_fts_query(graph, "test", timeout_ms=500)

        assert len(graph.query_calls) == 1
        assert graph.query_calls[0][2] == {"timeout": 500}

    def test_vector_query_passes_timeout_to_driver(self):
        """run_vector_query forwards timeout_ms to graph.query(timeout=...)."""
        graph = SimpleMockGraph(result_set=[("a",)])

        run_vector_query(graph, self.QUERY_VEC, timeout_ms=500, is_embedded=False)

        assert len(graph.query_calls) == 1
        assert graph.query_calls[0][2] == {"timeout": 500}

    def test_operator_fts_query_passes_timeout_to_driver(self):
        """Operator path (Point CONTAINS) also forwards the timeout."""
        graph = SimpleMockGraph(result_set=[("op-1", 1.0)])

        run_fts_query(graph, "lookup", entity_type="operator", timeout_ms=300)

        assert len(graph.query_calls) == 1
        assert graph.query_calls[0][2] == {"timeout": 300}

    # ── Breaker trips and short-circuits ────────────────────────────

    def test_breaker_trips_after_three_failures(self):
        """3 consecutive failures open the breaker; the 4th call never hits DB."""
        failing = SimpleMockGraph(raise_on_query=RuntimeError("Connection refused"))

        for _ in range(3):
            assert run_fts_query(failing, "test") == []

        # Breaker OPEN → short-circuit without touching the DB
        healthy = SimpleMockGraph(result_set=[("p1", 0.9)])
        result = run_fts_query(healthy, "test")
        assert result == []
        assert healthy.query_calls == []

    def test_breaker_allow_returns_false_when_open(self):
        """_breaker_allow reflects the OPEN state."""
        failing = SimpleMockGraph(raise_on_query=RuntimeError("boom"))
        for _ in range(3):
            run_fts_query(failing, "test")
        assert _breaker("fts").is_open()
        assert not _breaker_allow("fts")

    def test_breaker_success_resets_failures(self):
        """A success clears the failure count — no trip on the 3rd failure."""
        failing = SimpleMockGraph(raise_on_query=RuntimeError("boom"))
        run_fts_query(failing, "test")
        run_fts_query(failing, "test")  # 2 failures

        ok = SimpleMockGraph(result_set=[("p1", 0.9)])
        assert run_fts_query(ok, "test") == [("p1", 0.9)]  # success resets

        # One more failure is only the 1st of a new streak → still CLOSED
        assert run_fts_query(failing, "test") == []
        still_ok = SimpleMockGraph(result_set=[("p2", 0.8)])
        assert run_fts_query(still_ok, "test") == [("p2", 0.8)]

    def test_breaker_half_open_probe_allowed_after_cooldown(self):
        """After cooldown expiry a probe query is let through; success closes."""
        failing = SimpleMockGraph(raise_on_query=RuntimeError("boom"))
        for _ in range(3):
            run_fts_query(failing, "test")
        assert _breaker("fts").is_open()

        # Expire the cooldown → HALF_OPEN → one probe allowed through
        _breaker("fts")._open_until = time.monotonic() - 1.0
        assert not _breaker("fts").is_open()

        ok = SimpleMockGraph(result_set=[("p1", 0.9)])
        assert run_fts_query(ok, "test") == [("p1", 0.9)]
        assert len(ok.query_calls) == 1  # probe hit the DB

        # Probe success closed the breaker — normal operation resumes
        more = SimpleMockGraph(result_set=[("p2", 0.7)])
        assert run_fts_query(more, "test") == [("p2", 0.7)]
        assert not _breaker("fts").is_open()

    def test_vector_breaker_trips_independently(self):
        """Vector strategy has its own breaker — FTS failures don't trip it."""
        failing = SimpleMockGraph(raise_on_query=RuntimeError("boom"))
        for _ in range(3):
            assert run_vector_query(failing, self.QUERY_VEC, is_embedded=True) == []

        # vector breaker OPEN, fts breaker still CLOSED
        assert _breaker("vector").is_open()
        assert not _breaker("fts").is_open()

        ok = SimpleMockGraph(result_set=[("p1", 0.9)])
        assert run_fts_query(ok, "test") == [("p1", 0.9)]


class TestCircuitBreakerReviewFixes:
    """Regression tests for the #249 code-review findings (P1-1/P1-2/P1-3, P2-2)."""

    QUERY_VEC = [0.1] * 384

    # ── P1-1: benign index-missing must NOT trip the breaker ─────────

    def test_fts_index_not_found_does_not_trip_breaker(self):
        """Embedded mode (no FTS index) → benign degrade, breaker stays CLOSED.

        Pre-fix: 3 index-not-found queries opened the breaker permanently,
        silently disabling FTS for all labels in the default dev mode.
        """
        no_index = SimpleMockGraph(raise_on_query=Exception("FTS index not found"))
        for _ in range(5):
            assert run_fts_query(no_index, "test") == []
        assert not _breaker("fts").is_open()

        # A healthy query still works
        ok = SimpleMockGraph(result_set=[("p1", 0.9)])
        assert run_fts_query(ok, "test") == [("p1", 0.9)]

    # ── P1-2: one logical query counts at most once ──────────────────

    def test_vector_fallthrough_counts_single_failure(self):
        """HNSW hard-fail + brute-force fail = ONE failure, not two."""
        # HNSW raises non-benign, brute-force also raises → both paths fail
        # (StrategyControlledGraph keeps raising on every call)
        graph = StrategyControlledGraph({
            "queryNodes":        (None, RuntimeError("Connection refused")),
            "euclideanDistance": (None, RuntimeError("Connection refused")),
        })
        run_vector_query(graph, self.QUERY_VEC, is_embedded=False)
        run_vector_query(graph, self.QUERY_VEC, is_embedded=False)

        # 2 logical calls = 2 failures (would be 4 pre-fix) → breaker NOT tripped
        assert _breaker("vector")._fails == 2
        assert not _breaker("vector").is_open()

        # Third logical call trips it
        run_vector_query(graph, self.QUERY_VEC, is_embedded=False)
        assert _breaker("vector").is_open()

    # ── P1-3: structural strategy is guarded ─────────────────────────

    def test_structural_query_passes_timeout_to_driver(self):
        """run_structural_query forwards timeout_ms to the driver."""
        graph = SimpleMockGraph(result_set=[("s1", 1.0)])
        run_structural_query(graph, "feature", timeout_ms=250)
        assert len(graph.query_calls) == 1
        assert graph.query_calls[0][2] == {"timeout": 250}

    def test_structural_breaker_trips_on_hard_failures(self):
        """Structural strategy short-circuits after consecutive hard failures."""
        failing = SimpleMockGraph(raise_on_query=RuntimeError("Connection refused"))
        for _ in range(3):
            assert run_structural_query(failing, "feature") == []
        assert _breaker("structural").is_open()

        healthy = SimpleMockGraph(result_set=[("s1", 1.0)])
        assert run_structural_query(healthy, "feature") == []
        assert healthy.query_calls == []  # short-circuited, no DB hit

    # ── P2-2: single HALF_OPEN probe ─────────────────────────────────

    def test_half_open_allows_only_one_probe(self):
        """While one probe is in flight, concurrent callers are blocked."""
        failing = SimpleMockGraph(raise_on_query=RuntimeError("boom"))
        for _ in range(3):
            run_fts_query(failing, "test")
        _breaker("fts")._open_until = time.monotonic() - 1.0  # cooldown expired

        assert _breaker("fts").allow() is True   # first caller probes
        assert _breaker("fts").allow() is False  # second caller blocked

    def test_probe_failure_reopens_immediately(self):
        """A HALF_OPEN probe that fails re-opens the breaker."""
        failing = SimpleMockGraph(raise_on_query=RuntimeError("boom"))
        for _ in range(3):
            run_fts_query(failing, "test")
        _breaker("fts")._open_until = time.monotonic() - 1.0  # HALF_OPEN

        assert run_fts_query(failing, "test") == []  # probe fails
        assert _breaker("fts").is_open()              # re-opened

        # Still open — next call short-circuits without touching the DB
        healthy = SimpleMockGraph(result_set=[("p1", 0.9)])
        assert run_fts_query(healthy, "test") == []
        assert healthy.query_calls == []

    # ── Slow-path (timeout) trips the breaker ────────────────────────

    def test_slow_queries_log_but_do_not_trip_breaker(self):
        """#561: slow-but-successful queries return results and do NOT trip.

        The breaker trips on hard failures (driver-level timeout exceptions,
        connection errors) — a query that returned rows completed normally.
        """
        class SlowGraph:
            """Graph whose query() takes 600ms — slower than timeout_ms."""
            def __init__(self):
                self.query_calls = 0
            def query(self, cypher, params=None, timeout=None):
                self.query_calls += 1
                time.sleep(0.6)
                return MockResultSet([("p1", 0.9)])

        slow = SlowGraph()
        for _ in range(3):
            result = run_fts_query(slow, "test", timeout_ms=100)
            assert result == [("p1", 0.9)]  # #561: results kept
        assert not _breaker("fts").is_open()  # never tripped

    def test_driver_timeout_exception_trips_breaker(self):
        """A driver-level timeout surfaces as an exception → breaker failure.

        This is the wedge case: graph.query raises (server killed the slow
        query via the connection-level timeout) → counted toward tripping.
        """
        failing = SimpleMockGraph(raise_on_query=TimeoutError("Query timed out"))
        for _ in range(3):
            assert run_fts_query(failing, "test") == []
        assert _breaker("fts").is_open()


class TestBreakerProbeRecovery:
    """Regression: HALF_OPEN probes must never latch a strategy (#249 review P1).

    Every exit path after _breaker_allow must record an outcome so _probing
    clears; a benign degrade is normal completion (records success), not a
    failure, and never counts toward tripping.
    """

    QUERY_VEC = [0.1] * 384

    def test_structural_probe_success_recovers(self):
        """After OPEN, a successful structural probe closes the breaker."""
        failing = SimpleMockGraph(raise_on_query=RuntimeError("boom"))
        for _ in range(3):
            assert run_structural_query(failing, "feature") == []
        assert _breaker("structural").is_open()

        _breaker("structural")._open_until = time.monotonic() - 1.0  # HALF_OPEN
        healthy = SimpleMockGraph(result_set=[("s1", 1.0)])
        assert run_structural_query(healthy, "feature") == [("s1", 1.0)]

        # Probe success recorded -> breaker CLOSED, strategy keeps working
        assert not _breaker("structural").is_open()
        assert not _breaker("structural")._probing
        again = SimpleMockGraph(result_set=[("s2", 1.0)])
        assert run_structural_query(again, "feature") == [("s2", 1.0)]

    def test_structural_probe_no_conditions_recovers(self):
        """kind=None early return is normal completion — must not latch."""
        failing = SimpleMockGraph(raise_on_query=RuntimeError("boom"))
        for _ in range(3):
            assert run_structural_query(failing, "feature") == []
        _breaker("structural")._open_until = time.monotonic() - 1.0

        # kind=None -> no conditions -> early return [] (probe path)
        assert run_structural_query(SimpleMockGraph(), None) == []
        assert not _breaker("structural")._probing
        assert not _breaker("structural").is_open()

    def test_fts_benign_probe_does_not_latch(self):
        """A HALF_OPEN probe hitting benign index-not-found records success."""
        failing = SimpleMockGraph(raise_on_query=RuntimeError("boom"))
        for _ in range(3):
            assert run_fts_query(failing, "test") == []
        _breaker("fts")._open_until = time.monotonic() - 1.0

        no_index = SimpleMockGraph(raise_on_query=Exception("FTS index not found"))
        assert run_fts_query(no_index, "test") == []
        assert not _breaker("fts")._probing  # probe did NOT latch

        # And benign errors never count toward tripping
        for _ in range(5):
            run_fts_query(no_index, "test")
        assert not _breaker("fts").is_open()

    def test_vector_benign_errors_do_not_trip(self):
        """Vector index-not-found / no-embeddings degrade without tripping."""
        no_index = SimpleMockGraph(raise_on_query=Exception("vector index not found"))
        for _ in range(5):
            assert run_vector_query(no_index, self.QUERY_VEC, is_embedded=True) == []
        assert not _breaker("vector").is_open()

        no_emb = SimpleMockGraph(raise_on_query=Exception("embedding is null"))
        for _ in range(5):
            assert run_vector_query(no_emb, self.QUERY_VEC, is_embedded=True) == []
        assert not _breaker("vector").is_open()


# ── #5026 D10: document/source partition on EVERY retrieval leg ────────────

class TestSourceDocumentDiscriminator:
    """D10 (#5026): a document IS a :Source, and TWO :Source shapes coexist —
    the document node (``documentKind`` non-NULL) and the corpus/provenance
    Source (``documentKind`` NULL, ``sourceKind`` set). The three retrieval
    legs must agree on the partition:

        entity_type="document" ⟺ ``documentKind IS NOT NULL``
        entity_type="source"   ⟺ ``documentKind IS NULL``

    — the same axis as quota.py's ``documents`` meter and
    ``sdk.list_sources()``. Without the predicate the FTS leg (Source
    ``_searchText`` index) and the vector leg (Source label) return BOTH
    shapes, so a non-document Source consumes a pool slot before LIMIT."""

    QUERY_VEC = [0.1] * 384

    # ── FTS leg ──────────────────────────────────────────────────────

    def test_fts_document_discriminates(self):
        """entity_type='document' → node.documentKind IS NOT NULL, ahead of LIMIT."""
        graph = SimpleMockGraph(result_set=[("doc-1", 0.9)])
        run_fts_query(graph, "licensing", entity_type="document")
        cypher = graph.query_calls[0][0]
        assert "node.documentKind IS NOT NULL" in cypher
        # retrieval layer: the predicate is composed ahead of the LIMIT (a
        # post-filter after the limit would leave the pool slot consumed).
        assert cypher.index("documentKind") < cypher.index("LIMIT")

    def test_fts_source_discriminates(self):
        """entity_type='source' → node.documentKind IS NULL, ahead of LIMIT."""
        graph = SimpleMockGraph(result_set=[("corpus://x/a.md", 0.9)])
        run_fts_query(graph, "licensing", entity_type="source")
        cypher = graph.query_calls[0][0]
        assert "node.documentKind IS NULL" in cypher
        assert cypher.index("documentKind") < cypher.index("LIMIT")

    def test_fts_point_leg_unchanged(self):
        """The discriminator is scoped to the Source label — Point untouched."""
        graph = SimpleMockGraph(result_set=[("p1", 0.9)])
        run_fts_query(graph, "licensing", entity_type="point")
        assert "documentKind" not in graph.query_calls[0][0]

    # ── Vector leg (brute-force + HNSW signatures) ───────────────────

    def test_vector_brute_force_document_discriminates(self):
        """Brute-force document query → n.documentKind IS NOT NULL before the LIMIT."""
        graph = SimpleMockGraph(result_set=[("doc-1", 0.9)])
        run_vector_query(graph, self.QUERY_VEC, entity_type="document",
                         is_embedded=True)
        cypher = graph.query_calls[0][0]
        assert "n.documentKind IS NOT NULL" in cypher
        assert cypher.index("documentKind") < cypher.index("LIMIT")

    def test_vector_brute_force_source_discriminates(self):
        """Brute-force source query → n.documentKind IS NULL before the LIMIT."""
        graph = SimpleMockGraph(result_set=[("corpus://x/a.md", 0.9)])
        run_vector_query(graph, self.QUERY_VEC, entity_type="source",
                         is_embedded=True)
        cypher = graph.query_calls[0][0]
        assert "n.documentKind IS NULL" in cypher
        assert cypher.index("documentKind") < cypher.index("LIMIT")

    def test_vector_hnsw_document_discriminates(self):
        """HNSW document query → node.documentKind IS NOT NULL after YIELD."""
        graph = SimpleMockGraph(result_set=[("doc-1",)])
        run_vector_query(graph, self.QUERY_VEC, entity_type="document",
                         is_embedded=False)
        cypher = graph.query_calls[0][0]
        assert "node.documentKind IS NOT NULL" in cypher
        assert cypher.index("documentKind") < cypher.index("LIMIT")

    def test_vector_hnsw_source_discriminates(self):
        """HNSW source query → node.documentKind IS NULL after YIELD."""
        graph = SimpleMockGraph(result_set=[("corpus://x/a.md",)])
        run_vector_query(graph, self.QUERY_VEC, entity_type="source",
                         is_embedded=False)
        cypher = graph.query_calls[0][0]
        assert "node.documentKind IS NULL" in cypher
        assert cypher.index("documentKind") < cypher.index("LIMIT")

    # ── Structural leg ───────────────────────────────────────────────

    def test_structural_source_discriminates(self):
        """entity_type='source' → n.documentKind IS NULL joins the WHERE."""
        graph = SimpleMockGraph(result_set=[("corpus://x/a.md",)])
        run_structural_query(graph, kind="agentSession", entity_type="source")
        cypher = graph.query_calls[0][0]
        assert "n.documentKind IS NULL" in cypher
        assert cypher.index("documentKind") < cypher.index("LIMIT")

    def test_structural_document_arm_discriminates_via_kind_field(self):
        """The document arm's kind_field IS documentKind — `n.documentKind =
        $kind` is already a non-NULL discriminator (never :Document)."""
        graph = SimpleMockGraph(result_set=[("doc-1",)])
        run_structural_query(graph, kind="brief", entity_type="document")
        cypher = graph.query_calls[0][0]
        assert "n.documentKind = $kind" in cypher
        assert ":Document" not in cypher

    def test_structural_source_without_kind_still_early_returns(self):
        """The discriminator must never become the SOLE condition that fires
        a full-label scan — a kind-less structural call keeps main's [] return."""
        graph = SimpleMockGraph(result_set=[("corpus://x/a.md",)])
        assert run_structural_query(
            graph, kind=None, entity_type="source") == []
        assert graph.query_calls == []


@pytest.mark.skipif(not FALKORDB_AVAILABLE, reason="FalkorDB not available")
def test_source_document_partition_every_leg():
    """#5026 D10 regression (the escape test). On a graph holding ONE
    document Source (``documentKind`` non-NULL) AND ONE provenance Source
    (``documentKind`` NULL, ``sourceKind`` set), every retrieval leg
    partitions the two shapes:

        entity_type="document" -> the document ONLY (never the provenance)
        entity_type="source"   -> the provenance ONLY (never the document)

    Both nodes carry ``_searchText`` AND an embedding, so the pre-fix FTS and
    vector legs return BOTH — the ``provenance NOT returned for document``
    assertion is what fails without the fix."""
    from tortoise.projection import FalkorProjection  # noqa: I001
    import tortoise.search_engine as se

    proj = FalkorProjection.from_uri(
        _current_uri(), graph_name=f"test_seg_d10_{os.urandom(4).hex()}")
    proj.g.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
    proj._ensure_indexes()

    DOC_URL = "doc-licensing"
    PROV_URL = "corpus://x/licensing.md"
    _VEC = [0.1, 0.1, 0.1, 0.1]
    proj.g.query(
        "CREATE (d:Source {url:$url, id:$url, title:'Licensing Brief', "
        "documentKind:'brief', _searchText:'Licensing Brief'}) "
        "SET d.embedding = vecf32($v)",
        params={"url": DOC_URL, "v": _VEC},
    )
    proj.g.query(
        "CREATE (s:Source {url:$url, id:'prov-1', title:'Licensing Corpus', "
        "sourceKind:'agentSession', _searchText:'Licensing Corpus'}) "
        "SET s.embedding = vecf32($v)",
        params={"url": PROV_URL, "v": _VEC},
    )
    try:
        reset_circuit_breakers()

        # ── FTS leg ──
        doc_hits = se.run_fts_query(
            proj.g, "licensing", entity_type="document")
        doc_ids = [h[0] for h in doc_hits]
        assert doc_ids == [DOC_URL], doc_hits
        # ESCAPE assertion — the provenance Source must NOT surface here.
        assert PROV_URL not in doc_ids, doc_hits

        src_hits = se.run_fts_query(
            proj.g, "licensing", entity_type="source")
        src_ids = [h[0] for h in src_hits]
        assert src_ids == [PROV_URL], src_hits
        assert DOC_URL not in src_ids, src_hits

        # ── Vector leg (brute-force: the embedded lane) ──
        v_doc = se.run_vector_query(
            proj.g, _VEC, entity_type="document", is_embedded=True, limit=20)
        assert [h[0] for h in v_doc] == [DOC_URL], v_doc
        v_src = se.run_vector_query(
            proj.g, _VEC, entity_type="source", is_embedded=True, limit=20)
        assert [h[0] for h in v_src] == [PROV_URL], v_src

        # ── Structural leg + the "document with kind" happy path ──
        s_doc = se.run_structural_query(
            proj.g, kind="brief", entity_type="document")
        assert [h[0] for h in s_doc] == [DOC_URL], s_doc
        s_src = se.run_structural_query(
            proj.g, kind="agentSession", entity_type="source")
        assert [h[0] for h in s_src] == [PROV_URL], s_src
    finally:
        proj.close()


# ── #H05: the FTS creation FORM is engine-version-dependent ────────────────
# FalkorDB 6.0.0 (what `falkordb-server:latest` resolves to, module ver 60000)
# rejects the historical multi-field procedure:
#     Received 3 arguments to procedure 'db.idx.fulltext.createNodeIndex',
#     expected at most 1
# and the old code swallowed that into a WARNING and continued — the index was
# simply absent and full-text search degraded silently (observed on PR #6266,
# run 36517265610, job test-slow (b)). `CREATE FULLTEXT INDEX FOR (n:Label)
# ON (n.f1, n.f2)` is accepted by 4.16.7 / 4.20.4 / 4.20.6 / 6.0.0, so it is
# the primary form and the procedure stays as the fallback. These are DB-free
# guards for that order and for the reporting level.


class _FakeProjection:
    """Just enough projection for the index-creation helpers."""

    def __init__(self, graph):
        self.g = graph


class TestFulltextIndexCreationForm:
    """#H05: DDL-first, procedure-fallback, and no silent skip."""

    @staticmethod
    def _proj(graph):
        from tortoise.projection import FalkorProjection
        return FalkorProjection, _FakeProjection(graph)

    def test_ddl_form_is_tried_first(self):
        proj_cls, proj = self._proj(MultiCallGraph([([], None)]))
        proj_cls._create_fulltext_index(proj, "Point", ["content", "search_keys"])
        assert [c[0] for c in proj.g.query_calls] == [
            "CREATE FULLTEXT INDEX FOR (n:Point) ON (n.content, n.search_keys)",
        ]

    def test_procedure_fallback_on_the_6_0_arity_rejection(self):
        """6.0.0's exact error must fall back to the procedure form."""
        arity = Exception(
            "Received 3 arguments to procedure "
            "'db.idx.fulltext.createNodeIndex', expected at most 1")
        proj_cls, proj = self._proj(MultiCallGraph([([], arity), ([], None)]))
        proj_cls._create_fulltext_index(proj, "Event", ["subject", "name"])
        assert [c[0] for c in proj.g.query_calls] == [
            "CREATE FULLTEXT INDEX FOR (n:Event) ON (n.subject, n.name)",
            "CALL db.idx.fulltext.createNodeIndex('Event', 'subject', 'name')",
        ]

    def test_already_indexed_re_raises_verbatim_and_skips_fallback(self):
        """The one-time migration branches match on the 'already' text."""
        already = Exception("Attribute 'content' is already indexed")
        proj_cls, proj = self._proj(MultiCallGraph([([], already)]))
        with pytest.raises(Exception, match="already indexed"):
            proj_cls._create_fulltext_index(
                proj, "Point", ["content", "search_keys"])
        assert len(proj.g.query_calls) == 1

    def test_both_forms_failing_raises_with_both_causes(self):
        proj_cls, proj = self._proj(MultiCallGraph([
            ([], Exception("Invalid input 'CREATE FULLTEXT'")),
            ([], Exception("Unknown function 'db.idx.fulltext.createNodeIndex'")),
        ]))
        with pytest.raises(RuntimeError) as ei:
            proj_cls._create_fulltext_index(proj, "Source", ["_searchText"])
        msg = str(ei.value)
        assert "no supported FULLTEXT index creation form" in msg
        # BOTH causes must survive: the RuntimeError carries the per-form
        # errors so an operator can tell which engine failed and how.
        assert "Invalid input" in msg, msg
        assert "Unknown function" in msg, msg

    def test_failure_is_reported_at_error_not_warning(self, caplog):
        """#H05: the swallow was a WARNING; it must be an ERROR naming the
        consequence, so a missing index is visible at the point of failure."""
        from tortoise.projection import FalkorProjection
        with caplog.at_level(logging.ERROR, logger="tortoise.projection"):
            FalkorProjection._report_fulltext_index_failure(
                "Source", ["_searchText"], RuntimeError("no such procedure"))
        records = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert records, caplog.records
        message = records[0].getMessage()
        assert "Source" in message and "DEGRADED" in message
        # The CONSEQUENCE is the part an operator acts on, so bind it too --
        # the presentation was previously unasserted, which is how a wrong
        # one survived a suite run.
        assert "empty_results" in message, message

    def test_ensure_indexes_reports_at_the_call_site(self, caplog):
        """#H05 review: exercising the helper directly is NOT proof that the
        CALL SITE reports.

        Regression guard for the gap the reviewer found: revert
        ``_ensure_indexes``'s non-`already` branch to the old WARNING and THIS
        test reds, while every other test in this class stays green (they only
        ever call ``_create_fulltext_index`` / ``_report_...`` directly). Drives
        the real ``_ensure_indexes`` with a graph whose BOTH creation forms fail
        for the Source label, i.e. the branch that decides whether a missing
        index is visible at the point of failure.
        """
        from tortoise.projection import FalkorProjection
        graph = StrategyControlledGraph({
            # The DDL is tried first and the procedure second because
            # _create_fulltext_index iterates its OWN `forms` tuple in that
            # order -- NOT because of this dict's ordering: each query below
            # contains exactly one key, so map order is irrelevant here.
            # (2nd review: the earlier comment credited first-match-wins,
            # which would mislead a maintainer into thinking reordering this
            # dict changes the production order.)
            "CREATE FULLTEXT INDEX": (
                [], RuntimeError("Invalid input 'CREATE FULLTEXT'")),
            "db.idx.fulltext.createNodeIndex": (
                [], RuntimeError("Unknown function 'db.idx.fulltext.createNodeIndex'")),
        })
        proj = object.__new__(FalkorProjection)
        proj.g = graph
        proj._falkordb_version = (6, 0, 0)
        proj._is_embedded = False
        with caplog.at_level(logging.ERROR, logger="tortoise.projection"):
            proj._ensure_indexes()
        messages = [r.getMessage() for r in caplog.records
                    if r.levelno == logging.ERROR]
        assert any("Source" in m and "DEGRADED" in m for m in messages), messages

    def test_migration_without_a_drop_procedure_warns_not_errors(self, caplog):
        """#H05 2nd review: the migration branch has TWO outcomes and they are
        not equivalent, so they must not share a level.

        When the drop procedure is absent (embedded FalkorDBLite -- the case
        the drop loop's own comment calls covered), the legacy content-only
        index REMAINS and nothing is degraded; logging that as ERROR on every
        boot would dilute the very #H05 signal this PR exists to sharpen. It
        must be a WARNING, and the ERROR arm must NOT fire.
        """
        from tortoise.projection import FalkorProjection
        already = RuntimeError("Attribute 'content' is already indexed")
        graph = StrategyControlledGraph({
            # both drop forms fail -> `dropped` stays False
            "CALL db.idx.fulltext.drop": ([], RuntimeError("unknown procedure")),
            # the DDL re-raises 'already' verbatim (no fallback attempted),
            # which is what routes into the migration branch at all
            "CREATE FULLTEXT INDEX": ([], already),
        })
        proj = object.__new__(FalkorProjection)
        proj.g = graph
        proj._falkordb_version = (6, 0, 0)
        proj._is_embedded = True
        with caplog.at_level(logging.WARNING, logger="tortoise.projection"):
            proj._ensure_indexes()
        msgs = [r.getMessage() for r in caplog.records]
        assert any("MIGRATION could not run for Point" in m for m in msgs), msgs
        assert not any(
            "MIGRATION for Point" in m and "DROPPED" in m for m in msgs
        ), msgs
        # ...and the LEVEL is what this test is actually about: the benign
        # path must not be ERROR. Asserting the message text alone is not
        # enough -- caplog captures ERROR records under the same text, so the
        # text assertion survives a warning->error mutation (proved).
        skipped = [r for r in caplog.records
                   if "MIGRATION could not run for Point" in r.getMessage()]
        assert skipped, msgs
        assert all(r.levelno == logging.WARNING for r in skipped), [
            (r.levelno, r.getMessage()) for r in skipped
        ]

    @pytest.mark.parametrize(
        "created,dropped,exc,level,fragment",
        [
            # The index IS in place; only the one-time marker failed to
            # persist. Reporting this at ERROR would dilute the signal.
            (
                True, True, RuntimeError("marker write failed"),
                logging.WARNING, "the index IS in place",
            ),
            # The drop reported success, yet the recreate still answers
            # "already": an index EXISTS, just not the intended form. The
            # engine's own words refute an absence claim here.
            (
                False, True,
                RuntimeError("Attribute 'content' is already indexed"),
                logging.WARNING, "an index IS present, but NOT the intended",
            ),
            # The ONLY case where the label is genuinely left without the
            # intended index: the drop returned without error, the recreate
            # failed. (The message must not claim more: `dropped` records that
            # the drop call did not raise, not that it removed anything.)
            (
                False, True, RuntimeError("boom"),
                logging.ERROR, "is left without the intended",
            ),
            # The drop never ran at all -> the legacy index REMAINS. Note
            # the cause here is a marker-read failure, NOT a missing drop
            # procedure, so the message must not blame the drop procedure.
            (
                False, False, RuntimeError("marker read failed"),
                logging.WARNING, "legacy content-only index REMAINS",
            ),
        ],
    )
    def test_classify_fts_migration_failure_levels(
        self, created, dropped, exc, level, fragment
    ):
        """#H05 3rd review: the migration report must state what is TRUE.

        The drop -> recreate -> marker sequence produces four distinct
        outcomes; the round-2 code keyed the level on `dropped` alone and so
        asserted "NO full-text index" even when the recreate had succeeded
        and only the marker write failed (reproduced by that review), and
        blamed a missing drop procedure even when the failure preceded the
        drop loop. The decision is pure, so all four arms are asserted here.
        """
        from tortoise.projection import FalkorProjection
        got_level, msg = FalkorProjection._classify_fts_migration_failure(
            "Point", created, dropped, exc
        )
        assert got_level == level, (got_level, msg)
        assert fragment in msg, msg
