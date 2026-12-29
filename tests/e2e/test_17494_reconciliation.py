"""Real Dashboard, hosted routes, SDK, projection and feedback, using the Map fixture."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

from playwright.sync_api import Browser, expect

from tests.e2e.test_15703_sense_making_ui import e2e_server as e2e_server
from tortoise.entity_hold import persist_entity_holds
from tortoise.memory_consolidation import _upsert_clarify_item
from tortoise.probabilistic_supersession import evaluate_and_record_supersession
from tortoise.projection_eviction import _graph_query


def _seed_inbox(sdk):
    def entity(name):
        return sdk.create_entity("object", name, objectKind="core:plan")["node"]["id"]

    candidate = entity("Deployment plans")
    persist_entity_holds(
        sdk,
        [{
            "name": "Deployment plan",
            "kind": "core:plan",
            "reason": "vetoed",
            "vetoes": ["identifier_conflict"],
            "candidates": [{"id": candidate, "name": "Deployment plans", "kind": "core:plan"}],
        }],
        session_id="deployment",
        source_turns=["Deployment plan revised."],
    )
    sdk._approve_merge(entity("Design notes"), action="merge", target_id=entity("Design note"))
    old = entity("Original milestones")
    new = entity("Revised milestones")
    proj = sdk._get_proj()
    now = datetime.now(UTC)
    _graph_query(
        proj.g,
        """
        MATCH (n:Object {id:$old})
        CREATE (n)-[:references]->(:Source {id:'old_a',url:'https://a.example/old',credibilityTier:'T1'})
        CREATE (n)-[:references]->(:Source {id:'old_b',url:'https://b.example/old',credibilityTier:'T1'})
        CREATE (n)-[:references]->(:Source {id:'old_c',url:'https://c.example/old',credibilityTier:'T1'})
        CREATE (:Object {id:'ticket',name:'Deployment ticket',canonicalSystem:'github',externalId:'GH-3',
                        officialState:'open',lastSyncedAt:$sync})<-[:references]-
               (:Source {id:'signal',sourceDate:$today,credibilityTier:'T1',
                         contradictsOfficialState:true,title:'Closed today',url:'https://a.example/issue'})
        CREATE (:Point {id:'first', content:'Rollout complete', quote:'We shipped.', status:'live',
                        is_operator:false})-[:extractedFrom]->
               (:Source {id:'s1',url:'https://a.example/release',sourceDate:$sync,credibilityTier:'T1'})
        CREATE (:Point {id:'second', content:'Rollout postponed', quote:'Launch postponed.',status:'live',
                        is_operator:false})-[:extractedFrom]->
               (:Source {id:'s2',url:'https://b.example/release',sourceDate:$today,credibilityTier:'T2'})
        """,
        {"old": old, "today": now.isoformat(), "sync": (now - timedelta(days=1)).isoformat()},
    )
    settled, _ = evaluate_and_record_supersession(
        sdk, old, new, label="Object",
        extra_sources=[{"id": "new_a", "url": "https://a.example/new", "credibilityTier": "T2"}],
    )
    assert not settled
    for key, kind, pair, payload in (
        ("release", "cross_source_conflict", ["first", "second"],
         {"claim_a_id": "first", "claim_b_id": "second"}),
        ("connection", "link_claim", ["first", new],
         {"claim_id": "first", "target_id": new, "relation": "aboutObject"}),
    ):
        _upsert_clarify_item(
            proj, item_id=key, kind=kind, summary=key, pattern_key=key, entity_ids=pair,
            payload=payload, source_ids=["s1", "s2"], now_iso=now.isoformat(),
            impact=0.9, confidence=0.6, voi_score=0.36,
        )
    return candidate


def test_inbox_resolutions_and_feedback(browser: Browser, e2e_server: dict, monkeypatch):
    sdk = e2e_server["sdk"]
    candidate = _seed_inbox(sdk)
    # Deterministic suggestions, with no external vector-service dependency.
    monkeypatch.setattr(sdk, "_default_pairwise_similarity", lambda points: {})
    page = browser.new_page(viewport={"width": 1440, "height": 900})
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
    try:
        page.goto(f"{e2e_server['base_url']}/#/map/data-model")
        page.get_by_role("button", name="Entity Reconciliation").click(timeout=15_000)
        inbox = page.get_by_label("Reconciliation inbox")
        cards = inbox.get_by_role("article")
        expect(cards).to_have_count(5, timeout=15_000)
        cards.first.focus()
        page.keyboard.press("ArrowDown")
        expect(cards.nth(1)).to_be_focused()
        inbox.get_by_role("button", name="Show all").click()
        expect(cards).to_have_count(6)

        def choose(label):
            inbox.get_by_label("Filter by type").get_by_role("button", name=label, exact=True).click()
            expect(cards).to_have_count(1)
            return cards.first

        def act(area, label):
            with page.expect_response(
                lambda res: "/reconciliation/feedback" in res.url and res.request.method == "POST"
            ) as result:
                area.get_by_role("button", name=label, exact=True).click()
            assert result.value.ok, result.value.text()

        act(choose("Held Entities"), "Merge")
        act(inbox, "Undo merge")
        expect(cards).to_have_count(1)
        graph = sdk._get_proj().g
        aliases = graph.ro_query(
            "MATCH (n:Object {id:$id}) RETURN n.aliases", params={"id": candidate}
        ).result_set[0][0]
        assert "Deployment plan" not in (aliases or [])
        act(choose("Unmerge"), "Unmerge")
        act(inbox, "Undo unmerge")
        expect(cards).to_have_count(1)
        conflict = choose("Contradictions")
        expect(conflict).to_contain_text("We shipped.")
        expect(conflict).to_contain_text("Launch postponed.")
        expect(conflict.get_by_role("link", name="View source")).to_have_count(2)
        act(conflict, "Dismiss")
        act(inbox, "Restore")
        act(choose("Canonical Drift"), "Snooze")
        act(inbox, "Unsnooze")
        act(choose("Contested Supersessions"), "Accept")
        act(inbox, "Undo")
        act(choose("Contested Supersessions"), "Keep previous")
        act(choose("Link Candidates"), "Accept")
        page.set_viewport_size({"width": 390, "height": 844})
        choose("Contradictions")
        assert page.evaluate(
            "document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1"
        )
        assert inbox.evaluate(
            "el => [...el.querySelectorAll('button, article, a, blockquote')].every(node => {"
            "  const box = node.getBoundingClientRect(); return box.left >= 0 && box.right <= innerWidth"
            "})"
        )
        rows = graph.ro_query(
            "MATCH (f:ReconciliationFeedback) RETURN f.verdict, f.snapshot ORDER BY f.createdAt"
        ).result_set
        assert [row[0] for row in rows] == [
            "merge", "undo", "unmerge", "undo", "dismiss", "undo", "snooze", "undo",
            "accept", "undo", "reject", "accept",
        ]
        for _, encoded in rows:
            snapshot = json.loads(encoded)
            assert len(snapshot["pair_ids"]) == 2
            assert "voi_score" in snapshot["features"]
            assert "We shipped." not in encoded
        assert not errors
    finally:
        page.close()
