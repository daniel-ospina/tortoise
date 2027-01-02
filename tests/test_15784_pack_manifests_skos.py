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
   ``entity_reads.list_layer``, ``selfhost_api.list_points``, and ``record_lexical`` (#11679).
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
    """All 9 shipped packs & _template use ontology.concepts: cleanly."""
    shipped_folders = (
        "agent-ops",
        "dev",
        "finance",
        "gtm",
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
    assert loaded == 9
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

        # Full-scan AND keyword FTS/structural reads match runtime narrower Object via kindConceptId
        fts_hits = sdk._tortoise_fts_query(query=None, kind="Problem", entity_type="object", limit=10)
        hit_ids = {r.get("id") for r in fts_hits}
        assert bug_res["node"]["id"] in hit_ids
        assert generic_res["node"]["id"] not in hit_ids

        kw_obj_hits = sdk._tortoise_fts_query(
            query="Micro glitch alpha", kind="Problem", entity_type="object", limit=10,
        )
        assert bug_res["node"]["id"] in {r.get("id") for r in kw_obj_hits}
        assert generic_res["node"]["id"] not in {r.get("id") for r in kw_obj_hits}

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

        # Point writes carrying runtime narrower kindConceptId match parent kind filter in _query / _paginated_query / FTS
        sdk._create_point("subStatement", "Sub-statement claim alpha", kindConceptId=sub_pt_cid)
        q_rows = sdk._query(kind="statement")
        assert any(r["content"] == "Sub-statement claim alpha" for r in q_rows)
        kw_pt_hits = sdk._tortoise_fts_query(
            query="Sub-statement claim alpha", kind="statement", entity_type="point", limit=10,
        )
        assert any(r.get("content") == "Sub-statement claim alpha" for r in kw_pt_hits)
        paged = sdk._paginated_query(kind="statement", skip=0, limit=10)
        assert paged["total"] >= 1
        assert any(r["content"] == "Sub-statement claim alpha" for r in paged["results"])
        # Upward check (#11679): querying subStatement must NOT return generic statements
        sdk._create_point("statement", "Plain root statement")
        sub_only = sdk._query(kind="subStatement")
        assert [r["content"] for r in sub_only] == ["Sub-statement claim alpha"]

        # selfhost_api.list_points honors downward-only SKOS kindConceptId filtering
        import asyncio

        import tortoise.selfhost_api as sh_api

        orig_sdk_fn = sh_api._sdk
        sh_api._sdk = lambda: sdk
        try:
            sh_res = asyncio.run(sh_api.list_points(kind="statement", limit=20))
        finally:
            sh_api._sdk = orig_sdk_fn
        sh_points = sh_res.get("points", []) if isinstance(sh_res, dict) else sh_res
        assert any(p.get("content") == "Sub-statement claim alpha" for p in sh_points)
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


def test_w3c_skos_jsonld_and_turtle_export_fidelity_and_hygiene(tmp_path) -> None:
    """W3C SKOS JSON-LD 1.1 & Turtle export: isomorphism, S14 disjointness, topConcept, redaction."""
    import json

    import rdflib
    from rdflib.namespace import SKOS
    from rdflib.plugins.sparql.algebra import translateQuery
    from rdflib.plugins.sparql.evaluate import evalQuery
    from rdflib.plugins.sparql.parser import parseQuery
    from rdflib.plugins.sparql.processor import SPARQLResult

    from tortoise.export_formats import serialize_jsonld, serialize_turtle_star

    def _sparql(g: rdflib.Graph, query: str) -> list:
        parsed = translateQuery(parseQuery(query), None, dict(g.namespaces()))
        return list(SPARQLResult(evalQuery(g, parsed, {}, None)))

    snapshot = {
        "format": "tortoise-logical-dump-v1",
        "dump_revision": 2,
        "graph_name": "skos_export_test",
        "nodes": [
            {
                "dump_id": 1,
                "labels": ["ConceptScheme"],
                "props": {
                    "id": "cs_obj",
                    "slug": "core:objectTypes",
                    "role": "kind",
                    "governanceMode": "governed",
                    "title": "Object Types",
                    "description": "Governed object kind hierarchy",
                },
            },
            {
                "dump_id": 2,
                "labels": ["Concept"],
                "props": {
                    "id": "cpt_root",
                    "schemeId": "cs_obj",
                    "slug": "core:object",
                    "prefLabel": "Object",
                    "altLabels": ["object", "Entity", "entity"],
                    "definition": "Root object concept (secret sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123456789ABCDEF)",
                    "scopeNote": "Top-level object root for all domain entities",
                    "status": "live",
                    "origin": "core",
                    "embedding": [0.1, 0.2, 0.3],
                    "embedding_vec": [0.4, 0.5],
                    "_searchText": "internal search text",
                },
            },
            {
                "dump_id": 3,
                "labels": ["Concept"],
                "props": {
                    "id": "cpt_api",
                    "schemeId": "cs_obj",
                    "slug": "dev:api",
                    "prefLabel": ["API", "DuplicateIgnored"],
                    "altLabels": ["api", "Web API", "Service API"],
                    "definition": "Programmatic interface",
                    "scope_note": "Use for HTTP/RPC endpoints, not UI screens",
                    "status": "live",
                    "origin": "pack",
                    "packId": "dev",
                },
            },
            {
                "dump_id": 4,
                "labels": ["Concept"],
                "props": {
                    "id": "cpt_rpc",
                    "schemeId": "cs_obj",
                    "slug": "dev:rpc",
                    "prefLabel": "RPC Endpoint",
                    "status": "live",
                    "origin": "runtime",
                },
            },
            {
                "dump_id": 5,
                "labels": ["Concept"],
                "props": {
                    "id": "cpt_genre_spec",
                    "schemeId": "cs_doc",
                    "slug": "core:spec",
                    "prefLabel": "Specification",
                    "scopeNote": "Technical specification documents",
                    "status": "live",
                    "origin": "core",
                },
            },
            {
                "dump_id": 6,
                "labels": ["Object"],
                "props": {
                    "id": "obj-1",
                    "name": "AuthAPI",
                    "objectKind": "dev:api",
                    "kindConceptId": "cpt_api",
                    "embedding": [0.9, 0.8],
                },
            },
            {
                "dump_id": 7,
                "labels": ["Source"],
                "props": {
                    "id": "doc-1",
                    "url": "https://example.org/spec",
                    "sourceKind": "document",
                    "documentKind": "spec",
                    "kindConceptId": "cpt_root",
                    "genreConceptId": "cpt_genre_spec",
                },
            },
            {
                "dump_id": 8,
                "labels": ["Point"],
                "props": {
                    "id": "pt-1",
                    "pointKind": "statement",
                    "content": "AuthAPI handles OAuth2",
                },
            },
        ],
        "edges": [
            {"src": 3, "dst": 2, "type": "BROADER", "props": {"msg_alpha": 2.0, "msg_beta": 1.0}},
            {"src": 4, "dst": 2, "type": "BROADER", "props": {}},
            {"src": 3, "dst": 4, "type": "RELATED", "props": {}},
            {"src": 4, "dst": 3, "type": "EXACT_MATCH", "props": {}},
            {"src": 6, "dst": 3, "type": "HAS_KIND", "props": {}},
            {"src": 7, "dst": 5, "type": "HAS_GENRE", "props": {}},
            {"src": 8, "dst": 3, "type": "TAGGED", "props": {}},
        ],
        "skos_schemes": [
            {
                "id": "cs_doc",
                "slug": "core:documentGenres",
                "role": "kind",
                "governanceMode": "governed",
                "title": "Document Genres",
            },
        ],
        "pack_config": {
            "schema_version": 1,
            "packs": [
                {
                    "namespace": "dev",
                    "version": "0.1.0",
                    "activated": True,
                    "status": "active",
                    "yaml": (PACKS_DIR / "dev" / "manifest.yaml").read_text(encoding="utf-8"),
                },
            ],
        },
    }

    jld_text = serialize_jsonld(snapshot)
    ttl_text = serialize_turtle_star(snapshot)
    assert jld_text == serialize_jsonld(snapshot)
    assert ttl_text == serialize_turtle_star(snapshot)

    # Security / leakage checks
    for forbidden in (
        "sk-ant-api03-",
        "tortoise:embedding",
        "embedding_vec",
        "_searchText",
        "msg_alpha",
        "msg_beta",
    ):
        assert forbidden not in jld_text
        assert forbidden not in ttl_text
    assert "[REDACTED:" in jld_text
    assert "[REDACTED:" in ttl_text

    # Valid JSON-LD 1.1 & Turtle isomorphic RDF graphs via rdflib>=7.6
    parsed_jld = json.loads(jld_text)
    assert parsed_jld["@context"]["@version"] == 1.1
    g_jld = rdflib.Graph().parse(data=jld_text, format="json-ld")
    g_ttl = rdflib.Graph().parse(data=ttl_text, format="turtle")
    assert g_jld.isomorphic(g_ttl)

    # SPARQL: ConceptScheme, hasTopConcept, topConceptOf (root only), prefLabel@en, altLabel@en,
    # definition@en, scopeNote@en, broader, related, exactMatch
    roots = _sparql(g_jld, """
        PREFIX skos: <http://www.w3.org/2004/02/skos/core#>
        SELECT ?s ?c ?pref ?scope WHERE {
            ?s a skos:ConceptScheme ;
               skos:hasTopConcept ?c .
            ?c a skos:Concept ;
               skos:topConceptOf ?s ;
               skos:inScheme ?s ;
               skos:prefLabel ?pref ;
               skos:scopeNote ?scope .
        }
    """)
    assert {(str(r[1]).rsplit("/", 1)[-1], str(r[2])) for r in roots} == {
        ("cpt_root", "Object"),
        ("cpt_genre_spec", "Specification"),
    }

    # Narrower concept cpt_api must NOT be topConceptOf, and must have broader + related + exactMatch
    child_rels = _sparql(g_jld, """
        PREFIX skos: <http://www.w3.org/2004/02/skos/core#>
        SELECT ?broader ?rel ?em ?scope WHERE {
            ?c skos:notation "dev:api" ;
               skos:broader ?broader ;
               skos:related ?rel ;
               skos:scopeNote ?scope .
            ?rel skos:exactMatch ?em .
            FILTER NOT EXISTS { ?c skos:topConceptOf ?any }
        }
    """)
    assert len(child_rels) == 1
    assert str(child_rels[0][3]) == "Use for HTTP/RPC endpoints, not UI screens"

    # W3C S13/S14: <= 1 prefLabel per @en, disjoint from altLabel, language tag == 'en'
    for concept_uri in g_jld.subjects(rdflib.RDF.type, SKOS.Concept):
        prefs = list(g_jld.objects(concept_uri, SKOS.prefLabel))
        alts = list(g_jld.objects(concept_uri, SKOS.altLabel))
        assert len(prefs) <= 1
        for p in prefs:
            assert p.language == "en"
        pref_norms = {(" ".join(str(p).lower().split()), p.language) for p in prefs}
        alt_norms = {(" ".join(str(a).lower().split()), a.language) for a in alts}
        assert pref_norms.isdisjoint(alt_norms)
        for a in alts:
            assert a.language == "en"

    # Entity links (HAS_KIND, HAS_GENRE, TAGGED) resolve cleanly to exported Concept URIs
    entity_links = _sparql(g_ttl, """
        PREFIX tortoise: <https://premiselabs.ai/ns/tortoise/v3#>
        PREFIX skos: <http://www.w3.org/2004/02/skos/core#>
        PREFIX dcterms: <http://purl.org/dc/terms/>
        SELECT ?kindSlug ?genreSlug ?tagSlug WHERE {
            ?obj a tortoise:Object ; tortoise:hasKind ?kc .
            ?kc a skos:Concept ; skos:notation ?kindSlug .
            ?src a tortoise:Source ; tortoise:hasGenre ?gc .
            ?gc a skos:Concept ; skos:notation ?genreSlug .
            ?pt a tortoise:Point ; tortoise:tagged ?tc ; dcterms:subject ?tc .
            ?tc a skos:Concept ; skos:notation ?tagSlug .
        }
    """)
    assert [(str(r[0]), str(r[1]), str(r[2])) for r in entity_links] == [
        ("dev:api", "core:spec", "dev:api"),
    ]

    # Migrated ontology.concepts pack manifest inside pack_config emits rdfs:Class definitions
    pack_classes = _sparql(g_ttl, """
        PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
        PREFIX tortoise: <https://premiselabs.ai/ns/tortoise/v3#>
        SELECT ?cls WHERE {
            ?cls rdfs:subClassOf tortoise:Object ;
                 rdfs:label "dev:api" .
        }
    """)
    assert len(pack_classes) == 1


def test_falkordb_and_postgres_sor_export_complete_skos_taxonomies(tmp_path, monkeypatch) -> None:
    """Both embedded FalkorDB (dump_graph) and Postgres SOR (export_snapshot_from_record) export complete SKOS."""
    import sqlite3

    import rdflib
    from rdflib.plugins.sparql.algebra import translateQuery
    from rdflib.plugins.sparql.evaluate import evalQuery
    from rdflib.plugins.sparql.parser import parseQuery
    from rdflib.plugins.sparql.processor import SPARQLResult

    import tortoise.record_projection as rp_mod
    from tortoise.export import export_snapshot, export_snapshot_from_record, serialize_export

    def _sparql(g: rdflib.Graph, query: str) -> list:
        parsed = translateQuery(parseQuery(query), None, dict(g.namespaces()))
        return list(SPARQLResult(evalQuery(g, parsed, {}, None)))

    # Avoid slow HuggingFace model download retries under hermetic egress guard
    monkeypatch.setattr("tortoise.concept_resolver._default_embed_text", lambda _text: None)
    monkeypatch.setattr("tortoise.embeddings.compute_embedding", lambda _c, **_kw: None)

    # 1. Embedded FalkorDB path via TortoiseSDK + dump_graph -> serialize_export
    sdk = TortoiseSDK(db_path=str(tmp_path / "falkor-skos.db"), namespace="test_skos_exp")
    try:
        obj = sdk.create_entity("object", "AuthLatency", objectKind="Problem")
        pt = sdk._create_point("statement", "AuthGateway enforces mTLS", tags=["security-arch"])
        proj = sdk._get_proj()
        snap_fb = export_snapshot(proj=proj, graph_name="test_skos_exp")
        ttl_bytes, _stats = serialize_export(snap_fb, fmt="turtle")
        jld_bytes, _ = serialize_export(snap_fb, fmt="jsonld")
        g_fb_ttl = rdflib.Graph().parse(data=ttl_bytes.decode("utf-8"), format="turtle")
        g_fb_jld = rdflib.Graph().parse(data=jld_bytes.decode("utf-8"), format="json-ld")
        assert g_fb_jld.isomorphic(g_fb_ttl)

        schemes_out = _sparql(g_fb_ttl, """
            PREFIX skos: <http://www.w3.org/2004/02/skos/core#>
            SELECT ?slug WHERE { ?s a skos:ConceptScheme ; skos:notation ?slug . }
        """)
        scheme_slugs = {str(r[0]) for r in schemes_out}
        for expected in SCHEME_IDS:
            assert expected in scheme_slugs

        tagged_out = _sparql(g_fb_ttl, """
            PREFIX skos: <http://www.w3.org/2004/02/skos/core#>
            PREFIX tortoise: <https://premiselabs.ai/ns/tortoise/v3#>
            SELECT ?pref ?kindSlug WHERE {
                ?p a tortoise:Point ;
                   tortoise:id ?pid ;
                   tortoise:tagged ?c .
                ?c a skos:Concept ; skos:prefLabel ?pref .
                ?o a tortoise:Object ;
                   tortoise:hasKind ?kc .
                ?kc a skos:Concept ; skos:notation ?kindSlug .
            }
        """)
        assert obj["node"]["id"] and pt["id"]
        assert any("security" in str(r[0]).lower() and str(r[1]) == "core:Problem" for r in tagged_out)
    finally:
        sdk.close()

    # 2. Postgres SOR path via export_snapshot_from_record -> serialize_export
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE node_identity (org_id TEXT, graph_id TEXT, node_label TEXT, node_key TEXT);
        CREATE TABLE point (
            org_id TEXT, graph_id TEXT, node_key TEXT, id TEXT, content TEXT,
            point_kind TEXT, status TEXT, cache_tier TEXT, kind_concept_id TEXT,
            valid_from TEXT, valid_to TEXT, created_at TEXT, updated_at TEXT, expired_at TEXT, props TEXT
        );
        CREATE TABLE subject (
            org_id TEXT, graph_id TEXT, node_key TEXT, id TEXT, name TEXT,
            subject_kind TEXT, kind_concept_id TEXT, status TEXT, created_at TEXT, props TEXT
        );
        CREATE TABLE object (
            org_id TEXT, graph_id TEXT, node_key TEXT, id TEXT, name TEXT,
            object_kind TEXT, kind_concept_id TEXT, status TEXT, created_at TEXT, props TEXT
        );
        CREATE TABLE event (
            org_id TEXT, graph_id TEXT, node_key TEXT, id TEXT, event_id TEXT,
            event_kind TEXT, kind_concept_id TEXT, name TEXT, started_at TEXT,
            ended_at TEXT, captured_at TEXT, status TEXT, props TEXT
        );
        CREATE TABLE source (
            org_id TEXT, graph_id TEXT, node_key TEXT, id TEXT, url TEXT,
            source_kind TEXT, document_kind TEXT, kind_concept_id TEXT, genre_concept_id TEXT,
            title TEXT, ingested_at TEXT, content_hash TEXT, version INTEGER, props TEXT
        );
        CREATE TABLE session (
            org_id TEXT, graph_id TEXT, node_key TEXT, id TEXT,
            is_episodic INTEGER, created_at TEXT, props TEXT
        );
        CREATE TABLE concept_scheme (
            org_id TEXT, graph_id TEXT, id TEXT, slug TEXT, role TEXT,
            governance_mode TEXT, title TEXT, description TEXT, created_at TEXT, updated_at TEXT
        );
        CREATE TABLE concept (
            org_id TEXT, graph_id TEXT, node_key TEXT, id TEXT, scheme_id TEXT,
            slug TEXT, pref_label TEXT, alt_labels TEXT, definition TEXT,
            status TEXT, origin TEXT, pack_id TEXT, behavior TEXT,
            superseded_by TEXT, superseded_at TEXT, created_at TEXT, updated_at TEXT, props TEXT
        );
        CREATE TABLE relation (
            id INTEGER PRIMARY KEY AUTOINCREMENT, org_id TEXT, graph_id TEXT,
            rel_type TEXT, src_label TEXT, src_key TEXT, tgt_label TEXT, tgt_key TEXT,
            idx INTEGER DEFAULT 0, confidence REAL, weight REAL, direction TEXT, label TEXT,
            source_version TEXT, props TEXT
        );
    """)
    class _SqlCursor:
        def __init__(self, cur: sqlite3.Cursor) -> None:
            self._cur = cur

        def execute(self, sql: str, params=()) -> None:
            clean_sql = sql.replace("public.", "").replace("%s", "?")
            if "to_regclass" in clean_sql:
                raise RuntimeError("no to_regclass in sqlite")
            self._cur.execute(clean_sql, params)

        def __getattr__(self, name: str):
            return getattr(self._cur, name)

    conn.execute(
        "INSERT INTO concept_scheme VALUES ('o1', 'g1', 'cs_topic', 'topic:tags', 'topic', 'open', 'Topics', 'Topic taxonomy', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z')"
    )
    conn.executemany("INSERT INTO node_identity VALUES ('o1', 'g1', ?, ?)", [
        ("Concept", "cpt_ai"),
        ("Concept", "cpt_llm"),
        ("Point", "pt_1"),
    ])
    conn.execute(
        "INSERT INTO concept (org_id, graph_id, node_key, id, scheme_id, slug, pref_label, alt_labels, definition, status, origin, props) "
        "VALUES ('o1', 'g1', 'cpt_ai', 'cpt_ai', 'cs_topic', 'ai', 'Artificial Intelligence', '[\"AI\"]', 'Machine intelligence', 'live', 'runtime', '{\"scope_note\": \"Broad parent topic\"}')"
    )
    conn.execute(
        "INSERT INTO concept (org_id, graph_id, node_key, id, scheme_id, slug, pref_label, alt_labels, definition, status, origin, props) "
        "VALUES ('o1', 'g1', 'cpt_llm', 'cpt_llm', 'cs_topic', 'llm', 'Large Language Model', '[\"LLM\"]', 'Foundation language model', 'live', 'runtime', '{\"scope_note\": \"Narrower generative model\"}')"
    )
    conn.execute(
        "INSERT INTO point (org_id, graph_id, node_key, id, content, point_kind, status, cache_tier) "
        "VALUES ('o1', 'g1', 'pt_1', 'pt_1', 'Evaluate LLM latency', 'statement', 'live', 'graph')"
    )
    conn.executemany(
        "INSERT INTO relation (org_id, graph_id, rel_type, src_label, src_key, tgt_label, tgt_key, idx) VALUES ('o1', 'g1', ?, ?, ?, ?, ?, 0)",
        [
            ("BROADER", "Concept", "cpt_llm", "Concept", "cpt_ai"),
            ("TAGGED", "Point", "pt_1", "Concept", "cpt_llm"),
        ],
    )
    conn.commit()
    monkeypatch.setattr(rp_mod, "scope_connection", lambda c, oid: _SqlCursor(c.cursor()))
    snap_pg = export_snapshot_from_record(conn, "o1", "g1")
    pg_ttl, _ = serialize_export(snap_pg, fmt="turtle")
    pg_jld, _ = serialize_export(snap_pg, fmt="jsonld")
    g_pg_ttl = rdflib.Graph().parse(data=pg_ttl.decode("utf-8"), format="turtle")
    g_pg_jld = rdflib.Graph().parse(data=pg_jld.decode("utf-8"), format="json-ld")
    assert g_pg_jld.isomorphic(g_pg_ttl)

    pg_rows = _sparql(g_pg_jld, """
        PREFIX skos: <http://www.w3.org/2004/02/skos/core#>
        PREFIX tortoise: <https://premiselabs.ai/ns/tortoise/v3#>
        SELECT ?rootPref ?childScope WHERE {
            ?s a skos:ConceptScheme ; skos:hasTopConcept ?root .
            ?root skos:topConceptOf ?s ; skos:prefLabel ?rootPref .
            ?child skos:broader ?root ; skos:scopeNote ?childScope .
            ?pt a tortoise:Point ; tortoise:tagged ?child .
        }
    """)
    assert [(str(r[0]), str(r[1])) for r in pg_rows] == [
        ("Artificial Intelligence", "Narrower generative model"),
    ]


def test_topic_concepts_subject_broader_record_lexical_and_deprecated_dict_of_lists(
    tmp_path: Path, monkeypatch,
) -> None:
    """Regressions from Phase 4 review:
    1. schemeRole=topic concepts load cleanly without bogus kindDefs or leaking into kind expansions;
       seed_type_schemes_to_store counts custom topic schemes accurately.
    2. Subject concepts with broader:[core:organization] & core:organization links validate cleanly.
    3. Record-lexical SQL + _HIT_FIELDS + _record_lexical_searcher thread kind_concept_ids/genreConceptId.
    4. value_extractor filters deprecated concepts in dict-of-lists ontology.concepts shape.
    """
    from tortoise.record_lexical import _HIT_FIELDS, _POINT_FIELDS, text_statement
    from tortoise.skos_type_seeder import seed_type_schemes_to_store
    from tortoise.value_extractor import compile_value_brief

    # 1 & 2: Pack with schemeRole: topic + Subject broader: [core:organization] + core:organization customization
    pack_dir = tmp_path / "packs" / "acme"
    pack_dir.mkdir(parents=True)
    (pack_dir / "manifest.yaml").write_text(
        """\
name: Acme
namespace: acme
version: "0.1.0"
tier: free
description: Topic and subject hierarchy pack
ontology:
  extends: core
  concepts:
    - slug: acme:security
      scheme: acme:topics
      schemeRole: topic
      prefLabel: Security
      altLabels: [sec, legacy:secAlias]
      definition: Security topic
    - slug: acme:appsec
      scheme: acme:topics
      schemeRole: topic
      prefLabel: Application Security
      broader: [acme:security]
      definition: Narrower security topic
    - slug: acme:vendor
      scheme: core:subjectTypes
      schemeRole: kind
      prefLabel: Vendor
      broader: [core:organization]
      definition: External supplier organization
    - slug: core:organization
      scheme: core:subjectTypes
      schemeRole: kind
      altLabels: [Company]
      definition: Core organization extended by acme
""",
        encoding="utf-8",
    )

    reg = PackRegistry(tmp_path / "packs")
    loaded = reg.load_all()
    assert loaded == 1, f"Expected pack to load cleanly, got errors={reg.errors}"
    assert reg.errors == {}
    acme = reg.packs["acme"]
    assert "security" not in acme.kind_defs
    assert "vendor" in acme.subject_kinds
    assert "vendor" not in acme.kind_subclasses
    # Topic-role concept altLabels must NOT leak into entity kind expansions
    assert "legacy:secAlias" not in reg.expand_kind("security")

    # Seed summary counts custom topic scheme alongside the 6 core schemes
    from tortoise.projection import _replay_write_scope

    sdk = TortoiseSDK(str(tmp_path / "seed_count"), event_log_path=str(tmp_path / "seed_count.jsonl"))
    try:
        with _replay_write_scope():
            summary = seed_type_schemes_to_store(
                projection=sdk._get_proj(), packs=reg.packs,
            )
        assert summary["schemes"] == 7
    finally:
        sdk.close()

    # 3: Record-lexical SQL & _HIT_FIELDS carry kind_concept_id / genre_concept_id
    assert "kindConceptId" in _POINT_FIELDS
    assert "kindConceptId" in _HIT_FIELDS["event"]
    assert "kindConceptId" in _HIT_FIELDS["source"]
    assert "genreConceptId" in _HIT_FIELDS["document"]

    class _Scope:
        org_id = "org-1"
        graph_id = "graph-1"

    stmt = text_statement(
        "point", _Scope(), "latency", 10,
        kinds=["statement"],
        kind_concept_ids=["cpt_stmt", "cpt_runtime_substatement"],
    )
    assert stmt is not None
    sql, params = stmt
    assert "(t.point_kind = ANY(%s) OR t.kind_concept_id = ANY(%s))" in sql
    assert ["statement"] in params
    assert ["cpt_stmt", "cpt_runtime_substatement"] in params

    doc_stmt = text_statement(
        "document", _Scope(), "architecture", 10,
        kinds=["spec"],
        kind_concept_ids=["cpt_spec"],
    )
    assert doc_stmt is not None
    assert "(t.document_kind = ANY(%s) OR t.genre_concept_id = ANY(%s))" in doc_stmt[0]

    # 4: value_extractor filters deprecated concepts in dict-of-lists concepts shape
    dep_dir = tmp_path / "dep_packs" / "deptest"
    dep_dir.mkdir(parents=True)
    (dep_dir / "manifest.yaml").write_text(
        """\
name: DepTest
namespace: deptest
version: "0.1.0"
tier: free
description: Deprecated dict-of-lists test
ontology:
  extends: core
  concepts:
    core:objectTypes:
      - slug: deptest:liveItem
        prefLabel: Live Item
        definition: Active kind
      - slug: deptest:oldItem
        prefLabel: Old Item
        status: deprecated
        definition: Retired kind
""",
        encoding="utf-8",
    )
    brief = compile_value_brief(packs_dir=tmp_path / "dep_packs")
    assert "deptest:liveItem" in brief
    assert "deptest:oldItem" not in brief


def test_16414_pack_subject_and_source_kinds_wired_across_readers(tmp_path, monkeypatch):
    """#16414: pack subjectKinds/sourceKinds wire through list_all_kinds, domain_loader,
    admission.declared_kind_universe, hosted_api._layer_kind_vocabulary, and
    normalize_concepts_ontology (preserving credibilityTier in kindDefs)."""
    from tortoise import domain_loader
    from tortoise.admission import DECLARED, NOT_DECLARED, classify_kind, declared_kind_universe
    from tortoise.hosted_api import _layer_kind_vocabulary

    # 1. Shipped catalog: product-strategy declares customer & competitor as subjectKinds
    shipped = PackRegistry(PACKS_DIR)
    shipped.load_all()
    all_kinds = shipped.list_all_kinds()
    assert {"subjectKinds", "sourceKinds"} <= set(all_kinds.keys())
    assert "product-strategy:customer" in all_kinds["subjectKinds"]
    assert "product-strategy:competitor" in all_kinds["subjectKinds"]
    assert isinstance(all_kinds["sourceKinds"], list)

    assert {"organization", "team", "customer", "competitor"} <= domain_loader.known_kinds("subjectKind")
    assert {"document", "conversation"} <= domain_loader.known_kinds("sourceKind")
    assert "product-strategy:customer" in _layer_kind_vocabulary("Subject")

    shipped_universe = declared_kind_universe(registry=shipped)
    assert classify_kind("product-strategy:customer", shipped_universe) == DECLARED
    assert classify_kind("product-strategy:competitor", shipped_universe) == DECLARED
    core_only_universe = declared_kind_universe(active=frozenset(), registry=shipped)
    assert classify_kind("product-strategy:customer", core_only_universe) == NOT_DECLARED

    # 2. Pack declaring both bare (no kindDefs) subject/source kinds AND credibilityTier
    pdir = tmp_path / "packs" / "acme"
    pdir.mkdir(parents=True)
    (pdir / "manifest.yaml").write_text(
        """\
name: Acme
namespace: acme
version: "0.1.0"
tier: free
description: Test pack for #16414 subject/source kinds and credibilityTier
ontology:
  extends: core
  concepts:
    - slug: acme:vendor
      scheme: core:subjectTypes
      schemeRole: kind
      prefLabel: Vendor
    - slug: acme:analystFeed
      scheme: core:sourceTypes
      schemeRole: kind
      prefLabel: Analyst Feed
      definition: Curated analyst research feed
      behavior:
        credibilityTier: T1
""",
        encoding="utf-8",
    )
    reg = PackRegistry(tmp_path / "packs")
    assert reg.load_all() == 1, reg.errors
    assert reg.errors == {}

    # credibilityTier preserved in normalized kindDefs & validated against TIER_PRIORS
    assert reg.packs["acme"].kind_defs["analystFeed"]["credibilityTier"] == "T1"
    bad_errors = reg._validate({
        "namespace": "acme", "name": "Acme",
        "ontology": {
            "extends": "core",
            "concepts": [{
                "slug": "acme:badFeed",
                "scheme": "core:sourceTypes",
                "schemeRole": "kind",
                "behavior": {"credibilityTier": "T9"},
            }],
        },
    })
    assert any("credibilityTier" in e for e in bad_errors), bad_errors

    # list_all_kinds + admission (even for bare kindDefs-less subject kind `acme:vendor`)
    kinds_map = reg.list_all_kinds()
    assert "acme:vendor" in kinds_map["subjectKinds"]
    assert "acme:analystFeed" in kinds_map["sourceKinds"]
    acme_universe = declared_kind_universe(registry=reg)
    assert classify_kind("acme:vendor", acme_universe) == DECLARED
    assert classify_kind("acme:analystFeed", acme_universe) == DECLARED
    assert classify_kind("acme:vendor", declared_kind_universe(active=frozenset(), registry=reg)) == NOT_DECLARED

    # domain_loader + hosted_api._layer_kind_vocabulary pick up both Subject and Source pack kinds
    monkeypatch.setattr(domain_loader, "_PACKS_DIR", tmp_path / "packs")
    monkeypatch.setattr(domain_loader, "_registry", None)
    assert {"organization", "vendor"} <= domain_loader.known_kinds("subjectKind")
    assert {"document", "analystFeed"} <= domain_loader.known_kinds("sourceKind")
    assert "acme:vendor" in _layer_kind_vocabulary("Subject")
    assert {"document", "acme:analystFeed"} <= _layer_kind_vocabulary("Source")


def test_manage_source_trust_syncs_tier_kind_concept_and_preserves_custom(tmp_path: Path, monkeypatch) -> None:
    """#16455: promoting a tier-form Source moves its tier Concept, never a custom one."""
    from tortoise.skos_kind_resolver import resolve_kind_concept_id as resolve

    sdk = TortoiseSDK(str(tmp_path / "tier_trust"), event_log_path=str(tmp_path / "tier_trust.jsonl"))
    try:
        sdk._ensure_type_schemes_seeded()
        proj = sdk._get_proj()
        t1 = resolve("T1", table="source")
        t2 = resolve("T2", table="source")
        custom = deterministic_concept_id("core:sourceTypes", "core:conversation")
        assert t1 and t2 and custom and len({t1, t2, custom}) == 3

        url = "https://example.test/guide"
        sdk.register_source(url, "T2", title="windlass guide", _searchText="windlass guide")
        sdk.manage_source_trust(url, tier="T1")
        tier_state = proj.g.ro_query(
            "MATCH (s:Source {url:$url}) OPTIONAL MATCH (s)-[:HAS_KIND]->(k:Concept) "
            "RETURN s.sourceKind, s.credibilityTier, s.kindConceptId, collect(k.id)",
            params={"url": url},
        ).result_set
        assert tier_state == [["T1", "T1", t1, [t1]]]
        assert url not in {
            h.get("id") for h in sdk.search_knowledge(
                "windlass", entity_type="source", kind="T2", scope="current", limit=5)}
        assert url in {
            h.get("id") for h in sdk.search_knowledge(
                "windlass", entity_type="source", kind="T1", scope="current", limit=5)}

        custom_url = "https://example.test/custom"
        sdk.register_source(
            custom_url, "T2", title="windlass custom", _searchText="windlass custom",
            kindConceptId=custom,
        )
        sdk.manage_source_trust(custom_url, tier="T1")
        custom_state = proj.g.ro_query(
            "MATCH (s:Source {url:$url}) OPTIONAL MATCH (s)-[:HAS_KIND]->(k:Concept) "
            "RETURN s.sourceKind, s.credibilityTier, s.kindConceptId, collect(k.id)",
            params={"url": custom_url},
        ).result_set
        assert custom_state == [["T1", "T1", custom, [custom]]]
        assert custom_url not in {
            h.get("id") for h in sdk.search_knowledge(
                "windlass", entity_type="source", kind="T2", scope="current", limit=5)}

        # The #16385 cache-denial arm records the tier/Concept state and skips
        # the cache fold; replay applies it (both arms carry the sync).
        from tortoise.allowance_gate import CacheFoldDenial

        denied_url = "https://example.test/denied"
        sdk.register_source(denied_url, "T2", title="windlass denied", _searchText="windlass denied")
        denial = CacheFoldDenial(
            dimension="derived_layer", used=200, limit=100, allowance=100,
            estimated=False, detail="over cap",
        )
        with monkeypatch.context() as mode:
            mode.setattr("tortoise.sdk._published_cache_fold_denial", lambda: denial)
            assert sdk.manage_source_trust(denied_url, tier="T1")["credibilityTier"] == "T1"
        declined = proj.g.ro_query(
            "MATCH (s:Source {url:$url}) OPTIONAL MATCH (s)-[:HAS_KIND]->(k:Concept) "
            "RETURN s.sourceKind, s.credibilityTier, s.kindConceptId, collect(k.id)",
            params={"url": denied_url},
        ).result_set
        assert declined == [["T2", "T2", t2, [t2]]]
        sdk._get_proj().rebuild_all(str(tmp_path), confirm_destructive=True)
        replayed = proj.g.ro_query(
            "MATCH (s:Source {url:$url}) OPTIONAL MATCH (s)-[:HAS_KIND]->(k:Concept) "
            "RETURN s.sourceKind, s.credibilityTier, s.kindConceptId, collect(k.id)",
            params={"url": denied_url},
        ).result_set
        assert replayed == [["T1", "T1", t1, [t1]]]
    finally:
        sdk.close()





def test_core_seeded_concept_names_recovers_after_transient_seeder_failure(
    tmp_path: Path, monkeypatch,
) -> None:
    """#17835: transient seeder errors must not poison the core concept cache."""
    import tortoise.skos_type_seeder as seeder
    from tortoise.pack_registry import _core_seeded_concept_names

    real_build = seeder.build_type_scheme_seed_events

    def _manifest_for_org(extra_concept: str | None = None) -> dict:
        concepts: list[dict] = [
            {
                "slug": "core:organization",
                "scheme": "core:subjectTypes",
                "schemeRole": "kind",
                "altLabels": ["Company"],
                "definition": "Core organization extended by acme",
            },
            {
                "slug": "acme:team",
                "scheme": "core:subjectTypes",
                "schemeRole": "kind",
                "prefLabel": "Team",
                "broader": ["core:organization"],
                "definition": "Team organization",
            },
        ]
        if extra_concept is not None:
            concepts.append({
                "slug": extra_concept,
                "scheme": "core:subjectTypes",
                "schemeRole": "kind",
                "prefLabel": "Unknown",
                "definition": "Unknown core concept probe",
            })
        return {
            "name": "Acme",
            "namespace": "acme",
            "version": "1.0.0",
            "tier": "free",
            "description": "Core concept cache recovery test pack",
            "ontology": {"extends": "core", "concepts": concepts},
        }

    def _assert_recovered_manifest_validation(pack_root: Path) -> None:
        valid_manifest = _manifest_for_org()
        valid_yaml = yaml.safe_dump(valid_manifest)
        valid_res = validate_manifest(valid_yaml)
        assert valid_res.ok, valid_res.errors
        invalid_manifest = _manifest_for_org("core:nonexistent_test_concept")
        invalid_res = validate_manifest(yaml.safe_dump(invalid_manifest))
        assert not invalid_res.ok
        assert any(
            "nonexistent_test_concept" in err and "unknown core concept" in err
            for err in invalid_res.errors
        ), invalid_res.errors
        pack_dir = pack_root / "acme"
        pack_dir.mkdir(parents=True, exist_ok=True)
        (pack_dir / "manifest.yaml").write_text(valid_yaml, encoding="utf-8")
        reg = PackRegistry(pack_root)
        reg.load_all()
        assert reg.errors == {}, reg.errors
        assert reg.unresolved_refs == {}, reg.unresolved_refs

    try:
        # 1. Baseline happy path caches a successful load.
        _core_seeded_concept_names.cache_clear()
        calls = 0

        def _counting_build(*args, **kwargs):
            nonlocal calls
            calls += 1
            return real_build(*args, **kwargs)

        with monkeypatch.context() as mp:
            mp.setattr(seeder, "build_type_scheme_seed_events", _counting_build)
            first = _core_seeded_concept_names()
            second = _core_seeded_concept_names()
        assert calls == 1
        assert "organization" in first
        assert second == first
        info = _core_seeded_concept_names.cache_info()
        assert info.currsize == 1
        assert info.hits >= 1

        # 2 & 3. Transient ImportError returns fallback without caching and recovers without cache_clear().
        _core_seeded_concept_names.cache_clear()
        with monkeypatch.context() as mp:
            def _raise_import(*args, **kwargs):
                raise ImportError("transient")

            mp.setattr(seeder, "build_type_scheme_seed_events", _raise_import)
            fallback = _core_seeded_concept_names()
            assert "organization" not in fallback
            assert "Object" in fallback
            assert _core_seeded_concept_names.cache_info().currsize == 0
            unknown_errs = PackRegistry(tmp_path / "fallback_packs")._validate_concepts(
                {"core:nonexistent_test_concept": {"prefLabel": "Unknown"}},
                "acme",
            )
            assert any(
                "nonexistent_test_concept" in err and "unknown core concept" in err
                for err in unknown_errs
            ), unknown_errs
            assert _core_seeded_concept_names.cache_info().currsize == 0

        recovered = _core_seeded_concept_names()
        assert "organization" in recovered
        assert _core_seeded_concept_names.cache_info().currsize == 1
        _assert_recovered_manifest_validation(tmp_path / "recover_import")

        # 4. Transient RuntimeError leaves cache empty and recovers without cache_clear().
        _core_seeded_concept_names.cache_clear()
        with monkeypatch.context() as mp:
            def _raise_runtime(*args, **kwargs):
                raise RuntimeError("boom")

            mp.setattr(seeder, "build_type_scheme_seed_events", _raise_runtime)
            fallback_rt = _core_seeded_concept_names()
            assert "organization" not in fallback_rt
            assert _core_seeded_concept_names.cache_info().currsize == 0

        assert "organization" in _core_seeded_concept_names()
        assert _core_seeded_concept_names.cache_info().currsize == 1

        # 5. Empty seed output falls back without caching and recovers without cache_clear().
        _core_seeded_concept_names.cache_clear()
        with monkeypatch.context() as mp:
            mp.setattr(seeder, "build_type_scheme_seed_events", lambda *args, **kwargs: [])
            fallback_empty = _core_seeded_concept_names()
            assert "organization" not in fallback_empty
            assert _core_seeded_concept_names.cache_info().currsize == 0

        assert "organization" in _core_seeded_concept_names()
        assert _core_seeded_concept_names.cache_info().currsize == 1
        _assert_recovered_manifest_validation(tmp_path / "recover_empty")
    finally:
        _core_seeded_concept_names.cache_clear()
