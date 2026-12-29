"""Mixed-source reconciliation on the real projection and SDK candidate reader."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from tortoise.ep_visibility import VisibilityFrame, ep_visibility_scope
from tortoise.memory_consolidation import _upsert_clarify_item, compute_voi
from tortoise.projection_eviction import _graph_query
from tortoise.reconciliation_feedback import record
from tortoise.reconciliation_inbox import list_inbox
from tortoise.sdk import TortoiseSDK


def inbox(sdk, visibility=None, actor_id="test", **kwargs):
    return list_inbox(
        sdk,
        visibility=visibility,
        graph_id="demo",
        actor_id=actor_id,
        capabilities={"can_write": True},
        promotion_policy=SimpleNamespace(can_promote=lambda p: p != "b"),
        write_authority_policy=None,
        **kwargs,
    )


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "inbox.db"),
        event_log_path=str(tmp_path / "events.jsonl"),
        namespace="inbox",
    )
    try:
        proj = sdk._get_proj()
        now = datetime.now(UTC)
        _graph_query(
            proj.g,
            """
            CREATE (a:Point {id:'a', embedding:[1.0,0.0], content:'Enabled', quote:'Yes, it is enabled.', is_operator:false,
                             status:'live'})-[:extractedFrom]->
                 (:Source {id:'sa', url:'https://a.example', name:'A', sourceDate:'2026-10-03',
                           credibilityTier:'T1',contentHash:'same'})
            CREATE (b:Point {id:'b',embedding:[0.9,0.5],content:'Disabled', quote:'Disabled today.', is_operator:false,
                             status:'live'})-[:extractedFrom]->
                 (:Source {id:'sb', url:'https://b.example', name:'B', sourceDate:'2026-10-04',
                           credibilityTier:'T2',contentHash:'same'})
            CREATE (a)-[:supports]->(:Point {id:'goal',content:'Deliver'})
            CREATE (:Point {id:'c',embedding:[0.9,-0.5],content:'Launch',is_operator:false,status:'live'})
            CREATE (:Object {id:'old',name:'Earlier',supersessionBand:'unverified_challenge',
                             supersessionCandidateId:'new',supersessionConfidence:0.43})
            CREATE (:Object {id:'new',name:'Later'})
            CREATE (:Object {id:'merged',name:'Merged',merge_receipt:$receipt})
            CREATE (:Object {id:'survivor',name:'Combined'})
            CREATE (:Object {id:'issue',name:'Test issue',canonicalSystem:'github',externalId:'GH-1',
                             officialState:'open',lastSyncedAt:$sync})<-[:references]-
                  (:Source {id:'signal',sourceDate:$today,credibilityTier:'T1',
                            contradictsOfficialState:true, title:'Closed today',url:'https://s.example'})
            """,
            {
                "sync": (now - timedelta(days=1)).isoformat(),
                "today": now.isoformat(),
                "receipt": '{"merge_id":"m1","merged_id":"merged","survivor_id":"survivor",'
                '"sourceScope":["sa"],"similarity":0.99}',
            },
        )
        # No model load or remote encoding on the inbox read path.
        monkeypatch.setattr(
            "tortoise.embeddings._encode", lambda *_: pytest.fail("inbox tried to embed user text")
        )
        for key, kind, ids, payload, confidence in (
            (
                "duplicate",
                "merge_entities",
                ["survivor", "old"],
                {"candidate_id": "old", "survivor_id": "survivor"},
                0.75,
            ),
            (
                "hold",
                "entity_hold",
                ["survivor", "new"],
                {
                    "mention": "Combined team",
                    "source_quote": "Combined team",
                    "candidates": [
                        {"id": "survivor", "name": "Combined"},
                        {"id": "new", "name": "Later"},
                    ],
                },
                0.5,
            ),
            (
                "conflict",
                "cross_source_conflict",
                ["a", "b"],
                {"claim_a_id": "a", "claim_b_id": "b"},
                0.2,
            ),
        ):
            _upsert_clarify_item(
                proj,
                item_id=key,
                kind=kind,
                summary=key,
                confidence=confidence,
                impact=0.9,
                voi_score=compute_voi(0.9, confidence),
                entity_ids=ids,
                source_ids=["sa", "sb"] if key == "conflict" else [],
                payload=payload,
                pattern_key=key,
                now_iso=now.isoformat(),
            )
        yield sdk
    finally:
        sdk.close()


def test_global_ranking_filter_and_routing(workspace):
    page = inbox(workspace)
    full = inbox(workspace, limit=None)
    assert page["items"] == full["items"][:5]
    assert page["count"] == 5
    assert page["total_open"] == 7
    assert page["counts"] == {
        "held": 2,
        "drift": 1,
        "contradiction": 1,
        "contested": 1,
        "unmerge": 1,
        "link": 1,
    }
    assert full["items"] == sorted(
        full["items"], key=lambda r: (-r["voi_score"], -r["impact"], r["id"])
    )
    grouped = {c["kind"]: c for c in full["items"]}
    assert grouped["link"]["pair_ids"] == ["a", "c"]
    assert grouped["link"]["relation"] == "IMPL"
    assert grouped["drift"]["left"]["value"] == "open"
    assert grouped["drift"]["right"]["url"] == "https://s.example"
    assert grouped["drift"]["capabilities"]["can_writeback"] is False
    assert grouped["contested"]["entity_id"] == "old"
    assert grouped["contested"]["right"]["value"] == "Later"
    assert grouped["unmerge"]["id"] == "unmerge:m1"
    assert grouped["unmerge"]["pair_ids"] == ["merged", "survivor"]
    held = inbox(workspace, kind="held")
    assert held["total_open"] == 2 and held["counts"] == page["counts"]
    hold, duplicate = held["items"]
    assert hold["left"]["quote"] == "Combined team"
    assert hold["candidates"][1]["source"]["value"] == "Later"
    assert duplicate["pair_ids"] == ["old", "survivor"]


def test_visible_proof_and_dependency_context(workspace):
    [card] = inbox(workspace, kind="contradiction")["items"]
    assert card["left"]["quote"] == "Yes, it is enabled."
    assert card["right"]["sourceDate"] == "2026-10-04"
    assert card["right"]["tier"] == "T2"
    assert card["left"]["independence"] == "Shared source or identical copy"
    assert card["affected_count"] == 1
    assert card["workspace_url"].endswith("/#/map/entity/a?graph=demo")
    assert not card["capabilities"]["can_promote"]
    with ep_visibility_scope(VisibilityFrame(visible_ids=frozenset({"a", "b", "sa", "sb"}))):
        [scoped] = inbox(workspace)["items"]
        assert scoped["affected_count"] == 0
        assert scoped["left"]["quote"] is None


def test_visibility_precedes_counts_and_caps(workspace):
    scope = SimpleNamespace(allowed_ids={"a", "b", "c", "sb", "old", "merged", "survivor"})
    # The hidden contradiction cannot suppress suggestions based only on
    # visible points. Do not expose the restricted source, receipt or challenge.
    page = inbox(workspace, scope)
    assert page["counts"] == {"held": 1, "link": 2}
    for link in inbox(workspace, scope, kind="link")["items"]:
        assert link["left"]["url"] is None and link["left"]["quote"] is None
    assert "https://a.example" not in str(page)
    assert "Combined team" not in str(page)


def test_feedback_suppression_before_cap_and_undo(workspace):
    org = {"org_id": "test"}
    [item] = inbox(workspace, kind="contested")["items"]
    result = record(workspace, org, item, "snooze", receipt={"id": item["id"]}, hide=True)
    assert "contested" not in inbox(workspace)["counts"]
    assert inbox(workspace)["deferred"][0]["undoId"] == result["feedback_id"]
    assert inbox(workspace, actor_id="other")["deferred"] == []
    assert inbox(workspace, actor_id="other")["counts"]["contested"] == 1
    assert inbox(workspace)["count"] == 5
    record(workspace, org, item, "undo", undo_id=result["feedback_id"])
    assert inbox(workspace, kind="contested")["items"] == [item]


def test_verdict_lookup_narrows_before_reading_sources(workspace, monkeypatch):
    page = inbox(workspace, kind="link")
    [link] = page["items"]
    assert inbox(workspace, kind="link", item_id=link["id"])["items"] == [link]
    monkeypatch.setattr(
        workspace, "_review_connections", lambda **_: pytest.fail("unrelated candidate sweep")
    )
    [held] = inbox(workspace, kind="held", item_id="hold")["items"]
    assert held["id"] == "hold"
    assert inbox(workspace, kind="drift", item_id="hold")["items"] == []


def test_source_independence_disclosures(workspace):
    from tortoise.source_credibility import DERIVATIVE_DISCLOSURE_BADGE

    graph = workspace._get_proj().g
    _graph_query(
        graph,
        "MATCH (s:Source) WHERE s.id IN ['sa','sb'] "
        "SET s.originEventId='meeting', s.speaker='Jo' REMOVE s.contentHash",
    )
    [shared] = inbox(workspace, kind="contradiction")["items"]
    assert shared["left"]["independence"] == "Shared origin"
    _graph_query(graph, "MATCH (s:Source) REMOVE s.originEventId")
    _graph_query(graph, "MATCH (p:Point) WHERE p.id IN ['a','b'] SET p.quote='Shared words.'")
    [possible] = inbox(workspace, kind="contradiction")["items"]
    assert possible["right"]["independence"] == DERIVATIVE_DISCLOSURE_BADGE
    assert possible["left"]["independence"] == DERIVATIVE_DISCLOSURE_BADGE


def test_ambiguous_quote_not_attributed_to_newer_citation(workspace):
    _graph_query(
        workspace._get_proj().g,
        "MATCH (p:Point {id:'a'}) CREATE (p)-[:references]->"
        "(:Source {id:'later', sourceDate:'2026-12-20', url:'https://later.example'})",
    )
    [card] = inbox(workspace, kind="contradiction")["items"]
    assert card["left"]["url"] == "https://later.example"
    assert card["left"]["quote"] is None


def test_held_candidate_independence_is_pair_specific(workspace):
    from tortoise.reconciliation_inbox import _decorate

    card = dict(
        kind="held",
        clarify_kind="entity_hold",
        pair_ids=["hold", "c", "b"],
        _anchor="a",
        _quote="Yes",
        mention="Example",
        candidates=[{"id": "c", "name": "C"}, {"id": "b", "name": "B"}],
        capabilities={},
    )
    _decorate([card], workspace, None, {}, None, None, "demo")
    assert card["left"]["independence"] is None and card["right"]["independence"] is None
    a, b = card["candidates"]
    assert a["source"]["independence"] is None
    assert b["source"]["independence"] == "Shared source or identical copy"


def test_multi_label_history_counted_once(workspace):
    _graph_query(workspace._get_proj().g, "MATCH (n:Object {id:'merged'}) SET n:Subject")
    page = inbox(workspace, kind="unmerge")
    assert page["counts"]["unmerge"] == len(page["items"]) == 1
