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


def test_record_projection_prefers_canonical_kind_spelling() -> None:
    stmts = rp.mutations_for(
        {"type": "EntityMutated", "op": "revise", "label": "Point", "id": "pt_16207",
         "state": {"pointKind": "custom:unregistered", "point_kind": "goal"}},
        org_id="o1", graph_id="g1",
    )
    point_stmt = next(s for s in stmts if "public.point" in s.sql)
    values = dict(zip(point_stmt.param_columns, point_stmt.params, strict=True))
    assert values["point_kind"] == "custom:unregistered"
@pytest.mark.parametrize(
    ("entity_type", "create_kwargs", "update_kwargs", "prop", "alias", "expected_live"),
    [
        ("point", {"pointKind": "statement"}, {"point_kind": "goal"},
         "pointKind", "point_kind", "goal"),
        ("subject", {"subjectKind": "core:organization"}, {"subject_kind": "core:team"},
         "subjectKind", "subject_kind", "core:team"),
    ],
)
def test_sdk_snake_kind_update_agrees_with_replay_and_rebuild(
    tmp_path, entity_type, create_kwargs, update_kwargs, prop, alias, expected_live,
) -> None:
    """#16207: the live SDK door must not leave a stale snake_case kind behind.

    Before this fix `update_knowledge(id, point_kind=…)` applied the snake key
    raw to the node while journalling the canonical spelling, so live, rebuild
    and the consistency checker disagreed.
    """
    from tortoise.sdk import TortoiseSDK

    case_dir = tmp_path / f"sdk_{entity_type}"
    case_dir.mkdir()
    log_path = case_dir / "events.jsonl"
    sdk = TortoiseSDK(str(tmp_path / f"sdk_{entity_type}.db"),
                      event_log_path=str(log_path))
    proj = sdk._get_proj()
    try:
        created = sdk.create_entity(entity_type, "claim text", **create_kwargs)
        entity_id = created["node"]["id"] if "node" in created else created["id"]
        sdk.update_knowledge(entity_id, **update_kwargs)

        def assert_canonical(graph) -> None:
            rows = graph.g.query(
                "MATCH (n {id:$id}) RETURN properties(n)", params={"id": entity_id}
            ).result_set
            props = rows[0][0] if rows else {}
            assert props.get(prop) == expected_live
            assert alias not in props
            verdict = check_consistency(str(log_path), graph)
            assert verdict["ok"], verdict
            assert verdict["divergent_points"] == []

        assert_canonical(proj)
        revised = [r for r in EventLog(str(log_path)).read_all()
                   if r.get("type") == "PointRevised"]
        assert all("point_kind" not in r for r in revised), revised
        proj.rebuild_all(str(case_dir), confirm_destructive=True)
        assert_canonical(proj)
    finally:
        sdk.close()



def test_point_create_and_update_doors_normalize_snake_kind(tmp_path) -> None:
    """#16207: the raw point doors must not leave a stale `point_kind` behind.

    `_create_point` / `_update_point` back the public MCP create/update tools
    and the create dedup fold; a snake spelling in the props passthrough used
    to be written raw beside the canonical `pointKind`.
    """
    from tortoise.sdk import TortoiseSDK

    case_dir = tmp_path / "point_doors"
    case_dir.mkdir()
    log_path = case_dir / "events.jsonl"
    sdk = TortoiseSDK(str(tmp_path / "point_doors.db"), event_log_path=str(log_path))
    proj = sdk._get_proj()
    try:
        created = sdk._create_point("statement", "claim text", point_kind="goal")
        created_id = created["id"]
        updated = sdk._create_point("statement", "another claim", dedup=False)
        updated_id = updated["id"]
        sdk._update_point(updated_id, point_kind="goal")

        def assert_canonical() -> None:
            for point_id in (created_id, updated_id):
                rows = proj.g.query(
                    "MATCH (n:Point {id:$id}) RETURN properties(n)",
                    params={"id": point_id},
                ).result_set
                props = rows[0][0] if rows else {}
                assert props.get("pointKind") == "goal"
                assert "point_kind" not in props
            verdict = check_consistency(str(log_path), proj)
            assert verdict["ok"], verdict
            assert verdict["divergent_points"] == []

        assert_canonical()
        proj.rebuild_all(str(case_dir), confirm_destructive=True)
        assert_canonical()
    finally:
        sdk.close()


def test_stale_kind_alias_is_cleared_and_explicit_null_only_clears_the_alias(tmp_path) -> None:
    """#16207: a normalized revision removes a stale snake property already on
    the node, and an explicit null for the alias clears only that alias."""
    from tortoise.sdk import TortoiseSDK

    case_dir = tmp_path / "stale_alias"
    case_dir.mkdir()
    log_path = case_dir / "events.jsonl"
    sdk = TortoiseSDK(str(tmp_path / "stale_alias.db"), event_log_path=str(log_path))
    proj = sdk._get_proj()
    try:
        sub = sdk.create_entity("subject", "Acme", subjectKind="core:organization")
        subject_id = sub["node"]["id"]
        proj.g.query(
            "MATCH (n:Subject {id:$id}) SET n.subject_kind='core:stale'",
            params={"id": subject_id},
        )
        sdk.update_knowledge(subject_id, subject_kind="core:team")

        point = sdk._create_point("statement", "claim")
        point_id = point["id"]
        proj.g.query(
            "MATCH (n:Point {id:$id}) SET n.point_kind='goal'",
            params={"id": point_id},
        )
        sdk.update_knowledge(point_id, point_kind=None)

        def assert_canonical() -> None:
            subj_props = proj.g.query(
                "MATCH (n:Subject {id:$id}) RETURN properties(n)",
                params={"id": subject_id},
            ).result_set[0][0]
            assert subj_props.get("subjectKind") == "core:team"
            assert "subject_kind" not in subj_props
            point_props = proj.g.query(
                "MATCH (n:Point {id:$id}) RETURN properties(n)",
                params={"id": point_id},
            ).result_set[0][0]
            assert point_props.get("pointKind") == "statement"
            assert "point_kind" not in point_props
            verdict = check_consistency(str(log_path), proj)
            assert verdict["ok"], verdict
            assert verdict["divergent_points"] == []

        assert_canonical()
        proj.rebuild_all(str(case_dir), confirm_destructive=True)
        assert_canonical()
    finally:
        sdk.close()


def test_explicit_null_alias_is_not_journaled_as_a_canonical_clear(tmp_path) -> None:
    """#16207: `point_kind=None` clears the alias only — PointRevised must not
    carry a canonical `pointKind: null` the live write never applied."""
    from tortoise.sdk import TortoiseSDK

    case_dir = tmp_path / "null_alias_journal"
    case_dir.mkdir()
    log_path = case_dir / "events.jsonl"
    sdk = TortoiseSDK(str(tmp_path / "null_alias_journal.db"),
                      event_log_path=str(log_path))
    proj = sdk._get_proj()
    try:
        point = sdk._create_point("statement", "claim")
        point_id = point["id"]
        proj.g.query(
            "MATCH (n:Point {id:$id}) SET n.point_kind='goal'",
            params={"id": point_id},
        )
        sdk.update_knowledge(point_id, point_kind=None)
        props = proj.g.query(
            "MATCH (n:Point {id:$id}) RETURN properties(n)",
            params={"id": point_id},
        ).result_set[0][0]
        assert props.get("pointKind") == "statement"
        assert "point_kind" not in props
        revised = [r for r in EventLog(str(log_path)).read_all()
                   if r.get("type") == "PointRevised"]
        # The contract is that no revision carries a canonical `pointKind: null`;
        # a timestamp-only revision from the monotonic updatedAt stamp is legal.
        assert all("pointKind" not in r or r["pointKind"] is not None
                   for r in revised), revised
        verdict = check_consistency(str(log_path), proj)
        assert verdict["ok"], verdict
    finally:
        sdk.close()


def test_imported_source_revision_normalizes_snake_kind_alias(tmp_path) -> None:
    """#16207: a replayed Source EntityMutated carrying `source_kind` maps to
    canonical `sourceKind` and removes any stale snake property."""
    case_dir = tmp_path / "source_alias"
    case_dir.mkdir()
    log = EventLog(str(case_dir / "events.jsonl"))
    events = [
        {"type": "SourceCreated", "id": "src_16207", "url": "https://example.test/s",
         "sourceKind": "document"},
        {"type": "EntityMutated", "op": "revise", "label": "Source",
         "id": "src_16207", "state": {"source_kind": "agentSession"}},
    ]
    for event in events:
        log.append(deepcopy(event))

    live = _graph(tmp_path, "source_alias_live")
    try:
        live.apply(deepcopy(events[0]))
        # Seed a stale snake property on the node so the revision must clear it,
        # not merely avoid writing it.
        live.g.query(
            "MATCH (s:Source {id:'src_16207'}) SET s.source_kind='stale'"
        )
        live.apply(deepcopy(events[1]))
        rows = live.g.query(
            "MATCH (s:Source {id:'src_16207'}) RETURN properties(s)"
        ).result_set
        props = rows[0][0] if rows else {}
        assert props.get("sourceKind") == "agentSession"
        assert "source_kind" not in props
        verdict = check_consistency(log.path, live, record_state=False)
        assert verdict["ok"], verdict
        live.rebuild(log, confirm_destructive=True)
        rows = live.g.query(
            "MATCH (s:Source {id:'src_16207'}) RETURN properties(s)"
        ).result_set
        props = rows[0][0] if rows else {}
        assert props.get("sourceKind") == "agentSession"
        assert "source_kind" not in props
    finally:
        live.close()


def test_legacy_snapshot_kind_alias_does_not_resurrect_after_live_clear(tmp_path) -> None:
    """#16467: a legacy snapshot carrying `point_kind` must not persist or
    resurrect the snake alias on rebuild/recovery after a live normalization.

    Snapshots never map the alias to canonical (`#16191` pin); the shared Point
    writer and journal folds drop it instead, so the live clear and every replay
    path agree.
    """
    from contextlib import closing

    from tortoise.consistency import recover_from_log
    from tortoise.sdk import TortoiseSDK

    case_dir = tmp_path / "legacy_snapshot"
    case_dir.mkdir()
    log_path = case_dir / "events.jsonl"
    log = EventLog(str(log_path))
    for event in (
        {"type": "PointAdded",
         "point": {"id": "pt_legacy", "content": "claim", "point_kind": "goal"}},
        {"type": "PointAdded",
         "point": {"id": "pt_promoted", "content": "claim 2"}},
        {"type": "PointPromoted",
         "point": {"id": "pt_promoted", "content": "claim 2",
                   "status": "live", "point_kind": "goal"}},
    ):
        log.append(deepcopy(event))

    resolved_goal = resolve_kind_concept_id("goal", table="point")
    assert resolved_goal

    def assert_clean(graph, *, expect_live_kind: bool) -> None:
        for pid in ("pt_legacy", "pt_promoted"):
            rows = graph.g.ro_query(
                "MATCH (n:Point {id:$id}) RETURN properties(n)",
                params={"id": pid},
            ).result_set
            props = rows[0][0] if rows else {}
            assert "point_kind" not in props, (pid, props)
            if pid == "pt_legacy" and expect_live_kind:
                assert props.get("pointKind") == "goal"
                assert props.get("kindConceptId") == resolved_goal
            else:
                # #16191: snapshots never map the raw snake alias.
                assert props.get("pointKind") is None, (pid, props)
                assert props.get("kindConceptId") is None, (pid, props)
        verdict = check_consistency(str(log_path), graph, record_state=False)
        assert verdict["ok"], verdict
        assert verdict["skos_ok"], verdict
        assert verdict["divergent_points"] == []

    with closing(TortoiseSDK(
        str(tmp_path / "legacy_snapshot.db"),
        event_log_path=str(log_path),
        _skip_embed_warmup=True,
    )) as sdk:
        proj = sdk._get_proj()
        proj.rebuild_all(str(case_dir), confirm_destructive=True)
        assert_clean(proj, expect_live_kind=False)

        sdk.update_knowledge("pt_legacy", point_kind="goal")
        assert_clean(proj, expect_live_kind=True)

        records = EventLog(str(log_path)).read_all()
        for record in records:
            if record.get("type") == "PointRevised":
                assert "point_kind" not in record, record
            elif record.get("type") == "EntityMutated" and record.get("label") == "Point":
                assert "point_kind" not in record.get("state", {}), record

        proj.rebuild_all(str(case_dir), confirm_destructive=True)
        assert_clean(proj, expect_live_kind=True)
        proj.rebuild(log, confirm_destructive=True)
        assert_clean(proj, expect_live_kind=True)

    with closing(_graph(tmp_path, "recover")) as recovered:
        recovered._wipe_all_nodes(confirm_destructive=True, operation="test recover")
        rec = recover_from_log(str(case_dir), recovered)
        assert rec["recovered"] is True, rec
        assert_clean(recovered, expect_live_kind=True)
