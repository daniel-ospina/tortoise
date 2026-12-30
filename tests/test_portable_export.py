"""Tests for open, portable knowledge graph export (#15704).

Covers:
1. JSON-LD 1.1 & Turtle serialization, canonical namespace IRI
   (``https://premiselabs.ai/ns/tortoise/v3#``), full offline ``@context``,
   ``rdflib>=7.6`` parsing, JSON-LD <-> Turtle graph isomorphism, and SPARQL
   fidelity across all 7 entity types, bi-temporal axes, operators/EP
   posteriors/mitigations, D10 two-Source topology, SKOS hooks, and packs.
2. Deterministic serialization, internal-cache stripping (``embedding``,
   ``_searchText``, ``msg_alpha``/``msg_beta``, ``GraphEvent``, raw bytes,
   ``_``/``__`` keys), secret redaction (``tortoise.security.redact_secrets``),
   and ``live_only`` / ``exclude_episodic`` filters.
3. Authoritative keyset-paged Postgres System-of-Record reader
   (``export_snapshot_from_record``) with strict ``(org_id, graph_id)``
   isolation, ``cache_tier='record_only'`` exclusion, and SKOS tables.
4. CLI ``tortoise export`` (``--format``, ``--live-only``, ``--exclude-episodic``,
   ``--no-redact``, ``--no-encrypt``, ``0o600`` mode) and ``tortoise export decrypt``.
5. Hosted API ``GET /v1/organizations/{org_id}/export`` and
   ``GET /v1/graphs/{graph_id}/export`` (authZ-first, headers, rate limit,
   tenant/graph isolation, always-on redaction, audit log, Postgres SOR path).
"""
from __future__ import annotations

import base64
import json
import math
import os
import sqlite3
import stat

import pytest
import rdflib
from rdflib.plugins.sparql.algebra import translateQuery
from rdflib.plugins.sparql.evaluate import evalQuery
from rdflib.plugins.sparql.parser import parseQuery
from rdflib.plugins.sparql.processor import SPARQLResult

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
os.environ.setdefault("RATE_LIMIT_DISABLED", "1")

import tortoise.hosted_api as ha_mod  # noqa: I001
import tortoise.record_projection as rp_mod
from tortoise.__main__ import main as cli_main
from tortoise.export import (
    HEADER_KEYS,
    ExportError,
    artifact_bytes,
    build_portable_artifact,
    export_snapshot_from_record,
    open_portable_or_dump_payload,
    parse_artifact,
)
from tortoise.export_formats import (
    TORTOISE_NS,
    serialize_jsonld,
    serialize_turtle_star,
)
from tortoise.hosted_api import app, get_current_user
from tortoise.sdk import TortoiseSDK
from tests._http_fixtures import (
    patched_tortoise_sdk,
    quiesce_testclient_background_work,
)
from tests._verdict import verdict_client
from tests.fake_control_plane import FakeControlPlane
from tests.test_supabase_control import FREE_TEAM, TOKEN, _key_row, _membership_row

ORG_ID = "org-export-001"
OWNER_UID = "00000000-0000-4000-8000-000000000001"
MEMBER_UID = "00000000-0000-4000-8000-000000000002"
OTHER_UID = "00000000-0000-4000-8000-000000000099"


def _rich_snapshot() -> dict:
    """Build a representative logical dump spanning all layers and edge types."""
    return {
        "format": "tortoise-logical-dump-v1",
        "dump_revision": 2,
        "dumped_at": "2026-12-13T12:00:00+00:00",
        "graph_name": "org_test",
        "node_count": 12,
        "edge_count": 11,
        "nodes": [
            {
                "dump_id": 1,
                "labels": ["Point"],
                "props": {
                    "id": "pt-live",
                    "content": "Service uses postgres://admin:supersecretpw@db.internal:5432/prod and sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123456789ABCDEF",
                    "pointKind": "statement",
                    "status": "live",
                    "confidence": 0.91,
                    "validFrom": "2026-12-01T00:00:00Z",
                    "validFromPrecision": "day",
                    "createdAt": "2026-12-01T00:00:05Z",
                    "embedding": [0.1, 0.2, 0.3],
                    "embedding_vec": [0.1, 0.2, 0.3],
                    "_searchText": "internal search text",
                    "__internal": "must_strip",
                    "raw_bytes": b"secret-binary",
                },
            },
            {
                "dump_id": 2,
                "labels": ["Point"],
                "props": {
                    "id": "pt-superseded",
                    "content": "Old claim with open start and unknown end",
                    "pointKind": "statement",
                    "status": "superseded",
                    "outdated": True,
                    "validToPrecision": "unknown",
                    "createdAt": "2026-11-01T00:00:00Z",
                    "expiredAt": "2026-12-01T00:00:00Z",
                },
            },
            {
                "dump_id": 3,
                "labels": ["Point"],
                "props": {
                    "id": "op-impl-1",
                    "is_operator": True,
                    "op_type": "IMPL",
                    "direction": "->",
                    "label": "supports",
                    "confidence": 0.87,
                    "ep_alpha": 6.5,
                    "ep_beta": 1.5,
                    "c_cal": 0.94,
                    "status": "live",
                },
            },
            {
                "dump_id": 4,
                "labels": ["Subject"],
                "props": {
                    "id": "sub-alice",
                    "name": "Alice",
                    "subjectKind": "naturalPerson",
                    "createdAt": "2026-11-15T00:00:00Z",
                },
            },
            {
                "dump_id": 5,
                "labels": ["Object"],
                "props": {
                    "id": "obj-api",
                    "name": "AuthAPI",
                    "objectKind": "dev:api",
                    "createdAt": "2026-11-16T00:00:00Z",
                    "supersededAt": "2026-12-10T00:00:00Z",
                    "status": "superseded",
                    "kindConceptId": "cpt_api",
                },
            },
            {
                "dump_id": 6,
                "labels": ["Event"],
                "props": {
                    "id": "evt-decision",
                    "eventId": "evt-decision",
                    "eventKind": "decision",
                    "name": "Choose Auth Architecture",
                    "startedAt": "2026-12-02T09:00:00Z",
                    "endedAt": "2026-12-02T10:30:00Z",
                    "capturedAt": "2026-12-02T10:31:00Z",
                    "status": "live",
                },
            },
            {
                "dump_id": 7,
                "labels": ["Source"],
                "props": {
                    "id": "doc-arch",
                    "url": "doc-architecture-v1",
                    "sourceKind": "document",
                    "documentKind": "architectureDoc",
                    "title": "Auth Architecture Doc",
                    "contentHash": "sha256-arch-1",
                    "version": 1,
                    "ingestedAt": "2026-12-01T00:00:00Z",
                },
            },
            {
                "dump_id": 8,
                "labels": ["Source"],
                "props": {
                    "id": "src-gh-1",
                    "url": "https://github.com/premise-labs/tortoise/issues/15704",
                    "sourceKind": "github_issue",
                    "title": "Issue 15704",
                    "contentHash": "sha256-gh-1",
                    "version": 2,
                    "ingestedAt": "2026-12-01T00:00:00Z",
                },
            },
            {
                "dump_id": 9,
                "labels": ["Session"],
                "props": {
                    "id": "sess-1",
                    "is_episodic": True,
                    "harness": "claude",
                    "turn_count": 4,
                    "createdAt": "2026-12-02T08:00:00Z",
                },
            },
            {
                "dump_id": 10,
                "labels": ["Concept"],
                "props": {
                    "id": "cpt_api",
                    "schemeId": "sch_obj",
                    "slug": "dev:api",
                    "prefLabel": "API",
                    "altLabels": ["Web API", "Service API"],
                    "definition": "Programmatic interface",
                    "status": "live",
                    "origin": "pack",
                    "packId": "dev",
                },
            },
            {
                "dump_id": 11,
                "labels": ["GraphEvent"],
                "props": {"seq": 1, "type": "PointCreated", "payload": "{}"},
            },
            {
                "dump_id": 12,
                "labels": ["GraphEventMeta"],
                "props": {"last_seq": 1},
            },
        ],
        "edges": [
            {"src": 3, "dst": 1, "type": "INPUT", "props": {"idx": 0, "label": "premise"}},
            {"src": 3, "dst": 5, "type": "IMPL", "props": {"confidence": 0.87, "msg_alpha": 3.2, "msg_beta": 0.8}},
            {"src": 3, "dst": 6, "type": "mitigated_by", "props": {"weight": 0.4}},
            {"src": 1, "dst": 7, "type": "extractedFrom", "props": {"source_version": "sha256-arch-1"}},
            {"src": 7, "dst": 8, "type": "wasDerivedFrom", "props": {}},
            {"src": 4, "dst": 6, "type": "performs", "props": {}},
            {"src": 4, "dst": 5, "type": "related", "props": {}},
            {"src": 5, "dst": 10, "type": "HAS_KIND", "props": {}},
            {"src": 9, "dst": 1, "type": "CONTAINS", "props": {}},
            {"src": 1, "dst": 2, "type": "CORRECTS", "props": {}},
        ],
        "skos_schemes": [
            {
                "id": "sch_obj",
                "slug": "core:objectTypes",
                "role": "kind",
                "governanceMode": "governed",
                "title": "Object Types",
                "description": "Core and pack object kind concepts",
            }
        ],
        "pack_config": {
            "schema_version": 1,
            "packs": [
                {
                    "namespace": "dev",
                    "version": "0.2.0",
                    "activated": True,
                    "status": "active",
                    "yaml": (
                        "namespace: dev\n"
                        "name: Software Dev\n"
                        "version: 0.2.0\n"
                        "ontology:\n"
                        "  objectKinds:\n"
                        "  - api\n"
                    ),
                }
            ],
        },
    }


# ── 1. Standards parsing, isomorphism, SPARQL, determinism & anti-leakage ───


def _sparql_select(graph: rdflib.Graph, sparql: str) -> list:
    parsed = translateQuery(parseQuery(sparql), None, dict(graph.namespaces()))
    return list(SPARQLResult(evalQuery(graph, parsed, {}, None)))


def test_jsonld_and_turtle_parse_isomorphic_and_queryable():
    snap = _rich_snapshot()
    jld_a = serialize_jsonld(snap)
    jld_b = serialize_jsonld(snap)
    ttl_a = serialize_turtle_star(snap)
    ttl_b = serialize_turtle_star(snap)

    # Deterministic output
    assert jld_a == jld_b
    assert ttl_a == ttl_b

    # Canonical namespace & offline @context
    parsed_json = json.loads(jld_a)
    assert parsed_json["@context"]["tortoise"] == TORTOISE_NS
    assert parsed_json["@context"]["@version"] == 1.1

    # Zero parser errors in rdflib>=7.6 and isomorphic RDF graph
    g_jld: rdflib.Graph = rdflib.Graph()
    g_jld.parse(data=jld_a, format="json-ld")
    g_ttl: rdflib.Graph = rdflib.Graph()
    g_ttl.parse(data=ttl_a, format="turtle")
    assert len(g_jld) > 50
    assert g_jld.isomorphic(g_ttl)

    # SPARQL verifies all entity classes, operators, mitigations, bi-temporal,
    # D10 two-Source topology, SKOS, and pack classes
    q_ops = _sparql_select(g_jld, """
        PREFIX tortoise: <https://premiselabs.ai/ns/tortoise/v3#>
        PREFIX rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#>
        SELECT ?op ?conf ?alpha ?mit WHERE {
            ?op a tortoise:Operator ;
                tortoise:confidence ?conf ;
                tortoise:epAlpha ?alpha ;
                tortoise:mitigatedBy ?mit .
        }
    """)
    assert len(q_ops) == 1
    assert float(q_ops[0][1]) == pytest.approx(0.87)
    assert float(q_ops[0][2]) == pytest.approx(6.5)

    # Ordered operator input reification
    q_inputs = _sparql_select(g_ttl, """
        PREFIX tortoise: <https://premiselabs.ai/ns/tortoise/v3#>
        SELECT ?idx ?target WHERE {
            ?inp a tortoise:OperatorInput ;
                 tortoise:inputIndex ?idx ;
                 tortoise:targetNode ?target .
        }
    """)
    assert len(q_inputs) == 1
    assert int(q_inputs[0][0]) == 0

    # D10 two-Source document topology: Document Source -> Provenance Source
    q_d10 = _sparql_select(g_ttl, """
        PREFIX tortoise: <https://premiselabs.ai/ns/tortoise/v3#>
        PREFIX bibo: <http://purl.org/ontology/bibo/>
        PREFIX prov: <http://www.w3.org/ns/prov#>
        PREFIX pav: <http://purl.org/pav/>
        SELECT ?doc ?src ?url WHERE {
            ?doc a bibo:Document ;
                 prov:wasDerivedFrom ?src .
            ?src a tortoise:Source ;
                 pav:retrievedFrom ?url .
        }
    """)
    assert len(q_d10) == 1
    assert str(q_d10[0][2]) == "https://github.com/premise-labs/tortoise/issues/15704"

    # SKOS ConceptScheme + Concept + HAS_KIND
    q_skos = _sparql_select(g_jld, """
        PREFIX skos: <http://www.w3.org/2004/02/skos/core#>
        PREFIX tortoise: <https://premiselabs.ai/ns/tortoise/v3#>
        SELECT ?obj ?pref ?schemeTitle WHERE {
            ?obj a tortoise:Object ;
                 tortoise:hasKind ?c .
            ?c a skos:Concept ;
               skos:prefLabel ?pref ;
               skos:inScheme ?s .
            ?s a skos:ConceptScheme .
        }
    """)
    assert len(q_skos) == 1
    assert str(q_skos[0][1]) == "API"

    # Active pack kind class definition
    q_pack = _sparql_select(g_ttl, """
        PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
        PREFIX tortoise: <https://premiselabs.ai/ns/tortoise/v3#>
        SELECT ?cls WHERE {
            ?cls rdfs:subClassOf tortoise:Object ;
                 rdfs:label "dev:api" .
        }
    """)
    assert len(q_pack) == 1


def test_internal_caches_stripped_and_secrets_redacted_by_default():
    snap = _rich_snapshot()
    jld = serialize_jsonld(snap)
    ttl = serialize_turtle_star(snap)

    for text in (jld, ttl):
        # Secrets redacted by default
        assert "sk-ant-api03-" not in text
        assert "supersecretpw" not in text
        assert "[REDACTED:anthropic_api_key]" in text
        assert "[REDACTED:connection_url]" in text
        # Internal caches & bookkeeping excluded
        for leaked in (
            "embedding_vec",
            # ⛔ `"embedding"` could never match a leak: the emitted key is
            # `tortoise:embedding` (mutation pass, DEAD row). The bare name can.
            "embedding",
            "_searchText",
            "internal search text",
            "msg_alpha",
            "msg_beta",
            "__internal",
            "must_strip",
            "secret-binary",
            "GraphEventMeta",
            "PointCreated",
        ):
            assert leaked not in text

    # CLI opt-out (--no-redact) keeps literal text when explicitly requested
    jld_raw = serialize_jsonld(snap, redact=False)
    assert "sk-ant-api03-" in jld_raw
    assert "supersecretpw" in jld_raw


def test_live_only_and_exclude_episodic_filters():
    from tortoise.export import serialize_export

    snap = _rich_snapshot()
    jld_live = serialize_jsonld(snap, live_only=True)
    assert "pt-live" in jld_live
    assert "pt-superseded" not in jld_live
    assert "obj-api" not in jld_live

    jld_no_ep = serialize_jsonld(snap, exclude_episodic=True)
    assert "sess-1" not in jld_no_ep
    assert "tortoise:contains" not in jld_no_ep
    assert "pt-live" in jld_no_ep

    # Explicit type assignments outlive eviction of their owner. Even a
    # disconnected assignment can identify an excluded session or turn.
    scoped = {
        "nodes": [
            {"dump_id": 1, "labels": ["Point"],
             "props": {"id": "kept", "kindConceptId": "visible-type"}},
            {"dump_id": 2, "labels": ["Source"],
             "props": {"id": "hidden-source", "sourceKind": "agentSession",
                       "url": "session:private", "status": "retracted"}},
            {"dump_id": 3, "labels": ["Meta"],
             "props": {"key": "skos:Source:hidden-source", "kind": "private-type",
                       "sourceUrl": "session:private"}},
            {"dump_id": 4, "labels": ["Meta"],
             "props": {"key": "skos:Point:evicted-turn", "kind": "private-turn"}},
            {"dump_id": 5, "labels": ["Meta"],
             "props": {"key": "skos:catalog", "value": "public-data"}},
        ],
        "edges": [],
    }
    backup, _ = serialize_export(scoped, fmt="tortoise", redact=False)
    assert json.loads(backup) == scoped
    for fmt in ("jsonld", "turtle", "tortoise"):
        for scope in ({"live_only": True}, {"exclude_episodic": True}):
            raw, stats = serialize_export(scoped, fmt=fmt, redact=False, **scope)
            assert stats["node_count"] == 2, (fmt, scope)
            assert b"visible-type" in raw and b"public-data" in raw
            for private in (b"hidden-source", b"session:private", b"evicted-turn", b"private-type"):
                assert private not in raw, (fmt, scope, private)
        if fmt != "tortoise":
            raw, stats = serialize_export(scoped, fmt=fmt)
            assert stats["node_count"] == 3 and b"private-type" not in raw


# ── 2. Authoritative Postgres System-of-Record reader ────────────────────────


class _PgLikeCursor:
    """Adapter translating %s placeholders to SQLite ? for local SOR tests."""

    def __init__(self, conn: sqlite3.Connection):
        self._conn = conn
        self._cur = conn.cursor()
        self.description = None

    def execute(self, sql: str, params=()):
        q = sql.replace("public.", "").replace("%s", "?")
        self._cur.execute(q, tuple(params))
        self.description = self._cur.description

    def fetchone(self):
        return self._cur.fetchone()

    def fetchall(self):
        return self._cur.fetchall()


class _PgLikeConn:
    def __init__(self, conn: sqlite3.Connection):
        self._conn = conn

    def cursor(self):
        return _PgLikeCursor(self._conn)


def _init_record_sqlite() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE node_identity (
            org_id TEXT, graph_id TEXT, node_label TEXT, node_key TEXT
        );
        CREATE TABLE point (
            org_id TEXT, graph_id TEXT, node_key TEXT, id TEXT, content TEXT,
            point_kind TEXT, status TEXT, cache_tier TEXT DEFAULT 'graph',
            is_operator INTEGER DEFAULT 0, op_type TEXT, direction TEXT,
            valid_from TEXT, valid_to TEXT, created_at TEXT, expired_at TEXT,
            baseline_source TEXT, baseline_alpha REAL, baseline_beta REAL,
            kind_concept_id TEXT, props TEXT DEFAULT '{}'
        );
        CREATE TABLE subject (
            org_id TEXT, graph_id TEXT, node_key TEXT, id TEXT, name TEXT,
            subject_kind TEXT, created_at TEXT, superseded_by TEXT, superseded_at TEXT,
            kind_concept_id TEXT, props TEXT DEFAULT '{}'
        );
        CREATE TABLE object (
            org_id TEXT, graph_id TEXT, node_key TEXT, id TEXT, name TEXT,
            object_kind TEXT, created_at TEXT, superseded_by TEXT, superseded_at TEXT,
            kind_concept_id TEXT, props TEXT DEFAULT '{}'
        );
        CREATE TABLE event (
            org_id TEXT, graph_id TEXT, node_key TEXT, id TEXT, event_id TEXT,
            event_kind TEXT, name TEXT, started_at TEXT, ended_at TEXT,
            captured_at TEXT, kind_concept_id TEXT, props TEXT DEFAULT '{}'
        );
        CREATE TABLE source (
            org_id TEXT, graph_id TEXT, node_key TEXT, id TEXT, url TEXT,
            source_kind TEXT, document_kind TEXT, content_hash TEXT, version INTEGER,
            ingested_at TEXT, title TEXT, kind_concept_id TEXT, genre_concept_id TEXT,
            props TEXT DEFAULT '{}'
        );
        CREATE TABLE session (
            org_id TEXT, graph_id TEXT, node_key TEXT, id TEXT, created_at TEXT,
            turn_count INTEGER, is_episodic INTEGER, harness TEXT, props TEXT DEFAULT '{}'
        );
        CREATE TABLE relation (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            org_id TEXT, graph_id TEXT, rel_type TEXT,
            src_label TEXT, src_key TEXT, tgt_label TEXT, tgt_key TEXT,
            idx INTEGER DEFAULT 0, direction TEXT, confidence REAL, weight REAL,
            label TEXT, source_version TEXT, props TEXT DEFAULT '{}'
        );
        CREATE TABLE concept_scheme (
            org_id TEXT, graph_id TEXT, id TEXT, slug TEXT, role TEXT,
            governance_mode TEXT, title TEXT, description TEXT,
            created_at TEXT, updated_at TEXT
        );
        CREATE TABLE concept (
            org_id TEXT, graph_id TEXT, node_key TEXT, id TEXT, scheme_id TEXT,
            slug TEXT, pref_label TEXT, alt_labels TEXT, definition TEXT,
            status TEXT, origin TEXT, pack_id TEXT, behavior TEXT,
            superseded_by TEXT, superseded_at TEXT, created_at TEXT, updated_at TEXT,
            props TEXT DEFAULT '{}'
        );
    """)
    return conn


def test_export_snapshot_from_record_keyset_paged_and_tenant_isolated(monkeypatch):
    conn = _init_record_sqlite()
    # Tenant A, graph g-a (5 points -> forces 3 pages at page_size=2 + 1 record_only turn)
    for i in range(5):
        pid = f"pt-a-{i}"
        conn.execute(
            "INSERT INTO node_identity VALUES ('org-a', 'g-a', 'Point', ?)", (pid,)
        )
        conn.execute(
            "INSERT INTO point (org_id, graph_id, node_key, id, content, point_kind, status, cache_tier) "
            "VALUES ('org-a', 'g-a', ?, ?, ?, 'statement', 'live', 'graph')",
            (pid, pid, f"Claim {i}"),
        )
    # Record-only raw turn in org-a/g-a: the record is its ONLY home (§9.1 keeps it
    # out of the graph), so the SOR export must CARRY it — dropping it silently lost
    # the only copy of the tenant's captured turns (review P1). `--exclude-episodic`
    # is the caller's way to omit it.
    conn.execute("INSERT INTO node_identity VALUES ('org-a', 'g-a', 'Point', 'turn-1')")
    conn.execute(
        "INSERT INTO point (org_id, graph_id, node_key, id, content, point_kind, status, cache_tier) "
        "VALUES ('org-a', 'g-a', 'turn-1', 'turn-1', 'raw turn', 'turn', 'live', 'record_only')"
    )
    conn.execute("INSERT INTO node_identity VALUES ('org-a', 'g-a', 'Session', 'sess-a')")
    conn.execute(
        "INSERT INTO session (org_id, graph_id, node_key, id, is_episodic) VALUES ('org-a', 'g-a', 'sess-a', 'sess-a', 1)"
    )
    conn.execute(
        "INSERT INTO relation (org_id, graph_id, rel_type, src_label, src_key, tgt_label, tgt_key, idx) "
        "VALUES ('org-a', 'g-a', 'CONTAINS', 'Session', 'sess-a', 'Point', 'turn-1', 0)"
    )

    # SKOS ConceptScheme + Concept + Object + HAS_KIND + TAGGED in org-a/g-a
    conn.execute(
        "INSERT INTO concept_scheme VALUES ('org-a', 'g-a', 'sch-1', 'core:objectTypes', 'kind', 'open', 'Object Types', 'Desc', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z')"
    )
    conn.execute("INSERT INTO node_identity VALUES ('org-a', 'g-a', 'Concept', 'cpt-1')")
    conn.execute(
        "INSERT INTO concept (org_id, graph_id, node_key, id, scheme_id, slug, pref_label, alt_labels, status, origin) "
        "VALUES ('org-a', 'g-a', 'cpt-1', 'cpt-1', 'sch-1', 'core:rule', 'Rule', '[\"Policy\"]', 'live', 'core')"
    )
    conn.execute("INSERT INTO node_identity VALUES ('org-a', 'g-a', 'Object', 'obj-a')")
    conn.execute(
        "INSERT INTO object (org_id, graph_id, node_key, id, name, object_kind, kind_concept_id) "
        "VALUES ('org-a', 'g-a', 'obj-a', 'obj-a', 'AuthRule', 'rule', 'cpt-1')"
    )
    conn.execute(
        "INSERT INTO relation (org_id, graph_id, rel_type, src_label, src_key, tgt_label, tgt_key, idx) "
        "VALUES ('org-a', 'g-a', 'HAS_KIND', 'Object', 'obj-a', 'Concept', 'cpt-1', 0)"
    )
    conn.execute(
        "INSERT INTO relation (org_id, graph_id, rel_type, src_label, src_key, tgt_label, tgt_key, idx) "
        "VALUES ('org-a', 'g-a', 'TAGGED', 'Point', 'pt-a-0', 'Concept', 'cpt-1', 0)"
    )

    # Foreign tenant (org-b) & sibling graph (org-a/g-other) — must NEVER leak
    conn.execute("INSERT INTO node_identity VALUES ('org-b', 'g-b', 'Point', 'pt-secret-b')")
    conn.execute(
        "INSERT INTO point (org_id, graph_id, node_key, id, content, point_kind, status, cache_tier) "
        "VALUES ('org-b', 'g-b', 'pt-secret-b', 'pt-secret-b', 'FOREIGN TENANT SECRET', 'statement', 'live', 'graph')"
    )
    conn.execute("INSERT INTO node_identity VALUES ('org-a', 'g-other', 'Point', 'pt-other-graph')")
    conn.execute(
        "INSERT INTO point (org_id, graph_id, node_key, id, content, point_kind, status, cache_tier) "
        "VALUES ('org-a', 'g-other', 'pt-other-graph', 'pt-other-graph', 'OTHER GRAPH SECRET', 'statement', 'live', 'graph')"
    )
    conn.commit()

    seen_scopes: list[str] = []

    def _scope(c, oid):
        seen_scopes.append(oid)
        return c.cursor()

    monkeypatch.setattr(rp_mod, "scope_connection", _scope)

    snap = export_snapshot_from_record(_PgLikeConn(conn), "org-a", "g-a", page_size=2)
    assert seen_scopes == ["org-a"]
    assert snap["source_store"] == "postgres_record"
    assert snap["excluded_node_count"] == 0
    assert snap["skipped_edge_count"] == 0
    # 5 Points + 1 record-only turn + 1 Session + 1 Object + 1 Concept = 9 nodes
    assert snap["node_count"] == 9
    # HAS_KIND + TAGGED + CONTAINS (to the carried turn) = 3 edges
    assert snap["edge_count"] == 3
    assert len(snap["skos_schemes"]) == 1

    jld = serialize_jsonld(snap)
    ttl = serialize_turtle_star(snap)
    assert "FOREIGN TENANT SECRET" not in jld
    assert "OTHER GRAPH SECRET" not in jld
    assert "raw turn" in jld
    assert "Claim 4" in jld
    # …and the caller can still drop it explicitly.
    assert "raw turn" not in serialize_jsonld(snap, exclude_episodic=True)
    g1 = rdflib.Graph().parse(data=jld, format="json-ld")
    g2 = rdflib.Graph().parse(data=ttl, format="turtle")
    assert g1.isomorphic(g2)

    with pytest.raises(ExportError):
        export_snapshot_from_record(_PgLikeConn(conn), "", "g-a")
    with pytest.raises(ExportError):
        export_snapshot_from_record(_PgLikeConn(conn), "org-a", "")


# ── 3. CLI export + decrypt + 0o600 permissions ─────────────────────────────


def _seed_sdk_graph(sdk: TortoiseSDK) -> tuple[str, str]:
    live_pt = sdk._create_point(
        "statement",
        "Secret token sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123456789ABCDEF",
        confidence=0.9,
    )
    old_pt = sdk._create_point("statement", "Old superseded claim")
    new_pt = sdk._create_point("statement", "Replacement claim")
    # #16672: lock in supersession directly so --live-only tests terminal exclusion
    # rather than an unlocked probabilistic challenge carrying supersessionTargetId.
    sdk._supersede_point(old_pt["id"], new_pt["id"], _bypass_probabilistic_gate=True)
    sdk._capture_session(
        [{"role": "user", "content": "Episodic session turn"}],
        session_id="sess-cli-1",
    )
    return live_pt["id"], old_pt["id"]


def test_cli_export_jsonld_encrypted_0600_and_decrypt_roundtrip(
    tmp_path, capsys, monkeypatch
):
    monkeypatch.delenv("TORTOISE_BACKUP_KEY", raising=False)

    db_path = str(tmp_path / "cli_enc.db")
    sdk = TortoiseSDK(db_path=db_path)
    try:
        live_id, old_id = _seed_sdk_graph(sdk)
    finally:
        sdk.close()

    enc_out = tmp_path / "export.jsonld.tortoise"
    rc = cli_main([
        "export",
        "--db", db_path,
        "--format", "jsonld",
        "--live-only",
        "--exclude-episodic",
        "--output", str(enc_out),
    ])
    assert rc == 0
    captured = capsys.readouterr()
    summary = json.loads(captured.out.strip())
    assert summary["encrypted"] is True
    assert summary["content_format"] == "jsonld"
    assert summary["live_only"] is True
    assert summary["exclude_episodic"] is True
    assert summary["redacted"] is True
    assert summary["redaction_total"] >= 1
    assert "key_b64" in summary

    # Strict 0o600 permissions and clear header carries zero graph content
    assert stat.S_IMODE(enc_out.stat().st_mode) == 0o600
    raw_art = json.loads(enc_out.read_text(encoding="utf-8"))
    header = {k: raw_art[k] for k in HEADER_KEYS}
    assert live_id not in json.dumps(header)

    # Wrong key fails closed
    wrong_key = base64.b64encode(os.urandom(32)).decode()
    bad_dec = tmp_path / "bad.jsonld"
    rc_bad = cli_main([
        "export", "decrypt", str(enc_out),
        "--key", wrong_key,
        "--output", str(bad_dec),
    ])
    assert rc_bad == 1
    assert not bad_dec.exists()

    # Correct key decrypts to valid JSON-LD 1.1 with 0o600 permissions
    dec_out = tmp_path / "plain.jsonld"
    rc_ok = cli_main([
        "export", "decrypt", str(enc_out),
        "--key", summary["key_b64"],
        "--output", str(dec_out),
    ])
    assert rc_ok == 0
    capsys.readouterr()
    assert stat.S_IMODE(dec_out.stat().st_mode) == 0o600

    # `--no-json` given BEFORE the subcommand reaches it (a duplicated flag on the
    # `decrypt` subparser used to overwrite it with its own `default=True`).
    rc_human = cli_main([
        "export", "--no-json", "decrypt", str(enc_out),
        "--key", summary["key_b64"],
        "--output", str(tmp_path / "plain2.jsonld"),
    ])
    assert rc_human == 0
    human = capsys.readouterr()
    assert human.out.lstrip().startswith("Decrypted"), human.out
    assert not human.out.lstrip().startswith("{")
    text = dec_out.read_text(encoding="utf-8")
    assert live_id in text
    assert old_id not in text
    assert "sess-cli-1" not in text
    assert "sk-ant-api03-" not in text
    assert "[REDACTED:anthropic_api_key]" in text
    parsed_g = rdflib.Graph().parse(data=text, format="json-ld")
    assert len(parsed_g) > 0

    # Tampered blob fails closed
    tampered = dict(raw_art)
    tampered["blob_sha256"] = "0" * 64
    tampered_path = tmp_path / "tampered.tortoise"
    tampered_path.write_text(json.dumps(tampered), encoding="utf-8")
    with pytest.raises(ExportError, match="blob_sha256 mismatch"):
        open_portable_or_dump_payload(
            parse_artifact(tampered_path.read_bytes()),
            key=base64.b64decode(summary["key_b64"]),
        )


def test_cli_export_turtle_no_encrypt_and_no_redact(
    tmp_path, capsys, monkeypatch
):
    db_path = str(tmp_path / "cli_plain.db")
    sdk = TortoiseSDK(db_path=db_path)
    try:
        _seed_sdk_graph(sdk)
    finally:
        sdk.close()
    ttl_out = tmp_path / "plain.ttl"
    rc = cli_main([
        "export",
        "--db", db_path,
        "--format", "turtle",
        "--no-encrypt",
        "--no-redact",
        "--output", str(ttl_out),
    ])
    assert rc == 0
    captured = capsys.readouterr()
    assert "WARNING" in captured.err
    assert stat.S_IMODE(ttl_out.stat().st_mode) == 0o600
    ttl_text = ttl_out.read_text(encoding="utf-8")
    assert "sk-ant-api03-" in ttl_text
    g = rdflib.Graph().parse(data=ttl_text, format="turtle")
    assert len(g) > 0


def test_cli_export_redaction_defaults_by_format(tmp_path, capsys, monkeypatch):
    """Redaction is for PUBLICATION; the DR/logical dump restores faithfully."""
    monkeypatch.delenv("TORTOISE_BACKUP_KEY", raising=False)
    secret_row = "postgres://admin:pw-do-not-scrub-me@db:5432/prod"
    db_path = str(tmp_path / "redaction.db")
    sdk = TortoiseSDK(db_path=db_path)
    try:
        sdk._create_point("statement", secret_row)
    finally:
        sdk.close()

    # Default format `tortoise` is the selfhost->hosted migration / DR artifact: it
    # must NOT silently mutate the user's content (the artifact is the only copy).
    dump_out = tmp_path / "dump.tortoise"
    assert cli_main([
        "export", "--db", db_path, "--no-encrypt", "--output", str(dump_out),
    ]) == 0
    capsys.readouterr()
    dump_artifact = json.loads(dump_out.read_text(encoding="utf-8"))
    dump_payload = base64.b64decode(dump_artifact["blob_b64"]).decode("utf-8")
    assert "pw-do-not-scrub-me" in dump_payload

    # The portable sharing format redacts by default, and SAYS SO on stderr.
    jld_out = tmp_path / "share.jsonld"
    assert cli_main([
        "export", "--db", db_path, "--format", "jsonld", "--no-encrypt",
        "--output", str(jld_out),
    ]) == 0
    captured = capsys.readouterr()
    jld_text = jld_out.read_text(encoding="utf-8")
    assert "pw-do-not-scrub-me" not in jld_text
    assert "[REDACTED:connection_url]" in jld_text
    assert "redacted in this export" in captured.err

    # …and `--no-redact` keeps the credentials in the sharing format.
    raw_out = tmp_path / "share-raw.jsonld"
    assert cli_main([
        "export", "--db", db_path, "--format", "jsonld", "--no-encrypt",
        "--no-redact", "--output", str(raw_out),
    ]) == 0
    capsys.readouterr()
    assert "pw-do-not-scrub-me" in raw_out.read_text(encoding="utf-8")


def test_turtle_stays_parseable_for_an_unknown_property_key_ending_in_a_dot():
    """A free-form property key must never make the whole Turtle document invalid."""
    snapshot = {
        "nodes": [
            {
                "labels": ["Point"],
                "props": {"id": "pt-dot", "content": "ok", "foo.": "bar"},
            }
        ],
        "edges": [],
    }
    text = serialize_turtle_star(snapshot)
    assert len(rdflib.Graph().parse(data=text, format="turtle")) > 0


# ── 4. Hosted API (org + per-graph export, authZ, headers, isolation, audit) ─


@pytest.fixture
def hosted_export_client(tmp_path, monkeypatch):
    import tortoise.supabase_control as sc

    quiesce_testclient_background_work(monkeypatch)
    fake = FakeControlPlane({"organizations": [], "api_keys": [],
                             "org_memberships": [], "invitations": [], "graphs": []})
    monkeypatch.setenv("SUPABASE_URL", "https://test.supabase.co")
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "svc_role_key_test")
    monkeypatch.setenv("TORTOISE_CONTROL_PLANE", "supabase")
    monkeypatch.setattr(sc, "get_control_plane", lambda: fake)
    db_path = str(tmp_path / "hosted.db")
    monkeypatch.setenv("TORTOISE_DB_PATH", db_path)

    fake.seed("organizations", [dict(FREE_TEAM, id=ORG_ID, graph_name=f"org_{ORG_ID}")])
    fake.seed("org_memberships", [
        _membership_row(org_id=ORG_ID, user_id=OWNER_UID, role="owner"),
        _membership_row(org_id=ORG_ID, user_id=MEMBER_UID, role="member"),
    ])
    fake.seed("graphs", [
        {
            "id": "g-default-1",
            "org_id": ORG_ID,
            "name": "default",
            "kind": "default",
            "namespace": f"org_{ORG_ID}",
            "status": "active",
            "created_at": "2026-12-01T00:00:00Z",
        },
        {
            "id": "g-custom-2",
            "org_id": ORG_ID,
            "name": "research",
            "kind": "custom",
            "namespace": f"org_{ORG_ID}_g-custom-2",
            "status": "active",
            "created_at": "2026-12-01T00:00:00Z",
        },
        {
            "id": "g-other-org",
            "org_id": "other-org",
            "name": "other",
            "kind": "default",
            "namespace": "org_other-org",
            "status": "active",
            "created_at": "2026-12-01T00:00:00Z",
        },
    ])

    audit_events: list[dict] = []

    async def _cap_audit(request, org_id, operation, **kwargs):
        audit_events.append({"org_id": org_id, "operation": operation, **kwargs})

    monkeypatch.setattr(ha_mod, "_async_audit", _cap_audit)

    from datetime import UTC, datetime, timedelta
    fresh_signin = (datetime.now(UTC) - timedelta(seconds=30)).isoformat()
    monkeypatch.setattr(
        ha_mod, "_identity_admin_user",
        lambda uid: {"id": uid, "last_sign_in_at": fresh_signin},
    )

    with patched_tortoise_sdk(db_path), verdict_client(app) as tc:
        yield tc, fake, db_path, audit_events
    app.dependency_overrides.clear()


def test_hosted_export_org_and_graph_formats_authz_headers_and_redaction(hosted_export_client):
    tc, _fake, db_path, audit_events = hosted_export_client

    # Seed default graph + custom graph via TortoiseSDK
    sdk_def = TortoiseSDK(db_path=db_path, namespace=ORG_ID)
    hosted_pt = sdk_def._create_point(
        "statement",
        "Token sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123456789ABCDEF",
    )
    sdk_def.close()

    sdk_custom = TortoiseSDK(db_path=db_path, namespace=f"{ORG_ID}_g-custom-2")
    custom_pt = sdk_custom._create_point("statement", "Custom graph knowledge")
    sdk_custom.close()

    pt_hosted_id = hosted_pt["id"]
    pt_custom_id = custom_pt["id"]

    # Non-owner / stranger -> 403 (authZ-first, no existence oracle)
    app.dependency_overrides[get_current_user] = lambda: {"user_id": MEMBER_UID}
    assert tc.get(f"/v1/organizations/{ORG_ID}/export?format=jsonld").status_code == 403
    assert tc.get(f"/v1/graphs/g-custom-2/export?org_id={ORG_ID}&format=turtle").status_code == 403
    assert tc.get("/v1/graphs/nonexistent/export?org_id=unknown-org&format=jsonld").status_code == 403

    # Owner gets JSON-LD 1.1 + security headers + redacted secret
    app.dependency_overrides[get_current_user] = lambda: {"user_id": OWNER_UID}
    r_jld = tc.get(f"/v1/organizations/{ORG_ID}/export?format=jsonld")
    assert r_jld.status_code == 200, r_jld.text
    assert r_jld.headers["cache-control"] == "no-store, private"
    assert r_jld.headers["pragma"] == "no-cache"
    assert r_jld.headers["x-content-type-options"] == "nosniff"
    assert r_jld.headers["content-disposition"].startswith("attachment; filename=")
    assert r_jld.headers["content-type"].startswith("application/ld+json")
    assert "sk-ant-api03-" not in r_jld.text
    assert "[REDACTED:anthropic_api_key]" in r_jld.text
    assert pt_custom_id not in r_jld.text
    assert pt_hosted_id in r_jld.text
    g_jld = rdflib.Graph().parse(data=r_jld.text, format="json-ld")
    assert len(g_jld) > 0

    # Per-graph export (custom graph) in Turtle + tenant isolation (other org graph -> 404)
    r_ttl = tc.get(f"/v1/graphs/g-custom-2/export?org_id={ORG_ID}&format=turtle")
    assert r_ttl.status_code == 200, r_ttl.text
    assert r_ttl.headers["cache-control"] == "no-store, private"
    assert r_ttl.headers["x-content-type-options"] == "nosniff"
    assert pt_custom_id in r_ttl.text
    assert pt_hosted_id not in r_ttl.text
    g_ttl = rdflib.Graph().parse(data=r_ttl.text, format="turtle")
    assert len(g_ttl) > 0

    # Cross-org graph access refused (404 for owner of ORG_ID probing other-org's graph)
    assert tc.get(f"/v1/graphs/g-other-org/export?org_id={ORG_ID}&format=jsonld").status_code == 404

    # Enriched audit trail
    assert any(
        e["operation"] == "team_export" and e["detail"].get("status") == "allowed"
        and e["detail"].get("reason") == "allowed"
        and e["detail"].get("format") == "jsonld"
        and e["detail"].get("redacted") is True
        for e in audit_events
    )
    assert any(
        e["operation"] == "graph_export" and e["resource_id"] == "g-custom-2"
        and e["detail"].get("status") == "allowed"
        and e["detail"].get("reason") == "allowed"
        and e["detail"].get("format") == "turtle"
        for e in audit_events
    )


def test_hosted_export_uses_postgres_sor_when_armed(hosted_export_client, monkeypatch):
    tc, _, _, _ = hosted_export_client
    conn = _init_record_sqlite()
    conn.execute("INSERT INTO node_identity VALUES (?, 'g-custom-2', 'Point', 'pt-sor-1')", (ORG_ID,))
    conn.execute(
        "INSERT INTO point (org_id, graph_id, node_key, id, content, point_kind, status, cache_tier) "
        "VALUES (?, 'g-custom-2', 'pt-sor-1', 'pt-sor-1', 'From authoritative Postgres SOR', 'statement', 'live', 'graph')",
        (ORG_ID,),
    )
    conn.commit()

    # ⛔ ARMED BY THE DECLARED RUNG, NOT BY A DSN (#15704 review, P2). This test used
    # to monkeypatch `tortoise.record_writer.record_dsn` — which is NOT the question the
    # reader must ask: a configured DSN says a record exists, while
    # `event_record.reads_from_record()` says the record is what serves. On
    # `record_read`/`record_only` a resolution fault used to fall through to the graph
    # and answer 200; the rung is now the seam, so the test arms the rung.
    monkeypatch.setenv("TORTOISE_RECORD_GRAPH_EVENT_MODE", "record_read")
    monkeypatch.setattr("tortoise.event_record.open_record_for_read", lambda: _PgLikeConn(conn))
    monkeypatch.setattr(rp_mod, "scope_connection", lambda c, oid: c.cursor())

    app.dependency_overrides[get_current_user] = lambda: {"user_id": OWNER_UID}
    r = tc.get(f"/v1/graphs/g-custom-2/export?org_id={ORG_ID}&format=jsonld")
    assert r.status_code == 200, r.text
    assert "From authoritative Postgres SOR" in r.text
    assert len(rdflib.Graph().parse(data=r.text, format="json-ld")) > 0


def test_hosted_graph_export_rate_limited(hosted_export_client, monkeypatch):
    tc, _, _, _ = hosted_export_client
    monkeypatch.delenv("RATE_LIMIT_DISABLED", raising=False)
    monkeypatch.setitem(ha_mod._SENSITIVE_OP_LIMITS, "export", 2)
    ha_mod._SENSITIVE_BUCKETS.clear()
    try:
        app.dependency_overrides[get_current_user] = lambda: {"user_id": MEMBER_UID}
        assert tc.get(f"/v1/graphs/g-custom-2/export?org_id={ORG_ID}&format=jsonld").status_code == 403
        assert tc.get(f"/v1/graphs/g-custom-2/export?org_id={ORG_ID}&format=turtle").status_code == 403
        r_429 = tc.get(f"/v1/graphs/g-custom-2/export?org_id={ORG_ID}&format=jsonld")
        assert r_429.status_code == 429
        assert "Retry-After" in r_429.headers
    finally:
        ha_mod._SENSITIVE_BUCKETS.clear()


def test_hosted_export_requires_fresh_step_up_and_ignores_client_flags(
    hosted_export_client, monkeypatch
):
    """#17584: both export routes fail closed on a stale interactive session.

    Client-supplied freshness hints (header / query / cookie) are never trusted:
    the gate reads the server-verified GoTrue sign-in timestamp only.
    """
    tc, _fake, _db_path, audit_events = hosted_export_client
    stale = "2020-01-01T00:00:00+00:00"
    monkeypatch.setattr(
        ha_mod, "_identity_admin_user",
        lambda uid: {"id": uid, "last_sign_in_at": stale},
    )
    app.dependency_overrides[get_current_user] = lambda: {"user_id": OWNER_UID}
    for url in (
        f"/v1/organizations/{ORG_ID}/export?format=jsonld&reauth_fresh=1",
        f"/v1/graphs/g-custom-2/export?org_id={ORG_ID}&format=turtle&reauth_fresh=1",
    ):
        r = tc.get(url, headers={
            "X-Reauth-Fresh": "1",
            "X-Auth-Time": "2099-01-01T00:00:00Z",
            "Cookie": "reauth_fresh=1; reauth_at=2099-01-01T00:00:00Z",
        })
        assert r.status_code == 403, r.text
        body = r.json()
        assert body["code"] == "REAUTH_REQUIRED"
        assert body["max_age_seconds"] == 900
        assert body["detail"]["code"] == "REAUTH_REQUIRED"
        assert "REAUTH_REQUIRED" in body["detail"]["message"]

    refused = [e for e in audit_events if e["detail"].get("status") == "refused"]
    assert len(refused) == 2
    assert {e["operation"] for e in refused} == {"team_export", "graph_export"}
    assert all(e["actor_user_id"] == OWNER_UID for e in refused)
    assert all(e["detail"]["reason"] == "reauth_required" for e in refused)
    assert all(e["detail"]["reauth_at"] == stale for e in refused)
    assert {e["detail"]["format"] for e in refused} == {"jsonld", "turtle"}
    assert any(e["detail"]["graph_id"] == "g-custom-2" for e in refused)

    # Missing server-verified timestamp also fails closed.
    monkeypatch.setattr(ha_mod, "_identity_admin_user", lambda uid: None)
    r = tc.get(f"/v1/organizations/{ORG_ID}/export?format=jsonld")
    assert r.status_code == 403
    assert r.json()["code"] == "REAUTH_REQUIRED"


def test_hosted_export_step_up_window(hosted_export_client, monkeypatch):
    """#17584: inside the 15-minute step-up window succeeds; outside refuses."""
    from datetime import UTC, datetime, timedelta

    tc, _fake, _db_path, audit_events = hosted_export_client
    app.dependency_overrides[get_current_user] = lambda: {"user_id": OWNER_UID}

    def _admin_at(seconds_ago):
        ts = (datetime.now(UTC) - timedelta(seconds=seconds_ago)).isoformat()
        return lambda uid: {"id": uid, "last_sign_in_at": ts}, ts

    fresh_admin, fresh_ts = _admin_at(850)
    monkeypatch.setattr(ha_mod, "_identity_admin_user", fresh_admin)
    r = tc.get(f"/v1/organizations/{ORG_ID}/export?format=jsonld")
    assert r.status_code == 200, r.text
    r = tc.get(f"/v1/graphs/g-custom-2/export?org_id={ORG_ID}&format=turtle")
    assert r.status_code == 200, r.text
    allowed = [e for e in audit_events if e["detail"].get("status") == "allowed"]
    assert len(allowed) == 2
    assert all(e["detail"]["reauth_at"] == fresh_ts for e in allowed)
    assert all(e["detail"]["reason"] == "allowed" for e in allowed)
    by_op = {e["operation"]: e["detail"] for e in allowed}
    assert by_op["team_export"]["graph_id"] is None
    assert by_op["graph_export"]["graph_id"] == "g-custom-2"

    stale_admin, _ = _admin_at(950)
    monkeypatch.setattr(ha_mod, "_identity_admin_user", stale_admin)
    r = tc.get(f"/v1/graphs/g-custom-2/export?org_id={ORG_ID}&format=turtle")
    assert r.status_code == 403
    assert r.json()["code"] == "REAUTH_REQUIRED"


def test_hosted_export_forbids_non_owner_with_typed_code(hosted_export_client, monkeypatch):
    """#17584: non-owner gets 403 EXPORT_FORBIDDEN even with a fresh session,
    and still EXPORT_FORBIDDEN (not REAUTH_REQUIRED) when the session is stale."""
    tc, _fake, _db_path, audit_events = hosted_export_client
    monkeypatch.setattr(
        ha_mod, "_identity_admin_user",
        lambda uid: {"id": uid, "last_sign_in_at": "2020-01-01T00:00:00+00:00"},
    )
    app.dependency_overrides[get_current_user] = lambda: {"user_id": MEMBER_UID}
    for url in (
        f"/v1/organizations/{ORG_ID}/export?format=jsonld",
        f"/v1/graphs/g-custom-2/export?org_id={ORG_ID}&format=turtle",
    ):
        r = tc.get(url)
        assert r.status_code == 403, r.text
        assert r.json()["detail"]["error_code"] == "EXPORT_FORBIDDEN"
    forbidden = [
        e for e in audit_events
        if e["detail"].get("reason") == "export_forbidden"
    ]
    assert len(forbidden) == 2
    assert all(e["actor_user_id"] == MEMBER_UID for e in forbidden)


def test_hosted_export_refuses_api_key_and_agent_tokens(hosted_export_client):
    """#17584: export is session-only — a VALID API key and agent tokens are refused."""
    tc, fake, _db_path, _audit = hosted_export_client
    fake.seed("api_keys", [_key_row(org_id=ORG_ID, id="key-export-1")])
    app.dependency_overrides.pop(get_current_user, None)
    for token in (TOKEN, "oat_agent_token", "st_agent_token"):
        r = tc.get(
            f"/v1/organizations/{ORG_ID}/export",
            headers={
                "Authorization": f"Bearer {token}",
                "X-Reauth-Fresh": "1",
            },
        )
        assert r.status_code == 401, r.text


def test_hosted_export_audits_project_narrowing_refusal_on_both_routes(hosted_export_client):
    """#17584: project-org mismatch refusal is audited consistently on org and graph export."""
    tc, _fake, _db_path, audit_events = hosted_export_client
    app.dependency_overrides[get_current_user] = lambda: {"user_id": OWNER_UID}
    headers = {"X-Tortoise-Org": "org-mismatch-other"}
    r_org = tc.get(f"/v1/organizations/{ORG_ID}/export?format=jsonld", headers=headers)
    assert r_org.status_code == 403, r_org.text
    assert r_org.json()["detail"]["error_code"] == "PROJECT_ORG_MISMATCH"

    r_graph = tc.get(
        f"/v1/graphs/g-custom-2/export?org_id={ORG_ID}&format=turtle",
        headers=headers,
    )
    assert r_graph.status_code == 403, r_graph.text
    assert r_graph.json()["detail"]["error_code"] == "PROJECT_ORG_MISMATCH"

    org_audits = [e for e in audit_events if e["operation"] == "team_export"]
    graph_audits = [e for e in audit_events if e["operation"] == "graph_export"]
    assert len(org_audits) == 1
    assert org_audits[0]["detail"]["status"] == "refused"
    assert org_audits[0]["detail"]["reason"] == "project_org_mismatch"
    assert len(graph_audits) == 1
    assert graph_audits[0]["detail"]["status"] == "refused"
    assert graph_audits[0]["detail"]["reason"] == "project_org_mismatch"
    assert graph_audits[0]["detail"]["graph_id"] == "g-custom-2"


def test_hosted_export_audits_401_and_429_refusals_on_both_routes(hosted_export_client, monkeypatch):
    """#17584: unauthenticated (401) and rate-limited (429) export attempts are audited."""
    tc, _fake, _db_path, audit_events = hosted_export_client
    app.dependency_overrides.pop(get_current_user, None)

    r_org_401 = tc.get(f"/v1/organizations/{ORG_ID}/export?format=jsonld")
    assert r_org_401.status_code == 401, r_org_401.text
    r_graph_401 = tc.get(f"/v1/graphs/g-custom-2/export?org_id={ORG_ID}&format=turtle")
    assert r_graph_401.status_code == 401, r_graph_401.text

    org_401 = [e for e in audit_events if e["operation"] == "team_export"]
    graph_401 = [e for e in audit_events if e["operation"] == "graph_export"]
    assert len(org_401) == 1 and org_401[0]["detail"]["status"] == "refused"
    assert org_401[0]["detail"]["reason"] == "http_401"
    assert len(graph_401) == 1 and graph_401[0]["detail"]["status"] == "refused"
    assert graph_401[0]["detail"]["reason"] == "http_401"
    assert graph_401[0]["detail"]["graph_id"] == "g-custom-2"

    audit_events.clear()
    app.dependency_overrides[get_current_user] = lambda: {"user_id": OWNER_UID}

    from fastapi import HTTPException

    async def _rate_limited(*args, **kwargs):
        raise HTTPException(status_code=429, detail="Too many export requests")

    monkeypatch.setattr(ha_mod, "_check_sensitive_op_rate_limit", _rate_limited)
    r_org_429 = tc.get(f"/v1/organizations/{ORG_ID}/export?format=jsonld")
    assert r_org_429.status_code == 429, r_org_429.text
    r_graph_429 = tc.get(f"/v1/graphs/g-custom-2/export?org_id={ORG_ID}&format=turtle")
    assert r_graph_429.status_code == 429, r_graph_429.text

    org_429 = [e for e in audit_events if e["operation"] == "team_export"]
    graph_429 = [e for e in audit_events if e["operation"] == "graph_export"]
    assert len(org_429) == 1 and org_429[0]["detail"]["reason"] == "rate_limited"
    assert org_429[0]["actor_user_id"] == OWNER_UID
    assert len(graph_429) == 1 and graph_429[0]["detail"]["reason"] == "rate_limited"
    assert graph_429[0]["detail"]["graph_id"] == "g-custom-2"


def test_hosted_export_refusal_survives_audit_worker_failure(hosted_export_client, monkeypatch):
    """#17584: an audit subsystem 503 must never mask the typed 403 export refusal."""
    tc, _fake, _db_path, _audit_events = hosted_export_client
    app.dependency_overrides[get_current_user] = lambda: {"user_id": MEMBER_UID}

    from fastapi import HTTPException

    async def _audit_boom(*args, **kwargs):
        raise HTTPException(status_code=503, detail={"error": "graph_unavailable"})

    monkeypatch.setattr(ha_mod, "_async_audit", _audit_boom)
    r_org = tc.get(f"/v1/organizations/{ORG_ID}/export?format=jsonld")
    assert r_org.status_code == 403, r_org.text
    assert r_org.json()["detail"]["error_code"] == "EXPORT_FORBIDDEN"

    r_graph = tc.get(f"/v1/graphs/g-custom-2/export?org_id={ORG_ID}&format=turtle")
    assert r_graph.status_code == 403, r_graph.text
    assert r_graph.json()["detail"]["error_code"] == "EXPORT_FORBIDDEN"


def test_build_portable_artifact_wrapper_compat():
    raw = b'{"@context":{},"@graph":[]}\n'
    key = os.urandom(32)
    art = build_portable_artifact(raw, content_format="jsonld", key=key, source_surface="selfhost")
    assert set(art) == set(HEADER_KEYS) | {"blob_b64"}
    fmt, unwrapped = open_portable_or_dump_payload(parse_artifact(artifact_bytes(art)), key=key)
    assert fmt == "jsonld"
    assert unwrapped == raw


# ── 5. Review-cycle regressions (PR #16186) ─────────────────────────────────
#
# Each test below defends a PRODUCT behaviour that the review found broken. They
# are written to FAIL on the pre-fix code, so a green run means the behaviour is
# actually held rather than merely described.


def test_jsonld_keeps_a_literal_and_a_link_under_the_same_predicate():
    """JSON-LD must not drop a literal when an EDGE lands on the same predicate.

    Behaviour defended: ``serialize_jsonld`` and ``serialize_turtle_star``
    describe the same RDF graph (the module's own "RDF-isomorphic" promise). The
    two maps used to be emitted with ``obj[pred] = …`` each, so the edge
    overwrote the literal: ``topics`` (``dcterms:subject``) and ``TAGGED``
    (also ``dcterms:subject``) collide on a tagged ``Source``, and the flagship
    format silently dropped every ``topics`` value. Turtle kept both, so the
    divergence was invisible to a Turtle-only test.
    """
    snap = {
        "format": "tortoise-logical-dump-v1",
        "dump_revision": 2,
        "graph_name": "org_topics",
        "nodes": [
            {
                "dump_id": 1,
                "labels": ["Source"],
                "props": {
                    "id": "src-tagged-1",
                    "url": "https://example.org/policy",
                    "sourceKind": "document",
                    "topics": "policy",
                },
            },
            {
                "dump_id": 2,
                "labels": ["Concept"],
                "props": {"id": "cpt-tag-1", "slug": "dev:policy", "prefLabel": "Policy"},
            },
        ],
        "edges": [{"src": 1, "dst": 2, "type": "TAGGED", "props": {}}],
    }

    jld_doc = json.loads(serialize_jsonld(snap, redact=False))
    src_obj = next(o for o in jld_doc["@graph"] if "src-tagged-1" in o["@id"])
    values = src_obj["dcterms:subject"]
    if not isinstance(values, list):
        values = [values]
    # The LITERAL survives…
    assert "policy" in values, f"literal lost under dcterms:subject: {values!r}"
    # …beside the LINK, which must also still be there.
    assert any(isinstance(v, dict) and "cpt-tag-1" in v.get("@id", "") for v in values), values

    dct_subject = rdflib.URIRef("http://purl.org/dc/terms/subject")
    g_jld = rdflib.Graph().parse(data=serialize_jsonld(snap, redact=False), format="json-ld")
    g_ttl = rdflib.Graph().parse(
        data=serialize_turtle_star(snap, redact=False), format="turtle"
    )
    jld_triples = set(g_jld.triples((None, dct_subject, None)))
    ttl_triples = set(g_ttl.triples((None, dct_subject, None)))
    assert len(jld_triples) == 2, jld_triples
    assert jld_triples == ttl_triples, (jld_triples, ttl_triples)


def test_exclude_episodic_consults_the_flag_for_sessions():
    """``--exclude-episodic`` keeps a Session that is not episodic.

    Behaviour defended: the documented meaning of the flag ("Exclude episodic
    Sessions, capture turns, and episodic Sources"). ``is_episodic`` is the
    discriminator recorded on Session too (``commit_schema`` — "the Session's own
    is_episodic flag is the QUOTA discriminator"), so a blanket ``True`` for the
    ``Session`` LABEL exported-dropped every durable Session as well. The fixture
    session in ``test_live_only_and_exclude_episodic_filters`` carries
    ``is_episodic: True``, so that assertion passes under both behaviours.
    """
    from tortoise.export_formats import _is_episodic_node

    assert _is_episodic_node(["Session"], {"is_episodic": True}) is True
    assert _is_episodic_node(["Session"], {"isEpisodic": True}) is True
    assert _is_episodic_node(["Session"], {"is_episodic": False}) is False
    assert _is_episodic_node(["Session"], {}) is False

    snap = {
        "format": "tortoise-logical-dump-v1",
        "dump_revision": 2,
        "graph_name": "org_sessions",
        "nodes": [
            {
                "dump_id": 1,
                "labels": ["Session"],
                "props": {"id": "sess-episodic", "is_episodic": True, "turn_count": 3},
            },
            {
                "dump_id": 2,
                "labels": ["Session"],
                "props": {"id": "sess-durable", "turn_count": 2},
            },
        ],
        "edges": [],
    }
    jld = serialize_jsonld(snap, exclude_episodic=True)
    assert "sess-episodic" not in jld
    assert "sess-durable" in jld


def test_exclude_episodic_strips_session_provenance_and_keeps_ordinary_citations():
    """``--exclude-episodic`` drops dangling refs to the excluded capture session.

    A durable Point extracted during a capture session still carries the session
    id in ``sessionId``/``source_session`` and in the ``extractedFrom`` /
    ``sourceVersionTransit`` provenance fields. Excluding episodic nodes must
    scrub those references without discarding ordinary non-session citations
    that share the same list fields (#16201).
    """
    session_id = "sess-regress-1"
    citation = "https://example.org/spec"
    from tortoise.export import serialize_export

    snap = {
        "format": "tortoise-logical-dump-v1",
        "dump_revision": 2,
        "graph_name": "org_exclude_episodic_provenance",
        "nodes": [
            {
                "dump_id": 1,
                "labels": ["Session"],
                "props": {"id": session_id, "is_episodic": True},
            },
            {
                "dump_id": 2,
                "labels": ["Point"],
                "props": {
                    "id": "pt-extracted",
                    "pointKind": "statement",
                    "status": "live",
                    "content": "Extracted durable claim",
                    "sessionId": session_id,
                    "source_session": session_id,
                    "provenanceSource": f"session:{session_id}",
                    "payload": {
                        "sessionId": session_id,
                        "source_session": session_id,
                        "other": "keep",
                    },
                    "extractedFrom": [
                        f"agent-session://{session_id}",
                        citation,
                    ],
                    "extractedFromAll": [f"session:{session_id}", citation],
                    "sourceVersionTransit": [
                        [f"session:{session_id}", "sha256-session"],
                        [citation, "sha256-spec"],
                    ],
                },
            },
            {
                # An excluded episodic Source can be an external document: its
                # URL must NOT be mistaken for a session id and strip a durable
                # Point's citation of the same URL.
                "dump_id": 3,
                "labels": ["Source"],
                "props": {
                    "id": "src-episodic-doc",
                    "url": citation,
                    "sourceKind": "document",
                    "is_episodic": True,
                },
            },
            {
                # A surviving document's ``sessionId`` is a document coordinate,
                # not episodic provenance; it must survive exclude_episodic.
                "dump_id": 4,
                "labels": ["Source"],
                "props": {
                    "id": "src-durable-doc",
                    "url": "https://example.org/durable-doc",
                    "sourceKind": "document",
                    "status": "live",
                    "sessionId": "sess-doc-coord",
                },
            },
            {
                # A non-episodic Session survives, so references to it survive too.
                "dump_id": 5,
                "labels": ["Session"],
                "props": {"id": "sess-durable-1"},
            },
            {
                "dump_id": 6,
                "labels": ["Point"],
                "props": {
                    "id": "pt-durable-ref",
                    "pointKind": "statement",
                    "status": "live",
                    "content": "Durable claim referencing a kept session",
                    "sessionId": "sess-durable-1",
                    "provenanceSource": "docs/spec.md",
                    "extractedFrom": "session:sess-durable-1",
                },
            },
            {
                "dump_id": 7,
                "labels": ["Point"],
                "props": {
                    "id": "pt-durable-ref-fragment",
                    "pointKind": "statement",
                    "status": "live",
                    "content": "Durable claim referencing a kept session turn",
                    "extractedFrom": "session:sess-durable-1#turn-2",
                },
            },
            {
                # A surviving Source that happens to carry the EXCLUDED session
                # id must lose it (excluded identity wins over the survivor).
                "dump_id": 8,
                "labels": ["Source"],
                "props": {
                    "id": "src-colliding-doc",
                    "url": "https://example.org/colliding-doc",
                    "sourceKind": "document",
                    "status": "live",
                    "sessionId": session_id,
                },
            },
            {
                # An excluded episodic non-Session node that merely CARRIES a
                # kept session's id must not erase that kept session's identity.
                "dump_id": 9,
                "labels": ["Point"],
                "props": {
                    "id": "pt-episodic-in-durable",
                    "pointKind": "turn",
                    "is_episodic": True,
                    "sessionId": "sess-durable-1",
                },
            },
            {
                # A surviving Source whose sessionId spells the EXCLUDED id in
                # prefixed form must not shield it.
                "dump_id": 10,
                "labels": ["Source"],
                "props": {
                    "id": "src-prefixed-collision",
                    "url": "https://example.org/prefixed-collision",
                    "sourceKind": "document",
                    "status": "live",
                    "sessionId": f"session:{session_id}",
                },
            },
            {
                # The capture session-stub Source (`url = session:<id>`, legacy
                # document sourceKind) belongs to the excluded Session.
                "dump_id": 11,
                "labels": ["Source"],
                "props": {
                    "id": "src-session-stub",
                    "url": f"session:{session_id}",
                    "sourceKind": "document",
                    "status": "live",
                },
            },
            {
                # An excluded turn that names its session ONLY in a ref prop
                # (with a per-turn fragment, and no Session/Source node) must
                # still seed the scrub set for surviving bare session ids.
                "dump_id": 12,
                "labels": ["Point"],
                "props": {
                    "id": "pt-orphan-turn",
                    "pointKind": "turn",
                    "is_episodic": True,
                    "extractedFrom": "session:sess-orphan-1#turn-1",
                },
            },
            {
                "dump_id": 13,
                "labels": ["Point"],
                "props": {
                    "id": "pt-orphan-ref",
                    "pointKind": "statement",
                    "status": "live",
                    "content": "Durable claim naming an orphaned episodic session",
                    "sessionId": "sess-orphan-1",
                    "source_session": "sess-orphan-1",
                },
            },
        ],
        "edges": [
            {
                "src": 2,
                "dst": 4,
                "type": "TAGGED",
                "props": {
                    "idx": 0,
                    "extractedFrom": [f"session:{session_id}", citation],
                },
            },
        ],
    }

    before = json.loads(json.dumps(snap))
    for fmt, serializer in (
        ("jsonld", serialize_jsonld),
        ("turtle", serialize_turtle_star),
    ):
        text = serializer(snap, exclude_episodic=True)
        assert session_id not in text, fmt
        assert citation in text, fmt
        assert "sess-doc-coord" in text, fmt
        assert "session:sess-durable-1" in text, fmt
        assert "session:sess-durable-1#turn-2" in text, fmt
        assert "docs/spec.md" in text, fmt
        assert "sess-orphan-1" not in text, fmt
        assert snap == before, fmt

    # The `format=tortoise` dump arm carries raw props — same scrub, same answer.
    dump_bytes, _stats = serialize_export(snap, fmt="tortoise", exclude_episodic=True)
    dump = json.loads(dump_bytes)
    point = next(
        n for n in dump["nodes"] if n["props"].get("id") == "pt-extracted"
    )["props"]
    assert "sessionId" not in point
    assert "source_session" not in point
    assert "provenanceSource" not in point
    assert point["payload"] == {"other": "keep"}
    assert point["extractedFrom"] == [citation]
    assert point["extractedFromAll"] == [citation]
    assert point["sourceVersionTransit"] == [[citation, "sha256-spec"]]
    assert b"sess-orphan-1" not in dump_bytes
    assert dump["edges"][0]["props"]["extractedFrom"] == [citation]
    durable_ref = next(
        n for n in dump["nodes"] if n["props"].get("id") == "pt-durable-ref"
    )["props"]
    assert durable_ref["provenanceSource"] == "docs/spec.md"
    assert durable_ref["sessionId"] == "sess-durable-1"
    assert durable_ref["extractedFrom"] == "session:sess-durable-1"

    # `redact=False` still hands back fresh containers: the scrub must not
    # mutate the caller's nested snapshot in place.
    serialize_export(snap, fmt="tortoise", exclude_episodic=True, redact=False)
    assert snap == before

    # The hosted `format=tortoise` filter is the same flag on the same endpoint.
    h_pts, h_ents, h_evs, h_edges, _h_summary = ha_mod._filter_tortoise_export_snapshot(
        [
            {
                "id": "pt-hosted",
                "content": "Extracted durable claim",
                "sessionId": session_id,
                "source_session": session_id,
                "provenanceSource": f"session:{session_id}",
                "extractedFrom": [f"session:{session_id}", citation],
            },
            {
                "id": "pt-hosted-durable",
                "content": "Durable claim referencing a kept session",
                "sessionId": "sess-hosted-durable",
                "extractedFrom": "session:sess-hosted-durable",
            },
            {
                "id": "pt-hosted-payload-ref",
                "content": "References a session named only in an excluded payload",
                "sessionId": "sess-payload-only",
                "source_session": "sess-payload-only",
            },
        ],
        [
            {"labels": ["Session"], "id": session_id, "is_episodic": True},
            {"labels": ["Session"], "id": "sess-hosted-durable"},
            {
                "labels": ["Source"],
                "id": "src-hosted-doc",
                "url": "https://example.org/hosted-doc",
                "sessionId": "sess-hosted-doc-coord",
            },
        ],
        [
            {
                "type": "PointCreated",
                "eventKind": "turn",
                "payload": {
                    "id": "pt-excluded-turn",
                    "pointKind": "turn",
                    "sessionId": "sess-payload-only",
                    "source_session": "sess-payload-only",
                },
            },
            {
                "type": "PointRevised",
                "payload": {
                    "id": "pt-hosted",
                    "sessionId": session_id,
                    "source_session": session_id,
                },
            },
        ],
        [{
            "source": "pt-hosted",
            "target": "pt-hosted-durable",
            "type": "TAGGED",
            "properties": {"extractedFrom": [f"session:{session_id}", citation]},
        }],
        exclude_episodic=True,
    )
    assert session_id not in json.dumps([h_pts, h_ents, h_evs, h_edges])
    assert "sess-payload-only" not in json.dumps([h_pts, h_ents, h_evs, h_edges])
    by_id = {p["id"]: p for p in h_pts}
    assert by_id["pt-hosted"]["extractedFrom"] == [citation]
    assert by_id["pt-hosted-durable"]["sessionId"] == "sess-hosted-durable"
    assert by_id["pt-hosted-durable"]["extractedFrom"] == "session:sess-hosted-durable"
    assert any(
        e.get("sessionId") == "sess-hosted-doc-coord" for e in h_ents
    )
    assert h_edges[0]["properties"]["extractedFrom"] == [citation]
    surviving_event = next(e for e in h_evs if e.get("type") == "PointRevised")
    assert "sessionId" not in surviving_event["payload"]
    assert "source_session" not in surviving_event["payload"]

    jld_all = serialize_jsonld(snap, exclude_episodic=False, redact=False)
    assert session_id in jld_all
    assert f"agent-session://{session_id}" in jld_all
    assert f"session:{session_id}" in jld_all
    assert citation in jld_all
    assert "sess-doc-coord" in jld_all
    assert "session:sess-durable-1" in jld_all


def test_the_heal_watermark_skip_uses_the_canonical_constant():
    """``_SKIP_META_KEYS`` names the key writers actually stamp.

    Behaviour defended: the export's Meta-node skip list. The literal
    ``event_id_identity_heal_v1`` matches no key any writer writes — the canonical
    value is ``EVENT_ID_IDENTITY_HEAL_META_KEY = "event_id_canonical_v1"`` — so the
    entry could never match, and a second spelling is how the first goes stale
    silently (``projection/__init__.py`` states the rule).
    """
    from tortoise.export_formats import _SKIP_META_KEYS
    from tortoise.projection import EVENT_ID_IDENTITY_HEAL_META_KEY

    assert EVENT_ID_IDENTITY_HEAL_META_KEY == "event_id_canonical_v1"
    assert EVENT_ID_IDENTITY_HEAL_META_KEY in _SKIP_META_KEYS
    assert "event_id_identity_heal_v1" not in _SKIP_META_KEYS


def test_export_snapshot_from_record_refuses_a_pair_it_did_not_find(monkeypatch):
    """An empty record read is a REFUSAL, never a confidently empty artifact.

    Behaviour defended: a portability/DR export of a ``(org_id, graph_id)`` pair
    the System of Record does not hold. Pre-fix it serialized ``node_count: 0``
    and answered 200 — indistinguishable from a genuinely empty graph, and for an
    artifact a restore copies that is the worst possible answer.
    """
    conn = _init_record_sqlite()
    conn.execute("INSERT INTO node_identity VALUES ('org-a', 'g-a', 'Point', 'pt-a-0')")
    conn.execute(
        "INSERT INTO point (org_id, graph_id, node_key, id, content, point_kind, status, cache_tier) "
        "VALUES ('org-a', 'g-a', 'pt-a-0', 'pt-a-0', 'Real claim', 'statement', 'live', 'graph')"
    )
    conn.commit()
    monkeypatch.setattr(rp_mod, "scope_connection", lambda c, oid: c.cursor())

    with pytest.raises(ExportError, match="holds NO rows"):
        export_snapshot_from_record(_PgLikeConn(conn), "org-a", "g-absent")

    # The pair that DOES hold rows still exports.
    snap = export_snapshot_from_record(_PgLikeConn(conn), "org-a", "g-a")
    assert snap["node_count"] == 1

    # A caller that really wants an empty artifact says so explicitly.
    empty = export_snapshot_from_record(
        _PgLikeConn(conn), "org-a", "g-absent", allow_empty=True
    )
    assert empty["node_count"] == 0
    assert empty["graph_id"] == "g-absent"


def test_serialize_export_normalizes_the_snapshot_once(monkeypatch):
    """One strip/redact pass per call, and the portable bytes are unchanged.

    Behaviour defended: the portable formats' bytes and stats. Pre-fix,
    ``serialize_export`` normalized for the stats and then let
    ``serialize_jsonld``/``serialize_turtle_star`` normalize the RAW snapshot a
    second time (two ``redact_secrets`` sweeps over every string), while the
    ``tortoise`` arm normalized a tree it then discarded.
    """
    from tortoise import export as export_mod
    from tortoise import export_formats as ef

    calls: list[int] = []
    real_normalize = ef.normalize_snapshot

    def _counting(snapshot, **kwargs):
        calls.append(1)
        return real_normalize(snapshot, **kwargs)

    monkeypatch.setattr(ef, "normalize_snapshot", _counting)
    snap = _rich_snapshot()

    for fmt, reference in (
        ("jsonld", lambda: serialize_jsonld(snap)),
        ("turtle", lambda: serialize_turtle_star(snap)),
    ):
        calls.clear()
        raw, stats = export_mod.serialize_export(snap, fmt=fmt)
        assert len(calls) == 1, f"{fmt} normalized {len(calls)} times"
        assert raw == reference().encode("utf-8")
        assert stats["node_count"] > 0


def test_cli_tortoise_export_keeps_the_dr_artifact_unredacted_by_default(
    tmp_path, capsys, monkeypatch
):
    """The ``tortoise`` DR artifact's default redaction is UNCHANGED (#1388).

    Behaviour defended: the #1388 payload the hosted import side restores. A
    redacted DR artifact makes an export→import round trip lossy, so ``tortoise``
    keeps its pre-#15704 unredacted default while the portable formats redact by
    default; ``--redact`` / ``--no-redact`` override either way.
    """
    db_path = str(tmp_path / "cli_dr_default.db")
    sdk = TortoiseSDK(db_path=db_path)
    try:
        _seed_sdk_graph(sdk)
    finally:
        sdk.close()

    dr_out = tmp_path / "dr.tortoise"
    assert cli_main([
        "export", "--db", db_path, "--no-encrypt", "--output", str(dr_out),
    ]) == 0
    summary = json.loads(capsys.readouterr().out.strip())
    assert summary["content_format"] == "tortoise"
    assert summary["redacted"] is False
    # The payload rides base64-encoded in the envelope's blob — decode it the way the
    # hosted import side does rather than reading plaintext out of the file.
    dr_artifact = parse_artifact(dr_out.read_bytes())
    content_fmt, dr_bytes = open_portable_or_dump_payload(dr_artifact, key=None)
    assert content_fmt == "tortoise"
    assert "sk-ant-api03-" in dr_bytes.decode("utf-8")

    # …and it can be asked for explicitly on the same format.
    redacted_out = tmp_path / "dr-redacted.tortoise"
    assert cli_main([
        "export", "--db", db_path, "--no-encrypt", "--redact",
        "--output", str(redacted_out),
    ]) == 0
    capsys.readouterr()
    _fmt, redacted_bytes = open_portable_or_dump_payload(
        parse_artifact(redacted_out.read_bytes()), key=None
    )
    redacted_text = redacted_bytes.decode("utf-8")
    assert "sk-ant-api03-" not in redacted_text
    assert "[REDACTED:anthropic_api_key]" in redacted_text

    # The portable default is the opposite one.
    jsonld_out = tmp_path / "portable.jsonld"
    assert cli_main([
        "export", "--db", db_path, "--format", "jsonld", "--no-encrypt",
        "--output", str(jsonld_out),
    ]) == 0
    capsys.readouterr()
    assert "sk-ant-api03-" not in jsonld_out.read_text(encoding="utf-8")


def test_cli_export_closes_each_handle_once_when_the_dump_fails(
    tmp_path, capsys, monkeypatch
):
    """The dump-failure path closes the projection exactly ONCE.

    Behaviour defended: the CLI releases the graph handle on its error path. The
    handler closed ``proj``/``conn`` and the ``finally`` closed them again on the
    same path — harmless only because ``FalkorProjection.close()`` is idempotent,
    which is not a property to build an error path on (a record connection is a
    third-party handle).
    """
    from tortoise import export as export_mod
    from tortoise.projection import FalkorProjection

    db_path = str(tmp_path / "cli_close.db")
    sdk = TortoiseSDK(db_path=db_path)
    try:
        sdk._create_point("statement", "closable")
    finally:
        sdk.close()

    def _boom(*_a, **_k):
        raise RuntimeError("dump exploded")

    monkeypatch.setattr(export_mod, "export_snapshot", _boom)

    closes: list[int] = []
    real_close = FalkorProjection.close

    def _counting_close(self):
        closes.append(1)
        return real_close(self)

    monkeypatch.setattr(FalkorProjection, "close", _counting_close)

    rc = cli_main([
        "export", "--db", db_path, "--no-encrypt",
        "--output", str(tmp_path / "never.tortoise"),
    ])
    assert rc == 1
    assert closes == [1], f"projection closed {len(closes)} times"


def test_hosted_portable_export_does_not_fall_back_to_the_graph(
    hosted_export_client, monkeypatch
):
    """A record-reading rung never answers 200 from the graph.

    Behaviour defended: which store answered a portability/DR export. The rung is
    the DECLARED one (``event_record.reads_from_record()``), not "is a DSN
    configured": pre-fix, a ``record_only`` deployment whose control-plane
    locator resolution faulted fell through to FalkorDB and returned 200 with
    graph data — the graph is not authoritative on that rung and may hold
    nothing, so that is a fault presented as a complete export.
    """
    tc, _fake, _db_path, _audit = hosted_export_client
    import tortoise.supabase_control as sc

    monkeypatch.setenv("TORTOISE_RECORD_GRAPH_EVENT_MODE", "record_only")

    def _control_plane_down(*_a, **_k):
        raise RuntimeError("control plane unavailable")

    monkeypatch.setattr(sc, "default_graph_id_for", _control_plane_down)

    # A control-plane TRANSPORT outage is classified, not generic: the fault is a 503
    # `control_plane_unavailable` (#2380), never a 200 with graph data.
    app.dependency_overrides[get_current_user] = lambda: {"user_id": OWNER_UID}
    r = tc.get(f"/v1/organizations/{ORG_ID}/export?format=jsonld")
    assert r.status_code == 503, r.text  # typed, not a generic 500
    assert "control_plane_unavailable" in r.text


def test_hosted_export_keeps_truncation_on_a_filtered_export(
    hosted_export_client, monkeypatch
):
    """A filtered export still reports that the read was TRUNCATED.

    Behaviour defended: ``summary.events_total`` / ``summary.events_truncated``.
    Replacing the summary with the filtered one dropped exactly those keys when
    ``live_only``/``exclude_episodic`` was set, so a truncated filtered export
    reported itself as complete — a filter narrows what is exported, it never
    un-truncates the read.
    """
    tc, _fake, _db_path, _audit = hosted_export_client
    events = [
        {"seq": 3, "type": "PointCreated"},
        {"seq": 2, "type": "PointCreated"},
        {"seq": 1, "type": "PointCreated"},
    ]

    def _fake_snapshot(_graph_name, org_id=None):
        return (
            {"nodes": 1, "points": 1, "entities": 0, "edges": 0, "events": 3},
            [{"id": "pt-live-1", "content": "kept", "pointKind": "statement"}],
            [],
            list(events),
            [],
        )

    monkeypatch.setattr(ha_mod, "_export_graph_snapshot", _fake_snapshot)
    monkeypatch.setattr(ha_mod, "_EXPORT_MAX_EVENTS", 2)

    app.dependency_overrides[get_current_user] = lambda: {"user_id": OWNER_UID}
    r = tc.get(f"/v1/organizations/{ORG_ID}/export?format=tortoise&live_only=true")
    assert r.status_code == 200, r.text
    summary = r.json()["summary"]
    assert summary["events_total"] == 3
    assert summary["events_truncated"] is True


def test_hosted_tortoise_export_exclude_episodic_drops_turn_points(hosted_export_client, monkeypatch):
    """The ORG route's `exclude_episodic` must actually drop captured turns.

    The `tortoise` format is filtered AFTER the snapshot builder renamed
    `pointKind`→`kind`, so a predicate that only read `pointKind` made the flag a
    silent no-op on the one format the hosted org export defaults to (review P1).
    """
    tc, _fake, db_path, _audit = hosted_export_client
    monkeypatch.setenv("TORTOISE_CHANGE_FEED", "1")
    sdk = TortoiseSDK(db_path=db_path, namespace=ORG_ID)
    try:
        keep = sdk._create_point("statement", "durable knowledge")
        turn = sdk._create_point("turn", "raw captured turn the caller excludes",
                                 kindConceptId="turn-private-type")
        sdk._update_point(turn["id"], content="private edited turn", kindConceptId="turn-private-type")
        sdk._update_point(keep["id"], content="edited knowledge")
    finally:
        sdk.close()

    app.dependency_overrides[get_current_user] = lambda: {"user_id": OWNER_UID}
    # Without the flag the turn IS there, so the assertion below discriminates.
    r_all = tc.get(f"/v1/organizations/{ORG_ID}/export?format=tortoise")
    assert r_all.status_code == 200, r_all.text
    payload_all = json.loads(r_all.text)
    assert turn["id"] in json.dumps(payload_all)
    assert any(e["type"] == "PointRevised" and e["payload"].get("new_content") == "private edited turn"
               for e in payload_all["events"])
    assert any(e.get("key") == f"skos:Point:{turn['id']}" for e in payload_all["entities"])
    assert keep["id"] in json.dumps(payload_all)

    r_filtered = tc.get(
        f"/v1/organizations/{ORG_ID}/export?format=tortoise&exclude_episodic=true"
    )
    assert r_filtered.status_code == 200, r_filtered.text
    payload = json.loads(r_filtered.text)
    point_ids = {p.get("id") for p in payload.get("points", [])}
    assert keep["id"] in point_ids
    assert turn["id"] not in point_ids
    assert turn["id"] not in r_filtered.text
    assert "turn-private-type" not in r_filtered.text
    assert "private edited turn" not in r_filtered.text
    assert any(e["type"] == "PointRevised" and e["payload"]["id"] == keep["id"]
               for e in payload["events"])
    assert any(e["type"] == "PointAdded" and e["payload"]["id"] == keep["id"]
               for e in payload["events"])


def test_hosted_portable_export_refuses_when_the_record_tenant_is_unresolvable(
    hosted_export_client, monkeypatch
):
    """Armed record + no resolvable tenant must REFUSE, never serve the cache.

    Falling through to FalkorDB would return a document that says "portable
    export" while describing a different store than the System of Record — the
    shape the sibling reader in the same module refuses (#13094, review P2).
    """
    tc, _fake, _db_path, _audit = hosted_export_client
    # ⛔ ARMED BY THE DECLARED RUNG, NOT BY A DSN (#15704 review P2): a configured
    # DSN says a record EXISTS, while `event_record.reads_from_record()` says the
    # record is what SERVES — and only the second one makes the graph non-authoritative.
    monkeypatch.setenv("TORTOISE_RECORD_GRAPH_EVENT_MODE", "record_read")
    monkeypatch.setattr(
        ha_mod, "_resolve_default_record_graph_id_sync", lambda _org: None
    )
    app.dependency_overrides[get_current_user] = lambda: {"user_id": OWNER_UID}
    r = tc.get(f"/v1/organizations/{ORG_ID}/export?format=jsonld")
    assert r.status_code == 500, r.text
    assert r.headers.get("content-type", "").startswith("application/json")


def test_hosted_tortoise_export_filters_events_by_kind_not_wholesale(
    hosted_export_client, monkeypatch
):
    """``exclude_episodic`` / ``live_only`` filter EVENTS, they do not empty them.

    Behaviour defended: the two export flags' documented meaning on the
    ``tortoise`` format ("exclude episodic Sessions, capture turns, and episodic
    Sources" — not "all events"). The filter used to do
    ``kept_events = [] if exclude_episodic else [...]`` while the SAME flag on
    ``format=jsonld``/``turtle`` kept every non-episodic event, so one endpoint
    gave two answers and a decision event vanished without being asked for.
    ``live_only`` had the symmetric gap (no non-live test on events at all).
    """
    tc, _fake, _db_path, _audit = hosted_export_client
    events = [
        # The Point and its creation can both be absent from the feed window.
        {"seq": 8, "type": "PointRevised", "payload": {"id": "cold-turn", "new_content": "private"}},
        {"seq": 7, "type": "PointRevised", "payload": {"id": "cold-turn", "pointKind": "turn"}},
        {"seq": 6, "type": "PointRevised", "payload": {"id": "cold-episode", "is_episodic": True}},
        {"seq": 5, "type": "PointRevised", "payload": {"id": "cold-claim", "pointKind": "claim"}},
        {"seq": 4, "type": "DecisionRecorded", "eventKind": "decision"},
        {"seq": 3, "type": "TurnCaptured", "eventKind": "turn"},
        {"seq": 2, "type": "ClaimSuperseded", "eventKind": "claim", "status": "superseded"},
        {"seq": 1, "type": "ClaimCreated", "eventKind": "claim", "status": "live"},
    ]

    def _fake_snapshot(_graph_name, org_id=None):
        return (
            {"nodes": 0, "points": 0, "entities": 0, "edges": 0, "events": len(events)},
            [],
            [],
            [dict(e) for e in events],
            [],
        )

    monkeypatch.setattr(ha_mod, "_export_graph_snapshot", _fake_snapshot)
    app.dependency_overrides[get_current_user] = lambda: {"user_id": OWNER_UID}

    r_ep = tc.get(f"/v1/organizations/{ORG_ID}/export?format=tortoise&exclude_episodic=true")
    assert r_ep.status_code == 200, r_ep.text
    kinds_ep = [e.get("eventKind") for e in r_ep.json()["events"]]
    assert "turn" not in kinds_ep
    assert "decision" in kinds_ep, kinds_ep
    assert "claim" in kinds_ep, kinds_ep
    assert "cold-turn" not in r_ep.text and "cold-episode" not in r_ep.text
    assert "cold-claim" in r_ep.text

    r_live = tc.get(f"/v1/organizations/{ORG_ID}/export?format=tortoise&live_only=true")
    assert r_live.status_code == 200, r_live.text
    statuses = [e.get("status") for e in r_live.json()["events"]]
    assert "superseded" not in statuses, statuses
    assert "live" in statuses, statuses


def test_hosted_export_discloses_redaction_in_the_response(hosted_export_client):
    """A hosted export SAYS, in the response, that it mutated content.

    Behaviour defended: a caller's ability to tell "redaction happened" from "my
    data is gone". Every hosted export runs ``redact_secrets`` over every point,
    entity and edge property, and the only trace used to be a server-side audit
    entry the caller never sees. Redaction itself STAYS ("hosted API never
    disables redaction" is the recorded decision) — disclosure was the gap.
    """
    tc, _fake, db_path, _audit = hosted_export_client
    app.dependency_overrides[get_current_user] = lambda: {"user_id": OWNER_UID}

    # ⛔ THE COUNT MUST BE A LIVE MEASUREMENT, SO THIS TEST MUST CARRY SOMETHING TO
    # MEASURE (#16192 review, P2). `hosted_export_client` seeds CONTROL-PLANE rows
    # only, and `patched_tortoise_sdk` seeds no graph nodes: an unseeded run reports
    # `redaction_total == 0` on all four arms, which is why the wiring the PR adds was
    # uncovered — with nothing seeded, the count assertions reduce to `"0" == "0"`.
    # (At this head `redactions` is a REQUIRED keyword, so the pre-fix mutation shape is
    # now "pass `redactions=0`" -> the count assertion reddens. Omitting the argument
    # raises `TypeError` at the call site, which is the behaviour the REQUIRED argument
    # BUYS: the fail-open defect it closes is the silent `0` a default would publish,
    # and that default was removed in #16192.) One credential-shaped value per graph
    # makes the number non-zero, which is what gives the assertions below their teeth.
    dirty_value = "dsn postgres://admin:supersecretpw@db.internal:5432/prod"
    sdk_def = TortoiseSDK(db_path=db_path, namespace=ORG_ID)
    sdk_def._create_point("statement", dirty_value)
    sdk_def.close()
    sdk_custom = TortoiseSDK(db_path=db_path, namespace=f"{ORG_ID}_g-custom-2")
    sdk_custom._create_point("statement", dirty_value)
    sdk_custom.close()

    # The header NAME is asserted literally (and the module constant with it), so this
    # arm fails on the BEHAVIOUR on pre-fix code instead of on a missing attribute.
    header = "x-export-redacted"
    count_header = "x-export-redactions"

    r_json = tc.get(f"/v1/organizations/{ORG_ID}/export?format=tortoise")
    assert r_json.status_code == 200, r_json.text
    assert r_json.headers.get(header) == "true", dict(r_json.headers)
    assert r_json.json()["redacted"] is True

    # The portable formats' body IS the document, so the header is the disclosure.
    r_jld = tc.get(f"/v1/organizations/{ORG_ID}/export?format=jsonld")
    assert r_jld.status_code == 200, r_jld.text
    assert r_jld.headers.get(header) == "true", dict(r_jld.headers)

    r_graph = tc.get(f"/v1/graphs/g-custom-2/export?org_id={ORG_ID}&format=turtle")
    assert r_graph.status_code == 200, r_graph.text
    assert r_graph.headers.get(header) == "true", dict(r_graph.headers)

    # …and the constant that produces it is the one consumers were pointed at.
    assert ha_mod.EXPORT_REDACTED_HEADER.lower() == header
    assert ha_mod.EXPORT_REDACTIONS_HEADER.lower() == count_header

    # ⛔ THE BOOLEAN HEADER ALONE DISCLOSES NOTHING (#16186 review, P3): it is a
    # constant, so it reads identically on an export that rewrote credentials and on
    # one that rewrote nothing. The COUNT is the informative number — `0` means THIS
    # REDACTION PASS rewrote nothing (it is not a claim that the document is the
    # stored bytes: the portable arms run a PROJECTION — `normalize_snapshot` /
    # `_strip_and_redact_value` drop internal props (whatever `_is_internal_prop`
    # names: `_`-prefixed keys AND the `INTERNAL_STRIP_PROPS` set), bookkeeping nodes,
    # bytes, non-finite floats, null-valued props, and edges whose endpoints did not
    # survive, all before the count is taken), `N>0` means N credential
    # spans were rewritten (`redact_secrets` counts rule MATCHES via `pattern.subn`,
    # so one value carrying two spans counts 2) — carried on every format, with the
    # same number in that arm's `tortoise` body summary.
    #
    # ALL FOUR call sites (org+graph × portable+tortoise) are exercised below, and
    # every one of them must report the seeded credential: that is what makes
    # substituting `redactions=0` at any SINGLE call site RED. (Dropping the kwarg
    # does not silently read `0` — the argument is REQUIRED, so it raises `TypeError`
    # at that call site, which is the behaviour the REQUIRED argument BUYS: the
    # fail-open defect it closes is the silent `0` a default would publish, and that
    # default was removed in #16192, not here.)
    org_count = r_json.json()["summary"]["redaction_total"]
    assert org_count >= 1, r_json.json().get("summary")
    assert r_json.headers.get(count_header) == str(org_count), dict(r_json.headers)

    r_graph_json = tc.get(f"/v1/graphs/g-custom-2/export?org_id={ORG_ID}&format=tortoise")
    assert r_graph_json.status_code == 200, r_graph_json.text
    graph_count = r_graph_json.json()["summary"]["redaction_total"]
    assert graph_count >= 1, r_graph_json.json().get("summary")
    assert r_graph_json.headers.get(count_header) == str(graph_count), dict(
        r_graph_json.headers
    )

    # ⛔ THE PORTABLE ARMS ARE ASSERTED AGAINST THEMSELVES, NOT AGAINST THE TORTOISE
    # COUNT (#16192 review, P3). "Same graph, same number" is NOT a property of the
    # product, and asserting it would go RED on correct code: the two arms measure
    # DIFFERENT populations. The portable document is built by `normalize_snapshot`,
    # which drops internal props (whatever `_is_internal_prop` names: `_`-prefixed
    # keys AND the `INTERNAL_STRIP_PROPS` set) BEFORE redacting
    # (`export_formats.py:_strip_and_redact_value`), while the
    # tortoise arm redacts the full property dict the export ships (including
    # `_searchText`); and the portable document carries no events at all, which the
    # tortoise body does. Measured on the same node with a credential in
    # `_searchText`: portable 0, tortoise 1. This fixture happens to produce the same
    # number on both — it seeds no `_searchText`, and its one `PointAdded` event
    # carries no credential (it is dropped from the portable document all the same:
    # measured, `"PointAdded"` is absent from the JSON-LD body) — so the equality would
    # pass. It would red on a fixture whose EVENT or dropped internal prop carries a
    # credential, which is the discriminator: credential-bearing content in a population
    # only one arm ships. What is owed here is that each arm's header is its OWN
    # digit-shaped measurement.
    for r_portable in (r_jld, r_graph):
        assert r_portable.headers.get(count_header, "").isdigit(), dict(
            r_portable.headers
        )
        assert int(r_portable.headers[count_header]) >= 1, dict(r_portable.headers)

    # A repeat export reports the same number (it is measured from the same graph, not
    # accumulated somewhere global).
    assert r_json.headers[count_header] == tc.get(
        f"/v1/organizations/{ORG_ID}/export?format=tortoise"
    ).headers[count_header]

    # ⛔ AND THE CALLER MUST BE ABLE TO READ IT (#16192 review, P2).
    # `X-Export-Redacted`/`X-Export-Redactions` are not CORS-safelisted, so a
    # cross-origin `fetch()` sees only names in the middleware's `expose_headers` —
    # the allow-list the repo already widened once, for `Retry-After` (#3284). For
    # `jsonld|turtle` the header is the only channel, so an unexposed count is a
    # disclosure the served caller class cannot read at all.
    r_cors = tc.get(
        f"/v1/organizations/{ORG_ID}/export?format=jsonld",
        headers={"Origin": "https://app.premiselabs.co"},
    )
    assert r_cors.status_code == 200, r_cors.text
    exposed = {
        name.strip().lower()
        for name in r_cors.headers.get("access-control-expose-headers", "").split(",")
    }
    assert {header, count_header} <= exposed, r_cors.headers

    # …and the number is a live MEASUREMENT of what the export rewrote, driven through
    # the exact helper the four branches use: a credential-shaped value in the graph
    # counts, a clean one does not.
    _pts, _entities, _events, _edges, clean = ha_mod._filter_tortoise_export_snapshot(
        [{"id": "p-clean", "content": "nothing secret here"}], [], [], [],
    )
    assert clean["redaction_total"] == 0, clean
    _pts, _entities, _events, _edges, dirty = ha_mod._filter_tortoise_export_snapshot(
        [{
            "id": "p-dirty",
            "content": "dsn postgres://admin:supersecretpw@db.internal:5432/prod",
        }], [], [], [],
    )
    assert dirty["redaction_total"] >= 1, dirty


def test_jsonld_keeps_a_literal_that_shares_a_predicate_with_a_link():
    """`topics` (a literal LIST) and `TAGGED` (a link) both map to `dcterms:subject`.

    Behaviour defended: the literal group was assigned first and the link group
    overwrote it, so the JSON-LD document silently dropped the user's literals while
    Turtle kept them — the two published formats were not RDF-isomorphic and the
    JSON-LD was lossy (review P1). ⛔ THIS ARM WAS VACUOUS UNTIL THE REVIEW SAID SO
    (P2): its nodes carried no `dump_id` and its edge was spelled
    `relType`/`from`/`to`, while `normalize_snapshot` resolves an edge ONLY through
    `dump_id` -> `src`/`dst` (`export_formats.py:492,531,538-539`), so the edge was
    dropped before serialization and no link ever reached `dcterms:subject`. The
    fixture now uses the shape `normalize_snapshot` actually reads, so the assertions
    below execute — and the arm discriminates because the literal is a LIST here
    (the twin above uses a scalar) and it compares the WHOLE graph, not one
    predicate.
    """
    snapshot = {
        "nodes": [
            {
                "dump_id": 1,
                "labels": ["Source"],
                "props": {
                    "id": "src-1",
                    "url": "https://ex.com/a",
                    "topics": ["onboarding", "pricing"],
                },
            },
            {
                "dump_id": 2,
                "labels": ["Concept"],
                "props": {"id": "concept-1", "prefLabel": "Onboarding"},
            },
        ],
        "edges": [
            {"src": 1, "dst": 2, "type": "TAGGED", "props": {}},
        ],
    }
    jld = rdflib.Graph().parse(data=serialize_jsonld(snapshot), format="json-ld")
    ttl = rdflib.Graph().parse(data=serialize_turtle_star(snapshot), format="turtle")
    assert jld.isomorphic(ttl)
    dct_subject = rdflib.URIRef("http://purl.org/dc/terms/subject")
    subjects = {
        str(o) for o in jld.objects(None, dct_subject) if isinstance(o, rdflib.Literal)
    }
    assert subjects == {"onboarding", "pricing"}
    # …and the LINK is under the same predicate too, not instead of them.
    assert any(
        isinstance(o, rdflib.URIRef) for o in jld.objects(None, dct_subject)
    ), set(jld.objects(None, dct_subject))


def test_a_malformed_edge_property_does_not_abort_the_export():
    """`props` is free-form JSON: one bad number must not make the graph unexportable.

    Behaviour defended: the RDF builder coerces `idx`/`confidence`/`weight` with
    `int()`/`float()`; a stored value that is not a number (a legacy row, a hand-
    written import) used to raise `ValueError` straight out of the serializer, so ONE
    bad edge property made the whole graph unexportable. ⛔ THIS ARM WAS VACUOUS
    UNTIL THE REVIEW SAID SO (P2): `relType`/`from`/`to` is not the shape
    `normalize_snapshot` reads, so the edge was dropped and the coercion guards were
    never reached — `assert len(g) > 0` was satisfied by the two nodes. The edge now
    resolves (`dump_id` + `src`/`dst`/`type`), so the malformed numbers actually
    flow into the coercion arms; reverting those guards makes this RED.
    """
    snapshot = {
        "nodes": [
            {"dump_id": 1, "labels": ["Point"], "props": {"id": "p1", "content": "a"}},
            {"dump_id": 2, "labels": ["Subject"], "props": {"id": "s1", "name": "n"}},
        ],
        "edges": [
            {
                "src": 1,
                "dst": 2,
                "type": "INPUT",
                "props": {"confidence": "high", "idx": "n/a", "weight": "n/a"},
            }
        ],
    }
    for text, fmt in (
        (serialize_jsonld(snapshot), "json-ld"),
        (serialize_turtle_star(snapshot), "turtle"),
    ):
        g = rdflib.Graph().parse(data=text, format=fmt)
        assert len(g) > 0
    # The reified INPUT statement survived with the uncoercible values as literals.
    g_ttl = rdflib.Graph().parse(data=serialize_turtle_star(snapshot), format="turtle")
    assert any(
        isinstance(o, rdflib.Literal) and str(o) == "high"
        for o in g_ttl.objects(None, rdflib.URIRef("https://premiselabs.ai/ns/tortoise/v3#confidence"))
    ), set(g_ttl)


def test_hosted_portable_export_resolves_the_tenant_without_a_supabase_control_plane(
    hosted_export_client, monkeypatch
):
    """A record-armed box whose control plane is NOT Supabase must still export.

    Refusing on `_resolve_default_record_graph_id_sync() is None` alone 500'd a
    healthy single-tenant record deployment; the tenant is resolved the way every
    other default-graph lane does it (#10047, review P1).
    """
    tc, _fake, _db_path, _audit = hosted_export_client
    conn = _init_record_sqlite()
    conn.execute("INSERT INTO node_identity VALUES (?, 'g-custom-2', 'Point', 'pt-sor-9')", (ORG_ID,))
    conn.execute(
        "INSERT INTO point (org_id, graph_id, node_key, id, content, point_kind, status, cache_tier) "
        "VALUES (?, 'g-custom-2', 'pt-sor-9', 'pt-sor-9', 'Resolved without Supabase', 'statement', 'live', 'graph')",
        (ORG_ID,),
    )
    conn.commit()

    # ⛔ ARMED BY THE DECLARED RUNG, NOT BY A DSN (#15704 review P2): a configured DSN
    # says a record EXISTS, while `event_record.reads_from_record()` says the record is
    # what SERVES — and only the second one makes the graph non-authoritative.
    monkeypatch.setenv("TORTOISE_RECORD_GRAPH_EVENT_MODE", "record_read")
    # The Supabase-only resolution finds nothing (the shape that used to 500) …
    monkeypatch.setattr(ha_mod, "_resolve_default_record_graph_id_sync", lambda _org: None)
    # … while the default-graph lane's own resolution finds the tenant.
    monkeypatch.setattr(
        "tortoise.event_record.resolve_tenant_for_proj",
        lambda _proj: (ORG_ID, "g-custom-2"),
    )
    monkeypatch.setattr("tortoise.event_record.open_record_for_read", lambda: _PgLikeConn(conn))
    monkeypatch.setattr(rp_mod, "scope_connection", lambda c, oid: c.cursor())

    app.dependency_overrides[get_current_user] = lambda: {"user_id": OWNER_UID}
    r = tc.get(f"/v1/organizations/{ORG_ID}/export?format=jsonld")
    assert r.status_code == 200, r.text
    assert "Resolved without Supabase" in r.text


def test_hosted_filtered_export_still_reports_a_truncated_event_feed(
    hosted_export_client, monkeypatch
):
    """A filter swap of the summary must not hide that the event feed was capped."""
    tc, _fake, db_path, _audit = hosted_export_client
    from tortoise.event_store import append_event

    sdk = TortoiseSDK(db_path=db_path, namespace=ORG_ID)
    try:
        proj = sdk._get_proj()
        # ⛔ The product's OWN writer, not a raw `g.query(CREATE …)`: the untyped-
        # receiver ratchet (`tools/sdk_privatise.py`) counts a new `x.query(` in this
        # tree and reds `surface-guard`, and the writer is what a real capture does.
        for i in (1, 2, 3):
            append_event(proj, i, "captureTurn", {"i": i}, f"ge-{i}")
        sdk._create_point("statement", "kept point")
    finally:
        sdk.close()

    monkeypatch.setattr(ha_mod, "_EXPORT_MAX_EVENTS", 1)
    app.dependency_overrides[get_current_user] = lambda: {"user_id": OWNER_UID}
    unfiltered = json.loads(
        tc.get(f"/v1/organizations/{ORG_ID}/export?format=tortoise").text
    )["summary"]
    r = tc.get(f"/v1/organizations/{ORG_ID}/export?format=tortoise&exclude_episodic=true")
    assert r.status_code == 200, r.text
    summary = json.loads(r.text)["summary"]
    assert summary["events_total"] == unfiltered["events_total"]
    assert summary["events_total"] > 1, summary
    assert summary.get("events_truncated") is True, summary


def test_hosted_portable_export_refuses_a_tenant_that_is_not_the_authenticated_org(
    hosted_export_client, monkeypatch
):
    """The resolved tenant may be the process-AMBIENT pair; it must match the org.

    `resolve_tenant_for_proj` falls back to `record_tenant()` — the process-global
    `TORTOISE_RECORD_ORG_ID`/`_GRAPH_ID` — which on a box serving two orgs is a
    WRONG tenant that fails silently: the export would carry org X's rows under
    org A's body and audit row (review P2).
    """
    tc, _fake, _db_path, _audit = hosted_export_client
    conn = _init_record_sqlite()
    conn.execute("INSERT INTO node_identity VALUES ('other-org', 'g-custom-2', 'Point', 'pt-x')")
    conn.execute(
        "INSERT INTO point (org_id, graph_id, node_key, id, content, point_kind, status, cache_tier) "
        "VALUES ('other-org', 'g-custom-2', 'pt-x', 'pt-x', 'another org row', 'statement', 'live', 'graph')"
    )
    conn.commit()

    # ⛔ The coverage gate must PASS here, or its refusal masks the cross-tenant one
    # and the row stays green with the comparison deleted (mutation pass: DEAD).
    monkeypatch.setattr("tortoise.event_record.reads_from_record", lambda **_: True)
    monkeypatch.setattr(
        "tortoise.event_record.require_record_coverage", lambda *a, **k: None
    )
    monkeypatch.setattr(
        "tortoise.event_record.resolve_tenant_for_proj",
        lambda _proj: ("other-org", "g-custom-2"),
    )
    # ⛔ Force the RESOLVER branch: with a control-plane answer in hand the code takes
    # the supplied-id branch, where the tenant is the authenticated org by
    # construction — and the row then passes with the comparison deleted (measured).
    monkeypatch.setattr(ha_mod, "_resolve_default_record_graph_id_sync", lambda _org: None)
    monkeypatch.setattr(
        "tortoise.event_record.open_record_for_read", lambda: _PgLikeConn(conn)
    )
    monkeypatch.setattr(rp_mod, "scope_connection", lambda c, oid: c.cursor())
    app.dependency_overrides[get_current_user] = lambda: {"user_id": OWNER_UID}

    r = tc.get(f"/v1/graphs/default/export?org_id={ORG_ID}&format=jsonld")
    assert r.status_code == 500, r.text
    assert "another org row" not in r.text


def test_hosted_tortoise_export_refuses_a_tenant_that_is_not_the_authenticated_org(
    hosted_export_client, monkeypatch
):
    """The `format=tortoise` arm must refuse another org's resolved record tenant.

    `_export_graph_snapshot` resolved the tenant via `resolve_tenant_for_proj`
    (whose clause 3 falls back to the process-AMBIENT `TORTOISE_RECORD_ORG_ID`
    pair) and read `record_recent_events` for it without ever comparing the
    resolved org to the authenticated `org_id`. On a box that sets the ambient
    pair and serves a second org, the export carried org X's change feed under
    org A's body and audit row (#16189). Mirrors the portable arm's #15704 guard:
    refuse with 500 rather than leak the other tenant's events.
    """
    tc, _fake, _db_path, _audit = hosted_export_client
    conn = _init_record_sqlite()

    monkeypatch.setattr("tortoise.event_record.reads_from_record", lambda **_: True)
    monkeypatch.setattr(
        "tortoise.event_record.require_record_coverage", lambda *a, **k: None
    )
    monkeypatch.setattr(
        "tortoise.event_record.open_record_for_read", lambda: _PgLikeConn(conn)
    )
    monkeypatch.setattr(rp_mod, "scope_connection", lambda c, oid: c.cursor())
    monkeypatch.setattr(
        "tortoise.event_record.record_recent_events",
        lambda _conn, *, org_id, graph_id, limit: (
            (
                [
                    {
                        "seq": 1,
                        "ts": "2026-12-16T00:00:00+00:00",
                        "type": "PointAdded",
                        "event_id": "ev-other-org",
                        "payload": {"content": "another org event"},
                    }
                ],
                1,
            )
            if org_id == "other-org"
            else ([], 0)
        ),
    )
    # ⛔ Force the RESOLVER branch: with a control-plane answer in hand the code
    # takes the supplied-id branch, where the tenant is the authenticated org by
    # construction (the #16501 record path now resolves the default graph id the
    # same way the portable arm above does).
    monkeypatch.setattr(ha_mod, "_resolve_default_record_graph_id_sync", lambda _org: None)
    app.dependency_overrides[get_current_user] = lambda: {"user_id": OWNER_UID}

    # The resolved (ambient) tenant belongs to ANOTHER org — must refuse.
    monkeypatch.setattr(
        "tortoise.event_record.resolve_tenant_for_proj",
        lambda _proj: ("other-org", "g-custom-2"),
    )
    for url in (
        f"/v1/organizations/{ORG_ID}/export?format=tortoise",
        f"/v1/graphs/default/export?org_id={ORG_ID}",
    ):
        r = tc.get(url)
        assert r.status_code == 500, r.text
        assert "another org event" not in r.text

    # A NAMED custom graph never consults the ambient resolver at all (#16501): its
    # tenant is the authenticated (org_id, graph_id) pair by construction, so the
    # wrong ambient pair above cannot leak its rows either.
    r_named = tc.get(f"/v1/graphs/g-custom-2/export?org_id={ORG_ID}")
    assert r_named.status_code == 200, r_named.text
    assert "another org event" not in r_named.text

    # Control: a tenant that IS the authenticated org still exports identically.
    monkeypatch.setattr(
        "tortoise.event_record.resolve_tenant_for_proj",
        lambda _proj: (ORG_ID, "g-custom-2"),
    )
    monkeypatch.setattr(
        "tortoise.event_record.record_recent_events",
        lambda _conn, *, org_id, graph_id, limit: (
            [
                {
                    "seq": 1,
                    "ts": "2026-12-16T00:00:00+00:00",
                    "type": "PointAdded",
                    "event_id": "ev-own-org",
                    "payload": {"content": "own org event"},
                }
            ],
            1,
        ),
    )
    r_ok = tc.get(f"/v1/organizations/{ORG_ID}/export?format=tortoise")
    assert r_ok.status_code == 200, r_ok.text
    assert "own org event" in r_ok.text


def test_cli_export_refuses_a_half_specified_record_target(tmp_path, capsys, monkeypatch):
    """`--org-id` alone must not silently export the LOCAL graph instead."""
    db_path = str(tmp_path / "half.db")
    sdk = TortoiseSDK(db_path=db_path)
    try:
        sdk._create_point("statement", "local knowledge")
    finally:
        sdk.close()
    out = tmp_path / "half.jsonld"
    rc = cli_main([
        "export", "--db", db_path, "--format", "jsonld",
        "--org-id", ORG_ID, "--output", str(out),
    ])
    assert rc == 1
    err = capsys.readouterr().err
    assert "--graph-id" in err
    assert not out.exists()


def test_record_export_serializes_a_real_postgres_column_type(monkeypatch):
    """The SOR's own column types must serialize: psycopg2 returns `datetime`.

    The sqlite doubles store every timestamp column as TEXT, so the default
    `--format tortoise` record export only failed against a real Postgres row —
    `canonical_json_bytes` raised `TypeError: Object of type datetime is not JSON
    serializable` and the DR command produced no artifact at all (review P1).
    """
    import datetime as _dt

    conn = _init_record_sqlite()
    conn.execute("INSERT INTO node_identity VALUES ('org-t', 'g-t', 'Point', 'pt-1')")
    conn.execute(
        "INSERT INTO point (org_id, graph_id, node_key, id, content, point_kind, status, "
        "created_at, cache_tier) VALUES ('org-t', 'g-t', 'pt-1', 'pt-1', 'timed claim', "
        "'statement', 'live', ?, 'graph')",
        (_dt.datetime(2026, 1, 2, 3, 4, 5, tzinfo=_dt.UTC),),
    )
    conn.commit()

    monkeypatch.setattr(rp_mod, "scope_connection", lambda c, oid: c.cursor())
    snap = export_snapshot_from_record(_PgLikeConn(conn), "org-t", "g-t")
    # The DR arm: canonical JSON over the whole payload, exactly what the CLI writes.
    from decimal import Decimal

    from tortoise.export import canonical_json_bytes, serialize_export

    raw, _stats = serialize_export(snap, fmt="tortoise")
    assert b"timed claim" in raw
    json.loads(raw.decode("utf-8"))  # strict parse of the artifact bytes

    # ⛔ THE ADAPTER ITSELF, because sqlite stringifies the bound `datetime` on
    # INSERT — so the round-trip above cannot reach it (mutation pass, DEAD row).
    # These ARE the record's column types: psycopg2 hands back `datetime`,
    # `Decimal` and `bytes`, and `json.dumps` raises on every one of them.
    _dt_dt = _dt.datetime(2026, 1, 2, 3, 4, 5, tzinfo=_dt.UTC)
    adapted = json.loads(
        canonical_json_bytes(
            {"t": _dt_dt, "d": _dt.date(2026, 1, 2), "n": Decimal("1.5"), "b": b"xy"}
        ).decode("utf-8")
    )
    assert adapted == {
        "t": "2026-01-02T03:04:05+00:00",
        "d": "2026-01-02",
        "n": "1.5",
        "b": "eHk=",
    }


def test_non_finite_doubles_never_reach_the_document():
    """A NON-FINITE edge score must not break the document, and must not be TYPED.

    Behaviour defended — the two product promises the guard exists for, and nothing
    else: (1) the JSON-LD document is strict RFC 8259, which has no `NaN`/`Infinity`
    tokens, so a bare one makes the whole artifact unreadable for every consumer that
    is not Python's (lenient) `json.loads`; (2) `xsd:double`'s lexical space is the
    case-sensitive `NaN`/`INF`, so a non-finite value must never carry that datatype —
    a conformant parser is entitled to reject the whole document over one ill-typed
    literal.

    ⛔ THIS ARM WAS VACUOUS *AND* IT ASSERTED THE OPPOSITE OF THE MODULE (review P2 at
    `f160c648c706`). Its nodes carried no `dump_id` and its edge was spelled
    `relType`/`from`/`to`, while `normalize_snapshot` resolves an edge only through
    `dump_id` -> `src`/`dst` (`export_formats.py:530,538-539`), so the edge was
    dropped before serialization: `len(g) > 0` was satisfied by the two nodes and the
    `math.isfinite` arms never ran. And the assertion
    `not any(str(o).lower() in ("nan", "inf", "-inf") ...)` was not the product's
    promise — the module's stated behaviour (the policy it shares with `idx`:
    "coercion is BEST-EFFORT, never terminal") is that a non-finite value is KEPT as
    the plain literal it is, untagged. With the fixture corrected the old assertion
    would have gone RED on correct code.

    So the fixture now uses the shape `normalize_snapshot` actually reads, and the
    assertions are the ones the guard OWES: the non-finite value survives but is
    untagged in BOTH formats, and a FINITE control on the same predicate survives and
    IS a typed `xsd:double` (without it, "drop every score" would pass). `weight` is a
    FLOAT `inf`: a non-finite FLOAT is stripped before the serializer sees it
    (`_strip_and_redact_value`), which is the other half of the same promise — it is
    asserted to be ABSENT.

    ⛔ COVERAGE, STATED EXACTLY (#16192 review, P3 — an earlier revision of this
    docstring claimed BOTH arms were covered, which is not true). Reverting the
    `math.isfinite` arm in `_build_rdf_model` makes this RED, in both formats. The
    second arm — the JSON-LD `xsd:double` branch in `_jsonld_from_normalized` — is
    UNREACHABLE from here and is NOT covered by this test: `dt` can only be
    `xsd:double` for a Python `float`, and a non-finite float never arrives because
    `_strip_and_redact_value` already drops it to `None`; the `"nan"` in this fixture
    is a STRING, so it reaches the serializer with `dt=None` and never enters that
    branch. That arm stays as defence-in-depth for a caller that hands the serializer
    a non-finite float directly — it is not this test's evidence, and asserting
    otherwise would make the docstring promise coverage the fixture cannot produce.
    """
    snapshot = {
        "nodes": [
            {"dump_id": 1, "labels": ["Point"], "props": {"id": "p1", "content": "a"}},
            {"dump_id": 2, "labels": ["Subject"], "props": {"id": "s1", "name": "n"}},
        ],
        "edges": [
            {
                "src": 1,
                "dst": 2,
                "type": "INPUT",
                "props": {"confidence": "nan", "weight": 1e999},
            },
            {
                # A FINITE control on the same predicate: the guards must keep this,
                # or "drop everything" would pass the assertions below.
                "src": 2,
                "dst": 1,
                "type": "INPUT",
                "props": {"confidence": 0.75},
            },
        ],
    }
    confidence = rdflib.URIRef(TORTOISE_NS + "confidence")
    weight = rdflib.URIRef(TORTOISE_NS + "weight")

    jld_text = serialize_jsonld(snapshot)
    json.loads(jld_text)  # a strict-JSON consumer must accept the document
    # A bare token is what breaks every non-Python parser; `"nan"` (a string) is fine.
    assert "NaN" not in jld_text
    assert "Infinity" not in jld_text

    g_jld = rdflib.Graph().parse(data=jld_text, format="json-ld")
    jld_conf = list(g_jld.objects(None, confidence))
    # The non-finite value SURVIVES — it is not silently dropped …
    nonfin = [o for o in jld_conf if str(o) == "nan"]
    assert len(nonfin) == 1, jld_conf
    # … and it is NOT typed `xsd:double`. This row is ALSO false pre-fix, but it is
    # never reached: reverting `_build_rdf_model`'s `isfinite` arm reddens the
    # bare-token guard (`assert "NaN" not in jld_text`) above first — measured, and the
    # reason this row is not the one that proves the guard.
    assert [o.datatype for o in nonfin] == [None], nonfin
    # … while the finite control is kept AND typed.
    fin = [o for o in jld_conf if str(o) == "0.75"]
    assert [o.datatype for o in fin] == [rdflib.XSD.double], fin
    assert list(g_jld.objects(None, weight)) == []

    ttl_text = serialize_turtle_star(snapshot)
    g_ttl = rdflib.Graph().parse(data=ttl_text, format="turtle")
    ttl_conf = list(g_ttl.objects(None, confidence))
    ttl_nonfin = [o for o in ttl_conf if str(o) == "nan"]
    assert len(ttl_nonfin) == 1, ttl_conf
    assert [o.datatype for o in ttl_nonfin] == [None], ttl_nonfin
    typed = [
        o for o in g_ttl.objects()
        if getattr(o, "datatype", None) == rdflib.XSD.double
    ]
    assert typed, "the finite control must still be a typed double"
    assert all(math.isfinite(float(o)) for o in typed)
    assert any(str(o) == "0.75" for o in typed)
    assert [str(o) for o in g_ttl.objects(None, weight)] == []
    # The two published formats still describe the same graph.
    assert g_jld.isomorphic(g_ttl)


def test_hosted_portable_export_refuses_an_uncovered_graph(
    hosted_export_client, monkeypatch
):
    """A PARTIALLY backfilled record must refuse, not serve a partial artifact.

    The reader's own empty-pair refusal only fires on a record with zero rows
    everywhere; a record that is short of the graph is the documented #15857 state
    and the sibling `_export_graph_snapshot` refuses it via
    `require_record_coverage` — so the portable format must too (review P1).
    """
    tc, _fake, _db_path, _audit = hosted_export_client
    from tortoise.event_store import RecordCoverageRefused

    def _refuse(*_a, **_k):
        raise RecordCoverageRefused("the record covers 3 of 9 nodes for g-custom-2")

    monkeypatch.setattr("tortoise.event_record.reads_from_record", lambda **_: True)
    monkeypatch.setattr(
        "tortoise.event_record.resolve_tenant_for_proj",
        lambda _proj: (ORG_ID, "g-custom-2"),
    )
    monkeypatch.setattr("tortoise.event_record.require_record_coverage", _refuse)
    app.dependency_overrides[get_current_user] = lambda: {"user_id": OWNER_UID}

    r = tc.get(f"/v1/graphs/g-custom-2/export?org_id={ORG_ID}&format=jsonld")
    # A degraded STORE, not a bad request: 503 — the same answer the events route
    # gives a `RecordCoverageRefused`. ⛔ PINNED, not `in (500, 503)`: the loose form
    # passes whichever way the classification regresses, including its removal.
    assert r.status_code == 503, r.text
    assert "@graph" not in r.text
    # …and the SAME condition answers the same status on the default format.
    r_t = tc.get(f"/v1/graphs/g-custom-2/export?org_id={ORG_ID}")
    assert r_t.status_code == 503, r_t.text


def test_hosted_tortoise_export_keeps_edges_into_a_surviving_event(
    hosted_export_client, monkeypatch
):
    """An edge whose endpoint SURVIVED the filter must not be dropped with it.

    Behaviour defended: ``live_only`` / ``exclude_episodic`` drop NODES, and an edge
    is kept when BOTH endpoints are among the surviving nodes. ``kept_ids`` was
    populated from points and entities only, so a decision Event that survived the
    filter lost every edge into it — one endpoint, two answers, the same shape the
    event LIST itself was fixed for (review P3).
    """
    tc, _fake, _db_path, _audit = hosted_export_client
    points = [{"id": "pt-1", "content": "a live claim", "kind": "statement"}]
    events = [
        {"id": "ev-dec", "seq": 2, "type": "DecisionRecorded", "eventKind": "decision"},
        {"id": "ev-turn", "seq": 1, "type": "TurnCaptured", "eventKind": "turn"},
    ]
    edges = [
        {"source": "ev-dec", "target": "pt-1", "relType": "CONTAINS"},
        {"source": "ev-turn", "target": "pt-1", "relType": "CONTAINS"},
    ]

    def _fake_snapshot(_graph_name, org_id=None):
        return (
            {"nodes": 3, "points": 1, "entities": 0, "edges": 2, "events": 2},
            [dict(p) for p in points],
            [],
            [dict(e) for e in events],
            [dict(e) for e in edges],
        )

    monkeypatch.setattr(ha_mod, "_export_graph_snapshot", _fake_snapshot)
    app.dependency_overrides[get_current_user] = lambda: {"user_id": OWNER_UID}

    r = tc.get(f"/v1/organizations/{ORG_ID}/export?format=tortoise&exclude_episodic=true")
    assert r.status_code == 200, r.text
    body = r.json()
    assert [e["id"] for e in body["events"]] == ["ev-dec"]
    sources = {e["source"] for e in body["edges"]}
    # The kept Event's edge survives…
    assert "ev-dec" in sources, body["edges"]
    # …and the dropped Event's edge does not (it points at a node that is gone).
    assert "ev-turn" not in sources, body["edges"]


def test_cli_export_decrypt_reads_the_key_from_the_environment(
    tmp_path, capsys, monkeypatch
):
    """`TORTOISE_BACKUP_KEY` is the documented default and must work with no `--key`.

    Behaviour defended: the flag's own help says the key defaults to
    ``TORTOISE_BACKUP_KEY`` because a key on argv is visible in ``ps`` and shell
    history. Every arm in this file passed ``--key``, so the recommended route — the
    one an operator following ``--help`` will use — was untested (review P3).
    """
    monkeypatch.delenv("TORTOISE_BACKUP_KEY", raising=False)

    db_path = str(tmp_path / "cli_envkey.db")
    sdk = TortoiseSDK(db_path=db_path)
    try:
        _seed_sdk_graph(sdk)
    finally:
        sdk.close()

    enc_out = tmp_path / "export.jsonld.tortoise"
    assert cli_main(["export", "--db", db_path, "--format", "jsonld",
                     "--output", str(enc_out)]) == 0
    summary = json.loads(capsys.readouterr().out.strip())
    assert summary["encrypted"] is True

    # No `--key` on argv: the key comes from the environment the help names.
    monkeypatch.setenv("TORTOISE_BACKUP_KEY", summary["key_b64"])
    dec_out = tmp_path / "plain_env.jsonld"
    assert cli_main(["export", "decrypt", str(enc_out), "--output", str(dec_out)]) == 0
    out = json.loads(capsys.readouterr().out.strip())
    assert out["status"] == "ok"
    assert json.loads(dec_out.read_text(encoding="utf-8"))["@graph"]
    assert stat.S_IMODE(dec_out.stat().st_mode) == 0o600

    # And with NEITHER source it still refuses rather than guessing.
    monkeypatch.delenv("TORTOISE_BACKUP_KEY", raising=False)
    dec_bare = tmp_path / "plain_bare.jsonld"
    assert cli_main(["export", "decrypt", str(enc_out), "--output", str(dec_bare)]) == 1
    assert not dec_bare.exists()


def test_hosted_graph_export_defaults_to_the_tortoise_format(hosted_export_client):
    """`/v1/graphs/{gid}/export` with NO `format` answers the default payload.

    Behaviour defended: the route's declared default is ``format=tortoise`` and the
    body is the tortoise JSON envelope, not a portable document. ⛔ NO ARM COVERED THE
    DEFAULT: every existing call passed an explicit `format=jsonld|turtle`, so a
    branch that assigned `record_graph_id` only inside the portable arm left the
    default path raising `UnboundLocalError` and answering 500 — the format most
    callers use (review P3, found while fixing the resolver scope, not by a test).
    """
    tc, _fake, db_path, audit_events = hosted_export_client

    sdk_custom = TortoiseSDK(db_path=db_path, namespace=f"{ORG_ID}_g-custom-2")
    custom_pt = sdk_custom._create_point("statement", "Default format knowledge")
    sdk_custom.close()

    app.dependency_overrides[get_current_user] = lambda: {"user_id": OWNER_UID}
    r = tc.get(f"/v1/graphs/g-custom-2/export?org_id={ORG_ID}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["schema_version"] == 1
    assert body["graph_id"] == "g-custom-2"
    assert any(p.get("id") == custom_pt["id"] for p in body["points"]), body["points"]
    assert r.headers["x-content-type-options"] == "nosniff"
    assert any(
        e["operation"] == "graph_export"
        and e["detail"].get("format") == "tortoise"
        and e["detail"].get("status") == "allowed"
        and e["detail"].get("reason") == "allowed"
        and e["detail"].get("graph_id") == "g-custom-2"
        for e in audit_events
    )


def test_hosted_graph_export_classifies_a_resolver_fault(hosted_export_client, monkeypatch):
    """A resolver fault on the portable arm is the endpoint's TYPED 500, not the framework's.

    Behaviour defended: the endpoint owns its failure surface. On a record-reading
    rung `_resolve_default_record_graph_id_sync` RAISES rather than answering None,
    and awaiting it outside the classifying `try` let the fault escape unclassified
    (dumped traceback, no typed detail, no log line, no audit). The sibling
    ``export_org`` wraps the same call for exactly this reason.
    """
    tc, _fake, _db_path, audit_events = hosted_export_client

    def _boom(_org_id):
        # A NON-transport fault: `_raise_503_if_cp_outage` deliberately maps only
        # RuntimeError / the redis outage family to 503, so anything else must reach
        # this endpoint's own typed 500 and be logged rather than masquerading as an
        # outage (or as the framework's unclassified answer).
        raise ValueError("namespace registry answered an unexpected row")

    monkeypatch.setattr(ha_mod, "_resolve_default_record_graph_id_sync", _boom)
    app.dependency_overrides[get_current_user] = lambda: {"user_id": OWNER_UID}

    before = len(audit_events)
    r = tc.get(f"/v1/graphs/default/export?org_id={ORG_ID}&format=jsonld")
    assert r.status_code == 500, r.text
    assert r.json().get("detail") == "Export failed", r.text
    assert len(audit_events) == before  # a failed export is not audited as one


def test_write_secure_bytes_replaces_the_directory_entry_not_the_linked_inode(tmp_path):
    """`--output` is a path an attacker may have pre-planted as a symlink/hard link.

    Behaviour defended: `write_secure_bytes` must REPLACE the directory entry
    (`_atomic_bytes`: temp + `os.replace`) rather than `O_TRUNC`-ing whatever the
    path resolves to — otherwise a planted link makes the decrypted graph truncate
    the link's TARGET, and the `0o600` lands on the wrong inode (mutation pass: the
    old `open(...,"wb") + chmod` passed every mode assertion).
    """
    import os

    from tortoise.export import write_secure_bytes

    # Symlink: the LINK is replaced, the target keeps its bytes and its mode.
    target = tmp_path / "outside.json"
    target.write_bytes(b"SECRET-OUTSIDE")
    os.chmod(target, 0o644)
    link = tmp_path / "out.jsonld"
    link.symlink_to(target)

    write_secure_bytes(link, b"artifact")
    assert not link.is_symlink()
    assert link.read_bytes() == b"artifact"
    assert stat.S_IMODE(link.stat().st_mode) == 0o600
    assert target.read_bytes() == b"SECRET-OUTSIDE"
    assert stat.S_IMODE(target.stat().st_mode) == 0o644

    # Hard link: the shared inode is NOT written through.
    original = tmp_path / "original.bin"
    original.write_bytes(b"KEEP")
    hard = tmp_path / "hard.bin"
    os.link(original, hard)
    write_secure_bytes(hard, b"new")
    assert hard.read_bytes() == b"new"
    assert original.read_bytes() == b"KEEP"


def test_open_portable_payload_detects_a_tampered_inner_content_digest():
    """The INNER `content_sha256` is a second, independent integrity check.

    `blob_sha256` covers the envelope (and the tampered-blob test exercises it);
    mutating the payload's own content digest is a different attack and used to have
    no arm at all (mutation pass, DEAD row).
    """
    import base64

    from tortoise.export import (
        artifact_bytes,
        build_portable_artifact,
        open_portable_or_dump_payload,
        parse_artifact,
    )

    art = build_portable_artifact(
        b'{"@context":{},"@graph":[]}\n', content_format="jsonld", encrypted=False
    )
    inner = json.loads(base64.b64decode(art["blob_b64"]).decode("utf-8"))
    import hashlib

    from tortoise.export import canonical_json_bytes

    inner["payload"]["content_sha256"] = "0" * 64
    # ⛔ Both OUTER digests must be recomputed, or they fire first and the INNER
    # `content_sha256` check is never reached (mutation pass: this arm was DEAD):
    # `blob_sha256` covers the blob, and `payload_sha256` covers the payload dict.
    inner["payload_sha256"] = hashlib.sha256(
        canonical_json_bytes(inner["payload"])
    ).hexdigest()
    tampered_blob = canonical_json_bytes(inner)
    art["blob_b64"] = base64.b64encode(tampered_blob).decode("ascii")
    art["blob_sha256"] = hashlib.sha256(tampered_blob).hexdigest()
    with pytest.raises(ExportError, match="content_sha256"):
        open_portable_or_dump_payload(parse_artifact(artifact_bytes(art)))


def test_export_snapshot_carries_pack_config_from_the_projection_on_the_record_rung(
    tmp_path, monkeypatch
):
    """The SOR holds no pack-install rows, so `pack_config` must come from the proj.

    Behaviour defended: the record branch builds ONE projection and passes it to
    `export_snapshot`, so the pack ontology is emitted on BOTH the resolved-tenant
    and the supplied-graph-id branch. Dropping that pass-through leaves the document
    without the pack class (mutation pass: no row owned this claim).
    """
    from tortoise.export import export_snapshot

    conn = _init_record_sqlite()
    conn.execute("INSERT INTO node_identity VALUES (?, 'g-custom-2', 'Point', 'pt-pack')", (ORG_ID,))
    conn.execute(
        "INSERT INTO point (org_id, graph_id, node_key, id, content, point_kind, status, cache_tier) "
        "VALUES (?, 'g-custom-2', 'pt-pack', 'pt-pack', 'pack knowledge', 'statement', 'live', 'graph')",
        (ORG_ID,),
    )
    conn.commit()
    monkeypatch.setattr(rp_mod, "scope_connection", lambda c, oid: c.cursor())

    sdk = TortoiseSDK(db_path=str(tmp_path / "pack.db"), namespace=ORG_ID)

    # ⛔ ONE projection for the whole record rung: the SOR has no pack-install rows, so
    # `pack_config` comes from the projection — and it must be carried on the snapshot
    # that ships. Dropping the pass-through (a `None` proj here) removes the key
    # entirely (mutation pass: no row owned this claim).
    snap = export_snapshot(
        conn=_PgLikeConn(conn), org_id=ORG_ID, graph_id="g-custom-2", proj=sdk._get_proj()
    )
    assert "pack_config" in snap
    assert "pack_config" not in export_snapshot(
        conn=_PgLikeConn(conn), org_id=ORG_ID, graph_id="g-custom-2"
    )
