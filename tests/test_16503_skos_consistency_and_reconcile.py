"""Regression tests for #16503 — SKOS ConceptScheme, Concept, and taxonomy edges
in ``tortoise/record_reconcile.py`` and ``tortoise/consistency.py``.

Refs #15705, #16503.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from uuid import uuid4

from tortoise import cache_projection as cp
from tortoise import consistency
from tortoise import record_reconcile as rr
from tortoise.ids import deterministic_concept_id, deterministic_scheme_id
from tortoise.log import EventLog
from tortoise.projection import FalkorProjection
from tortoise.residency import COVERAGE_PARTIAL, ResidencyDeclaration, read_declaration
from tortoise.skos_kind_resolver import resolve_kind_concept_id
from tortoise.source_identity import deterministic_source_id


def _make_proj(tmp_path: Path, tag: str) -> FalkorProjection:
    name = f"test_16503_{tag}_{uuid4().hex[:8]}"
    return FalkorProjection(
        os.path.join(str(tmp_path), f"16503_{tag}.db"),
        graph_name=name,
    )


def _full_skos_record_view() -> tuple[cp.RecordView, dict[str, str]]:
    """Build a RecordView covering ConceptScheme, Concept (with behavior, altLabels,
    supersededBy, PG-only timestamps/embedding), and all 6 taxonomy edge types."""
    topic_scheme_id = deterministic_scheme_id("custom:topics")
    kind_scheme_id = deterministic_scheme_id("custom:kinds")
    c_parent = deterministic_concept_id("custom:topics", "commerce")
    c_child = deterministic_concept_id("custom:topics", "pricing")
    c_rel = deterministic_concept_id("custom:topics", "billing")
    c_exact = deterministic_concept_id("custom:topics", "costing")
    c_old = deterministic_concept_id("custom:topics", "legacy-price")
    c_kind_pt = deterministic_concept_id("custom:kinds", "claim-kind")
    c_kind_src = deterministic_concept_id("custom:kinds", "doc-source-kind")
    c_genre_doc = deterministic_concept_id("custom:kinds", "spec-genre")

    ids = {
        "topic_scheme_id": topic_scheme_id,
        "kind_scheme_id": kind_scheme_id,
        "c_parent": c_parent,
        "c_child": c_child,
        "c_rel": c_rel,
        "c_exact": c_exact,
        "c_old": c_old,
        "c_kind_pt": c_kind_pt,
        "c_kind_src": c_kind_src,
        "c_genre_doc": c_genre_doc,
    }

    view = cp.RecordView(
        nodes=(
            cp.RecordNode(
                label="Point",
                key="pt-hot",
                props={
                    "id": "pt-hot",
                    "content": "Annual enterprise billing applies",
                    "pointKind": "statement",
                    "kindConceptId": c_kind_pt,
                    "status": "live",
                },
            ),
            cp.RecordNode(
                label="Point",
                key="pt-cold",
                props={
                    "id": "pt-cold",
                    "content": "Quarterly starter billing applies",
                    "pointKind": "statement",
                    "kindConceptId": c_kind_pt,
                    "status": "live",
                },
            ),
            cp.RecordNode(
                label="Source",
                key="src-doc",
                props={
                    "id": "src-doc",
                    "url": "doc://spec-1",
                    "sourceKind": "document",
                    "documentKind": "spec",
                    "kindConceptId": c_kind_src,
                    "genreConceptId": c_genre_doc,
                },
            ),
        ),
        skos_schemes=(
            {
                "id": topic_scheme_id,
                "slug": "custom:topics",
                "role": "topic",
                "governance_mode": "open",
                "title": "Custom Topics",
                "description": "Domain topic hierarchy",
                "created_at": "2026-12-01T00:00:00Z",
                "updated_at": "2026-12-02T00:00:00Z",
            },
            {
                "id": kind_scheme_id,
                "slug": "custom:kinds",
                "role": "kind",
                "governance_mode": "governed",
                "title": "Custom Kinds",
                "description": None,
                "created_at": "2026-12-01T00:00:00Z",
                "updated_at": "2026-12-02T00:00:00Z",
            },
        ),
        skos_concepts=(
            {
                "id": c_parent,
                "node_key": c_parent,
                "scheme_id": topic_scheme_id,
                "slug": "commerce",
                "pref_label": "Commerce",
                "alt_labels": ["Commercial"],
                "definition": "Commercial operations",
                "status": "live",
                "origin": "pack",
                "pack_id": "test-pack",
                "behavior": {"extractable": True, "kindDefDeclared": True},
                "embedding": [0.1, 0.2, 0.3],
                "embedding_vec": "[0.1,0.2,0.3]",
                "superseded_by": None,
                "created_at": "2026-12-01T00:00:00Z",
                "updated_at": "2026-12-02T00:00:00Z",
                "props": {"scope_note": "Top-level commercial topic"},
            },
            {
                "id": c_child,
                "node_key": c_child,
                "scheme_id": topic_scheme_id,
                "slug": "pricing",
                "pref_label": "Pricing",
                "alt_labels": ["Price", "Tiering"],
                "definition": "Pricing models",
                "status": "live",
                "origin": "runtime",
                "pack_id": None,
                "behavior": {},
                "superseded_by": None,
                "props": {},
            },
            {
                "id": c_rel,
                "node_key": c_rel,
                "scheme_id": topic_scheme_id,
                "slug": "billing",
                "pref_label": "Billing",
                "alt_labels": [],
                "status": "live",
                "origin": "runtime",
                "pack_id": "",
                "behavior": {},
                "props": {"scope_note": ""},
            },
            {
                "id": c_exact,
                "node_key": c_exact,
                "scheme_id": topic_scheme_id,
                "slug": "costing",
                "pref_label": "Costing",
                "alt_labels": [],
                "status": "live",
                "origin": "runtime",
                "behavior": {},
                "props": {},
            },
            {
                "id": c_old,
                "node_key": c_old,
                "scheme_id": topic_scheme_id,
                "slug": "legacy-price",
                "pref_label": "Legacy Price",
                "alt_labels": [],
                "status": "superseded",
                "origin": "runtime",
                "behavior": {},
                "superseded_by": c_child,
                "props": {},
            },
            {
                "id": c_kind_pt,
                "node_key": c_kind_pt,
                "scheme_id": kind_scheme_id,
                "slug": "claim-kind",
                "pref_label": "Claim Kind",
                "alt_labels": [],
                "status": "live",
                "origin": "core",
                "behavior": {},
                "props": {},
            },
            {
                "id": c_kind_src,
                "node_key": c_kind_src,
                "scheme_id": kind_scheme_id,
                "slug": "doc-source-kind",
                "pref_label": "Doc Source Kind",
                "alt_labels": [],
                "status": "live",
                "origin": "core",
                "behavior": {},
                "props": {},
            },
            {
                "id": c_genre_doc,
                "node_key": c_genre_doc,
                "scheme_id": kind_scheme_id,
                "slug": "spec-genre",
                "pref_label": "Spec Genre",
                "alt_labels": [],
                "status": "live",
                "origin": "core",
                "behavior": {},
                "props": {},
            },
        ),
        skos_relations=(
            {
                "rel_type": "TAGGED",
                "src_label": "Point",
                "src_key": "pt-hot",
                "tgt_label": "Concept",
                "tgt_key": c_child,
                "idx": 0,
                "props": {},
            },
            {
                "rel_type": "TAGGED",
                "src_label": "Point",
                "src_key": "pt-cold",
                "tgt_label": "Concept",
                "tgt_key": c_child,
                "idx": 0,
                "props": {},
            },
            {
                "rel_type": "HAS_KIND",
                "src_label": "Point",
                "src_key": "pt-hot",
                "tgt_label": "Concept",
                "tgt_key": c_kind_pt,
                "idx": 0,
                "props": {},
            },
            {
                "rel_type": "HAS_KIND",
                "src_label": "Point",
                "src_key": "pt-cold",
                "tgt_label": "Concept",
                "tgt_key": c_kind_pt,
                "idx": 0,
                "props": {},
            },
            {
                "rel_type": "HAS_KIND",
                "src_label": "Source",
                "src_key": "src-doc",
                "tgt_label": "Concept",
                "tgt_key": c_kind_src,
                "idx": 0,
                "props": {},
            },
            {
                "rel_type": "HAS_GENRE",
                "src_label": "Source",
                "src_key": "src-doc",
                "tgt_label": "Concept",
                "tgt_key": c_genre_doc,
                "idx": 0,
                "props": {},
            },
            {
                "rel_type": "BROADER",
                "src_label": "Concept",
                "src_key": c_child,
                "tgt_label": "Concept",
                "tgt_key": c_parent,
                "idx": 0,
                "props": {"source": "taxonomy-pack"},
            },
            {
                "rel_type": "RELATED",
                "src_label": "Concept",
                "src_key": c_child,
                "tgt_label": "Concept",
                "tgt_key": c_rel,
                "idx": 0,
                "props": {"note": "see-also"},
            },
            {
                "rel_type": "EXACT_MATCH",
                "src_label": "Concept",
                "src_key": c_child,
                "tgt_label": "Concept",
                "tgt_key": c_exact,
                "idx": 0,
                "props": {},
            },
        ),
    )
    return view, ids


# ── 1. record_reconcile: parity, SKOS node/edge divergence, partial residency ──


def test_record_reconcile_skos_parity_divergence_and_partial_residency(tmp_path):
    """End-to-end record_reconcile behavior for SKOS schemes, concepts, all 6
    taxonomy edge types, read_only paginated scans, and partial residency."""
    proj = _make_proj(tmp_path, "reconcile")
    try:
        view, ids = _full_skos_record_view()
        proj.rebuild_from_record(view, confirm_destructive=True)

        rec_nodes = rr.record_key_map(view)
        rec_edges = rr.record_skos_edge_map(view)

        # Verify canonical PG -> FalkorDB mapping strips embedding/timestamps and joins schemeRole.
        c_parent_props = rec_nodes[f"Concept:{ids['c_parent']}"]
        assert "embedding" not in c_parent_props
        assert "embedding_vec" not in c_parent_props
        assert "created_at" not in c_parent_props
        assert c_parent_props["schemeRole"] == "topic"
        assert c_parent_props["scopeNote"] == "Top-level commercial topic"
        assert json.loads(c_parent_props["behaviorJson"]) == {
            "extractable": True,
            "kindDefDeclared": True,
        }
        assert "behaviorJson" not in rec_nodes[f"Concept:{ids['c_child']}"]
        # P2-2: empty-string pack_id / scope_note normalize to absent matching _upsert_concept.
        c_rel_props = rec_nodes[f"Concept:{ids['c_rel']}"]
        assert "packId" not in c_rel_props
        assert "scopeNote" not in c_rel_props

        # P2-3: _parse_skos_edge_source checks all unscoped prefixes before scoped markers.
        assert rr._parse_skos_edge_source(
            "HAS_KIND:Source:doc://foo:TAGGED:bar->Concept:cpt_1"
        ) == ("HAS_KIND", "Source", "Source:doc://foo:TAGGED:bar")
        assert rr._parse_skos_edge_source(
            "tenant1:HAS_KIND:Source:doc://foo:TAGGED:bar->Concept:cpt_1"
        ) == ("HAS_KIND", "Source", "tenant1:Source:doc://foo:TAGGED:bar")

        # 1a. Clean full parity (normal scan + read_only paginated recovery scan).
        for read_only in (False, True):
            scan = rr.scan_cache_view(proj.g, read_only=read_only)
            cache_edges = rr.scan_cache_skos_edges(proj.g, read_only=read_only)
            res = rr.reconcile_record_and_cache(
                rec_nodes,
                scan.view,
                declaration=read_declaration(proj.g),
                placed=scan.placed,
                record_skos_edges=rec_edges,
                cache_skos_edges=cache_edges,
            )
            assert res.verdict() == rr.VERDICT_CLEAN, (read_only, res.as_dict())
            assert res.divergent == 0
            assert res.skos_edges is not None
            assert res.skos_edges.checked == 9
            assert res.skos_edges.divergent == 0
            assert rr.exit_code_for(res) == rr.EXIT_CLEAN

        # 1b. Detects modified ConceptScheme, modified Concept (behaviorJson/prefLabel),
        #     extra Concept, missing Concept, and SKOS edge mutations.
        proj.g.query(
            "MATCH (s:ConceptScheme {id:$sid}) SET s.title = 'Tampered Scheme'",
            params={"sid": ids["topic_scheme_id"]},
        )
        proj.g.query(
            "MATCH (c:Concept {id:$cid}) SET c.prefLabel = 'Tampered', c.behaviorJson = '{\"extractable\": false}'",
            params={"cid": ids["c_parent"]},
        )
        proj.g.query(
            "CREATE (:Concept {id:'cpt_rogue', schemeId:$sid, schemeRole:'topic', slug:'rogue', prefLabel:'Rogue', altLabels:[], status:'live', origin:'runtime'})",
            params={"sid": ids["topic_scheme_id"]},
        )
        proj.g.query(
            "MATCH (p:Point {id:'pt-hot'})-[r:TAGGED]->(c:Concept {id:$cid}) DELETE r",
            params={"cid": ids["c_child"]},
        )
        proj.g.query(
            "MATCH (a:Concept {id:$a})-[r:RELATED]->(b:Concept {id:$b}) SET r.note = 'mutated'",
            params={"a": ids["c_child"], "b": ids["c_rel"]},
        )
        proj.g.query(
            "MATCH (a:Concept {id:$a}), (b:Concept {id:$b}) MERGE (a)-[:BROADER]->(b)",
            params={"a": ids["c_rel"], "b": ids["c_parent"]},
        )

        scan_dirty = rr.scan_cache_view(proj.g)
        edges_dirty = rr.scan_cache_skos_edges(proj.g)
        res_dirty = rr.reconcile_record_and_cache(
            rec_nodes,
            scan_dirty.view,
            declaration=read_declaration(proj.g),
            placed=scan_dirty.placed,
            record_skos_edges=rec_edges,
            cache_skos_edges=edges_dirty,
        )
        assert res_dirty.verdict() == rr.VERDICT_DIVERGENT
        assert rr.exit_code_for(res_dirty) == rr.EXIT_DIVERGENT
        assert res_dirty.report.extra_in_cache == 1
        assert res_dirty.report.field_mismatches >= 3  # Scheme title + Concept prefLabel & behaviorJson
        assert f"ConceptScheme:{ids['topic_scheme_id']}" in res_dirty.report.divergent_keys
        assert f"Concept:{ids['c_parent']}" in res_dirty.report.divergent_keys
        assert "Concept:cpt_rogue" in res_dirty.report.divergent_keys
        assert res_dirty.skos_edges is not None
        assert res_dirty.skos_edges.missing_in_cache == 1  # deleted TAGGED
        assert res_dirty.skos_edges.extra_in_cache == 1  # extra BROADER
        assert res_dirty.skos_edges.field_mismatches == 1  # mutated RELATED.note
        dirty_payload = res_dirty.as_dict()
        assert dirty_payload["verdict"] == rr.VERDICT_DIVERGENT
        assert dirty_payload["divergent"] == res_dirty.divergent > 0
        assert dirty_payload["checked"] == res_dirty.checked
        assert dirty_payload["extra_in_cache"] >= 2  # node + SKOS edge
        assert dirty_payload["field_mismatches"] >= 4

        # 1c. Partial residency (`not_hot`): evicted entity's TAGGED/HAS_KIND/HAS_GENRE
        #     edges are excluded as `skos_edges_not_hot`, while ConceptScheme, Concept,
        #     and Concept->Concept edges stay always-hot.
        proj.rebuild_from_record(view, confirm_destructive=True)
        # Evict pt-cold and src-doc from cache and declare partial residency covering only pt-hot.
        proj.g.query("MATCH (p:Point {id:'pt-cold'}) DETACH DELETE p")
        proj.g.query("MATCH (s:Source {id:'src-doc'}) DETACH DELETE s")
        partial_decl = ResidencyDeclaration(
            coverage=COVERAGE_PARTIAL,
            hot_keys=frozenset({"Point:pt-hot"}),
            source="test-partial",
        )
        scan_partial = rr.scan_cache_view(proj.g)
        edges_partial = rr.scan_cache_skos_edges(proj.g)
        res_partial = rr.reconcile_record_and_cache(
            rec_nodes,
            scan_partial.view,
            declaration=partial_decl,
            placed=scan_partial.placed,
            record_skos_edges=rec_edges,
            cache_skos_edges=edges_partial,
        )
        assert res_partial.verdict() == rr.VERDICT_CLEAN, res_partial.as_dict()
        assert res_partial.not_hot == 2  # Point:pt-cold, Source:src-doc
        assert res_partial.skos_edges_not_hot == 4  # pt-cold TAGGED+HAS_KIND, src-doc HAS_KIND+HAS_GENRE
        assert res_partial.skos_edges is not None
        assert res_partial.skos_edges.missing_in_cache == 0
        assert res_partial.skos_edges.divergent == 0

        # Deleting a Concept->Concept BROADER edge or a Concept node under partial residency
        # MUST still report divergence (SKOS taxonomy itself is always hot).
        proj.g.query(
            "MATCH (a:Concept {id:$a})-[r:BROADER]->(b:Concept {id:$b}) DELETE r",
            params={"a": ids["c_child"], "b": ids["c_parent"]},
        )
        proj.g.query(
            "MATCH (c:Concept {id:$cid}) DETACH DELETE c",
            params={"cid": ids["c_exact"]},
        )
        res_always_hot = rr.reconcile_record_and_cache(
            rec_nodes,
            rr.scan_cache_view(proj.g).view,
            declaration=partial_decl,
            placed=rr.scan_cache_view(proj.g).placed,
            record_skos_edges=rec_edges,
            cache_skos_edges=rr.scan_cache_skos_edges(proj.g),
        )
        assert res_always_hot.verdict() == rr.VERDICT_DIVERGENT
        assert res_always_hot.report.missing_in_cache == 1  # Concept c_exact
        assert res_always_hot.skos_edges is not None
        assert res_always_hot.skos_edges.missing_in_cache == 2  # BROADER + EXACT_MATCH on deleted c_exact
    finally:
        proj.close()


# ── 2. consistency.check_consistency: fold, merge, recovery, tamper, migration ─


def test_consistency_skos_lifecycle_recovery_tamper_and_sidecar_migration(tmp_path):
    """End-to-end consistency.check_consistency for SKOS nodes & edges:
    live writes + ConceptSuperseded merge + recover_from_log + tamper detection
    + predecessor _PROJECTION_STATE_FORMAT sidecar auto-migration."""
    events_dir = tmp_path / "events"
    events_dir.mkdir()
    log_path = str(events_dir / "events.jsonl")
    log = EventLog(log_path)
    proj = _make_proj(tmp_path, "consistency")

    scheme_id = deterministic_scheme_id("domain:topics")
    c_root = deterministic_concept_id("domain:topics", "engineering")
    c_keep = deterministic_concept_id("domain:topics", "backend")
    c_old = deterministic_concept_id("domain:topics", "server-side")
    c_leaf = deterministic_concept_id("domain:topics", "databases")
    c_rel = deterministic_concept_id("domain:topics", "reliability")
    c_exact = deterministic_concept_id("domain:topics", "backend-systems")
    c_obj_bug = resolve_kind_concept_id("dev:bug", table="object")
    c_obj_epic = resolve_kind_concept_id("dev:epic", table="object")
    assert c_obj_bug and c_obj_epic

    journal_events = [
        {
            "type": "ConceptSchemeUpserted",
            "id": scheme_id,
            "slug": "domain:topics",
            "role": "topic",
            "governance_mode": "open",
            "title": "Domain Topics",
            "description": "Engineering topics",
        },
        {
            "type": "ConceptCreated",
            "id": c_root,
            "scheme_id": scheme_id,
            "slug": "engineering",
            "pref_label": "Engineering",
            "alt_labels": ["Eng"],
            "definition": "Software engineering",
            "scope_note": "Root technical topic",
            "origin": "pack",
            "pack_id": "test-pack",
            "behavior": {"extractable": True},
        },
        {
            "type": "ConceptCreated",
            "id": c_keep,
            "scheme_id": scheme_id,
            "slug": "backend",
            "pref_label": "Backend",
            "alt_labels": ["API"],
            "origin": "runtime",
        },
        {
            "type": "ConceptCreated",
            "id": c_old,
            "scheme_id": scheme_id,
            "slug": "server-side",
            "pref_label": "Server Side",
            "alt_labels": ["Srv"],
            "origin": "runtime",
        },
        {
            "type": "ConceptCreated",
            "id": c_leaf,
            "scheme_id": scheme_id,
            "slug": "databases",
            "pref_label": "Databases",
            "origin": "runtime",
        },
        {
            "type": "ConceptCreated",
            "id": c_rel,
            "scheme_id": scheme_id,
            "slug": "reliability",
            "pref_label": "Reliability",
            "origin": "runtime",
        },
        {
            "type": "ConceptCreated",
            "id": c_exact,
            "scheme_id": scheme_id,
            "slug": "backend-systems",
            "pref_label": "Backend Systems",
            "origin": "runtime",
        },
        {
            "type": "ConceptUpdated",
            "id": c_keep,
            "definition": "Backend services and data layer",
        },
        {
            "type": "ConceptLinked",
            "src_id": c_old,
            "tgt_id": c_root,
            "rel_type": "BROADER",
        },
        {
            "type": "ConceptLinked",
            "src_id": c_leaf,
            "tgt_id": c_old,
            "rel_type": "BROADER",
        },
        {
            "type": "ConceptLinked",
            "src_id": c_old,
            "tgt_id": c_rel,
            "rel_type": "RELATED",
        },
        {
            "type": "ConceptLinked",
            "src_id": c_old,
            "tgt_id": c_exact,
            "rel_type": "EXACT_MATCH",
        },
        {
            "type": "PointAdded",
            "point": {
                "id": "pt-1",
                "content": "Postgres is the system of record",
                "pointKind": "statement",
                "status": "live",
                "createdAt": "2026-12-01T00:00:00Z",
            },
        },
        {
            "type": "ObjectRegistered",
            "id": "obj-1",
            "name": "Auth service",
            "objectKind": "dev:bug",
            "createdAt": "2026-12-01T00:00:00Z",
        },
        {
            "type": "EntityKindSet",
            "entity_label": "Object",
            "entity_id": "obj-1",
            "kind_concept_id": c_obj_epic,
        },
        {
            "type": "EntityTagged",
            "entity_label": "Point",
            "entity_id": "pt-1",
            "concept_id": c_old,
        },
        {
            "type": "EntityTagged",
            "entity_label": "Object",
            "entity_id": "obj-1",
            "concept_id": c_rel,
        },
        {
            "type": "EntityUntagged",
            "entity_label": "Object",
            "entity_id": "obj-1",
            "concept_id": c_rel,
        },
        # Merge c_old -> c_keep: repoints TAGGED, BROADER, RELATED, EXACT_MATCH and absorbs alt_labels.
        {
            "type": "ConceptSuperseded",
            "id": c_old,
            "merged_into": c_keep,
            "absorbed_alt_labels": ["Server Side", "Srv"],
        },
    ]

    try:
        for ev in journal_events:
            log.append(ev)
            proj.apply(ev)

        # 2a. Clean parity after live writes + ConceptSuperseded merge (incl. seeded shipped schemes).
        first = consistency.check_consistency(log_path, proj)
        assert first["ok"] is True, first
        assert first["skos_ok"] is True, first
        assert first["hash_match"] is True, first
        assert first["divergent_skos"] == []
        assert first["adopted"] is True
        baseline_hash = first["db_hash"]

        # 2b. Clean parity after recover_from_log (wipe + recover).
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        rec = consistency.recover_from_log(str(events_dir), proj)
        assert rec["recovered"] is True, rec
        after_recover = consistency.check_consistency(log_path, proj)
        assert after_recover["ok"] is True, after_recover
        assert after_recover["skos_ok"] is True
        assert after_recover["divergent_skos"] == []
        assert after_recover["db_hash"] == baseline_hash

        # 2c. Predecessor _PROJECTION_STATE_FORMAT (v6) sidecar auto-migrates cleanly to v7.
        sidecar = Path(consistency.projection_state_path(log_path))
        assert consistency._PROJECTION_STATE_FORMAT >= 7
        sidecar.write_text(
            json.dumps({
                "format_version": 6,
                "last_applied_seq": len(journal_events),
                "projection_hash_sha256": "0" * 64,
            }),
            encoding="utf-8",
        )
        migrated = consistency.check_consistency(log_path, proj)
        assert migrated["ok"] is True, migrated
        assert migrated["state_error"] is None
        assert migrated["state_superseded_format"] == 6
        assert migrated["state_recorded"] is True
        stored, err = consistency.read_projection_state(log_path)
        assert err is None and stored is not None
        assert stored["format_version"] == consistency._PROJECTION_STATE_FORMAT

        # 2d. Tampering a Concept moves db_hash & fails skos_ok / hash_match / ok.
        proj.g.query(
            "MATCH (c:Concept {id:$cid}) SET c.prefLabel = 'Corrupted'",
            params={"cid": c_keep},
        )
        tampered = consistency.check_consistency(log_path, proj)
        assert tampered["ok"] is False
        assert tampered["skos_ok"] is False
        assert tampered["hash_match"] is False
        assert tampered["divergence"] == "unrecorded-mutation"
        assert tampered["db_hash"] != baseline_hash
        assert any(
            d.get("kind") == "Concept" and d.get("id") == c_keep
            for d in tampered["divergent_skos"]
        ), tampered["divergent_skos"]

        # Restore prefLabel, then verify deleting TAGGED, BROADER, HAS_KIND, and a Concept
        # are each caught cleanly.
        proj.g.query(
            "MATCH (c:Concept {id:$cid}) SET c.prefLabel = 'Backend'",
            params={"cid": c_keep},
        )
        assert consistency.check_consistency(log_path, proj)["ok"] is True

        proj.g.query(
            "MATCH (p:Point {id:'pt-1'})-[r:TAGGED]->(c:Concept {id:$cid}) DELETE r",
            params={"cid": c_keep},
        )
        proj.g.query(
            "MATCH (a:Concept {id:$a})-[r:BROADER]->(b:Concept {id:$b}) DELETE r",
            params={"a": c_leaf, "b": c_keep},
        )
        proj.g.query(
            "MATCH (o:Object {id:'obj-1'})-[r:HAS_KIND]->(c:Concept {id:$cid}) DELETE r",
            params={"cid": c_obj_epic},
        )
        proj.g.query(
            "MATCH (c:Concept {id:$cid}) DETACH DELETE c",
            params={"cid": c_exact},
        )
        missing = consistency.check_consistency(log_path, proj)
        assert missing["ok"] is False
        assert missing["skos_ok"] is False
        assert missing["hash_match"] is False
        missing_keys = {d.get("key") or d.get("id") for d in missing["divergent_skos"]}
        assert f"TAGGED:Point:pt-1->Concept:{c_keep}" in missing_keys
        assert f"BROADER:Concept:{c_leaf}->Concept:{c_keep}" in missing_keys
        assert f"HAS_KIND:Object:obj-1->Concept:{c_obj_epic}" in missing_keys
        assert c_exact in missing_keys
    finally:
        proj.close()


def test_consistency_skos_fold_ordering_and_graph_duplicate_detection(tmp_path):
    """#16503 review findings: journal fold must match live write ordering
    (final Point kind, EntityMutated kind changes, Point.tags at event time)
    and duplicate/keyless graph SKOS rows must fail closed, not collapse."""
    from tortoise.concept_cache import DEFAULT_TOPIC_SCHEME_ID, DEFAULT_TOPIC_SCHEME_SLUG

    events_dir = tmp_path / "events"
    events_dir.mkdir()
    log_path = str(events_dir / "events.jsonl")
    log = EventLog(log_path)
    proj = _make_proj(tmp_path, "fold_order")

    c_kind_a = resolve_kind_concept_id("statement", table="point")
    c_kind_b = resolve_kind_concept_id("vision", table="point")
    c_obj_a = resolve_kind_concept_id("dev:bug", table="object")
    c_obj_b = resolve_kind_concept_id("dev:epic", table="object")
    assert c_kind_a and c_kind_b and c_obj_a and c_obj_b

    c_widget = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "widget")
    journal_events = [
        # Point kind set then revised: journal_points holds the FINAL kind (B).
        {
            "type": "PointAdded",
            "point": {
                "id": "pt-kind",
                "content": "Kind changes twice",
                "pointKind": "statement",
                "status": "live",
            },
        },
        {
            "type": "EntityKindSet",
            "entity_label": "Point",
            "entity_id": "pt-kind",
            "kind_concept_id": c_kind_a,
        },
        {
            "type": "PointRevised",
            "id": "pt-kind",
            "kind_concept_id": c_kind_b,
        },
        # Object registered with kind A, then EntityMutated revises to kind B.
        {
            "type": "ObjectRegistered",
            "id": "obj-mut",
            "name": "Mutable object",
            "objectKind": "dev:bug",
        },
        {
            "type": "EntityMutated",
            "label": "Object",
            "id": "obj-mut",
            "op": "revise",
            "state": {"kindConceptId": c_obj_b},
        },
        # Tag resolved against the concept state AT THE EVENT: Widget exists,
        # then is renamed to Gadget afterwards; the earlier TAGGED stays on it.
        {
            "type": "ConceptSchemeUpserted",
            "id": DEFAULT_TOPIC_SCHEME_ID,
            "slug": DEFAULT_TOPIC_SCHEME_SLUG,
            "role": "topic",
            "governance_mode": "open",
            "title": "Topics",
        },
        {
            "type": "ConceptCreated",
            "id": c_widget,
            "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
            "slug": "widget",
            "pref_label": "Widget",
            "origin": "runtime",
        },
        {
            "type": "PointAdded",
            "point": {
                "id": "pt-tag",
                "content": "Tagged while Widget was named Widget",
                "pointKind": "statement",
                "status": "live",
                "tags": ["Widget"],
            },
        },
        # Explicit empty tags on a re-emitted PointAdded snapshot CLEAR the edges.
        {
            "type": "PointAdded",
            "point": {
                "id": "pt-clear",
                "content": "Tag cleared on snapshot",
                "pointKind": "statement",
                "status": "live",
                "tags": ["Widget"],
            },
        },
        # Operator snapshots carry tags too (they are :Point nodes).
        {
            "type": "OperatorAdded",
            "point": {
                "id": "op-tag",
                "content": "Operator tagged",
                "pointKind": "statement",
                "status": "live",
                "isOperator": True,
                "tags": ["Widget"],
            },
        },
        {
            "type": "PointAdded",
            "point": {
                "id": "pt-clear",
                "content": "Tag cleared on snapshot",
                "pointKind": "statement",
                "status": "live",
                "tags": [],
            },
        },
        {
            "type": "ConceptUpdated",
            "id": c_widget,
            "pref_label": "Gadget",
        },
        # A raw-kind point whose graph lacks the derived kindConceptId/HAS_KIND
        # (pre-#15783 shape) must stay clean via the one-sided exclusion.
        {
            "type": "PointAdded",
            "point": {
                "id": "pt-legacy",
                "content": "Legacy kindless point",
                "pointKind": "statement",
                "status": "live",
            },
        },
    ]

    try:
        for ev in journal_events:
            log.append(ev)
            proj.apply(ev)

        clean = consistency.check_consistency(log_path, proj)
        assert clean["ok"] is True, clean
        assert clean["skos_ok"] is True, clean
        assert clean["divergent_skos"] == []
        assert proj.g.query(
            "MATCH (:Point {id:'pt-clear'})-[r:TAGGED]->(:Concept) RETURN count(r)"
        ).result_set[0][0] == 0
        assert proj.g.query(
            "MATCH (:Point {id:'op-tag'})-[r:TAGGED]->(:Concept {id:$cid}) RETURN count(r)",
            params={"cid": c_widget},
        ).result_set[0][0] == 1

        # Both replay engines must reproduce the SAME chronological resolution
        # (concept created after the tag -> deterministic placeholder, matching
        # live; concept renamed after the tag -> keeps the original Concept).
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild_all(str(events_dir), confirm_destructive=True)
        rebuilt = consistency.check_consistency(log_path, proj)
        assert rebuilt["ok"] is True, rebuilt
        assert rebuilt["skos_ok"] is True, rebuilt
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        assert consistency.recover_from_log(str(events_dir), proj)["recovered"] is True
        recovered = consistency.check_consistency(log_path, proj)
        assert recovered["ok"] is True, recovered
        assert recovered["skos_ok"] is True, recovered

        # Duplicate TAGGED edge must NOT collapse into a false PASS.
        proj.g.query(
            "MATCH (p:Point {id:'pt-tag'}), (c:Concept {id:$cid}) "
            "CREATE (p)-[:TAGGED {_dup:true}]->(c)",
            params={"cid": c_widget},
        )
        dup_edge = consistency.check_consistency(log_path, proj)
        assert dup_edge["ok"] is False
        assert dup_edge["skos_ok"] is False
        assert any(
            d.get("field") == "duplicate" and d.get("kind") == "edge"
            for d in dup_edge["divergent_skos"]
        ), dup_edge["divergent_skos"]
        proj.g.query("MATCH ()-[r:TAGGED {_dup:true}]->() DELETE r")

        # Duplicate Concept node at one id must fail closed too.
        proj.g.query(
            "MATCH (s:ConceptScheme {id:$sid}) "
            "CREATE (c:Concept {id:$cid, schemeId:$sid, slug:'widget', prefLabel:'Gadget', _dup:true})",
            params={"sid": DEFAULT_TOPIC_SCHEME_ID, "cid": c_widget},
        )
        dup_node = consistency.check_consistency(log_path, proj)
        assert dup_node["ok"] is False
        assert dup_node["skos_ok"] is False
        assert any(
            d.get("field") == "duplicate" and d.get("kind") == "Concept"
            for d in dup_node["divergent_skos"]
        ), dup_node["divergent_skos"]
        proj.g.query("MATCH (c:Concept {_dup:true}) DETACH DELETE c")

        # Keyless Concept node must fail closed, not be silently skipped.
        proj.g.query("CREATE (c:Concept {prefLabel:'Keyless'})")
        keyless = consistency.check_consistency(log_path, proj)
        assert keyless["ok"] is False
        assert keyless["skos_ok"] is False
        assert any(
            d.get("field") == "keyless" and d.get("kind") == "Concept"
            for d in keyless["divergent_skos"]
        ), keyless["divergent_skos"]
        proj.g.query("MATCH (c:Concept {prefLabel:'Keyless'}) DETACH DELETE c")

        # Pre-#15783 legacy point: no stored kindConceptId and no HAS_KIND edge.
        proj.g.query(
            "MATCH (p:Point {id:'pt-legacy'})-[r:HAS_KIND]->(:Concept) DELETE r"
        )
        proj.g.query(
            "MATCH (p:Point {id:'pt-legacy'}) REMOVE p.kindConceptId"
        )
        sidecar = Path(consistency.projection_state_path(log_path))
        if sidecar.exists():
            sidecar.unlink()
        legacy = consistency.check_consistency(log_path, proj)
        assert legacy["ok"] is True, legacy
        assert legacy["skos_ok"] is True, legacy
    finally:
        proj.close()


def test_consistency_skos_chronological_retype_reupsert_url_source_and_supersede_order(tmp_path):
    """Regression coverage for P1-1..P1-4 and P2-1 in ``_fold_journal_skos``:
    - EntityMutated(op='revise') retyping Object, Subject, Event, and Source (kind + genre);
    - Entity re-upsert last-non-null-wins and EntityKindSet -> PointRevised ordering;
    - URL-only SourceCreated + EntityTagged + HAS_KIND/HAS_GENRE parity & tamper detection;
    - ConceptSuperseded <-> ConceptUpdated(alt_labels=...) chronological ordering;
    - PointRevised(tags='') clearing TAGGED edges.
    Verified on both live ``apply()`` and post-``recover_from_log()``.
    """
    events_dir = tmp_path / "events"
    events_dir.mkdir()
    log_path = str(events_dir / "events.jsonl")
    log = EventLog(log_path)
    proj = _make_proj(tmp_path, "chronological")

    scheme_id = deterministic_scheme_id("domain:review")
    c_old_a = deterministic_concept_id("domain:review", "old-a")
    c_tgt_a = deterministic_concept_id("domain:review", "tgt-a")
    c_old_b = deterministic_concept_id("domain:review", "old-b")
    c_tgt_b = deterministic_concept_id("domain:review", "tgt-b")

    c_pt_decision = resolve_kind_concept_id("decision", table="point", fallback_to_other=False)
    c_pt_hypothesis = resolve_kind_concept_id("hypothesis", table="point", fallback_to_other=False)
    c_obj_epic = resolve_kind_concept_id("dev:epic", table="object", fallback_to_other=False)
    c_sub_team = resolve_kind_concept_id("team", table="subject", fallback_to_other=False)
    c_ev_meeting = resolve_kind_concept_id("meeting", table="event", fallback_to_other=False)
    c_src_gh_pr = resolve_kind_concept_id("github_pr", table="source", fallback_to_other=False)
    c_doc_brief = resolve_kind_concept_id("brief", table="document", fallback_to_other=False)
    c_doc_spec = resolve_kind_concept_id("spec", table="document", fallback_to_other=False)
    assert all((
        c_pt_decision, c_pt_hypothesis, c_obj_epic, c_sub_team,
        c_ev_meeting, c_src_gh_pr, c_doc_brief, c_doc_spec,
    ))

    url_only = "https://example.test/url-only-source"
    url_only_sid = deterministic_source_id(url_only)

    journal_events = [
        # Schemes & concepts for P1-4 (both orders of ConceptSuperseded vs ConceptUpdated).
        {
            "type": "ConceptSchemeUpserted",
            "id": scheme_id,
            "slug": "domain:review",
            "role": "topic",
            "governance_mode": "open",
            "title": "Review Topics",
        },
        {
            "type": "ConceptCreated",
            "id": c_old_a,
            "scheme_id": scheme_id,
            "slug": "old-a",
            "pref_label": "Old A",
            "origin": "runtime",
        },
        {
            "type": "ConceptCreated",
            "id": c_tgt_a,
            "scheme_id": scheme_id,
            "slug": "tgt-a",
            "pref_label": "Target A",
            "alt_labels": ["InitA"],
            "origin": "runtime",
        },
        {
            "type": "ConceptSuperseded",
            "id": c_old_a,
            "merged_into": c_tgt_a,
            "absorbed_alt_labels": ["AbsorbedA"],
        },
        {
            "type": "ConceptUpdated",
            "id": c_tgt_a,
            "alt_labels": ["SecOnly"],
        },
        {
            "type": "ConceptCreated",
            "id": c_old_b,
            "scheme_id": scheme_id,
            "slug": "old-b",
            "pref_label": "Old B",
            "origin": "runtime",
        },
        {
            "type": "ConceptCreated",
            "id": c_tgt_b,
            "scheme_id": scheme_id,
            "slug": "tgt-b",
            "pref_label": "Target B",
            "alt_labels": ["InitB"],
            "origin": "runtime",
        },
        {
            "type": "ConceptUpdated",
            "id": c_tgt_b,
            "alt_labels": ["PreB"],
        },
        {
            "type": "ConceptSuperseded",
            "id": c_old_b,
            "merged_into": c_tgt_b,
            "absorbed_alt_labels": ["AbsorbedB"],
        },
        # P1-1: EntityMutated(op="revise") retype across Object, Subject, Event, Source.
        {
            "type": "ObjectRegistered",
            "id": "obj-mut",
            "name": "Mutated Object",
            "objectKind": "dev:bug",
            "createdAt": "2026-12-01T00:00:00Z",
        },
        {
            "type": "EntityMutated",
            "op": "revise",
            "label": "Object",
            "id": "obj-mut",
            "state": {"objectKind": "dev:epic"},
        },
        {
            "type": "SubjectAdded",
            "id": "sub-mut",
            "name": "Mutated Subject",
            "subject_kind": "person",
            "createdAt": "2026-12-01T00:00:00Z",
        },
        {
            "type": "EntityMutated",
            "op": "revise",
            "label": "Subject",
            "id": "sub-mut",
            "state": {"subjectKind": "team"},
        },
        {
            "type": "EventRecorded",
            "event": {
                "eventId": "ev-mut",
                "eventKind": "decision",
                "subject": "",
                "object": "",
                "startedAt": "2026-12-01T00:00:00Z",
            },
        },
        {
            "type": "EntityMutated",
            "op": "revise",
            "label": "Event",
            "id": "ev-mut",
            "state": {"eventKind": "meeting"},
        },
        {
            "type": "SourceCreated",
            "id": "src-mut",
            "url": "https://example.test/mut-src",
            "sourceKind": "document",
            "documentKind": "spec",
            "ingestedAt": "2026-12-01T00:00:00Z",
        },
        {
            "type": "EntityMutated",
            "op": "revise",
            "label": "Source",
            "id": "src-mut",
            "state": {"sourceKind": "github_pr", "documentKind": "brief"},
        },
        # P1-2: Entity re-upserts (last non-null wins, omitted kind preserves) +
        # EntityKindSet followed by PointRevised.
        {
            "type": "ObjectRegistered",
            "id": "obj-reup",
            "name": "Reup Object",
            "object_kind": "dev:bug",
            "createdAt": "2026-12-01T00:00:00Z",
        },
        {
            "type": "ObjectRegistered",
            "id": "obj-reup",
            "name": "Reup Object",
            "object_kind": "dev:epic",
            "createdAt": "2026-12-01T00:00:00Z",
        },
        {
            "type": "ObjectRegistered",
            "id": "obj-reup",
            "name": "Reup Object",
            "createdAt": "2026-12-01T00:00:00Z",
        },
        {
            "type": "SubjectAdded",
            "id": "sub-reup",
            "name": "Reup Subject",
            "subject_kind": "person",
            "createdAt": "2026-12-01T00:00:00Z",
        },
        {
            "type": "SubjectAdded",
            "id": "sub-reup",
            "name": "Reup Subject",
            "subject_kind": "team",
            "createdAt": "2026-12-01T00:00:00Z",
        },
        {
            "type": "SubjectAdded",
            "id": "sub-reup",
            "name": "Reup Subject",
            "createdAt": "2026-12-01T00:00:00Z",
        },
        {
            "type": "EventRecorded",
            "event": {
                "eventId": "ev-reup",
                "eventKind": "decision",
                "subject": "",
                "object": "",
                "startedAt": "2026-12-01T00:00:00Z",
            },
        },
        {
            "type": "EventRecorded",
            "event": {
                "eventId": "ev-reup",
                "eventKind": "meeting",
                "subject": "",
                "object": "",
                "startedAt": "2026-12-01T00:00:00Z",
            },
        },
        {
            "type": "PointAdded",
            "point": {
                "id": "pt-explicit-rev",
                "content": "Initial statement",
                "pointKind": "statement",
                "status": "live",
                "createdAt": "2026-12-01T00:00:00Z",
            },
        },
        {
            "type": "EntityKindSet",
            "entity_label": "Point",
            "entity_id": "pt-explicit-rev",
            "kind_concept_id": c_pt_decision,
        },
        {
            "type": "PointRevised",
            "id": "pt-explicit-rev",
            "pointKind": "hypothesis",
            "kindConceptId": c_pt_hypothesis,
        },
        {
            "type": "PointAdded",
            "point": {
                "id": "pt-raw-rev",
                "content": "Raw kind statement",
                "pointKind": "statement",
                "status": "live",
                "createdAt": "2026-12-01T00:00:00Z",
            },
        },
        {
            "type": "EntityKindSet",
            "entity_label": "Point",
            "entity_id": "pt-raw-rev",
            "pointKind": "decision",
        },
        {
            "type": "PointRevised",
            "id": "pt-raw-rev",
            "pointKind": "hypothesis",
        },
        # P1-3: URL-only SourceCreated (no "id") + EntityTagged + HAS_KIND/HAS_GENRE.
        {
            "type": "SourceCreated",
            "url": url_only,
            "sourceKind": "document",
            "documentKind": "spec",
            "ingestedAt": "2026-12-01T00:00:00Z",
        },
        {
            "type": "EntityTagged",
            "entity_label": "Source",
            "entity_id": url_only_sid,
            "concept_id": c_tgt_a,
        },
        # P2-1: PointRevised with falsy empty-string tags="" clears TAGGED edges.
        {
            "type": "PointAdded",
            "point": {
                "id": "pt-tags-empty-str",
                "content": "Tagged point cleared with empty string",
                "pointKind": "statement",
                "tags": ["alpha", "beta"],
                "status": "live",
                "createdAt": "2026-12-01T00:00:00Z",
            },
        },
        {
            "type": "PointRevised",
            "id": "pt-tags-empty-str",
            "tags": "",
        },
    ]

    try:
        for ev in journal_events:
            log.append(ev)
            proj.apply(ev)

        # Verify expected live graph SKOS state before checking consistency.
        tgt_a_alts = proj.g.query(
            "MATCH (c:Concept {id:$cid}) RETURN c.altLabels",
            params={"cid": c_tgt_a},
        ).result_set[0][0]
        assert tgt_a_alts == ["SecOnly"]
        tgt_b_alts = proj.g.query(
            "MATCH (c:Concept {id:$cid}) RETURN c.altLabels",
            params={"cid": c_tgt_b},
        ).result_set[0][0]
        assert tgt_b_alts == ["PreB", "AbsorbedB"]
        pt_tag_count = proj.g.query(
            "MATCH (p:Point {id:'pt-tags-empty-str'})-[r:TAGGED]->(:Concept) RETURN count(r)"
        ).result_set[0][0]
        assert pt_tag_count == 0
        # Verify final HAS_KIND / HAS_GENRE edges landed on the retyped/re-upserted Concepts.
        for label, eid, expected_kcid in (
            ("Object", "obj-mut", c_obj_epic),
            ("Subject", "sub-mut", c_sub_team),
            ("Event", "ev-mut", c_ev_meeting),
            ("Source", "src-mut", c_src_gh_pr),
            ("Object", "obj-reup", c_obj_epic),
            ("Subject", "sub-reup", c_sub_team),
            ("Event", "ev-reup", c_ev_meeting),
            ("Point", "pt-explicit-rev", c_pt_hypothesis),
            ("Point", "pt-raw-rev", c_pt_hypothesis),
        ):
            rows = proj.g.query(
                f"MATCH (e:{label} {{id:$eid}})-[:HAS_KIND]->(c:Concept) RETURN c.id",
                params={"eid": eid},
            ).result_set
            assert [r[0] for r in rows] == [expected_kcid], (label, eid, rows)
        src_mut_genres = proj.g.query(
            "MATCH (s:Source {id:'src-mut'})-[:HAS_GENRE]->(c:Concept) RETURN c.id"
        ).result_set
        assert [r[0] for r in src_mut_genres] == [c_doc_brief]

        # 1. Clean parity after live apply().
        live_res = consistency.check_consistency(log_path, proj)
        assert live_res["ok"] is True, live_res
        assert live_res["skos_ok"] is True, live_res
        assert live_res["hash_match"] is True, live_res
        assert live_res["divergent_skos"] == []
        baseline_hash = live_res["db_hash"]

        # 2. Clean parity after wipe + recover_from_log().
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        rec = consistency.recover_from_log(str(events_dir), proj)
        assert rec["recovered"] is True, rec
        after_rec = consistency.check_consistency(log_path, proj)
        assert after_rec["ok"] is True, after_rec
        assert after_rec["skos_ok"] is True, after_rec
        assert after_rec["divergent_skos"] == []
        assert after_rec["db_hash"] == baseline_hash

        # 3. Verify URL-only Source HAS_GENRE & TAGGED edges are actively enforced.
        proj.g.query(
            "MATCH (s:Source {id:$sid})-[r:TAGGED|HAS_GENRE]->(:Concept) DELETE r",
            params={"sid": url_only_sid},
        )
        tampered = consistency.check_consistency(log_path, proj)
        assert tampered["ok"] is False
        assert tampered["skos_ok"] is False
        missing_keys = {d.get("key") for d in tampered["divergent_skos"]}
        assert f"TAGGED:Source:{url_only_sid}->Concept:{c_tgt_a}" in missing_keys
        assert f"HAS_GENRE:Source:{url_only_sid}->Concept:{c_doc_spec}" in missing_keys
    finally:
        proj.close()


def test_consistency_skos_forward_link_absorbed_alias_scheme_and_invalid_edge(tmp_path):
    """#16503 review R3: forward ConceptLinked parity, ConceptSuperseded absorbed
    alias hints, scheme-as-concept exclusion, and invalid-shape edge fail-closed."""
    from tortoise.concept_cache import DEFAULT_TOPIC_SCHEME_ID, DEFAULT_TOPIC_SCHEME_SLUG
    from tortoise.record_reconcile import ReconciliationUnavailable

    events_dir = tmp_path / "events"
    events_dir.mkdir()
    log_path = str(events_dir / "events.jsonl")
    log = EventLog(log_path)
    proj = _make_proj(tmp_path, "r3")

    scheme_id = deterministic_scheme_id("custom:r3")
    child = deterministic_concept_id("custom:r3", "child")
    parent = deterministic_concept_id("custom:r3", "parent")
    old = deterministic_concept_id("custom:r3", "old")
    target = deterministic_concept_id("custom:r3", "target")
    topic_placeholder = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "topics")

    events = [
        {
            "type": "ConceptSchemeUpserted",
            "id": scheme_id,
            "slug": "custom:r3",
            "role": "topic",
            "governance_mode": "open",
            "title": "R3",
        },
        {
            "type": "ConceptSchemeUpserted",
            "id": DEFAULT_TOPIC_SCHEME_ID,
            "slug": DEFAULT_TOPIC_SCHEME_SLUG,
            "role": "topic",
            "governance_mode": "open",
            "title": "Topics",
        },
        # Forward reference: the link precedes both ConceptCreated events.
        {
            "type": "ConceptLinked",
            "src_id": child,
            "tgt_id": parent,
            "rel_type": "BROADER",
        },
        {
            "type": "ConceptCreated",
            "id": child,
            "scheme_id": scheme_id,
            "slug": "child",
            "pref_label": "Child",
            "origin": "runtime",
        },
        {
            "type": "ConceptCreated",
            "id": parent,
            "scheme_id": scheme_id,
            "slug": "parent",
            "pref_label": "Parent",
            "origin": "runtime",
        },
        {
            "type": "ConceptCreated",
            "id": old,
            "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
            "slug": "old",
            "pref_label": "Old",
            "origin": "runtime",
        },
        {
            "type": "ConceptCreated",
            "id": target,
            "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
            "slug": "target",
            "pref_label": "Target",
            "origin": "runtime",
        },
        {
            "type": "ConceptSuperseded",
            "id": old,
            "merged_into": target,
            "absorbed_alt_labels": ["Old Alias"],
        },
        {
            "type": "PointAdded",
            "point": {
                "id": "p-alias",
                "content": "Tagged by absorbed alias",
                "pointKind": "statement",
                "status": "live",
                "tags": ["Old Alias"],
            },
        },
        {
            "type": "PointAdded",
            "point": {
                "id": "p-scheme",
                "content": "Tag equals scheme title",
                "pointKind": "statement",
                "status": "live",
                "tags": ["Topics"],
            },
        },
    ]
    try:
        for ev in events:
            log.append(ev)
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        _rec = consistency.recover_from_log(str(events_dir), proj)
        assert _rec["recovered"] is True, _rec
        rec = consistency.check_consistency(log_path, proj)
        assert rec["ok"] is True, rec
        assert rec["skos_ok"] is True, rec
        assert proj.g.query(
            "MATCH (:Point {id:'p-alias'})-[r:TAGGED]->(:Concept {id:$cid}) RETURN count(r)",
            params={"cid": target},
        ).result_set == [[1]]
        assert proj.g.query(
            "MATCH (:Point {id:'p-scheme'})-[r:TAGGED]->(:Concept {id:$cid}) RETURN count(r)",
            params={"cid": topic_placeholder},
        ).result_set == [[1]]
        # Rebuild resolves the same hints (absorbed alias + scheme exclusion).
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild_all(str(events_dir), confirm_destructive=True)
        rebuilt = consistency.check_consistency(log_path, proj)
        assert rebuilt["ok"] is True, rebuilt
        assert rebuilt["skos_ok"] is True, rebuilt

        # An extra edge whose (source label, relation) shape is invalid for the
        # SKOS contract must fail closed, not be skipped.
        proj.g.query(
            "MATCH (c:Concept {id:$a}) CREATE (c)-[:TAGGED {_bad:true}]->(c)",
            params={"a": target},
        )
        try:
            rr.scan_cache_skos_edges(proj.g)
        except ReconciliationUnavailable:
            pass
        else:
            raise AssertionError("invalid-shape SKOS edge was silently ignored")
    finally:
        proj.close()


def test_consistency_skos_idless_core_create_and_placeholder_supersede_parity(tmp_path):
    """#16580 review: replay/consistency parity for id-less deterministic
    `origin: core` creates and for a ConceptLinked whose endpoint is already
    materialised at its seq (a tag placeholder superseded before the
    placeholder's own ConceptCreated re-emits).

    Both rules decide deferral from VOCABULARY PRESENCE at the link's seq:
    an id-less `origin: core` create materialises the derived deterministic id
    (so a link naming it is deferred and folded, not dropped), and a link whose
    endpoints are both present folds ONCE chronologically (so a supersede
    between the link and a later create repoints it instead of leaving a stale
    edge on the superseded concept)."""
    from tortoise.concept_cache import DEFAULT_TOPIC_SCHEME_ID, DEFAULT_TOPIC_SCHEME_SLUG

    events_dir = tmp_path / "events"
    events_dir.mkdir()
    log_path = str(events_dir / "events.jsonl")
    log = EventLog(log_path)
    proj = _make_proj(tmp_path, "r3b")

    scheme_id = deterministic_scheme_id("custom:r3b")
    child = deterministic_concept_id("custom:r3b", "child")
    parent = deterministic_concept_id("custom:r3b", "parent")
    placeholder = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "stale-tag")
    survivor = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "fresh-tag")

    events = [
        {
            "type": "ConceptSchemeUpserted",
            "id": scheme_id,
            "slug": "custom:r3b",
            "role": "topic",
            "governance_mode": "open",
            "title": "R3b",
        },
        {
            "type": "ConceptSchemeUpserted",
            "id": DEFAULT_TOPIC_SCHEME_ID,
            "slug": DEFAULT_TOPIC_SCHEME_SLUG,
            "role": "topic",
            "governance_mode": "open",
            "title": "Topics",
        },
        # Forward reference: the link precedes the id-less creates it names.
        {
            "type": "ConceptLinked",
            "src_id": child,
            "tgt_id": parent,
            "rel_type": "BROADER",
        },
        # An id-less `origin: core` create materialises the derived deterministic id.
        {
            "type": "ConceptCreated",
            "scheme_id": scheme_id,
            "scheme_slug": "custom:r3b",
            "slug": "child",
            "pref_label": "Child",
            "origin": "core",
        },
        {
            "type": "ConceptCreated",
            "scheme_id": scheme_id,
            "scheme_slug": "custom:r3b",
            "slug": "parent",
            "pref_label": "Parent",
            "origin": "core",
        },
        {
            "type": "ConceptCreated",
            "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
            "scheme_slug": DEFAULT_TOPIC_SCHEME_SLUG,
            "slug": "fresh-tag",
            "pref_label": "Fresh Tag",
            "origin": "core",
        },
        # A tag mints the deterministic placeholder.
        {
            "type": "PointAdded",
            "point": {
                "id": "p-tag",
                "content": "Tagged",
                "pointKind": "statement",
                "status": "live",
                "tags": ["stale-tag"],
            },
        },
        # Both endpoints of this link are present at its seq (placeholder +
        # child): it must fold ONCE, chronologically.
        {
            "type": "ConceptLinked",
            "src_id": placeholder,
            "tgt_id": child,
            "rel_type": "RELATED",
        },
        {
            "type": "ConceptSuperseded",
            "id": placeholder,
            "merged_into": survivor,
        },
    ]
    try:
        for ev in events:
            log.append(ev)
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        _rec = consistency.recover_from_log(str(events_dir), proj)
        assert _rec["recovered"] is True, _rec
        rec = consistency.check_consistency(log_path, proj)
        assert rec["ok"] is True, rec
        assert rec["skos_ok"] is True, rec
        # The id-less creates took their derived ids and the forward link folded.
        assert proj.g.query(
            "MATCH (:Concept {id:$a})-[:BROADER]->(:Concept {id:$b}) RETURN count(*)",
            params={"a": child, "b": parent},
        ).result_set == [[1]]
        # The superseded placeholder's link was repointed to the survivor and
        # NOT re-created afterwards (no stale edge on the superseded concept).
        assert proj.g.query(
            "MATCH (:Concept {id:$a})-[:RELATED]->(:Concept {id:$b}) RETURN count(*)",
            params={"a": placeholder, "b": child},
        ).result_set == [[0]]
        assert proj.g.query(
            "MATCH (:Concept {id:$a})-[:RELATED]->(:Concept {id:$b}) RETURN count(*)",
            params={"a": survivor, "b": child},
        ).result_set == [[1]]
        # Both rebuild engines reach the same SKOS view.
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild_all(str(events_dir), confirm_destructive=True)
        rebuilt_all = consistency.check_consistency(log_path, proj)
        assert rebuilt_all["ok"] is True, rebuilt_all
        assert rebuilt_all["skos_ok"] is True, rebuilt_all
        assert proj.g.query(
            "MATCH (:Concept {id:$a})-[:BROADER]->(:Concept {id:$b}) RETURN count(*)",
            params={"a": child, "b": parent},
        ).result_set == [[1]]
        assert proj.g.query(
            "MATCH (:Concept {id:$a})-[:RELATED]->(:Concept {id:$b}) RETURN count(*)",
            params={"a": survivor, "b": child},
        ).result_set == [[1]]
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild(log, confirm_destructive=True)
        rebuilt_log = consistency.check_consistency(log_path, proj)
        assert rebuilt_log["ok"] is True, rebuilt_log
        assert rebuilt_log["skos_ok"] is True, rebuilt_log
        assert proj.g.query(
            "MATCH (:Concept {id:$a})-[:BROADER]->(:Concept {id:$b}) RETURN count(*)",
            params={"a": child, "b": parent},
        ).result_set == [[1]]
        assert proj.g.query(
            "MATCH (:Concept {id:$a})-[:RELATED]->(:Concept {id:$b}) RETURN count(*)",
            params={"a": survivor, "b": child},
        ).result_set == [[1]]
    finally:
        proj.close()


def test_consistency_skos_supersede_before_later_creation_stays_live(tmp_path):
    """#16580 re-review: a ConceptSuperseded that precedes its Concept's own
    creation (or tag-minted placeholder) is a no-op in journal order; the later
    creation wins and the concept stays ``live`` in every replay engine."""
    from tortoise.concept_cache import DEFAULT_TOPIC_SCHEME_ID, DEFAULT_TOPIC_SCHEME_SLUG

    events_dir = tmp_path / "events"
    events_dir.mkdir()
    log_path = str(events_dir / "events.jsonl")
    log = EventLog(log_path)
    proj = _make_proj(tmp_path, "sup-before-create")

    scheme_id = deterministic_scheme_id("custom:sbc")
    placeholder = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "stale-tag")
    survivor = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "fresh-tag")
    events = [
        {
            "type": "ConceptSchemeUpserted",
            "id": scheme_id,
            "slug": "custom:sbc",
            "role": "topic",
            "governance_mode": "open",
            "title": "SBC",
        },
        {
            "type": "ConceptSchemeUpserted",
            "id": DEFAULT_TOPIC_SCHEME_ID,
            "slug": DEFAULT_TOPIC_SCHEME_SLUG,
            "role": "topic",
            "governance_mode": "open",
            "title": "Topics",
        },
        {
            "type": "ConceptSuperseded",
            "id": placeholder,
            "merged_into": survivor,
        },
        {
            "type": "ConceptCreated",
            "id": survivor,
            "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
            "scheme_slug": DEFAULT_TOPIC_SCHEME_SLUG,
            "slug": "fresh-tag",
            "pref_label": "Fresh Tag",
            "origin": "core",
        },
        {
            "type": "PointAdded",
            "point": {
                "id": "p-tag",
                "content": "Tagged later",
                "pointKind": "statement",
                "status": "live",
                "tags": ["stale-tag"],
            },
        },
    ]

    def _assert_live_placeholder(label: str) -> None:
        row = proj.g.query(
            "MATCH (c:Concept {id:$cid}) RETURN c.status, c.supersededBy",
            params={"cid": placeholder},
        ).result_set
        assert row and row[0][0] == "live", (label, row)
        assert proj.g.query(
            "MATCH (:Point {id:'p-tag'})-[r:TAGGED]->(:Concept {id:$cid}) RETURN count(r)",
            params={"cid": placeholder},
        ).result_set == [[1]], label
        verdict = consistency.check_consistency(log_path, proj)
        assert verdict["ok"] is True, (label, verdict)
        assert verdict["skos_ok"] is True, (label, verdict)

    try:
        for ev in events:
            log.append(ev)
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        rec = consistency.recover_from_log(str(events_dir), proj)
        assert rec["recovered"] is True, rec
        _assert_live_placeholder("recover_from_log")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild_all(str(events_dir), confirm_destructive=True)
        _assert_live_placeholder("rebuild_all")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild(log, confirm_destructive=True)
        _assert_live_placeholder("rebuild")
    finally:
        proj.close()


def test_consistency_skos_tag_untag_deferral_preserves_journal_order(tmp_path):
    """#16580 re-review: deferring a tag/untag whose Concept is created later
    must not reorder it against later inline events for the same entity."""

    events_dir = tmp_path / "events"
    events_dir.mkdir()
    log_path = str(events_dir / "events.jsonl")
    log = EventLog(log_path)
    proj = _make_proj(tmp_path, "tag-order")

    scheme_id = deterministic_scheme_id("custom:tagorder")
    c1 = deterministic_concept_id("custom:tagorder", "one")
    c2 = deterministic_concept_id("custom:tagorder", "two")
    events = [
        {
            "type": "ConceptSchemeUpserted",
            "id": scheme_id,
            "slug": "custom:tagorder",
            "role": "topic",
            "governance_mode": "open",
            "title": "TagOrder",
        },
        {"type": "PointAdded", "point": {
            "id": "p1", "content": "one", "pointKind": "statement", "status": "live",
        }},
        {"type": "PointAdded", "point": {
            "id": "p2", "content": "two", "pointKind": "statement", "status": "live",
        }},
        {
            "type": "EntityTagged", "entity_label": "Point", "entity_id": "p1",
            "concept_id": c1,
        },
        {
            "type": "EntityUntagged", "entity_label": "Point", "entity_id": "p1",
            "concept_id": c1,
        },
        {
            "type": "EntityTagged", "entity_label": "Point", "entity_id": "p2",
            "concept_id": c2,
        },
        {
            "type": "EntityUntagged", "entity_label": "Point", "entity_id": "p2",
            "concept_id": c2,
        },
        {
            "type": "ConceptCreated", "id": c1, "scheme_id": scheme_id,
            "slug": "one", "pref_label": "One", "origin": "runtime",
        },
        {
            "type": "ConceptCreated", "id": c2, "scheme_id": scheme_id,
            "slug": "two", "pref_label": "Two", "origin": "runtime",
        },
        {
            "type": "EntityTagged", "entity_label": "Point", "entity_id": "p2",
            "concept_id": c2,
        },
    ]

    def _assert_parity(label: str) -> None:
        assert proj.g.query(
            "MATCH (:Point {id:'p1'})-[r:TAGGED]->(:Concept {id:$cid}) RETURN count(r)",
            params={"cid": c1},
        ).result_set == [[0]], label
        assert proj.g.query(
            "MATCH (:Point {id:'p2'})-[r:TAGGED]->(:Concept {id:$cid}) RETURN count(r)",
            params={"cid": c2},
        ).result_set == [[1]], label
        verdict = consistency.check_consistency(log_path, proj)
        assert verdict["ok"] is True, (label, verdict)
        assert verdict["skos_ok"] is True, (label, verdict)

    try:
        for ev in events:
            log.append(ev)
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        rec = consistency.recover_from_log(str(events_dir), proj)
        assert rec["recovered"] is True, rec
        _assert_parity("recover_from_log")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild_all(str(events_dir), confirm_destructive=True)
        _assert_parity("rebuild_all")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild(log, confirm_destructive=True)
        _assert_parity("rebuild")
    finally:
        proj.close()


def test_consistency_skos_reconciled_placeholder_retag_resolves_to_target(tmp_path):
    """#16580 re-review: an ``EntityTagged`` that reconciles a speculative tag
    placeholder to the alias target must remove that placeholder from the
    replay hint vocabulary too, so a LATER point snapshot re-tagging the same
    label resolves to the target in every engine (not back to the deleted
    placeholder)."""
    from tortoise.concept_cache import DEFAULT_TOPIC_SCHEME_ID, DEFAULT_TOPIC_SCHEME_SLUG

    old_c = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "old")
    target = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "target")
    placeholder = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "old alias")

    events_dir = tmp_path / "events"
    events_dir.mkdir()
    log_path = str(events_dir / "events.jsonl")
    log = EventLog(log_path)
    events = [
        {"type": "ConceptSchemeUpserted", "id": DEFAULT_TOPIC_SCHEME_ID,
         "slug": DEFAULT_TOPIC_SCHEME_SLUG, "role": "topic",
         "governance_mode": "open", "title": "Topics"},
        {"type": "ConceptCreated", "id": old_c, "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
         "scheme_slug": DEFAULT_TOPIC_SCHEME_SLUG, "slug": "old", "pref_label": "Old",
         "origin": "runtime", "status": "live"},
        {"type": "ConceptCreated", "id": target, "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
         "scheme_slug": DEFAULT_TOPIC_SCHEME_SLUG, "slug": "target", "pref_label": "Target",
         "origin": "runtime", "status": "live"},
        {"type": "PointAdded", "point": {
            "id": "p1", "content": "x", "pointKind": "statement",
            "status": "live", "tags": ["Old Alias"]}},
        {"type": "ConceptSuperseded", "id": old_c, "merged_into": target,
         "absorbed_alt_labels": ["Old Alias"]},
        {"type": "EntityTagged", "entity_label": "Point", "entity_id": "p1",
         "concept_id": target, "tag_labels": ["Old Alias"]},
        {"type": "PointAdded", "point": {
            "id": "p2", "content": "y", "pointKind": "statement",
            "status": "live", "tags": ["Old Alias"]}},
    ]
    proj = _make_proj(tmp_path, "rec_placeholder")
    try:
        for ev in events:
            log.append(ev)
        for eng in ("recover", "rebuild_all", "rebuild"):
            proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
            if eng == "recover":
                consistency.recover_from_log(str(events_dir), proj)
            elif eng == "rebuild_all":
                proj.rebuild_all(str(events_dir), confirm_destructive=True)
            else:
                proj.rebuild(log, confirm_destructive=True)
            rec = consistency.check_consistency(log_path, proj)
            assert rec["ok"] is True, (eng, rec)
            assert rec["skos_ok"] is True, (eng, rec)
            assert proj.g.query(
                "MATCH (:Point {id:'p2'})-[:TAGGED]->(:Concept {id:$cid}) RETURN count(*)",
                params={"cid": target},
            ).result_set == [[1]], eng
            assert proj.g.query(
                "MATCH (:Concept {id:$cid}) RETURN count(*)",
                params={"cid": placeholder},
            ).result_set == [[0]], eng
    finally:
        proj.close()


def test_consistency_skos_entity_tagged_hint_does_not_backdate_concept_presence(tmp_path):
    """#16580 re-review: an EntityTagged hint never creates a Concept, so it
    must not make an earlier ConceptSuperseded look like it had a live target
    (the ConceptCreated that orders later keeps the Concept live)."""
    events_dir = tmp_path / "events"
    events_dir.mkdir()
    log_path = str(events_dir / "events.jsonl")
    log = EventLog(log_path)
    proj = _make_proj(tmp_path, "etag-hint")

    scheme_id = deterministic_scheme_id("custom:etag")
    cid = deterministic_concept_id("custom:etag", "foo")
    survivor = deterministic_concept_id("custom:etag", "bar")
    events = [
        {
            "type": "ConceptSchemeUpserted", "id": scheme_id,
            "slug": "custom:etag", "role": "topic",
            "governance_mode": "open", "title": "ETag",
        },
        {"type": "PointAdded", "point": {
            "id": "p1", "content": "one", "pointKind": "statement", "status": "live",
        }},
        {
            "type": "EntityTagged", "entity_label": "Point", "entity_id": "p1",
            "concept_id": cid, "tag_labels": ["foo"],
        },
        {
            "type": "ConceptSuperseded", "id": cid, "merged_into": survivor,
        },
        {
            "type": "ConceptCreated", "id": cid, "scheme_id": scheme_id,
            "slug": "foo", "pref_label": "Foo", "origin": "runtime",
        },
        {
            "type": "ConceptCreated", "id": survivor, "scheme_id": scheme_id,
            "slug": "bar", "pref_label": "Bar", "origin": "runtime",
        },
    ]

    def _assert_parity(label: str) -> None:
        row = proj.g.query(
            "MATCH (c:Concept {id:$cid}) RETURN c.status",
            params={"cid": cid},
        ).result_set
        assert row and row[0][0] == "live", (label, row)
        verdict = consistency.check_consistency(log_path, proj)
        assert verdict["ok"] is True, (label, verdict)
        assert verdict["skos_ok"] is True, (label, verdict)

    try:
        for ev in events:
            log.append(ev)
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        rec = consistency.recover_from_log(str(events_dir), proj)
        assert rec["recovered"] is True, rec
        _assert_parity("recover_from_log")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild_all(str(events_dir), confirm_destructive=True)
        _assert_parity("rebuild_all")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild(log, confirm_destructive=True)
        _assert_parity("rebuild")
    finally:
        proj.close()


def test_consistency_skos_untag_before_later_snapshot_tag_keeps_later_edge(tmp_path):
    """#16580 re-review: an EntityUntagged before the Concept exists is a no-op
    and must not delete a Point snapshot tag applied later in the journal."""
    from tortoise.concept_cache import DEFAULT_TOPIC_SCHEME_ID, DEFAULT_TOPIC_SCHEME_SLUG

    events_dir = tmp_path / "events"
    events_dir.mkdir()
    log_path = str(events_dir / "events.jsonl")
    log = EventLog(log_path)
    proj = _make_proj(tmp_path, "untag-before-snapshot")

    cid = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "foo")
    events = [
        {
            "type": "ConceptSchemeUpserted", "id": DEFAULT_TOPIC_SCHEME_ID,
            "slug": DEFAULT_TOPIC_SCHEME_SLUG, "role": "topic",
            "governance_mode": "open", "title": "Topics",
        },
        {"type": "PointAdded", "point": {
            "id": "p1", "content": "one", "pointKind": "statement", "status": "live",
        }},
        {
            "type": "EntityUntagged", "entity_label": "Point", "entity_id": "p1",
            "concept_id": cid,
        },
        {
            "type": "ConceptCreated", "id": cid, "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
            "slug": "foo", "pref_label": "Foo", "origin": "runtime",
        },
        {
            "type": "PointRevised", "point": {
                "id": "p1", "content": "one", "pointKind": "statement",
                "status": "live", "tags": ["foo"],
            },
        },
    ]

    def _assert_parity(label: str) -> None:
        assert proj.g.query(
            "MATCH (:Point {id:'p1'})-[r:TAGGED]->(:Concept {id:$cid}) RETURN count(r)",
            params={"cid": cid},
        ).result_set == [[1]], label
        verdict = consistency.check_consistency(log_path, proj)
        assert verdict["ok"] is True, (label, verdict)
        assert verdict["skos_ok"] is True, (label, verdict)

    try:
        for ev in events:
            log.append(ev)
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        rec = consistency.recover_from_log(str(events_dir), proj)
        assert rec["recovered"] is True, rec
        _assert_parity("recover_from_log")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild_all(str(events_dir), confirm_destructive=True)
        _assert_parity("rebuild_all")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild(log, confirm_destructive=True)
        _assert_parity("rebuild")
    finally:
        proj.close()


def test_consistency_skos_hint_placeholder_kept_while_another_holder_survives(tmp_path):
    """#16580 re-review round 3: hint-vocabulary placeholder reconciliation
    must honour the fold's full orphan predicate — another entity still
    TAGGED to the placeholder keeps it alive in every engine."""
    from tortoise.concept_cache import DEFAULT_TOPIC_SCHEME_ID, DEFAULT_TOPIC_SCHEME_SLUG

    events_dir = tmp_path / "events"
    events_dir.mkdir()
    log_path = str(events_dir / "events.jsonl")
    log = EventLog(log_path)
    proj = _make_proj(tmp_path, "placeholder-holders")

    det_cid = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "stale-tag")
    target = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "target-co")
    events = [
        {"type": "ConceptSchemeUpserted", "id": DEFAULT_TOPIC_SCHEME_ID,
         "slug": DEFAULT_TOPIC_SCHEME_SLUG, "role": "topic",
         "governance_mode": "open", "title": "Topics"},
        {"type": "PointAdded", "point": {
            "id": "p1", "content": "a", "pointKind": "statement",
            "status": "live", "tags": ["stale-tag"]}},
        {"type": "PointAdded", "point": {
            "id": "p2", "content": "b", "pointKind": "statement",
            "status": "live", "tags": ["stale-tag"]}},
        {"type": "ConceptCreated", "id": target, "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
         "scheme_slug": DEFAULT_TOPIC_SCHEME_SLUG, "slug": "target-co",
         "pref_label": "Stale-Tag", "origin": "runtime", "status": "live"},
        {"type": "EntityTagged", "entity_label": "Point", "entity_id": "p1",
         "concept_id": target, "tag_labels": ["stale-tag"]},
        {"type": "PointAdded", "point": {
            "id": "p3", "content": "c", "pointKind": "statement",
            "status": "live", "tags": ["stale-tag"]}},
    ]

    def _assert_parity(label: str) -> None:
        assert proj.g.query(
            "MATCH (:Point {id:'p3'})-[r:TAGGED]->(:Concept {id:$cid}) RETURN count(r)",
            params={"cid": det_cid},
        ).result_set == [[1]], label
        assert proj.g.query(
            "MATCH (:Concept {id:$cid}) RETURN count(*)",
            params={"cid": det_cid},
        ).result_set == [[1]], label
        verdict = consistency.check_consistency(log_path, proj)
        assert verdict["ok"] is True, (label, verdict)
        assert verdict["skos_ok"] is True, (label, verdict)

    try:
        for ev in events:
            log.append(ev)
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        rec = consistency.recover_from_log(str(events_dir), proj)
        assert rec["recovered"] is True, rec
        _assert_parity("recover_from_log")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild_all(str(events_dir), confirm_destructive=True)
        _assert_parity("rebuild_all")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild(log, confirm_destructive=True)
        _assert_parity("rebuild")
    finally:
        proj.close()


def test_consistency_skos_forward_tag_deferred_past_later_point_snapshot(tmp_path):
    """#16580 re-review round 8: a later Point snapshot's stated tags supersede
    an earlier deferred EntityTagged whose Concept is created later, so all
    replay engines match the live graph (only the snapshot's tag survives)."""
    from tortoise.concept_cache import DEFAULT_TOPIC_SCHEME_ID, DEFAULT_TOPIC_SCHEME_SLUG

    events_dir = tmp_path / "events"
    events_dir.mkdir()
    log_path = str(events_dir / "events.jsonl")
    log = EventLog(log_path)
    proj = _make_proj(tmp_path, "forward-tag")

    det_cid = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "foo")
    later = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "later-concept")
    events = [
        {"type": "ConceptSchemeUpserted", "id": DEFAULT_TOPIC_SCHEME_ID,
         "slug": DEFAULT_TOPIC_SCHEME_SLUG, "role": "topic",
         "governance_mode": "open", "title": "Topics"},
        {"type": "PointAdded", "point": {
            "id": "p1", "content": "a", "pointKind": "statement",
            "status": "live", "tags": ["foo"]}},
        {"type": "EntityTagged", "entity_label": "Point", "entity_id": "p1",
         "concept_id": later},
        {"type": "PointRevised", "point": {
            "id": "p1", "content": "a", "pointKind": "statement",
            "status": "live", "tags": ["foo"]}},
        {"type": "ConceptCreated", "id": later, "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
         "scheme_slug": DEFAULT_TOPIC_SCHEME_SLUG, "slug": "later-concept",
         "pref_label": "Later", "origin": "runtime", "status": "live"},
    ]

    def _assert_parity(label: str) -> None:
        assert proj.g.query(
            "MATCH (:Point {id:'p1'})-[r:TAGGED]->(:Concept {id:$cid}) RETURN count(r)",
            params={"cid": det_cid},
        ).result_set == [[1]], label
        assert proj.g.query(
            "MATCH (:Point {id:'p1'})-[r:TAGGED]->(:Concept {id:$cid}) RETURN count(r)",
            params={"cid": later},
        ).result_set == [[0]], label
        verdict = consistency.check_consistency(log_path, proj)
        assert verdict["ok"] is True, (label, verdict)
        assert verdict["skos_ok"] is True, (label, verdict)

    try:
        for ev in events:
            log.append(ev)
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        rec = consistency.recover_from_log(str(events_dir), proj)
        assert rec["recovered"] is True, rec
        _assert_parity("recover_from_log")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild_all(str(events_dir), confirm_destructive=True)
        _assert_parity("rebuild_all")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild(log, confirm_destructive=True)
        _assert_parity("rebuild")
    finally:
        proj.close()


def test_consistency_skos_supersede_before_later_same_id_create_keeps_later_live(tmp_path):
    """#16580 re-review round 4: a tag-minted placeholder superseded before a
    later ConceptCreated with the same id must end `live` in rebuild_all too
    (journal order: the later create wins), while the supersede repoint still
    lands on the edges that existed at its seq."""
    from tortoise.concept_cache import DEFAULT_TOPIC_SCHEME_ID, DEFAULT_TOPIC_SCHEME_SLUG

    events_dir = tmp_path / "events"
    events_dir.mkdir()
    log_path = str(events_dir / "events.jsonl")
    log = EventLog(log_path)
    proj = _make_proj(tmp_path, "sup-before-same-create")

    det = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "stale-tag")
    target = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "fresh-tag")
    events = [
        {"type": "ConceptSchemeUpserted", "id": DEFAULT_TOPIC_SCHEME_ID,
         "slug": DEFAULT_TOPIC_SCHEME_SLUG, "role": "topic",
         "governance_mode": "open", "title": "Topics"},
        {"type": "ConceptCreated", "id": target, "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
         "scheme_slug": DEFAULT_TOPIC_SCHEME_SLUG, "slug": "fresh-tag",
         "pref_label": "Fresh", "origin": "runtime", "status": "live"},
        {"type": "PointAdded", "point": {
            "id": "p1", "content": "a", "pointKind": "statement",
            "status": "live", "tags": ["stale-tag"]}},
        {"type": "ConceptSuperseded", "id": det, "merged_into": target},
        {"type": "ConceptCreated", "id": det, "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
         "scheme_slug": DEFAULT_TOPIC_SCHEME_SLUG, "slug": "stale-tag",
         "pref_label": "Stale", "origin": "runtime", "status": "live"},
    ]

    def _assert_parity(label: str) -> None:
        row = proj.g.query(
            "MATCH (c:Concept {id:$cid}) RETURN c.status",
            params={"cid": det},
        ).result_set
        assert row and row[0][0] == "live", (label, row)
        assert proj.g.query(
            "MATCH (:Point {id:'p1'})-[:TAGGED]->(:Concept {id:$cid}) RETURN count(*)",
            params={"cid": target},
        ).result_set == [[1]], label
        verdict = consistency.check_consistency(log_path, proj)
        assert verdict["ok"] is True, (label, verdict)
        assert verdict["skos_ok"] is True, (label, verdict)

    try:
        for ev in events:
            log.append(ev)
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        rec = consistency.recover_from_log(str(events_dir), proj)
        assert rec["recovered"] is True, rec
        _assert_parity("recover_from_log")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild_all(str(events_dir), confirm_destructive=True)
        _assert_parity("rebuild_all")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild(log, confirm_destructive=True)
        _assert_parity("rebuild")
    finally:
        proj.close()


def test_consistency_skos_reconcile_keeps_superseded_placeholder(tmp_path):
    """#16580 re-review round 4: speculative-placeholder reconciliation must
    not delete a placeholder that is already superseded — hints, reference fold
    and graph fold share the same orphan predicate."""
    from tortoise.concept_cache import DEFAULT_TOPIC_SCHEME_ID, DEFAULT_TOPIC_SCHEME_SLUG

    events_dir = tmp_path / "events"
    events_dir.mkdir()
    log_path = str(events_dir / "events.jsonl")
    log = EventLog(log_path)
    proj = _make_proj(tmp_path, "skip-superseded-placeholder")

    det = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "stale-tag")
    target = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "target-fg")
    events = [
        {"type": "ConceptSchemeUpserted", "id": DEFAULT_TOPIC_SCHEME_ID,
         "slug": DEFAULT_TOPIC_SCHEME_SLUG, "role": "topic",
         "governance_mode": "open", "title": "Topics"},
        {"type": "ConceptCreated", "id": target, "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
         "scheme_slug": DEFAULT_TOPIC_SCHEME_SLUG, "slug": "target-fg",
         "pref_label": "Target", "origin": "runtime", "status": "live"},
        {"type": "PointAdded", "point": {
            "id": "p1", "content": "a", "pointKind": "statement",
            "status": "live", "tags": ["stale-tag"]}},
        {"type": "ConceptSuperseded", "id": det, "merged_into": target},
        {"type": "EntityTagged", "entity_label": "Point", "entity_id": "p1",
         "concept_id": target, "tag_labels": ["stale-tag"]},
        {"type": "PointAdded", "point": {
            "id": "p2", "content": "b", "pointKind": "statement",
            "status": "live", "tags": ["stale-tag"]}},
    ]

    def _assert_parity(label: str) -> None:
        row = proj.g.query(
            "MATCH (c:Concept {id:$cid}) RETURN c.status",
            params={"cid": det},
        ).result_set
        assert row and row[0][0] == "superseded", (label, row)
        assert proj.g.query(
            "MATCH (:Point {id:'p2'})-[:TAGGED]->(:Concept {id:$cid}) RETURN count(*)",
            params={"cid": target},
        ).result_set == [[1]], label
        verdict = consistency.check_consistency(log_path, proj)
        assert verdict["ok"] is True, (label, verdict)
        assert verdict["skos_ok"] is True, (label, verdict)

    try:
        for ev in events:
            log.append(ev)
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        rec = consistency.recover_from_log(str(events_dir), proj)
        assert rec["recovered"] is True, rec
        _assert_parity("recover_from_log")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild_all(str(events_dir), confirm_destructive=True)
        _assert_parity("rebuild_all")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild(log, confirm_destructive=True)
        _assert_parity("rebuild")
    finally:
        proj.close()


def test_consistency_skos_superseded_placeholder_survives_later_tag_restatement(tmp_path):
    """#16580 re-review round 5: a later Point snapshot restating a tag after
    its placeholder was superseded resolves the at-or-before hint in
    rebuild_all's pass 2, so the superseded placeholder is still materialised
    and all engines agree with check_consistency."""
    from tortoise.concept_cache import DEFAULT_TOPIC_SCHEME_ID, DEFAULT_TOPIC_SCHEME_SLUG

    events_dir = tmp_path / "events"
    events_dir.mkdir()
    log_path = str(events_dir / "events.jsonl")
    log = EventLog(log_path)
    proj = _make_proj(tmp_path, "superseded-placeholder-restated")

    det = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "stale-tag")
    target = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "fresh-tag")
    events = [
        {"type": "ConceptSchemeUpserted", "id": DEFAULT_TOPIC_SCHEME_ID,
         "slug": DEFAULT_TOPIC_SCHEME_SLUG, "role": "topic",
         "governance_mode": "open", "title": "Topics"},
        {"type": "ConceptCreated", "id": target, "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
         "scheme_slug": DEFAULT_TOPIC_SCHEME_SLUG, "slug": "fresh-tag",
         "pref_label": "Fresh", "origin": "runtime", "status": "live"},
        {"type": "PointAdded", "point": {
            "id": "p1", "content": "a", "pointKind": "statement",
            "status": "live", "tags": ["stale-tag"]}},
        {"type": "ConceptSuperseded", "id": det, "merged_into": target},
        {"type": "PointRevised", "point": {
            "id": "p1", "content": "a", "pointKind": "statement",
            "status": "live", "tags": ["stale-tag"]}},
    ]

    def _assert_parity(label: str) -> None:
        row = proj.g.query(
            "MATCH (c:Concept {id:$cid}) RETURN c.status, c.supersededBy",
            params={"cid": det},
        ).result_set
        assert row and row[0][0] == "superseded", (label, row)
        assert row[0][1] == target, (label, row)
        verdict = consistency.check_consistency(log_path, proj)
        assert verdict["ok"] is True, (label, verdict)
        assert verdict["skos_ok"] is True, (label, verdict)

    try:
        for ev in events:
            log.append(ev)
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        rec = consistency.recover_from_log(str(events_dir), proj)
        assert rec["recovered"] is True, rec
        _assert_parity("recover_from_log")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild_all(str(events_dir), confirm_destructive=True)
        _assert_parity("rebuild_all")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild(log, confirm_destructive=True)
        _assert_parity("rebuild")
    finally:
        proj.close()


def test_consistency_skos_malformed_tag_records_drop_not_crash_or_false_green(tmp_path):
    """#16580 re-review round 6: malformed SKOS edge envelopes (unhashable
    entity_id/entity_label) must drop like any malformed record — never raise
    TypeError in the deferral key after the wipe, and recover_from_log must
    count them under malformed_skipped instead of applied."""
    from tortoise.concept_cache import DEFAULT_TOPIC_SCHEME_ID, DEFAULT_TOPIC_SCHEME_SLUG

    events_dir = tmp_path / "events"
    events_dir.mkdir()
    log_path = str(events_dir / "events.jsonl")
    log = EventLog(log_path)
    proj = _make_proj(tmp_path, "malformed-skos-edge")

    cid = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "real")
    events = [
        {"type": "ConceptSchemeUpserted", "id": DEFAULT_TOPIC_SCHEME_ID,
         "slug": DEFAULT_TOPIC_SCHEME_SLUG, "role": "topic",
         "governance_mode": "open", "title": "Topics"},
        {"type": "ConceptCreated", "id": cid, "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
         "scheme_slug": DEFAULT_TOPIC_SCHEME_SLUG, "slug": "real",
         "pref_label": "Real", "origin": "runtime", "status": "live"},
        {"type": "PointAdded", "point": {
            "id": "p1", "content": "a", "pointKind": "statement", "status": "live"}},
        # Defer the tag on an absent Concept, then a malformed untag for the
        # same pending entity: it is deferred without folding validation.
        {"type": "EntityTagged", "entity_label": "Point",
         "entity_id": "p1", "concept_id": "missing-concept"},
        {"type": "EntityUntagged", "entity_label": "Point",
         "entity_id": "p1", "concept_id": {"bad": 2}},
        {"type": "EntityTagged", "entity_label": "Point",
         "entity_id": {"bad": 1}, "concept_id": cid},
        {"type": "EntityUntagged", "entity_label": ["bad"],
         "entity_id": "p1", "concept_id": cid},
    ]

    try:
        for ev in events:
            log.append(ev)
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        rec = consistency.recover_from_log(str(events_dir), proj)
        assert rec["recovered"] is True, rec
        assert rec.get("malformed_skipped") == 3, rec
        assert proj.g.query(
            "MATCH (:Point {id:'p1'}) RETURN count(*)"
        ).result_set == [[1]]
        verdict = consistency.check_consistency(log_path, proj)
        assert verdict["ok"] is True, verdict

        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild_all(str(events_dir), confirm_destructive=True)
        assert proj.g.query(
            "MATCH (:Point {id:'p1'}) RETURN count(*)"
        ).result_set == [[1]]
        assert consistency.check_consistency(log_path, proj)["ok"] is True

        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild(log, confirm_destructive=True)
        assert proj.g.query(
            "MATCH (:Point {id:'p1'}) RETURN count(*)"
        ).result_set == [[1]]
        assert consistency.check_consistency(log_path, proj)["ok"] is True
    finally:
        proj.close()


def test_consistency_skos_malformed_supersede_id_drops_not_crashes(tmp_path):
    """#16580 re-review round 8: a malformed ConceptSuperseded with an
    unhashable id must drop cleanly in rebuild_all's supersede-miss sweep
    instead of raising TypeError after the wipe."""
    events_dir = tmp_path / "events"
    events_dir.mkdir()
    log_path = str(events_dir / "events.jsonl")
    log = EventLog(log_path)
    proj = _make_proj(tmp_path, "malformed-supersede-id")

    events = [
        {"type": "PointAdded", "point": {
            "id": "p1", "content": "a", "pointKind": "statement", "status": "live"}},
        {"type": "ConceptSuperseded", "id": {"bad": 1},
         "merged_into": "whatever"},
    ]
    try:
        for ev in events:
            log.append(ev)
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        rec = consistency.recover_from_log(str(events_dir), proj)
        assert rec["recovered"] is True, rec
        assert consistency.check_consistency(log_path, proj)["ok"] is True
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild_all(str(events_dir), confirm_destructive=True)
        assert proj.g.query(
            "MATCH (:Point {id:'p1'}) RETURN count(*)"
        ).result_set == [[1]]
        assert consistency.check_consistency(log_path, proj)["ok"] is True
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild(log, confirm_destructive=True)
        assert proj.g.query(
            "MATCH (:Point {id:'p1'}) RETURN count(*)"
        ).result_set == [[1]]
        assert consistency.check_consistency(log_path, proj)["ok"] is True
    finally:
        proj.close()


def test_consistency_skos_deferred_entity_tag_applies_before_snapshot_clear(tmp_path):
    """#16580 re-review round 8: an EntityTagged whose entity is created later
    applies before that Point snapshot's tag state, so a later empty-tags
    snapshot clears it in every engine (no deferred tag resurrection)."""
    from tortoise.concept_cache import DEFAULT_TOPIC_SCHEME_ID, DEFAULT_TOPIC_SCHEME_SLUG

    events_dir = tmp_path / "events"
    events_dir.mkdir()
    log_path = str(events_dir / "events.jsonl")
    log = EventLog(log_path)
    proj = _make_proj(tmp_path, "deferred-tag-before-snapshot-clear")

    cid = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "known")
    events = [
        {"type": "ConceptSchemeUpserted", "id": DEFAULT_TOPIC_SCHEME_ID,
         "slug": DEFAULT_TOPIC_SCHEME_SLUG, "role": "topic",
         "governance_mode": "open", "title": "Topics"},
        {"type": "ConceptCreated", "id": cid, "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
         "scheme_slug": DEFAULT_TOPIC_SCHEME_SLUG, "slug": "known",
         "pref_label": "Known", "origin": "runtime", "status": "live"},
        {"type": "EntityTagged", "entity_label": "Point", "entity_id": "p1",
         "concept_id": cid},
        {"type": "PointAdded", "point": {
            "id": "p1", "content": "a", "pointKind": "statement",
            "status": "live", "tags": []}},
    ]

    def _assert_parity(label: str) -> None:
        assert proj.g.query(
            "MATCH (:Point {id:'p1'})-[r:TAGGED]->(:Concept) RETURN count(r)"
        ).result_set == [[0]], label
        verdict = consistency.check_consistency(log_path, proj)
        assert verdict["ok"] is True, (label, verdict)
        assert verdict["skos_ok"] is True, (label, verdict)

    try:
        for ev in events:
            log.append(ev)
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        rec = consistency.recover_from_log(str(events_dir), proj)
        assert rec["recovered"] is True, rec
        _assert_parity("recover_from_log")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild_all(str(events_dir), confirm_destructive=True)
        _assert_parity("rebuild_all")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild(log, confirm_destructive=True)
        _assert_parity("rebuild")
    finally:
        proj.close()


def test_consistency_skos_replaced_snapshot_tag_keeps_placeholder_concept(tmp_path):
    """#16580 re-review round 9: each Point tag snapshot mints its Concept in
    rebuild_all too (no Concept GC), so a tag later replaced or cleared leaves
    its placeholder Concept present like live/recover/rebuild(log)."""
    from tortoise.concept_cache import DEFAULT_TOPIC_SCHEME_ID, DEFAULT_TOPIC_SCHEME_SLUG

    events_dir = tmp_path / "events"
    events_dir.mkdir()
    log_path = str(events_dir / "events.jsonl")
    log = EventLog(log_path)
    proj = _make_proj(tmp_path, "replaced-snapshot-tag")

    foo = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "foo")
    bar = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "bar")
    baz = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "baz")
    events = [
        {"type": "ConceptSchemeUpserted", "id": DEFAULT_TOPIC_SCHEME_ID,
         "slug": DEFAULT_TOPIC_SCHEME_SLUG, "role": "topic",
         "governance_mode": "open", "title": "Topics"},
        {"type": "PointAdded", "point": {
            "id": "p1", "content": "a", "pointKind": "statement",
            "status": "live", "tags": ["foo"]}},
        {"type": "PointRevised", "point": {
            "id": "p1", "content": "a", "pointKind": "statement",
            "status": "live", "tags": ["bar"]}},
        {"type": "PointAdded", "point": {
            "id": "p2", "content": "b", "pointKind": "statement",
            "status": "live", "tags": ["baz"]}},
        {"type": "PointRevised", "point": {
            "id": "p2", "content": "b", "pointKind": "statement",
            "status": "live", "tags": []}},
    ]

    def _assert_parity(label: str) -> None:
        for cid in (foo, bar, baz):
            assert proj.g.query(
                "MATCH (:Concept {id:$cid}) RETURN count(*)",
                params={"cid": cid},
            ).result_set == [[1]], (label, cid)
        assert proj.g.query(
            "MATCH (:Point {id:'p1'})-[r:TAGGED]->(:Concept {id:$cid}) RETURN count(r)",
            params={"cid": bar},
        ).result_set == [[1]], label
        assert proj.g.query(
            "MATCH (:Point {id:'p2'})-[r:TAGGED]->(:Concept) RETURN count(r)"
        ).result_set == [[0]], label
        verdict = consistency.check_consistency(log_path, proj)
        assert verdict["ok"] is True, (label, verdict)
        assert verdict["skos_ok"] is True, (label, verdict)

    try:
        for ev in events:
            log.append(ev)
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        rec = consistency.recover_from_log(str(events_dir), proj)
        assert rec["recovered"] is True, rec
        _assert_parity("recover_from_log")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild_all(str(events_dir), confirm_destructive=True)
        _assert_parity("rebuild_all")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild(log, confirm_destructive=True)
        _assert_parity("rebuild")
    finally:
        proj.close()


def test_consistency_skos_snapshot_clear_drops_deferred_forward_tag(tmp_path):
    """#16580 re-review round 9: a later Point snapshot clear supersedes an
    earlier deferred EntityTagged whose Concept is created after the clear, in
    every engine (matching live apply), so check_consistency is clean."""
    from tortoise.concept_cache import DEFAULT_TOPIC_SCHEME_ID, DEFAULT_TOPIC_SCHEME_SLUG

    events_dir = tmp_path / "events"
    events_dir.mkdir()
    log_path = str(events_dir / "events.jsonl")
    log = EventLog(log_path)
    proj = _make_proj(tmp_path, "clear-drops-forward-tag")

    later = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "later-ge")
    events = [
        {"type": "ConceptSchemeUpserted", "id": DEFAULT_TOPIC_SCHEME_ID,
         "slug": DEFAULT_TOPIC_SCHEME_SLUG, "role": "topic",
         "governance_mode": "open", "title": "Topics"},
        {"type": "PointAdded", "point": {
            "id": "p1", "content": "a", "pointKind": "statement",
            "status": "live", "tags": []}},
        {"type": "EntityTagged", "entity_label": "Point", "entity_id": "p1",
         "concept_id": later},
        {"type": "PointRevised", "point": {
            "id": "p1", "content": "a", "pointKind": "statement",
            "status": "live", "tags": []}},
        {"type": "ConceptCreated", "id": later, "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
         "scheme_slug": DEFAULT_TOPIC_SCHEME_SLUG, "slug": "later-ge",
         "pref_label": "Later", "origin": "runtime", "status": "live"},
    ]

    def _assert_parity(label: str) -> None:
        assert proj.g.query(
            "MATCH (:Point {id:'p1'})-[r:TAGGED]->(:Concept) RETURN count(r)"
        ).result_set == [[0]], label
        verdict = consistency.check_consistency(log_path, proj)
        assert verdict["ok"] is True, (label, verdict)
        assert verdict["skos_ok"] is True, (label, verdict)

    try:
        for ev in events:
            log.append(ev)
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        rec = consistency.recover_from_log(str(events_dir), proj)
        assert rec["recovered"] is True, rec
        _assert_parity("recover_from_log")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild_all(str(events_dir), confirm_destructive=True)
        _assert_parity("rebuild_all")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild(log, confirm_destructive=True)
        _assert_parity("rebuild")
    finally:
        proj.close()


def test_consistency_skos_entity_tagged_reconciles_between_snapshots(tmp_path):
    """#16580 re-review round 10: a placeholder minted by an earlier Point tag
    snapshot is present when an EntityTagged between snapshots reconciles it
    away, so rebuild_all deletes it like the other engines."""
    from tortoise.concept_cache import DEFAULT_TOPIC_SCHEME_ID, DEFAULT_TOPIC_SCHEME_SLUG

    events_dir = tmp_path / "events"
    events_dir.mkdir()
    log_path = str(events_dir / "events.jsonl")
    log = EventLog(log_path)
    proj = _make_proj(tmp_path, "reconcile-between-snapshots")

    foo = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "foo")
    bar = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "bar")
    other = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "other")
    events = [
        {"type": "ConceptSchemeUpserted", "id": DEFAULT_TOPIC_SCHEME_ID,
         "slug": DEFAULT_TOPIC_SCHEME_SLUG, "role": "topic",
         "governance_mode": "open", "title": "Topics"},
        {"type": "PointAdded", "point": {
            "id": "p1", "content": "a", "pointKind": "statement",
            "status": "live", "tags": ["foo"]}},
        {"type": "ConceptCreated", "id": other, "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
         "scheme_slug": DEFAULT_TOPIC_SCHEME_SLUG, "slug": "other",
         "pref_label": "Other", "origin": "runtime", "status": "live"},
        {"type": "EntityTagged", "entity_label": "Point", "entity_id": "p1",
         "concept_id": other, "tag_labels": ["foo"]},
        {"type": "PointRevised", "point": {
            "id": "p1", "content": "a", "pointKind": "statement",
            "status": "live", "tags": ["bar"]}},
    ]

    def _assert_parity(label: str) -> None:
        assert proj.g.query(
            "MATCH (:Concept {id:$cid}) RETURN count(*)",
            params={"cid": foo},
        ).result_set == [[0]], label
        assert proj.g.query(
            "MATCH (:Point {id:'p1'})-[:TAGGED]->(:Concept {id:$cid}) RETURN count(*)",
            params={"cid": bar},
        ).result_set == [[1]], label
        verdict = consistency.check_consistency(log_path, proj)
        assert verdict["ok"] is True, (label, verdict)
        assert verdict["skos_ok"] is True, (label, verdict)

    try:
        for ev in events:
            log.append(ev)
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        rec = consistency.recover_from_log(str(events_dir), proj)
        assert rec["recovered"] is True, rec
        _assert_parity("recover_from_log")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild_all(str(events_dir), confirm_destructive=True)
        _assert_parity("rebuild_all")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild(log, confirm_destructive=True)
        _assert_parity("rebuild")
    finally:
        proj.close()


def test_consistency_skos_deleted_point_snapshot_tag_keeps_placeholder_concept(tmp_path):
    """#16580 re-review round 10: deleting a Point does not garbage-collect the
    Concept its snapshot tag minted (OD-4); every engine and the reference fold
    keep the placeholder Concept."""
    from tortoise.concept_cache import DEFAULT_TOPIC_SCHEME_ID, DEFAULT_TOPIC_SCHEME_SLUG

    events_dir = tmp_path / "events"
    events_dir.mkdir()
    log_path = str(events_dir / "events.jsonl")
    log = EventLog(log_path)
    proj = _make_proj(tmp_path, "deleted-point-tag-concept")

    foo = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "foo")
    events = [
        {"type": "ConceptSchemeUpserted", "id": DEFAULT_TOPIC_SCHEME_ID,
         "slug": DEFAULT_TOPIC_SCHEME_SLUG, "role": "topic",
         "governance_mode": "open", "title": "Topics"},
        {"type": "PointAdded", "point": {
            "id": "p1", "content": "a", "pointKind": "statement",
            "status": "live", "tags": ["foo"]}},
        {"type": "EntityMutated", "op": "delete", "id": "p1", "label": "Point"},
    ]

    def _assert_parity(label: str) -> None:
        assert proj.g.query(
            "MATCH (c:Concept {id:$cid}) RETURN count(*)",
            params={"cid": foo},
        ).result_set == [[1]], label
        assert proj.g.query(
            "MATCH (:Point {id:'p1'}) RETURN count(*)"
        ).result_set == [[0]], label
        verdict = consistency.check_consistency(log_path, proj)
        assert verdict["ok"] is True, (label, verdict)
        assert verdict["skos_ok"] is True, (label, verdict)

    try:
        for ev in events:
            log.append(ev)
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        rec = consistency.recover_from_log(str(events_dir), proj)
        assert rec["recovered"] is True, rec
        _assert_parity("recover_from_log")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild_all(str(events_dir), confirm_destructive=True)
        _assert_parity("rebuild_all")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild(log, confirm_destructive=True)
        _assert_parity("rebuild")
    finally:
        proj.close()


def test_consistency_skos_deleted_point_predelete_tag_reconciles_placeholder(tmp_path):
    """#16580 re-review round 11: an EntityTagged before a Point delete still
    reconciles an earlier snapshot placeholder away, in the fold and
    rebuild_all as well as live/recover/rebuild(log)."""
    from tortoise.concept_cache import DEFAULT_TOPIC_SCHEME_ID, DEFAULT_TOPIC_SCHEME_SLUG

    events_dir = tmp_path / "events"
    events_dir.mkdir()
    log_path = str(events_dir / "events.jsonl")
    log = EventLog(log_path)
    proj = _make_proj(tmp_path, "deleted-point-predelete-reconcile")

    foo = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "foo")
    other = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "other")
    events = [
        {"type": "ConceptSchemeUpserted", "id": DEFAULT_TOPIC_SCHEME_ID,
         "slug": DEFAULT_TOPIC_SCHEME_SLUG, "role": "topic",
         "governance_mode": "open", "title": "Topics"},
        {"type": "PointAdded", "point": {
            "id": "p1", "content": "a", "pointKind": "statement",
            "status": "live", "tags": ["foo"]}},
        {"type": "ConceptCreated", "id": other, "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
         "scheme_slug": DEFAULT_TOPIC_SCHEME_SLUG, "slug": "other",
         "pref_label": "Other", "origin": "runtime", "status": "live"},
        {"type": "EntityTagged", "entity_label": "Point", "entity_id": "p1",
         "concept_id": other, "tag_labels": ["foo"]},
        {"type": "EntityMutated", "op": "delete", "id": "p1", "label": "Point"},
    ]

    def _assert_parity(label: str) -> None:
        assert proj.g.query(
            "MATCH (c:Concept {id:$cid}) RETURN count(*)",
            params={"cid": foo},
        ).result_set == [[0]], label
        verdict = consistency.check_consistency(log_path, proj)
        assert verdict["ok"] is True, (label, verdict.get("divergent_skos"), verdict.get("divergence"), verdict.get("hash_match"))
        assert verdict["skos_ok"] is True, (label, verdict)

    try:
        for ev in events:
            log.append(ev)
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        rec = consistency.recover_from_log(str(events_dir), proj)
        assert rec["recovered"] is True, rec
        _assert_parity("recover_from_log")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild_all(str(events_dir), confirm_destructive=True)
        _assert_parity("rebuild_all")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild(log, confirm_destructive=True)
        _assert_parity("rebuild")
    finally:
        proj.close()


def test_consistency_skos_entity_tagged_keeps_holderless_placeholder(tmp_path):
    """#16580 re-review round 11: an EntityTagged whose entity has no TAGGED
    edge to the placeholder must not delete that placeholder (the graph fold
    only deletes along the entity's own TAGGED edge)."""
    from tortoise.concept_cache import DEFAULT_TOPIC_SCHEME_ID, DEFAULT_TOPIC_SCHEME_SLUG

    events_dir = tmp_path / "events"
    events_dir.mkdir()
    log_path = str(events_dir / "events.jsonl")
    log = EventLog(log_path)
    proj = _make_proj(tmp_path, "holderless-placeholder")

    foo = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "foo")
    other = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "other")
    events = [
        {"type": "ConceptSchemeUpserted", "id": DEFAULT_TOPIC_SCHEME_ID,
         "slug": DEFAULT_TOPIC_SCHEME_SLUG, "role": "topic",
         "governance_mode": "open", "title": "Topics"},
        {"type": "PointAdded", "point": {
            "id": "p1", "content": "a", "pointKind": "statement",
            "status": "live", "tags": ["foo"]}},
        {"type": "ConceptCreated", "id": other, "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
         "scheme_slug": DEFAULT_TOPIC_SCHEME_SLUG, "slug": "other",
         "pref_label": "Other", "origin": "runtime", "status": "live"},
        {"type": "PointAdded", "point": {
            "id": "p2", "content": "b", "pointKind": "statement",
            "status": "live", "tags": []}},
        {"type": "EntityMutated", "op": "delete", "id": "p1", "label": "Point"},
        {"type": "EntityTagged", "entity_label": "Point", "entity_id": "p2",
         "concept_id": other, "tag_labels": ["foo"]},
    ]

    def _assert_parity(label: str) -> None:
        assert proj.g.query(
            "MATCH (c:Concept {id:$cid}) RETURN count(*)",
            params={"cid": foo},
        ).result_set == [[1]], label
        verdict = consistency.check_consistency(log_path, proj)
        assert verdict["ok"] is True, (label, verdict.get("divergent_skos"), verdict.get("divergence"), verdict.get("hash_match"))
        assert verdict["skos_ok"] is True, (label, verdict)

    try:
        for ev in events:
            log.append(ev)
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        rec = consistency.recover_from_log(str(events_dir), proj)
        assert rec["recovered"] is True, rec
        _assert_parity("recover_from_log")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild_all(str(events_dir), confirm_destructive=True)
        _assert_parity("rebuild_all")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild(log, confirm_destructive=True)
        _assert_parity("rebuild")
    finally:
        proj.close()


def test_consistency_skos_reconcile_keeps_placeholder_held_by_later_deleted_entity(tmp_path):
    """#16580 re-review round 12: a placeholder still held by an entity at the
    EntityTagged seq survives even if that holder is deleted later; rebuild_all
    must not let its final-graph orphan delete drop it."""
    from tortoise.concept_cache import DEFAULT_TOPIC_SCHEME_ID, DEFAULT_TOPIC_SCHEME_SLUG

    events_dir = tmp_path / "events"
    events_dir.mkdir()
    log_path = str(events_dir / "events.jsonl")
    log = EventLog(log_path)
    proj = _make_proj(tmp_path, "later-deleted-holder")

    foo = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "foo")
    other = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "other")
    events = [
        {"type": "ConceptSchemeUpserted", "id": DEFAULT_TOPIC_SCHEME_ID,
         "slug": DEFAULT_TOPIC_SCHEME_SLUG, "role": "topic",
         "governance_mode": "open", "title": "Topics"},
        {"type": "ConceptCreated", "id": other, "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
         "scheme_slug": DEFAULT_TOPIC_SCHEME_SLUG, "slug": "other",
         "pref_label": "Other", "origin": "runtime", "status": "live"},
        {"type": "PointAdded", "point": {
            "id": "p1", "content": "a", "pointKind": "statement",
            "status": "live", "tags": ["foo"]}},
        {"type": "PointAdded", "point": {
            "id": "p2", "content": "b", "pointKind": "statement",
            "status": "live", "tags": ["foo"]}},
        {"type": "EntityTagged", "entity_label": "Point", "entity_id": "p1",
         "concept_id": other, "tag_labels": ["foo"]},
        {"type": "EntityMutated", "op": "delete", "id": "p2", "label": "Point"},
    ]

    def _assert_parity(label: str) -> None:
        assert proj.g.query(
            "MATCH (c:Concept {id:$cid}) RETURN count(*)",
            params={"cid": foo},
        ).result_set == [[1]], label
        verdict = consistency.check_consistency(log_path, proj)
        assert verdict["ok"] is True, (label, verdict)
        assert verdict["skos_ok"] is True, (label, verdict)

    try:
        for ev in events:
            log.append(ev)
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        rec = consistency.recover_from_log(str(events_dir), proj)
        assert rec["recovered"] is True, rec
        _assert_parity("recover_from_log")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild_all(str(events_dir), confirm_destructive=True)
        _assert_parity("rebuild_all")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild(log, confirm_destructive=True)
        _assert_parity("rebuild")
    finally:
        proj.close()


def test_consistency_skos_deferred_tag_for_deleted_entity_does_not_retry_edge(tmp_path):
    """#16580 re-review round 12: a deferred forward EntityTagged whose entity
    is deleted before the retry must not re-add its TAGGED edge in the fold."""
    from tortoise.concept_cache import DEFAULT_TOPIC_SCHEME_ID, DEFAULT_TOPIC_SCHEME_SLUG

    events_dir = tmp_path / "events"
    events_dir.mkdir()
    log_path = str(events_dir / "events.jsonl")
    log = EventLog(log_path)
    proj = _make_proj(tmp_path, "deferred-tag-deleted-entity")

    foo = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "foo")
    later = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "later-r12")
    events = [
        {"type": "ConceptSchemeUpserted", "id": DEFAULT_TOPIC_SCHEME_ID,
         "slug": DEFAULT_TOPIC_SCHEME_SLUG, "role": "topic",
         "governance_mode": "open", "title": "Topics"},
        {"type": "PointAdded", "point": {
            "id": "p1", "content": "a", "pointKind": "statement",
            "status": "live", "tags": ["foo"]}},
        {"type": "EntityTagged", "entity_label": "Point", "entity_id": "p1",
         "concept_id": later, "tag_labels": ["foo"]},
        {"type": "ConceptCreated", "id": later, "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
         "scheme_slug": DEFAULT_TOPIC_SCHEME_SLUG, "slug": "later-r12",
         "pref_label": "Later", "origin": "runtime", "status": "live"},
        {"type": "EntityMutated", "op": "delete", "id": "p1", "label": "Point"},
    ]

    def _assert_parity(label: str) -> None:
        assert proj.g.query(
            "MATCH ()-[r:TAGGED]->(:Concept) RETURN count(r)"
        ).result_set == [[0]], label
        assert proj.g.query(
            "MATCH (c:Concept {id:$cid}) RETURN count(*)",
            params={"cid": foo},
        ).result_set == [[1]], label
        verdict = consistency.check_consistency(log_path, proj)
        assert verdict["ok"] is True, (label, verdict)
        assert verdict["skos_ok"] is True, (label, verdict)

    try:
        for ev in events:
            log.append(ev)
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        rec = consistency.recover_from_log(str(events_dir), proj)
        assert rec["recovered"] is True, rec
        _assert_parity("recover_from_log")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild_all(str(events_dir), confirm_destructive=True)
        _assert_parity("rebuild_all")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild(log, confirm_destructive=True)
        _assert_parity("rebuild")
    finally:
        proj.close()


def test_consistency_skos_unlabeled_delete_prunes_sim_tags_for_reconcile(tmp_path):
    """#16580 re-review round 13: an unlabeled legacy id-wide EntityMutated
    delete still prunes the deleted Point from rebuild_all's simulated TAGGED
    edges, so a later EntityTagged reconciliation does not resurrect the
    placeholder Concept the fold pops."""
    from tortoise.concept_cache import DEFAULT_TOPIC_SCHEME_ID, DEFAULT_TOPIC_SCHEME_SLUG

    events_dir = tmp_path / "events"
    events_dir.mkdir()
    log_path = str(events_dir / "events.jsonl")
    log = EventLog(log_path)
    proj = _make_proj(tmp_path, "unlabeled-delete-sim-prune")

    foo = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "foo")
    other = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "other")
    events = [
        {"type": "ConceptSchemeUpserted", "id": DEFAULT_TOPIC_SCHEME_ID,
         "slug": DEFAULT_TOPIC_SCHEME_SLUG, "role": "topic",
         "governance_mode": "open", "title": "Topics"},
        {"type": "ConceptCreated", "id": other, "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
         "scheme_slug": DEFAULT_TOPIC_SCHEME_SLUG, "slug": "other",
         "pref_label": "Other", "origin": "runtime", "status": "live"},
        {"type": "PointAdded", "point": {
            "id": "p1", "content": "a", "pointKind": "statement",
            "status": "live", "tags": ["foo"]}},
        {"type": "PointAdded", "point": {
            "id": "p3", "content": "c", "pointKind": "statement",
            "status": "live", "tags": ["foo"]}},
        {"type": "EntityMutated", "op": "delete", "id": "p1"},
        {"type": "EntityTagged", "entity_label": "Point", "entity_id": "p3",
         "concept_id": other, "tag_labels": ["foo"]},
    ]

    def _assert_parity(label: str) -> None:
        assert proj.g.query(
            "MATCH (c:Concept {id:$cid}) RETURN count(*)",
            params={"cid": foo},
        ).result_set == [[0]], label
        verdict = consistency.check_consistency(log_path, proj)
        assert verdict["ok"] is True, (label, verdict)
        assert verdict["skos_ok"] is True, (label, verdict)

    try:
        for ev in events:
            log.append(ev)
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        rec = consistency.recover_from_log(str(events_dir), proj)
        assert rec["recovered"] is True, rec
        _assert_parity("recover_from_log")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild_all(str(events_dir), confirm_destructive=True)
        _assert_parity("rebuild_all")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild(log, confirm_destructive=True)
        _assert_parity("rebuild")
    finally:
        proj.close()


def test_consistency_skos_deferred_tag_for_recreated_entity_retries_edge(tmp_path):
    """#16580 re-review round 14: a deferred forward EntityTagged whose entity
    is deleted and then re-created still retries (the final entity exists),
    matching the graph replay engines."""
    from tortoise.concept_cache import DEFAULT_TOPIC_SCHEME_ID, DEFAULT_TOPIC_SCHEME_SLUG

    events_dir = tmp_path / "events"
    events_dir.mkdir()
    log_path = str(events_dir / "events.jsonl")
    log = EventLog(log_path)
    proj = _make_proj(tmp_path, "deferred-tag-recreated-entity")

    later = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "late-r14")
    events = [
        {"type": "ConceptSchemeUpserted", "id": DEFAULT_TOPIC_SCHEME_ID,
         "slug": DEFAULT_TOPIC_SCHEME_SLUG, "role": "topic",
         "governance_mode": "open", "title": "Topics"},
        {"type": "PointAdded", "point": {
            "id": "p1", "content": "a", "pointKind": "statement", "status": "live"}},
        {"type": "EntityTagged", "entity_label": "Point", "entity_id": "p1",
         "concept_id": later, "tag_labels": ["late"]},
        {"type": "EntityMutated", "op": "delete", "id": "p1", "label": "Point"},
        {"type": "ConceptCreated", "id": later, "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
         "scheme_slug": DEFAULT_TOPIC_SCHEME_SLUG, "slug": "late-r14",
         "pref_label": "Late", "origin": "runtime", "status": "live"},
        {"type": "PointAdded", "point": {
            "id": "p1", "content": "b", "pointKind": "statement", "status": "live"}},
    ]

    def _assert_parity(label: str) -> None:
        assert proj.g.query(
            "MATCH (:Point {id:'p1'})-[r:TAGGED]->(:Concept {id:$cid}) RETURN count(r)",
            params={"cid": later},
        ).result_set == [[1]], label
        verdict = consistency.check_consistency(log_path, proj)
        assert verdict["ok"] is True, (label, verdict)
        assert verdict["skos_ok"] is True, (label, verdict)

    try:
        for ev in events:
            log.append(ev)
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        rec = consistency.recover_from_log(str(events_dir), proj)
        assert rec["recovered"] is True, rec
        _assert_parity("recover_from_log")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild_all(str(events_dir), confirm_destructive=True)
        _assert_parity("rebuild_all")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild(log, confirm_destructive=True)
        _assert_parity("rebuild")
    finally:
        proj.close()


def test_consistency_skos_inline_tag_before_delete_recreate_dropped(tmp_path):
    """#16580 re-review round 15: an EntityTagged whose Concept already exists
    before a Point delete must be dropped at the delete even when the Point is
    re-created afterwards (all engines agree on 0 edges)."""
    from tortoise.concept_cache import DEFAULT_TOPIC_SCHEME_ID, DEFAULT_TOPIC_SCHEME_SLUG

    events_dir = tmp_path / "events"
    events_dir.mkdir()
    log_path = str(events_dir / "events.jsonl")
    log = EventLog(log_path)
    proj = _make_proj(tmp_path, "inline-tag-before-delete-recreate")

    later = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "later-r15")
    events = [
        {"type": "ConceptSchemeUpserted", "id": DEFAULT_TOPIC_SCHEME_ID,
         "slug": DEFAULT_TOPIC_SCHEME_SLUG, "role": "topic",
         "governance_mode": "open", "title": "Topics"},
        {"type": "ConceptCreated", "id": later, "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
         "scheme_slug": DEFAULT_TOPIC_SCHEME_SLUG, "slug": "later-r15",
         "pref_label": "Later", "origin": "runtime", "status": "live"},
        {"type": "PointAdded", "point": {
            "id": "p1", "content": "a", "pointKind": "statement", "status": "live"}},
        {"type": "EntityTagged", "entity_label": "Point", "entity_id": "p1",
         "concept_id": later},
        {"type": "EntityMutated", "op": "delete", "id": "p1", "label": "Point"},
        {"type": "PointAdded", "point": {
            "id": "p1", "content": "b", "pointKind": "statement", "status": "live"}},
    ]

    def _assert_parity(label: str) -> None:
        assert proj.g.query(
            "MATCH ()-[r:TAGGED]->(:Concept) RETURN count(r)"
        ).result_set == [[0]], label
        verdict = consistency.check_consistency(log_path, proj)
        assert verdict["ok"] is True, (label, verdict)
        assert verdict["skos_ok"] is True, (label, verdict)

    try:
        for ev in events:
            log.append(ev)
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        rec = consistency.recover_from_log(str(events_dir), proj)
        assert rec["recovered"] is True, rec
        _assert_parity("recover_from_log")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild_all(str(events_dir), confirm_destructive=True)
        _assert_parity("rebuild_all")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild(log, confirm_destructive=True)
        _assert_parity("rebuild")
    finally:
        proj.close()


def test_consistency_skos_pending_untag_kept_with_pending_tag(tmp_path):
    """#16580 re-review round 15: a deferred EntityUntagged must not be
    dropped as a no-op while an earlier EntityTagged for the same entity is
    still pending; both retry in seq order and cancel out."""
    from tortoise.concept_cache import DEFAULT_TOPIC_SCHEME_ID, DEFAULT_TOPIC_SCHEME_SLUG

    events_dir = tmp_path / "events"
    events_dir.mkdir()
    log_path = str(events_dir / "events.jsonl")
    log = EventLog(log_path)
    proj = _make_proj(tmp_path, "pending-untag-kept")

    later = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "later-r15b")
    events = [
        {"type": "ConceptSchemeUpserted", "id": DEFAULT_TOPIC_SCHEME_ID,
         "slug": DEFAULT_TOPIC_SCHEME_SLUG, "role": "topic",
         "governance_mode": "open", "title": "Topics"},
        {"type": "PointAdded", "point": {
            "id": "p1", "content": "a", "pointKind": "statement", "status": "live"}},
        {"type": "EntityMutated", "op": "delete", "id": "p1", "label": "Point"},
        {"type": "EntityTagged", "entity_label": "Point", "entity_id": "p1",
         "concept_id": later},
        {"type": "EntityUntagged", "entity_label": "Point", "entity_id": "p1",
         "concept_id": later},
        {"type": "PointAdded", "point": {
            "id": "p1", "content": "b", "pointKind": "statement", "status": "live"}},
        {"type": "ConceptCreated", "id": later, "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
         "scheme_slug": DEFAULT_TOPIC_SCHEME_SLUG, "slug": "later-r15b",
         "pref_label": "Later", "origin": "runtime", "status": "live"},
        {"type": "PointRevised", "point": {
            "id": "p1", "content": "c", "pointKind": "statement", "status": "live"}},
    ]

    def _assert_parity(label: str) -> None:
        assert proj.g.query(
            "MATCH ()-[r:TAGGED]->(:Concept) RETURN count(r)"
        ).result_set == [[0]], label
        verdict = consistency.check_consistency(log_path, proj)
        assert verdict["ok"] is True, (label, verdict)
        assert verdict["skos_ok"] is True, (label, verdict)

    try:
        for ev in events:
            log.append(ev)
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        rec = consistency.recover_from_log(str(events_dir), proj)
        assert rec["recovered"] is True, rec
        _assert_parity("recover_from_log")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild_all(str(events_dir), confirm_destructive=True)
        _assert_parity("rebuild_all")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild(log, confirm_destructive=True)
        _assert_parity("rebuild")
    finally:
        proj.close()


def test_consistency_skos_promoted_only_snapshot_tags_feed_hints(tmp_path):
    """#16580 re-review round 16: a tags-bearing PointPromoted snapshot with no
    prior PointAdded is alive and its tag hint must feed the supersede/link
    vocabulary in rebuild_all."""
    from tortoise.concept_cache import DEFAULT_TOPIC_SCHEME_ID, DEFAULT_TOPIC_SCHEME_SLUG

    events_dir = tmp_path / "events"
    events_dir.mkdir()
    log_path = str(events_dir / "events.jsonl")
    log = EventLog(log_path)
    proj = _make_proj(tmp_path, "promoted-only-snapshot")

    det = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "foo")
    survivor = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "fresh")
    events = [
        {"type": "ConceptSchemeUpserted", "id": DEFAULT_TOPIC_SCHEME_ID,
         "slug": DEFAULT_TOPIC_SCHEME_SLUG, "role": "topic",
         "governance_mode": "open", "title": "Topics"},
        {"type": "PointPromoted", "point": {
            "id": "p1", "content": "a", "pointKind": "statement",
            "status": "live", "tags": ["foo"]}},
        {"type": "ConceptCreated", "id": survivor, "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
         "scheme_slug": DEFAULT_TOPIC_SCHEME_SLUG, "slug": "fresh",
         "pref_label": "Fresh", "origin": "runtime", "status": "live"},
        {"type": "ConceptSuperseded", "id": det, "merged_into": survivor},
    ]

    def _assert_parity(label: str) -> None:
        row = proj.g.query(
            "MATCH (c:Concept {id:$cid}) RETURN c.status",
            params={"cid": det},
        ).result_set
        assert row and row[0][0] == "superseded", (label, row)
        assert proj.g.query(
            "MATCH (:Point {id:'p1'})-[:TAGGED]->(:Concept {id:$cid}) RETURN count(*)",
            params={"cid": survivor},
        ).result_set == [[1]], label
        verdict = consistency.check_consistency(log_path, proj)
        assert verdict["ok"] is True, (label, verdict)
        assert verdict["skos_ok"] is True, (label, verdict)

    try:
        for ev in events:
            log.append(ev)
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        rec = consistency.recover_from_log(str(events_dir), proj)
        assert rec["recovered"] is True, rec
        _assert_parity("recover_from_log")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild_all(str(events_dir), confirm_destructive=True)
        _assert_parity("rebuild_all")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild(log, confirm_destructive=True)
        _assert_parity("rebuild")
    finally:
        proj.close()


def test_consistency_skos_dead_point_snapshots_mint_no_phantom_concepts(tmp_path):
    """#16580 re-review round 16: tag snapshots for Points that are dead via
    unlabeled/nested deletes or PointsMerged mint no phantom Concepts in any
    engine."""
    from tortoise.concept_cache import DEFAULT_TOPIC_SCHEME_ID, DEFAULT_TOPIC_SCHEME_SLUG

    events_dir = tmp_path / "events"
    events_dir.mkdir()
    log_path = str(events_dir / "events.jsonl")
    log = EventLog(log_path)
    proj = _make_proj(tmp_path, "dead-point-snapshots")

    ghosts = [deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, f"dead{i}")
              for i in (1, 2, 3)]
    events = [
        {"type": "ConceptSchemeUpserted", "id": DEFAULT_TOPIC_SCHEME_ID,
         "slug": DEFAULT_TOPIC_SCHEME_SLUG, "role": "topic",
         "governance_mode": "open", "title": "Topics"},
        {"type": "PointAdded", "point": {
            "id": "p1", "content": "a", "pointKind": "statement", "status": "live"}},
        {"type": "PointAdded", "point": {
            "id": "p2", "content": "b", "pointKind": "statement", "status": "live"}},
        {"type": "PointAdded", "point": {
            "id": "p3", "content": "c", "pointKind": "statement", "status": "live"}},
        {"type": "EntityMutated", "op": "delete", "id": "p1"},
        {"type": "EntityMutated", "point": {
            "id": "p2", "op": "delete", "label": "Point"}},
        {"type": "PointsMerged", "merge_ids": ["p3"]},
        {"type": "PointRevised", "point": {
            "id": "p1", "content": "a2", "pointKind": "statement",
            "status": "live", "tags": ["dead1"]}},
        {"type": "PointRevised", "point": {
            "id": "p2", "content": "b2", "pointKind": "statement",
            "status": "live", "tags": ["dead2"]}},
        {"type": "PointRevised", "point": {
            "id": "p3", "content": "c2", "pointKind": "statement",
            "status": "live", "tags": ["dead3"]}},
    ]

    def _assert_parity(label: str) -> None:
        for cid in ghosts:
            assert proj.g.query(
                "MATCH (c:Concept {id:$cid}) RETURN count(*)",
                params={"cid": cid},
            ).result_set == [[0]], (label, cid)
        verdict = consistency.check_consistency(log_path, proj)
        assert verdict["ok"] is True, (label, verdict)
        assert verdict["skos_ok"] is True, (label, verdict)

    try:
        for ev in events:
            log.append(ev)
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        rec = consistency.recover_from_log(str(events_dir), proj)
        assert rec["recovered"] is True, rec
        _assert_parity("recover_from_log")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild_all(str(events_dir), confirm_destructive=True)
        _assert_parity("rebuild_all")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild(log, confirm_destructive=True)
        _assert_parity("rebuild")
    finally:
        proj.close()


def test_consistency_skos_deleted_point_cids_do_not_hold_placeholder_in_hints(tmp_path):
    """#16580 re-review round 17: a deleted Point's stale tag set must not keep
    the hint-vocabulary placeholder alive during EntityTagged reconciliation."""
    from tortoise.concept_cache import DEFAULT_TOPIC_SCHEME_ID, DEFAULT_TOPIC_SCHEME_SLUG

    events_dir = tmp_path / "events"
    events_dir.mkdir()
    log_path = str(events_dir / "events.jsonl")
    log = EventLog(log_path)
    proj = _make_proj(tmp_path, "deleted-cids-hints")

    foo = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "foo")
    other = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "other")
    events = [
        {"type": "ConceptSchemeUpserted", "id": DEFAULT_TOPIC_SCHEME_ID,
         "slug": DEFAULT_TOPIC_SCHEME_SLUG, "role": "topic",
         "governance_mode": "open", "title": "Topics"},
        {"type": "PointAdded", "point": {
            "id": "p1", "content": "a", "pointKind": "statement",
            "status": "live", "tags": ["Foo"]}},
        {"type": "PointAdded", "point": {
            "id": "p2", "content": "b", "pointKind": "statement",
            "status": "live", "tags": ["foo"]}},
        {"type": "ConceptCreated", "id": other, "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
         "scheme_slug": DEFAULT_TOPIC_SCHEME_SLUG, "slug": "other",
         "pref_label": "Other", "origin": "runtime", "status": "live"},
        {"type": "EntityMutated", "op": "delete", "id": "p1", "label": "Point"},
        {"type": "EntityTagged", "entity_label": "Point", "entity_id": "p2",
         "concept_id": other, "tag_labels": ["foo"]},
        {"type": "PointAdded", "point": {
            "id": "p3", "content": "c", "pointKind": "statement",
            "status": "live", "tags": ["foo"]}},
    ]

    def _assert_parity(label: str) -> None:
        row = proj.g.query(
            "MATCH (c:Concept {id:$cid}) RETURN c.prefLabel",
            params={"cid": foo},
        ).result_set
        assert row == [["foo"]], (label, row)
        verdict = consistency.check_consistency(log_path, proj)
        assert verdict["ok"] is True, (label, verdict)
        assert verdict["skos_ok"] is True, (label, verdict)

    try:
        for ev in events:
            log.append(ev)
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        rec = consistency.recover_from_log(str(events_dir), proj)
        assert rec["recovered"] is True, rec
        _assert_parity("recover_from_log")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild_all(str(events_dir), confirm_destructive=True)
        _assert_parity("rebuild_all")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild(log, confirm_destructive=True)
        _assert_parity("rebuild")
    finally:
        proj.close()


def test_consistency_skos_revised_tags_none_clears_hint_holder(tmp_path):
    """#16580 re-review round 18: PointRevised tags=None is a clear in the fold
    and timeline, so the hint builder must reset the Point's holder set too."""
    from tortoise.concept_cache import DEFAULT_TOPIC_SCHEME_ID, DEFAULT_TOPIC_SCHEME_SLUG

    events_dir = tmp_path / "events"
    events_dir.mkdir()
    log_path = str(events_dir / "events.jsonl")
    log = EventLog(log_path)
    proj = _make_proj(tmp_path, "revised-tags-none-clear")

    foo = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "foo")
    other = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "other")
    events = [
        {"type": "ConceptSchemeUpserted", "id": DEFAULT_TOPIC_SCHEME_ID,
         "slug": DEFAULT_TOPIC_SCHEME_SLUG, "role": "topic",
         "governance_mode": "open", "title": "Topics"},
        {"type": "PointAdded", "point": {
            "id": "p1", "content": "a", "pointKind": "statement",
            "status": "live", "tags": ["Foo"]}},
        {"type": "PointRevised", "id": "p1", "tags": None},
        {"type": "PointAdded", "point": {
            "id": "p2", "content": "b", "pointKind": "statement",
            "status": "live", "tags": ["Foo"]}},
        {"type": "ConceptCreated", "id": other, "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
         "scheme_slug": DEFAULT_TOPIC_SCHEME_SLUG, "slug": "other",
         "pref_label": "Other", "origin": "runtime", "status": "live"},
        {"type": "EntityTagged", "entity_label": "Point", "entity_id": "p2",
         "concept_id": other, "tag_labels": ["foo"]},
        {"type": "PointAdded", "point": {
            "id": "p3", "content": "c", "pointKind": "statement",
            "status": "live", "tags": ["foo"]}},
    ]

    def _assert_parity(label: str) -> None:
        row = proj.g.query(
            "MATCH (c:Concept {id:$cid}) RETURN c.prefLabel",
            params={"cid": foo},
        ).result_set
        assert row == [["foo"]], (label, row)
        verdict = consistency.check_consistency(log_path, proj)
        assert verdict["ok"] is True, (label, verdict)
        assert verdict["skos_ok"] is True, (label, verdict)

    try:
        for ev in events:
            log.append(ev)
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        rec = consistency.recover_from_log(str(events_dir), proj)
        assert rec["recovered"] is True, rec
        _assert_parity("recover_from_log")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild_all(str(events_dir), confirm_destructive=True)
        _assert_parity("rebuild_all")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild(log, confirm_destructive=True)
        _assert_parity("rebuild")
    finally:
        proj.close()


def test_consistency_skos_snapshot_clear_resets_entity_tag_holders(tmp_path):
    """#16580 re-review round 18: a Point snapshot clear replaces all of the
    Point's TAGGED edges, so an earlier EntityTagged holder must not remain in
    the hint builder's holder set."""
    from tortoise.concept_cache import DEFAULT_TOPIC_SCHEME_ID, DEFAULT_TOPIC_SCHEME_SLUG

    events_dir = tmp_path / "events"
    events_dir.mkdir()
    log_path = str(events_dir / "events.jsonl")
    log = EventLog(log_path)
    proj = _make_proj(tmp_path, "snapshot-clear-entity-holders")

    foo = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "foo")
    other = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "other")
    events = [
        {"type": "ConceptSchemeUpserted", "id": DEFAULT_TOPIC_SCHEME_ID,
         "slug": DEFAULT_TOPIC_SCHEME_SLUG, "role": "topic",
         "governance_mode": "open", "title": "Topics"},
        {"type": "PointAdded", "point": {
            "id": "p1", "content": "a", "pointKind": "statement",
            "status": "live", "tags": ["Foo"]}},
        {"type": "EntityTagged", "entity_label": "Point", "entity_id": "p1",
         "concept_id": foo, "tag_labels": ["Foo"]},
        {"type": "PointRevised", "point": {
            "id": "p1", "content": "a2", "pointKind": "statement",
            "status": "live", "tags": []}},
        {"type": "PointAdded", "point": {
            "id": "p2", "content": "b", "pointKind": "statement",
            "status": "live", "tags": ["Foo"]}},
        {"type": "ConceptCreated", "id": other, "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
         "scheme_slug": DEFAULT_TOPIC_SCHEME_SLUG, "slug": "other",
         "pref_label": "Other", "origin": "runtime", "status": "live"},
        {"type": "EntityTagged", "entity_label": "Point", "entity_id": "p2",
         "concept_id": other, "tag_labels": ["foo"]},
        {"type": "PointAdded", "point": {
            "id": "p3", "content": "c", "pointKind": "statement",
            "status": "live", "tags": ["foo"]}},
    ]

    def _assert_parity(label: str) -> None:
        row = proj.g.query(
            "MATCH (c:Concept {id:$cid}) RETURN c.prefLabel",
            params={"cid": foo},
        ).result_set
        assert row == [["foo"]], (label, row)
        verdict = consistency.check_consistency(log_path, proj)
        assert verdict["ok"] is True, (label, verdict)
        assert verdict["skos_ok"] is True, (label, verdict)

    try:
        for ev in events:
            log.append(ev)
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        rec = consistency.recover_from_log(str(events_dir), proj)
        assert rec["recovered"] is True, rec
        _assert_parity("recover_from_log")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild_all(str(events_dir), confirm_destructive=True)
        _assert_parity("rebuild_all")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild(log, confirm_destructive=True)
        _assert_parity("rebuild")
    finally:
        proj.close()


def test_consistency_skos_reconcile_before_later_supersede_deletes_placeholder(tmp_path):
    """#16580 re-review round 19: an EntityTagged reconciliation that precedes
    a later ConceptSuperseded deletes the live placeholder at its own seq;
    rebuild_all must not see the pass-1b supersede mark and skip it."""
    from tortoise.concept_cache import DEFAULT_TOPIC_SCHEME_ID, DEFAULT_TOPIC_SCHEME_SLUG

    events_dir = tmp_path / "events"
    events_dir.mkdir()
    log_path = str(events_dir / "events.jsonl")
    log = EventLog(log_path)
    proj = _make_proj(tmp_path, "reconcile-before-supersede")

    det = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "foo")
    real_foo = deterministic_concept_id("custom:r19", "foo")
    baz = deterministic_concept_id("custom:r19", "baz")
    events = [
        {"type": "ConceptSchemeUpserted", "id": DEFAULT_TOPIC_SCHEME_ID,
         "slug": DEFAULT_TOPIC_SCHEME_SLUG, "role": "topic",
         "governance_mode": "open", "title": "Topics"},
        {"type": "ConceptSchemeUpserted", "id": deterministic_scheme_id("custom:r19"),
         "slug": "custom:r19", "role": "topic",
         "governance_mode": "open", "title": "R19"},
        {"type": "PointAdded", "point": {
            "id": "p1", "content": "a", "pointKind": "statement",
            "status": "live", "tags": ["Foo"]}},
        {"type": "ConceptCreated", "id": real_foo,
         "scheme_id": deterministic_scheme_id("custom:r19"),
         "scheme_slug": "custom:r19", "slug": "foo",
         "pref_label": "Foo", "origin": "runtime", "status": "live"},
        {"type": "PointRevised", "point": {
            "id": "p1", "content": "a2", "pointKind": "statement",
            "status": "live", "tags": ["Foo"]}},
        {"type": "EntityTagged", "entity_label": "Point", "entity_id": "p1",
         "concept_id": real_foo, "tag_labels": ["Foo"]},
        {"type": "EntityUntagged", "entity_label": "Point", "entity_id": "p1",
         "concept_id": det},
        {"type": "ConceptCreated", "id": baz,
         "scheme_id": deterministic_scheme_id("custom:r19"),
         "scheme_slug": "custom:r19", "slug": "baz",
         "pref_label": "Baz", "origin": "runtime", "status": "live"},
        {"type": "ConceptSuperseded", "id": det, "merged_into": baz},
    ]

    def _assert_parity(label: str) -> None:
        assert proj.g.query(
            "MATCH (c:Concept {id:$cid}) RETURN count(*)",
            params={"cid": det},
        ).result_set == [[0]], label
        verdict = consistency.check_consistency(log_path, proj)
        assert verdict["ok"] is True, (label, verdict)
        assert verdict["skos_ok"] is True, (label, verdict)

    try:
        for ev in events:
            log.append(ev)
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        rec = consistency.recover_from_log(str(events_dir), proj)
        assert rec["recovered"] is True, rec
        _assert_parity("recover_from_log")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild_all(str(events_dir), confirm_destructive=True)
        _assert_parity("rebuild_all")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild(log, confirm_destructive=True)
        _assert_parity("rebuild")
    finally:
        proj.close()


def test_consistency_skos_reconcile_requires_entity_to_hold_placeholder(tmp_path):
    """#16580 re-review round 19: the hint builder must only drop a placeholder
    when the EntityTagged's own entity actually holds its TAGGED edge, so a
    later ConceptSuperseded still applies."""
    from tortoise.concept_cache import DEFAULT_TOPIC_SCHEME_ID, DEFAULT_TOPIC_SCHEME_SLUG

    events_dir = tmp_path / "events"
    events_dir.mkdir()
    log_path = str(events_dir / "events.jsonl")
    log = EventLog(log_path)
    proj = _make_proj(tmp_path, "reconcile-needs-holder")

    det = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "foo")
    other = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "other")
    baz = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "baz")
    events = [
        {"type": "ConceptSchemeUpserted", "id": DEFAULT_TOPIC_SCHEME_ID,
         "slug": DEFAULT_TOPIC_SCHEME_SLUG, "role": "topic",
         "governance_mode": "open", "title": "Topics"},
        {"type": "PointAdded", "point": {
            "id": "p1", "content": "a", "pointKind": "statement",
            "status": "live", "tags": ["Foo"]}},
        {"type": "ConceptCreated", "id": other, "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
         "scheme_slug": DEFAULT_TOPIC_SCHEME_SLUG, "slug": "other",
         "pref_label": "Other", "origin": "runtime", "status": "live"},
        {"type": "PointRevised", "point": {
            "id": "p1", "content": "a2", "pointKind": "statement",
            "status": "live", "tags": []}},
        {"type": "EntityTagged", "entity_label": "Point", "entity_id": "p1",
         "concept_id": other, "tag_labels": ["Foo"]},
        {"type": "ConceptCreated", "id": baz, "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
         "scheme_slug": DEFAULT_TOPIC_SCHEME_SLUG, "slug": "baz",
         "pref_label": "Baz", "origin": "runtime", "status": "live"},
        {"type": "ConceptSuperseded", "id": det, "merged_into": baz},
    ]

    def _assert_parity(label: str) -> None:
        row = proj.g.query(
            "MATCH (c:Concept {id:$cid}) RETURN c.status",
            params={"cid": det},
        ).result_set
        assert row and row[0][0] == "superseded", (label, row)
        verdict = consistency.check_consistency(log_path, proj)
        assert verdict["ok"] is True, (label, verdict)
        assert verdict["skos_ok"] is True, (label, verdict)

    try:
        for ev in events:
            log.append(ev)
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        rec = consistency.recover_from_log(str(events_dir), proj)
        assert rec["recovered"] is True, rec
        _assert_parity("recover_from_log")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild_all(str(events_dir), confirm_destructive=True)
        _assert_parity("rebuild_all")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild(log, confirm_destructive=True)
        _assert_parity("rebuild")
    finally:
        proj.close()


def test_consistency_skos_entity_tagged_to_same_placeholder_keeps_it(tmp_path):
    """#16580 re-review round 20: an EntityTagged whose resolved concept IS the
    deterministic placeholder must not reconcile that placeholder away."""
    from tortoise.concept_cache import DEFAULT_TOPIC_SCHEME_ID, DEFAULT_TOPIC_SCHEME_SLUG

    events_dir = tmp_path / "events"
    events_dir.mkdir()
    log_path = str(events_dir / "events.jsonl")
    log = EventLog(log_path)
    proj = _make_proj(tmp_path, "entity-tag-same-placeholder")

    det = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "newtag")
    events = [
        {"type": "ConceptSchemeUpserted", "id": DEFAULT_TOPIC_SCHEME_ID,
         "slug": DEFAULT_TOPIC_SCHEME_SLUG, "role": "topic",
         "governance_mode": "open", "title": "Topics"},
        {"type": "PointAdded", "point": {
            "id": "p1", "content": "a", "pointKind": "statement",
            "status": "live", "tags": ["newtag"]}},
        {"type": "EntityTagged", "entity_label": "Point", "entity_id": "p1",
         "concept_id": det, "tag_labels": ["newtag"]},
    ]

    def _assert_parity(label: str) -> None:
        row = proj.g.query(
            "MATCH (c:Concept {id:$cid}) RETURN c.status",
            params={"cid": det},
        ).result_set
        assert row and row[0][0] == "live", (label, row)
        assert proj.g.query(
            "MATCH (:Point {id:'p1'})-[:TAGGED]->(:Concept {id:$cid}) RETURN count(*)",
            params={"cid": det},
        ).result_set == [[1]], label
        verdict = consistency.check_consistency(log_path, proj)
        assert verdict["ok"] is True, (label, verdict)
        assert verdict["skos_ok"] is True, (label, verdict)

    try:
        for ev in events:
            log.append(ev)
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        rec = consistency.recover_from_log(str(events_dir), proj)
        assert rec["recovered"] is True, rec
        _assert_parity("recover_from_log")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild_all(str(events_dir), confirm_destructive=True)
        _assert_parity("rebuild_all")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild(log, confirm_destructive=True)
        _assert_parity("rebuild")
    finally:
        proj.close()


def test_consistency_skos_hint_reconcile_uses_resolved_supersede_target(tmp_path):
    """#16580 re-review round 20: the hint builder must compare the resolved
    supersede-chain target (not raw concept_id) when deciding whether an
    EntityTagged reconciles the placeholder away."""
    from tortoise.concept_cache import DEFAULT_TOPIC_SCHEME_ID, DEFAULT_TOPIC_SCHEME_SLUG

    events_dir = tmp_path / "events"
    events_dir.mkdir()
    log_path = str(events_dir / "events.jsonl")
    log = EventLog(log_path)
    proj = _make_proj(tmp_path, "hint-resolved-supersede-target")

    det = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "foo")
    x_cid = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "x")
    baz = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "baz")
    events = [
        {"type": "ConceptSchemeUpserted", "id": DEFAULT_TOPIC_SCHEME_ID,
         "slug": DEFAULT_TOPIC_SCHEME_SLUG, "role": "topic",
         "governance_mode": "open", "title": "Topics"},
        {"type": "PointAdded", "point": {
            "id": "p1", "content": "a", "pointKind": "statement",
            "status": "live", "tags": ["Foo"]}},
        {"type": "ConceptCreated", "id": x_cid, "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
         "scheme_slug": DEFAULT_TOPIC_SCHEME_SLUG, "slug": "x",
         "pref_label": "X", "origin": "runtime", "status": "live"},
        {"type": "ConceptSuperseded", "id": x_cid, "merged_into": det},
        {"type": "EntityTagged", "entity_label": "Point", "entity_id": "p1",
         "concept_id": x_cid, "tag_labels": ["Foo"]},
        {"type": "ConceptCreated", "id": baz, "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
         "scheme_slug": DEFAULT_TOPIC_SCHEME_SLUG, "slug": "baz",
         "pref_label": "Baz", "origin": "runtime", "status": "live"},
        {"type": "ConceptSuperseded", "id": det, "merged_into": baz},
    ]

    def _assert_parity(label: str) -> None:
        row = proj.g.query(
            "MATCH (c:Concept {id:$cid}) RETURN c.status",
            params={"cid": det},
        ).result_set
        assert row and row[0][0] == "superseded", (label, row)
        assert proj.g.query(
            "MATCH (:Point {id:'p1'})-[:TAGGED]->(:Concept {id:$cid}) RETURN count(*)",
            params={"cid": baz},
        ).result_set == [[1]], label
        verdict = consistency.check_consistency(log_path, proj)
        assert verdict["ok"] is True, (label, verdict)
        assert verdict["skos_ok"] is True, (label, verdict)

    try:
        for ev in events:
            log.append(ev)
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        rec = consistency.recover_from_log(str(events_dir), proj)
        assert rec["recovered"] is True, rec
        _assert_parity("recover_from_log")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild_all(str(events_dir), confirm_destructive=True)
        _assert_parity("rebuild_all")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild(log, confirm_destructive=True)
        _assert_parity("rebuild")
    finally:
        proj.close()


def test_consistency_skos_hint_resolves_supersede_for_non_point_entities(tmp_path):
    """#16580 re-review round 21: hint holder tracking resolves the supersede
    chain for every entity label, not only Point."""
    from tortoise.concept_cache import DEFAULT_TOPIC_SCHEME_ID, DEFAULT_TOPIC_SCHEME_SLUG

    events_dir = tmp_path / "events"
    events_dir.mkdir()
    log_path = str(events_dir / "events.jsonl")
    log = EventLog(log_path)
    proj = _make_proj(tmp_path, "hint-resolve-nonpoint")

    det = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "foo")
    r_cid = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "r-np")
    z_cid = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "z-np")
    baz = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "baz-np")
    events = [
        {"type": "ConceptSchemeUpserted", "id": DEFAULT_TOPIC_SCHEME_ID,
         "slug": DEFAULT_TOPIC_SCHEME_SLUG, "role": "topic",
         "governance_mode": "open", "title": "Topics"},
        {"type": "PointAdded", "point": {
            "id": "p1", "content": "a", "pointKind": "statement",
            "status": "live", "tags": ["Foo"]}},
        {"type": "ConceptCreated", "id": r_cid, "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
         "scheme_slug": DEFAULT_TOPIC_SCHEME_SLUG, "slug": "r-np",
         "pref_label": "R", "origin": "runtime", "status": "live"},
        {"type": "ConceptSuperseded", "id": r_cid, "merged_into": det},
        {"type": "ObjectRegistered", "id": "o1", "name": "obj",
         "objectKind": "note", "createdAt": "2026-12-01T00:00:00Z"},
        {"type": "EntityTagged", "entity_label": "Object", "entity_id": "o1",
         "concept_id": r_cid, "tag_labels": ["Foo"]},
        {"type": "ConceptCreated", "id": z_cid, "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
         "scheme_slug": DEFAULT_TOPIC_SCHEME_SLUG, "slug": "z-np",
         "pref_label": "Z", "origin": "runtime", "status": "live"},
        {"type": "EntityTagged", "entity_label": "Point", "entity_id": "p1",
         "concept_id": z_cid, "tag_labels": ["Foo"]},
        {"type": "ConceptCreated", "id": baz, "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
         "scheme_slug": DEFAULT_TOPIC_SCHEME_SLUG, "slug": "baz-np",
         "pref_label": "Baz", "origin": "runtime", "status": "live"},
        {"type": "ConceptSuperseded", "id": det, "merged_into": baz},
        {"type": "PointAdded", "point": {
            "id": "p2", "content": "b", "pointKind": "statement",
            "status": "live", "tags": ["foo"]}},
    ]

    def _assert_parity(label: str) -> None:
        row = proj.g.query(
            "MATCH (c:Concept {id:$cid}) RETURN c.status",
            params={"cid": det},
        ).result_set
        assert row and row[0][0] == "superseded", (label, row)
        assert proj.g.query(
            "MATCH (:Object {id:'o1'})-[:TAGGED]->(:Concept {id:$cid}) RETURN count(*)",
            params={"cid": baz},
        ).result_set == [[1]], label
        assert proj.g.query(
            "MATCH (:Point {id:'p2'})-[:TAGGED]->(:Concept {id:$cid}) RETURN count(*)",
            params={"cid": baz},
        ).result_set == [[1]], label
        verdict = consistency.check_consistency(log_path, proj)
        assert verdict["ok"] is True, (label, verdict)
        assert verdict["skos_ok"] is True, (label, verdict)

    try:
        for ev in events:
            log.append(ev)
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        rec = consistency.recover_from_log(str(events_dir), proj)
        assert rec["recovered"] is True, rec
        _assert_parity("recover_from_log")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild_all(str(events_dir), confirm_destructive=True)
        _assert_parity("rebuild_all")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild(log, confirm_destructive=True)
        _assert_parity("rebuild")
    finally:
        proj.close()


def test_consistency_skos_supersede_repoint_requires_target_present_at_seq(tmp_path):
    """#16580 re-review round 22: rebuild_all must not repoint a supersede to a
    target Concept that is only created LATER in the journal."""
    from tortoise.concept_cache import DEFAULT_TOPIC_SCHEME_ID, DEFAULT_TOPIC_SCHEME_SLUG

    events_dir = tmp_path / "events"
    events_dir.mkdir()
    log_path = str(events_dir / "events.jsonl")
    log = EventLog(log_path)
    proj = _make_proj(tmp_path, "supersede-target-later")

    r_cid = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "r-r22")
    z_cid = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "z-r22")
    events = [
        {"type": "ConceptSchemeUpserted", "id": DEFAULT_TOPIC_SCHEME_ID,
         "slug": DEFAULT_TOPIC_SCHEME_SLUG, "role": "topic",
         "governance_mode": "open", "title": "Topics"},
        {"type": "ConceptCreated", "id": r_cid, "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
         "scheme_slug": DEFAULT_TOPIC_SCHEME_SLUG, "slug": "r-r22",
         "pref_label": "R", "origin": "runtime", "status": "live"},
        {"type": "PointAdded", "point": {
            "id": "p1", "content": "a", "pointKind": "statement",
            "status": "live", "tags": ["R"]}},
        {"type": "ConceptSuperseded", "id": r_cid, "merged_into": z_cid},
        {"type": "ConceptCreated", "id": z_cid, "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
         "scheme_slug": DEFAULT_TOPIC_SCHEME_SLUG, "slug": "z-r22",
         "pref_label": "Z", "origin": "runtime", "status": "live"},
    ]

    def _assert_parity(label: str) -> None:
        assert proj.g.query(
            "MATCH (:Point {id:'p1'})-[:TAGGED]->(:Concept {id:$cid}) RETURN count(*)",
            params={"cid": r_cid},
        ).result_set == [[1]], label
        assert proj.g.query(
            "MATCH (:Point {id:'p1'})-[:TAGGED]->(:Concept {id:$cid}) RETURN count(*)",
            params={"cid": z_cid},
        ).result_set == [[0]], label
        verdict = consistency.check_consistency(log_path, proj)
        assert verdict["ok"] is True, (label, verdict)
        assert verdict["skos_ok"] is True, (label, verdict)

    try:
        for ev in events:
            log.append(ev)
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        rec = consistency.recover_from_log(str(events_dir), proj)
        assert rec["recovered"] is True, rec
        _assert_parity("recover_from_log")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild_all(str(events_dir), confirm_destructive=True)
        _assert_parity("rebuild_all")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild(log, confirm_destructive=True)
        _assert_parity("rebuild")
    finally:
        proj.close()


def test_consistency_skos_supersede_broader_repoint_requires_target_present(tmp_path):
    """#16580 re-review round 23: a supersede whose target Concept is created
    later must not delete the source's BROADER edges in any engine."""
    from tortoise.concept_cache import DEFAULT_TOPIC_SCHEME_ID, DEFAULT_TOPIC_SCHEME_SLUG

    events_dir = tmp_path / "events"
    events_dir.mkdir()
    log_path = str(events_dir / "events.jsonl")
    log = EventLog(log_path)
    proj = _make_proj(tmp_path, "supersede-broader-target-later")

    a_cid = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "a-r23")
    b_cid = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "b-r23")
    z_cid = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "z-r23")
    events = [
        {"type": "ConceptSchemeUpserted", "id": DEFAULT_TOPIC_SCHEME_ID,
         "slug": DEFAULT_TOPIC_SCHEME_SLUG, "role": "topic",
         "governance_mode": "open", "title": "Topics"},
        {"type": "ConceptCreated", "id": a_cid, "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
         "scheme_slug": DEFAULT_TOPIC_SCHEME_SLUG, "slug": "a-r23",
         "pref_label": "A", "origin": "runtime", "status": "live"},
        {"type": "ConceptCreated", "id": b_cid, "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
         "scheme_slug": DEFAULT_TOPIC_SCHEME_SLUG, "slug": "b-r23",
         "pref_label": "B", "origin": "runtime", "status": "live"},
        {"type": "ConceptLinked", "src_id": a_cid, "tgt_id": b_cid,
         "rel_type": "BROADER"},
        {"type": "ConceptSuperseded", "id": a_cid, "merged_into": z_cid},
        {"type": "ConceptCreated", "id": z_cid, "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
         "scheme_slug": DEFAULT_TOPIC_SCHEME_SLUG, "slug": "z-r23",
         "pref_label": "Z", "origin": "runtime", "status": "live"},
    ]

    def _assert_parity(label: str) -> None:
        assert proj.g.query(
            "MATCH (:Concept {id:$a})-[:BROADER]->(:Concept {id:$b}) RETURN count(*)",
            params={"a": a_cid, "b": b_cid},
        ).result_set == [[1]], label
        verdict = consistency.check_consistency(log_path, proj)
        assert verdict["ok"] is True, (label, verdict)
        assert verdict["skos_ok"] is True, (label, verdict)

    try:
        for ev in events:
            log.append(ev)
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        rec = consistency.recover_from_log(str(events_dir), proj)
        assert rec["recovered"] is True, rec
        _assert_parity("recover_from_log")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild_all(str(events_dir), confirm_destructive=True)
        _assert_parity("rebuild_all")
        proj.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        proj.rebuild(log, confirm_destructive=True)
        _assert_parity("rebuild")
    finally:
        proj.close()
