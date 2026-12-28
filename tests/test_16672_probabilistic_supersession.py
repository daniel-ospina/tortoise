"""Eval Track 3 & behavioral tests for Wave 2C.2 (#16672):
3-Band Probabilistic Supersession, Reversible Lock-In & History Restore,
OSS PromotionAuthorityPolicy & WriteAuthorityPolicy hooks, perm-d7 / #16596
caller-visible gating, and ?drawer=supersession MCP deep-links.

Runs against real embedded FalkorDB, real TortoiseSDK, real FastAPI TestClient,
and real MCP enrichment (zero formula mocks).
"""
from __future__ import annotations

import contextlib
import os
from pathlib import Path

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
os.environ.setdefault("RATE_LIMIT_DISABLED", "1")

from fastapi.testclient import TestClient

import tortoise.hosted_api as ha
import tortoise.mcp_server as mcp_server
import tortoise.sense_making_routes as sm_routes
from tortoise.commit_ops import apply_supersessions
from tortoise.ep_visibility import ep_visibility_scope
from tortoise.hosted_api import TortoiseSDK, app, get_current_org_session_ungated
from tortoise.probabilistic_supersession import (
    BAND_LIKELY_SUPERSEDED,
    BAND_SETTLED,
    BAND_UNVERIFIED_CHALLENGE,
    corroborate_supersession,
    read_visible_supersession_state,
    strip_hidden_supersession_props,
)
from tortoise.ranking import _superseded_below_successor
from tortoise.sense_making import (
    PromotionAuthorityPolicy,
    ReadVisibilityPolicy,
    WriteAuthorityPolicy,
    entity_history_and_sources,
    resolve_item_capabilities,
)


def _seed_established_spine_object(sdk: TortoiseSDK, name: str) -> tuple[str, list[str]]:
    """Create an established Spine Object backed by 3 independent T1/T2 sources + a Goal link."""
    obj = sdk.create_entity("object", name, objectKind="product-strategy:product", status="live")["node"]
    oid = obj["id"]
    goal = sdk.create_entity("object", f"Goal for {name}", objectKind="core:goal", status="live")["node"]
    sdk.link_entities("addresses", oid, goal["id"], direction="->")

    src_ids: list[str] = []
    for idx, tier in enumerate(("T1", "T1", "T2"), start=1):
        url = f"https://docs.example.test/{name.lower().replace(' ', '-')}/src-{idx}"
        src = sdk.register_source(
            url,
            "document",
            title=f"{name} authoritative spec {idx}",
            credibilityTier=tier,
        )
        sid = src.get("id") or (src.get("node") or {}).get("id") or url
        src_ids.append(sid)
        sdk._get_proj().g.query(
            "MATCH (o:Object {id:$oid}), (s:Source) "
            "WHERE s.id = $sid OR s.url = $url "
            "MERGE (o)-[:references]->(s)",
            params={"oid": oid, "sid": sid, "url": url},
        )
    return oid, src_ids


def _attach_source(sdk: TortoiseSDK, node_id: str, url: str, *, tier: str = "T4", kind: str = "agentSession") -> str:
    src = sdk.register_source(
        url,
        kind,
        title=f"Source {url}",
        credibilityTier=tier,
    )
    sid = src.get("id") or (src.get("node") or {}).get("id") or url
    sdk._get_proj().g.query(
        "MATCH (n) WHERE n.id = $nid "
        "MATCH (s:Source) WHERE s.id = $sid OR s.url = $url "
        "MERGE (n)-[:references]->(s)",
        params={"nid": node_id, "sid": sid, "url": url},
    )
    return sid


class _StaticVisibility:
    def __init__(self, allowed: set[str]):
        self.allowed_ids = frozenset(allowed)

    def allows_node(self, entity_id: str) -> bool:
        return entity_id in self.allowed_ids


class _ScopedPromotionPolicy:
    def __init__(self, allowed_promote: set[str]):
        self._allowed = frozenset(allowed_promote)

    def can_promote(self, entity_id: str) -> bool:
        return entity_id in self._allowed


class _ScopedWritebackPolicy:
    def __init__(self, allowed_writeback: set[str]):
        self._allowed = frozenset(allowed_writeback)

    def can_writeback(self, entity_id: str) -> bool:
        return entity_id in self._allowed


def test_eval_track3_three_band_progression_and_sprt_stopping(tmp_path):
    """Proofs 1 & 2:
    - Single low-authority mention challenging an established Spine node stays
      Band 1 (unverified_challenge) — predecessor stays live & primary.
    - Corroborating independent source transitions to Band 2 (likely_superseded)
      where replacement leads while predecessor stays preserved.
    - Additional corroboration crosses SPRT automatic stopping into Band 3
      (settled) with supersededBy lineage intact in entity_history_and_sources.
    - commit_ops.apply_supersessions obeys the same Band 1 guard.
    """
    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "w2c2_bands.db"),
        event_log_path=str(events / "events.jsonl"),
    )
    try:
        old_id, _ = _seed_established_spine_object(sdk, "Pricing Engine v1")
        new_obj = sdk.create_entity("object", "Pricing Engine v2", objectKind="product-strategy:product", status="live")["node"]
        new_id = new_obj["id"]
        _attach_source(
            sdk, new_id, "https://chat.example.test/casual-mention-1",
            tier="T4", kind="agentSession",
        )

        # 1. Single low-authority mention -> Band 1 (unverified_challenge)
        res1 = sdk.supersede_knowledge(old_id, new_id)
        assert res1["superseded"] is False
        assert res1["predecessor_preserved"] is True
        assert res1["band"] == BAND_UNVERIFIED_CHALLENGE
        assert res1["band_label"] == "Update suggested"
        assert res1["should_stop_verifying"] is False
        assert res1["needs_verification"] is True

        # Predecessor remains live in graph
        status_row = sdk._get_proj().g.ro_query(
            "MATCH (o:Object {id:$id}) RETURN o.status, o.supersessionBand",
            params={"id": old_id},
        ).result_set[0]
        assert status_row[0] == "live"
        assert status_row[1] == BAND_UNVERIFIED_CHALLENGE

        # Ranking: Band 1 leaves predecessor PRIMARY (not pushed below challenger)
        sup_b1 = read_visible_supersession_state(
            sdk._get_proj(),
            sdk._get_proj().g.ro_query(
                "MATCH (o:Object {id:$id}) RETURN properties(o)", params={"id": old_id}
            ).result_set[0][0],
        )
        ranked_b1 = _superseded_below_successor([
            {"id": old_id, "content": "Pricing Engine v1", "supersession": sup_b1},
            {"id": new_id, "content": "Pricing Engine v2"},
        ])
        assert [r["id"] for r in ranked_b1] == [old_id, new_id]

        # 2. Independent corroborating source -> Band 2 (likely_superseded)
        res2 = corroborate_supersession(
            sdk,
            old_id,
            new_id,
            sources=[{"id": "src_corrob_2", "credibilityTier": "T2"}],
        )
        assert res2["superseded"] is False
        assert res2["band"] == BAND_LIKELY_SUPERSEDED
        assert res2["band_label"] == "Likely outdated"
        assert res2["should_stop_verifying"] is False

        # Ranking: Band 2 puts replacement FIRST while predecessor stays preserved
        sup_b2 = read_visible_supersession_state(
            sdk._get_proj(),
            sdk._get_proj().g.ro_query(
                "MATCH (o:Object {id:$id}) RETURN properties(o)", params={"id": old_id}
            ).result_set[0][0],
        )
        ranked_b2 = _superseded_below_successor([
            {"id": old_id, "content": "Pricing Engine v1", "supersession": sup_b2},
            {"id": new_id, "content": "Pricing Engine v2"},
        ])
        assert [r["id"] for r in ranked_b2] == [new_id, old_id]

        # 3. Third corroboration + verification -> Band 3 (settled, SPRT auto-stop)
        res3 = corroborate_supersession(
            sdk,
            old_id,
            new_id,
            sources=[{"id": "src_corrob_3", "credibilityTier": "T1"}],
            verifications=1,
        )
        assert res3["superseded"] is True
        assert res3["band"] == BAND_SETTLED
        assert res3["band_label"] == "Settled"
        assert res3["should_stop_verifying"] is True
        assert res3["needs_verification"] is False
        assert res3["stopping_reason"] == "sprt_threshold"

        # Predecessor is now cleanly superseded & Object lineage visible in history
        hist = entity_history_and_sources(sdk, new_id)
        rev_ids = [r["id"] for r in hist["revisions"]]
        assert new_id in rev_ids and old_id in rev_ids

        # 4. Door 2 (commit_ops.apply_supersessions) also guards established Objects
        old2_id, _ = _seed_established_spine_object(sdk, "Billing Service v1")
        new2_obj = sdk.create_entity("object", "Billing Service v2", objectKind="product-strategy:product", status="live")["node"]
        _attach_source(
            sdk, new2_obj["id"], "https://chat.example.test/casual-billing-1",
            tier="T4", kind="agentSession",
        )
        applied_n = apply_supersessions(
            sdk._get_proj(),
            sdk,
            [{"superseded": old2_id, "supersedes_by": "Billing Service v2", "evidence": "chat note"}],
            session_id="sess_test_1",
        )
        assert applied_n == 1
        row2 = sdk._get_proj().g.ro_query(
            "MATCH (o:Object {id:$id}) RETURN o.status, o.supersessionBand",
            params={"id": old2_id},
        ).result_set[0]
        assert row2[0] == "live"
        assert row2[1] == BAND_UNVERIFIED_CHALLENGE
    finally:
        sdk.close()


def test_eval_track3_authority_hooks_lock_in_restore_and_perm_d7_non_interference(tmp_path, monkeypatch):
    """Proofs 3 & 4:
    - PromotionAuthorityPolicy & WriteAuthorityPolicy protocol hooks govern
      per-item capabilities { can_write, can_promote, can_writeback }.
    - Unauthorized can_promote=False fails closed with 403 on approve/reject/restore.
    - Authorized can_promote=True Lock-In settles immediately and Restore cleanly
      reverses it back to status='live'.
    - Unauthorized reader (visible_ids / ReadVisibilityPolicy excluding restricted
      challenge or restricted corroborating sources) sees ZERO contested pill,
      ZERO band shift, and ZERO side-channel leak (#16596 / perm-d7).
    """
    db_file = str(tmp_path / "w2c2_routes.db")
    monkeypatch.setenv("TORTOISE_DB_PATH", db_file)
    monkeypatch.setenv("TORTOISE_DASHBOARD_URL", "https://dash.example.test")

    orig_init = TortoiseSDK.__init__

    def _patched_init(self, *args, **kwargs):
        kwargs["db_path"] = db_file
        return orig_init(self, *args, **kwargs)

    monkeypatch.setattr(ha.TortoiseSDK, "__init__", _patched_init)

    org_state = {
        "org": {
            "org_id": "test_team_w2c2",
            "key_id": "key-w2c2",
            "tier": "pro",
            "graph_id": None,
            "graph_namespace": "test_team_w2c2",
            "scopes": ["graphs:read", "graphs:write"],
            "legacy_full_access": True,
            "membership_role": "owner",
            "actor_user_id": "owner-actor-1",
            "max_users": 5,
            "max_graphs": 5,
            "max_points": 10000,
            "max_api_keys": 5,
            "max_sessions": None,
        }
    }

    async def _override_org():
        return dict(org_state["org"])

    async def _noop_limit(*_a, **_kw):
        return {"allowed": True}

    monkeypatch.setattr(ha, "_check_org_limit_off_loop", _noop_limit)
    monkeypatch.setattr(ha, "_record_write_op", lambda *a, **kw: None)
    monkeypatch.setattr(ha, "_enqueue_dream", lambda *a, **kw: None)
    app.dependency_overrides[get_current_org_session_ungated] = _override_org
    client = TestClient(app)

    sdk = TortoiseSDK(db_path=db_file, namespace="test_team_w2c2")
    try:
        old_id, _ = _seed_established_spine_object(sdk, "Core Ledger v1")
        cand_id = sdk.create_entity("object", "Core Ledger v2", objectKind="product-strategy:product", status="live")["node"]["id"]
        restricted_src = _attach_source(
            sdk, cand_id, "https://secret.example.test/restricted-memo",
            tier="T4", kind="agentSession",
        )
        challenge = sdk.supersede_knowledge(old_id, cand_id)
        assert challenge["band"] == BAND_UNVERIFIED_CHALLENGE
        tid = challenge["transition_id"]

        # Verify protocol conformance & default capabilities
        promo_deny = _ScopedPromotionPolicy(set())
        promo_allow = _ScopedPromotionPolicy({old_id})
        wb_allow = _ScopedWritebackPolicy({old_id})
        assert isinstance(promo_deny, PromotionAuthorityPolicy)
        assert isinstance(wb_allow, WriteAuthorityPolicy)
        assert isinstance(_StaticVisibility({old_id}), ReadVisibilityPolicy)

        default_caps = resolve_item_capabilities(old_id, can_write=True)
        assert default_caps == {"can_write": True, "can_promote": True, "can_writeback": False}
        custom_caps = resolve_item_capabilities(
            old_id, can_write=True, promotion_policy=promo_deny, write_authority_policy=wb_allow
        )
        assert custom_caps == {"can_write": True, "can_promote": False, "can_writeback": True}

        # Unauthorized reader (#16596 / perm-d7): can see old_id, CANNOT see cand_id or restricted_src
        vis_without_challenger = _StaticVisibility({old_id})
        monkeypatch.setattr(sm_routes, "_resolve_read_visibility", lambda _o: vis_without_challenger)
        r_unauth = client.get(f"/v1/sense-making/entities/{old_id}/history")
        assert r_unauth.status_code == 200, r_unauth.text
        unauth_body = r_unauth.json()
        assert unauth_body["supersession"] is None
        assert "drawer=supersession" not in (unauth_body.get("workspace_url") or "")

        # Also verify raw-property stripping & ambient ep_visibility_scope non-interference
        raw_old = sdk._get_proj().g.ro_query(
            "MATCH (o:Object {id:$id}) RETURN properties(o)", params={"id": old_id}
        ).result_set[0][0]
        with ep_visibility_scope(frozenset({old_id})):
            assert read_visible_supersession_state(sdk._get_proj(), raw_old) is None
            stripped = strip_hidden_supersession_props(dict(raw_old))
            assert "supersessionBand" not in stripped
            assert "supersessionCandidateId" not in stripped

        # Also verify restricted corroborating source cannot shift band for unauthorized reader
        corroborate_supersession(
            sdk, old_id, cand_id,
            sources=[{"id": "secret_corrob_source", "credibilityTier": "T1"}],
        )
        raw_after_corrob = sdk._get_proj().g.ro_query(
            "MATCH (o:Object {id:$id}) RETURN properties(o)", params={"id": old_id}
        ).result_set[0][0]
        # Full visibility sees Band 2 (likely_superseded)
        full_state = read_visible_supersession_state(sdk._get_proj(), raw_after_corrob)
        assert full_state is not None and full_state["band"] == BAND_LIKELY_SUPERSEDED
        # Caller who sees old_id + cand_id + restricted_src (1 source) but NOT secret_corrob_source
        # stays at Band 1 (zero band shift from hidden corroborating source!)
        partial_vis = _StaticVisibility({old_id, cand_id, restricted_src})
        partial_state = read_visible_supersession_state(
            sdk._get_proj(), raw_after_corrob, visibility=partial_vis
        )
        assert partial_state is not None
        assert partial_state["band"] == BAND_UNVERIFIED_CHALLENGE

        # Clear read visibility restriction; test PromotionAuthorityPolicy fail-closed 403
        monkeypatch.setattr(sm_routes, "_resolve_read_visibility", lambda _o: None)
        monkeypatch.setattr(sm_routes, "_resolve_promotion_authority", lambda _o: promo_deny)

        r_hist = client.get(f"/v1/sense-making/entities/{old_id}/history")
        assert r_hist.status_code == 200
        assert r_hist.json()["capabilities"] == {
            "can_write": True,
            "can_promote": False,
            "can_writeback": False,
        }
        assert r_hist.json()["supersession"]["band"] == BAND_LIKELY_SUPERSEDED

        r_deny = client.post(f"/v1/sense-making/supersessions/{tid}/approve", json={"reason": "try"})
        assert r_deny.status_code == 403
        assert "INSUFFICIENT_PROMOTION_AUTHORITY" in r_deny.text

        # Grant promotion authority -> Approve & Lock In settles immediately
        monkeypatch.setattr(sm_routes, "_resolve_promotion_authority", lambda _o: promo_allow)
        r_ok = client.post(f"/v1/sense-making/supersessions/{tid}/approve", json={"reason": "ratified"})
        assert r_ok.status_code == 200, r_ok.text
        ok_body = r_ok.json()
        assert ok_body["band"] == BAND_SETTLED
        assert ok_body["locked_in"] is True
        assert ok_body["reversible"] is True
        assert "drawer=supersession" in (ok_body.get("workspace_url") or "")

        row_locked = sdk._get_proj().g.ro_query(
            "MATCH (o:Object {id:$id}) RETURN o.status, o.supersessionLockedIn",
            params={"id": old_id},
        ).result_set[0]
        assert row_locked[0] == "superseded"
        assert row_locked[1] is True

        # Restore cleanly reverses the locked-in supersession back to live
        r_rest = client.post(f"/v1/sense-making/supersessions/{old_id}/restore", json={"reason": "undo"})
        assert r_rest.status_code == 200, r_rest.text
        assert r_rest.json()["status"] == "live"
        assert r_rest.json()["locked_in"] is False

        row_restored = sdk._get_proj().g.ro_query(
            "MATCH (o:Object {id:$id}) RETURN o.status, o.supersededBy, o.supersessionLockedIn",
            params={"id": old_id},
        ).result_set[0]
        assert row_restored[0] == "live"
        assert row_restored[1] is None
        assert row_restored[2] is False
    finally:
        sdk.close()
        app.dependency_overrides.pop(get_current_org_session_ungated, None)
        for ns in list(ha._FALLBACK_KEEPALIVE):
            anchor = ha._FALLBACK_KEEPALIVE.pop(ns, None)
            if anchor is not None:
                with contextlib.suppress(Exception):
                    anchor.close()


def test_eval_track3_mcp_supersession_deep_link_enrichment(tmp_path, monkeypatch):
    """Proof 5:
    - tortoise_supersede_knowledge emits ?drawer=supersession workspace_url
      (and _UI_ENRICHED_TOOLS includes it with 0 new MCP tools).
    - tortoise_search_knowledge UI enrichment attaches ?drawer=supersession
      for caller-visible contested hits and suppresses it when hidden.
    """
    monkeypatch.setenv("TORTOISE_DASHBOARD_URL", "https://dash.example.test")
    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "w2c2_mcp.db"),
        event_log_path=str(events / "events.jsonl"),
    )
    monkeypatch.setattr(mcp_server, "_get_org_sdk", lambda: sdk)
    tok_mode = mcp_server._transport_mode.set("http")
    tok_org = mcp_server._current_org_id.set(mcp_server.SELFHOST_ORG_ID)
    try:
        old_id, _ = _seed_established_spine_object(sdk, "Auth Gateway v1")
        new_id = sdk.create_entity("object", "Auth Gateway v2", objectKind="product-strategy:product", status="live")["node"]["id"]
        _attach_source(
            sdk, new_id, "https://chat.example.test/auth-mention",
            tier="T4", kind="agentSession",
        )

        res = mcp_server.tortoise_supersede_knowledge(old_id, new_id)
        assert res["band"] == BAND_UNVERIFIED_CHALLENGE
        assert "workspace_url" in res
        assert "drawer=supersession" in res["workspace_url"]

        assert "tortoise_supersede_knowledge" in mcp_server._UI_ENRICHED_TOOLS
        ui_meta, ws_url = mcp_server._build_ui_enrichment_sync(
            "tortoise_supersede_knowledge",
            {"old_id": old_id, "new_id": new_id},
            res,
        )
        assert ws_url is not None and "drawer=supersession" in ws_url
        assert ui_meta is not None and ui_meta["band"] == BAND_UNVERIFIED_CHALLENGE

        # Search enrichment: visible caller gets ?drawer=supersession; hidden caller does NOT
        search_payload = {"result": [{"id": old_id, "name": "Auth Gateway v1", "objectKind": "product-strategy:product"}]}
        s_meta_vis, s_url_vis = mcp_server._build_ui_enrichment_sync(
            "tortoise_search_knowledge", {"query": "Auth Gateway"}, search_payload
        )
        assert s_url_vis is not None and "drawer=supersession" in s_url_vis
        assert s_meta_vis is not None and s_meta_vis["kind"] == "contested_supersession"

        with ep_visibility_scope(frozenset({old_id})):
            s_meta_hid, s_url_hid = mcp_server._build_ui_enrichment_sync(
                "tortoise_search_knowledge", {"query": "Auth Gateway"}, search_payload
            )
            assert s_meta_hid is None
            assert s_url_hid is not None and "drawer=supersession" not in s_url_hid
    finally:
        mcp_server._transport_mode.reset(tok_mode)
        mcp_server._current_org_id.reset(tok_org)
        sdk.close()


def test_r1_visibility_stripping_route_non_interference_and_restore_cleanup(tmp_path, monkeypatch):
    """Regression coverage for PR #16720 Cycle-1 review findings:
    - P0: sdk.get_entity(old_id) under ep_visibility_scope strips all SUPERSESSION_STATE_PROPS;
      strip_hidden_supersession_props also strips hidden supersessionTargetId & restricted sources.
    - P1: approve/reject/restore routes return 404 (not 422) for missing IDs, never echo
      hidden cand_id in 404 detail, and restore fails closed when cand_id is hidden.
    - P2: restore_superseded_node clears supersessionTargetId & supersessionSources on nw
      and triggers EP invalidation + _mark_dirty on Point restore; read_visible_supersession_state
      filters fetch_node_grounding through caller visibility.
    """
    from fastapi.testclient import TestClient

    from tortoise import hosted_api as ha
    from tortoise.hosted_api import app, get_current_org_session_ungated
    from tortoise.probabilistic_supersession import (
        SUPERSESSION_STATE_PROPS,
        approve_and_lock_in_supersession,
        fetch_node_grounding,
        read_visible_supersession_state,
        restore_superseded_node,
        strip_hidden_supersession_props,
    )

    db_file = str(tmp_path / "w2c2_r1_reg.db")
    monkeypatch.setenv("TORTOISE_DB_PATH", db_file)
    orig_init = TortoiseSDK.__init__

    def _patched_init(self, *args, **kwargs):
        kwargs["db_path"] = db_file
        return orig_init(self, *args, **kwargs)

    monkeypatch.setattr(ha.TortoiseSDK, "__init__", _patched_init)

    async def _noop_limit(*_a, **_kw):
        return {"allowed": True}

    monkeypatch.setattr(ha, "_check_org_limit_off_loop", _noop_limit)
    monkeypatch.setattr(ha, "_record_write_op", lambda *a, **kw: None)
    monkeypatch.setattr(ha, "_enqueue_dream", lambda *a, **kw: None)

    ns = f"org_w2c2_r1_{tmp_path.name}"
    sdk = TortoiseSDK(db_path=db_file, namespace=ns)

    # 1. P0: raw sdk.get_entity under ep_visibility_scope strips SUPERSESSION_STATE_PROPS
    old_id, _ = _seed_established_spine_object(sdk, "Payments Engine v1")
    new_id = sdk.create_entity("object", "Payments Engine v2", objectKind="product-strategy:product", status="live")["node"]["id"]
    src_new = _attach_source(
        sdk, new_id, "https://chat.example.test/payments-v2", tier="T4", kind="agentSession"
    )
    sdk.supersede_knowledge(old_id, new_id)

    with ep_visibility_scope(frozenset({old_id})):
        raw_entity = sdk.get_entity(old_id)
        node_props = raw_entity.get("node") or raw_entity
        leaked = [k for k in SUPERSESSION_STATE_PROPS if k in node_props]
        assert leaked == [], f"SUPERSESSION_STATE_PROPS leaked on get_entity: {leaked}"

    # strip_hidden_supersession_props covers challenger supersessionTargetId & restricted sources
    challenger_props = {
        "id": new_id,
        "supersessionTargetId": old_id,
        "supersessionBand": BAND_UNVERIFIED_CHALLENGE,
    }
    stripped_target = strip_hidden_supersession_props(
        challenger_props, visible_ids=frozenset({new_id})
    )
    assert "supersessionTargetId" not in stripped_target
    assert "supersessionBand" not in stripped_target

    source_props = {
        "id": old_id,
        "supersessionCandidateId": new_id,
        "supersessionBand": BAND_UNVERIFIED_CHALLENGE,
        "supersessionSources": [{"id": src_new, "tier": "T4"}],
    }
    stripped_src = strip_hidden_supersession_props(
        source_props, visible_ids=frozenset({old_id, new_id})
    )
    assert "supersessionSources" not in stripped_src
    assert "supersessionBand" not in stripped_src

    # 2. P2: fetch_node_grounding respects caller visibility
    unfiltered_g, _ = fetch_node_grounding(sdk._get_proj(), old_id)
    filtered_g, _ = fetch_node_grounding(
        sdk._get_proj(), old_id, vis_set=frozenset({old_id})
    )
    assert filtered_g["score"] < unfiltered_g["score"]
    # Also ensure read_visible_supersession_state runs cleanly under visibility re-eval
    raw_old_props = sdk._get_proj().g.ro_query(
        "MATCH (o:Object {id:$id}) RETURN properties(o)", params={"id": old_id}
    ).result_set[0][0]
    assert read_visible_supersession_state(
        sdk._get_proj(), raw_old_props, visible_ids=frozenset({old_id})
    ) is None

    # 3. P1: HTTP route non-interference (404 vs 422 oracle + no hidden cand_id echo + restore check)
    from tortoise import sense_making_routes as smr

    class _RestrictedVis:
        def __init__(self, allowed):
            self.allowed_ids = frozenset(allowed)

        def allows_node(self, nid):
            return nid in self.allowed_ids

    async def _fake_auth(org, mode, op, graph_id=None):
        scoped = dict(org)
        scoped.setdefault("namespace", ns)
        return scoped, {"can_promote": True, "can_writeback": False}, _RestrictedVis({old_id})

    monkeypatch.setattr(smr, "_authorize_workspace_access", _fake_auth)

    async def _override_org():
        return {"org_id": ns, "namespace": ns, "actor_user_id": "usr_owner", "role": "owner"}

    app.dependency_overrides[get_current_org_session_ungated] = _override_org
    try:
        client = TestClient(app)
        # Missing ID returns 404 (not 422)
        r_missing = client.post("/v1/sense-making/supersessions/does-not-exist-999/approve", json={})
        assert r_missing.status_code == 404, r_missing.text
        # Hidden cand_id returns 404 WITHOUT echoing hidden new_id
        r_app = client.post(f"/v1/sense-making/supersessions/{old_id}/approve", json={})
        assert r_app.status_code == 404, r_app.text
        assert new_id not in r_app.text
        r_rej = client.post(f"/v1/sense-making/supersessions/{old_id}/reject", json={})
        assert r_rej.status_code == 404, r_rej.text
        assert new_id not in r_rej.text
        # Lock in via SDK, then attempt restore with hidden cand_id -> 404, no mutation, no leak
        approve_and_lock_in_supersession(sdk, old_id, new_id=new_id, actor_id="usr_owner")
        r_rest = client.post(f"/v1/sense-making/supersessions/{old_id}/restore", json={})
        assert r_rest.status_code == 404, r_rest.text
        assert new_id not in r_rest.text
        still_superseded = sdk._get_proj().g.ro_query(
            "MATCH (o:Object {id:$id}) RETURN o.status", params={"id": old_id}
        ).result_set[0][0]
        assert still_superseded == "superseded"

        # 4. P2: restore_superseded_node removes supersessionTargetId & supersessionSources on nw
        #    and calls EP invalidate_factor_messages + _mark_dirty on Point restore
        restore_superseded_node(sdk, old_id, actor_id="usr_owner")
        nw_row = sdk._get_proj().g.ro_query(
            "MATCH (nw:Object {id:$id}) "
            "RETURN nw.supersessionTargetId, nw.supersessionSources, nw.supersessionBand",
            params={"id": new_id},
        ).result_set[0]
        assert nw_row == [None, None, None]

        p_old = sdk.create_entity("point", "Old latency budget is 500ms")["node"]["id"]
        p_new = sdk.create_entity("point", "New latency budget is 200ms")["node"]["id"]
        sdk.supersede_knowledge(p_old, p_new)
        invalidated: list[list[str]] = []
        dirty: list[list[str]] = []
        ep_obj = sdk._get_ep()
        orig_inv = ep_obj.invalidate_factor_messages
        orig_dirty = sdk._mark_dirty
        monkeypatch.setattr(ep_obj, "invalidate_factor_messages", lambda ids: (invalidated.append(list(ids)), orig_inv(ids)))
        monkeypatch.setattr(sdk, "_mark_dirty", lambda ids: (dirty.append(list(ids)), orig_dirty(ids)))
        restore_superseded_node(sdk, p_old, actor_id="usr_owner")
        assert any(p_old in batch for batch in invalidated)
        assert any(p_old in batch for batch in dirty)
    finally:
        sdk.close()
        app.dependency_overrides.pop(get_current_org_session_ungated, None)
        for k in list(ha._FALLBACK_KEEPALIVE):
            anchor = ha._FALLBACK_KEEPALIVE.pop(k, None)
            if anchor is not None:
                with contextlib.suppress(Exception):
                    anchor.close()


def test_visibility_projection_ignores_inbound_lock_for_pending_outgoing_challenge(
    tmp_path: Path,
):
    """An inbound approval's supersessionLockedIn on B must not be passed as the
    outgoing approval when re-evaluating B's own restricted pending B->C challenge."""
    from tortoise.probabilistic_supersession import (
        approve_and_lock_in_supersession,
        evaluate_and_record_supersession,
    )

    sdk = TortoiseSDK(
        db_path=str(tmp_path / "inbound_lock_vis.db"),
        namespace="test_inbound_lock_vis",
    )
    try:
        a = sdk.create_entity("object", "Inbound A", objectKind="core:goal", status="live")["node"]["id"]
        b = sdk.create_entity("object", "Inbound B", objectKind="core:goal", status="live")["node"]["id"]
        c = sdk.create_entity("object", "Inbound C", objectKind="core:goal", status="live")["node"]["id"]
        restricted_id = _attach_source(
            sdk, c, "https://secret.example.test/inbound-restricted",
            tier="T4", kind="agentSession",
        )
        for idx in range(1, 4):
            _attach_source(
                sdk, b, f"https://docs.example.test/inbound-{idx}",
                tier="T1", kind="document",
            )
        should_settle, chal = evaluate_and_record_supersession(
            sdk, b, c, label="Object",
            extra_sources=[{"id": "vis-restricted-1", "sourceKind": "agentSession"}],
        )
        assert should_settle is False
        assert chal["band"] == BAND_UNVERIFIED_CHALLENGE

        approve_and_lock_in_supersession(sdk, a, new_id=b, actor_id="u1")
        props_b = sdk._get_proj().g.ro_query(
            "MATCH (b:Object {id:$id}) RETURN properties(b)", params={"id": b}
        ).result_set[0][0]
        assert props_b.get("supersessionLockedIn") is True
        assert props_b.get("supersessionBand") == BAND_UNVERIFIED_CHALLENGE

        vis = _StaticVisibility({b, c})
        assert restricted_id not in vis.allowed_ids
        state = read_visible_supersession_state(sdk._get_proj(), props_b, visibility=vis)
        assert state is None or state["band"] != BAND_SETTLED
    finally:
        sdk.close()
