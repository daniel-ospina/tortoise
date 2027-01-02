"""#16304 — absent replacement text must not clear a Point's content in the record.

Repeating ``write_knowledge_batch`` with a key / validFrom / quote used to emit a
``PointRevised`` carrying ``new_content: null``.  The graph fold treats that as
"no content edit" (``#5240``), but the record projection copied the null into
``public.point.content``.  A record-sourced restore then materialised a statement
without its text, while the live graph and event replay still had it.

This file pins all four matrix rows and the three controls (metadata-only update,
deliberate text edit, explicit empty-string clear) against live graph, record
plan, Postgres row, table restore and event replay.
"""
from __future__ import annotations

import hashlib
import json
import os
from contextlib import closing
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
from tortoise import record_writer
from tortoise.embeddings import EMBEDDING_DIM
from tortoise.projection import FalkorProjection
from tortoise.record_writer import use_record_tenant
from tortoise.sdk import TortoiseSDK

pytestmark = pytest.mark.record_postgres

_DIM = EMBEDDING_DIM if isinstance(EMBEDDING_DIM, int) else 384
_EMBED_PATCH = "tortoise.embeddings.compute_embedding"
_MATRIX = (
    ("none", {}),
    ("key", {"key": "local-hours"}),
    ("validFrom", {"validFrom": "2026-05-04"}),
    ("quote", {"quote": "We open at eight."}),
)


def _embed(text: str, max_tokens: int = 512):
    return [float(len(text))] + [0.25] * (_DIM - 1)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _records(events_dir) -> list[dict]:
    out: list[dict] = []
    for path in sorted(events_dir.glob("*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                out.append(json.loads(line))
    return out


def _point_props(sdk: TortoiseSDK, pid: str) -> dict:
    rows = sdk._get_proj().g.ro_query(
        "MATCH (n:Point {id:$id}) RETURN properties(n)",
        params={"id": pid},
    ).result_set
    assert rows, f"point {pid} missing from graph"
    return dict(rows[0][0])


def _content_columns(record: dict) -> tuple[list[str], dict]:
    statements = rp.mutations_for(record, org_id="org-16304", graph_id="graph-16304")
    patches = [s for s in statements if "UPDATE public.point" in s.sql]
    assert patches, f"PointRevised planned no point patch: {record!r}"
    columns = list(patches[0].columns)
    bound = dict(zip(patches[0].param_columns, patches[0].params, strict=True))
    return columns, bound


def _assert_no_null_content_plan(events_dir) -> None:
    revised = [r for r in _records(events_dir)
               if r.get("type") == "PointRevised"]
    for rec in revised:
        if rec.get("new_content") is None:
            cols, bound = _content_columns(rec)
            assert "content" not in cols, (rec, bound)
            assert "content" not in bound


def _drive_repeat_row(sdk: TortoiseSDK, slug: str, extra: dict) -> tuple[str, str]:
    text = f"We open at eight. [{slug}]"
    first = sdk.write_knowledge_batch(
        {"points": [{"kind": "statement", "content": text, **extra}]})
    pid = first["ids"]["points"][0]
    assert first["created"]["points"] == 1
    for _ in range(2):
        repeated = sdk.write_knowledge_batch(
            {"points": [{"kind": "statement", "content": text, **extra}]})
        assert repeated["ids"]["points"] == [pid]
        assert repeated["deduped"]["points"] == 1

    props = _point_props(sdk, pid)
    assert props.get("content") == text, (slug, props)
    assert props.get("content_hash") == _sha(text), (slug, props)
    return pid, text


def test_record_projection_treats_null_new_content_as_absent_but_empty_as_clear():
    """The root seam: null is no edit, "" is a real clear (#5240/#16304)."""
    absent = {"type": "PointRevised", "id": "p1", "new_content": None,
              "validFrom": "2026-05-04"}
    cols, bound = _content_columns(absent)
    assert "content" not in cols, f"null new_content planned content write: {bound}"
    assert "content" not in bound

    missing = {"type": "PointRevised", "id": "p1",
               "validFrom": "2026-05-04"}
    cols, _bound = _content_columns(missing)
    assert "content" not in cols

    cleared = {"type": "PointRevised", "id": "p1", "new_content": ""}
    cols, bound = _content_columns(cleared)
    assert "content" in cols, f"explicit empty clear was dropped: {bound}"
    assert bound["content"] == ""

    edited = {"type": "PointRevised", "id": "p1", "new_content": "new sentence"}
    cols, bound = _content_columns(edited)
    assert "content" in cols
    assert bound["content"] == "new sentence"


def test_repeats_keep_live_text_and_never_plan_a_null_content_overwrite(tmp_path):
    """DB-free half: all four matrix rows keep live graph text and hash."""
    events_dir = tmp_path / "events"
    events_dir.mkdir()
    with mock.patch(_EMBED_PATCH, _embed):
        sdk = TortoiseSDK(str(tmp_path / "graph.db"),
                          graph_name="test_16304_live",
                          event_log_path=str(events_dir / "events.jsonl"))
        try:
            for slug, extra in _MATRIX:
                _drive_repeat_row(sdk, slug, extra)
        finally:
            sdk.close()
        _assert_no_null_content_plan(events_dir)


def _restored_props(dsn: str, tenant: tuple[str, str], pid: str,
                    tmp_path, tag: str) -> dict:
    psycopg2 = pytest.importorskip("psycopg2")
    conn = psycopg2.connect(_app_role_dsn(dsn))
    try:
        view = cp.read_record_view(
            conn, org_id=tenant[0], graph_id=tenant[1])
        conn.rollback()
    finally:
        conn.close()
    restore = FalkorProjection(str(tmp_path / f"restore-{tag}.db"))
    try:
        outcome = rrestore.restore_from_record_view(
            view, org_id=tenant[0], graph_id=tenant[1],
            cache_graph=restore.g.name, project=restore)
        assert outcome.nodes_written >= 1, outcome.render()
        rows = restore.g.ro_query(
            "MATCH (n:Point {id:$id}) RETURN properties(n)",
            params={"id": pid},
        ).result_set
        assert rows, f"restored graph missing point {pid}"
        return dict(rows[0][0])
    finally:
        restore.close()


def _replayed_props(events_dir, tmp_path, pid: str, tag: str) -> dict:
    sdk = TortoiseSDK(str(tmp_path / f"replay-{tag}.db"),
                      graph_name=f"test_16304_replay_{tag}",
                      event_log_path=str(tmp_path / f"replay-{tag}.jsonl"))
    try:
        sdk._get_proj().rebuild_all(str(events_dir), confirm_destructive=True)
        return _point_props(sdk, pid)
    finally:
        sdk.close()


def _assert_all_views(dsn, admin, sdk, tenant, pid, events_dir, tmp_path,
                      tag: str, expected: str) -> None:
    live = _point_props(sdk, pid)
    assert live.get("content") == expected, live
    assert live.get("content_hash") == _sha(expected), live

    with closing(admin.cursor()) as cur:
        cur.execute(
            "SELECT content FROM public.point "
            "WHERE org_id=%s AND graph_id=%s AND node_key=%s",
            (*tenant, pid),
        )
        row = cur.fetchone()
    assert row is not None, "public.point row missing"
    assert row[0] == expected, f"public.point.content = {row[0]!r}"

    with use_record_tenant(*tenant):
        served_meta: dict = {}
        served = sdk._get_point(pid, served_out=served_meta)
    assert served_meta.get("servedFrom") == "record", served_meta
    assert served.get("content") == expected, served
    # public.point has no content_hash column: the record-served response
    # derives it from content, so a NULL content also removed this field.
    assert served.get("content_hash") == _sha(expected), served

    restored = _restored_props(dsn, tenant, pid, tmp_path, tag)
    assert restored.get("content") == expected, restored

    replayed = _replayed_props(events_dir, tmp_path, pid, tag)
    assert replayed.get("content") == expected, replayed
    assert replayed.get("content_hash") == _sha(expected), replayed


def test_16304_matrix_controls_preserve_content_in_record_restore_and_replay(
        tmp_path, monkeypatch):
    """Real Postgres: matrix rows, metadata update, text edit and empty clear."""
    dsn = os.environ.get(RECORD_DB_ENV)
    if not dsn:
        pytest.skip(f"{RECORD_DB_ENV} not set — no Postgres record for this lane")
    psycopg2 = pytest.importorskip("psycopg2")

    with closing(psycopg2.connect(dsn)) as admin:
        admin.autocommit = True
        _ensure_record_schema(admin)
        monkeypatch.setenv(record_writer.RECORD_DSN_ENV, _app_role_dsn(dsn))
        monkeypatch.setenv("TORTOISE_RECORD_SERVE", "record")
        monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")

        with mock.patch(_EMBED_PATCH, _embed):
            for idx, (slug, extra) in enumerate(_MATRIX):
                tenant = _new_tenant()
                _seed_tenant(admin, tenant)
                events_dir = tmp_path / f"events-{slug}"
                events_dir.mkdir()
                sdk = TortoiseSDK(str(tmp_path / f"graph-{slug}.db"),
                                  graph_name=f"test_16304_m{idx}",
                                  event_log_path=str(events_dir / "events.jsonl"))
                try:
                    with use_record_tenant(*tenant):
                        pid, text = _drive_repeat_row(sdk, slug, extra)
                    _assert_no_null_content_plan(events_dir)
                    _assert_all_views(
                        dsn, admin, sdk, tenant, pid, events_dir, tmp_path,
                        f"m{idx}", text)
                finally:
                    sdk.close()

            # Controls: metadata-only update, deliberate text edit, "" clear.
            tenant = _new_tenant()
            _seed_tenant(admin, tenant)
            events_dir = tmp_path / "events-controls"
            events_dir.mkdir()
            sdk = TortoiseSDK(str(tmp_path / "graph-controls.db"),
                              graph_name="test_16304_controls",
                              event_log_path=str(events_dir / "events.jsonl"))
            try:
                with use_record_tenant(*tenant):
                    created = sdk.write_knowledge_batch({"points": [{
                        "kind": "statement", "content": "Original sentence."}]})
                    pid = created["ids"]["points"][0]
                _assert_all_views(
                    dsn, admin, sdk, tenant, pid, events_dir, tmp_path,
                    "created", "Original sentence.")

                with use_record_tenant(*tenant):
                    sdk._update_point(pid, validTo="2030-01-01T00:00:00+00:00")
                _assert_all_views(
                    dsn, admin, sdk, tenant, pid, events_dir, tmp_path,
                    "metadata", "Original sentence.")

                with use_record_tenant(*tenant):
                    sdk._update_point(pid, content="Deliberate revised sentence.")
                _assert_all_views(
                    dsn, admin, sdk, tenant, pid, events_dir, tmp_path,
                    "edit", "Deliberate revised sentence.")

                with use_record_tenant(*tenant):
                    sdk._update_point(pid, content="")
                _assert_all_views(
                    dsn, admin, sdk, tenant, pid, events_dir, tmp_path,
                    "clear", "")
            finally:
                sdk.close()
