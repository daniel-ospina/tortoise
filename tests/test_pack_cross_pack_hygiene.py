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
            if not (fk and tk) or rel.get("declarationOnly"):
                continue
            end_ns = {v.split(":", 1)[0] if ":" in v else "core" for v in (fk, tk)}
            assert ns in end_ns, f"{ns}:{rel['predicate']} misplaced ({fk} -> {tk})"
            for ref_ns in end_ns - {ns, "core"}:
                assert ref_ns in deps, f"{ns}:{rel['predicate']} missing depends_on '{ref_ns}'"


def test_circular_depends_on_is_rejected(tmp_path):
    packs = tmp_path / "packs"
    _write_pack(packs, "alpha", object_kinds=["item"], depends_on=["beta"])
    _write_pack(packs, "beta", object_kinds=["widget"], depends_on=["alpha"])
    reg = PackRegistry(str(packs))
    reg.load_all()
    errs = [m for msgs in reg.errors.values() for m in msgs]
    assert any("circular pack dependency" in m for m in errs), reg.errors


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
        ],
    )
    reg = PackRegistry(str(packs))
    reg.load_all()
    gamma_errs = reg.errors.get("gamma", [])
    assert any("core:risk -> core:goal" in m and "no kind owned by pack 'gamma'" in m for m in gamma_errs), reg.errors
    assert any("alpha:one -> beta:two" in m and "no kind owned by pack 'gamma'" in m for m in gamma_errs), reg.errors
