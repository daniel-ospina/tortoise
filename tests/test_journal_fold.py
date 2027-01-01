"""Direct tests for the ONE journal fold kernel (#17536)."""
from __future__ import annotations

import itertools
import json

from tortoise.journal_fold import fold_events, snapshot_from_state


def _pt(pid, **extra):
    return {
        "type": "PointAdded", "event_id": f"pt-{pid}-{len(extra)}",
        "point": {"id": pid, "content": pid, "pointKind": "statement",
                  "status": "live", **extra},
    }


def test_fold_is_pure_and_incarnation_keyed():
    events = [
        _pt("b"),
        _pt("a"),
        {"type": "PointSuperseded", "id": "a", "new_id": "c"},
        _pt("c"),
        _pt("a", content="reborn"),
        {"type": "DirectEdgeCreated", "src": "a", "tgt": "b",
         "source_label": "Point", "target_label": "Point",
         "edge_type": "IMPL", "weight": 0.7},
        {"type": "DirectEdgeRepoint", "src": "a", "tgt": "b",
         "source_label": "Point", "target_label": "Point",
         "edge_type": "IMPL"},
    ]
    first = fold_events(events)
    second = fold_events(events)
    assert snapshot_from_state(first) == snapshot_from_state(second)
    assert [op.kind for op in first.direct_edge_ops] == [
        op.kind for op in second.direct_edge_ops
    ]
    # Same-id PointAdded resets terminal state and the supersede map, so the
    # old incarnation's supersede cannot move the edge, while the incarnation
    # birth stays at the original creation (no delete boundary).
    assert first.typed_nodes[("Point", "a")]["content"] == "reborn"
    assert first.typed_nodes[("Point", "a")].get("status") == "live"
    assert "a" not in first.supersede_last
    # SET += attribute merge preserves weight across the attr-less repoint.
    assert first.edges[("IMPL", "a", "b", "Point", "Point", 0)]["weight"] == 0.7
    assert first.incarnation_of("Point", "a")[2] == 1


def test_cross_label_collision_and_alias_at_seq_stay_isolated():
    events = [
        {"type": "SubjectAdded", "id": "x", "name": "S", "subjectKind": "naturalPerson"},
        {"type": "ObjectRegistered", "id": "x", "name": "O", "objectKind": "core:goal"},
        {"type": "SubjectAdded", "id": "y", "name": "Y", "subjectKind": "naturalPerson"},
        {"type": "DirectEdgeCreated", "src": "x", "tgt": "y",
         "source_label": "Subject", "target_label": "Subject",
         "edge_type": "ownedBy"},
        {"type": "DirectEdgeCreated", "src": "x", "tgt": "y",
         "source_label": "Object", "target_label": "Subject",
         "edge_type": "ownedBy"},
        {"type": "DirectEdgeDeleted", "src": "x", "tgt": "y",
         "source_label": "Object", "target_label": "Subject",
         "edge_type": "ownedBy"},
        # Alias resolution at seq + historical owner: after Subject(x) is
        # deleted the old alias cannot re-target a later Object(x).
        {"type": "SubjectAdded", "id": "s", "url": "https://ex/s",
         "name": "S2", "subjectKind": "naturalPerson"},
        {"type": "DirectEdgeCreated", "src": "https://ex/s", "tgt": "y",
         "source_label": "Subject", "target_label": "Subject",
         "edge_type": "ownedBy"},
        {"type": "EntityMutated", "op": "delete", "label": "Subject", "id": "s"},
        {"type": "ObjectRegistered", "id": "https://ex/s", "name": "LateObj",
         "objectKind": "core:goal"},
    ]
    state = fold_events(events)
    # Only the Subject-labelled edge survived (deleted Object-labelled edge is
    # gone; the late Object reuse of the URL does not resurrect it).
    edges = {
        (e["rel"], e["src"], e["tgt"], e["src_label"], e["tgt_label"])
        for e in state.edges.values()
    }
    assert ("ownedBy", "x", "y", "Subject", "Subject") in edges
    assert ("ownedBy", "x", "y", "Object", "Subject") not in edges
    assert ("ownedBy", "s", "y", "Subject", "Subject") not in edges
    assert all(e[1] != "https://ex/s" for e in edges)


def test_event_tombstone_namespace_and_url_revision_and_allowlist():
    events = [
        {"type": "EventRecorded",
         "event": {"id": "e1", "eventId": "shared", "eventKind": "decision",
                   "summary": "A"}},
        {"type": "EventRecorded",
         "event": {"id": "shared", "eventId": "second", "eventKind": "decision",
                   "summary": "B"}},
        _pt("b"),
        {"type": "DirectEdgeCreated", "src": "e1", "tgt": "b",
         "source_label": "Event", "target_label": "Point",
         "edge_type": "ownedBy"},
        {"type": "EntityMutated", "op": "delete", "label": "Event",
         "id": "shared"},
        {"type": "SubjectAdded", "id": "uv", "url": "https://ex/old",
         "name": "U", "subjectKind": "naturalPerson"},
        {"type": "EntityMutated", "op": "revise", "label": "Subject",
         "id": "uv", "state": {"url": "https://ex/new"}},
        {"type": "DirectEdgeCreated", "src": "uv", "tgt": "b",
         "source_label": "Subject", "target_label": "Point",
         "edge_type": "uses"},
        {"type": "DirectEdgeDeleted", "src": "uv", "tgt": "b",
         "source_label": "Subject", "target_label": "Point",
         "edge_type": "IMPL"},
        {"type": "DirectEdgeDeleted", "src": "uv", "tgt": "b",
         "source_label": "Subject", "target_label": "Point",
         "edge_type": "access"},
    ]
    state = fold_events(events)
    edges = {(e["rel"], e["src"], e["tgt"], e["src_label"]) for e in state.edges.values()}
    # Event(id=e1,eventId=shared) survived the delete of Event(id=shared).
    assert ("ownedBy", "shared", "b", "Event") in edges
    # `uses` created an access-normalized key; IMPL delete is not allowlisted;
    # the explicit access delete removes it.
    assert all(rel != "access" for rel, _s, _t, _l in edges)
    assert all(e.get("src") != "uv" for e in state.edges.values())
    # URL revision refreshed the alias index.
    snap = snapshot_from_state(state)
    assert snap["alias_targets"]["https://ex/new"] == {("Subject", "uv")}
    assert "https://ex/old" not in snap["alias_targets"]


def test_forged_tests_pin_falls_back_for_diagnostics_only():
    events = [
        _pt("src"),
        _pt("tgt"),
        {"type": "DirectEdgeCreated", "src": "src", "tgt": "tgt",
         "source_label": "Object", "target_label": "Point",
         "edge_type": "tests"},
    ]
    state = fold_events(events)
    # Snapshot must not materialize the forged pinned edge.
    assert all(e["rel"] != "tests" for e in state.edges.values())
    [op] = [o for o in state.direct_edge_ops if o.kind == "create"]
    assert op.payload["is_tests"] is True
    assert op.payload["pinned_fallback"] is True
    assert op.payload["src_lookup"].label == "Point"


def test_independent_event_permutations_produce_same_edge_set():
    node_events = [
        {"type": "SubjectAdded", "id": f"s{i}", "name": f"S{i}",
         "subjectKind": "naturalPerson"}
        for i in range(4)
    ]
    edges = [
        {"type": "DirectEdgeCreated", "src": f"s{i}", "tgt": f"s{i + 1}",
         "source_label": "Subject", "target_label": "Subject",
         "edge_type": "ownedBy", "idx": i}
        for i in range(3)
    ]
    expected = {
        (e["rel"], e["src"], e["tgt"], e["src_label"], e["tgt_label"], e["idx"])
        for e in fold_events(node_events + edges).edges.values()
    }
    # Independent node creations + edge creations may interleave freely as
    # long as edges follow their endpoints; folding is order-independent.
    for perm in itertools.islice(itertools.permutations(node_events), 0, 24):
        seq = list(perm) + edges
        got = {
            (e["rel"], e["src"], e["tgt"], e["src_label"], e["tgt_label"], e["idx"])
            for e in fold_events(seq).edges.values()
        }
        assert got == expected


def test_snapshot_and_consistency_reference_share_one_fold(tmp_path):
    from tortoise.consistency import _fold_journal_direct_edges
    from tortoise.sdk import TortoiseSDK

    log = tmp_path / "events.jsonl"
    events = [
        _pt("p1"), _pt("p2"),
        {"type": "DirectEdgeCreated", "src": "p1", "tgt": "p2",
         "source_label": "Point", "target_label": "Point",
         "edge_type": "IMPL", "weight": 0.5},
        {"type": "DirectEdgeDeleted", "src": "p1", "tgt": "p2",
         "source_label": "Point", "target_label": "Point",
         "edge_type": "IMPL"},
    ]
    log.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
    sdk = TortoiseSDK(db_path=str(tmp_path / "j.db"), namespace="test_journal_fold",
                      event_log_path=str(log))
    try:
        # Truth snapshot and the consistency reference fold read the same kernel.
        snap = sdk._journal_truth_snapshot()
        ref = _fold_journal_direct_edges(
            [json.loads(line) for line in log.read_text().splitlines() if line])
        assert snap["edges"] == list(ref.edges.values())
        assert snap["id_targets"] == ref.by_id
        assert snap["alias_targets"] == ref.by_alias
    finally:
        sdk.close()


def test_invalid_mutation_label_matches_id_wide_delete_and_state_refusal():
    events = [
        _pt("p"), _pt("b"),
        {"type": "EntityMutated", "op": "delete", "label": "Bogus", "id": "p"},
        {"type": "ObjectRegistered", "id": "p", "name": "O", "objectKind": "core:goal"},
        {"type": "DirectEdgeCreated", "src": "p", "tgt": "b",
         "edge_type": "ownedBy"},
    ]
    state = fold_events(events)
    assert state.alias_owners[(4, "src")] == ("id", "Object", "p")
    edges = {(e["rel"], e["src_label"], e["tgt"]) for e in state.edges.values()}
    assert ("ownedBy", "Object", "b") in edges

    # Invalid labels are refused; an unlabeled state op resolves primary ids
    # only (never a Subject URL alias).
    st = fold_events([
        _pt("p"),
        {"type": "EntityMutated", "op": "revise", "label": "Bogus",
         "id": "p", "state": {"content": "changed"}},
        {"type": "EntityMutated", "op": "revise", "id": "p",
         "state": {"name": "renamed"}},
    ])
    assert st.typed_nodes[("Point", "p")]["content"] == "p"
    assert st.typed_nodes[("Point", "p")]["name"] == "renamed"


def test_dead_window_edge_does_not_attach_to_later_incarnation():
    events = [
        _pt("p"), _pt("b"),
        {"type": "EntityMutated", "op": "delete", "label": "Point", "id": "p"},
        {"type": "DirectEdgeCreated", "src": "p", "tgt": "b",
         "source_label": "Point", "target_label": "Point",
         "edge_type": "ownedBy"},
        _pt("p"),
        {"type": "DirectEdgeCreated", "src": "p", "tgt": "b",
         "source_label": "Point", "target_label": "Point",
         "edge_type": "aboutAction"},
    ]
    state = fold_events(events)
    assert state.incarnation_of("Point", "p") == ("Point", "p", 4)
    edges = {(e["rel"], e["src"], e["tgt"]) for e in state.edges.values()}
    assert ("aboutAction", "p", "b") in edges
    assert ("ownedBy", "p", "b") not in edges
    assert all(op.kind != "create" or op.payload["rel"] != "ownedBy"
               for op in state.direct_edge_ops)


def test_promotion_is_not_a_recreate_boundary():
    events = [
        _pt("a"), _pt("b"), _pt("c"),
        {"type": "DirectEdgeCreated", "src": "a", "tgt": "b",
         "source_label": "Point", "target_label": "Point",
         "edge_type": "IMPL"},
        {"type": "PointSuperseded", "id": "a", "new_id": "c"},
        {"type": "DirectEdgeRepoint", "src": "c", "tgt": "b",
         "source_label": "Point", "target_label": "Point",
         "edge_type": "IMPL"},
        {"type": "PointPromoted",
         "point": {"id": "a", "content": "a", "pointKind": "statement",
                   "status": "live"}},
    ]
    state = fold_events(events)
    assert state.point_succ == {"a": "c"}
    assert state.typed_nodes[("Point", "a")].get("status") == "superseded"
    edges = {(e["rel"], e["src"], e["tgt"]) for e in state.edges.values()}
    assert ("IMPL", "c", "b") in edges
    assert ("IMPL", "a", "b") not in edges


def test_document_entity_mutation_label_is_not_legacy_for_state_ops():
    state = fold_events([
        _pt("p"),
        {"type": "EntityMutated", "op": "revise", "label": "Document",
         "id": "p", "state": {"content": "new"}},
    ])
    assert state.typed_nodes[("Point", "p")]["content"] == "p"


def test_tests_snapshot_edges_require_valid_shape_and_pins():
    bad_shape = fold_events([
        _pt("a"), _pt("b"),
        {"type": "DirectEdgeCreated", "src": "a", "tgt": "b",
         "source_label": "Point", "target_label": "Point",
         "edge_type": "tests"},
    ])
    assert all(e["rel"] != "tests" for e in bad_shape.edges.values())
    # A forged pin is not materialized in the snapshot (projection records
    # diagnostics then omits it too).
    forged = fold_events([
        {"type": "ObjectRegistered", "id": "o", "name": "O",
         "objectKind": "core:WorkItem"},
        _pt("t"),
        {"type": "DirectEdgeCreated", "src": "o", "tgt": "t",
         "source_label": "Bogus", "target_label": "Point",
         "edge_type": "tests"},
    ])
    assert all(e["rel"] != "tests" for e in forged.edges.values())
    # Valid tests shape is kept.
    good = fold_events([
        {"type": "ObjectRegistered", "id": "o", "name": "O",
         "objectKind": "core:WorkItem"},
        _pt("t"),
        {"type": "DirectEdgeCreated", "src": "o", "tgt": "t",
         "source_label": "Object", "target_label": "Point",
         "edge_type": "tests"},
    ])
    assert any(e["rel"] == "tests" for e in good.edges.values())


def test_operator_promoted_restores_live_status_unlike_point_promoted():
    state = fold_events([
        {"type": "PointAdded", "point": {
            "id": "o", "content": "o", "pointKind": "statement",
            "status": "draft", "is_operator": True, "op_type": "IMPL"}},
        _pt("s"),
        {"type": "PointSuperseded", "id": "o", "new_id": "s"},
        {"type": "OperatorPromoted", "point": {
            "id": "o", "content": "o", "pointKind": "statement",
            "status": "live", "is_operator": True, "op_type": "IMPL"}},
    ])
    assert state.typed_nodes[("Point", "o")]["status"] == "live"


def test_mitigation_edges_match_graph_identity_strength_and_multi_input():
    def op(i):
        return {"type": "PointAdded", "point": {
            "id": i, "content": i, "pointKind": "statement",
            "status": "live"}}
    base = {
        "type": "OperatorAdded", "point": {
            "id": "m", "content": "mit", "pointKind": "statement",
            "status": "live", "mitigation_strength": 0.5,
            "operator": {"op_type": "IMPL", "inputs": ["op1", "op2"]},
        },
    }
    miss = fold_events([op("op1"), op("op2"), base])
    assert not any(e["rel"] == "mitigated_by" for e in miss.edges.values())
    good_pt = {**base["point"], "is_operator": False}
    good = fold_events([op("op1"), op("op2"),
                        {"type": "OperatorAdded", "point": good_pt}])
    mit_edges = {(e["src"], e["tgt"]) for e in good.edges.values()
                 if e["rel"] == "mitigated_by"}
    assert mit_edges == {("op1", "m"), ("op2", "m")}
    bad_strength = fold_events([op("op1"), {
        "type": "OperatorAdded", "point": {
            **good_pt, "mitigation_strength": 5.0}}])
    assert not any(e["rel"] == "mitigated_by"
                   for e in bad_strength.edges.values())


def test_evidence_fold_does_not_reset_supersede_or_incarnation_boundary():
    events = [
        _pt("a"), _pt("b"), _pt("c"),
        {"type": "DirectEdgeCreated", "src": "a", "tgt": "b",
         "source_label": "Point", "target_label": "Point",
         "edge_type": "IMPL", "weight": 0.9},
        {"type": "PointSuperseded", "id": "a", "new_id": "c"},
        {"type": "DirectEdgeRepoint", "src": "c", "tgt": "b",
         "source_label": "Point", "target_label": "Point",
         "edge_type": "IMPL"},
        {"type": "PointAdded", "point": {
            "id": "a", "content": "a", "pointKind": "statement",
            "status": "superseded", "evidence_fold": True}},
    ]
    state = fold_events(events)
    assert state.point_succ == {"a": "c"}
    assert state.typed_nodes[("Point", "a")]["status"] == "superseded"
    edges = {(e["rel"], e["src"], e["tgt"]) for e in state.edges.values()}
    assert ("IMPL", "c", "b") in edges
    assert ("IMPL", "a", "b") not in edges


def test_structural_repoint_snapshot_carries_batch_id_attr():
    state = fold_events([
        _pt("a"), _pt("b"), _pt("c"),
        {"type": "DirectEdgeCreated", "src": "a", "tgt": "b",
         "source_label": "Point", "target_label": "Point",
         "edge_type": "aboutAction", "batch_id": "B1"},
        {"type": "PointSuperseded", "id": "a", "new_id": "c"},
        {"type": "DirectEdgeRepoint", "src": "a", "tgt": "b",
         "target_label": "Point", "edge_type": "aboutAction",
         "batch_id": "B2"},
    ])
    edge = next(e for e in state.edges.values()
                if e["rel"] == "aboutAction" and e["src"] == "c")
    assert edge.get("batch_id") == "B2"


def test_non_point_reregistration_does_not_advance_incarnation_birth():
    events = [
        {"type": "SubjectAdded", "id": "s", "name": "S",
         "subjectKind": "naturalPerson"},
        {"type": "SubjectAdded", "id": "b", "name": "B",
         "subjectKind": "naturalPerson"},
        {"type": "EntityMutated", "op": "delete", "label": "Subject", "id": "s"},
        {"type": "SubjectAdded", "id": "s", "name": "S2",
         "subjectKind": "naturalPerson"},
        {"type": "DirectEdgeCreated", "src": "s", "tgt": "b",
         "source_label": "Subject", "target_label": "Subject",
         "edge_type": "ownedBy"},
        {"type": "SubjectAdded", "id": "s", "name": "S3",
         "subjectKind": "naturalPerson"},
    ]
    state = fold_events(events)
    assert state.typed_nodes[("Subject", "s")]["name"] == "S2"
    assert any(e["rel"] == "ownedBy" for e in state.edges.values())


def test_reregistration_omitting_url_preserves_live_alias():
    state = fold_events([
        {"type": "SubjectAdded", "id": "s", "url": "https://e/s",
         "name": "S", "subjectKind": "naturalPerson"},
        {"type": "SubjectAdded", "id": "b", "name": "B",
         "subjectKind": "naturalPerson"},
        {"type": "SubjectAdded", "id": "s", "name": "S2",
         "subjectKind": "naturalPerson"},
        {"type": "DirectEdgeCreated", "src": "https://e/s", "tgt": "b",
         "source_label": "Subject", "target_label": "Subject",
         "edge_type": "ownedBy"},
    ])
    assert state.typed_nodes[("Subject", "s")]["url"] == "https://e/s"
    assert any(e["rel"] == "ownedBy" for e in state.edges.values())


def test_structural_repoint_snapshot_matches_mint_and_document_guards():
    base = [
        _pt("a"), _pt("c"),
        {"type": "PointSuperseded", "id": "a", "new_id": "c"},
    ]
    stub = fold_events([
        *base,
        {"type": "DirectEdgeRepoint", "src": "a", "tgt": "GhostSubject",
         "target_label": "Subject", "edge_type": "aboutSubject"},
    ])
    assert any(
        e["rel"] == "aboutSubject" and e["src"] == "c"
        and e["tgt"] == "GhostSubject" and e["tgt_label"] == "Subject"
        for e in stub.edges.values()
    )
    prov = fold_events([
        *base,
        {"type": "SourceCreated", "id": "prov", "url": "https://e/prov",
         "title": "P"},
        {"type": "DirectEdgeRepoint", "src": "a", "tgt": "https://e/prov",
         "target_label": "Source", "edge_type": "aboutDocument"},
    ])
    assert all(e["rel"] != "aboutDocument" for e in prov.edges.values())


def test_jsonl_owned_by_path_and_mechanism_resolve_event_id_tokens(tmp_path):
    from tortoise.sdk import TortoiseSDK

    log = tmp_path / "events.jsonl"
    events = [
        {"type": "EventRecorded", "event": {
            "id": "e1", "eventId": "shared", "eventKind": "decision",
            "summary": "A"}},
        {"type": "SubjectAdded", "id": "b", "name": "B",
         "subjectKind": "naturalPerson"},
        {"type": "DirectEdgeCreated", "src": "e1", "tgt": "b",
         "source_label": "Event", "target_label": "Subject",
         "edge_type": "ownedBy"},
    ]
    log.write_text("\n".join(json.dumps(e) for e in events) + "\n",
                   encoding="utf-8")
    sdk = TortoiseSDK(db_path=str(tmp_path / "e.db"), namespace="test_jf_ev",
                      event_log_path=str(log))
    try:
        assert sdk._owned_by_path_jsonl(["e1"], {"b"}, max_hops=2, force=True)
        assert sdk._owned_by_path_jsonl(["shared"], {"b"}, max_hops=2, force=True)
    finally:
        sdk.close()


def test_event_reregistration_same_id_omitted_event_id_merges():
    events = [
        {"type": "EventRecorded", "event": {
            "id": "e1", "eventId": "shared", "eventKind": "decision",
            "summary": "A"}},
        {"type": "DirectEdgeCreated", "src": "e1", "tgt": "b",
         "source_label": "Event", "target_label": "Point",
         "edge_type": "ownedBy"},
        _pt("b"),
        {"type": "EventRecorded", "event": {
            "id": "e1", "eventKind": "decision", "summary": "B"}},
    ]
    state = fold_events(events)
    event_keys = [k for k in state.typed_nodes if k[0] == "Event"]
    assert len(event_keys) == 1
    assert state.typed_nodes[event_keys[0]]["summary"] == "B"
    assert any(e["rel"] == "ownedBy" for e in state.edges.values())


def test_document_created_snake_document_kind_keeps_about_document_edge():
    state = fold_events([
        _pt("a"), _pt("c"),
        {"type": "DocumentCreated", "id": "doc1", "url": "https://doc",
         "title": "D", "document_kind": "report"},
        {"type": "PointSuperseded", "id": "a", "new_id": "c"},
        {"type": "DirectEdgeRepoint", "src": "a", "tgt": "doc1",
         "target_label": "Source", "edge_type": "aboutDocument"},
    ])
    assert any(
        e["rel"] == "aboutDocument" and e["src"] == "c"
        and e["tgt"] == "doc1" and e["tgt_label"] == "Source"
        for e in state.edges.values()
    )


def test_structural_mint_respects_ambiguity_and_unwritable_targets():
    base = [_pt("a"), _pt("c"),
            {"type": "PointSuperseded", "id": "a", "new_id": "c"}]
    ambiguous = fold_events([
        {"type": "SubjectAdded", "id": "s1", "name": "Same",
         "subjectKind": "naturalPerson"},
        {"type": "SubjectAdded", "id": "s2", "name": "Same",
         "subjectKind": "naturalPerson"},
        *base,
        {"type": "DirectEdgeRepoint", "src": "a", "tgt": "Same",
         "target_label": "Subject", "edge_type": "aboutSubject"},
    ])
    assert all(e["rel"] != "aboutSubject" for e in ambiguous.edges.values())
    blank = fold_events([
        *base,
        {"type": "DirectEdgeRepoint", "src": "a", "tgt": "   ",
         "target_label": "Source", "edge_type": "extractedFrom"},
    ])
    assert all(e["rel"] != "extractedFrom" for e in blank.edges.values())
    canonical = fold_events([
        {"type": "SourceCreated", "id": "src_1",
         "url": "https://example.com/a/b", "title": "S"},
        *base,
        {"type": "DirectEdgeRepoint", "src": "a",
         "tgt": "https://example.com/a/b/", "target_label": "Source",
         "edge_type": "extractedFrom"},
    ])
    assert any(e["rel"] == "extractedFrom" and e["tgt"] == "src_1"
               for e in canonical.edges.values())


def test_event_omitted_event_id_preserves_alias_and_storage_key():
    state = fold_events([
        {"type": "EventRecorded", "event": {
            "id": "e1", "eventId": "shared", "eventKind": "decision",
            "summary": "A"}},
        {"type": "EventRecorded", "event": {
            "id": "e1", "eventKind": "decision", "summary": "B"}},
        _pt("b"),
        {"type": "DirectEdgeCreated", "src": "shared", "tgt": "b",
         "source_label": "Event", "target_label": "Point",
         "edge_type": "ownedBy"},
    ])
    assert len([k for k in state.typed_nodes if k[0] == "Event"]) == 1
    assert ("Event", "shared") in state.typed_nodes
    assert any(e["rel"] == "ownedBy" for e in state.edges.values())


def test_event_hard_delete_tombstone_suppresses_pre_delete_edge_after_recreate():
    state = fold_events([
        _pt("b"),
        {"type": "EventRecorded", "event": {
            "id": "e1", "eventId": "shared", "eventKind": "decision",
            "summary": "A"}},
        {"type": "DirectEdgeCreated", "src": "e1", "tgt": "b",
         "source_label": "Event", "target_label": "Point",
         "edge_type": "ownedBy"},
        {"type": "EntityMutated", "op": "delete", "label": "Event",
         "id": "e1"},
        {"type": "EventRecorded", "event": {
            "id": "e1", "eventId": "newkey", "eventKind": "decision",
            "summary": "B"}},
        {"type": "DirectEdgeRepoint", "src": "e1", "tgt": "b",
         "source_label": "Event", "target_label": "Point",
         "edge_type": "IMPL"},
    ])
    edges = {(e["rel"], e["src"], e["tgt"]) for e in state.edges.values()}
    assert all(rel != "ownedBy" for rel, _s, _t in edges)
    assert ("IMPL", "newkey", "b") in edges
    assert all(not (op.kind == "create" and op.payload["rel"] == "ownedBy")
               for op in state.direct_edge_ops)


def test_noop_alias_delete_does_not_tombstone_surviving_entity_edges():
    state = fold_events([
        _pt("b"),
        {"type": "SourceCreated", "id": "src_1", "url": "https://doc",
         "title": "D", "documentKind": "report"},
        {"type": "DirectEdgeCreated", "src": "https://doc", "tgt": "b",
         "source_label": "Source", "target_label": "Point",
         "edge_type": "related"},
        {"type": "EntityMutated", "op": "delete", "label": "Source",
         "id": "https://doc"},
    ])
    assert ("Source", "src_1") in state.typed_nodes
    assert any(e["rel"] == "related" for e in state.edges.values())


def test_event_delete_by_alias_token_does_not_suppress_survivor_edge():
    state = fold_events([
        _pt("b"),
        {"type": "EventRecorded", "event": {
            "id": "e1", "eventId": "shared", "eventKind": "decision",
            "summary": "A"}},
        {"type": "DirectEdgeCreated", "src": "shared", "tgt": "b",
         "source_label": "Event", "target_label": "Point",
         "edge_type": "ownedBy"},
        {"type": "EventRecorded", "event": {
            "id": "shared", "eventId": "second", "eventKind": "decision",
            "summary": "B"}},
        {"type": "EntityMutated", "op": "delete", "label": "Event",
         "id": "shared"},
    ])
    assert ("Event", "shared") in state.typed_nodes
    assert ("Event", "second") not in state.typed_nodes
    assert any(e["rel"] == "ownedBy" for e in state.edges.values())


def test_live_point_reregistration_does_not_advance_birth_window():
    state = fold_events([
        _pt("p"), _pt("b"),
        {"type": "EntityMutated", "op": "delete", "label": "Point", "id": "p"},
        _pt("p"),
        {"type": "DirectEdgeCreated", "src": "p", "tgt": "b",
         "source_label": "Point", "target_label": "Point",
         "edge_type": "IMPL"},
        _pt("p"),
    ])
    assert state.birth_seq[("Point", "p")] == 3
    assert any(e["rel"] == "IMPL" for e in state.edges.values())


def test_event_delete_by_event_id_alias_tombstones_canonical_id():
    state = fold_events([
        _pt("b"),
        {"type": "EventRecorded", "event": {
            "id": "e1", "eventId": "shared", "eventKind": "decision",
            "summary": "A"}},
        {"type": "DirectEdgeCreated", "src": "e1", "tgt": "b",
         "source_label": "Event", "target_label": "Point",
         "edge_type": "ownedBy"},
        {"type": "EntityMutated", "op": "delete", "label": "Event",
         "id": "shared"},
        {"type": "EventRecorded", "event": {
            "id": "e1", "eventId": "newkey", "eventKind": "decision",
            "summary": "B"}},
    ])
    assert all(e["rel"] != "ownedBy" for e in state.edges.values())
    assert all(not (op.kind == "create" and op.payload["rel"] == "ownedBy")
               for op in state.direct_edge_ops)


def test_event_dead_window_survives_storage_key_change():
    state = fold_events([
        _pt("b"),
        {"type": "EventRecorded", "event": {
            "id": "e1", "eventId": "shared", "eventKind": "decision",
            "summary": "A"}},
        {"type": "EntityMutated", "op": "delete", "label": "Event",
         "id": "e1"},
        {"type": "DirectEdgeCreated", "src": "e1", "tgt": "b",
         "source_label": "Event", "target_label": "Point",
         "edge_type": "ownedBy"},
        {"type": "EventRecorded", "event": {
            "id": "e1", "eventId": "newkey", "eventKind": "decision",
            "summary": "B"}},
    ])
    assert all(e["rel"] != "ownedBy" for e in state.edges.values())
    assert all(not (op.kind == "create" and op.payload["rel"] == "ownedBy")
               for op in state.direct_edge_ops)


def test_subject_state_op_by_url_alias_is_not_applied():
    state = fold_events([
        {"type": "SubjectAdded", "id": "s1", "url": "https://ex/u",
         "name": "Old", "subjectKind": "naturalPerson"},
        {"type": "EntityMutated", "op": "revise", "label": "Subject",
         "id": "https://ex/u", "state": {"name": "New"}},
        {"type": "EntityMutated", "op": "revise",
         "id": "https://ex/u", "state": {"name": "New2"}},
    ])
    assert state.typed_nodes[("Subject", "s1")]["name"] == "Old"
    # Event/Source secondary identity still resolves for state ops.
    ev = fold_events([
        {"type": "EventRecorded", "event": {
            "id": "e1", "eventId": "shared", "eventKind": "decision",
            "summary": "A"}},
        {"type": "EntityMutated", "op": "revise", "label": "Event",
         "id": "shared", "state": {"summary": "B"}},
    ])
    assert ev.typed_nodes[("Event", "shared")]["summary"] == "B"


def test_repoint_pre_delete_does_not_attach_to_event_reincarnation():
    direct = fold_events([
        _pt("b"),
        {"type": "EventRecorded", "event": {
            "id": "e1", "eventId": "shared", "eventKind": "decision",
            "summary": "A"}},
        {"type": "DirectEdgeRepoint", "src": "e1", "tgt": "b",
         "source_label": "Event", "target_label": "Point",
         "edge_type": "IMPL"},
        {"type": "EntityMutated", "op": "delete", "label": "Event",
         "id": "e1"},
        {"type": "EventRecorded", "event": {
            "id": "e1", "eventId": "newkey", "eventKind": "decision",
            "summary": "B"}},
    ])
    assert all(e["src"] != "newkey" for e in direct.edges.values())
    structural = fold_events([
        _pt("a"), _pt("c"),
        {"type": "EventRecorded", "event": {
            "id": "e1", "eventId": "shared", "eventKind": "decision",
            "summary": "A"}},
        {"type": "PointSuperseded", "id": "a", "new_id": "c"},
        {"type": "DirectEdgeRepoint", "src": "a", "tgt": "e1",
         "target_label": "Event", "edge_type": "aboutAction"},
        {"type": "EntityMutated", "op": "delete", "label": "Event",
         "id": "e1"},
        {"type": "EventRecorded", "event": {
            "id": "e1", "eventId": "newkey", "eventKind": "decision",
            "summary": "B"}},
    ])
    assert all(e["rel"] != "aboutAction" for e in structural.edges.values())


def test_unpinned_ambiguous_id_state_op_refreshes_live_alias():
    state = fold_events([
        {"type": "ObjectRegistered", "id": "amb_u", "name": "Obj U",
         "objectKind": "core:goal"},
        {"type": "SubjectAdded", "id": "amb_u", "url": "https://old",
         "name": "Subj U", "subjectKind": "naturalPerson"},
        {"type": "SubjectAdded", "id": "amb_t", "name": "Subj T",
         "subjectKind": "naturalPerson"},
        {"type": "EntityMutated", "op": "revise", "id": "amb_u",
         "state": {"url": "https://new"}},
        {"type": "DirectEdgeCreated", "src": "https://new", "tgt": "amb_t",
         "source_label": "Subject", "target_label": "Subject",
         "edge_type": "ownedBy"},
    ])
    assert state.typed_nodes[("Subject", "amb_u")]["url"] == "https://new"
    assert any(e["rel"] == "ownedBy" for e in state.edges.values())


def test_cross_label_dead_window_raw_edge_does_not_attach_to_new_label():
    state = fold_events([
        _pt("b"),
        {"type": "ObjectRegistered", "id": "q", "name": "Obj Q",
         "objectKind": "core:goal"},
        {"type": "EntityMutated", "op": "delete", "label": "Object",
         "id": "q"},
        {"type": "DirectEdgeCreated", "src": "q", "tgt": "b",
         "edge_type": "ownedBy"},
        _pt("q"),
    ])
    assert all(e["rel"] != "ownedBy" for e in state.edges.values())
    assert all(not (op.kind == "create" and op.payload["rel"] == "ownedBy")
               for op in state.direct_edge_ops)


def test_structural_repoint_target_deleted_later_leaves_no_phantom_edge():
    state = fold_events([
        _pt("a"), _pt("c"),
        {"type": "SourceCreated", "id": "s1", "url": "https://x",
         "documentKind": "report"},
        {"type": "PointSuperseded", "id": "a", "new_id": "c"},
        {"type": "DirectEdgeRepoint", "src": "a", "tgt": "s1",
         "target_label": "Source", "edge_type": "extractedFrom"},
        {"type": "EntityMutated", "op": "delete", "label": "Source",
         "id": "s1"},
    ])
    assert all(e["rel"] != "extractedFrom" for e in state.edges.values())
    assert all(not (op.kind == "repoint_structural"
                    and op.payload.get("create_allowed"))
               for op in state.direct_edge_ops)


def test_suppressed_structural_repoint_mints_no_phantom_node(tmp_path):
    from tortoise.sdk import TortoiseSDK

    log_dir = tmp_path / "ev"
    log_dir.mkdir()
    log = log_dir / "events.jsonl"
    events = [
        _pt("a"), _pt("c"),
        {"type": "SourceCreated", "id": "s1", "url": "https://x",
         "documentKind": "report"},
        {"type": "PointSuperseded", "id": "a", "new_id": "c"},
        {"type": "DirectEdgeRepoint", "src": "a", "tgt": "s1",
         "target_label": "Source", "edge_type": "extractedFrom"},
        {"type": "EntityMutated", "op": "delete", "label": "Source",
         "id": "s1"},
        {"type": "SubjectAdded", "id": "sub1", "name": "Sub",
         "subjectKind": "naturalPerson"},
        {"type": "DirectEdgeRepoint", "src": "a", "tgt": "sub1",
         "target_label": "Subject", "edge_type": "aboutSubject"},
        {"type": "EntityMutated", "op": "delete", "label": "Subject",
         "id": "sub1"},
    ]
    log.write_text("\n".join(json.dumps(e) for e in events) + "\n",
                   encoding="utf-8")
    sdk = TortoiseSDK(db_path=str(tmp_path / "p.db"), namespace="test_jf_mint",
                      event_log_path=str(log))
    try:
        sdk._get_proj().rebuild_all(str(log_dir), confirm_destructive=True)
        g = sdk._get_proj().g
        assert g.ro_query("MATCH (s:Source) RETURN count(s)").result_set[0][0] == 0
        assert g.ro_query("MATCH (s:Subject) RETURN count(s)").result_set[0][0] == 0
    finally:
        sdk.close()


def test_structural_repoint_name_target_deleted_later_mints_nothing():
    state = fold_events([
        _pt("a"), _pt("c"),
        {"type": "SubjectAdded", "id": "sub1", "name": "Sub",
         "subjectKind": "naturalPerson"},
        {"type": "PointSuperseded", "id": "a", "new_id": "c"},
        {"type": "DirectEdgeRepoint", "src": "a", "tgt": "Sub",
         "target_label": "Subject", "edge_type": "aboutSubject"},
        {"type": "EntityMutated", "op": "delete", "label": "Subject",
         "id": "sub1"},
    ])
    assert all(e["rel"] != "aboutSubject" for e in state.edges.values())
    assert all(not (op.kind == "repoint_structural"
                    and op.payload.get("create_allowed"))
               for op in state.direct_edge_ops)


def test_fold_events_applies_dedupe_recorded_and_rejected_review_props():
    state = fold_events([
        _pt("p1", dedup_target_id="manual"),
        _pt("p2", dedup_target_id="dup-1"),
        {
            "type": "DedupeRecorded",
            "id": "p1",
            "point": {"id": "p1", "dedup_target_id": None},
        },
        {
            "type": "DedupeRejected",
            "id": "p2",
            "point": {"id": "p2", "dedup_reviewed": "reject", "dedup_target_id": None, "reviewed": True},
        },
    ])
    p1 = state.typed_nodes[("Point", "p1")]
    assert "dedup_target_id" not in p1
    p2 = state.typed_nodes[("Point", "p2")]
    assert p2["dedup_reviewed"] == "reject"
    assert p2["reviewed"] is True
    assert "dedup_target_id" not in p2
