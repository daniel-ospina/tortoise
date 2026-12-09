"""#15597 — where the TEXT index lives, and one shot at retiring it.

Two behaviours, both functionality-level (owner ruling on test grain: one test
per behaviour, no shape-pinning):

1. **The placement rule.** A store WITH a record keeps no graph fulltext index
   (so a restore rebuilds nothing); a store with NO record keeps it, because it
   has nowhere else to answer text search from. `TORTOISE_GRAPH_FULLTEXT_INDEX`
   pins either way.

2. **The retirement is ONE SHOT and BEST-EFFORT.** An existing graph must drop
   the index it already carries — a graph-key restore re-emits the indexes the
   graph holds (`tortoise/graph_key_restore.py`), so "stop creating it" alone
   leaves the block in place forever. The second setup must not re-issue five
   drops, and an engine that cannot answer a drop must not fail the store open.

The MEASUREMENT half (the restore block and the per-label scores) is
`docs/research/2026-12-09-15597-text-move/`; a stubbed test cannot show either.
"""
from __future__ import annotations

import pytest

from tortoise import graph_text_index
from tortoise.graph_text_index import RETIRED_MARKER_KEY


class _Result:
    def __init__(self, rows):
        self.result_set = rows


class _RecordingGraph:
    """A graph that answers the marker probe and records every statement."""

    def __init__(self, *, marker_present: bool = False, drop_raises=None):
        self.marker_present = marker_present
        self.drop_raises = drop_raises or {}
        self.queries: list[tuple[str, dict]] = []

    def query(self, cypher, params=None, timeout=None):
        self.queries.append((cypher, params or {}))
        if "RETURN m.v" in cypher:
            return _Result([(True,)] if self.marker_present else [])
        for proc, exc in self.drop_raises.items():
            if proc in cypher:
                raise exc
        return _Result([])


def test_a_store_with_a_record_keeps_no_graph_text_index(monkeypatch):
    """The rule, both directions, and the operator override."""
    # No record armed → the graph is the only store that can answer.
    monkeypatch.setattr(graph_text_index, "record_armed", lambda: False)
    monkeypatch.delenv(graph_text_index.ENV, raising=False)
    assert graph_text_index.enabled() is True

    # Record armed → text search answers from Postgres, so the graph pays nothing.
    monkeypatch.setattr(graph_text_index, "record_armed", lambda: True)
    assert graph_text_index.enabled() is False

    # The operator can pin it either way (the harness flips this in-process).
    monkeypatch.setenv(graph_text_index.ENV, "1")
    assert graph_text_index.enabled() is True
    monkeypatch.setenv(graph_text_index.ENV, "0")
    monkeypatch.setattr(graph_text_index, "record_armed", lambda: False)
    assert graph_text_index.enabled() is False


def test_retiring_the_index_is_one_shot_and_never_fails_the_store(
        monkeypatch):
    """Drop once, mark once, and a drop the engine refuses is a warning.

    ⛔ The second call MUST be a no-op: `_ensure_indexes_declared` is reached
    from the hosted per-request path, so re-issuing five drops per setup would
    be churn at request rate.
    """
    from tortoise.projection import _FULLTEXT_INDEX_LABEL_FIELDS, FalkorProjection

    graph = _RecordingGraph()
    proj = object.__new__(FalkorProjection)
    proj.g = graph
    proj._retire_fulltext_indexes()

    drops = [q for q, _p in graph.queries if "fulltext.drop" in q]
    assert len(drops) == len(_FULLTEXT_INDEX_LABEL_FIELDS), (
        "every declared fulltext label must be retired, not a hardcoded list")
    assert any(params.get("k") == RETIRED_MARKER_KEY
               for q, params in graph.queries if "MERGE (m:Meta" in q), (
        "the pass must leave its marker, or every boot re-drops")

    # Second setup, marker present → nothing issued but the probe.
    graph2 = _RecordingGraph(marker_present=True)
    proj.g = graph2
    proj._retire_fulltext_indexes()
    assert not [q for q, _p in graph2.queries if "drop" in q], (
        "a marked store must not be re-dropped on every setup")

    # An engine that refuses the drop must not raise out of the store open.
    graph3 = _RecordingGraph(drop_raises={
        "db.idx.fulltext.drop": RuntimeError("unknown procedure"),
        "db.idx.fulltext.dropIndex": RuntimeError("unknown procedure"),
    })
    proj.g = graph3
    proj._retire_fulltext_indexes()  # must not raise


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-q"]))
