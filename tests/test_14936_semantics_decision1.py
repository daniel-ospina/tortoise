"""Behavioral tests for #14936 Owner Decision 1 (2026-12-16).

Covers the compact Layer-2 semantics contract in one cohesive suite:
1. `authoredBy` and `participatesIn` promoted into `SEMANTICS_VALUES`,
   `SEMANTICS_DIRECTIONS`, `SEMANTICS_DESCRIPTIONS`, `OUTPUT_CONTRACT`, and
   structural write planning (with ONTOLOGY §3.6 endpoint orientation).
2. `memberOf` (`member -> group` reversed) and `hasMember` (`group -> member`)
   normalised onto `group -[:hasPart]-> member` consistently at BOTH doors
   (`extractor_v2._assemble_relations` and `relation_write.plan_relation_edges`),
   idempotent across doors, and folding onto one edge order-independently.
3. `evals/business-mapping/run_extractor.py` grading & registry-gap alignment
   for `memberOf`, `hasMember`, `uses`, `authoredBy`, and `participatesIn`.

Lane-agnostic pure logic (no DB, no model calls).
"""

from __future__ import annotations

import runpy
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tortoise import extractor_v2 as v2
from tortoise.pack_registry import (
    CORE_OPERATOR_LABELS,
    SEMANTICS_DESCRIPTIONS,
    SEMANTICS_DIRECTIONS,
    SEMANTICS_MECHANISMS,
    SEMANTICS_VALUES,
    declared_relation_predicates,
)
from tortoise.relation_write import RELATION_STRUCTURAL, plan_relation_edges

RUNNER = Path(__file__).resolve().parents[1] / "evals/business-mapping/run_extractor.py"


def test_authored_by_and_participates_in_promoted_and_oriented_at_both_doors():
    """#14936 Decision 1: `authoredBy` and `participatesIn` live in Layer-2
    semantics with explicit directions (`->`), are advertised in S2 contracts,
    remain structural (`—` mechanism), and orient cleanly at both doors.
    """
    for pred in ("authoredBy", "participatesIn"):
        assert pred in SEMANTICS_VALUES
        assert SEMANTICS_DIRECTIONS[pred] == "->"
        assert SEMANTICS_DESCRIPTIONS.get(pred)
        assert pred not in SEMANTICS_MECHANISMS
        assert pred in CORE_OPERATOR_LABELS
        allowed = declared_relation_predicates()
        assert allowed is not None and pred in allowed
        assert pred in v2.OUTPUT_CONTRACT
        assert pred in v2.OUTPUT_CONTRACT_CORE_ONLY

    # `memberOf` and `hasMember` stay OUT of Layer-2 semantics (folded onto `hasPart`).
    assert "memberOf" not in SEMANTICS_VALUES
    assert "hasMember" not in SEMANTICS_VALUES

    entities = [
        {"name": "Priya", "kind": "core:naturalPerson"},
        {"name": "Sam", "kind": "core:naturalPerson"},
        {"name": "Design Doc", "kind": "core:standard"},
        {"name": "Launch Review", "kind": "core:review"},
        {"name": "Catchall", "kind": "core:other"},
    ]
    index = {
        "Priya": [("subj-priya", "core:naturalPerson")],
        "Sam": [("subj-sam", "core:naturalPerson")],
        "Design Doc": [("obj-doc", "core:standard")],
        "Launch Review": [("evt-review", "core:review")],
        "Catchall": [("obj-other", "core:other")],
    }

    # Door 1 (`_assemble_relations`): reverses Subject -> Entity on `authoredBy`
    # and Event -> Subject on `participatesIn`, keeps already-oriented edges,
    # and abstains on Subject <-> Subject and catch-all ends.
    warnings: list[str] = []
    raw = {
        "relations": [
            {"src": "Priya", "dst": "Design Doc", "predicate": "authoredBy", "semantics": "authoredBy"},
            {"src": "Launch Review", "dst": "Priya", "predicate": "participatesIn", "semantics": "participatesIn"},
            {"src": "Priya", "dst": "Sam", "predicate": "authoredBy"},
            {"src": "Priya", "dst": "Catchall", "predicate": "authoredBy"},
        ]
    }
    kept, dropped = v2._assemble_relations(raw, entities, warnings)
    assert dropped == 0, warnings
    assert [(r["src"], r["predicate"], r["dst"], r.get("semantics")) for r in kept] == [
        ("Design Doc", "authoredBy", "Priya", "authoredBy"),
        ("Priya", "participatesIn", "Launch Review", "participatesIn"),
        ("Priya", "authoredBy", "Sam", None),
        ("Priya", "authoredBy", "Catchall", None),
    ]
    assert not any("not a declared relation verb" in w for w in warnings), warnings
    assert not any("not in the closed Layer-2 vocabulary" in w for w in warnings), warnings

    # Door 1 -> Door 2 composition is idempotent and plans structural edges.
    edges_from_extractor, drops_from_extractor = plan_relation_edges(kept, index)
    assert drops_from_extractor == []
    assert [(e.src_id, e.predicate, e.dst_id, e.write_path) for e in edges_from_extractor] == [
        ("obj-doc", "authoredBy", "subj-priya", RELATION_STRUCTURAL),
        ("subj-priya", "participatesIn", "evt-review", RELATION_STRUCTURAL),
        ("subj-priya", "authoredBy", "subj-sam", RELATION_STRUCTURAL),
        ("subj-priya", "authoredBy", "obj-other", RELATION_STRUCTURAL),
    ]

    # Door 2 directly (`plan_relation_edges`): reverses the same two pairs and
    # declares the re-orientation on `RelationEdge.orientation`.
    direct_edges, direct_drops = plan_relation_edges(raw["relations"], index)
    assert direct_drops == []
    assert [(e.src_id, e.predicate, e.dst_id, e.write_path) for e in direct_edges] == [
        ("obj-doc", "authoredBy", "subj-priya", RELATION_STRUCTURAL),
        ("subj-priya", "participatesIn", "evt-review", RELATION_STRUCTURAL),
        ("subj-priya", "authoredBy", "subj-sam", RELATION_STRUCTURAL),
        ("subj-priya", "authoredBy", "obj-other", RELATION_STRUCTURAL),
    ]
    assert direct_edges[0].orientation["evidence"] == "ontology-3.6-authoredBy"
    assert direct_edges[1].orientation["evidence"] == "ontology-3.6-participatesIn"
    assert direct_edges[2].orientation is None
    assert direct_edges[3].orientation is None

    # `participatesIn` orientation also recognises PACK-declared Event kinds, not
    # only the core `CANONICAL_EVENT_KINDS` set: `venture:disbursement` is an
    # events-section kind, so an Event -> Subject emission reverses onto
    # Subject -> Event like any core Event.
    pack_entities = [
        {"name": "Priya", "kind": "core:naturalPerson"},
        {"name": "Disbursement", "kind": "venture:disbursement"},
    ]
    pack_index = {
        "Priya": [("subj-priya", "core:naturalPerson")],
        "Disbursement": [("evt-disbursement", "venture:disbursement")],
    }
    w_pack: list[str] = []
    kept_pack, dropped_pack = v2._assemble_relations(
        {"relations": [{"src": "Disbursement", "dst": "Priya",
                        "predicate": "participatesIn"}]},
        pack_entities,
        w_pack,
    )
    assert dropped_pack == 0, w_pack
    assert [(r["src"], r["predicate"], r["dst"]) for r in kept_pack] == [
        ("Priya", "participatesIn", "Disbursement"),
    ]
    pack_edges, pack_drops = plan_relation_edges(
        [{"src": "Disbursement", "dst": "Priya", "predicate": "participatesIn"}],
        pack_index,
    )
    assert pack_drops == []
    assert [(e.src_id, e.predicate, e.dst_id) for e in pack_edges] == [
        ("subj-priya", "participatesIn", "evt-disbursement"),
    ]


def test_member_of_and_has_member_normalise_onto_has_part_with_defined_direction():
    """#14936 Decision 1: `memberOf` (`member -> group`) reverses onto
    `group -[:hasPart]-> member` and `hasMember` (`group -> member`) normalises
    directly onto `group -[:hasPart]-> member` at both doors, idempotently and
    folding without double-counting.
    """
    entities = [
        {"name": "Priya", "kind": "core:naturalPerson"},
        {"name": "Platform team", "kind": "core:team"},
    ]
    index = {
        "Priya": [("subj-priya", "core:naturalPerson")],
        "Platform team": [("subj-team", "core:team")],
    }

    # 1. Standalone `memberOf` at Door 1 reverses endpoints and preserves stated verb.
    w_mem: list[str] = []
    kept_mem, drop_mem = v2._assemble_relations(
        {"relations": [{"src": "Priya", "dst": "Platform team", "predicate": "memberOf"}]},
        entities,
        w_mem,
    )
    assert drop_mem == 0, w_mem
    assert len(kept_mem) == 1
    assert kept_mem[0]["src"] == "Platform team"
    assert kept_mem[0]["dst"] == "Priya"
    assert kept_mem[0]["predicate"] == "hasPart"
    assert kept_mem[0]["semantics"] == "hasPart"
    assert kept_mem[0]["stated_predicate"] == "memberOf"
    assert kept_mem[0]["stated_src"] == "Priya"
    assert kept_mem[0]["stated_dst"] == "Platform team"
    assert not any("not a declared relation verb" in w for w in w_mem), w_mem

    # Door 1 -> Door 2 is idempotent: `plan_relation_edges` does NOT flip back.
    edges_chain, drops_chain = plan_relation_edges(kept_mem, index)
    assert drops_chain == []
    assert len(edges_chain) == 1
    assert edges_chain[0].src_id == "subj-team"
    assert edges_chain[0].dst_id == "subj-priya"
    assert edges_chain[0].predicate == "hasPart"
    assert edges_chain[0].write_path == RELATION_STRUCTURAL
    assert edges_chain[0].stated_predicate == "memberOf"

    # 2. Standalone `hasMember` at Door 1 keeps `group -> member` and normalises to `hasPart`.
    w_hm: list[str] = []
    kept_hm, drop_hm = v2._assemble_relations(
        {"relations": [{"src": "Platform team", "dst": "Priya", "predicate": "hasMember"}]},
        entities,
        w_hm,
    )
    assert drop_hm == 0, w_hm
    assert len(kept_hm) == 1
    assert kept_hm[0]["src"] == "Platform team"
    assert kept_hm[0]["dst"] == "Priya"
    assert kept_hm[0]["predicate"] == "hasPart"
    assert kept_hm[0]["semantics"] == "hasPart"
    assert kept_hm[0]["stated_predicate"] == "hasMember"
    assert "stated_src" not in kept_hm[0]

    # 3. `memberOf` reverses even when entity kinds are absent.
    w_nokind: list[str] = []
    kept_nk, drop_nk = v2._assemble_relations(
        {"relations": [{"src": "Priya", "dst": "Platform team", "predicate": "memberOf"}]},
        [{"name": "Priya"}, {"name": "Platform team"}],
        w_nokind,
    )
    assert drop_nk == 0, w_nokind
    assert [(r["src"], r["predicate"], r["dst"]) for r in kept_nk] == [
        ("Platform team", "hasPart", "Priya")
    ]

    # 4. Wrong-typed semantics on `memberOf` still warns rather than being swallowed.
    w_bad: list[str] = []
    kept_bad, drop_bad = v2._assemble_relations(
        {"relations": [{"src": "Priya", "dst": "Platform team", "predicate": "memberOf", "semantics": 42}]},
        entities,
        w_bad,
    )
    assert drop_bad == 0, w_bad
    assert kept_bad[0]["src"] == "Platform team" and kept_bad[0]["predicate"] == "hasPart"
    assert any("semantics is int, not a string" in w for w in w_bad), w_bad

    # 5. Order-independent dedup / folding of `memberOf` + `hasMember` + explicit `hasPart`
    # at BOTH doors -> ONE `Platform team -[:hasPart]-> Priya` edge.
    pair_variants = [
        [
            {"src": "Priya", "dst": "Platform team", "predicate": "memberOf"},
            {"src": "Platform team", "dst": "Priya", "predicate": "hasMember"},
        ],
        [
            {"src": "Platform team", "dst": "Priya", "predicate": "hasMember"},
            {"src": "Priya", "dst": "Platform team", "predicate": "memberOf"},
        ],
        [
            {"src": "Platform team", "dst": "Priya", "predicate": "hasPart"},
            {"src": "Priya", "dst": "Platform team", "predicate": "memberOf"},
        ],
    ]
    for rels in pair_variants:
        w_fold: list[str] = []
        k_fold, d_fold = v2._assemble_relations({"relations": rels}, entities, w_fold)
        assert d_fold == 0, w_fold
        assert len(k_fold) == 1
        assert (k_fold[0]["src"], k_fold[0]["predicate"], k_fold[0]["dst"]) == (
            "Platform team", "hasPart", "Priya",
        )
        assert k_fold[0].get("stated_predicate") in ("memberOf", "hasMember")

        edges_d2, drops_d2 = plan_relation_edges(rels, index)
        assert drops_d2 == []
        assert len(edges_d2) == 1
        assert edges_d2[0].src_id == "subj-team"
        assert edges_d2[0].dst_id == "subj-priya"
        assert edges_d2[0].predicate == "hasPart"
        assert edges_d2[0].write_path == RELATION_STRUCTURAL

    # 6. Direct `plan_relation_edges` on `memberOf` declares the reversal on `orientation`,
    # while `hasMember` normalises without marking a reversal.
    e_mem, d_mem = plan_relation_edges(
        [{"src": "Priya", "dst": "Platform team", "predicate": "memberOf"}],
        index,
    )
    assert d_mem == [] and len(e_mem) == 1
    assert (e_mem[0].src_id, e_mem[0].predicate, e_mem[0].dst_id, e_mem[0].stated_predicate) == (
        "subj-team", "hasPart", "subj-priya", "memberOf",
    )
    assert e_mem[0].orientation["evidence"] == "ontology-14936-memberOf-to-hasPart"

    e_hm, d_hm = plan_relation_edges(
        [{"src": "Platform team", "dst": "Priya", "predicate": "hasMember"}],
        index,
    )
    assert d_hm == [] and len(e_hm) == 1
    assert (e_hm[0].src_id, e_hm[0].predicate, e_hm[0].dst_id, e_hm[0].stated_predicate) == (
        "subj-team", "hasPart", "subj-priya", "hasMember",
    )
    assert e_hm[0].orientation is None

    # 7. A membership word in the optional `semantics` gloss drives the same
    # normalisation as a stated predicate (the `uses` alias precedent) at BOTH
    # doors: `semantics: memberOf` reverses `member -> group` onto
    # `group -[:hasPart]-> member` rather than half-rewriting the gloss alone.
    w_sem: list[str] = []
    kept_sem, drop_sem = v2._assemble_relations(
        {"relations": [{"src": "Priya", "dst": "Platform team",
                        "predicate": "hasPart", "semantics": "memberOf"}]},
        entities,
        w_sem,
    )
    assert drop_sem == 0, w_sem
    assert len(kept_sem) == 1
    assert (kept_sem[0]["src"], kept_sem[0]["predicate"], kept_sem[0]["dst"]) == (
        "Platform team", "hasPart", "Priya",
    )
    assert kept_sem[0]["semantics"] == "hasPart"
    sem_edges, sem_drops = plan_relation_edges(
        [{"src": "Priya", "dst": "Platform team",
          "predicate": "hasPart", "semantics": "memberOf"}],
        index,
    )
    assert sem_drops == [] and len(sem_edges) == 1
    assert (sem_edges[0].src_id, sem_edges[0].predicate, sem_edges[0].dst_id) == (
        "subj-team", "hasPart", "subj-priya",
    )
    sem_hm_edges, sem_hm_drops = plan_relation_edges(
        [{"src": "Platform team", "dst": "Priya",
          "predicate": "hasPart", "semantics": "hasMember"}],
        index,
    )
    assert sem_hm_drops == [] and len(sem_hm_edges) == 1
    assert (sem_hm_edges[0].src_id, sem_hm_edges[0].predicate, sem_hm_edges[0].dst_id) == (
        "subj-team", "hasPart", "subj-priya",
    )


def test_business_mapping_runner_aligns_membership_uses_authored_and_participates():
    """`evals/business-mapping/run_extractor.py` grades `memberOf` as reversed
    `hasPart`, `hasMember` as forward `hasPart`, `uses` as `access(read)`, and
    `authoredBy`/`participatesIn` directly, leaving zero registry predicate gaps.
    """
    runner = runpy.run_path(str(RUNNER))
    evaluate = runner["evaluate"]

    r_member_of = {
        "id": "R-01",
        "text": "Priya is a member of the platform team.",
        "from": "Priya",
        "to": "the platform team",
        "want": "memberOf",
        "dir": "as_written",
    }
    r_has_member = {
        "id": "R-03",
        "text": "The platform team includes Priya.",
        "from": "the platform team",
        "to": "Priya",
        "want": "hasMember",
        "dir": "as_written",
    }
    r_participates = {
        "id": "R-04",
        "text": "Priya takes part in the launch review.",
        "from": "Priya",
        "to": "the launch review",
        "want": "participatesIn",
        "dir": "as_written",
    }
    r_authored = {
        "id": "R-10",
        "text": "Priya wrote the design doc.",
        "from": "Priya",
        "to": "the design doc",
        "want": "authoredBy",
        "dir": "reversed",
    }
    r_uses = {
        "id": "R-12",
        "text": "The nightly job uses the audit-log module.",
        "from": "the nightly job",
        "to": "the audit-log module",
        "want": "uses",
        "dir": "as_written",
    }

    # `memberOf`: group -[:hasPart]-> member hits; reversed member -> group misses.
    assert evaluate(
        r_member_of,
        lambda _: {"payload": {}, "relations": [{"src": "Platform team", "dst": "Priya", "predicate": "hasPart"}]},
    )["verdict"] == "hit"
    assert evaluate(
        r_member_of,
        lambda _: {"payload": {}, "relations": [{"src": "Priya", "dst": "Platform team", "predicate": "hasPart"}]},
    )["verdict"] == "miss"

    # `hasMember`: group -[:hasPart]-> member hits; member -> group misses.
    assert evaluate(
        r_has_member,
        lambda _: {"payload": {}, "relations": [{"src": "Platform team", "dst": "Priya", "predicate": "hasPart"}]},
    )["verdict"] == "hit"
    assert evaluate(
        r_has_member,
        lambda _: {"payload": {}, "relations": [{"src": "Priya", "dst": "Platform team", "predicate": "hasPart"}]},
    )["verdict"] == "miss"

    # `uses`: `access(read)` hits; `access(write)` misses.
    assert evaluate(
        r_uses,
        lambda _: {
            "payload": {},
            "relations": [{
                "src": "the nightly job",
                "dst": "the audit-log module",
                "predicate": "access",
                "qualifier": "read",
            }],
        },
    )["verdict"] == "hit"
    assert evaluate(
        r_uses,
        lambda _: {
            "payload": {},
            "relations": [{
                "src": "the nightly job",
                "dst": "the audit-log module",
                "predicate": "access",
                "qualifier": "write",
            }],
        },
    )["verdict"] == "miss"

    # `authoredBy` and `participatesIn` grade directly in their declared directions.
    assert evaluate(
        r_authored,
        lambda _: {"payload": {}, "relations": [{"src": "the design doc", "dst": "Priya", "predicate": "authoredBy"}]},
    )["verdict"] == "hit"
    assert evaluate(
        r_participates,
        lambda _: {"payload": {}, "relations": [{"src": "Priya", "dst": "the launch review", "predicate": "participatesIn"}]},
    )["verdict"] == "hit"

    # Canonical expected predicates for all five live inside `declared_relation_predicates()`.
    allowed = declared_relation_predicates()
    assert allowed is not None
    canon_fn = runner["_canonical_relation_predicate"]
    for raw_want in ("memberOf", "hasMember", "uses", "authoredBy", "participatesIn"):
        assert canon_fn(raw_want) in allowed
