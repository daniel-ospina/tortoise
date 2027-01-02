"""#17218 — DocumentCreated must compute an integer source.version ordinal.

``public.source.version`` is an integer, but ``EventAPI.add_document`` defaults
``version: str = ""`` and the graph fold drops the caller's value and computes
the §4.6 ordinal (1 on create, +1 on a content-hash change). The record
projection forwarded the caller's string verbatim, so a live ``DocumentCreated``
raised Postgres ``22P02`` (invalid input syntax for type integer: "").

This suite pins the record plan (integer 1 bound, raw version kept out of props,
the CASE ordinal on conflict), the defense-in-depth guard on the other
``:Source`` record types, and the four-view parity against real Postgres.
"""
from __future__ import annotations

import json
import logging
import os
from contextlib import closing

import pytest

from tests.test_9078_record_written_by_production_path import (
    RECORD_DB_ENV,
    _app_role_dsn,
    _ensure_record_schema,
    _new_tenant,
    _seed_tenant,
)
from tortoise import cache_projection as cp
from tortoise import record_projection as rp
from tortoise import record_restore as rrestore
from tortoise import record_writer
from tortoise.api import EventAPI
from tortoise.ids import content_hash
from tortoise.projection import FalkorProjection
from tortoise.record_writer import use_record_tenant
from tortoise.sdk import TortoiseSDK

pytestmark = pytest.mark.record_postgres


def _source_insert(record: dict) -> rp.Statement:
    statements = rp.mutations_for(record, org_id="o", graph_id="g")
    return next(s for s in statements
                if s.sql.startswith("INSERT INTO public.source "))


def _source_update(record: dict) -> rp.Statement:
    statements = rp.mutations_for(record, org_id="o", graph_id="g")
    return next(s for s in statements
                if s.sql.startswith("UPDATE public.source "))


def _bound(stmt: rp.Statement) -> dict:
    return dict(zip(stmt.param_columns, stmt.params, strict=True))


def test_document_created_ignores_caller_version_and_binds_integer_one():
    base = {"type": "DocumentCreated", "ts": "T", "id": "u1", "url": "u1",
            "title": "Cartons", "summary": "28 boxes", "content_hash": "h1"}
    for version in ("", "1.0", "v2", None, 99):
        stmt = _source_insert({**base, "version": version})
        bound = _bound(stmt)
        assert bound["version"] == 1
        assert isinstance(bound["version"], int)
        assert "version" not in json.loads(bound["props"])
        assert ("WHEN source.content_hash IS NULL OR source.content_hash = '' "
                "OR source.content_hash <> EXCLUDED.content_hash "
                "THEN COALESCE(source.version, 0) + 1") in stmt.sql

    # Without content_hash the SET clause must not mention `content` at all.
    absent = _source_insert({k: v for k, v in base.items()
                             if k != "content_hash"})
    assert "version = COALESCE(source.version, 1)" in absent.sql
    assert "content" not in absent.sql
    bound = _bound(absent)
    assert bound["version"] == 1
    assert "version" not in json.loads(bound["props"])


def test_source_version_guard_omits_or_clears_invalid_values(caplog):
    invalid = ("", "1.0", "1_0", "topsecret-version", True, 3.5, 10**12, {},
               "9" * 5000)
    create_records = (
        {"type": "SourceCreated", "ts": "T", "id": "s1", "url": "u1"},
        {"type": "SourceVersioned", "ts": "T", "id": "s1", "url": "u1"},
    )
    with caplog.at_level(logging.WARNING,
                         logger="tortoise.record_projection"):
        for record in create_records:
            for version in invalid:
                caplog.clear()
                stmt = _source_insert({**record, "version": version})
                bound = _bound(stmt)
                assert "version" not in bound
                assert "version" not in json.loads(bound["props"])
                assert type(version).__name__ in caplog.text
                assert "topsecret-version" not in caplog.text

        for version in invalid:
            caplog.clear()
            record = {"type": "EntityMutated", "ts": "T", "id": "s1",
                      "label": "Source", "op": "revise",
                      "state": {"version": version, "url": "u1"}}
            stmt = _source_update(record)
            bound = _bound(stmt)
            assert "version" in bound and bound["version"] is None
            assert type(version).__name__ in caplog.text
            assert "topsecret-version" not in caplog.text

    for record in create_records:
        for version in (2, "2"):
            bound = _bound(_source_insert({**record, "version": version}))
            assert bound["version"] == 2
            assert isinstance(bound["version"], int)
    for version in (2, "2"):
        record = {"type": "EntityMutated", "ts": "T", "id": "s1",
                  "label": "Source", "op": "revise",
                  "state": {"version": version, "url": "u1"}}
        bound = _bound(_source_update(record))
        assert bound["version"] == 2
        assert isinstance(bound["version"], int)


def _records(events_dir) -> list[dict]:
    out: list[dict] = []
    for path in sorted(events_dir.glob("*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                out.append(json.loads(line))
    return out


def _source_props(proj, key: str) -> dict:
    rows = proj.g.ro_query(
        "MATCH (s:Source {id:$id}) RETURN properties(s)", params={"id": key},
    ).result_set
    assert rows, f"source {key} missing from graph"
    return dict(rows[0][0])


def _measured(props: dict) -> dict:
    return {
        "title": props.get("title"),
        "content_hash": props.get("contentHash"),
        "version": props.get("version"),
        "needs_extraction": props.get("needs_extraction"),
    }


def _record_row(admin, tenant: tuple[str, str], key: str) -> tuple:
    with closing(admin.cursor()) as cur:
        cur.execute(
            "SELECT title, content_hash, version, needs_extraction "
            "FROM public.source WHERE org_id=%s AND graph_id=%s AND node_key=%s",
            (*tenant, key),
        )
        row = cur.fetchone()
    assert row is not None, f"public.source row missing for {key}"
    return row


def _restored_graph(dsn: str, tenant: tuple[str, str], tmp_path, tag: str):
    psycopg2 = pytest.importorskip("psycopg2")
    conn = psycopg2.connect(_app_role_dsn(dsn))
    try:
        view = cp.read_record_view(conn, org_id=tenant[0], graph_id=tenant[1])
        conn.rollback()
    finally:
        conn.close()
    restore = FalkorProjection(str(tmp_path / f"restore-{tag}.db"))
    outcome = rrestore.restore_from_record_view(
        view, org_id=tenant[0], graph_id=tenant[1],
        cache_graph=restore.g.name, project=restore)
    assert outcome.nodes_written >= 1, outcome.render()
    return restore


def _replayed_graph(events_dir, tmp_path, tag: str):
    replay = TortoiseSDK(
        str(tmp_path / f"replay-{tag}.db"),
        graph_name=f"test_17218_replay_{tag}",
        event_log_path=str(tmp_path / f"replay-{tag}.jsonl"))
    replay._get_proj().rebuild_all(str(events_dir), confirm_destructive=True)
    return replay


def _assert_all_views(admin, sdk, restore, replay, tenant, url, want) -> None:
    assert _measured(_source_props(sdk._get_proj(), url)) == want
    row = _record_row(admin, tenant, url)
    got_row = {
        "title": row[0],
        "content_hash": row[1],
        "version": row[2],
        "needs_extraction": row[3],
    }
    assert got_row == want, f"{url}: public.source = {got_row!r}"
    assert _measured(_source_props(restore, url)) == want, url
    assert _measured(_source_props(replay._get_proj(), url)) == want, url


def test_document_version_22p02_parity_across_four_views(tmp_path, monkeypatch):
    """Real Postgres: default/semver caller versions write the §4.6 ordinal."""
    dsn = os.environ.get(RECORD_DB_ENV)
    if not dsn:
        pytest.skip(f"{RECORD_DB_ENV} not set — no Postgres record for this lane")
    psycopg2 = pytest.importorskip("psycopg2")

    with closing(psycopg2.connect(dsn)) as admin:
        admin.autocommit = True
        _ensure_record_schema(admin)
        monkeypatch.setenv(record_writer.RECORD_DSN_ENV, _app_role_dsn(dsn))

        tenant = _new_tenant()
        _seed_tenant(admin, tenant)

        events_dir = tmp_path / "events"
        events_dir.mkdir()
        sdk = TortoiseSDK(
            str(tmp_path / "graph.db"), graph_name="test_17218_live",
            event_log_path=str(events_dir / "events.jsonl"))
        try:
            api = EventAPI(sdk._get_event_log(), initiated_by="extractor",
                           projection=sdk._get_proj())

            url_default = "https://example.invalid/notices/default.md"
            h1 = content_hash("Default document version one.")
            h2 = content_hash("Default document version two.")
            url_semver = "https://example.invalid/notices/semver.md"
            hs1 = content_hash("Semver document version one.")
            hs2 = content_hash("Semver document version two.")

            with use_record_tenant(*tenant):
                # Default `version=""` — identical to tortoise_ingest_knowledge.
                assert api.add_document(
                    doc_id=url_default, source_url=url_default,
                    title="Default", authored_by="sample", content_hash=h1,
                    needs_extraction=True, suppress_embedding=True,
                ) == url_default
                # Same-hash re-emit: extraction flag flips, version stays 1.
                assert api.add_document(
                    doc_id=url_default, source_url=url_default,
                    title="Default", authored_by="sample", content_hash=h1,
                    needs_extraction=False, suppress_embedding=True,
                ) == url_default
                # Changed hash with no caller version advances the ordinal.
                assert api.add_document(
                    doc_id=url_default, source_url=url_default,
                    title="Default", authored_by="sample", content_hash=h2,
                    needs_extraction=False, suppress_embedding=True,
                ) == url_default

                # A semver caller version must not reach the integer column.
                assert api.add_document(
                    doc_id=url_semver, source_url=url_semver,
                    title="Semver", authored_by="sample", version="1.0",
                    content_hash=hs1, needs_extraction=True,
                    suppress_embedding=True,
                ) == url_semver
                assert api.add_document(
                    doc_id=url_semver, source_url=url_semver,
                    title="Semver", authored_by="sample", version="1.0",
                    content_hash=hs1, needs_extraction=False,
                    suppress_embedding=True,
                ) == url_semver
                assert api.add_document(
                    doc_id=url_semver, source_url=url_semver,
                    title="Semver", authored_by="sample", version="1.0",
                    content_hash=hs2, needs_extraction=False,
                    suppress_embedding=True,
                ) == url_semver

            expected = {
                url_default: {
                    "title": "Default", "content_hash": h2,
                    "version": 2, "needs_extraction": False,
                },
                url_semver: {
                    "title": "Semver", "content_hash": hs2,
                    "version": 2, "needs_extraction": False,
                },
            }
            restore = _restored_graph(dsn, tenant, tmp_path, "17218")
            replay = _replayed_graph(events_dir, tmp_path, "17218")
            try:
                for url, want in expected.items():
                    _assert_all_views(
                        admin, sdk, restore, replay, tenant, url, want)
            finally:
                restore.close()
                replay.close()
        finally:
            sdk.close()
