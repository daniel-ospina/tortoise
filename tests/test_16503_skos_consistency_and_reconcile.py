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
                "behavior": {},
                "props": {},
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
        assert "skos_edges:" in rr.log_result(res_dirty)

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
        proj.query("MATCH (n) DETACH DELETE n")
        rec = consistency.recover_from_log(str(events_dir), proj)
        assert rec["recovered"] is True, rec
        after_recover = consistency.check_consistency(log_path, proj)
        assert after_recover["ok"] is True, after_recover
        assert after_recover["skos_ok"] is True
        assert after_recover["divergent_skos"] == []
        assert after_recover["db_hash"] == baseline_hash

        # 2c. Predecessor _PROJECTION_STATE_FORMAT (v6) sidecar auto-migrates cleanly to v7.
        sidecar = Path(consistency.projection_state_path(log_path))
        prev_fmt = consistency._PROJECTION_STATE_FORMAT - 1
        sidecar.write_text(
            json.dumps({
                "format_version": prev_fmt,
                "last_applied_seq": len(journal_events),
                "projection_hash_sha256": "0" * 64,
            }),
            encoding="utf-8",
        )
        migrated = consistency.check_consistency(log_path, proj)
        assert migrated["ok"] is True, migrated
        assert migrated["state_error"] is None
        assert migrated["state_superseded_format"] == prev_fmt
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
        {
            "type": "ConceptUpdated",
            "id": c_widget,
            "pref_label": "Gadget",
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
    finally:
        proj.close()
