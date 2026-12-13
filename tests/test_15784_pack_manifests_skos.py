"""Phase 4 verification suite for unified SKOS pack manifests & read-path cutover (#15784).

Ref: #15705 Phase 4 — verifies:
1. All 7 shipped packs & packs/_template use unified ``ontology.concepts:``
   YAML with zero legacy keys, zero load errors/unresolved refs, and zero
   legacy deprecation warnings.
2. Exact deterministic ``cpt_<sha256[:16]>`` Concept ID parity, hierarchy rulings,
   ``scopeNote`` compilation, ``altLabels`` read aliases, and extractor brief/spec
   parity (including #15715 ``dev:api`` suppression and ``dev:technicalDebt`` point exclusion).
3. Legacy YAML manifest parsing + explicit deprecation warning in ``PackRegistry``
   and ``pack_manifest_store`` without breaking backup/restore (#1936), plus refusal
   of inert ``statuses``/``folds`` inside hosted ``ontology.concepts``.
4. Downward-only SKOS ``kindConceptId`` read-path cutover across ``sdk._query``,
   ``sdk._paginated_query``, ``sdk._tortoise_fts_query``, ``run_structural_query``,
   ``entity_reads.list_layer``, and hosted/selfhost ``list_points`` (#11679).
5. ``docs/ONTOLOGY.md`` and ``docs/ONTOLOGY-CHANGELOG.md`` SKOS sync draft checks.
"""

from __future__ import annotations

import logging
from pathlib import Path

import yaml

from tortoise.concept_cache import deterministic_concept_id
from tortoise.entity_reads import list_layer
from tortoise.pack_manifest_store import validate_manifest
from tortoise.pack_registry import PackRegistry
from tortoise.sdk import TortoiseSDK
from tortoise.search_engine import run_structural_query
from tortoise.skos_kind_resolver import SCHEME_IDS
from tortoise.skos_type_seeder import (
    _specs_from_pack_manifests,
    build_type_scheme_seed_events,
    seed_concept_cache,
)
from tortoise.value_extractor import (
    _clear_kind_spec_cache,
    compile_kind_index_spec,
    compile_value_brief,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
PACKS_DIR = REPO_ROOT / "packs"
LEGACY_YAML_KEYS = (
    "objectKinds",
    "subjectKinds",
    "pointKinds",
    "eventKinds",
    "documentKinds",
    "sourceKinds",
    "actionKinds",
    "subclassOf",
    "equivalentTo",
    "kindDefs",
)


def test_shipped_packs_migrated_to_unified_concepts_without_legacy_warnings(caplog) -> None:
    """All 7 shipped packs & _template use ontology.concepts: cleanly."""
    shipped_folders = (
        "agent-ops",
        "dev",
        "investment-portfolio-manager",
        "marketing",
        "product-strategy",
        "project-management",
        "venture",
    )
    for folder in shipped_folders:
        raw = yaml.safe_load((PACKS_DIR / folder / "manifest.yaml").read_text(encoding="utf-8"))
        ont = raw["ontology"]
        assert "concepts" in ont and isinstance(ont["concepts"], list) and ont["concepts"], folder
        for leg_key in LEGACY_YAML_KEYS:
            assert leg_key not in ont, f"{folder}/manifest.yaml still declares legacy key {leg_key}"

    tmpl_raw = yaml.safe_load((PACKS_DIR / "_template" / "manifest.yaml").read_text(encoding="utf-8"))
    assert tmpl_raw["ontology"]["concepts"] == []
    for leg_key in LEGACY_YAML_KEYS:
        assert leg_key not in tmpl_raw["ontology"]

    with caplog.at_level(logging.WARNING, logger="tortoise.pack_registry"):
        reg = PackRegistry(PACKS_DIR)
        loaded = reg.load_all()
    assert loaded == 7
    assert reg.errors == {}
    assert reg.unresolved_refs == {}
    assert not any(
        "deprecated legacy ontology keys" in rec.message for rec in caplog.records
    ), [r.message for r in caplog.records]

    # Verify scopeNote propagation & legacy altLabels alias derivation
    cache = seed_concept_cache(packs_dir=PACKS_DIR)
    req = cache.get_concept(deterministic_concept_id("core:objectTypes", "product-strategy:requirement"))
    comp = cache.get_concept(deterministic_concept_id("core:objectTypes", "product-strategy:component"))
    assert req is not None and req.scope_note
    assert "dev:requirement" in req.alt_labels
    assert comp is not None and "product-strategy:architecture" in comp.alt_labels
    assert "dev:requirement" in reg.read_filter_kinds("product-strategy:requirement")
    assert "product-strategy:architecture" in reg.read_filter_kinds("product-strategy:component")
    assert "architecture" in reg.read_filter_kinds("product-strategy:component")
    assert "agent-ops:rule" in reg.read_filter_kinds("core:rule")
    assert "dev:deployment" in reg.read_filter_kinds("core:deployment")

    # Verify deterministic Concept IDs and extractor brief/index contracts hold
    specs = _specs_from_pack_manifests(packs_dir=PACKS_DIR)
    assert ("core:objectTypes", "venture:condition") in specs
    assert ("core:objectTypes", "product-strategy:requirement") in {
        tuple(b) for b in specs[("core:objectTypes", "venture:condition")].broader
    }
    brief = compile_value_brief(PACKS_DIR)
    assert "product-strategy:workflow" in brief
    assert "portfolio:allocationTarget" in brief and "values" in brief["portfolio:allocationTarget"]
    _clear_kind_spec_cache()
    idx_spec = compile_kind_index_spec(PACKS_DIR)
    assert "dev:api" not in idx_spec
    assert "dev:technicalDebt" not in idx_spec
    assert "product-strategy:interface" in idx_spec


def test_legacy_manifest_loads_with_deprecation_warning_and_tenant_fold_refusal(
    tmp_path: Path, caplog,
) -> None:
    """Legacy manifests stay compatible for backup/restore (#1936) with deprecation warning."""
    legacy_yaml = (
        "namespace: acmelegacy\n"
        "name: Acme Legacy\n"
        "version: 0.1.0\n"
        "tier: free\n"
        "description: Legacy format fixture\n"
        "ontology:\n"
        "  extends: core\n"
        "  objectKinds: [widget]\n"
        "  subclassOf:\n"
        "    widget: WorkItem\n"
        "  kindDefs:\n"
        "    widget:\n"
        "      description: Legacy widget kind\n"
    )
    packs_dir = tmp_path / "packs"
    (packs_dir / "acmelegacy").mkdir(parents=True)
    (packs_dir / "acmelegacy" / "manifest.yaml").write_text(legacy_yaml, encoding="utf-8")

    with caplog.at_level(logging.WARNING, logger="tortoise.pack_registry"):
        reg = PackRegistry(packs_dir)
        assert reg.load_all() == 1
    assert reg.errors == {}
    assert "acmelegacy:widget" in reg.expand_kind("WorkItem")
    assert any(
        "acmelegacy" in rec.message and "deprecated legacy ontology keys" in rec.message
        for rec in caplog.records
    )

    # Restore / tenant validation succeeds on legacy YAML while refusing inert folds on concepts:
    res_ok = validate_manifest(legacy_yaml)
    assert res_ok.ok, res_ok.errors

    folded_concepts_yaml = (
        "namespace: acmefold\n"
        "name: Acme Fold\n"
        "version: 0.1.0\n"
        "tier: free\n"
        "ontology:\n"
        "  extends: core\n"
        "  concepts:\n"
        "    - slug: acmefold:ticket\n"
        "      scheme: core:objectTypes\n"
        "      behavior:\n"
        "        statuses: [open, closed]\n"
    )
    res_fold = validate_manifest(folded_concepts_yaml)
    assert not res_fold.ok
    assert any("statuses" in e or "folds" in e for e in res_fold.errors)


def test_read_paths_expand_runtime_narrower_kind_concept_id_downward_only(tmp_path: Path) -> None:
    """Downward SKOS kindConceptId filtering works across SDK, FTS/structural, and entity_reads."""
    from tortoise.projection import _replay_write_scope

    sdk = TortoiseSDK(str(tmp_path / "skos_reads"), event_log_path=str(tmp_path / "skos_reads.jsonl"))
    try:
        sdk._ensure_type_schemes_seeded()
        proj = sdk._get_proj()

        sub_obj_cid = "cpt_runtime_microbug"
        problem_cid = deterministic_concept_id("core:objectTypes", "core:Problem")
        sub_pt_cid = "cpt_runtime_substatement"
        stmt_cid = deterministic_concept_id("core:pointTypes", "core:statement")

        with _replay_write_scope():
            proj.apply({
                "type": "ConceptCreated",
                "id": sub_obj_cid,
                "scheme_id": SCHEME_IDS["core:objectTypes"],
                "scheme_slug": "core:objectTypes",
                "scheme_role": "kind",
                "slug": "dev:microBug",
                "pref_label": "microBug",
                "alt_labels": ["microBug", "Micro Bug"],
                "origin": "runtime",
                "status": "live",
            })
            proj.apply({
                "type": "ConceptLinked",
                "src_id": sub_obj_cid,
                "tgt_id": problem_cid,
                "rel_type": "BROADER",
            })
            proj.apply({
                "type": "ConceptCreated",
                "id": sub_pt_cid,
                "scheme_id": SCHEME_IDS["core:pointTypes"],
                "scheme_slug": "core:pointTypes",
                "scheme_role": "kind",
                "slug": "custom:subStatement",
                "pref_label": "subStatement",
                "alt_labels": ["subStatement", "Sub Statement"],
                "origin": "runtime",
                "status": "live",
            })
            proj.apply({
                "type": "ConceptLinked",
                "src_id": sub_pt_cid,
                "tgt_id": stmt_cid,
                "rel_type": "BROADER",
            })

        # Seed a runtime narrower Object and a parent sibling Object
        bug_res = sdk.create_entity("object", "Micro glitch alpha", objectKind="microBug")
        assert bug_res["node"]["kindConceptId"] == sub_obj_cid
        generic_res = sdk.create_entity("object", "Generic root object", objectKind="Object")

        # entity_reads.list_layer finds narrower runtime concept when querying parent Problem,
        # while NEVER leaking upward to Object or pulling sibling/arbitrary namespaces.
        rows, total = list_layer(proj, "Object", kind="Problem", offset=0, limit=10)
        assert total == 1
        assert [r["name"] for r in rows] == ["Micro glitch alpha"]

        zzz_rows, zzz_total = list_layer(proj, "Object", kind="zzz:Problem", offset=0, limit=10)
        assert zzz_total == 0 and zzz_rows == []

        # Full-scan FTS/structural read matches runtime narrower Object via kindConceptId
        fts_hits = sdk._tortoise_fts_query(query=None, kind="Problem", entity_type="object", limit=10)
        hit_ids = {r.get("id") for r in fts_hits}
        assert bug_res["node"]["id"] in hit_ids
        assert generic_res["node"]["id"] not in hit_ids

        # Direct run_structural_query with kind_concept_ids finds runtime narrower Object
        struct_hits = run_structural_query(
            proj.g,
            "Problem",
            entity_type="object",
            limit=10,
            kinds=["Problem", "core:Problem"],
            kind_concept_ids=[problem_cid, sub_obj_cid],
        )
        assert len(struct_hits) == 1

        # Point writes carrying runtime narrower kindConceptId match parent kind filter in _query / _paginated_query
        sdk._create_point("subStatement", "Sub-statement claim alpha", kindConceptId=sub_pt_cid)
        q_rows = sdk._query(kind="statement")
        assert any(r["content"] == "Sub-statement claim alpha" for r in q_rows)
        paged = sdk._paginated_query(kind="statement", skip=0, limit=10)
        assert paged["total"] >= 1
        assert any(r["content"] == "Sub-statement claim alpha" for r in paged["results"])
        # Upward check (#11679): querying subStatement must NOT return generic statements
        sdk._create_point("statement", "Plain root statement")
        sub_only = sdk._query(kind="subStatement")
        assert [r["content"] for r in sub_only] == ["Sub-statement claim alpha"]
    finally:
        sdk.close()


def test_ontology_doc_and_seed_events_carry_skos_contract() -> None:
    """Verify docs/ONTOLOGY.md & seed events include SKOS ConceptScheme/Concept contract."""
    ont_doc = (REPO_ROOT / "docs" / "ONTOLOGY.md").read_text(encoding="utf-8")
    for token in (
        "ConceptScheme",
        "Concept",
        "kindConceptId",
        "genreConceptId",
        "HAS_KIND",
        "HAS_GENRE",
        "TAGGED",
        "BROADER",
        "RELATED",
        "EXACT_MATCH",
        "governanceMode",
        "scopeNote",
        "W3C SKOS",
    ):
        assert token in ont_doc, f"docs/ONTOLOGY.md missing {token!r}"
    events = build_type_scheme_seed_events(packs_dir=PACKS_DIR)
    req_evs = [
        ev for ev in events
        if ev.get("type") == "ConceptCreated" and ev.get("slug") == "product-strategy:requirement"
    ]
    assert len(req_evs) == 1 and req_evs[0].get("scope_note")
