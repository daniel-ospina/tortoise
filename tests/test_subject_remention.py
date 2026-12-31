"""A second SubjectAdded is neither a rename nor a lifecycle transition."""
from __future__ import annotations

from contextlib import closing

import pytest

from tests.test_9078_record_written_by_production_path import (
    _ensure_record_schema,
    _new_tenant,
    _record_db,
    _record_replay_db,
    _seed_tenant,
)
from tortoise.allowance_gate import CacheFoldDenial, cache_fold_denial_scope
from tortoise.entity_visibility import (
    alias_source_map,
    encode_alias_sources,
    filter_scoped_entity_payload,
)
from tortoise.journal_fold import fold_events
from tortoise.lifecycle_vocabulary import read_caller_status
from tortoise.sdk import TortoiseSDK


def _events(birth, mutate):
    def mention(name, alias, source):
        return dict(type="SubjectAdded", id="sub-parity", name=name, canonical_name=name.lower(),
                    aliases=[alias], aliasSources=encode_alias_sources([dict(alias=alias, sources=[source])]),
                    ts="2026-12-01T00:00:00Z")

    first = mention("River", "Brook", "public")
    if birth:
        first["status"] = birth
    events = [first]
    if mutate:
        events.append(dict(type="EntityMutated", id="sub-parity", label="Subject", op="restatus",
                           state={"status": "deprecated"}, ts=first["ts"]))
    last = mention("Ocean", "Sea", "private")
    last["status"] = "live" if mutate else read_caller_status("archived")
    return [*events, last]


def _check(props, status):
    assert props.get("status") == status
    assert (props["name"], props["canonical_name"]) == ("River", "river")
    assert props["aliases"] == ["Brook", "Sea"]
    assert props["_aliasText"] == "Brook Sea"
    assert alias_source_map(props["aliasSources"]) == {"brook": ["public"], "sea": ["private"]}
    scoped = filter_scoped_entity_payload(props, visible_ids={"public"})
    assert scoped["aliases"] == ["Brook"]
    assert "aliasSources" not in scoped
    assert scoped["_aliasText"] == "Brook"


_cases = pytest.mark.parametrize("birth,mutate", [(None, False), ("live", False), ("live", True)])


@_cases
@pytest.mark.parametrize("reader", ["typed", "graph", "jsonl", "name"])
def test_subject_remention(tmp_path, birth, mutate, reader):
    events = _events(birth, mutate)
    status = "deprecated" if mutate else birth
    key = ("Subject", "sub-parity")
    if reader == "typed":
        _check(fold_events(events).typed_nodes[key], status)
        return
    with closing(TortoiseSDK(str(tmp_path / "subject.db"),
                             event_log_path=str(tmp_path / "events.jsonl"))) as sdk:
        log = sdk._get_event_log()
        for event in events:
            log.append(event)
        if reader == "graph":
            proj = sdk._get_proj()
            proj.rebuild_all(str(tmp_path), confirm_destructive=True)
            rows = proj.g.ro_query("MATCH (s:Subject {id:'sub-parity'}) RETURN properties(s)").result_set
            _check(rows[0][0], status)
            return
        log.mark_cache_skipped()
        if reader == "name":
            assert sdk._lookup_entity_ids_by_name_in_record("Subject", "River") == ([] if mutate else [key[1]])
            assert not sdk._lookup_entity_ids_by_name_in_record("Subject", "Ocean")
        else:
            _check(sdk._lookup_nodes_by_label_in_record([key[1]], labels=("Subject",))[key], status)


@_cases
def test_postgres_subject_remention(birth, mutate):
    from tortoise import record_projection, record_serve

    tenant = _new_tenant()
    with closing(_record_db()) as admin:
        _ensure_record_schema(admin)
        _seed_tenant(admin, tenant)
    scope = dict(org_id=tenant[0], graph_id=tenant[1])
    with closing(_record_replay_db()) as conn:
        record_projection.replay(_events(birth, mutate), conn, **scope)
        conn.commit()
        props = record_serve.read_node(conn, **scope, label="Subject", key="sub-parity")
        _check(props, "deprecated" if mutate else birth)


@pytest.mark.parametrize("denied", [False, True])
def test_scoped_subject_aliases_survive_rebuild(tmp_path, denied):
    denial = CacheFoldDenial("graph_storage", 3, 2, 1, False, "over cap")
    with closing(TortoiseSDK(str(tmp_path / "alias.db"),
                             event_log_path=str(tmp_path / "events.jsonl"))) as sdk:
        with cache_fold_denial_scope(denial if denied else None):
            for alias in ("Brook", "Sea"):
                sdk._create_entity("Subject", "sub-parity", {"name": "River", "aliases": [alias]}, "SubjectAdded")

        def visible(props):
            return filter_scoped_entity_payload(props, visible_ids={"sub-parity"})["aliases"]

        graph = sdk._get_proj().g
        query = "MATCH (s:Subject {id:'sub-parity'}) RETURN properties(s)"
        rows = graph.ro_query(query).result_set
        if denied:
            assert not rows
        else:
            assert visible(rows[0][0]) == ["Brook", "Sea"]
        props = sdk._lookup_nodes_by_label_in_record(["sub-parity"], labels=("Subject",))
        assert visible(props["Subject", "sub-parity"]) == ["Brook", "Sea"]
        sdk._get_proj().rebuild_all(str(tmp_path), confirm_destructive=True)
        assert visible(graph.ro_query(query).result_set[0][0]) == ["Brook", "Sea"]


def test_repeated_alias_cannot_gain_visibility_from_a_new_source():
    first, last = _events(None, False)
    first["aliases"].append("Legacy")
    last["aliases"] = ["BROOK", "Legacy", "Sea"]
    last["aliasSources"] = encode_alias_sources([
        {"alias": alias, "sources": ["private"]} for alias in last["aliases"]
    ])
    props = fold_events([first, last]).typed_nodes["Subject", "sub-parity"]
    assert props["aliases"] == ["Brook", "Legacy", "Sea"]
    assert filter_scoped_entity_payload(props, visible_ids={"private"})["aliases"] == ["Sea"]
    assert filter_scoped_entity_payload(props, visible_ids={"public"})["aliases"] == ["Brook"]
