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
import contextlib
import json
import os
import re
import subprocess
import threading
import uuid
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
os.environ.setdefault(
    "TORTOISE_ENCRYPTION_KEY", "I2n-E3K857hF9ENLgrOZ8YBPkEB4tu4jyrb1aJMUtnI=")

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from tests._http_fixtures import patched_tortoise_sdk
from tests.fake_control_plane import FakeControlPlane
from tortoise import cache_projection as cp_proj
from tortoise import derived_invalidation as di
from tortoise import goal_judgement as gj
from tortoise import record_projection as rp
from tortoise import sense_making_routes as smr
from tortoise import supabase_control as sc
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
from tortoise.source_credibility import SOURCE_KIND_DEFAULTS

ORG_A = "org-analytic-a"
GRAPH_A = "graph-analytic-a"
REPO_ROOT = Path(__file__).resolve().parent.parent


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

    def __init__(self) -> None:
        driver = r"""
import { PGlite } from '@electric-sql/pglite';
import { readFileSync, readdirSync } from 'node:fs';
import { createInterface } from 'node:readline';

const db = new PGlite();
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
const versionOf = (f) => (f.match(/^([0-9]+)_/) || [, f])[1];
const files = readdirSync(migDir)
  .filter((f) => f.endsWith('.sql'))
  .sort((a, b) => (versionOf(a) < versionOf(b) ? -1 : versionOf(a) > versionOf(b) ? 1 : 0));
for (const f of files) {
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

    # Generation bump fences stale workers on BOTH commit_run and fail_run
    assert sc.connector_update(cp, ORG_A, conn["id"], config_generation=2, expected_config_generation=1)
    r3_gen1 = store.begin_run(SnapshotRunSpec(
        org_id=ORG_A, graph_id=GRAPH_A, connector_id=conn["id"], config_generation=2,
        provider="synthetic_feed",
        period_start="2026-12-03T00:00:00Z", period_end="2026-12-04T00:00:00Z",
        payload_hash="h3",
    ))
    with pytest.raises(StaleConfigGenerationError):
        store.commit_run(
            r3_gen1, org_id=ORG_A, connector_id=conn["id"],
            expected_config_generation=1, new_cursor={"window": 3},
        )
    with pytest.raises(StaleConfigGenerationError):
        store.fail_run(
            r3_gen1, org_id=ORG_A, connector_id=conn["id"],
            error_msg="stale", expected_config_generation=1,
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

                # Restricted member cannot see or mutate non-default admission_scope connectors
                caller_org.clear()
                caller_org["org_id"] = ORG_A
                caller_org["role"] = "member"
                mem_ids = {r["id"] for r in tc.get("/v1/connectors").json()["connectors"]}
                assert c_default["id"] in mem_ids and cid not in mem_ids
                assert tc.get(f"/v1/connectors/{cid}").status_code == 404
                assert tc.patch(f"/v1/connectors/{cid}", json={"config": {"x": 1}}).status_code == 404
                assert tc.request("DELETE", f"/v1/connectors/{cid}").status_code == 404

                # Graph-bound key (bound to graph-other) cannot see GRAPH_A connectors
                caller_org.clear()
                caller_org["org_id"] = ORG_A
                caller_org["graph_id"] = "graph-other"
                gb_ids = {r["id"] for r in tc.get("/v1/connectors").json()["connectors"]}
                assert gb_ids == {c_other_graph["id"]}
                assert tc.get(f"/v1/connectors/{cid}").status_code == 404
                assert tc.get(f"/v1/connectors/{c_default['id']}").status_code == 404

                # Entitled admin sees all org connectors
                caller_org.clear()
                caller_org["org_id"] = ORG_A
                caller_org["role"] = "admin"
                adm_ids = {r["id"] for r in tc.get("/v1/connectors").json()["connectors"]}
                assert {cid, c_default["id"], c_other_graph["id"]} <= adm_ids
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

    monkeypatch.setattr(ha, "_exchange_github_token", _fake_exchange)
    monkeypatch.setattr(ha, "_update_onboarding_state", lambda *a, **k: None)
    monkeypatch.setattr(ha, "_start_index_job", lambda tid, kind="github": ("job-1", False))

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


# ── 4. Ontology §3.2, shapes, chains, Decimal >2**53, No False Freshness ────


def test_ontology_supersession_rotation_precision_and_dwell_invalidation(tmp_path, monkeypatch) -> None:
    """Money/Percent/Scalar, shape conflicts, 3-rev + tamper non-resurrection, 2**53->2**53+1 e2e, and No False Freshness on ALL readers."""
    from tortoise.sdk import TortoiseSDK

    events_dir = tmp_path / "events_ontology"
    events_dir.mkdir()
    sdk = TortoiseSDK(str(tmp_path / "ont.db"), event_log_path=str(events_dir / "events.jsonl"))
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

        # 3-revision chain r1 -> r2 -> r3 + status="live" tampering + successor r2 withdrawal non-resurrection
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
        sdk.update_knowledge(c1["event_id"], status="live")
        sdk.update_knowledge(c2["event_id"], status="retracted")
        live_chain_ids = [rd.reading_id for rd in gj.latest_readings(sdk, c1["indicator_id"])]
        assert live_chain_ids == [c3["event_id"]]

        # Single observation against dwell=2 MUST NOT flip goal to met
        g_single = sdk._create_object("Dwell 2 Single", objectKind="goal")
        t_single = gj.Target(comparator=">=", threshold=20, dwell=2, target_id="tgt-s")
        j_single = gj.judge(sdk, indicator_id=c1["indicator_id"], goal_id=g_single["id"], target=t_single)
        assert j_single.state == "unknown" and j_single.reason == "dwell-holding"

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

        # Check BOTH direct gj.judge AND sense_making_routes._prepare_visible_judgement agree on dwell-window-invalidated
        j_direct = gj.judge(sdk, indicator_id=indicator_id, goal_id=goal["id"], target=target)
        j_route = smr._prepare_visible_judgement(
            sdk, goal_id=goal["id"], indicator_id=indicator_id, target=target, visibility=None,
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
        j_later_route = smr._prepare_visible_judgement(
            sdk, goal_id=goal["id"], indicator_id=indicator_id, target=target, visibility=None,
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
        assert [rd.reading_id for rd in gj.latest_readings(sdk, c1["indicator_id"])] == [c3["event_id"]]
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
    """REFUSED (dual & record-only) and deferred=True fail closed per-operation with ZERO partial FalkorDB visibility and clean retry convergence."""
    import tortoise.live_write as lw_mod
    from tortoise.sdk import TortoiseSDK

    events_dir = tmp_path / "events_checked"
    events_dir.mkdir()
    journal = events_dir / "events.jsonl"
    sdk = TortoiseSDK(str(tmp_path / "checked.db"), event_log_path=str(journal))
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
                return LiveWrite(
                    event=event, seq=1, appended=True, record=None,
                    folded=False, refusal=None, unprojected=1, deferred=True,
                )
            rec = RecordWrite(outcome=RecordWriteOutcome.REFUSED, refusal="write_failed")
            if record_sink is not None:
                record_sink.append(rec)
            appended = bool(target_event_type["appended"])
            return LiveWrite(
                event=event,
                seq=1 if appended else None,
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

        # Restore healthy write and retry -> converges to 1 complete revision with both edges!
        target_event_type["name"] = None
        slug_retry = f"{metric}_refused_1"
        ok_reading = _make_reading(
            conn["id"],
            metric_key=slug_retry,
            indicator_slug=slug_retry,
            indicator_name=slug_retry,
            source_uri=f"https://feed.example.test/{slug_retry}",
            payload_hash=f"h-{slug_retry}",
        )
        ok_res = feed.project_reading_event(reading=ok_reading, snapshot_run_id="run-ok")
        assert ok_res["created"] is True
        assert int(sdk._get_proj().g.ro_query(
            "MATCH (s:Source)-[:references]->(e:Event {id: $eid})-[:aboutObject]->(o:Object) RETURN count(o)",
            params={"eid": ok_res["event_id"]},
        ).result_set[0][0]) == 1

    # 5. Interrupted predecessor retirement (EntityMutated) -> both REFUSED & deferred fail BEFORE retiring r1, then retry converges!
    first = feed.project_reading_event(
        reading=_make_reading(conn["id"], metric_key="m_retire", indicator_slug="m_retire",
                              value_props=quantity_props(10, unit="orgs"), payload_hash="h1"),
        snapshot_run_id="run-ret-1",
    )
    old_id = first["event_id"]

    # First check failure on successor EventRecorded leaves predecessor untouched
    for mode, appended in (("refused", True), ("refused", False), ("deferred", True)):
        target_event_type["name"] = "EventRecorded"
        target_event_type["mode"] = mode
        target_event_type["appended"] = appended
        with pytest.raises((IncompleteFeedProjectionError, WriteNotLandedError)):
            feed.supersede_reading_event(
                old_event_id=old_id,
                old_revision=1,
                reading=_make_reading(conn["id"], metric_key="m_retire", indicator_slug="m_retire",
                                      value_props=quantity_props(20, unit="orgs"), payload_hash="h2"),
                snapshot_run_id="run-ret-2",
            )
        old_node = sdk.get_entity(old_id, cache_only=True)
        assert old_node.get("status") != "superseded" and not old_node.get("supersededBy")

    # Next check failure specifically on EntityMutated retirement (r2 landed, r1 not retired) -> retry converges to ONE live rev 2!
    target_event_type["name"] = "EntityMutated"
    target_event_type["mode"] = "refused"
    target_event_type["appended"] = False
    r2_reading = _make_reading(
        conn["id"], metric_key="m_retire", indicator_slug="m_retire",
        value_props=quantity_props(20, unit="orgs"), payload_hash="h2",
    )
    with pytest.raises(IncompleteFeedProjectionError):
        feed.project_reading_event(reading=r2_reading, snapshot_run_id="run-ret-2")

    target_event_type["name"] = None
    converged = feed.project_reading_event(reading=r2_reading, snapshot_run_id="run-ret-2")
    assert converged["created"] is False and converged["revision"] == 2
    assert sdk.get_entity(old_id, cache_only=True).get("status") == "superseded"
    assert sdk.get_entity(old_id, cache_only=True).get("supersededBy") == converged["event_id"]
    assert [r.reading_id for r in gj.latest_readings(sdk, first["indicator_id"])] == [converged["event_id"]]

    sdk.close()


# ── 6. Real Postgres (PGlite / psycopg) rebuild parity & mutation proof ─────


def test_rebuild_all_and_record_projection_rebuild_parity(sdk_factory, tmp_path) -> None:
    """Replay journal -> REAL Postgres record -> read_record_view (JSONL absent) -> rebuild_from_record parity + mutation proof."""
    from tortoise.sdk import TortoiseSDK

    events_dir = tmp_path / "events"
    events_dir.mkdir()
    journal = events_dir / "events.jsonl"
    sdk = TortoiseSDK(str(tmp_path / "rebuild.db"), event_log_path=str(journal))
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
    assert int(sdk._get_proj().g.ro_query(
        "MATCH (:Event)-[r:aboutEvent]->(:Event) RETURN count(r)"
    ).result_set[0][0]) == 0
    assert int(sdk._get_proj().g.ro_query(
        "MATCH (:Source)-[:references]->(e:Event {id: $eid}) RETURN count(e)",
        params={"eid": r2["event_id"]},
    ).result_set[0][0]) >= 1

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
        keep_obj = fresh._create_object("Keep Me", objectKind="concept")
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


def test_five_surface_erasure_scope_guard_paging_reconnect_and_concurrency(sdk_factory, monkeypatch) -> None:
    """Fail-closed scope guard, cust_1 vs cust_10 + dict-key scrub, >1k/partial-cap paging, empty connector_id, unrelated source, & bidirectional Barrier races."""
    sdk = sdk_factory()
    cp = FakeControlPlane(tables={"connectors": []})
    conn = _seed_connector(cp, logical_source_key="synthetic_feed:acct_erasure")
    other_conn = _seed_connector(cp, source_type="other_feed", logical_source_key="other_feed:acct_99")
    feed = _SyntheticConnector(cp=cp, sdk=sdk, org_id=ORG_A, connector_id=conn["id"], expected_generation=1)
    coord_1 = "synthetic_feed:acct_erasure:cust_1"
    coord_10 = "synthetic_feed:acct_erasure:cust_10"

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
        with pytest.raises(ValueError, match="outside authorized scope"):
            erase_customer_pii(
                cp,
                sdk=sdk,
                org_id=ORG_A,
                connector_id=conn["id"],
                external_coordinate=coord_1,
                graph_entity_ids=[owned["event_id"], bad_id],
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
    assert sdk.get_entity(unrelated_src_res["event_id"], cache_only=True).get("id") == unrelated_src_res["event_id"]
    assert any(r["connector_id"] == other_conn["id"] for r in rows_table)

    # Disconnect, test post-disconnect empty connector_id erasure, reconnect, and verify late delivery stays blocked
    assert sc.connector_delete(cp, ORG_A, conn["id"]) is True
    assert len(cp.tables["connector_erasure_tombstones"]) == 1
    assert cp.tables["connector_erasure_tombstones"][0]["connector_id"] is None
    post_disconn = erase_customer_pii(
        cp,
        sdk=sdk,
        org_id=ORG_A,
        connector_id="",
        logical_source_key="synthetic_feed:acct_erasure",
        external_coordinate="synthetic_feed:acct_erasure:cust_post_disconn",
    )
    assert post_disconn.tombstone_recorded is True

    reconnected = _seed_connector(cp, logical_source_key="synthetic_feed:acct_erasure")
    feed_new = _SyntheticConnector(
        cp=cp, sdk=sdk, org_id=ORG_A, connector_id=reconnected["id"], expected_generation=1
    )
    assert feed_new.admit_coordinate(coord_1) is False
    run_after = feed_new.begin_snapshot_run(
        provider="synthetic_feed",
        period_start="2026-12-05T00:00:00Z",
        period_end="2026-12-06T00:00:00Z",
        observed_at="2026-12-06T00:01:00Z",
        payload_hash="h-reconn",
    )
    assert feed_new.persist_snapshot_rows(
        run_id=run_after["run_id"],
        rows=[AnalyticSnapshotRow("customer", coord_1, "2026-12-05T00:00:00Z", {"tier": "pro"})],
    ) == 0

    # 23503 FK error propagates (never swallowed as 23505 duplicate)
    with pytest.raises(RuntimeError, match="HTTP 409"):
        sc.erasure_tombstone_add(
            cp, org_id=ORG_A, connector_id=str(uuid.uuid4()),
            logical_source_key="synthetic_feed:missing", external_coordinate="cust_x",
        )

    # Bidirectional Barrier races WITHOUT a masking second erase_customer_pii call!
    for surface, order in (
        ("staging", "erase_first"),
        ("staging", "writer_first"),
        ("publication", "erase_first"),
        ("publication", "writer_first"),
        ("checkpoint", "erase_first"),
        ("checkpoint", "writer_first"),
    ):
        race_coord = f"synthetic_feed:acct_erasure:race_{surface}_{order}"
        run_race = feed_new.begin_snapshot_run(
            provider="synthetic_feed",
            period_start="2026-12-06T00:00:00Z",
            period_end="2026-12-07T00:00:00Z",
            observed_at="2026-12-07T00:01:00Z",
            payload_hash=f"h-{surface}-{order}",
        )
        start_barrier = threading.Barrier(2)
        order_barrier = threading.Barrier(2)

        def _erase(
            _sb: threading.Barrier = start_barrier,
            _ob: threading.Barrier = order_barrier,
            _order: str = order,
            _coord: str = race_coord,
        ) -> None:
            _sb.wait()
            if _order == "writer_first":
                _ob.wait()
            erase_customer_pii(
                cp, sdk=sdk, org_id=ORG_A, connector_id=reconnected["id"],
                external_coordinate=_coord,
            )
            if _order == "erase_first":
                _ob.wait()

        def _work(
            _sb: threading.Barrier = start_barrier,
            _ob: threading.Barrier = order_barrier,
            _order: str = order,
            _surface: str = surface,
            _run: dict = run_race,
            _coord: str = race_coord,
        ) -> None:
            _sb.wait()
            if _order == "erase_first":
                _ob.wait()
            if _surface == "staging":
                feed_new.persist_snapshot_rows(
                    run_id=_run["run_id"],
                    rows=[AnalyticSnapshotRow("customer", _coord, "2026-12-06T00:00:00Z", {"n": 1})],
                )
            elif _surface == "publication":
                feed_new.project_reading_event(
                    reading=_make_reading(
                        reconnected["id"],
                        metric_key=f"race_m_{_order}",
                        logical_source_key="synthetic_feed:acct_erasure",
                        external_coordinate=_coord,
                        payload_hash=f"h-pub-{_order}",
                    ),
                    snapshot_run_id=_run["run_id"],
                )
            elif _surface == "checkpoint":
                with contextlib.suppress(RuntimeError):
                    sc.snapshot_run_complete(
                        cp, run_id=_run["run_id"], org_id=ORG_A,
                        connector_id=reconnected["id"], expected_config_generation=1,
                        new_cursor={"last": _coord},
                    )
            if _order == "writer_first":
                _ob.wait()

        te = threading.Thread(target=_erase)
        tw = threading.Thread(target=_work)
        te.start()
        tw.start()
        te.join()
        tw.join()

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
            assert not (isinstance(conn_chk.get("sync_cursor"), dict) and conn_chk["sync_cursor"].get("last") == race_coord)

    sdk.close()
