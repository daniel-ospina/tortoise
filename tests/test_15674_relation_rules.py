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
    # Not a drop: the alias folds onto the explicit `access(read)` edge.
    assert dropped == 0
    assert len(kept) == 1
    assert kept[0]["predicate"] == "access"
    assert kept[0]["qualifier"] == "read"
    assert kept[0]["stated_predicate"] == "uses"
    assert not any("not a declared relation verb" in w for w in warnings), warnings

    # Order-independent: explicit access(read) first, `uses` second still
    # carries the story's stated verb onto the surviving record.
    warnings_rev: list[str] = []
    kept_rev, dropped_rev = _assemble_relations(
        {"entities": entities,
         "relations": [
             {"src": "Worker", "dst": "Cache", "predicate": "access",
              "qualifier": "read"},
             {"src": "Worker", "dst": "Cache", "predicate": "uses"},
         ]},
        entities, warnings_rev)
    assert dropped_rev == 0, warnings_rev
    assert len(kept_rev) == 1
    assert kept_rev[0]["predicate"] == "access"
    assert kept_rev[0]["qualifier"] == "read"
    assert kept_rev[0]["stated_predicate"] == "uses"

    # The extractor carries the story's own verb, so the receipt at the other
    # door still names `uses` as the stated predicate.
    extractor_index = {
        "Worker": [("id-worker", "product-strategy:component")],
        "Cache": [("id-cache", "dev:database")],
    }
    edges_x, drops_x = plan_relation_edges(kept, extractor_index)
    assert not drops_x
    assert len(edges_x) == 1
    assert edges_x[0].predicate == "access"
    assert edges_x[0].stated_predicate == "uses"

    # A standalone `uses` is KEPT (normalised) at the extractor door, not
    # dropped as an invented verb — the regression the alias ordering closes.
    warnings_solo: list[str] = []
    kept_solo, dropped_solo = _assemble_relations(
        {"entities": entities,
         "relations": [{"src": "Worker", "dst": "Cache", "predicate": "uses"}]},
        entities, warnings_solo)
    assert dropped_solo == 0, warnings_solo
    assert len(kept_solo) == 1
    assert kept_solo[0]["predicate"] == "access"
    assert kept_solo[0]["qualifier"] == "read"
    assert kept_solo[0]["stated_predicate"] == "uses"

    # A wrong-typed semantics value on an alias row is still REPORTED, not
    # silently rewritten to access.
    warnings_bad: list[str] = []
    kept_bad, dropped_bad = _assemble_relations(
        {"entities": entities,
         "relations": [{"src": "Worker", "dst": "Cache",
                        "predicate": "uses", "semantics": 42}]},
        entities, warnings_bad)
    assert dropped_bad == 0, warnings_bad
    assert kept_bad and kept_bad[0]["predicate"] == "access"
    assert any("semantics is int, not a string" in w for w in warnings_bad), warnings_bad

    # Generic structural doors no longer expose `uses` as a second edge type:
    # the writer's allow-list has only the canonical `access`, and `create_edge`
    # normalises the alias (#15674 review P2).
    from tortoise.projection.edges import _VALID_EDGE_PREDICATES
    assert "uses" not in _VALID_EDGE_PREDICATES
    assert "access" in _VALID_EDGE_PREDICATES

    # The alias target keeps the PROV-O alignment `uses` carried (#15674).
    from tortoise.export_formats import _EDGE_PREDICATES
    assert "prov:used" in _EDGE_PREDICATES["access"]
    assert "schema:instrument" in _EDGE_PREDICATES["access"]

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

    # Orientation-aware twin identity: `Capability realises Feature` is
    # reoriented to Feature -> Capability, so the same-spelled
    # `Capability produces Feature` is its inverse spelling and must drop.
    idx_oriented = {
        "Capability": [("id-cap", "product-strategy:capability")],
        "Feature": [("id-feat", "product-strategy:feature")],
    }
    pair = [
        {"src": "Capability", "dst": "Feature", "predicate": "realises"},
        {"src": "Capability", "dst": "Feature", "predicate": "produces"},
    ]
    for rels in (pair, list(reversed(pair))):
        edges_o, drops_o = plan_relation_edges(rels, idx_oriented)
        assert len(edges_o) == 1
        assert edges_o[0].predicate == "realises"
        assert edges_o[0].src_id == "id-feat"
        assert edges_o[0].dst_id == "id-cap"
        assert len(drops_o) == 1
        assert drops_o[0].predicate == "produces"

    # The extractor pre-orients `produces` into the declared stored order
    # (`venture:producedBy`: asset -> program), so the produces record meets
    # the planner already oriented — the same ids as the planned realises edge.
    # That is still the SAME one fact and must drop the produces twin in either
    # input order.
    entities = [
        {"name": "Asset A", "kind": "venture:asset"},
        {"name": "Program P", "kind": "venture:program"},
    ]
    idx_vp = {
        "Asset A": [("id-a", "venture:asset")],
        "Program P": [("id-p", "venture:program")],
    }
    raw_pairs = [
        {"src": "Asset A", "dst": "Program P", "predicate": "realises"},
        {"src": "Program P", "dst": "Asset A", "predicate": "produces"},
    ]
    for raw_rels in (raw_pairs, list(reversed(raw_pairs))):
        kept_vp, _dropped_vp = _assemble_relations(
            {"relations": raw_rels}, entities, [])
        edges_vp, drops_vp = plan_relation_edges(kept_vp, idx_vp)
        assert len(edges_vp) == 1
        assert edges_vp[0].predicate == "realises"
        assert edges_vp[0].src_id == "id-a"
        assert edges_vp[0].dst_id == "id-p"
        assert len(drops_vp) == 1
        assert drops_vp[0].predicate == "produces"

    # But a NON-INVERSE same-direction pair (`A realises B` + `A produces B`) is
    # two distinct statements and must keep BOTH edges — the guard is
    # directional, not an unordered-pair collapse.
    both = [
        {"src": "Feature", "dst": "Capability", "predicate": "realises"},
        {"src": "Feature", "dst": "Capability", "predicate": "produces"},
    ]
    edges_both, drops_both = plan_relation_edges(both, idx_oriented)
    assert not drops_both, [d.reason for d in drops_both]
    assert {e.predicate for e in edges_both} == {"realises", "produces"}

    # The pack's passive spelling (`producedBy`, semantics produces) and a
    # semantics-only produces gloss are the same one fact as the inverse
    # produces twin, in either stated order — and in either stated endpoint
    # order, since the declaration orients them onto the same stored pair.
    realises_vp = {"src": "Asset A", "dst": "Program P", "predicate": "realises"}
    for produces_row in (
        {"src": "Program P", "dst": "Asset A", "predicate": "produces"},
        {"src": "Asset A", "dst": "Program P", "predicate": "producedBy"},
        {"src": "Program P", "dst": "Asset A", "predicate": "producedBy"},
        {"src": "Asset A", "dst": "Program P", "predicate": "producedBy",
         "semantics": "produces"},
        {"src": "Asset A", "dst": "Program P", "predicate": "weird",
         "semantics": "produces"},
    ):
        for rels_vp in ([realises_vp, produces_row],
                        [produces_row, realises_vp]):
            edges_vp2, drops_vp2 = plan_relation_edges(rels_vp, idx_vp)
            assert len(edges_vp2) == 1, (produces_row, edges_vp2)
            assert edges_vp2[0].predicate == "realises"
            assert len(drops_vp2) == 1, (produces_row, drops_vp2)
            assert drops_vp2[0].predicate == produces_row["predicate"]

    # ⛔ THE ACTIVE `produces` WORD IS STATED producer -> product and stored
    # target -> source (`<-`, ONTOLOGY §8), so `Asset A produces Program P` is
    # NOT the inverse spelling of `Asset A realises Program P` — it is the
    # inverse of `Program P realises Asset A` (a DIFFERENT fact). It must keep
    # BOTH edges, never collapse onto the realises edge by kind placement
    # (#15674 review P2: the passive `producedBy` pair was read onto the active
    # word unswapped, which stored both opposite statements as ONE asset ->
    # program edge and made this guard drop a same-direction twin).
    same_direction = [
        realises_vp,
        {"src": "Asset A", "dst": "Program P", "predicate": "produces"},
    ]
    for rels_sd in (same_direction, list(reversed(same_direction))):
        edges_sd, drops_sd = plan_relation_edges(rels_sd, idx_vp)
        assert not drops_sd, [d.reason for d in drops_sd]
        assert len(edges_sd) == 2, edges_sd
        realises_edges = [e for e in edges_sd if e.predicate == "realises"]
        produces_edges = [e for e in edges_sd
                          if e.stated_predicate == "produces"]
        assert len(realises_edges) == 1 and len(produces_edges) == 1, edges_sd
        # the two opposite stored orders: realises asset -> program, the
        # produces statement written target -> source (program -> asset).
        assert (realises_edges[0].src_id, realises_edges[0].dst_id) == (
            "id-a", "id-p")
        assert (produces_edges[0].src_id, produces_edges[0].dst_id) == (
            "id-p", "id-a")
        # Over this kind pair the packs' declared hierarchy
        # (venture: Program -> Asset, hasPart) re-predicates the statement —
        # but it stays a DISTINCT edge carrying its own stated verb, never
        # collapsed into the realises edge as an "inverse spelling".
        assert produces_edges[0].predicate != "realises"

    # Same one-fact identity when the realises side is a pack verb carrying
    # `semantics: realises`: it is planned on the direct arm (label=protects),
    # and the produces twin must still be suppressed against it.
    realises_semantics = {"src": "Asset A", "dst": "Program P",
                          "predicate": "protects", "semantics": "realises"}
    for rels_rs in ([realises_semantics,
                     {"src": "Program P", "dst": "Asset A",
                      "predicate": "produces"}],
                    [{"src": "Program P", "dst": "Asset A",
                      "predicate": "produces"},
                     realises_semantics]):
        edges_rs, drops_rs = plan_relation_edges(rels_rs, idx_vp)
        assert len(edges_rs) == 1, (edges_rs, drops_rs)
        assert edges_rs[0].meaning == "realises"
        assert len(drops_rs) == 1 and drops_rs[0].predicate == "produces"


def test_outcome_vs_goal_met_rule_is_reachable_in_extractor_menu():
    """#15674 item 3: the `outcome` vs `goal{goalState: met}` rule is present
    in the compiled extractor menu, not only in prose docs.
    """
    master = build_master_list()
    desc = master["objects"]["core:outcome"]
    if isinstance(desc, dict):
        desc = desc.get("description", "")
    assert "goalState: met" in desc
    assert "record the outcome as the realised result" in desc
    assert "not a substitute for an outcome" in desc
    assert "`produces` edge" in desc


def test_realises_produces_endpoint_orientation_is_declaration_driven():
    """#15674 item 1 (owner decision 2026-12-10): the declared endpoint
    orientation is enforced in `relation_write`, mirroring `ownedBy`.
    """
    idx_realises = {
        "Capability": [("id-cap", "product-strategy:capability")],
        "Feature": [("id-feat", "product-strategy:feature")],
    }
    edges, drops = plan_relation_edges(
        [{"src": "Capability", "dst": "Feature", "predicate": "realises"}],
        idx_realises)
    assert not drops
    assert len(edges) == 1
    assert edges[0].src_id == "id-feat"
    assert edges[0].dst_id == "id-cap"
    assert edges[0].orientation["outcome"] == "reversed_orientation"

    # `produces` has no direct pack row — its declaration is the MEANING's
    # (`venture:producedBy`, semantics `produces`, asset -> program).
    idx_produces = {
        "Program": [("id-prog", "venture:program")],
        "Asset": [("id-asset", "venture:asset")],
    }
    edges_p, drops_p = plan_relation_edges(
        [{"src": "Program", "dst": "Asset", "predicate": "produces"}],
        idx_produces)
    assert not drops_p
    assert len(edges_p) == 1
    assert edges_p[0].predicate == "produces"
    assert edges_p[0].src_id == "id-asset"
    assert edges_p[0].dst_id == "id-prog"
    assert edges_p[0].orientation["outcome"] == "reversed_orientation"

    # ⛔ THE ACTIVE WORD'S VOICE: `Asset produces Program` states the ASSET as
    # producer, so the stored edge is target -> source = program -> asset. The
    # passive pack pair (`asset -> program`) must NOT be read onto the active
    # word unswapped: that stored both opposite assertions as ONE asset ->
    # program edge (#15674 review P2).
    edges_act, drops_act = plan_relation_edges(
        [{"src": "Asset", "dst": "Program", "predicate": "produces"}],
        idx_produces)
    assert not drops_act
    assert len(edges_act) == 1
    assert edges_act[0].stated_predicate == "produces"
    assert edges_act[0].src_id == "id-prog"
    assert edges_act[0].dst_id == "id-asset"
    assert edges_act[0].orientation["outcome"] == "reversed_orientation"

    # ⛔ SAME-KIND endpoints (#16469 review P2): the voice rule is applied
    # ONCE across both doors. The extractor already reverses the stated pair
    # and records `stated_src`/`stated_dst`; the planner must recognise that
    # preoriented record by its endpoint IDENTITIES (equal kinds cannot tell
    # stated from swapped) and not reverse it a second time. So `Cap A
    # produces Cap B` stores target -> source = Cap B -> Cap A.
    entities_sk = [
        {"name": "Cap A", "kind": "core:capability"},
        {"name": "Cap B", "kind": "core:capability"},
    ]
    warnings_sk: list[str] = []
    kept_sk, dropped_sk = _assemble_relations(
        {"entities": entities_sk,
         "relations": [{"src": "Cap A", "dst": "Cap B",
                        "predicate": "produces"}]},
        entities_sk, warnings_sk)
    assert dropped_sk == 0, warnings_sk
    assert len(kept_sk) == 1
    assert (kept_sk[0]["src"], kept_sk[0]["dst"]) == ("Cap B", "Cap A")
    idx_sk = {"Cap A": [("id-a", "core:capability")],
              "Cap B": [("id-b", "core:capability")]}
    edges_sk, drops_sk = plan_relation_edges(kept_sk, idx_sk)
    assert not drops_sk
    assert len(edges_sk) == 1
    assert (edges_sk[0].src_id, edges_sk[0].dst_id) == ("id-b", "id-a")

    # Direct planner door (no extractor): the same same-kind pair is
    # reversed exactly once, onto the same stored order.
    edges_sk_direct, drops_sk_direct = plan_relation_edges(
        [{"src": "Cap A", "dst": "Cap B", "predicate": "produces"}],
        idx_sk)
    assert not drops_sk_direct
    assert len(edges_sk_direct) == 1
    assert (edges_sk_direct[0].src_id, edges_sk_direct[0].dst_id) == (
        "id-b", "id-a")
    assert edges_sk_direct[0].orientation["outcome"] == "reversed_orientation"

    # The meaning match folds case like the rest of the semantics handling,
    # and falls back to the predicate when the gloss is not recognised.
    for extra in ({"semantics": "Produces"}, {"semantics": "production"}):
        rel_case = {"src": "Program", "dst": "Asset", "predicate": "produces",
                    **extra}
        edges_c, drops_c = plan_relation_edges([rel_case], idx_produces)
        assert not drops_c
        assert len(edges_c) == 1
        assert edges_c[0].predicate == "produces"
        assert edges_c[0].src_id == "id-asset"
        assert edges_c[0].dst_id == "id-prog"
        assert edges_c[0].orientation["outcome"] == "reversed_orientation"


def test_event_access_edge_keeps_the_prov_used_export_alignment():
    """#15674: the writers store `(Event)-[:access]->(Object)` for the `uses`
    alias, so the PROV-O / schema.org alignment (`prov:used`,
    `schema:instrument`) must ride the canonical `access` spelling — the
    ONTOLOGY PROV-O row this change edits claims `uses` (alias of
    `access(read)`) = `prov:used` (#15674 review P2).
    """
    from tortoise.export_formats import _build_rdf_model, normalize_snapshot

    snapshot = {
        "format": "tortoise-logical-dump-v1",
        "graph_name": "org_test",
        "nodes": [
            {"dump_id": 1, "labels": ["Event"],
             "props": {"id": "ev-1", "eventId": "evt-1",
                       "eventKind": "sessionCaptured"}},
            {"dump_id": 2, "labels": ["Object"],
             "props": {"id": "obj-1", "name": "tortoise-capture",
                       "objectKind": "skill"}},
        ],
        "edges": [
            {"src": 1, "dst": 2, "type": "access", "props": {}},
        ],
    }
    model = _build_rdf_model(normalize_snapshot(snapshot))
    direct = {s["predicate"] for s in model["statements"]
              if s["kind"] == "direct"}
    assert "prov:used" in direct, sorted(direct)
    assert "schema:instrument" in direct, sorted(direct)
    assert "tortoise:access" in direct, sorted(direct)


def test_meaning_declaration_pairs_fold_the_semantics_case(monkeypatch):
    """#15674 review P3: the meaning-keyed declaration read is asked for the
    lowercase meaning (`"produces"`/`"realises"`), so a pack row spelled
    `semantics: Produces` must reach the same pairs as `semantics: produces`
    (the record-level path already case-folds the gloss).
    """
    from tortoise import relation_guards

    rows = [{"predicate": "producedBy", "semantics": "Produces",
             "fromKind": "venture:asset", "toKind": "venture:program"}]
    monkeypatch.setattr(relation_guards, "declared_relation_rows", lambda: rows)
    pairs = relation_guards.declared_relation_pairs_by_meaning()
    assert pairs is not None
    assert pairs.get("produces") == (
        ("venture:asset", "venture:program"),), pairs


def test_realises_suppresses_inverse_produces_on_directly_declared_pairs():
    """#18034 review: a directly-declared `produces` pair resolves `as_asked`
    on the orientation leg, while the active word still records target ->
    source (`<-`, ONTOLOGY §8). The one-fact-one-edge twin identity follows the
    meaning's stored order, so the inverse spelling drops and a same-direction
    pair keeps both edges.
    """
    for left, right, kind_left, kind_right in (
        ("Issue", "Code", "dev:issue", "dev:code"),
        ("Product", "Rev", "product-strategy:product", "finance:revenueStream"),
    ):
        idx = {left: [("id-l", kind_left)], right: [("id-r", kind_right)]}
        inverse = [
            {"src": right, "dst": left, "predicate": "realises"},
            {"src": left, "dst": right, "predicate": "produces"},
        ]
        for rels in (inverse, list(reversed(inverse))):
            edges, drops = plan_relation_edges(rels, idx)
            assert [(e.predicate, e.src_id, e.dst_id) for e in edges] == [
                ("realises", "id-r", "id-l")], edges
            assert len(drops) == 1 and drops[0].predicate == "produces"
        same = [
            {"src": left, "dst": right, "predicate": "realises"},
            {"src": left, "dst": right, "predicate": "produces"},
        ]
        for rels in (same, list(reversed(same))):
            edges, drops = plan_relation_edges(rels, idx)
            assert not drops, [d.reason for d in drops]
            assert {e.predicate for e in edges} == {"realises", "produces"}
