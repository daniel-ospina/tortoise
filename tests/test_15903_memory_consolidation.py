"""Wave 4A (#15903): Eval Track 5 & Behavioral Tests for Memory Consolidation Worker.

Verifies the 6 core behavioral invariants:
  1. Eval Track 5 connectedness jump on a messy disconnected company graph.
  2. 100% agent `:Source` provenance citation (T4 / agentSession) & Staging/Emerging
     grounding safety (never inflates to Established or overwrites Spine nodes).
  3. Autonomous write vs. VOI-ranked Clarify routing.
  4. Low-fatigue Clarify REST controls (fatigue cap, batch-accept >=85%, 14-day
     snooze/mute, dismiss) + `#16596` visibility non-interference.
  5. Cost/COGS budget cap (<$9/mo, 0 tokens deterministic pass) & strict isolation
     from `dream.py` EP inference loops.
  6. Max 1 MCP volunteer nudge (`?drawer=clarify`) when visible, 0 when hidden.
"""
from __future__ import annotations

import contextlib
import os
from datetime import UTC, datetime

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
os.environ.setdefault("RATE_LIMIT_DISABLED", "1")

import pytest
from fastapi.testclient import TestClient

import tortoise.dream as dream_mod
import tortoise.hosted_api as ha
import tortoise.mcp_server as mcp_mod
import tortoise.sense_making_routes as sm_routes
from tortoise.hosted_api import TortoiseSDK, app, get_current_org_session_ungated
from tortoise.memory_consolidation import (
    CONSOLIDATION_AGENT_SOURCE_KIND,
    CONSOLIDATION_AGENT_SOURCE_TIER,
    CONSOLIDATION_AGENT_SOURCE_URL,
    DEFAULT_MONTHLY_COST_CAP_USD,
    ConsolidationBudget,
    list_clarify_queue,
    run_consolidation_cycle,
)
from tortoise.probabilistic_supersession import fetch_node_grounding
from tortoise.ranking import GROUNDING_STAGE_ESTABLISHED


class _AllowlistVisibility:
    def __init__(self, allowed_ids: frozenset[str]) -> None:
        self._allowed = allowed_ids

    def allows_node(self, entity_id: str) -> bool:
        return entity_id in self._allowed


def _base_org(
    *,
    org_id: str = "team-mc-001",
    membership_role: str | None = "owner",
) -> dict:
    d: dict = {
        "org_id": org_id,
        "key_id": "test-mc-key",
        "tier": "pro",
        "graph_id": None,
        "graph_namespace": org_id,
        "scopes": [],
        "legacy_full_access": True,
        "delegation_depth": None,
        "created_by_key_id": None,
        "actor_user_id": "9f2c1a40-0000-4a00-8000-000000000401",
        "max_users": 5,
        "max_graphs": 5,
        "max_points": 10000,
        "max_api_keys": 5,
        "max_sessions": None,
    }
    if membership_role is not None:
        d["membership_role"] = membership_role
    return d


@pytest.fixture
def consolidation_env(tmp_path, monkeypatch):
    db_file = str(tmp_path / "mc.db")
    monkeypatch.setenv("TORTOISE_DB_PATH", db_file)
    monkeypatch.setenv("TORTOISE_DASHBOARD_URL", "https://dash.example.test")

    orig_init = TortoiseSDK.__init__

    def _patched_init(self, *args, **kwargs):
        kwargs["db_path"] = db_file
        return orig_init(self, *args, **kwargs)

    monkeypatch.setattr(ha.TortoiseSDK, "__init__", _patched_init)

    org_state = {"org": _base_org()}

    async def _override_org():
        return dict(org_state["org"])

    async def _noop_limit(*_a, **_kw):
        return {"allowed": True}

    monkeypatch.setattr(ha, "_check_org_limit_off_loop", _noop_limit)
    monkeypatch.setattr(ha, "_record_write_op", lambda *a, **kw: None)
    monkeypatch.setattr(ha, "_enqueue_dream", lambda *a, **kw: None)

    app.dependency_overrides[get_current_org_session_ungated] = _override_org
    client = TestClient(app)

    def _seed_sdk(ns: str = "team-mc-001") -> TortoiseSDK:
        return TortoiseSDK(db_path=db_file, namespace=ns)

    try:
        yield client, org_state, _seed_sdk
    finally:
        app.dependency_overrides.pop(get_current_org_session_ungated, None)
        for ns in list(ha._FALLBACK_KEEPALIVE):
            anchor = ha._FALLBACK_KEEPALIVE.pop(ns, None)
            if anchor is not None:
                with contextlib.suppress(Exception):
                    anchor.close()


def _seed_messy_company_graph(sdk: TortoiseSDK) -> dict[str, str]:
    """Seed a disconnected live-v4-style company graph for Eval Track 5."""
    # Disconnected Spine nodes sharing domain vocabulary
    product = sdk.create_entity(
        "object",
        "Acme Billing Cloud",
        objectKind="product",
        description="Automated enterprise billing and invoice reconciliation platform",
    )["node"]["id"]
    market = sdk.create_entity(
        "object",
        "Enterprise Finance Teams",
        description="Enterprise finance leaders needing automated billing reconciliation",
    )["node"]["id"]
    pain = sdk.create_entity(
        "object",
        "Manual Invoice Reconciliation Delays",
        description="Slow manual invoice reconciliation across enterprise billing workflows",
    )["node"]["id"]
    # The live-v4 graph used these stored kinds. Its consolidation bridge
    # selector recognises the historical spellings when choosing a predicate.
    sdk._get_proj().g.query(
        "MATCH (m:Object {id:$market}), (p:Object {id:$pain}) "
        "SET m.objectKind = 'segment', p.objectKind = 'pain_point'",
        params={"market": market, "pain": pain},
    )
    goal = sdk.create_entity(
        "object",
        "Grow Enterprise Billing ARR",
        objectKind="core:goal",
        description="Expand automated enterprise billing adoption and revenue",
    )["node"]["id"]

    # Near-duplicate Spine Product (should route to Clarify merge, NOT silently delete!)
    dup_product = sdk.create_entity(
        "object",
        "Acme Billing Cloud Platform",
        objectKind="product",
        description="Enterprise billing cloud duplicate entry",
    )["node"]["id"]

    # Give the primary product real multi-source corroboration so it is high-grounding
    s1_res = sdk.register_source("https://docs.acme.test/billing-spec", "T1")
    s2_res = sdk.register_source("https://crm.acme.test/enterprise-deals", "T2")
    src1 = (s1_res.get("node") or s1_res)["id"]
    src2 = (s2_res.get("node") or s2_res)["id"]
    sdk.link_entities("references", "https://docs.acme.test/billing-spec", product, entity_label="Object")
    sdk.link_entities("references", "https://crm.acme.test/enterprise-deals", product, entity_label="Object")

    # Corroborated unlinked raw claim mentioning Acme Billing Cloud (no aboutObject yet)
    claim = sdk.create_entity(
        "point",
        "Acme Billing Cloud cuts monthly invoice close time by 60%.",
        status="live",
        confidence=0.82,
    )["node"]["id"]
    sdk.link_entities("references", claim, src2)

    return {
        "product": product,
        "market": market,
        "pain": pain,
        "goal": goal,
        "dup_product": dup_product,
        "claim": claim,
        "src1": src1,
        "src2": src2,
    }


def test_eval_track_5_connectedness_provenance_and_ep_isolation(consolidation_env, monkeypatch):
    """Eval Track 5: connectedness jump, 100% agent citation, Staging/Emerging safety, 0 EP calls."""
    _client, _org_state, seed_sdk = consolidation_env
    sdk = seed_sdk()
    try:
        ids = _seed_messy_company_graph(sdk)

        # Guard: consolidation must NEVER invoke dream.py or SDK dream()
        def _forbid_dream(*_a, **_kw):
            raise AssertionError("memory_consolidation must NEVER invoke dream.py / EP loop")

        monkeypatch.setattr(sdk, "_dream", _forbid_dream, raising=False)
        monkeypatch.setattr(dream_mod.Dreamer, "__init__", _forbid_dream, raising=False)
        monkeypatch.setattr(dream_mod.Dreamer, "dream_all", _forbid_dream, raising=False)

        # Run decoupled consolidation cycle (deterministic-first, 0 tokens, <$9/mo cap)
        res = run_consolidation_cycle(sdk)

        # 1. Connectedness jump
        before = res["connectedness_before"]
        after = res["connectedness_after"]
        assert before["spine_edge_count"] == 0
        assert after["spine_edge_count"] > before["spine_edge_count"]
        assert after["largest_component_ratio"] > before["largest_component_ratio"]
        assert after["linked_claim_ratio"] > before["linked_claim_ratio"]

        # 2. Cost/budget invariants
        assert res["tokens_used"] == 0
        assert res["estimated_cost_usd"] == 0.0
        assert res["monthly_cost_cap_usd"] == DEFAULT_MONTHLY_COST_CAP_USD
        assert res["monthly_cost_cap_usd"] < 9.0
        assert res["budget_capped"] is False

        # 3. 100% Provenance citation on autonomous proposals
        assert res["proposals_written"] >= 2
        agent_sid = res["agent_source_id"]
        assert agent_sid
        proj = sdk._get_proj()
        src_rows = proj.g.ro_query(
            "MATCH (s:Source) WHERE s.id = $sid RETURN s.url, s.sourceKind, s.credibilityTier",
            params={"sid": agent_sid},
        ).result_set
        assert src_rows
        assert src_rows[0][0] == CONSOLIDATION_AGENT_SOURCE_URL
        assert src_rows[0][1] == CONSOLIDATION_AGENT_SOURCE_KIND
        assert src_rows[0][2] == CONSOLIDATION_AGENT_SOURCE_TIER

        for prop in res["proposals"]:
            assert prop["source_id"] == agent_sid
            assert prop["provenance_edge"] in ("references", "extractedFrom")

        # Verify graph provenance edges exist and emerging nodes stay Staging/Emerging
        cited_nodes = proj.g.ro_query(
            "MATCH (n)-[:references|extractedFrom]->(s:Source {id: $sid}) RETURN DISTINCT n.id",
            params={"sid": agent_sid},
        ).result_set
        assert len(cited_nodes) >= 1

        # Market node only has the agent T4 citation -> must NOT be falsely inflated to Established
        market_grounding, _ = fetch_node_grounding(proj, ids["market"])
        assert market_grounding["stage"] != GROUNDING_STAGE_ESTABLISHED

        # 4. Near-duplicate Spine Product routed to Clarify (NOT silently deleted!)
        assert res["clarify_queued"] >= 1
        merge_items = [it for it in res["clarify_items"] if it["kind"] == "merge_entities"]
        assert len(merge_items) == 1
        assert set(merge_items[0]["entity_ids"]) == {ids["product"], ids["dup_product"]}
        assert merge_items[0]["voi_score"] > 0.0

        # Both product nodes still exist live (zero silent hard-delete)
        live_prods = proj.g.ro_query(
            "MATCH (o:Object) WHERE o.id IN $ids RETURN count(o)",
            params={"ids": [ids["product"], ids["dup_product"]]},
        ).result_set
        assert live_prods[0][0] == 2
    finally:
        sdk.close()


def test_budget_cap_and_dry_run_guardrails(consolidation_env):
    """ConsolidationBudget caps writes, supports dry_run with 0 mutations, and enforces <$9/mo."""
    _client, _org_state, seed_sdk = consolidation_env
    sdk = seed_sdk()
    try:
        _seed_messy_company_graph(sdk)

        # Dry run performs zero mutations
        dry = run_consolidation_cycle(sdk, dry_run=True)
        assert dry["dry_run"] is True
        assert dry["connectedness_after"] == dry["connectedness_before"]
        assert dry["proposals_written"] >= 1
        assert list_clarify_queue(sdk)["count"] == 0

        # Strict proposal cap stops early and sets budget_capped=True
        tight = ConsolidationBudget(max_proposals=1, monthly_cost_cap_usd=5.0)
        capped = run_consolidation_cycle(sdk, budget=tight)
        assert capped["proposals_written"] == 1
        assert capped["budget_capped"] is True
        assert tight.can_spend_tokens(1000) is False  # deterministic_only=True
    finally:
        sdk.close()


def test_clarify_targeting_and_monthly_spend_persistence(consolidation_env):
    """Clarify targets uncertain high-value pairs; monthly spend persists and caps writes."""
    _client, _org_state, seed_sdk = consolidation_env
    sdk = seed_sdk()
    try:
        # Certain duplicate (distinct exact names with identical name tokens -> sim == 1.0) -> not queued.
        p1 = sdk.create_entity("object", "Identical Widget", objectKind="product")["node"]["id"]
        p2 = sdk.create_entity("object", "Widget Identical", objectKind="product")["node"]["id"]
        assert p1 != p2
        # Low-value pair (non-Spine, not established) -> not queued.
        sdk.create_entity("object", "Loose Note Alpha One")
        sdk.create_entity("object", "Loose Note Alpha One v2")
        # Uncertain + high-value near-duplicate -> queued.
        a = sdk.create_entity("object", "Billing Console", objectKind="product")["node"]["id"]
        b = sdk.create_entity("object", "Billing Console Pro", objectKind="product")["node"]["id"]

        ref_now = datetime(2026, 12, 18, tzinfo=UTC)
        res = run_consolidation_cycle(
            sdk, budget=ConsolidationBudget(monthly_spend_usd=2.0), now=ref_now
        )
        merge_ids = [
            set(it["entity_ids"])
            for it in res["clarify_items"]
            if it["kind"] == "merge_entities"
        ]
        assert {a, b} in merge_ids
        assert {p1, p2} not in merge_ids
        assert res["clarify_queued"] == 1
        assert res["monthly_spend_usd"] == 2.0

        # Monthly state is persisted and read back by the next cycle.
        proj = sdk._get_proj()
        rows = proj.g.ro_query(
            "MATCH (b:ConsolidationBudgetState {id: 'monthly'}) "
            "RETURN b.month, b.spendUsd"
        ).result_set
        assert rows and rows[0][0] == "2026-12"
        assert float(rows[0][1]) == 2.0
        next_res = run_consolidation_cycle(sdk, now=ref_now)
        assert next_res["monthly_spend_usd"] == 2.0

        # Monthly cap stops all writes before any mutation.
        capped = run_consolidation_cycle(
            sdk,
            budget=ConsolidationBudget(monthly_spend_usd=DEFAULT_MONTHLY_COST_CAP_USD),
            now=ref_now,
        )
        assert capped["budget_capped"] is True
        assert capped["proposals_written"] == 0
        assert capped["clarify_queued"] == 0

        # The cap is persisted and enforced even when a fresh budget omits spend.
        again = run_consolidation_cycle(
            sdk, budget=ConsolidationBudget(max_proposals=25), now=ref_now
        )
        assert again["budget_capped"] is True
        assert again["proposals_written"] == 0
        assert again["clarify_queued"] == 0
    finally:
        sdk.close()


def test_clarify_rest_routes_fatigue_cap_snooze_batch_accept_and_visibility(
    consolidation_env, monkeypatch
):
    """REST routes enforce fatigue cap, VOI order, batch-accept >=85%, 14d snooze, and #16596 visibility."""
    client, org_state, seed_sdk = consolidation_env
    sdk = seed_sdk()
    try:
        ids = _seed_messy_company_graph(sdk)
        # Add 5 more near-duplicate pairs so total open Clarify items exceed fatigue cap (5)
        extra_pairs = []
        for idx in range(5):
            a = sdk.create_entity("object", f"Widget Module {idx}", objectKind="product")["node"]["id"]
            b = sdk.create_entity("object", f"Widget Module {idx} v2", objectKind="product")["node"]["id"]
            extra_pairs.append((a, b))

        run_consolidation_cycle(
            sdk, budget=ConsolidationBudget(max_clarify_items=10)
        )
    finally:
        sdk.close()

    # 1. GET /v1/sense-making/clarify respects default fatigue cap (5) & VOI ordering
    r_list = client.get("/v1/sense-making/clarify")
    assert r_list.status_code == 200, r_list.text
    body = r_list.json()
    assert body["fatigue_cap"] == 5
    assert body["count"] == 5
    assert body["total_open"] >= 6
    assert "?drawer=clarify" in (body.get("workspace_url") or "")
    vois = [it["voi_score"] for it in body["items"]]
    assert vois == sorted(vois, reverse=True)
    for it in body["items"]:
        assert "?drawer=clarify" in (it.get("workspace_url") or "")
        assert "capabilities" in it

    # 2. 14-day snooze suppresses item even across a subsequent consolidation cycle
    first_item_id = body["items"][0]["id"]
    r_snooze = client.post(f"/v1/sense-making/clarify/{first_item_id}/snooze", json={"days": 14})
    assert r_snooze.status_code == 200, r_snooze.text
    assert r_snooze.json()["snoozed_until"] is not None

    sdk2 = seed_sdk()
    try:
        run_consolidation_cycle(sdk2)
    finally:
        sdk2.close()

    r_after_snooze = client.get("/v1/sense-making/clarify?limit=50")
    assert r_after_snooze.status_code == 200
    assert first_item_id not in {it["id"] for it in r_after_snooze.json()["items"]}

    # 3. Dismiss removes an item cleanly
    second_item_id = r_after_snooze.json()["items"][0]["id"]
    r_dismiss = client.post(f"/v1/sense-making/clarify/{second_item_id}/dismiss")
    assert r_dismiss.status_code == 200, r_dismiss.text
    assert r_dismiss.json()["status"] == "dismissed"

    # 4. Viewer role cannot batch-accept (403 INSUFFICIENT_ROLE)
    org_state["org"] = _base_org(membership_role="viewer")
    r_viewer = client.post("/v1/sense-making/clarify/batch-accept", json={"min_confidence": 0.85})
    assert r_viewer.status_code == 403
    assert "INSUFFICIENT_ROLE" in r_viewer.text
    org_state["org"] = _base_org(membership_role="owner")

    # 5. #16596 visibility scope hides restricted Clarify items on GET, snooze, dismiss, & batch-accept
    # Allow ONLY extra_pairs[0], hiding product/dup_product and all other pairs
    restricted_policy = _AllowlistVisibility(frozenset(extra_pairs[0]))
    monkeypatch.setattr(sm_routes, "_resolve_read_visibility", lambda _org: restricted_policy)

    r_vis = client.get("/v1/sense-making/clarify?limit=50")
    assert r_vis.status_code == 200
    vis_items = r_vis.json()["items"]
    for it in vis_items:
        assert set(it["entity_ids"]).issubset(set(extra_pairs[0]))
    assert ids["product"] not in {e for it in vis_items for e in it["entity_ids"]}

    # Snoozing or dismissing a hidden item fails closed with 404, and batch-accept skips hidden items
    r_hidden_snooze = client.post(f"/v1/sense-making/clarify/{first_item_id}/snooze")
    assert r_hidden_snooze.status_code == 404
    r_hidden_dismiss = client.post(f"/v1/sense-making/clarify/{first_item_id}/dismiss")
    assert r_hidden_dismiss.status_code == 404
    r_hidden_batch = client.post(
        "/v1/sense-making/clarify/batch-accept",
        json={"item_ids": [first_item_id]},
    )
    assert r_hidden_batch.status_code == 200
    assert first_item_id not in r_hidden_batch.json()["accepted_ids"]

    # Restore full visibility and verify PromotionAuthorityPolicy gates candidate_id (eids[1]) too
    monkeypatch.setattr(sm_routes, "_resolve_read_visibility", lambda _org: None)
    r_open = client.get("/v1/sense-making/clarify?limit=50").json()["items"]
    assert len(r_open) >= 1
    target_item = r_open[0]
    target_id = target_item["id"]
    survivor_only = target_item["payload"]["survivor_id"]

    class _SurvivorOnlyPromotion:
        def can_promote(self, entity_id: str) -> bool:
            return entity_id == survivor_only

    monkeypatch.setattr(sm_routes, "_resolve_promotion_authority", lambda _o: _SurvivorOnlyPromotion())
    r_caps = client.get("/v1/sense-making/clarify?limit=50").json()["items"]
    merge_caps = next(it for it in r_caps if it["id"] == target_id)["capabilities"]
    assert merge_caps["can_promote"] is False
    r_denied_cand = client.post(
        "/v1/sense-making/clarify/batch-accept",
        json={"item_ids": [target_id]},
    )
    assert r_denied_cand.status_code == 403
    assert "INSUFFICIENT_PROMOTION_AUTHORITY" in r_denied_cand.text
    monkeypatch.setattr(sm_routes, "_resolve_promotion_authority", lambda _o: None)

    r_accept = client.post(
        "/v1/sense-making/clarify/batch-accept",
        json={"item_ids": [target_id]},
    )
    assert r_accept.status_code == 200, r_accept.text
    assert target_id in r_accept.json()["accepted_ids"]

    # Confirm non-destructive merge (both nodes still present, candidate marked dedup_reviewed='merge')
    cand_id = r_open[0]["payload"]["candidate_id"]
    sdk3 = seed_sdk()
    try:
        rows = sdk3._get_proj().g.ro_query(
            "MATCH (o:Object {id: $cid}) RETURN o.dedup_reviewed",
            params={"cid": cand_id},
        ).result_set
        assert rows and rows[0][0] == "merge"
    finally:
        sdk3.close()


def test_mcp_volunteer_nudge_max_one_and_visibility_gated(consolidation_env, monkeypatch):
    """_build_ui_enrichment_sync emits at most 1 ?drawer=clarify nudge when visible and 0 when hidden."""
    _client, _org_state, seed_sdk = consolidation_env
    sdk = seed_sdk()
    try:
        ids = _seed_messy_company_graph(sdk)
        run_consolidation_cycle(sdk)

        monkeypatch.setattr(mcp_mod, "_get_org_sdk", lambda: sdk)
        tok_org = mcp_mod._current_org_id.set("team-mc-001")
        tok_graph = mcp_mod._current_graph_id.set("default")
        try:
            # 1. Visible caller gets exactly 1 Clarify volunteer nudge with ?drawer=clarify
            monkeypatch.setattr(mcp_mod, "_resolve_ui_visibility", lambda _o, _g: None)
            ui, ws_url = mcp_mod._build_ui_enrichment_sync(
                "tortoise_get_entity",
                {"id": ids["product"]},
                {"node": {"id": ids["product"]}},
            )
            assert ui is not None
            assert isinstance(ui.get("clarify_nudge"), dict)
            assert "?drawer=clarify" in (ws_url or "")
            assert "?drawer=clarify" in (ui["clarify_nudge"].get("workspace_url") or "")

            # 2. Visibility-restricted caller who can see product but NOT dup_product gets 0 nudge!
            partial_vis = _AllowlistVisibility(frozenset({ids["product"]}))
            monkeypatch.setattr(mcp_mod, "_resolve_ui_visibility", lambda _o, _g: partial_vis)
            ui_hidden, ws_url_hidden = mcp_mod._build_ui_enrichment_sync(
                "tortoise_get_entity",
                {"id": ids["product"]},
                {"node": {"id": ids["product"]}},
            )
            assert ui_hidden is not None
            assert "clarify_nudge" not in ui_hidden
            assert "?drawer=clarify" not in (ws_url_hidden or "")

            # 3. Search hit also emits at most 1 nudge when visible and 0 when hidden
            monkeypatch.setattr(mcp_mod, "_resolve_ui_visibility", lambda _o, _g: None)
            ui_s, ws_s = mcp_mod._build_ui_enrichment_sync(
                "tortoise_search_knowledge",
                {"query": "Acme Billing Cloud"},
                {"results": [{"id": ids["product"], "objectKind": "product"}]},
            )
            assert ui_s is not None
            assert ui_s["kind"] == "clarify_nudge"
            assert "?drawer=clarify" in (ws_s or "")

            monkeypatch.setattr(mcp_mod, "_resolve_ui_visibility", lambda _o, _g: partial_vis)
            ui_sh, ws_sh = mcp_mod._build_ui_enrichment_sync(
                "tortoise_search_knowledge",
                {"query": "Acme Billing Cloud"},
                {"results": [{"id": ids["product"], "objectKind": "product"}]},
            )
            assert ui_sh is None
            assert "?drawer=clarify" not in (ws_sh or "")
        finally:
            mcp_mod._current_org_id.reset(tok_org)
            mcp_mod._current_graph_id.reset(tok_graph)
    finally:
        sdk.close()
