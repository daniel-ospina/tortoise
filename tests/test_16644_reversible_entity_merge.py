"""Coarse-grained end-to-end regression suite for #16644:

Provenance-tagged reversible entity merge (unmerge) across ``:Object`` and
``:Subject`` over embedded FalkorDB:

1. Captures compact, deterministic merge provenance receipts on merge
   (``added_aliases``, ``added_external_ids``, ``repointed_edges``,
   ``prior_merged_status``) persisted on the entities and in the
   ``EntityMerged`` journal event, surviving ``rebuild_all``.
2. Reverses merges cleanly via ``reverse_entity_merge`` /
   ``sdk._reverse_entity_merge`` (by ``merged_id`` or ``merge_id``), restoring
   ``merged_id`` to ``live``, removing ONLY merge-contributed aliases,
   ``externalIds``, and repointed edges from ``survivor_id`` while preserving
   pre-merge and independently acquired post-merge survivor state, recording a
   symmetric ``rejected_pair`` so ``review_link_candidates`` does not
   re-propose the undone pair, emitting ``EntityMergeReversed``, and preserving
   the exact unmerged state across ``rebuild_all``.
3. Fails closed with clear ``ValueError`` refusals on missing provenance,
   unknown ``merge_id``, duplicate reversal, and clears supersession / merge
   pointers on reversal.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from tortoise.entity_resolver import (
    get_merge_receipt,
    normalize_entity_name,
    reverse_entity_merge,
)
from tortoise.sdk import TortoiseSDK


@pytest.fixture
def sdk(tmp_path):
    events_dir = tmp_path / "events"
    events_dir.mkdir()
    db = tmp_path / "er_16644.db"
    log = events_dir / "events.jsonl"
    inst = TortoiseSDK(db_path=str(db), event_log_path=str(log))
    try:
        yield inst
    finally:
        inst.close()


def _journal_events(sdk: TortoiseSDK) -> list[dict]:
    path = Path(sdk._event_log_path)
    if not path.exists():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _incident_edges(graph, label: str, entity_id: str) -> set[tuple[str, str, str]]:
    """Return addressable ``(direction, rel_type, peer_id)`` tuples excluding kind edges."""
    out_rows = graph.ro_query(
        f"MATCH (n:{label} {{id:$id}})-[r]->(p) "
        "WHERE NOT type(r) IN ['HAS_KIND', 'HAS_GENRE'] "
        "RETURN type(r), coalesce(p.id, p.eventId, p.url)",
        params={"id": entity_id},
    ).result_set
    in_rows = graph.ro_query(
        f"MATCH (p)-[r]->(n:{label} {{id:$id}}) "
        "WHERE NOT type(r) IN ['HAS_KIND', 'HAS_GENRE'] "
        "RETURN type(r), coalesce(p.id, p.eventId, p.url)",
        params={"id": entity_id},
    ).result_set
    edges: set[tuple[str, str, str]] = set()
    for rel_type, peer_id in out_rows:
        if peer_id:
            edges.add(("out", str(rel_type), str(peer_id)))
    for rel_type, peer_id in in_rows:
        if peer_id:
            edges.add(("in", str(rel_type), str(peer_id)))
    return edges


@pytest.mark.parametrize(
    ("entity_type", "label", "kind_prop", "kind_val", "about_rel", "reverse_by"),
    [
        ("object", "Object", "objectKind", "core:goal", "aboutObject", "merged_id"),
        ("subject", "Subject", "subjectKind", "naturalPerson", "aboutSubject", "merge_id"),
    ],
)
def test_reversible_entity_merge_end_to_end_object_and_subject_with_rebuild(
    sdk, entity_type, label, kind_prop, kind_val, about_rel, reverse_by,
):
    """Merge B into A -> verify union & provenance -> survive rebuild_all ->
    add independent survivor data -> reverse merge -> verify exact restoration,
    no re-proposal, duplicate refusal, and rebuild_all parity.
    """
    proj = sdk._get_proj()
    g = proj.g
    events_dir = str(Path(sdk._event_log_path).parent)

    # Create survivor A and candidate B with similar names, distinct aliases,
    # distinct externalIds, and distinct + shared incident edges.
    a_node = sdk.create_entity(
        entity_type,
        "Acme Platform Core",
        props={
            kind_prop: kind_val,
            "aliases": ["acme primary"],
            "externalIds": [
                {"provider": "hubspot", "id": f"{entity_type}-a-1", "permanence": "permanent"},
            ],
        },
    )["node"]
    a_id = a_node["id"]

    b_node = sdk.create_entity(
        entity_type,
        "Acme Platform Cores",
        props={
            kind_prop: kind_val,
            "aliases": ["beta variant"],
            "externalIds": [
                {"provider": "stripe", "id": f"{entity_type}-b-2", "permanence": "temporary"},
            ],
        },
    )["node"]
    b_id = b_node["id"]

    peer_shared = sdk.create_entity(
        "object",
        "Shared Architecture Spec",
        props={"objectKind": "core:goal"},
    )["node"]["id"]

    # Distinct incoming edges onto A and B (structural about* + property-bearing
    # IMPL edge on B), plus a shared-peer outgoing edge already owned by A AND
    # also held by B (reversal must NOT delete A's copy).
    p_a = sdk.create_entity("point", "Point linked to survivor A")["node"]["id"]
    p_b = sdk.create_entity("point", "Point linked to candidate B")["node"]["id"]
    sdk.link_entities(about_rel, p_a, a_id)
    sdk.link_entities(about_rel, p_b, b_id)
    sdk.link_entities("IMPL", p_b, b_id, confidence=0.85, label="evidence")
    sdk.link_entities("related", a_id, peer_shared)
    sdk.link_entities("related", b_id, peer_shared)

    # Verify the resolver proposes B -> A before merge.
    queue_before = sdk._review_link_candidates("dedup", candidate_type="entity")
    pair_rows = [
        r for r in queue_before
        if {r["candidate_id"], r["existing_id"]} == {a_id, b_id}
    ]
    assert len(pair_rows) == 1
    assert pair_rows[0]["candidate_id"] == b_id
    assert pair_rows[0]["existing_id"] == a_id

    # 1. Merge B into A via approve_merge.
    merge_res = sdk._approve_merge(b_id, action="merge")
    assert merge_res["wired"] is True
    assert merge_res["survived_id"] == a_id
    merge_id = merge_res["merge_id"]
    receipt = merge_res["merge_receipt"]
    assert receipt["merge_id"] == merge_id
    assert receipt["survivor_id"] == a_id
    assert receipt["merged_id"] == b_id
    assert receipt["merged_label"] == label
    assert receipt["prior_merged_status"] == "live"
    assert receipt["reversed"] is False
    assert "beta variant" in receipt["added_aliases"]
    assert normalize_entity_name("Acme Platform Cores") in receipt["added_aliases"]
    assert "acme primary" not in receipt["added_aliases"]
    assert receipt["added_external_ids"] == [
        {"id": f"{entity_type}-b-2", "permanence": "temporary", "provider": "stripe"},
    ]
    assert any(
        e["direction"] == "in"
        and e["rel_type"] == about_rel
        and e["peer_id"] == p_b
        and e["created_on_survivor"] is True
        for e in receipt["repointed_edges"]
    )
    assert any(
        e["direction"] == "in"
        and e["rel_type"] == "IMPL"
        and e["peer_id"] == p_b
        and e["created_on_survivor"] is True
        and e["edge_props"].get("confidence") == pytest.approx(0.85)
        and e["edge_props"].get("label") == "evidence"
        for e in receipt["repointed_edges"]
    )
    assert any(
        e["direction"] == "out"
        and e["rel_type"] == "related"
        and e["peer_id"] == peer_shared
        and e["created_on_survivor"] is False
        for e in receipt["repointed_edges"]
    )

    # Verify merged state on survivor A and merged carrier B.
    a_merged = sdk.get_entity(a_id)
    assert {"acme primary", "beta variant", normalize_entity_name("Acme Platform Cores")} <= set(
        a_merged["aliases"]
    )
    assert a_merged["externalIds"] == [
        {"id": f"{entity_type}-a-1", "permanence": "permanent", "provider": "hubspot"},
        {"id": f"{entity_type}-b-2", "permanence": "temporary", "provider": "stripe"},
    ]
    assert ("in", about_rel, p_a) in _incident_edges(g, label, a_id)
    assert ("in", about_rel, p_b) in _incident_edges(g, label, a_id)
    assert ("out", "related", peer_shared) in _incident_edges(g, label, a_id)
    assert ("in", about_rel, p_b) not in _incident_edges(g, label, b_id)

    b_merged = sdk.get_entity(b_id)
    assert b_merged["resolved_from"] == a_id
    assert b_merged["dedup_reviewed"] == "merge"
    assert get_merge_receipt(g, merged_id=b_id)["merge_id"] == merge_id
    assert get_merge_receipt(g, merge_id=merge_id)["merged_id"] == b_id
    assert any(
        ev.get("type") == "EntityMerged" and ev.get("merge_id") == merge_id
        for ev in _journal_events(sdk)
    )

    # Verify rebuild_all BEFORE reversal preserves the merged state & repointed edges.
    proj.rebuild_all(events_dir, confirm_destructive=True)
    assert ("in", about_rel, p_b) in _incident_edges(g, label, a_id)
    assert ("in", about_rel, p_b) not in _incident_edges(g, label, b_id)
    assert get_merge_receipt(g, merge_id=merge_id)["merge_id"] == merge_id

    # Add independent post-merge attributes & an edge on survivor A; unmerge
    # MUST preserve all of them.
    sdk.update_knowledge(
        a_id,
        aliases=[*sdk.get_entity(a_id)["aliases"], "post merge independent"],
        externalIds=[
            *sdk.get_entity(a_id)["externalIds"],
            {"provider": "linear", "id": f"{entity_type}-post-3"},
        ],
    )
    p_post = sdk.create_entity("point", "Point added to A after merge")["node"]["id"]
    sdk.link_entities(about_rel, p_post, a_id)

    # 2. Reverse the merge (via SDK internal seam on Object, via entity_resolver
    #    by merge_id on Subject).
    if reverse_by == "merged_id":
        rev_res = sdk._reverse_entity_merge(b_id)
    else:
        rev_res = reverse_entity_merge(sdk, merge_id=merge_id)

    assert rev_res["reversed"] is True
    assert rev_res["merge_id"] == merge_id
    assert rev_res["survivor_id"] == a_id
    assert rev_res["merged_id"] == b_id
    assert rev_res["merged_label"] == label
    assert rev_res["restored_status"] == "live"
    assert rev_res["rejected_pair"] == [a_id, b_id]
    assert rev_res["restored_edges"] == len(receipt["repointed_edges"])

    def _assert_unmerged_state() -> None:
        a_now = sdk.get_entity(a_id)
        b_now = sdk.get_entity(b_id)

        # B is live again with resolved_from cleared and original attributes intact.
        assert b_now.get("status") == "live"
        assert b_now.get("resolved_from") is None
        assert b_now.get("dedup_reviewed") == "reject"
        assert a_id in (b_now.get("dedup_rejected_targets") or [])
        assert "beta variant" in (b_now.get("aliases") or [])
        assert b_now.get("externalIds") == [
            {"id": f"{entity_type}-b-2", "permanence": "temporary", "provider": "stripe"},
        ]

        # A keeps pre-merge + post-merge independent data, minus ONLY B's additions.
        a_aliases = set(a_now.get("aliases") or [])
        assert "acme primary" in a_aliases
        assert "post merge independent" in a_aliases
        assert "beta variant" not in a_aliases
        assert normalize_entity_name("Acme Platform Cores") not in a_aliases
        assert a_now.get("externalIds") == [
            {"id": f"{entity_type}-a-1", "permanence": "permanent", "provider": "hubspot"},
            {"id": f"{entity_type}-post-3", "provider": "linear"},
        ]

        # Edges: B regains p_b (with its original confidence prop) and its
        # related edge to peer_shared; A keeps p_a, p_post, and its own
        # related edge to peer_shared, and no longer holds p_b.
        a_edges = _incident_edges(g, label, a_id)
        b_edges = _incident_edges(g, label, b_id)
        assert ("in", about_rel, p_a) in a_edges
        assert ("in", about_rel, p_post) in a_edges
        assert ("out", "related", peer_shared) in a_edges
        assert ("in", about_rel, p_b) not in a_edges
        assert ("in", "IMPL", p_b) not in a_edges

        assert ("in", about_rel, p_b) in b_edges
        assert ("in", "IMPL", p_b) in b_edges
        assert ("out", "related", peer_shared) in b_edges
        pb_impl = g.ro_query(
            f"MATCH (p:Point {{id:$pid}})-[r:IMPL]->(b:{label} {{id:$bid}}) "
            "RETURN r.confidence, r.label",
            params={"pid": p_b, "bid": b_id},
        ).result_set[0]
        assert pb_impl[0] == pytest.approx(0.85)
        assert pb_impl[1] == "evidence"

        # Resolver MUST NOT immediately re-propose the undone pair.
        queue_after = sdk._review_link_candidates("dedup", candidate_type="entity")
        assert not any(
            {r["candidate_id"], r["existing_id"]} == {a_id, b_id}
            for r in queue_after
        )

        # Reversing a second time refuses cleanly without mutating the graph.
        with pytest.raises(ValueError, match="already reversed"):
            sdk._reverse_entity_merge(b_id)
        with pytest.raises(ValueError, match="already reversed"):
            sdk._reverse_entity_merge(merge_id=merge_id)

    _assert_unmerged_state()
    assert any(
        ev.get("type") == "EntityMergeReversed" and ev.get("merge_id") == merge_id
        for ev in _journal_events(sdk)
    )

    # 3. rebuild_all must reproduce the exact unmerged state identically.
    proj.rebuild_all(events_dir, confirm_destructive=True)
    _assert_unmerged_state()


@pytest.mark.parametrize("label", ["Object", "Subject"])
def test_merge_and_reversal_only_patch_the_selected_identity(sdk, label):
    """Shared IDs must stay independent live, in the record and on rebuild."""
    from tortoise.record_projection import replay_plan

    proj = sdk._get_proj()
    ids = ("survivor", "candidate", "dependent", "partner")
    kind = {"objectKind": "core:goal"} if label == "Object" else {"subjectKind": "naturalPerson"}
    for key in ids:
        sdk._create_point("statement", f"Separate fact about {key}", id=key)
        if label == "Object":
            sdk.create_entity("subject", f"Unrelated {key}", _server_id=key,
                              subjectKind="naturalPerson")
        sdk.create_entity(label.lower(), f"Identity {key}", _server_id=key, **kind)
    if label == "Object":
        # The shadow Subject has its own dependent, with the same ID as the Object guard.
        sdk._update_entity("partner", _target_label="Subject", resolved_from="candidate")
    sdk._update_entity("dependent", _target_label=label, resolved_from="candidate")
    sdk._update_entity("candidate", _target_label=label, never_merge_with=["partner"])
    sdk._update_entity("partner", _target_label=label, never_merge_with=["candidate"])

    def snapshot():
        return {
            layer: {key: props for key, *props in proj.g.ro_query(
                f"MATCH (n:{layer}) WHERE n.id IN $ids "
                "RETURN n.id, n.resolved_from, n.never_merge_with, n.aliases, "
                "n.canonical_name, n.dedup_reviewed, n.reviewed, n.merge_receipt, n.merge_history",
                params={"ids": list(ids)},
            ).result_set}
            for layer in ("Point", "Object", "Subject")
        }

    for action in ("merge", "reverse"):
        if label == "Subject" and action == "reverse":
            # A later Object wins a fresh ID lookup but never participated in this merge.
            for key in ids:
                sdk.create_entity("object", f"Later {key}", _server_id=key, objectKind="core:goal")
        before = snapshot()
        start = len(_journal_events(sdk))
        if action == "merge":
            result = sdk._approve_merge("candidate", target_id="survivor")
        else:
            receipt = get_merge_receipt(proj.g, merge_id=result["merge_id"])
            assert receipt and receipt["merged_label"] == label
            reverse_entity_merge(sdk, merged_id="candidate")

        live = snapshot()
        for layer in before.keys() - {label}:
            assert live[layer] == before[layer]
        target = live[label]
        expected = "survivor" if action == "merge" else "candidate"
        assert target["dependent"][0] == expected
        assert target["partner"][:2] == [None, [expected]]
        assert target["candidate"][0] == ("survivor" if action == "merge" else None)
        assert ("identity candidate" in (target["survivor"][2] or [])) == (action == "merge")

        changes = _journal_events(sdk)[start:]
        assert {(event["label"], event["id"]) for event in changes
                if event["type"] == "EntityMutated"} == {(label, key) for key in ids}
        plan = replay_plan(changes, org_id="org", graph_id="graph", position=False)
        assert {(stmt.sql.split()[1], stmt.params[-1]) for stmt in plan
                if stmt.sql.startswith("UPDATE public.")} == {
                    (f"public.{label.lower()}", key) for key in ids}
        proj.rebuild_all(str(Path(sdk._event_log_path).parent), confirm_destructive=True)
        assert snapshot() == live


def test_legacy_reversal_refuses_ambiguous_guard_before_writing(sdk):
    graph = sdk._get_proj().g
    for entity_id in ("survivor", "candidate", "partner"):
        sdk.create_entity("subject", entity_id, _server_id=entity_id, subjectKind="naturalPerson")
    sdk.update_knowledge("candidate", never_merge_with=["partner"])
    sdk.update_knowledge("partner", never_merge_with=["candidate"])
    sdk._approve_merge("candidate", target_id="survivor")
    receipt = get_merge_receipt(graph, merged_id="candidate")
    receipt.pop("survivor_label", None)
    receipt["guard_partner_prior"][0].pop("label", None)
    graph.query(
        "MATCH (n:Subject {id:'candidate'}) SET n.merge_receipt=$receipt",
        params={"receipt": json.dumps(receipt)},
    )
    sdk.create_entity("object", "New partner", _server_id="partner", objectKind="core:goal")
    before = _journal_events(sdk)
    with pytest.raises(ValueError, match="No recorded merge provenance"):
        reverse_entity_merge(sdk, merged_id="candidate")
    assert _journal_events(sdk) == before


def test_reverse_entity_merge_fail_closed_guards_and_symmetric_suppression(sdk):
    """Fail-closed refusals on missing provenance/args, supersession pointer
    cleanup, and symmetric no-repropose after reversing a user-forced merge.
    """
    with pytest.raises(ValueError, match="requires merged_id or merge_id"):
        sdk._reverse_entity_merge()

    with pytest.raises(ValueError, match="No recorded merge provenance receipt"):
        sdk._reverse_entity_merge(merge_id="em_does_not_exist")

    # Never-merged entity refuses cleanly.
    solo = sdk.create_entity(
        "object", "Unmerged Solo Entity", props={"objectKind": "core:goal"}
    )["node"]["id"]
    with pytest.raises(ValueError, match="No recorded merge provenance receipt"):
        sdk._reverse_entity_merge(solo)

    # Forced merge of OLDER entity B into NEWER entity A (reverse age order),
    # plus supersession/mergedInto pointers on B -> reversal clears all pointers,
    # clears survivor's externalIds completely when A had none pre-merge, and
    # suppresses (B, A) symmetrically in review_link_candidates.
    older_b = sdk.create_entity(
        "object",
        "Legacy Service Gateway",
        props={
            "objectKind": "core:goal",
            "externalIds": [{"provider": "github", "id": "org/gw-legacy"}],
        },
    )["node"]["id"]
    newer_a = sdk.create_entity(
        "object",
        "Legacy Service Gateways",
        props={"objectKind": "core:goal"},
    )["node"]["id"]

    sdk._approve_merge(older_b, action="merge", target_id=newer_a)
    assert sdk.get_entity(newer_a).get("externalIds") == [
        {"id": "org/gw-legacy", "provider": "github"},
    ]

    # Simulate legacy supersession/merge pointers on the merged carrier.
    sdk.update_knowledge(
        older_b,
        status="superseded",
        supersededBy="Legacy Service Gateways",
        supersededAt="2026-12-17T00:00:00Z",
        mergedInto=newer_a,
    )

    rev = sdk._reverse_entity_merge(older_b)
    assert rev["reversed"] is True
    assert rev["restored_status"] == "live"

    b_after = sdk.get_entity(older_b)
    assert b_after["status"] == "live"
    assert b_after.get("resolved_from") is None
    assert b_after.get("supersededBy") is None
    assert b_after.get("supersededAt") is None
    assert b_after.get("mergedInto") is None

    # Survivor A had NO externalIds pre-merge -> externalIds must be cleared.
    assert sdk.get_entity(newer_a).get("externalIds") is None

    # Even though older_b is older than newer_a, symmetric rejection prevents
    # review_link_candidates from re-proposing the pair in either order.
    queue = sdk._review_link_candidates("dedup", candidate_type="entity")
    assert not any(
        {r["candidate_id"], r["existing_id"]} == {older_b, newer_a}
        for r in queue
    )
