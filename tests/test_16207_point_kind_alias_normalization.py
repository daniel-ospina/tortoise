"""#16207 — normalize equivalent kind spellings across Point replay paths.

An imported ``EntityMutated`` revision may carry ``state.point_kind`` (and
``kind_concept_id``), while the replacement ``PointAdded`` snapshot carries
``pointKind``.  Live apply, single-log replay, full rebuild and the consistency
checker must agree on the canonical camelCase node property and never leave a
stale ``point_kind`` property behind.
"""
from __future__ import annotations

import os
from copy import deepcopy
from uuid import uuid4

import pytest

from tortoise import record_projection as rp
from tortoise.consistency import check_consistency
from tortoise.log import EventLog
from tortoise.projection import FalkorProjection
from tortoise.skos_kind_resolver import resolve_kind_concept_id


def _graph(tmp_path, tag: str) -> FalkorProjection:
    return FalkorProjection(
        os.path.join(str(tmp_path), f"16207_{tag}.db"),
        graph_name=f"test_16207_{tag}_{uuid4().hex[:8]}",
    )


@pytest.mark.parametrize(
    ("case", "state", "expected_cid"),
    [
        ("snake", {"point_kind": "goal"}, "goal"),
        ("explicit", {"point_kind": "goal", "kind_concept_id": "cid_explicit"}, "cid_explicit"),
        ("canonical-wins", {"point_kind": "goal", "pointKind": "statement"}, "statement"),
    ],
)
def test_point_kind_alias_normalization_across_live_replay_rebuild_and_consistency(
    tmp_path, case: str, state: dict, expected_cid: str,
) -> None:
    if expected_cid in ("goal", "statement"):
        resolved = resolve_kind_concept_id(expected_cid, table="point")
        assert resolved
        expected_kind_cid = resolved
    else:
        expected_kind_cid = expected_cid

    case_dir = tmp_path / f"case_{case}"
    case_dir.mkdir()
    log = EventLog(str(case_dir / "events.jsonl"))
    events = [
        {"type": "PointAdded",
         "point": {"id": "pt_16207", "content": "claim", "pointKind": "statement"}},
        {"type": "EntityMutated", "op": "revise", "label": "Point",
         "id": "pt_16207", "state": state},
        {"type": "PointAdded",
         "point": {"id": "pt_16207", "content": "claim",
                   "pointKind": "custom:unregistered"}},
    ]
    for event in events:
        log.append(deepcopy(event))

    def assert_canonical(proj: FalkorProjection) -> None:
        rows = proj.g.ro_query(
            "MATCH (n:Point {id:'pt_16207'}) RETURN properties(n)"
        ).result_set
        props = rows[0][0] if rows else {}
        assert props.get("pointKind") == "custom:unregistered"
        assert props.get("kindConceptId") == expected_kind_cid
        assert "point_kind" not in props
        assert "kind_concept_id" not in props
        verdict = check_consistency(log.path, proj, record_state=False)
        assert verdict["ok"], verdict
        assert verdict["divergent_points"] == []

    live = _graph(tmp_path, f"live_{case}")
    try:
        for event in events:
            live.apply(deepcopy(event))
        assert_canonical(live)
        # Single-log replay is apply() over the ordered journal after a wipe.
        live.rebuild(log, confirm_destructive=True)
        assert_canonical(live)
    finally:
        live.close()

    rebuilt = _graph(tmp_path, f"rebuilt_{case}")
    try:
        rebuilt.rebuild_all(str(case_dir), confirm_destructive=True)
        assert_canonical(rebuilt)
    finally:
        rebuilt.close()


def test_entity_mutated_alias_normalizes_in_consistency_fold_without_replacement(tmp_path) -> None:
    """The reference fold normalizes the revision even with no replacement snapshot."""
    case_dir = tmp_path / "revision_only"
    case_dir.mkdir()
    log = EventLog(str(case_dir / "events.jsonl"))
    events = [
        {"type": "PointAdded",
         "point": {"id": "pt_16207_only", "content": "claim", "pointKind": "statement"}},
        {"type": "EntityMutated", "op": "revise", "label": "Point",
         "id": "pt_16207_only", "state": {"point_kind": "goal"}},
    ]
    for event in events:
        log.append(deepcopy(event))

    def assert_canonical(proj: FalkorProjection) -> None:
        rows = proj.g.ro_query(
            "MATCH (n:Point {id:'pt_16207_only'}) RETURN properties(n)"
        ).result_set
        props = rows[0][0] if rows else {}
        assert props.get("pointKind") == "goal"
        assert "point_kind" not in props
        verdict = check_consistency(log.path, proj, record_state=False)
        assert verdict["ok"], verdict
        assert verdict["divergent_points"] == []

    live = _graph(tmp_path, "revision_only_live")
    try:
        for event in events:
            live.apply(deepcopy(event))
        assert_canonical(live)
        live.rebuild(log, confirm_destructive=True)
        assert_canonical(live)
    finally:
        live.close()

    rebuilt = _graph(tmp_path, "revision_only_rebuilt")
    try:
        rebuilt.rebuild_all(str(case_dir), confirm_destructive=True)
        assert_canonical(rebuilt)
    finally:
        rebuilt.close()


def test_sibling_entity_and_document_kind_aliases_normalize_on_entity_mutation(tmp_path) -> None:
    case_dir = tmp_path / "siblings"
    case_dir.mkdir()
    log = EventLog(str(case_dir / "events.jsonl"))
    events = [
        {"type": "SourceCreated", "id": "src_16207", "url": "https://example.test/doc",
         "sourceKind": "document", "documentKind": "brief"},
        {"type": "EntityMutated", "op": "revise", "label": "Source",
         "id": "src_16207",
         "state": {"source_kind": "document", "document_kind": "planDoc",
                   "genre_concept_id": "cid_genre"}},
    ]
    for event in events:
        log.append(deepcopy(event))

    def assert_canonical(proj: FalkorProjection) -> None:
        rows = proj.g.ro_query(
            "MATCH (s:Source {id:'src_16207'}) RETURN properties(s)"
        ).result_set
        props = rows[0][0] if rows else {}
        assert props.get("sourceKind") == "document"
        assert props.get("documentKind") == "planDoc"
        assert props.get("genreConceptId") == "cid_genre"
        assert "source_kind" not in props
        assert "document_kind" not in props
        assert "genre_concept_id" not in props

    live = _graph(tmp_path, "siblings_live")
    try:
        for event in events:
            live.apply(deepcopy(event))
        assert_canonical(live)
        live.rebuild(log, confirm_destructive=True)
        assert_canonical(live)
    finally:
        live.close()

    rebuilt = _graph(tmp_path, "siblings_rebuilt")
    try:
        rebuilt.rebuild_all(str(case_dir), confirm_destructive=True)
        assert_canonical(rebuilt)
    finally:
        rebuilt.close()


def test_sdk_live_update_normalizes_kind_alias_before_write_and_journal(tmp_path) -> None:
    from contextlib import closing

    from tortoise.sdk import TortoiseSDK

    journal = tmp_path / "events.jsonl"
    with closing(TortoiseSDK(
        str(tmp_path / "live_sdk.db"),
        event_log_path=str(journal),
        _skip_embed_warmup=True,
    )) as sdk:
        sdk._ensure_type_schemes_seeded()
        oid = sdk._create_object("Thing")["id"]
        sdk.update_knowledge(oid, object_kind="marketing:campaign")
        proj = sdk._get_proj()

        def object_props() -> dict:
            rows = proj.g.ro_query(
                "MATCH (n:Object {id:$id}) RETURN properties(n)",
                params={"id": oid},
            ).result_set
            return rows[0][0] if rows else {}

        props = object_props()
        assert props.get("objectKind") == "marketing:campaign"
        assert "object_kind" not in props
        kind_cid = props.get("kindConceptId")
        assert kind_cid

        events = EventLog(str(journal)).read_all()
        mutation = next(
            e for e in events
            if e.get("type") == "EntityMutated"
            and e.get("id") == oid
            and e.get("label") == "Object"
        )
        assert mutation["state"].get("objectKind") == "marketing:campaign"
        assert "object_kind" not in mutation["state"]

        proj.rebuild_all(str(tmp_path), confirm_destructive=True)
        rebuilt = object_props()
        assert rebuilt.get("objectKind") == "marketing:campaign"
        assert rebuilt.get("kindConceptId") == kind_cid
        assert "object_kind" not in rebuilt


def test_live_create_point_normalizes_snake_case_kind_alias(tmp_path) -> None:
    from contextlib import closing

    from tortoise.sdk import TortoiseSDK

    journal = tmp_path / "events.jsonl"
    with closing(TortoiseSDK(
        str(tmp_path / "create_point_alias.db"),
        event_log_path=str(journal),
        _skip_embed_warmup=True,
    )) as sdk:
        sdk._ensure_type_schemes_seeded()
        explicit_kind = sdk._create_point(
            "statement", "explicit kind wins", point_kind="goal", status="live",
        )
        canonical_prop = sdk._create_point(
            "statement", "canonical prop wins",
            pointKind="goal", point_kind="observation", status="live",
        )
        proj = sdk._get_proj()

        def point_props(pid: str) -> dict:
            rows = proj.g.ro_query(
                "MATCH (n:Point {id:$id}) RETURN properties(n)",
                params={"id": pid},
            ).result_set
            return rows[0][0] if rows else {}

        for pid, expected_kind in (
            (explicit_kind["id"], "statement"),
            (canonical_prop["id"], "goal"),
        ):
            props = point_props(pid)
            assert props.get("pointKind") == expected_kind
            assert "point_kind" not in props
            assert props.get("kindConceptId") == resolve_kind_concept_id(
                expected_kind, table="point")

            journal_events = [
                e for e in EventLog(str(journal)).read_all()
                if e.get("type") == "PointAdded"
                and (e.get("point") or {}).get("id") == pid
            ]
            assert len(journal_events) == 1
            point_state = journal_events[0]["point"]
            assert point_state.get("pointKind") == expected_kind
            assert "point_kind" not in point_state

        proj.rebuild_all(str(tmp_path), confirm_destructive=True)
        for pid, expected_kind in (
            (explicit_kind["id"], "statement"),
            (canonical_prop["id"], "goal"),
        ):
            rebuilt = point_props(pid)
            assert rebuilt.get("pointKind") == expected_kind
            assert "point_kind" not in rebuilt
            assert rebuilt.get("kindConceptId") == resolve_kind_concept_id(
                expected_kind, table="point")


def test_live_update_point_normalizes_snake_case_kind_alias(tmp_path) -> None:
    from contextlib import closing

    from tortoise.sdk import TortoiseSDK

    journal = tmp_path / "events.jsonl"
    with closing(TortoiseSDK(
        str(tmp_path / "update_point_alias.db"),
        event_log_path=str(journal),
        _skip_embed_warmup=True,
    )) as sdk:
        sdk._ensure_type_schemes_seeded()
        pid = sdk._create_point("statement", "updatable", status="live")["id"]
        sdk._update_point(pid, point_kind="goal")
        proj = sdk._get_proj()
        goal_cid = resolve_kind_concept_id("goal", table="point")
        assert goal_cid

        def check(proj_obj) -> None:
            props = proj_obj.g.ro_query(
                "MATCH (n:Point {id:$id}) RETURN properties(n)",
                params={"id": pid},
            ).result_set[0][0]
            assert props.get("pointKind") == "goal"
            assert props.get("kindConceptId") == goal_cid
            assert "point_kind" not in props
            assert "kind_concept_id" not in props
            edges = proj_obj.g.ro_query(
                "MATCH (p:Point {id:$id})-[:HAS_KIND]->(c:Concept) "
                "RETURN collect(c.id)",
                params={"id": pid},
            ).result_set[0][0]
            assert edges == [goal_cid]

        check(proj)
        events = EventLog(str(journal)).read_all()
        mutation = next(
            e for e in events
            if e.get("type") == "PointRevised" and e.get("id") == pid
        )
        assert mutation.get("pointKind") == "goal"
        assert mutation.get("kindConceptId") == goal_cid
        assert "point_kind" not in mutation
        assert "kind_concept_id" not in mutation

        proj.rebuild_all(str(tmp_path), confirm_destructive=True)
        check(proj)


def test_live_create_entity_normalizes_snake_case_kind_alias(tmp_path) -> None:
    from contextlib import closing

    from tortoise.sdk import TortoiseSDK

    journal = tmp_path / "events.jsonl"
    with closing(TortoiseSDK(
        str(tmp_path / "create_entity_alias.db"),
        event_log_path=str(journal),
        _skip_embed_warmup=True,
    )) as sdk:
        sdk._ensure_type_schemes_seeded()
        obj = sdk._create_object(
            "Alias Object 16454", object_kind="marketing:campaign",
        )
        oid = obj["id"]
        proj = sdk._get_proj()

        def object_props() -> dict:
            rows = proj.g.ro_query(
                "MATCH (n:Object {id:$id}) RETURN properties(n)",
                params={"id": oid},
            ).result_set
            return rows[0][0] if rows else {}

        props = object_props()
        assert props.get("objectKind") == "marketing:campaign"
        assert "object_kind" not in props
        kind_cid = props.get("kindConceptId")
        assert kind_cid

        event = next(
            e for e in EventLog(str(journal)).read_all()
            if e.get("type") == "ObjectRegistered" and e.get("id") == oid
        )
        assert event.get("objectKind") == "marketing:campaign"
        # The projection-compat snake key may mirror the canonical value, but
        # must never retain a stale conflicting alias.
        if "object_kind" in event:
            assert event["object_kind"] == "marketing:campaign"
        assert event.get("kindConceptId") == kind_cid

        proj.rebuild_all(str(tmp_path), confirm_destructive=True)
        rebuilt = object_props()
        assert rebuilt.get("objectKind") == "marketing:campaign"
        assert rebuilt.get("kindConceptId") == kind_cid
        assert "object_kind" not in rebuilt


def test_record_projection_prefers_canonical_kind_spelling() -> None:
    stmts = rp.mutations_for(
        {"type": "EntityMutated", "op": "revise", "label": "Point", "id": "pt_16207",
         "state": {"pointKind": "custom:unregistered", "point_kind": "goal"}},
        org_id="o1", graph_id="g1",
    )
    point_stmt = next(s for s in stmts if "public.point" in s.sql)
    values = dict(zip(point_stmt.param_columns, point_stmt.params, strict=True))
    assert values["point_kind"] == "custom:unregistered"
