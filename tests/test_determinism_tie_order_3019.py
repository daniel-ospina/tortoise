"""#3019 — the ranked order must be a function of the DATA, not of DB row order.

Two determinism gaps are pinned here (the issue's parts 1 and 2; part 3 — the leg
SET flipping with wall-clock time via the embedder's negative cache — is a
product decision and is deliberately NOT touched):

  1. **Within-leg tie order.** Each ordering leg carried a SINGLE key — ``score
     DESC`` for the two FTS legs and the vector leg's brute-force scan, ``hops
     ASC`` for the hop expansion — and the kind-scan structural leg had no
     ``ORDER BY`` at all, so a tie fell through to DB row order. The operator FTS leg
     is the sharpest case: it returns a CONSTANT ``1.0 AS score`` for every row,
     so the entire leg is one tie *by construction* — no dependence on the
     index leg's scores.
  2. **A non-finite fusion weight.** ``json.loads`` accepts bare ``NaN`` /
     ``Infinity``. A NaN weight makes every fused score FROM THAT LEG NaN — a
     candidate carried only by another leg keeps a finite score, but a NaN key
     compares False against every key, so the ORDER damage is global. Tuple
     comparison against NaN is False in BOTH directions, so the ``(-score, id)``
     key that #2952 introduced silently degraded to insertion order for those
     candidates.

Every BEHAVIOURAL test below names (a) the value that makes it FAIL and (b) how
the fixture reaches that value. Tests whose fixture could silently produce
nothing carry an explicit "FIXTURE NOT REACHED" assertion, so a vacuous pass is a
failure.

Runnable with:
  TORTOISE_DB_URI='docker://:falkordb@localhost:6379/tortoise_test_matrix' \\
    uv run pytest tests/test_determinism_tie_order_3019.py -v
"""
from __future__ import annotations

import math
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from tortoise.sdk import TortoiseSDK
from tortoise.search_engine import (
    reset_circuit_breakers,
    rrf_fusion,
    run_fts_query,
    run_structural_query,
)


@pytest.fixture
def sdk():
    """SDK on a temp database, reclaimed on teardown."""
    db_path = os.path.join(tempfile.mkdtemp(prefix="tortoise_3019_"), "test.db")
    sdk = TortoiseSDK(db_path)
    yield sdk
    sdk.close()
    shutil.rmtree(os.path.dirname(db_path), ignore_errors=True)


@pytest.fixture(autouse=True)
def _reset_breakers():
    """Circuit-breaker state is module-level — isolate every test from it."""
    reset_circuit_breakers()
    yield
    reset_circuit_breakers()


# ── part 2: a non-finite fusion weight must not degrade the tie order ───────


def test_non_finite_weight_does_not_degrade_the_tie_order():
    """FAIL VALUE: ``weights={"vector": nan}`` — every fused score becomes NaN, so
    the ``(-score, id)`` comparison is False in both directions and the sort falls
    back to insertion order, yielding ``["b", "a"]``.

    THE FIXTURE REACHES IT: each id occupies the SAME RANK in the two legs
    (``b`` is rank 0 in one and rank 1 in the other; ``a`` the reverse), so the
    two RRF scores are not merely close but EXACTLY equal. The id is then the only
    thing that can order them — which is precisely what a NaN destroys. And ``b``
    is inserted into the accumulator first, so insertion order really is
    ``["b", "a"]``.
    """
    leg_a = [("b", 0.9), ("a", 0.8)]
    leg_b = [("a", 0.9), ("b", 0.8)]

    finite = rrf_fusion([leg_a, leg_b], strategy_names=["vector", "fts"],
                        weights={"vector": 1.0})
    assert list(finite) == ["a", "b"], "the tie-break itself regressed"

    degenerate = rrf_fusion([leg_a, leg_b], strategy_names=["vector", "fts"],
                            weights={"vector": float("nan")})
    assert list(degenerate) == ["a", "b"], (
        "a non-finite weight degraded the fused order to insertion order: "
        f"{list(degenerate)}"
    )


def test_infinite_weight_does_not_destroy_the_score_signal():
    """FAIL VALUE: ``inf`` — every fused score becomes ``inf``, so all candidates
    tie at infinity and the fused SCORES carry no information at all; the ordering
    then rests on the id alone rather than on relevance.

    THE FIXTURE REACHES IT: ``json.loads('{"vector": Infinity}')`` is accepted, so
    an env-supplied weight really can be infinite.

    NOTE ON THE ISSUE'S FRAMING: an infinite weight does not degrade the ORDER
    the way ``NaN`` does — ``inf == inf`` is True, so the tuple falls through to
    the id and stays deterministic. What it costs is the score signal.
    """
    leg_a = [("b", 0.9), ("a", 0.8)]
    leg_b = [("a", 0.9), ("b", 0.8)]
    out = rrf_fusion([leg_a, leg_b], strategy_names=["vector", "fts"],
                     weights={"vector": float("inf")})
    assert list(out) == ["a", "b"], f"infinite weight reordered the result: {list(out)}"
    assert all(math.isfinite(s) for s in out.values()), (
        f"an infinite weight destroyed every fused score: {out}"
    )


# ── part 1: a tied leg must be ordered by id ────────────────────────────────


def _mark_point_updated(graph, point_id):
    graph.query(
        "MATCH (n:Point {id:$key}) SET n.updatedAt = '2026-01-01T00:00:00Z'",
        params={"key": point_id},
    )


def test_operator_fts_leg_orders_a_tied_result_by_id(sdk):
    """FAIL VALUE: the operator leg returns its rows in DB row order instead of a
    data-determined order. This leg scores EVERY row a constant ``1.0``, so the
    whole leg is one tie and nothing but the secondary keys can order it.

    THE FIXTURE REACHES IT: the three nodes are created in ASCENDING id order
    (``alpha``, ``mike``, ``zulu``) and carry NO timestamp property, so the
    recency key coalesces to ``''`` for all three and the id key decides. #10121
    reversed that key's DIRECTION (newest first), so the expected order is
    ``["zulu-op", "mike-op", "alpha-op"]`` — the REVERSE of the mint order,
    which is the one order a bare DB scan cannot produce. (#10121's tie direction
    reversed the seeding too: minting them DESCENDING, as this fixture did
    before, made the expectation coincide with insert order, so the assertion
    passed whether or not the leg ordered anything at all.) This also confirms
    the BRUTE-FORCE path honours multi-key ordering (the operator leg uses no
    fulltext index), which the issue asks to establish.
    """
    graph = sdk._get_proj().g
    for pid in ["alpha-op", "mike-op", "zulu-op"]:
        graph.query(
            "CREATE (n:Point {id:$id, is_operator:true, label:$label})",
            params={"id": pid, "label": "determinism needle"},
        )

    def ranked(limit):
        rows = run_fts_query(graph, "determinism needle", entity_type="operator",
                             limit=limit, excluded_statuses=())
        return [pid for pid, _ in rows]

    assert ranked(10) == ["zulu-op", "mike-op", "alpha-op"]
    _mark_point_updated(graph, "alpha-op")
    assert ranked(2) == ["alpha-op", "zulu-op"]


def test_index_fts_leg_orders_a_tied_result_by_id(sdk):
    """FAIL VALUE: the index-accelerated FTS leg returns rows in index order
    instead of a data-determined order. #3019 asks to CONFIRM the engine honours
    multi-key ordering on THIS path, not only the brute-force one — so this
    asserts the behaviour rather than the query text.

    THE FIXTURE REACHES IT: the three nodes are created in ASCENDING id order
    (``alpha``, ``mike``, ``zulu``), carry NO timestamp, and all match the term —
    so they score identically, the recency key coalesces to ``''``, and the id
    key decides. #10121 made that key ``DESC`` (newest first), so
    ``["zulu-ix", "mike-ix", "alpha-ix"]`` is the order — the REVERSE of the
    mint order, and it is unreachable unless the secondary keys are applied.
    """
    graph = sdk._get_proj().g
    for pid in ["alpha-ix", "mike-ix", "zulu-ix"]:
        graph.query(
            "CREATE (n:Point {id:$id, content:'determinism needle', "
            "pointKind:'statement'})",
            params={"id": pid},
        )

    def ranked(limit):
        rows = run_fts_query(graph, "determinism needle", entity_type="point",
                             limit=limit, excluded_statuses=())
        return [pid for pid, _ in rows]

    assert ranked(10) == ["zulu-ix", "mike-ix", "alpha-ix"]
    _mark_point_updated(graph, "alpha-ix")
    assert ranked(2) == ["alpha-ix", "zulu-ix"]


def test_structural_leg_orders_a_constant_scored_result_by_id(sdk):
    """FAIL VALUE: the structural leg returns its rows in DB row order.

    This leg scores EVERY row a CONSTANT (``1.0`` when a kind is given, else
    ``0.5``), so it is one tie exactly like the operator leg — and it carried no
    ``ORDER BY`` at all, which made it the one leg that was completely unordered.

    THE FIXTURE REACHES IT: the three nodes are created in ASCENDING id order
    (``alpha``, ``mike``, ``zulu``), so an order-determined result is reachable
    only through the secondary keys — the expected value is the REVERSE of the
    mint order, i.e. the one thing DB row order cannot return. #10121 made the id
    key ``DESC``; with no timestamps the recency key coalesces to ``''`` and
    ``["zulu-st", "mike-st", "alpha-st"]`` is the expected order.
    """
    graph = sdk._get_proj().g
    for pid in ["alpha-st", "mike-st", "zulu-st"]:
        graph.query(
            "CREATE (n:Point {id:$id, pointKind:$kind, content:$id})",
            params={"id": pid, "kind": "statement"},
        )

    def ranked(limit):
        rows = run_structural_query(graph, "statement", entity_type="point",
                                    limit=limit, excluded_statuses=())
        return [pid for pid, _ in rows]

    assert ranked(10) == ["zulu-st", "mike-st", "alpha-st"]
    _mark_point_updated(graph, "alpha-st")
    assert ranked(2) == ["alpha-st", "zulu-st"]


def test_structural_leg_orders_documents_by_their_canonical_key(sdk):
    """A Document is retrieved by URL even when its Source also has an ID."""
    from tortoise.projection.edges import _mint_source_stub

    graph = sdk._get_proj().g
    for url in ["a-doc", "m-doc", "z-doc"]:
        _mint_source_stub(graph, url)
        graph.query(
            "MATCH (s:Source {url:$url}) SET s.documentKind=$kind",
            params={"url": url, "kind": "note"},
        )

    # FIXTURE NOT REACHED guard, restated for `#15735`: the stub mint now stamps
    # the DETERMINISTIC canonical id (`src_<sha256(canonical_url)[:16]>`), which
    # is what makes a fold mint reproducible on replay. The guard asserts THAT —
    # a mint that stopped stamping an id would restore the pre-#15735 shape (a
    # document the leg cannot address), and a mint that stamped a RANDOM id would
    # make live and replay disagree (#3590 D9). Both are asserted, not narrated.
    from tortoise.source_identity import deterministic_source_id

    stored = graph.ro_query(
        "MATCH (s:Source) RETURN s.url, s.id, s.documentKind").result_set
    assert len(stored) == 3, f"FIXTURE NOT REACHED: expected 3 sources, got {stored}"
    assert all(r[2] == "note" for r in stored), (
        f"FIXTURE NOT REACHED: the documents carry no documentKind: {stored}")
    assert [r[1] for r in stored] == [
        deterministic_source_id(r[0]) for r in stored], (
        "the stub mint did not stamp the DETERMINISTIC canonical id, so a replay "
        f"cannot reproduce these nodes: {stored}")

    def ranked(limit):
        rows = run_structural_query(graph, "note", entity_type="document",
                                    limit=limit, excluded_statuses=())
        return [pid for pid, _ in rows]

    assert ranked(10) == ["z-doc", "m-doc", "a-doc"]
    graph.query("MATCH (n:Source {url:$key}) SET n.updatedAt = '2026-01-01T00:00:00Z'",
                params={"key": "a-doc"})
    assert ranked(2) == ["a-doc", "z-doc"]
