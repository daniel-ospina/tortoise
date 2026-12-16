"""#16502 — custom tenant pack + explicit-conn/quiet Postgres SKOS seeding.

Covers the three gaps reported by the #15705 SKOS audit:
1. ``upsert_tenant_manifest`` seeds a custom manifest's SKOS Concepts/links
   into BOTH FalkorDB (graph cache) and Postgres (routing through
   ``live_write.replay_seed_events`` + ``backfill_kind_concept_relations``), so
   a custom kind resolves ``kindConceptId`` + ``HAS_KIND`` in the graph.
2. ``RecordWriter.write`` seeds SKOS Type Schemes for explicit ``conn=`` and
   custom ``connect=`` callers too; an explicit caller-owned transaction always
   defers the seeded mark so a rollback retries on the next write.
3. ``seed_quiet_record_tenants`` seeds quiet graphs missing
   ``cs_core:objectTypes`` and skips already-seeded ones; the creation hook
   wires it into provisioning when the record is armed.
"""
from __future__ import annotations

import contextlib
from types import SimpleNamespace

from tortoise import live_write, record_projection
from tortoise import record_allocator as ra
from tortoise import record_writer as rw
from tortoise import skos_type_seeder as seeder
from tortoise.concept_cache import deterministic_concept_id
from tortoise.ids import deterministic_scheme_id
from tortoise.pack_manifest_store import upsert_tenant_manifest
from tortoise.sdk import TortoiseSDK
from tortoise.skos_kind_resolver import SCHEME_IDS

MANIFEST = """namespace: tenant-ops
name: Tenant Operations
version: 0.1.0
tier: free
ontology:
  extends: core
  concepts:
    - slug: tenant-ops:contract
      scheme: core:objectTypes
      schemeRole: kind
      prefLabel: Contract
      altLabels: [contract]
      broader: [core:agreement]
      related: [core:rule]
      exactMatch: [tenant-ops:masterAgreement]
    - slug: tenant-ops:masterAgreement
      scheme: core:objectTypes
      schemeRole: kind
      prefLabel: Master Agreement
      broader: [core:agreement]
    - slug: tenant-ops:legal
      scheme: tenant-ops:topics
      schemeRole: topic
      prefLabel: Legal
      definition: Legal topic concept
"""

ORG, GRAPH = "org-16502", "graph-16502"
RECORD = {
    "type": "PointAdded",
    "ts": "2026-12-16T00:00:00Z",
    "id": "p-16502",
    "point": {"id": "p-16502", "content": "claim", "pointKind": "statement"},
}


class _FakeCursor:
    def __init__(self, conn: _FakeConn) -> None:
        self._conn = conn

    def execute(self, sql, params=None) -> None:
        self._conn.statements.append((str(sql), params))

    def fetchall(self):
        return list(self._conn.rows or [])

    def fetchone(self):
        rows = self.fetchall()
        return rows[0] if rows else None

    def close(self) -> None:
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


class _FakeConn:
    """Minimal DB-API double (no driver ``.info``, like a unit-test fake)."""

    def __init__(self) -> None:
        self.statements: list[tuple[str, object]] = []
        self.rows: list[tuple[str, str]] | None = None
        self.commits = 0
        self.rollbacks = 0

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self)

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1

    def close(self) -> None:
        pass


def test_custom_manifest_seeds_both_stores_and_custom_kind_resolves(
        tmp_path, monkeypatch) -> None:
    record_conn = _FakeConn()
    replayed: list[list[dict]] = []
    backfilled: list[tuple[str, str]] = []
    core_seeded: list[tuple[str, str]] = []

    def _fake_ensure_core(conn, *, org_id="", graph_id="", cache_key="",
                          defer_mark=False):
        core_seeded.append((org_id, graph_id))
        return {"applied": 1}

    @contextlib.contextmanager
    def _fake_scope(conn, org_id):
        cur = conn.cursor()
        try:
            yield cur
        finally:
            cur.close()

    def _fake_replay(events, conn, *, org_id="", graph_id=""):
        replayed.append(list(events))
        return len(events)

    def _fake_backfill(conn, *, org_id="", graph_id=""):
        backfilled.append((org_id, graph_id))
        return 2

    @contextlib.contextmanager
    def _fake_open():
        yield record_conn

    monkeypatch.setattr(record_projection, "scope_connection", _fake_scope)
    monkeypatch.setattr(live_write, "replay_seed_events", _fake_replay)
    monkeypatch.setattr(seeder, "backfill_kind_concept_relations", _fake_backfill)
    monkeypatch.setattr(seeder, "ensure_record_type_schemes_seeded", _fake_ensure_core)

    sdk = TortoiseSDK(
        str(tmp_path / "graph.db"),
        event_log_path=str(tmp_path / "journal.jsonl"),
    )
    monkeypatch.setattr(sdk, "_pg_record_scope", lambda: (ORG, GRAPH), raising=False)
    monkeypatch.setattr(sdk, "_open_pg_record", _fake_open, raising=False)
    try:
        result = upsert_tenant_manifest(sdk, MANIFEST)
        assert result["namespace"] == "tenant-ops"

        contract_id = deterministic_concept_id(
            "core:objectTypes", "tenant-ops:contract")
        master_id = deterministic_concept_id(
            "core:objectTypes", "tenant-ops:masterAgreement")
        agreement_id = deterministic_concept_id(
            "core:objectTypes", "core:agreement")
        rule_id = deterministic_concept_id("core:objectTypes", "core:rule")

        # 1. Postgres routing: live_write.replay_seed_events + backfill.
        assert replayed, "Postgres seed events were never routed through live_write"
        events = replayed[-1]
        scheme_events = {
            (e["slug"], e["role"])
            for e in events if e["type"] == "ConceptSchemeUpserted"
        }
        assert ("core:objectTypes", "kind") in scheme_events
        assert ("tenant-ops:topics", "topic") in scheme_events
        assert {
            e["slug"]: (e["origin"], e["pack_id"])
            for e in events if e["type"] == "ConceptCreated"
        } == {
            "tenant-ops:contract": ("pack", "tenant-ops"),
            "tenant-ops:masterAgreement": ("pack", "tenant-ops"),
            "tenant-ops:legal": ("pack", "tenant-ops"),
        }
        links = {
            (e["src_id"], e["tgt_id"], e["rel_type"])
            for e in events if e["type"] == "ConceptLinked"
        }
        assert (contract_id, agreement_id, "BROADER") in links
        assert (contract_id, rule_id, "RELATED") in links
        assert (contract_id, master_id, "EXACT_MATCH") in links
        assert core_seeded == [(ORG, GRAPH)]
        assert backfilled == [(ORG, GRAPH)]
        assert record_conn.commits >= 1

        # Undo the Postgres-seam monkeypatches before driving the graph write.
        monkeypatch.undo()

        # 2. FalkorDB graph carries the same vocabulary and resolves the kind.
        proj = sdk._get_proj()
        rows = proj.g.query(
            "MATCH (c:Concept {id: $id})-[:BROADER]->(p:Concept) "
            "RETURN c.slug, c.origin, c.packId, p.slug",
            params={"id": contract_id},
        ).result_set
        assert rows == [[
            "tenant-ops:contract", "pack", "tenant-ops", "core:agreement",
        ]]
        links_graph = proj.g.query(
            "MATCH (c:Concept {id: $id})-[r:RELATED|EXACT_MATCH]->(t:Concept) "
            "RETURN type(r), t.slug ORDER BY type(r), t.slug",
            params={"id": contract_id},
        ).result_set
        assert links_graph == [
            ["EXACT_MATCH", "tenant-ops:masterAgreement"],
            ["RELATED", "core:rule"],
        ]
        schemes = proj.g.query(
            "MATCH (s:ConceptScheme {id: $id}) RETURN s.slug, s.role",
            params={"id": deterministic_scheme_id("tenant-ops:topics")},
        ).result_set
        assert schemes == [["tenant-ops:topics", "topic"]]

        created = sdk.create_entity(
            "object", "Custom Contract", objectKind="tenant-ops:contract")
        node = created["node"]
        assert node["kindConceptId"] == contract_id
        edge = proj.g.query(
            "MATCH (n:Object {id: $id})-[:HAS_KIND]->(c:Concept) RETURN c.id",
            params={"id": node["id"]},
        ).result_set
        assert edge == [[contract_id]]
    finally:
        sdk.close()


def test_record_writer_seeds_explicit_conn_and_custom_connect_once_committed(
        monkeypatch) -> None:
    calls: list[tuple[tuple[str, str], dict]] = []

    def _fake_ensure(conn, *, org_id="", graph_id="", cache_key="",
                     defer_mark=False):
        calls.append(((org_id, graph_id), {
            "cache_key": cache_key, "defer_mark": defer_mark,
        }))
        return {"applied": 1}

    from tests.test_record_writer_seam import FakeConnection

    monkeypatch.setattr(seeder, "ensure_record_type_schemes_seeded", _fake_ensure)
    monkeypatch.setenv(rw.RECORD_DSN_ENV, "postgresql://record.test/db")

    explicit = FakeConnection()
    writer = rw.RecordWriter(dsn="postgresql://record.test/db")
    first = writer.write(
        [RECORD], org_id=ORG, graph_id=GRAPH, conn=explicit,
        position=False, defer_seed_mark=False,
    )
    # Explicit conn is the caller's transaction: mark is ALWAYS deferred.
    assert calls[-1] == ((ORG, GRAPH), {
        "cache_key": "postgresql://record.test/db", "defer_mark": True,
    })
    assert first.seed_cache_key == "postgresql://record.test/db"

    # No commit/mark happened (simulating a rollback): the next write retries.
    writer.write(
        [RECORD], org_id=ORG, graph_id=GRAPH, conn=explicit,
        position=False, defer_seed_mark=False,
    )
    assert len(calls) == 2

    custom_conn = FakeConnection()
    custom = rw.RecordWriter(
        dsn="postgresql://record.test/db", connect=lambda _dsn: custom_conn)
    third = custom.write(
        [RECORD], org_id=ORG, graph_id=GRAPH, position=False,
    )
    assert len(calls) == 3
    assert calls[-1][0] == (ORG, GRAPH)
    assert third.seed_cache_key == "postgresql://record.test/db"


def test_seed_quiet_record_tenants_filters_and_provisioning_wires_it(
        monkeypatch) -> None:
    conn = _FakeConn()
    conn.rows = [("org-a", "graph-a"), ("org-b", "graph-b")]
    seeded: list[tuple[str, str, bool]] = []

    def _fake_seed(*, record_conn, org_id="", graph_id="", backfill_relations=True):
        seeded.append((org_id, graph_id, backfill_relations))
        return {
            "schemes": 6, "concepts": 2, "links": 1, "events": 9,
            "applied": 3, "backfilled_relations": 1,
        }

    monkeypatch.setattr(seeder, "seed_type_schemes_to_store", _fake_seed)
    summary = seeder.seed_quiet_record_tenants(conn, org_id="org-a")
    assert seeded == [
        ("org-a", "graph-a", True), ("org-b", "graph-b", True),
    ]
    # The query targets graphs lacking cs_core:objectTypes and filters by org.
    query_sql, query_params = conn.statements[-1]
    assert "public.graphs" in query_sql
    assert "public.concept_scheme" in query_sql
    assert "NOT EXISTS" in query_sql.upper()
    assert query_params == ("org-a", SCHEME_IDS["core:objectTypes"])
    assert summary["graphs"] == 2
    assert summary["concepts"] == 4
    assert summary["applied"] == 6

    # Already-seeded graphs are excluded by the NOT EXISTS query itself.
    conn.rows = []
    seeded.clear()
    empty = seeder.seed_quiet_record_tenants(conn)
    assert seeded == []
    assert empty["graphs"] == 0
    assert empty["applied"] == 0

    # The armed creation hook wires the quiet-tenant seeder into provisioning.
    quiet_calls: list[dict] = []
    monkeypatch.setattr(
        seeder, "seed_quiet_record_tenants",
        lambda connection, **kw: (quiet_calls.append(kw) or {"graphs": 1}),
    )
    provision_conn = _FakeConn()

    def _fake_provision(conn, *, org_id, graph_id, enumerated_floor=None):
        return SimpleNamespace(
            seq=0, mode="active", already_cut_over=False, seeded=True)

    monkeypatch.setattr(ra, "provision_graph_record", _fake_provision)
    monkeypatch.setattr(
        rw, "_default_connect", lambda _dsn, **_kw: provision_conn)
    monkeypatch.setenv(rw.RECORD_DSN_ENV, "postgresql://record.test/db")
    result = rw.provision_graph_record(org_id=ORG, graph_id=GRAPH)
    assert result["provisioned"] is True
    assert quiet_calls == [{"org_id": ORG}]
    assert provision_conn.commits >= 1
