"""Regression tests for #16499 — 4 SKOS restore/retype/rebuild parity gaps.

Refs #15705, #16499.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path

import pytest

from tests._live_utils import drop_test_graph
from tests._record_driver_doubles import Psycopg2ConnectionDouble
from tortoise import cache_projection as cp
from tortoise import consistency
from tortoise.concept_cache import (
    DEFAULT_TOPIC_SCHEME_ID,
    DEFAULT_TOPIC_SCHEME_SLUG,
    ConceptCache,
)
from tortoise.export import export_snapshot_from_record
from tortoise.hosted_backup import (
    DUMP_FORMAT,
    _restore_into_temp_verify_swap,
    restore_graph,
)
from tortoise.ids import deterministic_concept_id, deterministic_scheme_id
from tortoise.projection import FalkorProjection, _live_write_scope
from tortoise.retype import KEEP, index_dump, retype
from tortoise.skos_kind_resolver import resolve_kind_concept_id
from tortoise.skos_type_seeder import journal_needs_shipped_type_schemes


def _make_proj(prefix: str = "tortoise_16499_") -> FalkorProjection:
    return FalkorProjection(
        os.path.join(tempfile.mkdtemp(prefix=prefix), "graph.db"),
        graph_name="test",
    )


def _fake_pg_conn(tables: dict[str, list[dict]]):
    class _FakeCur:
        def __init__(self) -> None:
            self._rows: list = []
            self._last = ""
            self._tenant = None

        def execute(self, sql, params=None):
            self._last = sql
            if sql in cp._rp.TENANT_GUC_PROLOGUE_SQLS:
                self._tenant = params[0] if params else None
                return
            if "to_regclass" in sql:
                reg_name = str(params[0]) if params else ""
                tbl = reg_name.split(".")[-1]
                self._rows = [{"reg": reg_name if tbl in tables else None}]
                return
            m = re.search(r"FROM public\.(\w+)", sql)
            tbl = m.group(1) if m else None
            rows = list(tables.get(tbl, []))
            if tbl == "relation":
                if "src_label <> 'Concept' AND tgt_label <> 'Concept'" in sql:
                    rows = [
                        r for r in rows
                        if r["src_label"] != "Concept" and r["tgt_label"] != "Concept"
                    ]
                elif "src_label = 'Concept' AND tgt_label = 'Concept'" in sql:
                    rows = [
                        r for r in rows
                        if r["src_label"] == "Concept" or r["tgt_label"] == "Concept"
                    ]
            self._rows = rows

        def fetchall(self):
            return list(self._rows)

        def fetchone(self):
            if self._last == cp._rp.TENANT_SCOPE_SQL:
                return (self._tenant, False)
            return (self._tenant,)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    class _FakeConn(Psycopg2ConnectionDouble):
        def cursor(self):
            return _FakeCur()

    return _FakeConn()


# ── 1. hosted_backup.restore_graph restores snapshot["skos_schemes"] ─────────


def test_hosted_backup_restore_graph_restores_record_skos_schemes_without_duplication():
    scheme_id = deterministic_scheme_id("custom:topics")
    concept_id = deterministic_concept_id("custom:topics", "pricing")
    tables = {
        "point": [
            {
                "id": "pt-1",
                "node_key": "pt-1",
                "content": "Enterprise pricing is annual",
                "point_kind": "statement",
                "status": "live",
                "is_operator": False,
                "cache_tier": "graph",
                "props": {},
            }
        ],
        "object": [],
        "subject": [],
        "event": [],
        "source": [],
        "session": [],
        "journal_event": [],
        "node_identity": [],
        "source_edit_binding": [],
        "session_delivery_binding": [],
        "capture_intake": [],
        "record_vector_coverage": [],
        "memory_injection_events": [],
        "memory_feedback_judgements": [],
        "outcome_sink_receipts": [],
        "concept_scheme": [
            {
                "id": scheme_id,
                "slug": "custom:topics",
                "role": "topic",
                "governance_mode": "governed",
                "title": "Custom Topics",
                "description": "Domain topics",
            },
        ],
        "concept": [
            {
                "id": concept_id,
                "node_key": concept_id,
                "scheme_id": scheme_id,
                "slug": "pricing",
                "pref_label": "Pricing",
                "alt_labels": ["Price"],
                "definition": "Pricing model",
                "scope_note": "Use for pricing",
                "status": "live",
                "origin": "runtime",
                "pack_id": None,
                "behavior": {"kindDefDeclared": True, "extractable": True},
                "superseded_by": None,
                "props": {},
            },
        ],
        "relation": [
            {
                "id": 1,
                "rel_type": "TAGGED",
                "src_label": "Point",
                "src_key": "pt-1",
                "tgt_label": "Concept",
                "tgt_key": concept_id,
                "idx": 0,
                "props": {},
            },
        ],
    }

    snap = export_snapshot_from_record(
        _fake_pg_conn(tables),
        "org-1",
        "graph-1",
        graph_name="test_restore_target",
    )
    assert len(snap["skos_schemes"]) == 1
    assert not any("ConceptScheme" in n["labels"] for n in snap["nodes"])
    # Export-side guard: a Concept's behavior mapping is serialized to
    # behaviorJson; the nested map is never emitted as a node property.
    exported_concept_props = next(
        n["props"] for n in snap["nodes"] if "Concept" in n["labels"]
    )
    assert "behavior" not in exported_concept_props
    assert json.loads(exported_concept_props["behaviorJson"]) == {
        "kindDefDeclared": True,
        "extractable": True,
    }

    proj = _make_proj()
    suffix = os.urandom(8).hex()
    direct = f"test_skos_restore_direct_{suffix}"
    legacy = f"test_skos_legacy_behavior_{suffix}"
    live = f"test_skos_restore_swap_{suffix}"
    dedup = f"test_skos_dedup_{suffix}"
    try:
        target = proj.db.select_graph(direct)
        counts = restore_graph(target, snap)
        assert counts["nodes"] == len(snap["nodes"]) + 1
        assert counts["edges"] == len(snap["edges"])

        scheme_rows = target.ro_query(
            "MATCH (s:ConceptScheme) "
            "RETURN s.id, s.slug, s.role, s.governanceMode, s.title, s.description"
        ).result_set
        assert scheme_rows == [
            [scheme_id, "custom:topics", "topic", "governed", "Custom Topics", "Domain topics"]
        ]

        hydrated = ConceptCache.load_from_graph(target)
        restored_scheme = hydrated.get_scheme(scheme_id)
        assert restored_scheme is not None
        assert restored_scheme.slug == "custom:topics"
        assert restored_scheme.governance_mode == "governed"
        assert restored_scheme.title == "Custom Topics"
        assert restored_scheme.description == "Domain topics"
        restored_concept = hydrated.get_concept(concept_id)
        assert restored_concept is not None
        assert restored_concept.behavior == {"kindDefDeclared": True, "extractable": True}

        # Restore-side guard: a legacy dump whose Concept node carries a nested
        # `behavior` mapping must be normalized to behaviorJson on restore.
        legacy_dump = {
            "format": DUMP_FORMAT,
            "dump_revision": 2,
            "graph_name": "test_legacy_behavior",
            "node_count": 1,
            "edge_count": 0,
            "nodes": [
                {
                    "dump_id": 1,
                    "labels": ["Concept"],
                    "props": {
                        "id": concept_id,
                        "slug": "legacy",
                        "prefLabel": "Legacy",
                        "behavior": {"kindDefDeclared": True, "extractable": True},
                    },
                }
            ],
            "edges": [],
        }
        legacy_g = proj.db.select_graph(legacy)
        restore_graph(legacy_g, legacy_dump)
        legacy_props = legacy_g.ro_query(
            "MATCH (c:Concept {id:$id}) RETURN properties(c)",
            params={"id": concept_id},
        ).result_set[0][0]
        assert "behavior" not in legacy_props
        assert json.loads(legacy_props["behaviorJson"]) == {
            "kindDefDeclared": True,
            "extractable": True,
        }

        # _restore_into_temp_verify_swap reconciles expected_nodes with restored skos_schemes.
        swap_res = _restore_into_temp_verify_swap(
            proj.db, snap, live_name=live
        )
        assert swap_res["restored"]["nodes"] == len(snap["nodes"]) + 1
        live_g = proj.db.select_graph(live)
        assert live_g.ro_query(
            "MATCH (s:ConceptScheme {id:$id}) RETURN s.slug", params={"id": scheme_id}
        ).result_set == [["custom:topics"]]

        # Deduplication: when :ConceptScheme is already in dump["nodes"] AND in skos_schemes,
        # restore_graph creates it only once.
        dedup_dump = {
            "format": DUMP_FORMAT,
            "dump_revision": 2,
            "graph_name": "test_dedup",
            "node_count": 1,
            "edge_count": 0,
            "nodes": [
                {
                    "dump_id": 1,
                    "labels": ["ConceptScheme"],
                    "props": {
                        "id": scheme_id,
                        "slug": "custom:topics",
                        "role": "topic",
                        "governanceMode": "governed",
                        "title": "Custom Topics",
                    },
                }
            ],
            "edges": [],
            "skos_schemes": [
                {
                    "id": scheme_id,
                    "slug": "custom:topics",
                    "role": "topic",
                    "governanceMode": "governed",
                    "title": "Custom Topics",
                },
                {
                    "id": scheme_id,
                    "slug": "custom:topics",
                    "role": "topic",
                    "governanceMode": "governed",
                    "title": "Custom Topics",
                },
            ],
        }
        dedup_g = proj.db.select_graph(dedup)
        dedup_counts = restore_graph(dedup_g, dedup_dump)
        assert dedup_counts["nodes"] == 1
        assert dedup_g.ro_query(
            "MATCH (s:ConceptScheme) RETURN count(s)"
        ).result_set == [[1]]

        # Fail-closed on malformed skos_schemes before touching target graph.
        class _NoWriteGraph:
            def query(self, *args, **kwargs):
                raise AssertionError(
                    "restore_graph touched the target graph before validating"
                )

        non_list = {**dedup_dump, "skos_schemes": "not-a-list"}
        with pytest.raises(ValueError, match="skos_schemes"):
            restore_graph(_NoWriteGraph(), non_list)

        missing_identity = {
            **dedup_dump,
            "skos_schemes": [
                {
                    "id": scheme_id,
                    "slug": "custom:topics",
                    "role": "topic",
                    "governanceMode": "governed",
                    "title": "Custom Topics",
                },
                {"role": "topic"},
            ],
        }
        with pytest.raises(ValueError, match="skos_schemes"):
            restore_graph(_NoWriteGraph(), missing_identity)
    finally:
        for name in (direct, legacy, live, dedup):
            drop_test_graph(proj, name=name)
        proj.close()


# ── 2. retype.py updates kindConceptId and repoints/drops stale HAS_KIND ─────


def test_retype_updates_kind_concept_id_and_repoints_or_drops_stale_has_kind_edges():
    pt_goal_cid = resolve_kind_concept_id("goal", entity_label="Point", fallback_to_other=False)
    obj_goal_cid = resolve_kind_concept_id("goal", entity_label="Object", fallback_to_other=False)
    pt_dec_cid = resolve_kind_concept_id("decision", entity_label="Point", fallback_to_other=False)
    evt_dec_cid = resolve_kind_concept_id("decision", entity_label="Event", fallback_to_other=False)
    pt_stmt_cid = resolve_kind_concept_id("statement", entity_label="Point", fallback_to_other=False)
    assert pt_goal_cid and obj_goal_cid and pt_goal_cid != obj_goal_cid
    assert pt_dec_cid and evt_dec_cid and pt_dec_cid != evt_dec_cid

    nodes = [
        {
            "dump_id": 1,
            "labels": ["Point"],
            "props": {
                "id": "pt-goal",
                "pointKind": "goal",
                "kindConceptId": pt_goal_cid,
                "content": "Ship v2",
            },
        },
        {
            "dump_id": 2,
            "labels": ["Point"],
            "props": {
                "id": "pt-dec",
                "pointKind": "decision",
                "kindConceptId": pt_dec_cid,
                "content": "Use SKOS",
            },
        },
        {
            "dump_id": 3,
            "labels": ["Point"],
            "props": {
                "id": "pt-custom",
                "pointKind": "statement",
                "kindConceptId": pt_stmt_cid,
                "content": "Custom widget",
            },
        },
        {
            "dump_id": 4,
            "labels": ["Point"],
            "props": {
                "id": "pt-kept",
                "pointKind": "statement",
                "kindConceptId": pt_stmt_cid,
                "content": "Kept claim",
            },
        },
        # Concept nodes: include Point kinds and Object:goal, omit Event:decision.
        {"dump_id": 10, "labels": ["Concept"], "props": {"id": pt_goal_cid, "slug": "core:goal"}},
        {"dump_id": 11, "labels": ["Concept"], "props": {"id": obj_goal_cid, "slug": "core:goal"}},
        {"dump_id": 12, "labels": ["Concept"], "props": {"id": pt_dec_cid, "slug": "core:decision"}},
        {"dump_id": 13, "labels": ["Concept"], "props": {"id": pt_stmt_cid, "slug": "core:statement"}},
    ]
    edges = [
        {"src": 1, "dst": 10, "type": "HAS_KIND", "props": {}},
        {"src": 2, "dst": 12, "type": "HAS_KIND", "props": {}},
        {"src": 3, "dst": 13, "type": "HAS_KIND", "props": {}},
        {"src": 4, "dst": 13, "type": "HAS_KIND", "props": {}},
        {"src": 4, "dst": 1, "type": "IMPL", "props": {"weight": 0.9}},
    ]
    dump = {
        "format": DUMP_FORMAT,
        "dump_revision": 2,
        "dumped_at": "2026-12-16T00:00:00+00:00",
        "graph_name": "retype_skos",
        "node_count": len(nodes),
        "edge_count": len(edges),
        "nodes": nodes,
        "edges": edges,
    }

    overrides = {
        "pt-goal": {"label": "Object", "kind": "goal", "name": "Ship v2"},
        "pt-dec": {"label": "Event", "kind": "decision", "name": "Use SKOS"},
        "pt-custom": {"label": "Object", "kind": "customPack:widget", "name": "Widget"},
    }
    decisions = {
        "decisions": [
            {"key": k, **overrides.get(k, {"label": KEEP})}
            for k in sorted(index_dump(dump))
        ]
    }

    out, report = retype(
        dump,
        decisions,
        extra_kinds={"Object": ["customPack:widget"]},
    )

    by_id = {n["props"]["id"]: n for n in out["nodes"]}
    assert by_id["pt-goal"]["labels"] == ["Object"]
    assert by_id["pt-goal"]["props"]["kindConceptId"] == obj_goal_cid
    assert by_id["pt-dec"]["labels"] == ["Event"]
    assert by_id["pt-dec"]["props"]["kindConceptId"] == evt_dec_cid
    assert by_id["pt-custom"]["labels"] == ["Object"]
    assert "kindConceptId" not in by_id["pt-custom"]["props"]
    assert by_id["pt-kept"]["props"]["kindConceptId"] == pt_stmt_cid

    # HAS_KIND edges: pt-goal repointed to obj_goal_cid (11); pt-dec and pt-custom dropped;
    # pt-kept HAS_KIND (4->13) and IMPL (4->1) preserved.
    edge_triples = [(e["src"], e["type"], e["dst"]) for e in out["edges"]]
    assert edge_triples == [
        (1, "HAS_KIND", 11),
        (4, "HAS_KIND", 13),
        (4, "IMPL", 1),
    ]
    assert out["edge_count"] == len(out["edges"]) == 3
    assert report["edges_preserved"] == 3
    assert report["dropped"]["stale_has_kind_edges"] == 2

    # Retyped dump restores cleanly into FalkorDB with zero stale HAS_KIND edges.
    proj = _make_proj()
    target = f"test_retype_restore_{os.urandom(8).hex()}"
    try:
        g = proj.db.select_graph(target)
        counts = restore_graph(g, out)
        assert counts == {"nodes": len(nodes), "edges": 3}
        hk_rows = g.ro_query(
            "MATCH (n)-[:HAS_KIND]->(c:Concept) RETURN n.id, labels(n), c.id ORDER BY n.id"
        ).result_set
        assert hk_rows == [
            ["pt-goal", ["Object"], obj_goal_cid],
            ["pt-kept", ["Point"], pt_stmt_cid],
        ]
    finally:
        drop_test_graph(proj, name=target)
        proj.close()


# ── 3. _materialize_skos_edges / _project_record_view parity ─────────────────


def test_rebuild_from_record_skos_edge_parity_and_relation_counts():
    c_topic = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "pricing")
    c_parent = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "gtm")
    c_peer = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "packaging")
    c_exact = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "monetization")
    c_kind = resolve_kind_concept_id("goal", entity_label="Object", fallback_to_other=False)
    c_genre = resolve_kind_concept_id("web", entity_label="Document", fallback_to_other=False) or "cpt_genre_web"

    tables = {
        "point": [
            {
                "id": "pt-1",
                "content": "Pricing drives NRR",
                "point_kind": "statement",
                "status": "live",
                "is_operator": False,
                "cache_tier": "graph",
                "props": {},
            }
        ],
        "object": [
            {
                "id": "obj-1",
                "name": "Q4 Revenue Goal",
                "object_kind": "goal",
                "kind_concept_id": c_kind,
                "props": {},
            }
        ],
        "subject": [],
        "event": [],
        "source": [
            {
                "id": "src-1",
                "url": "https://example.test/pricing",
                "genre_concept_id": c_genre,
                "props": {},
            }
        ],
        "session": [],
        "journal_event": [],
        "concept_scheme": [
            {
                "id": DEFAULT_TOPIC_SCHEME_ID,
                "slug": DEFAULT_TOPIC_SCHEME_SLUG,
                "role": "topic",
                "governance_mode": "open",
                "title": "Topics",
                "description": None,
            },
        ],
        "concept": [
            {
                "id": cid,
                "node_key": cid,
                "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
                "slug": slug,
                "pref_label": slug.title(),
                "alt_labels": [],
                "definition": None,
                "status": "live",
                "origin": "runtime",
                "pack_id": None,
                "behavior": {"kindDefDeclared": True, "extractable": True},
                "superseded_by": None,
                "props": {},
            }
            for cid, slug in (
                (c_topic, "pricing"),
                (c_parent, "gtm"),
                (c_peer, "packaging"),
                (c_exact, "monetization"),
                (c_kind, "core:goal"),
                (c_genre, "core:web"),
            )
        ],
        "relation": [
            {
                "rel_type": "aboutObject",
                "src_label": "Point",
                "src_key": "pt-1",
                "tgt_label": "Object",
                "tgt_key": "obj-1",
                "idx": 0,
                "props": {},
            },
            {
                "rel_type": "HAS_KIND",
                "src_label": "Object",
                "src_key": "obj-1",
                "tgt_label": "Concept",
                "tgt_key": c_kind,
                "idx": 0,
                "props": {},
            },
            {
                "rel_type": "HAS_GENRE",
                "src_label": "Source",
                "src_key": "src-1",
                "tgt_label": "Concept",
                "tgt_key": c_genre,
                "idx": 0,
                "props": {},
            },
            {
                "rel_type": "TAGGED",
                "src_label": "Point",
                "src_key": "pt-1",
                "tgt_label": "Concept",
                "tgt_key": c_topic,
                "idx": 0,
                "props": {},
            },
            {
                "rel_type": "BROADER",
                "src_label": "Concept",
                "src_key": c_topic,
                "tgt_label": "Concept",
                "tgt_key": c_parent,
                "idx": 0,
                "props": {"rationale": "taxonomic", "confidence": 0.95},
            },
            {
                "rel_type": "RELATED",
                "src_label": "Concept",
                "src_key": c_topic,
                "tgt_label": "Concept",
                "tgt_key": c_peer,
                "idx": 0,
                "props": {"rationale": "adjacent"},
            },
            {
                "rel_type": "EXACT_MATCH",
                "src_label": "Concept",
                "src_key": c_topic,
                "tgt_label": "Concept",
                "tgt_key": c_exact,
                "idx": 0,
                "props": {"source": "curation"},
            },
        ],
    }

    view = cp.read_record_view(_fake_pg_conn(tables), org_id="org-1", graph_id="graph-1")
    proj = _make_proj()
    try:
        res = proj.rebuild_from_record(view, confirm_destructive=True)
        # (c) relations_selected includes selected SKOS relations and matches relations_written.
        assert res["relations_selected"] == res["relations_written"] == 7

        # (a) HAS_KIND, HAS_GENRE, TAGGED carry NO spurious idx property (matching live writes).
        for rel_type in ("HAS_KIND", "HAS_GENRE", "TAGGED"):
            rows = proj.g.ro_query(
                f"MATCH ()-[r:{rel_type}]->(:Concept) RETURN properties(r)"
            ).result_set
            assert len(rows) == 1
            assert "idx" not in rows[0][0]
            assert rows[0][0] == {}

        # (b) BROADER / RELATED / EXACT_MATCH preserve public.relation.props on rebuild.
        rel_props = {
            row[0]: dict(row[1])
            for row in proj.g.ro_query(
                "MATCH (:Concept {id:$cid})-[r:BROADER|RELATED|EXACT_MATCH]->(:Concept) "
                "RETURN type(r), properties(r)",
                params={"cid": c_topic},
            ).result_set
        }
        assert rel_props == {
            "BROADER": {"rationale": "taxonomic", "confidence": 0.95},
            "RELATED": {"rationale": "adjacent"},
            "EXACT_MATCH": {"source": "curation"},
        }

        # Bounded rebuild (limit=1): relations_selected reflects kept_nodes filtering cleanly.
        res_limited = proj.rebuild_from_record(view, confirm_destructive=True, limit=1)
        assert res_limited["relations_written"] <= res_limited["relations_selected"]
        assert res_limited["relations_selected"] == res_limited["relations_written"]

        # Live ConceptLinked fold also preserves extra properties in parity with
        # rebuild_from_record, strips envelope/audit metadata (recorded_by /
        # actor_user_id / agent_id / recording_context / _skos_inferred /
        # recorded_ts / point payload), and JSON-encodes nested list-of-dict
        # values safely for FalkorDB.
        from tortoise import record_projection as rp

        logged_link = {
            "type": "ConceptLinked",
            "src_id": c_peer,
            "tgt_id": c_parent,
            "rel_type": "RELATED",
            "rationale": "live-parity",
            "evidence": [{"source": "curation"}],
            "props": {"note": "record-prop"},
            "actor_user_id": "user-1",
            "agent_id": "agent-1",
            "recorded_by": {"harness": "claude-code", "model": "x"},
            "recording_context": {"surface": "mcp"},
            "recorded_ts": "2026-01-01T00:00:00Z",
            "point": {"someExtra": "should-not-leak"},
            "_skos_inferred": ["kind"],
        }
        rp_stmts = [
            st for st in rp.replay_plan([logged_link], org_id="org-1", graph_id="graph-1")
            if "INSERT INTO public.relation" in st.sql
        ]
        assert len(rp_stmts) == 1
        stored_props = json.loads(rp_stmts[0].params[3])
        assert stored_props == {
            "rationale": "live-parity",
            "evidence": [{"source": "curation"}],
            "note": "record-prop",
        }

        with _live_write_scope("test_live_concept_linked_props"):
            proj.apply(logged_link)
        live_props = proj.g.ro_query(
            "MATCH (:Concept {id:$s})-[r:RELATED]->(:Concept {id:$t}) RETURN properties(r)",
            params={"s": c_peer, "t": c_parent},
        ).result_set
        assert live_props == [[{
            "rationale": "live-parity",
            "evidence": '[{"source": "curation"}]',
            "note": "record-prop",
        }]]

        # Legacy record rows that already stored recorded_by/actor_user_id in
        # public.relation.props must still be stripped when rebuilt to FalkorDB.
        with _live_write_scope("test_strip_legacy_audit_props"):
            proj._fold_concept_linked({
                "src_id": c_exact,
                "tgt_id": c_parent,
                "rel_type": "RELATED",
                "props": {
                    "rationale": "clean",
                    "actor_user_id": "user-1",
                    "recorded_by": {"harness": "legacy"},
                },
            })
        rebuilt_props = proj.g.ro_query(
            "MATCH (:Concept {id:$s})-[r:RELATED]->(:Concept {id:$t}) RETURN properties(r)",
            params={"s": c_exact, "t": c_parent},
        ).result_set
        assert rebuilt_props == [[{"rationale": "clean"}]]
    finally:
        proj.close()


# ── 4. consistency.recover_from_log custom-only SKOS pre-pass ────────────────


def test_recover_from_log_custom_only_skos_concepts_before_concept_linked(tmp_path: Path):
    scheme_id = deterministic_scheme_id("custom:domains")
    child_id = deterministic_concept_id("custom:domains", "billing")
    parent_id = deterministic_concept_id("custom:domains", "revenue")

    events = [
        {
            "seq": 1,
            "ts": "2026-12-16T00:00:00Z",
            "type": "ConceptSchemeUpserted",
            "id": scheme_id,
            "slug": "custom:domains",
            "role": "topic",
            "governance_mode": "open",
            "title": "Custom Domains",
        },
        # ConceptLinked intentionally appears BEFORE its target ConceptCreated events.
        {
            "seq": 2,
            "ts": "2026-12-16T00:00:01Z",
            "type": "ConceptLinked",
            "src_id": child_id,
            "tgt_id": parent_id,
            "rel_type": "BROADER",
            "rationale": "out-of-order-custom-journal",
            "actor_user_id": "user-1",
            "recorded_by": {"harness": "claude-code", "model": "x"},
        },
        {
            "seq": 3,
            "ts": "2026-12-16T00:00:02Z",
            "type": "ConceptCreated",
            "id": child_id,
            "scheme_id": scheme_id,
            "slug": "billing",
            "pref_label": "Billing",
            "origin": "runtime",
        },
        {
            "seq": 4,
            "ts": "2026-12-16T00:00:03Z",
            "type": "ConceptCreated",
            "id": parent_id,
            "scheme_id": scheme_id,
            "slug": "revenue",
            "pref_label": "Revenue",
            "origin": "runtime",
        },
    ]
    assert journal_needs_shipped_type_schemes(events) is False

    log_dir = tmp_path / "custom_skos_log"
    log_dir.mkdir()
    (log_dir / "events.jsonl").write_text(
        "".join(json.dumps(e) + "\n" for e in events),
        encoding="utf-8",
    )

    proj = _make_proj()
    try:
        proj._wipe_all_nodes(confirm_destructive=True, operation="test recover")
        rec = consistency.recover_from_log(str(log_dir), proj)
        assert rec["recovered"] is True, rec

        edge_rows = proj.g.ro_query(
            "MATCH (c:Concept {id:$child})-[r:BROADER]->(p:Concept {id:$parent}) "
            "RETURN c.slug, p.slug, properties(r)",
            params={"child": child_id, "parent": parent_id},
        ).result_set
        assert edge_rows == [["billing", "revenue", {"rationale": "out-of-order-custom-journal"}]]

        # Custom-only journal must not gratuitously seed shipped type schemes.
        scheme_slugs = [
            row[0]
            for row in proj.g.ro_query(
                "MATCH (s:ConceptScheme) RETURN s.slug ORDER BY s.slug"
            ).result_set
        ]
        assert scheme_slugs == ["custom:domains"]
    finally:
        proj.close()
