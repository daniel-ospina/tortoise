"""#7879 — every tenant-table Postgres read in ``TortoiseSDK`` runs under RLS scope.

Under ``app.current_org_id`` row-level security an unscoped cursor silently
returns zero rows instead of raising, so each helper that queries a tenant table
must run inside ``_scoped_pg_record(org_id)``. The fake cursor below models that
policy: tenant-table SELECTs return rows only when the connection's tenant GUC
was set to the expected org.
"""
from __future__ import annotations

import ast
from pathlib import Path

from tests._record_driver_doubles import Psycopg2ConnectionDouble
from tortoise import record_projection as rp
from tortoise import record_serve
from tortoise.sdk import TortoiseSDK

ORG, GRAPH = "org-7879", "g-7879"
REPO_ROOT = Path(__file__).resolve().parent.parent


class _RLSCursor:
    def __init__(self, conn: _RLSConn) -> None:
        self._conn = conn
        self._rows: list[tuple] = []

    def execute(self, sql: str, params=None) -> None:
        params = tuple(params or ())
        if sql in rp.TENANT_GUC_PROLOGUE_SQLS:
            self._conn.tenant_org_id = params[0] if params else None
            self._rows = []
            return
        if sql == rp.TENANT_SCOPE_SQL:
            self._rows = [(self._conn.tenant_org_id, False)]
            return
        if sql == rp.TENANT_SCOPE_VERIFY_SQL:
            self._rows = [(self._conn.tenant_org_id,)]
            return
        if self._conn.tenant_org_id != ORG:
            self._rows = []
            return
        self._rows = self._conn.rows_for(sql, params)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)

    def close(self) -> None:
        return None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _RLSConn(Psycopg2ConnectionDouble):
    def __init__(self, rows_for=None) -> None:
        self.tenant_org_id: str | None = None
        self.closed = False
        self._rows_for = rows_for or self._default_rows_for

    @staticmethod
    def _default_rows_for(sql: str, params: tuple) -> list[tuple]:
        if "FROM public.relation" in sql and "src_key = %s" in sql:
            return [(1,)]
        if "FROM public.subject" in sql or "FROM public.record_subject_ids_by_name" in sql:
            return [
                ("subj-live", "Alice", {}),
                ("subj-dead", "Alice", {"status": "archived"}),
            ]
        if "FROM public.object" in sql or "FROM public.record_object_ids_by_name" in sql:
            return [
                ("obj-live", "Acme Corp", {}),
                ("obj-dead", "Acme Corp", {"status": "archived"}),
            ]
        if "WITH RECURSIVE walk" in sql:
            return [(1,)]
        if "SELECT node_key FROM public.source" in sql:
            return [("src-node",)]
        return []

    def rows_for(self, sql: str, params: tuple) -> list[tuple]:
        return self._rows_for(sql, params)

    def cursor(self) -> _RLSCursor:
        return _RLSCursor(self)

    def close(self) -> None:
        self.closed = True


def _sdk_with(monkeypatch, conn: _RLSConn) -> TortoiseSDK:
    sdk = object.__new__(TortoiseSDK)
    sdk._pg_record_scope = lambda: (ORG, GRAPH)
    monkeypatch.setattr(record_serve, "open_record", lambda *a, **k: conn)
    return sdk


def test_has_edge_in_record_reads_under_tenant_scope(monkeypatch):
    sdk = _sdk_with(monkeypatch, _RLSConn())
    assert sdk._has_edge_in_record("src-1", "tgt-1", "IMPL") is True


def test_lookup_entity_ids_by_name_in_record_reads_under_tenant_scope(monkeypatch):
    sdk = _sdk_with(monkeypatch, _RLSConn())
    assert sdk._lookup_entity_ids_by_name_in_record("Subject", "Alice") == ["subj-live"]
    assert sdk._lookup_entity_ids_by_name_in_record("Object", "Acme Corp") == ["obj-live"]


def test_mechanism_population_reads_under_tenant_scope(monkeypatch):
    def _rows(sql, params):
        if "FROM public.relation r_hit" in sql:
            return [
                ("op-x", "IMPL", "->", "live", False, {}, "p1", 0),
                ("op-x", "IMPL", "->", "live", False, {}, "p2", 1),
            ]
        return []

    sdk = _sdk_with(monkeypatch, _RLSConn(_rows))
    rec_pop, bare = sdk._mechanism_population_in_record({"p1", "p2"})
    assert "op-x" in rec_pop
    assert rec_pop["op-x"][0] == "IMPL"
    assert bare == []


def test_mechanism_lookup_binds_label_before_key_on_both_indexes(monkeypatch):
    """#16804: a key alone leaves an unconstrained column in the index."""
    calls = []

    def rows(sql, params):
        calls.append((sql, params))
        return []

    sdk = _sdk_with(monkeypatch, _RLSConn(rows))
    sdk._mechanism_population_in_record({"b", "a"})
    (operators, op_args), (bare, bare_args) = calls
    assert "r_hit.tgt_label = ANY(%s)" in operators
    assert "r.src_label = ANY(%s)" in bare
    labels = sorted(["Point", "Subject", "Object", "Event", "Source", "Session", "Concept"])
    assert op_args == (ORG, GRAPH, labels, ["a", "b"])
    assert bare_args == (ORG, GRAPH, labels, ["a", "b"], ["a", "b"])

    calls.clear()
    sdk._mechanism_population_in_record({"a"})
    assert calls == [(operators, (ORG, GRAPH, labels, ["a"]))]


def test_has_owned_by_path_reads_under_tenant_scope(monkeypatch):
    sdk = _sdk_with(monkeypatch, _RLSConn())
    assert sdk._has_owned_by_path_in_record(["s1"], ["g1"]) is True


def test_lookup_nodes_by_label_source_reads_under_tenant_scope(monkeypatch):
    sdk = _sdk_with(monkeypatch, _RLSConn())
    calls: list[str] = []

    def _read_node(_conn, *, org_id, graph_id, label, key):
        calls.append(key)
        if label == "Source" and key == "src-node":
            return {"id": "src-node", "url": "https://example.test/src"}
        return None

    monkeypatch.setattr(record_serve, "read_node", _read_node)
    found = sdk._lookup_nodes_by_label_in_record(
        ["https://example.test/src"], labels=("Source",))
    assert found[("Source", "https://example.test/src")]["id"] == "src-node"
    assert calls == ["https://example.test/src", "src-node"]


def test_only_scoped_helper_calls_open_pg_record():
    tree = ast.parse((REPO_ROOT / "tortoise" / "sdk.py").read_text(encoding="utf-8"))
    offenders: list[tuple[int, str | None]] = []
    stack: list[str] = []

    class _Visitor(ast.NodeVisitor):
        def visit_FunctionDef(self, node):
            stack.append(node.name)
            self.generic_visit(node)
            stack.pop()

        visit_AsyncFunctionDef = visit_FunctionDef

        def visit_Call(self, node):
            fn = node.func
            if isinstance(fn, ast.Attribute) and fn.attr == "_open_pg_record":
                owner = stack[-1] if stack else None
                if owner != "_scoped_pg_record":
                    offenders.append((node.lineno, owner))
            self.generic_visit(node)

    _Visitor().visit(tree)
    assert offenders == []
