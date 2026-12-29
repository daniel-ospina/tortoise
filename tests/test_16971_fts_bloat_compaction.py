"""#16971 — auto-compact bloated FalkorDB FULLTEXT indexes on eviction plateau.

Root cause measured on live-v4: `:Point`'s FULLTEXT index accumulated 121.86 MB
of leaked `offsetVecsSize` (`maxDocId=2,736,498` for `12,294` Points). Evicting
nodes could not reclaim leaked `offsetVecsSize` and hit `reclamation plateau`.
Dropping and immediately recreating the exact declared FULLTEXT index in-place
shrank `live-v4` from 167 MB to 51 MB without touching RANGE or VECTOR indexes.
"""
from __future__ import annotations

import logging
import os
import tempfile
from collections import OrderedDict
from datetime import UTC, datetime

import pytest

from tortoise.graph_storage import GraphStorageReading
from tortoise.projection_eviction import (
    _compact_bloated_fulltext_indexes,
    make_room,
    reset_production_state_for_tests,
)
from tortoise.read_ledger import LedgerFold, StockRow


@pytest.fixture(autouse=True)
def _reset_eviction_state():
    reset_production_state_for_tests()
    yield
    reset_production_state_for_tests()


def _fresh_stamp() -> str:
    return datetime.now(UTC).isoformat()


def _reading(name: str, total_mb: float) -> GraphStorageReading:
    return GraphStorageReading(
        graph_name=name,
        total_mb=total_mb,
        indices_mb=0.0,
        samples=1,
        repeats=1,
        readings_mb=(total_mb,),
        min_mb=total_mb,
        max_mb=total_mb,
        spread_mb=0.0,
        measured_at=_fresh_stamp(),
        ok=True,
        error=None,
    )


def _fold_of(*keys: str) -> LedgerFold:
    folded = LedgerFold()
    for key in keys:
        folded.rows[(None, "Point", key)] = StockRow(label="Point", key=key)
    return folded


def _index_row(
    label: str,
    types: dict[str, list[str]],
    info: dict[str, int],
    *,
    entity_type: str = "NODE",
) -> list[object]:
    props = list(types.keys())
    options = {prop: {} for prop in props}
    return [
        label,
        props,
        OrderedDict(types),
        options,
        "english",
        [],
        entity_type,
        "OPERATIONAL",
        info,
    ]


def _bloated_point_row(
    *,
    offset_vecs_size: int = 121_860_000,
    max_doc_id: int = 2_736_498,
    num_documents: int = 12_294,
) -> list[object]:
    return _index_row(
        "Point",
        {
            "id": ["RANGE"],
            "content": ["FULLTEXT"],
            "search_keys": ["FULLTEXT"],
            "quote": ["FULLTEXT"],
            "_aliasText": ["FULLTEXT"],
            "embedding": ["VECTOR"],
        },
        {
            "offsetVecsSize": offset_vecs_size,
            "maxDocId": max_doc_id,
            "numDocuments": num_documents,
        },
    )


class _FakeGraph:
    """Graph handle supporting eviction statements plus `CALL db.indexes()`."""

    def __init__(
        self,
        nodes: dict[str, list[str]],
        *,
        index_rows: list[list[object]] | None = None,
        fail_statements: dict[str, Exception] | None = None,
        on_compact: object | None = None,
        name: str = "org_16971",
    ) -> None:
        self.nodes = {label: list(keys) for label, keys in nodes.items()}
        self.index_rows = list(index_rows or [])
        self.fail_statements = dict(fail_statements or {})
        self.on_compact = on_compact
        self.name = name
        self.meta: dict[str, object] = {}
        self.deleted: list[str] = []
        self.statements: list[str] = []
        self.drops: list[str] = []
        self.creates: list[str] = []

    def _ids(self) -> dict[int, tuple[str, str]]:
        out: dict[int, tuple[str, str]] = {}
        for label in sorted(self.nodes):
            for key in self.nodes[label]:
                out[len(out) + 1] = (label, key)
        return out

    def query(self, statement: str, params: dict | None = None) -> object:
        params = params or {}
        self.statements.append(statement)
        for prefix, exc in self.fail_statements.items():
            if statement.startswith(prefix):
                raise exc

        class _R:
            result_set: list = []  # noqa: RUF012

        def _reply(rows: list) -> object:
            _R.result_set = rows
            return _R()

        if statement == "CALL db.indexes()":
            return _reply(self.index_rows)
        if statement.startswith("CALL db.idx.fulltext.drop"):
            self.drops.append(statement)
            return _reply([])
        if (
            statement.startswith("CREATE FULLTEXT INDEX ")
            or statement.startswith("CALL db.idx.fulltext.createNodeIndex")
        ):
            self.creates.append(statement)
            if callable(self.on_compact):
                self.on_compact()
            return _reply([])
        if "MERGE (n:Meta" in statement:
            for _key, _value in dict(params.get("props") or {}).items():
                self.meta[_key] = _value
            return _reply([])
        if ":Meta" in statement and "DETACH DELETE" not in statement:
            return _reply([[self.meta.get("coverage"), self.meta.get("hot_keys")]])
        if "DETACH DELETE" in statement:
            ids = self._ids()
            removed = 0
            for row in params.get("rows") or []:
                entry = ids.get(int(row["id"]))
                if entry is None:
                    continue
                label, key = entry
                if key != row["key"]:
                    continue
                self.nodes[label].remove(key)
                self.deleted.append(key)
                removed += 1
            return _reply([[removed]])
        if "RETURN collect([k, id(n)" in statement:
            req_keys = set(params.get("keys") or [])
            packed = [
                [key, node_id, 1]
                for node_id, (label, key) in self._ids().items()
                if f":{label}" in statement and key in req_keys
            ]
            return _reply([[packed]])
        if "RETURN id(n)" in statement:
            for node_id, (label, key) in self._ids().items():
                if f":{label}" in statement and key == params.get("key"):
                    return _reply([[node_id, 1]])
            return _reply([])
        return _reply([])


def _has_falkor() -> bool:
    try:
        from redislite.falkordb_client import FalkorDB  # noqa: F401
    except ImportError:
        return False
    return True


def test_bloated_point_fulltext_index_compacts_on_plateau_and_succeeds(caplog):
    nodes = [f"p{i}" for i in range(4000)]
    state = {"size_mb": 167.0, "refreshes": 0}

    def _on_compact() -> None:
        state["size_mb"] = 51.0

    graph = _FakeGraph(
        {"Point": nodes},
        index_rows=[_bloated_point_row()],
        on_compact=_on_compact,
    )

    def _refresh() -> None:
        state["refreshes"] += 1

    with caplog.at_level(logging.WARNING, logger="tortoise.projection_eviction"):
        report = make_room(
            graph,
            target_mb=100.0,
            measure=lambda: _reading(graph.name, state["size_mb"]),
            record_probe=lambda _c: True,
            folded=_fold_of(*nodes),
            batch=800,
            max_passes=4,
            time_budget_s=60,
            request_refresh=_refresh,
            dry_run=False,
        )

    assert report.ok is True, report.as_dict()
    assert report.after_mb == 51.0
    assert report.reason is None
    assert report.compacted_fulltext_labels == ["Point"]
    assert report.as_dict()["compacted_fulltext_labels"] == ["Point"]
    assert state["refreshes"] >= 1
    assert graph.drops == ["CALL db.idx.fulltext.drop('Point')"]
    assert graph.creates == [
        "CREATE FULLTEXT INDEX FOR (n:Point) ON (n.content, n.search_keys, n.quote, n._aliasText)"
    ]
    assert not any(
        s.startswith("DROP INDEX") or s.startswith("DROP VECTOR INDEX")
        for s in graph.statements
    )
    warning_messages = [rec.getMessage() for rec in caplog.records if rec.levelno == logging.WARNING]
    assert any(
        "Point" in msg
        and "offsetVecsSize=121860000" in msg
        and "maxDocId=2736498" in msg
        and "numDocuments=12294" in msg
        for msg in warning_messages
    ), warning_messages


@pytest.mark.parametrize(
    ("offset_vecs_size", "max_doc_id", "num_documents"),
    [
        (30_000_000, 15_000, 12_294),     # low churn ratio (~1.2 < 2.0)
        (1_000_000, 2_736_498, 12_294),   # small offsetVecsSize (< 4 MB)
    ],
)
def test_healthy_fulltext_index_is_not_touched(offset_vecs_size, max_doc_id, num_documents):
    nodes = [f"p{i}" for i in range(4000)]
    graph = _FakeGraph(
        {"Point": nodes},
        index_rows=[
            _bloated_point_row(
                offset_vecs_size=offset_vecs_size,
                max_doc_id=max_doc_id,
                num_documents=num_documents,
            )
        ],
    )

    assert _compact_bloated_fulltext_indexes(graph) == []
    assert graph.drops == []
    assert graph.creates == []

    report = make_room(
        graph,
        target_mb=100.0,
        measure=lambda: _reading(graph.name, 167.0),
        record_probe=lambda _c: True,
        folded=_fold_of(*nodes),
        batch=800,
        max_passes=4,
        time_budget_s=60,
        dry_run=False,
    )
    assert report.ok is False, report.as_dict()
    assert report.compacted_fulltext_labels == []
    assert "reclamation plateau" in (report.reason or "")
    assert graph.drops == []
    assert graph.creates == []


def test_dry_run_never_compacts():
    nodes = [f"p{i}" for i in range(4000)]
    graph = _FakeGraph({"Point": nodes}, index_rows=[_bloated_point_row()])

    report = make_room(
        graph,
        target_mb=100.0,
        measure=lambda: _reading(graph.name, 167.0),
        record_probe=lambda _c: True,
        folded=_fold_of(*nodes),
        batch=800,
        max_passes=4,
        time_budget_s=60,
        dry_run=True,
    )

    assert report.ok is False
    assert report.compacted_fulltext_labels == []
    assert "CALL db.indexes()" not in graph.statements
    assert graph.drops == []
    assert graph.creates == []


def test_compaction_runs_at_most_once_when_remeasure_stays_flat():
    nodes = [f"p{i}" for i in range(5000)]
    graph = _FakeGraph({"Point": nodes}, index_rows=[_bloated_point_row()])

    report = make_room(
        graph,
        target_mb=50.0,
        measure=lambda: _reading(graph.name, 167.0),
        record_probe=lambda _c: True,
        folded=_fold_of(*nodes),
        batch=800,
        max_passes=6,
        time_budget_s=60,
        dry_run=False,
    )

    assert report.ok is False
    assert report.compacted_fulltext_labels == ["Point"]
    assert "reclamation plateau" in (report.reason or "")
    assert len(graph.drops) == 1
    assert len(graph.creates) == 1


def test_compaction_resets_plateau_once_on_partial_shrink_then_stops_without_recompacting():
    nodes = [f"p{i}" for i in range(8000)]
    state = {"size_mb": 167.0}

    def _on_compact() -> None:
        state["size_mb"] = 110.0

    graph = _FakeGraph(
        {"Point": nodes},
        index_rows=[_bloated_point_row()],
        on_compact=_on_compact,
    )

    report = make_room(
        graph,
        target_mb=50.0,
        measure=lambda: _reading(graph.name, state["size_mb"]),
        record_probe=lambda _c: True,
        folded=_fold_of(*nodes),
        batch=800,
        max_passes=8,
        time_budget_s=60,
        dry_run=False,
    )

    assert report.ok is False
    assert report.after_mb == 110.0
    assert report.compacted_fulltext_labels == ["Point"]
    assert "reclamation plateau" in (report.reason or "")
    assert report.passes == 8, report.as_dict()
    assert len(graph.drops) == 1
    assert len(graph.creates) == 1


def test_never_touches_range_vector_relationship_or_undeclared_labels():
    huge_info = {
        "offsetVecsSize": 121_860_000,
        "maxDocId": 2_736_498,
        "numDocuments": 12_294,
    }
    graph = _FakeGraph(
        {},
        index_rows=[
            _index_row("Point", {"id": ["RANGE"], "embedding": ["VECTOR"]}, huge_info),
            _index_row("CustomUnrelated", {"content": ["FULLTEXT"]}, huge_info),
            _index_row("Event", {"name": ["FULLTEXT"]}, huge_info, entity_type="RELATIONSHIP"),
        ],
    )

    assert _compact_bloated_fulltext_indexes(graph) == []
    assert graph.drops == []
    assert graph.creates == []


def test_fallback_forms_stub_graph_and_before_mutate_guard():
    # Procedure fallback for both drop and create
    graph = _FakeGraph(
        {},
        index_rows=[_bloated_point_row()],
        fail_statements={
            "CALL db.idx.fulltext.drop('Point')": RuntimeError(
                "Procedure `db.idx.fulltext.drop` not found"
            ),
            "CREATE FULLTEXT INDEX ": RuntimeError("syntax not supported"),
        },
    )
    assert _compact_bloated_fulltext_indexes(graph) == ["Point"]
    assert graph.drops == ["CALL db.idx.fulltext.dropIndex('Point')"]
    assert graph.creates == [
        "CALL db.idx.fulltext.createNodeIndex('Point', 'content', 'search_keys', 'quote', '_aliasText')"
    ]

    # Stub graph that raises on CALL db.indexes() fails safe
    stub = _FakeGraph(
        {},
        fail_statements={"CALL db.indexes()": RuntimeError("unsupported")},
    )
    assert _compact_bloated_fulltext_indexes(stub) == []
    assert stub.drops == []
    assert stub.creates == []

    # before_mutate refusal aborts before any drop/create
    reset_production_state_for_tests()
    guarded = _FakeGraph({}, index_rows=[_bloated_point_row()])

    def _refuse() -> None:
        raise RuntimeError("record tx lost")

    with pytest.raises(RuntimeError, match="record tx lost"):
        _compact_bloated_fulltext_indexes(guarded, before_mutate=_refuse)
    assert guarded.drops == []
    assert guarded.creates == []


@pytest.mark.skipif(not _has_falkor(), reason="redislite falkordb unavailable")
def test_real_falkordblite_compacts_point_fts_under_handle_guard(monkeypatch):
    from tortoise import projection as projection_mod
    from tortoise.projection import FalkorProjection

    tmp = tempfile.mkdtemp(prefix="tortoise_16971_")
    proj = FalkorProjection(os.path.join(tmp, "fts.db"), graph_name="fts_16971")
    try:
        proj.g._query(
            "CREATE (:Point {id:'p1', content:'alpha', search_keys:'beta', "
            "quote:'gamma', _aliasText:'delta'})"
        )
        existing = proj.g._query("CALL db.indexes()").result_set
        point_existing = next((row for row in existing if row[0] == "Point"), None)
        existing_types = point_existing[2] if point_existing else {}
        if "RANGE" not in existing_types.get("id", ()):
            proj.g._query("CREATE INDEX FOR (n:Point) ON (n.id)")
        if "FULLTEXT" not in existing_types.get("content", ()):
            proj.g._query(
                "CREATE FULLTEXT INDEX FOR (n:Point) "
                "ON (n.content, n.search_keys, n.quote, n._aliasText)"
            )
        proj._bind_journal(os.path.join(tmp, "journal.jsonl"))
        monkeypatch.setattr(projection_mod, "_HANDLE_GUARD_ENFORCES", True)

        compacted = _compact_bloated_fulltext_indexes(
            proj.g,
            min_offset_vecs_bytes=0,
            min_doc_churn_ratio=0.0,
        )
        assert set(compacted) == {"Point", "Event", "Subject", "Object", "Source"}

        rows = proj.g._query("CALL db.indexes()").result_set
        point_row = next(row for row in rows if row[0] == "Point")
        assert point_row[2]["id"] == ["RANGE"]
        for field in ("content", "search_keys", "quote", "_aliasText"):
            assert point_row[2][field] == ["FULLTEXT"]
    finally:
        proj.close()


def test_aggregate_bloat_and_compaction_cooldown(monkeypatch):
    from tortoise import projection_eviction as pe

    now = [1000.0]
    monkeypatch.setattr(pe.time, "monotonic", lambda: now[0])
    rows = [
        _index_row(label, {"content": ["FULLTEXT"]}, {
            "offsetVecsSize": 3_300_000, "maxDocId": 25_000, "numDocuments": 10_000,
        })
        for label in ("Point", "Event", "Subject", "Object", "Source")
    ]
    graph = _FakeGraph({}, index_rows=rows)
    assert _compact_bloated_fulltext_indexes(graph) == [
        "Point", "Event", "Subject", "Object", "Source",
    ]
    assert _compact_bloated_fulltext_indexes(graph) == []
    rows[0][-1]["maxDocId"] = 37_500
    assert _compact_bloated_fulltext_indexes(graph) == ["Point"]
    now[0] += 1800
    assert len(_compact_bloated_fulltext_indexes(graph)) == 5


def test_upfront_over_stop_compaction_reaches_target_without_deleting():
    nodes = ["cold"]
    size = [162.0]
    graph = _FakeGraph(
        {"Point": nodes}, index_rows=[_bloated_point_row(
            offset_vecs_size=4_000_000, max_doc_id=24_588)],
        on_compact=lambda: size.__setitem__(0, 80.0),
    )
    report = make_room(
        graph, target_mb=85, measure=lambda: _reading(graph.name, size[0]),
        record_probe=lambda _: True, folded=_fold_of(*nodes),
        upfront_compact_over_stop=True, dry_run=False,
    )
    assert report.ok
    assert report.removed == 0
    assert report.compacted_fulltext_labels == ["Point"]


def test_compaction_preserves_completed_labels_when_deadline_expires(monkeypatch):
    from tortoise import projection_eviction as pe

    now = [1000.0]
    monkeypatch.setattr(pe.time, "monotonic", lambda: now[0])
    rows = [
        _index_row(label, {"content": ["FULLTEXT"]}, {
            "offsetVecsSize": 8_000_000, "maxDocId": 30_000, "numDocuments": 10_000,
        })
        for label in ("Point", "Event")
    ]

    def advance_clock():
        now[0] += 2

    graph = _FakeGraph({}, index_rows=rows, on_compact=advance_clock)
    assert _compact_bloated_fulltext_indexes(graph, deadline=1001.0) == ["Point"]
    assert graph.drops == ["CALL db.idx.fulltext.drop('Point')"]
