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
    """A graph that answers the marker probe, carries the five indexes, and
    records every statement.

    ⛔ The STORE-SIDE state is modelled, not stubbed away (#15597 review round 3):
    the retirement pass probes `CALL db.indexes()` before it drops anything, so a
    stub that answered "no indexes" would make every one of these tests pass by
    returning early. `carries` is the labels the store reports; a successful drop
    removes its label, which is what makes the second-setup assertions mean
    something.
    """

    def __init__(self, *, marker_present: bool = False, drop_raises=None,
                 carries=None):
        self.marker_present = marker_present
        self.drop_raises = drop_raises or {}
        if carries is None:
            from tortoise.projection import _FULLTEXT_INDEX_LABEL_FIELDS
            carries = {label for label, _f in _FULLTEXT_INDEX_LABEL_FIELDS}
        self.carries = set(carries)
        self.queries: list[tuple[str, dict]] = []
        self.dropped: set[str] = set()

    def query(self, cypher, params=None, timeout=None):
        self.queries.append((cypher, params or {}))
        if "RETURN m.v" in cypher:
            return _Result([(True,)] if self.marker_present else [])
        if "CALL db.indexes()" in cypher:
            return _Result([[label, ["content"], {"content": ["FULLTEXT"]}]
                            for label in sorted(self.carries - self.dropped)])
        dropped = None
        for proc, exc in self.drop_raises.items():
            if proc in cypher:
                raise exc
        marker = "CALL db.idx.fulltext.dropIndex('"
        if marker in cypher:
            dropped = cypher.split(marker, 1)[1].split("'", 1)[0]
        else:
            marker = "CALL db.idx.fulltext.drop('"
            if marker in cypher:
                dropped = cypher.split(marker, 1)[1].split("'", 1)[0]
        if dropped:
            self.dropped.add(dropped)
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

    # Second setup, marker present and the store really carries none → nothing
    # issued but the probe.
    graph2 = _RecordingGraph(marker_present=True, carries=())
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


def test_the_graph_retires_its_index_only_for_a_reader_that_will_answer(
        monkeypatch):
    """ONE predicate for placement and read — the invariant, both directions.

    ⛔ This is the `#15597` review P0 pinned. Placement used to ask "is a DSN
    configured" while the read asked "is the text leg armed": on the default
    record-armed deployment the graph retired all five indexes and the read then
    DECLINED to ask the record, so every text search answered `no such index` —
    silently, and one-shot (recovery needed an operator who knew the pin).

    The invariant is stated directly, so any future re-derivation of placement
    reds here instead of in production: *a store whose graph index is retired
    must have a reader that will answer*.
    """
    from tortoise import record_lexical

    monkeypatch.delenv(graph_text_index.ENV, raising=False)
    for dsn in (None, "postgresql://record.example/tortoise"):
        for arming in (None, "1", "0"):
            if arming is None:
                monkeypatch.delenv(record_lexical.ARMING_ENV, raising=False)
            else:
                monkeypatch.setenv(record_lexical.ARMING_ENV, arming)
            monkeypatch.setattr("tortoise.record_writer.record_dsn",
                                lambda *a, _dsn=dsn, **k: _dsn)
            answers = arming == "1" and dsn is not None
            assert record_lexical.armed() is answers, (
                f"arming={arming!r} dsn={bool(dsn)}")
            assert graph_text_index.enabled() is (not answers), (
                "placement must follow the READ's predicate, not the DSN: "
                f"arming={arming!r} dsn={bool(dsn)}")
            assert graph_text_index.enabled() or record_lexical.armed(), (
                "a store whose graph index is retired must have a reader that "
                "will answer — otherwise every text search on all five labels "
                "answers `no such index`")


def test_a_procedure_refusal_tries_the_other_name_and_a_real_failure_is_loud(
        monkeypatch, caplog):
    """Two refusals, two verdicts (#15597 review P1).

    An engine that registers only `dropIndex` answers the FIRST name with an
    unknown-procedure error. That must reach the second name — returning early on
    it left the index in place, minted the one-shot marker, and logged "already
    absent". A drop NO form accepts is the opposite: it leaves the index (and the
    `#12766` restore block) in place and must reach the operator at WARNING.
    """
    import logging

    from tortoise.projection import _FULLTEXT_INDEX_LABEL_FIELDS, FalkorProjection

    class _OnlySecondName:
        """Registers `dropIndex` only — the build the old helper could not use."""

        def __init__(self):
            self.queries: list[tuple[str, dict]] = []

        def query(self, cypher, params=None, timeout=None):
            self.queries.append((cypher, params or {}))
            if "RETURN m.v" in cypher:
                return _Result([])
            if "CALL db.indexes()" in cypher:
                return _Result([[label, ["content"], {"content": ["FULLTEXT"]}]
                                for label, _f in _FULLTEXT_INDEX_LABEL_FIELDS])
            if "fulltext.drop(" in cypher:
                raise RuntimeError("unknown procedure")
            return _Result([])

    graph = _OnlySecondName()
    proj = object.__new__(FalkorProjection)
    proj.g = graph
    proj._retire_fulltext_indexes()

    wanted = [q for q, _p in graph.queries if "fulltext.dropIndex(" in q]
    assert len(wanted) == len(_FULLTEXT_INDEX_LABEL_FIELDS), (
        "a procedure-shaped refusal must try the NEXT name, on every label")
    assert any(params.get("k") == RETIRED_MARKER_KEY
               for q, params in graph.queries if "MERGE (m:Meta" in q), (
        "the pass must still leave its marker, or every boot re-drops")
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING], (
        "nothing failed here — five indexes were dropped")

    # ⛔ AND THE SUBJECT DECIDES, NOT THE WORD (#15597 review round 2). The second
    # name is `db.idx.fulltext.dropIndex` — it CONTAINS "index" — so a
    # `Procedure … not found` refusal about it used to match the index-absent word
    # test, answer "already absent", and mint the marker with the index still
    # there. Both names refusing in PROCEDURE shape must therefore be a WARNING.
    caplog.clear()
    procedure_shaped = _RecordingGraph(drop_raises={
        "db.idx.fulltext.drop(":
            RuntimeError("Procedure `db.idx.fulltext.drop` not found"),
        "db.idx.fulltext.dropIndex(":
            RuntimeError("Procedure `db.idx.fulltext.dropIndex` not found"),
    })
    proj.g = procedure_shaped
    proj._retire_fulltext_indexes()
    assert [r for r in caplog.records if r.levelno >= logging.WARNING], (
        "`Procedure `db.idx.fulltext.dropIndex` not found` is a PROCEDURE "
        "refusal: reading it as 'the index is already absent' logs INFO and "
        "mints the marker with all five indexes still on the store")

    # Now an engine that accepts NEITHER name: the index is still there, so the
    # only outcome the operator may not lose is a WARNING that names it.
    caplog.clear()
    refusing = _RecordingGraph(drop_raises={
        "db.idx.fulltext.drop": RuntimeError("unknown procedure"),
        "db.idx.fulltext.dropIndex": RuntimeError("unknown procedure"),
    })
    proj.g = refusing
    proj._retire_fulltext_indexes()
    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert warnings, (
        "a genuine drop failure must reach the operator at WARNING: the index "
        "is still in place and the store will not retry")
    assert "Point" in warnings[-1].getMessage(), (
        "the WARNING must name the labels that could not be dropped")

    # An engine that has no index at all is BENIGN and stays at INFO.
    caplog.clear()
    absent = _RecordingGraph(drop_raises={
        "db.idx.fulltext.drop": RuntimeError("ERR no such index"),
    })
    proj.g = absent
    proj._retire_fulltext_indexes()
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING], (
        "`no such index` is the benign answer, not a failure")


def test_a_stale_retirement_marker_does_not_hide_indexes_that_came_back():
    """The one-shot marker is RE-VALIDATED against the store (#15597 round 2).

    A marker records a PAST state. An unarmed boot rebuilds all five indexes, and
    a pre-fix deployment could mint the marker under a weaker placement predicate
    (the P0 above) — so trusting the marker alone skipped every drop forever
    while `describe()` said the index was DISABLED and the `#12766` restore block
    was still paid. The probe asks the STORE: indexes present ⇒ retire anyway.
    """
    from tortoise.projection import _FULLTEXT_INDEX_LABEL_FIELDS, FalkorProjection

    class _Marked(_RecordingGraph):
        def __init__(self, indexes):
            super().__init__(marker_present=True)
            self.indexes = indexes

        def query(self, cypher, params=None, timeout=None):
            self.queries.append((cypher, params or {}))
            if "RETURN m.v" in cypher:
                # ⛔ Keyed on the marker's OWN name: the pass reads TWO markers
                # (retired and refused), and a stub that answered True to both
                # would take the refused early-return and issue no drop.
                return _Result([(True,)]
                               if params.get("k") == RETIRED_MARKER_KEY else [])
            if "CALL db.indexes()" in cypher:
                if isinstance(self.indexes, Exception):
                    raise self.indexes
                return _Result(self.indexes)
            return _Result([])

    proj = object.__new__(FalkorProjection)

    # `CALL db.indexes()` rows are (label, properties, types, …) — the FULLTEXT
    # marker lives in the per-property `types` map, the shape measured on the
    # lane's FalkorDB.
    carrying = _Marked([["Point", ["content"], {"content": ["FULLTEXT"]}],
                        ["Event", ["subject"], {"subject": ["FULLTEXT"]}]])
    proj.g = carrying
    proj._retire_fulltext_indexes()
    assert len([q for q, _p in carrying.queries if "fulltext.drop" in q]) \
        == len(_FULLTEXT_INDEX_LABEL_FIELDS), (
        "a store that still carries fulltext indexes must be retired whatever "
        "the one-shot marker says")

    # Marker present and the store really carries none → nothing is issued.
    clean = _Marked([])
    proj.g = clean
    proj._retire_fulltext_indexes()
    assert not [q for q, _p in clean.queries if "fulltext.drop" in q], (
        "a genuinely retired store must not re-issue five drops")

    # An engine that cannot answer the probe is NOT evidence of absence: honour
    # the marker rather than emit five WARNINGs on every setup.
    silent = _Marked(RuntimeError("CALL db.indexes() is not available"))
    proj.g = silent
    proj._retire_fulltext_indexes()
    assert not [q for q, _p in silent.queries if "fulltext.drop" in q], (
        "an unanswerable probe must not turn into five failed drops per setup")


def test_a_foreign_fulltext_index_is_not_mistaken_for_ours(monkeypatch):
    """The probe is intersected with the FIVE DECLARED labels (#15597 round 4).

    `CALL db.indexes()` lists every label an operator may have indexed. Reading
    one of those as "our marker is stale" re-runs the pass on every setup forever
    — and the pass would find nothing to drop, so the only symptom is churn.
    """
    from tortoise.projection import FalkorProjection

    proj = object.__new__(FalkorProjection)
    foreign = _RecordingGraph(marker_present=False, carries={"Foo"})
    proj.g = foreign
    proj._retire_fulltext_indexes()

    assert not [q for q, _p in foreign.queries if "fulltext.drop" in q], (
        "a fulltext index on a label we do not declare is not ours to drop")
    assert any(params.get("k") == RETIRED_MARKER_KEY
               for q, params in foreign.queries if "MERGE (m:Meta" in q), (
        "none of OUR indexes is on the store, so the retired mark is minted")


def test_a_store_with_none_of_our_indexes_is_not_dropped_five_times(
        monkeypatch):
    """Nothing to drop ⇒ ONE mark, ZERO drops — and only while it is absent.

    ⛔ The marker is minted only when it is MISSING: this pass runs on every
    projection construction, so an unconditional `MERGE` would be a write at
    request rate for a fact that has not changed (round 4's P1).
    """
    from tortoise.projection import FalkorProjection

    proj = object.__new__(FalkorProjection)
    graph = _RecordingGraph(marker_present=False, carries=())
    proj.g = graph
    proj._retire_fulltext_indexes()

    assert not [q for q, _p in graph.queries if "fulltext.drop" in q]
    merges = [(q, p) for q, p in graph.queries if "MERGE (m:Meta" in q]
    assert len(merges) == 1 and merges[0][1].get("k") == RETIRED_MARKER_KEY

    # Steady state: the RETIRED mark is there, so the pass is READ-ONLY.
    class _Steady(_RecordingGraph):
        def query(self, cypher, params=None, timeout=None):
            self.queries.append((cypher, params or {}))
            if "RETURN m.v" in cypher:
                # ⛔ Keyed, not "yes to every marker": a stub that reported the
                # REFUSED mark as set too would take that early return and prove
                # nothing about this pass's steady state.
                return _Result([(True,)]
                               if params.get("k") == RETIRED_MARKER_KEY else [])
            if "CALL db.indexes()" in cypher:
                return _Result([])
            return _Result([])

    steady = _Steady(carries=())
    proj.g = steady
    proj._retire_fulltext_indexes()
    writes = [q for q, _p in steady.queries
              if "MERGE (m:Meta" in q or "DELETE m" in q]
    assert not writes, (
        "a store already marked retired must take NO write on every setup — a "
        f"`MERGE` is a write at request rate, and so is a `DELETE`: {writes}")
    assert not [q for q, _p in steady.queries if "fulltext.drop" in q]


def test_an_unanswerable_probe_does_not_retract_the_refusal():
    """`ours is None` is not evidence of absence (#15597 review round 5).

    The engine family whose drops are refused is the same family whose
    `CALL db.indexes()` can fail. Reading its silence as "the indexes are gone"
    retracted the refusal on every setup and re-issued ten failing drops plus a
    fresh WARNING each time — the churn the mark exists to prevent.
    """
    from tortoise.graph_text_index import REFUSED_MARKER_KEY
    from tortoise.projection import FalkorProjection

    class _Blind:
        """Markers readable; the catalogue probe and both drop names refused."""

        def __init__(self):
            self.queries: list[tuple[str, dict]] = []
            self.refused_marked = True

        def query(self, cypher, params=None, timeout=None):
            self.queries.append((cypher, params or {}))
            if "RETURN m.v" in cypher:
                return _Result(
                    [(True,)] if params.get("k") == REFUSED_MARKER_KEY else [])
            if "CALL db.indexes()" in cypher:
                raise RuntimeError("CALL db.indexes() is not available")
            raise RuntimeError("Procedure `db.idx.fulltext.drop` not found")

    graph = _Blind()
    proj = object.__new__(FalkorProjection)
    proj.g = graph
    proj._retire_fulltext_indexes()
    assert not [q for q, _p in graph.queries if "DELETE m" in q], (
        "an unanswerable probe must not retract the refusal")
    assert not [q for q, _p in graph.queries if "fulltext.drop" in q], (
        "a refused store must not re-issue the drops")



def test_a_store_carrying_BOTH_marks_is_repaired_to_one():
    """The two marks are exclusive as a property of the STORE (#15597 round 6).

    A store can carry both — this lane's own previous head could mint them
    together — and when it still carries our indexes the RETIRED mark is the
    false one. The repair is gated on the mark being set, so the steady state
    (one mark, no refusal) stays write-free.
    """
    from tortoise.graph_text_index import REFUSED_MARKER_KEY
    from tortoise.projection import _FULLTEXT_INDEX_LABEL_FIELDS, FalkorProjection

    class _Both(_RecordingGraph):
        def query(self, cypher, params=None, timeout=None):
            self.queries.append((cypher, params or {}))
            if "RETURN m.v" in cypher:
                return _Result([(True,)])          # BOTH marks report as set
            if "CALL db.indexes()" in cypher:
                return _Result([[label, ["content"], {"content": ["FULLTEXT"]}]
                                for label, _f in _FULLTEXT_INDEX_LABEL_FIELDS])
            return _Result([])

    graph = _Both()
    proj = object.__new__(FalkorProjection)
    proj.g = graph
    proj._retire_fulltext_indexes()

    assert [p.get("k") for q, p in graph.queries
            if "DELETE m" in q] == [RETIRED_MARKER_KEY], (
        "a store that still carries our indexes is NOT retired: the false mark "
        "must be retracted")
    assert not [q for q, _p in graph.queries if "fulltext.drop" in q], (
        "the refusal still stands — no drop is re-issued")
    assert REFUSED_MARKER_KEY  # the refused mark is the one that survives


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-q"]))
