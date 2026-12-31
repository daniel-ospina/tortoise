"""Exercise local inbox reversals using the production graph writers."""

import json

import pytest

from tortoise.entity_hold import (
    _entity_row,
    persist_entity_holds,
    resolve_entity_hold_keep_separate,
)
from tortoise.memory_consolidation import (
    dismiss_clarify_item,
    list_clarify_queue,
    snooze_clarify_item,
)
from tortoise.probabilistic_supersession import (
    approve_and_lock_in_supersession,
    reject_supersession_challenge,
)
from tortoise.projection_eviction import _graph_query
from tortoise.reconciliation_actions import (
    capture_contest,
    capture_separation,
    contest_receipt,
    restore_contest,
    separation_receipt,
    undo_local,
)
from tortoise.sense_making import SenseMakingNotFoundError


@pytest.fixture
def sdk(sdk_factory):
    store = sdk_factory()
    try:
        yield store
    finally:
        store.close()


@pytest.fixture
def hold(sdk):
    candidate = sdk.create_entity("object", "North", objectKind="core:plan")["node"]["id"]
    item = persist_entity_holds(
        sdk,
        [
            {
                "name": "North Studio",
                "kind": "core:plan",
                "reason": "vetoed",
                "candidates": [{"id": candidate, "name": "North", "kind": "core:plan"}],
            }
        ],
        session_id="test-hold",
    )["items"][0]
    return item["id"], candidate


def _undo(sdk, item_id, verdict, receipt, authorize=lambda _: None, visibility=None):
    return undo_local(
        sdk,
        item_id=item_id,
        verdict=verdict,
        receipt=json.loads(json.dumps(receipt)),
        visibility=visibility,
        authorize=authorize,
    )


@pytest.mark.parametrize(
    ("verdict", "resolve"), [("snooze", snooze_clarify_item), ("dismiss", dismiss_clarify_item)]
)
def test_reopen_once_and_refuse_stale_verdict(sdk, hold, verdict, resolve):
    item_id, _ = hold
    first = resolve(sdk, item_id)
    second = resolve(sdk, item_id)
    assert list_clarify_queue(sdk)["count"] == 0
    with pytest.raises(ValueError):
        _undo(sdk, item_id, verdict, first)
    assert list_clarify_queue(sdk)["count"] == 0
    _undo(sdk, item_id, verdict, second)
    assert list_clarify_queue(sdk)["items"][0]["id"] == item_id
    with pytest.raises(ValueError):
        _undo(sdk, item_id, verdict, second)


def _separate(sdk, item_id):
    before = capture_separation(sdk, item_id, visibility=None)
    result = resolve_entity_hold_keep_separate(sdk, item_id)
    receipt = separation_receipt(sdk, before, result)
    assert "North" not in json.dumps(receipt)
    return result["entity_id"], receipt


def test_keep_separate_reversal_preserves_prior_guards_and_reopens(sdk, hold):
    item_id, candidate = hold
    sdk.update_knowledge(candidate, dedup_reviewed="reject", dedup_target_id="previous")
    created, receipt = _separate(sdk, item_id)
    assert created in _entity_row(sdk, candidate)["never_merge_with"]
    allowed = []
    graph = sdk._get_proj().g
    graph.query("CREATE (:Point {id:$id, never_merge_with:['unrelated']})", params={"id": candidate})
    _undo(sdk, item_id, "keep_separate", receipt, allowed.append)
    assert graph.ro_query(
        "MATCH (p:Point {id:$id}) RETURN p.never_merge_with", params={"id": candidate}
    ).result_set == [[["unrelated"]]]
    assert set(allowed) == {candidate, created}
    assert _entity_row(sdk, created) is None
    restored = _entity_row(sdk, candidate)
    assert restored["dedup_target_id"] == "previous"
    assert not restored.get("never_merge_with")
    assert not restored.get("dedup_rejected_targets")
    assert list_clarify_queue(sdk)["items"][0]["id"] == item_id


@pytest.mark.parametrize("change", ["edge", "edit", "guard", "permission", "hidden"])
def test_separation_refuses_changes_before_any_write(sdk, hold, change):
    item_id, candidate = hold
    created, receipt = _separate(sdk, item_id)
    if change == "edge":
        _graph_query(
            sdk._get_proj().g,
            "MATCH (a:Object {id:$a}), (b:Object {id:$b}) CREATE (a)-[:references]->(b)",
            params={"a": candidate, "b": created},
        )
    elif change == "edit":
        sdk.update_knowledge(created, aliases=["later edit"])
    elif change == "guard":
        sdk.update_knowledge(candidate, never_merge_with=[created, "other"])

    class Visibility:
        def allows_node(self, eid):
            return change != "hidden" or eid != created

    def authorize(eid):
        if change == "permission" and eid == candidate:
            raise PermissionError

    with pytest.raises((ValueError, PermissionError, SenseMakingNotFoundError)):
        _undo(sdk, item_id, "keep_separate", receipt, authorize, Visibility())
    assert _entity_row(sdk, created)
    assert created in _entity_row(sdk, candidate)["never_merge_with"]
    assert list_clarify_queue(sdk)["count"] == 0


@pytest.mark.parametrize(
    "action", [approve_and_lock_in_supersession, reject_supersession_challenge]
)
def test_contest_restore_returns_pending_and_preserves_evidence(sdk, action):
    old, new = [
        sdk.create_entity("object", name, objectKind="core:plan")["node"]["id"]
        for name in ("Original plan", "Successor plan")
    ]
    _graph_query(
        sdk._get_proj().g,
        "MATCH (a:Object {id:$a}), (b:Object {id:$b}) "
        "SET a.supersessionCandidateId=$b, a.supersessionBand='likely_superseded', "
        "a.supersessionConfidence=0.7, a.supersessionVerifications=2, "
        "b.supersessionTargetId=$a",
        params={"a": old, "b": new},
    )
    before = capture_contest(sdk, old, new, visibility=None)
    result = action(sdk, old)
    receipt = json.loads(json.dumps(contest_receipt(sdk, before, result)))
    assert "Original plan" not in json.dumps(receipt)
    restore_contest(sdk, receipt, visibility=None, authorize=lambda _: None)
    current = _entity_row(sdk, old)
    assert current.get("status") != "superseded"
    assert current["supersessionCandidateId"] == new
    assert current["supersessionBand"] == "likely_superseded"
    assert current["supersessionConfidence"] == pytest.approx(0.7)
    assert current["supersessionVerifications"] == 2
    assert _entity_row(sdk, new)["supersessionTargetId"] == old
    with pytest.raises(ValueError):
        restore_contest(sdk, receipt, visibility=None, authorize=lambda _: None)


def test_keep_separate_delete_denial_rolls_back_every_guard(sdk, hold, monkeypatch):
    item_id, candidate = hold
    created, receipt = _separate(sdk, item_id)
    with monkeypatch.context() as denied:
        denied.setattr(sdk, "delete_knowledge", lambda _: False)
        with pytest.raises(ValueError):
            _undo(sdk, item_id, "keep_separate", receipt)
    assert created in _entity_row(sdk, candidate)["never_merge_with"]
    assert not list_clarify_queue(sdk)["items"]
    _undo(sdk, item_id, "keep_separate", receipt)
    assert list_clarify_queue(sdk)["items"][0]["id"] == item_id


@pytest.fixture
def merged_pair(sdk):
    a, b, c = [
        sdk.create_entity("object", name, objectKind="core:plan")["node"]["id"]
        for name in ("Green", "Green Planet", "Green Partner")
    ]
    point = sdk.create_entity("point", "Source claim", pointKind="statement")["node"]["id"]
    sdk.link_entities("aboutObject", point, a)
    from tortoise.entity_hold import write_never_merge_guard

    write_never_merge_guard(sdk, a, c)
    result = sdk._approve_merge(a, action="merge", target_id=b)
    return a, b, c, point, result["merge_id"]


def _unmerge(sdk, candidate, merge_id):
    from tortoise.entity_resolver import get_merge_receipt
    from tortoise.reconciliation_actions import capture_unmerge, unmerge_receipt

    prior = get_merge_receipt(sdk._get_proj().g, merged_id=candidate)
    before = capture_unmerge(sdk, prior)
    result = sdk._reverse_entity_merge(merged_id=candidate, merge_id=merge_id)
    return json.loads(json.dumps(unmerge_receipt(sdk, before, result)))


def test_redo_reapplies_only_this_merge_and_retains_other_pairs(sdk, merged_pair):
    from tortoise.reconciliation_actions import redo_merge

    a, b, c, point, merge_id = merged_pair
    receipt = _unmerge(sdk, a, merge_id)
    assert "Green" not in json.dumps(receipt)
    authorized = []
    graph = sdk._get_proj().g
    graph.query("CREATE (:Point {id:$id, never_merge_with:['unrelated']})", params={"id": a})
    result = redo_merge(sdk, receipt, visibility=None, authorize=authorized.append)
    assert graph.ro_query(
        "MATCH (p:Point {id:$id}) RETURN p.never_merge_with", params={"id": a}
    ).result_set == [[["unrelated"]]]
    assert set(authorized) >= {a, b, c, point}
    assert result["merge_id"] != merge_id
    assert _entity_row(sdk, a)["resolved_from"] == b
    assert c in _entity_row(sdk, b)["never_merge_with"]
    assert a not in _entity_row(sdk, b)["never_merge_with"]
    assert b in _entity_row(sdk, c)["never_merge_with"]
    with pytest.raises(ValueError):
        redo_merge(sdk, receipt, visibility=None, authorize=authorized.append)
    sdk._reverse_entity_merge(merged_id=a, merge_id=result["merge_id"])
    assert b in _entity_row(sdk, a)["never_merge_with"]
    assert c in _entity_row(sdk, a)["never_merge_with"]


@pytest.mark.parametrize(
    "change", ["edit", "new_guard", "new_edge", "deny", "hidden", "existing_guard"]
)
def test_redo_never_drops_existing_or_new_guards(sdk, merged_pair, change):
    from tortoise.entity_hold import write_never_merge_guard
    from tortoise.reconciliation_actions import redo_merge

    a, b, c, point, merge_id = merged_pair
    if change == "existing_guard":
        write_never_merge_guard(sdk, a, b)
    receipt = _unmerge(sdk, a, merge_id)
    if change == "existing_guard":
        assert receipt is None
        return
    if change == "edit":
        sdk.update_knowledge(b, aliases=["another name"])
    elif change == "new_guard":
        sdk.update_knowledge(b, never_merge_with=[a, "later"])
    elif change == "new_edge":
        new = sdk.create_entity("point", "Second claim", pointKind="statement")["node"]["id"]
        sdk.link_entities("aboutObject", new, a)

    class Visibility:
        def allows_node(self, eid):
            return change != "hidden" or eid != point

    def authorize(eid):
        if change == "deny" and eid == c:
            raise PermissionError

    with pytest.raises((ValueError, SenseMakingNotFoundError, PermissionError)):
        redo_merge(sdk, receipt, visibility=Visibility(), authorize=authorize)
    assert b in _entity_row(sdk, a)["never_merge_with"]
    assert a in _entity_row(sdk, b)["never_merge_with"]
    assert not _entity_row(sdk, a).get("resolved_from")


@pytest.mark.parametrize("kind", ["link_claim", "spine_bridge", "cross_source_conflict"])
def test_reopen_only_current_accepted_relation_after_unlink(sdk, kind):
    from tortoise.reconciliation_actions import reopen_accepted

    _graph_query(
        sdk._get_proj().g,
        "CREATE (:ConsolidationClarify {id:'accepted', kind:$kind, status:'accepted', "
        "updatedAt:'2026-12-20', acceptedBy:'user', entityIdsJson:'[\"peer\"]'})",
        params={"kind": kind},
    )

    class Hidden:
        def allows_node(self, eid):
            return False

    with pytest.raises(SenseMakingNotFoundError):
        reopen_accepted(sdk, "accepted", visibility=Hidden())
    assert not list_clarify_queue(sdk)["items"]
    reopen_accepted(sdk, "accepted", visibility=None)
    assert list_clarify_queue(sdk)["items"][0]["id"] == "accepted"
    with pytest.raises(ValueError):
        reopen_accepted(sdk, "accepted", visibility=None)
