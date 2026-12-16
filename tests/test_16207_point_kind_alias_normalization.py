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
        # #16207: the journal state carries the alias only as an explicit null
        # clear marker (so a rebuild removes a stale snake property); no raw
        # snake alias VALUE is journaled.
        assert "object_kind" in mutation["state"]
        assert mutation["state"]["object_kind"] is None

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
    """#16207: an alias update removes a stale snake_case kind property.

    Seeds a stale snake property on the live node (the shape a pre-fix writer
    or legacy snapshot leaves behind); the alias update must collapse onto the
    canonical property AND clear the stale alias, and live, journal and
    rebuild must agree.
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
        proj.g.query(
            f"MATCH (n {{id:$id}}) SET n.{alias}='core:stale'",
            params={"id": entity_id},
        )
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
        for record in EventLog(str(log_path)).read_all():
            if record.get("type") == "EntityMutated" and record.get("id") == entity_id:
                state = record.get("state") or {}
                assert alias in state and state[alias] is None, record
            if record.get("type") == "PointRevised":
                assert alias not in record, record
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
        records = EventLog(str(log_path)).read_all()
        revised = [r for r in records if r.get("type") == "PointRevised"]
        assert all(r.get("pointKind") is not None for r in revised), revised
        mutations = [
            r for r in records
            if r.get("type") == "EntityMutated"
            and r.get("id") == point_id and r.get("label") == "Point"
        ]
        assert any(
            (m.get("state") or {}).get("point_kind") is None
            and "pointKind" not in (m.get("state") or {})
            for m in mutations
        ), mutations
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


def test_replayed_entity_mutated_null_alias_removes_stale_snake_property(tmp_path) -> None:
    """#16207: a journaled explicit-null snake alias removes a stale snake
    property in the graph fold AND in the reference fold (`check_consistency`).

    The legacy `PointAdded` snapshot deliberately keeps the raw snake property
    (snapshots stay unnormalised); the null-alias `EntityMutated` state is what
    must remove it on replay.
    """
    case_dir = tmp_path / "null_state_alias"
    case_dir.mkdir()
    log = EventLog(str(case_dir / "events.jsonl"))
    events = [
        {"type": "PointAdded",
         "point": {"id": "pt_null_alias", "content": "claim",
                   "pointKind": "statement", "point_kind": "stale"}},
        {"type": "EntityMutated", "op": "revise", "label": "Point",
         "id": "pt_null_alias", "state": {"point_kind": None}},
    ]
    for event in events:
        log.append(deepcopy(event))

    def assert_clean(proj: FalkorProjection) -> None:
        rows = proj.g.query(
            "MATCH (n:Point {id:'pt_null_alias'}) RETURN properties(n)"
        ).result_set
        props = rows[0][0] if rows else {}
        assert props.get("pointKind") == "statement"
        assert "point_kind" not in props
        verdict = check_consistency(log.path, proj, record_state=False)
        assert verdict["ok"], verdict
        assert verdict["divergent_points"] == []

    live = _graph(tmp_path, "null_state_alias_live")
    try:
        for event in events:
            live.apply(deepcopy(event))
        assert_clean(live)
        live.rebuild(log, confirm_destructive=True)
        assert_clean(live)
    finally:
        live.close()

    rebuilt = _graph(tmp_path, "null_state_alias_rebuilt")
    try:
        rebuilt.rebuild_all(str(case_dir), confirm_destructive=True)
        assert_clean(rebuilt)
    finally:
        rebuilt.close()


@pytest.mark.parametrize("door", ["update_knowledge", "_update_point"])
def test_sdk_alias_clear_is_durable_for_journal_resident_stale_point(
    tmp_path, door: str,
) -> None:
    """#16207: clearing a stale snake property is durable across rebuild_all.

    The stale `point_kind` is journal-resident (a legacy PointAdded snapshot),
    so a rebuild replays it; the update's explicit-null alias state must remove
    it again on replay.
    """
    from tortoise.sdk import TortoiseSDK

    point_id = f"pt_durable_{door.lstrip('_')}"
    case_dir = tmp_path / f"durable_{door.lstrip('_')}"
    case_dir.mkdir()
    log_path = case_dir / "events.jsonl"
    sdk = TortoiseSDK(str(tmp_path / f"durable_{door.lstrip('_')}.db"),
                      event_log_path=str(log_path), _skip_embed_warmup=True)
    proj = sdk._get_proj()
    try:
        legacy = {"type": "PointAdded",
                  "point": {"id": point_id, "content": "legacy claim",
                            "pointKind": "statement", "point_kind": "stale"}}
        EventLog(str(log_path)).append(deepcopy(legacy))
        proj.rebuild(EventLog(str(log_path)), confirm_destructive=True)
        stale_props = proj.g.query(
            "MATCH (n:Point {id:$id}) RETURN properties(n)",
            params={"id": point_id},
        ).result_set[0][0]
        assert stale_props.get("point_kind") == "stale"
        if door == "update_knowledge":
            sdk.update_knowledge(point_id, point_kind="goal")
        else:
            sdk._update_point(point_id, point_kind="goal")

        def assert_clean() -> None:
            rows = proj.g.query(
                "MATCH (n:Point {id:$id}) RETURN properties(n)",
                params={"id": point_id},
            ).result_set
            props = rows[0][0] if rows else {}
            assert props.get("pointKind") == "goal"
            assert "point_kind" not in props

        assert_clean()
        proj.rebuild(EventLog(str(log_path)), confirm_destructive=True)
        assert_clean()
    finally:
        sdk.close()


def test_create_point_dedup_hit_clears_stale_snake_kind(tmp_path) -> None:
    """#16207: the create_point dedup-hit path clears a stale snake property."""
    from tortoise.sdk import TortoiseSDK

    case_dir = tmp_path / "dedup_stale"
    case_dir.mkdir()
    log_path = case_dir / "events.jsonl"
    sdk = TortoiseSDK(str(tmp_path / "dedup_stale.db"),
                      event_log_path=str(log_path), _skip_embed_warmup=True)
    proj = sdk._get_proj()
    try:
        created = sdk._create_point("statement", "dedup claim", dedup=False)
        pid = created["id"]
        proj.g.query(
            "MATCH (n:Point {id:$id}) SET n.point_kind='stale'",
            params={"id": pid},
        )
        sdk._create_point("statement", "dedup claim",
                          point_kind="statement", dedup=True)
        duplicate_count = proj.g.query(
            "MATCH (n:Point) WHERE n.content='dedup claim' RETURN count(n)"
        ).result_set[0][0]
        assert duplicate_count == 1
        props = proj.g.query(
            "MATCH (n:Point {id:$id}) RETURN properties(n)",
            params={"id": pid},
        ).result_set[0][0]
        assert props.get("pointKind") == "statement"
        assert "point_kind" not in props
    finally:
        sdk.close()


def test_create_entity_doors_normalize_snake_kind_aliases(tmp_path) -> None:
    """#16207: every create door collapses snake kind aliases to canonical.

    `_create_entity` (relayed through create_entity/_create_object/_create_subject/
    create_event/create_document) and `_create_source` must never persist a raw
    snake kind property beside the canonical one, and snake-only input must be
    accepted as its canonical spelling.
    """
    from tortoise.sdk import TortoiseSDK

    sdk = TortoiseSDK(str(tmp_path / "create_doors.db"), _skip_embed_warmup=True)
    proj = sdk._get_proj()
    try:
        sdk._ensure_type_schemes_seeded()

        sub = sdk.create_entity("subject", "Snake Subject",
                                subject_kind="core:organization")
        sub_id = sub["node"]["id"] if "node" in sub else sub["id"]
        sub_props = proj.g.query(
            "MATCH (n:Subject {id:$id}) RETURN properties(n)",
            params={"id": sub_id},
        ).result_set[0][0]
        assert sub_props.get("subjectKind") == "core:organization"
        assert "subject_kind" not in sub_props

        obj = sdk.create_entity("object", "Snake Object",
                                object_kind="marketing:campaign")
        obj_id = obj["node"]["id"] if "node" in obj else obj["id"]
        obj_props = proj.g.query(
            "MATCH (n:Object {id:$id}) RETURN properties(n)",
            params={"id": obj_id},
        ).result_set[0][0]
        assert obj_props.get("objectKind") == "marketing:campaign"
        assert "object_kind" not in obj_props

        ev_snake = sdk.create_entity("event", "Snake Event",
                                     event_kind="meeting")
        ev_snake_id = ev_snake["node"]["id"] if "node" in ev_snake else ev_snake["id"]
        ev_both = sdk.create_entity("event", "Snake Event Both",
                                    eventKind="meeting", event_kind="meeting")
        ev_both_id = ev_both["node"]["id"] if "node" in ev_both else ev_both["id"]
        for eid in (ev_snake_id, ev_both_id):
            ev_props = proj.g.query(
                "MATCH (n:Event {id:$id}) RETURN properties(n)",
                params={"id": eid},
            ).result_set[0][0]
            assert ev_props.get("eventKind") == "meeting"
            assert "event_kind" not in ev_props

        doc = sdk.create_entity("document", "Snake Document",
                                document_kind="brief")
        doc_id = doc["node"]["id"] if "node" in doc else doc["id"]
        doc_props = proj.g.query(
            "MATCH (n:Source {id:$id}) RETURN properties(n)",
            params={"id": doc_id},
        ).result_set[0][0]
        assert doc_props.get("documentKind") == "brief"
        assert "document_kind" not in doc_props

        url = "https://example.test/snake-source"
        sdk.register_source(url, "document", document_kind="brief")
        src_props = proj.g.query(
            "MATCH (s:Source {url:$url}) RETURN properties(s)",
            params={"url": url},
        ).result_set[0][0]
        assert src_props.get("documentKind") == "brief"
        assert "document_kind" not in src_props
    finally:
        sdk.close()
