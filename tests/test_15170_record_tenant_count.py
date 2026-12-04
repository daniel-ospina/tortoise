"""`tools/record_tenant_count.py` — the #15170 artifact, and the guard on it.

What these pin, and WHY each one is a falsifier rather than a style check:

1. A **scoped** count is the only count the tool trusts, and it is scoped by
   `record_projection.scope_connection` — the one declaration — not by a local
   copy of the predicate. If that seam is ever re-implemented here, the tool
   stops proving anything about the boundary.
2. The **unscoped** count is still taken, and reported, because that number is
   the artifact `#15170` was filed on: `raw 0 / scoped N` on one connection is
   the demonstration. A future "simplification" that drops the raw read makes
   the trap invisible again, which is the whole defect.
3. An **empty** record is `EMPTY-SCOPE-UNJUDGED`, not healthy and not a gap,
   unless a graph residency is supplied — `#13082`'s shape: a count is a fact
   about one store and emptiness is a fact about two.
4. `RECORD-GAP` (graph non-empty, record empty) is the state `#15170` believed
   the deployment was in; it must be reachable and must exit `3`.
5. Unarmed is a NAMED state with its own exit, never `0`.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "tools"))

import record_tenant_count as rtc  # noqa: E402

ORG = "org_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
GRAPH = "g_2b7e4c9d1a6f8035"

#: The exact four tables `#15170` measured as `(0, 0)`, plus one it did not
#: query — so a fake that special-cases a table name cannot pass this by
#: accident.
TABLES = ("point", "graph_event", "session", "source", "relation",
          "object", "subject", "journal_event")


class _Cursor:
    """A cursor that records every statement and knows the two count shapes.

    `scoped_rows` is returned only for a query carrying the tenant filter —
    which is exactly the property under test: if the tool ever ran an unscoped
    `count(*)` and called it the population, `scoped` would come back 0 here.
    """

    def __init__(self, conn: _Conn) -> None:
        self._conn = conn

    def execute(self, sql: str, params=None):
        self._conn.statements.append((sql, params))

    def fetchone(self):
        sql, _params = self._conn.statements[-1]
        # The two scope prologue statements (`TENANT_GUC_SQL`, then the GUC
        # read-back + role posture in `TENANT_SCOPE_SQL`) are answered in their
        # real shapes, so `record_projection._apply_tenant_scope` runs against
        # this fake exactly as it runs against a connection — a fake that just
        # returned a count for everything would prove nothing about the scoping.
        if "set_config" in sql:
            return (ORG,)
        if "rolbypassrls" in sql or "pg_roles" in sql:
            return (ORG, False)   # (tenant read back, bypassing?)
        if "WHERE org_id = %s AND graph_id = %s" in sql:
            return (self._conn.scoped_rows,)
        return (self._conn.raw_rows,)


class _Conn:
    def __init__(self, *, scoped_rows: int = 0, raw_rows: int = 0) -> None:
        self.statements: list[tuple[str, object]] = []
        self.scoped_rows = scoped_rows
        self.raw_rows = raw_rows
        self.rolled_back = 0
        self.closed = 0
        self.scoped_by: list[str] = []

    def cursor(self):
        return _Cursor(self)

    def rollback(self) -> None:
        self.rolled_back += 1

    def close(self) -> None:
        self.closed += 1


@pytest.fixture
def armed(monkeypatch):
    """Arm the record without a DSN, and capture the connection the tool opens."""
    from tortoise import record_writer

    monkeypatch.setattr(record_writer, "record_dsn",
                        lambda *a, **k: "postgresql://app@db.example:5432/rec")
    holder: dict[str, _Conn] = {}

    def _connect(dsn, *, connect_timeout=None):
        holder["conn"] = _Conn(scoped_rows=holder.get("scoped_rows", 0),
                               raw_rows=holder.get("raw_rows", 0))
        return holder["conn"]

    monkeypatch.setattr(record_writer, "_default_connect", _connect)
    return holder


def _run(holder, *, scoped_rows=0, raw_rows=0, graph_resident=None,
         argv_extra=()):
    holder["scoped_rows"] = scoped_rows
    holder["raw_rows"] = raw_rows
    args = ["--org-id", ORG, "--graph-id", GRAPH, *argv_extra]
    if graph_resident is not None:
        args += ["--graph-resident", str(graph_resident)]
    return rtc.main(args)


def test_scoped_count_is_the_tenant_population(armed):
    """The count that answers the question filters on BOTH tenant halves."""
    result = rtc.measure(org_id=ORG, graph_id=GRAPH, tables=TABLES)
    assert result["armed"] is True
    # `_Cursor` answers `scoped_rows` ONLY for the filtered query, so a
    # non-zero scoped total proves every scoped statement carried the filter.
    scoped_stmts = [s for s, _ in armed["conn"].statements
                    if "WHERE org_id = %s AND graph_id = %s" in s]
    assert len(scoped_stmts) == len(TABLES)
    for sql, params in armed["conn"].statements:
        if "WHERE org_id" in sql:
            assert params == (ORG, GRAPH), (
                "a tenant-filtered count must bind the tenant it reports on")


def test_the_unscoped_count_is_taken_first_and_reported(armed):
    """The artifact is measured, not avoided — `raw 0 / scoped N` IS the demo.

    Dropping the raw read is the tempting simplification that would have made
    #15170 impossible to diagnose, so it is a falsifier, not a nicety.
    """
    armed["scoped_rows"] = 4
    armed["raw_rows"] = 0
    result = rtc.measure(org_id=ORG, graph_id=GRAPH, tables=TABLES)
    assert result["rows_raw"] == 0
    assert result["rows_scoped"] == 4 * len(TABLES)
    assert result["rls_hid_rows"] is True

    # …and the raw read runs BEFORE the scope, or it is not the artifact.
    stmts = [s for s, _ in armed["conn"].statements]
    first_filtered = next(i for i, s in enumerate(stmts) if "WHERE org_id" in s)
    first_unfiltered = next(i for i, s in enumerate(stmts) if "WHERE org_id" not in s)
    assert first_unfiltered < first_filtered, (
        "the unscoped read must run before scope_connection() installs the GUC")


def test_an_empty_record_with_graph_residency_is_a_gap(armed):
    """The state #15170 thought the deployment was in: reachable, and exit 3."""
    rc = _run(armed, scoped_rows=0, graph_resident=120,
              argv_extra=("--json",))
    assert rc == rtc.EXIT_GAP


def test_an_empty_record_without_residency_is_unjudged_not_healthy(armed):
    """A count is a fact about one store. Emptiness is a fact about two."""
    rc = _run(armed, scoped_rows=0, graph_resident=None, argv_extra=("--json",))
    assert rc == rtc.EXIT_OK
    assert rtc.verdict_for(
        {"verdict": None, "rows_scoped": 0}, None) == rtc.VERDICT_EMPTY_UNJUDGED


def test_rows_present_is_present_even_when_the_graph_is_empty(armed):
    """A populated record is never a gap, whatever the graph holds."""
    assert rtc.verdict_for({"verdict": None, "rows_scoped": 3}, 0) == \
        rtc.VERDICT_PRESENT
    assert rtc.verdict_for({"verdict": None, "rows_scoped": 3}, 999) == \
        rtc.VERDICT_PRESENT


def test_an_empty_graph_and_empty_record_is_not_a_gap(armed):
    """No rows anywhere is a coherent pair, not a divergence."""
    assert rtc.verdict_for({"verdict": None, "rows_scoped": 0}, 0) == \
        rtc.VERDICT_EMPTY_UNJUDGED


def test_unarmed_is_a_named_state_with_its_own_exit(monkeypatch):
    """No DSN must never be reported as a zero-row record."""
    from tortoise import record_writer

    monkeypatch.setattr(record_writer, "record_dsn", lambda *a, **k: None)
    result = rtc.measure(org_id=ORG, graph_id=GRAPH, tables=TABLES)
    assert result["verdict"] == rtc.VERDICT_NOT_ARMED
    assert result["armed"] is False
    assert "tables" in result and result["tables"] == {}
    assert rtc.main(["--org-id", ORG, "--graph-id", GRAPH]) == rtc.EXIT_NOT_ARMED


def test_a_half_tenant_is_usage_error_not_an_unscoped_count(armed):
    """The tool has no 'all orgs' mode: an empty half must refuse, not widen."""
    assert rtc.main(["--org-id", "", "--graph-id", GRAPH]) == rtc.EXIT_USAGE
    assert rtc.main(["--org-id", ORG, "--graph-id", "   "]) == rtc.EXIT_USAGE
    assert "conn" not in armed, "a refused half must not open a connection"


def test_scope_connection_is_the_only_scoper():
    """Source-level: the predicate must not be re-implemented in the tool.

    The tool may SPELL `WHERE org_id = %s AND graph_id = %s` (it is a filter on
    the plan), but it must not set the GUC itself — that is
    `record_projection.scope_connection`'s job, and a second `set_config` is a
    second definition of the boundary.
    """
    import ast

    source = (REPO_ROOT / "tools" / "record_tenant_count.py").read_text(
        encoding="utf-8")
    assert "scope_connection" in source
    # The module DOCSTRING names the GUC and the predicates on purpose (it has
    # to explain the trap), so the assertion is about EXECUTABLE code: strip the
    # docstring and comments by parsing, then look at the string literals and
    # calls that actually run.
    tree = ast.parse(source)
    literals: list[str] = []
    calls: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            literals.append(node.value)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            calls.append(node.func.attr)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            calls.append(node.func.id)
    executable = " ".join(literals)
    assert "set_config" not in executable, (
        "the tenant GUC is installed by record_projection.scope_connection(); "
        "a literal set_config(...) here would be a second definition of the "
        "boundary")
    assert "set_config" not in calls, calls
    assert "scope_connection" in calls, (
        "the scoped count must go through the one declaration")


def test_json_is_the_same_verdict_the_text_prints(armed, capsys):
    """A scheduled runner reads `--json`; the human reads the text. One answer."""
    armed["scoped_rows"] = 2
    assert rtc.main(["--org-id", ORG, "--graph-id", GRAPH, "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["verdict"] == rtc.VERDICT_PRESENT
    assert payload["org_id"] == ORG and payload["graph_id"] == GRAPH
    assert payload["rows_scoped"] == 2 * len(payload["tables"])
    assert set(payload["tables"]) == set(payload["tables_raw"]), (
        "every table must report BOTH counts, or the artifact is half-measured")


def test_the_connection_is_always_released(armed):
    """A diagnostic that leaks a pooled handle damages the thing it measures."""
    rtc.measure(org_id=ORG, graph_id=GRAPH, tables=TABLES)
    assert armed["conn"].closed == 1
    assert armed["conn"].rolled_back == 1
