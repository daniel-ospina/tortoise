"""Legacy `:uses` edges converge to the canonical `:access` (#15674).

`uses` is an alias of `access(read)` (owner decision 2026-12-10): every live
writer emits `:access`, `_VALID_EDGE_PREDICATES` no longer admits `uses`, and
`create_edge` normalises the alias. Two doors handle what is ALREADY stored or
journalled:

1. the Event fold (`_event_plain_merge`) drops a legacy `(e)-[:uses]->(o)` on
   the same pair when it MERGEs `:access`, so a repeat capture CONVERGES to one
   edge instead of accumulating a second edge for one fact;
2. journal replay (`_replay_created_edge`) normalises a legacy
   `DirectEdgeCreated {edge_type: "uses"}` record to `access`, so a rebuilt
   graph carries no `:uses` edge.
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest

from tortoise.sdk import TortoiseSDK


@pytest.fixture
def sdk():
    db_path = f"{tempfile.mkdtemp(prefix='tt_15674_legacy_')}/test.db"
    s = TortoiseSDK(db_path)
    s._test_guard = lambda: None  # bypass production guard for test graph
    yield s
    s.close()
    shutil.rmtree(Path(db_path).parent, ignore_errors=True)


_EVENT = {
    "id": "evt-legacy-1",
    "eventKind": "sessionCaptured",
    "subject": "agent-pi",
    "object": "doc-1",
    "objectType": "Document",
    "uses": [{"name": "tortoise-capture", "kind": "skill"}],
}


def _seed_event(proj) -> None:
    proj.apply({"type": "ObjectRegistered", "id": "obj-uses-1",
                "name": "tortoise-capture", "object_kind": "capability"})
    proj.apply({"type": "EventRecorded", "event": dict(_EVENT)})


def _edges(proj, rel: str) -> int:
    rows = proj.g.query(
        f"MATCH (:Event {{eventId:'evt-legacy-1'}})-[:{rel}]->"
        "(:Object {id:'obj-uses-1'}) RETURN count(*)"
    ).result_set
    return int(rows[0][0]) if rows else 0


def test_event_fold_converges_a_legacy_uses_edge_to_one_access_edge(sdk):
    """A graph written before the alias holds only `:uses`; re-upserting the
    same Event must leave ONE edge (the canonical `:access`), not both."""
    proj = sdk._get_proj()
    _seed_event(proj)
    assert _edges(proj, "access") == 1
    # Simulate the PRE-ALIAS graph: same pair, only the `:uses` spelling.
    proj.g.query(
        "MATCH (e:Event {eventId:'evt-legacy-1'})-[r:access]->"
        "(o:Object {id:'obj-uses-1'}) DELETE r"
    )
    proj.g.query(
        "MATCH (e:Event {eventId:'evt-legacy-1'}), "
        "(o:Object {id:'obj-uses-1'}) CREATE (e)-[:uses]->(o)"
    )
    assert _edges(proj, "uses") == 1 and _edges(proj, "access") == 0

    # Repeat capture of the same Event.
    proj.apply({"type": "EventRecorded", "event": dict(_EVENT)})
    assert _edges(proj, "access") == 1, "the canonical edge was not written"
    assert _edges(proj, "uses") == 0, (
        "the legacy :uses edge survived beside :access — one fact, two edges")
    assert _edges(proj, "access") + _edges(proj, "uses") == 1


def test_rebuild_normalises_a_legacy_uses_journal_record_to_access(tmp_path):
    """`rebuild_all` replays `DirectEdgeCreated {edge_type: "uses"}` as
    `:access` — a rebuilt graph carries the canonical spelling only."""
    journal_dir = tmp_path / "journal"
    journal_dir.mkdir(parents=True)
    event_no_uses = {k: v for k, v in _EVENT.items() if k != "uses"}
    records = [
        {"type": "ObjectRegistered", "id": "obj-uses-1",
         "name": "tortoise-capture", "object_kind": "capability"},
        {"type": "EventRecorded", "event": event_no_uses},
        {"type": "DirectEdgeCreated", "id": "evt-legacy-1->obj-uses-1:uses",
         "src": "evt-legacy-1", "tgt": "obj-uses-1", "edge_type": "uses",
         "source_label": "Event", "target_label": "Object"},
    ]
    (journal_dir / "events.jsonl").write_text(
        "\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

    db_path = tmp_path / "replay.db"
    s = TortoiseSDK(str(db_path))
    s._test_guard = lambda: None
    try:
        proj = s._get_proj()
        proj.rebuild_all(str(journal_dir), confirm_destructive=True)
        # The EventRecorded above carries NO `uses` — the ONLY source of this
        # edge is the legacy DirectEdgeCreated record.
        assert _edges(proj, "access") == 1, (
            "the legacy `uses` record did not replay as `:access`")
        assert _edges(proj, "uses") == 0, (
            "rebuild re-created the legacy `:uses` edge verbatim")
    finally:
        s.close()
