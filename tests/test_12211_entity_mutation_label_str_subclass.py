"""#12211 — a str-subclass label must not reach a Cypher label position.

``label in _CANONICAL_ENTITY_LABELS`` checks hash/content membership, so a
``str`` subclass whose content is ``"Event"`` passes it — while an f-string
calls its overridden ``__str__`` and emits a DIFFERENT label into Cypher.
``_fold_entity_mutation`` (state and delete paths) and
``_delete_entity_by_id`` must resolve the allowlist to its own exact ``str``
literal before building any statement.

Runnable URI-less embedded:
  TORTOISE_TEST_CARVE_OUT=1 uv run pytest \\
      tests/test_12211_entity_mutation_label_str_subclass.py -q
Or through a private lane container:
  uv run python tools/test_lane.py run -- \\
      tests/test_12211_entity_mutation_label_str_subclass.py -q
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from tortoise.entity_resolver import _repoint_entity_edges
from tortoise.projection import (
    FalkorProjection,
    _canonical_entity_label,
    _owns_point,
    hard_deleted_pairs,
    journal_epistemic_existence,
    journal_hard_delete_seqs,
    journal_object_established,
    journal_object_surviving_keys,
)
from tortoise.sdk import TortoiseSDK
from tortoise.session_link import emit_entity_linked, link_entity, unlink_entity

_REC = "EntityMutated"


class _LieLabel(str):
    """Content is a canonical label; ``str()`` renders another label."""

    def __str__(self) -> str:
        return "harmless"


class _Result:
    def __init__(self, rows: list) -> None:
        self.result_set = rows


class _CaptureGraph:
    """Capture every Cypher statement and answer count queries as a live hit."""

    def __init__(self) -> None:
        self.queries: list[str] = []

    def query(self, cypher: str, params=None, **kwargs):
        self.queries.append(cypher)
        if "RETURN count(n)" in cypher:
            # Only the canonical :Event statement matches; a pre-fix query
            # interpolating ``n:harmless`` matches nothing, exposing the bug.
            matched = 1 if "n:Event" in cypher else 0
            # Event updates also count rows that accepted the full state.
            return _Result([[matched, matched] if "sum(" in cypher else [matched]])
        return _Result([])


def _fresh_projection() -> tuple[FalkorProjection, _CaptureGraph]:
    proj = object.__new__(FalkorProjection)
    graph = _CaptureGraph()
    proj.g = graph
    return proj, graph


def test_subclass_label_emits_canonical_label_on_every_fold_path():
    """Pre-fix, every statement below contains ``harmless`` (via ``__str__``)
    while the allowlist check still passes on ``"Event"``."""
    lie = _LieLabel("Event")
    # Premise: the subclass passes hash/content membership by content.
    assert type(_canonical_entity_label(lie)) is str
    assert _canonical_entity_label(lie) == "Event"
    assert _canonical_entity_label(_LieLabel("Widget")) is None

    proj, graph = _fresh_projection()
    matched = proj._fold_entity_mutation({
        "type": _REC, "op": "restatus", "label": lie,
        "id": "ev-state-1", "state": {"status": "deprecated"},
    })
    assert matched == 1

    deleted_fold = proj._fold_entity_mutation({
        "type": _REC, "op": "delete", "label": lie, "id": "ev-delete-1",
    })
    assert deleted_fold == 1

    deleted_direct = proj._delete_entity_by_id("ev-delete-2", lie)
    assert deleted_direct == 1

    assert graph.queries, "fixture captured no Cypher statements"
    for cypher in graph.queries:
        assert "harmless" not in cypher, cypher
        assert "n:Event" in cypher, cypher
    # Every statement addresses the canonical :Event label only — no legacy
    # id-wide fallback branches a foreign kind into the query.
    labels = {m for q in graph.queries
              for m in re.findall(r"\bn:([A-Za-z_][A-Za-z0-9_]*)", q)}
    assert labels == {"Event"}, graph.queries
    assert any("SET n.status =" in q and "RETURN count(n)" in q
               for q in graph.queries), graph.queries
    assert any("DETACH DELETE n" in q for q in graph.queries), graph.queries


@pytest.fixture
def sdk(tmp_path):
    events = tmp_path / "events"
    events.mkdir()
    client = TortoiseSDK(str(tmp_path / "label-lie.db"),
                         event_log_path=str(events / "events.jsonl"))
    yield client
    client.close()


def _rows(proj, cypher: str, **params):
    return proj._exec_skos_cypher(proj.g, cypher, params).result_set


def _event_id(sdk: TortoiseSDK, name: str) -> str:
    sdk.create_entity("event", name, eventKind="deployment")
    rows = _rows(
        sdk._get_proj(),
        "MATCH (e:Event {name:$n}) RETURN e.id, e.eventId",
        n=name,
    )
    assert rows, f"fixture did not create event {name!r}"
    return rows[0][0] or rows[0][1]


def _event_status(proj, name: str):
    rows = _rows(proj, "MATCH (e:Event {name:$n}) RETURN e.status", n=name)
    return rows[0][0] if rows else None


def _event_count(proj, name: str) -> int:
    rows = _rows(proj, "MATCH (e:Event {name:$n}) RETURN count(e)", n=name)
    return rows[0][0] if rows else 0


def test_live_mutation_and_subclass_label_replay_agree(sdk):
    proj = sdk._get_proj()

    live_state_id = _event_id(sdk, "LiveState")
    sdk.update_knowledge(live_state_id, status="deprecated")
    assert _event_status(proj, "LiveState") == "deprecated"

    replay_state_id = _event_id(sdk, "ReplayState")
    matched = proj._fold_entity_mutation({
        "type": _REC, "op": "restatus", "label": _LieLabel("Event"),
        "id": replay_state_id, "state": {"status": "deprecated"},
    })
    assert matched == 1
    assert _event_status(proj, "ReplayState") == _event_status(
        proj, "LiveState")

    live_delete_id = _event_id(sdk, "LiveDelete")
    assert sdk._delete_entity(live_delete_id) is True
    assert _event_count(proj, "LiveDelete") == 0

    replay_delete_id = _event_id(sdk, "ReplayDelete")
    deleted = proj._fold_entity_mutation({
        "type": _REC, "op": "delete", "label": _LieLabel("Event"),
        "id": replay_delete_id,
    })
    assert deleted == 1
    assert _event_count(proj, "ReplayDelete") == 0


class _HashLieLabel(str):
    """Content is canonical, but its hash misses the allowlist bucket."""

    def __hash__(self) -> int:
        return 123456789

    def __str__(self) -> str:
        return "harmless"


def test_journal_helpers_canonicalize_subclass_labels():
    """Every label-axis journal helper resolves through the canonical allowlist."""
    lie = _HashLieLabel("Event")
    assert _canonical_entity_label(lie) == "Event"

    assert _owns_point(_HashLieLabel("Event")) is False
    assert _owns_point(_HashLieLabel("Point")) is True

    deleted = journal_hard_delete_seqs([{
        "type": _REC, "op": "delete", "label": lie, "id": "e1",
    }])
    assert set(deleted["e1"]) == {"Event"}

    pairs = hard_deleted_pairs([{
        "type": _REC, "op": "delete", "label": lie, "id": "e1",
    }])
    assert set(pairs) == {("Event", "e1")}

    _, names = journal_object_surviving_keys([
        {"type": "ObjectRegistered", "id": "o1", "name": "Old"},
        {"type": _REC, "op": "restatus", "label": _HashLieLabel("Object"),
         "id": "o1", "state": {"name": "New"}},
    ])
    assert names == frozenset({"New"})

    established = journal_object_established([
        {"type": _REC, "op": "restatus", "label": lie,
         "id": "e1", "state": {"name": "X"}},
    ])
    assert established.ids == frozenset() and established.names == frozenset()

    existence = journal_epistemic_existence([
        {"type": "PointAdded", "point": {"id": "p1"}},
        {"type": _REC, "op": "restatus", "label": _HashLieLabel("Point"),
         "id": "p1", "state": {"id": "p2"}},
    ])
    assert existence[("Point", "p1")][1] == [1]
    assert existence[("Point", "p2")][0] == [1]
    delete_only = journal_epistemic_existence([
        {"type": "PointAdded", "point": {"id": "p1"}},
        {"type": _REC, "op": "delete", "label": lie, "id": "p1"},
    ])
    assert delete_only[("Point", "p1")][1] == []


class _SpyGraph:
    """Record every statement while delegating to the real embedded graph."""

    def __init__(self, inner) -> None:
        self._inner = inner
        self.queries: list[str] = []

    def query(self, cypher, params=None, **kwargs):
        self.queries.append(cypher)
        return self._inner.query(cypher, params=params, **kwargs)

    def ro_query(self, cypher, params=None, **kwargs):
        self.queries.append(cypher)
        return self._inner.ro_query(cypher, params=params, **kwargs)

    def __getattr__(self, name):
        return getattr(self._inner, name)


def test_projection_fold_sites_canonicalize_subclass_labels(sdk):
    """#12211 residual: the SKOS kind folds and the EntityLinked fold must
    interpolate the allowlisted label, never a subclass ``__str__``."""
    proj = sdk._get_proj()
    oid = sdk.create_entity("object", "SpyObj")["node"]["id"]
    pid = sdk.create_entity("point", "SpyPt")["node"]["id"]
    proj._exec_skos_cypher(
        proj.g, "MERGE (c:Concept {id:$cid})", {"cid": "core:spy-kind"})

    spy = _SpyGraph(proj.g)
    proj.g = spy
    try:
        assert proj._link_entity_kind_concept(
            _LieLabel("Point"), "id", pid, "HAS_KIND", "core:spy-kind") == 1
        proj._sync_entity_kind_concept_edges(
            _LieLabel("Point"), "id", pid, kind_concept_id="core:spy-kind")
        matched = proj._fold_entity_kind_set({
            "type": "EntityKindSet", "entity_label": _LieLabel("Point"),
            "entity_id": pid, "kindConceptId": "core:spy-kind",
        })
        assert matched == 1
        edge_matched, reason = proj._fold_entity_linked_reason({
            "type": "EntityLinked", "source_label": _LieLabel("Point"),
            "source_id": pid, "target_label": _LieLabel("Object"),
            "target_id": oid, "edge_type": _LieLabel("aboutObject"),
        })
        assert (edge_matched, reason) == (1, "ok")
    finally:
        proj.g = spy._inner

    assert spy.queries, "fixture captured no Cypher statements"
    assert not any("harmless" in q for q in spy.queries), spy.queries
    assert _rows(
        proj,
        "MATCH (p:Point {id:$id})-[:HAS_KIND]->(:Concept {id:'core:spy-kind'}) "
        "RETURN p.kindConceptId", id=pid,
    )[0][0] == "core:spy-kind"
    assert _rows(
        proj,
        "MATCH (:Point {id:$sid})-[:aboutObject]->(:Object {id:$tid}) "
        "RETURN count(*)", sid=pid, tid=oid,
    )[0][0] == 1


class _ContentOnly(_LieLabel):
    """Membership must inspect the base string, even before interpolation."""

    def __hash__(self):
        raise AssertionError("hashed caller's string")

    def __eq__(self, other):
        raise AssertionError("compared caller's string")


def test_repoint_uses_base_content_for_both_statements():
    graph = _CaptureGraph()
    edge = {
        "direction": "out", "rel_type": _ContentOnly("related"),
        "peer_label": _ContentOnly("Event"), "peer_id": "ev",
        "peer_id_prop": _ContentOnly("eventId"),
    }
    assert _repoint_entity_edges(
        graph, _ContentOnly("Subject"), "old", "new", [edge]) == 1
    assert len(graph.queries) == 2
    for query in graph.queries:
        assert ":Subject " in query and ":related]" in query
        assert ":Event {eventId:" in query
    graph.queries.clear()
    assert _repoint_entity_edges(graph, "Point", "old", "new", [edge]) == 0
    for field in ("rel_type", "peer_label", "peer_id_prop"):
        for invalid in (_LieLabel("Unknown"), []):
            assert _repoint_entity_edges(
                graph, "Object", "old", "new", [{**edge, field: invalid}]) == 0
    assert not graph.queries


def test_entity_link_uses_base_content_for_queries_and_journal():
    proj, sdk = Mock(), Mock()
    proj.g.query.side_effect = [_Result([[n]]) for n in (0, 1, 1)]
    triple = dict(edge_type="aboutObject", source_label="Session", target_label="Object")
    fields = {key: _ContentOnly(value) for key, value in triple.items()}
    args = dict(source_id="session", target_id="obj", **fields)
    assert link_entity(proj, sdk=sdk, **args) == 1
    assert unlink_entity(proj, sdk=sdk, **args) == 1
    emit_entity_linked(sdk, **args)  # The binder can journal without link_entity.
    assert proj.g.query.call_count == 3
    for call in proj.g.query.call_args_list:
        query = call.args[0]
        assert all(token in query for token in (":Session ", ":aboutObject]", ":Object "))
    # JSON round trips erase subclasses, so also inspect the pre-serialization record.
    assert sdk._emit_event.call_count == 3
    for call in sdk._emit_event.call_args_list:
        for field, value in triple.items():
            assert type(call.kwargs[field]) is str
            assert call.kwargs[field] == value
    with pytest.raises(ValueError, match="combination"):
        emit_entity_linked(sdk, **{**args, "source_label": _LieLabel("Subject")})
    assert sdk._emit_event.call_count == 3


def test_subclass_link_merge_and_unlink_replay(sdk):
    """#17229 — live links, both merge folds and JSONL replay agree on endpoints."""
    proj = sdk._get_proj()
    events = str(Path(sdk._event_log_path).parent)
    pid = sdk.create_entity("point", "Link source")["node"]["id"]
    old = sdk.create_entity("object", "Original target")["node"]["id"]
    new = sdk.create_entity("object", "Surviving target")["node"]["id"]
    args = dict(source_label=_LieLabel("Point"), source_id=pid, target_id=old,
                edge_type=_LieLabel("aboutObject"), target_label=_LieLabel("Object"))

    def targets():
        return _rows(
            proj, "MATCH (:Point {id:$pid})-[r:aboutObject]->(o:Object) "
            "RETURN o.id, r.confidence", pid=pid)

    assert link_entity(proj, sdk=sdk, confidence=0.75, **args) == 1
    assert link_entity(proj, sdk=sdk, **args) == 0
    assert targets() == [[old, 0.75]]
    proj.rebuild_all(events, confirm_destructive=True)
    assert targets() == [[old, 0.75]]

    receipt = {
        "merged_label": _LieLabel("Object"), "merged_id": old, "survivor_id": new,
        "repointed_edges": [{
            "direction": "in", "rel_type": _LieLabel("aboutObject"),
            "peer_label": _LieLabel("Point"), "peer_id": pid,
            "peer_id_prop": _LieLabel("id"), "edge_props": {"confidence": 0.75},
        }],
    }
    assert proj._fold_entity_merged(receipt) == 1
    assert targets() == [[new, 0.75]]
    assert proj._fold_entity_merge_reversed(receipt) == 1
    assert targets() == [[old, 0.75]]

    assert unlink_entity(proj, sdk=sdk, **args) == 1
    assert targets() == []
    proj.rebuild_all(events, confirm_destructive=True)
    assert targets() == []
