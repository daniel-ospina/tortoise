"""#11656 — Endpoint-kind binding gate CI pins (1..15, 15b, 16, 17, 18).

Covers D1, D2, D3 (2026-12-20 Option A + Explicit Cross-Pack Enforcement
ruling, #11656 comment 7893190772), and D5 advisory guidance, plus the
real-world `requirement --hasPart--> workflow` reversal regression.
"""
from __future__ import annotations

import ast
import json
import re
from pathlib import Path

import pytest
import yaml

from tortoise.enforcement import resolve_enforcement
from tortoise.extractor_v2 import _pack_relations_text
from tortoise.kind_pair_binding import (
    KindPairViolationError,
    allowed_relations_for_pair,
    enforce_kind_pair,
    kind_pair_verdict,
    relations_for_namespaces,
    resolve_kind_pair_severity,
)
from tortoise.pack_registry import PackRegistry, default_packs_dir
from tortoise.pack_state import set_graph_packs
from tortoise.sdk import TortoiseSDK

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_shipped_registry() -> PackRegistry:
    reg = PackRegistry(default_packs_dir())
    assert reg.load_all() == 9
    assert reg.errors == {}
    return reg


def _write_pack(
    base: Path,
    ns: str,
    *,
    object_kinds: list[str],
    relations: list[dict] | None = None,
    depends_on: list[str] | None = None,
    rel_enforcement: dict[str, str] | None = None,
    equivalent_to: dict[str, list[str]] | None = None,
    subclass_of: dict[str, str] | None = None,
) -> None:
    d = base / ns
    d.mkdir(parents=True, exist_ok=True)
    onto: dict = {
        "extends": "core",
        "objectKinds": list(object_kinds),
        "relations": list(relations or ()),
    }
    if equivalent_to:
        onto["kindDefs"] = [
            {"kind": k, "equivalentTo": eq} for k, eq in equivalent_to.items()
        ]
    if subclass_of:
        onto.setdefault("kindDefs", [])
        for k, parent in subclass_of.items():
            onto["kindDefs"].append({"kind": k, "subclassOf": parent})
    doc = {
        "namespace": ns,
        "name": ns.title(),
        "depends_on": list(depends_on or ()),
        "ontology": onto,
        "extraction": {
            "active": True,
            "enforcement": {
                "default": "warn",
                "relations": dict(rel_enforcement or {}),
            },
        },
    }
    (d / "manifest.yaml").write_text(yaml.safe_dump(doc), encoding="utf-8")


@pytest.fixture
def sdk(tmp_path):
    db = tmp_path / "gate_11656.db"
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    inst = TortoiseSDK(str(db), event_log_path=str(log_dir / "events.jsonl"))
    yield inst
    inst.close()


def _obj(sdk: TortoiseSDK, name: str, kind: str) -> str:
    return sdk._create_object(name=name, objectKind=kind)["id"]


@pytest.mark.parametrize("kind", ["product-strategy:component", "component"])
def test_object_create_stores_the_current_kind_used_by_links(sdk, tmp_path, kind):
    from tortoise.skos_kind_resolver import resolve_kind_concept_id

    node = sdk.create_entity("object", "Billing engine", objectKind=kind)["node"]
    concept_id = resolve_kind_concept_id(kind, table="object")
    assert node["objectKind"] == kind
    assert concept_id and node["kindConceptId"] == concept_id
    assert sdk._endpoint_kind_map([node["id"]]) == {node["id"]: ("Object", kind)}
    journal = tmp_path / "logs" / "events.jsonl"
    records = [json.loads(line) for line in journal.read_text().splitlines()]
    created = next(event for event in records
                   if event.get("type") == "ObjectRegistered" and event["id"] == node["id"])
    assert created["_skos_inferred"] == ["kind"]


def test_question_rechecks_option_kind_after_vocabulary_change(sdk, monkeypatch):
    from tortoise import decide_wiring
    from tortoise.sdk import InvalidObjectKind
    from tortoise.skos_kind_resolver import CORE_OBJECT_TYPES_SCHEME
    from tortoise.skos_type_seeder import ConceptSeedSpec, _concept_seed_event

    kind = ConceptSeedSpec(scheme_slug=CORE_OBJECT_TYPES_SCHEME,
                           slug="core:proposalForTest", pref_label="Proposal")
    monkeypatch.setattr(decide_wiring, "DEFAULT_OPTION_KIND", kind.slug)
    with pytest.raises(InvalidObjectKind):
        sdk._write_question(["Alpha", "Beta"], [])

    sdk._apply_and_journal(sdk._get_proj(), _concept_seed_event(kind))
    ids = sdk._write_question(["Alpha", "Beta"], [])["option_ids"]
    assert len(ids) == 2
    assert sdk._endpoint_kind_map(ids) == {i: ("Object", kind.slug) for i in ids}


def test_object_create_uses_the_declared_concept_for_bare_issue(sdk):
    from tortoise.skos_kind_resolver import resolve_kind_concept_id

    node = sdk.create_entity("object", "A tracked issue", objectKind="issue")["node"]
    assert node["objectKind"] == "issue"
    assert node["kindConceptId"] == resolve_kind_concept_id("dev:issue", table="object")


def test_object_create_treats_blank_snake_case_kind_as_omitted(sdk):
    node = sdk.create_entity("object", "Untyped object", object_kind=" ")["node"]
    assert node["objectKind"] == "other"


@pytest.mark.parametrize("kind", ["product-strategy:architecture", "core:decision"])
def test_object_create_refuses_retired_and_undeclared_kinds(sdk, kind):
    with pytest.raises(ValueError, match="Object creation refused") as refused:
        sdk.create_entity("object", "Untyped candidate", props={"object_kind": kind})
    assert kind in str(refused.value)
    if kind == "product-strategy:architecture":
        assert "product-strategy:component" in str(refused.value)
        assert "product-strategy:interface" in str(refused.value)
        assert "unit of functionality" in str(refused.value)
    assert not sdk._get_proj().g.ro_query(
        "MATCH (n:Object {name: 'Untyped candidate'}) RETURN n.id"
    ).result_set


def test_object_create_refuses_conflicting_type_fields(sdk):
    with pytest.raises(ValueError, match="give different types"):
        sdk.create_entity("object", "Ambiguous item", objectKind="core:workflow",
                          object_kind="product-strategy:architecture")


def test_object_create_refuses_a_type_id_for_a_different_kind(sdk):
    from tortoise.skos_kind_resolver import resolve_kind_concept_id

    with pytest.raises(ValueError, match="supplied type ID"):
        sdk.create_entity("object", "Wrong type ID", objectKind="core:workflow",
                          kindConceptId=resolve_kind_concept_id("core:goal", table="object"))


def test_name_based_routing_cannot_replace_a_retired_object_kind(sdk):
    with pytest.raises(ValueError, match="product-strategy:architecture"):
        sdk.create_entity("object", "issue:sample/repo#42",
                          objectKind="product-strategy:architecture")


def _subj(sdk: TortoiseSDK, name: str, kind: str = "naturalPerson") -> str:
    return sdk._create_subject(name=name, subjectKind=kind)["id"]


# ── Pins 1–6: Core verdicts, AX message, D1 fail-open, D2 closure ─────────────


def test_pin_1_and_2_declared_match_ok_and_contradiction_mismatch_ax():
    reg = _load_shipped_registry()
    ok = kind_pair_verdict(
        predicate="dependsOn",
        from_kind="dev:api",
        to_kind="dev:database",
        registry=reg,
    )
    assert ok.verdict == "ok"

    bad = kind_pair_verdict(
        predicate="dependsOn",
        from_kind="dev:epic",
        to_kind="dev:issue",
        registry=reg,
    )
    assert bad.verdict == "mismatch"
    assert bad.reversed is False
    assert "dependsOn" in bad.message
    assert "dev:api -> dev:database" in bad.message
    assert "dev:epic -> dev:issue" in bad.message


def test_pin_1_real_bug_requirement_has_part_workflow_reversed():
    reg = _load_shipped_registry()
    ok = kind_pair_verdict(
        predicate="hasPart",
        from_kind="core:workflow",
        to_kind="product-strategy:requirement",
        registry=reg,
    )
    assert ok.verdict == "ok"

    rev = kind_pair_verdict(
        predicate="hasPart",
        from_kind="product-strategy:requirement",
        to_kind="core:workflow",
        registry=reg,
    )
    assert rev.verdict == "mismatch"
    assert rev.reversed is True
    assert "reversed orientation" in rev.message
    assert "core:workflow --hasPart--> product-strategy:requirement" in rev.message


def test_pin_3_unknown_or_unclassified_kind_fails_open():
    reg = _load_shipped_registry()
    for fk, tk in [
        (None, "dev:database"),
        ("", "dev:database"),
        ("   ", "dev:database"),
        ("unclassified", "dev:database"),
        ("dev:api", "unclassified"),
        ("core:unclassified", "dev:database"),
        ("other", "dev:database"),
        ("core:other", "other"),
    ]:
        v = kind_pair_verdict(
            predicate="dependsOn", from_kind=fk, to_kind=tk, registry=reg
        )
        assert v.verdict == "unknown_kind", (fk, tk, v)
        # enforce_kind_pair must NEVER raise on unknown_kind
        out = enforce_kind_pair(
            predicate="dependsOn", from_kind=fk, to_kind=tk, registry=reg
        )
        assert out.verdict == "unknown_kind"


def test_pin_4_5_6_d2_subclass_bare_and_equivalent_to():
    reg = _load_shipped_registry()
    # Pin 4: Core Project -> WorkItem accepts declared subclasses (dev:epic -> dev:issue)
    v_sub = kind_pair_verdict(
        predicate="hasPart",
        from_kind="dev:epic",
        to_kind="dev:issue",
        registry=reg,
    )
    assert v_sub.verdict == "ok"

    # Pin 5: bare and prefixed forms both resolve (core:goal / goal; dev:issue / issue)
    v_bare = kind_pair_verdict(
        predicate="hasTarget",
        from_kind="goal",
        to_kind="target",
        registry=reg,
    )
    assert v_bare.verdict == "ok"

    # Pin 6: equivalentTo sibling (pm:issue <-> dev:issue)
    v_eq = kind_pair_verdict(
        predicate="partOfSprint",
        from_kind="pm:sprint",
        to_kind="pm:issue",
        bound_ns=frozenset({"dev", "pm"}),
        registry=reg,
    )
    assert v_eq.verdict == "ok"


# ── Pin 7, 10, 11, 12: Option A + Explicit Cross-Pack + Tri-state ─────────────


def test_pin_7_and_option_a_cross_pack_matrix():
    reg = _load_shipped_registry()

    # Core-only graph (frozenset()): Core rules bind, pack rules unbound
    core_rules = relations_for_namespaces(reg, frozenset())
    assert all(r["pack"] == "core" for r in core_rules)
    assert (
        kind_pair_verdict(
            predicate="hasTarget",
            from_kind="core:goal",
            to_kind="core:target",
            bound_ns=frozenset(),
            registry=reg,
        ).verdict
        == "ok"
    )
    assert (
        kind_pair_verdict(
            predicate="dependsOn",
            from_kind="dev:epic",
            to_kind="dev:issue",
            bound_ns=frozenset(),
            registry=reg,
        ).verdict
        == "unbound"
    )

    # Single installed pack (dev only, pm NOT installed):
    # dev's cross-pack partOfSprint (pm:sprint -> dev:issue) MUST be unbound
    assert (
        kind_pair_verdict(
            predicate="partOfSprint",
            from_kind="pm:sprint",
            to_kind="dev:issue",
            bound_ns=frozenset({"dev"}),
            registry=reg,
        ).verdict
        == "unbound"
    )
    assert (
        kind_pair_verdict(
            predicate="partOfSprint",
            from_kind="dev:issue",
            to_kind="pm:card",
            bound_ns=frozenset({"dev"}),
            registry=reg,
        ).verdict
        == "unbound"
    )

    # Both dev and pm installed: cross-pack partOfSprint binds!
    assert (
        kind_pair_verdict(
            predicate="partOfSprint",
            from_kind="pm:sprint",
            to_kind="dev:issue",
            bound_ns=frozenset({"dev", "pm"}),
            registry=reg,
        ).verdict
        == "ok"
    )
    assert (
        kind_pair_verdict(
            predicate="partOfSprint",
            from_kind="dev:issue",
            to_kind="pm:sprint",
            bound_ns=frozenset({"dev", "pm"}),
            registry=reg,
        ).verdict
        == "mismatch"
    )
    # Non-installed pack cannot authorize its relations (Pin 7)
    assert (
        kind_pair_verdict(
            predicate="marks",
            from_kind="portfolio:valuationMark",
            to_kind="venture:investment",
            bound_ns=frozenset({"dev"}),
            registry=reg,
        ).verdict
        == "unbound"
    )


def test_pin_10_cross_universe_declarations_bind_when_both_installed():
    reg = _load_shipped_registry()
    cases = [
        ("implements", "dev:issue", "product-strategy:feature", {"dev", "product-strategy"}),
        ("deploysTo", "dev:code", "core:deployment", {"dev"}),
        ("constrainedBy", "venture:investment", "portfolio:mandate", {"venture", "portfolio"}),
        ("marks", "portfolio:valuationMark", "venture:investment", {"venture", "portfolio"}),
        ("manifests", "dev:incident", "product-strategy:customerProblem", {"dev", "product-strategy"}),
        ("partOfSprint", "pm:sprint", "dev:issue", {"dev", "pm"}),
        ("addresses", "dev:epic", "core:goal", {"dev"}),
        ("related", "dev:doraMetric", "dev:software", {"dev"}),
        ("related", "dev:doraMetric", "product-strategy:component", {"dev", "product-strategy"}),
        ("measuredBy", "core:goal", "core:indicator", set()),
        ("hasTarget", "core:goal", "core:target", set()),
        ("hasTarget", "core:indicator", "core:target", set()),
        ("assignedTo", "pm:card", "core:naturalPerson", {"pm"}),
        ("assignedTo", "venture:actionItem", "core:naturalPerson", {"venture"}),
        ("holds", "venture:investment", "core:organization", {"venture"}),
        ("ownedBy", "core:goal", "core:team", set()),
    ]
    for pred, fk, tk, ns in cases:
        v = kind_pair_verdict(
            predicate=pred,
            from_kind=fk,
            to_kind=tk,
            bound_ns=frozenset(ns),
            registry=reg,
        )
        assert v.verdict == "ok", f"{pred} {fk}->{tk} with {ns}: {v}"


def test_pin_11_addresses_on_foreign_kinds_is_unbound_not_mismatch():
    reg = _load_shipped_registry()
    v = kind_pair_verdict(
        predicate="addresses",
        from_kind="acme:widget",
        to_kind="acme:sprocket",
        registry=reg,
    )
    assert v.verdict == "unbound"


def test_pin_12_layer_valued_subject_binds():
    reg = _load_shipped_registry()
    v = kind_pair_verdict(
        predicate="ownedBy",
        from_kind="core:goal",
        to_kind="core:naturalPerson",
        bound_ns=frozenset(),
        registry=reg,
    )
    assert v.verdict == "ok"
    v_rev = kind_pair_verdict(
        predicate="ownedBy",
        from_kind="core:naturalPerson",
        to_kind="core:goal",
        bound_ns=frozenset(),
        registry=reg,
    )
    assert v_rev.verdict == "mismatch"
    assert v_rev.reversed is True


def test_universal_stewardship_and_open_related():
    reg = _load_shipped_registry()
    assert (
        kind_pair_verdict(
            predicate="ownedBy",
            from_kind="dev:api",
            to_kind="core:naturalPerson",
            registry=reg,
        ).verdict
        == "ok"
    )
    assert (
        kind_pair_verdict(
            predicate="ownedBy",
            from_kind="core:naturalPerson",
            to_kind="dev:api",
            registry=reg,
        ).verdict
        == "mismatch"
    )
    assert (
        kind_pair_verdict(
            predicate="ownedBy",
            from_kind="core:goal",
            to_kind="core:goal",
            registry=reg,
        ).verdict
        == "mismatch"
    )
    # Open association `related`: declared match -> ok, other pair -> unbound
    assert (
        kind_pair_verdict(
            predicate="related",
            from_kind="core:risk",
            to_kind="core:goal",
            registry=reg,
        ).verdict
        == "ok"
    )
    assert (
        kind_pair_verdict(
            predicate="related",
            from_kind="core:goal",
            to_kind="core:plan",
            registry=reg,
        ).verdict
        == "unbound"
    )


# ── Pins 8, 9, 13, 16: Default-block, explicit warn override, resolve_enforcement ─


def test_pin_8_and_9_default_block_and_explicit_warn_override(tmp_path):
    packs = tmp_path / "packs"
    _write_pack(
        packs,
        "alpha",
        object_kinds=["widget", "gadget"],
        relations=[
            {
                "predicate": "wiresTo",
                "mechanism": "IMPL",
                "semantics": "addresses",
                "fromKind": "alpha:widget",
                "toKind": "alpha:gadget",
            },
            {
                "predicate": "softLinks",
                "mechanism": "IMPL",
                "semantics": "addresses",
                "fromKind": "alpha:widget",
                "toKind": "alpha:gadget",
            },
        ],
        rel_enforcement={"softLinks": "warn"},
    )
    reg = PackRegistry(str(packs))
    reg.load_all()
    assert reg.errors == {}

    # Pin 8: no enforcement.relations entry -> blocks by default
    assert resolve_kind_pair_severity("wiresTo", registry=reg) == "block"
    with pytest.raises(KindPairViolationError) as exc:
        enforce_kind_pair(
            predicate="wiresTo",
            from_kind="alpha:gadget",
            to_kind="alpha:widget",
            registry=reg,
        )
    assert exc.value.verdict.reversed is True

    # Pin 9: explicit warn -> does not raise
    assert resolve_kind_pair_severity("softLinks", registry=reg) == "warn"
    res = enforce_kind_pair(
        predicate="softLinks",
        from_kind="alpha:gadget",
        to_kind="alpha:widget",
        registry=reg,
    )
    assert res.verdict == "mismatch"


def test_pin_13_mutation_guard_rejects_mismatched_binding():
    reg = _load_shipped_registry()
    with pytest.raises(KindPairViolationError):
        enforce_kind_pair(
            predicate="dependsOn",
            from_kind="dev:database",
            to_kind="dev:api",
            registry=reg,
        )


def test_pin_16_resolve_enforcement_respects_installed_namespaces(tmp_path, monkeypatch):
    from tortoise import domain_loader

    packs = tmp_path / "packs"
    _write_pack(
        packs,
        "alpha",
        object_kinds=["item"],
        relations=[
            {
                "predicate": "sharedRel",
                "mechanism": "IMPL",
                "semantics": "addresses",
                "fromKind": "alpha:item",
                "toKind": "alpha:item",
            }
        ],
        rel_enforcement={"sharedRel": "retry"},
    )
    _write_pack(
        packs,
        "beta",
        object_kinds=["thing"],
        relations=[
            {
                "predicate": "sharedRel",
                "mechanism": "IMPL",
                "semantics": "addresses",
                "fromKind": "beta:thing",
                "toKind": "beta:thing",
            }
        ],
        rel_enforcement={"sharedRel": "warn"},
    )
    reg = PackRegistry(str(packs))
    reg.load_all()
    assert reg.errors == {}
    monkeypatch.setattr(domain_loader, "_get_registry", lambda: reg)

    # Catalog union sees alpha's retry
    assert resolve_enforcement(relation="sharedRel") == "retry"
    # Installed set containing only beta must NOT inherit alpha's retry
    assert resolve_enforcement(relation="sharedRel", installed_namespaces=frozenset({"beta"})) == "warn"
    assert resolve_enforcement(relation="sharedRel", installed_namespaces=frozenset({"alpha"})) == "retry"
    # Namespaced kind from uninstalled pack degrades to warn
    assert resolve_enforcement(kind="alpha:item", installed_namespaces=frozenset({"beta"})) == "warn"


# ── Pin 14: Live doors (create_direct_edge, link_entities, create_operator, create_edge) ─


def test_pin_14_live_doors_enforce_kind_pair_including_point_bearing(sdk):
    api = _obj(sdk, "API", "dev:api")
    db = _obj(sdk, "DB", "dev:database")
    owner = _subj(sdk, "Alice")
    claim = sdk._create_point("statement", "System is healthy")["id"]

    # Valid operator & structural writes pass (dependsOn is eager coherence under D1-A / #17125)
    assert sdk.link_entities("dependsOn", api, db)["id"]
    assert sdk._create_direct_edge("IMPL", api, db, label="dependsOn")["created"] is True
    assert sdk.link_entities("ownedBy", api, owner)["created"] is True

    # Reversed dependsOn blocked at link_entities (create_edge), create_direct_edge, create_operator
    with pytest.raises(KindPairViolationError):
        sdk.link_entities("dependsOn", db, api)
    with pytest.raises(KindPairViolationError):
        sdk._create_direct_edge("IMPL", db, api, label="dependsOn")
    with pytest.raises(KindPairViolationError):
        sdk._create_operator("IMPL", db, [api], label="dependsOn")

    # Point-bearing pair through create_direct_edge (both directions)
    # `agent-ops:groundedIn` is a real Point-bearing rule (core:rule -> agent-ops:rationale).
    rule = _obj(sdk, "No unreviewed merges", "core:rule")
    rat = sdk._create_point("agent-ops:rationale", "Prevents silent regressions")["id"]
    assert sdk._create_direct_edge("IMPL", rule, rat, label="groundedIn")["created"] is True
    with pytest.raises(KindPairViolationError):
        sdk._create_direct_edge("IMPL", rat, rule, label="groundedIn")
    with pytest.raises(KindPairViolationError):
        sdk._create_direct_edge("IMPL", claim, rule, label="groundedIn")

    # direction="<-" flips the judged pair so reversed args become valid
    ok_rev = sdk._create_direct_edge("IMPL", db, api, label="dependsOn", direction="<-")
    assert ok_rev["created"] is True

    # Pack-scoped isolation via set_graph_packs: core-only graph leaves dev rules unbound
    set_graph_packs(sdk, packs=[])
    assert sdk._get_proj().get_installed_pack_namespaces() == frozenset()
    assert sdk.link_entities("dependsOn", db, api)["id"]


# ── Pins 15 & 15b: Replay folds classify, count, NEVER raise, NEVER skip MERGE ─


def test_pin_15_operator_replay_fold_classifies_and_still_writes(sdk):
    api = _obj(sdk, "API", "dev:api")
    db = _obj(sdk, "DB", "dev:database")
    proj = sdk._get_proj()
    proj._kind_pair_replay_stats.clear()
    proj._kind_pair_replay_mismatches.clear()

    # Pre-create operator node for the fold
    op_id = "op_replay_15"
    proj.g.query(
        "CREATE (:Point {id:$id, is_operator:true, op_type:'IMPL', label:'dependsOn'})",
        params={"id": op_id},
    )
    proj._create_edges(
        {
            "id": op_id,
            "label": "dependsOn",
            "direction": "->",
            "operator": {"op_type": "IMPL", "inputs": [db, api]},
        }
    )
    # Verdict computed & counted as mismatch
    assert proj._kind_pair_replay_stats.get("mismatch", 0) == 1
    assert len(proj._kind_pair_replay_mismatches) == 1
    # AND the committed edge is still written (never skipped)
    rows = proj.g.query(
        "MATCH (:Point {id:$oid})-[r:IMPL]->(:Object {id:$aid}) RETURN count(r)",
        params={"oid": op_id, "aid": api},
    ).result_set
    assert rows[0][0] == 1


def test_pin_15b_direct_edge_created_fold_reads_label_and_still_writes(sdk, tmp_path):
    import json

    api = _obj(sdk, "API", "dev:api")
    db = _obj(sdk, "DB", "dev:database")
    proj = sdk._get_proj()
    log_dir = tmp_path / "replay_15b"
    log_dir.mkdir()
    events = [
        {"type": "ObjectRegistered", "id": api, "name": "API", "object_kind": "dev:api"},
        {"type": "ObjectRegistered", "id": db, "name": "DB", "object_kind": "dev:database"},
        {
            "type": "DirectEdgeCreated",
            "id": f"{db}->{api}:IMPL",
            "src": db,
            "tgt": api,
            "edge_type": "IMPL",
            "label": "dependsOn",
            "direction": "->",
        },
    ]
    (log_dir / "001.jsonl").write_text(
        "\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8"
    )
    proj._kind_pair_replay_stats.clear()
    proj._kind_pair_replay_mismatches.clear()
    proj._rebuild_all_replay(str(log_dir), confirm_destructive=True)

    # Reads predicate from ev["label"] (`dependsOn`), NOT edge_type (`IMPL`)
    assert proj._kind_pair_replay_stats.get("mismatch", 0) >= 1
    assert any(
        m["predicate"] == "dependsOn"
        and m["from_kind"] == "dev:database"
        and m["to_kind"] == "dev:api"
        for m in proj._kind_pair_replay_mismatches
    )
    # AND the committed edge is still written
    rows = proj.g.query(
        "MATCH (:Object {id:$src})-[r:IMPL]->(:Object {id:$tgt}) RETURN r.label",
        params={"src": db, "tgt": api},
    ).result_set
    assert rows and rows[0][0] == "dependsOn"


# ── Pin 17: D5 advisory guidance matches gate declarations ────────────────────


def test_pin_17_allowed_relations_and_extractor_guidance_stay_aligned():
    reg = _load_shipped_registry()
    alts = {
        r["predicate"]
        for r in allowed_relations_for_pair(
            "core:workflow", "product-strategy:requirement", registry=reg
        )
    }
    assert "hasPart" in alts

    master = {"_installed_namespaces": frozenset({"dev", "pm"})}
    rendered = _pack_relations_text(master)
    assert "partOfSprint(pm:sprint->dev:issue)" in rendered
    assert "marks(" not in rendered  # portfolio/venture not installed


# ── Pin 18: Mechanical writer census over parameterised Cypher writers ────────


_GATED_WRITERS = {
    ("tortoise/sdk.py", "_create_operator"),
    ("tortoise/sdk.py", "_create_direct_edge"),
    ("tortoise/sdk.py", "_ingest"),
    ("tortoise/memory_consolidation.py", "_direct_ready"),
    ("tortoise/projection/edges.py", "create_edge"),
    ("tortoise/projection/edges.py", "create_about_edge"),
    ("tortoise/projection/edges.py", "_create_edges"),
}

_NON_CYPHER_GATED_WRITERS = {
    ("tortoise/sdk.py", "_create_structural_edge_with_denial"),
}

_EXEMPT_WRITERS = {
    ("tortoise/cache_projection.py", "relation_statement"): "Cypher builder helper (callers gate)",
    ("tortoise/entity_resolver.py", "_repoint_entity_edges"): "repoints existing edges during entity merge",
    ("tortoise/hosted_backup.py", "_require_served_restore_labels"): "backup restore replay",
    ("tortoise/hosted_backup.py", "restore_graph"): "backup restore replay",
    ("tortoise/mcp_server.py", "_preview_supersede"): "dry-run supersede preview",
    ("tortoise/memory_consolidation.py", "_cite_agent_source"): "provenance source citation edge",
    ("tortoise/onboarding/state.py", "write_onboards_edge"): "onboarding internal edge",
    ("tortoise/onboarding/state.py", "write_completed_step"): "onboarding internal edge",
    ("tortoise/onboarding/state.py", "write_fork"): "onboarding internal edge",
    ("tortoise/onboarding/state.py", "write_fork_unsure_at"): "onboarding internal edge",
    ("tortoise/onboarding/state.py", "write_compact"): "onboarding internal edge",
    ("tortoise/projection/__init__.py", "_rebuild_all_replay"): "onboarding/supersede/repoint replay legs",
    ("tortoise/projection/__init__.py", "_materialize_skos_edges"): "SKOS taxonomy edge materialization",
    ("tortoise/projection/edges.py", "_mint_source_identity"): "provenance source identity edge",
    ("tortoise/projection/edges.py", "wire_about_link"): "about* structural link helper",
    ("tortoise/projection/edges.py", "_fold_concept_linked"): "SKOS concept link fold",
    ("tortoise/projection/edges.py", "_repoint_operator_hops"): "repoints existing operator edges during supersede replay/reconciliation",
    ("tortoise/projection/entities.py", "_fold_entity_linked_reason"): "internal reason edge fold",
    ("tortoise/projection/entities.py", "_link_entity_kind_concept"): "SKOS kind-concept link",
    ("tortoise/projection/entities.py", "_repoint_superseded_concept_tags"): "concept tag repoint",
    ("tortoise/sdk.py", "_supersede_point"): "transfers existing edges during supersede",
    ("tortoise/session_link.py", "link_entity"): "session provenance link",
}

_PARAM_REL_PAT = re.compile(
    r"(?:MERGE|CREATE)\s*\([^)]*\)-\[(?:[A-Za-z_][A-Za-z0-9_]*)?:\{[^}]+\}[^\]]*\]->\([^)]*\)"
)


def test_pin_18_writer_census_covers_every_parameterised_rel_writer():
    def _enclosing(tree: ast.AST, lineno: int) -> str:
        best = "<module>"
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                end = getattr(node, "end_lineno", node.lineno)
                if node.lineno <= lineno <= end:
                    best = node.name
        return best

    found: set[tuple[str, str]] = set()
    for path in sorted((REPO_ROOT / "tortoise").rglob("*.py")):
        rel = str(path.relative_to(REPO_ROOT))
        src = path.read_text(encoding="utf-8")
        tree = ast.parse(src)
        comment_lines = {
            i for i, ln in enumerate(src.splitlines(), 1) if ln.lstrip().startswith("#")
        }
        for m in _PARAM_REL_PAT.finditer(src):
            lineno = src[: m.start()].count("\n") + 1
            if lineno in comment_lines:
                continue
            found.add((rel, _enclosing(tree, lineno)))

    # Every gated writer must actually call enforce_kind_pair inside its OWN function AST
    parsed_trees: dict[str, ast.AST] = {}
    for rel, fn in sorted(_GATED_WRITERS | _NON_CYPHER_GATED_WRITERS):
        tree = parsed_trees.get(rel)
        if tree is None:
            tree = ast.parse((REPO_ROOT / rel).read_text(encoding="utf-8"))
            parsed_trees[rel] = tree
        fn_nodes = [
            node
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == fn
        ]
        assert fn_nodes, f"{rel}::{fn} function definition not found"
        has_call = any(
            isinstance(node, ast.Call)
            and (
                (isinstance(node.func, ast.Name) and node.func.id == "enforce_kind_pair")
                or (isinstance(node.func, ast.Attribute) and node.func.attr == "enforce_kind_pair")
            )
            for fn_node in fn_nodes
            for node in ast.walk(fn_node)
        )
        assert has_call, f"{rel}::{fn} missing enforce_kind_pair() call inside its body"

    unknown = found - _GATED_WRITERS - set(_EXEMPT_WRITERS)
    assert not unknown, (
        f"Unclassified parameterised-rel Cypher writer(s) found: {sorted(unknown)}. "
        "Route each through enforce_kind_pair or document its exemption in _EXEMPT_WRITERS."
    )


def test_endpoint_namespaces_covers_subject_kinds_and_legacy_aliases():
    from types import SimpleNamespace

    from tortoise.kind_pair_binding import _endpoint_namespaces

    reg = _load_shipped_registry()

    # Shipped pack subject_kinds resolve to their owning pack and enforce mismatch
    assert _endpoint_namespaces("product-strategy:customer", reg) == frozenset(
        {"product-strategy"}
    )
    assert _endpoint_namespaces("product-strategy:competitor", reg) == frozenset(
        {"product-strategy"}
    )
    assert (
        kind_pair_verdict(
            predicate="addresses",
            from_kind="product-strategy:customer",
            to_kind="product-strategy:feature",
            bound_ns=frozenset({"product-strategy"}),
            registry=reg,
        ).verdict
        == "mismatch"
    )

    # Synthetic pack declaring source_kinds and action_kinds resolves prefixed and bare
    syn_pack = SimpleNamespace(
        object_kinds=(),
        subject_kinds=(),
        event_kinds=(),
        point_kinds=(),
        document_kinds=(),
        source_kinds=("telemetryFeed",),
        action_kinds=("deployAction",),
    )
    syn_reg = SimpleNamespace(packs={"syn": syn_pack})
    assert _endpoint_namespaces("syn:telemetryFeed", syn_reg) == frozenset({"syn"})
    assert _endpoint_namespaces("telemetryFeed", syn_reg) == frozenset({"syn"})
    assert _endpoint_namespaces("syn:deployAction", syn_reg) == frozenset({"syn"})
    assert _endpoint_namespaces("deployAction", syn_reg) == frozenset({"syn"})

    # LEGACY_KIND_ALIASES reverse lookup maps aliases to their true owning namespaces
    assert _endpoint_namespaces("dev:requirement", reg) == frozenset({"product-strategy"})
    assert _endpoint_namespaces("product-strategy:architecture", reg) == frozenset(
        {"product-strategy"}
    )
    assert _endpoint_namespaces("agent-ops:rule", reg) == frozenset({"core"})
    assert _endpoint_namespaces("dev:risk", reg) == frozenset({"core"})
    assert _endpoint_namespaces("dev:deployment", reg) == frozenset({"core"})
    assert (
        kind_pair_verdict(
            predicate="dependsOn",
            from_kind="dev:requirement",
            to_kind="dev:database",
            registry=reg,
        ).verdict
        == "mismatch"
    )

    # Unregistered synthetic kind remains unbound (frozenset())
    assert _endpoint_namespaces("dev:service", reg) == frozenset()


# ── R3 regression coverage ────────────────────────────────────────────────────


def test_r3_p1_1_document_stewardship_and_document_haspart(sdk):
    reg = _load_shipped_registry()
    # Unit: Document kinds without labels match Document -> Subject stewardship
    assert (
        kind_pair_verdict(
            predicate="authoredBy",
            from_kind="strategyDoc",
            to_kind="naturalPerson",
            registry=reg,
        ).verdict
        == "ok"
    )
    assert (
        kind_pair_verdict(
            predicate="authoredBy",
            from_kind="naturalPerson",
            to_kind="strategyDoc",
            registry=reg,
        ).verdict
        == "mismatch"
    )
    assert (
        kind_pair_verdict(
            predicate="hasPart",
            from_kind="document",
            to_kind="document",
            registry=reg,
        ).verdict
        == "ok"
    )
    assert (
        kind_pair_verdict(
            predicate="hasPart",
            from_kind="strategyDoc",
            to_kind="brief",
            registry=reg,
        ).verdict
        == "ok"
    )
    assert (
        kind_pair_verdict(
            predicate="hasPart",
            from_kind="strategyDoc",
            to_kind="core:goal",
            registry=reg,
        ).verdict
        == "mismatch"
    )

    alice = sdk.create_entity("subject", "Alice", subjectKind="naturalPerson")["node"]["id"]
    d1 = sdk.create_entity("document", "Q4 Strategy", documentKind="strategyDoc", authoredBy=alice)["node"]["id"]
    d2 = sdk.create_entity("document", "Q4 Plan", documentKind="planDoc", ownedBy=alice)["node"]["id"]
    d3 = sdk._create_document("Q4 Brief", "brief", managedBy=alice)["id"]
    assert sdk.link_entities("authoredBy", d2, alice)
    assert sdk.link_entities("ownedBy", d3, alice)
    assert sdk._create_edge("hasPart", d1, d2)["created"] is True
    with pytest.raises(KindPairViolationError):
        sdk.link_entities("authoredBy", alice, d1)


def test_r3_p1_2_reverse_direction_rejects_reversed_orientation(sdk):
    reg = _load_shipped_registry()
    for pred, fk, tk in (
        ("addresses", "dev:epic", "core:goal"),
        ("groundedIn", "core:rule", "agent-ops:rationale"),
        ("ownedBy", "core:goal", "core:naturalPerson"),
        ("serves", "product-strategy:feature", "product-strategy:userJourney"),
        ("realises", "dev:code", "dev:software"),
    ):
        v = kind_pair_verdict(
            predicate=pred,
            from_kind=fk,
            to_kind=tk,
            direction="<-",
            registry=reg,
        )
        assert v.verdict == "mismatch", f"{pred}({fk} <- {tk}) got {v}"
        assert v.reversed is True, f"{pred}({fk} <- {tk}) expected reversed=True"
        assert 'pass `direction="<-"`' not in v.message, v.message

    assert (
        kind_pair_verdict(
            predicate="addresses",
            from_kind="core:goal",
            to_kind="dev:epic",
            direction="<-",
            registry=reg,
        ).verdict
        == "ok"
    )
    # Rules with effective_direction == "<-" (explicit or semantics-derived)
    # accept their declared `(fromKind, toKind, direction="<-")` orientation.
    for pred, fk, tk in (
        ("dependsOn", "dev:api", "dev:database"),
        ("decomposesInto", "dev:epic", "dev:issue"),
        ("producedBy", "venture:asset", "venture:program"),
        ("holds", "venture:investment", "core:organization"),
    ):
        assert (
            kind_pair_verdict(
                predicate=pred,
                from_kind=fk,
                to_kind=tk,
                direction="<-",
                registry=reg,
            ).verdict
            == "ok"
        ), f"{pred}({fk} <- {tk}) should be accepted"

    # Without `direction="<-"`, reversed `dependsOn` is rejected; with
    # `direction="<-"`, non-explicitly-reversed `dependsOn` accepts swapped order.
    dep_rev = kind_pair_verdict(
        predicate="dependsOn",
        from_kind="dev:database",
        to_kind="dev:api",
        registry=reg,
    )
    assert dep_rev.verdict == "mismatch"
    assert dep_rev.reversed is True
    assert 'pass `direction="<-"`' in dep_rev.message
    assert (
        kind_pair_verdict(
            predicate="dependsOn",
            from_kind="dev:database",
            to_kind="dev:api",
            direction="<-",
            registry=reg,
        ).verdict
        == "ok"
    )
    # Explicit row-level `direction: "<-"` rule (`venture:holds`) never swaps.
    holds_rev = kind_pair_verdict(
        predicate="holds",
        from_kind="core:organization",
        to_kind="venture:investment",
        direction="<-",
        registry=reg,
    )
    assert holds_rev.verdict == "mismatch"
    assert holds_rev.reversed is True
    assert 'pass `direction="<-"`' not in holds_rev.message

    epic = sdk.create_entity("object", "Epic", objectKind="dev:epic")["node"]["id"]
    goal = sdk.create_entity("object", "Goal", objectKind="core:goal")["node"]["id"]
    api = sdk.create_entity("object", "API", objectKind="dev:api")["node"]["id"]
    db = sdk.create_entity("object", "DB", objectKind="dev:database")["node"]["id"]
    with pytest.raises(KindPairViolationError):
        sdk._create_direct_edge("IMPL", epic, goal, label="addresses", direction="<-")
    with pytest.raises(KindPairViolationError):
        sdk._create_operator("IMPL", epic, [goal], label="addresses", direction="<-")
    with pytest.raises(KindPairViolationError):
        sdk._create_operator("IMPL", db, [api], label="dependsOn")
    # Effective-direction `"<-"` accepts both implicit and explicit `direction="<-"`.
    assert sdk._create_operator("IMPL", api, [db], label="dependsOn")["id"]
    assert sdk._create_operator("IMPL", api, [db], label="dependsOn", direction="<-")["id"]


def test_r4_p1_2_operator_replay_respects_direction_basis(sdk, tmp_path):
    epic = sdk.create_entity("object", "Epic", objectKind="dev:epic")["node"]["id"]
    goal = sdk.create_entity("object", "Goal", objectKind="core:goal")["node"]["id"]
    api = sdk.create_entity("object", "API", objectKind="dev:api")["node"]["id"]
    db = sdk.create_entity("object", "DB", objectKind="dev:database")["node"]["id"]
    sdk._create_operator("IMPL", api, [db], label="dependsOn", semantics="dependsOn")
    # Forward-only `addresses` paired with `semantics="dependsOn"` records
    # `direction="<-", direction_basis="semantics"`; replay must ignore the
    # derived direction just like live `create_operator` (sdk.py:38706).
    sdk._create_operator("IMPL", epic, [goal], label="addresses", semantics="dependsOn")
    proj = sdk._get_proj()
    proj._kind_pair_replay_stats.clear()
    proj._kind_pair_replay_mismatches.clear()
    proj._rebuild_all_replay(str(tmp_path / "logs"), confirm_destructive=True)
    assert proj._kind_pair_replay_stats.get("mismatch", 0) == 0, (
        f"unexpected replay mismatches: {proj._kind_pair_replay_mismatches}"
    )


def test_r4_p2_source_stewardship_enforced(sdk, monkeypatch):
    from tortoise.kind_pair_binding import _CLOSURE_CACHE, _closure_for_declared
    from tortoise.source_credibility import SOURCE_KIND_DEFAULTS

    reg = _load_shipped_registry()
    # Direct closure-isolation and uncached live Source registry checks (R5 P3-1).
    assert "strategydoc" not in _closure_for_declared(reg, "Source")
    assert "conversation" not in _closure_for_declared(reg, "Document")
    assert (
        kind_pair_verdict(
            predicate="hasPart",
            from_kind="conversation",
            to_kind="conversation",
            registry=reg,
        ).verdict
        == "mismatch"
    )
    _closure_for_declared(reg, "Document")
    _closure_for_declared(reg, "Source")
    assert "Document" in _CLOSURE_CACHE[reg]
    assert "Source" not in _CLOSURE_CACHE[reg]

    monkeypatch.setitem(SOURCE_KIND_DEFAULTS, "r5_live_feed", "T2")
    assert "r5_live_feed" in _closure_for_declared(reg, "Source")
    assert (
        kind_pair_verdict(
            predicate="authoredBy",
            from_kind="r5_live_feed",
            to_kind="naturalPerson",
            registry=reg,
        ).verdict
        == "ok"
    )

    # Unit checks without labels verify Document and Source closures stay distinct
    # and registered source types resolve to `core`.
    assert (
        kind_pair_verdict(
            predicate="authoredBy",
            from_kind="conversation",
            to_kind="naturalPerson",
            registry=reg,
        ).verdict
        == "ok"
    )
    assert (
        kind_pair_verdict(
            predicate="authoredBy",
            from_kind="conversation",
            to_kind="core:goal",
            from_label="Source",
            to_label="Object",
            registry=reg,
        ).verdict
        == "mismatch"
    )
    src = sdk.register_source("conv://r4-p2-test", "conversation")
    src_id = src.get("id") or src.get("node", {}).get("id")
    assert src_id
    alice = sdk.create_entity("subject", "Alice", subjectKind="naturalPerson")["node"]["id"]
    goal = sdk.create_entity("object", "Goal", objectKind="core:goal")["node"]["id"]
    assert sdk.link_entities("authoredBy", src_id, alice)
    with pytest.raises(KindPairViolationError):
        sdk.link_entities("authoredBy", src_id, goal)


def test_r5_p2_mixed_direction_produces_reports_reversed_without_self_suggestion():
    reg = _load_shipped_registry()
    for bound_ns in (None, frozenset(), frozenset({"dev", "finance", "product-strategy"})):
        v = kind_pair_verdict(
            predicate="produces",
            from_kind="core:goal",
            to_kind="core:outcome",
            direction="<-",
            bound_ns=bound_ns,
            registry=reg,
        )
        assert v.verdict == "mismatch", f"bound_ns={bound_ns} got {v}"
        assert v.reversed is True, f"bound_ns={bound_ns} got {v}"
        assert v.from_kind == "core:outcome"
        assert v.to_kind == "core:goal"
        assert "produces" not in v.alternatives, v.alternatives
        assert 'pass `direction="<-"`' not in v.message, v.message

    dev_v = kind_pair_verdict(
        predicate="produces",
        from_kind="dev:issue",
        to_kind="dev:code",
        direction="<-",
        bound_ns=None,
        registry=reg,
    )
    assert dev_v.verdict == "mismatch"
    assert dev_v.reversed is True
    assert "produces" not in dev_v.alternatives

    assert (
        kind_pair_verdict(
            predicate="produces",
            from_kind="product-strategy:product",
            to_kind="finance:revenueStream",
            direction="<-",
            bound_ns=None,
            registry=reg,
        ).verdict
        == "ok"
    )


def test_r3_p1_3_structural_edge_enforced_under_cache_fold_denial(sdk, tmp_path, monkeypatch):
    import json

    from tortoise.allowance_gate import CacheFoldDenial

    journal = tmp_path / "logs" / "events.jsonl"
    req = sdk.create_entity("object", "Req", objectKind="product-strategy:requirement")["node"]["id"]
    wf = sdk.create_entity("object", "WF", objectKind="core:workflow")["node"]["id"]
    goal_a = sdk.create_entity("object", "Goal A", objectKind="core:goal")["node"]["id"]
    goal_b = sdk.create_entity("object", "Goal B", objectKind="core:goal")["node"]["id"]
    denial = CacheFoldDenial(
        dimension="graph_storage",
        used=200,
        limit=100,
        allowance=100,
        estimated=False,
        detail="storage cap reached",
    )
    monkeypatch.setattr("tortoise.sdk._published_cache_fold_denial", lambda: denial)
    with pytest.raises(KindPairViolationError):
        sdk._create_edge("hasPart", req, wf)
    # Valid structural edge under the same denial must journal DirectEdgeCreated,
    # proving the journal filter below is non-vacuous.
    sdk._create_edge("hasPart", goal_a, goal_b)
    bad_events = []
    good_events = []
    if journal.exists():
        for line in journal.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            ev = json.loads(line)
            if ev.get("type") == "DirectEdgeCreated" and ev.get("src") == req and ev.get("tgt") == wf:
                bad_events.append(ev)
            if ev.get("type") == "DirectEdgeCreated" and ev.get("src") == goal_a and ev.get("tgt") == goal_b:
                good_events.append(ev)
    assert bad_events == []
    assert len(good_events) == 1


def test_r3_p2_1_ingest_partial_absorb_enforces_kind_pair(sdk):
    api = sdk.create_entity("object", "API", objectKind="dev:api")["node"]["id"]
    db = sdk.create_entity("object", "DB", objectKind="dev:database")["node"]["id"]
    epic = sdk.create_entity("object", "Epic", objectKind="dev:epic")["node"]["id"]
    sdk._ingest({
        "connections": [
            {"operator": "IMPL", "from": api, "to": [db], "label": "dependsOn", "reify": True}
        ]
    })
    with pytest.raises(KindPairViolationError):
        sdk._ingest({
            "connections": [
                {"operator": "IMPL", "from": api, "to": [db, epic], "label": "dependsOn", "reify": True}
            ]
        })
    proj = sdk._get_proj()
    rows = proj.g.query(
        "MATCH (o:Point {is_operator: true})-[:IMPL]->(t {id: $eid}) RETURN count(t)",
        params={"eid": epic},
    ).result_set
    assert rows[0][0] == 0


def test_narrative_relations_require_declared_directed_pairs():
    reg = _load_shipped_registry()
    product = "product-strategy:product"
    for predicate, rejected, accepted in (
        ("serves", ("core:workflow", product), ("product-strategy:component", product)),
        ("addresses", ("core:workflow", "core:standard"), ("core:standard", "core:workflow")),
        ("addresses", ("pm:issue", "core:standard"), ("core:standard", "pm:issue")),
        ("managedBy", ("core:tool", "core:tool"), ("core:tool", "core:team")),
    ):
        for (src, dst), expected in ((rejected, "mismatch"), (accepted, "ok")):
            verdict = kind_pair_verdict(predicate=predicate, from_kind=src,
                                        to_kind=dst, registry=reg)
            assert verdict.verdict == expected, verdict


def test_17676_product_has_part_declares_composition_and_alias_pairs():
    reg = _load_shipped_registry()
    accepted = (
        ("product-strategy:product", "product-strategy:component"),
        ("product-strategy:product", "product-strategy:interface"),
        ("product-strategy:product", "product-strategy:architecture"),
        ("product-strategy:product", "core:workflow"),
    )
    for from_kind, to_kind in accepted:
        v = kind_pair_verdict(
            predicate="hasPart",
            from_kind=from_kind,
            to_kind=to_kind,
            registry=reg,
        )
        assert v.verdict == "ok", (from_kind, to_kind, v)
        allowed = allowed_relations_for_pair(from_kind, to_kind, registry=reg)
        assert "hasPart" in {r["predicate"] for r in allowed}, allowed

    undeclared = kind_pair_verdict(
        predicate="hasPart",
        from_kind="product-strategy:product",
        to_kind="product-strategy:market",
        registry=reg,
    )
    assert undeclared.verdict == "mismatch"
    reversed_pair = kind_pair_verdict(
        predicate="hasPart",
        from_kind="product-strategy:component",
        to_kind="product-strategy:product",
        registry=reg,
    )
    assert reversed_pair.verdict == "mismatch" and reversed_pair.reversed is True


def test_17676_link_and_choice_set_accept_product_parts_and_refuse_undeclared(sdk):
    product = _obj(sdk, "Suite", "product-strategy:product")
    # Existing architecture rows remain linkable after retirement from creation.
    legacy = "obj-17676-legacy-module"
    sdk._get_proj()._upsert_object({
        "id": legacy, "name": "Legacy Module", "object_kind": "product-strategy:architecture",
    })
    parts = [
        _obj(sdk, "Auth", "product-strategy:component"),
        _obj(sdk, "Auth API", "product-strategy:interface"),
        legacy,
        _obj(sdk, "CI", "core:workflow"),
    ]
    market = _obj(sdk, "SMB", "product-strategy:market")

    for part in parts:
        sdk.link_entities("hasPart", product, part)
    with pytest.raises(KindPairViolationError):
        sdk.link_entities("hasPart", product, market)

    result = sdk._choice_set_write(
        operation="add", word="hasPart", source=product, members=parts,
    )
    assert result["ok"], result
    refused = sdk._choice_set_write(
        operation="add", word="hasPart", source=product, members=[market],
    )
    assert not refused["ok"] and "kind pair not permitted" in refused["receipt"], refused


def test_17650_vp_and_jtbd_fractal_composition_and_cross_kind_pairs():
    reg = _load_shipped_registry()
    accepted = (
        ("hasPart", "product-strategy:valueProposition", "product-strategy:valueProposition"),
        ("hasPart", "product-strategy:jobToBeDone", "product-strategy:jobToBeDone"),
        ("addresses", "product-strategy:valueProposition", "product-strategy:jobToBeDone"),
        ("serves", "product-strategy:capability", "product-strategy:valueProposition"),
        ("realises", "product-strategy:feature", "product-strategy:valueProposition"),
    )
    for pred, from_kind, to_kind in accepted:
        v = kind_pair_verdict(
            predicate=pred,
            from_kind=from_kind,
            to_kind=to_kind,
            registry=reg,
        )
        assert v.verdict == "ok", (pred, from_kind, to_kind, v)
        allowed = allowed_relations_for_pair(from_kind, to_kind, registry=reg)
        assert pred in {r["predicate"] for r in allowed}, (pred, allowed)

    undeclared = kind_pair_verdict(
        predicate="hasPart",
        from_kind="product-strategy:valueProposition",
        to_kind="product-strategy:market",
        registry=reg,
    )
    assert undeclared.verdict == "mismatch"

    for pred, from_kind, to_kind in (
        ("addresses", "product-strategy:jobToBeDone", "product-strategy:valueProposition"),
        ("serves", "product-strategy:valueProposition", "product-strategy:capability"),
        ("realises", "product-strategy:valueProposition", "product-strategy:feature"),
    ):
        reversed_pair = kind_pair_verdict(
            predicate=pred,
            from_kind=from_kind,
            to_kind=to_kind,
            registry=reg,
        )
        assert reversed_pair.verdict == "mismatch" and reversed_pair.reversed is True, (
            pred, from_kind, to_kind, reversed_pair,
        )


def test_17650_link_and_choice_set_accept_fractal_vp_jtbd_many_to_many(sdk):
    hero_a = _obj(sdk, "Hero VP A", "product-strategy:valueProposition")
    hero_b = _obj(sdk, "Hero VP B", "product-strategy:valueProposition")
    shared_sub_vp = _obj(sdk, "Shared Sub VP", "product-strategy:valueProposition")
    job_a = _obj(sdk, "Job A", "product-strategy:jobToBeDone")
    job_b = _obj(sdk, "Job B", "product-strategy:jobToBeDone")
    shared_sub_job = _obj(sdk, "Shared Sub Job", "product-strategy:jobToBeDone")
    cap = _obj(sdk, "Search Capability", "product-strategy:capability")
    feat = _obj(sdk, "Hybrid Search", "product-strategy:feature")
    market = _obj(sdk, "SMB", "product-strategy:market")

    sdk.link_entities("hasPart", hero_a, shared_sub_vp)
    sdk.link_entities("hasPart", hero_b, shared_sub_vp)
    sdk.link_entities("hasPart", job_a, shared_sub_job)
    sdk.link_entities("hasPart", job_b, shared_sub_job)
    sdk.link_entities("addresses", shared_sub_vp, shared_sub_job)
    sdk.link_entities("serves", cap, shared_sub_vp)
    sdk.link_entities("realises", feat, shared_sub_vp)

    with pytest.raises(KindPairViolationError):
        sdk.link_entities("hasPart", hero_a, market)

    for src, child in ((hero_a, shared_sub_vp), (hero_b, shared_sub_vp),
                       (job_a, shared_sub_job), (job_b, shared_sub_job)):
        res = sdk._choice_set_write(operation="add", word="hasPart", source=src, members=[child])
        assert res["ok"], res

    refused = sdk._choice_set_write(operation="add", word="hasPart", source=hero_a, members=[market])
    assert not refused["ok"] and "kind pair not permitted" in refused["receipt"], refused


def test_r3_p3_case_insensitive_enforcement_and_weak_closure_cache():
    import gc
    import weakref

    from tortoise.enforcement import resolve_enforcement
    from tortoise.kind_pair_binding import _CLOSURE_CACHE, _closure_for_declared

    assert (
        resolve_enforcement(
            kind="core:rule",
            installed_namespaces=frozenset({"AGENT-OPS"}),
        )
        == "retry"
    )
    assert (
        resolve_enforcement(
            kind="dev:api",
            installed_namespaces=frozenset({"PRODUCT-STRATEGY"}),
        )
        == "warn"
    )

    class _DummyReg:
        def __init__(self):
            self.packs = {}

        def read_filter_kinds(self, kind):
            return [kind]

    dummy = _DummyReg()
    ref = weakref.ref(dummy)
    _closure_for_declared(dummy, "core:goal")
    assert dummy in _CLOSURE_CACHE
    del dummy
    gc.collect()
    assert ref() is None
