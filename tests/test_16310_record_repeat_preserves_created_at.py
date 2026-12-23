"""#16310 — repeat Object/Subject registration must keep the first Postgres created_at.

The SDK synthesizes a fresh ``createdAt`` on every accepted entity registration
so the journal records when this mention was seen.  The live graph folds it
first-wins (``_upsert_object`` / ``_upsert_subject`` use
``coalesce(existing, incoming)``), but the record upsert used ``EXCLUDED`` and
moved the typed row's ``created_at`` to the repeat's time.  A table-backed
restore then materialised an established Object/Subject with the wrong birth
time.

This file pins both entity types across the live graph, ``public.object`` /
``public.subject``, journal replay and scoped table restore, plus the
single-mention controls, legacy NULL adoption, metadata updates and tenant
isolation.  The DB-free seam also pins the shared upsert plan for session
rows, which coalesce ``created_at`` the same way.
"""
from __future__ import annotations

import json
import os
import time
from contextlib import closing
from datetime import UTC
from unittest import mock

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
from tortoise.embeddings import EMBEDDING_DIM
from tortoise.projection import FalkorProjection
from tortoise.record_writer import use_record_tenant
from tortoise.sdk import TortoiseSDK

_DIM = EMBEDDING_DIM if isinstance(EMBEDDING_DIM, int) else 384
_EMBED_PATCH = "tortoise.embeddings.compute_embedding"


def _embed(text: str, max_tokens: int = 512):
    return [float(len(text))] + [0.25] * (_DIM - 1)


def _node_props(graph, label: str, node_id: str) -> dict:
    rows = graph.ro_query(
        f"MATCH (n:{label} {{id:$id}}) RETURN properties(n)",
        params={"id": node_id},
    ).result_set
    assert rows, f"{label} {node_id} missing from graph"
    return dict(rows[0][0])


def _typed_row(admin, table: str, tenant: tuple[str, str], key: str,
               columns: str) -> tuple:
    with closing(admin.cursor()) as cur:
        cur.execute(
            f"SELECT {columns} FROM public.{table} "
            "WHERE org_id=%s AND graph_id=%s AND node_key=%s",
            (*tenant, key),
        )
        row = cur.fetchone()
    assert row is not None, f"public.{table} row {key} missing"
    return row


def _journal_rows(admin, tenant: tuple[str, str]) -> list[tuple]:
    with closing(admin.cursor()) as cur:
        cur.execute(
            "SELECT seq, event_type, payload, recorded_at "
            "FROM public.journal_event "
            "WHERE org_id=%s AND graph_id=%s ORDER BY seq",
            tenant,
        )
        return list(cur.fetchall())


def _registrations(rows: list[tuple], entity_id: str) -> list[dict]:
    return [payload for _seq, _event_type, payload, _recorded_at in rows
            if isinstance(payload, dict) and payload.get("id") == entity_id]


def _journal_directory(tmp_path, rows: list[tuple], tag: str):
    directory = tmp_path / f"journal-{tag}"
    directory.mkdir()
    path = directory / "events.jsonl"
    with path.open("w", encoding="utf-8") as handle:
        for _seq, event_type, payload, recorded_at in rows:
            record = dict(payload)
            record["type"] = event_type
            stamp = recorded_at.astimezone(UTC).isoformat() if hasattr(
                recorded_at, "astimezone") else recorded_at
            record["ts"] = stamp
            handle.write(json.dumps(record) + "\n")
    return directory


def _replay_graph(tmp_path, rows: list[tuple], tag: str) -> TortoiseSDK:
    directory = _journal_directory(tmp_path, rows, tag)
    sdk = TortoiseSDK(
        str(tmp_path / f"replay-{tag}.db"),
        graph_name=f"test_16310_replay_{tag}",
        event_log_path=str(tmp_path / f"replay-{tag}.events.jsonl"),
    )
    try:
        sdk._get_proj().rebuild_all(str(directory), confirm_destructive=True)
    except BaseException:
        sdk.close()
        raise
    return sdk


def _restore_graph(dsn: str, tenant: tuple[str, str], tmp_path,
                   tag: str) -> FalkorProjection:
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
        cache_graph=restore.g.name, project=restore,
    )
    assert outcome.nodes_written >= 1, outcome.render()
    return restore


def _assert_created_at_everywhere(
        admin, dsn: str, tenant: tuple[str, str], graph, entities: dict,
        rows: list[tuple], tmp_path, tag: str) -> dict[str, str]:
    """Live graph, typed row, journal replay and table restore all agree."""
    expected: dict[str, str] = {}
    replay = _replay_graph(tmp_path, rows, tag)
    restore = _restore_graph(dsn, tenant, tmp_path, tag)
    try:
        for name, (label, table, node_id, props) in entities.items():
            live = _node_props(graph, label, node_id)["createdAt"]
            typed = _typed_row(admin, table, tenant, node_id, "created_at")[0]
            replayed = _node_props(replay._get_proj().g, label, node_id)["createdAt"]
            restored = _node_props(restore.g, label, node_id)["createdAt"]
            assert live == typed == replayed == restored, (
                name, live, typed, replayed, restored)
            expected[name] = live
            for key, value in props.items():
                assert _node_props(graph, label, node_id).get(key) == value, (
                    name, key, value)
                assert _node_props(replay._get_proj().g, label, node_id).get(key) == value, (
                    name, key, value)
                assert _node_props(restore.g, label, node_id).get(key) == value, (
                    name, key, value)
    finally:
        replay.close()
        restore.close()
    return expected


def test_repeat_registration_plan_preserves_created_at_for_entity_and_session():
    """DB-free seam: the conflict update coalesces first time and still updates metadata."""
    for record_type, table, payload in (
        ("ObjectRegistered", "object", {
            "type": "ObjectRegistered", "ts": "T2", "id": "obj-16310",
            "name": "Cedar Shed", "objectKind": "core:place",
            "createdAt": "2026-12-15T05:22:00+00:00", "title": "Annex",
        }),
        ("SubjectAdded", "subject", {
            "type": "SubjectAdded", "ts": "T2", "id": "sub-16310",
            "name": "Team Elm", "subjectKind": "core:team",
            "createdAt": "2026-12-15T05:22:00+00:00", "note": "regional",
        }),
        ("SessionRecorded", "session", {
            "type": "SessionRecorded", "ts": "T2", "id": "sess-16310",
            "created_at": "2026-12-15T05:22:00+00:00", "turn_count": 2,
        }),
    ):
        statements = rp.mutations_for(
            payload, org_id="org-16310", graph_id="graph-16310")
        upsert = next(s for s in statements
                      if s.sql.startswith(f"INSERT INTO public.{table} ("))
        assert (f"created_at = COALESCE({table}.created_at, EXCLUDED.created_at)"
                in upsert.sql), (record_type, upsert.sql)
        if table == "object":
            assert "title = EXCLUDED.title" in upsert.sql
        if table == "subject":
            assert "props = subject.props || EXCLUDED.props" in upsert.sql


def test_16310_repeat_registration_preserves_created_at_across_all_views(
        tmp_path, monkeypatch):
    dsn = os.environ.get(RECORD_DB_ENV)
    if not dsn:
        pytest.skip(f"{RECORD_DB_ENV} not set — no Postgres record for this lane")
    psycopg2 = pytest.importorskip("psycopg2")
    from tortoise import record_writer as rw

    with closing(psycopg2.connect(dsn)) as admin:
        admin.autocommit = True
        _ensure_record_schema(admin)
        monkeypatch.setenv(rw.RECORD_DSN_ENV, _app_role_dsn(dsn))
        monkeypatch.setenv("TORTOISE_RECORD_SERVE", "record")
        monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
        try:
            _drive_all_scenarios(admin, dsn, tmp_path)
        finally:
            rw._release_pooled_connections()


def _drive_all_scenarios(admin, dsn: str, tmp_path) -> None:
    with mock.patch(_EMBED_PATCH, _embed):
        # ── Main tenant: four initial registrations, repeat the first two ──
        tenant = _new_tenant()
        _seed_tenant(admin, tenant)
        events_dir = tmp_path / "events-main"
        events_dir.mkdir()
        sdk = TortoiseSDK(
            str(tmp_path / "graph-main.db"),
            graph_name="test_16310_main",
            event_log_path=str(events_dir / "events.jsonl"),
        )
        try:
            with use_record_tenant(*tenant):
                cedar = sdk.create_entity(
                    "object", "Cedar Shed", objectKind="core:place")
                elm = sdk.create_entity(
                    "subject", "Team Elm", subjectKind="core:team")
                ash = sdk.create_entity(
                    "object", "Ash Shed", objectKind="core:place")
                maple = sdk.create_entity(
                    "subject", "Team Maple", subjectKind="core:team")
            ids = {
                "cedar": (cedar, "Object", "ObjectRegistered", "object"),
                "elm": (elm, "Subject", "SubjectAdded", "subject"),
                "ash": (ash, "Object", "ObjectRegistered", "object"),
                "maple": (maple, "Subject", "SubjectAdded", "subject"),
            }
            entities = {}
            for name, (response, label, _event, table) in ids.items():
                node_id = response["node"]["id"]
                assert response["identity"]["id"] == node_id
                entities[name] = (label, table, node_id, {})
            first = {}
            for name, (label, table, node_id, _props) in entities.items():
                first[name] = _node_props(
                    sdk._get_proj().g, label, node_id)["createdAt"]
                typed = _typed_row(admin, table, tenant, node_id, "created_at")[0]
                assert typed == first[name], (name, typed, first[name])

            # Repeat the first two registrations twice with no supplied date.
            for _ in range(2):
                time.sleep(0.01)
                with use_record_tenant(*tenant):
                    cedar_repeat = sdk.create_entity(
                        "object", "Cedar Shed", objectKind="core:place")
                    elm_repeat = sdk.create_entity(
                        "subject", "Team Elm", subjectKind="core:team")
                assert cedar_repeat["node"]["id"] == entities["cedar"][2]
                assert elm_repeat["node"]["id"] == entities["elm"][2]

            rows = _journal_rows(admin, tenant)
            for name in ("cedar", "elm", "ash", "maple"):
                label, table, node_id, _props = entities[name]
                graph_props = _node_props(sdk._get_proj().g, label, node_id)
                assert graph_props["createdAt"] == first[name], name
                assert _typed_row(
                    admin, table, tenant, node_id, "created_at")[0] == first[name]
                events = _registrations(rows, node_id)
                expected_count = 3 if name in ("cedar", "elm") else 1
                assert len(events) == expected_count, (name, events)
                assert events[0]["createdAt"] == first[name], (name, events)
                for later in events[1:]:
                    assert later["createdAt"] != first[name], (
                        "a repeat mention must record its own seen time", name, later)

            # Legitimate metadata updates on a repeat registration survive, and
            # must not move the birth time.
            time.sleep(0.01)
            with use_record_tenant(*tenant):
                sdk.create_entity(
                    "object", "Cedar Shed", objectKind="core:place",
                    title="Cedar Shed Annex")
                sdk.create_entity(
                    "subject", "Team Elm", subjectKind="core:team",
                    note="regional")
            entities["cedar"] = ("Object", "object", entities["cedar"][2],
                                 {"title": "Cedar Shed Annex"})
            entities["elm"] = ("Subject", "subject", entities["elm"][2],
                               {"note": "regional"})
            assert _typed_row(admin, "object", tenant, entities["cedar"][2],
                              "title")[0] == "Cedar Shed Annex"
            subject_props = _typed_row(admin, "subject", tenant,
                                       entities["elm"][2], "props")[0]
            assert subject_props.get("note") == "regional"
            rows = _journal_rows(admin, tenant)
            assert _assert_created_at_everywhere(
                admin, dsn, tenant, sdk._get_proj().g, entities, rows,
                tmp_path, "main") == first

            # ── Distinct tenant: same names, independent identity and time ──
            time.sleep(0.01)
            tenant2 = _new_tenant()
            _seed_tenant(admin, tenant2)
            events2_dir = tmp_path / "events-other"
            events2_dir.mkdir()
            sdk2 = TortoiseSDK(
                str(tmp_path / "graph-other.db"),
                graph_name="test_16310_other",
                event_log_path=str(events2_dir / "events.jsonl"),
            )
            try:
                with use_record_tenant(*tenant2):
                    other_obj = sdk2.create_entity(
                        "object", "Cedar Shed", objectKind="core:place")
                    other_sub = sdk2.create_entity(
                        "subject", "Team Elm", subjectKind="core:team")
                other_entities = {
                    "other_obj": ("Object", "object", other_obj["node"]["id"], {}),
                    "other_sub": ("Subject", "subject", other_sub["node"]["id"], {}),
                }
                assert other_entities["other_obj"][2] != entities["cedar"][2]
                assert other_entities["other_sub"][2] != entities["elm"][2]
                other_first = {}
                for name, (label, _table, node_id, _props) in other_entities.items():
                    other_first[name] = _node_props(
                        sdk2._get_proj().g, label, node_id)["createdAt"]
                    assert other_first[name] != first[
                        "cedar" if name == "other_obj" else "elm"]
                time.sleep(0.01)
                with use_record_tenant(*tenant2):
                    sdk2.create_entity(
                        "object", "Cedar Shed", objectKind="core:place")
                    sdk2.create_entity(
                        "subject", "Team Elm", subjectKind="core:team")
                rows2 = _journal_rows(admin, tenant2)
                assert _assert_created_at_everywhere(
                    admin, dsn, tenant2, sdk2._get_proj().g, other_entities,
                    rows2, tmp_path, "other") == other_first
                # The other tenant's repeat left the original tenant untouched.
                assert _typed_row(
                    admin, "object", tenant, entities["cedar"][2],
                    "created_at")[0] == first["cedar"]
                assert _typed_row(
                    admin, "subject", tenant, entities["elm"][2],
                    "created_at")[0] == first["elm"]
            finally:
                sdk2.close()

            # ── Legacy NULL created_at: a stub row adopts the mention time ──
            tenant3 = _new_tenant()
            _seed_tenant(admin, tenant3)
            legacy_obj_id = "obj-legacy-16310"
            legacy_sub_id = "sub-legacy-16310"
            with closing(admin.cursor()) as cur:
                cur.execute(
                    "INSERT INTO public.node_identity "
                    "(org_id, graph_id, node_label, node_key) "
                    "VALUES (%s, %s, 'Object', %s)", (*tenant3, legacy_obj_id))
                cur.execute(
                    "INSERT INTO public.object "
                    "(org_id, graph_id, node_key, node_label, id, name, "
                    "object_kind, created_at) "
                    "VALUES (%s, %s, %s, 'Object', %s, 'Legacy Shed', "
                    "'core:place', NULL)",
                    (*tenant3, legacy_obj_id, legacy_obj_id))
                cur.execute(
                    "INSERT INTO public.node_identity "
                    "(org_id, graph_id, node_label, node_key) "
                    "VALUES (%s, %s, 'Subject', %s)", (*tenant3, legacy_sub_id))
                cur.execute(
                    "INSERT INTO public.subject "
                    "(org_id, graph_id, node_key, node_label, id, name, "
                    "subject_kind, created_at) "
                    "VALUES (%s, %s, %s, 'Subject', %s, 'Legacy Team', "
                    "'core:team', NULL)",
                    (*tenant3, legacy_sub_id, legacy_sub_id))
            events3_dir = tmp_path / "events-legacy"
            events3_dir.mkdir()
            sdk3 = TortoiseSDK(
                str(tmp_path / "graph-legacy.db"),
                graph_name="test_16310_legacy",
                event_log_path=str(events3_dir / "events.jsonl"),
            )
            try:
                sdk3._get_proj().g.query(
                    "MERGE (o:Object {id:$id}) SET o.name=$name",
                    params={"id": legacy_obj_id, "name": "Legacy Shed"})
                sdk3._get_proj().g.query(
                    "MERGE (s:Subject {id:$id}) SET s.name=$name",
                    params={"id": legacy_sub_id, "name": "Legacy Team"})
                with use_record_tenant(*tenant3):
                    legacy_obj = sdk3.create_entity(
                        "object", "Legacy Shed", objectKind="core:place")
                    legacy_sub = sdk3.create_entity(
                        "subject", "Legacy Team", subjectKind="core:team")
                assert legacy_obj["node"]["id"] == legacy_obj_id
                assert legacy_sub["node"]["id"] == legacy_sub_id
                legacy_entities = {
                    "legacy_obj": ("Object", "object", legacy_obj_id, {}),
                    "legacy_sub": ("Subject", "subject", legacy_sub_id, {}),
                }
                rows3 = _journal_rows(admin, tenant3)
                for _name, (label, table, node_id, _props) in legacy_entities.items():
                    live = _node_props(
                        sdk3._get_proj().g, label, node_id)["createdAt"]
                    assert isinstance(live, str) and live
                    assert _typed_row(
                        admin, table, tenant3, node_id, "created_at")[0] == live
                    events = _registrations(rows3, node_id)
                    assert len(events) == 1 and events[0]["createdAt"] == live
                assert _assert_created_at_everywhere(
                    admin, dsn, tenant3, sdk3._get_proj().g, legacy_entities,
                    rows3, tmp_path, "legacy")
            finally:
                sdk3.close()
        finally:
            sdk.close()
