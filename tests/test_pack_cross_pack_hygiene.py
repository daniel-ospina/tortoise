"""Cross-pack hygiene & DAG enforcement tests for Expansion Packs (#11656)."""
from __future__ import annotations

import yaml

from tortoise.pack_registry import CORE_RELATIONS, PackRegistry, default_packs_dir


def _write_pack(base, ns: str, *, object_kinds: list[str], relations=None, depends_on=None) -> None:
    d = base / ns
    d.mkdir(parents=True, exist_ok=True)
    doc = {
        "namespace": ns,
        "name": ns.title(),
        "depends_on": list(depends_on or ()),
        "ontology": {
            "extends": "core",
            "objectKinds": list(object_kinds),
            "relations": list(relations or ()),
        },
    }
    (d / "manifest.yaml").write_text(yaml.safe_dump(doc), encoding="utf-8")


def test_shipped_catalog_is_acyclic_clean_and_owns_its_relations():
    reg = PackRegistry(default_packs_dir())
    loaded = reg.load_all()
    assert loaded == 9
    assert reg.errors == {}
    assert reg.unresolved_refs == {}

    assert reg.get_pack("product-strategy").depends_on == []
    assert reg.get_pack("finance").depends_on == ["product-strategy"]
    assert reg.get_pack("gtm").depends_on == ["product-strategy", "finance"]
    assert reg.get_pack("pm").depends_on == ["product-strategy"]

    core_triples = {(r["predicate"], r["fromKind"], r["toKind"]) for r in CORE_RELATIONS}
    assert ("related", "core:risk", "core:goal") in core_triples

    dev_triples = {
        (r["predicate"], r["fromKind"], r["toKind"])
        for r in reg.get_pack("dev").relations
    }
    assert ("manifests", "dev:incident", "product-strategy:customerProblem") in dev_triples
    assert ("partOfSprint", "pm:sprint", "dev:issue") in dev_triples

    ps_triples = {
        (r["predicate"], r.get("fromKind"), r.get("toKind"))
        for r in reg.get_pack("product-strategy").relations
    }
    assert ("hasPart", "product-strategy:product", "product-strategy:feature") in ps_triples
    assert ("related", "core:risk", "product-strategy:component") in ps_triples

    # Every kind-bearing pack relation must involve at least one endpoint owned
    # by the declaring pack and declare any referenced loaded foreign pack.
    for ns, pack in reg.packs.items():
        deps = set(pack.depends_on)
        for rel in pack.relations:
            fk, tk = rel.get("fromKind"), rel.get("toKind")
            if not (fk and tk):
                continue
            end_ns = {v.split(":", 1)[0] if ":" in v else "core" for v in (fk, tk)}
            assert ns in end_ns, f"{ns}:{rel['predicate']} misplaced ({fk} -> {tk})"
            for ref_ns in end_ns - {ns, "core"}:
                assert ref_ns in deps, f"{ns}:{rel['predicate']} missing depends_on '{ref_ns}'"


def test_circular_depends_on_is_rejected_on_every_member(tmp_path):
    packs = tmp_path / "packs"
    _write_pack(packs, "alpha", object_kinds=["item"], depends_on=["beta"])
    _write_pack(packs, "beta", object_kinds=["widget"], depends_on=["alpha"])
    reg = PackRegistry(str(packs))
    reg.load_all()
    assert any("circular pack dependency" in m for m in reg.errors.get("alpha", [])), reg.errors
    assert any("circular pack dependency" in m for m in reg.errors.get("beta", [])), reg.errors


def test_self_cycle_is_rejected(tmp_path):
    packs = tmp_path / "packs"
    _write_pack(packs, "solo", object_kinds=["item"], depends_on=["solo"])
    reg = PackRegistry(str(packs))
    loaded = reg.load_all()
    assert loaded == 0
    assert any("circular pack dependency" in m for m in reg.errors.get("solo", [])), reg.errors


def test_three_node_and_chordal_cycles_attribute_every_member_and_block_validate_manifest(tmp_path):
    from tortoise.pack_manifest_store import validate_manifest

    packs = tmp_path / "packs"
    _write_pack(packs, "alpha", object_kinds=["a"], depends_on=["beta"])
    _write_pack(packs, "beta", object_kinds=["b"], depends_on=["gamma"])
    _write_pack(packs, "gamma", object_kinds=["c"], depends_on=["alpha"])
    reg = PackRegistry(str(packs))
    assert reg.load_all() == 0
    for member in ("alpha", "beta", "gamma"):
        assert any("circular pack dependency" in m for m in reg.errors.get(member, [])), reg.errors

    def _yaml(ns: str, kind: str, deps: list[str]) -> str:
        return yaml.safe_dump({
            "namespace": ns,
            "name": ns.title(),
            "version": "0.1.0",
            "tier": "free",
            "depends_on": deps,
            "ontology": {"extends": "core", "objectKinds": [kind]},
        })

    installed = {
        "alpha": _yaml("alpha", "a", ["beta"]),
        "beta": _yaml("beta", "b", []),
        "gamma": _yaml("gamma", "c", ["alpha"]),
    }
    res = validate_manifest(_yaml("beta", "b", ["gamma"]), installed_manifests=installed)
    assert not res.ok, res.errors
    assert any("circular pack dependency" in e for e in res.errors), res.errors

    # Chordal SCC: a -> b, b -> [c, d], c -> a, d -> c — all 4 members must be reported
    chordal = tmp_path / "chordal"
    _write_pack(chordal, "a", object_kinds=["ka"], depends_on=["b"])
    _write_pack(chordal, "b", object_kinds=["kb"], depends_on=["c", "d"])
    _write_pack(chordal, "c", object_kinds=["kc"], depends_on=["a"])
    _write_pack(chordal, "d", object_kinds=["kd"], depends_on=["c"])
    reg_c = PackRegistry(str(chordal))
    assert reg_c.load_all() == 0
    for member in ("a", "b", "c", "d"):
        assert any("circular pack dependency" in m for m in reg_c.errors.get(member, [])), reg_c.errors


def test_diamond_dag_is_not_flagged_as_cycle(tmp_path):
    packs = tmp_path / "packs"
    _write_pack(packs, "a", object_kinds=["ka"], depends_on=["b", "c"])
    _write_pack(packs, "b", object_kinds=["kb"], depends_on=["d"])
    _write_pack(packs, "c", object_kinds=["kc"], depends_on=["d"])
    _write_pack(packs, "d", object_kinds=["kd"], depends_on=[])
    reg = PackRegistry(str(packs))
    assert reg.load_all() == 4
    assert reg.errors == {}


def test_whitespace_padded_depends_on_cycle_is_rejected(tmp_path):
    packs = tmp_path / "packs"
    _write_pack(
        packs,
        "alpha",
        object_kinds=["item"],
        depends_on=[" beta "],
        relations=[{
            "predicate": "addresses",
            "mechanism": "IMPL",
            "semantics": "addresses",
            "fromKind": "alpha:item",
            "toKind": "beta:widget",
        }],
    )
    _write_pack(packs, "beta", object_kinds=["widget"], depends_on=["alpha"])
    reg = PackRegistry(str(packs))
    assert reg.load_all() == 0
    assert any("circular pack dependency" in m for m in reg.errors.get("alpha", [])), reg.errors
    assert any("circular pack dependency" in m for m in reg.errors.get("beta", [])), reg.errors


def test_unloaded_foreign_ref_stays_in_unresolved_refs(tmp_path):
    packs = tmp_path / "packs"
    _write_pack(
        packs,
        "alpha",
        object_kinds=["item"],
        depends_on=[],
        relations=[{
            "predicate": "addresses",
            "mechanism": "IMPL",
            "semantics": "addresses",
            "fromKind": "alpha:item",
            "toKind": "ghost:thing",
        }],
    )
    reg = PackRegistry(str(packs))
    assert reg.load_all() == 1
    assert reg.errors == {}
    assert any("ghost" in m for m in reg.unresolved_refs.get("alpha", [])), reg.unresolved_refs


def test_undeclared_cross_pack_depends_on_is_rejected_when_target_loaded(tmp_path):
    packs = tmp_path / "packs"
    _write_pack(packs, "base", object_kinds=["goalpost"])
    _write_pack(
        packs,
        "child",
        object_kinds=["source"],
        depends_on=[],
        relations=[{
            "predicate": "addresses",
            "mechanism": "IMPL",
            "semantics": "addresses",
            "fromKind": "child:source",
            "toKind": "base:goalpost",
        }],
    )
    reg = PackRegistry(str(packs))
    reg.load_all()
    child_errs = reg.errors.get("child", [])
    assert any("without declaring 'base' in depends_on" in m for m in child_errs), reg.errors


def test_core_only_or_foreign_only_relation_in_pack_is_rejected(tmp_path):
    packs = tmp_path / "packs"
    _write_pack(packs, "alpha", object_kinds=["one"])
    _write_pack(packs, "beta", object_kinds=["two"])
    _write_pack(
        packs,
        "gamma",
        object_kinds=["three"],
        depends_on=["alpha", "beta"],
        relations=[
            {
                "predicate": "related",
                "mechanism": "IMPL",
                "semantics": "related",
                "fromKind": "core:risk",
                "toKind": "core:goal",
            },
            {
                "predicate": "addresses",
                "mechanism": "IMPL",
                "semantics": "addresses",
                "fromKind": "alpha:one",
                "toKind": "beta:two",
            },
            {
                "predicate": "related",
                "mechanism": "IMPL",
                "semantics": "related",
                "fromKind": "beta:two",
                "toKind": "alpha:one",
                "declarationOnly": True,
                "declarationOnlyReason": "declared elsewhere",
            },
        ],
    )
    reg = PackRegistry(str(packs))
    reg.load_all()
    gamma_errs = reg.errors.get("gamma", [])
    assert any("core:risk -> core:goal" in m and "no kind owned by pack 'gamma'" in m for m in gamma_errs), reg.errors
    assert any("alpha:one -> beta:two" in m and "no kind owned by pack 'gamma'" in m for m in gamma_errs), reg.errors
    assert any("relation 'related' (beta:two -> alpha:one) involves no kind owned by pack 'gamma'" in m for m in gamma_errs), reg.errors
