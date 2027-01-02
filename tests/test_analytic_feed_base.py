"""Coarse behavioral tests for the provider-neutral analytic-feed base (#16575).

Covers:
1. Runtime provider registration, built-in slug refusal, per-app router mount
   isolation in both orders, and atomic collision refusal.
2. Whole-batch PII refusal across nested payloads, cursor strings, non-JSON
   containers, delimited coordinates, and pre-tombstone whole-batch validation.
3. Atomic fenced snapshot commit (running & failed gaps, simultaneous retries,
   generation rotation, late fail_run non-clobber), Hosted API PATCH forgery
   guard (unregistered providers, rotation+progress mixing, regression, nullable
   clears, rotation resets), R3 visibility scoping, and atomic OAuth renewal.
4. Ontology §3.2 append-and-retire (ZERO aboutEvent links between Events),
   Money/Percent/Scalar + conflicting shape refusal across both entry points,
   3-revision chains & tampering non-resurrection, 2**53 vs 2**53+1 precision,
   and No False Freshness across both goal_judgement and sense_making_routes.
5. Checked durable writes across Indicator, Source, Event, aboutObject, and
   predecessor retirement for RecordWriteOutcome.REFUSED (dual + record-only)
   and LiveWrite(deferred=True, unprojected=1) with zero partial visibility and
   clean 1-revision retry convergence.
6. Real Postgres (PGlite / TORTOISE_RECORD_DSN) record_projection.replay ->
   cache_projection.read_record_view -> rebuild_from_record parity (JSONL
   absent), reconcile_erased_after_rebuild, and SQL mutation discrepancy proof.
7. Five-surface non-resurrecting erasure: fail-closed scope guard, cust_1 vs
   cust_10 boundary-safe + dict-key scrub, >1,000 paged rows/runs, post-
   disconnect empty connector_id erasure, unrelated-source control, and
   bidirectional Barrier races (no masking second erase call) across staging,
   publication, and checkpoint.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import threading
import uuid
from collections.abc import Iterable
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from cryptography.fernet import Fernet

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
os.environ.setdefault("TORTOISE_ENCRYPTION_KEY", Fernet.generate_key().decode())

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient
from starlette.routing import Mount as StarletteMount
from starlette.routing import Route as StarletteRoute

from tests._http_fixtures import patched_tortoise_sdk
from tests.fake_control_plane import FakeControlPlane
from tortoise import cache_projection as cp_proj
from tortoise import derived_invalidation as di
from tortoise import goal_judgement as gj
from tortoise import record_projection as rp
from tortoise import sense_making_routes as smr
from tortoise import supabase_control as sc
from tortoise.api import EventAPI
from tortoise.connectors.analytic_base import (
    ERASED_MARKER,
    AnalyticFeedConnector,
    AnalyticFeedStore,
    AnalyticReading,
    AnalyticSnapshotRow,
    IncompleteFeedProjectionError,
    PiiInSnapshotError,
    ReadingSpec,
    SnapshotKey,
    SnapshotRowRecord,
    SnapshotRunSpec,
    StaleConfigGenerationError,
    _route_signatures,
    erase_customer_pii,
    get_analytic_provider,
    mount_analytic_routers,
    project_indicator_reading,
    reconcile_erased_after_rebuild,
    register_analytic_provider,
    registered_analytic_providers,
    temporary_analytic_provider,
    unregister_analytic_provider,
)
from tortoise.exceptions import WriteNotLandedError
from tortoise.live_write import LiveWrite
from tortoise.money import money_props
from tortoise.percent import percent_props
from tortoise.quantity import quantity_props
from tortoise.record_writer import RecordWrite, RecordWriteOutcome
from tortoise.sense_making import ReadVisibilityPolicy
from tortoise.source_credibility import SOURCE_KIND_DEFAULTS

pytestmark = pytest.mark.usefixtures("force_sparse_tfidf")


@pytest.fixture(autouse=True)
def _allow_connector_ownership_writes():
    """These provider-neutral tests act as the internal analytic connector."""
    from tortoise import sdk as _sdk_mod

    token = _sdk_mod._INTERNAL_POINT_SCOPE_WRITE.set(True)
    try:
        yield
    finally:
        _sdk_mod._INTERNAL_POINT_SCOPE_WRITE.reset(token)

ORG_A = "org-analytic-a"
GRAPH_A = "graph-analytic-a"
REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_journaled_sdk(sdk_factory, journal_path: Path):
    """Build a fast embedded SDK bound to ``journal_path`` before graph boot."""
    sdk = sdk_factory()
    assert sdk._proj is None
    sdk._event_log_path = str(journal_path)
    return sdk


class _AllowSetVisibility:
    """Real ``ReadVisibilityPolicy`` admitting an explicit set of entity IDs."""

    def __init__(self, allowed_ids: Iterable[str]) -> None:
        self.allowed_ids: frozenset[str] = frozenset(allowed_ids)

    def allows_node(self, entity_id: str) -> bool:
        return entity_id in self.allowed_ids


class _SyntheticConnector(AnalyticFeedConnector):
    source_type = "synthetic_feed"


def _seed_connector(
    cp: FakeControlPlane,
    *,
    org_id: str = ORG_A,
    source_type: str = "synthetic_feed",
    graph_id: str = GRAPH_A,
    admission_scope: str = "org:default",
    logical_source_key: str = "synthetic_feed:acct_1",
    config_generation: int = 1,
) -> dict:
    row = sc.connector_create(
        cp,
        org_id=org_id,
        source_type=source_type,
        graph_id=graph_id,
        admission_scope=admission_scope,
        config_generation=config_generation,
        logical_source_key=logical_source_key,
    )
    assert row is not None
    return row


def _make_reading(
    connector_id: str,
    *,
    metric_key: str = "active_workspaces",
    indicator_slug: str = "active_workspaces",
    indicator_name: str = "Active Workspaces",
    value_props: dict | None = None,
    window_start: str = "2026-12-01T00:00:00Z",
    window_end: str = "2026-12-02T00:00:00Z",
    started_at: str | None = None,
    definition_version: str = "v1",
    payload_hash: str = "hash-v1",
    config_generation: int = 1,
    logical_source_key: str | None = "synthetic_feed:acct_1",
    external_coordinate: str | None = None,
    source_kind: str = "analytic_snapshot",
    source_uri: str = "https://feed.example.test/snapshots/1",
) -> AnalyticReading:
    key = SnapshotKey(
        connector_id=connector_id,
        metric_key=metric_key,
        window_start=window_start,
        window_end=window_end,
        definition_version=definition_version,
        logical_source_key=logical_source_key,
        config_generation=config_generation,
    )
    return AnalyticReading(
        snapshot_key=key,
        indicator_slug=indicator_slug,
        indicator_name=indicator_name,
        value_props=value_props or quantity_props(42, unit="workspaces", quantity_exponent=0),
        started_at=started_at or window_end,
        window_start=window_start,
        window_end=window_end,
        observed_at="2026-12-02T00:05:00Z",
        definition_version=definition_version,
        source_kind=source_kind,
        source_uri=source_uri,
        payload_hash=payload_hash,
        external_coordinate=external_coordinate,
    )


def _translate_psycopg_to_pg(sql: str) -> str:
    """Convert unquoted ``%s`` placeholders and ``%%`` escapes into ``$1..$n``."""
    out: list[str] = []
    idx = 0
    param_num = 0
    in_quote = False
    n = len(sql)
    while idx < n:
        ch = sql[idx]
        if ch == "'":
            out.append(ch)
            if in_quote and idx + 1 < n and sql[idx + 1] == "'":
                out.append("'")
                idx += 2
                continue
            in_quote = not in_quote
            idx += 1
            continue
        if not in_quote and idx + 1 < n and sql[idx:idx + 2] == "%s":
            param_num += 1
            out.append(f"${param_num}")
            idx += 2
            continue
        if not in_quote and idx + 1 < n and sql[idx:idx + 2] == "%%":
            out.append("%")
            idx += 2
            continue
        out.append(ch)
        idx += 1
    return "".join(out)


class _PGliteCursor:
    def __init__(self, conn: _PGliteRecordConnection) -> None:
        self._conn = conn
        self.description: list[tuple[str]] | None = None
        self.rowcount: int = -1
        self._rows: list[dict] = []
        self._pos = 0

    def __enter__(self) -> _PGliteCursor:
        return self

    def __exit__(self, *_args) -> None:
        return None

    def execute(self, sql: str, params=None) -> _PGliteCursor:
        pg_sql = _translate_psycopg_to_pg(sql)

        def _adapt(val):
            if hasattr(val, "obj"):
                return json.dumps(val.obj)
            if isinstance(val, dict):
                return json.dumps(val)
            return val

        param_list = [_adapt(p) for p in (params or ())]
        res = self._conn._rpc("query", {"sql": pg_sql, "params": param_list})
        fields = res.get("fields") or []
        self.description = [(f["name"],) for f in fields] if fields else None
        date_fields = {f["name"]: f.get("dataTypeID") for f in fields if f.get("dataTypeID") in (1082, 1114, 1184)}
        rows = res.get("rows") or []
        if date_fields:
            for row in rows:
                for col, oid in date_fields.items():
                    val = row.get(col)
                    if isinstance(val, str):
                        if oid == 1082:
                            row[col] = date.fromisoformat(val[:10])
                        else:
                            row[col] = datetime.fromisoformat(val)
        self._rows = rows
        affected = res.get("affectedRows")
        self.rowcount = int(affected) if affected is not None else len(self._rows)
        self._pos = 0
        return self

    def fetchall(self) -> list[dict]:
        out = self._rows[self._pos:]
        self._pos = len(self._rows)
        return out

    def fetchone(self) -> dict | None:
        if self._pos >= len(self._rows):
            return None
        row = self._rows[self._pos]
        self._pos += 1
        return row


class _PGliteRecordConnection:
    """Real PGlite Postgres connection enforcing migrations + RLS for tests."""

    # PGlite's `query` RPC prepares the statement, so it rejects a
    # multi-statement query carrying bind parameters with `42601 cannot insert
    # multiple commands into a prepared statement` — the same extended-protocol
    # limit psycopg3 has. Advertise that single-statement semantics so the
    # tenant scope takes the two-statement prologue (#18008).
    supports_multi_statement_simple_query = False

    def __init__(self, *, stop_before_migration: str | None = None) -> None:
        driver = r"""
import { PGlite } from '@electric-sql/pglite';
import { pg_trgm } from '@electric-sql/pglite/contrib/pg_trgm';
import { readFileSync, readdirSync } from 'node:fs';
import { createInterface } from 'node:readline';

const db = new PGlite({ extensions: { pg_trgm } });
await db.exec(`
  CREATE ROLE anon NOLOGIN;
  CREATE ROLE authenticated NOLOGIN;
  CREATE ROLE service_role NOLOGIN BYPASSRLS;
  GRANT USAGE ON SCHEMA public TO anon, authenticated, service_role;
  ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON TABLES TO anon, authenticated, service_role;
  ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON SEQUENCES TO anon, authenticated, service_role;
  ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT EXECUTE ON FUNCTIONS TO anon, authenticated, service_role;
  CREATE SCHEMA auth;
  CREATE TABLE auth.users (instance_id uuid, id uuid PRIMARY KEY, aud varchar(255), role varchar(255), email varchar(255) UNIQUE, encrypted_password varchar(255), email_confirmed_at timestamptz, last_sign_in_at timestamptz, raw_app_meta_data jsonb DEFAULT '{}', raw_user_meta_data jsonb DEFAULT '{}');
  CREATE TABLE auth.sessions (id uuid PRIMARY KEY, user_id uuid NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE);
  CREATE TABLE auth.identities (id uuid PRIMARY KEY, user_id uuid NOT NULL, provider text NOT NULL, provider_id text NOT NULL, identity_data jsonb, email text, created_at timestamptz NOT NULL DEFAULT now(), last_sign_in_at timestamptz, updated_at timestamptz NOT NULL DEFAULT now());
  CREATE OR REPLACE FUNCTION auth.uid() RETURNS uuid LANGUAGE sql STABLE AS $$ SELECT coalesce(nullif(current_setting('request.jwt.claim.sub', true), ''), '00000000-0000-0000-0000-000000000000')::uuid $$;
  CREATE OR REPLACE FUNCTION auth.jwt() RETURNS jsonb LANGUAGE sql STABLE AS $$ SELECT coalesce(nullif(current_setting('request.jwt.claims', true), ''), '{}')::jsonb $$;
  CREATE SCHEMA storage;
  CREATE TABLE storage.buckets (id text PRIMARY KEY, name text NOT NULL, public boolean NOT NULL DEFAULT false);
  CREATE TABLE storage.objects (id uuid PRIMARY KEY DEFAULT gen_random_uuid(), bucket_id text NOT NULL, name text NOT NULL, owner uuid, created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now());
  GRANT USAGE ON SCHEMA storage TO anon, authenticated, service_role;
  GRANT ALL ON storage.buckets, storage.objects TO anon, authenticated, service_role;
`);

function stripSqlComments(sql) {
  let out = '';
  let i = 0;
  while (i < sql.length) {
    const ch = sql[i];
    if (ch === "'") {
      out += ch;
      i += 1;
      while (i < sql.length) {
        out += sql[i];
        if (sql[i] === "'") {
          if (sql[i + 1] === "'") { out += sql[i + 1]; i += 2; continue; }
          i += 1;
          break;
        }
        i += 1;
      }
      continue;
    }
    if (ch === '-' && sql[i + 1] === '-') {
      while (i < sql.length && sql[i] !== '\n') i += 1;
      continue;
    }
    if (ch === '/' && sql[i + 1] === '*') {
      i += 2;
      while (i < sql.length && !(sql[i] === '*' && sql[i + 1] === '/')) i += 1;
      i += 2;
      out += '\n';
      continue;
    }
    out += ch;
    i += 1;
  }
  return out;
}

const migDir = process.env.MIG_DIR;
const stopBefore = process.env.STOP_BEFORE_MIGRATION || '';
const versionOf = (f) => (f.match(/^([0-9]+)_/) || [, f])[1];
const files = readdirSync(migDir)
  .filter((f) => f.endsWith('.sql'))
  .sort((a, b) => (versionOf(a) < versionOf(b) ? -1 : versionOf(a) > versionOf(b) ? 1 : 0));
for (const f of files) {
  if (stopBefore && f === stopBefore) {
    break;
  }
  const sql = readFileSync(`${migDir}/${f}`, 'utf8');
  const executable = stripSqlComments(sql);
  if (/CREATE\s+EXTENSION\s+(?:IF\s+NOT\s+EXISTS\s+)?["']?vector\b/i.test(executable)) {
    continue;
  }
  if (f === '20260813000002_metering_nodes_written.sql') {
    await db.exec('DROP FUNCTION IF EXISTS public.metering_increment(text, text, integer);');
  }
  await db.exec(sql);
}

process.stdout.write(JSON.stringify({ ready: true }) + '\n');
const rl = createInterface({ input: process.stdin, crlfDelay: Infinity });
for await (const line of rl) {
  if (!line.trim()) continue;
  const req = JSON.parse(line);
  try {
    if (req.op === 'exec') {
      await db.exec(req.sql);
      process.stdout.write(JSON.stringify({ ok: true }) + '\n');
    } else if (req.op === 'query') {
      const res = await db.query(req.sql, req.params || []);
      process.stdout.write(
        JSON.stringify({
          ok: true,
          fields: res.fields || [],
          rows: res.rows || [],
          affectedRows: res.affectedRows ?? 0,
        }, (k, v) => (typeof v === 'bigint' ? Number(v) : v)) + '\n'
      );
    } else if (req.op === 'close') {
      await db.close();
      process.stdout.write(JSON.stringify({ ok: true }) + '\n');
      process.exit(0);
    }
  } catch (err) {
    process.stdout.write(JSON.stringify({ ok: false, error: String(err && err.message || err) }) + '\n');
  }
}
"""
        env = dict(os.environ)
        env["MIG_DIR"] = str(REPO_ROOT / "supabase" / "migrations")
        if stop_before_migration:
            env["STOP_BEFORE_MIGRATION"] = stop_before_migration
        self._proc = subprocess.Popen(
            ["node", "--input-type=module", "-e", driver],
            cwd=str(REPO_ROOT / "supabase" / "tests" / "pglite"),
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert self._proc.stdout is not None
        ready_line = self._proc.stdout.readline()
        if not ready_line:
            err = self._proc.stderr.read() if self._proc.stderr else ""
            raise RuntimeError(f"PGlite helper failed to boot: {err}")
        ready = json.loads(ready_line)
        if not ready.get("ready"):
            raise RuntimeError(f"PGlite helper failed readiness: {ready}")

    def _rpc(self, op: str, payload: dict) -> dict:
        assert self._proc.stdin is not None and self._proc.stdout is not None
        self._proc.stdin.write(json.dumps({"op": op, **payload}) + "\n")
        self._proc.stdin.flush()
        line = self._proc.stdout.readline()
        if not line:
            err = self._proc.stderr.read() if self._proc.stderr else ""
            raise RuntimeError(f"PGlite EOF on {op}: {err}")
        res = json.loads(line)
        if not res.get("ok"):
            raise RuntimeError(res.get("error") or f"PGlite error on {op}")
        return res

    def exec_raw(self, sql: str) -> None:
        self._rpc("exec", {"sql": sql})

    def cursor(self) -> _PGliteCursor:
        return _PGliteCursor(self)

    def close(self) -> None:
        if self._proc.poll() is None:
            try:
                self._rpc("close", {})
            except Exception:
                self._proc.kill()
            self._proc.wait(timeout=5)


def _open_real_record_conn(org_id: str, graph_id: str):
    """Open a real Postgres/PGlite record connection seeded with one tenant."""
    dsn = os.environ.get("TORTOISE_RECORD_DSN")
    if dsn:
        import psycopg

        conn = psycopg.connect(dsn)
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO public.organizations (id, name, graph_name) "
                "VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
                (org_id, org_id, f"org_{org_id}"),
            )
            cur.execute(
                "INSERT INTO public.graphs (id, org_id, name, namespace) "
                "VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING",
                (graph_id, org_id, graph_id, f"org_{org_id}_{graph_id}"),
            )
        conn.commit()
        return conn, True

    pg = _PGliteRecordConnection()
    pg.exec_raw(
        f"INSERT INTO public.organizations (id, name, graph_name) "
        f"VALUES ('{org_id}', '{org_id}', 'org_{org_id}') ON CONFLICT DO NOTHING;\n"
        f"INSERT INTO public.graphs (id, org_id, name, namespace) "
        f"VALUES ('{graph_id}', '{org_id}', '{graph_id}', 'org_{org_id}_{graph_id}') "
        f"ON CONFLICT DO NOTHING;"
    )
    return pg, False


# ── 1. Runtime registration, mount isolation & atomic collision refusal ─────


def test_runtime_provider_registration_and_per_app_router_mounting() -> None:
    """Slug validation, built-in slug refusal, per-app mount isolation in both orders, and atomic collision refusal."""
    for bad in ("", "BadSlug", "1feed", "has-hyphen", "a"):
        with pytest.raises(ValueError, match="invalid analytic provider"):
            register_analytic_provider(bad)

    for builtin in ("github", "slack", "linear", "google_drive", "confluence", "notion", "asana"):
        with pytest.raises(ValueError, match="built-in connector slug"):
            register_analytic_provider(builtin)

    mount_calls: list[int] = []

    def _make_router_alpha() -> APIRouter:
        instance_id = len(mount_calls) + 1
        mount_calls.append(instance_id)
        calls = {"n": 0}
        router = APIRouter()

        @router.get("/health")
        def _health() -> dict:
            calls["n"] += 1
            return {"ok": True, "instance": instance_id, "calls": calls["n"]}

        return router

    def _make_router_beta() -> APIRouter:
        router = APIRouter()

        @router.get("/status")
        def _status() -> dict:
            return {"provider": "beta_feed"}

        return router

    with (
        temporary_analytic_provider(
            "synthetic_feed",
            connector_cls=_SyntheticConnector,
            router_factory=_make_router_alpha,
            source_kinds=("synthetic_metric",),
        ),
        temporary_analytic_provider(
            "beta_feed",
            connector_cls=_SyntheticConnector,
            router_factory=_make_router_beta,
            source_kinds=("beta_metric",),
        ),
    ):
        assert "synthetic_feed" in registered_analytic_providers()
        assert SOURCE_KIND_DEFAULTS["synthetic_metric"] is None
        info = get_analytic_provider("synthetic_feed")
        assert info is not None and info["connector_cls"] is _SyntheticConnector

        with pytest.raises(ValueError, match="already registered"):
            register_analytic_provider("synthetic_feed")

        # Separate FastAPI instances mounted in BOTH orders keep independent router state & counters
        app1 = FastAPI()
        app2 = FastAPI()
        assert mount_analytic_routers(app1) == ["/v1/connectors/beta_feed", "/v1/connectors/synthetic_feed"]
        assert mount_analytic_routers(app1) == ["/v1/connectors/beta_feed", "/v1/connectors/synthetic_feed"]
        assert mount_analytic_routers(app2) == ["/v1/connectors/beta_feed", "/v1/connectors/synthetic_feed"]

        app3 = FastAPI()
        app4 = FastAPI()
        assert mount_analytic_routers(app4) == ["/v1/connectors/beta_feed", "/v1/connectors/synthetic_feed"]
        assert mount_analytic_routers(app3) == ["/v1/connectors/beta_feed", "/v1/connectors/synthetic_feed"]

        r1a = TestClient(app1).get("/v1/connectors/synthetic_feed/health").json()
        r1b = TestClient(app1).get("/v1/connectors/synthetic_feed/health").json()
        r2a = TestClient(app2).get("/v1/connectors/synthetic_feed/health").json()
        r4a = TestClient(app4).get("/v1/connectors/synthetic_feed/health").json()
        assert r1a["calls"] == 1 and r1b["calls"] == 2
        assert r2a["calls"] == 1 and r4a["calls"] == 1
        assert len({r1a["instance"], r2a["instance"], r4a["instance"]}) == 3

        # Atomic multi-provider collision refusal: beta_feed collides -> NEITHER synthetic_feed nor beta_feed mounts!
        app_collide = FastAPI()

        @app_collide.get("/v1/connectors/beta_feed/status")
        def _existing_route() -> dict:
            return {"ok": True}

        before_paths = {getattr(r, "path", None) for r in app_collide.routes}
        with pytest.raises(ValueError, match="duplicate"):
            mount_analytic_routers(app_collide)
        after_paths = {getattr(r, "path", None) for r in app_collide.routes}
        assert after_paths == before_paths
        assert "/v1/connectors/synthetic_feed/health" not in after_paths
        assert not hasattr(app_collide.state, "analytic_router_prefixes")

    assert "synthetic_feed" not in registered_analytic_providers()
    assert "synthetic_metric" not in SOURCE_KIND_DEFAULTS
    assert unregister_analytic_provider("synthetic_feed") is False


def test_route_signatures_and_mount_collisions_across_included_routers() -> None:
    """Included-router wrappers, Starlette Route/Mount nesting, collisions, and idempotent mounts."""
    included = APIRouter()

    @included.get("/status")
    def _included_status() -> dict:
        return {"ok": True}

    app = FastAPI()
    app.include_router(included, prefix="/v1/connectors/example")
    assert ("GET", "/v1/connectors/example/status") in _route_signatures(app.routes)

    def _noop(*_args, **_kwargs) -> None:
        return None

    starlette_router = APIRouter()
    starlette_router.routes.append(
        StarletteRoute("/direct", endpoint=_noop, methods=["POST"]))
    starlette_router.routes.append(
        StarletteMount("/nested", routes=[
            StarletteRoute("/item", endpoint=_noop, methods=["GET", "PUT"]),
        ]))
    outer = APIRouter()
    outer.include_router(starlette_router, prefix="/inner")
    app_nested = FastAPI()
    app_nested.include_router(outer, prefix="/api")
    nested_sigs = _route_signatures(app_nested.routes)
    assert ("POST", "/api/inner/direct") in nested_sigs
    assert ("GET", "/api/inner/nested/item") in nested_sigs
    assert ("PUT", "/api/inner/nested/item") in nested_sigs

    def _make_alpha_router() -> APIRouter:
        router = APIRouter()

        @router.get("/health")
        def _health() -> dict:
            return {"ok": True}

        return router

    def _make_example_router() -> APIRouter:
        router = APIRouter()

        @router.get("/status")
        def _status() -> dict:
            return {"ok": True}

        return router

    with (
        temporary_analytic_provider("alpha_feed", router_factory=_make_alpha_router),
        temporary_analytic_provider("example", router_factory=_make_example_router),
    ):
        # Collision with an included pre-existing route refuses ALL providers atomically.
        app_collide = FastAPI()
        app_collide.include_router(
            included, prefix="/v1/connectors/example")
        before = _route_signatures(app_collide.routes)
        with pytest.raises(ValueError, match=r"duplicate.*example"):
            mount_analytic_routers(app_collide)
        assert _route_signatures(app_collide.routes) == before
        assert not hasattr(app_collide.state, "analytic_router_prefixes")

        # Double-call idempotency sees all included routes with zero false collisions.
        app_ok = FastAPI()
        first = mount_analytic_routers(app_ok)
        assert first == [
            "/v1/connectors/alpha_feed",
            "/v1/connectors/example",
        ]
        assert mount_analytic_routers(app_ok) == first
        app_sigs = _route_signatures(app_ok.routes)
        assert ("GET", "/v1/connectors/alpha_feed/health") in app_sigs
        assert ("GET", "/v1/connectors/example/status") in app_sigs

    def _make_duplicate_mount_router() -> APIRouter:
        router = APIRouter()
        inner = APIRouter()
        inner.routes.append(
            StarletteMount("/nested", routes=[
                StarletteRoute("/dup", endpoint=_noop, methods=["GET"]),
                StarletteRoute("/dup", endpoint=_noop, methods=["GET"]),
            ]))
        router.include_router(inner, prefix="/outer")
        return router

    with temporary_analytic_provider(
        "duplicate_feed", router_factory=_make_duplicate_mount_router
    ):
        app_dup = FastAPI()
        before_dup = _route_signatures(app_dup.routes)
        with pytest.raises(ValueError, match=r"duplicate.*duplicate_feed"):
            mount_analytic_routers(app_dup)
        assert _route_signatures(app_dup.routes) == before_dup
        assert not hasattr(app_dup.state, "analytic_router_prefixes")


# ── 2. Whole-batch PII refusal across payloads, coordinates, and cursors ────


def test_whole_batch_pii_refusal_payloads_coordinates_and_cursors() -> None:
    """Any PII key, raw email/phone string, delimited coordinate, or non-JSON type rejects the ENTIRE batch."""
    cp = FakeControlPlane(tables={"connectors": []})
    conn = _seed_connector(cp)
    store = AnalyticFeedStore(cp)

    for bad_cursor in (
        {"last": {"customerEmail": "x@y.z"}},
        {"after_token": "alice@example.com"},
        {"note": "dial +1-415-555-0199 next"},
        {"bad_container": {"nested_set_item"}},
    ):
        with pytest.raises(PiiInSnapshotError):
            store.begin_run(SnapshotRunSpec(
                org_id=ORG_A,
                graph_id=GRAPH_A,
                connector_id=conn["id"],
                config_generation=1,
                provider="synthetic_feed",
                period_start="2026-12-01T00:00:00Z",
                period_end="2026-12-02T00:00:00Z",
                payload_hash="h-cursor",
                watermark_cursor_snapshot=bad_cursor,
            ))
    assert cp.tables.get("connector_snapshot_runs", []) == []

    run_id = store.begin_run(SnapshotRunSpec(
        org_id=ORG_A,
        graph_id=GRAPH_A,
        connector_id=conn["id"],
        config_generation=1,
        provider="synthetic_feed",
        period_start="2026-12-01T00:00:00Z",
        period_end="2026-12-02T00:00:00Z",
        payload_hash="h-1",
    ))

    # Each PII key and string/container class tested in its own clean-first batch
    for bad_payload in (
        {"nested": {"ADDRESS": "hidden"}},
        {"deep": {"shipping": {"city": "NYC"}}},
        {"meta": {"customer_address": "1 Main St"}},
        {"meta": {"customer-phone": "+1-555-0100"}},
        {"nested": [{"billingAddress": "123 Main St"}]},
        {"nested": [{"billing_phone": "+1-555-0199"}]},
        {"raw_webhook": {"body": "..."}},
        {"invoicePDF": "base64..."},
        {"cardNumber": "4111"},
        {"summary": "reach user at alice@example.com"},
        {"summary": "call +1-415-555-0199"},
        {"non_json_set": {"x", "y"}},
        {"non_json_bytes": b"raw"},
    ):
        batch = [
            SnapshotRowRecord("account", "acct_clean_1", "2026-12-01T00:00:00Z", {"mrr_minor": 1000}),
            SnapshotRowRecord("account", "acct_dirty_2", "2026-12-01T00:00:00Z", bad_payload),
        ]
        with pytest.raises(PiiInSnapshotError):
            store.write_rows(run_id, ORG_A, conn["id"], "synthetic_feed", batch)
        assert cp.tables.get("connector_snapshot_rows", []) == []

    # Whole-batch PII check MUST execute BEFORE tombstone skipping
    sc.erasure_tombstone_add(
        cp, org_id=ORG_A, connector_id=conn["id"],
        logical_source_key="synthetic_feed:acct_1", external_coordinate="acct_tomb_dirty",
    )
    with pytest.raises(PiiInSnapshotError):
        store.write_rows(run_id, ORG_A, conn["id"], "synthetic_feed", [
            SnapshotRowRecord("account", "acct_clean_pre", "2026-12-01T00:00:00Z", {"count": 1}),
            SnapshotRowRecord("account", "acct_tomb_dirty", "2026-12-01T00:00:00Z", {"billing_phone": "+1-555-0100"}),
        ])
    assert cp.tables.get("connector_snapshot_rows", []) == []

    # Delimited person coordinates refused
    for bad_coord in (
        "jane@example.com",
        "synthetic_feed:jane@example.com",
        "cust/jane@example.com",
        "cust;+1-555-123-4567",
        "acct|5551234567",
    ):
        with pytest.raises(PiiInSnapshotError):
            store.write_rows(run_id, ORG_A, conn["id"], "synthetic_feed", [
                AnalyticSnapshotRow("account", bad_coord, "2026-12-01T00:00:00Z", {"count": 1}),
            ])
    assert cp.tables.get("connector_snapshot_rows", []) == []

    # Legitimate ISO dates, UUIDs, and non-PII metrics succeed
    ok_rows = [
        AnalyticSnapshotRow("daily_rollup", "2026-12-17", "2026-12-17T00:00:00Z",
                            {"metrics": {"emails_sent_count": 42, "uuid": str(uuid.uuid4())}}),
        AnalyticSnapshotRow("daily_rollup", "2026-12-01T12:00:00+00:00", "2026-12-01T12:00:00Z",
                            {"metrics": {"active_seats": 10, "ratio": "0.12345678"}}),
    ]
    assert store.write_rows(run_id, ORG_A, conn["id"], "synthetic_feed", ok_rows) == 2

    # FakeControlPlane enforces idx_snapshot_rows_run_coord (23505),
    # trg_snapshot_rows_refuse_tombstoned (P0001), and logical_source_key <> '' (23514).
    with pytest.raises(RuntimeError) as dup_exc:
        sc.snapshot_row_insert(
            cp,
            run_id=run_id,
            org_id=ORG_A,
            connector_id=conn["id"],
            provider="synthetic_feed",
            entity_kind="daily_rollup",
            external_coordinate="2026-12-17",
            effective_at="2026-12-17T00:00:00Z",
            normalized_payload_jsonb={"count": 99},
        )
    assert getattr(dup_exc.value, "pg_code", None) == "23505"

    with pytest.raises(RuntimeError, match="erased_coordinate_tombstoned") as trig_exc:
        sc.snapshot_row_insert(
            cp,
            run_id=run_id,
            org_id=ORG_A,
            connector_id=conn["id"],
            provider="synthetic_feed",
            entity_kind="account",
            external_coordinate="acct_tomb_dirty",
            effective_at="2026-12-17T00:00:00Z",
            normalized_payload_jsonb={"count": 1},
        )
    assert getattr(trig_exc.value, "pg_code", None) == "P0001"

    with pytest.raises(RuntimeError) as chk_exc:
        cp.query_with_total(
            "connector_erasure_tombstones",
            method="POST",
            json_body={
                "org_id": ORG_A,
                "connector_id": conn["id"],
                "logical_source_key": "",
                "external_coordinate": "acct_bad_empty_lsk",
            },
        )
    assert getattr(chk_exc.value, "pg_code", None) == "23514"

    for bad_commit_cursor in (
        {"customer_shipping": "123 Main"},
        {"last": "bob@example.com"},
        {"last": "+1 (415) 555-0199"},
    ):
        with pytest.raises(PiiInSnapshotError):
            store.commit_run(
                run_id,
                org_id=ORG_A,
                connector_id=conn["id"],
                expected_config_generation=1,
                new_cursor=bad_commit_cursor,
            )


# ── 3. Atomic prefix/gen commit, late fail_run, PATCH guard, R3, OAuth ──────


def test_atomic_prefix_generation_commit_and_late_fail_non_clobber() -> None:
    """Running & failed gaps block cursor advance; simultaneous retries do not stall; stale gen & late fail_run refused."""
    cp = FakeControlPlane(tables={"connectors": []})
    conn = _seed_connector(cp)
    store = AnalyticFeedStore(cp)

    r1_fail = store.begin_run(SnapshotRunSpec(
        org_id=ORG_A, graph_id=GRAPH_A, connector_id=conn["id"], config_generation=1,
        provider="synthetic_feed",
        period_start="2026-12-01T00:00:00Z", period_end="2026-12-02T00:00:00Z",
        payload_hash="h1-fail",
    ))
    r2 = store.begin_run(SnapshotRunSpec(
        org_id=ORG_A, graph_id=GRAPH_A, connector_id=conn["id"], config_generation=1,
        provider="synthetic_feed",
        period_start="2026-12-02T00:00:00Z", period_end="2026-12-03T00:00:00Z",
        payload_hash="h2",
    ))

    # Window 1 fails, Window 2 commits -> failed earlier window blocks cursor advance!
    fail_res = store.fail_run(
        r1_fail, org_id=ORG_A, connector_id=conn["id"],
        error_msg="upstream 503", expected_config_generation=1,
    )
    assert fail_res["failed"] is True and fail_res["connector_marked_error"] is True

    res2 = store.commit_run(
        r2, org_id=ORG_A, connector_id=conn["id"],
        expected_config_generation=1, new_cursor={"window": 2},
    )
    assert res2["committed"] is True and res2["cursor_advanced"] is False
    c_after_r2 = sc.connector_by_id(cp, ORG_A, conn["id"])
    assert c_after_r2["sync_cursor"] is None and c_after_r2["sync_status"] != "completed"

    # Committing an already-failed run must fail cleanly
    with pytest.raises(RuntimeError, match="invalid_run_status"):
        store.commit_run(
            r1_fail, org_id=ORG_A, connector_id=conn["id"],
            expected_config_generation=1, new_cursor={"window": 1},
        )

    # Late fail_run against already-committed r2 must NOT clobber it
    late_fail_r2 = store.fail_run(
        r2, org_id=ORG_A, connector_id=conn["id"],
        error_msg="forged fail", expected_config_generation=1,
    )
    assert late_fail_r2["failed"] is False and late_fail_r2["reason"] == "invalid_run_status"

    # Simultaneous retries for Window 1: one commits while duplicate stays 'running' -> cursor advances to Window 2!
    r1_retry = store.begin_run(SnapshotRunSpec(
        org_id=ORG_A, graph_id=GRAPH_A, connector_id=conn["id"], config_generation=1,
        provider="synthetic_feed",
        period_start="2026-12-01T00:00:00Z", period_end="2026-12-02T00:00:00Z",
        payload_hash="h1-retry",
    ))
    store.begin_run(SnapshotRunSpec(
        org_id=ORG_A, graph_id=GRAPH_A, connector_id=conn["id"], config_generation=1,
        provider="synthetic_feed",
        period_start="2026-12-01T00:00:00Z", period_end="2026-12-02T00:00:00Z",
        payload_hash="h1-dup",
    ))
    res1 = store.commit_run(
        r1_retry, org_id=ORG_A, connector_id=conn["id"],
        expected_config_generation=1, new_cursor={"window": 1},
    )
    assert res1["committed"] is True and res1["cursor_advanced"] is True
    c_after_r1 = sc.connector_by_id(cp, ORG_A, conn["id"])
    assert c_after_r1["sync_status"] == "completed"
    assert c_after_r1["sync_cursor"] == {"window": 2}
    assert c_after_r1["last_error"] is None

    # Generation bump mid-run fences stale workers on BOTH commit_run and fail_run
    # for BOTH old (1) and new (2) expected_config_generation!
    # Also test a pending 'running' earlier window blocking cursor advance, late fail_run
    # non-clobber after newer commit, and mixed 'Z' / '+00:00' _ts(...) normalization.
    r_run_early = store.begin_run(SnapshotRunSpec(
        org_id=ORG_A, graph_id=GRAPH_A, connector_id=conn["id"], config_generation=1,
        provider="synthetic_feed",
        period_start="2026-12-03T00:00:00Z", period_end="2026-12-04T00:00:00Z",
        payload_hash="h3-run-early",
    ))
    r_run_later = store.begin_run(SnapshotRunSpec(
        org_id=ORG_A, graph_id=GRAPH_A, connector_id=conn["id"], config_generation=1,
        provider="synthetic_feed",
        period_start="2026-12-04T00:00:00Z", period_end="2026-12-05T00:00:00Z",
        payload_hash="h4-run-later",
    ))
    res_run_gap = store.commit_run(
        r_run_later, org_id=ORG_A, connector_id=conn["id"],
        expected_config_generation=1, new_cursor={"window": 4},
    )
    assert res_run_gap["committed"] is True and res_run_gap["cursor_advanced"] is False
    assert res_run_gap["reason"] == "earlier_incomplete_run"
    assert sc.connector_by_id(cp, ORG_A, conn["id"])["sync_cursor"] == {"window": 2}

    late_fail_early = store.fail_run(
        r_run_early, org_id=ORG_A, connector_id=conn["id"],
        error_msg="late error after window 4 committed", expected_config_generation=1,
    )
    assert late_fail_early["failed"] is True and late_fail_early["connector_marked_error"] is False
    c_after_late_fail = sc.connector_by_id(cp, ORG_A, conn["id"])
    assert c_after_late_fail["sync_status"] != "error" and c_after_late_fail["last_error"] is None

    # Mixed Z vs +00:00 period timestamps match the same window and close the gap
    r_run_early_retry = store.begin_run(SnapshotRunSpec(
        org_id=ORG_A, graph_id=GRAPH_A, connector_id=conn["id"], config_generation=1,
        provider="synthetic_feed",
        period_start="2026-12-03T00:00:00+00:00", period_end="2026-12-04T00:00:00+00:00",
        payload_hash="h3-run-early-retry",
    ))
    res_mixed_tz = store.commit_run(
        r_run_early_retry, org_id=ORG_A, connector_id=conn["id"],
        expected_config_generation=1, new_cursor={"window": 3},
    )
    assert res_mixed_tz["committed"] is True and res_mixed_tz["cursor_advanced"] is True
    assert res_mixed_tz["sync_cursor"] == {"window": 4}

    r3_gen1 = store.begin_run(SnapshotRunSpec(
        org_id=ORG_A, graph_id=GRAPH_A, connector_id=conn["id"], config_generation=1,
        provider="synthetic_feed",
        period_start="2026-12-05T00:00:00Z", period_end="2026-12-06T00:00:00Z",
        payload_hash="h5-gen1",
    ))
    assert sc.connector_update(cp, ORG_A, conn["id"], config_generation=2, expected_config_generation=1)
    for bad_gen in (1, 2):
        with pytest.raises(StaleConfigGenerationError):
            store.commit_run(
                r3_gen1, org_id=ORG_A, connector_id=conn["id"],
                expected_config_generation=bad_gen, new_cursor={"window": 5},
            )
        with pytest.raises(StaleConfigGenerationError):
            store.fail_run(
                r3_gen1, org_id=ORG_A, connector_id=conn["id"],
                error_msg="stale", expected_config_generation=bad_gen,
            )


def test_hosted_api_connector_patch_forgery_guard_and_oauth_rollback(tmp_path, monkeypatch) -> None:
    """PATCH guard (incl. unregistered provider, combined rotation+progress, regression, nullable clear), R3 scoping, & atomic OAuth."""
    cp = FakeControlPlane(tables={"connectors": []})
    monkeypatch.setattr(sc, "is_supabase_enabled", lambda: True)
    monkeypatch.setattr(sc, "get_control_plane", lambda: cp)

    import tortoise.hosted_api as ha
    from tortoise.hosted_api import app, get_current_org_session_ungated

    caller_org: dict = {"org_id": ORG_A}
    app.dependency_overrides[get_current_org_session_ungated] = lambda: dict(caller_org)

    with patched_tortoise_sdk(str(tmp_path / "hosted-analytic.db")):
        try:
            with TestClient(app) as tc:
                with temporary_analytic_provider(
                    "acme_feed",
                    supports_oauth=True,
                    oauth_handler=lambda *, org_id, source_type: {
                        "auth_url": f"https://auth.example/{source_type}?org={org_id}"
                    },
                ):
                    created = tc.post("/v1/connectors", json={
                        "source_type": "acme_feed",
                        "graph_id": GRAPH_A,
                        "logical_source_key": "acme_feed:acct_9",
                    })
                    assert created.status_code == 200, created.text
                    cid = created.json()["connector"]["id"]
                    assert created.json()["connector"]["config_generation"] == 1

                    auth_r = tc.post("/v1/connectors/acme_feed/auth")
                    assert auth_r.status_code == 200 and "acme_feed" in auth_r.json()["auth_url"]

                # Even AFTER unregistering acme_feed, non-builtin connectors STILL enforce PATCH progress checks!
                assert tc.patch(f"/v1/connectors/{cid}", json={"config_generation": 99}).status_code == 422
                assert tc.patch(f"/v1/connectors/{cid}", json={"sync_cursor": {"forged": True}}).status_code == 422
                assert tc.patch(f"/v1/connectors/{cid}", json={"sync_status": "completed"}).status_code == 422
                assert tc.patch(f"/v1/connectors/{cid}", json={"sync_status": "error"}).status_code == 422
                assert tc.patch(f"/v1/connectors/{cid}", json={"last_error": None}).status_code == 422
                assert tc.patch(f"/v1/connectors/{cid}", json={"last_error": "forged"}).status_code == 422

                # Combined valid rotation + forged progress MUST be rejected atomically with 0 gen bump & 0 mutation
                mixed = tc.patch(
                    f"/v1/connectors/{cid}",
                    json={"config": {"plan": "ent"}, "sync_cursor": {"forged": True}},
                )
                assert mixed.status_code == 422
                mixed_null = tc.patch(
                    f"/v1/connectors/{cid}",
                    json={"config": {"plan": "ent"}, "last_error": None},
                )
                assert mixed_null.status_code == 422
                assert sc.connector_by_id(cp, ORG_A, cid)["config_generation"] == 1
                assert sc.connector_by_id(cp, ORG_A, cid)["config"] == {}

                # Rotation bumps config_generation and clears sync_cursor / last_error / sync_status
                sc.connector_update(
                    cp, ORG_A, cid,
                    sync_cursor={"old": 1}, last_error="old err", sync_status="error",
                )
                rot = tc.patch(f"/v1/connectors/{cid}", json={"admission_scope": "org:restricted"})
                assert rot.status_code == 200
                conn_gen2 = sc.connector_by_id(cp, ORG_A, cid)
                assert conn_gen2["config_generation"] == 2
                assert conn_gen2["sync_cursor"] is None
                assert conn_gen2["last_error"] is None
                assert conn_gen2["sync_status"] == "idle"

                # Commit two windows (w1, w2) under gen 2 + verify frontier-only cursor & null last_error clear
                store = AnalyticFeedStore(cp)
                r_w1 = store.begin_run(SnapshotRunSpec(
                    org_id=ORG_A, graph_id=GRAPH_A, connector_id=cid, config_generation=2,
                    provider="acme_feed",
                    period_start="2026-12-01T00:00:00Z", period_end="2026-12-02T00:00:00Z",
                    payload_hash="h-w1",
                ))
                r_w2 = store.begin_run(SnapshotRunSpec(
                    org_id=ORG_A, graph_id=GRAPH_A, connector_id=cid, config_generation=2,
                    provider="acme_feed",
                    period_start="2026-12-02T00:00:00Z", period_end="2026-12-03T00:00:00Z",
                    payload_hash="h-w2",
                ))
                store.commit_run(
                    r_w1, org_id=ORG_A, connector_id=cid,
                    expected_config_generation=2, new_cursor={"cursor": "c1"},
                )
                # Explicit last_error=null refused while r_w2 is still running
                assert tc.patch(f"/v1/connectors/{cid}", json={"last_error": None}).status_code == 422

                store.commit_run(
                    r_w2, org_id=ORG_A, connector_id=cid,
                    expected_config_generation=2, new_cursor={"cursor": "c2"},
                )
                # Cursor regression to w1 refused (422); latest frontier cursor w2 + last_error=null accepted!
                assert tc.patch(f"/v1/connectors/{cid}", json={"sync_cursor": {"cursor": "c1"}}).status_code == 422
                ok_patch = tc.patch(
                    f"/v1/connectors/{cid}",
                    json={"sync_cursor": {"cursor": "c2"}, "sync_status": "completed", "last_error": None},
                )
                assert ok_patch.status_code == 200, ok_patch.text

                # R3 visibility scoping: seed org:default on GRAPH_A + org:restricted on GRAPH_A + other graph connector
                c_default = _seed_connector(
                    cp, source_type="github", graph_id=GRAPH_A, admission_scope="org:default",
                    logical_source_key="github:a",
                )
                c_other_graph = _seed_connector(
                    cp, source_type="slack", graph_id="graph-other", admission_scope="org:default",
                    logical_source_key="slack:other",
                )

                # Restricted member (via real JWT session key `membership_role="member"`)
                # cannot see, mutate, create, or escalate into non-default admission_scope connectors.
                caller_org.clear()
                caller_org["org_id"] = ORG_A
                caller_org["membership_role"] = "member"
                mem_ids = {r["id"] for r in tc.get("/v1/connectors").json()["connectors"]}
                assert c_default["id"] in mem_ids and cid not in mem_ids
                assert tc.get(f"/v1/connectors/{cid}").status_code == 404
                assert tc.patch(f"/v1/connectors/{cid}", json={"config": {"x": 1}}).status_code == 404
                assert tc.request("DELETE", f"/v1/connectors/{cid}").status_code == 404
                assert tc.post("/v1/connectors", json={
                    "source_type": "notion",
                    "graph_id": GRAPH_A,
                    "admission_scope": "org:restricted",
                }).status_code == 403
                assert tc.patch(
                    f"/v1/connectors/{c_default['id']}",
                    json={"admission_scope": "org:restricted"},
                ).status_code == 403

                # Graph-bound key (bound to graph-other) cannot see, create, or retarget GRAPH_A connectors
                caller_org.clear()
                caller_org["org_id"] = ORG_A
                caller_org["graph_id"] = "graph-other"
                gb_ids = {r["id"] for r in tc.get("/v1/connectors").json()["connectors"]}
                assert gb_ids == {c_other_graph["id"]}
                assert tc.get(f"/v1/connectors/{cid}").status_code == 404
                assert tc.get(f"/v1/connectors/{c_default['id']}").status_code == 404
                assert tc.post("/v1/connectors", json={
                    "source_type": "asana",
                    "graph_id": GRAPH_A,
                    "admission_scope": "org:default",
                }).status_code == 403
                assert tc.patch(
                    f"/v1/connectors/{c_other_graph['id']}",
                    json={"graph_id": GRAPH_A},
                ).status_code == 403

                # Entitled admin sees all org connectors
                caller_org.clear()
                caller_org["org_id"] = ORG_A
                caller_org["role"] = "admin"
                adm_ids = {r["id"] for r in tc.get("/v1/connectors").json()["connectors"]}
                assert {cid, c_default["id"], c_other_graph["id"]} <= adm_ids

                # Scope-pinned roleless caller (team:alpha) is denied on team:beta across list/get/post/patch
                c_team_alpha = _seed_connector(
                    cp, source_type="confluence", graph_id=GRAPH_A, admission_scope="team:alpha",
                    logical_source_key="confluence:alpha",
                )
                c_team_beta = _seed_connector(
                    cp, source_type="linear", graph_id=GRAPH_A, admission_scope="team:beta",
                    logical_source_key="linear:beta",
                )
                caller_org.clear()
                caller_org["org_id"] = ORG_A
                caller_org["admission_scope"] = "team:alpha"
                pinned_ids = {r["id"] for r in tc.get("/v1/connectors").json()["connectors"]}
                assert c_team_alpha["id"] in pinned_ids and c_default["id"] in pinned_ids
                assert c_team_beta["id"] not in pinned_ids
                assert tc.get(f"/v1/connectors/{c_team_beta['id']}").status_code == 404
                assert tc.post("/v1/connectors", json={
                    "source_type": "google_drive",
                    "graph_id": GRAPH_A,
                    "admission_scope": "team:beta",
                }).status_code == 403
                assert tc.patch(
                    f"/v1/connectors/{c_team_alpha['id']}",
                    json={"admission_scope": "team:beta"},
                ).status_code == 403

                # Session-lane caller missing membership_role fails closed on non-default scopes
                caller_org.clear()
                caller_org["org_id"] = ORG_A
                caller_org["auth_lane"] = "session"
                sess_ids = {r["id"] for r in tc.get("/v1/connectors").json()["connectors"]}
                assert c_default["id"] in sess_ids
                assert c_team_beta["id"] not in sess_ids and cid not in sess_ids
                assert tc.get(f"/v1/connectors/{cid}").status_code == 404
                assert tc.post("/v1/connectors", json={
                    "source_type": "google_drive",
                    "graph_id": GRAPH_A,
                    "admission_scope": "team:finance",
                }).status_code == 403
                assert tc.patch(
                    f"/v1/connectors/{c_default['id']}",
                    json={"admission_scope": "team:finance"},
                ).status_code == 403

                # Blank / whitespace-only admission_scope is refused with HTTP 422 on POST & PATCH
                caller_org["membership_role"] = "owner"
                assert tc.post("/v1/connectors", json={
                    "source_type": "google_drive",
                    "graph_id": GRAPH_A,
                    "admission_scope": "   ",
                }).status_code == 422
                assert tc.patch(
                    f"/v1/connectors/{c_default['id']}",
                    json={"admission_scope": ""},
                ).status_code == 422
        finally:
            app.dependency_overrides.clear()

    # Atomic OAuth renewal tests: CAS conflict (409), RPC failure (no partial commit), success, onboarding isolation
    cp_oauth = FakeControlPlane(tables={"connectors": [], "organizations": [
        {"id": ORG_A, "name": "Org A", "graph_name": "org_a", "github_token_enc": "old-org-enc", "github_org": "old-gh"},
    ]})
    monkeypatch.setattr(sc, "get_control_plane", lambda: cp_oauth)
    monkeypatch.setenv("GITHUB_CLIENT_ID", "cid")
    monkeypatch.setenv("GITHUB_CLIENT_SECRET", "csec")
    gh_conn = sc.connector_create(
        cp_oauth, org_id=ORG_A, source_type="github",
        credential_enc="old-conn-enc", config_generation=1,
    )
    assert gh_conn is not None

    async def _fake_exchange(_code: str) -> str:
        return "gho-new-token"

    from tortoise.indexer.github_indexer import GitHubIndexer

    async def _fake_login(self) -> str | None:
        return None

    monkeypatch.setattr(GitHubIndexer, "current_login", _fake_login)
    monkeypatch.setattr(ha, "_exchange_github_token", _fake_exchange)
    monkeypatch.setattr(ha, "_update_onboarding_state", lambda *a, **k: None)
    monkeypatch.setattr(ha, "_start_index_job", lambda tid, kind="github", **kw: ("job-1", False))

    # 1. CAS conflict -> HTTP 409 and ZERO mutation to organizations or connectors
    real_renew = sc.oauth_org_and_connector_renew
    monkeypatch.setattr(
        sc,
        "oauth_org_and_connector_renew",
        lambda cp_, **kw: real_renew(cp_, **{**kw, "expected_config_generation": 99}),
    )
    ha._GITHUB_STATES["st-cas"] = {"org_id": ORG_A, "org": "acme", "created_at": 10**12, "connector_source_type": "github"}
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(ha.github_callback(code="abc", state="st-cas"))
    assert exc_info.value.status_code == 409
    assert cp_oauth.tables["organizations"][0]["github_token_enc"] == "old-org-enc"
    after_cas = sc.connector_by_id_with_secret(cp_oauth, ORG_A, gh_conn["id"])
    assert after_cas["credential_enc"] == "old-conn-enc" and after_cas["config_generation"] == 1

    # 2. Mid-RPC failure leaves zero partial commit on both created and rotated paths
    monkeypatch.setattr(sc, "oauth_org_and_connector_renew", real_renew)
    real_rpc_value = cp_oauth.rpc_value

    def _boom_rpc(fn, body=None):
        if fn == "renew_oauth_org_and_connector":
            raise RuntimeError("transient rpc outage")
        return real_rpc_value(fn, body)

    monkeypatch.setattr(cp_oauth, "rpc_value", _boom_rpc)
    ha._GITHUB_STATES["st-fail"] = {"org_id": ORG_A, "org": "acme", "created_at": 10**12, "connector_source_type": "github"}
    with pytest.raises(RuntimeError, match="transient rpc outage"):
        asyncio.run(ha.github_callback(code="abc", state="st-fail"))
    assert cp_oauth.tables["organizations"][0]["github_token_enc"] == "old-org-enc"
    assert sc.connector_by_id_with_secret(cp_oauth, ORG_A, gh_conn["id"])["config_generation"] == 1

    # 3. Successful atomic OAuth rotation updates both tables together
    monkeypatch.setattr(cp_oauth, "rpc_value", real_rpc_value)
    ha._GITHUB_STATES["st-ok"] = {"org_id": ORG_A, "org": "new-acme", "created_at": 10**12, "connector_source_type": "github"}
    resp = asyncio.run(ha.github_callback(code="abc", state="st-ok"))
    assert resp.status_code == 302
    assert cp_oauth.tables["organizations"][0]["github_org"] == "new-acme"
    assert cp_oauth.tables["organizations"][0]["github_token_enc"] != "old-org-enc"
    after_ok = sc.connector_by_id_with_secret(cp_oauth, ORG_A, gh_conn["id"])
    assert after_ok["config_generation"] == 2 and after_ok["credential_enc"] != "old-conn-enc"

    # 4. Onboarding OAuth WITHOUT connector_source_type updates org without creating any connector
    conn_count_before = len(cp_oauth.tables["connectors"])
    ha._GITHUB_STATES["st-onboard"] = {"org_id": ORG_A, "org": "onboard-gh", "created_at": 10**12}
    resp_onboard = asyncio.run(ha.github_callback(code="abc", state="st-onboard"))
    assert resp_onboard.status_code == 302
    assert cp_oauth.tables["organizations"][0]["github_org"] == "onboard-gh"
    assert len(cp_oauth.tables["connectors"]) == conn_count_before

    # 5. Mid-RPC failure on created path (org with NO pre-existing connector) leaves zero partial commit
    org_create = "org-oauth-create"
    cp_oauth.tables["organizations"].append({
        "id": org_create, "name": "Org Create", "graph_name": "org_create",
        "github_token_enc": None, "github_org": None,
    })
    monkeypatch.setattr(cp_oauth, "rpc_value", _boom_rpc)
    ha._GITHUB_STATES["st-create-fail"] = {
        "org_id": org_create, "org": "create-gh", "created_at": 10**12, "connector_source_type": "github",
    }
    with pytest.raises(RuntimeError, match="transient rpc outage"):
        asyncio.run(ha.github_callback(code="abc", state="st-create-fail"))
    org_create_row = next(r for r in cp_oauth.tables["organizations"] if r["id"] == org_create)
    assert org_create_row["github_token_enc"] is None and org_create_row["github_org"] is None
    assert sc.connector_by_org_source(cp_oauth, org_create, "github") is None

    monkeypatch.setattr(cp_oauth, "rpc_value", real_rpc_value)
    ha._GITHUB_STATES["st-create-ok"] = {
        "org_id": org_create, "org": "create-gh", "created_at": 10**12, "connector_source_type": "github",
    }
    resp_create = asyncio.run(ha.github_callback(code="abc", state="st-create-ok"))
    assert resp_create.status_code == 302
    assert org_create_row["github_token_enc"] is not None and org_create_row["github_org"] == "create-gh"
    created_conn = sc.connector_by_org_source(cp_oauth, org_create, "github")
    assert created_conn is not None and created_conn["config_generation"] == 1


# ── 4. Ontology §3.2, shapes, chains, Decimal >2**53, No False Freshness ────


def test_ontology_supersession_rotation_precision_and_dwell_invalidation(sdk_factory, tmp_path, monkeypatch) -> None:
    """Money/Percent/Scalar, shape conflicts, 3-rev + tamper non-resurrection, 2**53->2**53+1 e2e, and No False Freshness on ALL readers."""
    events_dir = tmp_path / "events_ontology"
    events_dir.mkdir()
    sdk = _make_journaled_sdk(sdk_factory, events_dir / "events.jsonl")
    try:
        cp = FakeControlPlane(tables={"connectors": []})
        conn = _seed_connector(cp)
        feed = _SyntheticConnector(cp=cp, sdk=sdk, org_id=ORG_A, connector_id=conn["id"], expected_generation=1)

        # Conflicting structured shapes refused through BOTH entry points on new keys
        conflict_money_qty = {**money_props(100, currency="USD", minor_unit_exponent=2), **quantity_props(10, unit="usd")}
        conflict_pct_money = {**percent_props(5000), **money_props(50, currency="USD", minor_unit_exponent=2)}
        for bad_vp in (conflict_money_qty, conflict_pct_money):
            with pytest.raises(ValueError, match="conflicting value shapes"):
                project_indicator_reading(
                    sdk,
                    ReadingSpec(
                        indicator_slug="ind_bad", indicator_name="Ind Bad", value_props=bad_vp,
                        started_at="2026-12-01T00:00:00Z", period_start="2026-12-01T00:00:00Z",
                        period_end="2026-12-02T00:00:00Z", definition_version="v1",
                        source_url="https://feed.example.test/1", source_kind="analytic_snapshot",
                        origin_key="k1",
                    ),
                )
            with pytest.raises(ValueError, match="conflicting value shapes"):
                feed.project_reading_event(
                    reading=_make_reading(conn["id"], value_props=bad_vp),
                    snapshot_run_id="run-bad",
                )

        # Positive Money, Percent, & Scalar end-to-end projection + supersession + judgement + rebuild
        shape_goals: list[tuple[str, str, str, int, str]] = []
        for kind_slug, vp1, vp2, threshold, exp_unit in (
            ("mrr_money", money_props(10000, currency="USD", minor_unit_exponent=2),
             money_props(25000, currency="USD", minor_unit_exponent=2), 200, "USD"),
            ("activation_pct", percent_props(4500), percent_props(8500), 80, "percent"),
            ("scalar_metric", {"value": 5, "unit": "seats"}, {"value": 12, "unit": "seats"}, 10, "seats"),
        ):
            res1 = feed.project_reading_event(
                reading=_make_reading(
                    conn["id"], metric_key=kind_slug, indicator_slug=kind_slug,
                    indicator_name=kind_slug, value_props=vp1, payload_hash=f"h1-{kind_slug}",
                ),
                snapshot_run_id=f"run-1-{kind_slug}",
            )
            res2 = feed.project_reading_event(
                reading=_make_reading(
                    conn["id"], metric_key=kind_slug, indicator_slug=kind_slug,
                    indicator_name=kind_slug, value_props=vp2, payload_hash=f"h2-{kind_slug}",
                ),
                snapshot_run_id=f"run-2-{kind_slug}",
            )
            assert res2["created"] is True and res2["revision"] == 2
            g_k = sdk._create_object(f"Goal {kind_slug}", objectKind="goal")
            j_k = gj.judge_and_record(
                sdk, goal_id=g_k["id"], indicator_id=res1["indicator_id"],
                target=gj.Target(comparator=">=", threshold=threshold, dwell=1, target_id=f"tgt-{kind_slug}"),
            )
            assert j_k["written"] is True and j_k["goalState"] == "met"
            assert gj.latest_readings(sdk, res1["indicator_id"])[0].unit == exp_unit
            shape_goals.append((kind_slug, res1["indicator_id"], g_k["id"], threshold, exp_unit))

        # Conflicting structured shapes ALSO refused on existing projected keys via BOTH entry points
        for bad_vp in (conflict_money_qty, conflict_pct_money):
            with pytest.raises(ValueError, match="conflicting value shapes"):
                project_indicator_reading(
                    sdk,
                    ReadingSpec(
                        indicator_slug="mrr_money", indicator_name="mrr_money", value_props=bad_vp,
                        started_at="2026-12-01T00:00:00Z", period_start="2026-12-01T00:00:00Z",
                        period_end="2026-12-02T00:00:00Z", definition_version="v1",
                        source_url="https://feed.example.test/1", source_kind="analytic_snapshot",
                        origin_key="mrr_money:existing",
                    ),
                )
            with pytest.raises(ValueError, match="conflicting value shapes"):
                feed.project_reading_event(
                    reading=_make_reading(
                        conn["id"], metric_key="mrr_money", indicator_slug="mrr_money",
                        indicator_name="mrr_money", value_props=bad_vp, payload_hash="h-bad-existing",
                    ),
                    snapshot_run_id="run-bad-existing",
                )

        # 3-revision chain r1 -> r2 -> r3 + status='live' / supersededBy=None tampering + EventAPI EntityMutated + tip withdrawal
        c1 = feed.project_reading_event(
            reading=_make_reading(conn["id"], metric_key="chain_m", indicator_slug="chain_m",
                                  indicator_name="Chain", value_props=quantity_props(10, unit="u"), payload_hash="c1"),
            snapshot_run_id="r-c1",
        )
        c2 = feed.project_reading_event(
            reading=_make_reading(conn["id"], metric_key="chain_m", indicator_slug="chain_m",
                                  indicator_name="Chain", value_props=quantity_props(20, unit="u"), payload_hash="c2"),
            snapshot_run_id="r-c2",
        )
        c3 = feed.project_reading_event(
            reading=_make_reading(conn["id"], metric_key="chain_m", indicator_slug="chain_m",
                                  indicator_name="Chain", value_props=quantity_props(30, unit="u"), payload_hash="c3"),
            snapshot_run_id="r-c3",
        )
        # Clear supersededBy on c1 and retract c2 -> c1 MUST stay excluded via c2.supersedesEventId
        sdk.update_knowledge(c1["event_id"], status="live", supersededBy=None)
        c1_tampered = sdk.get_entity(c1["event_id"], cache_only=True)
        assert c1_tampered.get("status") == "live" and not c1_tampered.get("supersededBy")
        sdk.update_knowledge(c2["event_id"], status="retracted")
        live_chain_ids = [rd.reading_id for rd in gj.latest_readings(sdk, c1["indicator_id"])]
        assert live_chain_ids == [c3["event_id"]]

        # EventAPI EntityMutated restoring c2 to status='live' + supersededBy=None MUST STILL keep c2 excluded via c3.supersedesEventId
        ev_api = EventAPI(sdk._get_event_log(), initiated_by="user", projection=sdk._get_proj())
        ev_api._emit(
            "EntityMutated",
            id=c2["event_id"],
            label="Event",
            op="restatus",
            state={"status": "live", "supersededBy": None},
        )
        c2_tampered = sdk.get_entity(c2["event_id"], cache_only=True)
        assert c2_tampered.get("status") == "live" and not c2_tampered.get("supersededBy")
        assert [rd.reading_id for rd in gj.latest_readings(sdk, c1["indicator_id"])] == [c3["event_id"]]

        # Supersession sweep truncation guard (RESULTSET_SIZE < _READINGS_PAGE_SIZE):
        # 1) Server returning 1 row per page (< batch=2) still pages cleanly to [c3]
        # 2) Server dropping supersession rows short of count(s) raises RuntimeError
        real_g = sdk._get_proj().g
        with monkeypatch.context() as mp:
            mp.setattr(gj, "_READINGS_PAGE_SIZE", 2)

            class _FakeResult:
                def __init__(self, rows: list) -> None:
                    self.result_set = rows

            class _CapSweepGraph:
                def ro_query(self, cypher, **kwargs):
                    res = real_g.ro_query(cypher, **kwargs)
                    if "$sup_batch" in cypher:
                        return _FakeResult(list(res.result_set[:1]))
                    return res

            mp.setattr(sdk._get_proj(), "g", _CapSweepGraph(), raising=False)
            assert [rd.reading_id for rd in gj.latest_readings(sdk, c1["indicator_id"])] == [c3["event_id"]]

            sup_calls = {"n": 0}

            class _DropSweepGraph:
                def ro_query(self, cypher, **kwargs):
                    res = real_g.ro_query(cypher, **kwargs)
                    if "$sup_batch" in cypher:
                        sup_calls["n"] += 1
                        return _FakeResult(list(res.result_set[:1]) if sup_calls["n"] == 1 else [])
                    return res

            mp.setattr(sdk._get_proj(), "g", _DropSweepGraph(), raising=False)
            with pytest.raises(RuntimeError, match="supersession sweep read"):
                gj.latest_readings(sdk, c1["indicator_id"])

        # Single observation against dwell=2 MUST NOT flip goal to met
        g_single = sdk._create_object("Dwell 2 Single", objectKind="goal")
        t_single = gj.Target(comparator=">=", threshold=20, dwell=2, target_id="tgt-s")
        j_single = gj.judge(sdk, indicator_id=c1["indicator_id"], goal_id=g_single["id"], target=t_single)
        assert j_single.state == "unknown" and j_single.reason == "dwell-holding"

        # Withdrawing TIP c3 must leave ZERO live readings (neither tampered c1 nor c2 resurrects!)
        sdk.update_knowledge(c3["event_id"], status="retracted")
        assert gj.latest_readings(sdk, c1["indicator_id"]) == []

        # Dwell=2 + No False Freshness across BOTH gj.judge AND sense_making_routes._prepare_visible_judgement
        ind_key = "active_workspaces"
        r1 = feed.project_reading_event(
            reading=_make_reading(
                conn["id"], metric_key=ind_key, indicator_slug=ind_key,
                value_props=quantity_props(110, unit="workspaces", quantity_exponent=0),
                window_start="2026-12-01T00:00:00Z", window_end="2026-12-02T00:00:00Z",
                payload_hash="h-w1-110",
            ),
            snapshot_run_id="run-w1",
        )
        r2 = feed.project_reading_event(
            reading=_make_reading(
                conn["id"], metric_key=ind_key, indicator_slug=ind_key,
                value_props=quantity_props(120, unit="workspaces", quantity_exponent=0),
                window_start="2026-12-02T00:00:00Z", window_end="2026-12-03T00:00:00Z",
                payload_hash="h-w2-120",
            ),
            snapshot_run_id="run-w2",
        )
        indicator_id = r1["indicator_id"]

        # find_live_reading_for_key normalizes default logical_source_key=None to this connector's binding
        looked_up_r2 = feed.find_live_reading_for_key(
            SnapshotKey(
                connector_id=conn["id"],
                metric_key=ind_key,
                window_start="2026-12-02T00:00:00Z",
                window_end="2026-12-03T00:00:00Z",
            )
        )
        assert looked_up_r2 is not None and looked_up_r2["event_id"] == r2["event_id"]

        # Rotation gen 1 -> gen 2 MUST NOT duplicate live reading or inflate dwell
        assert sc.connector_update(cp, ORG_A, conn["id"], config_generation=2, expected_config_generation=1)
        feed_gen2 = _SyntheticConnector(cp=cp, sdk=sdk, org_id=ORG_A, connector_id=conn["id"], expected_generation=2)
        r2_rot = feed_gen2.project_reading_event(
            reading=_make_reading(
                conn["id"], metric_key=ind_key, indicator_slug=ind_key,
                value_props=quantity_props(120, unit="workspaces", quantity_exponent=0),
                window_start="2026-12-02T00:00:00Z", window_end="2026-12-03T00:00:00Z",
                payload_hash="h-w2-120", config_generation=2,
            ),
            snapshot_run_id="run-w2-rot",
        )
        assert r2_rot["created"] is False and r2_rot["event_id"] == r2["event_id"]
        assert len(gj.latest_readings(sdk, indicator_id)) == 2

        goal = sdk._create_object("Grow workspaces", objectKind="goal")
        target = gj.Target(comparator=">=", threshold=100, dwell=2, target_id="tgt-dwell")
        j1 = gj.judge_and_record(sdk, goal_id=goal["id"], indicator_id=indicator_id, target=target)
        assert j1["written"] is True and j1["goalState"] == "met"

        # Retroactively correct Window 1 (110 -> 80) -> historical j1 stays met until invalidated; later-period arrived also invalidated
        r1_corr = feed_gen2.project_reading_event(
            reading=_make_reading(
                conn["id"], metric_key=ind_key, indicator_slug=ind_key,
                value_props=quantity_props(80, unit="workspaces", quantity_exponent=0),
                window_start="2026-12-01T00:00:00Z", window_end="2026-12-02T00:00:00Z",
                payload_hash="h-w1-80", config_generation=2,
            ),
            snapshot_run_id="run-w1-corr",
        )
        assert int(sdk._get_proj().g.ro_query("MATCH (:Event)-[r:aboutEvent]->(:Event) RETURN count(r)").result_set[0][0]) == 0
        sdk.update_knowledge(r1["event_id"], status=None)
        assert r1["event_id"] not in {rd.reading_id for rd in gj.latest_readings(sdk, indicator_id)}

        # Check BOTH direct gj.judge AND sense_making_routes._prepare_visible_judgement (with REAL non-None ReadVisibilityPolicy!) agree on dwell-window-invalidated
        j_direct = gj.judge(sdk, indicator_id=indicator_id, goal_id=goal["id"], target=target)
        vis_1 = _AllowSetVisibility(
            [goal["id"], indicator_id, j1["point_id"]]
            + [rd.reading_id for rd in gj.latest_readings(sdk, indicator_id) if rd.reading_id]
        )
        assert isinstance(vis_1, ReadVisibilityPolicy)
        j_route = smr._prepare_visible_judgement(
            sdk, goal_id=goal["id"], indicator_id=indicator_id, target=target, visibility=vis_1,
        )
        assert j_direct.state == "unknown" and j_direct.reason == "dwell-window-invalidated"
        assert j_route is not None and j_route.state == "unknown" and j_route.reason == "dwell-window-invalidated"

        # Retract stale j1 first, then verify reconcile_goal_state_cache failure propagation & self-healing retry
        j2 = gj.judge_and_record(sdk, goal_id=goal["id"], indicator_id=indicator_id, target=target)
        assert j2["written"] is False and j2["invalidated_id"] == j1["point_id"] and j2["goalState"] is None
        hist_j1 = sdk.get_entity(j1["point_id"], cache_only=True)
        assert hist_j1.get("status") == "retracted" and hist_j1.get("validTo")
        assert gj.latest_judgement(sdk, goal_id=goal["id"], indicator_id=indicator_id, target_id=target.target_id) is None

        with monkeypatch.context() as mp:
            mp.setattr(di, "reconcile_goal_state_cache", lambda *a, **k: {"checked": False, "reason": "simulated"})
            with pytest.raises(RuntimeError, match="reconcile_goal_state_cache failed"):
                gj.record_judgement(sdk, goal_id=goal["id"], judgement=j_direct, target=target, indicator_id=indicator_id)
        j_healed = gj.record_judgement(sdk, goal_id=goal["id"], judgement=j_direct, target=target, indicator_id=indicator_id)
        assert j_healed["reconciled"]["checked"] is True and j_healed["goalState"] is None

        # Retrying after invalidation does NOT flip to unmet
        j_retry = gj.judge(sdk, indicator_id=indicator_id, goal_id=goal["id"], target=target)
        assert j_retry.state == "unknown"

        # Add qualifying Window 3 (130) & establish normal met over [130, 120]; then Day4 flapping (90) holds met!
        feed_gen2.project_reading_event(
            reading=_make_reading(
                conn["id"], metric_key=ind_key, indicator_slug=ind_key,
                value_props=quantity_props(130, unit="workspaces", quantity_exponent=0),
                window_start="2026-12-03T00:00:00Z", window_end="2026-12-04T00:00:00Z",
                payload_hash="h-w3-130", config_generation=2,
            ),
            snapshot_run_id="run-w3",
        )
        # Note: readings newest first = [130, 120, 80] -> [130, 120] satisfies dwell=2 -> met!
        j_restored = gj.judge_and_record(sdk, goal_id=goal["id"], indicator_id=indicator_id, target=target)
        assert j_restored["written"] is True and j_restored["goalState"] == "met"

        # Normal flapping: Day 4 = 90 arrives -> [Day4=90, Day3=130, Day2=120] keeps [Day3, Day2] satisfied -> dwell-holding!
        r4_flap = feed_gen2.project_reading_event(
            reading=_make_reading(
                conn["id"], metric_key=ind_key, indicator_slug=ind_key,
                value_props=quantity_props(90, unit="workspaces", quantity_exponent=0),
                window_start="2026-12-04T00:00:00Z", window_end="2026-12-05T00:00:00Z",
                payload_hash="h-w4-90", config_generation=2,
            ),
            snapshot_run_id="run-w4",
        )
        j_flap = gj.judge(sdk, indicator_id=indicator_id, goal_id=goal["id"], target=target)
        assert j_flap.state == "met" and j_flap.reason == "dwell-holding"

        # Later-period correction AFTER Day 4 arrived + latest also superseded: retract r2 (120 -> 70) AND Day 4 (90 -> 85)
        # Prior met was anchored at r3 (130, Day3), whose own prior window [Day3=130, Day2=70] is now invalid!
        feed_gen2.project_reading_event(
            reading=_make_reading(
                conn["id"], metric_key=ind_key, indicator_slug=ind_key,
                value_props=quantity_props(70, unit="workspaces", quantity_exponent=0),
                window_start="2026-12-02T00:00:00Z", window_end="2026-12-03T00:00:00Z",
                payload_hash="h-w2-70", config_generation=2,
            ),
            snapshot_run_id="run-w2-corr",
        )
        feed_gen2.project_reading_event(
            reading=_make_reading(
                conn["id"], metric_key=ind_key, indicator_slug=ind_key,
                value_props=quantity_props(85, unit="workspaces", quantity_exponent=0),
                window_start="2026-12-04T00:00:00Z", window_end="2026-12-05T00:00:00Z",
                payload_hash="h-w4-85", config_generation=2,
            ),
            snapshot_run_id="run-w4-corr-85",
        )
        j_later_corr = gj.judge(sdk, indicator_id=indicator_id, goal_id=goal["id"], target=target)
        vis_2 = _AllowSetVisibility(
            [goal["id"], indicator_id, j_restored["point_id"]]
            + [rd.reading_id for rd in gj.latest_readings(sdk, indicator_id) if rd.reading_id]
        )
        assert isinstance(vis_2, ReadVisibilityPolicy)
        j_later_route = smr._prepare_visible_judgement(
            sdk, goal_id=goal["id"], indicator_id=indicator_id, target=target, visibility=vis_2,
        )
        assert j_later_corr.state == "unknown" and j_later_corr.reason == "dwell-window-invalidated"
        assert j_later_route is not None and j_later_route.reason == "dwell-window-invalidated"
        j_inv_later = gj.judge_and_record(sdk, goal_id=goal["id"], indicator_id=indicator_id, target=target)
        assert j_inv_later["written"] is False and j_inv_later["invalidated_id"] == j_restored["point_id"]

        # Recovery: next qualifying reading Day4=140 makes current [140, 130] satisfy dwell=2 -> met!
        feed_gen2.project_reading_event(
            reading=_make_reading(
                conn["id"], metric_key=ind_key, indicator_slug=ind_key,
                value_props=quantity_props(140, unit="workspaces", quantity_exponent=0),
                window_start="2026-12-04T00:00:00Z", window_end="2026-12-05T00:00:00Z",
                payload_hash="h-w4-140", config_generation=2,
            ),
            snapshot_run_id="run-w4-140",
        )
        j_recovered = gj.judge_and_record(sdk, goal_id=goal["id"], indicator_id=indicator_id, target=target)
        assert j_recovered["written"] is True and j_recovered["goalState"] == "met"
        assert r4_flap["created"] is True and r1_corr["created"] is True

        # Healthy dwell>=2 continuity: intervening qualifying pair [R4, R3] after anchor R2 OR sliced >100-reading anchor
        five_readings = [
            gj.Reading(value=80.0, reading_id="r5", started_at="2026-12-05T00:00:00Z"),
            gj.Reading(value=130.0, reading_id="r4", started_at="2026-12-04T00:00:00Z"),
            gj.Reading(value=120.0, reading_id="r3", started_at="2026-12-03T00:00:00Z"),
            gj.Reading(value=110.0, reading_id="r2", started_at="2026-12-02T00:00:00Z"),
            gj.Reading(value=70.0, reading_id="r1-corr", started_at="2026-12-01T00:00:00Z"),
        ]
        j_five = gj._evaluate_readings_against_previous(
            five_readings, target,
            previous={"judgementState": "met", "readingId": "r2", "readingAsOf": "2026-12-02T00:00:00Z"},
        )
        assert j_five.state == "met" and j_five.reason == "dwell-holding"

        sliced_readings = [
            gj.Reading(value=80.0, reading_id="r105", started_at="2026-12-10T00:00:00Z"),
            gj.Reading(value=140.0, reading_id="r104", started_at="2026-12-09T00:00:00Z"),
            gj.Reading(value=135.0, reading_id="r103", started_at="2026-12-08T00:00:00Z"),
            gj.Reading(value=120.0, reading_id="r102", started_at="2026-12-07T00:00:00Z"),
        ]
        j_sliced = gj._evaluate_readings_against_previous(
            sliced_readings, target,
            previous={"judgementState": "met", "readingId": "r1-aged-out", "readingAsOf": "2026-12-01T00:00:00Z"},
        )
        assert j_sliced.state == "met" and j_sliced.reason == "dwell-holding"

        # End-to-end 2**53 vs 2**53+1 judgement across real project_reading_event
        big_lo = 2 ** 53
        big_hi = big_lo + 1
        big_slug = "exact_big_counter"
        r_big = feed_gen2.project_reading_event(
            reading=_make_reading(
                conn["id"], metric_key=big_slug, indicator_slug=big_slug, indicator_name="Big",
                value_props=quantity_props(big_lo, unit="events", quantity_exponent=0),
                window_start="2026-12-01T00:00:00Z", window_end="2026-12-02T00:00:00Z",
                payload_hash="h-big-lo", config_generation=2,
            ),
            snapshot_run_id="run-big-1",
        )
        g_big = sdk._create_object("Reach > 2**53", objectKind="goal")
        t_big = gj.Target(comparator=">=", threshold=big_hi, dwell=1, target_id="tgt-big")
        j_big_lo = gj.judge_and_record(sdk, goal_id=g_big["id"], indicator_id=r_big["indicator_id"], target=t_big)
        assert j_big_lo["written"] is True and j_big_lo["goalState"] == "unmet"

        feed_gen2.project_reading_event(
            reading=_make_reading(
                conn["id"], metric_key=big_slug, indicator_slug=big_slug, indicator_name="Big",
                value_props=quantity_props(big_hi, unit="events", quantity_exponent=0),
                window_start="2026-12-01T00:00:00Z", window_end="2026-12-02T00:00:00Z",
                payload_hash="h-big-hi", config_generation=2,
            ),
            snapshot_run_id="run-big-2",
        )
        j_big_hi = gj.judge_and_record(sdk, goal_id=g_big["id"], indicator_id=r_big["indicator_id"], target=t_big)
        assert j_big_hi["written"] is True and j_big_hi["goalState"] == "met"

        # Rebuild parity across Money/Percent/Scalar, 3-rev chain, invalidated judgements, and 2**53+1
        sdk._get_proj().rebuild_all(str(events_dir), confirm_destructive=True)
        for kind_slug, ind_id_k, gid_k, threshold_k, exp_unit_k in shape_goals:
            assert gj.latest_readings(sdk, ind_id_k)[0].unit == exp_unit_k
            assert gj.judge(
                sdk, indicator_id=ind_id_k, goal_id=gid_k,
                target=gj.Target(comparator=">=", threshold=threshold_k, dwell=1, target_id=f"tgt-{kind_slug}"),
            ).state == "met"
        assert gj.latest_readings(sdk, c1["indicator_id"]) == []
        for ret_id in (j1["point_id"], j_restored["point_id"]):
            ret_ent = sdk.get_entity(ret_id, cache_only=True)
            assert ret_ent.get("status") == "retracted" and ret_ent.get("validTo")
        assert gj.judge(sdk, indicator_id=indicator_id, goal_id=goal["id"], target=target).state == "met"
        assert gj.latest_readings(sdk, r_big["indicator_id"])[0].value == Decimal(big_hi)
        assert gj.judge(sdk, indicator_id=r_big["indicator_id"], goal_id=g_big["id"], target=t_big).state == "met"
    finally:
        sdk.close()


# ── 5. Checked durable writes across ALL 5 operations + modes + retries ─────


def test_non_throwing_record_refusal_blocks_predecessor_retirement(sdk_factory, tmp_path, monkeypatch) -> None:
    """REFUSED (dual & record-only) and deferred=True fail closed per-operation with ZERO partial visibility, edge repair, structural chain head, and rebuild convergence."""
    import tortoise.live_write as lw_mod

    events_dir = tmp_path / "events_checked"
    events_dir.mkdir()
    journal = events_dir / "events.jsonl"
    sdk = _make_journaled_sdk(sdk_factory, journal)
    cp = FakeControlPlane(tables={"connectors": []})
    conn = _seed_connector(cp)
    feed = _SyntheticConnector(cp=cp, sdk=sdk, org_id=ORG_A, connector_id=conn["id"], expected_generation=1)

    real_write = lw_mod.write
    target_event_type = {"name": None, "mode": "refused", "appended": True}

    def _faulting_write(
        event, *, log=None, fold=False, tenant=None, record_sink=None,
        project=None, scope_label="",
    ):
        if event.get("type") == target_event_type["name"]:
            if target_event_type["mode"] == "deferred":
                seq = log.append(event) if log is not None else 1
                return LiveWrite(
                    event=event, seq=seq, appended=True, record=None,
                    folded=False, refusal=None, unprojected=1, deferred=True,
                )
            rec = RecordWrite(outcome=RecordWriteOutcome.REFUSED, refusal="write_failed")
            if record_sink is not None:
                record_sink.append(rec)
            appended = bool(target_event_type["appended"])
            seq = (log.append(event) if log is not None else 1) if appended else None
            return LiveWrite(
                event=event,
                seq=seq,
                appended=appended,
                record=rec,
                folded=False,
                refusal="write_failed",
                unprojected=1 if appended else 0,
            )
        return real_write(
            event, log=log, fold=fold, tenant=tenant,
            record_sink=record_sink, project=project, scope_label=scope_label,
        )

    monkeypatch.setattr(lw_mod, "write", _faulting_write)

    converged_creates: list[tuple[AnalyticReading, dict]] = []
    for ev_type, metric in (
        ("ObjectRegistered", "m_ind"),
        ("SourceCreated", "m_src"),
        ("EventRecorded", "m_ev"),
        ("DirectEdgeCreated", "m_edge"),
    ):
        for mode, appended in (("refused", True), ("refused", False), ("deferred", True)):
            target_event_type["name"] = ev_type
            target_event_type["mode"] = mode
            target_event_type["appended"] = appended
            slug = f"{metric}_{mode}_{int(appended)}"
            reading = _make_reading(
                conn["id"],
                metric_key=slug,
                indicator_slug=slug,
                indicator_name=slug,
                source_uri=f"https://feed.example.test/{slug}",
                payload_hash=f"h-{slug}",
            )
            with pytest.raises(IncompleteFeedProjectionError) as exc_info:
                feed.project_reading_event(reading=reading, snapshot_run_id="run-fail")
            assert isinstance(exc_info.value, WriteNotLandedError)
            assert "create_point: the Point" not in str(exc_info.value)

            # ZERO partial visibility in FalkorDB for the failed operation
            if ev_type == "ObjectRegistered":
                assert int(sdk._get_proj().g.ro_query(
                    "MATCH (o:Object {slug: $s}) RETURN count(o)", params={"s": slug},
                ).result_set[0][0]) == 0
            elif ev_type == "SourceCreated":
                assert int(sdk._get_proj().g.ro_query(
                    "MATCH (s:Source {url: $u}) RETURN count(s)", params={"u": reading.source_uri},
                ).result_set[0][0]) == 0
            elif ev_type in ("EventRecorded", "DirectEdgeCreated"):
                assert int(sdk._get_proj().g.ro_query(
                    "MATCH (e:Event {snapshotCoordinate: $c}) RETURN count(e)",
                    params={"c": reading.snapshot_key.coordinate()},
                ).result_set[0][0]) == 0

            # Restore healthy write and retry EVERY failed slug -> converges to 1 complete revision!
            target_event_type["name"] = None
            ok_res = feed.project_reading_event(reading=reading, snapshot_run_id=f"run-ok-{slug}")
            assert ok_res["created"] is True
            assert int(sdk._get_proj().g.ro_query(
                "MATCH (s:Source)-[:references]->(e:Event {id: $eid})-[:aboutObject]->(o:Object) RETURN count(o)",
                params={"eid": ok_res["event_id"]},
            ).result_set[0][0]) == 1
            converged_creates.append((reading, ok_res))

    # Existing-reading retry repairs missing aboutObject OR missing (Source)-[:references]->(Event)
    # on both AnalyticFeedConnector.project_reading_event and project_indicator_reading.
    repair_reading, repair_res = converged_creates[0]
    sdk._get_proj().g._query(
        "MATCH (e:Event {id: $eid})-[r:aboutObject]->(o:Object) DELETE r",
        params={"eid": repair_res["event_id"]},
    )
    repaired_about = feed.project_reading_event(reading=repair_reading, snapshot_run_id="run-repair-about")
    assert repaired_about["created"] is False and repaired_about["event_id"] == repair_res["event_id"]
    assert int(sdk._get_proj().g.ro_query(
        "MATCH (e:Event {id: $eid})-[:aboutObject]->(o:Object) RETURN count(o)",
        params={"eid": repair_res["event_id"]},
    ).result_set[0][0]) == 1

    repair_ref_reading, repair_ref_res = converged_creates[1]
    sdk._get_proj().g._query(
        "MATCH (s:Source)-[r:references]->(e:Event {id: $eid}) DELETE r",
        params={"eid": repair_ref_res["event_id"]},
    )
    repaired_ref = feed.project_reading_event(reading=repair_ref_reading, snapshot_run_id="run-repair-ref")
    assert repaired_ref["created"] is False and repaired_ref["event_id"] == repair_ref_res["event_id"]
    assert int(sdk._get_proj().g.ro_query(
        "MATCH (:Source)-[:references]->(e:Event {id: $eid})-[:aboutObject]->(o:Object) RETURN count(o)",
        params={"eid": repair_ref_res["event_id"]},
    ).result_set[0][0]) == 1

    spec_repair = ReadingSpec(
        indicator_slug="spec_repair_ind",
        indicator_name="Spec Repair",
        value_props=quantity_props(33, unit="items", quantity_exponent=0),
        started_at="2026-12-01T00:00:00Z",
        period_start="2026-12-01T00:00:00Z",
        period_end="2026-12-02T00:00:00Z",
        definition_version="v1",
        source_url="https://feed.example.test/spec_repair",
        source_kind="analytic_snapshot",
        origin_key="spec_repair:origin_1",
        connector_id=conn["id"],
        logical_source_key="synthetic_feed:acct_1",
    )
    sr1 = project_indicator_reading(sdk, spec_repair)
    assert sr1["created"] is True
    sdk._get_proj().g._query(
        "MATCH (e:Event {id: $eid})-[r:aboutObject|references]-() DELETE r",
        params={"eid": sr1["event_id"]},
    )
    sr2 = project_indicator_reading(sdk, spec_repair)
    assert sr2["created"] is False and sr2["event_id"] == sr1["event_id"]
    assert int(sdk._get_proj().g.ro_query(
        "MATCH (:Source)-[:references]->(e:Event {id: $eid})-[:aboutObject]->(o:Object) RETURN count(o)",
        params={"eid": sr1["event_id"]},
    ).result_set[0][0]) == 1

    # Structural chain head in _live_reading_props ignores recycled FalkorDB id(e):
    # force r_head to reuse a lower node id than r_pred and confirm reconcile_chain picks r_head.
    placeholder = sdk._create_object("Placeholder Reuse")
    chain_ind = sdk._create_object("Structural Chain Ind", objectKind="indicator", slug="struct_chain_ind")
    chain_key = SnapshotKey(
        connector_id=conn["id"],
        metric_key="struct_chain_m",
        window_start="2026-12-01T00:00:00Z",
        window_end="2026-12-02T00:00:00Z",
        logical_source_key="synthetic_feed:acct_1",
    )
    chain_coord = chain_key.coordinate()
    r_pred = sdk._create_event(
        "struct_chain_m reading", "measurement",
        _server_id=chain_key.event_id(1),
        aboutObject=chain_ind["id"],
        snapshotCoordinate=chain_coord,
        originKey=chain_coord,
        revision=1,
        payloadHash="h-sc-1",
        admissionScope="org:default",
        definitionVersion="v1",
        orgId=ORG_A,
        connectorId=conn["id"],
        logicalSourceKey="synthetic_feed:acct_1",
        sourceUrl="https://feed.example.test/struct_chain",
        sourceKind="analytic_snapshot",
        **quantity_props(10, unit="u", quantity_exponent=0),
    )
    sdk._delete_entity(placeholder["id"])
    r_head = sdk._create_event(
        "struct_chain_m reading", "measurement",
        _server_id=chain_key.event_id(2),
        aboutObject=chain_ind["id"],
        snapshotCoordinate=chain_coord,
        originKey=chain_coord,
        supersedesEventId=r_pred["id"],
        revision=2,
        payloadHash="h-sc-2",
        admissionScope="org:default",
        definitionVersion="v1",
        orgId=ORG_A,
        connectorId=conn["id"],
        logicalSourceKey="synthetic_feed:acct_1",
        sourceUrl="https://feed.example.test/struct_chain",
        sourceKind="analytic_snapshot",
        **quantity_props(20, unit="u", quantity_exponent=0),
    )
    id_rows = dict(sdk._get_proj().g.ro_query(
        "MATCH (e:Event {snapshotCoordinate: $c}) RETURN e.id, id(e)",
        params={"c": chain_coord},
    ).result_set)
    assert id_rows[r_head["id"]] < id_rows[r_pred["id"]]
    resolved_head = feed._live_reading_props(chain_coord, reconcile_chain=True)
    assert resolved_head is not None and resolved_head["id"] == r_head["id"]
    assert sdk.get_entity(r_pred["id"], cache_only=True).get("status") == "superseded"

    # Two unlinked live readings on the same coordinate refuse with ambiguous_live_readings
    unlinked_coord = "synthetic_feed:acct_1:unlinked_m:v1:2026-12-01T00:00:00Z:2026-12-02T00:00:00Z"
    for idx in (1, 2):
        sdk._create_event(
            "unlinked reading", "measurement",
            _server_id=f"{unlinked_coord}:rev{idx}",
            aboutObject=chain_ind["id"],
            snapshotCoordinate=unlinked_coord,
            originKey=unlinked_coord,
            revision=idx,
            payloadHash=f"h-unlinked-{idx}",
            **quantity_props(idx, unit="u", quantity_exponent=0),
        )
    with pytest.raises(IncompleteFeedProjectionError, match="ambiguous live readings"):
        feed._live_reading_props(unlinked_coord)

    # 5. Interrupted predecessor retirement (EntityMutated) across ALL THREE modes:
    #    ("refused", True), ("refused", False), AND ("deferred", True)!
    converged_retires: list[tuple[AnalyticReading, str, dict]] = []
    for mode, appended in (("refused", True), ("refused", False), ("deferred", True)):
        retire_slug = f"m_retire_{mode}_{int(appended)}"
        first = feed.project_reading_event(
            reading=_make_reading(
                conn["id"], metric_key=retire_slug, indicator_slug=retire_slug,
                indicator_name=retire_slug,
                source_uri=f"https://feed.example.test/{retire_slug}",
                value_props=quantity_props(10, unit="orgs"), payload_hash=f"h1-{retire_slug}",
            ),
            snapshot_run_id=f"run-{retire_slug}-1",
        )
        old_id = first["event_id"]

        # Failure on successor EventRecorded leaves predecessor untouched
        target_event_type["name"] = "EventRecorded"
        target_event_type["mode"] = mode
        target_event_type["appended"] = appended
        with pytest.raises((IncompleteFeedProjectionError, WriteNotLandedError)):
            feed.supersede_reading_event(
                old_event_id=old_id,
                old_revision=1,
                reading=_make_reading(
                    conn["id"], metric_key=retire_slug, indicator_slug=retire_slug,
                    indicator_name=retire_slug,
                    source_uri=f"https://feed.example.test/{retire_slug}",
                    value_props=quantity_props(20, unit="orgs"), payload_hash=f"h2-{retire_slug}",
                ),
                snapshot_run_id=f"run-{retire_slug}-2",
            )
        old_node = sdk.get_entity(old_id, cache_only=True)
        assert old_node.get("status") != "superseded" and not old_node.get("supersededBy")

        # Failure specifically on EntityMutated retirement leaves r2 landed & old_id NOT retired!
        target_event_type["name"] = "EntityMutated"
        target_event_type["mode"] = mode
        target_event_type["appended"] = appended
        r2_reading = _make_reading(
            conn["id"], metric_key=retire_slug, indicator_slug=retire_slug,
            indicator_name=retire_slug,
            source_uri=f"https://feed.example.test/{retire_slug}",
            value_props=quantity_props(20, unit="orgs"), payload_hash=f"h2-{retire_slug}",
        )
        with pytest.raises(IncompleteFeedProjectionError):
            feed.project_reading_event(reading=r2_reading, snapshot_run_id=f"run-{retire_slug}-2")
        old_after_fail = sdk.get_entity(old_id, cache_only=True)
        assert old_after_fail.get("status") != "superseded" and not old_after_fail.get("supersededBy")

        target_event_type["name"] = None
        converged = feed.project_reading_event(reading=r2_reading, snapshot_run_id=f"run-{retire_slug}-2")
        assert converged["created"] is False and converged["revision"] == 2
        assert sdk.get_entity(old_id, cache_only=True).get("status") == "superseded"
        assert sdk.get_entity(old_id, cache_only=True).get("supersededBy") == converged["event_id"]
        assert [r.reading_id for r in gj.latest_readings(sdk, first["indicator_id"])] == [converged["event_id"]]
        converged_retires.append((r2_reading, old_id, converged))

    # Full rebuild_all convergence check after ALL create + DirectEdgeCreated + EntityMutated retries:
    # zero duplicate Event IDs, len(latest_readings) == 1 per coordinate, and idempotent subsequent project_reading_event!
    sdk._get_proj().rebuild_all(str(events_dir), confirm_destructive=True)
    for reading, ok_res in converged_creates:
        assert int(sdk._get_proj().g.ro_query(
            "MATCH (o:Object) WHERE o.objectKind = 'indicator' AND o.slug = $s RETURN count(o)",
            params={"s": reading.indicator_slug},
        ).result_set[0][0]) == 1
        assert int(sdk._get_proj().g.ro_query(
            "MATCH (s:Source {url: $u}) RETURN count(s)",
            params={"u": reading.source_uri},
        ).result_set[0][0]) == 1
        readings = gj.latest_readings(sdk, ok_res["indicator_id"])
        assert [r.reading_id for r in readings] == [ok_res["event_id"]]
        assert int(sdk._get_proj().g.ro_query(
            "MATCH (:Source)-[:references]->(e:Event {id: $eid})-[:aboutObject]->(o:Object) RETURN count(o)",
            params={"eid": ok_res["event_id"]},
        ).result_set[0][0]) >= 1
        again = feed.project_reading_event(reading=reading, snapshot_run_id="run-post-rebuild")
        assert again["created"] is False and again["event_id"] == ok_res["event_id"]
    for r2_reading, old_id, converged in converged_retires:
        assert int(sdk._get_proj().g.ro_query(
            "MATCH (o:Object) WHERE o.objectKind = 'indicator' AND o.slug = $s RETURN count(o)",
            params={"s": r2_reading.indicator_slug},
        ).result_set[0][0]) == 1
        readings = gj.latest_readings(sdk, converged["indicator_id"])
        assert [r.reading_id for r in readings] == [converged["event_id"]]
        assert sdk.get_entity(old_id, cache_only=True).get("status") == "superseded"
        again = feed.project_reading_event(reading=r2_reading, snapshot_run_id="run-post-rebuild")
        assert again["created"] is False and again["event_id"] == converged["event_id"]

    # R4 regression: caller-supplied _write_sink / _record_sink / _strict_durable must
    # never splat-bind internal SDK outcome hooks or abort mid-write before edges land,
    # even when each door's record write returns REFUSED (which _strict_durable=True would
    # raise on if splat-bound), and nested props={"_server_id": ...} must raise ValueError.
    caller_bag: list = []
    fail_before = sdk._journal_write_failures
    target_event_type["mode"] = "refused"
    target_event_type["appended"] = True
    try:
        target_event_type["name"] = "SourceCreated"
        sdk.register_source(
            "https://example.com/splat-guard", "document",
            _write_sink=caller_bag, _record_sink="forged", _strict_durable=True,
        )
        target_event_type["name"] = "ObjectRegistered"
        splat_obj = sdk._create_object(
            "splat_guard_obj", objectKind="indicator",
            _write_sink=caller_bag, _record_sink="forged", _strict_durable=True,
        )
        target_event_type["name"] = "EventRecorded"
        splat_ev = sdk._create_event(
            "splat_guard_ev", "measurement", aboutObject=splat_obj["id"],
            _write_sink="forged", _record_sink="forged", _strict_durable=True,
        )
        target_event_type["name"] = "EntityMutated"
        sdk.update_knowledge(
            splat_ev["id"], notes="updated-safely",
            _write_sink=caller_bag, _record_sink="forged", _strict_durable=True,
        )
    finally:
        target_event_type["name"] = None
    assert caller_bag == []
    assert sdk._journal_write_failures == fail_before
    assert sdk.get_entity(splat_ev["id"], cache_only=True).get("notes") == "updated-safely"
    assert int(sdk._get_proj().g.ro_query(
        "MATCH (e:Event {id: $eid})-[:aboutObject]->(o:Object {id: $oid}) RETURN count(o)",
        params={"eid": splat_ev["id"], "oid": splat_obj["id"]},
    ).result_set[0][0]) == 1
    with pytest.raises(ValueError, match="_server_id"):
        sdk._create_object("Forged", props={"_server_id": "forged-id"})

    sdk.close()


# ── 6. Real Postgres (PGlite / psycopg) rebuild parity & mutation proof ─────


def test_rebuild_all_and_record_projection_rebuild_parity(sdk_factory, tmp_path) -> None:
    """Replay journal -> REAL Postgres record -> read_record_view (JSONL absent) -> rebuild_from_record parity + mutation proof."""
    events_dir = tmp_path / "events"
    events_dir.mkdir()
    journal = events_dir / "events.jsonl"
    sdk = _make_journaled_sdk(sdk_factory, journal)
    cp = FakeControlPlane(tables={"connectors": []})
    conn = _seed_connector(cp)
    feed = _SyntheticConnector(cp=cp, sdk=sdk, org_id=ORG_A, connector_id=conn["id"], expected_generation=1)

    r1 = feed.project_reading_event(
        reading=_make_reading(conn["id"], value_props=quantity_props(50, unit="seats", quantity_exponent=0), payload_hash="h1"),
        snapshot_run_id="run-1",
    )
    r2 = feed.project_reading_event(
        reading=_make_reading(conn["id"], value_props=quantity_props(75, unit="seats", quantity_exponent=0), payload_hash="h2"),
        snapshot_run_id="run-2",
    )
    erased_res = feed.project_reading_event(
        reading=_make_reading(
            conn["id"], metric_key="customer_mrr", indicator_slug="customer_mrr",
            indicator_name="Customer MRR",
            value_props=quantity_props(500, unit="usd", quantity_exponent=0),
            payload_hash="h-cust", external_coordinate="synthetic_feed:acct_1:cust_gone",
        ),
        snapshot_run_id="run-3",
    )
    erase_report = erase_customer_pii(
        cp, sdk=sdk, org_id=ORG_A, connector_id=conn["id"],
        external_coordinate="synthetic_feed:acct_1:cust_gone",
    )
    assert erase_report.graph_entities_deleted == 1

    # 1. rebuild_all (JSONL journal replay)
    sdk._get_proj().rebuild_all(str(events_dir), confirm_destructive=True)
    assert sdk.get_entity(erased_res["event_id"], cache_only=True) == {}
    rebuilt_r2 = sdk.get_entity(r2["event_id"], cache_only=True)
    rebuilt_r1 = sdk.get_entity(r1["event_id"], cache_only=True)
    assert rebuilt_r2["supersedesEventId"] == r1["event_id"]
    assert rebuilt_r1["status"] == "superseded" and rebuilt_r1["supersededBy"] == r2["event_id"]
    assert rebuilt_r1["quantityMinor"] == 50
    assert int(sdk._get_proj().g.ro_query(
        "MATCH (:Event)-[r:aboutEvent]->(:Event) RETURN count(r)"
    ).result_set[0][0]) == 0
    assert int(sdk._get_proj().g.ro_query(
        "MATCH (:Source)-[:references]->(e:Event {id: $eid})-[:aboutObject]->(o:Object) RETURN count(o)",
        params={"eid": r2["event_id"]},
    ).result_set[0][0]) >= 1
    readings_rebuilt = gj.latest_readings(sdk, r1["indicator_id"])
    assert [rd.reading_id for rd in readings_rebuilt] == [r2["event_id"]]
    assert readings_rebuilt[0].value == 75.0

    # 2. Replay JSONL into REAL Postgres/PGlite SQL tables & read RecordView from real SQL rows (JSONL absent!)
    assert journal.exists()
    with open(journal, encoding="utf-8") as fh:
        journal_events = [json.loads(line) for line in fh if line.strip()]
    journal.unlink()
    assert not journal.exists()

    pg_conn, is_psycopg = _open_real_record_conn(ORG_A, GRAPH_A)
    try:
        if is_psycopg:
            cur = pg_conn.cursor()
            cur.execute("SET LOCAL ROLE tortoise_record_app")
            rp.replay(journal_events, pg_conn, org_id=ORG_A, graph_id=GRAPH_A)
            pg_conn.commit()
            cur = pg_conn.cursor()
            cur.execute("SET LOCAL ROLE tortoise_record_app")
            view = cp_proj.read_record_view(pg_conn, org_id=ORG_A, graph_id=GRAPH_A)
            pg_conn.commit()
        else:
            pg_conn.exec_raw("BEGIN; SET LOCAL ROLE tortoise_record_app;")
            rp.replay(journal_events, pg_conn, org_id=ORG_A, graph_id=GRAPH_A)
            pg_conn.exec_raw("COMMIT;")
            pg_conn.exec_raw("BEGIN; SET LOCAL ROLE tortoise_record_app;")
            view = cp_proj.read_record_view(pg_conn, org_id=ORG_A, graph_id=GRAPH_A)
            pg_conn.exec_raw("COMMIT;")

        # Real SQL RecordView carries BOTH (Source)-[:references]->(Event) AND (Event)-[:aboutObject]->(Object)!
        ref_edges = [r for r in view.relations if r.rel_type == "references" and r.tgt_key == r2["event_id"]]
        about_edges = [r for r in view.relations if r.rel_type == "aboutObject" and r.src_key == r2["event_id"]]
        assert len(ref_edges) >= 1 and len(about_edges) == 1

        fresh = sdk_factory()
        fresh._get_proj().rebuild_from_record(view, confirm_destructive=True)
        assert reconcile_erased_after_rebuild(cp, fresh, org_id=ORG_A, connector_id=conn["id"]) == 0
        readings_after = gj.latest_readings(fresh, r1["indicator_id"])
        assert [rd.reading_id for rd in readings_after] == [r2["event_id"]]
        assert readings_after[0].value == 75.0
        assert fresh.get_entity(r1["event_id"], cache_only=True)["status"] == "superseded"
        assert fresh.get_entity(r1["event_id"], cache_only=True)["quantityMinor"] == 50
        assert fresh.get_entity(erased_res["event_id"], cache_only=True) == {}
        assert int(fresh._get_proj().g.ro_query(
            "MATCH (:Source)-[:references]->(e:Event {id: $eid})-[:aboutObject]->(o:Object) RETURN count(o)",
            params={"eid": r2["event_id"]},
        ).result_set[0][0]) >= 1

        # Reconcile sweep removes any resurrected tombstoned entity while preserving unrelated entities
        res_ev = fresh._create_event(
            "resurrected",
            eventKind="measurement",
            orgId=ORG_A,
            connectorId=conn["id"],
            logicalSourceKey="synthetic_feed:acct_1",
            externalCoordinate="synthetic_feed:acct_1:cust_gone",
        )
        keep_obj = fresh._create_object("Keep Me")
        assert reconcile_erased_after_rebuild(cp, fresh, org_id=ORG_A, connector_id=conn["id"]) == 1
        assert fresh.get_entity(res_ev["id"], cache_only=True) == {}
        assert fresh.get_entity(keep_obj["id"], cache_only=True).get("id") == keep_obj["id"]

        # Mutation proof: drop ONLY the SQL `references` relation while keeping intact journal-rebuilt graph,
        # rebuild from mutated SQL RecordView, and prove the record-vs-journal comparison catches the loss!
        if is_psycopg:
            cur = rp.scope_connection(pg_conn, ORG_A)
            cur.execute(
                "DELETE FROM public.relation WHERE org_id = %s AND graph_id = %s "
                "AND rel_type = 'references' AND tgt_key = %s",
                (ORG_A, GRAPH_A, r2["event_id"]),
            )
            pg_conn.commit()
            rp.scope_connection(pg_conn, ORG_A)
            mutated_view = cp_proj.read_record_view(pg_conn, org_id=ORG_A, graph_id=GRAPH_A)
            pg_conn.commit()
        else:
            pg_conn.exec_raw(
                f"DELETE FROM public.relation WHERE org_id = '{ORG_A}' AND graph_id = '{GRAPH_A}' "
                f"AND rel_type = 'references' AND tgt_key = '{r2['event_id']}';"
            )
            pg_conn.exec_raw("BEGIN; SET LOCAL ROLE tortoise_record_app;")
            mutated_view = cp_proj.read_record_view(pg_conn, org_id=ORG_A, graph_id=GRAPH_A)
            pg_conn.exec_raw("COMMIT;")

        mutated_fresh = sdk_factory()
        mutated_fresh._get_proj().rebuild_from_record(mutated_view, confirm_destructive=True)
        intact_refs = int(sdk._get_proj().g.ro_query(
            "MATCH (:Source)-[:references]->(e:Event {id: $eid}) RETURN count(e)",
            params={"eid": r2["event_id"]},
        ).result_set[0][0])
        mutated_refs = int(mutated_fresh._get_proj().g.ro_query(
            "MATCH (:Source)-[:references]->(e:Event {id: $eid}) RETURN count(e)",
            params={"eid": r2["event_id"]},
        ).result_set[0][0])
        assert intact_refs >= 1 and mutated_refs == 0

        mutated_fresh.close()
        fresh.close()
    finally:
        pg_conn.close()
        sdk.close()


# ── 7. Five-surface erasure: scope, boundary scrub, >1k paging, barriers ────


def test_five_surface_erasure_scope_guard_paging_reconnect_and_concurrency(sdk_factory, tmp_path, monkeypatch) -> None:
    """Fail-closed scope guard (alone & paired), cust_1 vs cust_10 + dict-key scrub, >1k/partial-cap paging, interrupted erasure across disconnect/reconnect + rebuild, & genuinely overlapping races."""
    events_dir = tmp_path / "events_erasure"
    events_dir.mkdir()
    journal = events_dir / "events.jsonl"
    sdk = _make_journaled_sdk(sdk_factory, journal)
    cp = FakeControlPlane(tables={"connectors": []})
    conn = _seed_connector(cp, logical_source_key="synthetic_feed:acct_erasure")
    other_conn = _seed_connector(cp, source_type="other_feed", logical_source_key="other_feed:acct_99")
    feed = _SyntheticConnector(cp=cp, sdk=sdk, org_id=ORG_A, connector_id=conn["id"], expected_generation=1)
    coord_1 = "synthetic_feed:acct_erasure:cust_1"
    coord_10 = "synthetic_feed:acct_erasure:cust_10"
    coord_interrupted = "synthetic_feed:acct_erasure:cust_interrupted"
    coord_post_disconn = "synthetic_feed:acct_erasure:cust_post_disconn"

    owned = feed.project_reading_event(
        reading=_make_reading(
            conn["id"],
            metric_key="cust_mrr_1",
            logical_source_key="synthetic_feed:acct_erasure",
            external_coordinate=coord_1,
            payload_hash="h-owned-1",
        ),
        snapshot_run_id="run-owned-1",
    )
    sibling_10 = feed.project_reading_event(
        reading=_make_reading(
            conn["id"],
            metric_key="cust_mrr_10",
            logical_source_key="synthetic_feed:acct_erasure",
            external_coordinate=coord_10,
            payload_hash="h-owned-10",
        ),
        snapshot_run_id="run-owned-10",
    )
    interrupted_res = feed.project_reading_event(
        reading=_make_reading(
            conn["id"],
            metric_key="cust_mrr_interrupted",
            logical_source_key="synthetic_feed:acct_erasure",
            external_coordinate=coord_interrupted,
            payload_hash="h-interrupted-1",
        ),
        snapshot_run_id="run-interrupted-1",
    )
    # Unrelated source sharing the same coordinate string must stay untouched
    unrelated_src_res = project_indicator_reading(
        sdk,
        ReadingSpec(
            indicator_slug="unrelated_src_ind", indicator_name="Unrelated Src",
            value_props=quantity_props(9, unit="u"),
            started_at="2026-12-01T00:00:00Z", period_start="2026-12-01T00:00:00Z",
            period_end="2026-12-02T00:00:00Z", definition_version="v1",
            source_url="https://feed.example.test/other", source_kind="analytic_snapshot",
            origin_key="other_feed:acct_99:u", external_coordinate=coord_1,
            connector_id=other_conn["id"], logical_source_key="other_feed:acct_99",
        ),
        cp=cp, org_id=ORG_A, connector_id=other_conn["id"], logical_source_key="other_feed:acct_99",
    )

    unrelated = sdk._create_object("Unrelated customer", objectKind="indicator", slug="unrelated_ind")
    # Colliding externalCoordinate with wrong logicalSourceKey & missing-ownership-metadata entity
    bad_bind = sdk._create_event(
        "bad-bind",
        eventKind="measurement",
        orgId=ORG_A,
        logicalSourceKey="other_source:9",
        externalCoordinate=coord_1,
    )
    bad_no_owner = sdk._create_event(
        "bad-no-owner",
        eventKind="measurement",
        externalCoordinate=coord_1,
    )

    dlq = [{"payload": coord_1}, {"by_key": {"cust_1": "drop"}}, {"payload": coord_10}]
    callbacks_called: list[str] = []
    for bad_id in (unrelated["id"], bad_bind["id"], bad_no_owner["id"]):
        for requested in ([owned["event_id"], bad_id], [bad_id]):
            with pytest.raises(ValueError, match="outside authorized scope"):
                erase_customer_pii(
                    cp,
                    sdk=sdk,
                    org_id=ORG_A,
                    connector_id=conn["id"],
                    external_coordinate=coord_1,
                    graph_entity_ids=requested,
                    dead_letter_buffer=dlq,
                    record_redact_cb=lambda c: callbacks_called.append(f"redact:{c}"),
                    vector_purge_cb=lambda c: callbacks_called.append(f"vector:{c}"),
                )
    assert cp.tables.get("connector_erasure_tombstones", []) == []
    assert sdk.get_entity(owned["event_id"], cache_only=True).get("id") == owned["event_id"]
    assert len(dlq) == 3 and callbacks_called == []

    # Seed >1,000 snapshot runs and >1,000 snapshot rows referencing coord_1 (plus cust_10 & unrelated source rows)
    n_items = 1050
    runs_table = cp.tables.setdefault("connector_snapshot_runs", [])
    rows_table = cp.tables.setdefault("connector_snapshot_rows", [])
    for i in range(n_items):
        rid = str(uuid.uuid4())
        runs_table.append({
            "run_id": rid,
            "org_id": ORG_A,
            "graph_id": GRAPH_A,
            "connector_id": conn["id"],
            "config_generation": 1,
            "provider": "synthetic_feed",
            "period_start": "2026-12-01T00:00:00Z",
            "period_end": "2026-12-02T00:00:00Z",
            "observed_at": "2026-12-02T00:00:00Z",
            "definition_version": "v1",
            "status": "committed",
            "watermark_cursor_snapshot": {"last_id": "cust_1", "seq": i},
            "payload_hash": f"h-{i}",
            "created_at": "2026-12-02T00:00:00Z",
        })
        rows_table.append({
            "row_id": str(uuid.uuid4()),
            "run_id": rid,
            "org_id": ORG_A,
            "connector_id": conn["id"],
            "provider": "synthetic_feed",
            "entity_kind": "customer",
            "external_coordinate": coord_1,
            "effective_at": "2026-12-01T00:00:00Z",
            "normalized_payload_jsonb": {"tier": "pro"},
            "created_at": "2026-12-02T00:00:00Z",
        })
    rows_table.append({
        "row_id": str(uuid.uuid4()),
        "run_id": runs_table[0]["run_id"],
        "org_id": ORG_A,
        "connector_id": other_conn["id"],
        "provider": "other_feed",
        "entity_kind": "customer",
        "external_coordinate": coord_1,
        "effective_at": "2026-12-01T00:00:00Z",
        "normalized_payload_jsonb": {"keep": True},
        "created_at": "2026-12-02T00:00:00Z",
    })
    sc.connector_update(
        cp, ORG_A, conn["id"],
        sync_cursor={"after": "cust_1", "cust_1": True, "keep": "cust_10"},
        last_error=f"failed on {coord_1} (not cust_10)",
    )

    # Also prove _keyset_iter_all keeps paging even when server returns fewer than requested limit
    real_impl = cp._query_impl
    with monkeypatch.context() as mp:
        def _capped_impl(table, **kw):
            res = real_impl(table, **kw)
            if table == "connector_snapshot_rows" and kw.get("limit"):
                return res[:150]
            return res
        mp.setattr(cp, "_query_impl", _capped_impl)
        report = erase_customer_pii(
            cp,
            sdk=sdk,
            org_id=ORG_A,
            connector_id=conn["id"],
            external_coordinate=coord_1,
            graph_entity_ids=[owned["event_id"]],
            dead_letter_buffer=dlq,
            record_redact_cb=lambda c: callbacks_called.append(f"redact:{c}"),
            vector_purge_cb=lambda c: callbacks_called.append(f"vector:{c}"),
        )
    assert report.tombstone_recorded is True
    assert report.snapshot_rows_deleted == n_items
    assert report.runs_scrubbed == n_items
    assert report.graph_entities_deleted == 1
    assert report.cursor_scrubbed is True
    assert report.error_scrubbed is True
    assert report.dead_letter_scrubbed == 2
    assert dlq == [{"payload": coord_10}]
    assert all(not re.search(r"(?<![A-Za-z0-9_-])cust_1(?![A-Za-z0-9_-])", str(r["watermark_cursor_snapshot"])) for r in runs_table)
    conn_after = sc.connector_by_id(cp, ORG_A, conn["id"])
    assert conn_after["sync_cursor"]["after"] == ERASED_MARKER
    assert ERASED_MARKER in conn_after["sync_cursor"]
    assert conn_after["sync_cursor"]["keep"] == "cust_10"
    assert "cust_10" in conn_after["last_error"] and coord_1 not in conn_after["last_error"]
    assert sdk.get_entity(sibling_10["event_id"], cache_only=True).get("id") == sibling_10["event_id"]
    assert sdk._get_proj().g.ro_query(
        "MATCH (s:Source)-[:references]->(:Event {id: $eid}) RETURN s.url",
        params={"eid": sibling_10["event_id"]},
    ).result_set == [["https://feed.example.test/snapshots/1"]]
    assert sdk.get_entity(unrelated_src_res["event_id"], cache_only=True).get("id") == unrelated_src_res["event_id"]
    assert any(r["connector_id"] == other_conn["id"] for r in rows_table)

    # Interrupted erasure BEFORE staging/graph cleanup -> tombstone persists across disconnect/reconnect!
    real_del_rows = sc.snapshot_rows_delete_by_coordinate
    with monkeypatch.context() as mp:
        def _abort_after_tombstone(*_a, **_kw):
            raise RuntimeError("simulated crash after tombstone write")

        mp.setattr(sc, "snapshot_rows_delete_by_coordinate", _abort_after_tombstone)
        with pytest.raises(RuntimeError, match="simulated crash after tombstone"):
            erase_customer_pii(
                cp, sdk=sdk, org_id=ORG_A, connector_id=conn["id"],
                external_coordinate=coord_interrupted,
            )
    # Tombstone IS already persisted despite crash; event still on graph prior to reconcile
    assert any(
        t["external_coordinate"] == coord_interrupted
        for t in cp.tables["connector_erasure_tombstones"]
    )
    # Clean up remaining live graph entity via reconcile_erased_after_rebuild before disconnect
    assert reconcile_erased_after_rebuild(
        cp, sdk, org_id=ORG_A, connector_id=conn["id"],
    ) == 1
    assert sdk.get_entity(interrupted_res["event_id"], cache_only=True) == {}

    # Disconnect, test post-disconnect empty connector_id erasure, reconnect, and verify late delivery stays blocked
    assert sc.connector_delete(cp, ORG_A, conn["id"]) is True
    assert len(cp.tables["connector_erasure_tombstones"]) == 2
    assert all(t["connector_id"] is None for t in cp.tables["connector_erasure_tombstones"])
    post_disconn = erase_customer_pii(
        cp,
        sdk=sdk,
        org_id=ORG_A,
        connector_id="",
        logical_source_key="synthetic_feed:acct_erasure",
        external_coordinate=coord_post_disconn,
    )
    assert post_disconn.tombstone_recorded is True

    reconnected = _seed_connector(cp, logical_source_key="synthetic_feed:acct_erasure")
    feed_new = _SyntheticConnector(
        cp=cp, sdk=sdk, org_id=ORG_A, connector_id=reconnected["id"], expected_generation=1
    )
    run_after = feed_new.begin_snapshot_run(
        provider="synthetic_feed",
        period_start="2026-12-05T00:00:00Z",
        period_end="2026-12-06T00:00:00Z",
        observed_at="2026-12-06T00:01:00Z",
        payload_hash="h-reconn",
    )
    for late_coord in (coord_1, coord_interrupted, coord_post_disconn):
        assert feed_new.admit_coordinate(late_coord) is False
        assert feed_new.persist_snapshot_rows(
            run_id=run_after["run_id"],
            rows=[AnalyticSnapshotRow("customer", late_coord, "2026-12-05T00:00:00Z", {"tier": "pro"})],
        ) == 0
        late_pub = feed_new.project_reading_event(
            reading=_make_reading(
                reconnected["id"],
                metric_key=f"late_{late_coord.rsplit(':', 1)[-1]}",
                logical_source_key="synthetic_feed:acct_erasure",
                external_coordinate=late_coord,
                payload_hash=f"h-late-{late_coord}",
            ),
            snapshot_run_id=run_after["run_id"],
        )
        assert late_pub["created"] is False and late_pub["tombstoned"] is True and late_pub["event_id"] is None

    # 23503 FK error propagates (never swallowed as 23505 duplicate)
    with pytest.raises(RuntimeError, match="HTTP 409"):
        sc.erasure_tombstone_add(
            cp, org_id=ORG_A, connector_id=str(uuid.uuid4()),
            logical_source_key="synthetic_feed:missing", external_coordinate="cust_x",
        )

    # Genuinely overlapping deterministic concurrency races across staging (P0001),
    # publication (_compensate_tombstoned_event), and checkpoint (erased_cursor_tombstoned
    # with ':'-delimited suffix) WITHOUT a masking second erase_customer_pii call!
    import tortoise.connectors.analytic_base as ab_mod

    real_row_insert = sc.snapshot_row_insert
    real_run_complete = sc.snapshot_run_complete
    real_coord_tomb = ab_mod.is_coordinate_tombstoned
    real_comp_fn = ab_mod._compensate_tombstoned_event
    real_create_ev = sdk._create_event

    def _run_overlapping_race(surface: str, order: str) -> None:
        suffix = f"cust_race_{surface[:3]}_{order[:2]}"
        race_coord = f"synthetic_feed:acct_erasure:{suffix}"
        run_race = feed_new.begin_snapshot_run(
            provider="synthetic_feed",
            period_start="2026-12-06T00:00:00Z",
            period_end="2026-12-07T00:00:00Z",
            observed_at="2026-12-07T00:01:00Z",
            payload_hash=f"h-{surface}-{order}",
        )
        ready_for_peer = threading.Event()
        peer_finished = threading.Event()
        observed = {"p0001": False, "compensated": False, "ckpt_refused": False}
        thread_errors: list[BaseException] = []

        with monkeypatch.context() as mp:
            if surface == "staging" and order == "erase_first":
                def _hook_row_insert(*a, **kw):
                    if kw.get("external_coordinate") == race_coord:
                        ready_for_peer.set()
                        assert peer_finished.wait(timeout=15), "eraser timed out"
                    try:
                        return real_row_insert(*a, **kw)
                    except Exception as exc:
                        if getattr(exc, "pg_code", None) == "P0001":
                            observed["p0001"] = True
                        raise

                mp.setattr(sc, "snapshot_row_insert", _hook_row_insert)
            elif surface == "staging" and order == "writer_first":
                def _hook_row_insert_wf(*a, **kw):
                    res = real_row_insert(*a, **kw)
                    if kw.get("external_coordinate") == race_coord:
                        ready_for_peer.set()
                        assert peer_finished.wait(timeout=15), "eraser timed out"
                    return res

                mp.setattr(sc, "snapshot_row_insert", _hook_row_insert_wf)
            elif surface == "publication" and order == "erase_first":
                def _hook_create_ev(*a, **kw):
                    if kw.get("externalCoordinate") == race_coord:
                        ready_for_peer.set()
                        assert peer_finished.wait(timeout=15), "eraser timed out"
                    return real_create_ev(*a, **kw)

                def _hook_comp(s, eid):
                    observed["compensated"] = True
                    return real_comp_fn(s, eid)

                mp.setattr(sdk, "_create_event", _hook_create_ev)
                mp.setattr(ab_mod, "_compensate_tombstoned_event", _hook_comp)
            elif surface == "publication" and order == "writer_first":
                def _hook_tomb(*a, **kw):
                    # Call #1 is pre-create admission check (let writer proceed);
                    # Call #2 is post-create tombstone check inside _create_reading_event!
                    if kw.get("external_coordinate") == race_coord and ready_for_peer.is_set():
                        assert peer_finished.wait(timeout=15), "eraser timed out"
                    return real_coord_tomb(*a, **kw)

                def _hook_create_ev_wf(*a, **kw):
                    res = real_create_ev(*a, **kw)
                    if kw.get("externalCoordinate") == race_coord:
                        ready_for_peer.set()
                    return res

                def _hook_comp_wf(s, eid):
                    observed["compensated"] = True
                    return real_comp_fn(s, eid)

                mp.setattr(ab_mod, "is_coordinate_tombstoned", _hook_tomb)
                mp.setattr(sdk, "_create_event", _hook_create_ev_wf)
                mp.setattr(ab_mod, "_compensate_tombstoned_event", _hook_comp_wf)
            elif surface == "checkpoint" and order == "erase_first":
                def _hook_complete_ef(*a, **kw):
                    if kw.get("new_cursor") == {"starting_after": suffix}:
                        ready_for_peer.set()
                        assert peer_finished.wait(timeout=15), "eraser timed out"
                    return real_run_complete(*a, **kw)

                mp.setattr(sc, "snapshot_run_complete", _hook_complete_ef)
            elif surface == "checkpoint" and order == "writer_first":
                def _hook_complete_wf(*a, **kw):
                    res = real_run_complete(*a, **kw)
                    if kw.get("new_cursor") == {"starting_after": suffix}:
                        ready_for_peer.set()
                        assert peer_finished.wait(timeout=15), "eraser timed out"
                    return res

                mp.setattr(sc, "snapshot_run_complete", _hook_complete_wf)

            def _erase() -> None:
                try:
                    assert ready_for_peer.wait(timeout=15), "writer did not reach race hook"
                    erase_customer_pii(
                        cp, sdk=sdk, org_id=ORG_A, connector_id=reconnected["id"],
                        external_coordinate=race_coord,
                    )
                except BaseException as exc:
                    thread_errors.append(exc)
                finally:
                    peer_finished.set()

            def _work() -> None:
                try:
                    if surface == "staging":
                        written = feed_new.persist_snapshot_rows(
                            run_id=run_race["run_id"],
                            rows=[AnalyticSnapshotRow("customer", race_coord, "2026-12-06T00:00:00Z", {"n": 1})],
                        )
                        if order == "erase_first":
                            assert written == 0
                    elif surface == "publication":
                        res_pub = feed_new.project_reading_event(
                            reading=_make_reading(
                                reconnected["id"],
                                metric_key=f"race_m_{order}",
                                logical_source_key="synthetic_feed:acct_erasure",
                                external_coordinate=race_coord,
                                payload_hash=f"h-pub-{order}",
                            ),
                            snapshot_run_id=run_race["run_id"],
                        )
                        assert res_pub["tombstoned"] is True and res_pub["created"] is False
                    elif surface == "checkpoint":
                        try:
                            feed_new.complete_snapshot_run(
                                run_id=run_race["run_id"],
                                sync_cursor={"starting_after": suffix},
                            )
                        except RuntimeError as ck_exc:
                            if "erased_cursor_tombstoned" in str(ck_exc):
                                observed["ckpt_refused"] = True
                            else:
                                raise
                except BaseException as exc:
                    thread_errors.append(exc)
                    ready_for_peer.set()
                    peer_finished.set()

            te = threading.Thread(target=_erase)
            tw = threading.Thread(target=_work)
            te.start()
            tw.start()
            te.join(timeout=15)
            tw.join(timeout=15)
            assert not te.is_alive() and not tw.is_alive()
            assert thread_errors == [], f"race thread error(s): {thread_errors!r}"

        if surface == "staging" and order == "erase_first":
            assert observed["p0001"] is True
        elif surface == "publication":
            assert observed["compensated"] is True
        elif surface == "checkpoint" and order == "erase_first":
            assert observed["ckpt_refused"] is True

        # NO masking second erase_customer_pii call!
        surviving_rows = [
            r for r in cp.tables.get("connector_snapshot_rows", [])
            if r.get("external_coordinate") == race_coord
        ]
        assert surviving_rows == []
        surviving_events = sdk._get_proj().g.ro_query(
            "MATCH (e:Event {externalCoordinate: $c}) RETURN count(e)",
            params={"c": race_coord},
        ).result_set[0][0]
        assert int(surviving_events) == 0
        if surface == "checkpoint":
            conn_chk = sc.connector_by_id(cp, ORG_A, reconnected["id"])
            assert not (isinstance(conn_chk.get("sync_cursor"), dict) and conn_chk["sync_cursor"].get("starting_after") == suffix)

    for surface, order in (
        ("staging", "erase_first"),
        ("staging", "writer_first"),
        ("publication", "erase_first"),
        ("publication", "writer_first"),
        ("checkpoint", "erase_first"),
        ("checkpoint", "writer_first"),
    ):
        _run_overlapping_race(surface, order)

    # Full rebuild_all + PGlite rebuild_from_record + reconcile_erased_after_rebuild prove ZERO resurrection
    # across coord_1, coord_interrupted, coord_post_disconn, and all race coordinates while preserving sibling/unrelated!
    sdk._get_proj().rebuild_all(str(events_dir), confirm_destructive=True)
    with open(journal, encoding="utf-8") as fh:
        erasure_journal = [json.loads(line) for line in fh if line.strip()]
    pg_conn, is_psycopg = _open_real_record_conn(ORG_A, GRAPH_A)
    try:
        if is_psycopg:
            cur = pg_conn.cursor()
            cur.execute("SET LOCAL ROLE tortoise_record_app")
            rp.replay(erasure_journal, pg_conn, org_id=ORG_A, graph_id=GRAPH_A)
            pg_conn.commit()
            cur = pg_conn.cursor()
            cur.execute("SET LOCAL ROLE tortoise_record_app")
            erasure_view = cp_proj.read_record_view(pg_conn, org_id=ORG_A, graph_id=GRAPH_A)
            pg_conn.commit()
        else:
            pg_conn.exec_raw("BEGIN; SET LOCAL ROLE tortoise_record_app;")
            rp.replay(erasure_journal, pg_conn, org_id=ORG_A, graph_id=GRAPH_A)
            pg_conn.exec_raw("COMMIT;")
            pg_conn.exec_raw("BEGIN; SET LOCAL ROLE tortoise_record_app;")
            erasure_view = cp_proj.read_record_view(pg_conn, org_id=ORG_A, graph_id=GRAPH_A)
            pg_conn.exec_raw("COMMIT;")

        fresh_rec = sdk_factory()
        fresh_rec._get_proj().rebuild_from_record(erasure_view, confirm_destructive=True)
        for check_sdk in (sdk, fresh_rec):
            assert reconcile_erased_after_rebuild(
                cp, check_sdk, org_id=ORG_A, connector_id=reconnected["id"],
            ) == 0
            assert check_sdk.get_entity(owned["event_id"], cache_only=True) == {}
            assert check_sdk.get_entity(interrupted_res["event_id"], cache_only=True) == {}
            for erased_c in (coord_1, coord_interrupted, coord_post_disconn):
                in_scope_cnt = int(check_sdk._get_proj().g.ro_query(
                    "MATCH (e:Event {externalCoordinate: $c, logicalSourceKey: $lsk}) RETURN count(e)",
                    params={"c": erased_c, "lsk": "synthetic_feed:acct_erasure"},
                ).result_set[0][0])
                assert in_scope_cnt == 0
            assert check_sdk.get_entity(sibling_10["event_id"], cache_only=True).get("id") == sibling_10["event_id"]
            assert check_sdk.get_entity(unrelated_src_res["event_id"], cache_only=True).get("id") == unrelated_src_res["event_id"]
        fresh_rec.close()
    finally:
        pg_conn.close()

    _ = real_del_rows  # keep reference clarity
    sdk.close()


def test_complete_snapshot_run_enforces_monotonic_source_revision() -> None:
    from tortoise import supabase_control as sc

    cp = FakeControlPlane()
    org_id = "org_monotonic_rev"
    graph_id = "graph_monotonic_rev"
    conn = sc.connector_create(
        cp,
        org_id=org_id,
        source_type="synthetic_feed",
        config={},
        graph_id=graph_id,
        config_generation=1,
        logical_source_key=f"synthetic_feed:{org_id}",
    )
    assert conn is not None
    cid = str(conn["id"])

    # Callers omitting source_revision continue to commit normally.
    r0 = sc.snapshot_run_create(
        cp,
        org_id=org_id,
        graph_id=graph_id,
        connector_id=cid,
        config_generation=1,
        provider="synthetic_feed",
        period_start="2026-11-02T00:00:00Z",
        period_end="2026-11-30T00:00:00Z",
        payload_hash="h0",
        observed_at="2026-11-30T01:00:00Z",
    )
    assert r0 is not None
    res0 = sc.snapshot_run_complete(
        cp,
        run_id=str(r0["run_id"]),
        org_id=org_id,
        connector_id=cid,
        expected_config_generation=1,
        new_cursor={"last_sync_at": "2026-11-30T01:00:00Z"},
    )
    assert res0["committed"] is True
    assert res0["cursor_advanced"] is True

    # Malformed source_revision values are refused without mutating the run.
    for bad_rev in (0, -1, "bad", 1.5, True):
        rb = sc.snapshot_run_create(
            cp,
            org_id=org_id,
            graph_id=graph_id,
            connector_id=cid,
            config_generation=1,
            provider="synthetic_feed",
            period_start="2026-11-02T00:00:00Z",
            period_end="2026-11-30T00:00:00Z",
            payload_hash=f"hb-{bad_rev}",
            observed_at="2026-11-30T02:00:00Z",
        )
        assert rb is not None
        res_bad = sc.snapshot_run_complete(
            cp,
            run_id=str(rb["run_id"]),
            org_id=org_id,
            connector_id=cid,
            expected_config_generation=1,
            new_cursor={"source_revision": bad_rev},
        )
        assert res_bad["committed"] is False
        assert res_bad["cursor_advanced"] is False
        assert res_bad["reason"] == "invalid_source_revision"
        stored_bad = next(
            r for r in cp.tables["connector_snapshot_runs"] if r["run_id"] == rb["run_id"]
        )
        assert stored_bad["status"] == "running"
        sc.snapshot_run_fail(
            cp,
            org_id=org_id,
            connector_id=cid,
            run_id=str(rb["run_id"]),
            expected_config_generation=1,
            error="invalid_source_revision",
        )

    # Commit rev 2 on a later window, then leave an earlier gap so backfill runs at rev 3.
    r_gap = sc.snapshot_run_create(
        cp,
        org_id=org_id,
        graph_id=graph_id,
        connector_id=cid,
        config_generation=1,
        provider="synthetic_feed",
        period_start="2026-11-16T00:00:00Z",
        period_end="2026-12-14T00:00:00Z",
        payload_hash="hgap",
        observed_at="2026-12-14T01:00:00Z",
    )
    assert r_gap is not None
    sc.snapshot_run_fail(
        cp,
        org_id=org_id,
        connector_id=cid,
        run_id=str(r_gap["run_id"]),
        expected_config_generation=1,
        error="gap",
    )

    r_stale = sc.snapshot_run_create(
        cp,
        org_id=org_id,
        graph_id=graph_id,
        connector_id=cid,
        config_generation=1,
        provider="synthetic_feed",
        period_start="2026-11-23T00:00:00Z",
        period_end="2026-12-21T00:00:00Z",
        payload_hash="h2-stale",
        observed_at="2026-12-21T01:00:00Z",
        watermark_cursor_snapshot={"source_revision": 2},
    )
    r_later = sc.snapshot_run_create(
        cp,
        org_id=org_id,
        graph_id=graph_id,
        connector_id=cid,
        config_generation=1,
        provider="synthetic_feed",
        period_start="2026-11-23T00:00:00Z",
        period_end="2026-12-21T00:00:00Z",
        payload_hash="h3-new",
        observed_at="2026-12-21T02:00:00Z",
        watermark_cursor_snapshot={"source_revision": 3},
    )
    assert r_stale is not None and r_later is not None

    res3 = sc.snapshot_run_complete(
        cp,
        run_id=str(r_later["run_id"]),
        org_id=org_id,
        connector_id=cid,
        expected_config_generation=1,
        new_cursor={"source_revision": 3},
    )
    assert res3["committed"] is True
    assert res3["cursor_advanced"] is False
    assert res3["reason"] == "earlier_incomplete_run"

    # Stale rev 2 arriving after rev 3 is refused, stays 'running', and cannot regress cursor.
    res2 = sc.snapshot_run_complete(
        cp,
        run_id=str(r_stale["run_id"]),
        org_id=org_id,
        connector_id=cid,
        expected_config_generation=1,
        new_cursor={"source_revision": 2},
    )
    assert res2["committed"] is False
    assert res2["cursor_advanced"] is False
    assert res2["reason"] == "stale_source_revision"
    assert res2["actual_source_revision"] == 3
    stored_stale = next(
        r for r in cp.tables["connector_snapshot_runs"] if r["run_id"] == r_stale["run_id"]
    )
    assert stored_stale["status"] == "running"

    # Earlier-window backfill closes gap at rev 4 while preserving high-water mark 4.
    r_fill = sc.snapshot_run_create(
        cp,
        org_id=org_id,
        graph_id=graph_id,
        connector_id=cid,
        config_generation=1,
        provider="synthetic_feed",
        period_start="2026-11-16T00:00:00Z",
        period_end="2026-12-14T00:00:00Z",
        payload_hash="hfill",
        observed_at="2026-12-21T03:00:00Z",
        watermark_cursor_snapshot={"source_revision": 4},
    )
    assert r_fill is not None
    res_fill = sc.snapshot_run_complete(
        cp,
        run_id=str(r_fill["run_id"]),
        org_id=org_id,
        connector_id=cid,
        expected_config_generation=1,
        new_cursor={"source_revision": 4},
    )
    assert res_fill["committed"] is True
    assert res_fill["cursor_advanced"] is True
    assert res_fill["sync_cursor"]["source_revision"] == 4
    conn_after = sc.connector_by_id(cp, org_id, cid)
    assert conn_after is not None
    assert conn_after["sync_cursor"]["source_revision"] == 4

    # R1 P1/P2 coverage in FakeControlPlane:
    # 1) Cursorless completion succeeds without AttributeError.
    cp_empty = FakeControlPlane()
    c_empty = sc.connector_create(
        cp_empty, org_id="org_empty_cur", source_type="synthetic_feed",
        config={}, graph_id="g_empty", config_generation=1,
        logical_source_key="synthetic_feed:org_empty_cur",
    )
    assert c_empty is not None
    r_empty = sc.snapshot_run_create(
        cp_empty, org_id="org_empty_cur", graph_id="g_empty", connector_id=str(c_empty["id"]),
        config_generation=1, provider="synthetic_feed",
        period_start="2026-11-02T00:00:00Z", period_end="2026-11-30T00:00:00Z",
        payload_hash="he", observed_at="2026-11-30T01:00:00Z",
    )
    assert r_empty is not None
    res_empty = sc.snapshot_run_complete(
        cp_empty, run_id=str(r_empty["run_id"]), org_id="org_empty_cur",
        connector_id=str(c_empty["id"]), expected_config_generation=1,
    )
    assert res_empty["committed"] is True and res_empty["cursor_advanced"] is True
    assert res_empty["sync_cursor"] is None

    # 2) Stale rev 2 run completed with {} preserves snapshot rev 2 -> stale_source_revision.
    res_omit = sc.snapshot_run_complete(
        cp, run_id=str(r_stale["run_id"]), org_id=org_id,
        connector_id=cid, expected_config_generation=1, new_cursor={},
    )
    assert res_omit["committed"] is False and res_omit["reason"] == "stale_source_revision"
    assert res_omit["actual_source_revision"] == 4

    # 3) Revisionless earlier-window completion after rev 4 backfill preserves high-water mark 4.
    r_revless = sc.snapshot_run_create(
        cp, org_id=org_id, graph_id=graph_id, connector_id=cid,
        config_generation=1, provider="synthetic_feed",
        period_start="2026-11-02T00:00:00Z", period_end="2026-11-30T00:00:00Z",
        payload_hash="hpage", observed_at="2026-12-21T04:00:00Z",
    )
    assert r_revless is not None
    res_revless = sc.snapshot_run_complete(
        cp, run_id=str(r_revless["run_id"]), org_id=org_id,
        connector_id=cid, expected_config_generation=1, new_cursor={"page": 1},
    )
    assert res_revless["committed"] is True and res_revless["cursor_advanced"] is True
    assert res_revless["sync_cursor"]["source_revision"] == 4
    conn_hw = sc.connector_by_id(cp, org_id, cid)
    assert conn_hw is not None and conn_hw["sync_cursor"]["source_revision"] == 4

    # 4) Non-object incoming cursor rejected when high-water mark > 0; non-object frontier rolls back.
    r_scalar_in = sc.snapshot_run_create(
        cp, org_id=org_id, graph_id=graph_id, connector_id=cid,
        config_generation=1, provider="synthetic_feed",
        period_start="2026-11-02T00:00:00Z", period_end="2026-11-30T00:00:00Z",
        payload_hash="hsi", observed_at="2026-12-21T05:00:00Z",
    )
    assert r_scalar_in is not None
    res_scalar_in = sc.snapshot_run_complete(
        cp, run_id=str(r_scalar_in["run_id"]), org_id=org_id,
        connector_id=cid, expected_config_generation=1, new_cursor="bar",  # type: ignore[arg-type]
    )
    assert res_scalar_in["committed"] is False and res_scalar_in["reason"] == "invalid_cursor_shape"

    cp_front = FakeControlPlane()
    cf = sc.connector_create(
        cp_front, org_id="org_front", source_type="synthetic_feed",
        config={}, graph_id="g_front", config_generation=1,
        logical_source_key="synthetic_feed:org_front",
    )
    assert cf is not None
    cfid = str(cf["id"])
    r_front_later = sc.snapshot_run_create(
        cp_front, org_id="org_front", graph_id="g_front", connector_id=cfid,
        config_generation=1, provider="synthetic_feed",
        period_start="2026-11-23T00:00:00Z", period_end="2026-12-21T00:00:00Z",
        payload_hash="hfl", observed_at="2026-12-21T01:00:00Z",
        status="committed", watermark_cursor_snapshot="foo",  # type: ignore[arg-type]
    )
    assert r_front_later is not None
    r_front_back = sc.snapshot_run_create(
        cp_front, org_id="org_front", graph_id="g_front", connector_id=cfid,
        config_generation=1, provider="synthetic_feed",
        period_start="2026-11-16T00:00:00Z", period_end="2026-12-14T00:00:00Z",
        payload_hash="hfb", observed_at="2026-12-21T02:00:00Z",
        watermark_cursor_snapshot={"source_revision": 4},
    )
    assert r_front_back is not None
    res_front = sc.snapshot_run_complete(
        cp_front, run_id=str(r_front_back["run_id"]), org_id="org_front",
        connector_id=cfid, expected_config_generation=1, new_cursor={"source_revision": 4},
    )
    assert res_front["committed"] is False and res_front["reason"] == "incompatible_frontier_cursor_shape"
    stored_fb = next(r for r in cp_front.tables["connector_snapshot_runs"] if r["run_id"] == r_front_back["run_id"])
    assert stored_fb["status"] == "running"

    # 5) Pre-JSONB exponent-form float rejection (1e16).
    with pytest.raises(ValueError, match="exact int, not float"):
        sc.snapshot_run_create(
            cp, org_id=org_id, graph_id=graph_id, connector_id=cid,
            config_generation=1, provider="synthetic_feed",
            period_start="2026-11-02T00:00:00Z", period_end="2026-11-30T00:00:00Z",
            payload_hash="hf", observed_at="2026-12-21T06:00:00Z",
            watermark_cursor_snapshot={"source_revision": 1e16},  # type: ignore[dict-item]
        )
    res_flt = sc.snapshot_run_complete(
        cp, run_id=str(r_scalar_in["run_id"]), org_id=org_id,
        connector_id=cid, expected_config_generation=1,
        new_cursor={"source_revision": 1e16},  # type: ignore[dict-item]
    )
    assert res_flt["committed"] is False and res_flt["reason"] == "invalid_source_revision"

    # 6) Same-window frontier tie: source_revision DESC beats a later completed_at.
    cp_tie = FakeControlPlane()
    tie_conn = sc.connector_create(
        cp_tie, org_id="org_tie", source_type="synthetic_feed",
        config={}, graph_id="g_tie", config_generation=1,
        logical_source_key="synthetic_feed:org_tie",
    )
    assert tie_conn is not None
    tie_cid = str(tie_conn["id"])
    r_tie_hi = sc.snapshot_run_create(
        cp_tie, org_id="org_tie", graph_id="g_tie", connector_id=tie_cid,
        config_generation=1, provider="synthetic_feed",
        period_start="2026-11-02T00:00:00Z", period_end="2026-11-30T00:00:00Z",
        payload_hash="thi", observed_at="2026-11-30T01:00:00Z",
        watermark_cursor_snapshot={"source_revision": 5, "last_id": 5},
    )
    assert r_tie_hi is not None
    res_tie_hi = sc.snapshot_run_complete(
        cp_tie, run_id=str(r_tie_hi["run_id"]), org_id="org_tie",
        connector_id=tie_cid, expected_config_generation=1,
        new_cursor={"source_revision": 5, "last_id": 5},
    )
    assert res_tie_hi["committed"] is True and res_tie_hi["cursor_advanced"] is True
    # Revisionless same-window run commits later: completed_at alone would pick it.
    r_tie_lo = sc.snapshot_run_create(
        cp_tie, org_id="org_tie", graph_id="g_tie", connector_id=tie_cid,
        config_generation=1, provider="synthetic_feed",
        period_start="2026-11-02T00:00:00Z", period_end="2026-11-30T00:00:00Z",
        payload_hash="tlo", observed_at="2026-11-30T02:00:00Z",
    )
    assert r_tie_lo is not None
    res_tie_lo = sc.snapshot_run_complete(
        cp_tie, run_id=str(r_tie_lo["run_id"]), org_id="org_tie",
        connector_id=tie_cid, expected_config_generation=1,
        new_cursor={"last_id": 99},
    )
    assert res_tie_lo["committed"] is True and res_tie_lo["cursor_advanced"] is True
    assert res_tie_lo["sync_cursor"]["last_id"] == 5
    assert res_tie_lo["sync_cursor"]["source_revision"] == 5
    # Earlier-window backfill at rev 6 keeps the rev-5 frontier cursor's last_id.
    r_tie_back = sc.snapshot_run_create(
        cp_tie, org_id="org_tie", graph_id="g_tie", connector_id=tie_cid,
        config_generation=1, provider="synthetic_feed",
        period_start="2026-10-05T00:00:00Z", period_end="2026-11-02T00:00:00Z",
        payload_hash="tback", observed_at="2026-11-02T01:00:00Z",
        watermark_cursor_snapshot={"source_revision": 6},
    )
    assert r_tie_back is not None
    res_tie_back = sc.snapshot_run_complete(
        cp_tie, run_id=str(r_tie_back["run_id"]), org_id="org_tie",
        connector_id=tie_cid, expected_config_generation=1,
        new_cursor={"source_revision": 6},
    )
    assert res_tie_back["committed"] is True and res_tie_back["cursor_advanced"] is True
    assert res_tie_back["sync_cursor"]["last_id"] == 5
    assert res_tie_back["sync_cursor"]["source_revision"] == 6

    # R2 P1: Revisionless retry before an unresolved gap must NOT publish a revision
    # committed beyond that gap.
    cp_gap = FakeControlPlane()
    cg = sc.connector_create(
        cp_gap, org_id="org_gap_iso", source_type="synthetic_feed",
        config={}, graph_id="g_gap_iso", config_generation=1,
        logical_source_key="synthetic_feed:org_gap_iso",
    )
    assert cg is not None
    cg_id = str(cg["id"])
    rg_w1 = sc.snapshot_run_create(
        cp_gap, org_id="org_gap_iso", graph_id="g_gap_iso", connector_id=cg_id,
        config_generation=1, provider="synthetic_feed",
        period_start="2026-11-02T00:00:00Z", period_end="2026-11-09T00:00:00Z",
        payload_hash="gw1", observed_at="2026-11-09T01:00:00Z",
        watermark_cursor_snapshot={"source_revision": 4},
    )
    assert rg_w1 is not None
    assert sc.snapshot_run_complete(
        cp_gap, run_id=str(rg_w1["run_id"]), org_id="org_gap_iso",
        connector_id=cg_id, expected_config_generation=1,
        new_cursor={"source_revision": 4},
    )["sync_cursor"]["source_revision"] == 4
    rg_w2 = sc.snapshot_run_create(
        cp_gap, org_id="org_gap_iso", graph_id="g_gap_iso", connector_id=cg_id,
        config_generation=1, provider="synthetic_feed",
        period_start="2026-11-16T00:00:00Z", period_end="2026-11-23T00:00:00Z",
        payload_hash="gw2", observed_at="2026-11-23T01:00:00Z",
        status="failed",
    )
    rg_w3 = sc.snapshot_run_create(
        cp_gap, org_id="org_gap_iso", graph_id="g_gap_iso", connector_id=cg_id,
        config_generation=1, provider="synthetic_feed",
        period_start="2026-11-23T00:00:00Z", period_end="2026-11-30T00:00:00Z",
        payload_hash="gw3", observed_at="2026-11-30T01:00:00Z",
        watermark_cursor_snapshot={"source_revision": 9},
    )
    assert rg_w2 is not None and rg_w3 is not None
    res_gw3 = sc.snapshot_run_complete(
        cp_gap, run_id=str(rg_w3["run_id"]), org_id="org_gap_iso",
        connector_id=cg_id, expected_config_generation=1,
        new_cursor={"source_revision": 9},
    )
    assert res_gw3["committed"] is True and res_gw3["reason"] == "earlier_incomplete_run"
    rg_w1_retry = sc.snapshot_run_create(
        cp_gap, org_id="org_gap_iso", graph_id="g_gap_iso", connector_id=cg_id,
        config_generation=1, provider="synthetic_feed",
        period_start="2026-11-02T00:00:00Z", period_end="2026-11-09T00:00:00Z",
        payload_hash="gw1r", observed_at="2026-12-01T01:00:00Z",
    )
    assert rg_w1_retry is not None
    res_gw1r = sc.snapshot_run_complete(
        cp_gap, run_id=str(rg_w1_retry["run_id"]), org_id="org_gap_iso",
        connector_id=cg_id, expected_config_generation=1,
        new_cursor={"page": 0},
    )
    assert res_gw1r["committed"] is True and res_gw1r["cursor_advanced"] is True
    assert res_gw1r["sync_cursor"]["source_revision"] == 4
    rg_w1b = sc.snapshot_run_create(
        cp_gap, org_id="org_gap_iso", graph_id="g_gap_iso", connector_id=cg_id,
        config_generation=1, provider="synthetic_feed",
        period_start="2026-11-09T00:00:00Z", period_end="2026-11-16T00:00:00Z",
        payload_hash="gw1b", observed_at="2026-12-01T02:00:00Z",
    )
    assert rg_w1b is not None
    res_gw1b = sc.snapshot_run_complete(
        cp_gap, run_id=str(rg_w1b["run_id"]), org_id="org_gap_iso",
        connector_id=cg_id, expected_config_generation=1,
        new_cursor={"page": 1},
    )
    assert res_gw1b["committed"] is True and res_gw1b["cursor_advanced"] is True
    assert res_gw1b["sync_cursor"] == {"page": 1, "source_revision": 4}
    cg_mid = sc.connector_by_id(cp_gap, "org_gap_iso", cg_id)
    assert cg_mid is not None and cg_mid["sync_cursor"] == {"page": 1, "source_revision": 4}
    rg_w2_fill = sc.snapshot_run_create(
        cp_gap, org_id="org_gap_iso", graph_id="g_gap_iso", connector_id=cg_id,
        config_generation=1, provider="synthetic_feed",
        period_start="2026-11-16T00:00:00Z", period_end="2026-11-23T00:00:00Z",
        payload_hash="gw2f", observed_at="2026-12-01T03:00:00Z",
        watermark_cursor_snapshot={"source_revision": 10},
    )
    assert rg_w2_fill is not None
    res_gw2f = sc.snapshot_run_complete(
        cp_gap, run_id=str(rg_w2_fill["run_id"]), org_id="org_gap_iso",
        connector_id=cg_id, expected_config_generation=1,
        new_cursor={"source_revision": 10},
    )
    assert res_gw2f["committed"] is True and res_gw2f["cursor_advanced"] is True
    assert res_gw2f["sync_cursor"]["source_revision"] == 10

    # R2 P2: Revisionless non-object cursors preserve exact JSON shape in FakeControlPlane.
    for idx, non_obj in enumerate(([], [1], "bar", 1.5)):
        cp_no = FakeControlPlane()
        org_no = f"org_nobj_{idx}"
        c_no = sc.connector_create(
            cp_no, org_id=org_no, source_type="synthetic_feed",
            config={}, graph_id=f"g_nobj_{idx}", config_generation=1,
            logical_source_key=f"synthetic_feed:{org_no}",
        )
        assert c_no is not None
        r_no = sc.snapshot_run_create(
            cp_no, org_id=org_no, graph_id=f"g_nobj_{idx}", connector_id=str(c_no["id"]),
            config_generation=1, provider="synthetic_feed",
            period_start="2026-11-02T00:00:00Z", period_end="2026-11-09T00:00:00Z",
            payload_hash=f"hno-{idx}", observed_at="2026-11-09T01:00:00Z",
        )
        assert r_no is not None
        res_no = sc.snapshot_run_complete(
            cp_no, run_id=str(r_no["run_id"]), org_id=org_no,
            connector_id=str(c_no["id"]), expected_config_generation=1,
            new_cursor=non_obj,  # type: ignore[arg-type]
        )
        assert res_no["committed"] is True and res_no["cursor_advanced"] is True
        assert res_no["sync_cursor"] == non_obj and type(res_no["sync_cursor"]) is type(non_obj)
        stored_no = sc.connector_by_id(cp_no, org_no, str(c_no["id"]))
        assert stored_no is not None
        assert stored_no["sync_cursor"] == non_obj and type(stored_no["sync_cursor"]) is type(non_obj)

    # Durable cross-worker source lease & disconnect/reconnect high-water mark (FakeControlPlane).
    cp_ls = FakeControlPlane()
    org_ls = "org_lease_fake"
    lsk_a = f"synthetic_feed:{org_ls}:inst_a"
    lsk_b = f"synthetic_feed:{org_ls}:inst_b"
    c_ls = sc.connector_create(
        cp_ls, org_id=org_ls, source_type="synthetic_feed",
        config={}, graph_id="g_ls", config_generation=1,
        logical_source_key=lsk_a,
    )
    assert c_ls is not None
    c_ls_id = str(c_ls["id"])
    with pytest.raises(ValueError, match="exact int"):
        sc.connector_source_lease_acquire(
            cp_ls, org_id=org_ls, connector_id=c_ls_id, expected_config_generation=1,
            logical_source_key=lsk_a, lease_token="tok_bad", min_floor=1.0,  # type: ignore[arg-type]
        )
    la1 = sc.connector_source_lease_acquire(
        cp_ls, org_id=org_ls, connector_id=c_ls_id, expected_config_generation=1,
        logical_source_key=lsk_a, lease_token="tok_a", ttl_seconds=60,
    )
    assert la1["acquired"] is True and la1["source_revision"] == 1
    assert sc.connector_source_lease_acquire(
        cp_ls, org_id=org_ls, connector_id=c_ls_id, expected_config_generation=1,
        logical_source_key=lsk_a, lease_token="tok_b", ttl_seconds=60,
    )["reason"] == "sync_lease_held"
    assert sc.connector_source_lease_acquire(
        cp_ls, org_id=org_ls, connector_id=c_ls_id, expected_config_generation=1,
        logical_source_key=lsk_a, lease_token="tok_a", ttl_seconds=60, renew_only=True,
    )["renewed"] is True
    # Expire tok_a, let tok_b take over rev 2; tok_a cannot renew, release, or commit rev 1.
    cp_ls.tables["connector_logical_source_state"][0]["lease_expires_at"] = "2020-01-01T00:00:00+00:00"
    assert sc.connector_source_lease_acquire(
        cp_ls, org_id=org_ls, connector_id=c_ls_id, expected_config_generation=1,
        logical_source_key=lsk_a, lease_token="tok_a", ttl_seconds=60, renew_only=True,
    )["reason"] == "stale_sync_lease"
    la2 = sc.connector_source_lease_acquire(
        cp_ls, org_id=org_ls, connector_id=c_ls_id, expected_config_generation=1,
        logical_source_key=lsk_a, lease_token="tok_b", ttl_seconds=60,
    )
    assert la2["acquired"] is True and la2["source_revision"] == 2
    assert sc.connector_source_lease_release(
        cp_ls, org_id=org_ls, logical_source_key=lsk_a, lease_token="tok_a",
    )["released"] is False
    r_ls1 = sc.snapshot_run_create(
        cp_ls, org_id=org_ls, graph_id="g_ls", connector_id=c_ls_id,
        config_generation=1, provider="synthetic_feed",
        period_start="2026-11-02T00:00:00Z", period_end="2026-11-09T00:00:00Z",
        payload_hash="ls1", observed_at="2026-11-09T01:00:00Z",
        watermark_cursor_snapshot={"source_revision": 1},
    )
    r_ls2 = sc.snapshot_run_create(
        cp_ls, org_id=org_ls, graph_id="g_ls", connector_id=c_ls_id,
        config_generation=1, provider="synthetic_feed",
        period_start="2026-11-02T00:00:00Z", period_end="2026-11-09T00:00:00Z",
        payload_hash="ls2", observed_at="2026-11-09T02:00:00Z",
        watermark_cursor_snapshot={"source_revision": 2},
    )
    assert r_ls1 is not None and r_ls2 is not None
    assert sc.snapshot_run_complete(
        cp_ls, run_id=str(r_ls1["run_id"]), org_id=org_ls,
        connector_id=c_ls_id, expected_config_generation=1,
        new_cursor={"source_revision": 1},
    )["reason"] == "stale_sync_lease"
    assert sc.snapshot_run_complete(
        cp_ls, run_id=str(r_ls2["run_id"]), org_id=org_ls,
        connector_id=c_ls_id, expected_config_generation=1,
        new_cursor={"source_revision": 2},
    )["committed"] is True
    assert sc.snapshot_run_complete(
        cp_ls, run_id=str(r_ls1["run_id"]), org_id=org_ls,
        connector_id=c_ls_id, expected_config_generation=1,
        new_cursor={"source_revision": 1},
    )["reason"] == "stale_source_revision"
    # Disconnect + reconnect same logical_source_key preserves rev 2 -> allocates rev 3; other key starts at 1.
    assert sc.connector_delete(cp_ls, org_ls, c_ls_id) is True
    c_ls2 = sc.connector_create(
        cp_ls, org_id=org_ls, source_type="synthetic_feed",
        config={}, graph_id="g_ls", config_generation=1,
        logical_source_key=lsk_a,
    )
    assert c_ls2 is not None
    c_ls2_id = str(c_ls2["id"])
    la3 = sc.connector_source_lease_acquire(
        cp_ls, org_id=org_ls, connector_id=c_ls2_id, expected_config_generation=1,
        logical_source_key=lsk_a, lease_token="tok_c", ttl_seconds=60,
    )
    assert la3["acquired"] is True and la3["source_revision"] == 3
    r_ls_stale = sc.snapshot_run_create(
        cp_ls, org_id=org_ls, graph_id="g_ls", connector_id=c_ls2_id,
        config_generation=1, provider="synthetic_feed",
        period_start="2026-11-02T00:00:00Z", period_end="2026-11-09T00:00:00Z",
        payload_hash="lsst", observed_at="2026-11-09T03:00:00Z",
        watermark_cursor_snapshot={"source_revision": 2},
    )
    assert r_ls_stale is not None
    assert sc.snapshot_run_complete(
        cp_ls, run_id=str(r_ls_stale["run_id"]), org_id=org_ls,
        connector_id=c_ls2_id, expected_config_generation=1,
        new_cursor={"source_revision": 2},
    )["reason"] == "stale_source_revision"
    assert sc.connector_source_lease_release(
        cp_ls, org_id=org_ls, logical_source_key=lsk_a, lease_token="tok_c",
    )["released"] is True
    # Standalone lock (allocate_revision=False) does not advance max_allocated_revision.
    lo = sc.connector_source_lease_acquire(
        cp_ls, org_id=org_ls, connector_id=c_ls2_id, expected_config_generation=1,
        logical_source_key=lsk_a, lease_token="tok_lock", ttl_seconds=60,
        allocate_revision=False,
    )
    assert lo["acquired"] is True and lo["source_revision"] is None and lo["max_allocated_revision"] == 3
    r_ls_lock = sc.snapshot_run_create(
        cp_ls, org_id=org_ls, graph_id="g_ls", connector_id=c_ls2_id,
        config_generation=1, provider="synthetic_feed",
        period_start="2026-11-09T00:00:00Z", period_end="2026-11-16T00:00:00Z",
        payload_hash="lslock", observed_at="2026-11-16T01:00:00Z",
        watermark_cursor_snapshot={"source_revision": 4},
    )
    assert r_ls_lock is not None
    assert sc.snapshot_run_complete(
        cp_ls, run_id=str(r_ls_lock["run_id"]), org_id=org_ls,
        connector_id=c_ls2_id, expected_config_generation=1,
        new_cursor={"source_revision": 4},
    )["reason"] == "stale_sync_lease"
    assert sc.connector_source_lease_release(
        cp_ls, org_id=org_ls, logical_source_key=lsk_a, lease_token="tok_lock",
    )["released"] is True
    # A live allocated lease also fences revisionless commits and is cleared once
    # its allocated revision commits.
    la4 = sc.connector_source_lease_acquire(
        cp_ls, org_id=org_ls, connector_id=c_ls2_id, expected_config_generation=1,
        logical_source_key=lsk_a, lease_token="tok_d", ttl_seconds=60,
    )
    assert la4["acquired"] is True and la4["source_revision"] == 4
    r_ls_revless = sc.snapshot_run_create(
        cp_ls, org_id=org_ls, graph_id="g_ls", connector_id=c_ls2_id,
        config_generation=1, provider="synthetic_feed",
        period_start="2026-11-16T00:00:00Z", period_end="2026-11-23T00:00:00Z",
        payload_hash="lsrevless", observed_at="2026-11-23T01:00:00Z",
        watermark_cursor_snapshot={"page": 1},
    )
    assert r_ls_revless is not None
    assert sc.snapshot_run_complete(
        cp_ls, run_id=str(r_ls_revless["run_id"]), org_id=org_ls,
        connector_id=c_ls2_id, expected_config_generation=1,
        new_cursor={"page": 1},
    )["reason"] == "stale_sync_lease"
    assert sc.snapshot_run_complete(
        cp_ls, run_id=str(r_ls_revless["run_id"]), org_id=org_ls,
        connector_id=c_ls2_id, expected_config_generation=1,
        new_cursor={"source_revision": 4},
    )["committed"] is True
    assert sc.connector_source_lease_release(
        cp_ls, org_id=org_ls, logical_source_key=lsk_a, lease_token="tok_d",
    )["released"] is False
    c_lsb = sc.connector_create(
        cp_ls, org_id=org_ls, source_type="synthetic_feed_b",
        config={}, graph_id="g_ls", config_generation=1,
        logical_source_key=lsk_b,
    )
    assert c_lsb is not None
    lb1 = sc.connector_source_lease_acquire(
        cp_ls, org_id=org_ls, connector_id=str(c_lsb["id"]), expected_config_generation=1,
        logical_source_key=lsk_b, lease_token="tok_inst_b", ttl_seconds=60,
    )
    assert lb1["acquired"] is True and lb1["source_revision"] == 1
    # R3 regressions in FakeControlPlane:
    # - Mismatched logical_source_key refused.
    assert sc.connector_source_lease_acquire(
        cp_ls, org_id=org_ls, connector_id=c_ls2_id, expected_config_generation=1,
        logical_source_key=lsk_b, lease_token="tok_wrong_lsk", ttl_seconds=60,
    )["reason"] == "logical_source_key_mismatch"
    # - Float expected_config_generation refused by helper and FakeControlPlane.
    with pytest.raises(ValueError, match="exact int"):
        sc.connector_source_lease_acquire(
            cp_ls, org_id=org_ls, connector_id=c_ls2_id, expected_config_generation=1.9,  # type: ignore[arg-type]
            logical_source_key=lsk_a, lease_token="tok_bad_gen", ttl_seconds=60,
        )
    with pytest.raises(ValueError, match="exact int"):
        cp_ls.rpc("acquire_connector_source_lease", {
            "p_org_id": org_ls, "p_connector_id": c_ls2_id, "p_expected_config_generation": 1.9,
            "p_logical_source_key": lsk_a, "p_lease_token": "tok_bad_gen",
        })
    # - Untrimmed token identity preserved on release.
    lo_ws = sc.connector_source_lease_acquire(
        cp_ls, org_id=org_ls, connector_id=c_ls2_id, expected_config_generation=1,
        logical_source_key=lsk_a, lease_token=" a ", ttl_seconds=60, allocate_revision=False,
    )
    assert lo_ws["acquired"] is True
    assert sc.connector_source_lease_release(
        cp_ls, org_id=org_ls, logical_source_key=lsk_a, lease_token="a",
    )["released"] is False
    # - Numbered completion refused while standalone lock is held, and lock remains held!
    r_num_under_lock = sc.snapshot_run_create(
        cp_ls, org_id=org_ls, graph_id="g_ls", connector_id=c_ls2_id,
        config_generation=1, provider="synthetic_feed",
        period_start="2026-11-02T00:00:00Z", period_end="2026-11-09T00:00:00Z",
        payload_hash="nul", observed_at="2026-11-09T04:00:00Z",
        watermark_cursor_snapshot={"source_revision": 5},
    )
    assert r_num_under_lock is not None
    assert sc.snapshot_run_complete(
        cp_ls, run_id=str(r_num_under_lock["run_id"]), org_id=org_ls,
        connector_id=c_ls2_id, expected_config_generation=1,
        new_cursor={"source_revision": 5},
    )["reason"] == "stale_sync_lease"
    assert sc.connector_source_lease_release(
        cp_ls, org_id=org_ls, logical_source_key=lsk_a, lease_token=" a ",
    )["released"] is True
    # - Revisionless completion refused while numbered lease is held; relabeling rev 5 -> 6 refused!
    la5 = sc.connector_source_lease_acquire(
        cp_ls, org_id=org_ls, connector_id=c_ls2_id, expected_config_generation=1,
        logical_source_key=lsk_a, lease_token="tok_5", ttl_seconds=60,
    )
    assert la5["acquired"] is True and la5["source_revision"] == 5
    r_revless_under_lease = sc.snapshot_run_create(
        cp_ls, org_id=org_ls, graph_id="g_ls", connector_id=c_ls2_id,
        config_generation=1, provider="synthetic_feed",
        period_start="2026-11-09T00:00:00Z", period_end="2026-11-16T00:00:00Z",
        payload_hash="rul", observed_at="2026-11-16T01:00:00Z",
    )
    assert r_revless_under_lease is not None
    assert sc.snapshot_run_complete(
        cp_ls, run_id=str(r_revless_under_lease["run_id"]), org_id=org_ls,
        connector_id=c_ls2_id, expected_config_generation=1,
        new_cursor={"page": 1},
    )["reason"] == "stale_sync_lease"
    assert sc.snapshot_run_complete(
        cp_ls, run_id=str(r_num_under_lock["run_id"]), org_id=org_ls,
        connector_id=c_ls2_id, expected_config_generation=1,
        new_cursor={"source_revision": 6},
    )["reason"] == "source_revision_mismatch"
    assert sc.connector_source_lease_release(
        cp_ls, org_id=org_ls, logical_source_key=lsk_a, lease_token="tok_5",
    )["released"] is True
    # Lease identity bindings: another connector sharing the logical_source_key, and a bumped
    # config_generation, cannot consume the live lease holder's allocated revision.
    lsk_c = f"synthetic_feed:{org_ls}:inst_c"
    c_ident_a = sc.connector_create(
        cp_ls, org_id=org_ls, source_type="synthetic_feed_ca", config={},
        graph_id="g_ls", config_generation=1, logical_source_key=lsk_c,
    )
    c_ident_b = sc.connector_create(
        cp_ls, org_id=org_ls, source_type="synthetic_feed_cb", config={},
        graph_id="g_ls", config_generation=1, logical_source_key=lsk_c,
    )
    assert c_ident_a is not None and c_ident_b is not None
    c_ident_a_id, c_ident_b_id = str(c_ident_a["id"]), str(c_ident_b["id"])
    la_ident = sc.connector_source_lease_acquire(
        cp_ls, org_id=org_ls, connector_id=c_ident_a_id, expected_config_generation=1,
        logical_source_key=lsk_c, lease_token="tok_ident", ttl_seconds=60,
    )
    assert la_ident["acquired"] is True and la_ident["source_revision"] == 1
    r_ident_b = sc.snapshot_run_create(
        cp_ls, org_id=org_ls, graph_id="g_ls", connector_id=c_ident_b_id,
        config_generation=1, provider="synthetic_feed",
        period_start="2026-11-02T00:00:00Z", period_end="2026-11-09T00:00:00Z",
        payload_hash="identb", observed_at="2026-11-09T01:00:00Z",
        watermark_cursor_snapshot={"source_revision": 1},
    )
    assert r_ident_b is not None
    assert sc.snapshot_run_complete(
        cp_ls, run_id=str(r_ident_b["run_id"]), org_id=org_ls,
        connector_id=c_ident_b_id, expected_config_generation=1,
        new_cursor={"source_revision": 1},
    )["reason"] == "stale_sync_lease"
    ident_conn_row = next(c for c in cp_ls.tables["connectors"] if str(c["id"]) == c_ident_a_id)
    ident_conn_row["config_generation"] = 2
    r_ident_gen2 = sc.snapshot_run_create(
        cp_ls, org_id=org_ls, graph_id="g_ls", connector_id=c_ident_a_id,
        config_generation=2, provider="synthetic_feed",
        period_start="2026-11-02T00:00:00Z", period_end="2026-11-09T00:00:00Z",
        payload_hash="identg", observed_at="2026-11-09T02:00:00Z",
        watermark_cursor_snapshot={"source_revision": 1},
    )
    assert r_ident_gen2 is not None
    assert sc.snapshot_run_complete(
        cp_ls, run_id=str(r_ident_gen2["run_id"]), org_id=org_ls,
        connector_id=c_ident_a_id, expected_config_generation=2,
        new_cursor={"source_revision": 1},
    )["reason"] == "stale_sync_lease"
    assert sc.connector_source_lease_release(
        cp_ls, org_id=org_ls, logical_source_key=lsk_c, lease_token="tok_ident",
    )["released"] is True
    # Rollback safety: incompatible_frontier_cursor_shape must NOT advance max_committed_revision.
    assert not any(
        s["logical_source_key"] == "synthetic_feed:org_front" and int(s["max_committed_revision"]) > 0
        for s in cp_front.tables.get("connector_logical_source_state", [])
    )
    # R5 helper exact-int validation for snapshot_run_complete and snapshot_run_fail.
    for bad_gen in (True, False, 1.5, "1"):
        with pytest.raises(ValueError, match="exact int"):
            sc.snapshot_run_complete(
                cp_ls, run_id="r-bad", org_id=org_ls,
                connector_id=c_ls2_id, expected_config_generation=bad_gen,  # type: ignore[arg-type]
                new_cursor={"source_revision": 99},
            )
        with pytest.raises(ValueError, match="exact int"):
            sc.snapshot_run_fail(
                cp_ls, run_id="r-bad", org_id=org_ls,
                connector_id=c_ls2_id, expected_config_generation=bad_gen,  # type: ignore[arg-type]
                error="boom",
            )
    # R5 FakeControlPlane cross-connector, cross-generation, and revisionless floor healing.
    lsk_r5 = f"synthetic_feed:{org_ls}:r5_heal"
    c_r5_a = sc.connector_create(
        cp_ls, org_id=org_ls, source_type="synthetic_feed_r5a", config={},
        graph_id="g_ls", config_generation=1, logical_source_key=lsk_r5,
    )
    c_r5_b = sc.connector_create(
        cp_ls, org_id=org_ls, source_type="synthetic_feed_r5b", config={},
        graph_id="g_ls", config_generation=1, logical_source_key=lsk_r5,
    )
    assert c_r5_a is not None and c_r5_b is not None
    c_r5_a_id, c_r5_b_id = str(c_r5_a["id"]), str(c_r5_b["id"])
    r_r5_g1 = sc.snapshot_run_create(
        cp_ls, org_id=org_ls, graph_id="g_ls", connector_id=c_r5_a_id,
        config_generation=1, provider="synthetic_feed",
        period_start="2026-11-02T00:00:00Z", period_end="2026-11-09T00:00:00Z",
        payload_hash="r5g1", observed_at="2026-11-09T01:00:00Z",
        watermark_cursor_snapshot={"source_revision": 55},
    )
    assert r_r5_g1 is not None
    assert sc.snapshot_run_complete(
        cp_ls, run_id=str(r_r5_g1["run_id"]), org_id=org_ls,
        connector_id=c_r5_a_id, expected_config_generation=1,
        new_cursor={"source_revision": 55},
    )["committed"] is True
    # Drop state row and bump c_r5_a to gen=2 with NULL cursor; revisionless completion heals to (55, 55).
    cp_ls.tables["connector_logical_source_state"] = [
        s for s in cp_ls.tables.get("connector_logical_source_state", [])
        if not (s.get("org_id") == org_ls and s.get("logical_source_key") == lsk_r5)
    ]
    c_r5_a_row = next(c for c in cp_ls.tables["connectors"] if str(c["id"]) == c_r5_a_id)
    c_r5_a_row["config_generation"] = 2
    c_r5_a_row["sync_cursor"] = None
    r_r5_revless = sc.snapshot_run_create(
        cp_ls, org_id=org_ls, graph_id="g_ls", connector_id=c_r5_a_id,
        config_generation=2, provider="synthetic_feed",
        period_start="2026-11-09T00:00:00Z", period_end="2026-11-16T00:00:00Z",
        payload_hash="r5rl", observed_at="2026-11-16T01:00:00Z",
    )
    assert r_r5_revless is not None
    assert sc.snapshot_run_complete(
        cp_ls, run_id=str(r_r5_revless["run_id"]), org_id=org_ls,
        connector_id=c_r5_a_id, expected_config_generation=2,
        new_cursor={"page": 1},
    )["committed"] is True
    healed_r5 = next(
        s for s in cp_ls.tables["connector_logical_source_state"]
        if s.get("org_id") == org_ls and s.get("logical_source_key") == lsk_r5
    )
    assert healed_r5["max_committed_revision"] == 55
    assert healed_r5["max_allocated_revision"] == 55
    la_r5_b = sc.connector_source_lease_acquire(
        cp_ls, org_id=org_ls, connector_id=c_r5_b_id, expected_config_generation=1,
        logical_source_key=lsk_r5, lease_token="tok_r5_b", ttl_seconds=60,
    )
    assert la_r5_b["acquired"] is True and la_r5_b["source_revision"] == 56
    assert sc.connector_source_lease_release(
        cp_ls, org_id=org_ls, logical_source_key=lsk_r5, lease_token="tok_r5_b",
    )["released"] is True

    # Real SQL verification (psycopg or PGlite) directly against public.complete_connector_snapshot_run!
    pg_suffix = uuid.uuid4().hex[:8]
    pg_org = f"org_pg_mr_{pg_suffix}"
    pg_graph = f"g_pg_mr_{pg_suffix}"
    pg_conn, is_psycopg = _open_real_record_conn(pg_org, pg_graph)
    try:
        def _exec(sql_stmt: str) -> None:
            if is_psycopg:
                with pg_conn.cursor() as c:
                    c.execute(sql_stmt)
                pg_conn.commit()
            else:
                pg_conn.exec_raw(sql_stmt)

        def _query_one(sql_stmt: str, col: str):
            cur = pg_conn.cursor()
            cur.execute(sql_stmt)
            row = cur.fetchone()
            if is_psycopg:
                pg_conn.commit()
            assert row is not None
            return row[col] if isinstance(row, dict) else row[0]

        def _pg_complete(run_id_sql: str, cid_sql: str, new_cur_sql: str, org_sql: str = pg_org) -> dict:
            return _query_one(
                f"SELECT public.complete_connector_snapshot_run("
                f"'{run_id_sql}'::uuid, '{org_sql}', '{cid_sql}'::uuid, 1, {new_cur_sql}) AS res",
                "res",
            )

        pg_cid = str(uuid.uuid4())
        pg_empty_cid = str(uuid.uuid4())
        pg_front_cid = str(uuid.uuid4())
        pg_gap_cid = str(uuid.uuid4())
        _exec(
            f"INSERT INTO public.connectors (id, org_id, source_type, config, config_generation, logical_source_key) VALUES "
            f"('{pg_cid}', '{pg_org}', 'synthetic_feed', '{{}}'::jsonb, 1, 'synthetic_feed:{pg_org}'), "
            f"('{pg_empty_cid}', '{pg_org}', 'synthetic_feed_e', '{{}}'::jsonb, 1, 'synthetic_feed:{pg_org}_e'), "
            f"('{pg_front_cid}', '{pg_org}', 'synthetic_feed_f', '{{}}'::jsonb, 1, 'synthetic_feed:{pg_org}_f'), "
            f"('{pg_gap_cid}', '{pg_org}', 'synthetic_feed_g', '{{}}'::jsonb, 1, 'synthetic_feed:{pg_org}_g');"
        )
        # 1) Cursorless completion
        id_empty = str(uuid.uuid4())
        _exec(
            f"INSERT INTO public.connector_snapshot_runs (run_id, org_id, graph_id, connector_id, config_generation, provider, period_start, period_end, payload_hash, status) "
            f"VALUES ('{id_empty}', '{pg_org}', '{pg_graph}', '{pg_empty_cid}', 1, 'synthetic_feed', '2026-11-02T00:00:00Z', '2026-11-30T00:00:00Z', 'pe', 'running');"
        )
        pg_res_empty = _pg_complete(id_empty, pg_empty_cid, "NULL")
        assert pg_res_empty["committed"] is True and pg_res_empty["cursor_advanced"] is True
        assert pg_res_empty["sync_cursor"] is None

        # 2) Gap + rev 3 committed + stale rev 2 completed with {} -> stale_source_revision
        id_gap = str(uuid.uuid4())
        id_r2 = str(uuid.uuid4())
        id_r3 = str(uuid.uuid4())
        id_r4 = str(uuid.uuid4())
        id_revless = str(uuid.uuid4())
        id_scalar = str(uuid.uuid4())
        _exec(
            f"INSERT INTO public.connector_snapshot_runs (run_id, org_id, graph_id, connector_id, config_generation, provider, period_start, period_end, payload_hash, status, watermark_cursor_snapshot) VALUES "
            f"('{id_gap}', '{pg_org}', '{pg_graph}', '{pg_cid}', 1, 'synthetic_feed', '2026-11-16T00:00:00Z', '2026-12-14T00:00:00Z', 'pg1', 'failed', NULL), "
            f"('{id_r2}', '{pg_org}', '{pg_graph}', '{pg_cid}', 1, 'synthetic_feed', '2026-11-23T00:00:00Z', '2026-12-21T00:00:00Z', 'pg2', 'running', '{{\"source_revision\":2}}'::jsonb), "
            f"('{id_r3}', '{pg_org}', '{pg_graph}', '{pg_cid}', 1, 'synthetic_feed', '2026-11-23T00:00:00Z', '2026-12-21T00:00:00Z', 'pg3', 'running', '{{\"source_revision\":3}}'::jsonb), "
            f"('{id_r4}', '{pg_org}', '{pg_graph}', '{pg_cid}', 1, 'synthetic_feed', '2026-11-16T00:00:00Z', '2026-12-14T00:00:00Z', 'pg4', 'running', '{{\"source_revision\":4}}'::jsonb);"
        )
        pg_r3 = _pg_complete(id_r3, pg_cid, "'{\"source_revision\":3}'::jsonb")
        assert pg_r3["committed"] is True and pg_r3["reason"] == "earlier_incomplete_run"
        pg_r2_omit = _pg_complete(id_r2, pg_cid, "'{}'::jsonb")
        assert pg_r2_omit["committed"] is False and pg_r2_omit["reason"] == "stale_source_revision"
        assert pg_r2_omit["actual_source_revision"] == 3

        # 3) Backfill rev 4 then revisionless earlier window keeps source_revision = 4
        pg_r4 = _pg_complete(id_r4, pg_cid, "'{\"source_revision\":4}'::jsonb")
        assert pg_r4["committed"] is True and pg_r4["cursor_advanced"] is True
        assert pg_r4["sync_cursor"]["source_revision"] == 4
        _exec(
            f"INSERT INTO public.connector_snapshot_runs (run_id, org_id, graph_id, connector_id, config_generation, provider, period_start, period_end, payload_hash, status, watermark_cursor_snapshot) VALUES "
            f"('{id_revless}', '{pg_org}', '{pg_graph}', '{pg_cid}', 1, 'synthetic_feed', '2026-11-02T00:00:00Z', '2026-11-30T00:00:00Z', 'pgr', 'running', NULL);"
        )
        pg_rl = _pg_complete(id_revless, pg_cid, "'{\"page\":1}'::jsonb")
        assert pg_rl["committed"] is True and pg_rl["cursor_advanced"] is True
        assert pg_rl["sync_cursor"]["source_revision"] == 4

        # 4) Scalar incoming cursor refused; scalar frontier rolls back
        _exec(
            f"INSERT INTO public.connector_snapshot_runs (run_id, org_id, graph_id, connector_id, config_generation, provider, period_start, period_end, payload_hash, status, watermark_cursor_snapshot) VALUES "
            f"('{id_scalar}', '{pg_org}', '{pg_graph}', '{pg_cid}', 1, 'synthetic_feed', '2026-11-02T00:00:00Z', '2026-11-30T00:00:00Z', 'pgs', 'running', NULL);"
        )
        pg_sc = _pg_complete(id_scalar, pg_cid, "'\"bar\"'::jsonb")
        assert pg_sc["committed"] is False and pg_sc["reason"] == "invalid_cursor_shape"
        id_fl = str(uuid.uuid4())
        id_fb = str(uuid.uuid4())
        _exec(
            f"INSERT INTO public.connector_snapshot_runs (run_id, org_id, graph_id, connector_id, config_generation, provider, period_start, period_end, payload_hash, status, watermark_cursor_snapshot) VALUES "
            f"('{id_fl}', '{pg_org}', '{pg_graph}', '{pg_front_cid}', 1, 'synthetic_feed', '2026-11-23T00:00:00Z', '2026-12-21T00:00:00Z', 'fl', 'committed', '\"foo\"'::jsonb), "
            f"('{id_fb}', '{pg_org}', '{pg_graph}', '{pg_front_cid}', 1, 'synthetic_feed', '2026-11-16T00:00:00Z', '2026-12-14T00:00:00Z', 'fb', 'running', '{{\"source_revision\":4}}'::jsonb);"
        )
        pg_fb = _pg_complete(id_fb, pg_front_cid, "'{\"source_revision\":4}'::jsonb")
        assert pg_fb["committed"] is False and pg_fb["reason"] == "incompatible_frontier_cursor_shape"
        assert _query_one(
            f"SELECT status FROM public.connector_snapshot_runs WHERE run_id = '{id_fb}'::uuid",
            "status",
        ) == "running"

        # 5) R2 P1: Gap isolation — revisionless retry / prefix completion must NOT leak rev 9 beyond failed w2.
        ig_w1 = str(uuid.uuid4())
        ig_w2 = str(uuid.uuid4())
        ig_w3 = str(uuid.uuid4())
        ig_w1r = str(uuid.uuid4())
        ig_w1b = str(uuid.uuid4())
        ig_w2f = str(uuid.uuid4())
        _exec(
            f"INSERT INTO public.connector_snapshot_runs (run_id, org_id, graph_id, connector_id, config_generation, provider, period_start, period_end, payload_hash, status, watermark_cursor_snapshot) VALUES "
            f"('{ig_w1}', '{pg_org}', '{pg_graph}', '{pg_gap_cid}', 1, 'synthetic_feed', '2026-11-02T00:00:00Z', '2026-11-09T00:00:00Z', 'gw1', 'running', '{{\"source_revision\":4}}'::jsonb), "
            f"('{ig_w2}', '{pg_org}', '{pg_graph}', '{pg_gap_cid}', 1, 'synthetic_feed', '2026-11-16T00:00:00Z', '2026-11-23T00:00:00Z', 'gw2', 'failed', NULL), "
            f"('{ig_w3}', '{pg_org}', '{pg_graph}', '{pg_gap_cid}', 1, 'synthetic_feed', '2026-11-23T00:00:00Z', '2026-11-30T00:00:00Z', 'gw3', 'running', '{{\"source_revision\":9}}'::jsonb);"
        )
        pg_gw1 = _pg_complete(ig_w1, pg_gap_cid, "'{\"source_revision\":4}'::jsonb")
        assert pg_gw1["committed"] is True and pg_gw1["sync_cursor"]["source_revision"] == 4
        pg_gw3 = _pg_complete(ig_w3, pg_gap_cid, "'{\"source_revision\":9}'::jsonb")
        assert pg_gw3["committed"] is True and pg_gw3["reason"] == "earlier_incomplete_run"
        _exec(
            f"INSERT INTO public.connector_snapshot_runs (run_id, org_id, graph_id, connector_id, config_generation, provider, period_start, period_end, payload_hash, status, watermark_cursor_snapshot) VALUES "
            f"('{ig_w1r}', '{pg_org}', '{pg_graph}', '{pg_gap_cid}', 1, 'synthetic_feed', '2026-11-02T00:00:00Z', '2026-11-09T00:00:00Z', 'gw1r', 'running', NULL), "
            f"('{ig_w1b}', '{pg_org}', '{pg_graph}', '{pg_gap_cid}', 1, 'synthetic_feed', '2026-11-09T00:00:00Z', '2026-11-16T00:00:00Z', 'gw1b', 'running', NULL);"
        )
        pg_gw1r = _pg_complete(ig_w1r, pg_gap_cid, "'{\"page\":0}'::jsonb")
        assert pg_gw1r["committed"] is True and pg_gw1r["sync_cursor"]["source_revision"] == 4
        pg_gw1b = _pg_complete(ig_w1b, pg_gap_cid, "'{\"page\":1}'::jsonb")
        assert pg_gw1b["committed"] is True and pg_gw1b["cursor_advanced"] is True
        assert pg_gw1b["sync_cursor"] == {"page": 1, "source_revision": 4}
        assert _query_one(
            f"SELECT sync_cursor FROM public.connectors WHERE id = '{pg_gap_cid}'::uuid",
            "sync_cursor",
        ) == {"page": 1, "source_revision": 4}
        _exec(
            f"INSERT INTO public.connector_snapshot_runs (run_id, org_id, graph_id, connector_id, config_generation, provider, period_start, period_end, payload_hash, status, watermark_cursor_snapshot) VALUES "
            f"('{ig_w2f}', '{pg_org}', '{pg_graph}', '{pg_gap_cid}', 1, 'synthetic_feed', '2026-11-16T00:00:00Z', '2026-11-23T00:00:00Z', 'gw2f', 'running', '{{\"source_revision\":10}}'::jsonb);"
        )
        pg_gw2f = _pg_complete(ig_w2f, pg_gap_cid, "'{\"source_revision\":10}'::jsonb")
        assert pg_gw2f["committed"] is True and pg_gw2f["cursor_advanced"] is True
        assert pg_gw2f["sync_cursor"]["source_revision"] == 10

        # 6) R2 P2: Revisionless non-object cursors preserve exact JSON shape in SQL too.
        for idx, (non_obj, cur_sql) in enumerate((
            ([], "'[]'::jsonb"),
            ([1], "'[1]'::jsonb"),
            ("bar", "'\"bar\"'::jsonb"),
            (1.5, "'1.5'::jsonb"),
        )):
            pg_no_cid = str(uuid.uuid4())
            pg_no_rid = str(uuid.uuid4())
            _exec(
                f"INSERT INTO public.connectors (id, org_id, source_type, config, config_generation, logical_source_key) VALUES "
                f"('{pg_no_cid}', '{pg_org}', 'synthetic_feed_n{idx}', '{{}}'::jsonb, 1, 'synthetic_feed:{pg_org}_n{idx}');\n"
                f"INSERT INTO public.connector_snapshot_runs (run_id, org_id, graph_id, connector_id, config_generation, provider, period_start, period_end, payload_hash, status) VALUES "
                f"('{pg_no_rid}', '{pg_org}', '{pg_graph}', '{pg_no_cid}', 1, 'synthetic_feed', '2026-11-02T00:00:00Z', '2026-11-09T00:00:00Z', 'pgno-{idx}', 'running');"
            )
            pg_no = _pg_complete(pg_no_rid, pg_no_cid, cur_sql)
            assert pg_no["committed"] is True and pg_no["cursor_advanced"] is True
            assert pg_no["sync_cursor"] == non_obj and type(pg_no["sync_cursor"]) is type(non_obj)
            stored_pg_no = _query_one(
                f"SELECT sync_cursor FROM public.connectors WHERE id = '{pg_no_cid}'::uuid",
                "sync_cursor",
            )
            assert stored_pg_no == non_obj and type(stored_pg_no) is type(non_obj)

        # 6b) Same-window frontier tie: source_revision DESC beats a later completed_at.
        pg_tie_cid = str(uuid.uuid4())
        _exec(
            f"INSERT INTO public.connectors (id, org_id, source_type, config, config_generation, logical_source_key) VALUES "
            f"('{pg_tie_cid}', '{pg_org}', 'synthetic_feed_t', '{{}}'::jsonb, 1, 'synthetic_feed:{pg_org}_t');"
        )
        id_tie_hi = str(uuid.uuid4())
        id_tie_lo = str(uuid.uuid4())
        id_tie_back = str(uuid.uuid4())
        _exec(
            f"INSERT INTO public.connector_snapshot_runs (run_id, org_id, graph_id, connector_id, config_generation, provider, period_start, period_end, payload_hash, status, watermark_cursor_snapshot) VALUES "
            f"('{id_tie_hi}', '{pg_org}', '{pg_graph}', '{pg_tie_cid}', 1, 'synthetic_feed', '2026-11-02T00:00:00Z', '2026-11-30T00:00:00Z', 'th', 'running', '{{\"source_revision\":5}}'::jsonb), "
            f"('{id_tie_lo}', '{pg_org}', '{pg_graph}', '{pg_tie_cid}', 1, 'synthetic_feed', '2026-11-02T00:00:00Z', '2026-11-30T00:00:00Z', 'tl', 'running', NULL);"
        )
        pg_tie_hi = _pg_complete(id_tie_hi, pg_tie_cid, "'{\"source_revision\":5,\"last_id\":5}'::jsonb")
        assert pg_tie_hi["committed"] is True and pg_tie_hi["cursor_advanced"] is True
        pg_tie_lo = _pg_complete(id_tie_lo, pg_tie_cid, "'{\"last_id\":99}'::jsonb")
        assert pg_tie_lo["committed"] is True and pg_tie_lo["cursor_advanced"] is True
        _exec(
            f"UPDATE public.connector_snapshot_runs SET completed_at = '2026-12-21T01:00:00Z' WHERE run_id = '{id_tie_hi}'::uuid;\n"
            f"UPDATE public.connector_snapshot_runs SET completed_at = '2026-12-21T02:00:00Z' WHERE run_id = '{id_tie_lo}'::uuid;"
        )
        assert pg_tie_lo["sync_cursor"]["last_id"] == 5
        assert pg_tie_lo["sync_cursor"]["source_revision"] == 5
        _exec(
            f"INSERT INTO public.connector_snapshot_runs (run_id, org_id, graph_id, connector_id, config_generation, provider, period_start, period_end, payload_hash, status, watermark_cursor_snapshot) VALUES "
            f"('{id_tie_back}', '{pg_org}', '{pg_graph}', '{pg_tie_cid}', 1, 'synthetic_feed', '2026-10-05T00:00:00Z', '2026-11-02T00:00:00Z', 'tb', 'running', '{{\"source_revision\":6}}'::jsonb);"
        )
        pg_tie_back = _pg_complete(id_tie_back, pg_tie_cid, "'{\"source_revision\":6}'::jsonb")
        assert pg_tie_back["committed"] is True and pg_tie_back["cursor_advanced"] is True
        assert pg_tie_back["sync_cursor"]["last_id"] == 5
        assert pg_tie_back["sync_cursor"]["source_revision"] == 6

        # 7) Rollback safety: incompatible_frontier_cursor_shape must NOT advance durable source state.
        assert _query_one(
            f"SELECT COUNT(*)::int AS cnt FROM public.connector_logical_source_state "
            f"WHERE org_id = '{pg_org}' AND logical_source_key = 'synthetic_feed:{pg_org}_f' AND max_committed_revision > 0",
            "cnt",
        ) == 0

        # 8) Exclusive cross-worker lease, expiry takeover, disconnect/reconnect high-water mark, standalone lock.
        pg_ls_cid = str(uuid.uuid4())
        pg_ls_cid2 = str(uuid.uuid4())
        pg_ls_b_cid = str(uuid.uuid4())
        pg_lsk_a = f"synthetic_feed:{pg_org}:inst_a"
        pg_lsk_b = f"synthetic_feed:{pg_org}:inst_b"
        _exec(
            f"INSERT INTO public.connectors (id, org_id, source_type, config, config_generation, logical_source_key) VALUES "
            f"('{pg_ls_cid}', '{pg_org}', 'synthetic_feed_lsa', '{{}}'::jsonb, 1, '{pg_lsk_a}'), "
            f"('{pg_ls_b_cid}', '{pg_org}', 'synthetic_feed_lsb', '{{}}'::jsonb, 1, '{pg_lsk_b}');"
        )
        pga1 = _query_one(
            f"SELECT public.acquire_connector_source_lease('{pg_org}', '{pg_ls_cid}'::uuid, 1, '{pg_lsk_a}', 'pg_tok_a', 60, 0, true, false) AS res",
            "res",
        )
        assert pga1["acquired"] is True and pga1["source_revision"] == 1
        assert _query_one(
            f"SELECT public.acquire_connector_source_lease('{pg_org}', '{pg_ls_cid}'::uuid, 1, '{pg_lsk_a}', 'pg_tok_b', 60, 0, true, false) AS res",
            "res",
        )["reason"] == "sync_lease_held"
        assert _query_one(
            f"SELECT public.acquire_connector_source_lease('{pg_org}', '{pg_ls_cid}'::uuid, 1, '{pg_lsk_a}', 'pg_tok_a', 60, 0, true, true) AS res",
            "res",
        )["renewed"] is True
        _exec(
            f"UPDATE public.connector_logical_source_state SET lease_expires_at = '2020-01-01T00:00:00Z' "
            f"WHERE org_id = '{pg_org}' AND logical_source_key = '{pg_lsk_a}';"
        )
        assert _query_one(
            f"SELECT public.acquire_connector_source_lease('{pg_org}', '{pg_ls_cid}'::uuid, 1, '{pg_lsk_a}', 'pg_tok_a', 60, 0, true, true) AS res",
            "res",
        )["reason"] == "stale_sync_lease"
        pga2 = _query_one(
            f"SELECT public.acquire_connector_source_lease('{pg_org}', '{pg_ls_cid}'::uuid, 1, '{pg_lsk_a}', 'pg_tok_b', 60, 0, true, false) AS res",
            "res",
        )
        assert pga2["acquired"] is True and pga2["source_revision"] == 2
        assert _query_one(
            f"SELECT public.release_connector_source_lease('{pg_org}', '{pg_lsk_a}', 'pg_tok_a') AS res",
            "res",
        )["released"] is False
        ipg1 = str(uuid.uuid4())
        ipg2 = str(uuid.uuid4())
        _exec(
            f"INSERT INTO public.connector_snapshot_runs (run_id, org_id, graph_id, connector_id, config_generation, provider, period_start, period_end, payload_hash, status, watermark_cursor_snapshot) VALUES "
            f"('{ipg1}', '{pg_org}', '{pg_graph}', '{pg_ls_cid}', 1, 'synthetic_feed', '2026-11-02T00:00:00Z', '2026-11-09T00:00:00Z', 'pgls1', 'running', '{{\"source_revision\":1}}'::jsonb), "
            f"('{ipg2}', '{pg_org}', '{pg_graph}', '{pg_ls_cid}', 1, 'synthetic_feed', '2026-11-02T00:00:00Z', '2026-11-09T00:00:00Z', 'pgls2', 'running', '{{\"source_revision\":2}}'::jsonb);"
        )
        assert _pg_complete(ipg1, pg_ls_cid, "'{\"source_revision\":1}'::jsonb")["reason"] == "stale_sync_lease"
        assert _pg_complete(ipg2, pg_ls_cid, "'{\"source_revision\":2}'::jsonb")["committed"] is True
        assert _pg_complete(ipg1, pg_ls_cid, "'{\"source_revision\":1}'::jsonb")["reason"] == "stale_source_revision"
        # Disconnect cascades connector_snapshot_runs; reconnect same key gets rev 3 & rejects rev 2.
        _exec(
            f"DELETE FROM public.connectors WHERE id = '{pg_ls_cid}'::uuid AND org_id = '{pg_org}';\n"
            f"INSERT INTO public.connectors (id, org_id, source_type, config, config_generation, logical_source_key) "
            f"VALUES ('{pg_ls_cid2}', '{pg_org}', 'synthetic_feed_lsa', '{{}}'::jsonb, 1, '{pg_lsk_a}');"
        )
        pga3 = _query_one(
            f"SELECT public.acquire_connector_source_lease('{pg_org}', '{pg_ls_cid2}'::uuid, 1, '{pg_lsk_a}', 'pg_tok_c', 60, 0, true, false) AS res",
            "res",
        )
        assert pga3["acquired"] is True and pga3["source_revision"] == 3
        ipg_st = str(uuid.uuid4())
        _exec(
            f"INSERT INTO public.connector_snapshot_runs (run_id, org_id, graph_id, connector_id, config_generation, provider, period_start, period_end, payload_hash, status, watermark_cursor_snapshot) "
            f"VALUES ('{ipg_st}', '{pg_org}', '{pg_graph}', '{pg_ls_cid2}', 1, 'synthetic_feed', '2026-11-02T00:00:00Z', '2026-11-09T00:00:00Z', 'pglsst', 'running', '{{\"source_revision\":2}}'::jsonb);"
        )
        assert _pg_complete(ipg_st, pg_ls_cid2, "'{\"source_revision\":2}'::jsonb")["reason"] == "stale_source_revision"
        assert _query_one(
            f"SELECT public.release_connector_source_lease('{pg_org}', '{pg_lsk_a}', 'pg_tok_c') AS res",
            "res",
        )["released"] is True
        pg_lock = _query_one(
            f"SELECT public.acquire_connector_source_lease('{pg_org}', '{pg_ls_cid2}'::uuid, 1, '{pg_lsk_a}', 'pg_tok_lock', 60, 0, false, false) AS res",
            "res",
        )
        assert pg_lock["acquired"] is True and pg_lock["source_revision"] is None and pg_lock["max_allocated_revision"] == 3
        ipg_lock = str(uuid.uuid4())
        _exec(
            f"INSERT INTO public.connector_snapshot_runs (run_id, org_id, graph_id, connector_id, config_generation, provider, period_start, period_end, payload_hash, status, watermark_cursor_snapshot) "
            f"VALUES ('{ipg_lock}', '{pg_org}', '{pg_graph}', '{pg_ls_cid2}', 1, 'synthetic_feed', '2026-11-09T00:00:00Z', '2026-11-16T00:00:00Z', 'pglock', 'running', '{{\"source_revision\":4}}'::jsonb);"
        )
        assert _pg_complete(ipg_lock, pg_ls_cid2, "'{\"source_revision\":4}'::jsonb")["reason"] == "stale_sync_lease"
        assert _query_one(
            f"SELECT public.release_connector_source_lease('{pg_org}', '{pg_lsk_a}', 'pg_tok_lock') AS res",
            "res",
        )["released"] is True
        pga4 = _query_one(
            f"SELECT public.acquire_connector_source_lease('{pg_org}', '{pg_ls_cid2}'::uuid, 1, '{pg_lsk_a}', 'pg_tok_d', 60, 0, true, false) AS res",
            "res",
        )
        assert pga4["acquired"] is True and pga4["source_revision"] == 4
        ipg_norev = str(uuid.uuid4())
        _exec(
            f"INSERT INTO public.connector_snapshot_runs (run_id, org_id, graph_id, connector_id, config_generation, provider, period_start, period_end, payload_hash, status, watermark_cursor_snapshot) "
            f"VALUES ('{ipg_norev}', '{pg_org}', '{pg_graph}', '{pg_ls_cid2}', 1, 'synthetic_feed', '2026-11-16T00:00:00Z', '2026-11-23T00:00:00Z', 'pgnorev', 'running', '{{\"page\":1}}'::jsonb);"
        )
        assert _pg_complete(ipg_norev, pg_ls_cid2, "'{\"page\":1}'::jsonb")["reason"] == "stale_sync_lease"
        assert _pg_complete(ipg_norev, pg_ls_cid2, "'{\"source_revision\":4}'::jsonb")["committed"] is True
        assert _query_one(
            f"SELECT public.release_connector_source_lease('{pg_org}', '{pg_lsk_a}', 'pg_tok_d') AS res",
            "res",
        )["released"] is False
        pg_b1 = _query_one(
            f"SELECT public.acquire_connector_source_lease('{pg_org}', '{pg_ls_b_cid}'::uuid, 1, '{pg_lsk_b}', 'pg_tok_inst_b', 60, 0, true, false) AS res",
            "res",
        )
        assert pg_b1["acquired"] is True and pg_b1["source_revision"] == 1

        # Behavioral ACL guard: only service_role may execute the RPCs or touch connector_logical_source_state.
        for fn_sig in (
            "public.complete_connector_snapshot_run(uuid,text,uuid,integer,jsonb)",
            "public.acquire_connector_source_lease(text,uuid,integer,text,text,integer,bigint,boolean,boolean)",
            "public.release_connector_source_lease(text,text,text)",
        ):
            acl = _query_one(
                f"SELECT jsonb_build_object("
                f"'pub', has_function_privilege('public', '{fn_sig}', 'EXECUTE'), "
                f"'anon', has_function_privilege('anon', '{fn_sig}', 'EXECUTE'), "
                f"'auth', has_function_privilege('authenticated', '{fn_sig}', 'EXECUTE'), "
                f"'svc', has_function_privilege('service_role', '{fn_sig}', 'EXECUTE')"
                f") AS acl",
                "acl",
            )
            assert (acl["pub"], acl["anon"], acl["auth"], acl["svc"]) == (False, False, False, True), fn_sig
        tbl_acl = _query_one(
            "SELECT jsonb_build_object("
            "'pub', has_table_privilege('public', 'public.connector_logical_source_state', 'SELECT'), "
            "'anon', has_table_privilege('anon', 'public.connector_logical_source_state', 'SELECT'), "
            "'auth', has_table_privilege('authenticated', 'public.connector_logical_source_state', 'SELECT'), "
            "'svc', has_table_privilege('service_role', 'public.connector_logical_source_state', 'SELECT')"
            ") AS acl",
            "acl",
        )
        assert (tbl_acl["pub"], tbl_acl["anon"], tbl_acl["auth"], tbl_acl["svc"]) == (False, False, False, True)

        # 9) R3 lease-fencing, canonical LSK, relabel refusal, untrimmed token, and clock_timestamp() expiry.
        assert _query_one(
            f"SELECT public.acquire_connector_source_lease('{pg_org}', '{pg_ls_cid2}'::uuid, 1, '{pg_lsk_b}', 'pg_bad_lsk', 60, 0, true, false) AS res",
            "res",
        )["reason"] == "logical_source_key_mismatch"
        pg_ws = _query_one(
            f"SELECT public.acquire_connector_source_lease('{pg_org}', '{pg_ls_cid2}'::uuid, 1, '{pg_lsk_a}', ' a ', 60, 0, false, false) AS res",
            "res",
        )
        assert pg_ws["acquired"] is True
        assert _query_one(
            f"SELECT public.release_connector_source_lease('{pg_org}', '{pg_lsk_a}', 'a') AS res",
            "res",
        )["released"] is False
        ipg_lock_num = str(uuid.uuid4())
        _exec(
            f"INSERT INTO public.connector_snapshot_runs (run_id, org_id, graph_id, connector_id, config_generation, provider, period_start, period_end, payload_hash, status, watermark_cursor_snapshot) "
            f"VALUES ('{ipg_lock_num}', '{pg_org}', '{pg_graph}', '{pg_ls_cid2}', 1, 'synthetic_feed', '2026-11-02T00:00:00Z', '2026-11-09T00:00:00Z', 'pgln', 'running', '{{\"source_revision\":5}}'::jsonb);"
        )
        assert _pg_complete(ipg_lock_num, pg_ls_cid2, "'{\"source_revision\":5}'::jsonb")["reason"] == "stale_sync_lease"
        assert _query_one(
            f"SELECT public.release_connector_source_lease('{pg_org}', '{pg_lsk_a}', ' a ') AS res",
            "res",
        )["released"] is True
        pg_n5 = _query_one(
            f"SELECT public.acquire_connector_source_lease('{pg_org}', '{pg_ls_cid2}'::uuid, 1, '{pg_lsk_a}', 'pg_tok_5', 60, 0, true, false) AS res",
            "res",
        )
        assert pg_n5["acquired"] is True and pg_n5["source_revision"] == 5
        ipg_revless = str(uuid.uuid4())
        _exec(
            f"INSERT INTO public.connector_snapshot_runs (run_id, org_id, graph_id, connector_id, config_generation, provider, period_start, period_end, payload_hash, status) "
            f"VALUES ('{ipg_revless}', '{pg_org}', '{pg_graph}', '{pg_ls_cid2}', 1, 'synthetic_feed', '2026-11-09T00:00:00Z', '2026-11-16T00:00:00Z', 'pgrul', 'running');"
        )
        assert _pg_complete(ipg_revless, pg_ls_cid2, "'{\"page\":1}'::jsonb")["reason"] == "stale_sync_lease"
        assert _pg_complete(ipg_lock_num, pg_ls_cid2, "'{\"source_revision\":6}'::jsonb")["reason"] == "source_revision_mismatch"
        assert _query_one(
            f"SELECT public.release_connector_source_lease('{pg_org}', '{pg_lsk_a}', 'pg_tok_5') AS res",
            "res",
        )["released"] is True
        # 10) Real-SQL malformed source_revision (cursor and run snapshot) + lease identity bindings.
        pg_bad_cid = str(uuid.uuid4())
        pg_bad_lsk = f"synthetic_feed:{pg_org}:badrev"
        _exec(
            f"INSERT INTO public.connectors (id, org_id, source_type, config, config_generation, logical_source_key) VALUES "
            f"('{pg_bad_cid}', '{pg_org}', 'synthetic_feed_bad', '{{}}'::jsonb, 1, '{pg_bad_lsk}');"
        )
        for bad_rev_sql, bad_hash in (
            ("'{\"source_revision\":0}'::jsonb", "pgr0"),
            ("'{\"source_revision\":-1}'::jsonb", "pgrn"),
            ("'{\"source_revision\":\"bad\"}'::jsonb", "pgrbad"),
            ("'{\"source_revision\":1.5}'::jsonb", "pgrfloat"),
            ("'{\"source_revision\":true}'::jsonb", "pgrbool"),
        ):
            bad_id = str(uuid.uuid4())
            _exec(
                f"INSERT INTO public.connector_snapshot_runs (run_id, org_id, graph_id, connector_id, config_generation, provider, period_start, period_end, payload_hash, status) "
                f"VALUES ('{bad_id}', '{pg_org}', '{pg_graph}', '{pg_bad_cid}', 1, 'synthetic_feed', '2026-11-02T00:00:00Z', '2026-11-09T00:00:00Z', '{bad_hash}', 'running');"
            )
            bad_res = _pg_complete(bad_id, pg_bad_cid, bad_rev_sql)
            assert bad_res["committed"] is False and bad_res["reason"] == "invalid_source_revision"
            assert _query_one(
                f"SELECT status FROM public.connector_snapshot_runs WHERE run_id = '{bad_id}'::uuid",
                "status",
            ) == "running"
        bad_wm_id = str(uuid.uuid4())
        _exec(
            f"INSERT INTO public.connector_snapshot_runs (run_id, org_id, graph_id, connector_id, config_generation, provider, period_start, period_end, payload_hash, status, watermark_cursor_snapshot) "
            f"VALUES ('{bad_wm_id}', '{pg_org}', '{pg_graph}', '{pg_bad_cid}', 1, 'synthetic_feed', '2026-11-09T00:00:00Z', '2026-11-16T00:00:00Z', 'pgrwm', 'running', '{{\"source_revision\":0}}'::jsonb);"
        )
        bad_wm_res = _pg_complete(bad_wm_id, pg_bad_cid, "NULL")
        assert bad_wm_res["committed"] is False and bad_wm_res["reason"] == "invalid_source_revision"
        # Lease identity bindings: another connector sharing the logical_source_key and a bumped
        # config_generation cannot consume the live lease holder's allocated revision.
        pg_ident_lsk = f"synthetic_feed:{pg_org}:ident"
        pg_ident_a = str(uuid.uuid4())
        pg_ident_b = str(uuid.uuid4())
        _exec(
            f"INSERT INTO public.connectors (id, org_id, source_type, config, config_generation, logical_source_key) VALUES "
            f"('{pg_ident_a}', '{pg_org}', 'synthetic_feed_ia', '{{}}'::jsonb, 1, '{pg_ident_lsk}'), "
            f"('{pg_ident_b}', '{pg_org}', 'synthetic_feed_ib', '{{}}'::jsonb, 1, '{pg_ident_lsk}');"
        )
        pg_ident_lease = _query_one(
            f"SELECT public.acquire_connector_source_lease('{pg_org}', '{pg_ident_a}'::uuid, 1, '{pg_ident_lsk}', 'pg_tok_ident', 60, 0, true, false) AS res",
            "res",
        )
        assert pg_ident_lease["acquired"] is True and pg_ident_lease["source_revision"] == 1
        ipg_ident_b = str(uuid.uuid4())
        _exec(
            f"INSERT INTO public.connector_snapshot_runs (run_id, org_id, graph_id, connector_id, config_generation, provider, period_start, period_end, payload_hash, status, watermark_cursor_snapshot) "
            f"VALUES ('{ipg_ident_b}', '{pg_org}', '{pg_graph}', '{pg_ident_b}', 1, 'synthetic_feed', '2026-11-02T00:00:00Z', '2026-11-09T00:00:00Z', 'pgidentb', 'running', '{{\"source_revision\":1}}'::jsonb);"
        )
        assert _pg_complete(ipg_ident_b, pg_ident_b, "'{\"source_revision\":1}'::jsonb")["reason"] == "stale_sync_lease"
        _exec(f"UPDATE public.connectors SET config_generation = 2 WHERE id = '{pg_ident_a}'::uuid;")
        ipg_ident_gen2 = str(uuid.uuid4())
        _exec(
            f"INSERT INTO public.connector_snapshot_runs (run_id, org_id, graph_id, connector_id, config_generation, provider, period_start, period_end, payload_hash, status, watermark_cursor_snapshot) "
            f"VALUES ('{ipg_ident_gen2}', '{pg_org}', '{pg_graph}', '{pg_ident_a}', 2, 'synthetic_feed', '2026-11-02T00:00:00Z', '2026-11-09T00:00:00Z', 'pgidentg', 'running', '{{\"source_revision\":1}}'::jsonb);"
        )
        pg_ident_gen2_res = _query_one(
            f"SELECT public.complete_connector_snapshot_run('{ipg_ident_gen2}'::uuid, '{pg_org}', '{pg_ident_a}'::uuid, 2, '{{\"source_revision\":1}}'::jsonb) AS res",
            "res",
        )
        assert pg_ident_gen2_res["committed"] is False and pg_ident_gen2_res["reason"] == "stale_sync_lease"
        assert _query_one(
            f"SELECT public.release_connector_source_lease('{pg_org}', '{pg_ident_lsk}', 'pg_tok_ident') AS res",
            "res",
        )["released"] is True
        # 11) R5 runtime floor healing (deleted state row + sibling connector + cross-generation).
        pg_r5_lsk = f"synthetic_feed:{pg_org}:r5_heal"
        pg_r5_a = str(uuid.uuid4())
        pg_r5_b = str(uuid.uuid4())
        _exec(
            f"INSERT INTO public.connectors (id, org_id, source_type, config, config_generation, logical_source_key, sync_cursor) VALUES "
            f"('{pg_r5_a}', '{pg_org}', 'synthetic_feed_r5a', '{{}}'::jsonb, 1, '{pg_r5_lsk}', '{{\"source_revision\":41}}'::jsonb), "
            f"('{pg_r5_b}', '{pg_org}', 'synthetic_feed_r5b', '{{}}'::jsonb, 1, '{pg_r5_lsk}', NULL);"
        )
        _exec(
            f"DELETE FROM public.connector_logical_source_state WHERE org_id = '{pg_org}' AND logical_source_key = '{pg_r5_lsk}';"
        )
        id_r5_rl = str(uuid.uuid4())
        _exec(
            f"INSERT INTO public.connector_snapshot_runs (run_id, org_id, graph_id, connector_id, config_generation, provider, period_start, period_end, payload_hash, status) "
            f"VALUES ('{id_r5_rl}', '{pg_org}', '{pg_graph}', '{pg_r5_a}', 1, 'synthetic_feed', '2026-11-02T00:00:00Z', '2026-11-09T00:00:00Z', 'r5rlpg', 'running');"
        )
        assert _pg_complete(id_r5_rl, pg_r5_a, "'{\"page\":1}'::jsonb")["committed"] is True
        assert _query_one(
            f"SELECT jsonb_build_object('c', max_committed_revision, 'a', max_allocated_revision) AS st "
            f"FROM public.connector_logical_source_state WHERE org_id = '{pg_org}' AND logical_source_key = '{pg_r5_lsk}'",
            "st",
        ) == {"c": 41, "a": 41}
        id_r5_b1 = str(uuid.uuid4())
        _exec(
            f"INSERT INTO public.connector_snapshot_runs (run_id, org_id, graph_id, connector_id, config_generation, provider, period_start, period_end, payload_hash, status) "
            f"VALUES ('{id_r5_b1}', '{pg_org}', '{pg_graph}', '{pg_r5_b}', 1, 'synthetic_feed', '2026-11-02T00:00:00Z', '2026-11-09T00:00:00Z', 'r5b1pg', 'running');"
        )
        r5_b1_res = _pg_complete(id_r5_b1, pg_r5_b, "'{\"source_revision\":1}'::jsonb")
        assert r5_b1_res["committed"] is False and r5_b1_res["reason"] == "stale_source_revision"
        pg_r5_lease = _query_one(
            f"SELECT public.acquire_connector_source_lease('{pg_org}', '{pg_r5_b}'::uuid, 1, '{pg_r5_lsk}', 'pg_r5_tok', 60, 0, true, false) AS res",
            "res",
        )
        assert pg_r5_lease["acquired"] is True and pg_r5_lease["source_revision"] == 42
        assert _query_one(
            f"SELECT public.release_connector_source_lease('{pg_org}', '{pg_r5_lsk}', 'pg_r5_tok') AS res",
            "res",
        )["released"] is True
        # Cross-generation: gen=1 committed rev 55 blocks rev 1..55 on gen=2 even with NULL cursor and absent state row.
        pg_r5_g_lsk = f"synthetic_feed:{pg_org}:r5_xgen"
        pg_r5_g = str(uuid.uuid4())
        id_r5_g1 = str(uuid.uuid4())
        id_r5_g2_bad = str(uuid.uuid4())
        _exec(
            f"INSERT INTO public.connectors (id, org_id, source_type, config, config_generation, logical_source_key, sync_cursor) "
            f"VALUES ('{pg_r5_g}', '{pg_org}', 'synthetic_feed_r5g', '{{}}'::jsonb, 2, '{pg_r5_g_lsk}', NULL);\n"
            f"INSERT INTO public.connector_snapshot_runs (run_id, org_id, graph_id, connector_id, config_generation, provider, period_start, period_end, payload_hash, status, logical_source_key, watermark_cursor_snapshot) VALUES "
            f"('{id_r5_g1}', '{pg_org}', '{pg_graph}', '{pg_r5_g}', 1, 'synthetic_feed', '2026-11-02T00:00:00Z', '2026-11-09T00:00:00Z', 'r5xg1', 'committed', '{pg_r5_g_lsk}', '{{\"source_revision\":55}}'::jsonb), "
            f"('{id_r5_g2_bad}', '{pg_org}', '{pg_graph}', '{pg_r5_g}', 2, 'synthetic_feed', '2026-11-09T00:00:00Z', '2026-11-16T00:00:00Z', 'r5xg2', 'running', '{pg_r5_g_lsk}', NULL);"
        )
        r5_g2_res = _query_one(
            f"SELECT public.complete_connector_snapshot_run('{id_r5_g2_bad}'::uuid, '{pg_org}', '{pg_r5_g}'::uuid, 2, '{{\"source_revision\":55}}'::jsonb) AS res",
            "res",
        )
        assert r5_g2_res["committed"] is False and r5_g2_res["reason"] == "stale_source_revision"
        assert r5_g2_res["actual_source_revision"] == 55
        # Same-transaction 1s lease expiry must see clock_timestamp(), not frozen now().
        tx_cur = pg_conn.cursor()
        tx_cur.execute("BEGIN")
        try:
            tx_cur.execute(
                f"SELECT public.acquire_connector_source_lease('{pg_org}', '{pg_ls_cid2}'::uuid, 1, '{pg_lsk_a}', 'pg_tok_ttl', 1, 0, false, false) AS res"
            )
            r_tx1 = tx_cur.fetchone()
            assert r_tx1 is not None and (r_tx1["res"] if isinstance(r_tx1, dict) else r_tx1[0])["acquired"] is True
            tx_cur.execute("SELECT pg_sleep(1.1) AS s")
            tx_cur.fetchone()
            tx_cur.execute(
                f"SELECT public.acquire_connector_source_lease('{pg_org}', '{pg_ls_cid2}'::uuid, 1, '{pg_lsk_a}', 'pg_tok_ttl', 60, 0, false, true) AS res"
            )
            r_tx2 = tx_cur.fetchone()
            res_tx2 = r_tx2["res"] if isinstance(r_tx2, dict) else r_tx2[0]
            assert res_tx2["acquired"] is False and res_tx2["reason"] == "stale_sync_lease"
        finally:
            if is_psycopg:
                pg_conn.commit()
            else:
                pg_conn.exec_raw("COMMIT;")
    finally:
        pg_conn.close()

    # 12) True pre-migration -> post-migration upgrade path (PGlite) proving backfill & idempotency.
    pglite_pkg = REPO_ROOT / "supabase" / "tests" / "pglite" / "node_modules" / "@electric-sql" / "pglite"
    if pglite_pkg.exists() or not os.environ.get("TORTOISE_RECORD_DSN"):
        mig_name_1 = "20261224020000_complete_snapshot_run_monotonic_revision.sql"
        mig_name_2 = "20261225010000_analytic_fence_hardening.sql"
        mig_sql_1 = (REPO_ROOT / "supabase" / "migrations" / mig_name_1).read_text(encoding="utf-8")
        mig_sql_2 = (REPO_ROOT / "supabase" / "migrations" / mig_name_2).read_text(encoding="utf-8")
        upg_conn = _PGliteRecordConnection(stop_before_migration=mig_name_1)
        try:
            def _uexec(sql_stmt: str) -> None:
                upg_conn.exec_raw(sql_stmt)

            def _uq(sql_stmt: str, col: str):
                cur = upg_conn.cursor()
                cur.execute(sql_stmt)
                row = cur.fetchone()
                assert row is not None
                return row[col] if isinstance(row, dict) else row[0]

            assert _uq("SELECT to_regclass('public.connector_logical_source_state') AS t", "t") is None
            u_org = "org_upg"
            u_graph = "g_upg"
            _uexec(
                f"INSERT INTO public.organizations (id, name, graph_name) VALUES ('{u_org}', '{u_org}', 'org_{u_org}');\n"
                f"INSERT INTO public.graphs (id, org_id, name, namespace) VALUES ('{u_graph}', '{u_org}', '{u_graph}', 'org_{u_org}_{u_graph}');"
            )
            # R6 Code Review P1 #4 (migration.sql:62-67): pre-migration
            # connector_snapshot_runs lacks logical_source_key, so older-generation
            # runs (r.config_generation < c.config_generation) must NOT be
            # misattributed on upgrade, while same-generation cursor-cleared runs
            # still backfill.
            u_c1 = str(uuid.uuid4())
            u_c_nullcur = str(uuid.uuid4())
            u_c_rot = str(uuid.uuid4())
            u_c_empty = str(uuid.uuid4())
            u_c_bad = str(uuid.uuid4())
            _uexec(
                f"INSERT INTO public.connectors (id, org_id, source_type, config, config_generation, logical_source_key, sync_cursor) VALUES "
                f"('{u_c1}', '{u_org}', 'synthetic_feed', '{{}}'::jsonb, 1, 'synthetic_feed:upg_acct', NULL), "
                f"('{u_c_nullcur}', '{u_org}', 'synthetic_feed_nullcur', '{{}}'::jsonb, 2, 'synthetic_feed:upg_nullcur', NULL), "
                f"('{u_c_rot}', '{u_org}', 'synthetic_feed_rot', '{{}}'::jsonb, 2, 'synthetic_feed:upg_rot', NULL), "
                f"('{u_c_empty}', '{u_org}', 'synthetic_feed_empty', '{{}}'::jsonb, 1, '', '{{\"source_revision\":19}}'::jsonb), "
                f"('{u_c_bad}', '{u_org}', 'synthetic_feed_bad', '{{}}'::jsonb, 1, 'synthetic_feed:upg_bad', '{{\"source_revision\":\"bad\"}}'::jsonb);"
            )
            u_r41 = str(uuid.uuid4())
            u_rgap = str(uuid.uuid4())
            u_r48 = str(uuid.uuid4())
            u_r55_samegen = str(uuid.uuid4())
            u_r55 = str(uuid.uuid4())
            u_rbad = str(uuid.uuid4())
            _uexec(
                f"INSERT INTO public.connector_snapshot_runs (run_id, org_id, graph_id, connector_id, config_generation, provider, period_start, period_end, payload_hash, status, watermark_cursor_snapshot) VALUES "
                f"('{u_r41}', '{u_org}', '{u_graph}', '{u_c1}', 1, 'synthetic_feed', '2026-11-02T00:00:00Z', '2026-11-09T00:00:00Z', 'u41', 'running', '{{\"source_revision\":41}}'::jsonb), "
                f"('{u_rgap}', '{u_org}', '{u_graph}', '{u_c1}', 1, 'synthetic_feed', '2026-11-16T00:00:00Z', '2026-11-23T00:00:00Z', 'ugap', 'failed', NULL), "
                f"('{u_r48}', '{u_org}', '{u_graph}', '{u_c1}', 1, 'synthetic_feed', '2026-11-23T00:00:00Z', '2026-11-30T00:00:00Z', 'u48', 'running', '{{\"source_revision\":48}}'::jsonb), "
                f"('{u_r55_samegen}', '{u_org}', '{u_graph}', '{u_c_nullcur}', 2, 'synthetic_feed_nullcur', '2026-11-02T00:00:00Z', '2026-11-09T00:00:00Z', 'u55sg', 'committed', '{{\"source_revision\":55}}'::jsonb), "
                f"('{u_r55}', '{u_org}', '{u_graph}', '{u_c_rot}', 1, 'synthetic_feed_rot', '2026-11-02T00:00:00Z', '2026-11-09T00:00:00Z', 'u55', 'committed', '{{\"source_revision\":55}}'::jsonb), "
                f"('{u_rbad}', '{u_org}', '{u_graph}', '{u_c_bad}', 1, 'synthetic_feed_bad', '2026-11-02T00:00:00Z', '2026-11-09T00:00:00Z', 'ubad', 'committed', '{{\"source_revision\":1.5}}'::jsonb);"
            )
            assert _uq(
                f"SELECT public.complete_connector_snapshot_run('{u_r41}'::uuid, '{u_org}', '{u_c1}'::uuid, 1, '{{\"source_revision\":41}}'::jsonb) AS res",
                "res",
            )["committed"] is True
            assert _uq(
                f"SELECT public.complete_connector_snapshot_run('{u_r48}'::uuid, '{u_org}', '{u_c1}'::uuid, 1, '{{\"source_revision\":48}}'::jsonb) AS res",
                "res",
            )["reason"] == "earlier_incomplete_run"
            # Apply base migration (#17288) then forward hardening migration TWICE (upgrade + idempotency).
            _uexec(mig_sql_1)
            _uexec(mig_sql_2)
            _uexec(mig_sql_2)
            # Assert immediate seeded rows BEFORE any new RPC call.
            for key_name, expected in (
                ("synthetic_feed:upg_acct", {"c": 48, "a": 48}),
                ("synthetic_feed:upg_nullcur", {"c": 55, "a": 55}),
                (f"synthetic_feed_empty:{u_c_empty}", {"c": 19, "a": 19}),
            ):
                assert _uq(
                    f"SELECT jsonb_build_object('c', max_committed_revision, 'a', max_allocated_revision) AS st "
                    f"FROM public.connector_logical_source_state WHERE org_id = '{u_org}' AND logical_source_key = '{key_name}'",
                    "st",
                ) == expected
            # Older-generation pre-migration run u_r55 is NOT misattributed to gen-2 u_c_rot.
            assert _uq(
                f"SELECT logical_source_key AS k FROM public.connector_snapshot_runs WHERE run_id = '{u_r55}'::uuid",
                "k",
            ) is None
            assert _uq(
                f"SELECT COUNT(*)::int AS cnt FROM public.connector_logical_source_state "
                f"WHERE org_id = '{u_org}' AND logical_source_key = 'synthetic_feed:upg_rot'",
                "cnt",
            ) == 0
            u_rot_l = _uq(
                f"SELECT public.acquire_connector_source_lease('{u_org}', '{u_c_rot}'::uuid, 2, 'synthetic_feed:upg_rot', 'u_tok_rot1', 60, 0, true, false) AS res",
                "res",
            )
            assert u_rot_l["acquired"] is True and u_rot_l["source_revision"] == 1
            u_rot_r1 = str(uuid.uuid4())
            _uexec(
                f"INSERT INTO public.connector_snapshot_runs (run_id, org_id, graph_id, connector_id, config_generation, provider, period_start, period_end, payload_hash, status, watermark_cursor_snapshot) "
                f"VALUES ('{u_rot_r1}', '{u_org}', '{u_graph}', '{u_c_rot}', 2, 'synthetic_feed_rot', '2026-11-09T00:00:00Z', '2026-11-16T00:00:00Z', 'urot1', 'running', '{{\"source_revision\":1}}'::jsonb);"
            )
            assert _uq(
                f"SELECT public.complete_connector_snapshot_run('{u_rot_r1}'::uuid, '{u_org}', '{u_c_rot}'::uuid, 2, '{{\"source_revision\":1}}'::jsonb) AS res",
                "res",
            )["committed"] is True
            assert _uq(
                f"SELECT COUNT(*)::int AS cnt FROM public.connector_logical_source_state "
                f"WHERE org_id = '{u_org}' AND logical_source_key = 'synthetic_feed:upg_bad'",
                "cnt",
            ) == 0
            # Revisionless completion on c1 keeps cursor 41 AND keeps state at 48.
            u_rl = str(uuid.uuid4())
            _uexec(
                f"INSERT INTO public.connector_snapshot_runs (run_id, org_id, graph_id, connector_id, config_generation, provider, period_start, period_end, payload_hash, status) "
                f"VALUES ('{u_rl}', '{u_org}', '{u_graph}', '{u_c1}', 1, 'synthetic_feed', '2026-11-09T00:00:00Z', '2026-11-16T00:00:00Z', 'url', 'running');"
            )
            u_rl_res = _uq(
                f"SELECT public.complete_connector_snapshot_run('{u_rl}'::uuid, '{u_org}', '{u_c1}'::uuid, 1, '{{\"page\":2}}'::jsonb) AS res",
                "res",
            )
            assert u_rl_res["committed"] is True and u_rl_res["sync_cursor"] == {"page": 2, "source_revision": 41}
            assert _uq(
                f"SELECT max_committed_revision::int AS mc FROM public.connector_logical_source_state "
                f"WHERE org_id = '{u_org}' AND logical_source_key = 'synthetic_feed:upg_acct'",
                "mc",
            ) == 48
            # Sibling connector c2 sharing synthetic_feed:upg_acct cannot commit rev 1 and allocates 49.
            u_c2 = str(uuid.uuid4())
            u_c2_r1 = str(uuid.uuid4())
            _uexec(
                f"INSERT INTO public.connectors (id, org_id, source_type, config, config_generation, logical_source_key) "
                f"VALUES ('{u_c2}', '{u_org}', 'synthetic_feed_sib', '{{}}'::jsonb, 1, 'synthetic_feed:upg_acct');\n"
                f"INSERT INTO public.connector_snapshot_runs (run_id, org_id, graph_id, connector_id, config_generation, provider, period_start, period_end, payload_hash, status) "
                f"VALUES ('{u_c2_r1}', '{u_org}', '{u_graph}', '{u_c2}', 1, 'synthetic_feed', '2026-11-02T00:00:00Z', '2026-11-09T00:00:00Z', 'uc2r1', 'running');"
            )
            u_c2_bad = _uq(
                f"SELECT public.complete_connector_snapshot_run('{u_c2_r1}'::uuid, '{u_org}', '{u_c2}'::uuid, 1, '{{\"source_revision\":1}}'::jsonb) AS res",
                "res",
            )
            assert u_c2_bad["committed"] is False and u_c2_bad["reason"] == "stale_source_revision"
            assert u_c2_bad["actual_source_revision"] == 48
            u_c2_l = _uq(
                f"SELECT public.acquire_connector_source_lease('{u_org}', '{u_c2}'::uuid, 1, 'synthetic_feed:upg_acct', 'u_tok_49', 60, 0, true, false) AS res",
                "res",
            )
            assert u_c2_l["acquired"] is True and u_c2_l["source_revision"] == 49
            assert _uq(
                f"SELECT public.release_connector_source_lease('{u_org}', 'synthetic_feed:upg_acct', 'u_tok_49') AS res",
                "res",
            )["released"] is True
            # Disconnect c1 & c2, reconnect c3 -> allocates 50 and rejects rev 1 & 48.
            u_c3 = str(uuid.uuid4())
            _uexec(
                f"DELETE FROM public.connectors WHERE id IN ('{u_c1}'::uuid, '{u_c2}'::uuid) AND org_id = '{u_org}';\n"
                f"INSERT INTO public.connectors (id, org_id, source_type, config, config_generation, logical_source_key) "
                f"VALUES ('{u_c3}', '{u_org}', 'synthetic_feed', '{{}}'::jsonb, 1, 'synthetic_feed:upg_acct');"
            )
            u_c3_l = _uq(
                f"SELECT public.acquire_connector_source_lease('{u_org}', '{u_c3}'::uuid, 1, 'synthetic_feed:upg_acct', 'u_tok_50', 60, 0, true, false) AS res",
                "res",
            )
            assert u_c3_l["acquired"] is True and u_c3_l["source_revision"] == 50
            # Give u_c3 a qualifying cursor so re-running mig_sql_2 executes ON CONFLICT DO UPDATE
            # on the leased row; all 5 lease fields must stay intact and competing leases stay refused.
            _uexec(
                f"UPDATE public.connectors SET sync_cursor = '{{\"source_revision\":48}}'::jsonb "
                f"WHERE id = '{u_c3}'::uuid AND org_id = '{u_org}';"
            )
            lease_before = _uq(
                f"SELECT jsonb_build_object("
                f"'tok', active_lease_token, 'rev', active_lease_rev, "
                f"'cid', active_lease_connector_id::text, 'gen', active_lease_generation, "
                f"'exp', lease_expires_at::text) AS ls "
                f"FROM public.connector_logical_source_state WHERE org_id = '{u_org}' AND logical_source_key = 'synthetic_feed:upg_acct'",
                "ls",
            )
            _uexec(mig_sql_2)
            lease_after = _uq(
                f"SELECT jsonb_build_object("
                f"'tok', active_lease_token, 'rev', active_lease_rev, "
                f"'cid', active_lease_connector_id::text, 'gen', active_lease_generation, "
                f"'exp', lease_expires_at::text) AS ls "
                f"FROM public.connector_logical_source_state WHERE org_id = '{u_org}' AND logical_source_key = 'synthetic_feed:upg_acct'",
                "ls",
            )
            assert lease_after == lease_before
            assert lease_after["tok"] == "u_tok_50" and lease_after["rev"] == 50
            assert _uq(
                f"SELECT (lease_expires_at IS NOT NULL AND lease_expires_at > now()) AS live "
                f"FROM public.connector_logical_source_state WHERE org_id = '{u_org}' AND logical_source_key = 'synthetic_feed:upg_acct'",
                "live",
            ) is True
            compete_l = _uq(
                f"SELECT public.acquire_connector_source_lease('{u_org}', '{u_c3}'::uuid, 1, 'synthetic_feed:upg_acct', 'u_tok_compete', 60, 0, true, false) AS res",
                "res",
            )
            assert compete_l["acquired"] is False and compete_l["reason"] == "sync_lease_held"
            # P2 #5 (trigger generation match): inserting an untagged historical gen-1 run onto gen-2 u_c_rot
            # must NOT stamp logical_source_key='synthetic_feed:upg_rot' or raise u_c_rot's revision floor to 56.
            u_hist_r55 = str(uuid.uuid4())
            _uexec(
                f"INSERT INTO public.connector_snapshot_runs (run_id, org_id, graph_id, connector_id, config_generation, provider, period_start, period_end, payload_hash, status, watermark_cursor_snapshot) "
                f"VALUES ('{u_hist_r55}', '{u_org}', '{u_graph}', '{u_c_rot}', 1, 'synthetic_feed_rot', '2026-10-05T00:00:00Z', '2026-10-12T00:00:00Z', 'uhist55', 'committed', '{{\"source_revision\":55}}'::jsonb);"
            )
            assert _uq(
                f"SELECT logical_source_key AS k FROM public.connector_snapshot_runs WHERE run_id = '{u_hist_r55}'::uuid",
                "k",
            ) is None
            u_rot_l2 = _uq(
                f"SELECT public.acquire_connector_source_lease('{u_org}', '{u_c_rot}'::uuid, 2, 'synthetic_feed:upg_rot', 'u_tok_rot2', 60, 0, true, false) AS res",
                "res",
            )
            assert u_rot_l2["acquired"] is True and u_rot_l2["source_revision"] == 2
            for stale_r in (1, 48):
                sid = str(uuid.uuid4())
                _uexec(
                    f"INSERT INTO public.connector_snapshot_runs (run_id, org_id, graph_id, connector_id, config_generation, provider, period_start, period_end, payload_hash, status) "
                    f"VALUES ('{sid}', '{u_org}', '{u_graph}', '{u_c3}', 1, 'synthetic_feed', '2026-11-02T00:00:00Z', '2026-11-09T00:00:00Z', 'u_st_{stale_r}', 'running');"
                )
                s_res = _uq(
                    f"SELECT public.complete_connector_snapshot_run('{sid}'::uuid, '{u_org}', '{u_c3}'::uuid, 1, '{{\"source_revision\":{stale_r}}}'::jsonb) AS res",
                    "res",
                )
                assert s_res["committed"] is False and s_res["reason"] == "stale_source_revision"
        finally:
            upg_conn.close()


def test_sdk_fenced_writes_and_source_revision_aware_reconciliation(sdk_factory, tmp_path) -> None:
    """Real TortoiseSDK _fenced_create_event/_fenced_update_event and orphan-aware _live_reading_props."""
    from tortoise.connectors.analytic_base import StaleSourceRevisionError

    events_dir = tmp_path / "events_fenced"
    events_dir.mkdir()
    sdk = _make_journaled_sdk(sdk_factory, events_dir / "events.jsonl")
    cp = FakeControlPlane(tables={"connectors": []})
    conn = _seed_connector(cp, logical_source_key="synthetic_feed:fenced_1")
    feed = _SyntheticConnector(cp=cp, sdk=sdk, org_id=ORG_A, connector_id=conn["id"], expected_generation=1)
    try:
        r7 = _make_reading(
            conn["id"], metric_key="m_fence", indicator_slug="m_fence",
            value_props=quantity_props(12, unit="people", quantity_exponent=0),
            payload_hash="hf-12", logical_source_key="synthetic_feed:fenced_1",
        )
        coord = r7.snapshot_key.coordinate()
        res7 = feed.project_reading_event(reading=r7, snapshot_run_id="run_a|sr=7", revision=7)
        e7_id = str(res7["event_id"])
        assert res7["created"] is True
        # Verify E7 at rev 10 via _fenced_update_event.
        sdk._fenced_update_event(
            e7_id,
            fencing_coordinate=coord,
            fencing_revision=10,
            fencing_mode="strict_lt",
            lastVerifiedSourceRevision=10,
        )
        # Stale fenced create (rev 9) fails closed with zero duplicate created.
        with pytest.raises(StaleSourceRevisionError):
            sdk._fenced_create_event(
                "m_fence reading",
                "measurement",
                fencing_coordinate=coord,
                fencing_revision=9,
                _server_id=r7.snapshot_key.event_id(9),
                aboutObject=res7["indicator_id"],
                snapshotCoordinate=coord,
                sourceRevision=9,
                snapshotRunId="run_stale|sr=9",
                quantityMinor=13,
                quantityExponent=0,
                unit="people",
            )
        assert feed._event_props_by_id(r7.snapshot_key.event_id(9)) is None
        # Stale fenced withdrawal (rev 10) fails closed leaving E7 live at lastVerifiedSourceRevision=10.
        with pytest.raises(StaleSourceRevisionError):
            sdk._fenced_update_event(
                e7_id,
                fencing_coordinate=coord,
                fencing_revision=10,
                fencing_mode="strict_lt",
                status="retracted",
                retractedByRunId="run_w|sr=10",
            )
        e7_after = feed._event_props_by_id(e7_id)
        assert e7_after is not None and feed._is_event_live(e7_after)
        assert e7_after.get("lastVerifiedSourceRevision") == 10
        # Force-create a stale orphan E9 (sr=9, supersedesEventId=E7) directly via raw _create_event.
        orphan_id = r7.snapshot_key.event_id(9)
        sdk._create_event(
            "m_fence reading",
            "measurement",
            _server_id=orphan_id,
            aboutObject=res7["indicator_id"],
            snapshotCoordinate=coord,
            originKey=coord,
            sourceRevision=9,
            snapshotRunId="run_orphan|sr=9",
            supersedesEventId=e7_id,
            payloadHash="hf-13",
            quantityMinor=13,
            quantityExponent=0,
            unit="people",
        )
        # Read-only lookup returns E7 without mutating E9.
        ro_head = feed._live_reading_props(coord, reconcile_chain=False)
        assert ro_head is not None and str(ro_head.get("id")) == e7_id
        e9_ro = feed._event_props_by_id(orphan_id)
        assert e9_ro is not None and feed._is_event_live(e9_ro)
        # Reconciling retracts stale orphan E9 and keeps E7 live.
        rec_head = feed._live_reading_props(coord, reconcile_chain=True)
        assert rec_head is not None and str(rec_head.get("id")) == e7_id
        e7_final = feed._event_props_by_id(e7_id)
        e9_final = feed._event_props_by_id(orphan_id)
        assert e7_final is not None and feed._is_event_live(e7_final)
        assert e9_final is not None and not feed._is_event_live(e9_final)
        assert e9_final.get("retractedReason") == "stale_superseded_orphan"
    finally:
        sdk.close()


def test_r6_reassignment_pg_merge_atomic_fencing_and_invariants(sdk_factory, tmp_path) -> None:
    """Close all R5 Code Review (4 P1 + 3 P2 + caller gen) and Test Review (PG merge P2) findings."""
    from contextlib import contextmanager

    from tortoise import live_write as lw
    from tortoise import record_writer as rw
    from tortoise import supabase_control as sc
    from tortoise.connectors.analytic_base import AnalyticFeedStore, StaleSourceRevisionError

    # 1) P1 #3: Logical-source reassignment MUST NOT leak source A's committed rev 55 onto source B (FakeControlPlane + PGlite).
    cp = FakeControlPlane()
    org_id = "org_r6_reassign"
    graph_id = "g_r6_reassign"
    conn = sc.connector_create(
        cp,
        org_id=org_id,
        source_type="synthetic_feed",
        config={},
        graph_id=graph_id,
        config_generation=1,
        logical_source_key=f"synthetic_feed:{org_id}:A",
    )
    assert conn is not None
    cid = str(conn["id"])
    r_a = sc.snapshot_run_create(
        cp,
        org_id=org_id,
        graph_id=graph_id,
        connector_id=cid,
        config_generation=1,
        provider="synthetic_feed",
        period_start="2026-11-02T00:00:00Z",
        period_end="2026-11-09T00:00:00Z",
        payload_hash="ha55",
        watermark_cursor_snapshot={"source_revision": 55},
    )
    assert r_a is not None
    res_a = sc.snapshot_run_complete(
        cp,
        run_id=str(r_a["run_id"]),
        org_id=org_id,
        connector_id=cid,
        expected_config_generation=1,
        new_cursor={"source_revision": 55},
    )
    assert res_a["committed"] is True
    # Rotate same connector to source B, gen 2, clearing cursor.
    conn_row = next(c for c in cp.tables["connectors"] if str(c["id"]) == cid)
    conn_row["logical_source_key"] = f"synthetic_feed:{org_id}:B"
    conn_row["config_generation"] = 2
    conn_row["sync_cursor"] = None
    lease_b = cp.rpc_value(
        "acquire_connector_source_lease",
        {
            "p_org_id": org_id,
            "p_connector_id": cid,
            "p_expected_config_generation": 2,
            "p_logical_source_key": f"synthetic_feed:{org_id}:B",
            "p_lease_token": "tok_b1",
            "p_ttl_seconds": 60,
            "p_min_floor": 0,
            "p_allocate_revision": True,
            "p_renew_only": False,
        },
    )
    assert lease_b["acquired"] is True and lease_b["source_revision"] == 1
    r_b = sc.snapshot_run_create(
        cp,
        org_id=org_id,
        graph_id=graph_id,
        connector_id=cid,
        config_generation=2,
        provider="synthetic_feed",
        period_start="2026-11-02T00:00:00Z",
        period_end="2026-11-09T00:00:00Z",
        payload_hash="hb1",
        watermark_cursor_snapshot={"source_revision": 1},
    )
    assert r_b is not None
    res_b = sc.snapshot_run_complete(
        cp,
        run_id=str(r_b["run_id"]),
        org_id=org_id,
        connector_id=cid,
        expected_config_generation=2,
        new_cursor={"source_revision": 1},
    )
    assert res_b["committed"] is True
    # Source A retains floor 55 (new connector on source A rejects rev 55 and allocates 56).
    conn_a2 = sc.connector_create(
        cp,
        org_id=org_id,
        source_type="synthetic_feed_a2",
        config={},
        graph_id=graph_id,
        config_generation=1,
        logical_source_key=f"synthetic_feed:{org_id}:A",
    )
    assert conn_a2 is not None
    lease_a2 = cp.rpc_value(
        "acquire_connector_source_lease",
        {
            "p_org_id": org_id,
            "p_connector_id": str(conn_a2["id"]),
            "p_expected_config_generation": 1,
            "p_logical_source_key": f"synthetic_feed:{org_id}:A",
            "p_lease_token": "tok_a2",
            "p_ttl_seconds": 60,
            "p_min_floor": 0,
            "p_allocate_revision": True,
            "p_renew_only": False,
        },
    )
    assert lease_a2["acquired"] is True and lease_a2["source_revision"] == 56

    # Real PGlite check for source reassignment trigger + floor isolation.
    pg_conn = _PGliteRecordConnection()
    try:
        def _exec(stmt: str) -> None:
            pg_conn.exec_raw(stmt)

        def _q(stmt: str, col: str):
            cur = pg_conn.cursor()
            cur.execute(stmt)
            row = cur.fetchone()
            assert row is not None
            return row[col] if isinstance(row, dict) else row[0]

        _exec(
            f"INSERT INTO public.organizations (id, name, graph_name) VALUES ('{org_id}', '{org_id}', 'org_{org_id}');\n"
            f"INSERT INTO public.graphs (id, org_id, name, namespace) VALUES ('{graph_id}', '{org_id}', '{graph_id}', 'org_{org_id}_{graph_id}');\n"
            f"INSERT INTO public.connectors (id, org_id, source_type, config, config_generation, logical_source_key) "
            f"VALUES ('{cid}'::uuid, '{org_id}', 'synthetic_feed', '{{}}'::jsonb, 1, 'synthetic_feed:{org_id}:A');"
        )
        pg_ra = str(uuid.uuid4())
        _exec(
            f"INSERT INTO public.connector_snapshot_runs (run_id, org_id, graph_id, connector_id, config_generation, provider, period_start, period_end, payload_hash, status, watermark_cursor_snapshot) "
            f"VALUES ('{pg_ra}'::uuid, '{org_id}', '{graph_id}', '{cid}'::uuid, 1, 'synthetic_feed', '2026-11-02T00:00:00Z', '2026-11-09T00:00:00Z', 'pgha55', 'running', '{{\"source_revision\":55}}'::jsonb);"
        )
        assert _q(
            f"SELECT logical_source_key AS k FROM public.connector_snapshot_runs WHERE run_id = '{pg_ra}'::uuid",
            "k",
        ) == f"synthetic_feed:{org_id}:A"
        assert _q(
            f"SELECT public.complete_connector_snapshot_run('{pg_ra}'::uuid, '{org_id}', '{cid}'::uuid, 1, '{{\"source_revision\":55}}'::jsonb) AS r",
            "r",
        )["committed"] is True
        _exec(
            f"UPDATE public.connectors SET logical_source_key = 'synthetic_feed:{org_id}:B', config_generation = 2, sync_cursor = NULL "
            f"WHERE id = '{cid}'::uuid AND org_id = '{org_id}';"
        )
        pg_lb = _q(
            f"SELECT public.acquire_connector_source_lease('{org_id}', '{cid}'::uuid, 2, 'synthetic_feed:{org_id}:B', 'pg_b1', 60, 0, true, false) AS r",
            "r",
        )
        assert pg_lb["acquired"] is True and pg_lb["source_revision"] == 1
        pg_rb = str(uuid.uuid4())
        _exec(
            f"INSERT INTO public.connector_snapshot_runs (run_id, org_id, graph_id, connector_id, config_generation, provider, period_start, period_end, payload_hash, status, watermark_cursor_snapshot) "
            f"VALUES ('{pg_rb}'::uuid, '{org_id}', '{graph_id}', '{cid}'::uuid, 2, 'synthetic_feed', '2026-11-02T00:00:00Z', '2026-11-09T00:00:00Z', 'pghb1', 'running', '{{\"source_revision\":1}}'::jsonb);"
        )
        assert _q(
            f"SELECT public.complete_connector_snapshot_run('{pg_rb}'::uuid, '{org_id}', '{cid}'::uuid, 2, '{{\"source_revision\":1}}'::jsonb) AS r",
            "r",
        )["committed"] is True
    finally:
        pg_conn.close()

    # 2) Caller-level AnalyticFeedStore exact-int generation validation.
    store = AnalyticFeedStore(cp)
    for bad_gen in (True, False, 1.5):
        with pytest.raises(ValueError, match="expected_config_generation"):
            store.commit_run(str(r_b["run_id"]), org_id=org_id, connector_id=cid, expected_config_generation=bad_gen, new_cursor=None)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="expected_config_generation"):
            store.fail_run(str(r_b["run_id"]), org_id=org_id, connector_id=cid, error_msg="boom", expected_config_generation=bad_gen)  # type: ignore[arg-type]

    # 3) SDK invariants: compensation guard, same-ID create guard, mixed chains, canonical terminal checks, reserved keys, PG merge & advisory-lock race.
    events_dir = tmp_path / "events_r6"
    events_dir.mkdir()
    sdk = _make_journaled_sdk(sdk_factory, events_dir / "events.jsonl")
    cp_s = FakeControlPlane(tables={"connectors": []})
    conn_s = _seed_connector(cp_s, logical_source_key="synthetic_feed:r6_sdk")
    feed = _SyntheticConnector(cp=cp_s, sdk=sdk, org_id=ORG_A, connector_id=conn_s["id"], expected_generation=1)
    try:
        # P2 #3: reserved fencing keys refused in value_props.
        for rk in ("sourceRevision", "lastVerifiedSourceRevision", "retractedByRunId", "retractedReason"):
            with pytest.raises(ValueError, match=rk):
                _make_reading(
                    conn_s["id"], metric_key="m_rk", indicator_slug="m_rk",
                    value_props={**quantity_props(5, unit="u", quantity_exponent=0), rk: 500},
                )

        # P1 #2: compensation guard leaves event live when newer verification landed before hook raised.
        r_comp = _make_reading(
            conn_s["id"], metric_key="m_comp", indicator_slug="m_comp",
            value_props=quantity_props(10, unit="people", quantity_exponent=0),
            payload_hash="hc-10", logical_source_key="synthetic_feed:r6_sdk",
        )
        coord_c = r_comp.snapshot_key.coordinate()
        orig_after = feed._after_create_reading_event
        def _after_bump_and_fail(**kw):
            sdk._fenced_update_event(
                kw["event_id"],
                fencing_coordinate=coord_c,
                fencing_revision=10,
                fencing_mode="strict_lt",
                lastVerifiedSourceRevision=10,
            )
            raise RuntimeError("lease_lost_after_create")
        feed._after_create_reading_event = _after_bump_and_fail  # type: ignore[method-assign]
        with pytest.raises(RuntimeError, match="lease_lost_after_create"):
            feed.project_reading_event(reading=r_comp, snapshot_run_id="run_8|sr=8", revision=8)
        feed._after_create_reading_event = orig_after  # type: ignore[method-assign]
        ev_c_id = r_comp.snapshot_key.event_id(8)
        ev_c = feed._event_props_by_id(ev_c_id)
        assert ev_c is not None and feed._is_event_live(ev_c)
        assert ev_c.get("lastVerifiedSourceRevision") == 10

        # P1 #4: fenced create against existing same _server_id at rev 10 rejects stale rev 9 create.
        with pytest.raises(StaleSourceRevisionError, match="stale_fenced_create_target_exists"):
            sdk._fenced_create_event(
                "m_comp reading",
                "measurement",
                fencing_coordinate=coord_c,
                fencing_revision=9,
                _server_id=ev_c_id,
                aboutObject=ev_c.get("aboutObject") or feed._indicator_of(ev_c_id),
                snapshotCoordinate=coord_c,
                sourceRevision=9,
                snapshotRunId="run_9|sr=9",
                payloadHash="hc-10",
                quantityMinor=10,
                quantityExponent=0,
                unit="people",
            )

        # P2 #1: mixed chain (predecessor rev 10 -> revisionless successor rev 0) agrees on both read-only & reconcile.
        r_mix = _make_reading(
            conn_s["id"], metric_key="m_mix", indicator_slug="m_mix",
            value_props=quantity_props(10, unit="people", quantity_exponent=0),
            payload_hash="hm-10", logical_source_key="synthetic_feed:r6_sdk",
        )
        coord_m = r_mix.snapshot_key.coordinate()
        res_m10 = feed.project_reading_event(reading=r_mix, snapshot_run_id="run_m|sr=10", revision=10)
        m10_id = str(res_m10["event_id"])
        m0_id = r_mix.snapshot_key.event_id(1)
        sdk._create_event(
            "m_mix reading",
            "measurement",
            _server_id=m0_id,
            aboutObject=res_m10["indicator_id"],
            snapshotCoordinate=coord_m,
            originKey=coord_m,
            snapshotRunId="run_legacy_norev",
            supersedesEventId=m10_id,
            payloadHash="hm-0",
            quantityMinor=9,
            quantityExponent=0,
            unit="people",
        )
        assert str(feed._live_reading_props(coord_m, reconcile_chain=False)["id"]) == m10_id  # type: ignore[index]
        assert str(feed._live_reading_props(coord_m, reconcile_chain=True)["id"]) == m10_id  # type: ignore[index]
        assert feed._is_event_live(feed._event_props_by_id(m10_id))  # type: ignore[arg-type]
        assert not feed._is_event_live(feed._event_props_by_id(m0_id))  # type: ignore[arg-type]

        # P2 #2: retire_predecessor rejects deprecated, isClosed, terminal pipelineSlot, and superseded successors.
        for label, bad_props in (
            ("dep", {"status": "deprecated"}),
            ("cls", {"isClosed": True}),
            ("slot", {"pipelineSlot": "terminal"}),
            ("sup", {"status": "superseded", "supersededBy": "other"}),
        ):
            bad_succ = f"ev_bad_succ_{label}"
            sdk._create_event(
                "m_mix reading",
                "measurement",
                _server_id=bad_succ,
                aboutObject=res_m10["indicator_id"],
                snapshotCoordinate=coord_m,
                sourceRevision=20,
                snapshotRunId="run_s|sr=20",
                **bad_props,
            )
            with pytest.raises(StaleSourceRevisionError, match="retire_predecessor_invalid_successor"):
                sdk._fenced_update_event(
                    m10_id,
                    fencing_coordinate=coord_m,
                    fencing_revision=20,
                    fencing_mode="retire_predecessor",
                    successor_id=bad_succ,
                    status="superseded",
                    supersededBy=bad_succ,
                )

        # Test Review P2 + P1 #1: PG record merge precedence, extra_event_ids via node_key, and pre-replay atomic guard.
        pg_state: dict[str, tuple[str | None, str | None, str | None, dict]] = {
            ev_c_id: (ev_c_id, ev_c_id, "retracted", {"id": ev_c_id, "eventId": ev_c_id, "snapshotCoordinate": coord_c, "sourceRevision": 15, "snapshotRunId": "run_pg|sr=15"}),
            "ev_extra_pg": ("ev_extra_pg", "ev_extra_pg", "live", {"id": "ev_extra_pg", "eventId": "ev_extra_pg", "snapshotCoordinate": "other_coord", "sourceRevision": 3}),
        }
        executed_sql: list[str] = []

        class _FakePgCursor:
            def __init__(self):
                self._rows: list = []

            def execute(self, sql: str, params=()):
                executed_sql.append(sql)
                if "pg_advisory_xact_lock" in sql:
                    self._rows = [(None,)]
                elif "node_key = ANY(%s)" in sql:
                    coord_q, eids_q = params[2], set(params[3])
                    self._rows = [
                        row for k, row in pg_state.items()
                        if row[3].get("snapshotCoordinate") == coord_q or k in eids_q
                    ]
                else:
                    coord_q = params[2]
                    self._rows = [row for row in pg_state.values() if row[3].get("snapshotCoordinate") == coord_q]

            def fetchall(self):
                return list(self._rows)

            def close(self):
                return None

        @contextmanager
        def _fake_scoped_pg(_org_id: str):
            yield object(), _FakePgCursor()

        orig_pg_scope = sdk._pg_record_scope
        orig_scoped_pg = sdk._scoped_pg_record
        sdk._pg_record_scope = lambda: (ORG_A, "g_pg")  # type: ignore[method-assign]
        sdk._scoped_pg_record = _fake_scoped_pg  # type: ignore[method-assign]
        sdk._get_proj().g.query(
            "MATCH (e:Event {id: $eid}) SET e.status = 'live'",
            params={"eid": ev_c_id},
        )
        try:
            snap_pg = sdk._analytic_coord_events_snapshot(coord_c, extra_event_ids=("ev_extra_pg",))
            by_id_pg = {str(e["id"]): e for e in snap_pg}
            # PG terminal status + higher rev override graph-live ev_c_id, and extra_event_ids finds node_key.
            assert by_id_pg[ev_c_id]["status"] == "retracted"
            assert by_id_pg[ev_c_id]["sourceRevision"] == 15
            assert by_id_pg[ev_c_id]["snapshotRunId"] == "run_pg|sr=15"
            assert "ev_extra_pg" in by_id_pg
            with pytest.raises(StaleSourceRevisionError, match="fenced_update_target_not_live"):
                sdk._fenced_update_event(
                    ev_c_id,
                    fencing_coordinate=coord_c,
                    fencing_revision=20,
                    fencing_mode="strict_lt",
                    lastVerifiedSourceRevision=20,
                )
        finally:
            sdk._pg_record_scope = orig_pg_scope  # type: ignore[method-assign]
            sdk._scoped_pg_record = orig_scoped_pg  # type: ignore[method-assign]

        # #2491: server-managed `outdated` remains refused on _fenced_update_event.
        with pytest.raises(ValueError, match="outdated"):
            sdk._fenced_update_event(
                ev_c_id,
                fencing_coordinate=coord_c,
                fencing_revision=20,
                fencing_mode="strict_lt",
                outdated=True,
            )

        # Atomic pre-write guard in live_write.write & pre-replay guard in RecordWriter.write abort without folding.
        folded: list[str] = []
        with (
            lw._use_analytic_pre_write_guard(lambda _ev: (_ for _ in ()).throw(StaleSourceRevisionError("race_pre_write"))),
            pytest.raises(StaleSourceRevisionError, match="race_pre_write"),
        ):
            lw.write(
                {"type": "EntityMutated", "id": ev_c_id},
                append=lambda: folded.append("appended") or 1,
                fold=True,
            )
        assert folded == []

        class _FakeConn:
            def __init__(self):
                self.rolled_back = False
                self.closed = False

            def cursor(self):
                return _FakePgCursor()

            def rollback(self):
                self.rolled_back = True

            def close(self):
                self.closed = True

        fake_conn = _FakeConn()
        orig_advisory = sdk._acquire_pg_analytic_fence_lock
        try:
            with rw._use_analytic_pre_replay_guard(
                lambda conn, oid, gid, _recs: (_ for _ in ()).throw(StaleSourceRevisionError("race_in_tx"))
            ):
                writer = rw.RecordWriter(dsn="postgresql://localhost/unused", connect=lambda _d: fake_conn)
                with pytest.raises(StaleSourceRevisionError, match="race_in_tx"):
                    writer.write(
                        [{"type": "EntityMutated", "label": "Event", "id": ev_c_id, "op": "restatus", "state": {"status": "retracted"}}],
                        org_id=ORG_A,
                        graph_id="g_pg",
                    )
            assert fake_conn.rolled_back is True and fake_conn.closed is True
            # Verify advisory lock SQL uses pg_advisory_xact_lock.
            from tortoise import record_projection as _rp
            orig_scope_conn = _rp.scope_connection
            _rp.scope_connection = lambda _c, _o: _FakePgCursor()  # type: ignore[assignment]
            try:
                executed_sql.clear()
                orig_advisory(fake_conn, ORG_A, "g_pg", coord_c)
                assert any("pg_advisory_xact_lock" in s for s in executed_sql)
            finally:
                _rp.scope_connection = orig_scope_conn  # type: ignore[assignment]
        finally:
            sdk._acquire_pg_analytic_fence_lock = orig_advisory  # type: ignore[method-assign]
    finally:
        sdk.close()


def test_r7_atomic_journal_pg_edge_freshness_backfill_and_mutation_killers(sdk_factory, tmp_path) -> None:
    """R7 regressions covering all 9 R6 code findings + 4 R6 mutation gaps."""
    from contextlib import contextmanager

    from tortoise import live_write as lw
    from tortoise import record_projection as rp
    from tortoise import record_writer as rw
    from tortoise.connectors.analytic_base import StaleSourceRevisionError

    class _TxPGliteCursor:
        def __init__(self, inner: _PGliteCursor) -> None:
            self._inner = inner

        @property
        def description(self):
            return self._inner.description

        @property
        def rowcount(self):
            return self._inner.rowcount

        def execute(self, sql: str, params=None):
            self._inner.execute(sql, params)
            return self

        def fetchall(self):
            return self._inner.fetchall()

        def fetchone(self):
            return self._inner.fetchone()

        def close(self) -> None:
            return None

    class _TxPGliteConn:
        def __init__(self, raw: _PGliteRecordConnection) -> None:
            self._raw = raw
            self.in_tx = False
            self.commits = 0
            self.rollbacks = 0

        def _ensure_tx(self) -> None:
            if not self.in_tx:
                self._raw.exec_raw("BEGIN")
                self.in_tx = True

        def cursor(self) -> _TxPGliteCursor:
            self._ensure_tx()
            return _TxPGliteCursor(self._raw.cursor())

        def commit(self) -> None:
            if self.in_tx:
                self._raw.exec_raw("COMMIT")
                self.in_tx = False
            self.commits += 1

        def rollback(self) -> None:
            if self.in_tx:
                self._raw.exec_raw("ROLLBACK")
                self.in_tx = False
            self.rollbacks += 1

        def close(self) -> None:
            if self.in_tx:
                self.rollback()

    # 8) P2 #2: nested `props` key is refused in value_props.
    with pytest.raises(ValueError, match="reserved"):
        _make_reading(
            "conn-p2-props",
            metric_key="m_props",
            indicator_slug="m_props",
            value_props={"value": 12, "props": {"lastVerifiedSourceRevision": 999}},
        )

    # 9) P2 #3: upstream exact-int generation validation on connector and SnapshotRunSpec.
    cp_gen = FakeControlPlane(tables={"connectors": []})
    conn_gen = _seed_connector(cp_gen, logical_source_key="synthetic_feed:r7_gen")
    for bad_gen in (True, False, 1.5):
        with pytest.raises(ValueError, match="expected_generation"):
            _SyntheticConnector(
                cp=cp_gen, sdk=object(), org_id=ORG_A,
                connector_id=conn_gen["id"], expected_generation=bad_gen,  # type: ignore[arg-type]
            )
    with pytest.raises(ValueError, match="config_generation"):
        SnapshotRunSpec(
            org_id=ORG_A,
            graph_id=GRAPH_A,
            connector_id=conn_gen["id"],
            config_generation=True,  # type: ignore[arg-type]
            provider="synthetic_feed",
            period_start="2026-12-01T00:00:00Z",
            period_end="2026-12-02T00:00:00Z",
            payload_hash="h-bad-gen",
        )

    # 4) P1 #4: real PGlite post-20261224020000 -> 20261225010000 A->B reassignment does not seed B at 55.
    mig_name = "20261225010000_analytic_fence_hardening.sql"
    mig_sql = (REPO_ROOT / "supabase" / "migrations" / mig_name).read_text(encoding="utf-8")
    upg_raw = _PGliteRecordConnection(stop_before_migration=mig_name)
    try:
        def _uexec(stmt: str) -> None:
            upg_raw.exec_raw(stmt)

        def _uq(stmt: str, col: str):
            c = upg_raw.cursor()
            c.execute(stmt)
            row = c.fetchone()
            assert row is not None
            return row[col] if isinstance(row, dict) else row[0]

        ab_org = f"org_r7_ab_{uuid.uuid4().hex[:6]}"
        ab_graph = f"g_r7_ab_{uuid.uuid4().hex[:6]}"
        ab_cid = str(uuid.uuid4())
        ab_ra = str(uuid.uuid4())
        ab_rb = str(uuid.uuid4())
        _uexec(
            f"INSERT INTO public.organizations (id, name, graph_name) VALUES ('{ab_org}', '{ab_org}', 'org_{ab_org}');\n"
            f"INSERT INTO public.graphs (id, org_id, name, namespace) VALUES ('{ab_graph}', '{ab_org}', '{ab_graph}', 'org_{ab_org}_{ab_graph}');\n"
            f"INSERT INTO public.connectors (id, org_id, source_type, config, config_generation, logical_source_key, sync_cursor) "
            f"VALUES ('{ab_cid}'::uuid, '{ab_org}', 'synthetic_feed', '{{}}'::jsonb, 1, 'synthetic_feed:{ab_org}:A', NULL);\n"
            f"INSERT INTO public.connector_snapshot_runs (run_id, org_id, graph_id, connector_id, config_generation, provider, period_start, period_end, payload_hash, status, watermark_cursor_snapshot) "
            f"VALUES ('{ab_ra}'::uuid, '{ab_org}', '{ab_graph}', '{ab_cid}'::uuid, 1, 'synthetic_feed', '2026-11-02T00:00:00Z', '2026-11-09T00:00:00Z', 'r7a55', 'committed', '{{\"source_revision\":55}}'::jsonb);\n"
            f"UPDATE public.connectors SET logical_source_key = 'synthetic_feed:{ab_org}:B', config_generation = 2, sync_cursor = NULL "
            f"WHERE id = '{ab_cid}'::uuid AND org_id = '{ab_org}';"
        )
        _uexec(mig_sql)
        b_lease = _uq(
            f"SELECT public.acquire_connector_source_lease('{ab_org}', '{ab_cid}'::uuid, 2, 'synthetic_feed:{ab_org}:B', 'tok_r7_b1', 60, 0, true, false) AS r",
            "r",
        )
        assert b_lease["acquired"] is True and b_lease["source_revision"] == 1
        _uexec(
            f"INSERT INTO public.connector_snapshot_runs (run_id, org_id, graph_id, connector_id, config_generation, provider, period_start, period_end, payload_hash, status, watermark_cursor_snapshot) "
            f"VALUES ('{ab_rb}'::uuid, '{ab_org}', '{ab_graph}', '{ab_cid}'::uuid, 2, 'synthetic_feed', '2026-11-09T00:00:00Z', '2026-11-16T00:00:00Z', 'r7b1', 'running', '{{\"source_revision\":1}}'::jsonb);"
        )
        assert _uq(
            f"SELECT public.complete_connector_snapshot_run('{ab_rb}'::uuid, '{ab_org}', '{ab_cid}'::uuid, 2, '{{\"source_revision\":1}}'::jsonb) AS r",
            "r",
        )["committed"] is True
    finally:
        upg_raw.close()

    # 1, 2, 3, 5, 6, 7, 10: SDK + real PGlite public.event + journal rollback tests.
    events_dir = tmp_path / "events_r7"
    events_dir.mkdir()
    sdk = _make_journaled_sdk(sdk_factory, events_dir / "events.jsonl")
    cp = FakeControlPlane(tables={"connectors": []})
    conn = _seed_connector(cp, logical_source_key="synthetic_feed:r7_sdk")
    feed = _SyntheticConnector(cp=cp, sdk=sdk, org_id=ORG_A, connector_id=conn["id"], expected_generation=1)
    pg_raw = _PGliteRecordConnection()
    pg_tx = _TxPGliteConn(pg_raw)
    pg_graph = "g_r7_pg"
    try:
        pg_raw.exec_raw(
            f"INSERT INTO public.organizations (id, name, graph_name) VALUES ('{ORG_A}', '{ORG_A}', 'org_{ORG_A}');\n"
            f"INSERT INTO public.graphs (id, org_id, name, namespace) VALUES ('{pg_graph}', '{ORG_A}', '{pg_graph}', 'org_{ORG_A}_{pg_graph}');"
        )

        # 5) P1 #5 + Test Gap 3 (M10): non-repair same-_server_id collision (equal rev AND rev 8 over rev 7).
        r_col = _make_reading(
            conn["id"], metric_key="m_col", indicator_slug="m_col",
            value_props=quantity_props(10, unit="people", quantity_exponent=0),
            payload_hash="hc-7", logical_source_key="synthetic_feed:r7_sdk",
        )
        res_col = feed.project_reading_event(reading=r_col, snapshot_run_id="run_c|sr=7", revision=7)
        col_id = str(res_col["event_id"])
        col_coord = r_col.snapshot_key.coordinate()
        col_ind = feed._indicator_of(col_id)
        for bad_rev in (7, 8):
            with pytest.raises(StaleSourceRevisionError, match="stale_fenced_create_target_exists"):
                sdk._fenced_create_event(
                    "m_col reading",
                    "measurement",
                    fencing_coordinate=col_coord,
                    fencing_revision=bad_rev,
                    _server_id=col_id,
                    aboutObject=col_ind,
                    snapshotCoordinate=col_coord,
                    sourceRevision=bad_rev,
                    snapshotRunId=f"run_c|sr={bad_rev}",
                    payloadHash="hc-changed",
                    quantityMinor=10,
                    quantityExponent=0,
                    unit="people",
                )
        assert feed._event_props_by_id(col_id)["payloadHash"] == "hc-7"
        assert feed._event_props_by_id(col_id)["sourceRevision"] == 7

        # Non-repair feed.project_reading_event with colliding existing ID raises stale_fenced_create_target_exists.
        r_col_dup = _make_reading(
            conn["id"], metric_key="m_col_dup", indicator_slug="m_col_dup",
            value_props=quantity_props(10, unit="people", quantity_exponent=0),
            payload_hash="hcd-7", logical_source_key="synthetic_feed:r7_sdk",
        )
        dup_id = r_col_dup.snapshot_key.event_id(7)
        sdk._create_event(
            "m_col_dup reading",
            "measurement",
            _server_id=dup_id,
            aboutObject=col_ind,
            snapshotCoordinate="other_coord_hidden",
            sourceRevision=7,
            snapshotRunId="run_dup|sr=7",
            payloadHash="hcd-7",
            quantityMinor=10,
            quantityExponent=0,
            unit="people",
        )
        orig_next = feed._next_unused_event_revision
        feed._next_unused_event_revision = lambda _sk, rev, **_kw: rev  # type: ignore[method-assign]
        try:
            with pytest.raises(StaleSourceRevisionError, match="stale_fenced_create_target_exists"):
                feed.project_reading_event(reading=r_col_dup, snapshot_run_id="run_dup|sr=8", revision=7)
        finally:
            feed._next_unused_event_revision = orig_next  # type: ignore[method-assign]
        assert feed._event_props_by_id(dup_id)["snapshotCoordinate"] == "other_coord_hidden"

        # 6) P1 #6: rev 7 -> identical rev 10 -> changed rev 9 refused; revisionless superseding rev 10 refused.
        r_f7 = _make_reading(
            conn["id"], metric_key="m_fresh", indicator_slug="m_fresh",
            value_props=quantity_props(10, unit="people", quantity_exponent=0),
            payload_hash="hf-10", logical_source_key="synthetic_feed:r7_sdk",
        )
        res_f7 = feed.project_reading_event(reading=r_f7, snapshot_run_id="run_f|sr=7", revision=7)
        f7_id = str(res_f7["event_id"])
        assert feed.project_reading_event(reading=r_f7, snapshot_run_id="run_f|sr=10", revision=10)["created"] is False
        assert feed._event_props_by_id(f7_id)["lastVerifiedSourceRevision"] == 10
        r_f9 = _make_reading(
            conn["id"], metric_key="m_fresh", indicator_slug="m_fresh",
            value_props=quantity_props(9, unit="people", quantity_exponent=0),
            payload_hash="hf-9", logical_source_key="synthetic_feed:r7_sdk",
        )
        with pytest.raises(StaleSourceRevisionError, match="stale_supersede_source_revision"):
            feed.project_reading_event(reading=r_f9, snapshot_run_id="run_f|sr=9", revision=9)
        assert feed._is_event_live(feed._event_props_by_id(f7_id))
        with pytest.raises(StaleSourceRevisionError, match="stale_supersede_source_revision"):
            feed.supersede_reading_event(
                old_event_id=f7_id, old_revision=7, reading=r_f9, snapshot_run_id="run_f_revless",
            )
        assert feed._is_event_live(feed._event_props_by_id(f7_id))

        # 7) P2 #1: post-create compensation allocates unused retry/successor IDs.
        r_retry = _make_reading(
            conn["id"], metric_key="m_retry", indicator_slug="m_retry",
            value_props=quantity_props(4, unit="people", quantity_exponent=0),
            payload_hash="hr-1", logical_source_key="synthetic_feed:r7_sdk",
        )
        orig_after = feed._after_create_reading_event
        def _boom_after(**_kw):
            raise RuntimeError("boom_after_create")
        feed._after_create_reading_event = _boom_after  # type: ignore[method-assign]
        with pytest.raises(RuntimeError, match="boom_after_create"):
            feed.project_reading_event(reading=r_retry, snapshot_run_id="run_r|sr=1", revision=1)
        feed._after_create_reading_event = orig_after  # type: ignore[method-assign]
        ev_r1 = feed._event_props_by_id(r_retry.snapshot_key.event_id(1))
        assert ev_r1 is not None and not feed._is_event_live(ev_r1) and ev_r1.get("status") == "deprecated"
        res_r2 = feed.project_reading_event(reading=r_retry, snapshot_run_id="run_r|sr=2", revision=1)
        assert res_r2["created"] is True and res_r2["revision"] == 2
        assert res_r2["event_id"] == r_retry.snapshot_key.event_id(2)

        r_sup1 = _make_reading(
            conn["id"], metric_key="m_sup_comp", indicator_slug="m_sup_comp",
            value_props=quantity_props(7, unit="people", quantity_exponent=0),
            payload_hash="hs-7", logical_source_key="synthetic_feed:r7_sdk",
        )
        res_s7 = feed.project_reading_event(reading=r_sup1, snapshot_run_id="run_s|sr=7", revision=7)
        r_sup2 = _make_reading(
            conn["id"], metric_key="m_sup_comp", indicator_slug="m_sup_comp",
            value_props=quantity_props(8, unit="people", quantity_exponent=0),
            payload_hash="hs-8", logical_source_key="synthetic_feed:r7_sdk",
        )
        feed._after_create_reading_event = _boom_after  # type: ignore[method-assign]
        with pytest.raises(RuntimeError, match="boom_after_create"):
            feed.supersede_reading_event(
                old_event_id=str(res_s7["event_id"]), old_revision=7, reading=r_sup2, snapshot_run_id="run_s|sr=8",
            )
        feed._after_create_reading_event = orig_after  # type: ignore[method-assign]
        ev_s8 = feed._event_props_by_id(r_sup2.snapshot_key.event_id(8))
        assert ev_s8 is not None and not feed._is_event_live(ev_s8) and ev_s8.get("status") == "deprecated"
        res_s9 = feed.project_reading_event(reading=r_sup2, snapshot_run_id="run_s|sr=9", revision=8)
        assert res_s9["created"] is True and res_s9["revision"] == 9
        assert res_s9["event_id"] == r_sup2.snapshot_key.event_id(9)

        # 10) Test Gap 4 (M12 & M13b): single-node pred_sr > single_sr AND supersededBy-only successor.
        r_m12 = _make_reading(
            conn["id"], metric_key="m_m12", indicator_slug="m_m12",
            value_props=quantity_props(10, unit="people", quantity_exponent=0),
            payload_hash="hm12-10", logical_source_key="synthetic_feed:r7_sdk",
        )
        m12_coord = r_m12.snapshot_key.coordinate()
        res_m12 = feed.project_reading_event(reading=r_m12, snapshot_run_id="run_m12|sr=10", revision=10)
        m12_pred = str(res_m12["event_id"])
        m12_orphan = r_m12.snapshot_key.event_id(11)
        sdk._create_event(
            "m_m12 orphan",
            "measurement",
            _server_id=m12_orphan,
            aboutObject=res_m12["indicator_id"],
            snapshotCoordinate=m12_coord,
            supersedesEventId=m12_pred,
            payloadHash="hm12-0",
            quantityMinor=0,
            quantityExponent=0,
            unit="people",
        )
        from unittest import mock as _m12_mock

        # Hide pred from initial snapshotCoordinate lookup so len(live_list) == 1 (only orphan returned)
        # while keeping pred's stored snapshotCoordinate == m12_coord.
        _m12_raw_g = sdk._get_proj().g._g
        _orig_m12_ro = _m12_raw_g.ro_query
        _orig_m12_snap = sdk._analytic_coord_events_snapshot

        def _m12_ro(cypher, *a, **kw):
            res = _orig_m12_ro(cypher, *a, **kw)
            params = kw.get("params") if "params" in kw else (a[0] if a else {})
            if (
                "ORDER BY id(e) DESC LIMIT 10" in cypher
                and isinstance(params, dict)
                and params.get("coord") == m12_coord
            ):
                filtered = [
                    r for r in (res.result_set or [])
                    if not (r and isinstance(r[0], dict) and r[0].get("id") == m12_pred)
                ]
                return type(res)(filtered) if type(res).__name__ != "QueryResult" else _m12_mock.Mock(result_set=filtered)
            return res

        def _m12_snap(coordinate, *, extra_event_ids=(), **kw):
            rows = _orig_m12_snap(coordinate, extra_event_ids=extra_event_ids, **kw)
            if coordinate == m12_coord and not extra_event_ids:
                return [ev for ev in rows if ev.get("id") != m12_pred]
            return rows

        with (
            _m12_mock.patch.object(_m12_raw_g, "ro_query", side_effect=_m12_ro),
            _m12_mock.patch.object(sdk, "_analytic_coord_events_snapshot", side_effect=_m12_snap),
        ):
            picked = feed._live_reading_props(m12_coord, reconcile_chain=True)
            assert picked is not None and picked["id"] == m12_pred
            ev_m12_orphan = feed._event_props_by_id(m12_orphan)
            assert ev_m12_orphan is not None and not feed._is_event_live(ev_m12_orphan) and ev_m12_orphan.get("status") == "deprecated"

        m13_succ = r_m12.snapshot_key.event_id(12)
        sdk._create_event(
            "m_m12 bad succ",
            "measurement",
            _server_id=m13_succ,
            aboutObject=res_m12["indicator_id"],
            snapshotCoordinate=m12_coord,
            sourceRevision=20,
            status="live",
            supersededBy="some_other_event",
            quantityMinor=12,
            quantityExponent=0,
            unit="people",
        )
        with pytest.raises(StaleSourceRevisionError, match="retire_predecessor_invalid_successor"):
            sdk._fenced_update_event(
                m12_pred,
                fencing_coordinate=m12_coord,
                fencing_revision=20,
                fencing_mode="retire_predecessor",
                successor_id=m13_succ,
                status="superseded",
                supersededBy=m13_succ,
            )

        # 1, 2, 3) Real PGlite public.event + synchronous projection + journal rollback.
        orig_pg_scope = sdk._pg_record_scope
        orig_scoped_pg = sdk._scoped_pg_record
        orig_write_proj = sdk._write_record_projection
        orig_scope_conn = rp.scope_connection

        @contextmanager
        def _real_scoped_pg(_org_id: str):
            cur = pg_tx.cursor()
            yield pg_tx, cur

        def _real_scope_conn(c, _org_id: str):
            return c.cursor()

        def _real_write_proj(record, seq, *, journal_skipped=False):
            del journal_skipped
            return rw.RecordWriter(
                dsn="postgresql://localhost/unused",
                connect=lambda _d: pg_tx,
            ).write(
                [record],
                org_id=ORG_A,
                graph_id=pg_graph,
                first_seq=seq or 1,
            )

        sdk._pg_record_scope = lambda: (ORG_A, pg_graph)  # type: ignore[method-assign]
        sdk._scoped_pg_record = _real_scoped_pg  # type: ignore[method-assign]
        sdk._write_record_projection = _real_write_proj  # type: ignore[method-assign]
        rp.scope_connection = _real_scope_conn  # type: ignore[assignment]
        try:
            # 1) P1 #1: _fenced_create_event with aboutObject commits EventRecorded + DirectEdgeCreated.
            r_pg = _make_reading(
                conn["id"], metric_key="m_pg_edge", indicator_slug="m_pg_edge",
                value_props=quantity_props(10, unit="people", quantity_exponent=0),
                payload_hash="hpg-7", logical_source_key="synthetic_feed:r7_sdk",
            )
            pg_coord = r_pg.snapshot_key.coordinate()
            pg_ev_id = r_pg.snapshot_key.event_id(7)
            pg_ind_id = feed._indicator_of(col_id)
            assert pg_ind_id is not None
            sdk._fenced_create_event(
                "m_pg_edge reading",
                "measurement",
                _server_id=pg_ev_id,
                aboutObject=pg_ind_id,
                fencing_coordinate=pg_coord,
                fencing_revision=7,
                snapshotCoordinate=pg_coord,
                sourceRevision=7,
                snapshotRunId="run7|sr=7",
                payloadHash="hpg-7",
                quantityMinor=10,
                quantityExponent=0,
                unit="people",
            )
            assert feed._event_props_by_id(pg_ev_id) is not None
            cur_chk = pg_tx.cursor()
            cur_chk.execute(
                "SELECT event_status, props->>'snapshotRunId' AS run_id FROM public.event "
                "WHERE org_id = %s AND graph_id = %s AND node_key = %s",
                (ORG_A, pg_graph, pg_ev_id),
            )
            pg_row = cur_chk.fetchone()
            assert pg_row is not None and pg_row["run_id"] == "run7|sr=7"
            pg_tx.commit()

            # 3) P1 #3 + Test Gap 2 (M02b): real node_key = ANY(%s) SQL + equal-rev PG owner overrides graph owner.
            pg_raw.exec_raw(
                f"UPDATE public.event SET props = jsonb_set(props, '{{snapshotRunId}}', '\"other|sr=7\"'::jsonb) "
                f"WHERE org_id = '{ORG_A}' AND graph_id = '{pg_graph}' AND node_key = '{pg_ev_id}';"
            )
            sdk._create_event(
                "extra r7",
                "measurement",
                _server_id="ev_pg_extra_r7",
                aboutObject=pg_ind_id,
                snapshotCoordinate="other_coord_r7",
                sourceRevision=3,
                snapshotRunId="run_x|sr=3",
                payloadHash="hx-3",
                quantityMinor=3,
                quantityExponent=0,
                unit="people",
            )
            pg_tx.commit()
            pg_raw.exec_raw(
                f"UPDATE public.event SET props = jsonb_set(props, '{{snapshotRunId}}', '\"pg_only_extra|sr=4\"'::jsonb) "
                f"WHERE org_id = '{ORG_A}' AND graph_id = '{pg_graph}' AND node_key = 'ev_pg_extra_r7';"
            )
            snap_real = sdk._analytic_coord_events_snapshot(pg_coord, extra_event_ids=("ev_pg_extra_r7",))
            by_real = {str(e["id"]): e for e in snap_real}
            assert "ev_pg_extra_r7" in by_real
            assert by_real["ev_pg_extra_r7"]["snapshotRunId"] == "pg_only_extra|sr=4"
            assert by_real[pg_ev_id]["snapshotRunId"] == "other|sr=7"
            with pytest.raises(StaleSourceRevisionError, match="compensate_orphan_owner_mismatch"):
                sdk._fenced_update_event(
                    pg_ev_id,
                    fencing_coordinate=pg_coord,
                    fencing_revision=7,
                    fencing_mode="compensate_orphan",
                    expected_snapshot_run_id="run7|sr=7",
                    status="retracted",
                    retractedReason="orphan",
                )
            # Restore owner to run7|sr=7 for test (2).
            pg_raw.exec_raw(
                f"UPDATE public.event SET props = jsonb_set(props, '{{snapshotRunId}}', '\"run7|sr=7\"'::jsonb) "
                f"WHERE org_id = '{ORG_A}' AND graph_id = '{pg_graph}' AND node_key = '{pg_ev_id}';"
            )

            # 2) P1 #2: inject verification 10 between append and replay for withdrawal 9.
            injected = {"done": False}
            def _inject_ver10(_seq, ev):
                if not injected["done"] and ev.get("type") == "EntityMutated" and str(ev.get("id") or "") == pg_ev_id:
                    injected["done"] = True
                    pg_raw.exec_raw("COMMIT;")
                    pg_raw.exec_raw(
                        f"UPDATE public.event SET props = jsonb_set(props, '{{lastVerifiedSourceRevision}}', '10'::jsonb) "
                        f"WHERE org_id = '{ORG_A}' AND graph_id = '{pg_graph}' AND node_key = '{pg_ev_id}';"
                    )
                    pg_raw.exec_raw("BEGIN;")
            obs_tok = lw._JOURNAL_APPEND_OBSERVER.set(_inject_ver10)
            try:
                with pytest.raises(StaleSourceRevisionError, match="stale_fenced_update"):
                    sdk._fenced_update_event(
                        pg_ev_id,
                        fencing_coordinate=pg_coord,
                        fencing_revision=9,
                        fencing_mode="strict_lt",
                        status="retracted",
                        retractedReason="stale_withdraw_9",
                    )
            finally:
                lw._JOURNAL_APPEND_OBSERVER.reset(obs_tok)
            assert injected["done"] is True
            cur_after = pg_tx.cursor()
            cur_after.execute(
                "SELECT event_status, props->>'lastVerifiedSourceRevision' AS lvsr FROM public.event "
                "WHERE org_id = %s AND graph_id = %s AND node_key = %s",
                (ORG_A, pg_graph, pg_ev_id),
            )
            row_after = cur_after.fetchone()
            assert row_after is not None and row_after["lvsr"] == "10" and row_after["event_status"] != "retracted"
            pg_tx.commit()
            # Rebuilding from JSONL keeps pg_ev_id live (stale withdrawal line was rolled back).
            sdk._get_proj().rebuild_all(str(events_dir), confirm_destructive=True)
            rebuilt = feed._event_props_by_id(pg_ev_id)
            assert rebuilt is not None and feed._is_event_live(rebuilt)
            assert "stale_withdraw_9" not in (events_dir / "events.jsonl").read_text(encoding="utf-8")
        finally:
            sdk._pg_record_scope = orig_pg_scope  # type: ignore[method-assign]
            sdk._scoped_pg_record = orig_scoped_pg  # type: ignore[method-assign]
            sdk._write_record_projection = orig_write_proj  # type: ignore[method-assign]
            rp.scope_connection = orig_scope_conn  # type: ignore[assignment]
    finally:
        pg_tx.close()
        pg_raw.close()
        sdk.close()


def test_r8_journal_rollback_competing_create_deferred_cache_and_hooks(sdk_factory, tmp_path):
    import threading
    import types
    from contextlib import contextmanager
    from unittest import mock

    from tortoise import live_write as lw
    from tortoise import record_projection as rp
    from tortoise import record_writer as rw
    from tortoise.connectors.analytic_base import StaleSourceRevisionError
    from tortoise.log import EventLog

    class _TxPGliteCursor:
        def __init__(self, inner: _PGliteCursor) -> None:
            self._inner = inner

        @property
        def description(self):
            return self._inner.description

        @property
        def rowcount(self):
            return self._inner.rowcount

        def execute(self, sql: str, params=None):
            self._inner.execute(sql, params)
            return self

        def fetchall(self):
            return self._inner.fetchall()

        def fetchone(self):
            return self._inner.fetchone()

        def close(self) -> None:
            return None

    class _TxPGliteConn:
        def __init__(self, raw: _PGliteRecordConnection) -> None:
            self._raw = raw
            self.in_tx = False

        def _ensure_tx(self) -> None:
            if not self.in_tx:
                self._raw.exec_raw("BEGIN")
                self.in_tx = True

        def cursor(self) -> _TxPGliteCursor:
            self._ensure_tx()
            return _TxPGliteCursor(self._raw.cursor())

        def commit(self) -> None:
            if self.in_tx:
                self._raw.exec_raw("COMMIT")
                self.in_tx = False

        def rollback(self) -> None:
            if self.in_tx:
                self._raw.exec_raw("ROLLBACK")
                self.in_tx = False

        def close(self) -> None:
            if self.in_tx:
                self.rollback()

    # 1) EventLog rollback: non-tail U+2028 preserves ordinals & sidecar inode; tail truncates cleanly; concurrent append never lost.
    j_path = tmp_path / "r8_events.jsonl"
    log = EventLog(j_path)
    assert log.append({"type": "IngestStarted", "event_id": "ev_1", "run_id": "r1"}) == 1
    assert log.append({"type": "IngestStarted", "event_id": "ev_2", "note": "a\u2028b\u2029c"}) == 2
    assert log.append({"type": "IngestStarted", "event_id": "ev_3", "run_id": "r3"}) == 3
    sidecar = log._cache_path(log._lock_key())
    sidecar_ino = sidecar.stat().st_ino
    lw._rollback_uncommitted_journal_event(log, "ev_2")
    recs = log.read_all()
    assert len(recs) == 4
    assert recs[0]["event_id"] == "ev_1"
    assert recs[1] == {"type": "FencedWriteAborted", "aborted_event_id": "ev_2"}
    assert recs[2]["event_id"] == "ev_3"
    assert recs[3] == {"type": "FencedWriteAborted", "aborted_event_id": "ev_2", "rollback_tail": True}
    assert "a\u2028b" not in j_path.read_text(encoding="utf-8")
    assert sidecar.stat().st_ino == sidecar_ino
    assert log.append({"type": "IngestStarted", "event_id": "ev_4", "run_id": "r4"}) == 5
    # replay_plan treats FencedWriteAborted as total NoRecordEffect.
    assert rp.replay_plan([{"type": "FencedWriteAborted", "aborted_event_id": "ev_2"}], org_id=ORG_A, graph_id="g_r8") is not None

    # Tail rollback writes fixed-size in-place FencedWriteAborted tombstone AND appends a streaming tail tombstone (preserving sidecar inode).
    assert log.append({"type": "IngestStarted", "event_id": "ev_5", "note": "tail\u2028line"}) == 6
    size_before_tail_rb = j_path.stat().st_size
    lw._rollback_uncommitted_journal_event(log, "ev_5")
    expected_tail_ev5 = b'{"type":"FencedWriteAborted","aborted_event_id":"ev_5","rollback_tail":true}\n'
    assert j_path.stat().st_size == size_before_tail_rb + len(expected_tail_ev5)
    tail_recs = log.read_all()
    assert len(tail_recs) == 7
    assert tail_recs[5] == {"type": "FencedWriteAborted", "aborted_event_id": "ev_5"}
    assert tail_recs[6] == {"type": "FencedWriteAborted", "aborted_event_id": "ev_5", "rollback_tail": True}
    assert "tail\u2028line" not in j_path.read_text(encoding="utf-8")
    assert sidecar.stat().st_ino == sidecar_ino
    assert log.append({"type": "IngestStarted", "event_id": "ev_6", "run_id": "r6"}) == 8

    # Unlocked EOF peer append racing during rollback survives untouched and invalidates _position_memo.
    import os as _os
    peer_line = b'{"type":"IngestStarted","event_id":"peer_eof","run_id":"p_eof"}\n'
    real_fsync = _os.fsync
    peer_injected = {"done": False}

    def _inject_peer_eof(fd: int) -> None:
        if not peer_injected["done"]:
            peer_injected["done"] = True
            with open(j_path, "ab") as pf:
                pf.write(peer_line)
        return real_fsync(fd)

    with mock.patch.object(_os, "fsync", side_effect=_inject_peer_eof):
        lw._rollback_uncommitted_journal_event(log, "ev_6")
    assert log._position_memo is None
    after_peer_ids = [r.get("event_id") for r in log.read_all()]
    assert "peer_eof" in after_peer_ids
    assert "ev_6" not in after_peer_ids

    # Concurrent append + rollback on real EventLog shares _append_lock: zero lost appends, exact ordinal mapping.
    c_path = tmp_path / "r8_concurrent.jsonl"
    clog = EventLog(c_path)
    assert clog.append({"type": "IngestStarted", "event_id": "c_prior", "run_id": "p"}) == 1
    assert clog.append({"type": "IngestStarted", "event_id": "c_stale", "run_id": "s"}) == 2
    appended_seq: list[int | None] = []
    started = threading.Event()
    errors: list[BaseException] = []

    def _do_rollback():
        try:
            started.wait(timeout=5)
            lw._rollback_uncommitted_journal_event(clog, "c_stale")
        except BaseException as exc:
            errors.append(exc)

    def _do_append():
        try:
            started.set()
            appended_seq.append(clog.append({"type": "IngestStarted", "event_id": "c_conc", "run_id": "ok"}))
        except BaseException as exc:
            errors.append(exc)

    t_rb = threading.Thread(target=_do_rollback)
    t_ap = threading.Thread(target=_do_append)
    t_rb.start()
    t_ap.start()
    t_rb.join(timeout=10)
    t_ap.join(timeout=10)
    assert not errors
    c_recs = clog.read_all()
    ids_present = [r.get("event_id") for r in c_recs]
    assert "c_prior" in ids_present and "c_conc" in ids_present
    assert "c_stale" not in ids_present
    assert appended_seq[0] is not None
    assert c_recs[appended_seq[0] - 1].get("event_id") == "c_conc"

    # Non-EventLog file-backed fallback splits strictly on b"\n" and preserves later lines.
    stub_path = tmp_path / "r8_stub.jsonl"
    stub_path.write_text(
        '{"type":"IngestStarted","event_id":"s1"}\n'
        '{"type":"IngestStarted","event_id":"s2","note":"x\u2028y"}\n'
        '{"type":"IngestStarted","event_id":"s3"}\n',
        encoding="utf-8",
    )
    lw._rollback_uncommitted_journal_event(types.SimpleNamespace(path=stub_path), "s2")
    assert '"FencedWriteAborted"' in stub_path.read_text(encoding="utf-8")
    assert '"s3"' in stub_path.read_text(encoding="utf-8")
    assert 'x\u2028y' not in stub_path.read_text(encoding="utf-8")

    # 2) SDK + real PGlite tests: surviving mutations, competing create, edge repair, deferred cache apply & hooks.
    events_dir = tmp_path / "events_r8"
    events_dir.mkdir()
    sdk = _make_journaled_sdk(sdk_factory, events_dir / "events.jsonl")
    cp = FakeControlPlane(tables={"connectors": []})
    conn = _seed_connector(cp, logical_source_key="synthetic_feed:r8_sdk")
    feed = _SyntheticConnector(cp=cp, sdk=sdk, org_id=ORG_A, connector_id=conn["id"], expected_generation=1)
    pg_raw = _PGliteRecordConnection()
    pg_tx = _TxPGliteConn(pg_raw)
    pg_graph = "g_r8_pg"
    pg_raw.exec_raw(
        f"INSERT INTO public.organizations (id, name, graph_name) VALUES ('{ORG_A}', '{ORG_A}', 'org_{ORG_A}');\n"
        f"INSERT INTO public.graphs (id, org_id, name, namespace) VALUES ('{pg_graph}', '{ORG_A}', '{pg_graph}', 'org_{ORG_A}_{pg_graph}');"
    )
    orig_pg_scope = sdk._pg_record_scope
    orig_scoped_pg = sdk._scoped_pg_record
    orig_write_proj = sdk._write_record_projection
    orig_scope_conn = rp.scope_connection
    fail_next_commit: dict[str, str | bool] = {"fail": False, "mode": "fail"}

    class _FakePgRollbackError(RuntimeError):
        def __init__(self, msg: str, pgcode: str = "40001") -> None:
            super().__init__(msg)
            self.pgcode = pgcode

    class _FlakyCommitConn:
        def __init__(self, inner):
            self._inner = inner

        def cursor(self, *a, **kw):
            return self._inner.cursor(*a, **kw)

        def commit(self):
            if fail_next_commit["fail"]:
                mode = str(fail_next_commit["mode"])
                fail_next_commit["fail"] = False
                fail_next_commit["mode"] = "fail"
                if mode == "lost_ack":
                    self._inner.commit()
                    raise RuntimeError("lost_ack_after_commit")
                if mode == "uncertain":
                    raise RuntimeError("lost_ack_uncertain")
                if mode == "generic_fail":
                    raise RuntimeError("generic_commit_error_r10")
                raise _FakePgRollbackError("simulated_commit_failure_r8", pgcode="40001")
            return self._inner.commit()

        def rollback(self):
            return self._inner.rollback()

        def close(self):
            return self._inner.close()

    flaky_tx = _FlakyCommitConn(pg_tx)

    @contextmanager
    def _r8_scoped_pg(_org_id: str):
        cur = flaky_tx.cursor()
        yield flaky_tx, cur

    def _r8_scope_conn(c, _org_id: str):
        return c.cursor()

    def _r8_write_proj(record, seq, *, journal_skipped=False):
        return rw.write_live_record(
            record,
            durable=True,
            seq=seq,
            tenant=(ORG_A, pg_graph),
            journal_skipped=journal_skipped,
        )

    applied_calls: list[int] = []
    byte_calls: list[tuple[str, int]] = []
    try:
        # 2a) Retirement freshness guard (analytic_base.py:2217)
        r_ret = _make_reading(
            conn["id"], metric_key="m_r8_ret", indicator_slug="m_r8_ret",
            value_props=quantity_props(10, unit="people", quantity_exponent=0),
            payload_hash="hr8-10", logical_source_key="synthetic_feed:r8_sdk",
        )
        res_ret = feed.project_reading_event(reading=r_ret, snapshot_run_id="ret|sr=10", revision=10)
        ret_ev10 = str(res_ret["event_id"])
        ret_ind = str(res_ret["indicator_id"])
        ret_orphan = r_ret.snapshot_key.event_id(11)
        sdk._create_event(
            "revless orphan",
            "measurement",
            _server_id=ret_orphan,
            aboutObject=ret_ind,
            snapshotCoordinate=r_ret.snapshot_key.coordinate(),
            snapshotRunId="orphan_revless",
            payloadHash="hr8-orph",
            quantityMinor=11,
            quantityExponent=0,
            unit="people",
        )
        with pytest.raises(StaleSourceRevisionError, match="stale_predecessor_retire"):
            feed._retire_predecessor_reading(ret_ev10, ret_orphan)

        # 2b) Edge repair on rev-7 event verified at rev-10 (P2 #1).
        from dataclasses import replace as _dc_replace

        r_rep = _dc_replace(
            _make_reading(
                conn["id"], metric_key="m_r8_rep", indicator_slug="m_r8_rep",
                value_props=quantity_props(7, unit="people", quantity_exponent=0),
                payload_hash="hrep-7", logical_source_key="synthetic_feed:r8_sdk",
            ),
            observed_at="2026-12-20T14:00:00Z",
        )
        rep_res = feed.project_reading_event(reading=r_rep, snapshot_run_id="rep|sr=7", revision=7)
        rep_id = str(rep_res["event_id"])
        r_rep_10 = _dc_replace(
            _make_reading(
                conn["id"], metric_key="m_r8_rep", indicator_slug="m_r8_rep",
                value_props=quantity_props(7, unit="people", quantity_exponent=0),
                payload_hash="hrep-7", logical_source_key="synthetic_feed:r8_sdk",
            ),
            observed_at="2026-12-20T16:00:00Z",
        )
        feed.project_reading_event(reading=r_rep_10, snapshot_run_id="rep|sr=10", revision=10)
        assert feed._event_props_by_id(rep_id)["lastVerifiedSourceRevision"] == 10
        assert feed._event_props_by_id(rep_id)["lastVerifiedObservedAt"] == "2026-12-20T16:00:00Z"
        sdk._get_proj().g.query("MATCH (:Source)-[rel:references]->(e:Event {id: $eid}) DELETE rel", params={"eid": rep_id})
        with pytest.raises(StaleSourceRevisionError, match="stale_fenced_repair"):
            feed.project_reading_event(reading=r_rep_10, snapshot_run_id="rep|sr=9", revision=9)
        r_rep_11 = _dc_replace(
            _make_reading(
                conn["id"], metric_key="m_r8_rep", indicator_slug="m_r8_rep",
                value_props=quantity_props(7, unit="people", quantity_exponent=0),
                payload_hash="hrep-7", logical_source_key="synthetic_feed:r8_sdk",
            ),
            observed_at="2026-12-20T17:00:00Z",
        )
        repaired_11 = feed.project_reading_event(reading=r_rep_11, snapshot_run_id="rep|sr=11", revision=11)
        assert repaired_11["event_id"] == rep_id
        ev_rep_after = feed._event_props_by_id(rep_id)
        assert ev_rep_after["sourceRevision"] == 7
        assert ev_rep_after["lastVerifiedSourceRevision"] == 11
        assert ev_rep_after["lastVerifiedObservedAt"] == "2026-12-20T17:00:00Z"
        # Edge restored.
        cnt_rows = sdk._get_proj().g.ro_query(
            "MATCH (:Source)-[:references]->(e:Event {id: $eid}) RETURN count(*)",
            params={"eid": rep_id},
        ).result_set
        assert cnt_rows[0][0] >= 1

        # 2c) Competing create race (Code P1 #2): refuses creating unlinked live sibling.
        r_comp = _make_reading(
            conn["id"], metric_key="m_r8_comp", indicator_slug="m_r8_comp",
            value_props=quantity_props(5, unit="people", quantity_exponent=0),
            payload_hash="hcomp-1", logical_source_key="synthetic_feed:r8_sdk",
        )
        comp_coord = r_comp.snapshot_key.coordinate()
        feed.project_reading_event(reading=r_comp, snapshot_run_id="comp|sr=1", revision=1)
        with pytest.raises(StaleSourceRevisionError, match="concurrent_live_reading_exists"):
            feed._next_unused_event_revision(r_comp.snapshot_key, 1, allow_live_coordinate=False)
        with pytest.raises(StaleSourceRevisionError, match="stale_fenced_create_live_exists"):
            sdk._fenced_create_event(
                "competing live",
                "measurement",
                _server_id=r_comp.snapshot_key.event_id(2),
                aboutObject=ret_ind,
                fencing_coordinate=comp_coord,
                fencing_revision=2,
                snapshotCoordinate=comp_coord,
                sourceRevision=2,
                snapshotRunId="comp|sr=2",
                payloadHash="hcomp-2",
                quantityMinor=6,
                quantityExponent=0,
                unit="people",
            )
        assert feed._live_reading_props(comp_coord) is not None
        with pytest.raises(StaleSourceRevisionError, match="stale_fenced_supersede_predecessor_not_live"):
            sdk._fenced_create_event(
                "bad sup",
                "measurement",
                _server_id=r_comp.snapshot_key.event_id(3),
                aboutObject=ret_ind,
                fencing_coordinate=comp_coord,
                fencing_revision=3,
                supersedesEventId="missing_pred_r8",
                snapshotCoordinate=comp_coord,
                sourceRevision=3,
                snapshotRunId="comp|sr=3",
                payloadHash="hcomp-3",
                quantityMinor=7,
                quantityExponent=0,
                unit="people",
            )
        # Test P1 #1: existing RETRACTED (terminal) predecessor must ALSO be rejected as not live.
        retracted_pred_id = r_comp.snapshot_key.event_id(4)
        sdk._create_event(
            "dead pred",
            "measurement",
            _server_id=retracted_pred_id,
            aboutObject=ret_ind,
            status="retracted",
            snapshotCoordinate=comp_coord,
            sourceRevision=2,
            snapshotRunId="comp|sr=2",
            payloadHash="hcomp-dead",
            quantityMinor=4,
            quantityExponent=0,
            unit="people",
        )
        with pytest.raises(StaleSourceRevisionError, match="stale_fenced_supersede_predecessor_not_live"):
            sdk._fenced_create_event(
                "bad sup retracted",
                "measurement",
                _server_id=r_comp.snapshot_key.event_id(5),
                aboutObject=ret_ind,
                fencing_coordinate=comp_coord,
                fencing_revision=5,
                supersedesEventId=retracted_pred_id,
                snapshotCoordinate=comp_coord,
                sourceRevision=5,
                snapshotRunId="comp|sr=5",
                payloadHash="hcomp-5",
                quantityMinor=8,
                quantityExponent=0,
                unit="people",
            )

        # 2d) Real PGlite tests: record-type filter, PG-only occupied rev ID, deferred cache apply & post-commit hooks.
        sdk._pg_record_scope = lambda: (ORG_A, pg_graph)  # type: ignore[method-assign]
        sdk._scoped_pg_record = _r8_scoped_pg  # type: ignore[method-assign]
        sdk._write_record_projection = _r8_write_proj  # type: ignore[method-assign]
        rp.scope_connection = _r8_scope_conn  # type: ignore[assignment]
        with (
            mock.patch.object(rw, "record_dsn", return_value="postgresql://localhost/unused"),
            mock.patch.object(rw, "_default_connect", side_effect=AssertionError("must reuse borrowed analytic tx")),
            mock.patch.object(rw, "_count_write_applied", side_effect=lambda: applied_calls.append(1)),
            mock.patch.object(rw, "_record_written_bytes", side_effect=lambda oid, w: byte_calls.append((oid, getattr(w, "bytes_written", 0)))),
        ):
            # Record-type filter (sdk.py:83577): auto-generated ID with aboutObject succeeds.
            auto_coord = "r8_auto_coord"
            auto_res = sdk._fenced_create_event(
                "auto id r8",
                "measurement",
                aboutObject=ret_ind,
                fencing_coordinate=auto_coord,
                fencing_revision=1,
                snapshotCoordinate=auto_coord,
                sourceRevision=1,
                snapshotRunId="auto|sr=1",
                payloadHash="h-auto",
                quantityMinor=1,
                quantityExponent=0,
                unit="people",
            )
            assert auto_res.get("id")
            assert len(applied_calls) >= 1 and len(byte_calls) >= 1

            # PG-only occupied revision ID (analytic_base.py:2206).
            r_occ = _make_reading(
                conn["id"], metric_key="m_r8_occ", indicator_slug="m_r8_occ",
                value_props=quantity_props(7, unit="people", quantity_exponent=0),
                payload_hash="hocc-7", logical_source_key="synthetic_feed:r8_sdk",
            )
            occ_id = r_occ.snapshot_key.event_id(7)
            sdk._fenced_create_event(
                "occ r7",
                "measurement",
                _server_id=occ_id,
                aboutObject=ret_ind,
                fencing_coordinate=r_occ.snapshot_key.coordinate(),
                fencing_revision=7,
                snapshotCoordinate=r_occ.snapshot_key.coordinate(),
                sourceRevision=7,
                snapshotRunId="occ|sr=7",
                payloadHash="hocc-7",
                status="deprecated",
                quantityMinor=7,
                quantityExponent=0,
                unit="people",
            )
            sdk._get_proj().g.query("MATCH (e:Event {id: $eid}) DETACH DELETE e", params={"eid": occ_id})
            assert feed._event_props_by_id(occ_id) is None
            assert feed._next_unused_event_revision(r_occ.snapshot_key, 7) == 8

            # Commit-failure rollback on _fenced_create_event: no FalkorDB node, no journal line, no hooks; retry succeeds.
            r_cf = _make_reading(
                conn["id"], metric_key="m_r8_cf", indicator_slug="m_r8_cf",
                value_props=quantity_props(9, unit="people", quantity_exponent=0),
                payload_hash="hcf-1", logical_source_key="synthetic_feed:r8_sdk",
            )
            cf_id = r_cf.snapshot_key.event_id(1)
            before_a, before_b = len(applied_calls), len(byte_calls)
            fail_next_commit["fail"] = True
            with pytest.raises(RuntimeError, match="simulated_commit_failure_r8"):
                sdk._fenced_create_event(
                    "cf create",
                    "measurement",
                    _server_id=cf_id,
                    aboutObject=ret_ind,
                    fencing_coordinate=r_cf.snapshot_key.coordinate(),
                    fencing_revision=1,
                    snapshotCoordinate=r_cf.snapshot_key.coordinate(),
                    sourceRevision=1,
                    snapshotRunId="cf|sr=1",
                    payloadHash="hcf-1",
                    quantityMinor=9,
                    quantityExponent=0,
                    unit="people",
                )
            assert feed._event_props_by_id(cf_id) is None
            assert cf_id not in (events_dir / "events.jsonl").read_text(encoding="utf-8")
            assert len(applied_calls) == before_a
            assert len(byte_calls) == before_b
            # Retry succeeds and runs post-commit hooks.
            sdk._fenced_create_event(
                "cf create",
                "measurement",
                _server_id=cf_id,
                aboutObject=ret_ind,
                fencing_coordinate=r_cf.snapshot_key.coordinate(),
                fencing_revision=1,
                snapshotCoordinate=r_cf.snapshot_key.coordinate(),
                sourceRevision=1,
                snapshotRunId="cf|sr=1",
                payloadHash="hcf-1",
                quantityMinor=9,
                quantityExponent=0,
                unit="people",
            )
            assert feed._event_props_by_id(cf_id) is not None
            assert len(applied_calls) > before_a
            assert len(byte_calls) > before_b

            # Commit-failure rollback on _fenced_update_event (SQLSTATE 40001): neutralizes journal line, skips hooks/cache.
            before_ua, before_ub = len(applied_calls), len(byte_calls)
            j_before_upd_rb = (events_dir / "events.jsonl").read_text(encoding="utf-8")
            fail_next_commit["fail"] = True
            fail_next_commit["mode"] = "fail"
            with pytest.raises(_FakePgRollbackError, match="simulated_commit_failure_r8"):
                sdk._fenced_update_event(
                    cf_id,
                    fencing_coordinate=r_cf.snapshot_key.coordinate(),
                    fencing_revision=10,
                    fencing_mode="strict_lt",
                    lastVerifiedSourceRevision=10,
                    lastVerifiedObservedAt="2026-12-20T16:00:00Z",
                )
            assert feed._event_props_by_id(cf_id).get("lastVerifiedSourceRevision") is None
            j_after_upd_rb = (events_dir / "events.jsonl").read_text(encoding="utf-8")
            assert j_after_upd_rb.count("FencedWriteAborted") > j_before_upd_rb.count("FencedWriteAborted")
            assert len(applied_calls) == before_ua
            assert len(byte_calls) == before_ub

            # Generic RuntimeError with 0 PG rows treats commit as uncertain (preserves journal, skips hooks/cache, re-raises).
            r_gen = _make_reading(
                conn["id"], metric_key="m_r10_gen", indicator_slug="m_r10_gen",
                value_props=quantity_props(4, unit="people", quantity_exponent=0),
                payload_hash="hgen-1", logical_source_key="synthetic_feed:r8_sdk",
            )
            gen_id = r_gen.snapshot_key.event_id(1)
            fail_next_commit["fail"] = True
            fail_next_commit["mode"] = "generic_fail"
            with pytest.raises(RuntimeError, match="generic_commit_error_r10"):
                sdk._fenced_create_event(
                    "gen fail create",
                    "measurement",
                    _server_id=gen_id,
                    aboutObject=ret_ind,
                    fencing_coordinate=r_gen.snapshot_key.coordinate(),
                    fencing_revision=1,
                    snapshotCoordinate=r_gen.snapshot_key.coordinate(),
                    sourceRevision=1,
                    snapshotRunId="gen|sr=1",
                    payloadHash="hgen-1",
                    quantityMinor=4,
                    quantityExponent=0,
                    unit="people",
                )
            assert gen_id in (events_dir / "events.jsonl").read_text(encoding="utf-8")
            assert feed._event_props_by_id(gen_id) is None
            assert len(applied_calls) == before_ua
            assert len(byte_calls) == before_ub

            # Generic RuntimeError on update with 0 matching PG changes treats commit as uncertain (preserves journal).
            j_before_gen_u = (events_dir / "events.jsonl").read_text(encoding="utf-8")
            fail_next_commit["fail"] = True
            fail_next_commit["mode"] = "generic_fail"
            with pytest.raises(RuntimeError, match="generic_commit_error_r10"):
                sdk._fenced_update_event(
                    cf_id,
                    fencing_coordinate=r_cf.snapshot_key.coordinate(),
                    fencing_revision=10,
                    fencing_mode="strict_lt",
                    lastVerifiedSourceRevision=10,
                    lastVerifiedObservedAt="2026-12-20T16:00:00Z",
                )
            j_after_gen_u = (events_dir / "events.jsonl").read_text(encoding="utf-8")
            assert j_after_gen_u.count("FencedWriteAborted") == j_before_gen_u.count("FencedWriteAborted")
            assert feed._event_props_by_id(cf_id).get("lastVerifiedSourceRevision") is None
            assert len(applied_calls) == before_ua
            assert len(byte_calls) == before_ub

            sdk._fenced_update_event(
                cf_id,
                fencing_coordinate=r_cf.snapshot_key.coordinate(),
                fencing_revision=10,
                fencing_mode="strict_lt",
                lastVerifiedSourceRevision=10,
                lastVerifiedObservedAt="2026-12-20T16:00:00Z",
            )
            ev_cf_after = feed._event_props_by_id(cf_id)
            assert ev_cf_after.get("lastVerifiedSourceRevision") == 10
            assert ev_cf_after.get("lastVerifiedObservedAt") == "2026-12-20T16:00:00Z"
            assert len(applied_calls) > before_ua
            assert len(byte_calls) > before_ub

            # ── R9 Code Review regression tests (P1 #1..#4, P2 #5..#6) ──
            # P1 #1: Rollback lock timeout must fail closed (never silently suppressed).
            import tortoise.log as _tlog
            r_lk = _make_reading(
                conn["id"], metric_key="m_r9_lk", indicator_slug="m_r9_lk",
                value_props=quantity_props(1, unit="people", quantity_exponent=0),
                payload_hash="hlk-1", logical_source_key="synthetic_feed:r8_sdk",
            )
            fail_next_commit["fail"] = True
            fail_next_commit["mode"] = "fail"
            with (
                mock.patch.object(_tlog, "_lock_exclusive", return_value=False),
                pytest.raises(RuntimeError, match=r"journal_rollback_failed.*journal_rollback_lock_timeout"),
            ):
                sdk._fenced_create_event(
                    "lk timeout",
                    "measurement",
                    _server_id=r_lk.snapshot_key.event_id(1),
                    aboutObject=ret_ind,
                    fencing_coordinate=r_lk.snapshot_key.coordinate(),
                    fencing_revision=1,
                    snapshotCoordinate=r_lk.snapshot_key.coordinate(),
                    sourceRevision=1,
                    snapshotRunId="lk|sr=1",
                    payloadHash="hlk-1",
                    quantityMinor=1,
                    quantityExponent=0,
                    unit="people",
                )

            # P1 #2a: Ambiguous commit where PG ACTUALLY committed (lost ack) confirms commit,
            # does NOT raise, preserves journal, runs hooks & deferred cache apply ONCE, and returns res.
            r_ack = _make_reading(
                conn["id"], metric_key="m_r9_ack", indicator_slug="m_r9_ack",
                value_props=quantity_props(2, unit="people", quantity_exponent=0),
                payload_hash="hack-1", logical_source_key="synthetic_feed:r8_sdk",
            )
            ack_id = r_ack.snapshot_key.event_id(1)
            ack_a, ack_b = len(applied_calls), len(byte_calls)
            fail_next_commit["fail"] = True
            fail_next_commit["mode"] = "lost_ack"
            ack_res = sdk._fenced_create_event(
                "ack lost",
                "measurement",
                _server_id=ack_id,
                aboutObject=ret_ind,
                fencing_coordinate=r_ack.snapshot_key.coordinate(),
                fencing_revision=1,
                snapshotCoordinate=r_ack.snapshot_key.coordinate(),
                sourceRevision=1,
                snapshotRunId="ack|sr=1",
                payloadHash="hack-1",
                quantityMinor=2,
                quantityExponent=0,
                unit="people",
            )
            assert ack_res.get("id") == ack_id
            assert ack_id in (events_dir / "events.jsonl").read_text(encoding="utf-8")
            assert feed._event_props_by_id(ack_id) is not None
            assert len(applied_calls) == ack_a + 2
            assert len(byte_calls) == ack_b + 2

            # lost_ack on _fenced_update_event (seq != None) also confirms, runs hooks/cache once, returns res.
            ack_ua, ack_ub = len(applied_calls), len(byte_calls)
            fail_next_commit["fail"] = True
            fail_next_commit["mode"] = "lost_ack"
            ack_upd_res = sdk._fenced_update_event(
                ack_id,
                fencing_coordinate=r_ack.snapshot_key.coordinate(),
                fencing_revision=2,
                fencing_mode="strict_lt",
                lastVerifiedSourceRevision=2,
                lastVerifiedObservedAt="2026-12-20T17:00:00Z",
            )
            assert ack_upd_res.get("lastVerifiedSourceRevision") == 2
            assert feed._event_props_by_id(ack_id).get("lastVerifiedSourceRevision") == 2
            assert len(applied_calls) == ack_ua + 1
            assert len(byte_calls) == ack_ub + 1

            # seq = None lost_ack on BOTH create and update confirms via public.event prop match.
            orig_reconcile = sdk._reconcile_ambiguous_pg_commit

            def _null_seq_reconcile(oid, gid, entries, **kw):
                return orig_reconcile(oid, gid, [(None, eid, ev) for _, eid, ev in entries], **kw)

            r_ack_n = _make_reading(
                conn["id"], metric_key="m_r10_ack_null", indicator_slug="m_r10_ack_null",
                value_props=quantity_props(5, unit="people", quantity_exponent=0),
                payload_hash="hack-null", logical_source_key="synthetic_feed:r8_sdk",
            )
            ack_null_id = r_ack_n.snapshot_key.event_id(1)
            with mock.patch.object(sdk, "_reconcile_ambiguous_pg_commit", side_effect=_null_seq_reconcile):
                n_a, n_b = len(applied_calls), len(byte_calls)
                fail_next_commit["fail"] = True
                fail_next_commit["mode"] = "lost_ack"
                null_c_res = sdk._fenced_create_event(
                    "ack lost null seq",
                    "measurement",
                    _server_id=ack_null_id,
                    aboutObject=ret_ind,
                    fencing_coordinate=r_ack_n.snapshot_key.coordinate(),
                    fencing_revision=1,
                    snapshotCoordinate=r_ack_n.snapshot_key.coordinate(),
                    sourceRevision=1,
                    snapshotRunId="ackn|sr=1",
                    payloadHash="hack-null",
                    startedAt="2026-12-20T00:00:00Z",
                    quantityMinor=5,
                    quantityExponent=0,
                    unit="people",
                )
                assert null_c_res.get("id") == ack_null_id
                assert feed._event_props_by_id(ack_null_id) is not None
                assert len(applied_calls) == n_a + 2 and len(byte_calls) == n_b + 2

                nu_a, nu_b = len(applied_calls), len(byte_calls)
                fail_next_commit["fail"] = True
                fail_next_commit["mode"] = "lost_ack"
                null_u_res = sdk._fenced_update_event(
                    ack_null_id,
                    fencing_coordinate=r_ack_n.snapshot_key.coordinate(),
                    fencing_revision=3,
                    fencing_mode="strict_lt",
                    lastVerifiedSourceRevision=3,
                    lastVerifiedObservedAt="2026-12-20T18:00:00Z",
                )
                assert null_u_res.get("lastVerifiedSourceRevision") == 3
                assert feed._event_props_by_id(ack_null_id).get("lastVerifiedSourceRevision") == 3
                assert len(applied_calls) == nu_a + 1 and len(byte_calls) == nu_b + 1

            # Verify seq=None reconciliation rejects mismatched props (never falsely reports committed).
            assert orig_reconcile(
                ORG_A,
                pg_graph,
                [(None, "j_miss", {"type": "EntityMutated"})],
                orig_exc=RuntimeError("ambiguous"),
                target_event_id=ack_null_id,
                expected_event_props={"lastVerifiedSourceRevision": 99},
            ) == "uncertain"
            assert orig_reconcile(
                ORG_A,
                pg_graph,
                [(None, "j_miss", {"type": "EntityMutated"})],
                orig_exc=_FakePgRollbackError("aborted", pgcode="40001"),
                target_event_id=ack_null_id,
                expected_event_props={"lastVerifiedSourceRevision": 99},
            ) == "uncommitted"

            # P1 #2b: Uncertain commit (reconciliation DB error) PRESERVES journal entry.
            r_unc = _make_reading(
                conn["id"], metric_key="m_r9_unc", indicator_slug="m_r9_unc",
                value_props=quantity_props(3, unit="people", quantity_exponent=0),
                payload_hash="hunc-1", logical_source_key="synthetic_feed:r8_sdk",
            )
            unc_id = r_unc.snapshot_key.event_id(1)
            unc_in_reconcile = {"arm": False}

            class _UncConn:
                def __init__(self, inner):
                    self._inner = inner

                def cursor(self, *a, **kw):
                    return self._inner.cursor(*a, **kw)

                def commit(self):
                    unc_in_reconcile["arm"] = True
                    raise RuntimeError("lost_ack_uncertain")

                def rollback(self):
                    return self._inner.rollback()

                def close(self):
                    return self._inner.close()

            unc_tx = _UncConn(pg_tx)

            @contextmanager
            def _r9_uncertain_scoped_pg(_oid: str):
                if unc_in_reconcile["arm"]:
                    raise RuntimeError("reconcile_db_down")
                cur = unc_tx.cursor()
                yield unc_tx, cur

            sdk._scoped_pg_record = _r9_uncertain_scoped_pg  # type: ignore[method-assign]
            try:
                with pytest.raises(RuntimeError, match="lost_ack_uncertain"):
                    sdk._fenced_create_event(
                        "uncertain commit",
                        "measurement",
                        _server_id=unc_id,
                        aboutObject=ret_ind,
                        fencing_coordinate=r_unc.snapshot_key.coordinate(),
                        fencing_revision=1,
                        snapshotCoordinate=r_unc.snapshot_key.coordinate(),
                        sourceRevision=1,
                        snapshotRunId="unc|sr=1",
                        payloadHash="hunc-1",
                        quantityMinor=3,
                        quantityExponent=0,
                        unit="people",
                    )
            finally:
                sdk._scoped_pg_record = _r8_scoped_pg  # type: ignore[method-assign]
            assert unc_id in (events_dir / "events.jsonl").read_text(encoding="utf-8")
            import contextlib as _ctxlib
            with _ctxlib.suppress(Exception):
                pg_tx.rollback()

            # Uncertain reconciliation DB error on _fenced_update_event preserves journal line and skips FalkorDB write.
            unc_in_reconcile["arm"] = False
            j_before_unc_u = (events_dir / "events.jsonl").read_text(encoding="utf-8")
            sdk._scoped_pg_record = _r9_uncertain_scoped_pg  # type: ignore[method-assign]
            try:
                with pytest.raises(RuntimeError, match="lost_ack_uncertain"):
                    sdk._fenced_update_event(
                        ack_null_id,
                        fencing_coordinate=r_ack_n.snapshot_key.coordinate(),
                        fencing_revision=4,
                        fencing_mode="strict_lt",
                        lastVerifiedSourceRevision=4,
                        lastVerifiedObservedAt="2026-12-20T19:00:00Z",
                    )
            finally:
                sdk._scoped_pg_record = _r8_scoped_pg  # type: ignore[method-assign]
            assert (events_dir / "events.jsonl").read_text(encoding="utf-8").count("FencedWriteAborted") == j_before_unc_u.count("FencedWriteAborted")
            assert feed._event_props_by_id(ack_null_id).get("lastVerifiedSourceRevision") == 3
            with _ctxlib.suppress(Exception):
                pg_tx.rollback()

            # P1 #3: Failed edge repair (event_id_override) must NOT retract the existing valid reading.
            r_rep = _make_reading(
                conn["id"], metric_key="m_r9_rep", indicator_slug="m_r9_rep",
                value_props=quantity_props(10, unit="people", quantity_exponent=0),
                payload_hash="hrep-1", logical_source_key="synthetic_feed:r8_sdk",
            )
            rep_id = feed._create_reading_event(
                reading=r_rep, snapshot_run_id="rep|sr=7", revision=1, indicator_id=ret_ind,
                supersedes_event_id=None,
            )
            sdk._fenced_update_event(
                rep_id,
                fencing_coordinate=r_rep.snapshot_key.coordinate(),
                fencing_revision=10,
                fencing_mode="strict_lt",
                lastVerifiedSourceRevision=10,
                lastVerifiedObservedAt="2026-12-20T16:00:00Z",
            )
            with (
                mock.patch.object(feed, "_after_create_reading_event", side_effect=RuntimeError("repair_hook_failed")),
                pytest.raises(RuntimeError, match="repair_hook_failed"),
            ):
                feed._create_reading_event(
                    reading=r_rep,
                    snapshot_run_id="rep|sr=7",
                    revision=1,
                    indicator_id=ret_ind,
                    supersedes_event_id=None,
                    event_id_override=rep_id,
                    fencing_revision_override=11,
                )
            rep_after = feed._event_props_by_id(rep_id)
            assert rep_after is not None and not sdk._is_event_terminal_or_superseded(rep_after)

            # P1 #4a: Concurrent rev-11 (18:00) committed before rev-12 (17:00) obtains fence preserves 18:00.
            sdk._fenced_update_event(
                rep_id,
                fencing_coordinate=r_rep.snapshot_key.coordinate(),
                fencing_revision=11,
                fencing_mode="strict_lt",
                lastVerifiedSourceRevision=11,
                lastVerifiedObservedAt="2026-12-20T18:00:00Z",
            )
            sdk._fenced_update_event(
                rep_id,
                fencing_coordinate=r_rep.snapshot_key.coordinate(),
                fencing_revision=12,
                fencing_mode="strict_lt",
                lastVerifiedSourceRevision=12,
                lastVerifiedObservedAt="2026-12-20T17:00:00Z",
            )
            rep_obs_after = feed._event_props_by_id(rep_id)
            assert rep_obs_after.get("lastVerifiedSourceRevision") == 12
            assert rep_obs_after.get("lastVerifiedObservedAt") == "2026-12-20T18:00:00Z"

            # P1 #4b: _analytic_coord_events_snapshot preserves max observed timestamp even when pg_eff >= graph_eff.
            cur_m = pg_tx.cursor()
            cur_m.execute(
                "UPDATE public.event SET props = jsonb_set(jsonb_set(props, '{lastVerifiedSourceRevision}', '12'::jsonb), '{lastVerifiedObservedAt}', '\"2026-12-20T17:00:00Z\"'::jsonb) "
                "WHERE org_id = %s AND graph_id = %s AND node_key = %s",
                (ORG_A, pg_graph, rep_id),
            )
            pg_tx.commit()
            sdk._get_proj().g.query(
                "MATCH (e:Event {id:$eid}) SET e.lastVerifiedSourceRevision = 11, e.lastVerifiedObservedAt = '2026-12-20T18:00:00Z'",
                params={"eid": rep_id},
            )
            merged_snap = sdk._analytic_coord_events_snapshot(r_rep.snapshot_key.coordinate())
            merged_rep = next(ev for ev in merged_snap if str(ev.get("id") or ev.get("eventId") or "") == rep_id)
            assert merged_rep.get("lastVerifiedSourceRevision") == 12
            assert merged_rep.get("lastVerifiedObservedAt") == "2026-12-20T18:00:00Z"

            # P2 #5 (FakeControlPlane insert trigger generation match).
            cp_gen = FakeControlPlane(tables={"connectors": [], "connector_snapshot_runs": []})
            c_gen = cp_gen.query(
                "connector_snapshot_runs",
                method="GET",
            )
            assert c_gen == []
            cp_gen.tables["connectors"].append({
                "id": "c_gen_rot", "org_id": ORG_A, "source_type": "synthetic_feed",
                "config_generation": 2, "logical_source_key": "synthetic_feed:B",
            })
            ins_hist = cp_gen.query(
                "connector_snapshot_runs",
                method="POST",
                json_body={
                    "org_id": ORG_A, "connector_id": "c_gen_rot", "config_generation": 1,
                    "provider": "synthetic_feed", "status": "committed",
                    "watermark_cursor_snapshot": {"source_revision": 55},
                },
            )
            assert not (ins_hist[0] if isinstance(ins_hist, list) else ins_hist).get("logical_source_key")

            # P2 #6: _RESERVED_READING_KEYS rejects lastVerifiedObservedAt and retractedObservedAt.
            from tortoise.connectors.analytic_base import _validate_reading_value_props
            for reserved_k in ("lastVerifiedObservedAt", "retractedObservedAt"):
                with pytest.raises(ValueError, match=reserved_k):
                    _validate_reading_value_props({reserved_k: "2026-12-20T16:00:00Z"})

            # ── R10 Code Review regression tests (P1 #4 repair timestamp, P1 #5 deferred cache fence, stale-gen fail RPC) ──
            # P1 #4: Edge repair with older observedAt (17:00) preserves existing 18:00 timestamp.
            r_rts_18 = _dc_replace(
                _make_reading(
                    conn["id"], metric_key="m_r10_rts", indicator_slug="m_r10_rts",
                    value_props=quantity_props(15, unit="people", quantity_exponent=0),
                    payload_hash="hrts-15", logical_source_key="synthetic_feed:r8_sdk",
                ),
                observed_at="2026-12-20T18:00:00Z",
            )
            with mock.patch("tortoise.connectors.analytic_base._ensure_indicator", return_value=ret_ind):
                rts_res = feed.project_reading_event(reading=r_rts_18, snapshot_run_id="rts|sr=7", revision=7)
                rts_id = str(rts_res["event_id"])
                sdk._get_proj().g.query("MATCH (:Source)-[rel:references]->(e:Event {id: $eid}) DELETE rel", params={"eid": rts_id})
                r_rts_17 = _dc_replace(r_rts_18, observed_at="2026-12-20T17:00:00Z")
                feed.project_reading_event(reading=r_rts_17, snapshot_run_id="rts|sr=8", revision=8)
            rts_after = feed._event_props_by_id(rts_id)
            assert rts_after.get("observedAt") == "2026-12-20T18:00:00Z"

            # P1 #5a: Cross-process stale deferred _apply_update_to_cache (rev 11 / 17:00) after concurrent rev 12 / 19:00 keeps 12/19:00.
            r_df = _make_reading(
                conn["id"], metric_key="m_r10_df", indicator_slug="m_r10_df",
                value_props=quantity_props(20, unit="people", quantity_exponent=0),
                payload_hash="hdf-20", logical_source_key="synthetic_feed:r8_sdk",
            )
            with mock.patch("tortoise.connectors.analytic_base._ensure_indicator", return_value=ret_ind):
                df_id = str(feed.project_reading_event(reading=r_df, snapshot_run_id="df|sr=1", revision=1)["event_id"])
            race_fired = {"done": False}

            def _sim_peer_rev12() -> None:
                applied_calls.append(1)
                if not race_fired["done"]:
                    race_fired["done"] = True
                    sdk._get_proj().g.query(
                        "MATCH (e:Event {id: $eid}) SET e.lastVerifiedSourceRevision = 12, e.lastVerifiedObservedAt = '2026-12-20T19:00:00Z'",
                        params={"eid": df_id},
                    )

            with mock.patch.object(rw, "_count_write_applied", side_effect=_sim_peer_rev12):
                sdk._fenced_update_event(
                    df_id,
                    fencing_coordinate=r_df.snapshot_key.coordinate(),
                    fencing_revision=11,
                    fencing_mode="strict_lt",
                    lastVerifiedSourceRevision=11,
                    lastVerifiedObservedAt="2026-12-20T17:00:00Z",
                )
            df_after = feed._event_props_by_id(df_id)
            assert df_after.get("lastVerifiedSourceRevision") == 12
            assert df_after.get("lastVerifiedObservedAt") == "2026-12-20T19:00:00Z"

            # P1 #5b: Cross-process stale deferred allow_same_id_repair skips _apply_fn() when graph node moved to rev 12.
            repair_race = {"done": False}

            def _sim_peer_repair_rev12() -> None:
                applied_calls.append(1)
                if not repair_race["done"]:
                    repair_race["done"] = True
                    sdk._get_proj().g.query(
                        "MATCH (e:Event {id: $eid}) SET e.lastVerifiedSourceRevision = 12, e.lastVerifiedObservedAt = '2026-12-20T20:00:00Z'",
                        params={"eid": rts_id},
                    )

            with mock.patch.object(rw, "_count_write_applied", side_effect=_sim_peer_repair_rev12):
                sdk._fenced_create_event(
                    "rts repair race",
                    "measurement",
                    _server_id=rts_id,
                    aboutObject=ret_ind,
                    fencing_coordinate=r_rts_18.snapshot_key.coordinate(),
                    fencing_revision=9,
                    allow_same_id_repair=True,
                    snapshotCoordinate=r_rts_18.snapshot_key.coordinate(),
                    sourceRevision=7,
                    lastVerifiedSourceRevision=9,
                    observedAt="2026-12-20T17:00:00Z",
                    lastVerifiedObservedAt="2026-12-20T17:00:00Z",
                    snapshotRunId="rts|sr=7",
                    payloadHash="hrts-15",
                    quantityMinor=15,
                    quantityExponent=0,
                    unit="people",
                )
            rts_raced_after = feed._event_props_by_id(rts_id)
            assert rts_raced_after.get("lastVerifiedSourceRevision") == 12
            assert rts_raced_after.get("lastVerifiedObservedAt") == "2026-12-20T20:00:00Z"

            # Shared Wave A P2 #3: FakeControlPlane fail_connector_snapshot_run cleans up stale-gen running run without touching bumped connector.
            cp_sg = FakeControlPlane(tables={
                "connectors": [{
                    "id": "c_sg_1", "org_id": ORG_A, "source_type": "synthetic_feed",
                    "config_generation": 4, "sync_status": "idle", "last_error": None,
                }],
                "connector_snapshot_runs": [{
                    "run_id": "run_sg_3", "org_id": ORG_A, "connector_id": "c_sg_1",
                    "config_generation": 3, "status": "running", "period_start": "2026-12-01T00:00:00Z",
                }],
            })
            forged_sg = cp_sg.rpc("fail_connector_snapshot_run", {
                "p_org_id": ORG_A, "p_connector_id": "c_sg_1", "p_run_id": "run_sg_3",
                "p_expected_config_generation": 99, "p_error": "forged",
            }, representation=True)
            assert forged_sg["failed"] is False and forged_sg["reason"] == "stale_config_generation"
            assert cp_sg.tables["connector_snapshot_runs"][0]["status"] == "running"
            stale_sg = cp_sg.rpc("fail_connector_snapshot_run", {
                "p_org_id": ORG_A, "p_connector_id": "c_sg_1", "p_run_id": "run_sg_3",
                "p_expected_config_generation": 3, "p_error": "bumped",
            }, representation=True)
            assert stale_sg["failed"] is True and stale_sg["connector_marked_error"] is False
            assert stale_sg["stale_config_generation"] is True and stale_sg["actual_config_generation"] == 4
            assert cp_sg.tables["connector_snapshot_runs"][0]["status"] == "failed"
            assert cp_sg.tables["connectors"][0]["config_generation"] == 4
            assert cp_sg.tables["connectors"][0]["sync_status"] == "idle"
            assert cp_sg.tables["connectors"][0]["last_error"] is None

            # ── Track 1 R4 regression tests (Code P1 #1-#4, P2 #1-#2, Test P1/P2 mutant kills) ──
            # 1) _SNAPSHOT_RUN_SELECT includes logical_source_key (paired Wave A P2 #1).
            from tortoise import supabase_control as _sc_r4
            assert "logical_source_key" in _sc_r4._SNAPSHOT_RUN_SELECT

            # 2) Bounded refcounted _analytic_fencing_lock leaves registry empty after release (Code P2 #1).
            from tortoise import sdk as _sdk_mod_r4
            for _i_lk in range(100):
                with _sdk_mod_r4._analytic_fencing_lock("g_r4_lk", f"coord_r4_{_i_lk}"):
                    assert ("g_r4_lk", f"coord_r4_{_i_lk}") in _sdk_mod_r4._ANALYTIC_FENCING_LOCKS
            assert len(_sdk_mod_r4._ANALYTIC_FENCING_LOCKS) == 0

            # 3) Short 34-byte minimal-tombstone fallback + tail streaming abort in BOTH EventLog and live_write stub (Test P2 / R13).
            short_log_path = tmp_path / "r4_short_log.jsonl"
            short_log = EventLog(short_log_path)
            short_log_path.write_bytes(b'{"type":"X","event_id":"short_r4"}\n')
            sz_short_log = short_log_path.stat().st_size
            assert lw._rollback_uncommitted_journal_event(short_log, "short_r4") is True
            expected_short_tail = b'{"type":"FencedWriteAborted","aborted_event_id":"short_r4","rollback_tail":true}\n'
            assert short_log_path.stat().st_size == sz_short_log + len(expected_short_tail)
            short_log_recs = short_log.read_all()
            assert len(short_log_recs) == 2
            assert short_log_recs[0] == {"type": "FencedWriteAborted"}
            assert short_log_recs[1] == {"type": "FencedWriteAborted", "aborted_event_id": "short_r4", "rollback_tail": True}

            short_stub_path = tmp_path / "r4_short_stub.jsonl"
            short_stub_path.write_bytes(
                b'{"type":"IngestStarted","event_id":"keep_0"}\n'
                b'{"type":"X","event_id":"short_r4"}\n'
            )
            sz_short_stub = short_stub_path.stat().st_size
            assert lw._rollback_uncommitted_journal_event(types.SimpleNamespace(path=short_stub_path), "short_r4") is True
            assert short_stub_path.stat().st_size == sz_short_stub + len(expected_short_tail)
            short_stub_lines = [json.loads(ln) for ln in short_stub_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            assert len(short_stub_lines) == 3
            assert short_stub_lines[0]["event_id"] == "keep_0"
            assert short_stub_lines[1] == {"type": "FencedWriteAborted"}
            assert short_stub_lines[2] == {"type": "FencedWriteAborted", "aborted_event_id": "short_r4", "rollback_tail": True}

            tail_stub_path = tmp_path / "r4_tail_stub.jsonl"
            tail_stub_path.write_bytes(
                b'{"type":"IngestStarted","event_id":"t_keep"}\n'
                b'{"type":"IngestStarted","event_id":"t_tail_r4","note":"abcdef"}\n'
            )
            sz_tail_stub = tail_stub_path.stat().st_size
            assert lw._rollback_uncommitted_journal_event(types.SimpleNamespace(path=tail_stub_path), "t_tail_r4") is True
            expected_stub_tail = b'{"type":"FencedWriteAborted","aborted_event_id":"t_tail_r4","rollback_tail":true}\n'
            assert tail_stub_path.stat().st_size == sz_tail_stub + len(expected_stub_tail)
            tail_stub_lines = [json.loads(ln) for ln in tail_stub_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            assert len(tail_stub_lines) == 3
            assert tail_stub_lines[0]["event_id"] == "t_keep"
            assert tail_stub_lines[1] == {"type": "FencedWriteAborted", "aborted_event_id": "t_tail_r4"}
            assert tail_stub_lines[2] == {"type": "FencedWriteAborted", "aborted_event_id": "t_tail_r4", "rollback_tail": True}

            # 4) Commit classification: 40003 uncertain, 40001 precedence, int-seq no event fallback, empty/ignored props, repair suppression, warning scrub.
            assert sdk._is_definitive_pg_rollback_error(_FakePgRollbackError("stmt_cancel", pgcode="40003")) is False
            r_40003 = _make_reading(
                conn["id"], metric_key="m_r4_40003", indicator_slug="m_r4_40003",
                value_props=quantity_props(3, unit="people", quantity_exponent=0),
                payload_hash="h40003", logical_source_key="synthetic_feed:r8_sdk",
            )
            ev_40003 = r_40003.snapshot_key.event_id(1)
            j_before_40003 = (events_dir / "events.jsonl").read_text(encoding="utf-8")
            orig_commit_fn = flaky_tx.commit
            flaky_tx.commit = lambda: (_ for _ in ()).throw(_FakePgRollbackError("ambig_40003", pgcode="40003"))
            try:
                with pytest.raises(_FakePgRollbackError, match="ambig_40003"):
                    sdk._fenced_create_event(
                        "40003 create", "measurement", _server_id=ev_40003, aboutObject=ret_ind,
                        fencing_coordinate=r_40003.snapshot_key.coordinate(), fencing_revision=1,
                        snapshotCoordinate=r_40003.snapshot_key.coordinate(), sourceRevision=1,
                        snapshotRunId="c40003|sr=1", payloadHash="h40003",
                        quantityMinor=3, quantityExponent=0, unit="people",
                    )
            finally:
                flaky_tx.commit = orig_commit_fn
            j_after_40003 = (events_dir / "events.jsonl").read_text(encoding="utf-8")
            assert ev_40003 in j_after_40003
            assert j_after_40003.count("FencedWriteAborted") == j_before_40003.count("FencedWriteAborted")

            class _StubRecCur:
                def __init__(self, *, journal_row=None, event_row=None, boom=None):
                    self._journal_row = journal_row
                    self._event_row = event_row
                    self._boom = boom
                    self._last = None

                def execute(self, sql, _params=None):
                    if self._boom is not None:
                        raise self._boom
                    if "FROM public.journal_event" in sql:
                        self._last = self._journal_row
                    elif "FROM public.event" in sql:
                        self._last = self._event_row
                    else:
                        self._last = None

                def fetchone(self):
                    return self._last

            @contextmanager
            def _stub_rec_scope(cur):
                yield (None, cur)

            peer_ev12_row = {
                "event_status": "retracted", "started_at": None, "ended_at": None,
                "name": "peer", "summary": None, "captured_at": None, "source_ref": None,
                "source_file": None,
                "props": {"lastVerifiedSourceRevision": 12, "lastVerifiedObservedAt": "2026-12-20T19:00:00Z", "status": "retracted"},
            }
            orig_scoped_pg_inner = sdk._scoped_pg_record
            try:
                # 40001 + peer rev 12 (both int seq and seq=None) -> "uncommitted"
                sdk._scoped_pg_record = lambda _o: _stub_rec_scope(_StubRecCur(event_row=peer_ev12_row))  # type: ignore[method-assign]
                assert sdk._reconcile_ambiguous_pg_commit(
                    ORG_A, pg_graph, [(99, "e1", {"type": "EventRecorded"})],
                    orig_exc=_FakePgRollbackError("rb40001", pgcode="40001"),
                    target_event_id="ev_peer_12",
                    expected_event_props={"lastVerifiedSourceRevision": 11, "status": "measured"},
                ) == "uncommitted"
                assert sdk._reconcile_ambiguous_pg_commit(
                    ORG_A, pg_graph, [(None, "e1", {"type": "EventRecorded"})],
                    orig_exc=_FakePgRollbackError("rb40001", pgcode="40001"),
                    target_event_id="ev_peer_12",
                    expected_event_props={"lastVerifiedSourceRevision": 11, "status": "measured"},
                ) == "uncommitted"
                # 40001 + broken reconcile DB -> "uncommitted"
                sdk._scoped_pg_record = lambda _o: _stub_rec_scope(_StubRecCur(boom=RuntimeError("db_down")))  # type: ignore[method-assign]
                assert sdk._reconcile_ambiguous_pg_commit(
                    ORG_A, pg_graph, [(99, "e1", {"type": "EventRecorded"})],
                    orig_exc=_FakePgRollbackError("rb40001", pgcode="40001"),
                    target_event_id="ev_peer_12",
                    expected_event_props={"lastVerifiedSourceRevision": 11},
                ) == "uncommitted"
                # int seq + generic RuntimeError + peer rev 12 -> "uncertain" (no event fallback!)
                sdk._scoped_pg_record = lambda _o: _stub_rec_scope(_StubRecCur(event_row=peer_ev12_row))  # type: ignore[method-assign]
                assert sdk._reconcile_ambiguous_pg_commit(
                    ORG_A, pg_graph, [(99, "e1", {"type": "EventRecorded"})],
                    orig_exc=RuntimeError("lost_ack"),
                    target_event_id="ev_peer_12",
                    expected_event_props={"lastVerifiedSourceRevision": 12, "status": "retracted"},
                ) == "uncertain"
                # seq=None + empty / ignored props -> "uncertain" (kills checked_keys > 0 mutant!)
                assert sdk._reconcile_ambiguous_pg_commit(
                    ORG_A, pg_graph, [(None, "e1", {"type": "EventRecorded"})],
                    orig_exc=RuntimeError("lost_ack"),
                    target_event_id="ev_peer_12",
                    expected_event_props={},
                ) == "uncertain"
                assert sdk._reconcile_ambiguous_pg_commit(
                    ORG_A, pg_graph, [(None, "e1", {"type": "EventRecorded"})],
                    orig_exc=RuntimeError("lost_ack"),
                    target_event_id="ev_peer_12",
                    expected_event_props={"_internal": 1, "aboutObject": "x"},
                ) == "uncertain"
                # seq=None + generic error + peer higher rev 12 / newer ts / terminal status -> "uncertain" (exact ==!)
                assert sdk._reconcile_ambiguous_pg_commit(
                    ORG_A, pg_graph, [(None, "e1", {"type": "EventRecorded"})],
                    orig_exc=RuntimeError("lost_ack"),
                    target_event_id="ev_peer_12",
                    expected_event_props={"lastVerifiedSourceRevision": 11},
                ) == "uncertain"
                assert sdk._reconcile_ambiguous_pg_commit(
                    ORG_A, pg_graph, [(None, "e1", {"type": "EventRecorded"})],
                    orig_exc=RuntimeError("lost_ack"),
                    target_event_id="ev_peer_12",
                    expected_event_props={"lastVerifiedObservedAt": "2026-12-20T18:00:00Z"},
                ) == "uncertain"
                assert sdk._reconcile_ambiguous_pg_commit(
                    ORG_A, pg_graph, [(None, "e1", {"type": "EventRecorded"})],
                    orig_exc=RuntimeError("lost_ack"),
                    target_event_id="ev_peer_12",
                    expected_event_props={"status": "measured"},
                ) == "uncertain"
                # Warning scrub: synthetic pgcode=08006 + DETAIL sentinel MUST NOT leak into log warning.
                import logging as _log_r4
                log_records_r4: list[str] = []

                class _CapH(_log_r4.Handler):
                    def emit(self, record):
                        log_records_r4.append(record.getMessage())

                cap_h = _CapH()
                sdk_lg = _log_r4.getLogger("tortoise.sdk")
                sdk_lg.addHandler(cap_h)
                try:
                    sdk._scoped_pg_record = lambda _o: _stub_rec_scope(_StubRecCur(boom=_FakePgRollbackError("DETAIL: secret_sentinel_r4", pgcode="08006")))  # type: ignore[method-assign]
                    assert sdk._reconcile_ambiguous_pg_commit(
                        ORG_A, pg_graph, [(99, "e1", {"type": "EventRecorded"})],
                        orig_exc=RuntimeError("lost_ack"),
                    ) == "uncertain"
                finally:
                    sdk_lg.removeHandler(cap_h)
                assert any("sqlstate=08006" in m for m in log_records_r4)
                assert not any("secret_sentinel_r4" in m for m in log_records_r4)
            finally:
                sdk._scoped_pg_record = orig_scoped_pg_inner  # type: ignore[method-assign]

            # 5) Interval race between ro_query and guarded mutation query (kills Cypher WHERE, timestamp CASE WHEN, and repair SET n += $extra mutants!).
            proj_g = sdk._get_proj().g
            raw_g = proj_g._g
            orig_gq = raw_g.query

            # seq=None + allow_same_id_repair=True generic error with EXACT matching PG row -> "uncertain" (kills repair-id mutant!)
            r_rex = _dc_replace(
                _make_reading(conn["id"], metric_key="m_r5_rex", indicator_slug="m_r5_rex", value_props=quantity_props(5, unit="people", quantity_exponent=0), payload_hash="hrep-exact", logical_source_key="synthetic_feed:r8_sdk"),
                observed_at="2026-12-20T18:00:00Z",
            )
            with mock.patch("tortoise.connectors.analytic_base._ensure_indicator", return_value=ret_ind):
                rex_id = str(feed.project_reading_event(reading=r_rex, snapshot_run_id="rex|sr=7", revision=7)["event_id"])
            rex_exact_props = {
                "snapshotCoordinate": r_rex.snapshot_key.coordinate(),
                "sourceRevision": 7,
                "observedAt": "2026-12-20T18:00:00Z",
                "snapshotRunId": "rex|sr=7",
                "payloadHash": "hrep-exact",
                "quantityMinor": 5,
                "quantityExponent": 0,
                "unit": "people",
            }
            assert sdk._reconcile_ambiguous_pg_commit(
                ORG_A, pg_graph, [(None, "e_rex", {"type": "EventRecorded"})],
                orig_exc=RuntimeError("probe_parity"),
                target_event_id=rex_id,
                expected_event_props=rex_exact_props,
            ) == "committed"
            orig_append_r4 = sdk._get_event_log().append
            orig_commit_r4 = flaky_tx.commit
            hooks_before_rep = len(applied_calls)
            j_before_rep = (events_dir / "events.jsonl").read_text(encoding="utf-8")
            sdk._get_event_log().append = lambda _ev: None  # force seq=None
            flaky_tx.commit = lambda: (_ for _ in ()).throw(RuntimeError("lost_ack_repair_exact_r5"))
            try:
                with pytest.raises(RuntimeError, match="lost_ack_repair_exact_r5"):
                    sdk._fenced_create_event(
                        "rex repair ambig", "measurement", _server_id=rex_id, aboutObject=ret_ind,
                        fencing_coordinate=r_rex.snapshot_key.coordinate(), fencing_revision=7,
                        allow_same_id_repair=True,
                        **rex_exact_props,
                    )
            finally:
                sdk._get_event_log().append = orig_append_r4
                flaky_tx.commit = orig_commit_r4
            assert len(applied_calls) == hooks_before_rep
            assert (events_dir / "events.jsonl").read_text(encoding="utf-8").count("FencedWriteAborted") == j_before_rep.count("FencedWriteAborted")

            # Warning scrub WITHOUT SQLSTATE across all 5 paths (kills raw create/update/reconcile warning mutants!).
            import logging as _log_r5

            def _capture_sdk_warnings(fn):
                msgs: list[str] = []

                class _H(_log_r5.Handler):
                    def emit(self, record):
                        msgs.append(record.getMessage())

                h = _H()
                lg = _log_r5.getLogger("tortoise.sdk")
                lg.addHandler(h)
                try:
                    fn()
                finally:
                    lg.removeHandler(h)
                return msgs

            orig_scoped_pg_r5 = sdk._scoped_pg_record
            try:
                class _BoomCurR5:
                    def execute(self, *_a, **_kw):
                        raise RuntimeError("DETAIL: secret_rec_nosql_r5")

                @contextmanager
                def _boom_scope_r5(_o):
                    yield (None, _BoomCurR5())

                sdk._scoped_pg_record = _boom_scope_r5  # type: ignore[method-assign]
                w_rec = _capture_sdk_warnings(lambda: sdk._reconcile_ambiguous_pg_commit(
                    ORG_A, pg_graph, [(99, "e1", {"type": "EventRecorded"})],
                    orig_exc=RuntimeError("lost_ack"),
                ))
            finally:
                sdk._scoped_pg_record = orig_scoped_pg_r5  # type: ignore[method-assign]
            assert any("RuntimeError" in m for m in w_rec)
            assert not any("secret_rec_nosql_r5" in m for m in w_rec)

            def _with_commit_fn(commit_fn, call_fn):
                prev_c = flaky_tx.commit
                flaky_tx.commit = commit_fn
                try:
                    return _capture_sdk_warnings(call_fn)
                finally:
                    flaky_tx.commit = prev_c

            def _raise_after_commit(msg: str):
                def _fn():
                    pg_tx.commit()
                    raise RuntimeError(msg)
                return _fn

            def _raise_before_commit(msg: str):
                def _fn():
                    raise RuntimeError(msg)
                return _fn

            r_wc1 = _make_reading(conn["id"], metric_key="m_r5_wc1", indicator_slug="m_r5_wc1", value_props=quantity_props(1, unit="people", quantity_exponent=0), payload_hash="hwc1", logical_source_key="synthetic_feed:r8_sdk")
            wc1_id = r_wc1.snapshot_key.event_id(1)
            w_cc = _with_commit_fn(
                _raise_after_commit("DETAIL: secret_create_comm_r5"),
                lambda: sdk._fenced_create_event(
                    "wc1", "measurement", _server_id=wc1_id, aboutObject=ret_ind,
                    fencing_coordinate=r_wc1.snapshot_key.coordinate(), fencing_revision=1,
                    snapshotCoordinate=r_wc1.snapshot_key.coordinate(), sourceRevision=1,
                    snapshotRunId="wc1|sr=1", payloadHash="hwc1", quantityMinor=1, quantityExponent=0, unit="people",
                ),
            )
            assert any("RuntimeError" in m for m in w_cc) and not any("secret_create_comm_r5" in m for m in w_cc)

            r_wc2 = _make_reading(conn["id"], metric_key="m_r5_wc2", indicator_slug="m_r5_wc2", value_props=quantity_props(1, unit="people", quantity_exponent=0), payload_hash="hwc2", logical_source_key="synthetic_feed:r8_sdk")
            wc2_id = r_wc2.snapshot_key.event_id(1)

            def _call_wc2():
                with pytest.raises(RuntimeError, match="secret_create_unc_r5"):
                    sdk._fenced_create_event(
                        "wc2", "measurement", _server_id=wc2_id, aboutObject=ret_ind,
                        fencing_coordinate=r_wc2.snapshot_key.coordinate(), fencing_revision=1,
                        snapshotCoordinate=r_wc2.snapshot_key.coordinate(), sourceRevision=1,
                        snapshotRunId="wc2|sr=1", payloadHash="hwc2", quantityMinor=1, quantityExponent=0, unit="people",
                    )

            w_cu = _with_commit_fn(_raise_before_commit("DETAIL: secret_create_unc_r5"), _call_wc2)
            assert any("RuntimeError" in m for m in w_cu) and not any("secret_create_unc_r5" in m for m in w_cu)

            w_uc = _with_commit_fn(
                _raise_after_commit("DETAIL: secret_update_comm_r5"),
                lambda: sdk._fenced_update_event(
                    wc1_id, fencing_coordinate=r_wc1.snapshot_key.coordinate(), fencing_revision=5,
                    fencing_mode="strict_lt", lastVerifiedSourceRevision=5,
                ),
            )
            assert any("RuntimeError" in m for m in w_uc) and not any("secret_update_comm_r5" in m for m in w_uc)

            def _call_uu():
                with pytest.raises(RuntimeError, match="secret_update_unc_r5"):
                    sdk._fenced_update_event(
                        wc1_id, fencing_coordinate=r_wc1.snapshot_key.coordinate(), fencing_revision=6,
                        fencing_mode="strict_lt", lastVerifiedSourceRevision=6,
                    )

            w_uu = _with_commit_fn(_raise_before_commit("DETAIL: secret_update_unc_r5"), _call_uu)
            assert any("RuntimeError" in m for m in w_uu) and not any("secret_update_unc_r5" in m for m in w_uu)

            def _run_between_read_and_write(ev_id: str, inject_cypher: str, fn):
                fired = {"done": False}

                def _wrapped_q(cypher, *a, **kw):
                    if not fired["done"] and ("WHERE " in cypher and "$__frev" in cypher):
                        fired["done"] = True
                        orig_gq(inject_cypher, params={"eid": ev_id})
                    return orig_gq(cypher, *a, **kw)

                with mock.patch.object(raw_g, "query", side_effect=_wrapped_q):
                    return fn()

            # (a) snapshotRunId="r|sr=12" (with sourceRevision=7) blocks rev-11 deferred update!
            r_sr_a = _make_reading(conn["id"], metric_key="m_r4_sra", indicator_slug="m_r4_sra", value_props=quantity_props(1, unit="people", quantity_exponent=0), payload_hash="hsra", logical_source_key="synthetic_feed:r8_sdk")
            with mock.patch("tortoise.connectors.analytic_base._ensure_indicator", return_value=ret_ind):
                sra_id = str(feed.project_reading_event(reading=r_sr_a, snapshot_run_id="sra|sr=7", revision=7)["event_id"])
            _run_between_read_and_write(
                sra_id,
                "MATCH (e:Event {id: $eid}) SET e.snapshotRunId = 'r|sr=12', e.sourceRevision = 7",
                lambda: sdk._fenced_update_event(sra_id, fencing_coordinate=r_sr_a.snapshot_key.coordinate(), fencing_revision=11, fencing_mode="strict_lt", lastVerifiedSourceRevision=11),
            )
            assert feed._event_props_by_id(sra_id).get("lastVerifiedSourceRevision") is None

            # (b) retractedByRunId="r|sr=12" (with sourceRevision=7) blocks rev-11 deferred update!
            r_sr_b = _make_reading(conn["id"], metric_key="m_r4_srb", indicator_slug="m_r4_srb", value_props=quantity_props(1, unit="people", quantity_exponent=0), payload_hash="hsrb", logical_source_key="synthetic_feed:r8_sdk")
            with mock.patch("tortoise.connectors.analytic_base._ensure_indicator", return_value=ret_ind):
                srb_id = str(feed.project_reading_event(reading=r_sr_b, snapshot_run_id="srb|sr=7", revision=7)["event_id"])
            _run_between_read_and_write(
                srb_id,
                "MATCH (e:Event {id: $eid}) SET e.retractedByRunId = 'r|sr=12', e.sourceRevision = 7",
                lambda: sdk._fenced_update_event(srb_id, fencing_coordinate=r_sr_b.snapshot_key.coordinate(), fencing_revision=11, fencing_mode="strict_lt", lastVerifiedSourceRevision=11),
            )
            assert feed._event_props_by_id(srb_id).get("lastVerifiedSourceRevision") is None

            # (c) 18:00+02:00 (16:00Z) updated by 17:00Z!
            r_ts_c = _make_reading(conn["id"], metric_key="m_r4_tsc", indicator_slug="m_r4_tsc", value_props=quantity_props(1, unit="people", quantity_exponent=0), payload_hash="htsc", logical_source_key="synthetic_feed:r8_sdk")
            with mock.patch("tortoise.connectors.analytic_base._ensure_indicator", return_value=ret_ind):
                tsc_id = str(feed.project_reading_event(reading=r_ts_c, snapshot_run_id="tsc|sr=1", revision=1)["event_id"])
            orig_gq("MATCH (e:Event {id: $eid}) SET e.lastVerifiedObservedAt = '2026-12-20T18:00:00+02:00'", params={"eid": tsc_id})
            sdk._fenced_update_event(tsc_id, fencing_coordinate=r_ts_c.snapshot_key.coordinate(), fencing_revision=10, fencing_mode="strict_lt", lastVerifiedSourceRevision=10, lastVerifiedObservedAt="2026-12-20T17:00:00Z")
            assert feed._event_props_by_id(tsc_id).get("lastVerifiedObservedAt") == "2026-12-20T17:00:00Z"

            # (d) 14:00-05:00 (19:00Z) injected between read and write preserved against 17:00Z!
            r_ts_d = _make_reading(conn["id"], metric_key="m_r4_tsd", indicator_slug="m_r4_tsd", value_props=quantity_props(1, unit="people", quantity_exponent=0), payload_hash="htsd", logical_source_key="synthetic_feed:r8_sdk")
            with mock.patch("tortoise.connectors.analytic_base._ensure_indicator", return_value=ret_ind):
                tsd_id = str(feed.project_reading_event(reading=r_ts_d, snapshot_run_id="tsd|sr=1", revision=1)["event_id"])
            _run_between_read_and_write(
                tsd_id,
                "MATCH (e:Event {id: $eid}) SET e.lastVerifiedObservedAt = '2026-12-20T14:00:00-05:00'",
                lambda: sdk._fenced_update_event(tsd_id, fencing_coordinate=r_ts_d.snapshot_key.coordinate(), fencing_revision=10, fencing_mode="strict_lt", lastVerifiedSourceRevision=10, lastVerifiedObservedAt="2026-12-20T17:00:00Z"),
            )
            assert feed._event_props_by_id(tsd_id).get("lastVerifiedObservedAt") == "2026-12-20T14:00:00-05:00"

            # (e) Repair peer advance to rev 12 + 20:00Z injected right before guarded SET n += $extra inside _upsert_event!
            r_rp_e = _dc_replace(
                _make_reading(conn["id"], metric_key="m_r4_rpe", indicator_slug="m_r4_rpe", value_props=quantity_props(1, unit="people", quantity_exponent=0), payload_hash="hrpe", logical_source_key="synthetic_feed:r8_sdk"),
                observed_at="2026-12-20T15:00:00Z",
            )
            with mock.patch("tortoise.connectors.analytic_base._ensure_indicator", return_value=ret_ind):
                rpe_id = str(feed.project_reading_event(reading=r_rp_e, snapshot_run_id="rpe|sr=7", revision=7)["event_id"])
            fired_rpe = {"done": False}

            def _inject_before_extra(cypher, *a, **kw):
                if not fired_rpe["done"] and "MATCH (e:Event {id: $eid}) WHERE" in cypher and "$__frev" in cypher:
                    fired_rpe["done"] = True
                    orig_gq("MATCH (e:Event {id: $eid}) SET e.lastVerifiedSourceRevision = 12, e.lastVerifiedObservedAt = '2026-12-20T20:00:00Z'", params={"eid": rpe_id})
                return orig_gq(cypher, *a, **kw)

            proj_obj = sdk._get_proj()
            with mock.patch.object(raw_g, "query", side_effect=_inject_before_extra), mock.patch.object(
                proj_obj, "_materialize_connector_source", wraps=proj_obj._materialize_connector_source,
            ) as spy_mcs:
                sdk._fenced_create_event(
                    "rpe repair", "measurement", _server_id=rpe_id, aboutObject=ret_ind,
                    fencing_coordinate=r_rp_e.snapshot_key.coordinate(), fencing_revision=9,
                    allow_same_id_repair=True,
                    snapshotCoordinate=r_rp_e.snapshot_key.coordinate(),
                    sourceRevision=7, lastVerifiedSourceRevision=9,
                    observedAt="2026-12-20T17:00:00Z", lastVerifiedObservedAt="2026-12-20T17:00:00Z",
                    snapshotRunId="rpe|sr=7", payloadHash="hrpe",
                    quantityMinor=1, quantityExponent=0, unit="people",
                )
            assert fired_rpe["done"] is True
            assert spy_mcs.call_count == 0
            rpe_after = feed._event_props_by_id(rpe_id)
            assert rpe_after.get("lastVerifiedSourceRevision") == 12
            assert rpe_after.get("lastVerifiedObservedAt") == "2026-12-20T20:00:00Z"
            rpe_refs = proj_g.ro_query(
                "MATCH (:Source)-[:references]->(e:Event {id: $eid}) RETURN count(*)",
                params={"eid": rpe_id},
            ).result_set
            assert rpe_refs[0][0] >= 1

            # 5b) R5: Hour-only ISO offset (+00 / +02) in _apply_update_to_cache AND projection timestamp CASE without rev bump!
            r_hr = _make_reading(conn["id"], metric_key="m_r5_hr", indicator_slug="m_r5_hr", value_props=quantity_props(1, unit="people", quantity_exponent=0), payload_hash="hhr", logical_source_key="synthetic_feed:r8_sdk")
            with mock.patch("tortoise.connectors.analytic_base._ensure_indicator", return_value=ret_ind):
                hr_id = str(feed.project_reading_event(reading=r_hr, snapshot_run_id="hr|sr=1", revision=1)["event_id"])
            _run_between_read_and_write(
                hr_id,
                "MATCH (e:Event {id: $eid}) SET e.lastVerifiedObservedAt = '2026-12-20T19:00:00+00'",
                lambda: sdk._fenced_update_event(hr_id, fencing_coordinate=r_hr.snapshot_key.coordinate(), fencing_revision=10, fencing_mode="strict_lt", lastVerifiedSourceRevision=10, lastVerifiedObservedAt="2026-12-20T17:00:00Z"),
            )
            assert feed._event_props_by_id(hr_id).get("lastVerifiedObservedAt") == "2026-12-20T19:00:00+00"
            r_hr2 = _make_reading(conn["id"], metric_key="m_r5_hr2", indicator_slug="m_r5_hr2", value_props=quantity_props(1, unit="people", quantity_exponent=0), payload_hash="hhr2", logical_source_key="synthetic_feed:r8_sdk")
            with mock.patch("tortoise.connectors.analytic_base._ensure_indicator", return_value=ret_ind):
                hr2_id = str(feed.project_reading_event(reading=r_hr2, snapshot_run_id="hr2|sr=1", revision=1)["event_id"])
            _run_between_read_and_write(
                hr2_id,
                "MATCH (e:Event {id: $eid}) SET e.lastVerifiedObservedAt = '2026-12-20T18:00:00+02'",
                lambda: sdk._fenced_update_event(hr2_id, fencing_coordinate=r_hr2.snapshot_key.coordinate(), fencing_revision=11, fencing_mode="strict_lt", lastVerifiedSourceRevision=11, lastVerifiedObservedAt="2026-12-20T17:00:00Z"),
            )
            assert feed._event_props_by_id(hr2_id).get("lastVerifiedObservedAt") == "2026-12-20T17:00:00Z"

            r_ptc = _dc_replace(
                _make_reading(conn["id"], metric_key="m_r5_ptc", indicator_slug="m_r5_ptc", value_props=quantity_props(1, unit="people", quantity_exponent=0), payload_hash="hptc", logical_source_key="synthetic_feed:r8_sdk"),
                observed_at="2026-12-20T15:00:00Z",
            )
            with mock.patch("tortoise.connectors.analytic_base._ensure_indicator", return_value=ret_ind):
                ptc_id = str(feed.project_reading_event(reading=r_ptc, snapshot_run_id="ptc|sr=7", revision=7)["event_id"])
            fired_ptc = {"done": False}

            def _inject_ts_only(cypher, *a, **kw):
                if not fired_ptc["done"] and "MATCH (e:Event {id: $eid}) WHERE" in cypher and "$__frev" in cypher:
                    fired_ptc["done"] = True
                    orig_gq("MATCH (e:Event {id: $eid}) SET e.observedAt = '2026-12-20T19:00:00+00'", params={"eid": ptc_id})
                return orig_gq(cypher, *a, **kw)

            with mock.patch.object(raw_g, "query", side_effect=_inject_ts_only):
                sdk._fenced_create_event(
                    "ptc repair", "measurement", _server_id=ptc_id, aboutObject=ret_ind,
                    fencing_coordinate=r_ptc.snapshot_key.coordinate(), fencing_revision=8,
                    allow_same_id_repair=True,
                    snapshotCoordinate=r_ptc.snapshot_key.coordinate(),
                    sourceRevision=7, observedAt="2026-12-20T17:00:00Z",
                    snapshotRunId="ptc|sr=7", payloadHash="hptc",
                    quantityMinor=1, quantityExponent=0, unit="people",
                )
            assert fired_ptc["done"] is True
            assert feed._event_props_by_id(ptc_id).get("observedAt") == "2026-12-20T19:00:00+00"

            # 5c) R5/R6 Code P1 #1: Provenance link AND sweep races AFTER both property writes succeed
            # (independent revision, terminal-status, and supersededBy races kill all 6 predicates!).
            for _tag, _peer_url, _trigger_sub in (
                ("link", "https://peer-rev12a.example.test/snap/12", "MERGE (s)-[r:references]->(e)"),
                ("sweep", "https://peer-rev12b.example.test/snap/12", "DELETE r"),
            ):
                for _race_kind, _race_cypher in (
                    ("rev", "MATCH (e:Event {id: $eid}) SET e.lastVerifiedSourceRevision = 12"),
                    ("term", "MATCH (e:Event {id: $eid}) SET e.status = 'retracted'"),
                    ("sup", "MATCH (e:Event {id: $eid}) SET e.supersededBy = 'evt_sup_peer'"),
                ):
                    _r_pv = _dc_replace(
                        _make_reading(conn["id"], metric_key=f"m_r5_pv_{_tag}_{_race_kind}", indicator_slug=f"m_r5_pv_{_tag}_{_race_kind}", value_props=quantity_props(1, unit="people", quantity_exponent=0), payload_hash=f"hpv-{_tag}-{_race_kind}", logical_source_key="synthetic_feed:r8_sdk"),
                        observed_at="2026-12-20T15:00:00Z",
                    )
                    with mock.patch("tortoise.connectors.analytic_base._ensure_indicator", return_value=ret_ind):
                        _pv_id = str(feed.project_reading_event(reading=_r_pv, snapshot_run_id=f"pv{_tag}{_race_kind}|sr=7", revision=7)["event_id"])
                    _old_url = f"https://old-rev9-{_tag}-{_race_kind}.example.test/snap/9"
                    _purl = f"{_peer_url}/{_race_kind}"
                    _fired_pv = {"done": False}

                    def _inject_prov_race(cypher, *a, _tr=_trigger_sub, _pid=_pv_id, _rc=_race_cypher, _purl=_purl, _fr=_fired_pv, **kw):
                        _p_arg = kw.get("params") if "params" in kw else (a[0] if a else {})
                        if not _fr["done"] and _tr in cypher and isinstance(_p_arg, dict) and _p_arg.get("eid") == _pid:
                            _fr["done"] = True
                            orig_gq(_rc, params={"eid": _pid})
                            orig_gq("MERGE (ps:Source {url: $u}) ON CREATE SET ps.id = $u, ps.sourceKind = 'analytic_feed'", params={"u": _purl})
                            orig_gq("MATCH (ps:Source {url: $u}), (e:Event {eventId: $eid}) MERGE (ps)-[:references]->(e)", params={"u": _purl, "eid": _pid})
                        return orig_gq(cypher, *a, **kw)

                    with mock.patch.object(raw_g, "query", side_effect=_inject_prov_race):
                        sdk._fenced_create_event(
                            f"pv repair {_tag} {_race_kind}", "measurement", _server_id=_pv_id, aboutObject=ret_ind,
                            fencing_coordinate=_r_pv.snapshot_key.coordinate(), fencing_revision=9,
                            allow_same_id_repair=True,
                            snapshotCoordinate=_r_pv.snapshot_key.coordinate(),
                            sourceRevision=7, sourceUrl=_old_url, sourceKind="synthetic_feed",
                            observedAt="2026-12-20T16:00:00Z",
                            snapshotRunId=f"pv{_tag}{_race_kind}|sr=7", payloadHash=f"hpv-{_tag}-{_race_kind}",
                            quantityMinor=1, quantityExponent=0, unit="people",
                        )
                    assert _fired_pv["done"] is True
                    _pv_urls = [
                        r[0] for r in proj_g.ro_query(
                            "MATCH (s:Source)-[:references]->(e:Event {id: $eid}) RETURN s.url",
                            params={"eid": _pv_id},
                        ).result_set
                    ]
                    assert _purl in _pv_urls
                    if _tag == "link":
                        assert _old_url not in _pv_urls

            # 5d) R5 Code P1 #2: PG-only committed Event retry (same-content repair AND changed-content supersede)!
            _r_pgo_same = _make_reading(conn["id"], metric_key="m_r5_pgo_same", indicator_slug="m_r5_pgo_same", value_props=quantity_props(11, unit="people", quantity_exponent=0), payload_hash="hpgo-same", logical_source_key="synthetic_feed:r8_sdk")
            with mock.patch("tortoise.connectors.analytic_base._ensure_indicator", return_value=ret_ind):
                _pgo_s_id = str(feed.project_reading_event(reading=_r_pgo_same, snapshot_run_id="pgos|sr=1", revision=1)["event_id"])
            orig_gq("MATCH (e:Event {id: $eid}) DETACH DELETE e", params={"eid": _pgo_s_id})
            assert feed._event_props_by_id(_pgo_s_id) is None
            with mock.patch("tortoise.connectors.analytic_base._ensure_indicator", return_value=ret_ind):
                _pgo_s_retry = feed.project_reading_event(reading=_r_pgo_same, snapshot_run_id="pgos|sr=1", revision=1)
            assert _pgo_s_retry["event_id"] == _pgo_s_id and _pgo_s_retry["created"] is False
            assert feed._event_props_by_id(_pgo_s_id) is not None
            assert proj_g.ro_query("MATCH (:Source)-[:references]->(e:Event {id: $eid}) RETURN count(*)", params={"eid": _pgo_s_id}).result_set[0][0] >= 1
            assert proj_g.ro_query("MATCH (e:Event {id: $eid})-[:aboutObject]->(:Object) RETURN count(*)", params={"eid": _pgo_s_id}).result_set[0][0] >= 1

            _r_pgo_sup = _make_reading(conn["id"], metric_key="m_r5_pgo_sup", indicator_slug="m_r5_pgo_sup", value_props=quantity_props(11, unit="people", quantity_exponent=0), payload_hash="hpgo-sup1", logical_source_key="synthetic_feed:r8_sdk")
            with mock.patch("tortoise.connectors.analytic_base._ensure_indicator", return_value=ret_ind):
                _pgo_sup1 = str(feed.project_reading_event(reading=_r_pgo_sup, snapshot_run_id="pgop|sr=1", revision=1)["event_id"])
            orig_gq("MATCH (e:Event {id: $eid}) DETACH DELETE e", params={"eid": _pgo_sup1})
            assert feed._event_props_by_id(_pgo_sup1) is None
            _r_pgo_sup2 = _dc_replace(_r_pgo_sup, value_props=quantity_props(22, unit="people", quantity_exponent=0), payload_hash="hpgo-sup2")
            with mock.patch("tortoise.connectors.analytic_base._ensure_indicator", return_value=ret_ind):
                _pgo_sup2_res = feed.project_reading_event(reading=_r_pgo_sup2, snapshot_run_id="pgop|sr=2", revision=2)
            assert _pgo_sup2_res["created"] is True and _pgo_sup2_res["event_id"] != _pgo_sup1
            _old_pgo_dur = feed._event_props_durable_by_id(_pgo_sup1, coordinate=_r_pgo_sup.snapshot_key.coordinate())
            assert _old_pgo_dur is not None and not feed._is_event_live(_old_pgo_dur)

            # 5e) R5/R6 Code P2 #1 + P2 #2: Legacy revisionless live reading (with AND without snapshotRunId) repaired cleanly with new|sr=9.
            for _ltag, _l_run in (("with_run", "legacy_no_sr"), ("no_run", None)):
                _r_leg = _dc_replace(
                    _make_reading(conn["id"], metric_key=f"m_r5_leg_{_ltag}", indicator_slug=f"m_r5_leg_{_ltag}", value_props=quantity_props(33, unit="people", quantity_exponent=0), payload_hash=f"hleg-{_ltag}", logical_source_key="synthetic_feed:r8_sdk"),
                    observed_at="2026-12-20T16:00:00Z",
                )
                _leg_id = _r_leg.snapshot_key.event_id(1)
                _leg_kw: dict = {
                    "_server_id": _leg_id, "aboutObject": ret_ind,
                    "snapshotCoordinate": _r_leg.snapshot_key.coordinate(),
                    "payloadHash": f"hleg-{_ltag}", "definitionVersion": _r_leg.definition_version,
                    "admissionScope": _r_leg.admission_scope, "revision": 1, "observedAt": "2026-12-20T14:00:00Z",
                    "quantityMinor": 33, "quantityExponent": 0, "unit": "people",
                }
                if _l_run is not None:
                    _leg_kw["snapshotRunId"] = _l_run
                with rw._use_analytic_tx_conn(flaky_tx, ORG_A, pg_graph):
                    sdk._create_event("legacy revless", "measurement", **_leg_kw)
                flaky_tx.commit()
                with mock.patch("tortoise.connectors.analytic_base._ensure_indicator", return_value=ret_ind):
                    _leg_rep = feed.project_reading_event(reading=_r_leg, snapshot_run_id="new|sr=9", revision=9)
                assert _leg_rep["event_id"] == _leg_id and _leg_rep["created"] is False
                _leg_after = feed._event_props_by_id(_leg_id)
                assert _leg_after.get("sourceRevision") == 9
                assert _leg_after.get("lastVerifiedSourceRevision") == 9
                assert _leg_after.get("lastVerifiedObservedAt") == "2026-12-20T16:00:00Z"
                assert proj_g.ro_query("MATCH (:Source)-[:references]->(e:Event {id: $eid}) RETURN count(*)", params={"eid": _leg_id}).result_set[0][0] >= 1

            # 5f) R6: String rprops JSON parsing in _analytic_coord_events_snapshot (kills sdk.py:83892 mutant).
            import json as _r6_json

            class _StrRpropsCur:
                def execute(self, _sql, _params=None):
                    pass

                def fetchall(self):
                    return [(
                        "evt_str_rprops",
                        "evt_str_rprops",
                        "live",
                        _r6_json.dumps({"snapshotCoordinate": "coord_str_rprops", "sourceRevision": 4, "payloadHash": "hstr"}),
                    )]

            _str_rows = sdk._analytic_coord_events_snapshot(
                "coord_str_rprops",
                pg_conn=object(),
                pg_cur=_StrRpropsCur(),
                pg_org_id=ORG_A,
                pg_graph_id=pg_graph,
            )
            _str_hit = next(ev for ev in _str_rows if ev.get("id") == "evt_str_rprops")
            assert _str_hit.get("sourceRevision") == 4
            assert _str_hit.get("payloadHash") == "hstr"

            # 5g) R6 P1 #1: Delayed create PG revalidation (pre-apply retirement, pre-apply newer rev, mid-apply retirement) + PG-only deferred update scheduling!
            from tortoise import sdk as _r6_sdk_mod

            _orig_defer_ctx = _r6_sdk_mod._deferred_graph_cache_applies

            class _SpyCtxVar:
                def __init__(self, inner, spy_list):
                    self._inner = inner
                    self._spy_list = spy_list

                def set(self, _value):
                    return self._inner.set(self._spy_list)

                def get(self, *a, **kw):
                    return self._inner.get(*a, **kw)

                def reset(self, tok):
                    return self._inner.reset(tok)

            def _capture_deferred_create(ev_id: str, coord: str, sr: int, payload_h: str):
                _captured: list = []

                class _SpyList(list):
                    def append(self, item):
                        _captured.append(item)

                with mock.patch.object(_r6_sdk_mod, "_deferred_graph_cache_applies", _SpyCtxVar(_orig_defer_ctx, _SpyList())):
                    sdk._fenced_create_event(
                        f"paused create {ev_id}", "measurement", _server_id=ev_id, aboutObject=ret_ind,
                        fencing_coordinate=coord, fencing_revision=sr,
                        snapshotCoordinate=coord, sourceRevision=sr, snapshotRunId=f"pc|sr={sr}",
                        orgId=ORG_A, connectorId=conn["id"], logicalSourceKey="synthetic_feed:r8_sdk",
                        payloadHash=payload_h, definitionVersion="v1", admissionScope="org:default",
                        revision=sr, observedAt="2026-12-20T15:00:00Z",
                        quantityMinor=10, quantityExponent=0, unit="people",
                    )
                assert len(_captured) >= 1
                return _captured

            # (i) Pre-apply retirement: Worker A commits rev-1 to PG & pauses; Worker B supersedes E1 with E2 -> resuming A must NOT resurrect E1!
            _r_res = _make_reading(conn["id"], metric_key="m_r6_res", indicator_slug="m_r6_res", value_props=quantity_props(10, unit="people", quantity_exponent=0), payload_hash="hres1", logical_source_key="synthetic_feed:r8_sdk")
            _res_e1 = _r_res.snapshot_key.event_id(1)
            _deferred_a = _capture_deferred_create(_res_e1, _r_res.snapshot_key.coordinate(), 1, "hres1")
            assert feed._event_props_by_id(_res_e1) is None
            _r_res2 = _dc_replace(_r_res, value_props=quantity_props(20, unit="people", quantity_exponent=0), payload_hash="hres2")
            with mock.patch("tortoise.connectors.analytic_base._ensure_indicator", return_value=ret_ind):
                _res_e2 = str(feed.project_reading_event(reading=_r_res2, snapshot_run_id="res|sr=2", revision=2)["event_id"])
            for _fn in _deferred_a:
                _fn()
            assert feed._event_props_by_id(_res_e1) is None
            assert feed._event_props_by_id(_res_e2) is not None

            # (ii) Pre-apply newer revision: Worker A commits rev-1 & pauses; PG advances lastVerifiedSourceRevision to 5 -> resuming A must NOT materialize rev-1!
            _r_nr = _make_reading(conn["id"], metric_key="m_r6_nr", indicator_slug="m_r6_nr", value_props=quantity_props(10, unit="people", quantity_exponent=0), payload_hash="hnr1", logical_source_key="synthetic_feed:r8_sdk")
            _nr_e1 = _r_nr.snapshot_key.event_id(1)
            _deferred_nr = _capture_deferred_create(_nr_e1, _r_nr.snapshot_key.coordinate(), 1, "hnr1")
            with _r8_scoped_pg(ORG_A) as (_uconn, _uc):
                _uc.execute(
                    "UPDATE public.event SET props = jsonb_set(props, '{lastVerifiedSourceRevision}', '5'::jsonb) "
                    "WHERE org_id = %s AND graph_id = %s AND node_key = %s",
                    (ORG_A, pg_graph, _nr_e1),
                )
                _uconn.commit()
            for _fn in _deferred_nr:
                _fn()
            assert feed._event_props_by_id(_nr_e1) is None

            # (iii) Mid-apply cross-process retirement: inject PG retirement during MERGE (e:Event -> post-check stamps superseded/supersededBy!
            _r_mid = _make_reading(conn["id"], metric_key="m_r6_mid", indicator_slug="m_r6_mid", value_props=quantity_props(10, unit="people", quantity_exponent=0), payload_hash="hmid1", logical_source_key="synthetic_feed:r8_sdk")
            _mid_e1 = _r_mid.snapshot_key.event_id(1)
            _mid_fired = {"done": False}

            def _inject_mid_retire(cypher, *a, **kw):
                _res = orig_gq(cypher, *a, **kw)
                _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                if not _mid_fired["done"] and "MERGE (e:Event" in cypher and isinstance(_pa, dict) and _pa.get("eid") == _mid_e1:
                    _mid_fired["done"] = True
                    with _r8_scoped_pg(ORG_A) as (_mconn, _mc):
                        _mc.execute(
                            "UPDATE public.event SET event_status = 'superseded', "
                            "props = props || '{\"status\":\"superseded\",\"supersededBy\":\"evt_mid_peer\"}'::jsonb "
                            "WHERE org_id = %s AND graph_id = %s AND node_key = %s",
                            (ORG_A, pg_graph, _mid_e1),
                        )
                        _mconn.commit()
                return _res

            with mock.patch.object(raw_g, "query", side_effect=_inject_mid_retire):
                sdk._fenced_create_event(
                    "mid retire", "measurement", _server_id=_mid_e1, aboutObject=ret_ind,
                    fencing_coordinate=_r_mid.snapshot_key.coordinate(), fencing_revision=1,
                    snapshotCoordinate=_r_mid.snapshot_key.coordinate(), sourceRevision=1, snapshotRunId="mid|sr=1",
                    payloadHash="hmid1", definitionVersion="v1", admissionScope="org:default",
                    revision=1, observedAt="2026-12-20T15:00:00Z",
                    quantityMinor=10, quantityExponent=0, unit="people",
                )
            assert _mid_fired["done"] is True
            _mid_props = feed._event_props_by_id(_mid_e1)
            assert _mid_props is not None and not feed._is_event_live(_mid_props)
            assert _mid_props.get("status") == "superseded" and _mid_props.get("supersededBy") == "evt_mid_peer"

            # (iv) PG-only deferred update scheduling: retire PG-only E_upd paused before apply, materialize E_upd in graph, resume update -> retires in graph!
            _r_upd = _make_reading(conn["id"], metric_key="m_r6_upd", indicator_slug="m_r6_upd", value_props=quantity_props(10, unit="people", quantity_exponent=0), payload_hash="hupd1", logical_source_key="synthetic_feed:r8_sdk")
            _upd_e1 = _r_upd.snapshot_key.event_id(1)
            _upd_succ = _r_upd.snapshot_key.event_id(2)
            _deferred_u_create = _capture_deferred_create(_upd_e1, _r_upd.snapshot_key.coordinate(), 1, "hupd1")
            sdk._fenced_create_event(
                "upd succ", "measurement", _server_id=_upd_succ, aboutObject=ret_ind,
                fencing_coordinate=_r_upd.snapshot_key.coordinate(), fencing_revision=2,
                supersedesEventId=_upd_e1, orgId=ORG_A, connectorId=conn["id"], logicalSourceKey="synthetic_feed:r8_sdk",
                snapshotCoordinate=_r_upd.snapshot_key.coordinate(), sourceRevision=2, snapshotRunId="upd|sr=2",
                payloadHash="hupd2", definitionVersion="v1", admissionScope="org:default",
                revision=2, observedAt="2026-12-20T16:00:00Z",
                quantityMinor=20, quantityExponent=0, unit="people",
            )
            _captured_u: list = []

            class _SpyUList(list):
                def append(self, item):
                    _captured_u.append(item)

            with mock.patch.object(_r6_sdk_mod, "_deferred_graph_cache_applies", _SpyCtxVar(_orig_defer_ctx, _SpyUList())):
                sdk._fenced_update_event(
                    _upd_e1,
                    fencing_coordinate=_r_upd.snapshot_key.coordinate(),
                    fencing_revision=2,
                    fencing_mode="retire_predecessor",
                    successor_id=_upd_succ,
                    status="superseded",
                    supersededBy=_upd_succ,
                )
            assert len(_captured_u) >= 1
            for _fn in _deferred_u_create:
                _fn()
            # Force graph-only live copy to prove deferred update retires it on resume.
            orig_gq("MERGE (e:Event {id: $eid}) SET e.eventId = $eid, e.status = 'live', e.sourceRevision = 1, e.snapshotCoordinate = $c", params={"eid": _upd_e1, "c": _r_upd.snapshot_key.coordinate()})
            for _fn in _captured_u:
                _fn()
            _upd_after = feed._event_props_by_id(_upd_e1)
            assert _upd_after is not None and _upd_after.get("status") == "superseded" and _upd_after.get("supersededBy") == _upd_succ

            # 5h) R6 P1 #2: Graph-only repair (_pg_record_scope() -> None) installs repair fence around provenance link!
            _r_go = _dc_replace(
                _make_reading(conn["id"], metric_key="m_r6_go", indicator_slug="m_r6_go", value_props=quantity_props(1, unit="people", quantity_exponent=0), payload_hash="hgo-1", logical_source_key="synthetic_feed:r8_sdk"),
                observed_at="2026-12-20T15:00:00Z",
            )
            with mock.patch("tortoise.connectors.analytic_base._ensure_indicator", return_value=ret_ind):
                _go_id = str(feed.project_reading_event(reading=_r_go, snapshot_run_id="go|sr=7", revision=7)["event_id"])
            _go_old_url = "https://old-go-rev9.example.test/snap/9"
            _go_peer_url = "https://peer-go-rev12.example.test/snap/12"
            _go_fired = {"done": False}

            def _inject_go_race(cypher, *a, **kw):
                _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                if not _go_fired["done"] and "MERGE (s)-[r:references]->(e)" in cypher and isinstance(_pa, dict) and _pa.get("eid") == _go_id:
                    _go_fired["done"] = True
                    orig_gq("MATCH (e:Event {id: $eid}) SET e.lastVerifiedSourceRevision = 12", params={"eid": _go_id})
                    orig_gq("MERGE (ps:Source {url: $u}) ON CREATE SET ps.id = $u, ps.sourceKind = 'analytic_feed'", params={"u": _go_peer_url})
                    orig_gq("MATCH (ps:Source {url: $u}), (e:Event {eventId: $eid}) MERGE (ps)-[:references]->(e)", params={"u": _go_peer_url, "eid": _go_id})
                return orig_gq(cypher, *a, **kw)

            with mock.patch.object(rw, "record_dsn", return_value=None), mock.patch.object(sdk, "_pg_record_scope", return_value=None), mock.patch.object(raw_g, "query", side_effect=_inject_go_race):
                sdk._fenced_create_event(
                    "go repair", "measurement", _server_id=_go_id, aboutObject=ret_ind,
                    fencing_coordinate=_r_go.snapshot_key.coordinate(), fencing_revision=9,
                    allow_same_id_repair=True,
                    snapshotCoordinate=_r_go.snapshot_key.coordinate(),
                    sourceRevision=7, sourceUrl=_go_old_url, sourceKind="synthetic_feed",
                    observedAt="2026-12-20T16:00:00Z",
                    snapshotRunId="go|sr=7", payloadHash="hgo-1",
                    quantityMinor=1, quantityExponent=0, unit="people",
                )
            assert _go_fired["done"] is True
            _go_urls = [
                r[0] for r in proj_g.ro_query(
                    "MATCH (s:Source)-[:references]->(e:Event {id: $eid}) RETURN s.url",
                    params={"eid": _go_id},
                ).result_set
            ]
            assert _go_peer_url in _go_urls
            assert _go_old_url not in _go_urls

            # R6 P2 #1 + mutant #8: Strict Python == Cypher ISO timestamp parity (lowercase z, nonzero offset seconds, invalid strings).
            from tortoise.connectors.analytic_base import (
                _cypher_effective_event_source_revision as _c_eff_rev,
            )
            from tortoise.connectors.analytic_base import (
                _cypher_iso_utc_us_expr as _c_iso_us,
            )
            from tortoise.connectors.analytic_base import (
                _iso_utc_us as _py_iso_us,
            )
            _valid_ts_cases = [
                ("2026-12-20T19:00:00z", "2026-12-20T19:00:00Z"),
                ("2026-12-20T18:00:30+00:00:45", "2026-12-20T17:59:45Z"),
                ("2026-12-20T18:00:30-00:00:45", "2026-12-20T18:01:15Z"),
                ("2026-12-20T18:00:30+000045", "2026-12-20T17:59:45Z"),
                ("0001-01-01T00:00:00Z", "0001-01-01T00:00:00+00:00"),
                ("9999-12-31T23:59:59.999999Z", "9999-12-31T23:59:59.999999+00:00"),
            ]
            assert _py_iso_us("0001-01-01T00:00:00Z") == -62135596800000000
            assert _py_iso_us("9999-12-31T23:59:59.999999Z") == 253402300799999999
            for _raw_ts, _utc_ts in _valid_ts_cases:
                _py_a = _py_iso_us(_raw_ts)
                _py_b = _py_iso_us(_utc_ts)
                assert _py_a is not None and _py_a == _py_b
                assert feed._parse_iso_utc_opt(_raw_ts) == feed._parse_iso_utc_opt(_utc_ts)
                orig_gq("CREATE (n:R6TsProbe {id: 'v', ts: $ts})", params={"ts": _raw_ts})
                try:
                    _cy_a = proj_g.ro_query(f"MATCH (n:R6TsProbe {{id: 'v'}}) RETURN {_c_iso_us('n.ts')}").result_set[0][0]
                    assert _cy_a == _py_a
                finally:
                    orig_gq("MATCH (n:R6TsProbe {id: 'v'}) DELETE n")
            assert _py_iso_us("2026-12-20T18:00:30+00:00:45") < _py_iso_us("2026-12-20T18:00:00Z")
            assert _py_iso_us("2026-12-20T18:00:30-00:00:45") > _py_iso_us("2026-12-20T18:00:00Z")

            _invalid_ts_cases = [
                "2026-12-20T17:00:00.123456abc",
                "2026-12-20T17:00:00.123456abcZ",
                "2026-12-20T10:00:00+01:60",
                "2026-12-20T10:00:00+01:00:60",
                "2026-12-20T10:00:00.Z",
                "2026-12-20T10:00.5Z",
                "0001-01-01T00:00:00+00:01",
                "9999-12-31T23:59:59-00:01",
                "\u0662\u0660\u0662\u0666-12-20T10:00:00Z",
                "\uff12\uff10\uff12\uff16-12-20T10:00:00Z",
            ]
            for _bad_ts in _invalid_ts_cases:
                assert _py_iso_us(_bad_ts) is None
                assert feed._parse_iso_utc_opt(_bad_ts) is None
                orig_gq("CREATE (n:R4Probe {id: 'bad_ts', ts: $ts, snapshotRunId: 42})", params={"ts": _bad_ts})
                try:
                    _bad_ts_val = proj_g.ro_query(
                        f"MATCH (n:R4Probe {{id: 'bad_ts'}}) RETURN {_c_iso_us('n.ts')}, {_c_eff_rev('n')}"
                    ).result_set[0]
                    assert _bad_ts_val[0] is None
                    assert _bad_ts_val[1] == 0
                finally:
                    orig_gq("MATCH (n:R4Probe {id: 'bad_ts'}) DELETE n")

            # Lowercase z repair probe keeps 19:00:00z over incoming 17:00:00Z!
            _r_lz = _dc_replace(
                _make_reading(conn["id"], metric_key="m_r6_lz", indicator_slug="m_r6_lz", value_props=quantity_props(6, unit="people", quantity_exponent=0), payload_hash="hlz-6", logical_source_key="synthetic_feed:r8_sdk"),
                observed_at="2026-12-20T19:00:00z",
            )
            with mock.patch("tortoise.connectors.analytic_base._ensure_indicator", return_value=ret_ind):
                _lz_id = str(feed.project_reading_event(reading=_r_lz, snapshot_run_id="lz|sr=7", revision=7)["event_id"])
            sdk._fenced_create_event(
                "lz repair", "measurement", _server_id=_lz_id, aboutObject=ret_ind,
                fencing_coordinate=_r_lz.snapshot_key.coordinate(), fencing_revision=8,
                allow_same_id_repair=True,
                snapshotCoordinate=_r_lz.snapshot_key.coordinate(),
                sourceRevision=7, lastVerifiedSourceRevision=8,
                observedAt="2026-12-20T17:00:00Z", lastVerifiedObservedAt="2026-12-20T17:00:00Z",
                snapshotRunId="lz|sr=7", payloadHash="hlz-6",
                quantityMinor=6, quantityExponent=0, unit="people",
            )
            assert feed._event_props_by_id(_lz_id).get("observedAt") == "2026-12-20T19:00:00z"

            # 6) Independent SDK and connector observedAt maximum tests (kills both individual timestamp max mutants!).
            r_ts_ind = _dc_replace(
                _make_reading(conn["id"], metric_key="m_r4_ind", indicator_slug="m_r4_ind", value_props=quantity_props(5, unit="people", quantity_exponent=0), payload_hash="hind-5", logical_source_key="synthetic_feed:r8_sdk"),
                observed_at="2026-12-20T18:00:00Z",
            )
            with mock.patch("tortoise.connectors.analytic_base._ensure_indicator", return_value=ret_ind):
                ind_id = str(feed.project_reading_event(reading=r_ts_ind, snapshot_run_id="ind|sr=7", revision=7)["event_id"])
            captured_sdk_obs: list[str | None] = []
            orig_sdk_ce = sdk._create_event

            def _spy_sdk_ce(*a, **kw):
                captured_sdk_obs.append(kw.get("observedAt"))
                return orig_sdk_ce(*a, **kw)

            with mock.patch.object(sdk, "_create_event", side_effect=_spy_sdk_ce):
                sdk._fenced_create_event(
                    "ind direct older ts", "measurement", _server_id=ind_id, aboutObject=ret_ind,
                    fencing_coordinate=r_ts_ind.snapshot_key.coordinate(), fencing_revision=8,
                    allow_same_id_repair=True,
                    snapshotCoordinate=r_ts_ind.snapshot_key.coordinate(),
                    sourceRevision=7, lastVerifiedSourceRevision=8,
                    observedAt="2026-12-20T17:00:00Z", lastVerifiedObservedAt="2026-12-20T17:00:00Z",
                    snapshotRunId="ind|sr=7", payloadHash="hind-5",
                    quantityMinor=5, quantityExponent=0, unit="people",
                )
            assert captured_sdk_obs == ["2026-12-20T18:00:00Z"]
            assert feed._event_props_by_id(ind_id).get("observedAt") == "2026-12-20T18:00:00Z"
            sdk._get_proj().g.query("MATCH (:Source)-[rel:references]->(e:Event {id: $eid}) DELETE rel", params={"eid": ind_id})
            captured_rep_obs: list[str] = []
            orig_cre = feed._create_reading_event

            def _spy_cre(*, reading, **kw):
                captured_rep_obs.append(reading.observed_at)
                return orig_cre(reading=reading, **kw)

            with mock.patch("tortoise.connectors.analytic_base._ensure_indicator", return_value=ret_ind), mock.patch.object(feed, "_create_reading_event", side_effect=_spy_cre):
                feed.project_reading_event(reading=_dc_replace(r_ts_ind, observed_at="2026-12-20T17:00:00Z"), snapshot_run_id="ind|sr=9", revision=9)
            assert captured_rep_obs == ["2026-12-20T18:00:00Z"]

            # ── R7 regressions (R6 Code P1 #1..#3, P2 #2 + R6 Test surviving mutants) ──
            # R6 Test mutants #1 & #3: terminal PG status beats stale live JSON props, and bad JSON fails soft.
            _parsed_conf = sdk._parse_pg_event_row((
                "e_conf", "e_conf", "retracted", {"status": "recorded", "sourceRevision": 1},
            ))
            assert _parsed_conf["status"] == "retracted"
            assert sdk._is_event_terminal_or_superseded(_parsed_conf) is True
            _parsed_badj = sdk._parse_pg_event_row(("e_badj", "e_badj", "retracted", "{not-valid-json"))
            assert _parsed_badj == {"id": "e_badj", "eventId": "e_badj", "status": "retracted"}

            # Delayed create against conflicting PG row (event_status='retracted', props->>'status'='recorded') refuses materialize.
            _r_conf = _make_reading(
                conn["id"], metric_key="m_r7_conf", indicator_slug="m_r7_conf",
                value_props=quantity_props(10, unit="people", quantity_exponent=0),
                payload_hash="hconf1", logical_source_key="synthetic_feed:r8_sdk",
            )
            _conf_e1 = _r_conf.snapshot_key.event_id(1)
            _def_conf = _capture_deferred_create(_conf_e1, _r_conf.snapshot_key.coordinate(), 1, "hconf1")
            with _r8_scoped_pg(ORG_A) as (_cconn, _cc):
                _cc.execute(
                    "UPDATE public.event SET event_status = 'retracted', "
                    "props = jsonb_set(props, '{status}', '\"recorded\"'::jsonb) "
                    "WHERE org_id = %s AND graph_id = %s AND node_key = %s",
                    (ORG_A, pg_graph, _conf_e1),
                )
                _cconn.commit()
            for _fn in _def_conf:
                _fn()
            assert feed._event_props_by_id(_conf_e1) is None

            # R6 Code P1 #1: Missing PG row pre-apply AND mid-apply prevent delayed graph resurrection + edge wiring.
            _r_del_pre = _make_reading(
                conn["id"], metric_key="m_r7_del_pre", indicator_slug="m_r7_del_pre",
                value_props=quantity_props(10, unit="people", quantity_exponent=0),
                payload_hash="hdelpre1", logical_source_key="synthetic_feed:r8_sdk",
            )
            _del_pre_id = _r_del_pre.snapshot_key.event_id(1)
            _def_del_pre = _capture_deferred_create(_del_pre_id, _r_del_pre.snapshot_key.coordinate(), 1, "hdelpre1")
            with _r8_scoped_pg(ORG_A) as (_dconn, _dc):
                _dc.execute(
                    "DELETE FROM public.event WHERE org_id = %s AND graph_id = %s AND node_key = %s",
                    (ORG_A, pg_graph, _del_pre_id),
                )
                _dconn.commit()
            _del_pre_queries: list[str] = []

            def _spy_del_pre(cypher, *a, **kw):
                _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                if isinstance(_pa, dict) and _pa.get("eid") == _del_pre_id:
                    _del_pre_queries.append(cypher)
                return orig_gq(cypher, *a, **kw)

            with mock.patch.object(raw_g, "query", side_effect=_spy_del_pre):
                assert [_fn() for _fn in _def_del_pre][-1] == {}
            assert not any("MERGE (e:Event" in q for q in _del_pre_queries)
            assert feed._event_props_by_id(_del_pre_id) is None
            assert proj_g.ro_query(
                "MATCH (e:Event {id: $eid})-[:aboutObject]->() RETURN count(*)",
                params={"eid": _del_pre_id},
            ).result_set[0][0] == 0

            _r_del_mid = _make_reading(
                conn["id"], metric_key="m_r7_del_mid", indicator_slug="m_r7_del_mid",
                value_props=quantity_props(10, unit="people", quantity_exponent=0),
                payload_hash="hdelmid1", logical_source_key="synthetic_feed:r8_sdk",
            )
            _del_mid_id = _r_del_mid.snapshot_key.event_id(1)
            _del_mid_fired = {"done": False}

            def _inject_mid_delete(cypher, *a, **kw):
                _res = orig_gq(cypher, *a, **kw)
                _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                if not _del_mid_fired["done"] and "MERGE (e:Event" in cypher and isinstance(_pa, dict) and _pa.get("eid") == _del_mid_id:
                    _del_mid_fired["done"] = True
                    with _r8_scoped_pg(ORG_A) as (_dconn, _dc):
                        _dc.execute(
                            "DELETE FROM public.event WHERE org_id = %s AND graph_id = %s AND node_key = %s",
                            (ORG_A, pg_graph, _del_mid_id),
                        )
                        _dconn.commit()
                return _res

            with mock.patch.object(raw_g, "query", side_effect=_inject_mid_delete):
                _del_mid_res = sdk._fenced_create_event(
                    "mid delete", "measurement", _server_id=_del_mid_id, aboutObject=ret_ind,
                    fencing_coordinate=_r_del_mid.snapshot_key.coordinate(), fencing_revision=1,
                    snapshotCoordinate=_r_del_mid.snapshot_key.coordinate(), sourceRevision=1, snapshotRunId="dm|sr=1",
                    payloadHash="hdelmid1", definitionVersion="v1", admissionScope="org:default",
                    revision=1, observedAt="2026-12-20T15:00:00Z",
                    quantityMinor=10, quantityExponent=0, unit="people",
                )
            assert _del_mid_fired["done"] is True
            assert _del_mid_res.get("id") is None and _del_mid_res.get("eventId") is None
            assert feed._event_props_by_id(_del_mid_id) is None
            assert proj_g.ro_query(
                "MATCH (e:Event {id: $eid})-[:aboutObject]->() RETURN count(*)",
                params={"eid": _del_mid_id},
            ).result_set[0][0] == 0

            # Positive control: no PG backend configured still materializes graph-only create.
            _r_nopg = _make_reading(
                conn["id"], metric_key="m_r7_nopg", indicator_slug="m_r7_nopg",
                value_props=quantity_props(10, unit="people", quantity_exponent=0),
                payload_hash="hnopg1", logical_source_key="synthetic_feed:r8_sdk",
            )
            _nopg_id = _r_nopg.snapshot_key.event_id(1)
            with mock.patch.object(rw, "record_dsn", return_value=None), mock.patch.object(sdk, "_pg_record_scope", return_value=None):
                sdk._fenced_create_event(
                    "nopg create", "measurement", _server_id=_nopg_id, aboutObject=ret_ind,
                    fencing_coordinate=_r_nopg.snapshot_key.coordinate(), fencing_revision=1,
                    snapshotCoordinate=_r_nopg.snapshot_key.coordinate(), sourceRevision=1, snapshotRunId="np|sr=1",
                    payloadHash="hnopg1", definitionVersion="v1", admissionScope="org:default",
                    revision=1, observedAt="2026-12-20T15:00:00Z",
                    quantityMinor=10, quantityExponent=0, unit="people",
                )
            assert feed._event_props_by_id(_nopg_id) is not None

            # R6 Test mutant #2: mid-apply retraction stamps retractedReason (and sibling fields) and skips aboutObject edges.
            _r_mret = _make_reading(
                conn["id"], metric_key="m_r7_mret", indicator_slug="m_r7_mret",
                value_props=quantity_props(10, unit="people", quantity_exponent=0),
                payload_hash="hmret1", logical_source_key="synthetic_feed:r8_sdk",
            )
            _mret_id = _r_mret.snapshot_key.event_id(1)
            _mret_fired = {"done": False}

            def _inject_mid_retract_reason(cypher, *a, **kw):
                _res = orig_gq(cypher, *a, **kw)
                _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                if not _mret_fired["done"] and "MERGE (e:Event" in cypher and isinstance(_pa, dict) and _pa.get("eid") == _mret_id:
                    _mret_fired["done"] = True
                    with _r8_scoped_pg(ORG_A) as (_mconn, _mc):
                        _mc.execute(
                            "UPDATE public.event SET event_status = 'retracted', "
                            "props = props || '{\"status\":\"retracted\",\"retractedReason\":\"mid_apply_withdrawn\","
                            "\"retractedByRunId\":\"ret|sr=2\",\"retractedObservedAt\":\"2026-12-20T18:30:00Z\","
                            "\"outdated\":true,\"isClosed\":true}'::jsonb "
                            "WHERE org_id = %s AND graph_id = %s AND node_key = %s",
                            (ORG_A, pg_graph, _mret_id),
                        )
                        _mconn.commit()
                return _res

            with mock.patch.object(raw_g, "query", side_effect=_inject_mid_retract_reason):
                sdk._fenced_create_event(
                    "mid retract reason", "measurement", _server_id=_mret_id, aboutObject=ret_ind,
                    fencing_coordinate=_r_mret.snapshot_key.coordinate(), fencing_revision=1,
                    snapshotCoordinate=_r_mret.snapshot_key.coordinate(), sourceRevision=1, snapshotRunId="mr|sr=1",
                    payloadHash="hmret1", definitionVersion="v1", admissionScope="org:default",
                    revision=1, observedAt="2026-12-20T15:00:00Z",
                    quantityMinor=10, quantityExponent=0, unit="people",
                )
            assert _mret_fired["done"] is True
            _mret_props = feed._event_props_by_id(_mret_id)
            assert _mret_props is not None
            assert _mret_props.get("status") == "retracted"
            assert _mret_props.get("retractedReason") == "mid_apply_withdrawn"
            assert _mret_props.get("retractedByRunId") == "ret|sr=2"
            assert _mret_props.get("retractedObservedAt") == "2026-12-20T18:30:00Z"
            assert _mret_props.get("outdated") is True
            assert _mret_props.get("isClosed") is True
            assert proj_g.ro_query(
                "MATCH (e:Event {id: $eid})-[:aboutObject]->() RETURN count(*)",
                params={"eid": _mret_id},
            ).result_set[0][0] == 0

            # R6 Code P1 #2: Newer live revision during create apply is reconciled onto FalkorDB with revision guard + edges.
            _r_mlive = _make_reading(
                conn["id"], metric_key="m_r7_mlive", indicator_slug="m_r7_mlive",
                value_props=quantity_props(10, unit="people", quantity_exponent=0),
                payload_hash="hmlive1", logical_source_key="synthetic_feed:r8_sdk",
            )
            _mlive_id = _r_mlive.snapshot_key.event_id(1)
            _mlive_fired = {"done": False}

            def _inject_mid_live_bump(cypher, *a, **kw):
                _res = orig_gq(cypher, *a, **kw)
                _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                if not _mlive_fired["done"] and "MERGE (e:Event" in cypher and isinstance(_pa, dict) and _pa.get("eid") == _mlive_id:
                    _mlive_fired["done"] = True
                    with _r8_scoped_pg(ORG_A) as (_mconn, _mc):
                        _mc.execute(
                            "UPDATE public.event SET "
                            "props = props || '{\"lastVerifiedSourceRevision\":5,"
                            "\"lastVerifiedObservedAt\":\"2026-12-20T20:00:00Z\","
                            "\"snapshotRunId\":\"live_mid|sr=5\"}'::jsonb "
                            "WHERE org_id = %s AND graph_id = %s AND node_key = %s",
                            (ORG_A, pg_graph, _mlive_id),
                        )
                        _mconn.commit()
                return _res

            with mock.patch.object(raw_g, "query", side_effect=_inject_mid_live_bump):
                _mlive_res = sdk._fenced_create_event(
                    "mid live bump", "measurement", _server_id=_mlive_id, aboutObject=ret_ind,
                    fencing_coordinate=_r_mlive.snapshot_key.coordinate(), fencing_revision=1,
                    snapshotCoordinate=_r_mlive.snapshot_key.coordinate(), sourceRevision=1, snapshotRunId="ml|sr=1",
                    payloadHash="hmlive1", definitionVersion="v1", admissionScope="org:default",
                    revision=1, observedAt="2026-12-20T15:00:00Z",
                    quantityMinor=10, quantityExponent=0, unit="people",
                )
            assert _mlive_fired["done"] is True
            _mlive_props = feed._event_props_by_id(_mlive_id)
            assert _mlive_props is not None
            assert _mlive_props.get("lastVerifiedSourceRevision") == 5
            assert _mlive_props.get("lastVerifiedObservedAt") == "2026-12-20T20:00:00Z"
            assert _mlive_props.get("snapshotRunId") == "live_mid|sr=5"
            assert _mlive_res.get("lastVerifiedSourceRevision") == 5
            assert proj_g.ro_query(
                "MATCH (e:Event {id: $eid})-[:aboutObject]->() RETURN count(*)",
                params={"eid": _mlive_id},
            ).result_set[0][0] >= 1

            # Revision guard on _reconcile_pg_event_to_graph: rev-5 reconcile never downgrades graph rev-8.
            orig_gq("MATCH (e:Event {id: $eid}) SET e.lastVerifiedSourceRevision = 8", params={"eid": _mlive_id})
            _keep_w, _rec_guarded = sdk._reconcile_pg_event_to_graph(
                sdk._get_proj(),
                _mlive_id,
                1,
                {
                    "id": _mlive_id,
                    "eventId": _mlive_id,
                    "status": "live",
                    "sourceRevision": 1,
                    "lastVerifiedSourceRevision": 5,
                    "lastVerifiedObservedAt": "2026-12-20T19:00:00Z",
                },
            )
            assert _keep_w is True
            assert _rec_guarded.get("lastVerifiedSourceRevision") == 8
            assert feed._event_props_by_id(_mlive_id).get("lastVerifiedSourceRevision") == 8

            # R7 Test Mutants #13a, #13b, #13c: equal-rev live, retracted lower-rev, superseded lower-rev guards.
            orig_gq(
                "MATCH (e:Event {id: $eid}) SET e.status = 'live', e.supersededBy = '', "
                "e.lastVerifiedSourceRevision = 5, e.payloadHash = 'peer_eq5'",
                params={"eid": _mlive_id},
            )
            _kw_eq, _res_eq = sdk._reconcile_pg_event_to_graph(
                sdk._get_proj(),
                _mlive_id,
                1,
                {
                    "id": _mlive_id,
                    "eventId": _mlive_id,
                    "status": "live",
                    "sourceRevision": 1,
                    "lastVerifiedSourceRevision": 5,
                    "payloadHash": "from_reconcile",
                },
            )
            assert _kw_eq is True
            assert _res_eq.get("payloadHash") == "peer_eq5"
            assert feed._event_props_by_id(_mlive_id).get("payloadHash") == "peer_eq5"

            orig_gq(
                "MATCH (e:Event {id: $eid}) SET e.status = 'retracted', e.supersededBy = '', "
                "e.snapshotRunId = 'peer|sr=2', e.lastVerifiedSourceRevision = 2, e.payloadHash = 'peer_ret2'",
                params={"eid": _mlive_id},
            )
            _kw_ret, _res_ret = sdk._reconcile_pg_event_to_graph(
                sdk._get_proj(),
                _mlive_id,
                1,
                {
                    "id": _mlive_id,
                    "eventId": _mlive_id,
                    "status": "live",
                    "sourceRevision": 1,
                    "lastVerifiedSourceRevision": 5,
                    "payloadHash": "from_reconcile",
                },
            )
            assert _kw_ret is False
            assert feed._event_props_by_id(_mlive_id).get("status") == "retracted"
            assert feed._event_props_by_id(_mlive_id).get("payloadHash") == "peer_ret2"

            orig_gq(
                "MATCH (e:Event {id: $eid}) SET e.status = 'live', e.supersededBy = 'evt_peer_sup', "
                "e.snapshotRunId = 'peer|sr=2', e.lastVerifiedSourceRevision = 2, e.payloadHash = 'peer_sup2'",
                params={"eid": _mlive_id},
            )
            _kw_sup, _res_sup = sdk._reconcile_pg_event_to_graph(
                sdk._get_proj(),
                _mlive_id,
                1,
                {
                    "id": _mlive_id,
                    "eventId": _mlive_id,
                    "status": "live",
                    "sourceRevision": 1,
                    "lastVerifiedSourceRevision": 5,
                    "payloadHash": "from_reconcile",
                },
            )
            assert _kw_sup is False
            assert feed._event_props_by_id(_mlive_id).get("payloadHash") == "peer_sup2"
            assert feed._event_props_by_id(_mlive_id).get("supersededBy") == "evt_peer_sup"

            # R6 Code P1 #3: Graph-only fenced update uses atomic Cypher revision guard and rolls back journal on race.
            from tortoise.connectors.analytic_base import StaleSourceRevisionError

            _r_go_u = _make_reading(
                conn["id"], metric_key="m_r7_go_u", indicator_slug="m_r7_go_u",
                value_props=quantity_props(7, unit="people", quantity_exponent=0),
                payload_hash="hgou7", logical_source_key="synthetic_feed:r8_sdk",
            )
            _go_u_id = _r_go_u.snapshot_key.event_id(7)
            with mock.patch.object(rw, "record_dsn", return_value=None), mock.patch.object(sdk, "_pg_record_scope", return_value=None):
                sdk._fenced_create_event(
                    "go upd base", "measurement", _server_id=_go_u_id, aboutObject=ret_ind,
                    fencing_coordinate=_r_go_u.snapshot_key.coordinate(), fencing_revision=7,
                    snapshotCoordinate=_r_go_u.snapshot_key.coordinate(), sourceRevision=7, snapshotRunId="gou|sr=7",
                    payloadHash="hgou7", definitionVersion="v1", admissionScope="org:default",
                    revision=7, observedAt="2026-12-20T15:00:00Z",
                    quantityMinor=7, quantityExponent=0, unit="people",
                )
            _go_u_fired = {"done": False}

            def _inject_go_peer_rev12(cypher, *a, **kw):
                _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                if (
                    not _go_u_fired["done"]
                    and "WHERE " in cypher
                    and isinstance(_pa, dict)
                    and _pa.get("id") == _go_u_id
                    and _pa.get("__frev") == 11
                ):
                    _go_u_fired["done"] = True
                    orig_gq("MATCH (e:Event {id: $eid}) SET e.lastVerifiedSourceRevision = 12", params={"eid": _go_u_id})
                return orig_gq(cypher, *a, **kw)

            _j_before_go_u = (events_dir / "events.jsonl").read_text(encoding="utf-8")
            with (
                mock.patch.object(rw, "record_dsn", return_value=None),
                mock.patch.object(sdk, "_pg_record_scope", return_value=None),
                mock.patch.object(raw_g, "query", side_effect=_inject_go_peer_rev12),
                pytest.raises(StaleSourceRevisionError, match="stale_graph_fenced_update"),
            ):
                sdk._fenced_update_event(
                    _go_u_id,
                    fencing_coordinate=_r_go_u.snapshot_key.coordinate(),
                    fencing_revision=11,
                    fencing_mode="strict_lt",
                    lastVerifiedSourceRevision=11,
                    lastVerifiedObservedAt="2026-12-20T17:00:00Z",
                )
            assert _go_u_fired["done"] is True
            assert feed._event_props_by_id(_go_u_id).get("lastVerifiedSourceRevision") == 12
            assert (events_dir / "events.jsonl").read_text(encoding="utf-8").count("FencedWriteAborted") > _j_before_go_u.count("FencedWriteAborted")

            # Positive control: rev-13 graph-only fenced update succeeds.
            with mock.patch.object(rw, "record_dsn", return_value=None), mock.patch.object(sdk, "_pg_record_scope", return_value=None):
                sdk._fenced_update_event(
                    _go_u_id,
                    fencing_coordinate=_r_go_u.snapshot_key.coordinate(),
                    fencing_revision=13,
                    fencing_mode="strict_lt",
                    lastVerifiedSourceRevision=13,
                    lastVerifiedObservedAt="2026-12-20T18:00:00Z",
                )
            assert feed._event_props_by_id(_go_u_id).get("lastVerifiedSourceRevision") == 13

            # R6 Code P2 #2: Borrowed analytic tx never retries in-place (no 25P02); outer tx rolls back & retries cleanly.
            import time as _r7_time

            class _AbortingTxCur:
                def __init__(self, inner_cur, owner):
                    self._inner = inner_cur
                    self._owner = owner

                def execute(self, sql, params=None):
                    self._owner.exec_count += 1
                    if self._owner.aborted:
                        self._owner.err_25p02 += 1
                        raise _FakePgRollbackError("in_failed_sql_transaction", pgcode="25P02")
                    if (
                        self._owner.inject_remaining > 0
                        and isinstance(sql, str)
                        and ("public.event" in sql or "public.journal_event" in sql)
                        and sql.lstrip().upper().startswith(("INSERT", "UPDATE"))
                    ):
                        self._owner.inject_remaining -= 1
                        self._owner.aborted = True
                        raise _FakePgRollbackError("lock_not_available", pgcode="55P03")
                    if params is None:
                        return self._inner.execute(sql)
                    return self._inner.execute(sql, params)

                def executemany(self, *a, **kw):
                    if self._owner.aborted:
                        self._owner.err_25p02 += 1
                        raise _FakePgRollbackError("in_failed_sql_transaction", pgcode="25P02")
                    return self._inner.executemany(*a, **kw)

                def fetchone(self):
                    return self._inner.fetchone()

                def fetchall(self):
                    return self._inner.fetchall()

                @property
                def rowcount(self):
                    return self._inner.rowcount

                @property
                def description(self):
                    return self._inner.description

                def __enter__(self):
                    return self

                def __exit__(self, *exc):
                    return False

            class _AbortingTxConn:
                def __init__(self, inner, inject_count: int = 1):
                    self._inner = inner
                    self.inject_remaining = inject_count
                    self.aborted = False
                    self.exec_count = 0
                    self.err_25p02 = 0
                    self.rollbacks = 0

                def cursor(self, *a, **kw):
                    return _AbortingTxCur(self._inner.cursor(*a, **kw), self)

                def commit(self):
                    if self.aborted:
                        self.err_25p02 += 1
                        raise _FakePgRollbackError("in_failed_sql_transaction", pgcode="25P02")
                    return self._inner.commit()

                def rollback(self):
                    self.aborted = False
                    self.rollbacks += 1
                    return self._inner.rollback()

                def close(self):
                    return self._inner.close()

            # (a) Direct _write_records_with_retry inside borrowed analytic tx fails immediately without retrying on aborted tx.
            _dir_ab = _AbortingTxConn(pg_tx, inject_count=1)
            with (
                mock.patch.object(rw, "_bound_live_transaction"),
                mock.patch.object(
                    rw,
                    "write_records",
                    side_effect=lambda *a, **kw: _dir_ab.cursor().execute("INSERT INTO public.event VALUES (1)"),
                ),
                rw._use_analytic_tx_conn(_dir_ab, ORG_A, pg_graph),
                pytest.raises(rw._RetryableAnalyticTxError) as _rtx_exc,
            ):
                rw._write_records_with_retry(
                    {"type": "EventRecorded", "id": "e_dir_ab"},
                    org_id=ORG_A,
                    graph_id=pg_graph,
                    position=False,
                    first_seq=1,
                    allocate=False,
                    lost=False,
                )
            assert _rtx_exc.value.reason == "lock_timeout"
            assert _dir_ab.exec_count == 1
            assert _dir_ab.err_25p02 == 0
            _dir_ab.rollback()

            # (b) End-to-end _fenced_create_event retries outer tx after 55P03 and succeeds on attempt 2 (0 x 25P02).
            _ab_c = _AbortingTxConn(pg_tx, inject_count=1)

            @contextmanager
            def _ab_c_scoped(_oid: str):
                yield _ab_c, _ab_c.cursor()

            _r_ab_c = _make_reading(
                conn["id"], metric_key="m_r7_ab_c", indicator_slug="m_r7_ab_c",
                value_props=quantity_props(15, unit="people", quantity_exponent=0),
                payload_hash="habc1", logical_source_key="synthetic_feed:r8_sdk",
            )
            _ab_c_id = _r_ab_c.snapshot_key.event_id(1)
            _ab_c_a, _ab_c_b = len(applied_calls), len(byte_calls)
            sdk._scoped_pg_record = _ab_c_scoped  # type: ignore[method-assign]
            try:
                with mock.patch.object(_r7_time, "sleep"):
                    _ab_c_res = sdk._fenced_create_event(
                        "ab retry create", "measurement", _server_id=_ab_c_id, aboutObject=ret_ind,
                        fencing_coordinate=_r_ab_c.snapshot_key.coordinate(), fencing_revision=1,
                        snapshotCoordinate=_r_ab_c.snapshot_key.coordinate(), sourceRevision=1, snapshotRunId="abc|sr=1",
                        payloadHash="habc1", definitionVersion="v1", admissionScope="org:default",
                        revision=1, observedAt="2026-12-20T15:00:00Z",
                        quantityMinor=15, quantityExponent=0, unit="people",
                    )
            finally:
                sdk._scoped_pg_record = _r8_scoped_pg  # type: ignore[method-assign]
            assert _ab_c_res.get("id") == _ab_c_id
            assert _ab_c.rollbacks >= 1 and _ab_c.err_25p02 == 0
            assert feed._event_props_by_id(_ab_c_id) is not None
            assert len(applied_calls) == _ab_c_a + 2
            assert len(byte_calls) == _ab_c_b + 2

            # (c) End-to-end _fenced_update_event retries outer tx after 55P03 and succeeds on attempt 2 (0 x 25P02).
            _ab_u = _AbortingTxConn(pg_tx, inject_count=1)

            @contextmanager
            def _ab_u_scoped(_oid: str):
                yield _ab_u, _ab_u.cursor()

            sdk._scoped_pg_record = _ab_u_scoped  # type: ignore[method-assign]
            try:
                with mock.patch.object(_r7_time, "sleep"):
                    _ab_u_res = sdk._fenced_update_event(
                        _ab_c_id,
                        fencing_coordinate=_r_ab_c.snapshot_key.coordinate(),
                        fencing_revision=2,
                        fencing_mode="strict_lt",
                        lastVerifiedSourceRevision=2,
                        lastVerifiedObservedAt="2026-12-20T19:00:00Z",
                    )
            finally:
                sdk._scoped_pg_record = _r8_scoped_pg  # type: ignore[method-assign]
            assert _ab_u_res.get("lastVerifiedSourceRevision") == 2
            assert _ab_u.rollbacks >= 1 and _ab_u.err_25p02 == 0
            assert feed._event_props_by_id(_ab_c_id).get("lastVerifiedSourceRevision") == 2

            # (d) Exhaustion raises IncompleteFeedProjectionError with 55P03 in cause chain, 0 x 25P02, journal rolled back.
            from tortoise.connectors.analytic_base import IncompleteFeedProjectionError

            _ab_ex = _AbortingTxConn(pg_tx, inject_count=rw.LIVE_WRITE_MAX_ATTEMPTS + 2)

            @contextmanager
            def _ab_ex_scoped(_oid: str):
                yield _ab_ex, _ab_ex.cursor()

            _r_ab_ex = _make_reading(
                conn["id"], metric_key="m_r7_ab_ex", indicator_slug="m_r7_ab_ex",
                value_props=quantity_props(16, unit="people", quantity_exponent=0),
                payload_hash="habex1", logical_source_key="synthetic_feed:r8_sdk",
            )
            _ab_ex_id = _r_ab_ex.snapshot_key.event_id(1)
            sdk._scoped_pg_record = _ab_ex_scoped  # type: ignore[method-assign]
            try:
                with (
                    mock.patch.object(_r7_time, "sleep"),
                    pytest.raises(IncompleteFeedProjectionError) as _ex_err,
                ):
                    sdk._fenced_create_event(
                        "ab exhaust create", "measurement", _server_id=_ab_ex_id, aboutObject=ret_ind,
                        fencing_coordinate=_r_ab_ex.snapshot_key.coordinate(), fencing_revision=1,
                        snapshotCoordinate=_r_ab_ex.snapshot_key.coordinate(), sourceRevision=1, snapshotRunId="abx|sr=1",
                        payloadHash="habex1", definitionVersion="v1", admissionScope="org:default",
                        revision=1, observedAt="2026-12-20T15:00:00Z",
                        quantityMinor=16, quantityExponent=0, unit="people",
                    )
            finally:
                sdk._scoped_pg_record = _r8_scoped_pg  # type: ignore[method-assign]
            assert _ab_ex.err_25p02 == 0
            assert _ab_ex.rollbacks >= rw.LIVE_WRITE_MAX_ATTEMPTS
            _cause_cur = _ex_err.value.__cause__
            _pgcodes: list[str] = []
            for _ in range(5):
                if _cause_cur is None:
                    break
                if getattr(_cause_cur, "pgcode", None):
                    _pgcodes.append(str(_cause_cur.pgcode))
                _cause_cur = _cause_cur.__cause__
            assert "55P03" in _pgcodes
            assert feed._event_props_by_id(_ab_ex_id) is None
            assert _ab_ex_id not in (events_dir / "events.jsonl").read_text(encoding="utf-8")

            # ── R8 regressions (R7 Code P1 #1, P1 #2, P2 #1, P2 #2) ──
            # R7 Code P1 #1: Rollback runs INSIDE _scoped_pg_record before the pooled connection is released.
            class _StrictPoolConn:
                def __init__(self, inner):
                    self._inner = inner
                    self.released = False
                    self.rolled_back_before_release = False
                    self.post_release_rollbacks = 0

                def cursor(self, *a, **kw):
                    return self._inner.cursor(*a, **kw)

                def commit(self):
                    return self._inner.commit()

                def rollback(self):
                    if self.released:
                        self.post_release_rollbacks += 1
                        raise RuntimeError("rollback_after_pool_release")
                    self.rolled_back_before_release = True
                    return self._inner.rollback()

                def close(self):
                    return self._inner.close()

            for _rb_mode in ("create", "update"):
                _sp_conn = _StrictPoolConn(pg_tx)

                @contextmanager
                def _sp_scoped(_oid: str, _c=_sp_conn):
                    _c.released = False
                    try:
                        yield _c, _c.cursor()
                    finally:
                        _c.released = True

                sdk._scoped_pg_record = _sp_scoped  # type: ignore[method-assign]
                try:
                    if _rb_mode == "create":
                        with pytest.raises(StaleSourceRevisionError):
                            sdk._fenced_create_event(
                                "stale rb create", "measurement", _server_id=_ab_c_id, aboutObject=ret_ind,
                                fencing_coordinate=_r_ab_c.snapshot_key.coordinate(), fencing_revision=1,
                                snapshotCoordinate=_r_ab_c.snapshot_key.coordinate(), sourceRevision=1,
                                snapshotRunId="srb|sr=1", payloadHash="hsrb1",
                                quantityMinor=1, quantityExponent=0, unit="people",
                            )
                    else:
                        with pytest.raises(StaleSourceRevisionError):
                            sdk._fenced_update_event(
                                _ab_c_id,
                                fencing_coordinate=_r_ab_c.snapshot_key.coordinate(),
                                fencing_revision=1,
                                fencing_mode="strict_lt",
                                lastVerifiedSourceRevision=1,
                            )
                finally:
                    sdk._scoped_pg_record = _r8_scoped_pg  # type: ignore[method-assign]
                assert _sp_conn.rolled_back_before_release is True, _rb_mode
                assert _sp_conn.post_release_rollbacks == 0, _rb_mode

            # R7 Code P1 #2: Graph-only update preserves journal entry if post-mutation readback fails.
            _j_before_rb_fail = (events_dir / "events.jsonl").read_text(encoding="utf-8")
            with (
                mock.patch.object(rw, "record_dsn", return_value=None),
                mock.patch.object(sdk, "_pg_record_scope", return_value=None),
                mock.patch.object(sdk, "_get_entity", side_effect=RuntimeError("post_mutation_readback_failed")),
                pytest.raises(RuntimeError, match="post_mutation_readback_failed"),
            ):
                sdk._fenced_update_event(
                    _go_u_id,
                    fencing_coordinate=_r_go_u.snapshot_key.coordinate(),
                    fencing_revision=14,
                    fencing_mode="strict_lt",
                    lastVerifiedSourceRevision=14,
                    lastVerifiedObservedAt="2026-12-20T19:00:00Z",
                )
            assert feed._event_props_by_id(_go_u_id).get("lastVerifiedSourceRevision") == 14
            assert (events_dir / "events.jsonl").read_text(encoding="utf-8").count("FencedWriteAborted") == _j_before_rb_fail.count("FencedWriteAborted")

            # R7 Code P2 #1: Direct 55P03 exhaustion during advisory lock normalizes to IncompleteFeedProjectionError.
            for _ex_mode in ("create", "update"):
                _sp_ex = _StrictPoolConn(pg_tx)

                @contextmanager
                def _sp_ex_scoped(_oid: str, _c=_sp_ex):
                    _c.released = False
                    try:
                        yield _c, _c.cursor()
                    finally:
                        _c.released = True

                sdk._scoped_pg_record = _sp_ex_scoped  # type: ignore[method-assign]
                try:
                    with (
                        mock.patch.object(_r7_time, "sleep"),
                        mock.patch.object(
                            sdk,
                            "_acquire_pg_analytic_fence_lock",
                            side_effect=_FakePgRollbackError("lock_not_available", pgcode="55P03"),
                        ),
                        pytest.raises(IncompleteFeedProjectionError) as _dir_ex_err,
                    ):
                        if _ex_mode == "create":
                            sdk._fenced_create_event(
                                "dir lock exhaust", "measurement", _server_id=_ab_ex_id, aboutObject=ret_ind,
                                fencing_coordinate=_r_ab_ex.snapshot_key.coordinate(), fencing_revision=1,
                                snapshotCoordinate=_r_ab_ex.snapshot_key.coordinate(), sourceRevision=1,
                                snapshotRunId="dlx|sr=1", payloadHash="hdlx1",
                                quantityMinor=1, quantityExponent=0, unit="people",
                            )
                        else:
                            sdk._fenced_update_event(
                                _ab_c_id,
                                fencing_coordinate=_r_ab_c.snapshot_key.coordinate(),
                                fencing_revision=3,
                                fencing_mode="strict_lt",
                                lastVerifiedSourceRevision=3,
                            )
                finally:
                    sdk._scoped_pg_record = _r8_scoped_pg  # type: ignore[method-assign]
                assert getattr(_dir_ex_err.value.__cause__, "pgcode", None) == "55P03", _ex_mode
                assert _sp_ex.rolled_back_before_release is True and _sp_ex.post_release_rollbacks == 0

            # R7 Code P2 #2: Rejected graph-only repair (racing peer retires node after _verify_create) skips aboutObject edge wiring.
            _r_rej_rep = _make_reading(
                conn["id"], metric_key="m_r8_rej_rep", indicator_slug="m_r8_rej_rep",
                value_props=quantity_props(12, unit="people", quantity_exponent=0),
                payload_hash="hrr12", logical_source_key="synthetic_feed:r8_sdk",
            )
            _rej_rep_id = _r_rej_rep.snapshot_key.event_id(7)
            with mock.patch.object(rw, "record_dsn", return_value=None), mock.patch.object(sdk, "_pg_record_scope", return_value=None):
                sdk._fenced_create_event(
                    "rej rep base", "measurement", _server_id=_rej_rep_id, aboutObject=ret_ind,
                    fencing_coordinate=_r_rej_rep.snapshot_key.coordinate(), fencing_revision=7,
                    snapshotCoordinate=_r_rej_rep.snapshot_key.coordinate(), sourceRevision=7, snapshotRunId="rr|sr=7",
                    payloadHash="hrr12", definitionVersion="v1", admissionScope="org:default",
                    revision=7, observedAt="2026-12-20T15:00:00Z",
                    quantityMinor=12, quantityExponent=0, unit="people",
                )
            orig_gq("MATCH (e:Event {id: $eid})-[r:aboutObject]->() DELETE r", params={"eid": _rej_rep_id})
            _rej_race_fired = {"done": False}

            def _inject_rej_race(cypher, *a, **kw):
                _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                if (
                    not _rej_race_fired["done"]
                    and "RETURN count(e)" in cypher
                    and isinstance(_pa, dict)
                    and _pa.get("eid") == _rej_rep_id
                ):
                    _rej_race_fired["done"] = True
                    orig_gq(
                        "MATCH (e:Event {id: $eid}) SET e.status = 'retracted', e.lastVerifiedSourceRevision = 12",
                        params={"eid": _rej_rep_id},
                    )
                return orig_gq(cypher, *a, **kw)

            _about_edge_calls: list[str] = []
            _proj_ref = sdk._get_proj()
            _orig_cae = _proj_ref.create_about_edge

            def _spy_cae(src_eid, *a, **kw):
                _about_edge_calls.append(str(src_eid))
                return _orig_cae(src_eid, *a, **kw)

            with (
                mock.patch.object(rw, "record_dsn", return_value=None),
                mock.patch.object(sdk, "_pg_record_scope", return_value=None),
                mock.patch.object(raw_g, "query", side_effect=_inject_rej_race),
                mock.patch.object(_proj_ref, "create_about_edge", side_effect=_spy_cae),
                pytest.raises(StaleSourceRevisionError, match="stale_graph_fenced_repair"),
            ):
                sdk._fenced_create_event(
                    "rej rep stale", "measurement", _server_id=_rej_rep_id, aboutObject=ret_ind,
                    fencing_coordinate=_r_rej_rep.snapshot_key.coordinate(), fencing_revision=9,
                    allow_same_id_repair=True,
                    snapshotCoordinate=_r_rej_rep.snapshot_key.coordinate(), sourceRevision=9, snapshotRunId="rr|sr=9",
                    payloadHash="hrr12", definitionVersion="v1", admissionScope="org:default",
                    revision=9, observedAt="2026-12-20T14:00:00Z",
                    quantityMinor=12, quantityExponent=0, unit="people",
                )
            assert _rej_race_fired["done"] is True
            assert _rej_rep_id not in _about_edge_calls
            assert proj_g.ro_query(
                "MATCH (e:Event {id: $eid})-[:aboutObject]->() RETURN count(*)",
                params={"eid": _rej_rep_id},
            ).result_set[0][0] == 0
            assert feed._event_props_by_id(_rej_rep_id).get("status") == "retracted"
            assert feed._event_props_by_id(_rej_rep_id).get("lastVerifiedSourceRevision") == 12

            # R8 Test #2: Rejected graph-only repair via else fallback (aboutEntities + authoredBy, no aboutObject).
            _r_rej_ent = _make_reading(
                conn["id"], metric_key="m_r9_rej_ent", indicator_slug="m_r9_rej_ent",
                value_props=quantity_props(15, unit="people", quantity_exponent=0),
                payload_hash="hre15", logical_source_key="synthetic_feed:r8_sdk",
            )
            _rej_ent_id = _r_rej_ent.snapshot_key.event_id(7)
            with mock.patch.object(rw, "record_dsn", return_value=None), mock.patch.object(sdk, "_pg_record_scope", return_value=None):
                sdk._fenced_create_event(
                    "rej ent base", "measurement", _server_id=_rej_ent_id,
                    fencing_coordinate=_r_rej_ent.snapshot_key.coordinate(), fencing_revision=7,
                    snapshotCoordinate=_r_rej_ent.snapshot_key.coordinate(), sourceRevision=7, snapshotRunId="re|sr=7",
                    payloadHash="hre15", definitionVersion="v1", admissionScope="org:default",
                    revision=7, observedAt="2026-12-20T15:00:00Z",
                    quantityMinor=15, quantityExponent=0, unit="people",
                )
            _rej_ent_fired = {"done": False}

            def _inject_rej_ent_race(cypher, *a, **kw):
                _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                if (
                    not _rej_ent_fired["done"]
                    and "RETURN count(e)" in cypher
                    and isinstance(_pa, dict)
                    and _pa.get("eid") == _rej_ent_id
                ):
                    _rej_ent_fired["done"] = True
                    orig_gq(
                        "MATCH (e:Event {id: $eid}) SET e.status = 'retracted', e.lastVerifiedSourceRevision = 12",
                        params={"eid": _rej_ent_id},
                    )
                return orig_gq(cypher, *a, **kw)

            _authored_calls: list[str] = []
            _orig_cab = _proj_ref.create_authored_by

            def _spy_cab(src_eid, *a, **kw):
                _authored_calls.append(str(src_eid))
                return _orig_cab(src_eid, *a, **kw)

            _j_before_rej_ent = (events_dir / "events.jsonl").read_text(encoding="utf-8").count("FencedWriteAborted")
            with (
                mock.patch.object(rw, "record_dsn", return_value=None),
                mock.patch.object(sdk, "_pg_record_scope", return_value=None),
                mock.patch.object(raw_g, "query", side_effect=_inject_rej_ent_race),
                mock.patch.object(_proj_ref, "create_authored_by", side_effect=_spy_cab),
                pytest.raises(StaleSourceRevisionError, match="stale_graph_fenced_repair"),
            ):
                sdk._fenced_create_event(
                    "rej ent stale", "measurement", _server_id=_rej_ent_id,
                    aboutEntities=[ret_ind], authoredBy="subj_r9_author",
                    fencing_coordinate=_r_rej_ent.snapshot_key.coordinate(), fencing_revision=9,
                    allow_same_id_repair=True,
                    snapshotCoordinate=_r_rej_ent.snapshot_key.coordinate(), sourceRevision=9, snapshotRunId="re|sr=9",
                    payloadHash="hre15", definitionVersion="v1", admissionScope="org:default",
                    revision=9, observedAt="2026-12-20T14:00:00Z",
                    quantityMinor=15, quantityExponent=0, unit="people",
                )
            assert _rej_ent_fired["done"] is True
            assert _rej_ent_id not in _authored_calls
            assert proj_g.ro_query(
                "MATCH (e:Event {id: $eid})-[:authoredBy]->() RETURN count(*)",
                params={"eid": _rej_ent_id},
            ).result_set[0][0] == 0
            assert proj_g.ro_query(
                "MATCH (e:Event {id: $eid})-[:aboutObject]->() RETURN count(*)",
                params={"eid": _rej_ent_id},
            ).result_set[0][0] == 0
            assert (events_dir / "events.jsonl").read_text(encoding="utf-8").count("FencedWriteAborted") >= _j_before_rej_ent + 1

            # R8 Code P1 #1: Rejected graph-only repair neutralizes journal entries and preserves rev 7 on isolated rebuild.
            _r_rej_reb = _make_reading(
                conn["id"], metric_key="m_r9_rej_reb", indicator_slug="m_r9_rej_reb",
                value_props=quantity_props(16, unit="people", quantity_exponent=0),
                payload_hash="hrb16", logical_source_key="synthetic_feed:r8_sdk",
            )
            _rej_reb_id = _r_rej_reb.snapshot_key.event_id(7)
            with mock.patch.object(rw, "record_dsn", return_value=None), mock.patch.object(sdk, "_pg_record_scope", return_value=None):
                sdk._fenced_create_event(
                    "rej reb base", "measurement", _server_id=_rej_reb_id,
                    fencing_coordinate=_r_rej_reb.snapshot_key.coordinate(), fencing_revision=7,
                    snapshotCoordinate=_r_rej_reb.snapshot_key.coordinate(), sourceRevision=7, snapshotRunId="rb|sr=7",
                    payloadHash="hrb16", definitionVersion="v1", admissionScope="org:default",
                    revision=7, observedAt="2026-12-20T15:00:00Z",
                    quantityMinor=16, quantityExponent=0, unit="people",
                )
            _rej_reb_fired = {"done": False}

            def _inject_rej_reb_race(cypher, *a, **kw):
                _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                if (
                    not _rej_reb_fired["done"]
                    and "RETURN count(e)" in cypher
                    and isinstance(_pa, dict)
                    and _pa.get("eid") == _rej_reb_id
                ):
                    _rej_reb_fired["done"] = True
                    orig_gq(
                        "MATCH (e:Event {id: $eid}) SET e.status = 'retracted', e.lastVerifiedSourceRevision = 12",
                        params={"eid": _rej_reb_id},
                    )
                return orig_gq(cypher, *a, **kw)

            _j_before_reb = (events_dir / "events.jsonl").read_text(encoding="utf-8").count("FencedWriteAborted")
            with (
                mock.patch.object(rw, "record_dsn", return_value=None),
                mock.patch.object(sdk, "_pg_record_scope", return_value=None),
                mock.patch.object(raw_g, "query", side_effect=_inject_rej_reb_race),
                pytest.raises(StaleSourceRevisionError, match="stale_graph_fenced_repair"),
            ):
                sdk._fenced_create_event(
                    "rej reb stale", "measurement", _server_id=_rej_reb_id, aboutObject=ret_ind,
                    fencing_coordinate=_r_rej_reb.snapshot_key.coordinate(), fencing_revision=9,
                    allow_same_id_repair=True,
                    snapshotCoordinate=_r_rej_reb.snapshot_key.coordinate(), sourceRevision=9, snapshotRunId="rb|sr=9",
                    payloadHash="hrb16", definitionVersion="v1", admissionScope="org:default",
                    revision=9, observedAt="2026-12-20T14:00:00Z",
                    quantityMinor=16, quantityExponent=0, unit="people",
                )
            assert _rej_reb_fired["done"] is True
            assert (events_dir / "events.jsonl").read_text(encoding="utf-8").count("FencedWriteAborted") >= _j_before_reb + 2
            _reb_sdk = sdk_factory()
            try:
                _reb_sdk._get_proj().rebuild(sdk._get_event_log(), confirm_destructive=True)
                _reb_row = _reb_sdk._get_proj().g.ro_query(
                    "MATCH (e:Event {id: $eid}) RETURN properties(e)",
                    params={"eid": _rej_reb_id},
                ).result_set
                assert _reb_row and _reb_row[0][0].get("sourceRevision") == 7
                assert _reb_sdk._get_proj().g.ro_query(
                    "MATCH (e:Event {id: $eid})-[:aboutObject]->() RETURN count(*)",
                    params={"eid": _rej_reb_id},
                ).result_set[0][0] == 0
            finally:
                _reb_sdk.close()

            # R8 Code P2 #3: Peer retraction on the SECOND guarded repair query (RETURN count(n)) also suppresses wiring & rolls back journal.
            _r_rej_ext = _make_reading(
                conn["id"], metric_key="m_r9_rej_ext", indicator_slug="m_r9_rej_ext",
                value_props=quantity_props(17, unit="people", quantity_exponent=0),
                payload_hash="hxt17", logical_source_key="synthetic_feed:r8_sdk",
            )
            _rej_ext_id = _r_rej_ext.snapshot_key.event_id(7)
            with mock.patch.object(rw, "record_dsn", return_value=None), mock.patch.object(sdk, "_pg_record_scope", return_value=None):
                sdk._fenced_create_event(
                    "rej ext base", "measurement", _server_id=_rej_ext_id, aboutObject=ret_ind,
                    fencing_coordinate=_r_rej_ext.snapshot_key.coordinate(), fencing_revision=7,
                    snapshotCoordinate=_r_rej_ext.snapshot_key.coordinate(), sourceRevision=7, snapshotRunId="rx|sr=7",
                    payloadHash="hxt17", definitionVersion="v1", admissionScope="org:default",
                    revision=7, observedAt="2026-12-20T15:00:00Z",
                    quantityMinor=17, quantityExponent=0, unit="people",
                )
            orig_gq("MATCH (e:Event {id: $eid})-[r:aboutObject]->() DELETE r", params={"eid": _rej_ext_id})
            _rej_ext_fired = {"done": False}

            def _inject_rej_ext_race(cypher, *a, **kw):
                _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                if (
                    not _rej_ext_fired["done"]
                    and "RETURN count(e)" in cypher
                    and isinstance(_pa, dict)
                    and _pa.get("eid") == _rej_ext_id
                ):
                    _rej_ext_fired["done"] = True
                    orig_gq(
                        "MATCH (e:Event {id: $eid}) SET e.status = 'retracted', e.lastVerifiedSourceRevision = 12",
                        params={"eid": _rej_ext_id},
                    )
                return orig_gq(cypher, *a, **kw)

            _j_before_ext = (events_dir / "events.jsonl").read_text(encoding="utf-8").count("FencedWriteAborted")
            with (
                mock.patch.object(rw, "record_dsn", return_value=None),
                mock.patch.object(sdk, "_pg_record_scope", return_value=None),
                mock.patch.object(raw_g, "query", side_effect=_inject_rej_ext_race),
                mock.patch.object(_proj_ref, "create_about_edge", side_effect=_spy_cae),
                pytest.raises(StaleSourceRevisionError, match="stale_graph_fenced_repair"),
            ):
                sdk._fenced_create_event(
                    "rej ext stale", "measurement", _server_id=_rej_ext_id, aboutObject=ret_ind,
                    fencing_coordinate=_r_rej_ext.snapshot_key.coordinate(), fencing_revision=9,
                    allow_same_id_repair=True, startedAt="2099-01-01T00:00:00Z",
                    snapshotCoordinate=_r_rej_ext.snapshot_key.coordinate(), sourceRevision=9, snapshotRunId="rx|sr=9",
                    payloadHash="hxt17", definitionVersion="v1", admissionScope="org:default",
                    revision=9, observedAt="2026-12-20T14:00:00Z",
                    quantityMinor=17, quantityExponent=0, unit="people",
                )
            assert _rej_ext_fired["done"] is True
            assert _rej_ext_id not in _about_edge_calls
            assert proj_g.ro_query(
                "MATCH (e:Event {id: $eid})-[:aboutObject]->() RETURN count(*)",
                params={"eid": _rej_ext_id},
            ).result_set[0][0] == 0
            assert (events_dir / "events.jsonl").read_text(encoding="utf-8").count("FencedWriteAborted") >= _j_before_ext + 2
            assert feed._event_props_by_id(_rej_ext_id).get("status") == "retracted"
            assert feed._event_props_by_id(_rej_ext_id).get("lastVerifiedSourceRevision") == 12
            assert feed._event_props_by_id(_rej_ext_id).get("startedAt") != "2099-01-01T00:00:00Z"

            # R8 Code P1 #2: Ambiguous lost graph responses reconcile before rolling back journal entries.
            # (a) Response lost AFTER guarded rev-15 update mutated the graph -> journal preserved.
            _lost_ok_fired = {"done": False}

            def _inject_lost_ok(cypher, *a, **kw):
                _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                if (
                    not _lost_ok_fired["done"]
                    and "WHERE " in cypher
                    and isinstance(_pa, dict)
                    and _pa.get("id") == _go_u_id
                    and _pa.get("__frev") == 15
                ):
                    _lost_ok_fired["done"] = True
                    orig_gq(cypher, *a, **kw)
                    raise TimeoutError("lost_graph_response")
                return orig_gq(cypher, *a, **kw)

            _j_before_lost_ok = (events_dir / "events.jsonl").read_text(encoding="utf-8").count("FencedWriteAborted")
            with (
                mock.patch.object(rw, "record_dsn", return_value=None),
                mock.patch.object(sdk, "_pg_record_scope", return_value=None),
                mock.patch.object(raw_g, "query", side_effect=_inject_lost_ok),
                pytest.raises(TimeoutError, match="lost_graph_response"),
            ):
                sdk._fenced_update_event(
                    _go_u_id,
                    fencing_coordinate=_r_go_u.snapshot_key.coordinate(),
                    fencing_revision=15,
                    fencing_mode="strict_lt",
                    lastVerifiedSourceRevision=15,
                    lastVerifiedObservedAt="2026-12-20T20:00:00Z",
                )
            assert _lost_ok_fired["done"] is True
            assert feed._event_props_by_id(_go_u_id).get("lastVerifiedSourceRevision") == 15
            assert (events_dir / "events.jsonl").read_text(encoding="utf-8").count("FencedWriteAborted") == _j_before_lost_ok

            # (b1) R9 Code P1 #1: Orphan compensation (status='retracted' -> canonical 'deprecated') + lost response -> committed.
            _r_go_comp = _make_reading(
                conn["id"], metric_key="m_r10_go_comp", indicator_slug="m_r10_go_comp",
                value_props=quantity_props(7, unit="people", quantity_exponent=0),
                payload_hash="hgoc7", logical_source_key="synthetic_feed:r8_sdk",
            )
            _go_u_comp_id = _r_go_comp.snapshot_key.event_id(7)
            with mock.patch.object(rw, "record_dsn", return_value=None), mock.patch.object(sdk, "_pg_record_scope", return_value=None):
                sdk._fenced_create_event(
                    "go comp base", "measurement", _server_id=_go_u_comp_id, aboutObject=ret_ind,
                    fencing_coordinate=_r_go_comp.snapshot_key.coordinate(), fencing_revision=7,
                    snapshotCoordinate=_r_go_comp.snapshot_key.coordinate(), sourceRevision=7, snapshotRunId="gc|sr=7",
                    payloadHash="hgoc7", definitionVersion="v1", admissionScope="org:default",
                    revision=7, observedAt="2026-12-20T15:00:00Z",
                    quantityMinor=7, quantityExponent=0, unit="people",
                )
            _lost_comp_fired = {"done": False}
            _reconcile_outcomes: list[str] = []
            _orig_rec_amb = sdk._reconcile_ambiguous_graph_fenced_update

            def _spy_rec_amb(*a, **kw):
                _out = _orig_rec_amb(*a, **kw)
                _reconcile_outcomes.append(_out)
                return _out

            def _inject_lost_comp(cypher, *a, **kw):
                _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                if (
                    not _lost_comp_fired["done"]
                    and "WHERE " in cypher
                    and isinstance(_pa, dict)
                    and _pa.get("id") == _go_u_comp_id
                    and _pa.get("__frev") == 7
                ):
                    _lost_comp_fired["done"] = True
                    orig_gq(cypher, *a, **kw)
                    raise TimeoutError("lost_comp_response")
                return orig_gq(cypher, *a, **kw)

            _j_before_lost_comp = (events_dir / "events.jsonl").read_text(encoding="utf-8").count("FencedWriteAborted")
            with (
                mock.patch.object(rw, "record_dsn", return_value=None),
                mock.patch.object(sdk, "_pg_record_scope", return_value=None),
                mock.patch.object(raw_g, "query", side_effect=_inject_lost_comp),
                mock.patch.object(sdk, "_reconcile_ambiguous_graph_fenced_update", side_effect=_spy_rec_amb),
                pytest.raises(TimeoutError, match="lost_comp_response"),
            ):
                sdk._fenced_update_event(
                    _go_u_comp_id,
                    fencing_coordinate=_r_go_comp.snapshot_key.coordinate(),
                    fencing_revision=7,
                    fencing_mode="compensate_orphan",
                    expected_snapshot_run_id="gc|sr=7",
                    status="retracted",
                    retractedReason="orphan_r10",
                    retractedObservedAt="2026-12-20T21:00:00Z",
                )
            assert _lost_comp_fired["done"] is True
            assert feed._event_props_by_id(_go_u_comp_id).get("status") == "deprecated"
            assert _reconcile_outcomes == ["committed"]
            assert (events_dir / "events.jsonl").read_text(encoding="utf-8").count("FencedWriteAborted") == _j_before_lost_comp

            # (b2) R9 Code P1 #2a: Committed rev-11 verification followed by peer supersession -> committed.
            _r_go_sup = _make_reading(
                conn["id"], metric_key="m_r10_go_sup", indicator_slug="m_r10_go_sup",
                value_props=quantity_props(7, unit="people", quantity_exponent=0),
                payload_hash="hgos7", logical_source_key="synthetic_feed:r8_sdk",
            )
            _go_u_sup_id = _r_go_sup.snapshot_key.event_id(7)
            with mock.patch.object(rw, "record_dsn", return_value=None), mock.patch.object(sdk, "_pg_record_scope", return_value=None):
                sdk._fenced_create_event(
                    "go sup base", "measurement", _server_id=_go_u_sup_id, aboutObject=ret_ind,
                    fencing_coordinate=_r_go_sup.snapshot_key.coordinate(), fencing_revision=7,
                    snapshotCoordinate=_r_go_sup.snapshot_key.coordinate(), sourceRevision=7, snapshotRunId="gs|sr=7",
                    payloadHash="hgos7", definitionVersion="v1", admissionScope="org:default",
                    revision=7, observedAt="2026-12-20T15:00:00Z",
                    quantityMinor=7, quantityExponent=0, unit="people",
                )
            _lost_sup_fired = {"done": False}
            _reconcile_outcomes.clear()

            def _inject_lost_then_sup(cypher, *a, **kw):
                _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                if (
                    not _lost_sup_fired["done"]
                    and "WHERE " in cypher
                    and isinstance(_pa, dict)
                    and _pa.get("id") == _go_u_sup_id
                    and _pa.get("__frev") == 11
                ):
                    _lost_sup_fired["done"] = True
                    orig_gq(cypher, *a, **kw)
                    orig_gq(
                        "MATCH (e:Event {id: $eid}) SET e.status = 'deprecated', e.supersededBy = 'evt_peer_sup_r10'",
                        params={"eid": _go_u_sup_id},
                    )
                    raise TimeoutError("lost_then_superseded")
                return orig_gq(cypher, *a, **kw)

            _j_before_lost_sup = (events_dir / "events.jsonl").read_text(encoding="utf-8").count("FencedWriteAborted")
            with (
                mock.patch.object(rw, "record_dsn", return_value=None),
                mock.patch.object(sdk, "_pg_record_scope", return_value=None),
                mock.patch.object(raw_g, "query", side_effect=_inject_lost_then_sup),
                mock.patch.object(sdk, "_reconcile_ambiguous_graph_fenced_update", side_effect=_spy_rec_amb),
                pytest.raises(TimeoutError, match="lost_then_superseded"),
            ):
                sdk._fenced_update_event(
                    _go_u_sup_id,
                    fencing_coordinate=_r_go_sup.snapshot_key.coordinate(),
                    fencing_revision=11,
                    fencing_mode="strict_lt",
                    lastVerifiedSourceRevision=11,
                    lastVerifiedObservedAt="2026-12-20T21:30:00Z",
                )
            assert _lost_sup_fired["done"] is True
            assert _reconcile_outcomes == ["committed"]
            assert (events_dir / "events.jsonl").read_text(encoding="utf-8").count("FencedWriteAborted") == _j_before_lost_sup

            # (b3) R9 Code P1 #2b: Peer retracted to rev 12 + ambiguous TimeoutError -> uncertain (journal preserved).
            _r_go_peer = _make_reading(
                conn["id"], metric_key="m_r9_go_peer", indicator_slug="m_r9_go_peer",
                value_props=quantity_props(7, unit="people", quantity_exponent=0),
                payload_hash="hgop7", logical_source_key="synthetic_feed:r8_sdk",
            )
            _go_u_peer_id = _r_go_peer.snapshot_key.event_id(7)
            with mock.patch.object(rw, "record_dsn", return_value=None), mock.patch.object(sdk, "_pg_record_scope", return_value=None):
                sdk._fenced_create_event(
                    "go peer base", "measurement", _server_id=_go_u_peer_id, aboutObject=ret_ind,
                    fencing_coordinate=_r_go_peer.snapshot_key.coordinate(), fencing_revision=7,
                    snapshotCoordinate=_r_go_peer.snapshot_key.coordinate(), sourceRevision=7, snapshotRunId="gp|sr=7",
                    payloadHash="hgop7", definitionVersion="v1", admissionScope="org:default",
                    revision=7, observedAt="2026-12-20T15:00:00Z",
                    quantityMinor=7, quantityExponent=0, unit="people",
                )
            _lost_peer_fired = {"done": False}
            _reconcile_outcomes.clear()

            def _inject_lost_peer(cypher, *a, **kw):
                _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                if (
                    not _lost_peer_fired["done"]
                    and "WHERE " in cypher
                    and isinstance(_pa, dict)
                    and _pa.get("id") == _go_u_peer_id
                    and _pa.get("__frev") == 11
                ):
                    _lost_peer_fired["done"] = True
                    orig_gq(
                        "MATCH (e:Event {id: $eid}) SET e.status = 'retracted', e.lastVerifiedSourceRevision = 12",
                        params={"eid": _go_u_peer_id},
                    )
                    raise TimeoutError("lost_after_peer")
                return orig_gq(cypher, *a, **kw)

            _j_before_lost_peer = (events_dir / "events.jsonl").read_text(encoding="utf-8").count("FencedWriteAborted")
            with (
                mock.patch.object(rw, "record_dsn", return_value=None),
                mock.patch.object(sdk, "_pg_record_scope", return_value=None),
                mock.patch.object(raw_g, "query", side_effect=_inject_lost_peer),
                mock.patch.object(sdk, "_reconcile_ambiguous_graph_fenced_update", side_effect=_spy_rec_amb),
                pytest.raises(TimeoutError, match="lost_after_peer"),
            ):
                sdk._fenced_update_event(
                    _go_u_peer_id,
                    fencing_coordinate=_r_go_peer.snapshot_key.coordinate(),
                    fencing_revision=11,
                    fencing_mode="strict_lt",
                    lastVerifiedSourceRevision=11,
                    lastVerifiedObservedAt="2026-12-20T21:00:00Z",
                )
            assert _lost_peer_fired["done"] is True
            assert feed._event_props_by_id(_go_u_peer_id).get("status") == "retracted"
            assert feed._event_props_by_id(_go_u_peer_id).get("lastVerifiedSourceRevision") == 12
            assert _reconcile_outcomes == ["uncertain"]
            assert (events_dir / "events.jsonl").read_text(encoding="utf-8").count("FencedWriteAborted") == _j_before_lost_peer

            # (b4) Pre-write failure BEFORE proj.g.query (graph_write_attempted == False) -> journal rolled back.
            _orig_exec_ro = raw_g.ro_query
            _pre_ro_state = {"armed": False, "fired": False}
            _orig_exec_fgu = sdk._exec_fenced_event_graph_update

            def _arm_pre_ro(*a, **kw):
                _pre_ro_state["armed"] = True
                try:
                    return _orig_exec_fgu(*a, **kw)
                finally:
                    _pre_ro_state["armed"] = False

            def _fail_pre_ro(cypher, *a, **kw):
                if _pre_ro_state["armed"] and not _pre_ro_state["fired"]:
                    _pre_ro_state["fired"] = True
                    raise RuntimeError("pre_query_ro_failed")
                return _orig_exec_ro(cypher, *a, **kw)

            _j_before_pre_ro = (events_dir / "events.jsonl").read_text(encoding="utf-8").count("FencedWriteAborted")
            with (
                mock.patch.object(rw, "record_dsn", return_value=None),
                mock.patch.object(sdk, "_pg_record_scope", return_value=None),
                mock.patch.object(sdk, "_exec_fenced_event_graph_update", side_effect=_arm_pre_ro),
                mock.patch.object(raw_g, "ro_query", side_effect=_fail_pre_ro),
                pytest.raises(RuntimeError, match="pre_query_ro_failed"),
            ):
                sdk._fenced_update_event(
                    _go_u_id,
                    fencing_coordinate=_r_go_u.snapshot_key.coordinate(),
                    fencing_revision=16,
                    fencing_mode="strict_lt",
                    lastVerifiedSourceRevision=16,
                )
            assert _pre_ro_state["fired"] is True
            assert (events_dir / "events.jsonl").read_text(encoding="utf-8").count("FencedWriteAborted") >= _j_before_pre_ro + 1

            # (c) Lost response + readback unreachable -> uncertain outcome preserves journal entries.
            _r_go_unc = _make_reading(
                conn["id"], metric_key="m_r9_go_unc", indicator_slug="m_r9_go_unc",
                value_props=quantity_props(7, unit="people", quantity_exponent=0),
                payload_hash="hgou_unc7", logical_source_key="synthetic_feed:r8_sdk",
            )
            _go_u_unc_id = _r_go_unc.snapshot_key.event_id(7)
            with mock.patch.object(rw, "record_dsn", return_value=None), mock.patch.object(sdk, "_pg_record_scope", return_value=None):
                sdk._fenced_create_event(
                    "go unc base", "measurement", _server_id=_go_u_unc_id, aboutObject=ret_ind,
                    fencing_coordinate=_r_go_unc.snapshot_key.coordinate(), fencing_revision=7,
                    snapshotCoordinate=_r_go_unc.snapshot_key.coordinate(), sourceRevision=7, snapshotRunId="gu|sr=7",
                    payloadHash="hgou_unc7", definitionVersion="v1", admissionScope="org:default",
                    revision=7, observedAt="2026-12-20T15:00:00Z",
                    quantityMinor=7, quantityExponent=0, unit="people",
                )
            _lost_unc_fired = {"done": False}
            _orig_raw_ro_q = raw_g.ro_query

            def _inject_lost_unc(cypher, *a, **kw):
                _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                if (
                    not _lost_unc_fired["done"]
                    and "WHERE " in cypher
                    and isinstance(_pa, dict)
                    and _pa.get("id") == _go_u_unc_id
                    and _pa.get("__frev") == 11
                ):
                    _lost_unc_fired["done"] = True
                    orig_gq(cypher, *a, **kw)
                    raise TimeoutError("lost_resp")
                return orig_gq(cypher, *a, **kw)

            def _fail_ro_after_lost(cypher, *a, **kw):
                if _lost_unc_fired["done"]:
                    raise TimeoutError("readback_down")
                return _orig_raw_ro_q(cypher, *a, **kw)

            _j_before_lost_unc = (events_dir / "events.jsonl").read_text(encoding="utf-8").count("FencedWriteAborted")
            with (
                mock.patch.object(rw, "record_dsn", return_value=None),
                mock.patch.object(sdk, "_pg_record_scope", return_value=None),
                mock.patch.object(raw_g, "query", side_effect=_inject_lost_unc),
                mock.patch.object(raw_g, "ro_query", side_effect=_fail_ro_after_lost),
                pytest.raises(TimeoutError, match="lost_resp"),
            ):
                sdk._fenced_update_event(
                    _go_u_unc_id,
                    fencing_coordinate=_r_go_unc.snapshot_key.coordinate(),
                    fencing_revision=11,
                    fencing_mode="strict_lt",
                    lastVerifiedSourceRevision=11,
                    lastVerifiedObservedAt="2026-12-20T22:00:00Z",
                )
            assert _lost_unc_fired["done"] is True
            assert (events_dir / "events.jsonl").read_text(encoding="utf-8").count("FencedWriteAborted") == _j_before_lost_unc
            assert feed._event_props_by_id(_go_u_unc_id).get("lastVerifiedSourceRevision") == 11

            # R9 Code P1 #3: Rejected repair whose _get_entity readback raises STILL propagates rejection & rolls back journal.
            _r_rej_exc = _make_reading(
                conn["id"], metric_key="m_r10_rej_exc", indicator_slug="m_r10_rej_exc",
                value_props=quantity_props(18, unit="people", quantity_exponent=0),
                payload_hash="hrx18", logical_source_key="synthetic_feed:r8_sdk",
            )
            _rej_exc_id = _r_rej_exc.snapshot_key.event_id(7)
            with mock.patch.object(rw, "record_dsn", return_value=None), mock.patch.object(sdk, "_pg_record_scope", return_value=None):
                sdk._fenced_create_event(
                    "rej exc base", "measurement", _server_id=_rej_exc_id,
                    fencing_coordinate=_r_rej_exc.snapshot_key.coordinate(), fencing_revision=7,
                    snapshotCoordinate=_r_rej_exc.snapshot_key.coordinate(), sourceRevision=7, snapshotRunId="rexc|sr=7",
                    payloadHash="hrx18", definitionVersion="v1", admissionScope="org:default",
                    revision=7, observedAt="2026-12-20T15:00:00Z",
                    quantityMinor=18, quantityExponent=0, unit="people",
                )
            _rej_exc_fired = {"done": False}

            def _inject_rej_exc_race(cypher, *a, **kw):
                _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                if (
                    not _rej_exc_fired["done"]
                    and "RETURN count(e)" in cypher
                    and isinstance(_pa, dict)
                    and _pa.get("eid") == _rej_exc_id
                ):
                    _rej_exc_fired["done"] = True
                    orig_gq(
                        "MATCH (e:Event {id: $eid}) SET e.status = 'retracted', e.lastVerifiedSourceRevision = 12",
                        params={"eid": _rej_exc_id},
                    )
                return orig_gq(cypher, *a, **kw)

            _j_before_rej_exc = (events_dir / "events.jsonl").read_text(encoding="utf-8").count("FencedWriteAborted")
            with (
                mock.patch.object(rw, "record_dsn", return_value=None),
                mock.patch.object(sdk, "_pg_record_scope", return_value=None),
                mock.patch.object(raw_g, "query", side_effect=_inject_rej_exc_race),
                mock.patch.object(sdk, "_get_entity", side_effect=RuntimeError("readback_boom_r10")),
                pytest.raises(RuntimeError, match="readback_boom_r10"),
            ):
                sdk._fenced_create_event(
                    "rej exc stale", "measurement", _server_id=_rej_exc_id, aboutObject=ret_ind,
                    fencing_coordinate=_r_rej_exc.snapshot_key.coordinate(), fencing_revision=9,
                    allow_same_id_repair=True,
                    snapshotCoordinate=_r_rej_exc.snapshot_key.coordinate(), sourceRevision=9, snapshotRunId="rexc|sr=9",
                    payloadHash="hrx18", definitionVersion="v1", admissionScope="org:default",
                    revision=9, observedAt="2026-12-20T14:00:00Z",
                    quantityMinor=18, quantityExponent=0, unit="people",
                )
            assert _rej_exc_fired["done"] is True
            assert (events_dir / "events.jsonl").read_text(encoding="utf-8").count("FencedWriteAborted") >= _j_before_rej_exc + 2
            _reb_exc_sdk = sdk_factory()
            try:
                _reb_exc_sdk._get_proj().rebuild(sdk._get_event_log(), confirm_destructive=True)
                _reb_exc_row = _reb_exc_sdk._get_proj().g.ro_query(
                    "MATCH (e:Event {id: $eid}) RETURN properties(e)",
                    params={"eid": _rej_exc_id},
                ).result_set
                assert _reb_exc_row and _reb_exc_row[0][0].get("sourceRevision") == 7
                assert _reb_exc_sdk._get_proj().g.ro_query(
                    "MATCH (e:Event {id: $eid})-[:aboutObject]->() RETURN count(*)",
                    params={"eid": _rej_exc_id},
                ).result_set[0][0] == 0
            finally:
                _reb_exc_sdk.close()

            # R9 Code P1 #4: Graph-only fresh create enforces atomic claim exclusivity via _createClaimToken.
            _r_excl = _make_reading(
                conn["id"], metric_key="m_r10_excl", indicator_slug="m_r10_excl",
                value_props=quantity_props(111, unit="people", quantity_exponent=0),
                payload_hash="h_winner", logical_source_key="synthetic_feed:r8_sdk",
            )
            _excl_id = _r_excl.snapshot_key.event_id(1)
            _excl_race_fired = {"done": False}

            def _inject_fresh_create_winner(cypher, *a, **kw):
                _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                if (
                    not _excl_race_fired["done"]
                    and "CREATE (e:Event {id: $eid})" in cypher
                    and isinstance(_pa, dict)
                    and _pa.get("eid") == _excl_id
                ):
                    _excl_race_fired["done"] = True
                    orig_gq(
                        "MERGE (e:Event {id: $eid}) SET e.sourceRevision = 1, e.quantityMinor = 111, "
                        "e.payloadHash = 'h_winner', e.snapshotRunId = 'winner|sr=1', e.status = 'live'",
                        params={"eid": _excl_id},
                    )
                return orig_gq(cypher, *a, **kw)

            _j_before_excl = (events_dir / "events.jsonl").read_text(encoding="utf-8").count("FencedWriteAborted")
            with (
                mock.patch.object(rw, "record_dsn", return_value=None),
                mock.patch.object(sdk, "_pg_record_scope", return_value=None),
                mock.patch.object(raw_g, "query", side_effect=_inject_fresh_create_winner),
                pytest.raises(StaleSourceRevisionError, match="stale_graph_fenced_create"),
            ):
                sdk._fenced_create_event(
                    "excl loser", "measurement", _server_id=_excl_id, aboutObject=ret_ind,
                    fencing_coordinate=_r_excl.snapshot_key.coordinate(), fencing_revision=1,
                    allow_same_id_repair=False,
                    snapshotCoordinate=_r_excl.snapshot_key.coordinate(), sourceRevision=1, snapshotRunId="loser|sr=1",
                    payloadHash="h_loser", definitionVersion="v1", admissionScope="org:default",
                    revision=1, observedAt="2026-12-20T15:00:00Z",
                    quantityMinor=999, quantityExponent=0, unit="people",
                )
            assert _excl_race_fired["done"] is True
            _win_props = feed._event_props_by_id(_excl_id)
            assert _win_props.get("quantityMinor") == 111
            assert _win_props.get("payloadHash") == "h_winner"
            assert "_createClaimToken" not in _win_props
            assert proj_g.ro_query(
                "MATCH (e:Event {id: $eid})-[:aboutObject]->() RETURN count(*)",
                params={"eid": _excl_id},
            ).result_set[0][0] == 0
            assert (events_dir / "events.jsonl").read_text(encoding="utf-8").count("FencedWriteAborted") >= _j_before_excl + 2

            # Positive control: winning fresh graph-only create persists extra props, removes claim token, and wires aboutObject.
            _r_excl_ok = _make_reading(
                conn["id"], metric_key="m_r10_excl_ok", indicator_slug="m_r10_excl_ok",
                value_props=quantity_props(222, unit="people", quantity_exponent=0),
                payload_hash="h_win_ok", logical_source_key="synthetic_feed:r8_sdk",
            )
            _excl_ok_id = _r_excl_ok.snapshot_key.event_id(1)
            with mock.patch.object(rw, "record_dsn", return_value=None), mock.patch.object(sdk, "_pg_record_scope", return_value=None):
                sdk._fenced_create_event(
                    "excl winner ok", "measurement", _server_id=_excl_ok_id, aboutObject=ret_ind,
                    fencing_coordinate=_r_excl_ok.snapshot_key.coordinate(), fencing_revision=1,
                    allow_same_id_repair=False,
                    snapshotCoordinate=_r_excl_ok.snapshot_key.coordinate(), sourceRevision=1, snapshotRunId="winok|sr=1",
                    payloadHash="h_win_ok", definitionVersion="v1", admissionScope="org:default",
                    revision=1, observedAt="2026-12-20T15:00:00Z",
                    quantityMinor=222, quantityExponent=0, unit="people",
                )
            _win_ok_props = feed._event_props_by_id(_excl_ok_id)
            assert _win_ok_props.get("quantityMinor") == 222
            assert _win_ok_props.get("payloadHash") == "h_win_ok"
            assert _win_ok_props.get("sourceRevision") == 1
            assert "_createClaimToken" not in _win_ok_props
            assert proj_g.ro_query(
                "MATCH (e:Event {id: $eid})-[:aboutObject]->() RETURN count(*)",
                params={"eid": _excl_ok_id},
            ).result_set[0][0] == 1

            # ── R11 Tests ──
            # 1) Code R10 P1 #1: Interrupted exclusive create leaves complete node and retries cleanly.
            _r_r11_int = _make_reading(
                conn["id"], metric_key="m_r11_int", indicator_slug="m_r11_int",
                value_props=quantity_props(333, unit="people", quantity_exponent=0),
                payload_hash="h_r11_int", logical_source_key="synthetic_feed:r8_sdk",
            )
            _r11_int_coord = _r_r11_int.snapshot_key.coordinate()
            _r11_int_id = _r_r11_int.snapshot_key.event_id(1)
            with (
                mock.patch.object(rw, "record_dsn", return_value=None),
                mock.patch.object(sdk, "_pg_record_scope", return_value=None),
                mock.patch.object(sdk._get_proj(), "_materialize_connector_source", side_effect=RuntimeError("interrupted_after_create")),
                pytest.raises(RuntimeError, match="interrupted_after_create"),
            ):
                feed.project_reading_event(reading=_r_r11_int, snapshot_run_id="r11_int|sr=1", revision=1)
            _int_props = feed._event_props_by_id(_r11_int_id)
            assert _int_props is not None
            assert _int_props.get("snapshotCoordinate") == _r11_int_coord
            assert _int_props.get("payloadHash") == "h_r11_int"
            assert _int_props.get("sourceRevision") == 1
            assert _int_props.get("revision") == 1
            assert _int_props.get("quantityMinor") == 333
            assert "_createClaimToken" not in _int_props
            with mock.patch.object(rw, "record_dsn", return_value=None), mock.patch.object(sdk, "_pg_record_scope", return_value=None):
                _found_int = feed._live_reading_props(_r11_int_coord)
                assert _found_int is not None and _found_int.get("id") == _r11_int_id
                _retried_int = feed.project_reading_event(reading=_r_r11_int, snapshot_run_id="r11_int|sr=2", revision=1)
                assert _retried_int["created"] is False and _retried_int["event_id"] == _r11_int_id
                assert proj_g.ro_query(
                    "MATCH (s:Source {url: $u})-[:references]->(e:Event {id: $eid}) RETURN count(*)",
                    params={"u": _r_r11_int.source_uri, "eid": _r11_int_id},
                ).result_set[0][0] == 1

            # 2) Code R10 P1 #2: Different-ID same-coordinate race and supersede atomicity in graph.
            def _race_graph_create(
                *,
                metric: str,
                loser_rev: int,
                fencing_rev: int,
                supersedes_id: str | None = None,
                inject_cypher: str,
                inject_params: dict,
                seed_cypher: str | None = None,
                seed_params: dict | None = None,
            ) -> tuple[str, str]:
                _rr = _make_reading(
                    conn["id"], metric_key=metric, indicator_slug=metric,
                    value_props=quantity_props(444, unit="people", quantity_exponent=0),
                    payload_hash=f"h_{metric}", logical_source_key="synthetic_feed:r8_sdk",
                )
                _rcoord = _rr.snapshot_key.coordinate()
                _lid = _rr.snapshot_key.event_id(loser_rev)
                if seed_cypher:
                    orig_gq(seed_cypher, params={**(seed_params or {}), "coord": _rcoord})
                _fired = {"done": False}

                def _hook(cypher, *a, **kw):
                    _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                    if (
                        not _fired["done"]
                        and "CREATE (e:Event {id: $eid})" in cypher
                        and isinstance(_pa, dict)
                        and _pa.get("eid") == _lid
                    ):
                        _fired["done"] = True
                        orig_gq(inject_cypher, params={**inject_params, "coord": _rcoord})
                    return orig_gq(cypher, *a, **kw)

                _kw_create: dict = {
                    "_server_id": _lid,
                    "aboutObject": ret_ind,
                    "fencing_coordinate": _rcoord,
                    "fencing_revision": fencing_rev,
                    "allow_same_id_repair": False,
                    "snapshotCoordinate": _rcoord,
                    "sourceRevision": fencing_rev,
                    "snapshotRunId": f"{metric}|sr={fencing_rev}",
                    "payloadHash": f"h_{metric}",
                    "definitionVersion": "v1",
                    "admissionScope": "org:default",
                    "revision": loser_rev,
                    "observedAt": "2026-12-20T16:00:00Z",
                    "quantityMinor": 444,
                    "quantityExponent": 0,
                    "unit": "people",
                }
                if supersedes_id is not None:
                    _kw_create["supersedesEventId"] = supersedes_id
                with (
                    mock.patch.object(rw, "record_dsn", return_value=None),
                    mock.patch.object(sdk, "_pg_record_scope", return_value=None),
                    mock.patch.object(raw_g, "query", side_effect=_hook),
                    pytest.raises(StaleSourceRevisionError, match="stale_graph_fenced_create"),
                ):
                    sdk._fenced_create_event(f"{metric} loser", "measurement", **_kw_create)
                assert _fired["done"] is True
                assert feed._event_props_by_id(_lid) is None
                return _rcoord, _lid

            # 2a: Fresh create race with different IDs on same coordinate.
            _c2a, _ = _race_graph_create(
                metric="m_r11_2a", loser_rev=2, fencing_rev=2,
                inject_cypher="CREATE (e:Event {id: 'r11_2a_win', eventId: 'r11_2a_win', snapshotCoordinate: $coord, sourceRevision: 1, status: 'live'})",
                inject_params={},
            )
            with mock.patch.object(rw, "record_dsn", return_value=None), mock.patch.object(sdk, "_pg_record_scope", return_value=None):
                assert feed._live_reading_props(_c2a)["id"] == "r11_2a_win"
            # 2b: Concurrent sibling supersede.
            _race_graph_create(
                metric="m_r11_2b", loser_rev=3, fencing_rev=3, supersedes_id="r11_2b_p",
                seed_cypher="CREATE (e:Event {id: 'r11_2b_p', eventId: 'r11_2b_p', snapshotCoordinate: $coord, sourceRevision: 1, status: 'live'})",
                inject_cypher="CREATE (e:Event {id: 'r11_2b_s1', eventId: 'r11_2b_s1', snapshotCoordinate: $coord, sourceRevision: 2, status: 'live', supersedesEventId: 'r11_2b_p'})",
                inject_params={},
            )
            # 2c: Predecessor retired mid-flight.
            _race_graph_create(
                metric="m_r11_2c", loser_rev=2, fencing_rev=2, supersedes_id="r11_2c_p",
                seed_cypher="CREATE (e:Event {id: 'r11_2c_p', eventId: 'r11_2c_p', snapshotCoordinate: $coord, sourceRevision: 1, status: 'live'})",
                inject_cypher="MATCH (e:Event {id: 'r11_2c_p'}) SET e.status = 'superseded', e.supersededBy = 'r11_2c_other'",
                inject_params={},
            )
            # 2d: Predecessor lastVerifiedSourceRevision bumped above loser mid-flight.
            _race_graph_create(
                metric="m_r11_2d", loser_rev=2, fencing_rev=3, supersedes_id="r11_2d_p",
                seed_cypher="CREATE (e:Event {id: 'r11_2d_p', eventId: 'r11_2d_p', snapshotCoordinate: $coord, sourceRevision: 1, status: 'live'})",
                inject_cypher="MATCH (e:Event {id: 'r11_2d_p'}) SET e.lastVerifiedSourceRevision = 5",
                inject_params={},
            )
            # 2e: Retired higher-revision sibling blocks lower-rev fresh create.
            _race_graph_create(
                metric="m_r11_2e", loser_rev=1, fencing_rev=4,
                inject_cypher="CREATE (e:Event {id: 'r11_2e_ret', eventId: 'r11_2e_ret', snapshotCoordinate: $coord, sourceRevision: 5, status: 'deprecated'})",
                inject_params={},
            )

            # 3) Test R10 mutations g, i, j: immediate rejection, embedding preservation, rel & fallback guards.
            import tortoise.derived_embedding as _de_mod
            import tortoise.projection.entities as _ent_mod

            # 3a (g + i-a): Winner holds real vector; loser passes non-null embedding -> immediate reject, vector intact.
            _r_emb_a = _make_reading(
                conn["id"], metric_key="m_r11_emba", indicator_slug="m_r11_emba",
                value_props=quantity_props(50, unit="people", quantity_exponent=0),
                payload_hash="h_emba", logical_source_key="synthetic_feed:r8_sdk",
            )
            _emba_id = _r_emb_a.snapshot_key.event_id(1)
            _emba_state = {"rejected": False, "after_writes": []}

            def _hook_emba(cypher, *a, **kw):
                _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                if _emba_state["rejected"] and (
                    ("SET " in cypher or "MERGE " in cypher or "CREATE " in cypher)
                    and isinstance(_pa, dict) and _pa.get("eid") == _emba_id
                ):
                    _emba_state["after_writes"].append(cypher)
                if not _emba_state["rejected"] and "CREATE (e:Event {id: $eid})" in cypher and isinstance(_pa, dict) and _pa.get("eid") == _emba_id:
                    orig_gq(
                        "MERGE (e:Event {id: $eid}) SET e.eventId = $eid, e.sourceRevision = 1, e.status = 'live', "
                        "e.quantityMinor = 50, e.embedding = vecf32([0.25, 0.5, 0.75])",
                        params={"eid": _emba_id},
                    )
                    _res_ea = orig_gq(cypher, *a, **kw)
                    _emba_state["rejected"] = True
                    return _res_ea
                return orig_gq(cypher, *a, **kw)

            with (
                mock.patch.object(rw, "record_dsn", return_value=None),
                mock.patch.object(sdk, "_pg_record_scope", return_value=None),
                mock.patch.object(_ent_mod, "_derived_mirror_required", return_value=True),
                mock.patch.object(raw_g, "query", side_effect=_hook_emba),
                pytest.raises(StaleSourceRevisionError, match="stale_graph_fenced_create"),
            ):
                sdk._fenced_create_event(
                    "emba loser", "measurement", _server_id=_emba_id, aboutObject=ret_ind,
                    fencing_coordinate=_r_emb_a.snapshot_key.coordinate(), fencing_revision=1,
                    allow_same_id_repair=False, snapshotCoordinate=_r_emb_a.snapshot_key.coordinate(),
                    sourceRevision=1, snapshotRunId="emba|sr=1", payloadHash="h_emba_l",
                    definitionVersion="v1", admissionScope="org:default", revision=1,
                    observedAt="2026-12-20T16:00:00Z", quantityMinor=99, quantityExponent=0, unit="people",
                    embedding=[0.9, 0.8, 0.7],
                )
            assert _emba_state["rejected"] is True
            assert _emba_state["after_writes"] == []
            _emba_vec = proj_g.ro_query("MATCH (e:Event {id: $eid}) RETURN e.embedding", params={"eid": _emba_id}).result_set[0][0]
            assert _emba_vec == pytest.approx([0.25, 0.5, 0.75])

            # 3b (i-b): Loser passes embedding=None + changed subject/object with encode_attempted=True -> vector intact.
            _r_emb_b = _make_reading(
                conn["id"], metric_key="m_r11_embb", indicator_slug="m_r11_embb",
                value_props=quantity_props(60, unit="people", quantity_exponent=0),
                payload_hash="h_embb", logical_source_key="synthetic_feed:r8_sdk",
            )
            _embb_id = _r_emb_b.snapshot_key.event_id(1)
            _embb_fired = {"done": False}

            def _hook_embb(cypher, *a, **kw):
                _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                if not _embb_fired["done"] and "CREATE (e:Event {id: $eid})" in cypher and isinstance(_pa, dict) and _pa.get("eid") == _embb_id:
                    _embb_fired["done"] = True
                    orig_gq(
                        "MERGE (e:Event {id: $eid}) SET e.eventId = $eid, e.sourceRevision = 1, e.status = 'live', "
                        "e.subject = 'orig_subj', e.object = 'orig_obj', e.embedding = vecf32([0.25, 0.5, 0.75])",
                        params={"eid": _embb_id},
                    )
                return orig_gq(cypher, *a, **kw)

            with (
                mock.patch.object(rw, "record_dsn", return_value=None),
                mock.patch.object(sdk, "_pg_record_scope", return_value=None),
                mock.patch.object(_ent_mod, "_derived_mirror_required", return_value=True),
                mock.patch.object(_de_mod, "encode", return_value=None),
                mock.patch.object(raw_g, "query", side_effect=_hook_embb),
                pytest.raises(StaleSourceRevisionError, match="stale_graph_fenced_create"),
            ):
                sdk._fenced_create_event(
                    "embb loser", "measurement", _server_id=_embb_id, aboutObject=ret_ind,
                    fencing_coordinate=_r_emb_b.snapshot_key.coordinate(), fencing_revision=1,
                    allow_same_id_repair=False, snapshotCoordinate=_r_emb_b.snapshot_key.coordinate(),
                    sourceRevision=1, snapshotRunId="embb|sr=1", payloadHash="h_embb_l",
                    definitionVersion="v1", admissionScope="org:default", revision=1,
                    observedAt="2026-12-20T16:00:00Z", quantityMinor=99, quantityExponent=0, unit="people",
                    subject="loser_subj", object="loser_obj",
                )
            assert _embb_fired["done"] is True
            _embb_vec = proj_g.ro_query("MATCH (e:Event {id: $eid}) RETURN e.embedding", params={"eid": _embb_id}).result_set[0][0]
            assert _embb_vec == pytest.approx([0.25, 0.5, 0.75])

            # 3c (j-1): Rejected exclusive create writes zero authoredBy/ownedBy/managedBy/tagged/aboutObject edges.
            with mock.patch.object(rw, "record_dsn", return_value=None), mock.patch.object(sdk, "_pg_record_scope", return_value=None):
                _subj_res = sdk.create_entity("subject", "R11 Owner")
                _subj_j = str(_subj_res["node"]["id"])
            _r_j1 = _make_reading(
                conn["id"], metric_key="m_r11_j1", indicator_slug="m_r11_j1",
                value_props=quantity_props(70, unit="people", quantity_exponent=0),
                payload_hash="h_j1", logical_source_key="synthetic_feed:r8_sdk",
            )
            _j1_id = _r_j1.snapshot_key.event_id(1)
            _j1_fired = {"done": False}

            def _hook_j1(cypher, *a, **kw):
                _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                if not _j1_fired["done"] and "CREATE (e:Event {id: $eid})" in cypher and isinstance(_pa, dict) and _pa.get("eid") == _j1_id:
                    _j1_fired["done"] = True
                    orig_gq(
                        "MERGE (e:Event {id: $eid}) SET e.eventId = $eid, e.sourceRevision = 1, e.status = 'live'",
                        params={"eid": _j1_id},
                    )
                return orig_gq(cypher, *a, **kw)

            with (
                mock.patch.object(rw, "record_dsn", return_value=None),
                mock.patch.object(sdk, "_pg_record_scope", return_value=None),
                mock.patch.object(raw_g, "query", side_effect=_hook_j1),
                pytest.raises(StaleSourceRevisionError, match="stale_graph_fenced_create"),
            ):
                sdk._fenced_create_event(
                    "j1 loser", "measurement", _server_id=_j1_id, aboutObject=ret_ind,
                    authoredBy=_subj_j, ownedBy=_subj_j, managedBy=_subj_j, tags=["t_loser"],
                    fencing_coordinate=_r_j1.snapshot_key.coordinate(), fencing_revision=1,
                    allow_same_id_repair=False, snapshotCoordinate=_r_j1.snapshot_key.coordinate(),
                    sourceRevision=1, snapshotRunId="j1|sr=1", payloadHash="h_j1_l",
                    definitionVersion="v1", admissionScope="org:default", revision=1,
                    observedAt="2026-12-20T16:00:00Z", quantityMinor=70, quantityExponent=0, unit="people",
                )
            assert _j1_fired["done"] is True
            assert proj_g.ro_query(
                "MATCH (e:Event {id: $eid})-[r]-() RETURN count(r)",
                params={"eid": _j1_id},
            ).result_set[0][0] == 0

            # 3d (j-2): Rejected _create_event fallback (no aboutObject -> _about_writes empty) writes zero about_entities edges.
            _r_j2 = _make_reading(
                conn["id"], metric_key="m_r11_j2", indicator_slug="m_r11_j2",
                value_props=quantity_props(75, unit="people", quantity_exponent=0),
                payload_hash="h_j2", logical_source_key="synthetic_feed:r8_sdk",
            )
            _j2_id = _r_j2.snapshot_key.event_id(1)
            _j2_fired = {"done": False}

            def _hook_j2(cypher, *a, **kw):
                _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                if not _j2_fired["done"] and "CREATE (e:Event {id: $eid})" in cypher and isinstance(_pa, dict) and _pa.get("eid") == _j2_id:
                    _j2_fired["done"] = True
                    orig_gq(
                        "MERGE (e:Event {id: $eid}) SET e.eventId = $eid, e.sourceRevision = 1, e.status = 'live'",
                        params={"eid": _j2_id},
                    )
                return orig_gq(cypher, *a, **kw)

            with (
                mock.patch.object(rw, "record_dsn", return_value=None),
                mock.patch.object(sdk, "_pg_record_scope", return_value=None),
                mock.patch.object(raw_g, "query", side_effect=_hook_j2),
                pytest.raises(StaleSourceRevisionError, match="stale_graph_fenced_create"),
            ):
                sdk._fenced_create_event(
                    "j2 loser", "measurement", _server_id=_j2_id, about_entities=[ret_ind],
                    fencing_coordinate=_r_j2.snapshot_key.coordinate(), fencing_revision=1,
                    allow_same_id_repair=False, snapshotCoordinate=_r_j2.snapshot_key.coordinate(),
                    sourceRevision=1, snapshotRunId="j2|sr=1", payloadHash="h_j2_l",
                    definitionVersion="v1", admissionScope="org:default", revision=1,
                    observedAt="2026-12-20T16:00:00Z", quantityMinor=75, quantityExponent=0, unit="people",
                )
            assert _j2_fired["done"] is True
            assert proj_g.ro_query(
                "MATCH (e:Event {id: $eid})-[r]-() RETURN count(r)",
                params={"eid": _j2_id},
            ).result_set[0][0] == 0

            # 4) Code R10 P1 #3: Stale revisionless graph row cannot bypass PG lastVerifiedSourceRevision=10.
            class _KeepOpenPgConn:
                def __init__(self, inner) -> None:
                    self._inner = inner

                def cursor(self, *a, **kw):
                    return self._inner.cursor(*a, **kw)

                def commit(self) -> None:
                    self._inner.commit()

                def rollback(self) -> None:
                    self._inner.rollback()

                def close(self) -> None:
                    return None

                def __enter__(self):
                    return self

                def __exit__(self, exc_type, exc, tb) -> bool:
                    return False

            with mock.patch.object(rw, "_default_connect", side_effect=lambda *_a, **_kw: _KeepOpenPgConn(pg_tx)):
                _r_revless = _make_reading(
                    conn["id"], metric_key="m_r11_revless", indicator_slug="m_r11_revless",
                    value_props=quantity_props(100, unit="people", quantity_exponent=0),
                    payload_hash="h_r11_rl1", logical_source_key="synthetic_feed:r8_sdk",
                )
                _revless_coord = _r_revless.snapshot_key.coordinate()
                _res_rl = feed.project_reading_event(reading=_r_revless, snapshot_run_id="plain_run_1", revision=1)
                _revless_id = str(_res_rl["event_id"])
                cur_rl = pg_tx.cursor()
                cur_rl.execute(
                    "UPDATE public.event SET props = jsonb_set(props, '{lastVerifiedSourceRevision}', '10'::jsonb) "
                    "WHERE org_id = %s AND graph_id = %s AND node_key = %s",
                    (ORG_A, pg_graph, _revless_id),
                )
                pg_tx.commit()
                assert feed._event_props_durable_by_id(_revless_id, coordinate=_revless_coord).get("lastVerifiedSourceRevision") == 10
                _r_revless_chg = _make_reading(
                    conn["id"], metric_key="m_r11_revless", indicator_slug="m_r11_revless",
                    value_props=quantity_props(999, unit="people", quantity_exponent=0),
                    payload_hash="h_r11_rl2", logical_source_key="synthetic_feed:r8_sdk",
                )
                with pytest.raises(StaleSourceRevisionError, match="stale_supersede_source_revision:0<=10"):
                    feed.supersede_reading_event(
                        old_event_id=_revless_id, old_revision=1, reading=_r_revless_chg, snapshot_run_id="plain_run_2",
                    )
                with pytest.raises(StaleSourceRevisionError, match="stale_supersede_source_revision:0<=10"):
                    feed.project_reading_event(reading=_r_revless_chg, snapshot_run_id="plain_run_3", revision=1)
                assert feed._is_event_live(feed._event_props_by_id(_revless_id))
                _revless_new_id = _r_revless.snapshot_key.event_id(2)
                orig_gq(
                    "CREATE (e:Event {id: $eid, eventId: $eid, snapshotCoordinate: $coord, status: 'live', revision: 2})",
                    params={"eid": _revless_new_id, "coord": _revless_coord},
                )
                with pytest.raises(StaleSourceRevisionError, match="stale_predecessor_retire:0<=10"):
                    feed._retire_predecessor_reading(_revless_id, _revless_new_id)
                assert feed._is_event_live(feed._event_props_by_id(_revless_id))

                # Retracted revisioned reading blocks revisionless fresh create.
                _r_hist = _make_reading(
                    conn["id"], metric_key="m_r11_hist", indicator_slug="m_r11_hist",
                    value_props=quantity_props(10, unit="people", quantity_exponent=0),
                    payload_hash="h_r11_h1", logical_source_key="synthetic_feed:r8_sdk",
                )
                _res_hist = feed.project_reading_event(reading=_r_hist, snapshot_run_id="hist_sr|sr=10", revision=1)
                _hist_id = str(_res_hist["event_id"])
                feed._fenced_update_event(
                    _hist_id, coordinate=_r_hist.snapshot_key.coordinate(), fencing_rev=11,
                    fencing_mode="strict_lt", operation="retire_hist",
                    props={"status": "retracted", "retractedReason": "withdrawn"},
                )
                _r_hist_new = _make_reading(
                    conn["id"], metric_key="m_r11_hist", indicator_slug="m_r11_hist",
                    value_props=quantity_props(11, unit="people", quantity_exponent=0),
                    payload_hash="h_r11_h2", logical_source_key="synthetic_feed:r8_sdk",
                )
                with pytest.raises(StaleSourceRevisionError, match="stale_create_source_revision:0<=10"):
                    feed.project_reading_event(reading=_r_hist_new, snapshot_run_id="plain_run_4", revision=1)

            # 5) Code R10 P2 #4: Mixed-chain reconciliation is crash-safe and retryable.
            # 5a: A(10) -> B(8) -> C(12): fail 2nd write; A retired first, B & C stay connected, retry finishes.
            _c5a = "coord:r11:5a"
            orig_gq(
                "CREATE (a:Event {id:'r11_5a_A', eventId:'r11_5a_A', snapshotCoordinate:$c, sourceRevision:10, status:'live'}), "
                "(b:Event {id:'r11_5a_B', eventId:'r11_5a_B', snapshotCoordinate:$c, sourceRevision:8, status:'live', supersedesEventId:'r11_5a_A'}), "
                "(c:Event {id:'r11_5a_C', eventId:'r11_5a_C', snapshotCoordinate:$c, sourceRevision:12, status:'live', supersedesEventId:'r11_5a_B'})",
                params={"c": _c5a},
            )
            _orig_fue = feed._fenced_update_event
            _fue_calls_5a = {"n": 0}

            def _fail_second_5a(*a, **kw):
                _fue_calls_5a["n"] += 1
                if _fue_calls_5a["n"] == 2:
                    raise RuntimeError("boom_mid_chain_5a")
                return _orig_fue(*a, **kw)

            with (
                mock.patch.object(rw, "record_dsn", return_value=None),
                mock.patch.object(sdk, "_pg_record_scope", return_value=None),
                mock.patch.object(feed, "_fenced_update_event", side_effect=_fail_second_5a),
                pytest.raises(RuntimeError, match="boom_mid_chain_5a"),
            ):
                feed._live_reading_props(_c5a, reconcile_chain=True)
            assert not feed._is_event_live(feed._event_props_by_id("r11_5a_A"))
            assert feed._event_props_by_id("r11_5a_A").get("supersededBy") == "r11_5a_C"
            assert feed._is_event_live(feed._event_props_by_id("r11_5a_B"))
            assert feed._is_event_live(feed._event_props_by_id("r11_5a_C"))
            assert feed._event_props_by_id("r11_5a_C").get("supersedesEventId") == "r11_5a_B"
            with mock.patch.object(rw, "record_dsn", return_value=None), mock.patch.object(sdk, "_pg_record_scope", return_value=None):
                _res_5a = feed._live_reading_props(_c5a, reconcile_chain=True)
                assert _res_5a["id"] == "r11_5a_C"
                assert not feed._is_event_live(feed._event_props_by_id("r11_5a_B"))

            # 5b: Pre-broken chain A(10) live, B(8) retracted->A, C(12) live->B.
            _c5b = "coord:r11:5b"
            orig_gq(
                "CREATE (a:Event {id:'r11_5b_A', eventId:'r11_5b_A', snapshotCoordinate:$c, sourceRevision:10, status:'live'}), "
                "(b:Event {id:'r11_5b_B', eventId:'r11_5b_B', snapshotCoordinate:$c, sourceRevision:8, status:'deprecated', supersedesEventId:'r11_5b_A'}), "
                "(c:Event {id:'r11_5b_C', eventId:'r11_5b_C', snapshotCoordinate:$c, sourceRevision:12, status:'live', supersedesEventId:'r11_5b_B'})",
                params={"c": _c5b},
            )
            with mock.patch.object(rw, "record_dsn", return_value=None), mock.patch.object(sdk, "_pg_record_scope", return_value=None):
                assert feed._live_reading_props(_c5b, reconcile_chain=False)["id"] == "r11_5b_C"
                assert feed._live_reading_props(_c5b, reconcile_chain=True)["id"] == "r11_5b_C"
                assert not feed._is_event_live(feed._event_props_by_id("r11_5b_A"))
                assert feed._event_props_by_id("r11_5b_A").get("supersededBy") == "r11_5b_C"

            # 5c: A(10) -> B(8) -> C(6): fail 2nd write; C retracted first, A & B stay connected, retry finishes.
            _c5c = "coord:r11:5c"
            orig_gq(
                "CREATE (a:Event {id:'r11_5c_A', eventId:'r11_5c_A', snapshotCoordinate:$c, sourceRevision:10, status:'live'}), "
                "(b:Event {id:'r11_5c_B', eventId:'r11_5c_B', snapshotCoordinate:$c, sourceRevision:8, status:'live', supersedesEventId:'r11_5c_A'}), "
                "(c:Event {id:'r11_5c_C', eventId:'r11_5c_C', snapshotCoordinate:$c, sourceRevision:6, status:'live', supersedesEventId:'r11_5c_B'})",
                params={"c": _c5c},
            )
            _fue_calls_5c = {"n": 0}

            def _fail_second_5c(*a, **kw):
                _fue_calls_5c["n"] += 1
                if _fue_calls_5c["n"] == 2:
                    raise RuntimeError("boom_mid_chain_5c")
                return _orig_fue(*a, **kw)

            with (
                mock.patch.object(rw, "record_dsn", return_value=None),
                mock.patch.object(sdk, "_pg_record_scope", return_value=None),
                mock.patch.object(feed, "_fenced_update_event", side_effect=_fail_second_5c),
                pytest.raises(RuntimeError, match="boom_mid_chain_5c"),
            ):
                feed._live_reading_props(_c5c, reconcile_chain=True)
            assert not feed._is_event_live(feed._event_props_by_id("r11_5c_C"))
            assert feed._is_event_live(feed._event_props_by_id("r11_5c_A"))
            assert feed._is_event_live(feed._event_props_by_id("r11_5c_B"))
            with mock.patch.object(rw, "record_dsn", return_value=None), mock.patch.object(sdk, "_pg_record_scope", return_value=None):
                _res_5c = feed._live_reading_props(_c5c, reconcile_chain=True)
                assert _res_5c["id"] == "r11_5c_A"
                assert not feed._is_event_live(feed._event_props_by_id("r11_5c_B"))

            # 5d: Negative control — forked chain through retired intermediate raises ambiguous_live_readings.
            _c5d = "coord:r11:5d"
            orig_gq(
                "CREATE (a:Event {id:'r11_5d_A', eventId:'r11_5d_A', snapshotCoordinate:$c, sourceRevision:10, status:'live'}), "
                "(b:Event {id:'r11_5d_B', eventId:'r11_5d_B', snapshotCoordinate:$c, sourceRevision:8, status:'deprecated', supersedesEventId:'r11_5d_A'}), "
                "(c:Event {id:'r11_5d_C', eventId:'r11_5d_C', snapshotCoordinate:$c, sourceRevision:12, status:'live', supersedesEventId:'r11_5d_B'}), "
                "(d:Event {id:'r11_5d_D', eventId:'r11_5d_D', snapshotCoordinate:$c, sourceRevision:14, status:'live', supersedesEventId:'r11_5d_B'})",
                params={"c": _c5d},
            )
            with (
                mock.patch.object(rw, "record_dsn", return_value=None),
                mock.patch.object(sdk, "_pg_record_scope", return_value=None),
                pytest.raises(IncompleteFeedProjectionError, match="ambiguous live readings"),
            ):
                feed._live_reading_props(_c5d, reconcile_chain=True)

            # ── R12 Tests (Code R11 P1 #1–#4, P2 #5 + all 19 Test R11 surviving mutants) ──
            import contextlib as _r12_ctxlib

            # 1) Code R11 P1 #1: Revisionless fencing enforced at mutation boundary (PG + graph-only).
            for _mode_name in ("pg", "graph_only"):
                _rl_ctx = (
                    mock.patch.object(rw, "_default_connect", side_effect=lambda *_a, **_kw: _KeepOpenPgConn(pg_tx))
                    if _mode_name == "pg"
                    else _r12_ctxlib.ExitStack()
                )
                with _rl_ctx as _rl_s:
                    if _mode_name == "graph_only":
                        _rl_s.enter_context(mock.patch.object(rw, "record_dsn", return_value=None))
                        _rl_s.enter_context(mock.patch.object(sdk, "_pg_record_scope", return_value=None))

                    def _inject_sibling_on_create(coord_val, ev_id_val, status_val, sr_val, _m=_mode_name):
                        if _m == "pg":
                            _cur_i = pg_tx.cursor()
                            _props_i = json.dumps({
                                "id": ev_id_val,
                                "eventId": ev_id_val,
                                "snapshotCoordinate": coord_val,
                                "sourceRevision": sr_val,
                                "status": status_val,
                                "revision": 1,
                            })
                            _cur_i.execute(
                                "INSERT INTO public.node_identity (org_id, graph_id, node_label, node_key) "
                                "VALUES (%s, %s, 'Event', %s) ON CONFLICT DO NOTHING",
                                (ORG_A, pg_graph, ev_id_val),
                            )
                            _cur_i.execute(
                                "INSERT INTO public.event (org_id, graph_id, node_key, id, event_id, event_status, props) "
                                "VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb) "
                                "ON CONFLICT (org_id, graph_id, node_key) DO UPDATE SET event_status = EXCLUDED.event_status, props = EXCLUDED.props",
                                (ORG_A, pg_graph, ev_id_val, ev_id_val, ev_id_val, status_val, _props_i),
                            )
                            pg_tx.commit()
                        orig_gq(
                            "MERGE (e:Event {id: $eid}) SET e.eventId = $eid, e.snapshotCoordinate = $c, "
                            "e.sourceRevision = $sr, e.status = $st, e.revision = 1",
                            params={"eid": ev_id_val, "c": coord_val, "sr": sr_val, "st": status_val},
                        )

                    # 1a: Revisionless fresh create blocked by live sr=10 sibling injected in _before_create_reading_event.
                    _r_rl1a = _make_reading(
                        conn["id"], metric_key=f"m_r12_rl1a_{_mode_name}", indicator_slug=f"m_r12_rl1a_{_mode_name}",
                        value_props=quantity_props(10, unit="people", quantity_exponent=0),
                        payload_hash=f"h_rl1a_{_mode_name}", logical_source_key="synthetic_feed:r8_sdk",
                    )
                    _c_rl1a = _r_rl1a.snapshot_key.coordinate()
                    _sib_rl1a = f"sib_rl1a_{_mode_name}"
                    with (
                        mock.patch.object(
                            feed, "_before_create_reading_event",
                            side_effect=lambda _c=_c_rl1a, _s=_sib_rl1a, _fn=_inject_sibling_on_create, **_kw: _fn(_c, _s, "live", 10),
                        ),
                        pytest.raises(StaleSourceRevisionError, match="stale_fenced_create"),
                    ):
                        feed.project_reading_event(reading=_r_rl1a, snapshot_run_id=f"rl1a_{_mode_name}", revision=1)
                    assert feed._event_props_durable_by_id(_r_rl1a.snapshot_key.event_id(1), coordinate=_c_rl1a) is None

                    # 1b: Revisionless fresh create blocked by retired sr=10 sibling injected in _before_create_reading_event.
                    _r_rl1b = _make_reading(
                        conn["id"], metric_key=f"m_r12_rl1b_{_mode_name}", indicator_slug=f"m_r12_rl1b_{_mode_name}",
                        value_props=quantity_props(11, unit="people", quantity_exponent=0),
                        payload_hash=f"h_rl1b_{_mode_name}", logical_source_key="synthetic_feed:r8_sdk",
                    )
                    _c_rl1b = _r_rl1b.snapshot_key.coordinate()
                    _sib_rl1b = f"sib_rl1b_{_mode_name}"
                    with (
                        mock.patch.object(
                            feed, "_before_create_reading_event",
                            side_effect=lambda _c=_c_rl1b, _s=_sib_rl1b, _fn=_inject_sibling_on_create, **_kw: _fn(_c, _s, "retracted", 10),
                        ),
                        pytest.raises(StaleSourceRevisionError, match="stale_fenced_create:0<=10"),
                    ):
                        feed.project_reading_event(reading=_r_rl1b, snapshot_run_id=f"rl1b_{_mode_name}", revision=1)
                    assert feed._event_props_durable_by_id(_r_rl1b.snapshot_key.event_id(1), coordinate=_c_rl1b) is None

                    # 1c: Revisionless positive create + revisionless supersede positive control + blocked supersede.
                    _r_rl1c = _make_reading(
                        conn["id"], metric_key=f"m_r12_rl1c_{_mode_name}", indicator_slug=f"m_r12_rl1c_{_mode_name}",
                        value_props=quantity_props(12, unit="people", quantity_exponent=0),
                        payload_hash=f"h_rl1c_1_{_mode_name}", logical_source_key="synthetic_feed:r8_sdk",
                    )
                    _c_rl1c = _r_rl1c.snapshot_key.coordinate()
                    _res_rl1c = feed.project_reading_event(reading=_r_rl1c, snapshot_run_id=f"rl1c_1_{_mode_name}", revision=1)
                    _rl1c_old = str(_res_rl1c["event_id"])
                    _r_rl1c_2 = _make_reading(
                        conn["id"], metric_key=f"m_r12_rl1c_{_mode_name}", indicator_slug=f"m_r12_rl1c_{_mode_name}",
                        value_props=quantity_props(13, unit="people", quantity_exponent=0),
                        payload_hash=f"h_rl1c_2_{_mode_name}", logical_source_key="synthetic_feed:r8_sdk",
                    )
                    _res_rl1c_2 = feed.supersede_reading_event(
                        old_event_id=_rl1c_old, old_revision=1, reading=_r_rl1c_2, snapshot_run_id=f"rl1c_2_{_mode_name}",
                    )
                    assert _res_rl1c_2["created"] is True
                    assert not feed._is_event_live(feed._event_props_durable_by_id(_rl1c_old, coordinate=_c_rl1c))
                    assert feed._is_event_live(feed._event_props_durable_by_id(str(_res_rl1c_2["event_id"]), coordinate=_c_rl1c))
                    _r_rl1c_3 = _make_reading(
                        conn["id"], metric_key=f"m_r12_rl1c_{_mode_name}", indicator_slug=f"m_r12_rl1c_{_mode_name}",
                        value_props=quantity_props(14, unit="people", quantity_exponent=0),
                        payload_hash=f"h_rl1c_3_{_mode_name}", logical_source_key="synthetic_feed:r8_sdk",
                    )
                    _sib_rl1c = f"sib_rl1c_{_mode_name}"
                    with (
                        mock.patch.object(
                            feed, "_before_create_reading_event",
                            side_effect=lambda _c=_c_rl1c, _s=_sib_rl1c, _fn=_inject_sibling_on_create, **_kw: _fn(_c, _s, "deprecated", 10),
                        ),
                        pytest.raises(StaleSourceRevisionError, match="stale_fenced_create:0<=10"),
                    ):
                        feed.supersede_reading_event(
                            old_event_id=str(_res_rl1c_2["event_id"]), old_revision=2, reading=_r_rl1c_3,
                            snapshot_run_id=f"rl1c_3_{_mode_name}",
                        )
                    assert feed._is_event_live(feed._event_props_durable_by_id(str(_res_rl1c_2["event_id"]), coordinate=_c_rl1c))
                    # Kill reverting analytic_base.py:2572 (_retire_predecessor_reading at fencing_rev == 0).
                    _rl1c_dummy = f"rl1c_dummy_{_mode_name}"
                    _inject_sibling_on_create(_c_rl1c, _rl1c_dummy, "live", 0)
                    with pytest.raises(StaleSourceRevisionError, match="stale_predecessor_retire:0<=10"):
                        feed._retire_predecessor_reading(str(_res_rl1c_2["event_id"]), _rl1c_dummy)
                    assert feed._is_event_live(feed._event_props_durable_by_id(str(_res_rl1c_2["event_id"]), coordinate=_c_rl1c))

            # 2) Code R11 P1 #2: compensate_orphan refuses if adopted or predecessor is no longer live (PG + graph-only).
            for _mode_name in ("pg", "graph_only"):
                _co_ctx = (
                    mock.patch.object(rw, "_default_connect", side_effect=lambda *_a, **_kw: _KeepOpenPgConn(pg_tx))
                    if _mode_name == "pg"
                    else _r12_ctxlib.ExitStack()
                )
                with _co_ctx as _co_s:
                    if _mode_name == "graph_only":
                        _co_s.enter_context(mock.patch.object(rw, "record_dsn", return_value=None))
                        _co_s.enter_context(mock.patch.object(sdk, "_pg_record_scope", return_value=None))
                    _r_co1 = _make_reading(
                        conn["id"], metric_key=f"m_r12_co_{_mode_name}", indicator_slug=f"m_r12_co_{_mode_name}",
                        value_props=quantity_props(20, unit="people", quantity_exponent=0),
                        payload_hash=f"h_co_1_{_mode_name}", logical_source_key="synthetic_feed:r8_sdk",
                    )
                    _c_co = _r_co1.snapshot_key.coordinate()
                    _res_co1 = feed.project_reading_event(reading=_r_co1, snapshot_run_id=f"co1_{_mode_name}|sr=7", revision=1)
                    _co_a = str(_res_co1["event_id"])
                    _r_co2 = _make_reading(
                        conn["id"], metric_key=f"m_r12_co_{_mode_name}", indicator_slug=f"m_r12_co_{_mode_name}",
                        value_props=quantity_props(21, unit="people", quantity_exponent=0),
                        payload_hash=f"h_co_2_{_mode_name}", logical_source_key="synthetic_feed:r8_sdk",
                    )
                    _co_b_seen: dict = {}

                    def _adopt_then_fail(*, event_id, _seen=_co_b_seen, _c=_c_co, _m=_mode_name, **_kw):
                        _seen["id"] = event_id
                        feed._live_reading_props(_c, reconcile_chain=True)
                        raise RuntimeError(f"lease_lost_r12_{_m}")

                    with (
                        mock.patch.object(feed, "_after_create_reading_event", side_effect=_adopt_then_fail),
                        pytest.raises(RuntimeError, match=f"lease_lost_r12_{_mode_name}"),
                    ):
                        feed.supersede_reading_event(
                            old_event_id=_co_a, old_revision=1, reading=_r_co2, snapshot_run_id=f"co2_{_mode_name}|sr=8",
                        )
                    _co_b = _co_b_seen["id"]
                    assert not feed._is_event_live(feed._event_props_durable_by_id(_co_a, coordinate=_c_co))
                    assert feed._event_props_durable_by_id(_co_a, coordinate=_c_co).get("supersededBy") == _co_b
                    assert feed._is_event_live(feed._event_props_durable_by_id(_co_b, coordinate=_c_co))

                    # Also refused when a child C(9) points to B via supersedesEventId.
                    _co_c = f"co_child_{_mode_name}"
                    orig_gq(
                        "CREATE (c:Event {id: $cid, eventId: $cid, snapshotCoordinate: $c, sourceRevision: 9, "
                        "status: 'live', supersedesEventId: $bid})",
                        params={"cid": _co_c, "c": _c_co, "bid": _co_b},
                    )
                    with pytest.raises(StaleSourceRevisionError, match="compensate_orphan_already_adopted"):
                        sdk._fenced_update_event(
                            _co_b, fencing_coordinate=_c_co, fencing_revision=8,
                            fencing_mode="compensate_orphan", status="retracted",
                        )
                    orig_gq("MATCH (c:Event {id: $cid}) DETACH DELETE c", params={"cid": _co_c})

                    # Kill reverting analytic_base.py:2739 (compensate_orphan at fencing_rev == 0).
                    _r_co0a = _make_reading(
                        conn["id"], metric_key=f"m_r12_co0_{_mode_name}", indicator_slug=f"m_r12_co0_{_mode_name}",
                        value_props=quantity_props(25, unit="people", quantity_exponent=0),
                        payload_hash=f"h_co0a_{_mode_name}", logical_source_key="synthetic_feed:r8_sdk",
                    )
                    _c_co0 = _r_co0a.snapshot_key.coordinate()
                    _res_co0a = feed.project_reading_event(reading=_r_co0a, snapshot_run_id=f"co0a_{_mode_name}", revision=1)
                    _co0_a = str(_res_co0a["event_id"])
                    _r_co0b = _make_reading(
                        conn["id"], metric_key=f"m_r12_co0_{_mode_name}", indicator_slug=f"m_r12_co0_{_mode_name}",
                        value_props=quantity_props(26, unit="people", quantity_exponent=0),
                        payload_hash=f"h_co0b_{_mode_name}", logical_source_key="synthetic_feed:r8_sdk",
                    )
                    _co0_b_seen: dict = {}

                    def _adopt_rev0_then_fail(*, event_id, _seen=_co0_b_seen, _c=_c_co0, _m=_mode_name, **_kw):
                        _seen["id"] = event_id
                        feed._live_reading_props(_c, reconcile_chain=True)
                        raise RuntimeError(f"lease_lost_rev0_{_m}")

                    with (
                        mock.patch.object(feed, "_after_create_reading_event", side_effect=_adopt_rev0_then_fail),
                        pytest.raises(RuntimeError, match=f"lease_lost_rev0_{_mode_name}"),
                    ):
                        feed.supersede_reading_event(
                            old_event_id=_co0_a, old_revision=1, reading=_r_co0b, snapshot_run_id=f"co0b_{_mode_name}",
                        )
                    _co0_b = _co0_b_seen["id"]
                    assert not feed._is_event_live(feed._event_props_durable_by_id(_co0_a, coordinate=_c_co0))
                    assert feed._event_props_durable_by_id(_co0_a, coordinate=_c_co0).get("supersededBy") == _co0_b
                    assert feed._is_event_live(feed._event_props_durable_by_id(_co0_b, coordinate=_c_co0))

                    # Positive control: fresh orphan retracted on _after_create_reading_event failure.
                    _r_cof = _make_reading(
                        conn["id"], metric_key=f"m_r12_cof_{_mode_name}", indicator_slug=f"m_r12_cof_{_mode_name}",
                        value_props=quantity_props(22, unit="people", quantity_exponent=0),
                        payload_hash=f"h_cof_{_mode_name}", logical_source_key="synthetic_feed:r8_sdk",
                    )
                    _c_cof = _r_cof.snapshot_key.coordinate()
                    with (
                        mock.patch.object(feed, "_after_create_reading_event", side_effect=RuntimeError("fresh_orphan_boom")),
                        pytest.raises(RuntimeError, match="fresh_orphan_boom"),
                    ):
                        feed.project_reading_event(reading=_r_cof, snapshot_run_id=f"cof_{_mode_name}|sr=8", revision=1)
                    _cof_ev = feed._event_props_durable_by_id(_r_cof.snapshot_key.event_id(1), coordinate=_c_cof)
                    assert _cof_ev is not None and not feed._is_event_live(_cof_ev)

                    # Positive control: supersede orphan whose predecessor is STILL live IS retracted.
                    _r_cop1 = _make_reading(
                        conn["id"], metric_key=f"m_r12_cop_{_mode_name}", indicator_slug=f"m_r12_cop_{_mode_name}",
                        value_props=quantity_props(23, unit="people", quantity_exponent=0),
                        payload_hash=f"h_cop1_{_mode_name}", logical_source_key="synthetic_feed:r8_sdk",
                    )
                    _c_cop = _r_cop1.snapshot_key.coordinate()
                    _res_cop1 = feed.project_reading_event(reading=_r_cop1, snapshot_run_id=f"cop1_{_mode_name}|sr=7", revision=1)
                    _r_cop2 = _make_reading(
                        conn["id"], metric_key=f"m_r12_cop_{_mode_name}", indicator_slug=f"m_r12_cop_{_mode_name}",
                        value_props=quantity_props(24, unit="people", quantity_exponent=0),
                        payload_hash=f"h_cop2_{_mode_name}", logical_source_key="synthetic_feed:r8_sdk",
                    )
                    with (
                        mock.patch.object(feed, "_after_create_reading_event", side_effect=RuntimeError("sup_orphan_boom")),
                        pytest.raises(RuntimeError, match="sup_orphan_boom"),
                    ):
                        feed.supersede_reading_event(
                            old_event_id=str(_res_cop1["event_id"]), old_revision=1,
                            reading=_r_cop2, snapshot_run_id=f"cop2_{_mode_name}|sr=8",
                        )
                    assert feed._is_event_live(feed._event_props_durable_by_id(str(_res_cop1["event_id"]), coordinate=_c_cop))
                    assert not feed._is_event_live(feed._event_props_durable_by_id(_r_cop2.snapshot_key.event_id(2), coordinate=_c_cop))

            # 3) Code R11 P1 #3: Graph-only atomic Cypher guards in _exec_fenced_event_graph_update.
            with mock.patch.object(rw, "record_dsn", return_value=None), mock.patch.object(sdk, "_pg_record_scope", return_value=None):
                # 3a: strict_lt blocked by concurrent sibling >= fencing_revision injected right before Cypher.
                _c_g3a = "coord:r12:g3a"
                orig_gq("CREATE (a:Event {id:'r12_g3a_A', eventId:'r12_g3a_A', snapshotCoordinate:$c, sourceRevision:7, status:'live'})", params={"c": _c_g3a})
                _g3a_fired = {"done": False}
                _j_g3a = (events_dir / "events.jsonl").read_text(encoding="utf-8").count("FencedWriteAborted")

                def _hook_g3a(cypher, *a, **kw):
                    _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                    if not _g3a_fired["done"] and "conflict_cnt" in cypher and isinstance(_pa, dict) and _pa.get("id") == "r12_g3a_A":
                        _g3a_fired["done"] = True
                        orig_gq("CREATE (b:Event {id:'r12_g3a_B', eventId:'r12_g3a_B', snapshotCoordinate:$c, sourceRevision:8, status:'live'})", params={"c": _c_g3a})
                    return orig_gq(cypher, *a, **kw)

                with mock.patch.object(raw_g, "query", side_effect=_hook_g3a), pytest.raises(StaleSourceRevisionError, match="stale_graph_fenced_update"):
                    sdk._fenced_update_event(
                        "r12_g3a_A", fencing_coordinate=_c_g3a, fencing_revision=8,
                        fencing_mode="strict_lt", lastVerifiedSourceRevision=8,
                    )
                assert _g3a_fired["done"] is True
                assert feed._event_props_by_id("r12_g3a_A").get("lastVerifiedSourceRevision") is None
                assert (events_dir / "events.jsonl").read_text(encoding="utf-8").count("FencedWriteAborted") > _j_g3a

                # 3b: retire_predecessor blocked when successor_id is retracted right before Cypher.
                _c_g3b = "coord:r12:g3b"
                orig_gq(
                    "CREATE (a:Event {id:'r12_g3b_A', eventId:'r12_g3b_A', snapshotCoordinate:$c, sourceRevision:7, status:'live'}), "
                    "(b:Event {id:'r12_g3b_B', eventId:'r12_g3b_B', snapshotCoordinate:$c, sourceRevision:8, status:'live', supersedesEventId:'r12_g3b_A'})",
                    params={"c": _c_g3b},
                )
                _g3b_fired = {"done": False}
                _j_g3b = (events_dir / "events.jsonl").read_text(encoding="utf-8").count("FencedWriteAborted")

                def _hook_g3b(cypher, *a, **kw):
                    _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                    if not _g3b_fired["done"] and "succ_live_cnt" in cypher and isinstance(_pa, dict) and _pa.get("id") == "r12_g3b_A":
                        _g3b_fired["done"] = True
                        orig_gq("MATCH (b:Event {id:'r12_g3b_B'}) SET b.status = 'retracted'")
                    return orig_gq(cypher, *a, **kw)

                with mock.patch.object(raw_g, "query", side_effect=_hook_g3b), pytest.raises(StaleSourceRevisionError, match="stale_graph_fenced_update"):
                    sdk._fenced_update_event(
                        "r12_g3b_A", fencing_coordinate=_c_g3b, fencing_revision=8,
                        fencing_mode="retire_predecessor", successor_id="r12_g3b_B",
                        status="superseded", supersededBy="r12_g3b_B",
                    )
                assert _g3b_fired["done"] is True
                assert feed._is_event_live(feed._event_props_by_id("r12_g3b_A"))
                assert (events_dir / "events.jsonl").read_text(encoding="utf-8").count("FencedWriteAborted") > _j_g3b

                # 3b-rev0: revisionless retire_predecessor blocked when a retired sr=1 sibling appears right before Cypher.
                _c_g3b0 = "coord:r12:g3b0"
                orig_gq(
                    "CREATE (a:Event {id:'r12_g3b0_A', eventId:'r12_g3b0_A', snapshotCoordinate:$c, status:'live'}), "
                    "(b:Event {id:'r12_g3b0_B', eventId:'r12_g3b0_B', snapshotCoordinate:$c, status:'live', supersedesEventId:'r12_g3b0_A'})",
                    params={"c": _c_g3b0},
                )
                _g3b0_fired = {"done": False}

                def _hook_g3b0(cypher, *a, **kw):
                    _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                    if not _g3b0_fired["done"] and "rev_conflict_cnt" in cypher and isinstance(_pa, dict) and _pa.get("id") == "r12_g3b0_A":
                        _g3b0_fired["done"] = True
                        orig_gq("CREATE (x:Event {id:'r12_g3b0_X', eventId:'r12_g3b0_X', snapshotCoordinate:$c, sourceRevision:1, status:'retracted'})", params={"c": _c_g3b0})
                    return orig_gq(cypher, *a, **kw)

                with mock.patch.object(raw_g, "query", side_effect=_hook_g3b0), pytest.raises(StaleSourceRevisionError, match="stale_graph_fenced_update"):
                    sdk._fenced_update_event(
                        "r12_g3b0_A", fencing_coordinate=_c_g3b0, fencing_revision=0,
                        fencing_mode="retire_predecessor", successor_id="r12_g3b0_B",
                        status="superseded", supersededBy="r12_g3b0_B",
                    )
                assert _g3b0_fired["done"] is True
                assert feed._is_event_live(feed._event_props_by_id("r12_g3b0_A"))

                # 3c: compensate_orphan blocked when predecessor is retired in favor of orphan right before Cypher.
                _c_g3c = "coord:r12:g3c"
                orig_gq(
                    "CREATE (a:Event {id:'r12_g3c_A', eventId:'r12_g3c_A', snapshotCoordinate:$c, sourceRevision:7, status:'live'}), "
                    "(b:Event {id:'r12_g3c_B', eventId:'r12_g3c_B', snapshotCoordinate:$c, sourceRevision:8, status:'live', supersedesEventId:'r12_g3c_A'})",
                    params={"c": _c_g3c},
                )
                _g3c_fired = {"done": False}
                _j_g3c = (events_dir / "events.jsonl").read_text(encoding="utf-8").count("FencedWriteAborted")

                def _hook_g3c(cypher, *a, **kw):
                    _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                    if not _g3c_fired["done"] and "adopted_cnt" in cypher and isinstance(_pa, dict) and _pa.get("id") == "r12_g3c_B":
                        _g3c_fired["done"] = True
                        orig_gq("MATCH (a:Event {id:'r12_g3c_A'}) SET a.status = 'superseded', a.supersededBy = 'r12_g3c_B'")
                    return orig_gq(cypher, *a, **kw)

                with mock.patch.object(raw_g, "query", side_effect=_hook_g3c), pytest.raises(StaleSourceRevisionError, match="stale_graph_fenced_update"):
                    sdk._fenced_update_event(
                        "r12_g3c_B", fencing_coordinate=_c_g3c, fencing_revision=8,
                        fencing_mode="compensate_orphan", status="retracted",
                    )
                assert _g3c_fired["done"] is True
                assert feed._is_event_live(feed._event_props_by_id("r12_g3c_B"))
                assert (events_dir / "events.jsonl").read_text(encoding="utf-8").count("FencedWriteAborted") > _j_g3c

                # 3d: Kill removing compensate_orphan_predecessor_not_live in _verify_update and Cypher.
                _c_pd = "coord:r12:pred_dead"
                orig_gq(
                    "CREATE (a:Event {id:'r12_pd_A', eventId:'r12_pd_A', snapshotCoordinate:$c, sourceRevision:7, status:'retracted'}), "
                    "(b:Event {id:'r12_pd_B', eventId:'r12_pd_B', snapshotCoordinate:$c, sourceRevision:8, status:'live', supersedesEventId:'r12_pd_A'})",
                    params={"c": _c_pd},
                )
                with pytest.raises(StaleSourceRevisionError, match="compensate_orphan_predecessor_not_live"):
                    sdk._fenced_update_event(
                        "r12_pd_B", fencing_coordinate=_c_pd, fencing_revision=8,
                        fencing_mode="compensate_orphan", status="retracted",
                    )
                assert feed._is_event_live(feed._event_props_by_id("r12_pd_B"))

                _c_pdr = "coord:r12:pred_dead_race"
                orig_gq(
                    "CREATE (a:Event {id:'r12_pdr_A', eventId:'r12_pdr_A', snapshotCoordinate:$c, sourceRevision:7, status:'live'}), "
                    "(b:Event {id:'r12_pdr_B', eventId:'r12_pdr_B', snapshotCoordinate:$c, sourceRevision:8, status:'live', supersedesEventId:'r12_pdr_A'})",
                    params={"c": _c_pdr},
                )
                _pdr_fired = {"done": False}

                def _hook_pdr(cypher, *a, **kw):
                    _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                    if not _pdr_fired["done"] and "pred_live_cnt" in cypher and isinstance(_pa, dict) and _pa.get("id") == "r12_pdr_B":
                        _pdr_fired["done"] = True
                        orig_gq("MATCH (a:Event {id:'r12_pdr_A'}) SET a.status = 'retracted'")
                    return orig_gq(cypher, *a, **kw)

                with mock.patch.object(raw_g, "query", side_effect=_hook_pdr), pytest.raises(StaleSourceRevisionError, match="stale_graph_fenced_update"):
                    sdk._fenced_update_event(
                        "r12_pdr_B", fencing_coordinate=_c_pdr, fencing_revision=8,
                        fencing_mode="compensate_orphan", status="retracted",
                    )
                assert _pdr_fired["done"] is True
                assert feed._is_event_live(feed._event_props_by_id("r12_pdr_B"))

                # 3e: Kill removing retire_predecessor coordinate mismatch checks (sdk.py:85200 / 85210).
                orig_gq(
                    "CREATE (t1:Event {id:'r12_rp_t', eventId:'r12_rp_t', snapshotCoordinate:'coord:r12:rp_other', sourceRevision:7, status:'live'}), "
                    "(s1:Event {id:'r12_rp_s', eventId:'r12_rp_s', snapshotCoordinate:'coord:r12:rp_main', sourceRevision:8, status:'live'}), "
                    "(t2:Event {id:'r12_rp_t2', eventId:'r12_rp_t2', snapshotCoordinate:'coord:r12:rp_main', sourceRevision:7, status:'live'}), "
                    "(s2:Event {id:'r12_rp_s2', eventId:'r12_rp_s2', snapshotCoordinate:'coord:r12:rp_other', sourceRevision:8, status:'live'})"
                )
                with pytest.raises(StaleSourceRevisionError, match="retire_predecessor_coordinate_mismatch"):
                    sdk._fenced_update_event(
                        "r12_rp_t", fencing_coordinate="coord:r12:rp_main", fencing_revision=8,
                        fencing_mode="retire_predecessor", successor_id="r12_rp_s",
                        status="superseded", supersededBy="r12_rp_s",
                    )
                with pytest.raises(StaleSourceRevisionError, match="retire_predecessor_invalid_successor"):
                    sdk._fenced_update_event(
                        "r12_rp_t2", fencing_coordinate="coord:r12:rp_main", fencing_revision=8,
                        fencing_mode="retire_predecessor", successor_id="r12_rp_s2",
                        status="superseded", supersededBy="r12_rp_s2",
                    )

                # 4) Code R11 P1 #4: Non-PG _fenced_create_event rollback & ambiguous reconciliation (isolated clean SDK).
                _c4_events_dir = tmp_path / "events_r12_c4"
                _c4_events_dir.mkdir()
                _sdk_c4 = _make_journaled_sdk(sdk_factory, _c4_events_dir / "events.jsonl")
                try:
                    with mock.patch.object(_sdk_c4, "_pg_record_scope", return_value=None):
                        _c4_ind = _sdk_c4._create_object(
                            "R12 C4 Indicator", objectKind="indicator", slug="r12_c4_ind",
                        )["id"]
                        _c4_proj_g = _sdk_c4._get_proj().g
                        _c4_raw_g = _c4_proj_g._g
                        _c4_orig_gq = _c4_raw_g.query
                        _c4_orig_ro = _c4_raw_g.ro_query
                        _c4_jpath = _c4_events_dir / "events.jsonl"

                        # 4a: Failure after EventRecorded append and before graph create -> rollback journal.
                        from tortoise import ep_visibility as _r12_ep

                        _c4a_state = {"appended": False, "raised": False}
                        _orig_c4a_obs = lw._JOURNAL_APPEND_OBSERVER.get()

                        def _obs_c4a(seq, ev):
                            if ev.get("type") == "EventRecorded" and ev.get("id") == "r12_c4a_ev":
                                _c4a_state["appended"] = True
                            if _orig_c4a_obs is not None:
                                _orig_c4a_obs(seq, ev)

                        def _boom_pre_graph(eid):
                            if eid == "r12_c4a_ev" and _c4a_state["appended"]:
                                _c4a_state["raised"] = True
                                raise RuntimeError("resolve_boom_r12")

                        _j_c4a = _c4_jpath.read_text(encoding="utf-8").count("FencedWriteAborted")
                        _tok_c4a = lw._JOURNAL_APPEND_OBSERVER.set(_obs_c4a)
                        _ep_tok_c4a = _r12_ep._QUESTION_EVIDENCE_WRITER.set(_boom_pre_graph)
                        try:
                            with pytest.raises(RuntimeError, match="resolve_boom_r12"):
                                _sdk_c4._fenced_create_event(
                                    "r12 c4a", "measurement", _server_id="r12_c4a_ev", aboutObject=_c4_ind,
                                    fencing_coordinate="coord:r12:c4a", fencing_revision=1,
                                    snapshotCoordinate="coord:r12:c4a", sourceRevision=1,
                                    snapshotRunId="c4a|sr=1", payloadHash="hc4a",
                                )
                        finally:
                            _r12_ep._QUESTION_EVIDENCE_WRITER.reset(_ep_tok_c4a)
                            lw._JOURNAL_APPEND_OBSERVER.reset(_tok_c4a)
                        assert _c4a_state["appended"] is True and _c4a_state["raised"] is True
                        assert not _c4_proj_g.ro_query("MATCH (e:Event {id:'r12_c4a_ev'}) RETURN e.id").result_set
                        assert _c4_jpath.read_text(encoding="utf-8").count("FencedWriteAborted") > _j_c4a

                        # 4b: Ambiguous query failure, node absent -> rollback journal.
                        _j_c4b = _c4_jpath.read_text(encoding="utf-8").count("FencedWriteAborted")

                        def _hook_c4b(cypher, *a, **kw):
                            _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                            if "CREATE (e:Event {id: $eid})" in cypher and isinstance(_pa, dict) and _pa.get("eid") == "r12_c4b_ev":
                                raise RuntimeError("conn_drop_absent_r12")
                            return _c4_orig_gq(cypher, *a, **kw)

                        with mock.patch.object(_c4_raw_g, "query", side_effect=_hook_c4b), pytest.raises(RuntimeError, match="conn_drop_absent_r12"):
                            _sdk_c4._fenced_create_event(
                                "r12 c4b", "measurement", _server_id="r12_c4b_ev", aboutObject=_c4_ind,
                                fencing_coordinate="coord:r12:c4b", fencing_revision=1,
                                snapshotCoordinate="coord:r12:c4b", sourceRevision=1,
                                snapshotRunId="c4b|sr=1", payloadHash="hc4b",
                            )
                        assert _c4_jpath.read_text(encoding="utf-8").count("FencedWriteAborted") > _j_c4b

                        # 4c: Ambiguous query failure, node owned by different writer -> rollback journal.
                        _j_c4c = _c4_jpath.read_text(encoding="utf-8").count("FencedWriteAborted")

                        def _hook_c4c(cypher, *a, **kw):
                            _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                            if "CREATE (e:Event {id: $eid})" in cypher and isinstance(_pa, dict) and _pa.get("eid") == "r12_c4c_ev":
                                _c4_orig_gq(
                                    "CREATE (e:Event {id:'r12_c4c_ev', eventId:'r12_c4c_ev', snapshotRunId:'other|sr=1', payloadHash:'h_other', sourceRevision:1, status:'live'})"
                                )
                                raise RuntimeError("conn_drop_other_r12")
                            return _c4_orig_gq(cypher, *a, **kw)

                        with mock.patch.object(_c4_raw_g, "query", side_effect=_hook_c4c), pytest.raises(RuntimeError, match="conn_drop_other_r12"):
                            _sdk_c4._fenced_create_event(
                                "r12 c4c", "measurement", _server_id="r12_c4c_ev", aboutObject=_c4_ind,
                                fencing_coordinate="coord:r12:c4c", fencing_revision=1,
                                snapshotCoordinate="coord:r12:c4c", sourceRevision=1,
                                snapshotRunId="c4c|sr=1", payloadHash="hc4c",
                            )
                        assert _c4_jpath.read_text(encoding="utf-8").count("FencedWriteAborted") > _j_c4c

                        # 4d: Ambiguous query failure AFTER node landed with matching discriminators -> preserve journal.
                        _j_c4d = _c4_jpath.read_text(encoding="utf-8").count("FencedWriteAborted")

                        def _hook_c4d(cypher, *a, **kw):
                            _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                            if "CREATE (e:Event {id: $eid})" in cypher and isinstance(_pa, dict) and _pa.get("eid") == "r12_c4d_ev":
                                _c4_orig_gq(cypher, *a, **kw)
                                raise RuntimeError("conn_drop_landed_r12")
                            return _c4_orig_gq(cypher, *a, **kw)

                        with mock.patch.object(_c4_raw_g, "query", side_effect=_hook_c4d), pytest.raises(RuntimeError, match="conn_drop_landed_r12"):
                            _sdk_c4._fenced_create_event(
                                "r12 c4d", "measurement", _server_id="r12_c4d_ev", aboutObject=_c4_ind,
                                fencing_coordinate="coord:r12:c4d", fencing_revision=1,
                                snapshotCoordinate="coord:r12:c4d", sourceRevision=1,
                                snapshotRunId="c4d|sr=1", payloadHash="hc4d",
                            )
                        assert _c4_jpath.read_text(encoding="utf-8").count("FencedWriteAborted") == _j_c4d

                        # 4e: Ambiguous query failure + readback error -> preserve journal (uncertain).
                        _j_c4e = _c4_jpath.read_text(encoding="utf-8").count("FencedWriteAborted")

                        def _hook_c4e_q(cypher, *a, **kw):
                            _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                            if "CREATE (e:Event {id: $eid})" in cypher and isinstance(_pa, dict) and _pa.get("eid") == "r12_c4e_ev":
                                raise RuntimeError("conn_drop_uncertain_r12")
                            return _c4_orig_gq(cypher, *a, **kw)

                        def _hook_c4e_ro(cypher, *a, **kw):
                            _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                            if "WHERE n.id = $id OR n.eventId = $id" in cypher and isinstance(_pa, dict) and _pa.get("id") == "r12_c4e_ev":
                                raise RuntimeError("ro_down_r12")
                            return _c4_orig_ro(cypher, *a, **kw)

                        with (
                            mock.patch.object(_c4_raw_g, "query", side_effect=_hook_c4e_q),
                            mock.patch.object(_c4_raw_g, "ro_query", side_effect=_hook_c4e_ro),
                            pytest.raises(RuntimeError, match="conn_drop_uncertain_r12"),
                        ):
                            _sdk_c4._fenced_create_event(
                                "r12 c4e", "measurement", _server_id="r12_c4e_ev", aboutObject=_c4_ind,
                                fencing_coordinate="coord:r12:c4e", fencing_revision=1,
                                snapshotCoordinate="coord:r12:c4e", sourceRevision=1,
                                snapshotRunId="c4e|sr=1", payloadHash="hc4e",
                            )
                        assert _c4_jpath.read_text(encoding="utf-8").count("FencedWriteAborted") == _j_c4e

                        # 4f: allow_same_id_repair=True ambiguous failure when node exists -> preserve journal (uncertain).
                        _sdk_c4._fenced_create_event(
                            "r12 c4f", "measurement", _server_id="r12_c4f_ev", aboutObject=_c4_ind,
                            fencing_coordinate="coord:r12:c4f", fencing_revision=1,
                            snapshotCoordinate="coord:r12:c4f", sourceRevision=1,
                            snapshotRunId="c4f|sr=1", payloadHash="hc4f",
                        )
                        _j_c4f = _c4_jpath.read_text(encoding="utf-8").count("FencedWriteAborted")

                        def _hook_c4f(cypher, *a, **kw):
                            _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                            if "RETURN count(e)" in cypher and isinstance(_pa, dict) and _pa.get("eid") == "r12_c4f_ev":
                                raise RuntimeError("conn_drop_repair_r12")
                            return _c4_orig_gq(cypher, *a, **kw)

                        with mock.patch.object(_c4_raw_g, "query", side_effect=_hook_c4f), pytest.raises(RuntimeError, match="conn_drop_repair_r12"):
                            _sdk_c4._fenced_create_event(
                                "r12 c4f", "measurement", _server_id="r12_c4f_ev", aboutObject=_c4_ind,
                                fencing_coordinate="coord:r12:c4f", fencing_revision=2,
                                allow_same_id_repair=True,
                                snapshotCoordinate="coord:r12:c4f", sourceRevision=1,
                                snapshotRunId="c4f|sr=1", payloadHash="hc4f",
                            )
                        assert _c4_jpath.read_text(encoding="utf-8").count("FencedWriteAborted") == _j_c4f

                        # 4g: Exclusive create with no discriminators ambiguous failure -> preserve journal (uncertain).
                        _j_c4g = _c4_jpath.read_text(encoding="utf-8").count("FencedWriteAborted")

                        def _hook_c4g(cypher, *a, **kw):
                            _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                            if "CREATE (e:Event {id: $eid})" in cypher and isinstance(_pa, dict) and _pa.get("eid") == "r12_c4g_ev":
                                _c4_orig_gq(cypher, *a, **kw)
                                raise RuntimeError("conn_drop_nodisc_r12")
                            return _c4_orig_gq(cypher, *a, **kw)

                        with mock.patch.object(_c4_raw_g, "query", side_effect=_hook_c4g), pytest.raises(RuntimeError, match="conn_drop_nodisc_r12"):
                            _sdk_c4._fenced_create_event(
                                "r12 c4g", "measurement", _server_id="r12_c4g_ev", aboutObject=_c4_ind,
                                fencing_coordinate="coord:r12:c4g", fencing_revision=1,
                                snapshotCoordinate="coord:r12:c4g",
                            )
                        assert _c4_jpath.read_text(encoding="utf-8").count("FencedWriteAborted") == _j_c4g

                        # Verify clean rebuild excludes rolled-back 4a/4b/4c and keeps 4d/4e/4g.
                        _reb_r12_sdk = sdk_factory()
                        try:
                            _reb_r12_sdk._get_proj().rebuild(_sdk_c4._get_event_log(), confirm_destructive=True)
                            _reb_r12_g = _reb_r12_sdk._get_proj().g
                            assert not _reb_r12_g.ro_query("MATCH (e:Event {id:'r12_c4a_ev'}) RETURN e.id").result_set
                            assert not _reb_r12_g.ro_query("MATCH (e:Event {id:'r12_c4b_ev'}) RETURN e.id").result_set
                            assert not _reb_r12_g.ro_query("MATCH (e:Event {id:'r12_c4c_ev'}) RETURN e.id").result_set
                            assert _reb_r12_g.ro_query("MATCH (e:Event {id:'r12_c4d_ev'}) RETURN e.id").result_set
                            assert _reb_r12_g.ro_query("MATCH (e:Event {id:'r12_c4e_ev'}) RETURN e.id").result_set
                            assert _reb_r12_g.ro_query("MATCH (e:Event {id:'r12_c4g_ev'}) RETURN e.id").result_set
                        finally:
                            _reb_r12_sdk.close()
                finally:
                    _sdk_c4.close()

                # 5) Code R11 P2 #5: tied positive revisions & cross-coord single-reading guard.
                _c_tie = "coord:r12:tie"
                orig_gq(
                    "CREATE (a:Event {id:'r12_tie_A', eventId:'r12_tie_A', snapshotCoordinate:$c, sourceRevision:7, lastVerifiedSourceRevision:8, status:'live'}), "
                    "(b:Event {id:'r12_tie_B', eventId:'r12_tie_B', snapshotCoordinate:$c, sourceRevision:8, status:'live', supersedesEventId:'r12_tie_A'})",
                    params={"c": _c_tie},
                )
                for _rec_flag in (False, True):
                    with pytest.raises(IncompleteFeedProjectionError) as _tie_exc:
                        feed._live_reading_props(_c_tie, reconcile_chain=_rec_flag)
                    assert _tie_exc.value.reason == "ambiguous_live_readings"

                # Single B(8) on coord_b pointing to live A(7) on coord_a must NOT retire A.
                orig_gq(
                    "CREATE (a:Event {id:'r12_xc_A', eventId:'r12_xc_A', snapshotCoordinate:'coord:r12:xa', sourceRevision:7, status:'live'}), "
                    "(b:Event {id:'r12_xc_B', eventId:'r12_xc_B', snapshotCoordinate:'coord:r12:xb', sourceRevision:8, status:'live', supersedesEventId:'r12_xc_A'})"
                )
                assert feed._live_reading_props("coord:r12:xb", reconcile_chain=True)["id"] == "r12_xc_B"
                assert feed._is_event_live(feed._event_props_by_id("r12_xc_A"))

                # Single B(8) pointing to tied-rev live A(8) on same coord (hidden from initial scan) raises ambiguous_live_readings.
                _c_stie = "coord:r12:stie"
                orig_gq(
                    "CREATE (a:Event {id:'r12_stie_A', eventId:'r12_stie_A', snapshotCoordinate:$c, sourceRevision:8, status:'live'}), "
                    "(b:Event {id:'r12_stie_B', eventId:'r12_stie_B', snapshotCoordinate:$c, sourceRevision:8, status:'live', supersedesEventId:'r12_stie_A'})",
                    params={"c": _c_stie},
                )
                _orig_stie_ro = raw_g.ro_query
                _orig_stie_snap = sdk._analytic_coord_events_snapshot

                def _stie_ro(cypher, *a, **kw):
                    res = _orig_stie_ro(cypher, *a, **kw)
                    params = kw.get("params") if "params" in kw else (a[0] if a else {})
                    if "ORDER BY id(e) DESC LIMIT 10" in cypher and isinstance(params, dict) and params.get("coord") == _c_stie:
                        filtered = [r for r in (res.result_set or []) if not (r and isinstance(r[0], dict) and r[0].get("id") == "r12_stie_A")]
                        return mock.Mock(result_set=filtered)
                    return res

                def _stie_snap(coordinate, *, extra_event_ids=(), **kw):
                    rows = _orig_stie_snap(coordinate, extra_event_ids=extra_event_ids, **kw)
                    if coordinate == _c_stie and not extra_event_ids:
                        return [ev for ev in rows if ev.get("id") != "r12_stie_A"]
                    return rows

                for _stie_rec in (False, True):
                    with (
                        mock.patch.object(raw_g, "ro_query", side_effect=_stie_ro),
                        mock.patch.object(sdk, "_analytic_coord_events_snapshot", side_effect=_stie_snap),
                        pytest.raises(IncompleteFeedProjectionError) as _stie_exc,
                    ):
                        feed._live_reading_props(_c_stie, reconcile_chain=_stie_rec)
                    assert _stie_exc.value.reason == "ambiguous_live_readings"

                # R13 Code #7: hidden higher-rev predecessor A(9) + scanned B(8) returns A read-only without mutating.
                _c_shigh = "coord:r13:shigh"
                orig_gq(
                    "CREATE (a:Event {id:'r13_sh_A', eventId:'r13_sh_A', snapshotCoordinate:$c, sourceRevision:9, status:'live'}), "
                    "(b:Event {id:'r13_sh_B', eventId:'r13_sh_B', snapshotCoordinate:$c, sourceRevision:8, status:'live', supersedesEventId:'r13_sh_A'})",
                    params={"c": _c_shigh},
                )

                def _shigh_ro(cypher, *a, **kw):
                    res = _orig_stie_ro(cypher, *a, **kw)
                    params = kw.get("params") if "params" in kw else (a[0] if a else {})
                    if "ORDER BY id(e) DESC LIMIT 10" in cypher and isinstance(params, dict) and params.get("coord") == _c_shigh:
                        filtered = [r for r in (res.result_set or []) if not (r and isinstance(r[0], dict) and r[0].get("id") == "r13_sh_A")]
                        return mock.Mock(result_set=filtered)
                    return res

                def _shigh_snap(coordinate, *, extra_event_ids=(), **kw):
                    rows = _orig_stie_snap(coordinate, extra_event_ids=extra_event_ids, **kw)
                    if coordinate == _c_shigh and not extra_event_ids:
                        return [ev for ev in rows if ev.get("id") != "r13_sh_A"]
                    return rows

                with (
                    mock.patch.object(raw_g, "ro_query", side_effect=_shigh_ro),
                    mock.patch.object(sdk, "_analytic_coord_events_snapshot", side_effect=_shigh_snap),
                    mock.patch.object(feed, "_fenced_update_event", side_effect=AssertionError("must not mutate on read-only")),
                ):
                    assert feed._live_reading_props(_c_shigh, reconcile_chain=False)["id"] == "r13_sh_A"

                # 6) Test R11 surviving mutant killers.
                # 6a (entities.py:8599 & 8633): winner already exists BEFORE _event_plain_merge executes.
                for _ek_id, _ek_kwargs in (
                    ("r12_emb_8599", {"embedding": [0.9, 0.8, 0.7]}),
                    ("r12_emb_8633", {"subject": "loser_s", "object": "loser_o"}),
                ):
                    orig_gq(
                        "MERGE (e:Event {id: $eid}) SET e.eventId = $eid, e.sourceRevision = 1, e.status = 'live', "
                        "e.subject = 'orig_subj', e.object = 'orig_obj', e.embedding = vecf32([0.25, 0.5, 0.75])",
                        params={"eid": _ek_id},
                    )
                    with (
                        mock.patch.object(sdk, "_analytic_coord_events_snapshot", return_value=[]),
                        mock.patch.object(_ent_mod, "_derived_mirror_required", return_value=True),
                        mock.patch.object(_de_mod, "encode", return_value=None),
                        pytest.raises(StaleSourceRevisionError, match="stale_graph_fenced_create"),
                    ):
                        sdk._fenced_create_event(
                            "r12 emb loser", "measurement", _server_id=_ek_id, aboutObject=ret_ind,
                            fencing_coordinate=f"coord:{_ek_id}", fencing_revision=1,
                            snapshotCoordinate=f"coord:{_ek_id}", sourceRevision=1,
                            snapshotRunId=f"{_ek_id}|sr=1", payloadHash=f"h_{_ek_id}",
                            **_ek_kwargs,
                        )
                    assert proj_g.ro_query("MATCH (e:Event {id:$eid}) RETURN e.embedding", params={"eid": _ek_id}).result_set[0][0] == pytest.approx([0.25, 0.5, 0.75])

                # 6b (entities.py:8711): predecessor status='retracted' with NO supersededBy rejected.
                _c_8711 = "coord:r12:8711"
                orig_gq("CREATE (p:Event {id:'r12_8711_P', eventId:'r12_8711_P', snapshotCoordinate:$c, sourceRevision:1, status:'live'})", params={"c": _c_8711})
                _f8711 = {"done": False}

                def _hook_8711(cypher, *a, **kw):
                    _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                    if not _f8711["done"] and "CREATE (e:Event {id: $eid})" in cypher and isinstance(_pa, dict) and _pa.get("eid") == "r12_8711_N":
                        _f8711["done"] = True
                        orig_gq("MATCH (p:Event {id:'r12_8711_P'}) SET p.status = 'retracted'")
                    return orig_gq(cypher, *a, **kw)

                with mock.patch.object(raw_g, "query", side_effect=_hook_8711), pytest.raises(StaleSourceRevisionError, match="stale_graph_fenced_create"):
                    sdk._fenced_create_event(
                        "r12 8711", "measurement", _server_id="r12_8711_N", aboutObject=ret_ind,
                        fencing_coordinate=_c_8711, fencing_revision=2, supersedesEventId="r12_8711_P",
                        snapshotCoordinate=_c_8711, sourceRevision=2, snapshotRunId="8711|sr=2", payloadHash="h8711",
                    )
                assert _f8711["done"] is True

                # 6c (entities.py:8717): positive control — retired lower-rev sibling allows fresh create.
                _c_8717 = "coord:r12:8717"
                orig_gq("CREATE (o:Event {id:'r12_8717_O', eventId:'r12_8717_O', snapshotCoordinate:$c, sourceRevision:1, status:'deprecated'})", params={"c": _c_8717})
                sdk._fenced_create_event(
                    "r12 8717", "measurement", _server_id="r12_8717_N", aboutObject=ret_ind,
                    fencing_coordinate=_c_8717, fencing_revision=2,
                    snapshotCoordinate=_c_8717, sourceRevision=2, snapshotRunId="8717|sr=2", payloadHash="h8717",
                )
                assert feed._event_props_by_id("r12_8717_N") is not None

                # 6d (entities.py:8719): equal-rev retired sibling rejects fresh create.
                _c_8719 = "coord:r12:8719"
                _f8719 = {"done": False}

                def _hook_8719(cypher, *a, **kw):
                    _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                    if not _f8719["done"] and "CREATE (e:Event {id: $eid})" in cypher and isinstance(_pa, dict) and _pa.get("eid") == "r12_8719_N":
                        _f8719["done"] = True
                        orig_gq("CREATE (o:Event {id:'r12_8719_O', eventId:'r12_8719_O', snapshotCoordinate:$c, sourceRevision:4, status:'deprecated'})", params={"c": _c_8719})
                    return orig_gq(cypher, *a, **kw)

                with mock.patch.object(raw_g, "query", side_effect=_hook_8719), pytest.raises(StaleSourceRevisionError, match="stale_graph_fenced_create"):
                    sdk._fenced_create_event(
                        "r12 8719", "measurement", _server_id="r12_8719_N", aboutObject=ret_ind,
                        fencing_coordinate=_c_8719, fencing_revision=4,
                        snapshotCoordinate=_c_8719, sourceRevision=4, snapshotRunId="8719|sr=4", payloadHash="h8719",
                    )
                assert _f8719["done"] is True

                # 6e (entities.py:8739, both pass & return True): losing exclusive create adds zero performs/references edges.
                sdk.create_entity("subject", "R12 Loser Subject")
                orig_gq("CREATE (w:Event {id:'r12_8739_W', eventId:'r12_8739_W', sourceRevision:1, status:'live'})")
                with (
                    mock.patch.object(sdk, "_analytic_coord_events_snapshot", return_value=[]),
                    pytest.raises(StaleSourceRevisionError, match="stale_graph_fenced_create"),
                ):
                    sdk._fenced_create_event(
                        "r12 8739 loser", "measurement", _server_id="r12_8739_W", aboutObject=ret_ind,
                        fencing_coordinate="coord:r12:8739", fencing_revision=1,
                        snapshotCoordinate="coord:r12:8739", sourceRevision=1,
                        snapshotRunId="8739|sr=1", payloadHash="h8739",
                        subject="R12 Loser Subject",
                        sourceUrl="https://example.invalid/r12_loser_src",
                        sourceKind="analytic_snapshot",
                    )
                assert proj_g.ro_query("MATCH (:Subject)-[:performs]->(e:Event {id:'r12_8739_W'}) RETURN count(*)").result_set[0][0] == 0
                assert proj_g.ro_query("MATCH (:Source {url:'https://example.invalid/r12_loser_src'})-[:references]->(e:Event {id:'r12_8739_W'}) RETURN count(*)").result_set[0][0] == 0

                # 6f (sdk.py:84633 & 85004): empty/whitespace coordinate and negative/bool revision raise ValueError.
                for _bad_coord in ("", "   "):
                    with pytest.raises(ValueError, match="fencing_coordinate"):
                        sdk._fenced_create_event("bad c", "measurement", fencing_coordinate=_bad_coord, fencing_revision=1)
                    with pytest.raises(ValueError, match="fencing_coordinate"):
                        sdk._fenced_update_event("r12_8739_W", fencing_coordinate=_bad_coord, fencing_revision=1, status="retracted")
                for _bad_rev in (-1, True):
                    with pytest.raises(ValueError, match="fencing_revision"):
                        sdk._fenced_create_event("bad r", "measurement", fencing_coordinate="coord:bad", fencing_revision=_bad_rev)
                    with pytest.raises(ValueError, match="fencing_revision"):
                        sdk._fenced_update_event("r12_8739_W", fencing_coordinate="coord:bad", fencing_revision=_bad_rev, status="retracted")

            # 6g (sdk.py:84229, 84233, 84239, 84264, 84271 + analytic_base.py:2308 & 2533): PG snapshot branches & durable reads.
            with mock.patch.object(rw, "_default_connect", side_effect=lambda *_a, **_kw: _KeepOpenPgConn(pg_tx)):
                orig_gq("CREATE (u:Event {id:'r12_empty_g', eventId:'r12_empty_g', snapshotCoordinate:'', status:'live'})")
                orig_gq("CREATE (g:Event {id:'r12_g_only', eventId:'r12_g_only', snapshotCoordinate:'c_r12_snap', status:'live'})")
                _cur_sn = pg_tx.cursor()
                for _nk, _sc in (("r12_empty_pg", ""), ("r12_pg_only", "c_r12_snap")):
                    _cur_sn.execute(
                        "INSERT INTO public.node_identity (org_id, graph_id, node_label, node_key) "
                        "VALUES (%s, %s, 'Event', %s) ON CONFLICT DO NOTHING",
                        (ORG_A, pg_graph, _nk),
                    )
                    _cur_sn.execute(
                        "INSERT INTO public.event (org_id, graph_id, node_key, id, event_id, event_status, props) "
                        "VALUES (%s, %s, %s, %s, %s, 'live', %s::jsonb) "
                        "ON CONFLICT (org_id, graph_id, node_key) DO NOTHING",
                        (ORG_A, pg_graph, _nk, _nk, _nk, json.dumps({"id": _nk, "eventId": _nk, "snapshotCoordinate": _sc, "status": "live"})),
                    )
                pg_tx.commit()
                assert sdk._analytic_coord_events_snapshot("") == []
                assert [e["id"] for e in sdk._analytic_coord_events_snapshot("", extra_event_ids=("r12_g_only",))] == ["r12_g_only"]
                assert [e["id"] for e in sdk._analytic_coord_events_snapshot("", extra_event_ids=("r12_pg_only",))] == ["r12_pg_only"]
                assert {e["id"] for e in sdk._analytic_coord_events_snapshot("c_r12_snap", extra_event_ids=("r12_g_only", "r12_pg_only"))} == {"r12_g_only", "r12_pg_only"}

                # analytic_base.py:2308: pred live in graph, retired in PG -> no _before_reconcile_chain call.
                _c_2308 = "coord:r12:2308"
                orig_gq(
                    "CREATE (p:Event {id:'r12_2308_P', eventId:'r12_2308_P', snapshotCoordinate:$c, sourceRevision:1, status:'live'}), "
                    "(s:Event {id:'r12_2308_S', eventId:'r12_2308_S', snapshotCoordinate:$c, sourceRevision:2, status:'live', supersedesEventId:'r12_2308_P'})",
                    params={"c": _c_2308},
                )
                for _nk_2308 in ("r12_2308_P", "r12_2308_S"):
                    _cur_sn.execute(
                        "INSERT INTO public.node_identity (org_id, graph_id, node_label, node_key) "
                        "VALUES (%s, %s, 'Event', %s) ON CONFLICT DO NOTHING",
                        (ORG_A, pg_graph, _nk_2308),
                    )
                _cur_sn.execute(
                    "INSERT INTO public.event (org_id, graph_id, node_key, id, event_id, event_status, props) "
                    "VALUES (%s, %s, 'r12_2308_P', 'r12_2308_P', 'r12_2308_P', 'superseded', %s::jsonb)",
                    (ORG_A, pg_graph, json.dumps({"id": "r12_2308_P", "eventId": "r12_2308_P", "snapshotCoordinate": _c_2308, "sourceRevision": 1, "status": "superseded", "supersededBy": "r12_2308_S"})),
                )
                _cur_sn.execute(
                    "INSERT INTO public.event (org_id, graph_id, node_key, id, event_id, event_status, props) "
                    "VALUES (%s, %s, 'r12_2308_S', 'r12_2308_S', 'r12_2308_S', 'live', %s::jsonb)",
                    (ORG_A, pg_graph, json.dumps({"id": "r12_2308_S", "eventId": "r12_2308_S", "snapshotCoordinate": _c_2308, "sourceRevision": 2, "status": "live", "supersedesEventId": "r12_2308_P"})),
                )
                pg_tx.commit()
                _orig_2308_ro = raw_g.ro_query
                _orig_2308_snap = sdk._analytic_coord_events_snapshot
                _brc_calls = {"n": 0}

                def _ro_2308(cypher, *a, **kw):
                    res = _orig_2308_ro(cypher, *a, **kw)
                    params = kw.get("params") if "params" in kw else (a[0] if a else {})
                    if "ORDER BY id(e) DESC LIMIT 10" in cypher and isinstance(params, dict) and params.get("coord") == _c_2308:
                        filtered = [r for r in (res.result_set or []) if not (r and isinstance(r[0], dict) and r[0].get("id") == "r12_2308_P")]
                        return mock.Mock(result_set=filtered)
                    return res

                def _snap_2308(coordinate, *, extra_event_ids=(), **kw):
                    rows = _orig_2308_snap(coordinate, extra_event_ids=extra_event_ids, **kw)
                    if coordinate == _c_2308 and not extra_event_ids:
                        return [ev for ev in rows if ev.get("id") != "r12_2308_P"]
                    return rows

                with (
                    mock.patch.object(raw_g, "ro_query", side_effect=_ro_2308),
                    mock.patch.object(sdk, "_analytic_coord_events_snapshot", side_effect=_snap_2308),
                    mock.patch.object(feed, "_before_reconcile_chain", side_effect=lambda _c: _brc_calls.__setitem__("n", _brc_calls["n"] + 1)),
                ):
                    assert feed._live_reading_props(_c_2308, reconcile_chain=True)["id"] == "r12_2308_S"
                assert _brc_calls["n"] == 0

                # analytic_base.py:2533: PG-only retired row at event_id(1) without snapshotCoordinate skips rev 1.
                _r_2533 = _make_reading(
                    conn["id"], metric_key="m_r12_2533", indicator_slug="m_r12_2533",
                    value_props=quantity_props(1, unit="people", quantity_exponent=0),
                    payload_hash="h_2533", logical_source_key="synthetic_feed:r8_sdk",
                )
                _id_2533 = _r_2533.snapshot_key.event_id(1)
                _cur_sn.execute(
                    "INSERT INTO public.node_identity (org_id, graph_id, node_label, node_key) "
                    "VALUES (%s, %s, 'Event', %s) ON CONFLICT DO NOTHING",
                    (ORG_A, pg_graph, _id_2533),
                )
                _cur_sn.execute(
                    "INSERT INTO public.event (org_id, graph_id, node_key, id, event_id, event_status, props) "
                    "VALUES (%s, %s, %s, %s, %s, 'deprecated', %s::jsonb)",
                    (ORG_A, pg_graph, _id_2533, _id_2533, _id_2533, json.dumps({"id": _id_2533, "eventId": _id_2533, "status": "deprecated"})),
                )
                pg_tx.commit()
                assert feed._next_unused_event_revision(_r_2533.snapshot_key, 1) == 2

                # ── R13: close all 7 R12 Code findings + 11 R12 Test surviving mutations ──
                # R13 Code #1: missing successor or missing coordinate on real SDK refuses without unfenced update_knowledge.
                _c_r13_rp = "coord:r13:rp_miss"
                orig_gq("CREATE (p:Event {id:'r13_rp_p', eventId:'r13_rp_p', snapshotCoordinate:$c, status:'live'})", params={"c": _c_r13_rp})
                with (
                    mock.patch.object(sdk, "update_knowledge", side_effect=AssertionError("must never call unfenced update_knowledge")),
                    pytest.raises(StaleSourceRevisionError, match="retire_predecessor_missing_successor"),
                ):
                    feed._retire_predecessor_reading("r13_rp_p", "r13_rp_absent")
                orig_gq("CREATE (s_nc:Event {id:'r13_rp_snc', eventId:'r13_rp_snc', status:'live'})")
                orig_gq("CREATE (p_nc:Event {id:'r13_rp_pnc', eventId:'r13_rp_pnc', status:'live'})")
                with (
                    mock.patch.object(sdk, "update_knowledge", side_effect=AssertionError("must never call unfenced update_knowledge")),
                    pytest.raises(StaleSourceRevisionError, match="retire_predecessor_missing_coordinate"),
                ):
                    feed._retire_predecessor_reading("r13_rp_pnc", "r13_rp_snc")
                assert feed._is_event_live(feed._event_props_by_id("r13_rp_p"))
                assert feed._is_event_live(feed._event_props_by_id("r13_rp_pnc"))
                # Legacy stub SDK without _fenced_update_event also refuses missing successor.
                _stub_sdk_r13 = types.SimpleNamespace(
                    _get_proj=lambda: sdk._get_proj(),
                    update_knowledge=mock.Mock(side_effect=AssertionError("must not retire without successor")),
                )
                _stub_feed_r13 = _SyntheticConnector(cp=cp, sdk=_stub_sdk_r13, org_id=ORG_A, connector_id=conn["id"], expected_generation=1)
                with pytest.raises(StaleSourceRevisionError, match="retire_predecessor_missing_successor"):
                    _stub_feed_r13._retire_predecessor_reading("r13_rp_p", "r13_rp_absent")

                # R13 Code #2 (PG + graph-only): compensate_orphan rejects positive/newer coordinate history.
                for _m_r13 in ("pg", "graph_only"):
                    with _r12_ctxlib.ExitStack() as _st_c2:
                        if _m_r13 == "graph_only":
                            _st_c2.enter_context(mock.patch.object(rw, "record_dsn", return_value=None))
                            _st_c2.enter_context(mock.patch.object(sdk, "_pg_record_scope", return_value=None))
                        _c_co_h = f"coord:r13:co_hist_{_m_r13}"
                        _orp_h = f"r13_coh_o_{_m_r13}"
                        _sib_h = f"r13_coh_s_{_m_r13}"
                        orig_gq(
                            "CREATE (o:Event {id:$oid, eventId:$oid, snapshotCoordinate:$c, status:'live'}), "
                            "(s:Event {id:$sid, eventId:$sid, snapshotCoordinate:$c, sourceRevision:2, status:'retracted'})",
                            params={"oid": _orp_h, "sid": _sib_h, "c": _c_co_h},
                        )
                        if _m_r13 == "pg":
                            for _nk_h, _st_h, _sr_h in ((_orp_h, "live", None), (_sib_h, "retracted", 2)):
                                _cur_sn.execute(
                                    "INSERT INTO public.node_identity (org_id, graph_id, node_label, node_key) "
                                    "VALUES (%s, %s, 'Event', %s) ON CONFLICT DO NOTHING",
                                    (ORG_A, pg_graph, _nk_h),
                                )
                                _pd_h = {"id": _nk_h, "eventId": _nk_h, "snapshotCoordinate": _c_co_h, "status": _st_h}
                                if _sr_h is not None:
                                    _pd_h["sourceRevision"] = _sr_h
                                _cur_sn.execute(
                                    "INSERT INTO public.event (org_id, graph_id, node_key, id, event_id, event_status, props) "
                                    "VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb) ON CONFLICT (org_id, graph_id, node_key) DO NOTHING",
                                    (ORG_A, pg_graph, _nk_h, _nk_h, _nk_h, _st_h, json.dumps(_pd_h)),
                                )
                            pg_tx.commit()
                        with pytest.raises(StaleSourceRevisionError, match="compensate_orphan_coord_superseded:2>0"):
                            sdk._fenced_update_event(
                                _orp_h, fencing_coordinate=_c_co_h, fencing_revision=0,
                                fencing_mode="compensate_orphan", status="retracted",
                            )
                        # Rev-8 orphan + retired rev-9 sibling also refused.
                        _orp_h8 = f"r13_coh8_o_{_m_r13}"
                        _sib_h9 = f"r13_coh9_s_{_m_r13}"
                        orig_gq(
                            "CREATE (o:Event {id:$oid, eventId:$oid, snapshotCoordinate:$c, sourceRevision:8, status:'live'}), "
                            "(s:Event {id:$sid, eventId:$sid, snapshotCoordinate:$c, sourceRevision:9, status:'retracted'})",
                            params={"oid": _orp_h8, "sid": _sib_h9, "c": _c_co_h},
                        )
                        if _m_r13 == "pg":
                            for _nk_h, _st_h, _sr_h in ((_orp_h8, "live", 8), (_sib_h9, "retracted", 9)):
                                _cur_sn.execute(
                                    "INSERT INTO public.node_identity (org_id, graph_id, node_label, node_key) "
                                    "VALUES (%s, %s, 'Event', %s) ON CONFLICT DO NOTHING",
                                    (ORG_A, pg_graph, _nk_h),
                                )
                                _cur_sn.execute(
                                    "INSERT INTO public.event (org_id, graph_id, node_key, id, event_id, event_status, props) "
                                    "VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb) ON CONFLICT (org_id, graph_id, node_key) DO NOTHING",
                                    (ORG_A, pg_graph, _nk_h, _nk_h, _nk_h, _st_h, json.dumps({"id": _nk_h, "eventId": _nk_h, "snapshotCoordinate": _c_co_h, "status": _st_h, "sourceRevision": _sr_h})),
                                )
                            pg_tx.commit()
                        with pytest.raises(StaleSourceRevisionError, match="compensate_orphan_coord_superseded:9>8"):
                            sdk._fenced_update_event(
                                _orp_h8, fencing_coordinate=_c_co_h, fencing_revision=8,
                                fencing_mode="compensate_orphan", status="retracted",
                            )
                        assert feed._is_event_live(feed._event_props_durable_by_id(_orp_h, coordinate=_c_co_h))
                        assert feed._is_event_live(feed._event_props_durable_by_id(_orp_h8, coordinate=_c_co_h))

                # R13 Code #3 + Test R12 85257 (2 survivors): cross-coord PG & graph-only adopters in each direction independently.
                for _dir_name, _dir_key in (("supersededBy", "supersededBy"), ("supersedesEventId", "supersedesEventId")):
                    for _m_ad in ("pg", "graph_only"):
                        with _r12_ctxlib.ExitStack() as _st_ad:
                            if _m_ad == "graph_only":
                                _st_ad.enter_context(mock.patch.object(rw, "record_dsn", return_value=None))
                                _st_ad.enter_context(mock.patch.object(sdk, "_pg_record_scope", return_value=None))
                            _c_ad_t = f"coord:r13:adt_{_dir_name}_{_m_ad}"
                            _c_ad_x = f"coord:r13:adx_{_dir_name}_{_m_ad}"
                            _tid_ad = f"r13_adt_{_dir_name}_{_m_ad}"
                            _xid_ad = f"r13_adx_{_dir_name}_{_m_ad}"
                            orig_gq(
                                "CREATE (t:Event {id:$tid, eventId:$tid, snapshotCoordinate:$c, sourceRevision:5, status:'live'})",
                                params={"tid": _tid_ad, "c": _c_ad_t},
                            )
                            if _m_ad == "graph_only":
                                orig_gq(
                                    f"CREATE (x:Event {{id:$xid, eventId:$xid, snapshotCoordinate:$cx, sourceRevision:6, status:'live', {_dir_key}:$tid}})",
                                    params={"xid": _xid_ad, "cx": _c_ad_x, "tid": _tid_ad},
                                )
                            else:
                                for _nk_ad in (_tid_ad, _xid_ad):
                                    _cur_sn.execute(
                                        "INSERT INTO public.node_identity (org_id, graph_id, node_label, node_key) "
                                        "VALUES (%s, %s, 'Event', %s) ON CONFLICT DO NOTHING",
                                        (ORG_A, pg_graph, _nk_ad),
                                    )
                                _cur_sn.execute(
                                    "INSERT INTO public.event (org_id, graph_id, node_key, id, event_id, event_status, props) "
                                    "VALUES (%s, %s, %s, %s, %s, 'live', %s::jsonb) ON CONFLICT (org_id, graph_id, node_key) DO NOTHING",
                                    (ORG_A, pg_graph, _tid_ad, _tid_ad, _tid_ad, json.dumps({"id": _tid_ad, "eventId": _tid_ad, "snapshotCoordinate": _c_ad_t, "sourceRevision": 5, "status": "live"})),
                                )
                                _cur_sn.execute(
                                    "INSERT INTO public.event (org_id, graph_id, node_key, id, event_id, event_status, props) "
                                    "VALUES (%s, %s, %s, %s, %s, 'live', %s::jsonb) ON CONFLICT (org_id, graph_id, node_key) DO NOTHING",
                                    (ORG_A, pg_graph, _xid_ad, _xid_ad, _xid_ad, json.dumps({"id": _xid_ad, "eventId": _xid_ad, "snapshotCoordinate": _c_ad_x, "sourceRevision": 6, "status": "live", _dir_key: _tid_ad})),
                                )
                                pg_tx.commit()
                            with pytest.raises(StaleSourceRevisionError, match="compensate_orphan_already_adopted"):
                                sdk._fenced_update_event(
                                    _tid_ad, fencing_coordinate=_c_ad_t, fencing_revision=5,
                                    fencing_mode="compensate_orphan", status="retracted",
                                )
                            assert feed._is_event_live(feed._event_props_durable_by_id(_tid_ad, coordinate=_c_ad_t))

                # R13 Code #4: target coordinate equality on strict_lt & compensate_orphan (Python guard).
                orig_gq(
                    "CREATE (tx:Event {id:'r13_cx_t', eventId:'r13_cx_t', snapshotCoordinate:'coord:r13:X', sourceRevision:5, status:'live'}), "
                    "(hx:Event {id:'r13_cx_h', eventId:'r13_cx_h', snapshotCoordinate:'coord:r13:X', sourceRevision:12, status:'retracted'})"
                )
                with pytest.raises(StaleSourceRevisionError, match="fenced_update_coordinate_mismatch"):
                    sdk._fenced_update_event(
                        "r13_cx_t", fencing_coordinate="coord:r13:Y", fencing_revision=9,
                        fencing_mode="strict_lt", lastVerifiedSourceRevision=9,
                    )
                with pytest.raises(StaleSourceRevisionError, match="compensate_orphan_coordinate_mismatch"):
                    sdk._fenced_update_event(
                        "r13_cx_t", fencing_coordinate="coord:r13:Y", fencing_revision=9,
                        fencing_mode="compensate_orphan", status="retracted",
                    )

                # R13 Code #2/#4 + R12 Test 83987, 83992, 83993, 84019, 85197, 84151 (graph-only races & contract).
                with mock.patch.object(rw, "record_dsn", return_value=None), mock.patch.object(sdk, "_pg_record_scope", return_value=None):
                    # 83987, 83992, 83993: retire_predecessor Cypher races (pred coord, succ coord, succ rev).
                    for _race_kind, _race_cypher in (
                        ("pred_coord", "MATCH (n:Event {id:$tid}) SET n.snapshotCoordinate = 'coord:r13:drifted'"),
                        ("succ_coord", "MATCH (s:Event {id:$sid}) SET s.snapshotCoordinate = 'coord:r13:drifted'"),
                        ("succ_rev", "MATCH (s:Event {id:$sid}) SET s.sourceRevision = 5"),
                    ):
                        _rc = f"coord:r13:rp_race_{_race_kind}"
                        _rt = f"r13_rpr_t_{_race_kind}"
                        _rs = f"r13_rpr_s_{_race_kind}"
                        orig_gq(
                            "CREATE (a:Event {id:$tid, eventId:$tid, snapshotCoordinate:$c, sourceRevision:7, status:'live'}), "
                            "(b:Event {id:$sid, eventId:$sid, snapshotCoordinate:$c, sourceRevision:8, status:'live', supersedesEventId:$tid})",
                            params={"tid": _rt, "sid": _rs, "c": _rc},
                        )
                        _rf = {"done": False}

                        def _hook_rp_race(cypher, *a, _rf_box=_rf, _rcyp=_race_cypher, _tid_v=_rt, _sid_v=_rs, **kw):
                            _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                            if not _rf_box["done"] and "succ_live_cnt" in cypher and isinstance(_pa, dict) and _pa.get("id") == _tid_v:
                                _rf_box["done"] = True
                                orig_gq(_rcyp, params={"tid": _tid_v, "sid": _sid_v})
                            return orig_gq(cypher, *a, **kw)

                        with mock.patch.object(raw_g, "query", side_effect=_hook_rp_race), pytest.raises(StaleSourceRevisionError, match="stale_graph_fenced_update"):
                            sdk._fenced_update_event(
                                _rt, fencing_coordinate=_rc, fencing_revision=8,
                                fencing_mode="retire_predecessor", successor_id=_rs,
                                status="superseded", supersededBy=_rs,
                            )
                        assert _rf["done"] is True
                        assert feed._is_event_live(feed._event_props_by_id(_rt))

                    # Cypher races for Code #2 (newer_cnt), Code #4 (strict_lt/compensate_orphan coord), and Test 84019 (adopted_cnt isolated with equal-rev and cross-coord adopters).
                    for _co_kind, _co_cypher, _co_mode, _co_frev in (
                        ("newer_cnt", "CREATE (x:Event {id:'r13_cn_x', eventId:'r13_cn_x', snapshotCoordinate:$c, sourceRevision:2, status:'retracted'})", "compensate_orphan", 0),
                        ("sl_coord", "MATCH (n:Event {id:$tid}) SET n.snapshotCoordinate = 'coord:r13:drifted'", "strict_lt", 8),
                        ("co_coord", "MATCH (n:Event {id:$tid}) SET n.snapshotCoordinate = 'coord:r13:drifted'", "compensate_orphan", 8),
                        ("adopter_only", "CREATE (ad:Event {id:'r13_ao_c', eventId:'r13_ao_c', snapshotCoordinate:$c, sourceRevision:8, status:'live', supersedesEventId:$tid})", "compensate_orphan", 8),
                        ("adopter_cross_coord", "CREATE (ad:Event {id:'r13_aoc_c', eventId:'r13_aoc_c', snapshotCoordinate:'coord:r13:other_ad', sourceRevision:1, status:'live', supersedesEventId:$tid})", "compensate_orphan", 8),
                    ):
                        _cc = f"coord:r13:cg_{_co_kind}"
                        _ct = f"r13_cgt_{_co_kind}"
                        _cs_rev = 0 if _co_frev == 0 else 7
                        orig_gq(
                            "CREATE (t:Event {id:$tid, eventId:$tid, snapshotCoordinate:$c, status:'live'})",
                            params={"tid": _ct, "c": _cc},
                        )
                        if _cs_rev:
                            orig_gq("MATCH (t:Event {id:$tid}) SET t.sourceRevision = $sr", params={"tid": _ct, "sr": _cs_rev})
                        _cf = {"done": False}
                        _marker = "conflict_cnt" if _co_mode == "strict_lt" else "newer_cnt"

                        def _hook_cg(cypher, *a, _cf_box=_cf, _ccyp=_co_cypher, _mk=_marker, _tid_v=_ct, _cv=_cc, **kw):
                            _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                            if not _cf_box["done"] and _mk in cypher and isinstance(_pa, dict) and _pa.get("id") == _tid_v:
                                _cf_box["done"] = True
                                orig_gq(_ccyp, params={"tid": _tid_v, "c": _cv})
                            return orig_gq(cypher, *a, **kw)

                        with mock.patch.object(raw_g, "query", side_effect=_hook_cg), pytest.raises(StaleSourceRevisionError, match="stale_graph_fenced_update"):
                            sdk._fenced_update_event(
                                _ct, fencing_coordinate=_cc, fencing_revision=_co_frev,
                                fencing_mode=_co_mode, status="retracted",
                            )
                        assert _cf["done"] is True
                        assert feed._is_event_live(feed._event_props_by_id(_ct))

                    # Test R12 85197: clean rev-0 strict_lt succeeds on coord_max == 0, then fails once retired sr=1 sibling exists.
                    _c_85197 = "coord:r13:85197"
                    orig_gq("CREATE (t:Event {id:'r13_85197_t', eventId:'r13_85197_t', snapshotCoordinate:$c, status:'live'})", params={"c": _c_85197})
                    sdk._fenced_update_event(
                        "r13_85197_t", fencing_coordinate=_c_85197, fencing_revision=0,
                        fencing_mode="strict_lt", note="rev0_ok",
                    )
                    assert feed._event_props_by_id("r13_85197_t").get("note") == "rev0_ok"
                    orig_gq("CREATE (h:Event {id:'r13_85197_h', eventId:'r13_85197_h', snapshotCoordinate:$c, sourceRevision:1, status:'retracted'})", params={"c": _c_85197})
                    with pytest.raises(StaleSourceRevisionError, match="stale_fenced_update:0<=1"):
                        sdk._fenced_update_event(
                            "r13_85197_t", fencing_coordinate=_c_85197, fencing_revision=0,
                            fencing_mode="strict_lt", note="rev0_blocked",
                        )
                    assert feed._event_props_by_id("r13_85197_t").get("note") == "rev0_ok"

                    # Test R12 84151: empty reconciliation ID returns "uncertain".
                    assert sdk._reconcile_ambiguous_graph_fenced_create("", allow_same_id_repair=False) == "uncertain"

                # Test R12 82293, 82296, 82340: rev-0 PG pre-apply skip and mid-apply retirement cleanup.
                _r0_pre_calls = {"n": 0}
                _r0_pre_pe_seen = {"n": 0}
                _orig_r0_gq = raw_g.query
                _orig_r0_pe = sdk._pg_event_row_for_cache_apply

                def _pre_retire_pe(eid):
                    if eid == "r13_rev0_pre":
                        _r0_pre_pe_seen["n"] += 1
                        return (True, {"id": "r13_rev0_pre", "eventId": "r13_rev0_pre", "snapshotCoordinate": "coord:r13:r0pre", "status": "retracted"})
                    return _orig_r0_pe(eid)

                def _spy_r0_pre(cypher, *a, **kw):
                    _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                    if ("CREATE (e:Event" in cypher or "MERGE (e:Event" in cypher) and isinstance(_pa, dict) and (_pa.get("eid") == "r13_rev0_pre" or _pa.get("id") == "r13_rev0_pre"):
                        _r0_pre_calls["n"] += 1
                    return _orig_r0_gq(cypher, *a, **kw)

                with (
                    mock.patch.object(sdk, "_pg_event_row_for_cache_apply", side_effect=_pre_retire_pe),
                    mock.patch.object(raw_g, "query", side_effect=_spy_r0_pre),
                ):
                    _pre_r13 = sdk._fenced_create_event(
                        "r13 r0 pre", "measurement", _server_id="r13_rev0_pre", aboutObject=ret_ind,
                        fencing_coordinate="coord:r13:r0pre", fencing_revision=0,
                        snapshotCoordinate="coord:r13:r0pre",
                    )
                # Ensure deferred cache apply pre-read at rev=0 saw retracted PG row and never inserted node into graph.
                assert _r0_pre_pe_seen["n"] >= 1
                assert _r0_pre_calls["n"] == 0
                assert _pre_r13 == {} or not proj_g.ro_query("MATCH (e:Event {id:'r13_rev0_pre'}) RETURN e.id").result_set

                # Mid-apply retirement at fencing_revision=0: pre-read sees live, inner create retires PG row, post-read cleans up.
                _r0_mid_retired = {"done": False}
                _r0_mid_seen = {"n": 0}

                def _mid_retire_pe(eid):
                    _r0_mid_seen["n"] += 1
                    if eid == "r13_rev0_mid" and _r0_mid_retired["done"]:
                        return (True, {"id": "r13_rev0_mid", "eventId": "r13_rev0_mid", "snapshotCoordinate": "coord:r13:r0mid", "status": "retracted"})
                    return _orig_r0_pe(eid)

                def _hook_r0_mid_gq(cypher, *a, **kw):
                    res = _orig_r0_gq(cypher, *a, **kw)
                    _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                    if not _r0_mid_retired["done"] and isinstance(_pa, dict) and (_pa.get("eid") == "r13_rev0_mid" or _pa.get("id") == "r13_rev0_mid") and ("CREATE" in cypher or "MERGE" in cypher):
                        _r0_mid_retired["done"] = True
                    return res

                with (
                    mock.patch.object(sdk, "_pg_event_row_for_cache_apply", side_effect=_mid_retire_pe),
                    mock.patch.object(raw_g, "query", side_effect=_hook_r0_mid_gq),
                ):
                    sdk._fenced_create_event(
                        "r13 r0 mid", "measurement", _server_id="r13_rev0_mid", aboutObject=ret_ind,
                        fencing_coordinate="coord:r13:r0mid", fencing_revision=0,
                        snapshotCoordinate="coord:r13:r0mid",
                    )
                assert _r0_mid_retired["done"] is True
                assert _r0_mid_seen["n"] >= 2
                assert not proj_g.ro_query("MATCH (e:Event {id:'r13_rev0_mid'})-[:aboutObject]->() RETURN e.id").result_set
                _mid_ev_after = proj_g.ro_query("MATCH (e:Event {id:'r13_rev0_mid'}) RETURN properties(e)").result_set
                assert not _mid_ev_after or not feed._is_event_live(dict(_mid_ev_after[0][0]))

                # R13 Code #5: out-of-order EntityMutated replay keeps monotonic revision/timestamp/run & never resurrects terminal.
                _sdk_r13m = _make_journaled_sdk(sdk_factory, tmp_path / "r13_mono_events.jsonl")
                try:
                    _sdk_r13m.create_entity("object", "R13 Mono Ind", objectKind="indicator", slug="r13_mono_ind")
                    _m_ev = _sdk_r13m._create_event(
                        "r13 mono ev", "measurement", _server_id="r13_mono_ev",
                        snapshotCoordinate="coord:r13:mono", sourceRevision=1,
                        snapshotRunId="run_1|sr=1", observedAt="2026-12-20T10:00:00Z", status="live",
                    )
                    assert _m_ev
                    _m_log = _sdk_r13m._get_event_log()
                    _m_log.append({
                        "type": "EntityMutated", "op": "revise", "label": "Event", "id": "r13_mono_ev",
                        "state": {"lastVerifiedSourceRevision": 9, "lastVerifiedObservedAt": "2026-12-20T18:00:00Z", "snapshotRunId": "run_9|sr=9"},
                    })
                    _m_log.append({
                        "type": "EntityMutated", "op": "revise", "label": "Event", "id": "r13_mono_ev",
                        "state": {"lastVerifiedSourceRevision": 8, "lastVerifiedObservedAt": "2026-12-20T16:00:00Z", "snapshotRunId": "run_8|sr=8"},
                    })
                    _m_log.append({
                        "type": "EntityMutated", "op": "restatus", "label": "Event", "id": "r13_mono_ev",
                        "state": {"status": "retracted", "retractedObservedAt": "2026-12-20T19:00:00Z", "retractedByRunId": "run_10|sr=10"},
                    })
                    _m_log.append({
                        "type": "EntityMutated", "op": "revise", "label": "Event", "id": "r13_mono_ev",
                        "state": {"status": "live", "lastVerifiedSourceRevision": 11, "lastVerifiedObservedAt": "2026-12-20T17:00:00Z", "snapshotRunId": "run_11|sr=11"},
                    })
                    _reb_r13m = sdk_factory()
                    try:
                        _reb_r13m._get_proj().rebuild(_m_log, confirm_destructive=True)
                        _mr = dict(_reb_r13m._get_proj().g.ro_query("MATCH (e:Event {id:'r13_mono_ev'}) RETURN properties(e)").result_set[0][0])
                        assert _mr["lastVerifiedSourceRevision"] == 9
                        assert _mr["lastVerifiedObservedAt"] == "2026-12-20T18:00:00Z"
                        assert _mr["snapshotRunId"] == "run_9|sr=9"
                        assert _mr["status"] == "retracted"
                        assert _mr["retractedObservedAt"] == "2026-12-20T19:00:00Z"
                        assert _mr["retractedByRunId"] == "run_10|sr=10"
                    finally:
                        _reb_r13m.close()
                finally:
                    _sdk_r13m.close()

                # R13 Code #6: streaming reader cursor receives tail FencedWriteAborted after EventRecorded rollback + in-memory list branch.
                _s_log = EventLog(tmp_path / "r13_stream.jsonl")
                _s_log.append({"type": "EventRecorded", "event_id": "r13_stream_aborted", "id": "r13_stream_ev", "label": "Event"})
                _s_first = _s_log.read_after(None)
                assert [r.get("event_id") for r in _s_first] == ["r13_stream_aborted"]
                _s_cursor = _s_log.cursor_at_end()
                assert lw._rollback_uncommitted_journal_event(_s_log, "r13_stream_aborted") is True
                _s_after = _s_log.read_after(_s_cursor)
                assert _s_after == [{"type": "FencedWriteAborted", "aborted_event_id": "r13_stream_aborted", "rollback_tail": True}]
                assert all(r.get("event_id") != "r13_stream_aborted" for r in _s_log.read_all())
                _reb_s = sdk_factory()
                try:
                    _reb_s._get_proj().rebuild(_s_log, confirm_destructive=True)
                finally:
                    _reb_s.close()
                _mem_log = types.SimpleNamespace(_events=[{"type": "EventRecorded", "event_id": "mem_1"}])
                assert lw._rollback_uncommitted_journal_event(_mem_log, "mem_1") is True
                assert _mem_log._events == [
                    {"type": "FencedWriteAborted", "aborted_event_id": "mem_1"},
                    {"type": "FencedWriteAborted", "aborted_event_id": "mem_1", "rollback_tail": True},
                ]

                # ── R14: Conflicting store coords, hidden adopters, atomic reconcile, repair coord, replay parity, recovery & mutation killers ──
                # 1) R13 Code P1 #1: conflicting store coordinates (graph=A, PG=B) fail closed on strict_lt, compensate_orphan, retire_predecessor, repair.
                _c14_a = "coord:r14:A"
                _c14_b = "coord:r14:B"
                _id14_cf = "r14_conf_t"
                orig_gq(
                    "CREATE (t:Event {id:$tid, eventId:$tid, snapshotCoordinate:$ca, sourceRevision:5, status:'live', payloadHash:'h14'})",
                    params={"tid": _id14_cf, "ca": _c14_a},
                )
                _cur_sn.execute(
                    "INSERT INTO public.node_identity (org_id, graph_id, node_label, node_key) "
                    "VALUES (%s, %s, 'Event', %s) ON CONFLICT DO NOTHING",
                    (ORG_A, pg_graph, _id14_cf),
                )
                _cur_sn.execute(
                    "INSERT INTO public.event (org_id, graph_id, node_key, id, event_id, event_status, props) "
                    "VALUES (%s, %s, %s, %s, %s, 'live', %s::jsonb) ON CONFLICT (org_id, graph_id, node_key) DO NOTHING",
                    (ORG_A, pg_graph, _id14_cf, _id14_cf, _id14_cf, json.dumps({
                        "id": _id14_cf, "eventId": _id14_cf, "snapshotCoordinate": _c14_b,
                        "sourceRevision": 5, "status": "live", "payloadHash": "h14",
                    })),
                )
                pg_tx.commit()
                with pytest.raises(StaleSourceRevisionError, match="fenced_update_coordinate_mismatch"):
                    sdk._fenced_update_event(
                        _id14_cf, fencing_coordinate=_c14_a, fencing_revision=6,
                        fencing_mode="strict_lt", lastVerifiedSourceRevision=6,
                    )
                with pytest.raises(StaleSourceRevisionError, match="compensate_orphan_coordinate_mismatch"):
                    sdk._fenced_update_event(
                        _id14_cf, fencing_coordinate=_c14_a, fencing_revision=6,
                        fencing_mode="compensate_orphan", status="retracted",
                    )
                with pytest.raises(StaleSourceRevisionError, match="retire_predecessor_coordinate_mismatch"):
                    sdk._fenced_update_event(
                        _id14_cf, fencing_coordinate=_c14_a, fencing_revision=6,
                        fencing_mode="retire_predecessor", successor_id="r14_unused",
                        status="superseded", supersededBy="r14_unused",
                    )
                with pytest.raises(StaleSourceRevisionError, match="fenced_repair_coordinate_mismatch"):
                    sdk._fenced_create_event(
                        "r14 conf repair", "measurement", _server_id=_id14_cf, aboutObject=ret_ind,
                        fencing_coordinate=_c14_a, fencing_revision=6, allow_same_id_repair=True,
                        snapshotCoordinate=_c14_a, payloadHash="h14",
                    )
                _cur_sn.execute(
                    "SELECT event_status, props FROM public.event WHERE org_id=%s AND graph_id=%s AND node_key=%s",
                    (ORG_A, pg_graph, _id14_cf),
                )
                _cf_row = _cur_sn.fetchone()
                _cf_pg_st = _cf_row["event_status"] if isinstance(_cf_row, dict) else _cf_row[0]
                _cf_pg_p = _cf_row["props"] if isinstance(_cf_row, dict) else _cf_row[1]
                _cf_pg_d = json.loads(_cf_pg_p) if isinstance(_cf_pg_p, str) else dict(_cf_pg_p)
                assert _cf_pg_st == "live" and _cf_pg_d["snapshotCoordinate"] == _c14_b and _cf_pg_d["sourceRevision"] == 5

                # 2) R13 Code P1 #2: hidden PG adopter masked by graph row with unrelated value still blocks compensate_orphan.
                for _ha_dir in ("supersedesEventId", "supersededBy"):
                    _ha_c = f"coord:r14:ha_{_ha_dir}"
                    _ha_t = f"r14_ha_t_{_ha_dir}"
                    _ha_a = f"r14_ha_a_{_ha_dir}"
                    orig_gq(
                        f"CREATE (t:Event {{id:$tid, eventId:$tid, snapshotCoordinate:$c, sourceRevision:5, status:'live'}}), "
                        f"(a:Event {{id:$aid, eventId:$aid, snapshotCoordinate:'coord:r14:ha_other', sourceRevision:1, status:'live', {_ha_dir}:'unrelated'}})",
                        params={"tid": _ha_t, "aid": _ha_a, "c": _ha_c},
                    )
                    for _nk_ha in (_ha_t, _ha_a):
                        _cur_sn.execute(
                            "INSERT INTO public.node_identity (org_id, graph_id, node_label, node_key) "
                            "VALUES (%s, %s, 'Event', %s) ON CONFLICT DO NOTHING",
                            (ORG_A, pg_graph, _nk_ha),
                        )
                    _cur_sn.execute(
                        "INSERT INTO public.event (org_id, graph_id, node_key, id, event_id, event_status, props) "
                        "VALUES (%s, %s, %s, %s, %s, 'live', %s::jsonb) ON CONFLICT (org_id, graph_id, node_key) DO NOTHING",
                        (ORG_A, pg_graph, _ha_t, _ha_t, _ha_t, json.dumps({
                            "id": _ha_t, "eventId": _ha_t, "snapshotCoordinate": _ha_c,
                            "sourceRevision": 5, "status": "live",
                        })),
                    )
                    _cur_sn.execute(
                        "INSERT INTO public.event (org_id, graph_id, node_key, id, event_id, event_status, props) "
                        "VALUES (%s, %s, %s, %s, %s, 'live', %s::jsonb) ON CONFLICT (org_id, graph_id, node_key) DO NOTHING",
                        (ORG_A, pg_graph, _ha_a, _ha_a, _ha_a, json.dumps({
                            "id": _ha_a, "eventId": _ha_a, "snapshotCoordinate": "coord:r14:ha_other",
                            "sourceRevision": 1, "status": "live", _ha_dir: _ha_t,
                        })),
                    )
                    pg_tx.commit()
                    with pytest.raises(StaleSourceRevisionError, match="compensate_orphan_already_adopted"):
                        sdk._fenced_update_event(
                            _ha_t, fencing_coordinate=_ha_c, fencing_revision=5,
                            fencing_mode="compensate_orphan", status="retracted",
                        )
                    assert feed._is_event_live(feed._event_props_durable_by_id(_ha_t, coordinate=_ha_c))

                # 3) R13 Code P1 #4: delayed _reconcile_pg_event_to_graph preserves newer rev-11 node.
                orig_gq(
                    "CREATE (e:Event {id:'r14_rec_11', eventId:'r14_rec_11', snapshotCoordinate:'coord:r14:rec', "
                    "sourceRevision:11, lastVerifiedSourceRevision:11, snapshotRunId:'run_11|sr=11', status:'live'})"
                )
                assert sdk._reconcile_pg_event_to_graph(
                    sdk._get_proj(), "r14_rec_11", 1, None,
                    fencing_coordinate="coord:r14:rec", expected_snapshot_run_id="run_1|sr=1",
                ) == (False, {})
                _rec11_a = dict(proj_g.ro_query("MATCH (e:Event {id:'r14_rec_11'}) RETURN properties(e)").result_set[0][0])
                assert _rec11_a["status"] == "live" and _rec11_a["sourceRevision"] == 11
                sdk._reconcile_pg_event_to_graph(
                    sdk._get_proj(), "r14_rec_11", 1,
                    {
                        "id": "r14_rec_11", "eventId": "r14_rec_11", "snapshotCoordinate": "coord:r14:rec",
                        "sourceRevision": 2, "lastVerifiedSourceRevision": 2,
                        "snapshotRunId": "run_2|sr=2", "status": "retracted",
                    },
                    fencing_coordinate="coord:r14:rec",
                )
                _rec11_b = dict(proj_g.ro_query("MATCH (e:Event {id:'r14_rec_11'}) RETURN properties(e)").result_set[0][0])
                assert _rec11_b["status"] == "live" and _rec11_b["sourceRevision"] == 11 and _rec11_b["snapshotRunId"] == "run_11|sr=11"

                # 4) R13 Code P2 #5: same-ID repair cannot move coordinates (Python & graph-only Cypher drift).
                orig_gq(
                    "CREATE (rx:Event {id:'r14_rep_x', eventId:'r14_rep_x', snapshotCoordinate:'coord:r14:repA', "
                    "sourceRevision:1, status:'live', payloadHash:'hrep'})"
                )
                with mock.patch.object(rw, "record_dsn", return_value=None), mock.patch.object(sdk, "_pg_record_scope", return_value=None):
                    with pytest.raises(StaleSourceRevisionError, match="fenced_repair_coordinate_mismatch"):
                        sdk._fenced_create_event(
                            "r14 rep move", "measurement", _server_id="r14_rep_x", aboutObject=ret_ind,
                            fencing_coordinate="coord:r14:repB", fencing_revision=2,
                            allow_same_id_repair=True, snapshotCoordinate="coord:r14:repB", payloadHash="hrep",
                        )
                    _rx_after = dict(proj_g.ro_query("MATCH (e:Event {id:'r14_rep_x'}) RETURN properties(e)").result_set[0][0])
                    assert _rx_after["snapshotCoordinate"] == "coord:r14:repA" and _rx_after["sourceRevision"] == 1

                    # Graph-only Cypher _is_guarded_repair drift: test BOTH _rf_where_e (count(e)) and _rf_where_n (count(n)).
                    orig_gq(
                        "CREATE (rd:Event {id:'r14_rep_drift', eventId:'r14_rep_drift', name:'orig_name_drift', "
                        "subject:'orig_subj_drift', classificationLevel:'restricted', snapshotCoordinate:'coord:r14:repB', "
                        "sourceRevision:1, status:'live', payloadHash:'hrepd'})"
                    )
                    orig_gq("MATCH (e:Event {id:'r14_rep_drift'})-[r:aboutObject]->() DELETE r")
                    _rep_drift = {"done": False, "n_calls": 0}
                    _rx_d_id = "r14_rep_drift"

                    def _hook_rep_drift(cypher, *a, **kw):
                        _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                        if isinstance(_pa, dict) and _pa.get("eid") == _rx_d_id:
                            if "RETURN count(n)" in cypher:
                                _rep_drift["n_calls"] += 1
                            if not _rep_drift["done"] and "$__coord" in cypher and "RETURN count(e)" in cypher:
                                _rep_drift["done"] = True
                                orig_gq("MATCH (e:Event {id:$eid}) SET e.snapshotCoordinate = 'coord:r14:repA'", params={"eid": _rx_d_id})
                        return orig_gq(cypher, *a, **kw)

                    with mock.patch.object(raw_g, "query", side_effect=_hook_rep_drift), pytest.raises(StaleSourceRevisionError, match="stale_graph_fenced_repair"):
                        sdk._fenced_create_event(
                            "r14 rep drift", "measurement", _server_id=_rx_d_id, aboutObject=ret_ind,
                            subject="mutated_subj_drift", classificationLevel="public",
                            fencing_coordinate="coord:r14:repB", fencing_revision=2,
                            allow_same_id_repair=True, snapshotCoordinate="coord:r14:repB", sourceRevision=2, payloadHash="hrepd",
                        )
                    assert _rep_drift["done"] is True
                    assert _rep_drift["n_calls"] == 0
                    _rxd_after = dict(proj_g.ro_query("MATCH (e:Event {id:'r14_rep_drift'}) RETURN properties(e)").result_set[0][0])
                    assert _rxd_after["snapshotCoordinate"] == "coord:r14:repA" and _rxd_after["sourceRevision"] == 1
                    assert _rxd_after["name"] == "orig_name_drift"
                    assert _rxd_after["subject"] == "orig_subj_drift"
                    assert _rxd_after["classificationLevel"] == "restricted"
                    assert proj_g.ro_query("MATCH (e:Event {id:'r14_rep_drift'})-[:aboutObject]->() RETURN count(*)").result_set[0][0] == 0

                    orig_gq(
                        "CREATE (rd2:Event {id:'r14_rep_drift2', eventId:'r14_rep_drift2', snapshotCoordinate:'coord:r14:repB', "
                        "sourceRevision:1, status:'live', payloadHash:'hrepd2'})"
                    )
                    orig_gq("MATCH (e:Event {id:'r14_rep_drift2'})-[r:aboutObject]->() DELETE r")
                    _rep_drift2 = {"done": False}
                    _rx_d2_id = "r14_rep_drift2"

                    def _hook_rep_drift2(cypher, *a, **kw):
                        _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                        if (
                            not _rep_drift2["done"]
                            and "$__coord" in cypher
                            and "RETURN count(e)" in cypher
                            and isinstance(_pa, dict)
                            and _pa.get("eid") == _rx_d2_id
                        ):
                            _rep_drift2["done"] = True
                            orig_gq("MATCH (e:Event {id:$eid}) SET e.snapshotCoordinate = 'coord:r14:repA'", params={"eid": _rx_d2_id})
                        return orig_gq(cypher, *a, **kw)

                    with mock.patch.object(raw_g, "query", side_effect=_hook_rep_drift2), pytest.raises(StaleSourceRevisionError, match="stale_graph_fenced_repair"):
                        sdk._fenced_create_event(
                            "r14 rep drift 2", "measurement", _server_id=_rx_d2_id, aboutObject=ret_ind,
                            fencing_coordinate="coord:r14:repB", fencing_revision=2,
                            allow_same_id_repair=True, snapshotCoordinate="coord:r14:repB", sourceRevision=2,
                            payloadHash="hrepd2", note="moved_extra",
                        )
                    assert _rep_drift2["done"] is True
                    _rxd2_after = dict(proj_g.ro_query("MATCH (e:Event {id:'r14_rep_drift2'}) RETURN properties(e)").result_set[0][0])
                    assert _rxd2_after["snapshotCoordinate"] == "coord:r14:repA" and _rxd2_after.get("note") is None
                    assert proj_g.ro_query("MATCH (e:Event {id:'r14_rep_drift2'})-[:aboutObject]->() RETURN count(*)").result_set[0][0] == 0

                # 5) R13 Test survivors: analytic_base.py:2567 (non-live successor), 2573 (pred coord fallback), 2576 (pred coord mismatch).
                orig_gq(
                    "CREATE (p1:Event {id:'r14_rp_p1', eventId:'r14_rp_p1', snapshotCoordinate:'coord:r14:rpn', sourceRevision:1, status:'live'}), "
                    "(s1:Event {id:'r14_rp_s1', eventId:'r14_rp_s1', snapshotCoordinate:'coord:r14:rpn', sourceRevision:2, status:'retracted'})"
                )
                with pytest.raises(StaleSourceRevisionError, match="retire_predecessor_missing_successor"):
                    feed._retire_predecessor_reading("r14_rp_p1", "r14_rp_s1")
                assert feed._is_event_live(feed._event_props_by_id("r14_rp_p1"))

                orig_gq(
                    "CREATE (p2:Event {id:'r14_rp_p2', eventId:'r14_rp_p2', snapshotCoordinate:'coord:r14:fb', sourceRevision:1, status:'live'}), "
                    "(s2:Event {id:'r14_rp_s2', eventId:'r14_rp_s2', snapshotCoordinate:'', sourceRevision:2, status:'live'})"
                )
                with mock.patch.object(feed, "_fenced_update_event") as _fu_fb:
                    feed._retire_predecessor_reading("r14_rp_p2", "r14_rp_s2")
                _fu_fb.assert_called_once()
                assert _fu_fb.call_args.kwargs["coordinate"] == "coord:r14:fb"

                orig_gq(
                    "CREATE (p3:Event {id:'r14_rp_p3', eventId:'r14_rp_p3', snapshotCoordinate:'coord:r14:mB', sourceRevision:1, status:'live'}), "
                    "(s3:Event {id:'r14_rp_s3', eventId:'r14_rp_s3', snapshotCoordinate:'coord:r14:mA', sourceRevision:2, status:'live'})"
                )
                with mock.patch.object(feed, "_fenced_update_event") as _fu_mm, pytest.raises(StaleSourceRevisionError, match="retire_predecessor_coordinate_mismatch"):
                    feed._retire_predecessor_reading("r14_rp_p3", "r14_rp_s3")
                assert _fu_mm.call_count == 0

                # 6) R13 Test survivors: sdk.py:83943 (pre-read coord reject, 0 write queries) & sdk.py:84039 (_enforce_coord=False Cypher coord guard).
                orig_gq(
                    "CREATE (e:Event {id:'r14_ex_c', eventId:'r14_ex_c', snapshotCoordinate:'coord:r14:exA', sourceRevision:2, status:'live'})"
                )
                with mock.patch.object(raw_g, "query", side_effect=orig_gq) as _spy_ex:
                    _ex_status, _ = sdk._exec_fenced_event_graph_update(
                        sdk._get_proj(), "Event", "id", "r14_ex_c", {"note": "bad"}, ["note"],
                        {"fencing_coordinate": "coord:r14:exB", "fencing_mode": "strict_lt", "fencing_revision": 9, "enforce_coord_guards": False},
                    )
                assert _ex_status == "rejected" and _spy_ex.call_count == 0

                _ec_drift = {"done": False}

                def _hook_ec_drift(cypher, *a, **kw):
                    _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                    if not _ec_drift["done"] and "$__coord" in cypher and isinstance(_pa, dict) and _pa.get("id") == "r14_ex_c":
                        _ec_drift["done"] = True
                        orig_gq("MATCH (e:Event {id:'r14_ex_c'}) SET e.snapshotCoordinate = 'coord:r14:exDrifted'")
                    return orig_gq(cypher, *a, **kw)

                with mock.patch.object(raw_g, "query", side_effect=_hook_ec_drift):
                    _ec_status, _ = sdk._exec_fenced_event_graph_update(
                        sdk._get_proj(), "Event", "id", "r14_ex_c", {"note": "bad_drift"}, ["note"],
                        {"fencing_coordinate": "coord:r14:exA", "fencing_mode": "strict_lt", "fencing_revision": 9, "enforce_coord_guards": False},
                    )
                assert _ec_drift["done"] is True and _ec_status == "missed"
                _exc_after = dict(proj_g.ro_query("MATCH (e:Event {id:'r14_ex_c'}) RETURN properties(e)").result_set[0][0])
                assert _exc_after.get("note") is None and _exc_after["snapshotCoordinate"] == "coord:r14:exDrifted"

                # 7) R13 Code P1 #3 + Test P1 + survivors 28473/28479/28480 + PG/graph replay parity.
                _r14_records = [
                    {
                        "type": "EventRecorded", "id": "r14_par_ev", "eventId": "r14_par_ev",
                        "eventKind": "measurement", "snapshotCoordinate": "coord:r14:par",
                        "sourceRevision": 1, "snapshotRunId": "run_1|sr=1",
                        "observedAt": "2026-12-20T10:00:00Z", "status": "live", "note": "v1",
                    },
                    {
                        "type": "EntityMutated", "op": "revise", "label": "Event", "id": "r14_par_ev",
                        "state": {
                            "sourceRevision": 9, "lastVerifiedSourceRevision": 9,
                            "snapshotRunId": "run_9|sr=9", "observedAt": "2026-12-20T18:00:00Z",
                            "lastVerifiedObservedAt": "2026-12-20T18:00:00Z", "note": "fresh_v9",
                        },
                    },
                    # Isolated stale-state filtering (28480): lower lastVerifiedSourceRevision with extra note.
                    {
                        "type": "EntityMutated", "op": "revise", "label": "Event", "id": "r14_par_ev",
                        "state": {"lastVerifiedSourceRevision": 8, "note": "stale_v8"},
                    },
                    # Stale rev-2 retraction must NOT retire rev-9 live reading.
                    {
                        "type": "EntityMutated", "op": "restatus", "label": "Event", "id": "r14_par_ev",
                        "state": {"status": "retracted", "retractedByRunId": "run_2|sr=2", "note": "stale_ret"},
                    },
                    # Null revision patch must NOT clear positive revisions.
                    {
                        "type": "EntityMutated", "op": "revise", "label": "Event", "id": "r14_par_ev",
                        "state": {"sourceRevision": None, "lastVerifiedSourceRevision": None},
                    },
                    # Isolated run-ID filtering (28479): higher in_eff (10 > 9) with lower snapshotRunId (run_7|sr=7).
                    {
                        "type": "EntityMutated", "op": "revise", "label": "Event", "id": "r14_par_ev",
                        "state": {"lastVerifiedSourceRevision": 10, "snapshotRunId": "run_7|sr=7"},
                    },
                    # Isolated rev filtering (28473): terminal in_eff=10 >= 9 with lower sourceRevision=3 and lastVerifiedSourceRevision=4.
                    {
                        "type": "EntityMutated", "op": "restatus", "label": "Event", "id": "r14_par_ev",
                        "state": {
                            "status": "retracted", "retractedByRunId": "run_10|sr=10",
                            "retractedObservedAt": "2026-12-20T19:00:00Z",
                            "sourceRevision": 3, "lastVerifiedSourceRevision": 4,
                        },
                    },
                    # Isolated retractedByRunId filtering (28479): higher in_eff=11 with lower retractedByRunId=run_8|sr=8.
                    {
                        "type": "EntityMutated", "op": "restatus", "label": "Event", "id": "r14_par_ev",
                        "state": {"status": "retracted", "lastVerifiedSourceRevision": 11, "retractedByRunId": "run_8|sr=8"},
                    },
                    # Late rev-1 EventRecorded must NOT resurrect or regress.
                    {
                        "type": "EventRecorded", "id": "r14_par_ev", "eventId": "r14_par_ev",
                        "eventKind": "measurement", "snapshotCoordinate": "coord:r14:par",
                        "sourceRevision": 1, "snapshotRunId": "run_1|sr=1",
                        "observedAt": "2026-12-20T09:00:00Z", "status": "live", "note": "late_create",
                    },
                    # Status-only restatus (no rev/ts/run keys) must NOT resurrect terminal analytic event!
                    {
                        "type": "EntityMutated", "op": "restatus", "label": "Event", "id": "r14_par_ev",
                        "state": {"status": "live"},
                    },
                    # Also test rev-0 analytic event status-only replay non-resurrection.
                    {
                        "type": "EventRecorded", "id": "r14_r0_ev", "eventId": "r14_r0_ev",
                        "eventKind": "measurement", "snapshotCoordinate": "coord:r14:r0",
                        "status": "live",
                    },
                    {
                        "type": "EntityMutated", "op": "restatus", "label": "Event", "id": "r14_r0_ev",
                        "state": {"status": "retracted"},
                    },
                    {
                        "type": "EntityMutated", "op": "restatus", "label": "Event", "id": "r14_r0_ev",
                        "state": {"status": "live"},
                    },
                    # Unmasked stale rev-2 retraction on live rev-9 event (both graph and PG stay live).
                    {
                        "type": "EventRecorded", "id": "r14_stale_ret_ev", "eventId": "r14_stale_ret_ev",
                        "eventKind": "measurement", "snapshotCoordinate": "coord:r14:sret",
                        "sourceRevision": 9, "snapshotRunId": "run_9|sr=9", "status": "live",
                    },
                    {
                        "type": "EntityMutated", "op": "restatus", "label": "Event", "id": "r14_stale_ret_ev",
                        "state": {"status": "retracted", "retractedByRunId": "run_2|sr=2"},
                    },
                    # Unmasked lastVerifiedSourceRevision filter (kills projection/__init__.py:28473).
                    {
                        "type": "EventRecorded", "id": "r14_lvsr_ev", "eventId": "r14_lvsr_ev",
                        "eventKind": "measurement", "snapshotCoordinate": "coord:r14:lvsr",
                        "sourceRevision": 1, "lastVerifiedSourceRevision": 9, "status": "live",
                    },
                    {
                        "type": "EntityMutated", "op": "restatus", "label": "Event", "id": "r14_lvsr_ev",
                        "state": {"status": "retracted", "retractedByRunId": "run_10|sr=10", "lastVerifiedSourceRevision": 4},
                    },
                ]
                _par_log = EventLog(tmp_path / "r14_parity.jsonl")
                for _rec in _r14_records:
                    _par_log.append(_rec)
                _reb_r14 = sdk_factory()
                try:
                    _reb_r14._get_proj().rebuild(_par_log, confirm_destructive=True)
                    _g_par = dict(_reb_r14._get_proj().g.ro_query("MATCH (e:Event {id:'r14_par_ev'}) RETURN properties(e)").result_set[0][0])
                    _g_r0 = dict(_reb_r14._get_proj().g.ro_query("MATCH (e:Event {id:'r14_r0_ev'}) RETURN properties(e)").result_set[0][0])
                    _g_sret = dict(_reb_r14._get_proj().g.ro_query("MATCH (e:Event {id:'r14_stale_ret_ev'}) RETURN properties(e)").result_set[0][0])
                    _g_lvsr = dict(_reb_r14._get_proj().g.ro_query("MATCH (e:Event {id:'r14_lvsr_ev'}) RETURN properties(e)").result_set[0][0])
                finally:
                    _reb_r14.close()
                for _stmt in rp.replay_plan(_r14_records, org_id=ORG_A, graph_id=pg_graph):
                    _cur_sn.execute(_stmt.sql, _stmt.params)
                pg_tx.commit()
                _cur_sn.execute(
                    "SELECT id, event_id, event_status, props FROM public.event WHERE org_id=%s AND graph_id=%s AND node_key=%s",
                    (ORG_A, pg_graph, "r14_par_ev"),
                )
                _pg_par = sdk._parse_pg_event_row(_cur_sn.fetchone())
                _cur_sn.execute(
                    "SELECT id, event_id, event_status, props FROM public.event WHERE org_id=%s AND graph_id=%s AND node_key=%s",
                    (ORG_A, pg_graph, "r14_r0_ev"),
                )
                _pg_r0 = sdk._parse_pg_event_row(_cur_sn.fetchone())
                _cur_sn.execute(
                    "SELECT id, event_id, event_status, props FROM public.event WHERE org_id=%s AND graph_id=%s AND node_key=%s",
                    (ORG_A, pg_graph, "r14_stale_ret_ev"),
                )
                _pg_sret = sdk._parse_pg_event_row(_cur_sn.fetchone())
                _cur_sn.execute(
                    "SELECT id, event_id, event_status, props FROM public.event WHERE org_id=%s AND graph_id=%s AND node_key=%s",
                    (ORG_A, pg_graph, "r14_lvsr_ev"),
                )
                _pg_lvsr = sdk._parse_pg_event_row(_cur_sn.fetchone())
                for _chk_ev in (_g_par, _pg_par):
                    assert _chk_ev["status"] == "retracted"
                    assert _chk_ev["sourceRevision"] == 9
                    assert _chk_ev["lastVerifiedSourceRevision"] == 11
                    assert _chk_ev["snapshotRunId"] == "run_9|sr=9"
                    assert _chk_ev["retractedByRunId"] == "run_10|sr=10"
                    assert _chk_ev["observedAt"] == "2026-12-20T18:00:00Z"
                    assert _chk_ev["lastVerifiedObservedAt"] == "2026-12-20T18:00:00Z"
                    assert _chk_ev["retractedObservedAt"] == "2026-12-20T19:00:00Z"
                    assert _chk_ev["note"] == "fresh_v9"
                assert _g_r0["status"] == "retracted" and _pg_r0["status"] == "retracted"
                assert _g_sret["status"] == "live" and _pg_sret["status"] == "live"
                assert _g_lvsr["status"] == "retracted" and _pg_lvsr["status"] == "retracted"
                assert _g_lvsr["lastVerifiedSourceRevision"] == 9 and _pg_lvsr["lastVerifiedSourceRevision"] == 9

                # 8) R13 Code P2 #6 + Test log.py:1808: normal cache preservation + interrupted tail/in-place recovery.
                _r14_rb_path = tmp_path / "r14_rb.jsonl"
                _r14_log = EventLog(_r14_rb_path)
                assert _r14_log.append({"type": "EventRecorded", "event_id": "r14_rb_ok", "id": "r14_rb_ev", "label": "Event"}) == 1
                _rb_cur = _r14_log.cursor_at_end()
                assert lw._rollback_uncommitted_journal_event(_r14_log, "r14_rb_ok") is True
                assert _r14_log._position_memo is not None
                assert _r14_log._position_memo[1] == _r14_rb_path.stat().st_size and _r14_log._position_memo[3] == 2
                assert _r14_log.read_after(_rb_cur) == [{"type": "FencedWriteAborted", "aborted_event_id": "r14_rb_ok", "rollback_tail": True}]
                assert lw._rollback_uncommitted_journal_event(_r14_log, "r14_rb_ok") is False
                assert _r14_log.append({"type": "IngestStarted", "event_id": "r14_rb_next"}) == 3

                # Fault on tail append leaves original intact; retry completes cleanly with single tail tombstone.
                import io as _io_r14
                _r14_fail_path = tmp_path / "r14_rb_fail.jsonl"
                _r14_flog = EventLog(_r14_fail_path)
                assert _r14_flog.append({"type": "EventRecorded", "event_id": "r14_f1", "id": "r14_f1_ev", "label": "Event"}) == 1
                _f1_cur = _r14_flog.cursor_at_end()
                _real_fileio = _io_r14.FileIO

                def _fail_ab(p, mode="r", *a, **kw):
                    if str(p) == str(_r14_fail_path) and mode == "ab":
                        raise OSError("injected tail append failure")
                    return _real_fileio(p, mode, *a, **kw)

                with mock.patch.object(_io_r14, "FileIO", side_effect=_fail_ab), pytest.raises(OSError, match="injected tail append failure"):
                    lw._rollback_uncommitted_journal_event(_r14_flog, "r14_f1")
                assert any(r.get("event_id") == "r14_f1" for r in _r14_flog.read_all())
                assert lw._rollback_uncommitted_journal_event(_r14_flog, "r14_f1") is True
                assert _r14_flog.read_after(_f1_cur) == [{"type": "FencedWriteAborted", "aborted_event_id": "r14_f1", "rollback_tail": True}]
                assert all(r.get("event_id") != "r14_f1" for r in _r14_flog.read_all())
                assert lw._rollback_uncommitted_journal_event(_r14_flog, "r14_f1") is False

                # Pre-neutralized partial file (single in-place FencedWriteAborted, missing tail): EventLog & live_write recover tail idempotently.
                for _rec_mode in ("eventlog", "fallback"):
                    _p_part = tmp_path / f"r14_partial_{_rec_mode}.jsonl"
                    _p_part.write_text('{"type":"FencedWriteAborted","aborted_event_id":"r14_part"}\n', encoding="utf-8")
                    _plog = EventLog(_p_part) if _rec_mode == "eventlog" else types.SimpleNamespace(path=_p_part)
                    _pcur = _plog.cursor_at_end() if _rec_mode == "eventlog" else None
                    assert lw._rollback_uncommitted_journal_event(_plog, "r14_part") is True
                    if _rec_mode == "eventlog":
                        assert _plog.read_after(_pcur) == [{"type": "FencedWriteAborted", "aborted_event_id": "r14_part", "rollback_tail": True}]
                        assert _plog._position_memo is not None
                    else:
                        assert _p_part.read_text(encoding="utf-8").count('"aborted_event_id":"r14_part"') == 2
                    assert lw._rollback_uncommitted_journal_event(_plog, "r14_part") is False

                _mem_r14 = types.SimpleNamespace(_events=[{"type": "FencedWriteAborted", "aborted_event_id": "m_part"}])
                assert lw._rollback_uncommitted_journal_event(_mem_r14, "m_part") is True
                assert len(_mem_r14._events) == 2
                assert lw._rollback_uncommitted_journal_event(_mem_r14, "m_part") is False

                # ── R15: psycopg2 binding, abort replay recovery, provenance gate, ISO parity, atomic reconcile, event_status guard, repair coord & mutation killers ──
                import re as _re_r15

                import psycopg2.extensions as _pg_ext

                from tortoise.log import read_for_replay as _read_for_replay_r15

                # 1) R14 Code P0 #1: zero unescaped `%` and valid psycopg2 parameter binding + PGlite execution.
                _r15_bind_recs = [
                    {
                        "type": "EventRecorded", "id": "r15_bind_ev", "eventId": "r15_bind_ev",
                        "eventKind": "measurement", "snapshotCoordinate": "coord:r15:bind",
                        "sourceRevision": 1, "snapshotRunId": "rb|sr=1",
                        "observedAt": "2026-12-20T18:00:00Z", "status": "live", "eventStatus": "pending",
                    },
                    {
                        "type": "EventRecorded", "id": "r15_mtg_ev", "eventId": "r15_mtg_ev",
                        "eventKind": "meeting", "name": "Ordinary Sync", "eventStatus": "indexed",
                    },
                    {
                        "type": "EntityMutated", "op": "revise", "label": "Event", "id": "r15_bind_ev",
                        "state": {"lastVerifiedSourceRevision": 2, "eventStatus": "indexed", "note": "v2"},
                    },
                    {
                        "type": "EntityMutated", "op": "restatus", "label": "Event", "id": "r15_bind_ev",
                        "state": {"eventStatus": "pending"},
                    },
                ]
                _r15_bind_stmts = rp.replay_plan(_r15_bind_recs, org_id=ORG_A, graph_id=pg_graph)
                for _st in _r15_bind_stmts:
                    assert _re_r15.findall(r"%(?!%|s\b)", _st.sql) == [], f"stray % in {_st.sql[:200]}"
                    assert _st.sql.replace("%%", "").count("%s") == len(_st.params)
                    _quoted = tuple(
                        _pg_ext.adapt(_pv).getquoted().decode("utf-8")
                        for _pv in _st.params
                    )
                    _rendered_sql = _st.sql % _quoted
                    assert _rendered_sql
                    _cur_sn.execute(_st.sql, _st.params)
                pg_tx.commit()

                # 2) R14 Code P1 #2 + P2 #8 + Test P1 (log.py:1794, live_write.py:283,318):
                # Interrupted rollback after tail sync never resurrects on read/replay/rebuild; retries dedupe; short records are idempotent.
                _r15_int_path = tmp_path / "r15_int_abort.jsonl"
                _r15_int_log = EventLog(_r15_int_path)
                _r15_int_log.append({
                    "type": "EventRecorded", "event_id": "r15_int_1", "id": "r15_int_ev",
                    "eventId": "r15_int_ev", "eventKind": "measurement", "name": "ghost",
                })
                _r15_int_log.append({
                    "type": "FencedWriteAborted", "aborted_event_id": "r15_int_1", "rollback_tail": True,
                })
                assert all(r.get("event_id") != "r15_int_1" for r in _r15_int_log.read_all())
                assert all(r.get("event_id") != "r15_int_1" for r in _read_for_replay_r15(_r15_int_log))
                _r15_int_plan = rp.replay_plan(
                    [
                        {"type": "EventRecorded", "event_id": "r15_int_1", "id": "r15_int_ev", "eventId": "r15_int_ev", "eventKind": "measurement"},
                        {"type": "FencedWriteAborted", "aborted_event_id": "r15_int_1", "rollback_tail": True},
                    ],
                    org_id=ORG_A, graph_id=pg_graph,
                )
                assert all("INSERT INTO public.event" not in _s.sql for _s in _r15_int_plan)
                _reb_r15i = sdk_factory()
                try:
                    _reb_r15i._get_proj().rebuild(_r15_int_log, confirm_destructive=True)
                    assert _reb_r15i._get_proj().g.ro_query("MATCH (e:Event {id:'r15_int_ev'}) RETURN count(e)").result_set[0][0] == 0
                finally:
                    _reb_r15i.close()

                # Direct interrupted-rollback retry deduplication across all 3 implementations (kills log.py:1794, live_write.py:283,318).
                for _dd_mode in ("eventlog", "fallback"):
                    _dd_path = tmp_path / f"r15_dedupe_{_dd_mode}.jsonl"
                    _dd_orig = {"type": "EventRecorded", "event_id": "r15_dd_1", "id": "r15_dd_ev", "label": "Event"}
                    _dd_tail = {"type": "FencedWriteAborted", "aborted_event_id": "r15_dd_1", "rollback_tail": True}
                    _dd_path.write_text(
                        json.dumps(_dd_orig, separators=(",", ":")) + "\n"
                        + json.dumps(_dd_tail, separators=(",", ":")) + "\n",
                        encoding="utf-8",
                    )
                    _dd_log = EventLog(_dd_path) if _dd_mode == "eventlog" else types.SimpleNamespace(path=_dd_path)
                    assert lw._rollback_uncommitted_journal_event(_dd_log, "r15_dd_1") is True
                    _dd_lines = [ln for ln in _dd_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
                    assert len(_dd_lines) == 2
                    assert all(json.loads(ln).get("event_id") != "r15_dd_1" for ln in _dd_lines)
                    assert lw._rollback_uncommitted_journal_event(_dd_log, "r15_dd_1") is False
                    assert len([ln for ln in _dd_path.read_text(encoding="utf-8").splitlines() if ln.strip()]) == 2

                _dd_mem = types.SimpleNamespace(_events=[
                    {"type": "EventRecorded", "event_id": "r15_dm_1", "id": "r15_dm_ev"},
                    {"type": "FencedWriteAborted", "aborted_event_id": "r15_dm_1", "rollback_tail": True},
                ])
                assert lw._rollback_uncommitted_journal_event(_dd_mem, "r15_dm_1") is True
                assert len(_dd_mem._events) == 2
                assert lw._rollback_uncommitted_journal_event(_dd_mem, "r15_dm_1") is False

                # Short-record rollback idempotency (body_budget < full aborted_event_id marker, >= 29 bytes minimal tombstone).
                _short_eid = "r15_short_abcdefghij"
                _short_line = json.dumps({"type": "EventRecorded", "event_id": _short_eid}, separators=(",", ":"))
                assert 29 <= len(_short_line) < len(json.dumps({"type": "FencedWriteAborted", "aborted_event_id": _short_eid}, separators=(",", ":")))
                for _sh_mode in ("eventlog", "fallback"):
                    _sh_path = tmp_path / f"r15_short_{_sh_mode}.jsonl"
                    _sh_path.write_text(_short_line + "\n", encoding="utf-8")
                    _sh_log = EventLog(_sh_path) if _sh_mode == "eventlog" else types.SimpleNamespace(path=_sh_path)
                    assert lw._rollback_uncommitted_journal_event(_sh_log, _short_eid) is True
                    assert lw._rollback_uncommitted_journal_event(_sh_log, _short_eid) is False
                    assert lw._rollback_uncommitted_journal_event(_sh_log, _short_eid) is False
                    _sh_lines = [ln for ln in _sh_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
                    assert len(_sh_lines) == 2

                # 3) R14 Code P1 #3: stale and resurrecting EventRecorded emit zero dependent Source->Event relations.
                _s9_url = "https://example.com/r15_s9"
                _s1_url = "https://example.com/r15_s1"
                _s10_url = "https://example.com/r15_s10"
                _r15_prov_recs = [
                    {"type": "SourceCreated", "id": "r15_src_9", "url": _s9_url, "sourceKind": "connector"},
                    {"type": "SourceCreated", "id": "r15_src_1", "url": _s1_url, "sourceKind": "connector"},
                    {"type": "SourceCreated", "id": "r15_src_10", "url": _s10_url, "sourceKind": "connector"},
                    {
                        "type": "EventRecorded", "id": "r15_prov_ev", "eventId": "r15_prov_ev",
                        "eventKind": "measurement", "snapshotCoordinate": "coord:r15:prov",
                        "sourceRevision": 9, "snapshotRunId": "rp|sr=9", "status": "live",
                        "sourceUrl": _s9_url,
                    },
                    {
                        "type": "EventRecorded", "id": "r15_prov_ev", "eventId": "r15_prov_ev",
                        "eventKind": "measurement", "snapshotCoordinate": "coord:r15:prov",
                        "sourceRevision": 1, "snapshotRunId": "rp|sr=1", "status": "live",
                        "sourceUrl": _s1_url,
                    },
                    {
                        "type": "EntityMutated", "op": "restatus", "label": "Event", "id": "r15_prov_ev",
                        "state": {"status": "retracted", "retractedByRunId": "rp|sr=9"},
                    },
                    {
                        "type": "EventRecorded", "id": "r15_prov_ev", "eventId": "r15_prov_ev",
                        "eventKind": "measurement", "snapshotCoordinate": "coord:r15:prov",
                        "sourceRevision": 10, "snapshotRunId": "rp|sr=10", "status": "live",
                        "sourceUrl": _s10_url,
                    },
                ]
                _r15_prov_log = EventLog(tmp_path / "r15_prov.jsonl")
                for _pr in _r15_prov_recs:
                    _r15_prov_log.append(_pr)
                _reb_r15p = sdk_factory()
                try:
                    _reb_r15p._get_proj().rebuild(_r15_prov_log, confirm_destructive=True)
                    _g_prov_srcs = sorted(
                        r[0] for r in _reb_r15p._get_proj().g.ro_query(
                            "MATCH (s:Source)-[:references]->(e:Event {id:'r15_prov_ev'}) RETURN s.url"
                        ).result_set
                    )
                    assert _g_prov_srcs == [_s9_url]
                finally:
                    _reb_r15p.close()
                _cur_sn.execute(
                    "SELECT coalesce(max(seq), 0) + 1 FROM public.journal_event WHERE org_id=%s AND graph_id=%s",
                    (ORG_A, pg_graph),
                )
                _prov_seq_row = _cur_sn.fetchone()
                _prov_start_seq = int(next(iter(_prov_seq_row.values())) if isinstance(_prov_seq_row, dict) else _prov_seq_row[0])
                for _st in rp.replay_plan(_r15_prov_recs, org_id=ORG_A, graph_id=pg_graph, start_seq=_prov_start_seq):
                    _cur_sn.execute(_st.sql, _st.params)
                pg_tx.commit()
                _cur_sn.execute(
                    "SELECT node_key FROM public.source WHERE org_id=%s AND graph_id=%s AND node_key IN ('r15_src_9', 'r15_src_1', 'r15_src_10')",
                    (ORG_A, pg_graph),
                )
                _pg_prov_seeded = sorted((r["node_key"] if isinstance(r, dict) else r[0]) for r in _cur_sn.fetchall())
                assert _pg_prov_seeded == ["r15_src_1", "r15_src_10", "r15_src_9"]
                _cur_sn.execute(
                    "SELECT src_key FROM public.relation WHERE org_id=%s AND graph_id=%s "
                    "AND rel_type='references' AND src_label='Source' AND tgt_label='Event' AND tgt_key='r15_prov_ev'",
                    (ORG_A, pg_graph),
                )
                _pg_prov_keys = sorted((r["src_key"] if isinstance(r, dict) else r[0]) for r in _cur_sn.fetchall())
                assert _pg_prov_keys == ["r15_src_9"]

                # 4) R14 Code P1 #4: PG/graph timestamp grammar, truncation, and extreme offset parity.
                _r15_ts_recs = [
                    {"type": "EventRecorded", "id": "r15_ts_nosec", "eventId": "r15_ts_nosec", "eventKind": "measurement", "snapshotCoordinate": "coord:r15:ts1", "sourceRevision": 1, "observedAt": "2026-12-20T18:00Z", "status": "live"},
                    {"type": "EntityMutated", "op": "revise", "label": "Event", "id": "r15_ts_nosec", "state": {"sourceRevision": 2, "observedAt": "2026-12-20T09:00:00Z"}},
                    {"type": "EventRecorded", "id": "r15_ts_tadv", "eventId": "r15_ts_tadv", "eventKind": "measurement", "snapshotCoordinate": "coord:r15:ts2", "sourceRevision": 1, "observedAt": "2026-12-20T18:00:00.1234569Z", "status": "live"},
                    {"type": "EntityMutated", "op": "revise", "label": "Event", "id": "r15_ts_tadv", "state": {"sourceRevision": 2, "observedAt": "2026-12-20T18:00:00.123457Z"}},
                    {"type": "EventRecorded", "id": "r15_ts_tkeep", "eventId": "r15_ts_tkeep", "eventKind": "measurement", "snapshotCoordinate": "coord:r15:ts3", "sourceRevision": 1, "observedAt": "2026-12-20T18:00:00.1234569Z", "status": "live"},
                    {"type": "EntityMutated", "op": "revise", "label": "Event", "id": "r15_ts_tkeep", "state": {"sourceRevision": 2, "observedAt": "2026-12-20T18:00:00.1234561Z"}},
                    {"type": "EventRecorded", "id": "r15_ts_oadv", "eventId": "r15_ts_oadv", "eventKind": "measurement", "snapshotCoordinate": "coord:r15:ts4", "sourceRevision": 1, "observedAt": "2026-12-20T20:00:00+16:00", "status": "live"},
                    {"type": "EntityMutated", "op": "revise", "label": "Event", "id": "r15_ts_oadv", "state": {"sourceRevision": 2, "observedAt": "2026-12-20T05:00:00Z"}},
                    {"type": "EventRecorded", "id": "r15_ts_okeep", "eventId": "r15_ts_okeep", "eventKind": "measurement", "snapshotCoordinate": "coord:r15:ts5", "sourceRevision": 1, "observedAt": "2026-12-20T20:00:00+16:00", "status": "live"},
                    {"type": "EntityMutated", "op": "revise", "label": "Event", "id": "r15_ts_okeep", "state": {"sourceRevision": 2, "observedAt": "2026-12-20T03:00:00Z"}},
                    # Isolated entities.py:8651 (pure resurrection & pure stale), 8672, 8680, 8686.
                    {"type": "EventRecorded", "id": "r15_plain_res", "eventId": "r15_plain_res", "eventKind": "measurement", "snapshotCoordinate": "coord:r15:pr1", "sourceRevision": 5, "status": "retracted"},
                    {"type": "EventRecorded", "id": "r15_plain_res", "eventId": "r15_plain_res", "eventKind": "measurement", "snapshotCoordinate": "coord:r15:pr1", "sourceRevision": 9, "status": "live"},
                    {"type": "EventRecorded", "id": "r15_plain_stale", "eventId": "r15_plain_stale", "eventKind": "measurement", "snapshotCoordinate": "coord:r15:pr2", "sourceRevision": 9, "status": "live", "note": "keep9"},
                    {"type": "EventRecorded", "id": "r15_plain_stale", "eventId": "r15_plain_stale", "eventKind": "measurement", "snapshotCoordinate": "coord:r15:pr2", "sourceRevision": 3, "status": "live", "note": "drop3"},
                    {"type": "EventRecorded", "id": "r15_plain_obs", "eventId": "r15_plain_obs", "eventKind": "measurement", "snapshotCoordinate": "coord:r15:pr3", "sourceRevision": 5, "observedAt": "2026-12-20T18:00:00Z", "status": "live"},
                    {"type": "EventRecorded", "id": "r15_plain_obs", "eventId": "r15_plain_obs", "eventKind": "measurement", "snapshotCoordinate": "coord:r15:pr3", "sourceRevision": 6, "observedAt": "2026-12-20T12:00:00Z", "status": "live"},
                    {"type": "EventRecorded", "id": "r15_plain_rev", "eventId": "r15_plain_rev", "eventKind": "measurement", "snapshotCoordinate": "coord:r15:pr4", "sourceRevision": 5, "lastVerifiedSourceRevision": 9, "status": "live"},
                    {"type": "EventRecorded", "id": "r15_plain_rev", "eventId": "r15_plain_rev", "eventKind": "measurement", "snapshotCoordinate": "coord:r15:pr4", "sourceRevision": 3, "lastVerifiedSourceRevision": 10, "status": "live"},
                    {"type": "EventRecorded", "id": "r15_plain_run", "eventId": "r15_plain_run", "eventKind": "measurement", "snapshotCoordinate": "coord:r15:pr5", "sourceRevision": 5, "lastVerifiedSourceRevision": 9, "snapshotRunId": "run_9|sr=9", "status": "live"},
                    {"type": "EventRecorded", "id": "r15_plain_run", "eventId": "r15_plain_run", "eventKind": "measurement", "snapshotCoordinate": "coord:r15:pr5", "sourceRevision": 5, "lastVerifiedSourceRevision": 10, "snapshotRunId": "run_7|sr=7", "status": "live"},
                ]
                _r15_ts_log = EventLog(tmp_path / "r15_ts_par.jsonl")
                for _tr in _r15_ts_recs:
                    _r15_ts_log.append(_tr)
                _reb_r15t = sdk_factory()
                try:
                    _reb_r15t._get_proj().rebuild(_r15_ts_log, confirm_destructive=True)
                    _g_ts = {
                        _tid: dict(_reb_r15t._get_proj().g.ro_query("MATCH (e:Event {id:$eid}) RETURN properties(e)", params={"eid": _tid}).result_set[0][0])
                        for _tid in (
                            "r15_ts_nosec", "r15_ts_tadv", "r15_ts_tkeep", "r15_ts_oadv", "r15_ts_okeep",
                            "r15_plain_res", "r15_plain_stale", "r15_plain_obs", "r15_plain_rev", "r15_plain_run",
                        )
                    }
                finally:
                    _reb_r15t.close()
                for _st in rp.replay_plan(_r15_ts_recs, org_id=ORG_A, graph_id=pg_graph):
                    _cur_sn.execute(_st.sql, _st.params)
                pg_tx.commit()
                _pg_ts: dict[str, dict] = {}
                for _tid in _g_ts:
                    _cur_sn.execute(
                        "SELECT id, event_id, event_status, props FROM public.event WHERE org_id=%s AND graph_id=%s AND node_key=%s",
                        (ORG_A, pg_graph, _tid),
                    )
                    _pg_ts[_tid] = sdk._parse_pg_event_row(_cur_sn.fetchone())
                for _tid, _exp_obs in (
                    ("r15_ts_nosec", "2026-12-20T18:00Z"),
                    ("r15_ts_tadv", "2026-12-20T18:00:00.123457Z"),
                    ("r15_ts_tkeep", "2026-12-20T18:00:00.1234569Z"),
                    ("r15_ts_oadv", "2026-12-20T05:00:00Z"),
                    ("r15_ts_okeep", "2026-12-20T20:00:00+16:00"),
                ):
                    assert _g_ts[_tid]["observedAt"] == _exp_obs
                    assert _pg_ts[_tid]["observedAt"] == _exp_obs
                for _ev_m in (_g_ts["r15_plain_res"], _pg_ts["r15_plain_res"]):
                    assert _ev_m["status"] == "retracted"
                for _ev_m in (_g_ts["r15_plain_stale"], _pg_ts["r15_plain_stale"]):
                    assert _ev_m["sourceRevision"] == 9 and _ev_m["note"] == "keep9"
                for _ev_m in (_g_ts["r15_plain_obs"], _pg_ts["r15_plain_obs"]):
                    assert _ev_m["observedAt"] == "2026-12-20T18:00:00Z"
                for _ev_m in (_g_ts["r15_plain_rev"], _pg_ts["r15_plain_rev"]):
                    assert _ev_m["sourceRevision"] == 5 and _ev_m["lastVerifiedSourceRevision"] == 10
                for _ev_m in (_g_ts["r15_plain_run"], _pg_ts["r15_plain_run"]):
                    assert _ev_m["snapshotRunId"] == "run_9|sr=9"

                # 5) R14 Code P1 #5 + Test P1/P2: atomic Cypher run-ID SET & isolated _reconcile_pg_event_to_graph guards.
                orig_gq(
                    "CREATE (rl:Event {id:'r15_rec_race_live', eventId:'r15_rec_race_live', snapshotCoordinate:'coord:r15:rrl', "
                    "sourceRevision:1, lastVerifiedSourceRevision:1, snapshotRunId:'run|sr=1', status:'live'}), "
                    "(rt:Event {id:'r15_rec_race_term', eventId:'r15_rec_race_term', snapshotCoordinate:'coord:r15:rrt', "
                    "sourceRevision:1, snapshotRunId:'run|sr=1', retractedByRunId:'ret|sr=1', status:'live'})"
                )
                for _rc_id, _rc_coord, _rc_post, _rc_inj in (
                    (
                        "r15_rec_race_live",
                        "coord:r15:rrl",
                        {"id": "r15_rec_race_live", "eventId": "r15_rec_race_live", "snapshotCoordinate": "coord:r15:rrl", "sourceRevision": 1, "lastVerifiedSourceRevision": 10, "snapshotRunId": "run|sr=1", "status": "live"},
                        "MATCH (e:Event {id:'r15_rec_race_live'}) SET e.sourceRevision = 8, e.snapshotRunId = 'run|sr=8'",
                    ),
                    (
                        "r15_rec_race_term",
                        "coord:r15:rrt",
                        {"id": "r15_rec_race_term", "eventId": "r15_rec_race_term", "snapshotCoordinate": "coord:r15:rrt", "sourceRevision": 1, "lastVerifiedSourceRevision": 10, "snapshotRunId": "run|sr=1", "retractedByRunId": "ret|sr=1", "status": "retracted"},
                        "MATCH (e:Event {id:'r15_rec_race_term'}) SET e.sourceRevision = 8, e.snapshotRunId = 'run|sr=8', e.retractedByRunId = 'ret|sr=8'",
                    ),
                ):
                    _rr_fired = {"done": False}

                    def _inject_rr(cypher, *a, _box=_rr_fired, _target=_rc_id, _inj=_rc_inj, **kw):
                        _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                        if not _box["done"] and "SET " in cypher and isinstance(_pa, dict) and _pa.get("eid") == _target:
                            _box["done"] = True
                            orig_gq(_inj)
                        return orig_gq(cypher, *a, **kw)

                    with mock.patch.object(raw_g, "query", side_effect=_inject_rr):
                        sdk._reconcile_pg_event_to_graph(sdk._get_proj(), _rc_id, 1, _rc_post, fencing_coordinate=_rc_coord)
                    assert _rr_fired["done"] is True
                    _rr_after = dict(proj_g.ro_query("MATCH (e:Event {id:$eid}) RETURN properties(e)", params={"eid": _rc_id}).result_set[0][0])
                    assert _rr_after["sourceRevision"] == 8
                    assert _rr_after["lastVerifiedSourceRevision"] == 10
                    assert _rr_after["snapshotRunId"] == "run|sr=8"
                    if _rc_id == "r15_rec_race_term":
                        assert _rr_after["retractedByRunId"] == "ret|sr=8" and _rr_after["status"] == "retracted"

                # Isolated reconcile guards killing sdk.py:84270, 84271, 84272, 84339, 84391.
                orig_gq(
                    "CREATE (d:Event {id:'r15_del_g', eventId:'r15_del_g', snapshotCoordinate:'coord:r15:dg', sourceRevision:5, snapshotRunId:'dg|sr=5', status:'live'}), "
                    "(tc:Event {id:'r15_tc_g', eventId:'r15_tc_g', snapshotCoordinate:'coord:r15:tcB', sourceRevision:5, status:'live'}), "
                    "(lc:Event {id:'r15_lc_g', eventId:'r15_lc_g', snapshotCoordinate:'coord:r15:lcB', sourceRevision:5, status:'live'})"
                )
                sdk._reconcile_pg_event_to_graph(sdk._get_proj(), "r15_del_g", 1, None, fencing_coordinate="coord:r15:dg", expected_snapshot_run_id="dg|sr=5")
                assert proj_g.ro_query("MATCH (e:Event {id:'r15_del_g'}) RETURN count(e)").result_set[0][0] == 1
                sdk._reconcile_pg_event_to_graph(sdk._get_proj(), "r15_del_g", 5, None, fencing_coordinate="coord:r15:dg_other", expected_snapshot_run_id="dg|sr=5")
                assert proj_g.ro_query("MATCH (e:Event {id:'r15_del_g'}) RETURN count(e)").result_set[0][0] == 1
                sdk._reconcile_pg_event_to_graph(sdk._get_proj(), "r15_del_g", 5, None, fencing_coordinate="coord:r15:dg", expected_snapshot_run_id="dg|sr=other")
                assert proj_g.ro_query("MATCH (e:Event {id:'r15_del_g'}) RETURN count(e)").result_set[0][0] == 1
                sdk._reconcile_pg_event_to_graph(sdk._get_proj(), "r15_del_g", 5, None, fencing_coordinate="coord:r15:dg", expected_snapshot_run_id="dg|sr=5")
                assert proj_g.ro_query("MATCH (e:Event {id:'r15_del_g'}) RETURN count(e)").result_set[0][0] == 0
                sdk._reconcile_pg_event_to_graph(
                    sdk._get_proj(), "r15_tc_g", 5,
                    {"id": "r15_tc_g", "eventId": "r15_tc_g", "snapshotCoordinate": "coord:r15:tcA", "sourceRevision": 10, "status": "retracted"},
                    fencing_coordinate="coord:r15:tcA",
                )
                assert dict(proj_g.ro_query("MATCH (e:Event {id:'r15_tc_g'}) RETURN properties(e)").result_set[0][0])["status"] == "live"
                sdk._reconcile_pg_event_to_graph(
                    sdk._get_proj(), "r15_lc_g", 5,
                    {"id": "r15_lc_g", "eventId": "r15_lc_g", "snapshotCoordinate": "coord:r15:lcA", "sourceRevision": 10, "status": "live"},
                    fencing_coordinate="coord:r15:lcA",
                )
                assert dict(proj_g.ro_query("MATCH (e:Event {id:'r15_lc_g'}) RETURN properties(e)").result_set[0][0])["sourceRevision"] == 5

                # 6) R14 Code P1 #6 + Test P2 (record_projection.py:5397, 6247): terminal & indexed event_status column protection.
                for _ek, _est, _eprops in (
                    ("r15_term_col", "retracted", {"id": "r15_term_col", "eventId": "r15_term_col", "snapshotCoordinate": "coord:r15:tc", "sourceRevision": 5}),
                    ("r15_idx_col", "indexed", {"id": "r15_idx_col", "eventId": "r15_idx_col", "snapshotCoordinate": "coord:r15:ic", "sourceRevision": 9, "status": "live"}),
                ):
                    _cur_sn.execute("INSERT INTO public.node_identity (org_id, graph_id, node_label, node_key) VALUES (%s,%s,'Event',%s) ON CONFLICT DO NOTHING", (ORG_A, pg_graph, _ek))
                    _cur_sn.execute(
                        "INSERT INTO public.event (org_id, graph_id, node_key, id, event_id, event_status, props) "
                        "VALUES (%s,%s,%s,%s,%s,%s,%s::jsonb) ON CONFLICT (org_id, graph_id, node_key) DO NOTHING",
                        (ORG_A, pg_graph, _ek, _ek, _ek, _est, json.dumps(_eprops)),
                    )
                pg_tx.commit()
                for _st in rp.replay_plan(
                    [
                        {"type": "EventRecorded", "id": "r15_term_col", "eventId": "r15_term_col", "eventKind": "measurement", "snapshotCoordinate": "coord:r15:tc", "sourceRevision": 9, "status": "live", "eventStatus": "pending"},
                        {"type": "EntityMutated", "op": "restatus", "label": "Event", "id": "r15_term_col", "state": {"eventStatus": "indexed"}},
                    ],
                    org_id=ORG_A, graph_id=pg_graph,
                ):
                    _cur_sn.execute(_st.sql, _st.params)
                pg_tx.commit()
                _cur_sn.execute("SELECT id, event_id, event_status, props FROM public.event WHERE org_id=%s AND graph_id=%s AND node_key='r15_term_col'", (ORG_A, pg_graph))
                _tc_row = _cur_sn.fetchone()
                assert (_tc_row["event_status"] if isinstance(_tc_row, dict) else _tc_row[2]) == "retracted"
                assert sdk._parse_pg_event_row(_tc_row)["status"] == "retracted"

                for _ic_rec in (
                    {"type": "EventRecorded", "id": "r15_idx_col", "eventId": "r15_idx_col", "eventKind": "measurement", "snapshotCoordinate": "coord:r15:ic", "sourceRevision": 1, "status": "live", "eventStatus": "pending"},
                    {"type": "EntityMutated", "op": "revise", "label": "Event", "id": "r15_idx_col", "state": {"eventStatus": "pending", "lastVerifiedSourceRevision": 1}},
                ):
                    for _st in rp.replay_plan([_ic_rec], org_id=ORG_A, graph_id=pg_graph):
                        _cur_sn.execute(_st.sql, _st.params)
                    pg_tx.commit()
                    _cur_sn.execute("SELECT event_status FROM public.event WHERE org_id=%s AND graph_id=%s AND node_key='r15_idx_col'", (ORG_A, pg_graph))
                    _ic_r = _cur_sn.fetchone()
                    assert (_ic_r["event_status"] if isinstance(_ic_r, dict) else _ic_r[0]) == "indexed"

                # 7) R14 Code P2 #7 + Test entities.py:8746: pre-lookup mismatch, canonical trimming, missing-node coord fallback, direct entities guard.
                with mock.patch.object(rw, "record_dsn", return_value=None), mock.patch.object(sdk, "_pg_record_scope", return_value=None):
                    with pytest.raises(StaleSourceRevisionError, match="fenced_repair_coordinate_mismatch"):
                        sdk._fenced_create_event(
                            "r15 miss mismatch", "measurement", _server_id="r15_miss_mm",
                            fencing_coordinate="coord:r15:repA", fencing_revision=1,
                            allow_same_id_repair=True, snapshotCoordinate="coord:r15:repB",
                        )
                    assert proj_g.ro_query("MATCH (e:Event {id:'r15_miss_mm'}) RETURN count(e)").result_set[0][0] == 0

                    orig_gq("CREATE (tr:Event {id:'r15_trim_rep', eventId:'r15_trim_rep', snapshotCoordinate:'coord:r15:repA', sourceRevision:1, status:'live', payloadHash:'htrim'})")
                    sdk._fenced_create_event(
                        "r15 trim rep", "measurement", _server_id="r15_trim_rep",
                        fencing_coordinate="coord:r15:repA", fencing_revision=2,
                        allow_same_id_repair=True, snapshotCoordinate="  coord:r15:repA  ", sourceRevision=2, payloadHash="htrim",
                    )
                    assert dict(proj_g.ro_query("MATCH (e:Event {id:'r15_trim_rep'}) RETURN properties(e)").result_set[0][0])["snapshotCoordinate"] == "coord:r15:repA"

                    sdk._fenced_create_event(
                        "r15 missing coord fb", "measurement", _server_id="r15_missing_rep",
                        fencing_coordinate="coord:r15:missing_rep", fencing_revision=1,
                        allow_same_id_repair=True, sourceRevision=1, payloadHash="hmfb",
                    )
                    assert dict(proj_g.ro_query("MATCH (e:Event {id:'r15_missing_rep'}) RETURN properties(e)").result_set[0][0])["snapshotCoordinate"] == "coord:r15:missing_rep"

                from tortoise import sdk as _sdk_mod_r15

                _dir_fence_ok = {"event_id": "r15_ent_dir", "fencing_coordinate": "coord:r15:repDir", "fencing_revision": 2, "allow_same_id_repair": True, "repair_rejected": False}
                _ent_tok_ok = _sdk_mod_r15._analytic_cache_apply_fence.set(_dir_fence_ok)
                try:
                    assert sdk._get_proj()._upsert_event({"id": "r15_ent_dir", "eventId": "r15_ent_dir", "eventKind": "measurement", "name": "orig_ent_dir", "snapshotCoordinate": "  coord:r15:repDir  ", "sourceRevision": 1, "status": "live"}) is None
                finally:
                    _sdk_mod_r15._analytic_cache_apply_fence.reset(_ent_tok_ok)
                assert _dir_fence_ok["repair_rejected"] is False
                assert dict(proj_g.ro_query("MATCH (e:Event {id:'r15_ent_dir'}) RETURN properties(e)").result_set[0][0])["snapshotCoordinate"] == "coord:r15:repDir"

                _dir_fence_bad = {"event_id": "r15_ent_dir", "fencing_coordinate": "coord:r15:repDir", "fencing_revision": 2, "allow_same_id_repair": True, "repair_rejected": False}
                _ent_tok_bad = _sdk_mod_r15._analytic_cache_apply_fence.set(_dir_fence_bad)
                try:
                    assert sdk._get_proj()._upsert_event({"id": "r15_ent_dir", "eventId": "r15_ent_dir", "eventKind": "measurement", "name": "mutated_ent_dir", "snapshotCoordinate": "coord:r15:repOther", "sourceRevision": 2, "status": "live"}) is None
                finally:
                    _sdk_mod_r15._analytic_cache_apply_fence.reset(_ent_tok_bad)
                assert _dir_fence_bad["repair_rejected"] is True
                _ent_dir_after = dict(proj_g.ro_query("MATCH (e:Event {id:'r15_ent_dir'}) RETURN properties(e)").result_set[0][0])
                assert _ent_dir_after["snapshotCoordinate"] == "coord:r15:repDir"
                assert _ent_dir_after["name"] == "orig_ent_dir"

                # 8) R14 Test P1 #2 (sdk.py:84542, 84545): merged-store hidden adopter on the SAME coordinate.
                for _ms_dir, _ms_g_val, _ms_p_val in (
                    ("supersededBy", "TARGET", "other_pg"),
                    ("supersedesEventId", "unrelated", "TARGET"),
                ):
                    _ms_c = f"coord:r15:ms_{_ms_dir}"
                    _ms_t = f"r15_ms_t_{_ms_dir}"
                    _ms_a = f"r15_ms_a_{_ms_dir}"
                    _gv = _ms_t if _ms_g_val == "TARGET" else _ms_g_val
                    _pv = _ms_t if _ms_p_val == "TARGET" else _ms_p_val
                    orig_gq(
                        f"CREATE (t:Event {{id:$tid, eventId:$tid, snapshotCoordinate:$c, sourceRevision:5, status:'live'}}), "
                        f"(a:Event {{id:$aid, eventId:$aid, snapshotCoordinate:$c, sourceRevision:1, status:'live', {_ms_dir}:$gv}})",
                        params={"tid": _ms_t, "aid": _ms_a, "c": _ms_c, "gv": _gv},
                    )
                    for _nk_ms in (_ms_t, _ms_a):
                        _cur_sn.execute("INSERT INTO public.node_identity (org_id, graph_id, node_label, node_key) VALUES (%s,%s,'Event',%s) ON CONFLICT DO NOTHING", (ORG_A, pg_graph, _nk_ms))
                    _cur_sn.execute(
                        "INSERT INTO public.event (org_id, graph_id, node_key, id, event_id, event_status, props) VALUES (%s,%s,%s,%s,%s,'live',%s::jsonb) ON CONFLICT (org_id, graph_id, node_key) DO NOTHING",
                        (ORG_A, pg_graph, _ms_t, _ms_t, _ms_t, json.dumps({"id": _ms_t, "eventId": _ms_t, "snapshotCoordinate": _ms_c, "sourceRevision": 5, "status": "live"})),
                    )
                    _cur_sn.execute(
                        "INSERT INTO public.event (org_id, graph_id, node_key, id, event_id, event_status, props) VALUES (%s,%s,%s,%s,%s,'live',%s::jsonb) ON CONFLICT (org_id, graph_id, node_key) DO NOTHING",
                        (ORG_A, pg_graph, _ms_a, _ms_a, _ms_a, json.dumps({"id": _ms_a, "eventId": _ms_a, "snapshotCoordinate": _ms_c, "sourceRevision": 1, "status": "live", _ms_dir: _pv})),
                    )
                    pg_tx.commit()
                    with pytest.raises(StaleSourceRevisionError, match="compensate_orphan_already_adopted"):
                        sdk._fenced_update_event(
                            _ms_t, fencing_coordinate=_ms_c, fencing_revision=5,
                            fencing_mode="compensate_orphan", status="retracted",
                        )
                    assert feed._is_event_live(feed._event_props_durable_by_id(_ms_t, coordinate=_ms_c))

                # ── R16: R15 Code (5) + R15 Test (7) closure ──
                from tortoise.log import read_for_replay as _read_for_replay_r16

                def _r16_exec_plan(recs: list[dict]) -> None:
                    _cur_sn.execute(
                        "SELECT coalesce(max(seq), 0) + 1 FROM public.journal_event WHERE org_id=%s AND graph_id=%s",
                        (ORG_A, pg_graph),
                    )
                    _sq_row = _cur_sn.fetchone()
                    _sq_start = int(next(iter(_sq_row.values())) if isinstance(_sq_row, dict) else _sq_row[0])
                    for _st in rp.replay_plan(recs, org_id=ORG_A, graph_id=pg_graph, start_seq=_sq_start):
                        _cur_sn.execute(_st.sql, _st.params)
                    pg_tx.commit()

                # R16-1: log.py:1280-1281 both branches of read_for_replay resolve FencedWriteAborted.
                _r16_unres = [
                    {"type": "EventRecorded", "event_id": "r16_ab1", "id": "r16_ab1_ev"},
                    {"type": "FencedWriteAborted", "aborted_event_id": "r16_ab1", "rollback_tail": True},
                    {"type": "EventRecorded", "event_id": "r16_keep", "id": "r16_keep_ev"},
                ]

                class _StubSalvageLog:
                    def __init__(self) -> None:
                        self.seen_salvage = None

                    def read_all(self, *, salvage: bool = False):
                        self.seen_salvage = salvage
                        return list(_r16_unres)

                class _StubNoSalvageLog:
                    def read_all(self):
                        return list(_r16_unres)

                class _StubKwargsLog:
                    def __init__(self) -> None:
                        self.seen_kw = None

                    def read_all(self, **kwargs):
                        self.seen_kw = dict(kwargs)
                        return list(_r16_unres)

                _sl_sal = _StubSalvageLog()
                _sl_nosal = _StubNoSalvageLog()
                _sl_kw = _StubKwargsLog()
                _res_sal = _read_for_replay_r16(_sl_sal)
                assert all(r.get("event_id") != "r16_ab1" for r in _res_sal)
                assert [r.get("event_id") for r in _res_sal if r.get("type") == "EventRecorded"] == ["r16_keep"]
                assert _sl_sal.seen_salvage is True
                _res_nosal = _read_for_replay_r16(_sl_nosal)
                assert all(r.get("event_id") != "r16_ab1" for r in _res_nosal)
                assert [r.get("event_id") for r in _res_nosal if r.get("type") == "EventRecorded"] == ["r16_keep"]
                _res_kw = _read_for_replay_r16(_sl_kw)
                assert all(r.get("event_id") != "r16_ab1" for r in _res_kw)
                assert [r.get("event_id") for r in _res_kw if r.get("type") == "EventRecorded"] == ["r16_keep"]
                assert _sl_kw.seen_kw == {"salvage": True}

                # R16-2: live_write.py:334 standalone in-memory tail tombstone protection.
                _mem_tail_only = types.SimpleNamespace(_events=[
                    {"type": "FencedWriteAborted", "aborted_event_id": "r16_mto", "rollback_tail": True},
                ])
                assert lw._rollback_uncommitted_journal_event(_mem_tail_only, "r16_mto") is False
                assert len(_mem_tail_only._events) == 1
                _mem_no_tail = types.SimpleNamespace(_events=[
                    {"type": "FencedWriteAborted", "aborted_event_id": "r16_mnt"},
                ])
                assert lw._rollback_uncommitted_journal_event(_mem_no_tail, "r16_mnt") is True
                assert len(_mem_no_tail._events) == 2
                assert lw._rollback_uncommitted_journal_event(_mem_no_tail, "r16_mnt") is False
                assert len(_mem_no_tail._events) == 2

                # R16-3: record_projection.py:5241, 5482, 6357 + R15 Code P1 #1 (mixed-case) & P1 #2 (column-terminal).
                _cur_sn.execute(
                    "INSERT INTO public.concept_scheme (org_id, graph_id, id, slug, role, governance_mode, title) "
                    "VALUES (%s, %s, 'cs_r16_ek', 'core:r16_event_kinds', 'kind', 'open', 'R16 Event Kinds') ON CONFLICT DO NOTHING",
                    (ORG_A, pg_graph),
                )
                for _ck, _cslug in (("r16_kind_orig", "r16-orig"), ("r16_kind_stale", "r16-stale")):
                    _cur_sn.execute(
                        "INSERT INTO public.node_identity (org_id, graph_id, node_label, node_key) VALUES (%s,%s,'Concept',%s) ON CONFLICT DO NOTHING",
                        (ORG_A, pg_graph, _ck),
                    )
                    _cur_sn.execute(
                        "INSERT INTO public.concept (org_id, graph_id, node_key, id, scheme_id, slug, pref_label, alt_labels, status, origin, superseded_by) "
                        "VALUES (%s,%s,%s,%s,'cs_r16_ek',%s,%s,'[]'::jsonb,'live','runtime',NULL) ON CONFLICT DO NOTHING",
                        (ORG_A, pg_graph, _ck, _ck, _cslug, _ck),
                    )
                for _ek, _est, _eprops in (
                    ("r16_term_col", "retracted", {"id": "r16_term_col", "eventId": "r16_term_col", "snapshotCoordinate": "coord:r16:tc", "sourceRevision": 5, "note": "orig_col"}),
                    ("r16_in_col_ev", "retracted", {"id": "r16_in_col_ev", "eventId": "r16_in_col_ev", "snapshotCoordinate": "coord:r16:ice", "sourceRevision": 5, "status": "retracted", "note": "before_ev"}),
                    ("r16_in_col_mut", "retracted", {"id": "r16_in_col_mut", "eventId": "r16_in_col_mut", "snapshotCoordinate": "coord:r16:icm", "sourceRevision": 5, "status": "retracted", "note": "before_mut"}),
                    ("r16_u5482", "retracted", {"id": "r16_u5482", "eventId": "r16_u5482", "snapshotCoordinate": "coord:r16:u5482", "sourceRevision": 5, "status": "retracted"}),
                    ("r16_p6357", "retracted", {"id": "r16_p6357", "eventId": "r16_p6357", "snapshotCoordinate": "coord:r16:p6357", "sourceRevision": 5, "status": "retracted"}),
                ):
                    _cur_sn.execute("INSERT INTO public.node_identity (org_id, graph_id, node_label, node_key) VALUES (%s,%s,'Event',%s) ON CONFLICT DO NOTHING", (ORG_A, pg_graph, _ek))
                    _cur_sn.execute(
                        "INSERT INTO public.event (org_id, graph_id, node_key, id, event_id, event_status, props) "
                        "VALUES (%s,%s,%s,%s,%s,%s,%s::jsonb) ON CONFLICT (org_id, graph_id, node_key) DO NOTHING",
                        (ORG_A, pg_graph, _ek, _ek, _ek, _est, json.dumps(_eprops)),
                    )
                pg_tx.commit()

                _r16_exec_plan([
                    # 5241: existing terminal event_status column blocks EventRecorded & EntityMutated with no props.status.
                    {"type": "EventRecorded", "id": "r16_term_col", "eventId": "r16_term_col", "eventKind": "measurement", "snapshotCoordinate": "coord:r16:tc", "sourceRevision": 9, "status": "live", "eventStatus": "pending", "note": "res_ev"},
                    {"type": "EntityMutated", "op": "restatus", "label": "Event", "id": "r16_term_col", "state": {"status": "live", "eventStatus": "indexed", "note": "res_mut"}},
                    # 5241 reverse: incoming eventStatus='retracted' alone (no props.status) satisfies inc_term and updates note.
                    {"type": "EventRecorded", "id": "r16_in_col_ev", "eventId": "r16_in_col_ev", "eventKind": "measurement", "snapshotCoordinate": "coord:r16:ice", "sourceRevision": 9, "eventStatus": "retracted", "note": "legit_term_note"},
                    {"type": "EntityMutated", "op": "revise", "label": "Event", "id": "r16_in_col_mut", "state": {"sourceRevision": 9, "eventStatus": "retracted", "note": "legit_mut_note"}},
                    # 5482 isolated: _ev_stale_sql is FALSE (props.status='retracted', rev 9), only event_status guard blocks downgrade to pending.
                    {"type": "EventRecorded", "id": "r16_u5482", "eventId": "r16_u5482", "eventKind": "measurement", "snapshotCoordinate": "coord:r16:u5482", "sourceRevision": 9, "status": "retracted", "eventStatus": "pending", "note": "u5482_ok"},
                    # 6357 isolated: _ev_patch_stale_sql is FALSE, only event_status guard blocks downgrade to indexed.
                    {"type": "EntityMutated", "op": "revise", "label": "Event", "id": "r16_p6357", "state": {"status": "retracted", "eventStatus": "indexed", "sourceRevision": 9, "note": "p6357_ok"}},
                ])

                def _r16_pg_ev(nk: str) -> tuple[str | None, dict]:
                    _cur_sn.execute("SELECT id, event_id, event_status, props FROM public.event WHERE org_id=%s AND graph_id=%s AND node_key=%s", (ORG_A, pg_graph, nk))
                    _row = _cur_sn.fetchone()
                    _est_val = _row["event_status"] if isinstance(_row, dict) else _row[2]
                    return _est_val, sdk._parse_pg_event_row(_row)

                _tc16_st, _tc16_p = _r16_pg_ev("r16_term_col")
                assert _tc16_st == "retracted"
                assert _tc16_p["status"] == "retracted"
                assert _tc16_p["sourceRevision"] == 5 and _tc16_p["note"] == "orig_col"
                _cur_sn.execute("SELECT props FROM public.event WHERE org_id=%s AND graph_id=%s AND node_key='r16_term_col'", (ORG_A, pg_graph))
                _tc16_raw_p = _cur_sn.fetchone()
                _tc16_raw_d = _tc16_raw_p["props"] if isinstance(_tc16_raw_p, dict) else _tc16_raw_p[0]
                if isinstance(_tc16_raw_d, str):
                    _tc16_raw_d = json.loads(_tc16_raw_d)
                assert "status" not in _tc16_raw_d

                _ice_st, _ice_p = _r16_pg_ev("r16_in_col_ev")
                assert _ice_st == "retracted" and _ice_p["note"] == "legit_term_note"
                _icm_st, _icm_p = _r16_pg_ev("r16_in_col_mut")
                assert _icm_st == "retracted" and _icm_p["note"] == "legit_mut_note"
                _u5482_st, _u5482_p = _r16_pg_ev("r16_u5482")
                assert _u5482_st == "retracted" and _u5482_p["note"] == "u5482_ok"
                _p6357_st, _p6357_p = _r16_pg_ev("r16_p6357")
                assert _p6357_st == "retracted" and _p6357_p["note"] == "p6357_ok"

                # Mixed-case 'RETRACTED' negative test + column-terminal Graph/PG rebuild + accepted terminal status stripping.
                _r16_mc_url = "https://example.com/r16_mc_src"
                _r16_mc_recs = [
                    {"type": "SourceCreated", "id": "r16_mc_src", "url": _r16_mc_url, "sourceKind": "connector"},
                    {"type": "EventRecorded", "id": "r16_mc_ev", "eventId": "r16_mc_ev", "eventKind": "measurement", "snapshotCoordinate": "coord:r16:mc", "sourceRevision": 5, "status": "retracted", "eventStatus": "retracted", "note": "mc_orig", "kindConceptId": "r16_kind_orig"},
                    {"type": "EventRecorded", "id": "r16_mc_ev", "eventId": "r16_mc_ev", "eventKind": "measurement", "snapshotCoordinate": "coord:r16:mc", "sourceRevision": 9, "status": "live", "eventStatus": "RETRACTED", "note": "mc_bad", "sourceUrl": _r16_mc_url, "kindConceptId": "r16_kind_stale"},
                    {"type": "EntityMutated", "op": "revise", "label": "Event", "id": "r16_mc_ev", "state": {"sourceRevision": 9, "status": "live", "eventStatus": "RETRACTED", "note": "mc_bad2", "kindConceptId": "r16_kind_stale"}},
                    {"type": "EventRecorded", "id": "r16_col_g_ev", "eventId": "r16_col_g_ev", "eventKind": "measurement", "snapshotCoordinate": "coord:r16:cg", "sourceRevision": 1, "eventStatus": "retracted"},
                    {"type": "EventRecorded", "id": "r16_col_g_ev", "eventId": "r16_col_g_ev", "eventKind": "measurement", "snapshotCoordinate": "coord:r16:cg", "sourceRevision": 2, "eventStatus": "pending", "status": "live", "note": "bad_ev"},
                    {"type": "EntityMutated", "op": "revise", "label": "Event", "id": "r16_col_g_ev", "state": {"sourceRevision": 3, "eventStatus": "indexed", "status": "live", "note": "bad_mut"}},
                    {"type": "EventRecorded", "id": "r16_col_term_upd", "eventId": "r16_col_term_upd", "eventKind": "measurement", "snapshotCoordinate": "coord:r16:ctu", "sourceRevision": 1, "eventStatus": "retracted"},
                    {"type": "EventRecorded", "id": "r16_col_term_upd", "eventId": "r16_col_term_upd", "eventKind": "measurement", "snapshotCoordinate": "coord:r16:ctu", "sourceRevision": 2, "eventStatus": "retracted", "status": "live", "note": "term_ok"},
                ]
                _r16_exec_plan(_r16_mc_recs)
                _mc_st, _mc_p = _r16_pg_ev("r16_mc_ev")
                assert _mc_st == "retracted" and _mc_p["status"] == "retracted" and _mc_p["note"] == "mc_orig"
                _cur_sn.execute(
                    "SELECT count(*) FROM public.relation WHERE org_id=%s AND graph_id=%s AND rel_type='references' AND tgt_key='r16_mc_ev'",
                    (ORG_A, pg_graph),
                )
                _mc_ref_row = _cur_sn.fetchone()
                assert int(next(iter(_mc_ref_row.values())) if isinstance(_mc_ref_row, dict) else _mc_ref_row[0]) == 0
                _cur_sn.execute(
                    "SELECT tgt_key FROM public.relation WHERE org_id=%s AND graph_id=%s AND rel_type='HAS_KIND' AND src_key='r16_mc_ev'",
                    (ORG_A, pg_graph),
                )
                assert sorted((r["tgt_key"] if isinstance(r, dict) else r[0]) for r in _cur_sn.fetchall()) == ["r16_kind_orig"]

                _cg_st, _cg_p = _r16_pg_ev("r16_col_g_ev")
                assert _cg_st == "retracted" and _cg_p["status"] == "retracted" and _cg_p["sourceRevision"] == 1 and "note" not in _cg_p
                _ctu_st, _ctu_p = _r16_pg_ev("r16_col_term_upd")
                assert _ctu_st == "retracted" and _ctu_p["status"] == "retracted" and _ctu_p["note"] == "term_ok"
                _cur_sn.execute("SELECT props FROM public.event WHERE org_id=%s AND graph_id=%s AND node_key=%s", (ORG_A, pg_graph, "r16_col_term_upd"))
                _ctu_raw_row = _cur_sn.fetchone()
                _ctu_raw_d = _ctu_raw_row["props"] if isinstance(_ctu_raw_row, dict) else _ctu_raw_row[0]
                if isinstance(_ctu_raw_d, str):
                    _ctu_raw_d = json.loads(_ctu_raw_d)
                assert "status" not in _ctu_raw_d and _ctu_raw_d["note"] == "term_ok"

                _r16_mc_log = EventLog(tmp_path / "r16_mc.jsonl")
                for _mr in _r16_mc_recs:
                    _r16_mc_log.append(_mr)
                _reb_r16mc = sdk_factory()
                try:
                    _reb_r16mc._get_proj().rebuild(_r16_mc_log, confirm_destructive=True)
                    _g_mc = dict(_reb_r16mc._get_proj().g.ro_query("MATCH (e:Event {id:'r16_mc_ev'}) RETURN properties(e)").result_set[0][0])
                    assert _g_mc["eventStatus"] == "retracted" and _g_mc["status"] == "retracted" and _g_mc["note"] == "mc_orig"
                    _g_cg = dict(_reb_r16mc._get_proj().g.ro_query("MATCH (e:Event {id:'r16_col_g_ev'}) RETURN properties(e)").result_set[0][0])
                    assert _g_cg["eventStatus"] == "retracted" and _g_cg["sourceRevision"] == 1 and _g_cg.get("status") != "live" and "note" not in _g_cg
                    _g_ctu = dict(_reb_r16mc._get_proj().g.ro_query("MATCH (e:Event {id:'r16_col_term_upd'}) RETURN properties(e)").result_set[0][0])
                    assert _g_ctu["eventStatus"] == "retracted" and _g_ctu["note"] == "term_ok" and _g_ctu.get("status") != "live"
                finally:
                    _reb_r16mc.close()

                # Cypher _cypher_event_not_terminal: eventStatus-only terminal Event rejects strict_lt & repair.
                orig_gq("CREATE (cy:Event {id:'r16_cy_ev', eventId:'r16_cy_ev', snapshotCoordinate:'coord:r16:cy', sourceRevision:1, eventStatus:'retracted', payloadHash:'hcy'})")
                with mock.patch.object(rw, "record_dsn", return_value=None), mock.patch.object(sdk, "_pg_record_scope", return_value=None):
                    with pytest.raises(StaleSourceRevisionError):
                        sdk._fenced_update_event("r16_cy_ev", fencing_coordinate="coord:r16:cy", fencing_revision=2, fencing_mode="strict_lt", note="blocked")
                    with pytest.raises(StaleSourceRevisionError):
                        sdk._fenced_create_event("r16 cy rep", "measurement", _server_id="r16_cy_ev", fencing_coordinate="coord:r16:cy", fencing_revision=2, allow_same_id_repair=True, payloadHash="hcy")

                # R16-4: record_projection.py:6839, 8767, 11032, 8065 (stale source adoption & HAS_KIND gating).
                _cur_sn.execute("INSERT INTO public.node_identity (org_id, graph_id, node_label, node_key) VALUES (%s,%s,'Source','r16_unadopted_src') ON CONFLICT DO NOTHING", (ORG_A, pg_graph))
                _cur_sn.execute(
                    "INSERT INTO public.source (org_id, graph_id, node_key, id, url, canonical_url, source_kind) "
                    "VALUES (%s,%s,'r16_unadopted_src','r16_unadopted_src','https://Example.COM/r16_unadopted/',NULL,'connector') ON CONFLICT DO NOTHING",
                    (ORG_A, pg_graph),
                )
                pg_tx.commit()
                _r16_exec_plan([
                    {"type": "EventRecorded", "id": "r16_gate_ev", "eventId": "r16_gate_ev", "eventKind": "measurement", "snapshotCoordinate": "coord:r16:gate", "sourceRevision": 9, "status": "live", "kindConceptId": "r16_kind_orig"},
                    {"type": "EventRecorded", "id": "r16_gate_ev", "eventId": "r16_gate_ev", "eventKind": "measurement", "snapshotCoordinate": "coord:r16:gate", "sourceRevision": 1, "status": "live", "sourceUrl": "https://Example.COM/r16_unadopted/", "kindConceptId": "r16_kind_stale"},
                ])
                _cur_sn.execute("SELECT canonical_url FROM public.source WHERE org_id=%s AND graph_id=%s AND node_key=%s", (ORG_A, pg_graph, "r16_unadopted_src"))
                _u_can_row = _cur_sn.fetchone()
                assert (_u_can_row["canonical_url"] if isinstance(_u_can_row, dict) else _u_can_row[0]) is None
                _cur_sn.execute("SELECT count(*) FROM public.relation WHERE org_id=%s AND graph_id=%s AND rel_type='references' AND tgt_key='r16_gate_ev'", (ORG_A, pg_graph))
                _g_ref_row = _cur_sn.fetchone()
                assert int(next(iter(_g_ref_row.values())) if isinstance(_g_ref_row, dict) else _g_ref_row[0]) == 0
                _cur_sn.execute("SELECT tgt_key FROM public.relation WHERE org_id=%s AND graph_id=%s AND rel_type='HAS_KIND' AND src_key='r16_gate_ev'", (ORG_A, pg_graph))
                assert sorted((r["tgt_key"] if isinstance(r, dict) else r[0]) for r in _cur_sn.fetchall()) == ["r16_kind_orig"]
                _r16_exec_plan([
                    {"type": "EntityMutated", "op": "revise", "label": "Event", "id": "r16_gate_ev", "state": {"sourceRevision": 1, "kindConceptId": "r16_kind_stale"}},
                ])
                _cur_sn.execute("SELECT tgt_key FROM public.relation WHERE org_id=%s AND graph_id=%s AND rel_type='HAS_KIND' AND src_key='r16_gate_ev'", (ORG_A, pg_graph))
                assert sorted((r["tgt_key"] if isinstance(r, dict) else r[0]) for r in _cur_sn.fetchall()) == ["r16_kind_orig"]

                # R16-5: entities.py:8748, 8797, 8801 + sdk.py:84937, 84947 + R15 Code P2 #5 (omitted coord in journal/rebuild).
                from tortoise import sdk as _sdk_mod_r16

                _f_miss_bad = {"event_id": "r16_ent_miss_bad", "fencing_coordinate": "coord:r16:repA", "fencing_revision": 1, "allow_same_id_repair": True, "repair_rejected": False}
                _tok_mb = _sdk_mod_r16._analytic_cache_apply_fence.set(_f_miss_bad)
                try:
                    assert sdk._get_proj()._upsert_event({"id": "r16_ent_miss_bad", "eventId": "r16_ent_miss_bad", "eventKind": "measurement", "snapshotCoordinate": "coord:r16:repB", "sourceRevision": 1, "status": "live"}) is None
                finally:
                    _sdk_mod_r16._analytic_cache_apply_fence.reset(_tok_mb)
                assert _f_miss_bad["repair_rejected"] is True
                assert proj_g.ro_query("MATCH (e:Event {id:'r16_ent_miss_bad'}) RETURN count(e)").result_set[0][0] == 0

                _f_ec_bad = {"event_id": "r16_ec_bad", "fencing_coordinate": "coord:r16:ecA", "fencing_revision": 1, "exclusive_create": True, "create_rejected": False}
                _tok_eb = _sdk_mod_r16._analytic_cache_apply_fence.set(_f_ec_bad)
                try:
                    assert sdk._get_proj()._upsert_event({"id": "r16_ec_bad", "eventId": "r16_ec_bad", "eventKind": "measurement", "snapshotCoordinate": "coord:r16:ecB", "sourceRevision": 1, "status": "live"}) is None
                finally:
                    _sdk_mod_r16._analytic_cache_apply_fence.reset(_tok_eb)
                assert _f_ec_bad["create_rejected"] is True
                assert proj_g.ro_query("MATCH (e:Event {id:'r16_ec_bad'}) RETURN count(e)").result_set[0][0] == 0

                _f_ec_trim = {"event_id": "r16_ec_trim", "fencing_coordinate": "coord:r16:ecTrim", "fencing_revision": 1, "exclusive_create": True, "create_rejected": False}
                _tok_et = _sdk_mod_r16._analytic_cache_apply_fence.set(_f_ec_trim)
                try:
                    assert sdk._get_proj()._upsert_event({"id": "r16_ec_trim", "eventId": "r16_ec_trim", "eventKind": "measurement", "snapshotCoordinate": "  coord:r16:ecTrim  ", "sourceRevision": 1, "status": "live"}) is None
                finally:
                    _sdk_mod_r16._analytic_cache_apply_fence.reset(_tok_et)
                assert _f_ec_trim["create_rejected"] is False
                assert dict(proj_g.ro_query("MATCH (e:Event {id:'r16_ec_trim'}) RETURN properties(e)").result_set[0][0])["snapshotCoordinate"] == "coord:r16:ecTrim"

                _r16_j_path = tmp_path / "r16_coord_j" / "events.jsonl"
                _j_sdk = _make_journaled_sdk(sdk_factory, _r16_j_path)
                try:
                    _j_sdk._get_proj().g.query("CREATE (pr:Event {id:'r16_pad_rep', eventId:'r16_pad_rep', snapshotCoordinate:'coord:r16:pad', sourceRevision:1, status:'live', payloadHash:'hp16'})")
                    with mock.patch.object(rw, "record_dsn", return_value=None), mock.patch.object(_j_sdk, "_pg_record_scope", return_value=None):
                        _j_sdk._fenced_create_event(
                            "r16 pad rep", "measurement", _server_id="r16_pad_rep",
                            fencing_coordinate="  coord:r16:pad  ", fencing_revision=2,
                            allow_same_id_repair=True, snapshotCoordinate="coord:r16:pad", sourceRevision=2, payloadHash="hp16",
                        )
                        _j_sdk._fenced_create_event(
                            "r16 pad new", "measurement", _server_id="r16_pad_new",
                            fencing_coordinate="  coord:r16:pad_new  ", fencing_revision=1,
                            snapshotCoordinate="  coord:r16:pad_new  ", sourceRevision=1, status="live",
                        )
                        _j_sdk._fenced_create_event(
                            "r16 omitted rep", "measurement", _server_id="r16_om_rep",
                            fencing_coordinate="  coord:r16:om_rep  ", fencing_revision=1,
                            allow_same_id_repair=True, sourceRevision=1, payloadHash="hom16",
                        )
                    _j_recs = [
                        r.get("event", r) for r in EventLog(_r16_j_path).read_all()
                        if r.get("type") == "EventRecorded"
                    ]
                    _j_by_id = {r.get("id"): r for r in _j_recs}
                    assert _j_by_id["r16_pad_new"]["snapshotCoordinate"] == "coord:r16:pad_new"
                    assert _j_by_id["r16_om_rep"]["snapshotCoordinate"] == "coord:r16:om_rep"
                    _reb_r16c = sdk_factory()
                    try:
                        _reb_r16c._get_proj().rebuild(EventLog(_r16_j_path), confirm_destructive=True)
                        assert dict(_reb_r16c._get_proj().g.ro_query("MATCH (e:Event {id:'r16_pad_new'}) RETURN properties(e)").result_set[0][0])["snapshotCoordinate"] == "coord:r16:pad_new"
                        assert dict(_reb_r16c._get_proj().g.ro_query("MATCH (e:Event {id:'r16_om_rep'}) RETURN properties(e)").result_set[0][0])["snapshotCoordinate"] == "coord:r16:om_rep"
                    finally:
                        _reb_r16c.close()
                finally:
                    _j_sdk.close()

                # R16-6: record_projection.py:5253, 5254, 5286 (UTC bounds + leap years) in PG & Graph parity.
                _r16_bnd_recs = [
                    {"type": "EventRecorded", "id": "r16_bnd_lo", "eventId": "r16_bnd_lo", "eventKind": "measurement", "snapshotCoordinate": "coord:r16:blo", "sourceRevision": 2, "observedAt": "not-a-ts", "status": "live"},
                    {"type": "EventRecorded", "id": "r16_bnd_lo", "eventId": "r16_bnd_lo", "eventKind": "measurement", "snapshotCoordinate": "coord:r16:blo", "sourceRevision": 1, "observedAt": "0001-01-01T00:00:00+01:00", "status": "live"},
                    {"type": "EventRecorded", "id": "r16_bnd_hi", "eventId": "r16_bnd_hi", "eventKind": "measurement", "snapshotCoordinate": "coord:r16:bhi", "sourceRevision": 1, "observedAt": "9999-12-31T23:00:00Z", "status": "live"},
                    {"type": "EntityMutated", "op": "revise", "label": "Event", "id": "r16_bnd_hi", "state": {"sourceRevision": 2, "observedAt": "9999-12-31T23:59:59-01:00"}},
                    {"type": "EventRecorded", "id": "r16_lp_2024", "eventId": "r16_lp_2024", "eventKind": "measurement", "snapshotCoordinate": "coord:r16:lp24", "sourceRevision": 1, "observedAt": "2024-02-28T12:00:00Z", "status": "live"},
                    {"type": "EntityMutated", "op": "revise", "label": "Event", "id": "r16_lp_2024", "state": {"sourceRevision": 2, "observedAt": "2024-02-29T12:00:00Z"}},
                    {"type": "EventRecorded", "id": "r16_lp_2026", "eventId": "r16_lp_2026", "eventKind": "measurement", "snapshotCoordinate": "coord:r16:lp26", "sourceRevision": 1, "observedAt": "2026-02-28T12:00:00Z", "status": "live"},
                    {"type": "EntityMutated", "op": "revise", "label": "Event", "id": "r16_lp_2026", "state": {"sourceRevision": 2, "observedAt": "2026-02-29T12:00:00Z"}},
                    {"type": "EventRecorded", "id": "r16_lp_1900", "eventId": "r16_lp_1900", "eventKind": "measurement", "snapshotCoordinate": "coord:r16:lp19", "sourceRevision": 1, "observedAt": "1900-02-28T12:00:00Z", "status": "live"},
                    {"type": "EntityMutated", "op": "revise", "label": "Event", "id": "r16_lp_1900", "state": {"sourceRevision": 2, "observedAt": "1900-02-29T12:00:00Z"}},
                    {"type": "EventRecorded", "id": "r16_lp_2000", "eventId": "r16_lp_2000", "eventKind": "measurement", "snapshotCoordinate": "coord:r16:lp20", "sourceRevision": 1, "observedAt": "2000-02-28T12:00:00Z", "status": "live"},
                    {"type": "EntityMutated", "op": "revise", "label": "Event", "id": "r16_lp_2000", "state": {"sourceRevision": 2, "observedAt": "2000-02-29T12:00:00Z"}},
                ]
                _r16_exec_plan(_r16_bnd_recs)
                _r16_bnd_log = EventLog(tmp_path / "r16_bnd.jsonl")
                for _br in _r16_bnd_recs:
                    _r16_bnd_log.append(_br)
                _reb_r16b = sdk_factory()
                try:
                    _reb_r16b._get_proj().rebuild(_r16_bnd_log, confirm_destructive=True)
                    for _bid, _exp_ts in (
                        ("r16_bnd_lo", "not-a-ts"),
                        ("r16_bnd_hi", "9999-12-31T23:00:00Z"),
                        ("r16_lp_2024", "2024-02-29T12:00:00Z"),
                        ("r16_lp_2026", "2026-02-28T12:00:00Z"),
                        ("r16_lp_1900", "1900-02-28T12:00:00Z"),
                        ("r16_lp_2000", "2000-02-29T12:00:00Z"),
                    ):
                        _, _pg_b = _r16_pg_ev(_bid)
                        _g_b = dict(_reb_r16b._get_proj().g.ro_query("MATCH (e:Event {id:$eid}) RETURN properties(e)", params={"eid": _bid}).result_set[0][0])
                        assert _pg_b["observedAt"] == _exp_ts, f"PG {_bid}: {_pg_b['observedAt']!r} != {_exp_ts!r}"
                        assert _g_b["observedAt"] == _exp_ts, f"Graph {_bid}: {_g_b['observedAt']!r} != {_exp_ts!r}"
                finally:
                    _reb_r16b.close()

                # R16-7: R15 Code P1 #3 (concurrent reconcile ASCII whitespace parity & negative controls).
                from tortoise.connectors.analytic_base import _iso_utc_us as _iso_us_r16

                assert _iso_us_r16("2026-12-20\t18:00Z") is None
                assert _iso_us_r16("\u00a02026-12-20T18:00Z") is None
                for _ws_idx, (_ws_inj, _ws_keep) in enumerate((
                    ("\t2026-12-20T18:00Z\r\n", True),
                    ("\x0b2026-12-20 18:00Z\x0c", True),
                    ("2026-12-20\t18:00Z", False),
                    ("\u00a02026-12-20T18:00Z", False),
                )):
                    _ws_id = f"r16_ws_race_{_ws_idx}"
                    _ws_coord = f"coord:r16:ws:{_ws_idx}"
                    orig_gq(
                        "CREATE (w:Event {id:$eid, eventId:$eid, snapshotCoordinate:$c, sourceRevision:1, observedAt:'2026-12-20T08:00:00Z', status:'live'})",
                        params={"eid": _ws_id, "c": _ws_coord},
                    )
                    _ws_box = {"done": False}

                    def _inject_ws(cypher, *a, _box=_ws_box, _target=_ws_id, _val=_ws_inj, **kw):
                        _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                        if not _box["done"] and "SET " in cypher and isinstance(_pa, dict) and _pa.get("eid") == _target:
                            _box["done"] = True
                            orig_gq("MATCH (e:Event {id:$eid}) SET e.observedAt = $v", params={"eid": _target, "v": _val})
                        return orig_gq(cypher, *a, **kw)

                    with mock.patch.object(raw_g, "query", side_effect=_inject_ws):
                        sdk._reconcile_pg_event_to_graph(
                            sdk._get_proj(), _ws_id, 1,
                            {"id": _ws_id, "eventId": _ws_id, "snapshotCoordinate": _ws_coord, "sourceRevision": 2, "observedAt": "2026-12-20T09:00:00Z", "status": "live"},
                            fencing_coordinate=_ws_coord,
                        )
                    assert _ws_box["done"] is True
                    _ws_after = dict(proj_g.ro_query("MATCH (e:Event {id:$eid}) RETURN properties(e)", params={"eid": _ws_id}).result_set[0][0])
                    assert _ws_after["observedAt"] == (_ws_inj if _ws_keep else "2026-12-20T09:00:00Z")

                # R16-8: R15 Code P1 #4 (same-ID repair monotonic sourceRevision, snapshotRunId, retractedByRunId + race).
                with mock.patch.object(rw, "record_dsn", return_value=None), mock.patch.object(sdk, "_pg_record_scope", return_value=None):
                    orig_gq(
                        "CREATE (rm:Event {id:'r16_rep_mono', eventId:'r16_rep_mono', snapshotCoordinate:'coord:r16:rm16', "
                        "sourceRevision:8, lastVerifiedSourceRevision:8, snapshotRunId:'run|sr=8', retractedByRunId:'ret|sr=8', status:'live', payloadHash:'hm16'})"
                    )
                    sdk._fenced_create_event(
                        "r16 rep mono", "measurement", _server_id="r16_rep_mono",
                        fencing_coordinate="coord:r16:rm16", fencing_revision=10, allow_same_id_repair=True,
                        sourceRevision=1, lastVerifiedSourceRevision=10, snapshotRunId="run|sr=1", retractedByRunId="ret|sr=1", payloadHash="hm16",
                    )
                    _rm_after = dict(proj_g.ro_query("MATCH (e:Event {id:'r16_rep_mono'}) RETURN properties(e)").result_set[0][0])
                    assert _rm_after["sourceRevision"] == 8 and _rm_after["lastVerifiedSourceRevision"] == 10
                    assert _rm_after["snapshotRunId"] == "run|sr=8" and _rm_after["retractedByRunId"] == "ret|sr=8"

                    orig_gq(
                        "CREATE (rmr:Event {id:'r16_rep_mono_race', eventId:'r16_rep_mono_race', snapshotCoordinate:'coord:r16:rmr16', "
                        "sourceRevision:1, lastVerifiedSourceRevision:1, snapshotRunId:'run|sr=1', retractedByRunId:'ret|sr=1', status:'live', payloadHash:'hmr16'})"
                    )
                    _rmr_box = {"done": False}

                    def _inject_rmr(cypher, *a, **kw):
                        _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                        if not _rmr_box["done"] and "RETURN count(e)" in cypher and isinstance(_pa, dict) and _pa.get("eid") == "r16_rep_mono_race":
                            _rmr_box["done"] = True
                            orig_gq("MATCH (e:Event {id:'r16_rep_mono_race'}) SET e.sourceRevision = 8, e.snapshotRunId = 'run|sr=8', e.retractedByRunId = 'ret|sr=8'")
                        return orig_gq(cypher, *a, **kw)

                    with mock.patch.object(raw_g, "query", side_effect=_inject_rmr):
                        sdk._fenced_create_event(
                            "r16 rep mono race", "measurement", _server_id="r16_rep_mono_race",
                            fencing_coordinate="coord:r16:rmr16", fencing_revision=10, allow_same_id_repair=True,
                            sourceRevision=1, lastVerifiedSourceRevision=10, snapshotRunId="run|sr=1", retractedByRunId="ret|sr=1", payloadHash="hmr16",
                        )
                    assert _rmr_box["done"] is True
                    _rmr_after = dict(proj_g.ro_query("MATCH (e:Event {id:'r16_rep_mono_race'}) RETURN properties(e)").result_set[0][0])
                    assert _rmr_after["sourceRevision"] == 8 and _rmr_after["lastVerifiedSourceRevision"] == 10
                    assert _rmr_after["snapshotRunId"] == "run|sr=8" and _rmr_after["retractedByRunId"] == "ret|sr=8"

                # ── R17: R16 Code (3 P1) + R16 Test (6 mutation gaps) closure ──
                # R17-1 (R16 Test #1): PG raw JSONB status stripping when incoming carries terminal eventStatus + status='live'.
                _cur_sn.execute("INSERT INTO public.node_identity (org_id, graph_id, node_label, node_key) VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING", (ORG_A, pg_graph, "Event", "r17_pg_st_strip"))
                _cur_sn.execute(
                    "INSERT INTO public.event (org_id, graph_id, node_key, id, event_id, event_status, props) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s::jsonb) ON CONFLICT (org_id, graph_id, node_key) DO NOTHING",
                    (ORG_A, pg_graph, "r17_pg_st_strip", "r17_pg_st_strip", "r17_pg_st_strip", "retracted", json.dumps({"id": "r17_pg_st_strip", "eventId": "r17_pg_st_strip", "snapshotCoordinate": "coord:r17:st", "sourceRevision": 1, "status": "retracted"})),
                )
                pg_tx.commit()
                _r16_exec_plan([
                    {"type": "EventRecorded", "id": "r17_pg_st_strip", "eventId": "r17_pg_st_strip", "eventKind": "measurement", "snapshotCoordinate": "coord:r17:st", "sourceRevision": 2, "eventStatus": "retracted", "status": "live", "note": "pg_st_ok"},
                ])
                _cur_sn.execute("SELECT props FROM public.event WHERE org_id=%s AND graph_id=%s AND node_key=%s", (ORG_A, pg_graph, "r17_pg_st_strip"))
                _r17_st_raw_row = _cur_sn.fetchone()
                _r17_st_raw_d = _r17_st_raw_row["props"] if isinstance(_r17_st_raw_row, dict) else _r17_st_raw_row[0]
                if isinstance(_r17_st_raw_d, str):
                    _r17_st_raw_d = json.loads(_r17_st_raw_d)
                assert _r17_st_raw_d["status"] == "retracted" and _r17_st_raw_d["note"] == "pg_st_ok"

                # R17-2 (R16 Code P1 #1): analytic connector treats eventStatus-only terminal Events as non-live.
                from tortoise.connectors.analytic_base import (
                    _find_live_event_by_origin_key as _find_live_ok_r17,
                )

                _r17_es_key = SnapshotKey(
                    connector_id=feed.connector_id,
                    metric_key="r17_es_only",
                    window_start="2026-12-01T00:00:00Z",
                    window_end="2026-12-02T00:00:00Z",
                    definition_version="v1",
                    logical_source_key=feed.logical_source_key,
                    config_generation=1,
                )
                _r17_es_coord = _r17_es_key.coordinate()
                _r17_es_eid8 = _r17_es_key.event_id(8)
                _r17_es_ok = "origin:r17:es_only"
                orig_gq(
                    "CREATE (es:Event {id:$eid, eventId:$eid, snapshotCoordinate:$c, originKey:$ok, sourceRevision:8, eventStatus:'retracted'})",
                    params={"eid": _r17_es_eid8, "c": _r17_es_coord, "ok": _r17_es_ok},
                )
                with mock.patch.object(rw, "record_dsn", return_value=None), mock.patch.object(sdk, "_pg_record_scope", return_value=None):
                    assert _find_live_ok_r17(sdk, _r17_es_ok) is None
                    assert feed._is_event_live({"id": _r17_es_eid8, "eventStatus": "retracted"}) is False
                    assert feed._live_reading_props(_r17_es_coord) is None
                    _no_snap_sdk_r17 = type("_NoSnapSdkR17", (), {"_get_proj": staticmethod(sdk._get_proj)})()
                    with mock.patch.object(feed, "sdk", _no_snap_sdk_r17):
                        assert feed._live_reading_props(_r17_es_coord) is None
                        assert feed._next_unused_event_revision(_r17_es_key, 8, allow_live_coordinate=False) == 9
                    assert feed.find_live_reading_for_key(_r17_es_key) is None
                    assert feed._next_unused_event_revision(_r17_es_key, 8, allow_live_coordinate=False) == 9

                # R17-3 (R16 Test #3 + R16 Code P1 #2): concurrent Cypher eventStatus='retracted' races across every atomic guard.
                with mock.patch.object(rw, "record_dsn", return_value=None), mock.patch.object(sdk, "_pg_record_scope", return_value=None):
                    # 3a) _fenced_update_event (strict_lt)
                    orig_gq("CREATE (u:Event {id:'r17_cy_u', eventId:'r17_cy_u', snapshotCoordinate:'coord:r17:cyu', sourceRevision:1, status:'live'})")
                    _cy_u_box = {"done": False}

                    def _inj_cy_u(cypher, *a, **kw):
                        _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                        if not _cy_u_box["done"] and "MATCH (n:Event" in cypher and "SET " in cypher and isinstance(_pa, dict) and _pa.get("id") == "r17_cy_u":
                            _cy_u_box["done"] = True
                            orig_gq("MATCH (e:Event {id:'r17_cy_u'}) SET e.eventStatus = 'retracted'")
                        return orig_gq(cypher, *a, **kw)

                    with mock.patch.object(raw_g, "query", side_effect=_inj_cy_u), pytest.raises(StaleSourceRevisionError):
                        sdk._fenced_update_event("r17_cy_u", fencing_coordinate="coord:r17:cyu", fencing_revision=2, fencing_mode="strict_lt", note="bad_cy_u")
                    assert _cy_u_box["done"] is True
                    _cy_u_after = dict(proj_g.ro_query("MATCH (e:Event {id:'r17_cy_u'}) RETURN properties(e)").result_set[0][0])
                    assert _cy_u_after["eventStatus"] == "retracted" and "note" not in _cy_u_after

                    # 3b) _fenced_create_event (allow_same_id_repair=True, atomic single guarded statement RETURN count(e))
                    orig_gq("CREATE (rp:Event {id:'r17_cy_rp', eventId:'r17_cy_rp', name:'orig_cy_rp', snapshotCoordinate:'coord:r17:cyrp', sourceRevision:1, status:'live', payloadHash:'hrp17'})")
                    _cy_rp_before = dict(proj_g.ro_query("MATCH (e:Event {id:'r17_cy_rp'}) RETURN properties(e)").result_set[0][0])
                    _cy_rp_box = {"done": False}

                    def _inj_cy_rp(cypher, *a, **kw):
                        _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                        if not _cy_rp_box["done"] and "RETURN count(e)" in cypher and isinstance(_pa, dict) and _pa.get("eid") == "r17_cy_rp":
                            _cy_rp_box["done"] = True
                            orig_gq("MATCH (e:Event {id:'r17_cy_rp'}) SET e.eventStatus = 'retracted'")
                        return orig_gq(cypher, *a, **kw)

                    with mock.patch.object(raw_g, "query", side_effect=_inj_cy_rp), pytest.raises(StaleSourceRevisionError, match="stale_graph_fenced_repair"):
                        sdk._fenced_create_event("r17 cy rp", "measurement", _server_id="r17_cy_rp", fencing_coordinate="coord:r17:cyrp", fencing_revision=2, allow_same_id_repair=True, payloadHash="hrp17", startedAt="2099-01-01T00:00:00Z", note="bad_cy_rp")
                    assert _cy_rp_box["done"] is True
                    _cy_rp_after = dict(proj_g.ro_query("MATCH (e:Event {id:'r17_cy_rp'}) RETURN properties(e)").result_set[0][0])
                    assert _cy_rp_after == {**_cy_rp_before, "eventStatus": "retracted"}

                    # 3b2) retire_predecessor (_succ_live_expr), compensate_orphan (_pred_live_expr & _live_expr), exclusive_create (_other_live_expr)
                    orig_gq(
                        "CREATE (rp_p:Event {id:'r17_cy_ret_p', eventId:'r17_cy_ret_p', snapshotCoordinate:'coord:r17:cyret', sourceRevision:1, status:'live'}), "
                        "(rp_s:Event {id:'r17_cy_ret_s', eventId:'r17_cy_ret_s', snapshotCoordinate:'coord:r17:cyret', sourceRevision:2, status:'live'})"
                    )
                    _cy_ret_box = {"done": False}

                    def _inj_cy_ret(cypher, *a, **kw):
                        _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                        if not _cy_ret_box["done"] and "WITH n, count(succ) AS succ_live_cnt" in cypher and isinstance(_pa, dict) and _pa.get("id") == "r17_cy_ret_p":
                            _cy_ret_box["done"] = True
                            orig_gq("MATCH (s:Event {id:'r17_cy_ret_s'}) SET s.eventStatus = 'retracted'")
                        return orig_gq(cypher, *a, **kw)

                    with mock.patch.object(raw_g, "query", side_effect=_inj_cy_ret), pytest.raises(StaleSourceRevisionError):
                        sdk._fenced_update_event(
                            "r17_cy_ret_p", fencing_coordinate="coord:r17:cyret", fencing_revision=2,
                            fencing_mode="retire_predecessor", successor_id="r17_cy_ret_s",
                            status="superseded", supersededBy="r17_cy_ret_s",
                        )
                    assert _cy_ret_box["done"] is True
                    assert dict(proj_g.ro_query("MATCH (e:Event {id:'r17_cy_ret_p'}) RETURN properties(e)").result_set[0][0])["status"] == "live"

                    orig_gq(
                        "CREATE (co1_p:Event {id:'r17_cy_co1_p', eventId:'r17_cy_co1_p', snapshotCoordinate:'coord:r17:cyco1', sourceRevision:1, status:'live'}), "
                        "(co1_o:Event {id:'r17_cy_co1_o', eventId:'r17_cy_co1_o', snapshotCoordinate:'coord:r17:cyco1', sourceRevision:2, status:'live', supersedesEventId:'r17_cy_co1_p'})"
                    )
                    _cy_co1_box = {"done": False}

                    def _inj_cy_co1(cypher, *a, **kw):
                        _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                        if not _cy_co1_box["done"] and "WITH n, adopted_cnt, count(pred) AS pred_live_cnt" in cypher and isinstance(_pa, dict) and _pa.get("id") == "r17_cy_co1_o":
                            _cy_co1_box["done"] = True
                            orig_gq("MATCH (p:Event {id:'r17_cy_co1_p'}) SET p.eventStatus = 'retracted'")
                        return orig_gq(cypher, *a, **kw)

                    with mock.patch.object(raw_g, "query", side_effect=_inj_cy_co1), pytest.raises(StaleSourceRevisionError):
                        sdk._fenced_update_event(
                            "r17_cy_co1_o", fencing_coordinate="coord:r17:cyco1", fencing_revision=2,
                            fencing_mode="compensate_orphan", status="retracted",
                        )
                    assert _cy_co1_box["done"] is True
                    assert dict(proj_g.ro_query("MATCH (e:Event {id:'r17_cy_co1_o'}) RETURN properties(e)").result_set[0][0])["status"] == "live"

                    orig_gq("CREATE (co2_o:Event {id:'r17_cy_co2_o', eventId:'r17_cy_co2_o', snapshotCoordinate:'coord:r17:cyco2', sourceRevision:2, status:'live'})")
                    _cy_co2_box = {"done": False}

                    def _inj_cy_co2(cypher, *a, **kw):
                        _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                        if not _cy_co2_box["done"] and "OPTIONAL MATCH (adopter:Event)" in cypher and isinstance(_pa, dict) and _pa.get("id") == "r17_cy_co2_o":
                            _cy_co2_box["done"] = True
                            orig_gq("MATCH (o:Event {id:'r17_cy_co2_o'}) SET o.eventStatus = 'retracted'")
                        return orig_gq(cypher, *a, **kw)

                    with mock.patch.object(raw_g, "query", side_effect=_inj_cy_co2), pytest.raises(StaleSourceRevisionError):
                        sdk._fenced_update_event(
                            "r17_cy_co2_o", fencing_coordinate="coord:r17:cyco2", fencing_revision=2,
                            fencing_mode="compensate_orphan", status="retracted", note="bad_co2",
                        )
                    assert _cy_co2_box["done"] is True
                    _cy_co2_after = dict(proj_g.ro_query("MATCH (e:Event {id:'r17_cy_co2_o'}) RETURN properties(e)").result_set[0][0])
                    assert _cy_co2_after["eventStatus"] == "retracted" and "note" not in _cy_co2_after

                    orig_gq("CREATE (ec_o:Event {id:'r17_cy_other', eventId:'r17_cy_other', snapshotCoordinate:'coord:r17:cyec_o', sourceRevision:1, eventStatus:'retracted'})")
                    sdk._fenced_create_event("r17 cy new", "measurement", _server_id="r17_cy_new", fencing_coordinate="coord:r17:cyec_o", fencing_revision=2, status="live")
                    assert proj_g.ro_query("MATCH (e:Event {id:'r17_cy_new'}) RETURN count(e)").result_set[0][0] == 1

                    # 3c) _fenced_create_event (exclusive_create with supersedes_id=)
                    orig_gq("CREATE (pr:Event {id:'r17_cy_pred', eventId:'r17_cy_pred', snapshotCoordinate:'coord:r17:cyec', sourceRevision:1, status:'live'})")
                    _cy_ec_box = {"done": False}

                    def _inj_cy_ec(cypher, *a, **kw):
                        _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                        if not _cy_ec_box["done"] and "WITH same_cnt, count(pred)" in cypher and isinstance(_pa, dict) and _pa.get("eid") == "r17_cy_succ":
                            _cy_ec_box["done"] = True
                            orig_gq("MATCH (p:Event {id:'r17_cy_pred'}) SET p.eventStatus = 'retracted'")
                        return orig_gq(cypher, *a, **kw)

                    with mock.patch.object(raw_g, "query", side_effect=_inj_cy_ec), pytest.raises(StaleSourceRevisionError):
                        sdk._fenced_create_event("r17 cy succ", "measurement", _server_id="r17_cy_succ", fencing_coordinate="coord:r17:cyec", fencing_revision=2, supersedesEventId="r17_cy_pred", status="live")
                    assert _cy_ec_box["done"] is True
                    assert proj_g.ro_query("MATCH (e:Event {id:'r17_cy_succ'}) RETURN count(e)").result_set[0][0] == 0

                    # 3d) _reconcile_pg_event_to_graph live reconcile
                    orig_gq("CREATE (rc:Event {id:'r17_cy_rc', eventId:'r17_cy_rc', snapshotCoordinate:'coord:r17:cyrc', sourceRevision:1, status:'live'})")
                    _cy_rc_box = {"done": False}

                    def _inj_cy_rc(cypher, *a, **kw):
                        _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                        if not _cy_rc_box["done"] and "SET " in cypher and isinstance(_pa, dict) and _pa.get("eid") == "r17_cy_rc":
                            _cy_rc_box["done"] = True
                            orig_gq("MATCH (e:Event {id:'r17_cy_rc'}) SET e.eventStatus = 'retracted'")
                        return orig_gq(cypher, *a, **kw)

                    with mock.patch.object(raw_g, "query", side_effect=_inj_cy_rc):
                        sdk._reconcile_pg_event_to_graph(
                            sdk._get_proj(), "r17_cy_rc", 1,
                            {"id": "r17_cy_rc", "eventId": "r17_cy_rc", "snapshotCoordinate": "coord:r17:cyrc", "sourceRevision": 2, "status": "live", "note": "bad_cy_rc"},
                            fencing_coordinate="coord:r17:cyrc",
                        )
                    assert _cy_rc_box["done"] is True
                    _cy_rc_after = dict(proj_g.ro_query("MATCH (e:Event {id:'r17_cy_rc'}) RETURN properties(e)").result_set[0][0])
                    assert _cy_rc_after["eventStatus"] == "retracted" and "note" not in _cy_rc_after

                    # 3e) R16 Code P1 #2: edges.py:3695 (MERGE references) & entities.py:9687 (DELETE r) under concurrent eventStatus='retracted'.
                    from tortoise import sdk as _sdk_mod_r17

                    orig_gq(
                        "CREATE (so:Source {id:'r17_src_old', url:'https://example.com/r17_old', sourceKind:'connector'}), "
                        "(sn:Source {id:'r17_src_new', url:'https://example.com/r17_new', sourceKind:'connector'}), "
                        "(pe:Event {id:'r17_prov_ev', eventId:'r17_prov_ev', snapshotCoordinate:'coord:r17:prov', sourceRevision:8, status:'live', payloadHash:'hp17'}), "
                        "(so)-[:references]->(pe)"
                    )
                    _prov_fence = {"event_id": "r17_prov_ev", "fencing_coordinate": "coord:r17:prov", "fencing_revision": 10, "allow_same_id_repair": True}
                    _prov_m_box = {"done": False}

                    def _inj_prov_merge(cypher, *a, **kw):
                        _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                        if not _prov_m_box["done"] and "MERGE (s)-[r:references]->(e)" in cypher and isinstance(_pa, dict) and _pa.get("eid") == "r17_prov_ev":
                            _prov_m_box["done"] = True
                            orig_gq("MATCH (e:Event {id:'r17_prov_ev'}) SET e.eventStatus = 'retracted'")
                        return orig_gq(cypher, *a, **kw)

                    _tok_pm = _sdk_mod_r17._analytic_cache_apply_fence.set(_prov_fence)
                    try:
                        with mock.patch.object(raw_g, "query", side_effect=_inj_prov_merge):
                            sdk._get_proj().link_source_to_event("https://example.com/r17_new", "r17_prov_ev")
                    finally:
                        _sdk_mod_r17._analytic_cache_apply_fence.reset(_tok_pm)
                    assert _prov_m_box["done"] is True
                    assert sorted(
                        r[0] for r in proj_g.ro_query("MATCH (s:Source)-[:references]->(e:Event {id:'r17_prov_ev'}) RETURN s.id").result_set
                    ) == ["r17_src_old"]

                    orig_gq("MATCH (e:Event {id:'r17_prov_ev'}) REMOVE e.eventStatus")
                    _prov_d_box = {"done": False}

                    def _inj_prov_del(cypher, *a, **kw):
                        _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                        if not _prov_d_box["done"] and "DELETE r" in cypher and isinstance(_pa, dict) and _pa.get("eid") == "r17_prov_ev":
                            _prov_d_box["done"] = True
                            orig_gq("MATCH (e:Event {id:'r17_prov_ev'}) SET e.eventStatus = 'retracted'")
                        return orig_gq(cypher, *a, **kw)

                    _tok_pd = _sdk_mod_r17._analytic_cache_apply_fence.set(_prov_fence)
                    try:
                        with mock.patch.object(raw_g, "query", side_effect=_inj_prov_del):
                            sdk._get_proj()._materialize_connector_source(
                                {"sourceKind": "connector", "sourceUrl": "https://example.com/r17_new"},
                                "r17_prov_ev",
                            )
                    finally:
                        _sdk_mod_r17._analytic_cache_apply_fence.reset(_tok_pd)
                    assert _prov_d_box["done"] is True
                    _prov_refs_after = sorted(
                        r[0] for r in proj_g.ro_query("MATCH (s:Source)-[:references]->(e:Event {id:'r17_prov_ev'}) RETURN s.id").result_set
                    )
                    assert "r17_src_old" in _prov_refs_after

                    # 3f) R17-5a (R16 Test #5 - entities.py live _upsert_event terminal preservation guards)
                    sdk._get_proj()._upsert_event({"id": "r17_g_ev_keep_es", "eventId": "r17_g_ev_keep_es", "eventKind": "measurement", "snapshotCoordinate": "coord:r17:ges", "sourceRevision": 1, "eventStatus": "retracted"})
                    sdk._get_proj()._upsert_event({"id": "r17_g_ev_keep_es", "eventId": "r17_g_ev_keep_es", "eventKind": "measurement", "snapshotCoordinate": "coord:r17:ges", "sourceRevision": 2, "eventStatus": "pending", "status": "retracted", "note": "ges_ok"})
                    _ges_p = dict(proj_g.ro_query("MATCH (e:Event {id:'r17_g_ev_keep_es'}) RETURN properties(e)").result_set[0][0])
                    assert _ges_p["eventStatus"] == "retracted" and _ges_p["note"] == "ges_ok"

                    sdk._get_proj()._upsert_event({"id": "r17_g_ev_keep_st", "eventId": "r17_g_ev_keep_st", "eventKind": "measurement", "snapshotCoordinate": "coord:r17:gst", "sourceRevision": 1, "status": "retracted"})
                    sdk._get_proj()._upsert_event({"id": "r17_g_ev_keep_st", "eventId": "r17_g_ev_keep_st", "eventKind": "measurement", "snapshotCoordinate": "coord:r17:gst", "sourceRevision": 2, "status": "live", "eventStatus": "retracted", "note": "gst_ok"})
                    _gst_p = dict(proj_g.ro_query("MATCH (e:Event {id:'r17_g_ev_keep_st'}) RETURN properties(e)").result_set[0][0])
                    assert _gst_p["status"] == "retracted" and _gst_p["note"] == "gst_ok"

                    # 3g) R17-7 (R16 Test #6): non-positive revision guard across repair, reconcile, and _upsert_event.
                    orig_gq("CREATE (np1:Event {id:'r17_np_rep', eventId:'r17_np_rep', snapshotCoordinate:'coord:r17:np1', sourceRevision:8, lastVerifiedSourceRevision:8, status:'live', payloadHash:'hnp1'})")
                    sdk._fenced_create_event(
                        "r17 np rep", "measurement", _server_id="r17_np_rep",
                        fencing_coordinate="coord:r17:np1", fencing_revision=10, allow_same_id_repair=True,
                        sourceRevision=0, lastVerifiedSourceRevision=10, payloadHash="hnp1",
                    )
                    _np1_p = dict(proj_g.ro_query("MATCH (e:Event {id:'r17_np_rep'}) RETURN properties(e)").result_set[0][0])
                    assert _np1_p["sourceRevision"] == 8 and _np1_p["lastVerifiedSourceRevision"] == 10

                    orig_gq("CREATE (np2:Event {id:'r17_np_rc', eventId:'r17_np_rc', snapshotCoordinate:'coord:r17:np2', sourceRevision:8, lastVerifiedSourceRevision:8, status:'live'})")
                    sdk._reconcile_pg_event_to_graph(
                        sdk._get_proj(), "r17_np_rc", 8,
                        {"id": "r17_np_rc", "eventId": "r17_np_rc", "snapshotCoordinate": "coord:r17:np2", "sourceRevision": 0, "lastVerifiedSourceRevision": 10, "status": "live"},
                        fencing_coordinate="coord:r17:np2",
                    )
                    _np2_p = dict(proj_g.ro_query("MATCH (e:Event {id:'r17_np_rc'}) RETURN properties(e)").result_set[0][0])
                    assert _np2_p["sourceRevision"] == 8 and _np2_p["lastVerifiedSourceRevision"] == 10

                    sdk._get_proj()._upsert_event({"id": "r17_np_up", "eventId": "r17_np_up", "eventKind": "measurement", "snapshotCoordinate": "coord:r17:np3", "sourceRevision": 8, "lastVerifiedSourceRevision": 8, "status": "live"})
                    sdk._get_proj()._upsert_event({"id": "r17_np_up", "eventId": "r17_np_up", "eventKind": "measurement", "snapshotCoordinate": "coord:r17:np3", "sourceRevision": 0, "lastVerifiedSourceRevision": 10, "status": "live"})
                    _np3_p = dict(proj_g.ro_query("MATCH (e:Event {id:'r17_np_up'}) RETURN properties(e)").result_set[0][0])
                    assert _np3_p["sourceRevision"] == 8 and _np3_p["lastVerifiedSourceRevision"] == 10

                # R17-4, R17-5b, R17-6 (R16 Test #4/#5 + R16 Code P1 #3): Graph rebuild coverage.
                _r17_reb_recs = [
                    {"type": "ConceptSchemeUpserted", "id": "cs_r17_ek", "slug": "core:r17_event_kinds", "role": "kind", "governance_mode": "open", "title": "R17 Event Kinds"},
                    {"type": "ConceptCreated", "id": "r16_kind_orig", "scheme_id": "cs_r17_ek", "slug": "r16-orig", "pref_label": "r16_kind_orig", "origin": "runtime"},
                    {"type": "ConceptCreated", "id": "r16_kind_stale", "scheme_id": "cs_r17_ek", "slug": "r16-stale", "pref_label": "r16_kind_stale", "origin": "runtime"},
                    {"type": "EventRecorded", "id": "r17_in_evst_ev", "eventId": "r17_in_evst_ev", "eventKind": "measurement", "snapshotCoordinate": "coord:r17:ie", "sourceRevision": 5, "status": "retracted"},
                    {"type": "EventRecorded", "id": "r17_in_evst_ev", "eventId": "r17_in_evst_ev", "eventKind": "measurement", "snapshotCoordinate": "coord:r17:ie", "sourceRevision": 9, "eventStatus": "retracted", "note": "in_ev_ok"},
                    {"type": "EventRecorded", "id": "r17_in_evst_mut", "eventId": "r17_in_evst_mut", "eventKind": "measurement", "snapshotCoordinate": "coord:r17:im", "sourceRevision": 5, "status": "retracted"},
                    {"type": "EntityMutated", "op": "revise", "label": "Event", "id": "r17_in_evst_mut", "state": {"sourceRevision": 9, "eventStatus": "retracted", "note": "in_mut_ok"}},
                    {"type": "EventRecorded", "id": "r17_g_mut_keep_es", "eventId": "r17_g_mut_keep_es", "eventKind": "measurement", "snapshotCoordinate": "coord:r17:gmes", "sourceRevision": 1, "eventStatus": "retracted"},
                    {"type": "EntityMutated", "op": "revise", "label": "Event", "id": "r17_g_mut_keep_es", "state": {"sourceRevision": 2, "eventStatus": "pending", "status": "retracted", "note": "gmes_ok"}},
                    {"type": "EventRecorded", "id": "r17_g_mut_keep_st", "eventId": "r17_g_mut_keep_st", "eventKind": "measurement", "snapshotCoordinate": "coord:r17:gmst", "sourceRevision": 1, "status": "retracted"},
                    {"type": "EntityMutated", "op": "revise", "label": "Event", "id": "r17_g_mut_keep_st", "state": {"sourceRevision": 2, "status": "live", "eventStatus": "retracted", "note": "gmst_ok"}},
                    {"type": "EventRecorded", "id": "r17_obs_kind", "eventId": "r17_obs_kind", "eventKind": "measurement", "snapshotCoordinate": "coord:r17:okind", "sourceRevision": 8, "status": "retracted", "eventStatus": "retracted", "observedAt": "2026-12-20T08:00:00Z", "kindConceptId": "r16_kind_orig"},
                    {"type": "EntityMutated", "op": "revise", "label": "Event", "id": "r17_obs_kind", "state": {"sourceRevision": 1, "status": "live", "eventStatus": "RETRACTED", "observedAt": "2026-12-20T09:00:00Z", "kindConceptId": "r16_kind_stale"}},
                ]
                _r17_log = EventLog(tmp_path / "r17_reb.jsonl")
                for _rr in _r17_reb_recs:
                    _r17_log.append(_rr)
                _reb_r17 = sdk_factory()
                try:
                    _reb_r17._get_proj().rebuild(_r17_log, confirm_destructive=True)
                    _g_ie = dict(_reb_r17._get_proj().g.ro_query("MATCH (e:Event {id:'r17_in_evst_ev'}) RETURN properties(e)").result_set[0][0])
                    assert _g_ie["sourceRevision"] == 9 and _g_ie["note"] == "in_ev_ok"
                    _g_im = dict(_reb_r17._get_proj().g.ro_query("MATCH (e:Event {id:'r17_in_evst_mut'}) RETURN properties(e)").result_set[0][0])
                    assert _g_im["sourceRevision"] == 9 and _g_im["note"] == "in_mut_ok"
                    _g_gmes = dict(_reb_r17._get_proj().g.ro_query("MATCH (e:Event {id:'r17_g_mut_keep_es'}) RETURN properties(e)").result_set[0][0])
                    assert _g_gmes["eventStatus"] == "retracted" and _g_gmes["note"] == "gmes_ok"
                    _g_gmst = dict(_reb_r17._get_proj().g.ro_query("MATCH (e:Event {id:'r17_g_mut_keep_st'}) RETURN properties(e)").result_set[0][0])
                    assert _g_gmst["status"] == "retracted" and _g_gmst["note"] == "gmst_ok"
                    _g_ok = dict(_reb_r17._get_proj().g.ro_query("MATCH (e:Event {id:'r17_obs_kind'}) RETURN properties(e)").result_set[0][0])
                    assert _g_ok["sourceRevision"] == 8 and _g_ok["observedAt"] == "2026-12-20T09:00:00Z"
                    assert _g_ok["status"] == "retracted" and _g_ok["eventStatus"] == "retracted"
                    assert _g_ok["kindConceptId"] == "r16_kind_orig"
                    assert sorted(
                        r[0] for r in _reb_r17._get_proj().g.ro_query("MATCH (e:Event {id:'r17_obs_kind'})-[:HAS_KIND]->(c:Concept) RETURN c.id").result_set
                    ) == ["r16_kind_orig"]
                finally:
                    _reb_r17.close()

                # ── R18: R17 Code P1 #2 (rejected EventRecorded suppresses inline & deferred aboutLinks) + P2 (provenance coordinate guard) ──
                _r18_ab_recs = [
                    {"type": "ObjectRegistered", "id": "r18_ind_new", "name": "R18 Ind New", "objectKind": "indicator", "slug": "r18-ind-new"},
                    {"type": "ObjectRegistered", "id": "r18_ind_stale", "name": "R18 Ind Stale", "objectKind": "indicator", "slug": "r18-ind-stale"},
                    {"type": "EventRecorded", "id": "r18_ab_ev", "eventId": "r18_ab_ev", "eventKind": "measurement", "snapshotCoordinate": "coord:r18:ab", "sourceRevision": 9, "status": "live", "aboutLinks": [{"rel": "aboutObject", "how": "id", "targets": ["r18_ind_new"]}]},
                    {"type": "EventRecorded", "id": "r18_ab_ev", "eventId": "r18_ab_ev", "eventKind": "measurement", "snapshotCoordinate": "coord:r18:ab", "sourceRevision": 2, "status": "live", "aboutLinks": [{"rel": "aboutObject", "how": "id", "targets": ["r18_ind_stale"]}]},
                ]
                _r18_log = EventLog(tmp_path / "r18_ab.jsonl")
                for _ar in _r18_ab_recs:
                    _r18_log.append(_ar)
                _reb_r18 = sdk_factory()
                try:
                    _reb_r18._get_proj().rebuild(_r18_log, confirm_destructive=True)
                    assert sorted(
                        r[0] for r in _reb_r18._get_proj().g.ro_query("MATCH (e:Event {id:'r18_ab_ev'})-[:aboutObject]->(o:Object) RETURN o.id").result_set
                    ) == ["r18_ind_new"]
                    # Direct inline apply() also suppresses aboutLinks when EventRecorded is rejected.
                    _r18_rej_flag = [False]
                    _reb_r18._get_proj().apply(_r18_ab_recs[-1], about_links_deferred=False, _event_rejected=_r18_rej_flag)
                    assert _r18_rej_flag[0] is True
                    assert sorted(
                        r[0] for r in _reb_r18._get_proj().g.ro_query("MATCH (e:Event {id:'r18_ab_ev'})-[:aboutObject]->(o:Object) RETURN o.id").result_set
                    ) == ["r18_ind_new"]
                    # Direct _upsert_event _rejected flag.
                    _r18_up_rej = [False]
                    assert _reb_r18._get_proj()._upsert_event(_r18_ab_recs[-1], _rejected=_r18_up_rej) is None
                    assert _r18_up_rej[0] is True
                finally:
                    _reb_r18.close()

                # R18-2 (R17 Code P2): provenance MERGE and DELETE both enforce fencing_coordinate.
                from tortoise import sdk as _sdk_mod_r18

                with mock.patch.object(rw, "record_dsn", return_value=None), mock.patch.object(sdk, "_pg_record_scope", return_value=None):
                    orig_gq(
                        "CREATE (so18:Source {id:'r18_src_old', url:'https://example.com/r18_old', sourceKind:'connector'}), "
                        "(sn18:Source {id:'r18_src_new', url:'https://example.com/r18_new', sourceKind:'connector'}), "
                        "(pe18:Event {id:'r18_prov_ev', eventId:'r18_prov_ev', snapshotCoordinate:'coord:r18:prov', sourceRevision:8, status:'live', payloadHash:'hp18'}), "
                        "(so18)-[:references]->(pe18)"
                    )
                    _prov_fence18 = {"event_id": "r18_prov_ev", "fencing_coordinate": "coord:r18:prov", "fencing_revision": 10, "allow_same_id_repair": True}
                    _p18_m_box = {"done": False}

                    def _inj_p18_merge(cypher, *a, **kw):
                        _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                        if not _p18_m_box["done"] and "MERGE (s)-[r:references]->(e)" in cypher and isinstance(_pa, dict) and _pa.get("eid") == "r18_prov_ev":
                            _p18_m_box["done"] = True
                            orig_gq("MATCH (e:Event {id:'r18_prov_ev'}) SET e.snapshotCoordinate = 'coord:r18:other'")
                        return orig_gq(cypher, *a, **kw)

                    _tok_p18m = _sdk_mod_r18._analytic_cache_apply_fence.set(_prov_fence18)
                    try:
                        with mock.patch.object(raw_g, "query", side_effect=_inj_p18_merge):
                            sdk._get_proj().link_source_to_event("https://example.com/r18_new", "r18_prov_ev")
                    finally:
                        _sdk_mod_r18._analytic_cache_apply_fence.reset(_tok_p18m)
                    assert _p18_m_box["done"] is True
                    assert sorted(
                        r[0] for r in proj_g.ro_query("MATCH (s:Source)-[:references]->(e:Event {id:'r18_prov_ev'}) RETURN s.id").result_set
                    ) == ["r18_src_old"]

                    orig_gq("MATCH (e:Event {id:'r18_prov_ev'}) SET e.snapshotCoordinate = 'coord:r18:prov'")
                    _p18_d_box = {"done": False}

                    def _inj_p18_del(cypher, *a, **kw):
                        _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                        if not _p18_d_box["done"] and "DELETE r" in cypher and isinstance(_pa, dict) and _pa.get("eid") == "r18_prov_ev":
                            _p18_d_box["done"] = True
                            orig_gq("MATCH (e:Event {id:'r18_prov_ev'}) SET e.snapshotCoordinate = 'coord:r18:other'")
                        return orig_gq(cypher, *a, **kw)

                    _tok_p18d = _sdk_mod_r18._analytic_cache_apply_fence.set(_prov_fence18)
                    try:
                        with mock.patch.object(raw_g, "query", side_effect=_inj_p18_del):
                            sdk._get_proj()._materialize_connector_source(
                                {"sourceKind": "connector", "sourceUrl": "https://example.com/r18_new"},
                                "r18_prov_ev",
                            )
                    finally:
                        _sdk_mod_r18._analytic_cache_apply_fence.reset(_tok_p18d)
                    assert _p18_d_box["done"] is True
                    assert "r18_src_old" in sorted(
                        r[0] for r in proj_g.ro_query("MATCH (s:Source)-[:references]->(e:Event {id:'r18_prov_ev'}) RETURN s.id").result_set
                    )

                # ── R19: R18 Code P1 #1..#5, R18 Test #1 & #2, and Wave A R33 Code P2 #4 (\Z) ──
                from tortoise.connectors.analytic_base import (
                    _parse_run_source_revision as _parse_sr_r19,
                )

                # R19-0: \Z parity (trailing newline rejected).
                assert _parse_sr_r19("r|sr=9\n") == 0
                assert _parse_sr_r19("r|sr=9") == 9
                assert _parse_sr_r19("r|sr=09") == 0
                assert _parse_sr_r19("r|sr=9٢") == 0

                # R19-1 (R18 Test #2): multi-log replay_all suppresses stale aboutLinks on rejected EventRecorded.
                _r19_ab_dir = tmp_path / "r19_ab_logs"
                _r19_ab_dir.mkdir(exist_ok=True)
                _r19_ab_log = EventLog(_r19_ab_dir / "events.jsonl")
                for _ar in _r18_ab_recs:
                    _r19_ab_log.append(_ar)
                _reb_r19_all = sdk_factory()
                try:
                    _reb_r19_all._get_proj().rebuild_all(str(_r19_ab_dir), confirm_destructive=True)
                    assert sorted(
                        r[0] for r in _reb_r19_all._get_proj().g.ro_query("MATCH (e:Event {id:'r18_ab_ev'})-[:aboutObject]->(o:Object) RETURN o.id").result_set
                    ) == ["r18_ind_new"]
                finally:
                    _reb_r19_all.close()

                # R19-2 (R18 Test #1): successful same-ID repair uses ONE guarded Event write and persists base, extra, and mono props;
                # also accepts same-revision repair when peer is retracted with supersededBy == repair_eid.
                with mock.patch.object(rw, "record_dsn", return_value=None), mock.patch.object(sdk, "_pg_record_scope", return_value=None):
                    _r19_rep = _make_reading(
                        conn["id"], metric_key="m_r19_rep", indicator_slug="m_r19_rep",
                        value_props=quantity_props(20, unit="people", quantity_exponent=0),
                        payload_hash="hr19_1", logical_source_key="synthetic_feed:r8_sdk",
                    )
                    _r19_rep_id = _r19_rep.snapshot_key.event_id(6)
                    _r19_coord = _r19_rep.snapshot_key.coordinate()
                    _r19_old_id = _r19_rep.snapshot_key.event_id(5)
                    orig_gq(
                        "CREATE (po:Event {id:$oid, eventId:$oid, snapshotCoordinate:$c, status:'retracted', supersededBy:$eid, sourceRevision:6, lastVerifiedSourceRevision:6}), "
                        "(pe:Event {id:$eid, eventId:$eid, snapshotCoordinate:$c, status:'live', sourceRevision:5, payloadHash:'hr19_1', observedAt:'2026-12-20T10:00:00Z', snapshotRunId:'r19|sr=5'})",
                        params={"oid": _r19_old_id, "eid": _r19_rep_id, "c": _r19_coord},
                    )
                    _r19_writes: list[str] = []

                    def _spy_r19_rep(cypher, *a, **kw):
                        _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                        if (
                            isinstance(_pa, dict)
                            and _pa.get("eid") == _r19_rep_id
                            and "SET " in cypher
                            and "(e:Event {id: $eid})" in cypher
                        ):
                            _r19_writes.append(cypher)
                        return orig_gq(cypher, *a, **kw)

                    with mock.patch.object(raw_g, "query", side_effect=_spy_r19_rep):
                        sdk._fenced_create_event(
                            "r19 repair ok", "measurement", _server_id=_r19_rep_id,
                            fencing_coordinate=_r19_coord, fencing_revision=6,
                            allow_same_id_repair=True,
                            snapshotCoordinate=_r19_coord, sourceRevision=6, snapshotRunId="r19|sr=6",
                            payloadHash="hr19_1", definitionVersion="v1", admissionScope="org:default",
                            revision=6, startedAt="2026-12-20T09:00:00Z", observedAt="2026-12-20T11:00:00Z",
                            note="r19_extra_ok", quantityMinor=20, quantityExponent=0, unit="people",
                        )
                    assert len(_r19_writes) == 1
                    _r19_rep_p = dict(proj_g.ro_query("MATCH (e:Event {id:$eid}) RETURN properties(e)", params={"eid": _r19_rep_id}).result_set[0][0])
                    assert _r19_rep_p["startedAt"] == "2026-12-20T09:00:00Z"
                    assert _r19_rep_p["note"] == "r19_extra_ok"
                    assert _r19_rep_p["sourceRevision"] == 6
                    assert _r19_rep_p["observedAt"] == "2026-12-20T11:00:00Z"
                    assert _r19_rep_p["snapshotRunId"] == "r19|sr=6"

                    # R19-3 (R18 Code P1 #1): target disappears + concurrent rev-7 -> rev-6 repair rejected with ZERO Event created & journal rolled back.
                    _r19_dis = _make_reading(
                        conn["id"], metric_key="m_r19_dis", indicator_slug="m_r19_dis",
                        value_props=quantity_props(21, unit="people", quantity_exponent=0),
                        payload_hash="hr19_dis", logical_source_key="synthetic_feed:r8_sdk",
                    )
                    _r19_dis_id = _r19_dis.snapshot_key.event_id(6)
                    _r19_dis_coord = _r19_dis.snapshot_key.coordinate()
                    orig_gq(
                        "CREATE (e5:Event {id:$eid, eventId:$eid, snapshotCoordinate:$c, status:'live', sourceRevision:5, payloadHash:'hr19_dis'})",
                        params={"eid": _r19_dis_id, "c": _r19_dis_coord},
                    )
                    _r19_dis_box = {"done": False}

                    def _inj_r19_dis(cypher, *a, **kw):
                        _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                        if (
                            not _r19_dis_box["done"]
                            and isinstance(_pa, dict)
                            and _pa.get("eid") == _r19_dis_id
                            and "conflict_cnt = 0" in cypher
                            and "MATCH (e:Event {id: $eid})" in cypher
                        ):
                            _r19_dis_box["done"] = True
                            orig_gq("MATCH (e:Event {id:$eid}) DETACH DELETE e", params={"eid": _r19_dis_id})
                            orig_gq(
                                "CREATE (e7:Event {id:$oid, eventId:$oid, snapshotCoordinate:$c, status:'live', sourceRevision:7, lastVerifiedSourceRevision:7})",
                                params={"oid": _r19_dis.snapshot_key.event_id(7), "c": _r19_dis_coord},
                            )
                        return orig_gq(cypher, *a, **kw)

                    _j_r19_dis = (events_dir / "events.jsonl").read_text(encoding="utf-8").count("FencedWriteAborted")
                    with mock.patch.object(raw_g, "query", side_effect=_inj_r19_dis), pytest.raises(StaleSourceRevisionError, match="stale_graph_fenced_repair"):
                        sdk._fenced_create_event(
                            "r19 dis", "measurement", _server_id=_r19_dis_id,
                            fencing_coordinate=_r19_dis_coord, fencing_revision=6,
                            allow_same_id_repair=True,
                            snapshotCoordinate=_r19_dis_coord, sourceRevision=6, snapshotRunId="r19d|sr=6",
                            payloadHash="hr19_dis", definitionVersion="v1", admissionScope="org:default",
                            revision=6, observedAt="2026-12-20T12:00:00Z", note="must_not_exist",
                            quantityMinor=21, quantityExponent=0, unit="people",
                        )
                    assert _r19_dis_box["done"] is True
                    assert proj_g.ro_query("MATCH (e:Event {id:$eid}) RETURN count(e)", params={"eid": _r19_dis_id}).result_set[0][0] == 0
                    assert (events_dir / "events.jsonl").read_text(encoding="utf-8").count("FencedWriteAborted") >= _j_r19_dis + 1

                    # R19-4 (R18 Code P1 #2): target exists at rev 5 + concurrent rev-7 successor injected immediately before rev-6 repair MATCH.
                    _r19_suc = _make_reading(
                        conn["id"], metric_key="m_r19_suc", indicator_slug="m_r19_suc",
                        value_props=quantity_props(22, unit="people", quantity_exponent=0),
                        payload_hash="hr19_suc", logical_source_key="synthetic_feed:r8_sdk",
                    )
                    _r19_suc_id = _r19_suc.snapshot_key.event_id(6)
                    _r19_suc_coord = _r19_suc.snapshot_key.coordinate()
                    orig_gq(
                        "CREATE (e5:Event {id:$eid, eventId:$eid, snapshotCoordinate:$c, status:'live', sourceRevision:5, payloadHash:'hr19_suc', note:'orig_r5'})",
                        params={"eid": _r19_suc_id, "c": _r19_suc_coord},
                    )
                    _r19_suc_box = {"done": False}

                    def _inj_r19_succ(cypher, *a, **kw):
                        _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                        if (
                            not _r19_suc_box["done"]
                            and isinstance(_pa, dict)
                            and _pa.get("eid") == _r19_suc_id
                            and "conflict_cnt = 0" in cypher
                            and "MATCH (e:Event {id: $eid})" in cypher
                        ):
                            _r19_suc_box["done"] = True
                            orig_gq(
                                "CREATE (e7:Event {id:$s7, eventId:$s7, snapshotCoordinate:$c, status:'live', sourceRevision:7})",
                                params={"s7": _r19_suc.snapshot_key.event_id(7), "c": _r19_suc_coord},
                            )
                        return orig_gq(cypher, *a, **kw)

                    _j_r19_suc = (events_dir / "events.jsonl").read_text(encoding="utf-8").count("FencedWriteAborted")
                    with mock.patch.object(raw_g, "query", side_effect=_inj_r19_succ), pytest.raises(StaleSourceRevisionError, match="stale_graph_fenced_repair"):
                        sdk._fenced_create_event(
                            "r19 suc", "measurement", _server_id=_r19_suc_id,
                            fencing_coordinate=_r19_suc_coord, fencing_revision=6,
                            allow_same_id_repair=True,
                            snapshotCoordinate=_r19_suc_coord, sourceRevision=6, snapshotRunId="r19s|sr=6",
                            payloadHash="hr19_suc", definitionVersion="v1", admissionScope="org:default",
                            revision=6, observedAt="2026-12-20T12:00:00Z", note="bad_r6",
                            quantityMinor=22, quantityExponent=0, unit="people",
                        )
                    assert _r19_suc_box["done"] is True
                    _r19_suc_p = dict(proj_g.ro_query("MATCH (e:Event {id:$eid}) RETURN properties(e)", params={"eid": _r19_suc_id}).result_set[0][0])
                    assert _r19_suc_p["sourceRevision"] == 5 and _r19_suc_p["note"] == "orig_r5"
                    assert (events_dir / "events.jsonl").read_text(encoding="utf-8").count("FencedWriteAborted") >= _j_r19_suc + 1

                    # R19-5 (R18 Code P1 #3): rejected EventRecorded suppresses SDK-level aboutObject edges & DirectEdgeCreated in BOTH branches.
                    from tortoise.connectors.analytic_base import (
                        ReadingSpec,
                        project_indicator_reading,
                    )

                    _r19_sdk_ev = "r19_sdk_rej_ev"
                    _r19_sdk_ind = "r19_sdk_rej_ind"
                    orig_gq(
                        "CREATE (i19:Object {id:$iid, name:'R19 Rej Ind', objectKind:'indicator', slug:'r19-rej-ind'}), "
                        "(e19:Event {id:$eid, eventId:$eid, snapshotCoordinate:'coord:r19:sdk', sourceRevision:9, status:'live'})",
                        params={"iid": _r19_sdk_ind, "eid": _r19_sdk_ev},
                    )
                    _de_before_1 = (events_dir / "events.jsonl").read_text(encoding="utf-8").count('"DirectEdgeCreated"')
                    _tok_sd_1 = _sdk_mod_r18._strict_durable_write_mode.set(True)
                    try:
                        sdk._create_event(
                            "r19 strict rej", "measurement", _server_id=_r19_sdk_ev,
                            aboutObject=_r19_sdk_ind, snapshotCoordinate="coord:r19:sdk",
                            sourceRevision=2, status="live",
                        )
                    finally:
                        _sdk_mod_r18._strict_durable_write_mode.reset(_tok_sd_1)
                    assert proj_g.ro_query("MATCH (e:Event {id:$eid})-[:aboutObject]->() RETURN count(*)", params={"eid": _r19_sdk_ev}).result_set[0][0] == 0
                    assert (events_dir / "events.jsonl").read_text(encoding="utf-8").count('"DirectEdgeCreated"') == _de_before_1

                    _tok_sd_0 = _sdk_mod_r18._strict_durable_write_mode.set(False)
                    try:
                        sdk._create_event(
                            "r19 plain rej", "measurement", _server_id=_r19_sdk_ev,
                            aboutObject=_r19_sdk_ind, snapshotCoordinate="coord:r19:sdk",
                            sourceRevision=2, status="live",
                        )
                    finally:
                        _sdk_mod_r18._strict_durable_write_mode.reset(_tok_sd_0)
                    assert proj_g.ro_query("MATCH (e:Event {id:$eid})-[:aboutObject]->() RETURN count(*)", params={"eid": _r19_sdk_ev}).result_set[0][0] == 0
                    assert (events_dir / "events.jsonl").read_text(encoding="utf-8").count('"DirectEdgeCreated"') == _de_before_1

                    # Also exercise project_indicator_reading directly under strict mode.
                    _r19_pir_ev = "r19_pir_rej_ev"
                    orig_gq(
                        "CREATE (ep19:Event {id:$eid, eventId:$eid, snapshotCoordinate:'coord:r19:pir', sourceRevision:9, status:'live'})",
                        params={"eid": _r19_pir_ev},
                    )
                    _pir_spec = ReadingSpec(
                        indicator_slug="r19-rej-ind", indicator_name="R19 Rej Ind",
                        origin_key="coord:r19:pir", definition_version="v1",
                        period_start="2026-12-01T00:00:00Z", period_end="2026-12-08T00:00:00Z",
                        started_at="2026-12-08T00:00:00Z", value_props=quantity_props(1, unit="people", quantity_exponent=0),
                        source_url="https://example.com/r19_pir", source_kind="analytic_snapshot",
                        admission_scope="org:default",
                    )
                    _de_before_pir = (events_dir / "events.jsonl").read_text(encoding="utf-8").count('"DirectEdgeCreated"')
                    _tok_sd_pir = _sdk_mod_r18._strict_durable_write_mode.set(True)
                    try:
                        with (
                            mock.patch("tortoise.connectors.analytic_base._origin_reading_event_id", return_value=_r19_pir_ev),
                            pytest.raises(IncompleteFeedProjectionError),
                        ):
                            project_indicator_reading(sdk, _pir_spec, org_id=ORG_A)
                    finally:
                        _sdk_mod_r18._strict_durable_write_mode.reset(_tok_sd_pir)
                    assert proj_g.ro_query("MATCH (e:Event {id:$eid})-[:aboutObject]->() RETURN count(*)", params={"eid": _r19_pir_ev}).result_set[0][0] == 0
                    assert (events_dir / "events.jsonl").read_text(encoding="utf-8").count('"DirectEdgeCreated"') == _de_before_pir

                    # Rejected create_entity with inline source wires 0 references edges yet still advances observedAt.
                    sdk.create_entity(
                        "event",
                        "r19 inline rej",
                        eventKind="measurement",
                        _server_id=_r19_sdk_ev,
                        source={"url": "https://example.com/r19_inline_rej", "sourceKind": "analytic_snapshot"},
                        sourceRevision=2,
                        observedAt="2026-12-20T15:00:00Z",
                    )
                    assert proj_g.ro_query("MATCH (:Source)-[:references]->(e:Event {id:$eid}) RETURN count(*)", params={"eid": _r19_sdk_ev}).result_set[0][0] == 0
                    assert proj_g.ro_query("MATCH (e:Event {id:$eid}) RETURN e.observedAt", params={"eid": _r19_sdk_ev}).result_set[0][0] == "2026-12-20T15:00:00Z"

                    # R19-6 (R18 Code P1 #4): atomic FalkorDB replay guards resist concurrent race on BOTH EventRecorded and EntityMutated.
                    from tortoise.projection import _replay_write_scope as _rws_r19

                    orig_gq(
                        "CREATE (c19a:Concept {id:'r19_k_orig'}), (c19b:Concept {id:'r19_k_stale'}), "
                        "(e19r:Event {id:'r19_race_ev', eventId:'r19_race_ev', snapshotCoordinate:'coord:r19:race', sourceRevision:5, observedAt:'2026-12-20T08:00:00Z', status:'live', kindConceptId:'r19_k_orig'})-[:HAS_KIND]->(c19a), "
                        "(e19m:Event {id:'r19_race_mut', eventId:'r19_race_mut', snapshotCoordinate:'coord:r19:racem', sourceRevision:5, observedAt:'2026-12-20T08:00:00Z', status:'live', kindConceptId:'r19_k_orig'})-[:HAS_KIND]->(c19a)"
                    )
                    _r19_ev_box = {"done": False}

                    def _inj_r19_ev_race(cypher, *a, **kw):
                        _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                        if not _r19_ev_box["done"] and isinstance(_pa, dict) and _pa.get("eid") == "r19_race_ev" and "_allow_full" in cypher:
                            _r19_ev_box["done"] = True
                            orig_gq("MATCH (e:Event {id:'r19_race_ev'}) SET e.sourceRevision = 12, e.observedAt = '2026-12-20T10:00:00Z', e.status = 'retracted', e.eventStatus = 'retracted'")
                        return orig_gq(cypher, *a, **kw)

                    _r19_ev_rej = [False]
                    with mock.patch.object(raw_g, "query", side_effect=_inj_r19_ev_race), _rws_r19():
                        sdk._get_proj().apply(
                            {"type": "EventRecorded", "id": "r19_race_ev", "eventId": "r19_race_ev", "eventKind": "measurement", "snapshotCoordinate": "coord:r19:race", "sourceRevision": 8, "observedAt": "2026-12-20T09:00:00Z", "status": "live", "kindConceptId": "r19_k_stale"},
                            _event_rejected=_r19_ev_rej,
                        )
                    assert _r19_ev_box["done"] is True and _r19_ev_rej[0] is True
                    _er19_p = dict(proj_g.ro_query("MATCH (e:Event {id:'r19_race_ev'}) RETURN properties(e)").result_set[0][0])
                    assert _er19_p["sourceRevision"] == 12 and _er19_p["observedAt"] == "2026-12-20T10:00:00Z"
                    assert _er19_p["status"] == "retracted" and _er19_p["eventStatus"] == "retracted"
                    assert sorted(r[0] for r in proj_g.ro_query("MATCH (e:Event {id:'r19_race_ev'})-[:HAS_KIND]->(c:Concept) RETURN c.id").result_set) == ["r19_k_orig"]

                    _r19_mut_box = {"done": False}

                    def _inj_r19_mut_race(cypher, *a, **kw):
                        _pa = kw.get("params") if "params" in kw else (a[0] if a else {})
                        if not _r19_mut_box["done"] and isinstance(_pa, dict) and _pa.get("id") == "r19_race_mut" and "_allow_full" in cypher:
                            _r19_mut_box["done"] = True
                            orig_gq("MATCH (e:Event {id:'r19_race_mut'}) SET e.sourceRevision = 12, e.observedAt = '2026-12-20T10:00:00Z', e.status = 'retracted', e.eventStatus = 'retracted'")
                        return orig_gq(cypher, *a, **kw)

                    with mock.patch.object(raw_g, "query", side_effect=_inj_r19_mut_race), _rws_r19():
                        sdk._get_proj().apply(
                            {"type": "EntityMutated", "op": "revise", "label": "Event", "id": "r19_race_mut", "state": {"sourceRevision": 8, "observedAt": "2026-12-20T09:00:00Z", "status": "live", "kindConceptId": "r19_k_stale"}},
                            journal_seq=1,
                        )
                    assert _r19_mut_box["done"] is True
                    _em19_p = dict(proj_g.ro_query("MATCH (e:Event {id:'r19_race_mut'}) RETURN properties(e)").result_set[0][0])
                    assert _em19_p["sourceRevision"] == 12 and _em19_p["observedAt"] == "2026-12-20T10:00:00Z"
                    assert _em19_p["status"] == "retracted" and _em19_p["eventStatus"] == "retracted"
                    assert sorted(r[0] for r in proj_g.ro_query("MATCH (e:Event {id:'r19_race_mut'})-[:HAS_KIND]->(c:Concept) RETURN c.id").result_set) == ["r19_k_orig"]

                # R19-7 (R18 Code P1 #5): PostgreSQL refuses resurrection over legacy non-boolean isClosed/outdated values
                # for BOTH EventRecorded and EntityMutated, and psycopg2 parameter binding stays clean.
                _r19_closed_cases = [
                    ("r19_cl_int", {"isClosed": 1}, False),
                    ("r19_cl_str", {"isClosed": "closed"}, False),
                    ("r19_cl_bool", {"isClosed": True}, False),
                    ("r19_od_int", {"outdated": 1}, False),
                    ("r19_od_str", {"outdated": "yes"}, False),
                    ("r19_cl_false", {"isClosed": False}, True),
                    ("r19_cl_none", {"isClosed": None}, True),
                ]
                _r19_pg_recs: list[dict] = []
                for _ck, _cprops, _should_accept in _r19_closed_cases:
                    _r19_pg_recs.append({"type": "EventRecorded", "id": _ck, "eventId": _ck, "eventKind": "measurement", "snapshotCoordinate": f"coord:r19:{_ck}", "sourceRevision": 5, "status": "live", "note": "orig", **_cprops})
                    _r19_pg_recs.append({"type": "EventRecorded", "id": _ck, "eventId": _ck, "eventKind": "measurement", "snapshotCoordinate": f"coord:r19:{_ck}", "sourceRevision": 9, "status": "live", "note": "after"})
                for _em_id, _em_props in (("r19_em_cl_int", {"isClosed": 1}), ("r19_em_cl_str", {"isClosed": "closed"})):
                    _r19_pg_recs.append({"type": "EventRecorded", "id": _em_id, "eventId": _em_id, "eventKind": "measurement", "snapshotCoordinate": f"coord:r19:{_em_id}", "sourceRevision": 5, "status": "live", "note": "em_orig", **_em_props})
                    _r19_pg_recs.append({"type": "EntityMutated", "op": "revise", "label": "Event", "id": _em_id, "state": {"sourceRevision": 9, "status": "live", "note": "em_after"}})
                _r19_pg_stmts = rp.replay_plan(_r19_pg_recs, org_id=ORG_A, graph_id=pg_graph)
                for _st in _r19_pg_stmts:
                    assert _re_r15.findall(r"%(?!%|s\b)", _st.sql) == [], f"stray % in {_st.sql[:200]}"
                    assert _st.sql.replace("%%", "").count("%s") == len(_st.params)
                    _quoted_r19 = tuple(
                        _pg_ext.adapt(_pv).getquoted().decode("utf-8")
                        for _pv in _st.params
                    )
                    assert _st.sql % _quoted_r19
                _r16_exec_plan(_r19_pg_recs)
                for _ck, _cprops, _should_accept in _r19_closed_cases:
                    _cur_sn.execute("SELECT props FROM public.event WHERE org_id=%s AND graph_id=%s AND node_key=%s", (ORG_A, pg_graph, _ck))
                    _r19_raw = _cur_sn.fetchone()
                    _r19_d = _r19_raw["props"] if isinstance(_r19_raw, dict) else _r19_raw[0]
                    if isinstance(_r19_d, str):
                        _r19_d = json.loads(_r19_d)
                    if _should_accept:
                        assert _r19_d["note"] == "after" and _r19_d["sourceRevision"] == 9, (_ck, _r19_d)
                    else:
                        assert _r19_d["note"] == "orig" and _r19_d["sourceRevision"] == 5, (_ck, _r19_d)
                for _em_id in ("r19_em_cl_int", "r19_em_cl_str"):
                    _cur_sn.execute("SELECT props FROM public.event WHERE org_id=%s AND graph_id=%s AND node_key=%s", (ORG_A, pg_graph, _em_id))
                    _r19_em_raw = _cur_sn.fetchone()
                    _r19_em_d = _r19_em_raw["props"] if isinstance(_r19_em_raw, dict) else _r19_em_raw[0]
                    if isinstance(_r19_em_d, str):
                        _r19_em_d = json.loads(_r19_em_d)
                    assert _r19_em_d["note"] == "em_orig" and _r19_em_d["sourceRevision"] == 5, (_em_id, _r19_em_d)
    finally:
        sdk._pg_record_scope = orig_pg_scope  # type: ignore[method-assign]
        sdk._scoped_pg_record = orig_scoped_pg  # type: ignore[method-assign]
        sdk._write_record_projection = orig_write_proj  # type: ignore[method-assign]
        rp.scope_connection = orig_scope_conn  # type: ignore[assignment]
        pg_tx.close()
        pg_raw.close()
        sdk.close()
