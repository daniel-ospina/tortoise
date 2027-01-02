"""#16303 — PointSuperseded CORRECTS survives scoped Postgres table restore.

A live ``supersede_knowledge(old, new)`` writes the ``CORRECTS`` edge in the
graph and journals ``PointSuperseded``; the record projection stores the
successor only in ``public.point.props->>'superseded_by'`` and writes no
``public.relation`` row.  A table-driven rebuild therefore lost the edge and
``get_historical_knowledge(new, <earlier date>)`` could not reach the replaced
claim.

The fix derives ``(new)-[:CORRECTS]->(old)`` from that canonical record carrier
inside the record view (both ``read_record_view`` and the rebuild seam), only
when both endpoints exist in the scoped view and no explicit relation already
covers the pair.  The tests pin that contract directly and, when a disposable
Postgres is provided by ``TEST_RECORD_DB_URI``, across live graph, journal replay
and scoped table restore.
"""
from __future__ import annotations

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
from tortoise import record_restore as rrestore
from tortoise import record_writer
from tortoise.embeddings import EMBEDDING_DIM
from tortoise.projection import FalkorProjection
from tortoise.record_writer import use_record_tenant
from tortoise.sdk import TortoiseSDK

pytestmark = pytest.mark.record_postgres

_DIM = EMBEDDING_DIM if isinstance(EMBEDDING_DIM, int) else 384
_EMBED_PATCH = "tortoise.embeddings.compute_embedding"


def _embed(text: str, max_tokens: int = 512):
    return [float(len(text))] + [0.25] * (_DIM - 1)


def _node(key: str, **props):
    return cp.RecordNode(
        label="Point", key=key,
        props={"id": key, "status": "superseded", **props})


def test_derived_corrects_handles_chain_and_refuses_unconnected_or_absent_endpoints():
    """Pure view contract: direction, chain, dedupe, and fail-closed absence."""
    old = _node("old", superseded_by="new")
    new = _node("new", status="live")
    derived = cp.derive_supersession_relations((old, new))
    assert [(r.rel_type, r.src_key, r.tgt_key)
            for r in derived] == [("CORRECTS", "new", "old")]
    # Idempotent when the derived edge is already in the relation list.
    assert cp.derive_supersession_relations((old, new), derived) == derived
    # An explicit CORRECTS row is never doubled.
    explicit = cp.RecordRelation(
        rel_type="CORRECTS", src_label="Point", src_key="new",
        tgt_label="Point", tgt_key="old")
    assert cp.derive_supersession_relations((old, new), (explicit,)) == (explicit,)

    # Multi-step chain A <- B <- C derives both hops, in the graph direction.
    a = _node("a", superseded_by="b")
    b = _node("b", superseded_by="c")
    c = _node("c", status="live")
    chain = cp.derive_supersession_relations((a, b, c))
    assert {(r.src_key, r.tgt_key) for r in chain} == {("b", "a"), ("c", "b")}

    # Unconnected pair, missing/cross-scope successor, and self-link all stay
    # unconnected — no fabricated edge.
    assert cp.derive_supersession_relations(
        (_node("a", status="live"), _node("b", status="live"))) == ()
    assert cp.derive_supersession_relations((old,)) == ()
    assert cp.derive_supersession_relations(
        (_node("a", superseded_by="a"), _node("a", status="live"))) == ()
    # A non-point node cannot be a CORRECTS endpoint.
    other = cp.RecordNode(label="Object", key="new", props={"id": "new"})
    assert cp.derive_supersession_relations((old, other)) == ()

    # An open-set `superseded_by` prop on a still-live point is not a
    # supersession: the live graph and replay carry no CORRECTS edge for it,
    # so deriving one here would fabricate history on restore.
    live_with_prop = _node("live", status="live", superseded_by="new")
    assert cp.derive_supersession_relations((live_with_prop, new)) == ()
    # PointInvalidated marks `outdated` without changing status, and does
    # carry the CORRECTS edge in the live graph.
    invalidated = _node("inv", status="live", outdated=True,
                        superseded_by="new")
    assert [(r.src_key, r.tgt_key) for r in
            cp.derive_supersession_relations((invalidated, new))] == [
        ("new", "inv")]


def test_rebuild_from_a_directly_built_view_derives_corrects(tmp_path):
    """The rebuild seam (not just read_record_view) materializes CORRECTS."""
    nodes = (
        _node("old", superseded_by="new", content="old fact"),
        _node("new", status="live", content="new fact"),
        _node("live-prop", status="live", superseded_by="new",
              content="never superseded"),
    )
    proj = FalkorProjection(str(tmp_path / "seam.db"),
                            graph_name="test_16303_seam")
    try:
        proj.rebuild_from_record(cp.RecordView(nodes=nodes),
                                 confirm_destructive=True)
        edges = {(r[0], r[1]) for r in proj.g.ro_query(
            "MATCH (a:Point)-[:CORRECTS]->(b:Point) RETURN a.id, b.id"
        ).result_set}
        assert edges == {("new", "old")}
    finally:
        proj.close()


def _point_row(sdk: TortoiseSDK, pid: str) -> dict:
    rows = sdk._get_proj().g.ro_query(
        "MATCH (n:Point {id:$id}) RETURN properties(n)", params={"id": pid},
    ).result_set
    assert rows, f"point {pid} missing from graph"
    return dict(rows[0][0])


def _point_count(sdk: TortoiseSDK) -> int:
    rows = sdk._get_proj().g.ro_query(
        "MATCH (n:Point) RETURN count(n)").result_set
    return int(rows[0][0])


def _corrects_edges(sdk: TortoiseSDK) -> set[tuple[str, str]]:
    rows = sdk._get_proj().g.ro_query(
        "MATCH (a:Point)-[:CORRECTS]->(b:Point) RETURN a.id, b.id",
    ).result_set
    return {(r[0], r[1]) for r in rows}


def _found(sdk: TortoiseSDK, point_id: str, at_date: str,
           expected_id: str, expected_content: str) -> None:
    out = sdk.get_historical_knowledge(point_id, at_date)
    assert out["status"] == "found", out
    assert out["valid_point"]["id"] == expected_id, out
    assert out["valid_point"]["content"] == expected_content, out


def _absent(sdk: TortoiseSDK, point_id: str, at_date: str) -> None:
    out = sdk.get_historical_knowledge(point_id, at_date)
    assert out["status"] == "absent" and out["found"] is False, out


def _write_pair(sdk: TortoiseSDK, first: tuple[str, str],
                second: tuple[str, str]) -> tuple[str, str]:
    bundle = {"points": [
        {"kind": "statement", "content": first[0], "validFrom": first[1]},
        {"kind": "statement", "content": second[0], "validFrom": second[1]},
    ]}
    res = sdk.write_knowledge_batch(bundle)
    assert res["created"]["points"] == 2, res
    old, new = res["ids"]["points"]
    return old, new


def _replayed_sdk(events_dir, tmp_path, tag: str) -> TortoiseSDK:
    sdk = TortoiseSDK(
        str(tmp_path / f"replay-{tag}.db"),
        graph_name=f"test_16303_replay_{tag}",
        event_log_path=str(tmp_path / f"replay-{tag}.jsonl"))
    sdk._get_proj().rebuild_all(str(events_dir), confirm_destructive=True)
    return sdk


def _restored_sdk(dsn: str, tenant: tuple[str, str], tmp_path,
                  tag: str) -> tuple[cp.RecordView, TortoiseSDK]:
    psycopg2 = pytest.importorskip("psycopg2")
    conn = psycopg2.connect(_app_role_dsn(dsn))
    try:
        view = cp.read_record_view(conn, org_id=tenant[0], graph_id=tenant[1])
        conn.rollback()
    finally:
        conn.close()
    db = str(tmp_path / f"restore-{tag}.db")
    graph = f"test_16303_restore_{tag}"
    restore = FalkorProjection(db, graph_name=graph)
    try:
        outcome = rrestore.restore_from_record_view(
            view, org_id=tenant[0], graph_id=tenant[1],
            cache_graph=restore.g.name, project=restore)
        assert outcome.nodes_written >= 1, outcome.render()
    finally:
        restore.close()
    return view, TortoiseSDK(db, graph_name=graph)


def _assert_pair_view(sdk: TortoiseSDK, old: str, new: str,
                      old_content: str, new_content: str) -> None:
    assert _point_count(sdk) == 2
    assert _corrects_edges(sdk) == {(new, old)}
    _found(sdk, new, "2026-05-14", old, old_content)
    _found(sdk, new, "2026-06-14", new, new_content)
    # Direct lookup of the replaced ID still answers inside its own window.
    _found(sdk, old, "2026-05-14", old, old_content)
    old_props = _point_row(sdk, old)
    new_props = _point_row(sdk, new)
    assert old_props.get("validFrom") == "2026-05-04", old_props
    assert old_props.get("validTo") == "2026-06-04", old_props
    assert new_props.get("validFrom") == "2026-06-04", new_props
    assert old_props.get("content") == old_content, old_props
    assert new_props.get("content") == new_content, new_props


def test_16303_corrects_pair_survives_live_replay_restore_and_controls(
        tmp_path, monkeypatch):
    """Real Postgres: positive pair, chain, no-correction, deleted endpoint and
    cross-tenant non-leak across live, journal replay and scoped table restore."""
    dsn = os.environ.get(RECORD_DB_ENV)
    if not dsn:
        pytest.skip(f"{RECORD_DB_ENV} not set — no Postgres record for this lane")
    psycopg2 = pytest.importorskip("psycopg2")
    _ = psycopg2

    with closing(psycopg2.connect(dsn)) as admin:
        admin.autocommit = True
        _ensure_record_schema(admin)
        monkeypatch.setenv(record_writer.RECORD_DSN_ENV, _app_role_dsn(dsn))
        monkeypatch.setenv("TORTOISE_RECORD_SERVE", "record")
        monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")

        with mock.patch(_EMBED_PATCH, _embed):
            # ── 1. Positive May/June correction ────────────────────────────
            tenant = _new_tenant()
            _seed_tenant(admin, tenant)
            events = tmp_path / "events-positive"
            events.mkdir()
            live = TortoiseSDK(
                str(tmp_path / "live-positive.db"),
                graph_name="test_16303_live_positive",
                event_log_path=str(events / "events.jsonl"))
            try:
                with use_record_tenant(*tenant):
                    old, new = _write_pair(
                        live,
                        ("The gallery opens at 8.", "2026-05-04"),
                        ("The gallery opens at 10.", "2026-06-04"))
                    res = live.supersede_knowledge(old, new)
                    assert res.get("corrected_by") == new, res
                _assert_pair_view(live, old, new,
                                  "The gallery opens at 8.",
                                  "The gallery opens at 10.")
                replay = _replayed_sdk(events, tmp_path, "positive")
                try:
                    _assert_pair_view(replay, old, new,
                                      "The gallery opens at 8.",
                                      "The gallery opens at 10.")
                finally:
                    replay.close()
                view, restored = _restored_sdk(dsn, tenant, tmp_path, "positive")
                try:
                    assert any(r.rel_type == "CORRECTS" for r in view.relations)
                    _assert_pair_view(restored, old, new,
                                      "The gallery opens at 8.",
                                      "The gallery opens at 10.")
                finally:
                    restored.close()
            finally:
                live.close()

            # ── 2. Multi-step chain A <- B <- C ────────────────────────────
            tenant_c = _new_tenant()
            _seed_tenant(admin, tenant_c)
            events_c = tmp_path / "events-chain"
            events_c.mkdir()
            live_c = TortoiseSDK(
                str(tmp_path / "live-chain.db"),
                graph_name="test_16303_live_chain",
                event_log_path=str(events_c / "events.jsonl"))
            try:
                with use_record_tenant(*tenant_c):
                    a, b = _write_pair(
                        live_c,
                        ("The gallery opens at 8.", "2026-05-04"),
                        ("The gallery opens at 10.", "2026-06-04"))
                    c_res = live_c.write_knowledge_batch({"points": [{
                        "kind": "statement",
                        "content": "The gallery opens at 12.",
                        "validFrom": "2026-07-04"}]})
                    c = c_res["ids"]["points"][0]
                    live_c.supersede_knowledge(a, b)
                    live_c.supersede_knowledge(b, c)

                def _assert_chain(sdk: TortoiseSDK) -> None:
                    assert _point_count(sdk) == 3
                    assert _corrects_edges(sdk) == {(b, a), (c, b)}
                    _found(sdk, c, "2026-05-14", a, "The gallery opens at 8.")
                    _found(sdk, c, "2026-06-14", b, "The gallery opens at 10.")
                    _found(sdk, c, "2026-07-14", c, "The gallery opens at 12.")

                _assert_chain(live_c)
                replay_c = _replayed_sdk(events_c, tmp_path, "chain")
                try:
                    _assert_chain(replay_c)
                finally:
                    replay_c.close()
                _view_c, restored_c = _restored_sdk(
                    dsn, tenant_c, tmp_path, "chain")
                try:
                    _assert_chain(restored_c)
                finally:
                    restored_c.close()
            finally:
                live_c.close()

            # ── 3. No-correction control ───────────────────────────────────
            tenant_n = _new_tenant()
            _seed_tenant(admin, tenant_n)
            events_n = tmp_path / "events-control"
            events_n.mkdir()
            live_n = TortoiseSDK(
                str(tmp_path / "live-control.db"),
                graph_name="test_16303_live_control",
                event_log_path=str(events_n / "events.jsonl"))
            try:
                with use_record_tenant(*tenant_n):
                    old_n, new_n = _write_pair(
                        live_n,
                        ("The gallery opens at 8.", "2026-05-04"),
                        ("The gallery opens at 10.", "2026-06-04"))

                def _assert_control(sdk: TortoiseSDK) -> None:
                    assert _point_count(sdk) == 2
                    assert _corrects_edges(sdk) == set()
                    _absent(sdk, new_n, "2026-05-14")
                    _found(sdk, new_n, "2026-06-14", new_n,
                           "The gallery opens at 10.")
                    _found(sdk, old_n, "2026-05-14", old_n,
                           "The gallery opens at 8.")

                _assert_control(live_n)
                replay_n = _replayed_sdk(events_n, tmp_path, "control")
                try:
                    _assert_control(replay_n)
                finally:
                    replay_n.close()
                _view_n, restored_n = _restored_sdk(
                    dsn, tenant_n, tmp_path, "control")
                try:
                    _assert_control(restored_n)
                finally:
                    restored_n.close()
            finally:
                live_n.close()

            # ── 4. Deleted successor endpoint: no fabricated edge ──────────
            tenant_d = _new_tenant()
            _seed_tenant(admin, tenant_d)
            events_d = tmp_path / "events-deleted"
            events_d.mkdir()
            live_d = TortoiseSDK(
                str(tmp_path / "live-deleted.db"),
                graph_name="test_16303_live_deleted",
                event_log_path=str(events_d / "events.jsonl"))
            try:
                with use_record_tenant(*tenant_d):
                    old_d, new_d = _write_pair(
                        live_d,
                        ("The gallery opens at 8.", "2026-05-04"),
                        ("The gallery opens at 10.", "2026-06-04"))
                    live_d.supersede_knowledge(old_d, new_d)
                    assert live_d.delete_knowledge(new_d) is True

                def _assert_deleted(sdk: TortoiseSDK) -> None:
                    assert _corrects_edges(sdk) == set()
                    _found(sdk, old_d, "2026-05-14", old_d,
                           "The gallery opens at 8.")

                _assert_deleted(live_d)
                replay_d = _replayed_sdk(events_d, tmp_path, "deleted")
                try:
                    _assert_deleted(replay_d)
                finally:
                    replay_d.close()
                _view_d, restored_d = _restored_sdk(
                    dsn, tenant_d, tmp_path, "deleted")
                try:
                    _assert_deleted(restored_d)
                finally:
                    restored_d.close()
            finally:
                live_d.close()

            # ── 5. Cross-scope non-leak ────────────────────────────────────
            # Scope X holds an old point whose record carrier names tenant 1's
            # successor id, but that successor exists only in tenant 1. The
            # scoped view/restore must not bind an edge across the tenant
            # boundary (nor fabricate one for an absent in-scope endpoint).
            tenant_x = _new_tenant()
            _seed_tenant(admin, tenant_x)
            events_x = tmp_path / "events-cross"
            events_x.mkdir()
            live_x = TortoiseSDK(
                str(tmp_path / "live-cross.db"),
                graph_name="test_16303_live_cross",
                event_log_path=str(events_x / "events.jsonl"))
            try:
                with use_record_tenant(*tenant_x):
                    res_x = live_x.write_knowledge_batch({"points": [{
                        "kind": "statement",
                        "content": "The gallery opens at 8.",
                        "validFrom": "2026-05-04"}]})
                    old_x = res_x["ids"]["points"][0]
                with closing(admin.cursor()) as cur:
                    cur.execute(
                        "UPDATE public.point SET props = props || "
                        "jsonb_build_object('superseded_by', %s) "
                        "WHERE org_id=%s AND graph_id=%s AND node_key=%s",
                        (new, tenant_x[0], tenant_x[1], old_x))
                # `new` exists in tenant 1 only, never in scope X.
                assert _corrects_edges(live_x) == set()
                replay_x = _replayed_sdk(events_x, tmp_path, "cross")
                try:
                    assert _corrects_edges(replay_x) == set()
                    _found(replay_x, old_x, "2026-05-14", old_x,
                           "The gallery opens at 8.")
                finally:
                    replay_x.close()
                view_x, restored_x = _restored_sdk(
                    dsn, tenant_x, tmp_path, "cross")
                try:
                    assert not any(r.rel_type == "CORRECTS"
                                   for r in view_x.relations)
                    assert _corrects_edges(restored_x) == set()
                    _found(restored_x, old_x, "2026-05-14", old_x,
                           "The gallery opens at 8.")
                finally:
                    restored_x.close()
            finally:
                live_x.close()
