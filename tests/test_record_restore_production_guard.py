"""#16802 — explicit operator-confirmed production graph target guard.

`record-restore` / `rebuild_from_record` must remain 100% fail-closed for
non-`test_`/`tortoise_test` graph names by default (#2944), while allowing an
operator to opt into an exact production target with
`--confirm-production-graph <EXACT_GRAPH_NAME>` (CLI) or
`allow_production_graph=<EXACT_GRAPH_NAME>` (API).

Exact string equality only: empty, whitespace, wildcard, prefix and boolean
values are all refused before the wipe.
"""
from __future__ import annotations

import contextlib
import logging
import sys
import types
import uuid

import pytest

from tortoise import cache_projection as cp
from tortoise import record_restore as rrestore
from tortoise.projection import (
    _PRODUCTION_WIPE_CONFIRMATION,
    FalkorProjection,
    _GuardedGraph,
)

PRODUCTION_GRAPH = "org_prod_123"


def _view(n: int = 2) -> cp.RecordView:
    return cp.RecordView(nodes=tuple(
        cp.RecordNode(
            label="Point",
            key=f"p-16802-{i}",
            props={"id": f"p-16802-{i}", "content": f"c{i}", "status": "live"},
        )
        for i in range(n)
    ))


class _GuardedProjection:
    """Fake projection whose wipe guard is the REAL L2 rule.

    `rebuild_from_record` is faked only so a refusal can be attributed before
    any wipe; `_assert_test_graph` is the shipped implementation (with
    `_is_embedded=False`, i.e. server-mode semantics).
    """

    _is_embedded = False

    def __init__(self, graph_name: str = PRODUCTION_GRAPH) -> None:
        self._graph_name = graph_name
        self.g = None
        self.calls: list[dict] = []
        self.closed = False

    def _assert_test_graph(self, reason: str = "", *, graph_name=None,
                           allow_production_graph=None) -> None:
        return FalkorProjection._assert_test_graph(
            self, reason, graph_name=graph_name,
            allow_production_graph=allow_production_graph)

    def rebuild_from_record(self, view, **kwargs):
        self.calls.append({"view": view, **kwargs})
        n = len(view.nodes)
        return {
            "nodes_written": n,
            "relations_written": len(view.relations),
            "statements": 0,
            "record_nodes": n,
            "record_relations": len(view.relations),
            "coverage": "complete",
            "declared_keys": n,
            "source": "record",
        }

    def close(self) -> None:
        self.closed = True


class _FakeConn:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


class _LyingStr(str):
    """A `str` subclass whose equality/prefix checks always say yes (#12907)."""

    def __eq__(self, other):
        return True

    def __ne__(self, other):
        return False

    def __hash__(self):
        return str.__hash__(self)

    def startswith(self, prefix, *args):
        return True


def _drive_cli(monkeypatch, projection, *, extra_args=()):
    from tortoise import __main__ as cli

    conn = _FakeConn()

    monkeypatch.setitem(
        sys.modules, "psycopg2",
        types.SimpleNamespace(connect=lambda dsn, **kw: conn))
    monkeypatch.setattr(
        cp, "read_record_view",
        lambda conn, *, org_id, graph_id: _view(2), raising=True)
    opened: list[str] = []
    monkeypatch.setattr(
        FalkorProjection, "from_uri",
        staticmethod(lambda uri, graph_name=None: (
            opened.append(graph_name), projection)[1]))
    rc = cli.main([
        "record-restore", "--db", "docker://:x@localhost:6379/g",
        "--record-dsn", "postgresql://fake/record?sslmode=require",
        "--org", "org", "--graph", "g",
        "--cache-graph", PRODUCTION_GRAPH,
        *extra_args,
    ])
    return rc, conn, projection, opened


def _projection_bound_to(shared_proj, graph):
    """A REAL projection bound to `graph`, without owning the shared DB."""
    proj = object.__new__(FalkorProjection)
    proj.__dict__.update(shared_proj.__dict__)
    proj.g = _GuardedGraph(graph, proj)
    proj._graph_name = graph.name
    proj.db = _NonClosingDB(shared_proj.db)
    proj._closed = False
    return proj


class _NonClosingDB:
    def __init__(self, db) -> None:
        self._db = db

    def __getattr__(self, name):
        return getattr(self._db, name)

    def close(self) -> None:
        return None

    def _t_close(self) -> None:
        return None


# ── default fail-closed + inexact values ───────────────────────────────────


@pytest.mark.parametrize(
    "confirmation",
    [None, "", "   ", "*", "org_prod", "org_other", " org_prod_123 ",
     "org_prod_123*", True, _LyingStr("garbage")],
)
def test_unconfirmed_or_inexact_production_confirmation_refuses_pre_wipe(
        confirmation):
    """Default is 100% fail-closed; only the exact name is accepted."""
    projection = _GuardedProjection()
    with pytest.raises(rrestore.RestoreRefused) as excinfo:
        rrestore.restore_from_record_view(
            _view(2), org_id="org", graph_id="g",
            cache_graph=PRODUCTION_GRAPH, project=projection,
            allow_production_graph=confirmation)

    assert projection.calls == [], "the wipe must not be attempted past refusal"
    if confirmation is None:
        assert "require a graph name starting with 'test_' or 'tortoise_test'" \
            in str(excinfo.value)


def test_exact_confirmation_completes_restore():
    projection = _GuardedProjection()
    outcome = rrestore.restore_from_record_view(
        _view(2), org_id="org", graph_id="g",
        cache_graph=PRODUCTION_GRAPH, project=projection,
        allow_production_graph=PRODUCTION_GRAPH)

    assert outcome.nodes_written == 2
    assert len(projection.calls) == 1
    assert projection.calls[0]["allow_production_graph"] == PRODUCTION_GRAPH


# ── CLI parser / pre-wipe rejection ────────────────────────────────────────


def test_cli_accepts_exact_confirm_and_rejects_missing_or_mismatched_pre_wipe(
        monkeypatch, capsys):
    # Missing confirmation: the L2 guard refuses, pre-wipe.
    projection = _GuardedProjection()
    rc, _conn, projection, _ = _drive_cli(monkeypatch, projection)
    err = capsys.readouterr().err
    assert rc == rrestore.EXIT_REFUSED, err
    assert "non-test graph 'org_prod_123'" in err, err
    assert projection.calls == []

    # Mismatched confirmation: refused BEFORE the target graph is opened.
    projection = _GuardedProjection()
    rc, _conn, projection, opened = _drive_cli(
        monkeypatch, projection,
        extra_args=("--confirm-production-graph", "org_other"))
    err = capsys.readouterr().err
    assert rc == rrestore.EXIT_REFUSED, err
    assert "confirm-production-graph" in err, err
    assert opened == [], "a mismatched confirmation must not open the target"
    assert projection.calls == []

    # Exact confirmation: accepted, threaded to the rebuild, job completes.
    projection = _GuardedProjection()
    rc, _conn, projection, opened = _drive_cli(
        monkeypatch, projection,
        extra_args=("--confirm-production-graph", PRODUCTION_GRAPH))
    out = capsys.readouterr().out
    assert rc == rrestore.EXIT_RESTORED, out
    assert opened == [PRODUCTION_GRAPH]
    assert len(projection.calls) == 1
    assert projection.calls[0]["allow_production_graph"] == PRODUCTION_GRAPH


# ── live end-to-end threading through rebuild_from_record ──────────────────


def test_production_confirmation_is_scoped_to_the_wipe_and_always_reset(
        caplog):
    """`_wipe_all_nodes` binds the confirmation only around its own wipe and
    resets it on both success and a raising wipe."""
    proj = object.__new__(FalkorProjection)
    proj._is_embedded = False
    proj._graph_name = PRODUCTION_GRAPH
    proj._closed = False
    proj._journal_backed = False
    seen: list = []

    class _G:
        def __init__(self, fail: bool = False) -> None:
            self.fail = fail

        def query(self, cypher: str, *, confirm_destructive: bool = False):
            seen.append(_PRODUCTION_WIPE_CONFIRMATION.get())
            if self.fail:
                raise RuntimeError("wipe failed")

    # The guard itself refuses every inexact non-None value pre-wipe,
    # including a lying `str` subclass whose __eq__ always says yes (#12907).
    for bad in ("org_prod", "org_other", " org_prod_123 ", "org_prod_123*",
                "", "   ", True, _LyingStr("garbage")):
        proj.g = _G()
        with pytest.raises(RuntimeError):
            proj._wipe_all_nodes(confirm_destructive=True, operation="test",
                                 allow_production_graph=bad)
        assert seen == []
        assert _PRODUCTION_WIPE_CONFIRMATION.get() is None

    proj.g = _G()
    proj._wipe_all_nodes(confirm_destructive=True, operation="test",
                         allow_production_graph=PRODUCTION_GRAPH)
    assert seen == [PRODUCTION_GRAPH]
    assert _PRODUCTION_WIPE_CONFIRMATION.get() is None

    seen.clear()
    proj.g = _G(fail=True)
    with pytest.raises(RuntimeError, match="wipe failed"):
        proj._wipe_all_nodes(confirm_destructive=True, operation="test",
                             allow_production_graph=PRODUCTION_GRAPH)
    assert seen == [PRODUCTION_GRAPH]
    assert _PRODUCTION_WIPE_CONFIRMATION.get() is None

    # A lying `str` subclass for the GRAPH NAME cannot fake the test prefix or
    # the exact-match confirmation (#12907).
    seen.clear()
    proj._graph_name = _LyingStr(PRODUCTION_GRAPH)
    proj.g = _G()
    with pytest.raises(RuntimeError):
        proj._wipe_all_nodes(confirm_destructive=True, operation="test",
                             allow_production_graph=_LyingStr(PRODUCTION_GRAPH))
    assert seen == []

    # A rebound handle is judged by the graph it actually wipes: the audit
    # WARNING names that graph even when `self._graph_name` says otherwise.
    class _ReboundG(_G):
        def __init__(self, name: str) -> None:
            super().__init__()
            self._name = name

        def _statement_graph_name(self):
            return self._name

    proj._graph_name = "test_other"
    proj.g = _ReboundG(PRODUCTION_GRAPH)
    seen.clear()
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        proj._wipe_all_nodes(confirm_destructive=True, operation="test",
                             allow_production_graph=PRODUCTION_GRAPH)
    assert seen == [PRODUCTION_GRAPH]
    assert any(
        r.levelno == logging.WARNING
        and "CONFIRMED" in r.getMessage()
        and PRODUCTION_GRAPH in r.getMessage()
        for r in caplog.records)


def test_live_production_restore_requires_exact_confirmation(
        shared_proj, caplog):
    """The real `rebuild_from_record` / `_wipe_all_nodes` / guarded handle
    path accepts the exact confirmation and refuses everything else pre-wipe.

    Server-mode only: embedded mode is exempt from the L2 NAME check by design
    (the same exemption `_assert_test_graph` documents), so this test would be
    vacuous there.
    """
    if shared_proj is None:
        pytest.skip("no graph engine available on this lane")
    if getattr(shared_proj, "_is_embedded", False):
        pytest.skip("embedded mode exempts the L2 name check by design")

    graph_name = f"{PRODUCTION_GRAPH}_{uuid.uuid4().hex[:6]}"
    graph = shared_proj.db.select_graph(graph_name)
    try:
        graph.query("CREATE (:Point {id:'p-16802-survivor'})")
        projection = _projection_bound_to(shared_proj, graph)

        with pytest.raises(rrestore.RestoreRefused):
            rrestore.restore_from_record_view(
                _view(2), org_id="org", graph_id="g",
                cache_graph=graph_name, project=projection)
        survivors = graph.query(
            "MATCH (p:Point) RETURN p.id").result_set
        assert [r[0] for r in survivors] == ["p-16802-survivor"], (
            "an unconfirmed production restore must refuse BEFORE the wipe")

        # The confirmation is scoped to the rebuild's own wipe: a raw guarded
        # handle cannot self-authorize a production bulk wipe, neither by
        # passing the name as a keyword nor without one.
        with pytest.raises(TypeError):
            projection.g.query("MATCH (n) DETACH DELETE n",
                               allow_production_graph=graph_name)
        with pytest.raises(RuntimeError, match="blocked on non-test graph"):
            projection.g.query("MATCH (n) DETACH DELETE n")
        survivors = graph.query(
            "MATCH (p:Point) RETURN p.id").result_set
        assert [r[0] for r in survivors] == ["p-16802-survivor"], (
            "a raw guarded handle must not authorize a production wipe")

        with caplog.at_level(logging.WARNING):
            outcome = rrestore.restore_from_record_view(
                _view(2), org_id="org", graph_id="g",
                cache_graph=graph_name, project=projection,
                allow_production_graph=graph_name)

        assert outcome.nodes_written == 2, outcome.render()
        ids = sorted(r[0] for r in graph.query(
            "MATCH (p:Point) RETURN p.id").result_set)
        assert ids == ["p-16802-0", "p-16802-1"], ids
        warnings = [r for r in caplog.records
                    if r.levelno == logging.WARNING
                    and r.getMessage().startswith(
                        "Graph guard: operator-CONFIRMED production graph")]
        assert len(warnings) == 1, (
            "an operator-confirmed production wipe logs exactly one WARNING "
            f"naming the target; got {[w.getMessage() for w in warnings]}")
        # The confirmation is reset once the wipe completes: the handle stays
        # unconditional afterwards, and L2 (not another RuntimeError) refuses.
        with pytest.raises(RuntimeError, match="blocked on non-test graph"):
            projection.g.query("MATCH (n) DETACH DELETE n")
        ids = sorted(r[0] for r in graph.query(
            "MATCH (p:Point) RETURN p.id").result_set)
        assert ids == ["p-16802-0", "p-16802-1"], ids
    finally:
        with contextlib.suppress(Exception):
            graph.delete()
