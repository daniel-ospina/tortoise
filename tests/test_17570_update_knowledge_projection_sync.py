"""#17570 — update_knowledge must advance updatedAt and stay consistent across reads.

The live defect: ``tortoise_update_knowledge(id, props={"tags": [...]})``
committed the new tags to the durable record, but:
* ``updatedAt`` stayed at the seeded instant, so ``/v1/talking-points?since=``
  never advanced its cursor;
* ``list_knowledge`` and ``GET /v1/talking-points`` still read the stale
  FalkorDB cache row left behind by a record-first (over-cap / evicted) write.

These tests pin the three halves together:
1. embedded/cache path: every ``update_knowledge`` mutation bumps ``updatedAt``
   monotonically and ``get_entity`` / ``list_knowledge`` / talking points all
   read the new value immediately;
2. cache-fold-denial (record-first) path: the journaled payload + record
   projection carry ``updatedAt``/``tags``/``talkingPointStatus`` and retractions
   persist the mutation instant into ``updated_at``;
3. record-served read path: when ``TORTOISE_RECORD_SERVE`` is armed,
   ``get_entity``, ``list_knowledge`` and GET ``/v1/talking-points`` serve the
   updated record rather than the stale cache row.
"""
from __future__ import annotations

import asyncio
import json
import threading
from datetime import datetime
from types import SimpleNamespace

import pytest

from tests._record_driver_doubles import Psycopg2ConnectionDouble
from tortoise import record_projection as rp
from tortoise import record_serve
from tortoise.allowance_gate import (
    CacheFoldDenial,
    cache_fold_denial_scope,
    clear_cache_fold_denial,
)
from tortoise.sdk import TortoiseSDK
from tortoise.talking_points import poll_talking_points, read_talking_points


def _sdk(tmp_path, name: str) -> TortoiseSDK:
    base = tmp_path / name
    base.mkdir(parents=True, exist_ok=True)
    return TortoiseSDK(
        str(base / "graph.db"),
        event_log_path=str(base / "events.jsonl"),
    )


def _parse(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _denial() -> CacheFoldDenial:
    return CacheFoldDenial(
        dimension="graph_storage",
        used=200,
        limit=100,
        allowance=100,
        estimated=False,
        detail="storage cap reached",
    )


# ── 1. embedded/cache path: monotonic clock + all reads ─────────────────────


def test_update_knowledge_advances_updated_at_and_reads_consistently(tmp_path):
    sdk = _sdk(tmp_path, "embedded")
    try:
        old_stamp = "2026-12-27T13:50:00Z"
        created = sdk.create_entity(
            "point", "Claim X",
            pointKind="marketing:talkingPoint",
            talkingPointId="tp-1",
            updatedAt=old_stamp,
            updated_at=old_stamp,
            tags=["category-architecture", "v1-seed", "d6"],
        )
        pid = created["node"]["id"]

        out = sdk.update_knowledge(
            pid, tags=["category-architecture", "v1-seed", "d6", "single_pillar"],
        )
        assert out["tags"] == [
            "category-architecture", "v1-seed", "d6", "single_pillar",
        ]
        assert _parse(out["updatedAt"]) > _parse(old_stamp)
        assert out["updated_at"] == out["updatedAt"]

        entity = sdk.get_entity(pid)
        assert entity["tags"] == out["tags"]
        assert entity["updatedAt"] == out["updatedAt"]

        listed = sdk._list_knowledge(
            point_kind="marketing:talkingPoint", limit=10,
        )
        row = listed["results"][0]
        assert row["tags"] == out["tags"]
        assert row["updatedAt"] == out["updatedAt"]

        tps = read_talking_points(sdk)
        assert tps[0]["tags"] == out["tags"]
        assert tps[0]["updated_at"] == out["updatedAt"]
        polled = poll_talking_points(sdk, since=old_stamp)
        assert polled["count"] == 1
        assert polled["items"][0]["tags"] == out["tags"]
        assert polled["cursor"] == out["updatedAt"]

        # Status transition advances the clock again and is visible everywhere.
        out2 = sdk.update_knowledge(pid, talkingPointStatus="invalidated")
        assert _parse(out2["updatedAt"]) > _parse(out["updatedAt"])
        tps2 = read_talking_points(sdk)
        assert tps2[0]["status"] == "invalidated"
        assert tps2[0]["updated_at"] == out2["updatedAt"]
        assert sdk.get_entity(pid)["updatedAt"] == out2["updatedAt"]
        listed2 = sdk._list_knowledge(
            point_kind="marketing:talkingPoint", limit=10,
        )
        assert listed2["results"][0]["updatedAt"] == out2["updatedAt"]

        # Retraction via invalid_at advances the clock and is visible on all 3.
        out3 = sdk.update_knowledge(pid, invalid_at="2026-12-28T00:00:00Z")
        assert _parse(out3["updatedAt"]) > _parse(out2["updatedAt"])
        assert out3["status"] == "retracted"
        tps3 = read_talking_points(sdk)
        assert tps3[0]["status"] == "retracted"
        assert tps3[0]["updated_at"] == out3["updatedAt"]
        assert sdk.get_entity(pid)["updatedAt"] == out3["updatedAt"]
        listed3 = sdk._list_knowledge(
            point_kind="marketing:talkingPoint", include_retracted=True, limit=10,
        )
        assert listed3["results"][0]["status"] == "retracted"
        assert listed3["results"][0]["updatedAt"] == out3["updatedAt"]

        # Monotonic even against a future-dated stored stamp.
        future = "2099-01-01T00:00:00Z"
        pid2 = sdk.create_entity(
            "point", "Future stamp", pointKind="marketing:talkingPoint",
            talkingPointId="tp-2", updatedAt=future, updated_at=future,
            tags=["old"],
        )["node"]["id"]
        out4 = sdk.update_knowledge(pid2, tags=["new"])
        assert _parse(out4["updatedAt"]) > _parse(future)
        assert out4["updatedAt"] > future  # lexical TEXT ordering too
    finally:
        sdk.close()


# ── 2. cache-fold-denial (record-first): journal + record projection ────────


def test_record_first_update_journals_clock_and_projection_persists_it(
    tmp_path, monkeypatch,
):
    sdk = _sdk(tmp_path, "denial")
    try:
        old_stamp = "2026-12-27T13:50:00Z"
        pid = sdk.create_entity(
            "point", "Claim X", pointKind="marketing:talkingPoint",
            talkingPointId="tp-1", updatedAt=old_stamp,
            updated_at=old_stamp, tags=["old"],
        )["node"]["id"]
        denial = _denial()
        log_path = tmp_path / "denial" / "events.jsonl"
        before_content_none = len(log_path.read_text(encoding="utf-8").splitlines())
        with cache_fold_denial_scope(denial):
            sdk.update_knowledge(pid, content=None)
        assert len(log_path.read_text(encoding="utf-8").splitlines()) == before_content_none

        with cache_fold_denial_scope(denial):
            out = sdk.update_knowledge(pid, tags=["old", "new"])
        stamp1 = out["updatedAt"]
        assert _parse(stamp1) > _parse(old_stamp)

        with cache_fold_denial_scope(denial):
            out2 = sdk.update_knowledge(pid, talkingPointStatus="invalidated")
        stamp2 = out2["updatedAt"]
        assert _parse(stamp2) > _parse(stamp1)

        with cache_fold_denial_scope(denial):
            out3 = sdk.update_knowledge(pid, invalid_at="2026-12-28T00:00:00Z")
        stamp3 = out3["updatedAt"]
        assert _parse(stamp3) > _parse(stamp2)

        events = [
            json.loads(line)
            for line in (tmp_path / "denial" / "events.jsonl").read_text(
                encoding="utf-8").splitlines()
            if line.strip()
        ]
        mutated = [
            e for e in events
            if e.get("type") == "EntityMutated"
            and e.get("label") == "Point" and e.get("id") == pid
        ]
        assert len(mutated) == 2, mutated
        assert mutated[0]["state"]["tags"] == ["old", "new"]
        assert mutated[0]["state"]["updatedAt"] == stamp1
        assert mutated[1]["state"]["talkingPointStatus"] == "invalidated"
        assert mutated[1]["state"]["updatedAt"] == stamp2

        # The record projection writes each mutation instant into updated_at,
        # including PointRetracted (whose instant rides the envelope `ts`).
        plan_mut1 = rp.replay_plan(
            [mutated[0]], org_id="org-1", graph_id="g1", position=False,
        )
        assert any(
            "updated_at = %s" in st.sql and stamp1 in st.params
            for st in plan_mut1
        ), [st.sql for st in plan_mut1]

        retracted = [
            e for e in events
            if e.get("type") == "PointRetracted" and e.get("id") == pid
        ]
        assert retracted and retracted[0]["ts"] == stamp3
        plan_retract = rp.replay_plan(
            [retracted[0]], org_id="org-1", graph_id="g1", position=False,
        )
        assert any(
            "status = %s" in st.sql and "retracted" in st.params
            and "updated_at = %s" in st.sql and stamp3 in st.params
            for st in plan_retract
        ), [(st.sql, st.params) for st in plan_retract]

        # Status-only cache-fold-denial return also carries the stamped clock.
        status_pid = sdk.create_entity(
            "point", "Status claim", pointKind="marketing:talkingPoint",
            talkingPointId="tp-status", updatedAt=old_stamp,
            updated_at=old_stamp, tags=["x"],
        )["node"]["id"]
        with cache_fold_denial_scope(denial):
            status_out = sdk.update_knowledge(status_pid, status="retracted")
        assert _parse(status_out["updatedAt"]) > _parse(old_stamp)

        # PointInvalidated / PointSuperseded carry their envelope ts into
        # updated_at the same way.
        for etype in ("PointInvalidated", "PointSuperseded"):
            ev = {
                "type": etype, "id": pid, "ts": stamp3,
                "corrected_by": "p-corrector" if etype == "PointInvalidated" else None,
                "new_id": "p-new" if etype == "PointSuperseded" else None,
                "outdated": True,
            }
            plan = rp.replay_plan(
                [ev], org_id="org-1", graph_id="g1", position=False,
            )
            assert any(
                "updated_at = %s" in st.sql and stamp3 in st.params
                for st in plan
            ), (etype, [(st.sql, st.params) for st in plan])
    finally:
        sdk.close()


def test_record_serve_fallback_counts_and_record_mode_fails_closed(
    tmp_path, monkeypatch,
):
    monkeypatch.delenv("TORTOISE_RECORD_ORG_ID", raising=False)
    monkeypatch.delenv("TORTOISE_RECORD_GRAPH_ID", raising=False)
    sdk = _sdk(tmp_path, "fallback")
    try:
        sdk.create_entity(
            "point", "Claim X", pointKind="marketing:talkingPoint",
            talkingPointId="tp-1", updatedAt="2026-12-27T13:50:00Z",
            tags=["a"],
        )
        monkeypatch.setenv(record_serve.RECORD_SERVE_ENV, record_serve.MODE_PREFER)
        monkeypatch.setenv("TORTOISE_RECORD_DSN", "postgresql://fake/fake")
        record_serve.reset_fallback_counts()
        listed = sdk._list_knowledge(point_kind="marketing:talkingPoint", limit=10)
        assert listed["total"] == 1
        assert len(read_talking_points(sdk)) == 1
        # list_knowledge notes one fallback for the listing + one for its kind
        # resolution; talking points notes its own listing fallback.
        assert record_serve.fallback_counts() == {
            record_serve.FALLBACK_RECORD_TENANT_UNRESOLVED: 3,
        }

        monkeypatch.setenv(record_serve.RECORD_SERVE_ENV, record_serve.MODE_RECORD)
        with pytest.raises(record_serve.RecordServeError):
            sdk._list_knowledge(point_kind="marketing:talkingPoint", limit=10)
        with pytest.raises(record_serve.RecordServeError):
            read_talking_points(sdk)
    finally:
        sdk.close()


# ── 3. record-served reads (fake Postgres, tenant-scoped) ────────────────────


class _FakePgStore:
    """Minimal tenant-scoped Postgres double for the record read queries."""

    def __init__(self, org_id: str, graph_id: str) -> None:
        self.org_id = org_id
        self.graph_id = graph_id
        self.points: list[dict] = []
        self.open_count = 0

    def seed_from_props(self, pid: str, props: dict) -> None:
        cols = rp.table_columns().get("point", frozenset())
        refused = rp.refused_props_names().get("point", frozenset())
        row = {
            "org_id": self.org_id,
            "graph_id": self.graph_id,
            "node_key": pid,
            "id": pid,
            "props": {},
        }
        tail = {}
        for k, v in props.items():
            col = rp.snake(k)
            if k in ("id", "org_id", "graph_id", "node_key"):
                continue
            if col in refused or k in refused:
                continue
            if col in cols:
                row[col] = v
            else:
                tail[k] = v
        row["id"] = pid
        row["node_key"] = pid
        row["props"] = tail
        self.points = [r for r in self.points if r["node_key"] != pid]
        self.points.append(row)

    def update_point(self, pid: str, state: dict) -> None:
        row = next((r for r in self.points if r["node_key"] == pid), None)
        if row is None:
            return
        cols = rp.table_columns().get("point", frozenset())
        refused = rp.refused_props_names().get("point", frozenset())
        tail = dict(row.get("props") or {})
        for k, v in state.items():
            col = rp.snake(k)
            if k in ("id", "org_id", "graph_id", "node_key"):
                continue
            if col in refused or k in refused:
                continue
            if col in cols:
                row[col] = v
            else:
                tail[k] = v
        row["props"] = tail

    def open_connection(self, *_args, **_kwargs):
        self.open_count += 1
        return _FakePgConn(self)


class _FakePgConn(Psycopg2ConnectionDouble):
    def __init__(self, store: _FakePgStore) -> None:
        self.store = store
        self.tenant_org_id: str | None = None
        self.closed = False

    def cursor(self):
        return _FakePgCursor(self)

    def close(self) -> None:
        self.closed = True


class _FakePgCursor:
    def __init__(self, conn: _FakePgConn) -> None:
        self.conn = conn
        self._rows: list = []
        self.description = None

    def _allowed(self, org_id: str, graph_id: str) -> bool:
        return (
            self.conn.tenant_org_id == self.conn.store.org_id
            and org_id == self.conn.store.org_id
            and graph_id == self.conn.store.graph_id
        )

    def _filtered_points(self, sql: str, params) -> list[dict]:
        org_id, graph_id = params[0], params[1]
        if not self._allowed(org_id, graph_id):
            return []
        idx = 2
        excluded = None
        vis = None
        kinds = None
        kcids = None
        legacy_kinds = None
        if "coalesce(p.status, '') <> ALL(%s)" in sql:
            excluded = set(params[idx])
            idx += 1
        if "p.node_key = ANY(%s)" in sql:
            vis = set(params[idx])
            idx += 1
        if "p.point_kind = ANY(%s)" in sql:
            kinds = set(params[idx])
            idx += 1
        if "p.kind_concept_id = ANY(%s)" in sql:
            kcids = set(params[idx])
            idx += 1
        if "p.props ->> 'kind' = ANY(%s)" in sql:
            legacy_kinds = set(params[idx])
            idx += 1
        remaining = list(params[idx:])
        limit = None
        offset = 0
        if " LIMIT %s" in sql:
            if " OFFSET %s" in sql:
                limit, offset = int(remaining[-2]), int(remaining[-1])
            else:
                limit = int(remaining[-1])
        elif " OFFSET %s" in sql and remaining:
            offset = int(remaining[-1])
        out = []
        for row in self.conn.store.points:
            if row["org_id"] != org_id or row["graph_id"] != graph_id:
                continue
            if ("coalesce(p.is_operator, false) = false" in sql
                    and (row.get("is_operator") or row.get("op_type"))):
                continue
            if excluded is not None and (row.get("status") or "") in excluded:
                continue
            if ("coalesce(p.outdated, false) IS NOT TRUE" in sql
                    and row.get("outdated") is True):
                continue
            if vis is not None and row["node_key"] not in vis:
                continue
            if (kinds is not None or kcids is not None
                    or legacy_kinds is not None):
                ok = ((kinds is not None and row.get("point_kind") in kinds)
                      or (kcids is not None
                          and row.get("kind_concept_id") in kcids)
                      or (legacy_kinds is not None
                          and (row.get("props") or {}).get("kind")
                          in legacy_kinds))
                if not ok:
                    continue
            out.append(dict(row))
        out.sort(
            key=lambda r: (
                str(r.get("created_at") or r.get("ingested_at") or ""),
                str(r["node_key"]),
            ),
            reverse=True,
        )
        if limit is not None:
            out = out[offset:offset + limit]
        elif offset:
            out = out[offset:]
        return out

    def execute(self, sql: str, params=()) -> None:
        params = tuple(params or ())
        self._rows = []
        self.description = None
        if sql in rp.TENANT_GUC_PROLOGUE_SQLS:
            self.conn.tenant_org_id = str(params[0]) if params else None
            return
        if sql == rp.TENANT_SCOPE_SQL:
            self._rows = [(self.conn.tenant_org_id, False)]
            self.description = [("current_setting",), ("rolbypassrls",)]
            return
        if "set_config('statement_timeout'" in sql or "set_config('idle_in_transaction_session_timeout'" in sql:
            self._rows = [(1,)]
            self.description = [("set_config",)]
            return
        if "FROM public.concept" in sql or "FROM public.relation" in sql:
            return
        if "FROM public.point p" in sql:
            rows = self._filtered_points(sql, params)
            if "SELECT count(*) AS n" in sql:
                self._rows = [{"n": len(rows)}]
            else:
                self._rows = rows
            return
        if ("SELECT updated_at" in sql
                and "props ->> 'updatedAt'" in sql
                and "FROM public.point " in sql):
            if len(params) >= 2 and self._allowed(params[0], params[1]):
                for row in self.conn.store.points:
                    if row["org_id"] != params[0] or row["graph_id"] != params[1]:
                        continue
                    props = row.get("props") or {}
                    self._rows.append((
                        row.get("updated_at"),
                        row.get("created_at"),
                        props.get("updatedAt"),
                        props.get("updated_at"),
                        props.get("createdAt"),
                        props.get("created_at"),
                    ))
            return
        if "FROM public.point" in sql and "WHERE org_id = %s AND graph_id = %s" in sql:
            if len(params) >= 3:
                org_id, graph_id, key = params[0], params[1], params[2]
                if self._allowed(org_id, graph_id):
                    self._rows = [
                        dict(r) for r in self.conn.store.points
                        if r["org_id"] == org_id and r["graph_id"] == graph_id
                        and r["node_key"] == key
                    ]
            return
        return

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def close(self) -> None:
        return None


def test_record_served_reads_see_updated_knowledge_immediately(
    tmp_path, monkeypatch,
):
    import tortoise.hosted_api as hosted_api
    from tortoise import record_writer

    store = _FakePgStore("org-17570", "graph-17570")
    denial = _denial()
    old_stamp = "2026-12-27T13:50:00Z"

    monkeypatch.delenv(record_serve.RECORD_SERVE_ENV, raising=False)
    monkeypatch.delenv("TORTOISE_RECORD_DSN", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    record_serve.reset_fallback_counts()
    clear_cache_fold_denial()

    sdk = _sdk(tmp_path, "record")
    real_close = sdk.close
    monkeypatch.setattr(sdk, "close", lambda: None)
    try:
        pid = sdk.create_entity(
            "point", "Claim X", pointKind="marketing:talkingPoint",
            talkingPointId="tp-1", updatedAt=old_stamp,
            updated_at=old_stamp,
            tags=["category-architecture", "v1-seed", "d6"],
        )["node"]["id"]
        store.seed_from_props(pid, sdk._get_point(pid))

        # Arm record serving + fake tenant-scoped Postgres; record-first writes
        # update the fake record row from the journaled event.
        monkeypatch.setenv(record_serve.RECORD_SERVE_ENV, record_serve.MODE_RECORD)
        monkeypatch.setenv("TORTOISE_RECORD_DSN", "postgresql://fake/fake")
        monkeypatch.setattr(record_serve, "open_record", store.open_connection)
        sdk._record_tenant = (store.org_id, store.graph_id)

        def _apply_record(record, **kwargs):
            etype = record.get("type")
            if etype == "EntityMutated" and record.get("label") == "Point":
                store.update_point(record.get("id"), record.get("state") or {})
            elif etype == "PointRetracted":
                state = {"status": "retracted", "updatedAt": record.get("ts")}
                if record.get("valid_to") is not None:
                    state["validTo"] = record["valid_to"]
                store.update_point(record.get("id"), state)
            elif etype == "PointInvalidated":
                state = {
                    "outdated": True, "updatedAt": record.get("ts"),
                    "expiredAt": record.get("expired_at"),
                }
                if record.get("valid_to") is not None:
                    state["validTo"] = record["valid_to"]
                store.update_point(record.get("id"), state)
            return SimpleNamespace(
                applied=True, refusal=None, outcome="applied", events=0,
                first_seq=None, last_seq=None,
            )

        monkeypatch.setattr(record_writer, "write_live_record", _apply_record)

        with cache_fold_denial_scope(denial):
            out = sdk.update_knowledge(
                pid,
                tags=["category-architecture", "v1-seed", "d6", "single_pillar"],
            )
        new_stamp = out["updatedAt"]
        assert _parse(new_stamp) > _parse(old_stamp)
        assert store.points[0]["tags"] == out["tags"]
        assert store.points[0]["updated_at"] == new_stamp

        # 1. get_entity — servedFrom record, fresh tags + clock.
        served = sdk.get_entity(pid)
        assert served["servedFrom"] == "record"
        assert served["tags"] == out["tags"]
        assert served["updatedAt"] == new_stamp

        # 2. list_knowledge — record-served filtered list.
        listed = sdk._list_knowledge(point_kind="marketing:talkingPoint", limit=10)
        assert listed["total"] == 1
        assert listed["results"][0]["tags"] == out["tags"]
        assert listed["results"][0]["updatedAt"] == new_stamp

        # 3. GET /v1/talking-points — record-served portfolio + since cursor.
        import tortoise.supabase_control as supabase_control

        async def _inline(fn, **_kwargs):
            return fn()

        async def _noop_cp(_fn, **_kwargs):
            return None

        async def _noop_vis(_org, _req):
            return None

        async def _forbid_sdk_offload(_org, **_kwargs):
            raise AssertionError("_data_sdk_offloaded must not run on MODE_RECORD")

        org = {
            "org_id": store.org_id,
            "graph_id": store.graph_id,
            "graph_namespace": f"org_{store.org_id}_{store.graph_id}",
            "scopes": ["graphs:read"],
            "legacy_full_access": True,
        }
        monkeypatch.setattr(supabase_control, "is_supabase_enabled", lambda: True)
        monkeypatch.setattr(
            hosted_api, "_resolve_record_tenant",
            lambda _org: (store.org_id, store.graph_id),
        )
        monkeypatch.setattr(hosted_api, "_cp_offload", _noop_cp)
        monkeypatch.setattr(hosted_api, "_bind_http_ep_visibility_async", _noop_vis)
        monkeypatch.setattr(hosted_api, "_read_offload", _inline)
        monkeypatch.setattr(hosted_api, "_data_sdk_offloaded", _forbid_sdk_offload)
        body = asyncio.run(hosted_api.list_talking_points(org=org, since=old_stamp))
        assert body["count"] == 1
        assert body["items"][0]["tags"] == out["tags"]
        assert body["items"][0]["updated_at"] == new_stamp
        assert body["cursor"] == new_stamp

        # talkingPointStatus update via props advances clock + portfolio status.
        with cache_fold_denial_scope(denial):
            out2 = sdk.update_knowledge(pid, talkingPointStatus="invalidated")
        assert _parse(out2["updatedAt"]) > _parse(new_stamp)
        assert read_talking_points(sdk)[0]["status"] == "invalidated"
        assert read_talking_points(sdk)[0]["updated_at"] == out2["updatedAt"]

        # invalid_at retraction advances clock; record projection carries ts.
        with cache_fold_denial_scope(denial):
            out3 = sdk.update_knowledge(pid, invalid_at="2026-12-28T00:00:00Z")
        assert _parse(out3["updatedAt"]) > _parse(out2["updatedAt"])
        assert sdk.get_entity(pid)["status"] == "retracted"
        assert sdk.get_entity(pid)["updatedAt"] == out3["updatedAt"]
        tps = read_talking_points(sdk)
        assert tps[0]["status"] == "retracted"
        assert tps[0]["updated_at"] == out3["updatedAt"]
        listed_all = sdk._list_knowledge(
            point_kind="marketing:talkingPoint", include_retracted=True, limit=10,
        )
        assert listed_all["results"][0]["status"] == "retracted"
        assert listed_all["results"][0]["updatedAt"] == out3["updatedAt"]

        assert store.open_count > 0
    finally:
        monkeypatch.setattr(sdk, "close", real_close)
        real_close()
        clear_cache_fold_denial()


# ── 4. Cycle 1 review regressions ───────────────────────────────────────────


def test_interleaved_points_share_graph_wide_monotonic_clock(
    tmp_path, monkeypatch,
):
    import tortoise.sdk as sdk_mod

    sdk = _sdk(tmp_path, "interleaved")
    try:
        seed = "2026-01-01T00:00:00Z"
        a = sdk.create_entity(
            "point", "Point A", pointKind="marketing:talkingPoint",
            talkingPointId="tp-a", updatedAt=seed, updated_at=seed,
            tags=["a"],
        )["node"]["id"]
        b = sdk.create_entity(
            "point", "Point B", pointKind="marketing:talkingPoint",
            talkingPointId="tp-b", updatedAt=seed, updated_at=seed,
            tags=["b"],
        )["node"]["id"]
        clock = ["2027-01-01T00:00:00.100000+00:00"]
        monkeypatch.setattr(sdk_mod, "_now_iso", lambda: clock[0])

        out_a1 = sdk.update_knowledge(a, tags=["a", "1"])
        out_a2 = sdk.update_knowledge(a, tags=["a", "2"])
        assert _parse(out_a2["updatedAt"]) > _parse(out_a1["updatedAt"])
        cursor = poll_talking_points(sdk)["cursor"]
        assert cursor == out_a2["updatedAt"]

        # Wall clock advances only within the ORIGINAL second.
        clock[0] = "2027-01-01T00:00:00.200000+00:00"
        out_b = sdk.update_knowledge(b, tags=["b", "1"])
        assert _parse(out_b["updatedAt"]) > _parse(cursor)
        assert out_b["updatedAt"] > cursor
        delta = poll_talking_points(sdk, since=cursor)
        assert "tp-b" in {i["talking_point_id"] for i in delta["items"]}

        # An invalidation on the other interleaved point also clears it.
        clock[0] = "2027-01-01T00:00:00.300000+00:00"
        out_inv = sdk.update_knowledge(a, invalid_at="2099-01-01T00:00:00Z")
        assert _parse(out_inv["updatedAt"]) > _parse(out_b["updatedAt"])
        assert out_inv["updatedAt"] > out_b["updatedAt"]
        delta2 = poll_talking_points(sdk, since=out_b["updatedAt"])
        assert "tp-a" in {i["talking_point_id"] for i in delta2["items"]}
    finally:
        sdk.close()


def test_record_served_operator_visibility_filters_before_paging(
    tmp_path, monkeypatch,
):
    from tortoise import ep_visibility
    from tortoise.ep_visibility import ep_visibility_scope

    store = _FakePgStore("org-17570", "graph-17570")
    monkeypatch.delenv(record_serve.RECORD_SERVE_ENV, raising=False)
    monkeypatch.delenv("TORTOISE_RECORD_DSN", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    clear_cache_fold_denial()
    sdk = _sdk(tmp_path, "recordop")
    try:
        op_props = dict(
            createdAt="2026-01-01T00:00:00Z", pointKind="operator",
            is_operator=True, op_type="AND", content="op",
        )
        store.seed_from_props("a", op_props)
        store.seed_from_props("b", op_props)
        monkeypatch.setenv(record_serve.RECORD_SERVE_ENV, record_serve.MODE_RECORD)
        monkeypatch.setenv("TORTOISE_RECORD_DSN", "postgresql://fake/fake")
        monkeypatch.setattr(record_serve, "open_record", store.open_connection)
        sdk._record_tenant = (store.org_id, store.graph_id)
        monkeypatch.setattr(
            ep_visibility, "operator_visible_endpoints",
            lambda graph, op_ids, visible_ids: ({"b"}, {}),
        )
        with ep_visibility_scope(frozenset({"a", "b"})):
            page = sdk._list_knowledge(point_kind="operator", limit=1)
        assert [r["id"] for r in page["results"]] == ["a"]
        assert page["total"] == 1
        assert page["hasMore"] is False

        def _topology_unavailable(graph, op_ids, visible_ids):
            raise RuntimeError("topology unavailable")

        monkeypatch.setattr(
            ep_visibility, "operator_visible_endpoints", _topology_unavailable,
        )
        with ep_visibility_scope(frozenset({"a", "b"})):
            hidden = sdk._list_knowledge(point_kind="operator", limit=1)
        assert hidden == {"results": [], "total": 0, "hasMore": False}
    finally:
        sdk.close()
        clear_cache_fold_denial()


def test_record_served_talking_points_include_legacy_kind_prop(
    tmp_path, monkeypatch,
):
    store = _FakePgStore("org-17570", "graph-17570")
    monkeypatch.delenv(record_serve.RECORD_SERVE_ENV, raising=False)
    monkeypatch.delenv("TORTOISE_RECORD_DSN", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    clear_cache_fold_denial()
    sdk = _sdk(tmp_path, "recordlegacy")
    try:
        store.seed_from_props("legacy", dict(
            kind="marketing:talkingPoint",
            talkingPointId="legacy",
            content="Legacy",
            updatedAt="2026-01-01T00:00:00Z",
            tags=["test"],
        ))
        monkeypatch.setenv(record_serve.RECORD_SERVE_ENV, record_serve.MODE_RECORD)
        monkeypatch.setenv("TORTOISE_RECORD_DSN", "postgresql://fake/fake")
        monkeypatch.setattr(record_serve, "open_record", store.open_connection)
        sdk._record_tenant = (store.org_id, store.graph_id)
        items = read_talking_points(sdk)
        assert [i["talking_point_id"] for i in items] == ["legacy"]
        assert items[0]["statement"] == "Legacy"
        assert items[0]["tags"] == ["test"]
        assert items[0]["updated_at"] == "2026-01-01T00:00:00Z"
    finally:
        sdk.close()
        clear_cache_fold_denial()


def test_mint_monotonic_updated_at_mixed_offsets_lexical_and_chronological():
    from tortoise.sdk import _mint_monotonic_updated_at

    stamps = ["2099-01-01T00:00:00Z", "2099-01-01T09:00:00+10:00"]
    minted = _mint_monotonic_updated_at(stamps, now="2098-01-01T00:00:00Z")
    for stamp in stamps:
        assert minted > stamp
        assert _parse(minted) > _parse(stamp)

    mixed = [
        "2099-01-01T09:00:00+10:00",
        "2098-12-31T23:00:00-01:00",
        "2099-01-01T09:00:00Z",
    ]
    minted_mixed = _mint_monotonic_updated_at(mixed, now="2099-01-01T00:00:00Z")
    for stamp in mixed:
        assert minted_mixed > stamp
        assert _parse(minted_mixed) > _parse(stamp)

def test_fresh_worker_graph_watermark_uses_persisted_cursor(
    tmp_path, monkeypatch,
):
    import tortoise.sdk as sdk_mod

    sdk = _sdk(tmp_path, "freshcursor")
    try:
        a = sdk.create_entity(
            "point", "Point A", pointKind="marketing:talkingPoint",
            talkingPointId="tp-a",
            updatedAt="2099-01-01T00:00:00Z",
            updated_at="2099-01-01T00:00:00Z",
            tags=["a"],
        )["node"]["id"]
        b = sdk.create_entity(
            "point", "Point B", pointKind="marketing:talkingPoint",
            talkingPointId="tp-b",
            updatedAt="2026-01-01T00:00:00Z",
            updated_at="2026-01-01T00:00:00Z",
            tags=["b"],
        )["node"]["id"]
        assert a and b
        monkeypatch.setattr(sdk_mod, "_updated_at_watermarks", {})
        monkeypatch.setattr(
            sdk_mod, "_now_iso",
            lambda: "2027-01-01T00:00:00.200000+00:00",
        )

        cursor = poll_talking_points(sdk)["cursor"]
        assert cursor == "2099-01-01T00:00:00Z"

        out = sdk.update_knowledge(b, talkingPointStatus="invalidated")
        assert out["updatedAt"] > cursor
        assert _parse(out["updatedAt"]) > _parse(cursor)

        delta = poll_talking_points(sdk, since=cursor)
        by_tp = {item["talking_point_id"]: item for item in delta["items"]}
        assert by_tp["tp-b"]["status"] == "invalidated"
        assert by_tp["tp-b"]["updated_at"] == out["updatedAt"]
    finally:
        sdk.close()


def test_cross_worker_graph_watermark_orders_writes_across_sdk_instances(
    tmp_path, monkeypatch,
):
    import tortoise.sdk as sdk_mod

    base = tmp_path / "crossworker"
    base.mkdir(parents=True, exist_ok=True)
    db_path = str(base / "graph.db")
    log_path = str(base / "events.jsonl")
    sdk_a = TortoiseSDK(db_path, event_log_path=log_path)
    sdk_b = TortoiseSDK(db_path, event_log_path=log_path)
    try:
        seed = "2026-01-01T00:00:00Z"
        a = sdk_a.create_entity(
            "point", "Point A", pointKind="marketing:talkingPoint",
            talkingPointId="tp-a", updatedAt="2099-01-01T00:00:00Z",
            updated_at="2099-01-01T00:00:00Z", tags=["a"],
        )["node"]["id"]
        b = sdk_a.create_entity(
            "point", "Point B", pointKind="marketing:talkingPoint",
            talkingPointId="tp-b", updatedAt=seed, updated_at=seed,
            tags=["b"],
        )["node"]["id"]
        monkeypatch.setattr(
            sdk_mod, "_now_iso",
            lambda: "2027-01-01T00:00:00.200000+00:00",
        )

        # Worker A mints and persists a stamp above the 2099 cursor.
        monkeypatch.setattr(sdk_mod, "_updated_at_watermarks", {})
        out_a = sdk_a.update_knowledge(a, tags=["a", "worker-a"])
        cursor_a = poll_talking_points(sdk_a)["cursor"]
        assert out_a["updatedAt"] > "2099-01-01T00:00:00Z"
        assert cursor_a == out_a["updatedAt"]

        # Worker B has no shared memory; it must still mint above worker A.
        monkeypatch.setattr(sdk_mod, "_updated_at_watermarks", {})
        out_b = sdk_b.update_knowledge(
            b, talkingPointStatus="invalidated",
        )
        assert out_b["updatedAt"] > cursor_a
        assert _parse(out_b["updatedAt"]) > _parse(cursor_a)

        delta = poll_talking_points(sdk_b, since=cursor_a)
        by_tp = {item["talking_point_id"]: item for item in delta["items"]}
        assert by_tp["tp-b"]["status"] == "invalidated"
        assert by_tp["tp-b"]["updated_at"] == out_b["updatedAt"]
    finally:
        sdk_a.close()
        sdk_b.close()


def test_graph_watermark_includes_record_store_persisted_updated_at(
    tmp_path, monkeypatch,
):
    import tortoise.sdk as sdk_mod
    from tortoise import record_writer

    store = _FakePgStore("org-17570", "graph-17570")
    monkeypatch.delenv(record_serve.RECORD_SERVE_ENV, raising=False)
    monkeypatch.delenv("TORTOISE_RECORD_DSN", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    clear_cache_fold_denial()
    sdk = _sdk(tmp_path, "recordwatermark")
    try:
        seed = "2026-01-01T00:00:00Z"
        pid = sdk.create_entity(
            "point", "Claim X", pointKind="marketing:talkingPoint",
            talkingPointId="tp-1", updatedAt=seed, updated_at=seed,
            tags=["old"],
        )["node"]["id"]
        store.seed_from_props(pid, sdk._get_point(pid))
        store.seed_from_props("other-point", dict(
            id="other-point",
            pointKind="marketing:talkingPoint",
            talkingPointId="tp-other",
            updatedAt="2099-01-01T00:00:00Z",
            updated_at="2099-01-01T00:00:00Z",
            tags=["other"],
        ))
        monkeypatch.setenv("TORTOISE_RECORD_DSN", "postgresql://fake/fake")
        monkeypatch.setattr(record_serve, "open_record", store.open_connection)
        sdk._record_tenant = (store.org_id, store.graph_id)
        monkeypatch.setattr(record_writer, "write_live_record", lambda *a, **k: SimpleNamespace(
            applied=True, refusal=None, outcome="applied", events=0,
            first_seq=None, last_seq=None,
        ))
        monkeypatch.setattr(sdk_mod, "_updated_at_watermarks", {})
        monkeypatch.setattr(
            sdk_mod, "_now_iso",
            lambda: "2027-01-01T00:00:00.200000+00:00",
        )

        with cache_fold_denial_scope(_denial()):
            out = sdk.update_knowledge(pid, tags=["old", "new"])
        assert out["updatedAt"] > "2099-01-01T00:00:00Z"
        assert _parse(out["updatedAt"]) > _parse("2099-01-01T00:00:00Z")
    finally:
        sdk.close()
        clear_cache_fold_denial()


def test_mint_monotonic_updated_at_same_second_fractional_against_whole_z():
    from tortoise.sdk import _mint_monotonic_updated_at

    cases = [
        (
            ["2099-01-01T00:00:00Z"],
            "2099-01-01T00:00:00.100000+00:00",
        ),
        (
            ["2099-01-01T00:00:00Z"],
            "2099-01-01T00:00:00.999999+00:00",
        ),
        (
            ["2099-01-01T00:00:00+00:00"],
            "2099-01-01T00:00:00.100000Z",
        ),
        (
            ["2099-01-01T00:00:00Z", "2099-01-01T00:00:00.050000+00:00"],
            "2099-01-01T00:00:00.200000+00:00",
        ),
        (
            ["2099-01-01T09:00:00+10:00", "2099-01-01T00:00:00Z"],
            "2099-01-01T00:00:00.100000Z",
        ),
    ]
    for prior, now in cases:
        minted = _mint_monotonic_updated_at(prior, now=now)
        for stamp in prior:
            assert minted > stamp, (prior, now, minted)
            assert _parse(minted) > _parse(stamp), (prior, now, minted)


# ── 5. Cycle 3 review regressions ───────────────────────────────────────────


def test_overlapping_writes_hold_mutation_clock_lock_through_commit(
    tmp_path, monkeypatch,
):
    """A paused mint must not let a peer publish a cursor past its later commit."""
    import tortoise.sdk as sdk_mod

    base = tmp_path / "overlapclock"
    base.mkdir(parents=True, exist_ok=True)
    db_path = str(base / "graph.db")
    log_path = str(base / "events.jsonl")
    sdk_a = TortoiseSDK(db_path, event_log_path=log_path)
    sdk_b = TortoiseSDK(db_path, event_log_path=log_path)
    try:
        a = sdk_a.create_entity(
            "point", "Point A", pointKind="marketing:talkingPoint",
            talkingPointId="tp-a",
            updatedAt="2099-01-01T00:00:00Z",
            updated_at="2099-01-01T00:00:00Z", tags=["a"],
        )["node"]["id"]
        b = sdk_a.create_entity(
            "point", "Point B", pointKind="marketing:talkingPoint",
            talkingPointId="tp-b",
            updatedAt="2026-01-01T00:00:00Z",
            updated_at="2026-01-01T00:00:00Z", tags=["b"],
        )["node"]["id"]
        monkeypatch.setattr(
            sdk_mod, "_now_iso",
            lambda: "2027-01-01T00:00:00.200000+00:00",
        )
        monkeypatch.setattr(sdk_mod, "_updated_at_watermarks", {})

        b_minted = threading.Event()
        resume_b = threading.Event()
        b_mint: list[str] = []
        orig_mint = sdk_mod.TortoiseSDK._mint_updated_at_for

        def _pausing_mint(self, previous):
            minted = orig_mint(self, previous)
            if threading.current_thread().name == "writer-b":
                b_mint.append(minted)
                b_minted.set()
                assert resume_b.wait(10), "writer B was never resumed"
            return minted

        monkeypatch.setattr(
            sdk_mod.TortoiseSDK, "_mint_updated_at_for", _pausing_mint)

        b_result: dict = {}

        def _run_b():
            try:
                b_result["out"] = sdk_b.update_knowledge(
                    b, talkingPointStatus="invalidated")
            except BaseException as exc:  # pragma: no cover - asserted below
                b_result["error"] = exc

        a_result: dict = {}

        def _run_a():
            try:
                a_result["out"] = sdk_a.update_knowledge(
                    a, tags=["a", "thread-a"])
            except BaseException as exc:  # pragma: no cover - asserted below
                a_result["error"] = exc

        t_b = threading.Thread(target=_run_b, name="writer-b")
        t_b.start()
        assert b_minted.wait(10), "writer B never minted"
        assert b_mint == ["2099-01-01T00:00:01Z"]

        t_a = threading.Thread(target=_run_a, name="writer-a")
        t_a.start()
        # With the scope lock  held through commit, A blocks behind B's paused
        # mint; without it A commits and publishes a cursor above B's commit.
        t_a.join(1.0)
        pre_resume_cursor = poll_talking_points(sdk_a)["cursor"]

        resume_b.set()
        t_b.join(10)
        t_a.join(10)
        assert not t_b.is_alive() and not t_a.is_alive()
        assert "error" not in b_result, b_result
        assert "error" not in a_result, a_result
        assert b_result["out"]["updatedAt"] == "2099-01-01T00:00:01Z"

        delta = poll_talking_points(sdk_a, since=pre_resume_cursor)
        by_tp = {item["talking_point_id"]: item for item in delta["items"]}
        assert by_tp["tp-b"]["status"] == "invalidated"
        assert by_tp["tp-b"]["updated_at"] == "2099-01-01T00:00:01Z"
        assert by_tp["tp-a"]["tags"] == ["a", "thread-a"]
        assert _parse(a_result["out"]["updatedAt"]) > _parse(
            b_result["out"]["updatedAt"])
    finally:
        sdk_a.close()
        sdk_b.close()


def test_legacy_created_at_watermark_prevents_stale_invalidation(
    tmp_path, monkeypatch,
):
    """A persisted legacy createdAt-only row floors the watermark after reopen."""
    import tortoise.sdk as sdk_mod
    from tortoise.projection import _graph_metadata_write_scope

    base = tmp_path / "legacycreated"
    base.mkdir(parents=True, exist_ok=True)
    db_path = str(base / "graph.db")
    log_path = str(base / "events.jsonl")
    sdk = TortoiseSDK(db_path, event_log_path=log_path)
    try:
        legacy = sdk.create_entity(
            "point", "Legacy point", pointKind="marketing:talkingPoint",
            talkingPointId="tp-legacy",
            createdAt="2099-01-01T00:00:00Z", tags=["legacy"],
        )["node"]["id"]
        with _graph_metadata_write_scope("test-fixture: legacy createdAt row"):
            sdk._get_proj().g.query(
                "MATCH (n:Point {id:$id}) SET n.createdAt = $ts "
                "REMOVE n.updatedAt, n.updated_at RETURN n.id",
                params={"id": legacy, "ts": "2099-01-01T00:00:00Z"},
            )
        b = sdk.create_entity(
            "point", "Point B", pointKind="marketing:talkingPoint",
            talkingPointId="tp-b", updatedAt="2026-01-01T00:00:00Z",
            updated_at="2026-01-01T00:00:00Z", tags=["b"],
        )["node"]["id"]
    finally:
        sdk.close()

    sdk = TortoiseSDK(db_path, event_log_path=log_path)
    try:
        monkeypatch.setattr(sdk_mod, "_updated_at_watermarks", {})
        monkeypatch.setattr(
            sdk_mod, "_now_iso",
            lambda: "2027-01-01T00:00:00.200000+00:00",
        )
        cursor = poll_talking_points(sdk)["cursor"]
        assert cursor == "2099-01-01T00:00:00Z"

        out = sdk.update_knowledge(b, talkingPointStatus="invalidated")
        assert out["updatedAt"] > cursor
        assert _parse(out["updatedAt"]) > _parse(cursor)

        delta = poll_talking_points(sdk, since=cursor)
        by_tp = {item["talking_point_id"]: item for item in delta["items"]}
        assert by_tp["tp-b"]["status"] == "invalidated"
        assert by_tp["tp-b"]["updated_at"] == out["updatedAt"]
    finally:
        sdk.close()


def test_graph_watermark_read_failure_fails_closed(tmp_path, monkeypatch):
    """A failed watermark read must refuse the write, not mint behind the cursor."""
    import tortoise.sdk as sdk_mod

    sdk = _sdk(tmp_path, "watermarkfail")
    try:
        sdk.create_entity(
            "point", "Point A", pointKind="marketing:talkingPoint",
            talkingPointId="tp-a",
            updatedAt="2099-01-01T00:00:00Z",
            updated_at="2099-01-01T00:00:00Z", tags=["a"],
        )
        b = sdk.create_entity(
            "point", "Point B", pointKind="marketing:talkingPoint",
            talkingPointId="tp-b",
            updatedAt="2026-01-01T00:00:00Z",
            updated_at="2026-01-01T00:00:00Z", tags=["b"],
        )["node"]["id"]
        cursor = poll_talking_points(sdk)["cursor"]
        assert cursor == "2099-01-01T00:00:00Z"
        monkeypatch.setattr(sdk_mod, "_updated_at_watermarks", {})
        monkeypatch.setattr(
            sdk_mod, "_now_iso",
            lambda: "2027-01-01T00:00:00.200000+00:00",
        )

        proj = sdk._get_proj()
        real_g = proj.g

        class _TimeoutOnWatermarkGraph:
            def __getattr__(self, name):
                return getattr(real_g, name)

            @staticmethod
            def _check(cypher):
                if ("MATCH (n:Point)" in cypher
                        and "n.createdAt IS NOT NULL" in cypher
                        and "RETURN n.updatedAt, n.updated_at, n.createdAt, "
                             "n.created_at" in cypher):
                    raise TimeoutError("injected watermark timeout")

            def ro_query(self, cypher, params=None, timeout=None):
                self._check(cypher)
                kwargs = {}
                if params is not None:
                    kwargs["params"] = params
                if timeout is not None:
                    kwargs["timeout"] = timeout
                return real_g.ro_query(cypher, **kwargs)

            def query(self, cypher, params=None, timeout=None):
                self._check(cypher)
                kwargs = {}
                if params is not None:
                    kwargs["params"] = params
                if timeout is not None:
                    kwargs["timeout"] = timeout
                return real_g.query(cypher, **kwargs)

        monkeypatch.setattr(proj, "g", _TimeoutOnWatermarkGraph())
        with pytest.raises(RuntimeError, match="watermark"):
            sdk.update_knowledge(b, talkingPointStatus="invalidated")
        monkeypatch.setattr(proj, "g", real_g)

        entity = sdk.get_entity(b)
        assert entity.get("talkingPointStatus") != "invalidated"
        assert entity.get("updatedAt") == "2026-01-01T00:00:00Z"
        delta = poll_talking_points(sdk, since=cursor)
        by_tp = {item["talking_point_id"]: item for item in delta["items"]}
        assert by_tp.get("tp-b", {}).get("status") != "invalidated"
    finally:
        sdk.close()


# ── 6. Cycle 4 review regressions ───────────────────────────────────────────


def test_graph_name_spelling_shares_mutation_clock_scope_and_lock(
    tmp_path, monkeypatch,
):
    """Default graph and explicit graph_name='tortoise' key the same clock."""
    import tortoise.sdk as sdk_mod

    base = tmp_path / "graphnamealias"
    base.mkdir(parents=True, exist_ok=True)
    db_path = str(base / "graph.db")
    log_path = str(base / "events.jsonl")
    sdk_a = TortoiseSDK(db_path, event_log_path=log_path)
    sdk_b = TortoiseSDK(
        db_path, event_log_path=log_path, graph_name="tortoise")
    try:
        assert sdk_a._resolved_graph_name() == "tortoise"
        assert sdk_b._resolved_graph_name() == "tortoise"
        assert sdk_a._mutation_clock_scope() == sdk_b._mutation_clock_scope()

        a = sdk_a.create_entity(
            "point", "Point A", pointKind="marketing:talkingPoint",
            talkingPointId="tp-a",
            updatedAt="2099-01-01T00:00:00Z",
            updated_at="2099-01-01T00:00:00Z", tags=["a"],
        )["node"]["id"]
        b = sdk_a.create_entity(
            "point", "Point B", pointKind="marketing:talkingPoint",
            talkingPointId="tp-b",
            updatedAt="2026-01-01T00:00:00Z",
            updated_at="2026-01-01T00:00:00Z", tags=["b"],
        )["node"]["id"]
        monkeypatch.setattr(
            sdk_mod, "_now_iso",
            lambda: "2027-01-01T00:00:00.200000+00:00",
        )
        monkeypatch.setattr(sdk_mod, "_updated_at_watermarks", {})

        b_minted = threading.Event()
        resume_b = threading.Event()
        b_mint: list[str] = []
        orig_mint = sdk_mod.TortoiseSDK._mint_updated_at_for

        def _pausing_mint(self, previous):
            minted = orig_mint(self, previous)
            if threading.current_thread().name == "writer-b":
                b_mint.append(minted)
                b_minted.set()
                assert resume_b.wait(10), "writer B was never resumed"
            return minted

        monkeypatch.setattr(
            sdk_mod.TortoiseSDK, "_mint_updated_at_for", _pausing_mint)

        b_result: dict = {}

        def _run_b():
            try:
                b_result["out"] = sdk_b.update_knowledge(
                    b, talkingPointStatus="invalidated")
            except BaseException as exc:  # pragma: no cover - asserted below
                b_result["error"] = exc

        a_result: dict = {}

        def _run_a():
            try:
                a_result["out"] = sdk_a.update_knowledge(
                    a, tags=["a", "thread-a"])
            except BaseException as exc:  # pragma: no cover - asserted below
                a_result["error"] = exc

        t_b = threading.Thread(target=_run_b, name="writer-b")
        t_b.start()
        assert b_minted.wait(10), "writer B never minted"
        assert b_mint == ["2099-01-01T00:00:01Z"]

        t_a = threading.Thread(target=_run_a, name="writer-a")
        t_a.start()
        t_a.join(1.0)
        assert t_a.is_alive(), "writer A did not serialize behind writer B"
        pre_resume_cursor = poll_talking_points(sdk_a)["cursor"]

        resume_b.set()
        t_b.join(10)
        t_a.join(10)
        assert not t_b.is_alive() and not t_a.is_alive()
        assert "error" not in b_result, b_result
        assert "error" not in a_result, a_result
        assert b_result["out"]["updatedAt"] == "2099-01-01T00:00:01Z"
        assert _parse(a_result["out"]["updatedAt"]) > _parse(
            b_result["out"]["updatedAt"])

        delta = poll_talking_points(sdk_a, since=pre_resume_cursor)
        by_tp = {item["talking_point_id"]: item for item in delta["items"]}
        assert by_tp["tp-b"]["status"] == "invalidated"
        assert by_tp["tp-b"]["updated_at"] == "2099-01-01T00:00:01Z"
        assert by_tp["tp-a"]["tags"] == ["a", "thread-a"]
    finally:
        sdk_a.close()
        sdk_b.close()


def test_mutation_clock_scope_canonicalizes_embedded_paths(
    tmp_path, monkeypatch,
):
    real_dir = tmp_path / "realdb"
    real_dir.mkdir()
    db_file = real_dir / "graph.db"
    db_file.write_bytes(b"")
    link_dir = tmp_path / "linkdb"
    link_dir.symlink_to(real_dir, target_is_directory=True)
    monkeypatch.chdir(tmp_path)
    paths = [
        str(db_file),
        str(link_dir / "graph.db"),
        str(tmp_path / "realdb" / ".." / "realdb" / "graph.db"),
        "realdb/graph.db",
    ]
    sdks = [
        TortoiseSDK(path, event_log_path=str(tmp_path / "events.jsonl"))
        for path in paths
    ]
    try:
        scopes = {sdk._mutation_clock_scope() for sdk in sdks}
        assert len(scopes) == 1
    finally:
        for sdk in sdks:
            sdk.close()


def test_mutation_clock_scope_canonicalizes_uri_identity(monkeypatch):
    monkeypatch.setenv(
        "TORTOISE_DB_URI", "redis://:pw@Example.COM:6379/tenant_a")
    sdk_a = TortoiseSDK()
    try:
        monkeypatch.setenv(
            "TORTOISE_DB_URI", "redis://:pw@example.com:6379")
        sdk_b = TortoiseSDK(graph_name="tenant_a")
        try:
            assert sdk_a._mutation_clock_scope() == sdk_b._mutation_clock_scope()
        finally:
            sdk_b.close()
    finally:
        sdk_a.close()


def test_prefer_record_watermark_read_timeout_fails_closed(
    tmp_path, monkeypatch,
):
    """A Postgres watermark timeout in prefer mode must refuse the write."""
    import tortoise.sdk as sdk_mod
    from tortoise import record_writer

    class _TimeoutCursor(_FakePgCursor):
        def execute(self, sql, params=()):
            if (self.conn.store.fail_watermark
                    and "SELECT updated_at" in sql
                    and "props ->> 'updatedAt'" in sql
                    and "FROM public.point " in sql):
                raise TimeoutError("injected postgres watermark timeout")
            return super().execute(sql, params)

    class _TimeoutConn(_FakePgConn):
        def cursor(self):
            return _TimeoutCursor(self)

    class _TimeoutStore(_FakePgStore):
        def __init__(self, org_id: str, graph_id: str) -> None:
            super().__init__(org_id, graph_id)
            self.fail_watermark = True

        def open_connection(self, *_args, **_kwargs):
            self.open_count += 1
            return _TimeoutConn(self)

    store = _TimeoutStore("org-17570", "graph-17570")
    monkeypatch.delenv(record_serve.RECORD_SERVE_ENV, raising=False)
    monkeypatch.delenv("TORTOISE_RECORD_DSN", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    record_serve.reset_fallback_counts()
    clear_cache_fold_denial()
    sdk = _sdk(tmp_path, "preferwatermark")
    applied: list[dict] = []
    try:
        seed = "2026-01-01T00:00:00Z"
        pid = sdk.create_entity(
            "point", "Claim X", pointKind="marketing:talkingPoint",
            talkingPointId="tp-1", updatedAt=seed, updated_at=seed,
            tags=["old"],
        )["node"]["id"]
        store.seed_from_props(pid, sdk._get_point(pid))
        store.seed_from_props("other-point", dict(
            id="other-point",
            pointKind="marketing:talkingPoint",
            talkingPointId="tp-other",
            content="Other claim",
            updatedAt="2099-01-01T00:00:00Z",
            updated_at="2099-01-01T00:00:00Z",
            tags=["other"],
        ))
        monkeypatch.setenv(
            record_serve.RECORD_SERVE_ENV, record_serve.MODE_PREFER)
        monkeypatch.setenv("TORTOISE_RECORD_DSN", "postgresql://fake/fake")
        monkeypatch.setattr(record_serve, "open_record", store.open_connection)
        sdk._record_tenant = (store.org_id, store.graph_id)

        def _apply_record(record, **kwargs):
            applied.append(record)
            if (record.get("type") == "EntityMutated"
                    and record.get("label") == "Point"):
                store.update_point(
                    record.get("id"), record.get("state") or {})
            return SimpleNamespace(
                applied=True, refusal=None, outcome="applied", events=0,
                first_seq=None, last_seq=None,
            )

        monkeypatch.setattr(record_writer, "write_live_record", _apply_record)
        monkeypatch.setattr(sdk_mod, "_updated_at_watermarks", {})
        monkeypatch.setattr(
            sdk_mod, "_now_iso",
            lambda: "2027-01-01T00:00:00.200000+00:00",
        )

        cursor = poll_talking_points(sdk)["cursor"]
        assert cursor == "2099-01-01T00:00:00Z"

        with cache_fold_denial_scope(_denial()), pytest.raises(
            record_serve.RecordUnavailable,
            match="record max read failed",
        ):
            sdk.update_knowledge(pid, talkingPointStatus="invalidated")
        assert not applied
        row = next(r for r in store.points if r["node_key"] == pid)
        assert row.get("talking_point_status") != "invalidated"
        assert (row.get("props") or {}).get(
            "talkingPointStatus") != "invalidated"

        store.fail_watermark = False
        with cache_fold_denial_scope(_denial()):
            out = sdk.update_knowledge(pid, talkingPointStatus="invalidated")
        assert out["updatedAt"] > cursor
        assert _parse(out["updatedAt"]) > _parse(cursor)
        assert applied
        delta = poll_talking_points(sdk, since=cursor)
        by_tp = {item["talking_point_id"]: item for item in delta["items"]}
        assert by_tp["tp-1"]["status"] == "invalidated"
        assert by_tp["tp-1"]["updated_at"] == out["updatedAt"]
    finally:
        sdk.close()
        clear_cache_fold_denial()
