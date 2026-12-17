"""Operator weight computation tests — dynamic-mode aggregation (#326).

compute_operator_weight with use_dynamic=True derives the factor weight
from post-convergence message strengths. Regression: dynamic mode must
aggregate over ALL relationships of each type (mean strength), not just
the first row of the query result (#326 — previously rows[0] was read,
silently ignoring the rest of the operator's edges).

Hermetic: the projection's graph query is stubbed with a query router so
no live FalkorDB is needed.
"""
from __future__ import annotations

import types

from tortoise.weights import ANNOTATION_TERM_NEUTRAL, compute_operator_weight

# The row the real SQL COALESCES to for an operator carrying no annotation. Built
# from the module's own neutral constant, never from a literal: a literal here is
# the query's default restated, so it silently drifts when the query changes. When
# #6151 moved the coalesce defaults from the identity `(0.0, 1.0, 1.0, 1.0)` to the
# neutral 0.5, this stub kept returning the OLD row — which the new formula reads
# as a PERFECT rating (factor 2.0), since it had been neutral only under the
# hardcoded factor. That broke every weight assertion in this file at once.
_UNANNOTATED = (ANNOTATION_TERM_NEUTRAL,) * 4


def _make_proj(op_type: str = "IMPL", input_ops: int = 0,
               dyn_rows: dict[str, list[list[float]]] | None = None,
               annotation: tuple[float, float, float, float] = _UNANNOTATED):
    """Stub projection whose graph query routes on the RETURN clause."""

    class _G:
        def query(self, cypher, params=None):
            if "RETURN o.op_type" in cypher:
                rows = [(op_type, *annotation)]
            elif "RETURN count(p)" in cypher:
                rows = [(input_ops,)]
            elif "abs(coalesce" in cypher:
                rel = "IMPL" if "[r:IMPL]" in cypher else "NAND"
                rows = (dyn_rows or {}).get(rel, [])
            else:
                rows = []
            return types.SimpleNamespace(result_set=rows)

    return types.SimpleNamespace(g=_G())


def test_weight_baseline_no_dynamic():
    """Without use_dynamic, an unmitigated operator gets the unified base
    weight 4.0 (ONTOLOGY v3.47; was 1.0 pre-#16545)."""
    proj = _make_proj()
    assert compute_operator_weight(proj, "op") == 4.0
    assert compute_operator_weight(proj, "op", use_dynamic=True) == 4.0


def test_dynamic_aggregates_all_relationships():
    """Dynamic mode uses the MEAN strength across all edges of a type.

    Two IMPL edges with strengths 20 and 0 → mean 10 → dyn = 1.0 (weight
    unchanged at the 4.0 base). The old rows[0]-only behavior would read
    20 → dyn = 2.0.
    """
    proj = _make_proj(dyn_rows={"IMPL": [[20.0], [0.0]]})
    w = compute_operator_weight(proj, "op", use_dynamic=True)
    assert w == 4.0, f"mean(20,0)=10 -> dyn 1.0 -> 4.0, got {w}"


def test_dynamic_mean_dampens():
    """Weak mean strength floors the dynamic multiplier at 0.5 → 0.5 × 4.0 = 2.0."""
    proj = _make_proj(dyn_rows={"IMPL": [[2.0], [8.0]]})  # mean 5 → 0.5
    w = compute_operator_weight(proj, "op", use_dynamic=True)
    assert abs(w - 2.0) < 1e-9, f"mean(2,8)=5 -> dyn 0.5 -> 2.0, got {w}"


def test_dynamic_both_rel_types():
    """IMPL and NAND dynamic factors both apply, each from its own mean."""
    proj = _make_proj(dyn_rows={"IMPL": [[20.0], [0.0]], "NAND": [[4.0], [4.0]]})
    w = compute_operator_weight(proj, "op", use_dynamic=True)
    # IMPL mean 10 → dyn 1.0; NAND mean 4 → dyn 0.5 → 4.0 * 0.5
    assert abs(w - 2.0) < 1e-9, f"expected 2.0, got {w}"


def test_dynamic_strong_edges_cap_at_3():
    """Mean strength above 30 caps dyn at 3.0 (documented ceiling).

    The worst annotation rating (factor 0.5) keeps the capped product
    4.0 base x 0.5 x 3.0 = 6.0 below OPERATOR_WEIGHT_MAX (10.0), so the pin
    observes the 3.0 cap itself — at neutral annotations 4.0 x 3.0 = 12.0
    clamps to 10.0, where a 2.5 cap would pass too.
    """
    proj = _make_proj(dyn_rows={"IMPL": [[100.0], [100.0]]},  # mean 100 → 3.0
                      annotation=(1.0, 0.0, 0.0, 0.0))
    w = compute_operator_weight(proj, "op", use_dynamic=True)
    assert abs(w - 6.0) < 1e-9, (
        f"expected 4.0 base x 0.5 annotation x 3.0 cap = 6.0, got {w}")


def test_dynamic_one_rel_type_empty_skips():
    """A rel type with zero edges is skipped (if rows: guard) — the other
    type still applies its factor."""
    proj = _make_proj(dyn_rows={"IMPL": [[20.0], [0.0]]})  # NAND absent
    w = compute_operator_weight(proj, "op", use_dynamic=True)
    # IMPL mean 10 → dyn 1.0; NAND has no rows → unchanged
    assert abs(w - 4.0) < 1e-9, f"expected 4.0 (NAND skipped), got {w}"


def test_dynamic_below_floor_clamps_the_dynamic_multiplier_at_0_5():
    """Mean strength below 5 hits the dynamic multiplier's 0.5 floor → 2.0."""
    proj = _make_proj(dyn_rows={"IMPL": [[1.0], [1.0]]})  # mean 1 → 0.5 floor
    w = compute_operator_weight(proj, "op", use_dynamic=True)
    assert abs(w - 2.0) < 1e-9, f"expected floor 0.5 x 4.0 base = 2.0, got {w}"


def test_mitigation_input_ops_doubles_weight():
    """Mitigating an operator (input_ops > 0) doubles the base weight —
    the ×2 mitigation factor applies independently of dynamic mode."""
    proj = _make_proj(input_ops=1)
    w = compute_operator_weight(proj, "op")
    assert abs(w - 8.0) < 1e-9, f"expected 8.0 (4.0 base × 2), got {w}"
