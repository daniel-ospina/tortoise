"""#16461 — batched record hydration for the read-only rank-options scenario.

The hosted ``tortoise_rank_options`` path timed out (-32009) because
``_record_scenario_overlay`` issued per-key ``read_node`` queries (5 label
probes + a Source url fallback each) and re-opened/scoped a pooled Postgres
connection per reader.  These tests pin the bounded behavior:

* ``record_serve.read_nodes_batch`` reads a whole key set in ONE SQL query,
  deduplicates/validates keys, refuses duplicate rows (``AnchorDidNotBind``),
  reuses a caller cursor and folds ``EVENT_STREAM_FOLDS`` once with the shared
  lifecycle stream;
* the scoped Postgres holder reuses one connection/cursor and always closes it
  on an error path;
* the overlay's Source url/id fallback is one batched query plus one batched
  Source node read; and
* total SQL is O(1) across 10 vs 150 incident nodes (1 opened connection, 1
  set_config, at most 1 lifecycle scan, total <= 15).
"""
from __future__ import annotations

import pytest

from tortoise import record_serve as rs
from tortoise import record_writer
from tortoise.cache_projection import LifecycleEvent


class _UnitCur:
    def __init__(self, rows=()):
        self.rows = list(rows)
        self.statements = []
        self.description = None

    def execute(self, sql, params=()):
        self.statements.append((sql, params))

    def fetchall(self):
        return list(self.rows)


class _UnitConn:
    def __init__(self, rows=()):
        self._cur = _UnitCur(rows)

    def cursor(self):
        return self._cur


def test_read_nodes_batch_one_query_dedupes_validates_and_folds_lifecycle(
        monkeypatch):
    from tortoise import cache_projection as cp
    from tortoise import record_projection

    rows = [
        {"node_key": "b", "id": "b", "content": "B", "point_kind": "claim"},
        {"node_key": "a", "id": "a", "content": "A", "point_kind": "claim"},
    ]
    cur = _UnitCur(rows)
    monkeypatch.setattr(
        record_projection, "scope_connection",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("re-scoped")))

    got = rs.read_nodes_batch(
        _UnitConn(), org_id="o", graph_id="g", label="Point",
        keys=["b", "a", "a", "", None], cur=cur,
    )
    assert set(got) == {"a", "b"}
    (sql, params), = cur.statements
    flat = " ".join(sql.split())
    assert "FROM public.point" in flat
    assert "node_key = ANY(%s)" in flat
    assert params == ("o", "g", ["a", "b"])

    # Empty key set -> zero SQL; unknown label still refuses structurally.
    empty = _UnitCur()
    assert rs.read_nodes_batch(
        _UnitConn(), org_id="o", graph_id="g", label="Point",
        keys=["", None], cur=empty) == {}
    assert empty.statements == []
    with pytest.raises(rs.RecordServeError):
        rs.read_nodes_batch(
            _UnitConn(), org_id="o", graph_id="g", label="NotALabel",
            keys=["a"], cur=_UnitCur())

    # Duplicate node_key rows = unbound anchor refusal.
    dup = _UnitCur([
        {"node_key": "a", "id": "a", "content": "A"},
        {"node_key": "a", "id": "a", "content": "A2"},
    ])
    with pytest.raises(rs.AnchorDidNotBind):
        rs.read_nodes_batch(
            _UnitConn(), org_id="o", graph_id="g", label="Point",
            keys=["a"], cur=dup)

    # Lifecycle fold parity: passed events are used, no second lifecycle read.
    obj_cur = _UnitCur([
        {"node_key": "o1", "id": "o1", "name": "One",
         "object_kind": "service"},
        {"node_key": "o2", "id": "o2", "name": "Two",
         "object_kind": "service"},
    ])
    event = LifecycleEvent(
        seq=1, event_kind="", restatus_status="archived",
        target_id="o1", target_label="Object",
    )
    folded = rs.read_nodes_batch(
        _UnitConn(), org_id="o", graph_id="g", label="Object",
        keys=["o1", "o2"], cur=obj_cur, lifecycle_events=(event,),
    )
    assert folded["o1"]["status"] == "archived"
    assert "status" not in folded["o2"]

    # Without passed events, one lifecycle scan serves the whole batch.
    scans = []

    def _fake_lifecycle(c, *, org_id, graph_id, **kwargs):
        scans.append((org_id, graph_id))
        return (event,)

    monkeypatch.setattr(cp, "_lifecycle_events", _fake_lifecycle)
    obj_cur2 = _UnitCur([
        {"node_key": "o1", "id": "o1", "name": "One",
         "object_kind": "service"},
        {"node_key": "o2", "id": "o2", "name": "Two",
         "object_kind": "service"},
    ])
    folded2 = rs.read_nodes_batch(
        _UnitConn(), org_id="o", graph_id="g", label="Object",
        keys=["o1", "o2"], cur=obj_cur2,
    )
    assert len(scans) == 1
    assert folded2["o1"]["status"] == "archived"
    assert "status" not in folded2["o2"]


class _FakeRecordCur:
    def __init__(self, conn):
        self._conn = conn
        self._rows = []
        self._one = None
        self.description = None

    def execute(self, sql, params=()):
        conn = self._conn
        conn.executed.append((sql, params))
        norm = " ".join(sql.split())
        if "set_config" in norm:
            conn.set_config_calls += 1
            conn.tenant = params[0]
            self._rows = []
            self._one = {"tenant": params[0], "bypassing": False}
        elif "pg_roles" in norm or "bypassing" in norm:
            self._rows = [{"tenant": conn.tenant, "bypassing": False}]
            self._one = {"tenant": conn.tenant, "bypassing": False}
        elif "journal_event" in norm:
            # The tenant-wide fold vs the batched-key narrowing (#16473 P1):
            # `lifecycle_scans` counts the whole-tenant reads; a keyed query
            # carries the `unnest(%s::text[])` name coordinate and is counted
            # separately, and the fake honours its narrowing params.
            if "unnest(%s::text[])" in norm:
                conn.keyed_lifecycle_queries += 1
                names = set(params[2] or [])
                ids = set(params[3] or [])
                rows = []
                for row in conn.lifecycle_rows:
                    if row.get("node_id") in ids \
                            or row.get("object_name") in names:
                        rows.append(row)
                        continue
                    about = (row.get("about_entities")
                             or row.get("about_entities_camel") or ())
                    if isinstance(about, str):
                        about = (about,)
                    if set(about) & names:
                        rows.append(row)
                self._rows = rows
            else:
                conn.lifecycle_scans += 1
                self._rows = list(conn.lifecycle_rows)
            self._one = None
        elif "FROM public.relation" in norm:
            if "consideredIn" in norm:
                self._rows = list(conn.consideration_rows)
            elif "rel_type = 'mitigated_by'" in norm:
                self._rows = list(conn.mitigation_rows)
            else:
                self._rows = list(conn.incident_rows)
            self._one = None
        elif "FROM public.source" in norm and "url = ANY(%s)" in norm:
            self._rows = conn.source_fallback_rows(params)
            self._one = None
        elif "FROM public." in norm:
            keys = params[2] if len(params) > 2 and isinstance(
                params[2], (list, tuple)) else []
            table = norm.split("FROM public.", 1)[1].split()[0]
            self._rows = conn.node_rows(table, keys)
            self._one = None
        else:
            self._rows = []
            self._one = None
        return None

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        if self._one is not None:
            return self._one
        return self._rows[0] if self._rows else None

    def close(self):
        return None


class _FakeRecordConn:
    def __init__(self, org_id="org-16461"):
        self.org_id = org_id
        self.executed: list[tuple[str, tuple | None]] = []
        self.closed = False
        self.tenant = None
        self.set_config_calls = 0
        self.lifecycle_scans = 0
        self.keyed_lifecycle_queries = 0
        self.nodes: dict[str, dict[str, dict]] = {}
        self.incident_rows: list[tuple] = []
        self.consideration_rows: list[tuple] = []
        self.mitigation_rows: list[tuple] = []
        self.lifecycle_rows: list[dict] = []
        self.source_rows: dict[str, dict] = {}

    def cursor(self):
        return _FakeRecordCur(self)

    def close(self):
        self.closed = True

    def node_rows(self, table, keys):
        return [dict(self.nodes.get(table, {})[k])
                for k in keys if k in self.nodes.get(table, {})]

    def source_fallback_rows(self, params):
        urls = params[2] if len(params) > 2 else []
        ids = params[3] if len(params) > 3 else []
        wanted = set(urls) | set(ids)
        out = []
        for row in self.source_rows.values():
            if row.get("url") in wanted or row.get("id") in wanted:
                out.append(dict(row))
        return out


@pytest.fixture
def journal_sdk(tmp_path):
    from tortoise.sdk import TortoiseSDK

    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(
        str(tmp_path / "fold.db"),
        event_log_path=str(events / "events.jsonl"),
    )
    try:
        yield sdk
    finally:
        sdk.close()


def _arm_pg(sdk, monkeypatch, org_id, graph_id, conn):
    monkeypatch.setattr(sdk, "_record_tenant", (org_id, graph_id))
    monkeypatch.setattr(record_writer, "record_dsn",
                        lambda: "postgresql://fake")
    monkeypatch.setattr(rs, "open_record", lambda: conn)


def test_scoped_pg_connection_reuses_and_closes_on_error(journal_sdk,
                                                         monkeypatch):
    sdk = journal_sdk
    org_id, graph_id = "org-16461", "graph-16461"
    conn = _FakeRecordConn(org_id)
    conn.nodes["point"] = {
        "p1": {"node_key": "p1", "id": "p1", "content": "c",
               "point_kind": "claim"},
    }
    _arm_pg(sdk, monkeypatch, org_id, graph_id, conn)

    with (sdk._truth_snapshot_scope(),
          sdk._scoped_pg_record(org_id) as (c1, cur1),
          sdk._scoped_pg_record(org_id) as (c2, cur2)):
        assert c1 is c2 is conn
        assert cur1 is cur2
        rs.read_nodes_batch(
            c1, org_id=org_id, graph_id=graph_id, label="Point",
            keys=["p1"], cur=cur1)
        assert conn.closed is False, (
            "the scoped connection must stay open for the rest of the scope")
    assert conn.closed is True
    assert conn.set_config_calls == 1, (
        "the tenant scope prologue ran more than once inside one read scope")

    # An error while scoping still closes the borrowed connection.
    opened = []
    broken = _FakeRecordConn(org_id)

    def _broken_cursor():
        raise RuntimeError("cursor failed")

    broken.cursor = _broken_cursor
    monkeypatch.setattr(rs, "open_record",
                        lambda: (opened.append(broken) or broken))
    with (pytest.raises(RuntimeError, match="cursor failed"),
          sdk._truth_snapshot_scope(),
          sdk._scoped_pg_record(org_id)):
        pass
    assert opened == [broken]
    assert broken.closed is True
    assert getattr(sdk, "_pg_scope_stack", []) == []


def test_scenario_overlay_source_url_fallback_is_batched(journal_sdk,
                                                         monkeypatch):
    sdk = journal_sdk
    org_id, graph_id = "org-16461", "graph-16461"
    conn = _FakeRecordConn(org_id)
    url_a = "https://example.com/a"
    url_b = "https://example.com/b"
    url_c = "https://example.com/c"
    # src-c has a node_key distinct from its canonical id, so seeding by its
    # id exercises the fallback's `id = ANY(%s)` branch (the node_key probe
    # misses) and binds the canonical id alias.
    src_c_row = {"node_key": "src-c-nodekey", "id": "src-c-id",
                 "url": url_c, "title": "C"}
    conn.source_rows = {
        "src-a": {"node_key": "src-a", "id": "src-a", "url": url_a,
                  "title": "A"},
        "src-b": {"node_key": "src-b", "id": "src-b", "url": url_b,
                  "title": "B"},
        "src-c-nodekey": src_c_row,
    }
    conn.nodes["source"] = {
        "src-a": {"node_key": "src-a", "id": "src-a", "url": url_a,
                  "title": "A"},
        "src-b": {"node_key": "src-b", "id": "src-b", "url": url_b,
                  "title": "B"},
        "src-c-nodekey": src_c_row,
    }
    # The incident relation names the Source by its canonical id (src-a), so
    # the overlay must resolve it through the alias bound by the fallback.
    conn.incident_rows = [
        ("IMPL", "Source", "src-a", "Source", url_a, 0, None, None, None,
         None),
        ("IMPL", "Source", "src-b", "Source", url_b, 0, None, None, None,
         None),
    ]
    _arm_pg(sdk, monkeypatch, org_id, graph_id, conn)

    overlay = sdk._record_scenario_overlay([url_a, url_b, "src-c-id"])
    assert overlay is not None
    nodes = overlay["nodes"]
    assert nodes[url_a]["id"] == "src-a"
    assert nodes[url_b]["id"] == "src-b"
    assert nodes["src-a"]["url"] == url_a
    assert nodes["src-b"]["url"] == url_b
    assert nodes["src-c-id"]["id"] == "src-c-id"
    assert nodes["src-c-id"]["url"] == url_c

    fallback_sql = [
        (sql, params) for sql, params in conn.executed
        if "FROM public.source" in sql and "url = ANY(%s)" in sql
    ]
    assert len(fallback_sql) == 1, (
        "the Source url/id fallback must be one batched query")
    _sql, params = fallback_sql[0]
    assert params == (
        org_id, graph_id, [url_a, url_b, "src-c-id"],
        [url_a, url_b, "src-c-id"])

    source_node_sql = [
        (sql, params) for sql, params in conn.executed
        if "FROM public.source" in sql and "node_key = ANY(%s)" in sql
    ]
    fallback_reads = [
        params for _sql, params in source_node_sql
        if params[2] == ["src-a", "src-b", "src-c-nodekey"]
    ]
    assert len(fallback_reads) == 1, (
        "the fallback node_keys must be fetched in one batched read")
    assert conn.closed is True


def test_scenario_overlay_sql_is_o1_across_10_and_150_incident_nodes(
        journal_sdk, monkeypatch):
    sdk = journal_sdk
    org_id, graph_id = "org-16461", "graph-16461"
    counts = {}

    for n in (10, 150):
        conn = _FakeRecordConn(org_id)
        seeds = [f"p-{i}" for i in range(n)]
        for i, pid in enumerate(seeds):
            # Alternate Object/Subject so BOTH EVENT_STREAM_FOLDS labels are
            # read in the same overlay and must share one lifecycle scan.
            if i % 2 == 0:
                label, oid = "Object", f"obj-{i}"
                conn.nodes.setdefault("object", {})[oid] = {
                    "node_key": oid, "id": oid, "name": f"obj {i}",
                    "object_kind": "service",
                }
            else:
                label, oid = "Subject", f"subj-{i}"
                conn.nodes.setdefault("subject", {})[oid] = {
                    "node_key": oid, "id": oid, "name": f"subj {i}",
                    "subject_kind": "other",
                }
            conn.nodes.setdefault("point", {})[pid] = {
                "node_key": pid, "id": pid, "content": f"claim {i}",
                "point_kind": "claim",
            }
            conn.incident_rows.append(
                ("IMPL", label, oid, "Point", pid, 1, None, None, None,
                 None))
        conn.lifecycle_rows = [{
            "seq": 1, "event_type": "EntityMutated", "event_kind": None,
            "object_name": None, "about_entities": None,
            "about_entities_camel": None, "label": "Object",
            "node_id": "obj-0", "restatus_status": "archived",
            "birth_status": None, "node_id_raw": "obj-0",
        }, {
            "seq": 2, "event_type": "EntityMutated", "event_kind": None,
            "object_name": None, "about_entities": None,
            "about_entities_camel": None, "label": "Subject",
            "node_id": "subj-1", "restatus_status": "archived",
            "birth_status": None, "node_id_raw": "subj-1",
        }]
        opened = []
        _arm_pg(sdk, monkeypatch, org_id, graph_id, conn)
        monkeypatch.setattr(
            rs, "open_record",
            lambda conn=conn, opened=opened: (opened.append(conn) or conn))

        overlay = sdk._record_scenario_overlay(seeds)
        assert overlay is not None
        assert len(overlay["nodes"]) == 2 * n
        assert len(overlay["direct_edges"]) == n
        assert overlay["nodes"]["obj-0"].get("status") == "archived"
        assert overlay["nodes"]["subj-1"].get("status") == "archived"
        assert opened == [conn], (
            f"n={n}: expected one opened record connection, got {len(opened)}")
        assert conn.closed is True
        assert conn.set_config_calls == 1, (
            f"n={n}: expected one set_config, got {conn.set_config_calls}")
        assert conn.lifecycle_scans <= 1, (
            f"n={n}: expected <=1 lifecycle scan, got {conn.lifecycle_scans}")
        assert len(conn.executed) <= 15, (
            f"n={n}: expected <=15 SQL statements, got {len(conn.executed)}")
        counts[n] = len(conn.executed)

    assert counts[10] == counts[150], (
        f"SQL count grew with node count: 10->{counts[10]}, 150->{counts[150]}")
