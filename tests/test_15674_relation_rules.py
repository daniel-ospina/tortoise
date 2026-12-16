"""Relation and identity rules (#15674, follow-up to #15666 / #14936).

Covers the three behaviors named in #15674 in one cohesive suite:
1. `realises` vs inverse `produces` on the same pair (one fact, one edge;
   order-independent; survives if `realises` itself is refused).
2. `uses` normalises to `access(read)` at both doors (`_assemble_relations`
   and `plan_relation_edges`) and folds with an explicit `access` edge on the
   same pair rather than double-counting.
3. `core:outcome` in the compiled extractor menu states the `outcome` vs
   `goal{goalState: met}` distinction so the model sees the rule directly.

Lane-agnostic pure logic (no DB, no model).
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tortoise.extractor_v2 import _assemble_relations, build_master_list
from tortoise.relation_write import plan_relation_edges


def test_uses_aliases_to_access_read_and_folds_without_double_counting():
    """Owner decision (2026-12-10, #15674): `uses` maps onto `access(read)`
    at both doors and folds with an explicit `access` on the same pair.
    """
    entities = [
        {"name": "Worker", "kind": "product-strategy:component"},
        {"name": "Cache", "kind": "dev:database"},
    ]
    raw = {
        "entities": entities,
        "relations": [
            {"src": "Worker", "dst": "Cache", "predicate": "uses"},
            {
                "src": "Worker",
                "dst": "Cache",
                "predicate": "access",
                "qualifier": "read",
            },
        ],
    }
    warnings: list[str] = []
    kept, dropped = _assemble_relations(raw, entities, warnings)
    assert dropped == 1  # duplicate `access(read)` folded/dropped after `uses` alias
    assert len(kept) == 1
    assert kept[0]["predicate"] == "access"
    assert kept[0]["qualifier"] == "read"

    entity_index = {
        "Worker": [("id-worker", "product-strategy:component")],
        "Cache": [("id-cache", "dev:database")],
    }
    edges, drops = plan_relation_edges(
        [
            {"src": "Worker", "dst": "Cache", "predicate": "uses"},
            {
                "src": "Worker",
                "dst": "Cache",
                "predicate": "access",
                "qualifier": "read",
            },
        ],
        entity_index,
    )
    assert len(edges) == 1
    edge = edges[0]
    assert edge.predicate == "access"
    assert edge.qualifier == "read"
    assert edge.stated_predicate == "uses"
    assert not drops

    # Reverse order: explicit `access(read)` first, `uses` second -> still 1 edge,
    # and `uses` is recorded as folded onto it.
    edges_rev, drops_rev = plan_relation_edges(
        [
            {
                "src": "Worker",
                "dst": "Cache",
                "predicate": "access",
                "qualifier": "read",
            },
            {"src": "Worker", "dst": "Cache", "predicate": "uses"},
        ],
        entity_index,
    )
    assert len(edges_rev) == 1
    assert edges_rev[0].predicate == "access"
    assert edges_rev[0].qualifier == "read"
    assert any(f.startswith("uses") for f in edges_rev[0].folded)
    assert not drops_rev


def test_realises_suppresses_inverse_produces_order_independently_unless_refused():
    """#15674 item 1: `A realises B` + `B produces A` is one fact from opposite
    ends — only `realises` is planned regardless of input order; if `realises`
    is refused (e.g. bad qualifier), `produces` survives.
    """
    entity_index = {
        "Checkout": [("id-checkout", "product-strategy:feature")],
        "InstantPay": [("id-pay", "product-strategy:capability")],
    }
    forward = [
        {"src": "Checkout", "dst": "InstantPay", "predicate": "realises"},
        {"src": "InstantPay", "dst": "Checkout", "predicate": "produces"},
    ]
    reversed_order = list(reversed(forward))

    for rels in (forward, reversed_order):
        edges, drops = plan_relation_edges(rels, entity_index)
        assert len(edges) == 1
        assert edges[0].predicate == "realises"
        assert len(drops) == 1
        assert drops[0].predicate == "produces"
        assert "#15674" in drops[0].reason

    # If `realises` is refused (invalid decorative qualifier), `produces` survives.
    refused_twin = [
        {
            "src": "Checkout",
            "dst": "InstantPay",
            "predicate": "realises",
            "qualifier": "read",
        },
        {"src": "InstantPay", "dst": "Checkout", "predicate": "produces"},
    ]
    edges, _drops = plan_relation_edges(refused_twin, entity_index)
    assert len(edges) == 1
    assert edges[0].predicate == "produces"


def test_outcome_vs_goal_met_rule_is_reachable_in_extractor_menu():
    """#15674 item 3: the `outcome` vs `goal{goalState: met}` rule is present
    in the compiled extractor menu, not only in prose docs.
    """
    master = build_master_list()
    desc = master["objects"]["core:outcome"]
    if isinstance(desc, dict):
        desc = desc.get("description", "")
    assert "goalState: met" in desc
    assert "duplicate outcome" in desc
