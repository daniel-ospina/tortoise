"""#16502 — custom tenant pack + explicit-conn/quiet Postgres SKOS seeding.

Covers the three gaps reported by the #15705 SKOS audit and the Round-1
review invariants on PR #16537:
1. ``upsert_tenant_manifest`` seeds a custom manifest's SKOS Concepts/links
   (including links targeting shipped starter-pack concepts) into BOTH
   FalkorDB (graph cache) and Postgres (acquiring tenant scope + org advisory
   lock before routing through ``live_write.replay_seed_events`` +
   ``backfill_kind_concept_relations``), while honoring caller-owned
   ``record_conn`` transactions, unarmed SDKs, and non-poisoning cache rules.
2. ``RecordWriter.write`` seeds SKOS Type Schemes for explicit ``conn=`` and
   custom ``connect=`` callers too; an explicit caller-owned transaction always
   defers the seeded mark so a rollback retries on the next write, and
   non-driver doubles are skipped via ``_SeedConnectionUnsupported``.
3. ``seed_quiet_record_tenants`` operates under ``tortoise_record_app`` RLS
   (``scope_connection`` + ``public.record_cursor``, ``ValueError`` when
   ``org_id`` is omitted); ``provision_graph_record`` re-applies
   ``_bound_provision_statements`` on the post-commit transaction and commits
   twice on success (or rolls back the quiet-seed leg without failing
   provisioning).
4. Hosted production callers (``upload_pack_manifest`` and ``import_org`` /
   ``_apply_import_pack_config``) bind the tenant's record scope onto the SDK
   so custom manifest uploads and restores seed Postgres when armed.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
import yaml
from starlette.requests import Request

from tortoise import hosted_api, live_write, record_projection, supabase_control
from tortoise import record_allocator as ra
from tortoise import record_writer as rw
from tortoise import skos_type_seeder as seeder
from tortoise.concept_cache import deterministic_concept_id
from tortoise.ids import deterministic_scheme_id
from tortoise.pack_manifest_store import upsert_tenant_manifest
from tortoise.sdk import TortoiseSDK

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
      related: [core:rule, product-strategy:customer]
      exactMatch: [tenant-ops:masterAgreement]
    - slug: tenant-ops:masterAgreement
      scheme: core:objectTypes
      schemeRole: kind
      prefLabel: Master Agreement
      broader: [core:agreement]
    - slug: tenant-ops:escalation
      scheme: core:objectTypes
      schemeRole: kind
      prefLabel: Escalation
      broader: [dev:issue]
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
        self._last_sql = ""
        self._last_params: object = None

    def execute(self, sql, params=None) -> None:
        text = str(sql)
        self._last_sql = text
        self._last_params = params
        self._conn.statements.append((text, params))
        self._conn.trace.append(("SQL", text, params, self._conn.guc_set))
        if text == record_projection.TENANT_GUC_SQL and params:
            self._conn.guc_set = params[0]
        if ("FROM public.concept_scheme" in text
                or "FROM public.record_cursor" in text):
            assert self._conn.guc_set is not None, (
                "tenant GUC must be set before a tenant-scoped query"
            )

    def fetchall(self):
        return list(self._conn.rows or [])

    def fetchone(self):
        if self._last_sql == record_projection.TENANT_SCOPE_SQL:
            return (self._conn.guc_set, False)
        if "FROM public.concept_scheme" in self._last_sql and self._last_params:
            org_p, graph_p, _scheme = self._last_params
            assert self._conn.guc_set == org_p, (
                f"public.concept_scheme queried under wrong GUC "
                f"{self._conn.guc_set!r} != {org_p!r}"
            )
            return (1,) if (org_p, graph_p) in self._conn.seeded_schemes else None
        rows = self.fetchall()
        return rows[0] if rows else None

    def close(self) -> None:
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


class _FakeConn:
    """DB-API double supporting real ``scope_connection`` GUC verification."""

    def __init__(self, *, driver_identity: bool = False) -> None:
        self.statements: list[tuple[str, object]] = []
        self.trace: list[tuple[object, ...]] = []
        self.rows: list[tuple[str, str]] | None = None
        self.seeded_schemes: set[tuple[str, str]] = set()
        self.guc_set: str | None = None
        self.commits = 0
        self.rollbacks = 0
        if driver_identity:
            self.info = object()

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self)

    def commit(self) -> None:
        self.commits += 1
        self.guc_set = None
        self.trace.append(("COMMIT", self.commits))

    def rollback(self) -> None:
        self.rollbacks += 1
        self.guc_set = None
        self.trace.append(("ROLLBACK", self.rollbacks))

    def close(self) -> None:
        pass


def test_custom_manifest_seeds_both_stores_shipped_links_and_locks(
        tmp_path, monkeypatch) -> None:
    record_conn = _FakeConn(driver_identity=True)
    replayed: list[tuple[list[dict], list[tuple[str, object]]]] = []
    backfilled: list[tuple[str, str]] = []
    core_seeded: list[tuple[str, str]] = []

    def _fake_ensure_core(conn, *, org_id="", graph_id="", cache_key="",
                          defer_mark=False):
        core_seeded.append((org_id, graph_id))
        return {"applied": 1}

    def _fake_replay(events, conn, *, org_id="", graph_id=""):
        # Snapshot SQL already executed on conn BEFORE replay runs.
        replayed.append((list(events), list(conn.statements)))
        return len(events)

    def _fake_backfill(conn, *, org_id="", graph_id=""):
        backfilled.append((org_id, graph_id))
        return 2

    @contextlib.contextmanager
    def _fake_open():
        yield record_conn

    monkeypatch.setattr(seeder, "_SEEDED_RECORD_TENANTS", set())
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
        escalation_id = deterministic_concept_id(
            "core:objectTypes", "tenant-ops:escalation")
        agreement_id = deterministic_concept_id(
            "core:objectTypes", "core:agreement")
        rule_id = deterministic_concept_id("core:objectTypes", "core:rule")
        dev_issue_id = deterministic_concept_id("core:objectTypes", "dev:issue")
        ps_customer_id = deterministic_concept_id(
            "core:subjectTypes", "product-strategy:customer")

        # 1. Postgres routing: scope_connection + pg_advisory_xact_lock BEFORE replay.
        assert replayed, "Postgres seed events were never routed through live_write"
        events, pre_replay_sql = replayed[-1]
        sql_texts = [sql for sql, _params in pre_replay_sql]
        assert any(sql == record_projection.TENANT_GUC_SQL for sql in sql_texts), (
            "scope_connection tenant GUC was not set before replay"
        )
        assert any(sql == record_projection.TENANT_SCOPE_SQL for sql in sql_texts), (
            "scope_connection role verification did not run before replay"
        )
        assert any("pg_advisory_xact_lock" in sql for sql in sql_texts), (
            "org advisory lock was not acquired before replay"
        )
        guc_idx = next(
            i for i, (s, _) in enumerate(pre_replay_sql)
            if s == record_projection.TENANT_GUC_SQL
        )
        lock_idx = next(
            i for i, (s, _) in enumerate(pre_replay_sql)
            if "pg_advisory_xact_lock" in s
        )
        assert guc_idx < lock_idx

        scheme_events = {
            (e["slug"], e["role"])
            for e in events if e["type"] == "ConceptSchemeUpserted"
        }
        assert ("core:objectTypes", "kind") in scheme_events
        assert ("core:subjectTypes", "kind") in scheme_events
        assert ("tenant-ops:topics", "topic") in scheme_events
        # ONLY custom concepts are emitted — shipped concepts are NOT re-emitted.
        assert {
            e["slug"]: (e["origin"], e["pack_id"])
            for e in events if e["type"] == "ConceptCreated"
        } == {
            "tenant-ops:contract": ("pack", "tenant-ops"),
            "tenant-ops:masterAgreement": ("pack", "tenant-ops"),
            "tenant-ops:escalation": ("pack", "tenant-ops"),
            "tenant-ops:legal": ("pack", "tenant-ops"),
        }
        links = {
            (e["src_id"], e["tgt_id"], e["rel_type"])
            for e in events if e["type"] == "ConceptLinked"
        }
        assert (contract_id, agreement_id, "BROADER") in links
        assert (contract_id, rule_id, "RELATED") in links
        assert (contract_id, ps_customer_id, "RELATED") in links
        assert (contract_id, master_id, "EXACT_MATCH") in links
        # Custom concept broader targeting a shipped starter-pack concept emits ConceptLinked.
        assert (escalation_id, dev_issue_id, "BROADER") in links
        assert core_seeded == [(ORG, GRAPH)]
        assert backfilled == [(ORG, GRAPH)]
        assert record_conn.commits == 1

        # Undo the Postgres-seam monkeypatches before driving the graph write.
        monkeypatch.undo()

        # 2. FalkorDB graph carries the same vocabulary (incl. shipped-pack links).
        proj = sdk._get_proj()
        rows = proj.g.query(
            "MATCH (c:Concept {id: $id})-[:BROADER]->(p:Concept) "
            "RETURN c.slug, c.origin, c.packId, p.slug",
            params={"id": contract_id},
        ).result_set
        assert rows == [[
            "tenant-ops:contract", "pack", "tenant-ops", "core:agreement",
        ]]
        shipped_broader = proj.g.query(
            "MATCH (c:Concept {id: $id})-[:BROADER]->(p:Concept) "
            "RETURN p.slug",
            params={"id": escalation_id},
        ).result_set
        assert shipped_broader == [["dev:issue"]]
        links_graph = proj.g.query(
            "MATCH (c:Concept {id: $id})-[r:RELATED|EXACT_MATCH]->(t:Concept) "
            "RETURN type(r), t.slug ORDER BY type(r), t.slug",
            params={"id": contract_id},
        ).result_set
        assert links_graph == [
            ["EXACT_MATCH", "tenant-ops:masterAgreement"],
            ["RELATED", "core:rule"],
            ["RELATED", "product-strategy:customer"],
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


def test_custom_manifest_record_guards_caller_conn_unarmed_and_no_cache_poisoning(
        tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(seeder, "_SEEDED_RECORD_TENANTS", set())
    monkeypatch.delenv(rw.RECORD_DSN_ENV, raising=False)

    replayed: list[tuple[str, str]] = []
    monkeypatch.setattr(
        live_write, "replay_seed_events",
        lambda events, conn, *, org_id="", graph_id="": (
            replayed.append((org_id, graph_id)) or len(events)
        ),
    )
    monkeypatch.setattr(
        seeder, "backfill_kind_concept_relations",
        lambda conn, *, org_id="", graph_id="": 0,
    )

    sdk = TortoiseSDK(
        str(tmp_path / "graph.db"),
        event_log_path=str(tmp_path / "journal.jsonl"),
    )
    try:
        # 1. Unarmed SDK (TORTOISE_RECORD_DSN unset) with _record_tenant set:
        #    MUST NOT fall back to _record_tenant or open Postgres.
        sdk._bind_record_tenant(ORG, GRAPH)
        opened = {"count": 0}

        @contextlib.contextmanager
        def _forbid_open():
            opened["count"] += 1
            raise AssertionError("unarmed SDK must not open Postgres")
            yield  # pragma: no cover

        monkeypatch.setattr(sdk, "_open_pg_record", _forbid_open, raising=False)
        upsert_tenant_manifest(sdk, MANIFEST)
        assert opened["count"] == 0
        assert replayed == []

        # 2. Caller-owned record_conn with empty/missing tenant is skipped cleanly.
        unscoped_conn = _FakeConn(driver_identity=True)
        sdk._record_tenant = None
        upsert_tenant_manifest(sdk, MANIFEST, record_conn=unscoped_conn)
        assert unscoped_conn.statements == []
        assert unscoped_conn.commits == 0
        assert unscoped_conn.rollbacks == 0

        # 3. Caller-owned record_conn with explicit record_tenant:
        #    seeds on the caller's connection, NEVER commits, NEVER rolls back,
        #    and NEVER marks _SEEDED_RECORD_TENANTS.
        caller_conn = _FakeConn(driver_identity=True)
        upsert_tenant_manifest(
            sdk, MANIFEST, record_conn=caller_conn, record_tenant=(ORG, GRAPH),
        )
        assert caller_conn.commits == 0
        assert caller_conn.rollbacks == 0
        assert not seeder._SEEDED_RECORD_TENANTS
        assert (ORG, GRAPH) in replayed

        # Even if replay fails on caller-owned record_conn, do NOT roll back;
        # the error PROPAGATES so the caller knows its transaction is aborted.
        failing_conn = _FakeConn(driver_identity=True)
        monkeypatch.setattr(
            live_write, "replay_seed_events",
            lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("boom")),
        )
        with pytest.raises(RuntimeError, match="boom"):
            upsert_tenant_manifest(
                sdk, MANIFEST, record_conn=failing_conn,
                record_tenant=(ORG, GRAPH),
            )
        assert failing_conn.commits == 0
        assert failing_conn.rollbacks == 0
        assert not seeder._SEEDED_RECORD_TENANTS

        # 4. Core-seed failure on an OWNED connection MUST NOT poison
        #    _SEEDED_RECORD_TENANTS even when custom seeding + commit succeed.
        monkeypatch.setattr(
            live_write, "replay_seed_events",
            lambda events, conn, *, org_id="", graph_id="": len(events),
        )
        monkeypatch.setenv(rw.RECORD_DSN_ENV, "postgresql://record.test/db")
        sdk._bind_record_tenant(ORG, GRAPH)
        non_driver_conn = _FakeConn(driver_identity=False)

        @contextlib.contextmanager
        def _open_non_driver():
            yield non_driver_conn

        monkeypatch.setattr(sdk, "_open_pg_record", _open_non_driver, raising=False)
        upsert_tenant_manifest(sdk, MANIFEST)
        # Non-driver conn raises _SeedConnectionUnsupported during core seed;
        # custom seed still commits, and the tenant stays UNMARKED.
        assert non_driver_conn.commits == 1
        assert not seeder._SEEDED_RECORD_TENANTS

        # 5. Once core seeding succeeds on a driver-shaped owned connection,
        #    commit lands AND _SEEDED_RECORD_TENANTS is marked.
        driver_conn = _FakeConn(driver_identity=True)

        @contextlib.contextmanager
        def _open_driver():
            yield driver_conn

        monkeypatch.setattr(sdk, "_open_pg_record", _open_driver, raising=False)
        upsert_tenant_manifest(sdk, MANIFEST)
        assert driver_conn.commits == 1
        assert ("postgresql://record.test/db", ORG, GRAPH) in seeder._SEEDED_RECORD_TENANTS

        # 6. Caller-owned conn: a CORE-seed failure also propagates (it may
        #    have aborted the caller's transaction) instead of being swallowed.
        monkeypatch.setattr(seeder, "_SEEDED_RECORD_TENANTS", set())
        monkeypatch.setattr(
            seeder, "seed_type_schemes_to_store",
            lambda **kw: (_ for _ in ()).throw(RuntimeError("core-boom")),
        )
        core_fail_conn = _FakeConn(driver_identity=True)
        with pytest.raises(RuntimeError, match="core-boom"):
            upsert_tenant_manifest(
                sdk, MANIFEST, record_conn=core_fail_conn,
                record_tenant=(ORG, GRAPH),
            )
        assert core_fail_conn.commits == 0
        assert core_fail_conn.rollbacks == 0
    finally:
        sdk.close()


def test_record_writer_seeds_explicit_conn_custom_connect_rollback_retry_and_driver_guard(
        monkeypatch) -> None:
    from tests.test_record_writer_seam import FakeConnection

    dsn = "postgresql://record.test/db"
    monkeypatch.setattr(seeder, "_SEEDED_RECORD_TENANTS", set())
    monkeypatch.setenv(rw.RECORD_DSN_ENV, dsn)

    replay_calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        live_write, "replay_seed_events",
        lambda events, conn, *, org_id="", graph_id="": (
            replay_calls.append((org_id, graph_id)) or len(events)
        ),
    )
    monkeypatch.setattr(
        seeder, "backfill_kind_concept_relations",
        lambda conn, *, org_id="", graph_id="": 0,
    )

    writer = rw.RecordWriter(dsn=dsn)

    # 1. _SeedConnectionUnsupported guard: FakeConnection has NO `.info`, so
    #    best-effort seeding skips cleanly without failing the write or
    #    poisoning _SEEDED_RECORD_TENANTS.
    non_driver = FakeConnection()
    res_fake = writer.write(
        [RECORD], org_id=ORG, graph_id=GRAPH, conn=non_driver,
        position=False, defer_seed_mark=False,
    )
    assert res_fake.applied == 1
    assert replay_calls == []
    assert not seeder._SEEDED_RECORD_TENANTS

    # 2. Explicit driver-shaped conn: REAL ensure_record_type_schemes_seeded
    #    always defers marking even when caller passed defer_seed_mark=False.
    explicit = FakeConnection()
    explicit.info = object()
    first = writer.write(
        [RECORD], org_id=ORG, graph_id=GRAPH, conn=explicit,
        position=False, defer_seed_mark=False,
    )
    assert first.seed_cache_key == dsn
    assert replay_calls == [(ORG, GRAPH)]
    assert (dsn, ORG, GRAPH) not in seeder._SEEDED_RECORD_TENANTS

    # Simulating caller rollback (no mark_record_type_schemes_seeded call):
    # the next write MUST retry seeding.
    writer.write(
        [RECORD], org_id=ORG, graph_id=GRAPH, conn=explicit,
        position=False, defer_seed_mark=False,
    )
    assert replay_calls == [(ORG, GRAPH), (ORG, GRAPH)]

    # Simulating caller commit: marking the cache prevents re-seeding.
    seeder.mark_record_type_schemes_seeded(
        org_id=ORG, graph_id=GRAPH, cache_key=first.seed_cache_key,
    )
    assert (dsn, ORG, GRAPH) in seeder._SEEDED_RECORD_TENANTS
    writer.write(
        [RECORD], org_id=ORG, graph_id=GRAPH, conn=explicit,
        position=False, defer_seed_mark=False,
    )
    assert len(replay_calls) == 2

    # 3. Custom connect= hook with a fresh graph seeds and honors defer_seed_mark=False.
    # The hook returns a driver-backed WRAPPER that does not forward `.info`
    # directly (only through `_raw`), so the identity check must follow it.
    custom_graph = "graph-custom-16502"

    class _WrappedConn:
        def __init__(self, inner):
            self._raw = inner

        def cursor(self):
            return self._raw.cursor()

        def commit(self):
            self._raw.commit()

        def rollback(self):
            self._raw.rollback()

        def close(self):
            self._raw.close()

    inner_conn = FakeConnection()
    inner_conn.info = object()
    custom_conn = _WrappedConn(inner_conn)
    custom = rw.RecordWriter(dsn=dsn, connect=lambda _dsn: custom_conn)

    # A write failure AFTER seeding (record_projection.replay raises) must not
    # leave the tenant marked seeded: the writer parks the rolled-back handle.
    orig_replay = rw.record_projection.replay
    monkeypatch.setattr(
        rw.record_projection, "replay",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("replay boom")),
    )
    with pytest.raises(rw.RecordWriteError):
        custom.write(
            [RECORD], org_id=ORG, graph_id=custom_graph,
            position=False, defer_seed_mark=False,
        )
    assert (dsn, ORG, custom_graph) not in seeder._SEEDED_RECORD_TENANTS

    # On success a direct caller passing defer_seed_mark=False gets the mark
    # only after the write (and replay) succeeded; the next write skips it.
    monkeypatch.setattr(rw.record_projection, "replay", orig_replay)
    third = custom.write(
        [RECORD], org_id=ORG, graph_id=custom_graph,
        position=False, defer_seed_mark=False,
    )
    assert third.seed_cache_key == dsn
    assert replay_calls[-1] == (ORG, custom_graph)
    assert (dsn, ORG, custom_graph) in seeder._SEEDED_RECORD_TENANTS
    calls_after_success = len(replay_calls)
    custom.write(
        [RECORD], org_id=ORG, graph_id=custom_graph,
        position=False, defer_seed_mark=False,
    )
    assert len(replay_calls) == calls_after_success



def test_has_driver_identity_test_module_detection_by_source_path(
        monkeypatch, tmp_path) -> None:
    """A double in a module whose source is under this repo's tests/ is a test
    double even when its module name matches no test prefix; a production
    driver whose path merely contains a directory named `test` is not."""
    helper = ModuleType("conftest")
    helper.__file__ = str(Path(__file__).resolve().parent / "_helper.py")
    monkeypatch.setitem(sys.modules, "conftest", helper)

    fake = type("FakeConn", (), {"__module__": "conftest"})()
    assert seeder._has_driver_identity(fake) is False

    prod = ModuleType("acme_prod_driver")
    prod.__file__ = str(tmp_path / "test" / "acme_prod_driver.py")
    monkeypatch.setitem(sys.modules, "acme_prod_driver", prod)

    driver = type("ProdConn", (), {"__module__": "acme_prod_driver"})()
    assert seeder._has_driver_identity(driver) is True


def test_seed_quiet_record_tenants_rls_scoping_and_provisioning_hook(
        monkeypatch) -> None:
    conn = _FakeConn(driver_identity=True)
    seeded: list[tuple[str, str, bool]] = []

    def _fake_seed(*, record_conn, org_id="", graph_id="", backfill_relations=True):
        seeded.append((org_id, graph_id, backfill_relations))
        return {
            "schemes": 6, "concepts": 2, "links": 1, "events": 9,
            "applied": 3, "backfilled_relations": 1,
        }

    monkeypatch.setattr(seeder, "seed_type_schemes_to_store", _fake_seed)

    # 1. org_id=None raises ValueError under RLS (no cross-org enumeration).
    with pytest.raises(ValueError, match="requires org_id"):
        seeder.seed_quiet_record_tenants(conn)

    # 2. Single-org call seeds every returned graph (backfill enabled) and
    #    never issues a statement touching public.graphs (no grant on it).
    conn.rows = [("org-a", "graph-a1"), ("org-a", "graph-a2")]
    summary = seeder.seed_quiet_record_tenants(conn, org_id="org-a")
    assert seeded == [
        ("org-a", "graph-a1", True), ("org-a", "graph-a2", True),
    ]
    # Privilege invariant across EVERY statement the call issued.
    assert all(
        "public.graphs" not in str(sql) for sql, _params in conn.statements
    )
    assert summary["graphs"] == 2
    assert summary["seeded"] == [
        ("org-a", "graph-a1"), ("org-a", "graph-a2"),
    ]
    assert summary["concepts"] == 4
    assert summary["applied"] == 6

    # No rows means nothing to seed.
    conn.rows = []
    seeded.clear()
    empty = seeder.seed_quiet_record_tenants(conn, org_id="org-a")
    assert seeded == []
    assert empty["graphs"] == 0
    assert empty["applied"] == 0

    # 3. provision_graph_record: commits twice (cursor + quiet seed).
    quiet_calls: list[dict] = []
    monkeypatch.setattr(
        seeder, "seed_quiet_record_tenants",
        lambda connection, **kw: (
            connection.trace.append(("QUIET_SEED", kw))
            or quiet_calls.append(kw)
            or {"graphs": 1, "seeded": [(ORG, GRAPH)]}
        ),
    )
    monkeypatch.setattr(seeder, "_SEEDED_RECORD_TENANTS", set())
    provision_conn = _FakeConn(driver_identity=True)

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
    assert provision_conn.commits == 2
    # Quiet-seeded pairs are marked seeded only after the second commit.
    assert (
        "postgresql://record.test/db", ORG, GRAPH,
    ) in seeder._SEEDED_RECORD_TENANTS

    # 4. Quiet-seed failure rolls back the post-commit transaction without
    #    failing provisioning.
    failing_prov_conn = _FakeConn(driver_identity=True)
    monkeypatch.setattr(
        rw, "_default_connect", lambda _dsn, **_kw: failing_prov_conn)
    monkeypatch.setattr(
        seeder, "seed_quiet_record_tenants",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("seed failed")),
    )
    res_fail = rw.provision_graph_record(org_id=ORG, graph_id=GRAPH)
    assert res_fail["provisioned"] is True
    assert failing_prov_conn.commits == 1
    assert failing_prov_conn.rollbacks >= 1


def test_hosted_upload_pack_manifest_and_import_bind_record_tenant(
        tmp_path, monkeypatch) -> None:
    record_conn = _FakeConn(driver_identity=True)
    replayed: list[tuple[str, str, int]] = []

    @contextlib.contextmanager
    def _fake_open():
        yield record_conn

    monkeypatch.setattr(seeder, "_SEEDED_RECORD_TENANTS", set())
    monkeypatch.setattr(
        live_write, "replay_seed_events",
        lambda events, conn, *, org_id="", graph_id="": (
            replayed.append((org_id, graph_id, len(events))) or len(events)
        ),
    )
    monkeypatch.setattr(
        seeder, "backfill_kind_concept_relations",
        lambda conn, *, org_id="", graph_id="": 0,
    )
    monkeypatch.setattr(
        seeder, "ensure_record_type_schemes_seeded",
        lambda *a, **kw: {"applied": 1},
    )
    monkeypatch.setattr(supabase_control, "is_supabase_enabled", lambda: True)
    monkeypatch.setenv(rw.RECORD_DSN_ENV, "postgresql://record.test/db")

    sdk = TortoiseSDK(
        str(tmp_path / "graph.db"),
        event_log_path=str(tmp_path / "journal.jsonl"),
    )
    monkeypatch.setattr(sdk, "_open_pg_record", _fake_open, raising=False)
    monkeypatch.setattr(hosted_api, "_org_sdk_for_credential", lambda _org: sdk)
    try:
        raw_body = json.dumps({"manifest_yaml": MANIFEST}).encode("utf-8")

        async def _receive():
            return {"type": "http.request", "body": raw_body, "more_body": False}

        req = Request(
            {
                "type": "http",
                "http_version": "1.1",
                "method": "POST",
                "path": "/v1/packs/manifests",
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(raw_body)).encode("ascii")),
                ],
                "client": ("127.0.0.1", 12345),
            },
            receive=_receive,
        )
        org = {
            "org_id": ORG,
            "graph_id": None,
            "default_graph_id": GRAPH,
            "scopes": ["graphs:write"],
        }
        resp = asyncio.run(hosted_api.upload_pack_manifest(req, org=org))
        assert resp["activated"] is True
        assert resp["namespace"] == "tenant-ops"
        assert sdk._record_tenant == (ORG, GRAPH)
        assert replayed and replayed[-1][0] == ORG and replayed[-1][1] == GRAPH

        # Verify import pack-config path also seeds Postgres when bound via
        # _bind_default_graph_record_tenant (the exact binding import_org runs).
        replayed.clear()
        sdk._record_tenant = None
        hosted_api._bind_default_graph_record_tenant(
            sdk, ORG, default_graph_id=GRAPH,
        )
        assert sdk._record_tenant == (ORG, GRAPH)
        hosted_api._apply_import_pack_config(
            sdk,
            {"pack_config": {"schema_version": 1, "packs": [{
                "namespace": "tenant-ops",
                "status": "active",
                "yaml": MANIFEST,
            }]}},
        )
        assert replayed and replayed[-1][0] == ORG and replayed[-1][1] == GRAPH
    finally:
        sdk.close()


def test_custom_manifest_link_to_another_installed_tenant_pack_lands(
        tmp_path) -> None:
    """A custom manifest may link to a concept declared by ANOTHER installed
    tenant pack (validation admits it via the sibling set). The target concept
    is created in the same seed batch BEFORE the link, and the link lands in
    FalkorDB even when the sibling itself was not seeded first."""
    sibling_yaml = MANIFEST.replace("tenant-ops", "tenant-hr")
    linking_yaml = MANIFEST.replace(
        "exactMatch: [tenant-ops:masterAgreement]",
        "exactMatch: [tenant-ops:masterAgreement, tenant-hr:contract]",
    )
    events = seeder.build_custom_manifest_seed_events(
        yaml.safe_load(linking_yaml),
        available_manifests={"tenant-hr": sibling_yaml},
    )
    contract_id = deterministic_concept_id(
        "core:objectTypes", "tenant-ops:contract")
    sibling_id = deterministic_concept_id(
        "core:objectTypes", "tenant-hr:contract")
    created_idx = next(
        i for i, e in enumerate(events)
        if e["type"] == "ConceptCreated" and e["slug"] == "tenant-hr:contract"
    )
    link_idx = next(
        i for i, e in enumerate(events)
        if e["type"] == "ConceptLinked" and (e["src_id"], e["tgt_id"], e["rel_type"])
        == (contract_id, sibling_id, "EXACT_MATCH")
    )
    assert created_idx < link_idx, (
        "the sibling pack's target concept must be created before the link "
        "that references it, or the link is silently dropped")

    sdk = TortoiseSDK(
        str(tmp_path / "graph.db"),
        event_log_path=str(tmp_path / "journal.jsonl"),
    )
    try:
        upsert_tenant_manifest(
            sdk, linking_yaml, extra_manifests={"tenant-hr": sibling_yaml},
        )
        rows = sdk._get_proj().g.query(
            "MATCH (a:Concept {id: $a})-[:EXACT_MATCH]->(b:Concept {id: $b}) "
            "RETURN b.id",
            params={"a": contract_id, "b": sibling_id},
        ).result_set
        assert rows == [[sibling_id]]
    finally:
        sdk.close()


def test_rebuild_reseeds_uploaded_tenant_pack_skos(tmp_path) -> None:
    """Journal rebuilds restore :PackManifest but replay no custom concepts;
    without a re-seed hook the uploaded vocabulary and its HAS_KIND edges vanish."""
    from tortoise.log import EventLog

    events_dir = tmp_path / "events"
    events_dir.mkdir()
    sdk = TortoiseSDK(
        str(tmp_path / "graph.db"),
        event_log_path=str(events_dir / "events.jsonl"),
    )
    try:
        upsert_tenant_manifest(sdk, MANIFEST)
        contract_id = deterministic_concept_id(
            "core:objectTypes", "tenant-ops:contract")
        created = sdk.create_entity(
            "object", "Custom Contract", objectKind="tenant-ops:contract")
        entity_id = created["node"]["id"]
        proj = sdk._get_proj()

        def _assert_seeded() -> None:
            concept = proj.g.query(
                "MATCH (c:Concept {id: $id}) RETURN c.slug",
                params={"id": contract_id},
            ).result_set
            assert concept == [["tenant-ops:contract"]]
            edge = proj.g.query(
                "MATCH (n:Object {id: $id})-[:HAS_KIND]->(c:Concept) RETURN c.id",
                params={"id": entity_id},
            ).result_set
            assert edge == [[contract_id]]

        # rebuild_all restores :PackManifest via the config snapshot.
        proj.rebuild_all(str(events_dir), confirm_destructive=True)
        _assert_seeded()
        # single-log rebuild restores the tenant manifest too (#16537 round-3).
        proj.rebuild(
            EventLog(str(events_dir / "events.jsonl")),
            confirm_destructive=True,
        )
        _assert_seeded()
    finally:
        sdk.close()

    # Empty journal (no kind-carrying entity): custom links to SHIPPED concepts
    # must still resolve because the re-seed ensures core/starter schemes first.
    empty_dir = tmp_path / "empty_events"
    empty_dir.mkdir()
    sdk2 = TortoiseSDK(
        str(tmp_path / "graph2.db"),
        event_log_path=str(empty_dir / "events.jsonl"),
    )
    try:
        upsert_tenant_manifest(sdk2, MANIFEST)
        contract_id = deterministic_concept_id(
            "core:objectTypes", "tenant-ops:contract")
        agreement_id = deterministic_concept_id(
            "core:objectTypes", "core:agreement")
        proj2 = sdk2._get_proj()
        proj2.rebuild_all(str(empty_dir), confirm_destructive=True)
        rows = proj2.g.query(
            "MATCH (a:Concept {id: $a})-[:BROADER]->(b:Concept {id: $b}) "
            "RETURN b.id",
            params={"a": contract_id, "b": agreement_id},
        ).result_set
        assert rows == [[agreement_id]]
    finally:
        sdk2.close()


def test_rebuild_aborts_before_wipe_when_config_capture_fails(
        tmp_path, monkeypatch) -> None:
    from tortoise import projection as projection_mod
    from tortoise.log import EventLog

    events_dir = tmp_path / "events"
    events_dir.mkdir()
    sdk = TortoiseSDK(
        str(tmp_path / "graph.db"),
        event_log_path=str(events_dir / "events.jsonl"),
    )
    try:
        upsert_tenant_manifest(sdk, MANIFEST)
        proj = sdk._get_proj()
        monkeypatch.setattr(
            projection_mod, "_capture_config_snapshot",
            lambda _g: (_ for _ in ()).throw(RuntimeError("capture failed")),
        )
        with pytest.raises(RuntimeError, match="refusing the destructive wipe"):
            proj.rebuild(
                EventLog(str(events_dir / "events.jsonl")),
                confirm_destructive=True,
            )
        rows = proj.g.query(
            "MATCH (m:PackManifest {namespace: $ns}) RETURN m.namespace",
            params={"ns": "tenant-ops"},
        ).result_set
        assert rows == [["tenant-ops"]]
    finally:
        sdk.close()


class _SeedAbort(Exception):
    """A seed SQL failure carrying the driver SQLSTATE that aborted the txn."""

    def __init__(self, sqlstate: str, message: str = "seed SQL failed") -> None:
        super().__init__(message)
        self.pgcode = sqlstate


def test_record_writer_surfaces_seed_sql_cause_and_retries_retryable_abort(
        monkeypatch) -> None:
    """#15094: a seed SQL error that aborts the shared record transaction must
    surface its real cause (not the downstream 25P02 replay failure) and a
    retryable seed abort must reach the bounded retry.

    Seeding shares the record transaction (#15783). Postgres aborts that
    transaction on the first seed statement error, so calling
    ``record_projection.replay`` anyway raises ``InFailedSqlTransaction/25P02``
    at ``set_config``, masking the real cause on ``/health`` and classifying it
    as non-retryable. A seed failure without a SQLSTATE aborted nothing, so
    replay still runs and an invalid plan can report ``plan_refused`` (the
    #15783 owner decision).
    """
    from tortoise import monitoring

    dsn = "postgresql://probe:probe@record.invalid:5432/probe"
    monkeypatch.setenv(rw.RECORD_DSN_ENV, dsn)
    monkeypatch.delenv(rw.RECORD_SINGLE_TENANT_ENV, raising=False)
    monkeypatch.delenv("TORTOISE_RECORD_ORG_ID", raising=False)
    monkeypatch.delenv("TORTOISE_RECORD_GRAPH_ID", raising=False)
    monkeypatch.setattr(rw, "LIVE_WRITE_RETRY_BACKOFF_SECONDS", 0.0)
    monkeypatch.setattr(rw, "_breaker_open_until", 0.0, raising=False)
    monkeypatch.setattr(seeder, "_SEEDED_RECORD_TENANTS", set())

    class _Conn:
        def __init__(self) -> None:
            self.commits = 0

        def commit(self) -> None:
            self.commits += 1

        def rollback(self) -> None:
            pass

        def close(self) -> None:
            pass

    for sqlstate, expected_calls, expected_cause, expected_retries in (
        ("57014", rw.LIVE_WRITE_MAX_ATTEMPTS, "_SeedAbort/57014",
         {"retrying": rw.LIVE_WRITE_MAX_ATTEMPTS - 1, "exhausted": 1}),
        ("42601", 1, "_SeedAbort/42601", {}),
    ):
        monitoring.clear_record_write_failure_counters()
        monitoring.clear_record_last_refusal()
        seed_calls: list[int] = []
        replay_calls: list[int] = []

        def _seed(*_a, _sqlstate=sqlstate, _calls=seed_calls, **_kw):
            _calls.append(1)
            raise _SeedAbort(_sqlstate)

        def _replay(*_a, _calls=replay_calls, **_kw):
            _calls.append(1)
            raise _SeedAbort("25P02", "set_config on aborted transaction")

        monkeypatch.setattr(seeder, "ensure_record_type_schemes_seeded", _seed)
        monkeypatch.setattr(rw.record_projection, "replay", _replay)
        monkeypatch.setattr(rw, "_default_connect", lambda _dsn: _Conn())

        result = rw.write_live_record(
            RECORD, tenant=(ORG, GRAPH), seq=None,
            allocate=True, journal_skipped=True,
        )

        assert result is not None and result.refusal == "write_failed", result
        assert replay_calls == [], (
            "replay ran on the transaction the seed SQL error had already "
            "aborted, which would mask the cause as 25P02")
        assert len(seed_calls) == expected_calls, (sqlstate, len(seed_calls))
        assert monitoring.record_refusing()["cause"] == expected_cause, (
            monitoring.record_refusing())
        assert monitoring.record_write_failure_cause_counts() == {
            expected_cause: 1}, monitoring.record_write_failure_cause_counts()
        assert monitoring.record_write_retry_outcome_counts() == {
            "retrying": expected_retries.get("retrying", 0),
            "recovered": 0,
            "exhausted": expected_retries.get("exhausted", 0),
        }

    # Pre-SQL seed failure: no SQLSTATE, nothing aborted -> replay still runs.
    monitoring.clear_record_write_failure_counters()
    monitoring.clear_record_last_refusal()
    replay_calls = []
    monkeypatch.setattr(
        seeder, "ensure_record_type_schemes_seeded",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("no cursor")),
    )
    monkeypatch.setattr(
        rw.record_projection, "replay",
        lambda *_a, **_kw: (replay_calls.append(1) or SimpleNamespace(
            events=1, statements=1, first_seq=1, last_seq=1)),
    )
    monkeypatch.setattr(rw, "_measure_written_bytes", lambda *_a, **_kw: None)
    monkeypatch.setattr(rw, "_default_connect", lambda _dsn: _Conn())

    applied = rw.write_live_record(
        RECORD, tenant=(ORG, GRAPH), seq=1, allocate=False)

    assert applied is not None and applied.applied, applied
    assert replay_calls == [1], (
        "a pre-SQL seed failure aborted nothing; replay must still run so an "
        "invalid plan can report plan_refused (#15783)")
