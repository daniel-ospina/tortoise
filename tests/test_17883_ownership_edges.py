"""Entity creation must confirm each declared authorship or ownership edge."""
from __future__ import annotations

import json
from contextlib import nullcontext
from pathlib import Path

import pytest

from tortoise.allowance_gate import CacheFoldDenial, cache_fold_denial_scope
from tortoise.exceptions import WriteNotLandedError
from tortoise.sdk import TortoiseSDK

pytestmark = pytest.mark.parametrize("relation", ["authoredBy", "ownedBy", "managedBy"])


@pytest.fixture
def sdk(tmp_path):
    instance = TortoiseSDK(str(tmp_path / "graph.db"), event_log_path=str(tmp_path / "events.jsonl"))
    try:
        yield instance
    finally:
        instance.close()


def test_unconfirmed_edge_raises(sdk, relation, monkeypatch):
    with pytest.raises(WriteNotLandedError) as error:
        sdk.create_entity("object", "Unresolved", **{relation: "missing-subject"})
    assert error.value.point_id.endswith(f"->missing-subject:{relation}")
    assert error.value.record == "DirectEdgeCreated"

    subject = sdk.create_entity("subject", "Alice", subjectKind="naturalPerson")["node"]["id"]
    monkeypatch.setattr(sdk._get_proj(), "create_edge", lambda *_: False)
    with pytest.raises(WriteNotLandedError) as error:
        sdk.create_entity("object", "Refused", **{relation: subject})
    assert error.value.point_id.endswith(f"->{subject}:{relation}")


def test_resident_relink_keeps_one_edge(sdk, relation):
    subject = sdk.create_entity("subject", "Alice", subjectKind="naturalPerson")["node"]["id"]
    entity = sdk.create_entity("object", "Report", **{relation: subject})["node"]["id"]
    graph = sdk._get_proj().g

    def count():
        return graph.ro_query(
            f"MATCH (:Object {{id:$src}})-[r:{relation}]->(:Subject {{id:$dst}}) RETURN count(r)",
            params={"src": entity, "dst": subject},
        ).result_set[0][0]

    assert count() == 1
    assert sdk.link_entities(relation, entity, subject)["created"] is True
    assert count() == 1


@pytest.mark.parametrize("deny_cache_fold", [False, True])
def test_edge_is_recorded_when_an_endpoint_is_cold(sdk, relation, deny_cache_fold):
    subject = sdk.create_entity("subject", "Alice", subjectKind="naturalPerson")["node"]["id"]
    if deny_cache_fold:
        scope = cache_fold_denial_scope(CacheFoldDenial(
            dimension="graph_storage", used=200, limit=100, allowance=100,
            estimated=False, detail="storage cap reached",
        ))
    else:
        sdk._get_proj().g.query("MATCH (s:Subject {id:$id}) DETACH DELETE s", params={"id": subject})
        scope = nullcontext()
    with scope:
        entity = sdk.create_entity("object", "Report", **{relation: subject})["node"]["id"]
    events = map(json.loads, Path(sdk._event_log_path).read_text().splitlines())
    assert [
        (e["src"], e["tgt"]) for e in events
        if e["type"] == "DirectEdgeCreated" and e["edge_type"] == relation
    ] == [(entity, subject)]
