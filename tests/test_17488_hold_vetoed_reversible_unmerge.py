"""End-to-end coverage for #17488: durable HOLD_VETOED queue + reversible unmerge.

Covers the user-visible behaviours:
1. A HOLD_VETOED entity mention during ``extract_session_v2`` ingestion is
   persisted durably (survives SDK restart) as a Clarify ``entity_hold`` item
   carrying the candidate pair, veto reason, and source quote/span.
2. REST resolves the hold as Merge (records alias) or Keep Separate (creates a
   distinct entity + symmetric ``never_merge`` guard), and Snooze defers it.
3. The guard is respected by ``entity_resolver``/``entity_blocking``: the pair
   is not re-proposed and a re-ingest binds the kept-separate entity.
4. REST Unmerge reverses a merge, restores aliases/edges/provenance, writes the
   guard, refuses a duplicate reversal, and leaves ``check_consistency`` clean.
"""
from __future__ import annotations

import contextlib
import json
import os

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
os.environ.setdefault("RATE_LIMIT_DISABLED", "1")

import pytest
from fastapi.testclient import TestClient

import tortoise.hosted_api as ha
import tortoise.sense_making_routes as smr
from tortoise import extractor_v2 as v2
from tortoise.consistency import check_consistency
from tortoise.entity_hold import persist_entity_holds, write_never_merge_guard
from tortoise.entity_resolver import entity_candidates
from tortoise.hosted_api import (
    TortoiseSDK,
    app,
    get_current_org_session_ungated,
)
from tortoise.memory_consolidation import (
    _is_clarify_item_visible,
    run_consolidation_cycle,
)


def _base_org(org_id: str = "team-17488") -> dict:
    return {
        "org_id": org_id,
        "key_id": "test-17488-key",
        "tier": "pro",
        "graph_id": None,
        "graph_namespace": org_id,
        "scopes": [],
        "legacy_full_access": True,
        "delegation_depth": None,
        "created_by_key_id": None,
        "actor_user_id": "9f2c1a40-0000-4a00-8000-000000000001",
        "max_users": 5,
        "max_graphs": 5,
        "max_points": 10000,
        "max_api_keys": 5,
        "max_sessions": None,
        "membership_role": "owner",
    }


@pytest.fixture
def rest_env(tmp_path, monkeypatch):
    db_file = str(tmp_path / "hold_17488.db")
    log_file = str(tmp_path / "events.jsonl")
    monkeypatch.setenv("TORTOISE_DB_PATH", db_file)
    monkeypatch.setenv("TORTOISE_DASHBOARD_URL", "https://dash.example.test")

    orig_init = TortoiseSDK.__init__

    def _patched_init(self, *args, **kwargs):
        kwargs["db_path"] = db_file
        kwargs.setdefault("event_log_path", log_file)
        return orig_init(self, *args, **kwargs)

    monkeypatch.setattr(ha.TortoiseSDK, "__init__", _patched_init)

    async def _override_org():
        return _base_org()

    async def _noop_limit(*_a, **_kw):
        return {"allowed": True}

    async def _noop_async(*_a, **_kw):
        return None

    monkeypatch.setattr(ha, "_check_org_limit_off_loop", _noop_limit)
    monkeypatch.setattr(ha, "_record_write_op", lambda *a, **kw: None)
    monkeypatch.setattr(ha, "_async_audit", _noop_async)
    monkeypatch.setattr(ha, "_enqueue_dream", lambda *a, **kw: None)

    app.dependency_overrides[get_current_org_session_ungated] = _override_org
    client = TestClient(app)

    def _seed_sdk() -> TortoiseSDK:
        return TortoiseSDK(db_path=db_file, namespace="team-17488")

    try:
        yield client, _seed_sdk, db_file
    finally:
        app.dependency_overrides.pop(get_current_org_session_ungated, None)
        for ns in list(ha._FALLBACK_KEEPALIVE):
            anchor = ha._FALLBACK_KEEPALIVE.pop(ns, None)
            if anchor is not None:
                with contextlib.suppress(Exception):
                    anchor.close()


def _run_hold_extraction(
    sdk: TortoiseSDK,
    monkeypatch: pytest.MonkeyPatch,
    *,
    mention: str,
    kind: str,
    search_entities: list[dict],
    session_id: str,
    turns: list[dict],
    extra_entities: list[dict] | None = None,
) -> dict:
    """Run extract_session_v2 with a fake model until a mention is held."""
    embed = {
        "entities": [{"name": mention, "kind": kind}, *(extra_entities or [])],
        "events": [], "points": [], "operators": [],
        "chain_notes": [], "link_before_create": [],
    }
    empty_gaps = {
        "entities": [], "events": [], "points": [], "operators": [],
        "chain_notes": [], "link_before_create": [],
    }
    target = search_entities[0]["id"] if search_entities else ""

    def responder(system: str, user: str) -> str:
        if "STORY SUMMARIZER" in system:
            return " ".join(str(t.get("content") or "") for t in turns)
        if "GRAPH MAPPER" in system:
            return json.dumps(embed)
        if "GAP REVIEWER" in system:
            return json.dumps(empty_gaps)
        if "ENTITY RESOLUTION" in system:
            return json.dumps({
                "resolutions": [{"name": mention, "resolves_to": target}],
                "new": [],
            })
        raise AssertionError(f"unexpected system prompt: {system[:80]}")

    class _Model:
        def complete(self, *, system: str, user: str) -> str:
            return responder(system, user)

    monkeypatch.setattr(
        v2,
        "search_graph",
        lambda sdk_, embed_list, story, **kw: {
            "mode": "real", "degraded": False, "reason": None,
            "entities": list(search_entities),
            "points": [], "events": [], "queries_run": 4,
            "query_coverage": {
                "derived": {"object": 1, "event": 1, "point": 2},
                "ran": {"object": 1, "event": 1, "point": 2},
                "failed": {"object": 0, "event": 0, "point": 0},
            },
        },
    )
    return v2.extract_session_v2(
        _Model(), turns, sdk=sdk, session_id=session_id
    )


def _open_hold_items(client: TestClient) -> list[dict]:
    r = client.get("/v1/sense-making/entity-holds?limit=50")
    assert r.status_code == 200, r.text
    return r.json()["items"]


def test_hold_vetoed_persists_across_restart_and_resolves_via_rest(
    rest_env, monkeypatch,
):
    client, seed_sdk, _ = rest_env
    sdk = seed_sdk()
    cand = sdk.create_entity(
        "object", "billing v3 ledger", objectKind="core:plan"
    )["node"]["id"]
    turns = [{"role": "user", "content": "We reviewed billing v2 ledger today."}]
    out = _run_hold_extraction(
        sdk, monkeypatch,
        mention="billing v2 ledger", kind="core:plan",
        search_entities=[{"id": cand, "name": "billing v3 ledger", "kind": "core:plan"}],
        session_id="sess-hold-1", turns=turns,
    )
    assert [h["name"] for h in out["resolution_held"]] == ["billing v2 ledger"]
    assert out["resolution_held"][0]["reason"] == v2.HOLD_VETOED
    assert out["resolution_held"][0]["candidates"][0]["id"] == cand
    assert out["stats"]["held_persisted"] == 1
    sdk.close()

    # Restart: a fresh process reads the durable graph, not process memory.
    items = _open_hold_items(client)
    assert len(items) == 1, items
    item = items[0]
    assert item["kind"] == "entity_hold"
    payload = item["payload"]
    assert payload["mention"] == "billing v2 ledger"
    assert payload["hold_reason"] == v2.HOLD_VETOED
    assert payload["candidates"] == [
        {"id": cand, "name": "billing v3 ledger", "kind": "core:plan"}
    ]
    assert "billing v2 ledger" in payload["source_quote"]
    assert payload["source_span"]["start"] == 12
    assert payload["source_span"]["end"] == 29

    # Merge via REST: mention becomes an alias on the existing candidate.
    r = client.post(f"/v1/sense-making/entity-holds/{item['id']}/merge", json={})
    assert r.status_code == 200, r.text
    res = r.json()
    assert res["action"] == "merge"
    assert res["target_id"] == cand
    assert "billing v2 ledger" in res["added_aliases"]
    sdk2 = seed_sdk()
    try:
        aliases = sdk2._get_proj().g.ro_query(
            "MATCH (n:Object {id:$id}) RETURN n.aliases", params={"id": cand}
        ).result_set[0][0]
        assert "billing v2 ledger" in aliases
    finally:
        sdk2.close()
    assert _open_hold_items(client) == []

    # Second hold -> Keep Separate creates a distinct entity + never_merge guard.
    sdk3 = seed_sdk()
    cand2 = sdk3.create_entity(
        "object", "billing v4 ledger", objectKind="core:plan"
    )["node"]["id"]
    out2 = _run_hold_extraction(
        sdk3, monkeypatch,
        mention="billing v5 ledger", kind="core:plan",
        search_entities=[{"id": cand2, "name": "billing v4 ledger", "kind": "core:plan"}],
        session_id="sess-hold-2",
        turns=[{"role": "user", "content": "billing v5 ledger is different."}],
    )
    assert out2["stats"]["held_persisted"] == 1
    sdk3.close()
    items2 = _open_hold_items(client)
    assert len(items2) == 1
    hold2 = items2[0]
    r2 = client.post(
        f"/v1/sense-making/entity-holds/{hold2['id']}/keep-separate", json={}
    )
    assert r2.status_code == 200, r2.text
    kept = r2.json()
    new_id = kept["entity_id"]
    assert new_id != cand2
    assert kept["guarded_pairs"] == [[new_id, cand2]]
    sdk4 = seed_sdk()
    try:
        g = sdk4._get_proj().g
        rows = {
            row[0]: row[1]
            for row in g.ro_query(
                "MATCH (n:Object) WHERE n.id IN $ids "
                "RETURN n.id, n.never_merge_with",
                params={"ids": [new_id, cand2]},
            ).result_set
        }
        assert rows[new_id] == [cand2]
        assert rows[cand2] == [new_id]
        # The guard is respected by the resolver + blocker: the guarded pair
        # is not re-proposed (other unrelated pairs may still surface).
        guarded = {frozenset((new_id, cand2))}
        assert all(
            frozenset((p["candidate_id"], p["existing_id"])) not in guarded
            for p in entity_candidates(g)
        )
        # Re-ingest resolves to the kept-separate entity; no hold reopens.
        out3 = _run_hold_extraction(
            sdk4, monkeypatch,
            mention="billing v5 ledger", kind="core:plan",
            search_entities=[
                {"id": cand2, "name": "billing v4 ledger", "kind": "core:plan"},
                {"id": new_id, "name": "billing v5 ledger", "kind": "core:plan"},
            ],
            session_id="sess-hold-3",
            turns=[{"role": "user", "content": "billing v5 ledger again."}],
        )
        assert out3.get("resolution_held") in (None, [])
        assert out3["resolution"][0]["resolves_to"] == new_id
    finally:
        sdk4.close()
    assert _open_hold_items(client) == []

    # Snooze endpoint defers a still-open hold.
    sdk5 = seed_sdk()
    cand3 = sdk5.create_entity(
        "object", "billing v6 ledger", objectKind="core:plan"
    )["node"]["id"]
    _run_hold_extraction(
        sdk5, monkeypatch,
        mention="billing v7 ledger", kind="core:plan",
        search_entities=[{"id": cand3, "name": "billing v6 ledger", "kind": "core:plan"}],
        session_id="sess-hold-4",
        turns=[{"role": "user", "content": "billing v7 ledger later."}],
    )
    sdk5.close()
    hold3 = _open_hold_items(client)[0]
    rs = client.post(
        f"/v1/sense-making/entity-holds/{hold3['id']}/snooze",
        json={"days": 7, "mute": False},
    )
    assert rs.status_code == 200, rs.text
    assert rs.json()["snoozed_until"]
    assert _open_hold_items(client) == []
    rq = client.get("/v1/sense-making/clarify?limit=10&include_snoozed=true")
    assert rq.status_code == 200
    assert any(it["id"] == hold3["id"] for it in rq.json()["items"])


def test_unmerge_rest_restores_entities_edges_guard_and_consistency(
    rest_env, monkeypatch,
):
    client, seed_sdk, _ = rest_env
    sdk = seed_sdk()
    a_id = sdk.create_entity(
        "object", "Acme Platform Core",
        objectKind="core:plan", aliases=["acme primary"],
    )["node"]["id"]
    b_id = sdk.create_entity(
        "object", "Acme Platform Cores",
        objectKind="core:plan", aliases=["beta variant"],
    )["node"]["id"]
    b_point = sdk.create_entity(
        "point", "Claim attached to candidate before merge",
        pointKind="statement",
    )["node"]["id"]
    sdk.link_entities("aboutObject", b_point, b_id)
    dep_id = sdk.create_entity(
        "object", "Acme Platform Dependent", objectKind="core:plan"
    )["node"]["id"]
    sdk.update_knowledge(dep_id, resolved_from=b_id)
    merged = sdk._approve_merge(b_id, action="merge", target_id=a_id)
    merge_id = merged["merge_id"]
    post_point = sdk.create_entity(
        "point", "Claim added after the merge",
        pointKind="statement",
    )["node"]["id"]
    sdk.link_entities("aboutObject", post_point, a_id)
    sdk.close()

    class _Vis:
        def __init__(self, allowed):
            self.allowed_ids = frozenset(allowed)

        def allows_node(self, entity_id: str) -> bool:
            return entity_id in self.allowed_ids

    # Restricted visibility: receipts naming a hidden merged entity/peer/
    # dependent are omitted from history, and unmerge refuses before mutating.
    orig_vis = smr._resolve_read_visibility
    for allowed, hidden_ref in (
        ({a_id}, b_id),
        ({a_id, b_id}, b_point),
        ({a_id, b_id, b_point}, dep_id),
    ):
        smr._resolve_read_visibility = lambda _org, _a=allowed: _Vis(_a)
        try:
            rv_hist = client.get(f"/v1/sense-making/entities/{a_id}/history")
            assert rv_hist.status_code == 200, rv_hist.text
            hv = rv_hist.json()
            assert hv["merge"]["receipts"] == [], hv["merge"]
            assert hv["merge"]["can_unmerge"] is False
            assert hidden_ref not in rv_hist.text
            rv_un = client.post(
                f"/v1/sense-making/entities/{b_id}/unmerge",
                json={"merge_id": merge_id},
            )
            # The hidden ref is either the requested merged id itself (allowed
            # case only exposes requested id) or an internal peer/dep.
            assert rv_un.status_code in (404, 403), rv_un.text
            if hidden_ref != b_id:
                assert hidden_ref not in rv_un.text
        finally:
            smr._resolve_read_visibility = orig_vis
    # Denied promotion authority on a repointed edge peer refuses BEFORE mutation.
    class _DenyPeer:
        def can_promote(self, entity_id: str) -> bool:
            return entity_id != b_point

    orig_promo = smr._resolve_promotion_authority
    smr._resolve_promotion_authority = lambda _org: _DenyPeer()
    try:
        r_peer_denied = client.post(
            f"/v1/sense-making/entities/{b_id}/unmerge",
            json={"merge_id": merge_id},
        )
        assert r_peer_denied.status_code == 403, r_peer_denied.text
    finally:
        smr._resolve_promotion_authority = orig_promo
    sdk_v = seed_sdk()
    try:
        still = sdk_v._get_proj().g.ro_query(
            "MATCH (n:Object {id:$id}) RETURN n.resolved_from",
            params={"id": b_id},
        ).result_set[0][0]
        assert still == a_id
    finally:
        sdk_v.close()

    r_hist = client.get(f"/v1/sense-making/entities/{b_id}/history")
    assert r_hist.status_code == 200, r_hist.text
    history = r_hist.json()
    assert history["merge"]["can_unmerge"] is True
    assert any(
        rc["merge_id"] == merge_id and not rc.get("reversed")
        for rc in history["merge"]["receipts"]
    )

    r = client.post(
        f"/v1/sense-making/entities/{b_id}/unmerge",
        json={"merge_id": merge_id},
    )
    assert r.status_code == 200, r.text
    rev = r.json()
    assert rev["reversed"] is True
    assert rev["merge_id"] == merge_id
    assert rev["survivor_id"] == a_id
    assert rev["merged_id"] == b_id
    assert rev["merge_receipt"]["reversed"] is True
    assert rev["restored_dependents"] == [dep_id]
    assert sorted(rev["never_merge_guard"]["pair"]) == sorted([a_id, b_id])

    sdk2 = seed_sdk()
    try:
        g = sdk2._get_proj().g
        b_row = g.ro_query(
            "MATCH (n:Object {id:$id}) RETURN n.status, n.resolved_from, n.aliases",
            params={"id": b_id},
        ).result_set[0]
        assert b_row[0] == "live"
        assert b_row[1] is None
        assert "beta variant" in (b_row[2] or [])
        a_aliases = g.ro_query(
            "MATCH (n:Object {id:$id}) RETURN n.aliases", params={"id": a_id}
        ).result_set[0][0]
        assert "beta variant" not in (a_aliases or [])
        assert "acme primary" in (a_aliases or [])
        # Pre-merge edge restored to B; post-merge claim stays on survivor A.
        b_edges = g.ro_query(
            "MATCH (p:Point)-[:aboutObject]->(n:Object {id:$id}) RETURN p.id",
            params={"id": b_id},
        ).result_set
        assert [row[0] for row in b_edges] == [b_point]
        a_edges = g.ro_query(
            "MATCH (p:Point)-[:aboutObject]->(n:Object {id:$id}) RETURN p.id",
            params={"id": a_id},
        ).result_set
        assert [row[0] for row in a_edges] == [post_point]
        dep_from = g.ro_query(
            "MATCH (n:Object {id:$id}) RETURN n.resolved_from",
            params={"id": dep_id},
        ).result_set[0][0]
        assert dep_from == b_id
        # Symmetric guard blocks re-proposal by the resolver/blocker.
        guarded = {frozenset((a_id, b_id))}
        assert all(
            frozenset((p["candidate_id"], p["existing_id"])) not in guarded
            for p in entity_candidates(g)
        )
        result = check_consistency(str(sdk2._event_log_path), sdk2._get_proj())
        assert result["ok"], result.get("divergent_points") or result
    finally:
        sdk2.close()

    r_hist2 = client.get(f"/v1/sense-making/entities/{b_id}/history")
    assert r_hist2.status_code == 200
    h2 = r_hist2.json()
    assert h2["merge"]["can_unmerge"] is False
    assert all(rc.get("reversed") for rc in h2["merge"]["receipts"] if rc.get("merge_id") == merge_id)

    r_dup = client.post(
        f"/v1/sense-making/entities/{b_id}/unmerge",
        json={"merge_id": merge_id},
    )
    assert r_dup.status_code == 409

    # Explicit guard writer is symmetric (used by Keep Separate and Unmerge).
    sdk3 = seed_sdk()
    try:
        guard = write_never_merge_guard(sdk3, a_id, b_id, reason="test")
        assert guard["guarded"] is True
    finally:
        sdk3.close()


def test_hold_merge_and_keep_separate_authorize_before_mutation(rest_env):
    client, seed_sdk, _ = rest_env
    sdk = seed_sdk()
    c1 = sdk.create_entity("object", "Ledger Core A", objectKind="core:plan")["node"]["id"]
    c2 = sdk.create_entity("object", "Ledger Core B", objectKind="core:plan")["node"]["id"]
    c3 = sdk.create_entity("object", "Invoice Core", objectKind="core:plan")["node"]["id"]
    amb = persist_entity_holds(
        sdk,
        [{
            "name": "Ledger Cores",
            "kind": "core:plan",
            "reason": "ambiguous",
            "candidates": [
                {"id": c1, "name": "Ledger Core A", "kind": "core:plan"},
                {"id": c2, "name": "Ledger Core B", "kind": "core:plan"},
            ],
        }],
        session_id="s-amb",
    )["items"][0]["id"]
    single = persist_entity_holds(
        sdk,
        [{
            "name": "Invoice Cores",
            "kind": "core:plan",
            "reason": "vetoed",
            "candidates": [{"id": c3, "name": "Invoice Core", "kind": "core:plan"}],
        }],
        session_id="s-single",
    )["items"][0]["id"]
    sdk.close()

    # Ambiguous hold: no target_id refused BEFORE any mutation.
    r = client.post(f"/v1/sense-making/entity-holds/{amb}/merge", json={})
    assert r.status_code == 422, r.text
    r_bad = client.post(
        f"/v1/sense-making/entity-holds/{amb}/merge", json={"target_id": c3}
    )
    assert r_bad.status_code == 422, r_bad.text
    sdk2 = seed_sdk()
    try:
        for cid in (c1, c2):
            aliases = sdk2._get_proj().g.ro_query(
                "MATCH (n:Object {id:$id}) RETURN n.aliases", params={"id": cid}
            ).result_set[0][0]
            assert "Ledger Cores" not in (aliases or [])
    finally:
        sdk2.close()
    items = {it["id"] for it in _open_hold_items(client)}
    assert amb in items and single in items

    # Explicit target_id resolves the ambiguous hold onto that candidate only.
    r_ok = client.post(
        f"/v1/sense-making/entity-holds/{amb}/merge", json={"target_id": c2}
    )
    assert r_ok.status_code == 200, r_ok.text
    assert r_ok.json()["target_id"] == c2

    # Promotion authority is enforced BEFORE mutation on merge and keep-separate.
    class _DenyPolicy:
        def can_promote(self, entity_id: str) -> bool:
            return False

    monkeypatch_policy = _DenyPolicy()
    orig_promo = smr._resolve_promotion_authority
    smr._resolve_promotion_authority = lambda _org: monkeypatch_policy
    try:
        r_denied = client.post(
            f"/v1/sense-making/entity-holds/{single}/merge", json={}
        )
        assert r_denied.status_code == 403, r_denied.text
        r_kept = client.post(
            f"/v1/sense-making/entity-holds/{single}/keep-separate", json={}
        )
        assert r_kept.status_code == 403, r_kept.text
    finally:
        smr._resolve_promotion_authority = orig_promo
    sdk3 = seed_sdk()
    try:
        g = sdk3._get_proj().g
        aliases = g.ro_query(
            "MATCH (n:Object {id:$id}) RETURN n.aliases", params={"id": c3}
        ).result_set[0][0]
        assert "Invoice Cores" not in (aliases or [])
        assert not g.ro_query(
            "MATCH (n:Object) WHERE n.name = 'Invoice Cores' RETURN n.id"
        ).result_set
    finally:
        sdk3.close()
    assert single in {it["id"] for it in _open_hold_items(client)}


def test_unmerge_requires_survivor_authority_and_preserves_blanket_reject(
    rest_env, monkeypatch,
):
    client, seed_sdk, _ = rest_env
    sdk = seed_sdk()
    a_id = sdk.create_entity(
        "object", "Acme Core", objectKind="core:plan"
    )["node"]["id"]
    b_id = sdk.create_entity(
        "object", "Acme Cores", objectKind="core:plan"
    )["node"]["id"]
    merged = sdk._approve_merge(b_id, action="merge", target_id=a_id)
    merge_id = merged["merge_id"]
    sdk.close()

    class _DenySurvivor:
        def can_promote(self, entity_id: str) -> bool:
            return entity_id == b_id

    orig_promo = smr._resolve_promotion_authority
    smr._resolve_promotion_authority = lambda _org: _DenySurvivor()
    try:
        r_denied = client.post(
            f"/v1/sense-making/entities/{b_id}/unmerge",
            json={"merge_id": merge_id},
        )
        assert r_denied.status_code == 403, r_denied.text
    finally:
        smr._resolve_promotion_authority = orig_promo

    class _HideSurvivor:
        def __init__(self, visible_id):
            self.allowed_ids = frozenset({visible_id})

        def allows_node(self, entity_id: str) -> bool:
            return entity_id in self.allowed_ids

    orig_vis = smr._resolve_read_visibility
    smr._resolve_read_visibility = lambda _org: _HideSurvivor(b_id)
    try:
        r_hidden = client.post(
            f"/v1/sense-making/entities/{b_id}/unmerge",
            json={"merge_id": merge_id},
        )
        assert r_hidden.status_code == 404, r_hidden.text
        assert a_id not in r_hidden.text
        assert b_id in r_hidden.text
    finally:
        smr._resolve_read_visibility = orig_vis
    sdk2 = seed_sdk()
    try:
        b_props = sdk2._get_proj().g.ro_query(
            "MATCH (n:Object {id:$id}) RETURN n.resolved_from, n.merge_receipt",
            params={"id": b_id},
        ).result_set[0]
        assert b_props[0] == a_id
        assert '"reversed":false' in str(b_props[1]) or '"reversed": false' in str(b_props[1])
        # Blanket target-less reject keeps its blanket semantics after a guard.
        z_id = sdk2.create_entity(
            "object", "Blanket Reject Target", objectKind="core:plan"
        )["node"]["id"]
        y_id = sdk2.create_entity(
            "object", "Blanket Reject Other", objectKind="core:plan"
        )["node"]["id"]
        sdk2.update_knowledge(
            z_id, dedup_reviewed="reject", dedup_target_id=None,
            dedup_rejected_targets=[], reviewed=True,
        )
        write_never_merge_guard(sdk2, z_id, y_id, reason="test")
        z_props = sdk2._get_proj().g.ro_query(
            "MATCH (n:Object {id:$id}) RETURN n.never_merge_with, "
            "n.dedup_reviewed, n.dedup_target_id, n.dedup_rejected_targets",
            params={"id": z_id},
        ).result_set[0]
        assert y_id in (z_props[0] or [])
        assert z_props[1] == "reject"
        assert z_props[2] is None
        assert not (z_props[3] or [])
        # Legacy scalar reject target is preserved when folding into the list.
        legacy_target = sdk2.create_entity(
            "object", "Legacy Rejected Target", objectKind="core:plan"
        )["node"]["id"]
        legacy_other = sdk2.create_entity(
            "object", "Legacy Other", objectKind="core:plan"
        )["node"]["id"]
        legacy_id = sdk2.create_entity(
            "object", "Legacy Rejecter", objectKind="core:plan"
        )["node"]["id"]
        sdk2.update_knowledge(
            legacy_id, dedup_reviewed="reject",
            dedup_target_id=legacy_target, reviewed=True,
        )
        write_never_merge_guard(sdk2, legacy_id, legacy_other, reason="test")
        l_props = sdk2._get_proj().g.ro_query(
            "MATCH (n:Object {id:$id}) RETURN n.never_merge_with, "
            "n.dedup_rejected_targets", params={"id": legacy_id},
        ).result_set[0]
        assert legacy_other in (l_props[0] or [])
        assert legacy_target in (l_props[1] or [])
        assert legacy_other in (l_props[1] or [])
    finally:
        sdk2.close()


def test_keep_separate_creates_distinct_entities_without_mutating_existing(rest_env):
    client, seed_sdk, _ = rest_env
    sdk = seed_sdk()
    cand = sdk.create_entity(
        "object", "Acme", objectKind="core:plan"
    )["node"]["id"]
    existing_mention = sdk.create_entity(
        "object", "Omega Mention", objectKind="core:plan",
        aliases=["omega existing"],
    )["node"]["id"]
    other_cand = sdk.create_entity(
        "object", "Omega Cand", objectKind="core:plan"
    )["node"]["id"]
    hold_same = persist_entity_holds(
        sdk,
        [{
            "name": "Acme",
            "kind": "core:goal",
            "reason": "vetoed",
            "candidates": [{"id": cand, "name": "Acme", "kind": "core:plan"}],
        }],
        session_id="s-same",
    )["items"][0]["id"]
    hold_existing = persist_entity_holds(
        sdk,
        [{
            "name": "Omega Mention",
            "kind": "core:plan",
            "reason": "vetoed",
            "candidates": [{"id": other_cand, "name": "Omega Cand", "kind": "core:plan"}],
        }],
        session_id="s-existing",
    )["items"][0]["id"]
    sdk.close()

    r_same = client.post(
        f"/v1/sense-making/entity-holds/{hold_same}/keep-separate", json={}
    )
    assert r_same.status_code == 200, r_same.text
    new_same_id = r_same.json()["entity_id"]
    assert new_same_id != cand

    r_existing = client.post(
        f"/v1/sense-making/entity-holds/{hold_existing}/keep-separate", json={}
    )
    assert r_existing.status_code == 200, r_existing.text
    new_existing_id = r_existing.json()["entity_id"]
    assert new_existing_id != existing_mention
    assert new_existing_id != other_cand

    sdk2 = seed_sdk()
    try:
        g = sdk2._get_proj().g
        cand_kind = g.ro_query(
            "MATCH (n:Object {id:$id}) RETURN n.objectKind, n.never_merge_with",
            params={"id": cand},
        ).result_set[0]
        assert cand_kind[0] == "core:plan"
        assert new_same_id in (cand_kind[1] or [])
        new_same = g.ro_query(
            "MATCH (n:Object {id:$id}) RETURN n.name, n.objectKind, n.subjectKind",
            params={"id": new_same_id},
        ).result_set[0]
        assert new_same[0] == "Acme"
        assert (new_same[1] or new_same[2]) == "core:goal"
        existing_props = g.ro_query(
            "MATCH (n:Object {id:$id}) RETURN n.objectKind, n.never_merge_with, n.aliases",
            params={"id": existing_mention},
        ).result_set[0]
        assert existing_props[0] == "core:plan"
        assert not (existing_props[1] or [])
        assert "omega existing" in (existing_props[2] or [])
        assert other_cand in (
            g.ro_query(
                "MATCH (n:Object {id:$id}) RETURN n.never_merge_with",
                params={"id": new_existing_id},
            ).result_set[0][0] or []
        )
    finally:
        sdk2.close()


def test_hold_visibility_is_anchored_and_fails_closed_when_ref_less(rest_env):
    _client, seed_sdk, _ = rest_env
    sdk = seed_sdk()
    try:
        cand = sdk.create_entity("object", "Hidden Cand", objectKind="core:plan")["node"]["id"]
        sdk._get_proj().g.query(
            "CREATE (p:Point {id: 's-anchor_t0'})"
        )
        ref_less = persist_entity_holds(
            sdk,
            [{
                "name": "Ghost Entity",
                "kind": "core:plan",
                "reason": "disambiguation_undecided",
                "candidates": [],
            }],
            session_id="s-ghost",
        )["items"][0]["id"]
        with_cand = persist_entity_holds(
            sdk,
            [{
                "name": "Hidden Mention",
                "kind": "core:plan",
                "reason": "vetoed",
                "candidates": [{"id": cand, "name": "Hidden Cand", "kind": "core:plan"}],
            }],
            session_id="s-hidden",
        )["items"][0]["id"]
        anchored = persist_entity_holds(
            sdk,
            [{
                "name": "Anchored Ghost",
                "kind": "core:plan",
                "reason": "disambiguation_undecided",
                "candidates": [],
            }],
            session_id="s-anchor",
        )["items"][0]["id"]
        rows = {
            row[0]: row[1]
            for row in sdk._get_proj().g.ro_query(
                "MATCH (c:ConsolidationClarify) WHERE c.id IN $ids "
                "RETURN c.id, properties(c)",
                params={"ids": [ref_less, with_cand, anchored]},
            ).result_set
        }
        from tortoise.memory_consolidation import _hydrate_clarify_row

        class _Policy:
            def __init__(self, allowed):
                self.allowed_ids = frozenset(allowed)

            def allows_node(self, entity_id: str) -> bool:
                return entity_id in self.allowed_ids

        deny = _Policy([])
        item_ghost = _hydrate_clarify_row(rows[ref_less])
        item_hidden = _hydrate_clarify_row(rows[with_cand])
        item_anchored = _hydrate_clarify_row(rows[anchored])
        assert _is_clarify_item_visible(item_ghost, visibility=deny) is False
        assert _is_clarify_item_visible(item_hidden, visibility=deny) is False
        assert _is_clarify_item_visible(item_anchored, visibility=deny) is False
        allow_cand = _Policy([cand])
        assert _is_clarify_item_visible(item_hidden, visibility=allow_cand) is True
        allow_anchor = _Policy(["s-anchor_t0"])
        assert _is_clarify_item_visible(item_anchored, visibility=allow_anchor) is True
    finally:
        sdk.close()


def test_same_spelling_hold_merge_records_kind_acceptance(rest_env, monkeypatch):
    """Merging a same-spelling kind conflict must actually resolve re-ingest."""
    client, seed_sdk, _ = rest_env
    sdk = seed_sdk()
    cand = sdk.create_entity(
        "object", "billing v9 ledger", objectKind="core:plan"
    )["node"]["id"]
    item_id = persist_entity_holds(
        sdk,
        [{
            "name": "billing v9 ledger",
            "kind": "core:Project",
            "reason": "vetoed",
            "candidates": [
                {"id": cand, "name": "billing v9 ledger", "kind": "core:plan"}],
        }],
        session_id="s-same-merge",
    )["items"][0]["id"]
    sdk.close()

    r = client.post(
        f"/v1/sense-making/entity-holds/{item_id}/merge", json={}
    )
    assert r.status_code == 200, r.text
    assert r.json()["added_aliases"] == []
    assert r.json()["accepted_kind"]
    assert _open_hold_items(client) == []

    # The kind acceptance is durable: re-ingest resolves to the candidate.
    sdk2 = seed_sdk()
    try:
        out = _run_hold_extraction(
            sdk2, monkeypatch,
            mention="billing v9 ledger", kind="core:Project",
            search_entities=[
                {"id": cand, "name": "billing v9 ledger", "kind": "core:plan"}],
            session_id="s-same-merge-2",
            turns=[{"role": "user", "content": "billing v9 ledger project view"}],
        )
        assert out.get("resolution_held") in (None, [])
        assert out["resolution"][0]["resolves_to"] == cand
    finally:
        sdk2.close()


def test_never_merge_guard_blocks_merge_execution_and_clarify_proposal(rest_env):
    """A recorded Keep-Separate/Unmerge pair is refused by merge + the queue."""
    _client, seed_sdk, _ = rest_env
    sdk = seed_sdk()
    try:
        primary = sdk.create_entity(
            "object", "Acme Billing Cloud", objectKind="product",
            description="Automated enterprise billing platform",
        )["node"]["id"]
        dup = sdk.create_entity(
            "object", "Acme Billing Cloud Platform", objectKind="product",
            description="Enterprise billing cloud duplicate entry",
        )["node"]["id"]
        sdk.register_source("https://docs.acme.test/billing-spec", "T1")
        sdk.register_source("https://crm.acme.test/enterprise-deals", "T2")
        sdk.link_entities(
            "references", "https://docs.acme.test/billing-spec", primary,
            entity_label="Object")
        sdk.link_entities(
            "references", "https://crm.acme.test/enterprise-deals", primary,
            entity_label="Object")

        before = run_consolidation_cycle(sdk, dry_run=True)
        pair = {primary, dup}
        assert any(
            it["kind"] == "merge_entities" and set(it["entity_ids"]) == pair
            for it in before["clarify_items"]
        ), before["clarify_items"]

        assert write_never_merge_guard(sdk, primary, dup)["guarded"] is True

        after = run_consolidation_cycle(sdk, dry_run=True)
        assert not any(
            it["kind"] == "merge_entities" and set(it["entity_ids"]) == pair
            for it in after["clarify_items"]
        ), after["clarify_items"]

        with pytest.raises(ValueError):
            sdk._approve_merge(dup, action="merge", target_id=primary)
    finally:
        sdk.close()


def test_folded_variant_same_spelling_merge_resolves_reingest(
    rest_env, monkeypatch,
):
    client, seed_sdk, _ = rest_env
    sdk = seed_sdk()
    cand = sdk.create_entity(
        "object", "Acme", objectKind="core:plan"
    )["node"]["id"]
    item_id = persist_entity_holds(
        sdk,
        [{
            "name": "The Acme",
            "kind": "core:Project",
            "reason": "vetoed",
            "candidates": [{"id": cand, "name": "Acme", "kind": "core:plan"}],
        }],
        session_id="s-folded",
    )["items"][0]["id"]
    sdk.close()
    r = client.post(f"/v1/sense-making/entity-holds/{item_id}/merge", json={})
    assert r.status_code == 200, r.text
    assert r.json()["accepted_kind"] == "acme|project"
    sdk2 = seed_sdk()
    try:
        out = _run_hold_extraction(
            sdk2, monkeypatch,
            mention="The Acme", kind="core:Project",
            search_entities=[{"id": cand, "name": "Acme", "kind": "core:plan"}],
            session_id="s-folded-2",
            turns=[{"role": "user", "content": "The Acme project shipped."}],
        )
        assert out.get("resolution_held") in (None, [])
        assert out["resolution"][0]["resolves_to"] == cand
        # Payload must not carry the conflicting mention kind; committing it
        # through the same door must leave the candidate's kind unchanged.
        payload_entities = [
            e for e in (out.get("payload") or {}).get("entities") or []
            if isinstance(e, dict) and str(e.get("name") or "").casefold() == "acme"
        ]
        assert all(str(e.get("kind") or "") != "core:Project" for e in payload_entities), payload_entities
        from tortoise.subject_binding import is_subject_kind

        for e in (out.get("payload") or {}).get("entities") or []:
            if not isinstance(e, dict) or not e.get("name"):
                continue
            ek = str(e.get("kind") or "")
            is_sub = is_subject_kind(ek)
            sdk2.create_entity(
                "subject" if is_sub else "object",
                str(e["name"]),
                **({("subjectKind" if is_sub else "objectKind"): ek} if ek else {}),
            )
        stored_kind = sdk2._get_proj().g.ro_query(
            "MATCH (n:Object {id:$id}) RETURN n.objectKind, n.subjectKind",
            params={"id": cand},
        ).result_set[0]
        assert (stored_kind[0] or stored_kind[1]) == "core:plan"
    finally:
        sdk2.close()


def test_keep_separate_validates_candidates_before_mutating(rest_env):
    client, seed_sdk, _ = rest_env
    sdk = seed_sdk()
    cand = sdk.create_entity(
        "object", "Stale Candidate", objectKind="core:plan"
    )["node"]["id"]
    item_id = persist_entity_holds(
        sdk,
        [{
            "name": "Fresh Keep Entity",
            "kind": "core:plan",
            "reason": "vetoed",
            "candidates": [
                {"id": cand, "name": "Stale Candidate", "kind": "core:plan"},
                {"id": "missing-cand-17488", "name": "Gone", "kind": "core:plan"},
            ],
        }],
        session_id="s-stale",
    )["items"][0]["id"]
    sdk.close()
    r = client.post(
        f"/v1/sense-making/entity-holds/{item_id}/keep-separate", json={}
    )
    assert r.status_code == 422, r.text
    sdk2 = seed_sdk()
    try:
        g = sdk2._get_proj().g
        assert not g.ro_query(
            "MATCH (n:Object) WHERE n.name = 'Fresh Keep Entity' RETURN n.id"
        ).result_set
        cand_guard = g.ro_query(
            "MATCH (n:Object {id:$id}) RETURN n.never_merge_with",
            params={"id": cand},
        ).result_set[0][0]
        assert not (cand_guard or [])
    finally:
        sdk2.close()
    assert item_id in {it["id"] for it in _open_hold_items(client)}


def test_merge_refuses_when_mention_cannot_be_recorded(rest_env):
    """Merge must not resolve a hold when the resolver cannot see the record."""
    client, seed_sdk, _ = rest_env
    sdk = seed_sdk()
    cand = sdk.create_entity(
        "object", "billing v3 ledger", objectKind="core:plan"
    )["node"]["id"]
    full_aliases = [f"billing alias variant {i:02d}" for i in range(16)]
    sdk.update_knowledge(cand, aliases=full_aliases)
    item_id = persist_entity_holds(
        sdk,
        [{
            "name": "billing v99 ledger",
            "kind": "core:plan",
            "reason": "vetoed",
            "candidates": [
                {"id": cand, "name": "billing v3 ledger", "kind": "core:plan"}],
        }],
        session_id="s-cap",
    )["items"][0]["id"]
    sdk.close()

    r = client.post(
        f"/v1/sense-making/entity-holds/{item_id}/merge", json={}
    )
    assert r.status_code == 422, r.text
    assert [it["id"] for it in _open_hold_items(client)] == [item_id]


def test_keep_separate_rolls_back_partial_guards_and_created_entity(
    rest_env, monkeypatch,
):
    import tortoise.entity_hold as eh

    client, seed_sdk, _ = rest_env
    sdk = seed_sdk()
    c1 = sdk.create_entity("object", "Rollback Cand One", objectKind="core:plan")["node"]["id"]
    c2 = sdk.create_entity("object", "Rollback Cand Two", objectKind="core:plan")["node"]["id"]
    sdk._get_proj().g.query(
        "CREATE (:Point {id:$id, never_merge_with:['original']})", params={"id": c1})
    item_id = persist_entity_holds(
        sdk,
        [{
            "name": "Rollback Mention",
            "kind": "core:plan",
            "reason": "vetoed",
            "candidates": [
                {"id": c1, "name": "Rollback Cand One", "kind": "core:plan"},
                {"id": c2, "name": "Rollback Cand Two", "kind": "core:plan"},
            ],
        }],
        session_id="s-rollback",
    )["items"][0]["id"]
    sdk.close()

    real_guard = eh.write_never_merge_guard
    calls = {"n": 0}

    def _fail_second(sdk_, a, b, **kw):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("simulated second guard failure")
        return real_guard(sdk_, a, b, **kw)

    monkeypatch.setattr(eh, "write_never_merge_guard", _fail_second)
    r = client.post(
        f"/v1/sense-making/entity-holds/{item_id}/keep-separate", json={}
    )
    assert r.status_code >= 400, r.text
    sdk2 = seed_sdk()
    try:
        g = sdk2._get_proj().g
        assert g.ro_query(
            "MATCH (p:Point {id:$id}) RETURN p.never_merge_with",
            params={"id": c1}).result_set == [[["original"]]]
        rows = g.ro_query(
            "MATCH (n:Object) WHERE n.name = 'Rollback Mention' RETURN n.id"
        ).result_set
        assert rows == [], rows
        for cid in (c1, c2):
            props = g.ro_query(
                "MATCH (n:Object {id:$id}) RETURN n.never_merge_with, n.dedup_reviewed",
                params={"id": cid},
            ).result_set[0]
            assert not (props[0] or [])
            assert props[1] is None
        hold_status = g.ro_query(
            "MATCH (c:ConsolidationClarify {id:$id}) RETURN c.status",
            params={"id": item_id},
        ).result_set[0][0]
        assert hold_status == "open"
    finally:
        sdk2.close()
    assert item_id in {it["id"] for it in _open_hold_items(client)}


def test_unmerge_and_history_admit_eventid_keyed_peer(rest_env):
    client, seed_sdk, _ = rest_env
    sdk = seed_sdk()
    a_id = sdk.create_entity(
        "object", "Event Peer Survivor", objectKind="core:plan"
    )["node"]["id"]
    b_id = sdk.create_entity(
        "object", "Event Peer Candidate", objectKind="core:plan"
    )["node"]["id"]
    ev_id = sdk.create_entity(
        "event", "Event peer linked to candidate", eventKind="occurrence"
    )["node"]["eventId"]
    g0 = sdk._get_proj().g
    g0.query(
        "MATCH (ev:Event {eventId:$eid}) REMOVE ev.id",
        params={"eid": ev_id},
    )
    g0.query(
        "MATCH (b:Object {id:$bid}), (ev:Event {eventId:$eid}) "
        "CREATE (b)-[:related]->(ev)",
        params={"bid": b_id, "eid": ev_id},
    )
    merged = sdk._approve_merge(b_id, action="merge", target_id=a_id)
    merge_id = merged["merge_id"]
    receipt = sdk._get_proj().g.ro_query(
        "MATCH (n:Object {id:$id}) RETURN n.merge_receipt", params={"id": b_id}
    ).result_set[0][0]
    import json as _json
    rec = _json.loads(receipt) if isinstance(receipt, str) else dict(receipt or {})
    assert any(
        e.get("peer_id_prop") == "eventId" and e.get("peer_id") == ev_id
        for e in rec.get("repointed_edges") or []
    ), rec.get("repointed_edges")
    sdk.close()

    class _Vis:
        def __init__(self, allowed):
            self.allowed_ids = frozenset(allowed)

        def allows_node(self, entity_id: str) -> bool:
            return entity_id in self.allowed_ids

    orig_vis = smr._resolve_read_visibility
    # Peer visibility via its eventId identity keeps the receipt and allows unmerge.
    smr._resolve_read_visibility = lambda _org: _Vis([a_id, b_id, ev_id])
    try:
        rh = client.get(f"/v1/sense-making/entities/{a_id}/history")
        assert rh.status_code == 200, rh.text
        assert rh.json()["merge"]["can_unmerge"] is True, rh.json()["merge"]
        # Peer hidden => receipt omitted and unmerge refused before mutation.
        smr._resolve_read_visibility = lambda _org: _Vis([a_id, b_id])
        rh2 = client.get(f"/v1/sense-making/entities/{a_id}/history")
        assert rh2.json()["merge"]["receipts"] == []
        ru = client.post(
            f"/v1/sense-making/entities/{b_id}/unmerge",
            json={"merge_id": merge_id},
        )
        assert ru.status_code == 404, ru.text
        assert ev_id not in ru.text
    finally:
        smr._resolve_read_visibility = orig_vis
    # Promotion authority is checked on the resolved peer identity too.
    class _DenyPeer:
        def can_promote(self, entity_id: str) -> bool:
            return entity_id != ev_id

    orig_promo = smr._resolve_promotion_authority
    smr._resolve_promotion_authority = lambda _org: _DenyPeer()
    try:
        ru_denied = client.post(
            f"/v1/sense-making/entities/{b_id}/unmerge",
            json={"merge_id": merge_id},
        )
        assert ru_denied.status_code == 403, ru_denied.text
    finally:
        smr._resolve_promotion_authority = orig_promo
    r_ok = client.post(
        f"/v1/sense-making/entities/{b_id}/unmerge",
        json={"merge_id": merge_id},
    )
    assert r_ok.status_code == 200, r_ok.text
    sdk2 = seed_sdk()
    try:
        edges = sdk2._get_proj().g.ro_query(
            "MATCH (b:Object {id:$bid})-[:related]->(ev:Event {eventId:$eid}) RETURN count(*)",
            params={"bid": b_id, "eid": ev_id},
        ).result_set
        assert edges and int(edges[0][0] or 0) == 1
    finally:
        sdk2.close()


def test_ambiguous_alias_collision_hold_carries_colliding_candidates():
    """An alias tie collides entities with different names — both are candidates."""
    from tortoise import extractor_v2 as v2

    ents = [
        {"id": "a1", "name": "Ledger Alpha", "kind": "core:plan",
         "aliases": ["ledger"]},
        {"id": "b1", "name": "Ledger Beta", "kind": "core:plan",
         "aliases": ["ledger"]},
    ]
    res = v2.resolve_entities(
        [{"name": "Ledger", "kind": "core:plan"}],
        {"entities": ents},
        model=None,
    )
    held = res["held"]
    assert [h["name"] for h in held] == ["Ledger"]
    assert held[0]["reason"] == v2.HOLD_AMBIGUOUS
    assert {c["id"] for c in held[0]["candidates"]} == {"a1", "b1"}


def test_stale_resolving_claim_is_reclaimed(rest_env, monkeypatch):
    """A crashed worker leaving status='resolving' cannot strand a hold."""
    client, seed_sdk, _ = rest_env
    sdk = seed_sdk()
    cand = sdk.create_entity(
        "object", "billing v8 ledger", objectKind="core:plan"
    )["node"]["id"]
    item_id = persist_entity_holds(
        sdk,
        [{
            "name": "billing v7 ledger",
            "kind": "core:plan",
            "reason": "vetoed",
            "candidates": [
                {"id": cand, "name": "billing v8 ledger", "kind": "core:plan"}],
        }],
        session_id="s-stale",
    )["items"][0]["id"]
    g = sdk._get_proj().g
    g.query(
        "MATCH (c:ConsolidationClarify {id:$id}) "
        "SET c.status = 'resolving', "
        "    c.updatedAt = '2020-01-01T00:00:00+00:00'",
        params={"id": item_id},
    )
    sdk.close()

    # An expired claim is still LISTED in the human queue without re-ingest.
    assert [it["id"] for it in _open_hold_items(client)] == [item_id]

    # Re-ingesting the same mention re-opens the stale claim in the queue.
    sdk2 = seed_sdk()
    try:
        out = _run_hold_extraction(
            sdk2, monkeypatch, mention="billing v7 ledger", kind="core:plan",
            search_entities=[
                {"id": cand, "name": "billing v8 ledger", "kind": "core:plan"}],
            session_id="s-stale-2",
            turns=[{"role": "user", "content": "billing v7 ledger again"}],
        )
        assert out["stats"]["held_persisted"] == 1
    finally:
        sdk2.close()
    assert [it["id"] for it in _open_hold_items(client)] == [item_id]

    # A stale claim is also reclaimed by merge itself.
    sdk3 = seed_sdk()
    sdk3._get_proj().g.query(
        "MATCH (c:ConsolidationClarify {id:$id}) "
        "SET c.status = 'resolving', "
        "    c.updatedAt = '2020-01-01T00:00:00+00:00'",
        params={"id": item_id},
    )
    sdk3.close()
    r = client.post(f"/v1/sense-making/entity-holds/{item_id}/merge", json={})
    assert r.status_code == 200, r.text
    assert _open_hold_items(client) == []


def test_hold_resolution_hops_retired_candidate_to_live_survivor(rest_env):
    client, seed_sdk, _ = rest_env
    sdk = seed_sdk()
    surv = sdk.create_entity(
        "object", "Live Acme", objectKind="core:plan"
    )["node"]["id"]
    cand = sdk.create_entity(
        "object", "Old Acme", objectKind="core:plan"
    )["node"]["id"]
    merged = sdk._approve_merge(cand, action="merge", target_id=surv)
    assert merged["merge_id"]
    hold_merge = persist_entity_holds(
        sdk,
        [{
            "name": "Acme Variant",
            "kind": "core:plan",
            "reason": "vetoed",
            "candidates": [{"id": cand, "name": "Old Acme", "kind": "core:plan"}],
        }],
        session_id="s-hop-1",
    )["items"][0]["id"]
    hold_keep = persist_entity_holds(
        sdk,
        [{
            "name": "Other Variant",
            "kind": "core:plan",
            "reason": "vetoed",
            "candidates": [{"id": cand, "name": "Old Acme", "kind": "core:plan"}],
        }],
        session_id="s-hop-2",
    )["items"][0]["id"]
    sdk.close()

    r = client.post(
        f"/v1/sense-making/entity-holds/{hold_merge}/merge", json={}
    )
    assert r.status_code == 200, r.text
    assert r.json()["target_id"] == surv
    r2 = client.post(
        f"/v1/sense-making/entity-holds/{hold_keep}/keep-separate", json={}
    )
    assert r2.status_code == 200, r2.text
    kept = r2.json()
    assert kept["never_merge_with"] == [surv]
    assert kept["guarded_pairs"] == [[kept["entity_id"], surv]]

    sdk2 = seed_sdk()
    try:
        g = sdk2._get_proj().g
        surv_aliases = g.ro_query(
            "MATCH (n:Object {id:$id}) RETURN n.aliases", params={"id": surv}
        ).result_set[0][0]
        assert "Acme Variant" in (surv_aliases or [])
        cand_aliases = g.ro_query(
            "MATCH (n:Object {id:$id}) RETURN n.aliases", params={"id": cand}
        ).result_set[0][0]
        assert "Acme Variant" not in (cand_aliases or [])
        assert surv in (
            g.ro_query(
                "MATCH (n:Object {id:$id}) RETURN n.never_merge_with",
                params={"id": kept["entity_id"]},
            ).result_set[0][0] or []
        )
        assert kept["entity_id"] not in (
            g.ro_query(
                "MATCH (n:Object {id:$id}) RETURN n.never_merge_with",
                params={"id": cand},
            ).result_set[0][0] or []
        )
    finally:
        sdk2.close()


def test_merge_rollback_restores_kind_acceptance_on_failure(
    rest_env, monkeypatch,
):
    import tortoise.entity_hold as eh

    client, seed_sdk, _ = rest_env
    sdk = seed_sdk()
    cand = sdk.create_entity(
        "object", "Rollback Merge Acme", objectKind="core:plan"
    )["node"]["id"]
    sdk._get_proj().g.query(
        "CREATE (:Point {id:$id, aliases:['original']})", params={"id": cand})
    item_id = persist_entity_holds(
        sdk,
        [{
            "name": "Rollback Merge Acme",
            "kind": "core:Project",
            "reason": "vetoed",
            "candidates": [
                {"id": cand, "name": "Rollback Merge Acme", "kind": "core:plan"}],
        }],
        session_id="s-rollback-merge",
    )["items"][0]["id"]
    sdk.close()

    def _boom(*_a, **_kw):
        raise RuntimeError("simulated mark failure")

    monkeypatch.setattr(eh, "_mark_hold_resolved", _boom)
    r = client.post(f"/v1/sense-making/entity-holds/{item_id}/merge", json={})
    assert r.status_code >= 400, r.text
    sdk2 = seed_sdk()
    try:
        g = sdk2._get_proj().g
        assert g.ro_query(
            "MATCH (p:Point {id:$id}) RETURN p.aliases",
            params={"id": cand}).result_set == [[["original"]]]
        row = g.ro_query(
            "MATCH (n:Object {id:$id}) RETURN n.aliases, n.acceptedMentionKinds",
            params={"id": cand},
        ).result_set[0]
        assert "Rollback Merge Acme" not in (row[0] or [])
        assert not (row[1] or [])
        status = g.ro_query(
            "MATCH (c:ConsolidationClarify {id:$id}) RETURN c.status",
            params={"id": item_id},
        ).result_set[0][0]
        assert status == "open"
    finally:
        sdk2.close()
    assert item_id in {it["id"] for it in _open_hold_items(client)}


def test_unmerge_refuses_forged_receipt_pointing_at_other_entity(rest_env):
    client, seed_sdk, _ = rest_env
    sdk = seed_sdk()
    surv = sdk.create_entity(
        "object", "Forged Receipt Surv", objectKind="core:plan"
    )["node"]["id"]
    victim = sdk.create_entity(
        "object", "Forged Receipt Victim", objectKind="core:plan"
    )["node"]["id"]
    attacker = sdk.create_entity(
        "object", "Forged Receipt Attacker", objectKind="core:plan"
    )["node"]["id"]
    sdk.update_knowledge(victim, resolved_from=surv, dedup_reviewed="merge")
    forged = {
        "merge_id": "em-forged-17488",
        "merged_id": victim,
        "merged_label": "Object",
        "survivor_id": surv,
        "prior_merged_status": "live",
        "added_aliases": [],
        "added_external_ids": [],
        "repointed_edges": [],
        "repointed_dependents": [],
    }
    sdk._get_proj().g.query(
        "MATCH (n:Object {id:$id}) SET n.merge_receipt = $r",
        params={"id": attacker, "r": json.dumps(forged)},
    )
    sdk.close()

    r = client.post(
        f"/v1/sense-making/entities/{attacker}/unmerge",
        json={"merge_id": "em-forged-17488"},
    )
    assert r.status_code in (404, 409), r.text
    assert victim not in r.text
    sdk2 = seed_sdk()
    try:
        g = sdk2._get_proj().g
        row = g.ro_query(
            "MATCH (n:Object {id:$id}) RETURN n.resolved_from, "
            "n.never_merge_with",
            params={"id": victim},
        ).result_set[0]
        assert row[0] == surv
        assert attacker not in (row[1] or [])
    finally:
        sdk2.close()


def test_hold_resolution_refuses_pipeline_terminal_candidate(rest_env):
    client, seed_sdk, _ = rest_env
    sdk = seed_sdk()
    cand = sdk.create_entity(
        "object", "Terminal Slot Cand", objectKind="core:plan"
    )["node"]["id"]
    sdk.update_knowledge(cand, pipelineSlot="terminal")
    hold_merge = persist_entity_holds(
        sdk,
        [{
            "name": "Terminal Slot Variant",
            "kind": "core:plan",
            "reason": "vetoed",
            "candidates": [
                {"id": cand, "name": "Terminal Slot Cand", "kind": "core:plan"}],
        }],
        session_id="s-term-slot-1",
    )["items"][0]["id"]
    hold_keep = persist_entity_holds(
        sdk,
        [{
            "name": "Terminal Slot Other",
            "kind": "core:plan",
            "reason": "vetoed",
            "candidates": [
                {"id": cand, "name": "Terminal Slot Cand", "kind": "core:plan"}],
        }],
        session_id="s-term-slot-2",
    )["items"][0]["id"]
    sdk.close()

    r1 = client.post(
        f"/v1/sense-making/entity-holds/{hold_merge}/merge", json={}
    )
    assert r1.status_code >= 400, r1.text
    r2 = client.post(
        f"/v1/sense-making/entity-holds/{hold_keep}/keep-separate", json={}
    )
    assert r2.status_code >= 400, r2.text
    sdk2 = seed_sdk()
    try:
        g = sdk2._get_proj().g
        row = g.ro_query(
            "MATCH (n:Object {id:$id}) RETURN n.aliases, n.never_merge_with",
            params={"id": cand},
        ).result_set[0]
        assert "Terminal Slot Variant" not in (row[0] or [])
        assert not (row[1] or [])
    finally:
        sdk2.close()


def test_unmerge_accepts_survivor_addressed_request(rest_env):
    client, seed_sdk, _ = rest_env
    sdk = seed_sdk()
    surv = sdk.create_entity(
        "object", "Survivor Addressed Core", objectKind="core:plan"
    )["node"]["id"]
    cand = sdk.create_entity(
        "object", "Survivor Addressed Variant", objectKind="core:plan"
    )["node"]["id"]
    merged = sdk._approve_merge(cand, action="merge", target_id=surv)
    merge_id = merged["merge_id"]
    sdk.close()

    r = client.post(
        f"/v1/sense-making/entities/{surv}/unmerge",
        json={"merge_id": merge_id},
    )
    assert r.status_code == 200, r.text
    rev = r.json()
    assert rev["reversed"] is True
    assert rev["merged_id"] == cand
    assert rev["survivor_id"] == surv
    sdk2 = seed_sdk()
    try:
        g = sdk2._get_proj().g
        row = g.ro_query(
            "MATCH (n:Object {id:$id}) RETURN n.resolved_from",
            params={"id": cand},
        ).result_set[0]
        assert row[0] is None
    finally:
        sdk2.close()


def test_unmerge_refuses_forged_receipt_naming_attacker_survivor(rest_env):
    client, seed_sdk, _ = rest_env
    sdk = seed_sdk()
    surv = sdk.create_entity(
        "object", "Forged Survivor Real", objectKind="core:plan"
    )["node"]["id"]
    victim = sdk.create_entity(
        "object", "Forged Survivor Victim", objectKind="core:plan"
    )["node"]["id"]
    attacker = sdk.create_entity(
        "object", "Forged Survivor Attacker", objectKind="core:plan"
    )["node"]["id"]
    sdk.update_knowledge(victim, resolved_from=surv, dedup_reviewed="merge")
    forged = {
        "merge_id": "em-forged-surv-17488",
        "merged_id": victim,
        "merged_label": "Object",
        "survivor_id": attacker,
        "prior_merged_status": "live",
        "added_aliases": [],
        "added_external_ids": [],
        "repointed_edges": [],
        "repointed_dependents": [],
    }
    sdk._get_proj().g.query(
        "MATCH (n:Object {id:$id}) SET n.merge_receipt = $r",
        params={"id": attacker, "r": json.dumps(forged)},
    )
    sdk.close()

    r = client.post(
        f"/v1/sense-making/entities/{attacker}/unmerge",
        json={"merge_id": "em-forged-surv-17488"},
    )
    assert r.status_code >= 400, r.text
    sdk2 = seed_sdk()
    try:
        g = sdk2._get_proj().g
        row = g.ro_query(
            "MATCH (n:Object {id:$id}) RETURN n.resolved_from, "
            "n.never_merge_with",
            params={"id": victim},
        ).result_set[0]
        assert row[0] == surv
        assert attacker not in (row[1] or [])
    finally:
        sdk2.close()


def test_unmerge_refuses_unanchored_forged_receipt_on_real_merge(rest_env):
    from tortoise.entity_resolver import get_merge_receipt

    client, seed_sdk, _ = rest_env
    sdk = seed_sdk()
    surv = sdk.create_entity(
        "object", "Anchored Surv Core", objectKind="core:plan",
        aliases=["keep-surv-alias"],
    )["node"]["id"]
    victim = sdk.create_entity(
        "object", "Anchored Victim Variant", objectKind="core:plan"
    )["node"]["id"]
    genuine = sdk._approve_merge(victim, action="merge", target_id=surv)
    genuine_id = genuine["merge_id"]
    attacker = sdk.create_entity(
        "object", "Anchored Forger", objectKind="core:plan"
    )["node"]["id"]
    forged = {
        "merge_id": "em-forged-anchor-17488",
        "merged_id": victim,
        "merged_label": "Object",
        "survivor_id": surv,
        "prior_merged_status": "live",
        "added_aliases": ["keep-surv-alias"],
        "added_external_ids": [],
        "repointed_edges": [],
        "repointed_dependents": [],
    }
    sdk._get_proj().g.query(
        "MATCH (n:Object {id:$id}) SET n.merge_receipt = $r",
        params={"id": attacker, "r": json.dumps(forged)},
    )
    sdk.close()

    r = client.post(
        f"/v1/sense-making/entities/{victim}/unmerge",
        json={"merge_id": "em-forged-anchor-17488"},
    )
    assert r.status_code in (404, 409), r.text
    sdk2 = seed_sdk()
    try:
        g = sdk2._get_proj().g
        row = g.ro_query(
            "MATCH (n:Object {id:$id}) RETURN n.resolved_from, n.aliases",
            params={"id": victim},
        ).result_set[0]
        assert row[0] == surv
        surv_row = g.ro_query(
            "MATCH (n:Object {id:$id}) RETURN n.aliases", params={"id": surv}
        ).result_set[0]
        assert "keep-surv-alias" in (surv_row[0] or [])
        rec = get_merge_receipt(g, merged_id=victim)
        assert rec is not None
        assert rec["merge_id"] == genuine_id
        assert not rec.get("reversed")
    finally:
        sdk2.close()


def test_merge_provenance_props_are_server_managed(rest_env):
    _, seed_sdk, _ = rest_env
    sdk = seed_sdk()
    try:
        entity = sdk.create_entity(
            "object", "Merge Provenance Guarded", objectKind="core:plan"
        )["node"]["id"]
        with pytest.raises(ValueError, match="internal merge provenance"):
            sdk.update_knowledge(entity, merge_receipt=json.dumps({"merge_id": "x"}))
        with pytest.raises(ValueError, match="internal merge provenance"):
            sdk.update_knowledge(entity, merge_history=json.dumps([]))
        with pytest.raises(ValueError, match="internal merge provenance"):
            sdk.update_knowledge(
                entity, props={"merge_receipt": json.dumps({"merge_id": "y"})}
            )
        with pytest.raises(ValueError, match="internal merge provenance"):
            sdk.update_knowledge(
                entity, props={"props": {"merge_receipt": json.dumps(
                    {"merge_id": "deep"})}}
            )
        with pytest.raises(ValueError, match="internal merge provenance"):
            sdk.update_knowledge(
                entity, props={"props": {"props": {"merge_history": json.dumps([])}}}
            )

        class _EvilStr(str):
            def __hash__(self):
                return hash("not-the-merge-key")

            def __eq__(self, other):
                return False

            def __ne__(self, other):
                return True

        with pytest.raises(ValueError, match="internal merge provenance"):
            sdk.update_knowledge(
                entity,
                props={_EvilStr("merge_receipt"): json.dumps({"merge_id": "evil"})},
            )
        with pytest.raises(ValueError, match="internal merge provenance"):
            sdk.create_entity(
                "object", "Evil Key New", objectKind="core:plan",
                props={_EvilStr("merge_receipt"): json.dumps({"merge_id": "evil"})},
            )

        class _RenderStr(str):
            def __new__(cls, content, rendered):
                obj = super().__new__(cls, content)
                obj._rendered = rendered
                return obj

            def __str__(self):
                return self._rendered

        with pytest.raises(ValueError, match="internal merge provenance"):
            sdk.update_knowledge(
                entity,
                props={_RenderStr("harmless", "merge_receipt"):
                       json.dumps({"merge_id": "rendered"})},
            )
        with pytest.raises(ValueError, match="internal merge provenance"):
            sdk.create_entity(
                "object", "Rendered Key New", objectKind="core:plan",
                props={_RenderStr("hello", "merge_history"): json.dumps([])},
            )
        with pytest.raises(ValueError, match="internal merge provenance"):
            sdk.update_knowledge(
                entity,
                props={_RenderStr("harmless", "props"): {
                    "merge_receipt": json.dumps({"merge_id": "nested-render"})}},
            )
        with pytest.raises(ValueError, match="internal merge provenance"):
            sdk.create_entity(
                "object", "Forged Provenance New", objectKind="core:plan",
                merge_receipt=json.dumps({"merge_id": "x"}),
            )
    finally:
        sdk.close()


def test_ambiguous_alias_hold_merge_resolves_future_ingest(rest_env):
    client, seed_sdk, _ = rest_env
    sdk = seed_sdk()
    alpha = sdk.create_entity(
        "object", "Ledger Alpha", objectKind="core:plan", aliases=["ledger"]
    )["node"]["id"]
    beta = sdk.create_entity(
        "object", "Ledger Beta", objectKind="core:plan", aliases=["ledger"]
    )["node"]["id"]
    item_id = persist_entity_holds(
        sdk,
        [{
            "name": "Ledger",
            "kind": "core:plan",
            "reason": "ambiguous",
            "candidates": [
                {"id": alpha, "name": "Ledger Alpha", "kind": "core:plan"},
                {"id": beta, "name": "Ledger Beta", "kind": "core:plan"},
            ],
        }],
        session_id="s-amb-alias",
    )["items"][0]["id"]
    sdk.close()

    r = client.post(
        f"/v1/sense-making/entity-holds/{item_id}/merge",
        json={"target_id": alpha},
    )
    assert r.status_code == 200, r.text
    assert r.json()["target_id"] == alpha
    assert r.json()["accepted_kind"] == "ledger|plan"

    sdk2 = seed_sdk()
    try:
        accepted = sdk2._get_proj().g.ro_query(
            "MATCH (n:Object {id:$id}) RETURN n.acceptedMentionKinds",
            params={"id": alpha},
        ).result_set[0][0]
        assert "ledger|plan" in (accepted or [])
    finally:
        sdk2.close()

    res = v2.resolve_entities(
        [{"name": "Ledger", "kind": "core:plan"}],
        {"entities": [
            {"id": alpha, "name": "Ledger Alpha", "kind": "core:plan",
             "aliases": ["ledger"]},
            {"id": beta, "name": "Ledger Beta", "kind": "core:plan",
             "aliases": ["ledger"]},
        ]},
        model=None,
        facts={
            alpha: {"accepted_mention_kinds": ["ledger|plan"]},
            beta: {"accepted_mention_kinds": []},
        },
    )
    assert res["held"] == []
    assert res["records"][0]["resolves_to"] == alpha


def test_folded_ambiguous_hold_merge_preference_resolves_future_ingest():
    res = v2.resolve_entities(
        [{"name": "the plan-doc", "kind": "core:plan"}],
        {"entities": [
            {"id": "a-folded", "name": "Plan Doc", "kind": "core:plan"},
            {"id": "b-folded", "name": "plan_doc", "kind": "core:plan"},
        ]},
        model=None,
        facts={
            "a-folded": {"accepted_mention_kinds": ["plan doc|plan"]},
            "b-folded": {"accepted_mention_kinds": []},
        },
    )
    assert res["held"] == []
    assert res["records"][0]["resolves_to"] == "a-folded"


def test_merge_propagates_guards_and_accepted_preferences_and_reverse_restores(
    rest_env,
):
    _, seed_sdk, _ = rest_env
    sdk = seed_sdk()
    try:
        a_id = sdk.create_entity(
            "object", "Guarded Alpha", objectKind="core:plan"
        )["node"]["id"]
        b_id = sdk.create_entity(
            "object", "Guarded Beta", objectKind="core:plan"
        )["node"]["id"]
        c_id = sdk.create_entity(
            "object", "Guarded Gamma", objectKind="core:plan"
        )["node"]["id"]
        d_id = sdk.create_entity(
            "object", "Guarded Delta", objectKind="core:plan"
        )["node"]["id"]
        write_never_merge_guard(sdk, a_id, b_id, reason="keep-separate")
        write_never_merge_guard(sdk, a_id, d_id, reason="keep-separate")
        write_never_merge_guard(sdk, c_id, d_id, reason="keep-separate")
        sdk.update_knowledge(a_id, acceptedMentionKinds=["acme|project"])
        merged = sdk._approve_merge(a_id, action="merge", target_id=c_id)
        g = sdk._get_proj().g

        def _props(eid):
            row = g.ro_query(
                "MATCH (n:Object {id:$id}) RETURN n.never_merge_with, "
                "n.acceptedMentionKinds", params={"id": eid}
            ).result_set[0]
            return row[0] or [], row[1] or []

        c_guard, c_acc = _props(c_id)
        assert b_id in c_guard
        assert "acme|project" in c_acc
        b_guard, _ = _props(b_id)
        assert c_id in b_guard
        assert a_id not in b_guard
        with pytest.raises(ValueError):
            sdk._approve_merge(b_id, action="merge", target_id=c_id)
        with pytest.raises(ValueError):
            sdk._approve_merge(c_id, action="merge", target_id=b_id)

        sdk._reverse_entity_merge(
            merged_id=a_id, merge_id=merged["merge_id"])
        c_guard2, c_acc2 = _props(c_id)
        assert b_id not in c_guard2
        assert "acme|project" not in c_acc2
        b_guard2, _ = _props(b_id)
        assert a_id in b_guard2
        assert c_id not in b_guard2
        a_guard, a_acc = _props(a_id)
        assert b_id in a_guard
        assert "acme|project" in a_acc
        d_guard, _ = _props(d_id)
        assert a_id in d_guard and c_id in d_guard
        assert d_guard.count(c_id) == 1
    finally:
        sdk.close()


def test_hold_merge_refuses_conflicting_accepted_preference(rest_env):
    client, seed_sdk, _ = rest_env
    sdk = seed_sdk()
    x_id = sdk.create_entity(
        "object", "Shared Mention X", objectKind="core:plan"
    )["node"]["id"]
    y_id = sdk.create_entity(
        "object", "Shared Mention Y", objectKind="core:plan"
    )["node"]["id"]
    sdk.update_knowledge(x_id, acceptedMentionKinds=["shared|plan"])
    item_id = persist_entity_holds(
        sdk,
        [{
            "name": "Shared",
            "kind": "core:plan",
            "reason": "ambiguous",
            "candidates": [
                {"id": x_id, "name": "Shared Mention X", "kind": "core:plan"},
                {"id": y_id, "name": "Shared Mention Y", "kind": "core:plan"},
            ],
        }],
        session_id="s-conflict-pref",
    )["items"][0]["id"]
    sdk.close()

    r = client.post(
        f"/v1/sense-making/entity-holds/{item_id}/merge",
        json={"target_id": y_id},
    )
    assert r.status_code == 422, r.text
    sdk2 = seed_sdk()
    try:
        row = sdk2._get_proj().g.ro_query(
            "MATCH (n:Object {id:$id}) RETURN n.acceptedMentionKinds",
            params={"id": y_id},
        ).result_set[0][0]
        assert "shared|plan" not in (row or [])
    finally:
        sdk2.close()
    assert item_id in {it["id"] for it in _open_hold_items(client)}


def test_conflicting_accepted_exact_names_resolve_ambiguous():
    res = v2.resolve_entities(
        [{"name": "Twin", "kind": "core:plan"}],
        {"entities": [
            {"id": "t1", "name": "Twin", "kind": "core:plan"},
            {"id": "t2", "name": "Twin", "kind": "core:plan"},
        ]},
        model=None,
        facts={
            "t1": {"accepted_mention_kinds": ["twin|plan"]},
            "t2": {"accepted_mention_kinds": ["twin|plan"]},
        },
    )
    assert res["map"] == {}
    assert [h["name"] for h in res["held"]] == ["Twin"]


def test_merge_history_and_unmerge_hide_guard_partner(rest_env):
    client, seed_sdk, _ = rest_env
    sdk = seed_sdk()
    a_id = sdk.create_entity(
        "object", "Vis Guard A", objectKind="core:plan"
    )["node"]["id"]
    b_id = sdk.create_entity(
        "object", "Vis Guard B", objectKind="core:plan"
    )["node"]["id"]
    c_id = sdk.create_entity(
        "object", "Vis Guard C", objectKind="core:plan"
    )["node"]["id"]
    h_id = sdk.create_entity(
        "object", "Vis Guard Hidden", objectKind="core:plan"
    )["node"]["id"]
    write_never_merge_guard(sdk, a_id, b_id, reason="keep-separate")
    write_never_merge_guard(sdk, c_id, h_id, reason="keep-separate")
    merged = sdk._approve_merge(a_id, action="merge", target_id=c_id)
    sdk.close()

    class _Vis:
        def allows_node(self, entity_id: str) -> bool:
            return entity_id in {a_id, c_id}

    orig_vis = smr._resolve_read_visibility
    smr._resolve_read_visibility = lambda _org: _Vis()
    try:
        rh = client.get(f"/v1/sense-making/entities/{c_id}/history")
        assert rh.status_code == 200, rh.text
        assert b_id not in rh.text
        assert h_id not in rh.text
        ru = client.post(
            f"/v1/sense-making/entities/{a_id}/unmerge",
            json={"merge_id": merged["merge_id"]},
        )
        assert ru.status_code == 404, ru.text
        assert b_id not in ru.text
        assert h_id not in ru.text
    finally:
        smr._resolve_read_visibility = orig_vis

    # With the guard partner visible and ONLY the survivor's prior guard hidden,
    # the prior_survivor_never_merge admission is the sole gate on that id — its
    # revert would let the unmerge reverse the merge and echo the hidden id.
    class _VisPartnerVisible:
        def allows_node(self, entity_id: str) -> bool:
            return entity_id in {a_id, b_id, c_id}

    smr._resolve_read_visibility = lambda _org: _VisPartnerVisible()
    try:
        ru2 = client.post(
            f"/v1/sense-making/entities/{a_id}/unmerge",
            json={"merge_id": merged["merge_id"]},
        )
        assert ru2.status_code == 404, ru2.text
        assert h_id not in ru2.text
    finally:
        smr._resolve_read_visibility = orig_vis

    sdk2 = seed_sdk()
    try:
        g = sdk2._get_proj().g
        row = g.ro_query(
            "MATCH (n:Object {id:$id}) RETURN n.resolved_from, n.never_merge_with",
            params={"id": a_id},
        ).result_set[0]
        assert row[0] == c_id
        b_guard = g.ro_query(
            "MATCH (n:Object {id:$id}) RETURN n.never_merge_with",
            params={"id": b_id},
        ).result_set[0][0]
        assert c_id in (b_guard or [])
    finally:
        sdk2.close()


def test_unmerge_response_redacts_hidden_post_merge_guard_ids(rest_env):
    client, seed_sdk, _ = rest_env
    sdk = seed_sdk()
    a_id = sdk.create_entity(
        "object", "Redact Guard A", objectKind="core:plan"
    )["node"]["id"]
    c_id = sdk.create_entity(
        "object", "Redact Guard C", objectKind="core:plan"
    )["node"]["id"]
    h_id = sdk.create_entity(
        "object", "Redact Guard Hidden", objectKind="core:plan"
    )["node"]["id"]
    merged = sdk._approve_merge(a_id, action="merge", target_id=c_id)
    write_never_merge_guard(sdk, c_id, h_id, reason="post-merge")
    sdk.close()

    class _Vis:
        def allows_node(self, entity_id: str) -> bool:
            return entity_id in {a_id, c_id}

    orig_vis = smr._resolve_read_visibility
    smr._resolve_read_visibility = lambda _org: _Vis()
    try:
        r = client.post(
            f"/v1/sense-making/entities/{a_id}/unmerge",
            json={"merge_id": merged["merge_id"]},
        )
        assert r.status_code == 200, r.text
        assert h_id not in r.text
        body = r.json()
        guard = body.get("never_merge_guard") or {}
        stored = guard.get("never_merge_with") or {}
        assert h_id not in (stored.get(c_id) or [])
        assert a_id in (stored.get(c_id) or [])
    finally:
        smr._resolve_read_visibility = orig_vis


def test_batch_accept_gates_merge_guard_partners(rest_env):
    """Clarify batch-accept admits the pair's guard partners before merging."""
    client, seed_sdk, _ = rest_env
    sdk = seed_sdk()
    try:
        primary = sdk.create_entity(
            "object", "Acme Billing Cloud", objectKind="product",
            description="Automated enterprise billing platform",
        )["node"]["id"]
        dup = sdk.create_entity(
            "object", "Acme Billing Cloud Platform", objectKind="product",
            description="Enterprise billing cloud duplicate entry",
        )["node"]["id"]
        hidden = sdk.create_entity(
            "object", "Hidden Guard Partner", objectKind="product",
        )["node"]["id"]
        sdk.register_source("https://docs.acme.test/billing-spec-ba", "T1")
        sdk.register_source("https://crm.acme.test/enterprise-deals-ba", "T2")
        sdk.link_entities(
            "references", "https://docs.acme.test/billing-spec-ba", primary,
            entity_label="Object")
        sdk.link_entities(
            "references", "https://crm.acme.test/enterprise-deals-ba", primary,
            entity_label="Object")
        cycle = run_consolidation_cycle(sdk)
        item = next(
            it for it in cycle["clarify_items"]
            if it["kind"] == "merge_entities"
            and set(it["entity_ids"]) == {primary, dup}
        )
        # The candidate guards a hidden third entity the caller cannot see.
        write_never_merge_guard(sdk, dup, hidden, reason="keep-separate")
    finally:
        sdk.close()

    class _Vis:
        def allows_node(self, entity_id: str) -> bool:
            return entity_id in {primary, dup}

    orig_vis = smr._resolve_read_visibility
    smr._resolve_read_visibility = lambda _org: _Vis()
    try:
        r = client.post(
            "/v1/sense-making/clarify/batch-accept",
            json={"item_ids": [item["id"]], "min_confidence": 0.0},
        )
        assert r.status_code == 404, r.text
        assert hidden not in r.text
    finally:
        smr._resolve_read_visibility = orig_vis

    sdk2 = seed_sdk()
    try:
        row = sdk2._get_proj().g.ro_query(
            "MATCH (n:Object {id:$id}) RETURN n.resolved_from",
            params={"id": dup},
        ).result_set[0]
        assert row[0] is None
    finally:
        sdk2.close()


def test_unmerge_error_does_not_echo_hidden_resolved_from(rest_env):
    client, seed_sdk, _ = rest_env
    sdk = seed_sdk()
    a_id = sdk.create_entity(
        "object", "Hop Leak A", objectKind="core:plan"
    )["node"]["id"]
    b_id = sdk.create_entity(
        "object", "Hop Leak B", objectKind="core:plan"
    )["node"]["id"]
    c_id = sdk.create_entity(
        "object", "Hop Leak Hidden C", objectKind="core:plan"
    )["node"]["id"]
    m1 = sdk._approve_merge(a_id, action="merge", target_id=b_id)
    sdk._approve_merge(b_id, action="merge", target_id=c_id)
    sdk.close()

    class _Vis:
        def allows_node(self, entity_id: str) -> bool:
            return entity_id in {a_id, b_id}

    orig_vis = smr._resolve_read_visibility
    smr._resolve_read_visibility = lambda _org: _Vis()
    try:
        r = client.post(
            f"/v1/sense-making/entities/{a_id}/unmerge",
            json={"merge_id": m1["merge_id"]},
        )
        assert r.status_code >= 400, r.text
        assert c_id not in r.text
    finally:
        smr._resolve_read_visibility = orig_vis


def test_batch_accept_gates_merge_incident_edge_peers(rest_env):
    client, seed_sdk, _ = rest_env
    sdk = seed_sdk()
    try:
        primary = sdk.create_entity(
            "object", "Beta Billing Cloud", objectKind="product",
            description="Automated enterprise billing platform",
        )["node"]["id"]
        dup = sdk.create_entity(
            "object", "Beta Billing Cloud Platform", objectKind="product",
            description="Enterprise billing cloud duplicate entry",
        )["node"]["id"]
        hidden = sdk.create_entity(
            "object", "Edge Peer Hidden", objectKind="product",
        )["node"]["id"]
        sdk.link_entities("related", dup, hidden)
        sdk.register_source("https://docs.beta.test/billing-spec", "T1")
        sdk.register_source("https://crm.beta.test/enterprise-deals", "T2")
        sdk.link_entities(
            "references", "https://docs.beta.test/billing-spec", primary,
            entity_label="Object")
        sdk.link_entities(
            "references", "https://crm.beta.test/enterprise-deals", primary,
            entity_label="Object")
        cycle = run_consolidation_cycle(sdk)
        item = next(
            it for it in cycle["clarify_items"]
            if it["kind"] == "merge_entities"
            and set(it["entity_ids"]) == {primary, dup}
        )
    finally:
        sdk.close()

    class _Vis:
        def allows_node(self, entity_id: str) -> bool:
            return entity_id in {primary, dup}

    orig_vis = smr._resolve_read_visibility
    smr._resolve_read_visibility = lambda _org: _Vis()
    try:
        r = client.post(
            "/v1/sense-making/clarify/batch-accept",
            json={"item_ids": [item["id"]], "min_confidence": 0.0},
        )
        assert r.status_code == 404, r.text
        assert hidden not in r.text
    finally:
        smr._resolve_read_visibility = orig_vis

    sdk2 = seed_sdk()
    try:
        row = sdk2._get_proj().g.ro_query(
            "MATCH (n:Object {id:$id}) RETURN n.resolved_from",
            params={"id": dup},
        ).result_set[0]
        assert row[0] is None
    finally:
        sdk2.close()


def test_unmerge_respects_ambient_ep_visibility_of_addressed_entity(rest_env):
    from tortoise.ep_visibility import ep_visibility_scope

    client, seed_sdk, _ = rest_env
    sdk = seed_sdk()
    a_id = sdk.create_entity(
        "object", "EP Hidden Merged A", objectKind="core:plan"
    )["node"]["id"]
    b_id = sdk.create_entity(
        "object", "EP Visible Surv B", objectKind="core:plan"
    )["node"]["id"]
    merged = sdk._approve_merge(a_id, action="merge", target_id=b_id)
    sdk.close()

    orig_vis = smr._resolve_read_visibility
    smr._resolve_read_visibility = lambda _org: None
    try:
        with ep_visibility_scope(frozenset({b_id})):
            r = client.post(
                f"/v1/sense-making/entities/{a_id}/unmerge",
                json={"merge_id": merged["merge_id"]},
            )
    finally:
        smr._resolve_read_visibility = orig_vis
    assert r.status_code == 404, r.text
    sdk2 = seed_sdk()
    try:
        row = sdk2._get_proj().g.ro_query(
            "MATCH (n:Object {id:$id}) RETURN n.resolved_from",
            params={"id": a_id},
        ).result_set[0]
        assert row[0] == b_id
    finally:
        sdk2.close()


def _guard_ids(sdk, eid):
    return set(sdk._get_proj().g.ro_query(
        "MATCH (n:Object {id:$id}) RETURN n.never_merge_with",
        params={"id": eid},
    ).result_set[0][0] or [])


def test_clarify_merge_history_undo_restores_exact_mention(rest_env):
    client, seed_sdk, _ = rest_env
    sdk = seed_sdk()
    target, other = [
        sdk.create_entity("object", name, objectKind="core:plan",
                          aliases=["existing alias"])["node"]["id"]
        for name in ("Ledger Service", "Other Service")
    ]
    point = sdk.create_entity("point", "Existing ledger claim",
                              pointKind="statement")["node"]["id"]
    sdk.link_entities("aboutObject", point, target)
    hold = persist_entity_holds(sdk, [{
        "name": "Ledger Services", "kind": "core:Project",
        "candidates": [{"id": target}, {"id": other}],
    }], session_id="ledger-session")["items"][0]["id"]
    sdk.close()

    response = client.post(f"/v1/sense-making/entity-holds/{hold}/merge",
                           json={"target_id": target})
    assert response.status_code == 200, response.text
    merged = response.json()
    history = client.get(f"/v1/sense-making/entities/{target}/history").json()["merge"]
    assert history["can_unmerge"]
    receipt, = history["receipts"]
    assert receipt["merge_id"] == merged["merge_id"]
    assert receipt["hold_item_id"] == hold
    assert receipt["added_aliases"] == ["Ledger Services"]
    assert receipt["added_accepted_mentions"] == [merged["accepted_kind"]]
    restored = receipt["merged_id"]
    result = client.post(f"/v1/sense-making/entities/{target}/unmerge",
                         json={"merge_id": receipt["merge_id"]})
    assert result.status_code == 200, result.text
    assert result.json()["merged_id"] == restored
    sdk = seed_sdk()
    try:
        g = sdk._get_proj().g
        assert g.ro_query(
            "MATCH (n:Object {id:$id}) RETURN n.name, n.objectKind, n.resolved_from",
            params={"id": restored},
        ).result_set[0] == ["Ledger Services", "core:Project", None]
        row = g.ro_query(
            "MATCH (p:Point)-[:aboutObject]->(n:Object {id:$id}) "
            "RETURN p.id, n.aliases, n.acceptedMentionKinds", params={"id": target},
        ).result_set[0]
        assert row[:2] == [point, ["existing alias"]]
        assert not row[2]
        assert _guard_ids(sdk, target) == {restored}
        assert _guard_ids(sdk, restored) == {target}
    finally:
        sdk.close()


@pytest.mark.parametrize("first", [0, 1])
def test_shared_guard_survives_until_last_unmerge(rest_env, first):
    _, seed_sdk, _ = rest_env
    sdk = seed_sdk()
    try:
        a, b, c, d = [
            sdk.create_entity("object", f"Guard owner {x}", objectKind="core:plan")["node"]["id"]
            for x in "ABCD"
        ]
        sources = [a, d]
        for source in sources:
            write_never_merge_guard(sdk, source, b)
        for source in sources:
            sdk._approve_merge(source, action="merge", target_id=c)
        sdk._reverse_entity_merge(sources[first])
        with pytest.raises(ValueError, match="never-merge"):
            sdk._approve_merge(b, action="merge", target_id=c)
        assert b in _guard_ids(sdk, c)
        assert _guard_ids(sdk, b) == {c, sources[first]}
        sdk._reverse_entity_merge(sources[1 - first])
        assert b not in _guard_ids(sdk, c)
        assert _guard_ids(sdk, b) == {a, d}
    finally:
        sdk.close()


@pytest.mark.parametrize("fail_at", [1, 2])
def test_unmerge_retries_each_guard_write(rest_env, monkeypatch, fail_at):
    client, seed_sdk, _ = rest_env
    sdk = seed_sdk()
    a, b = [
        sdk.create_entity("object", name, objectKind="core:plan")["node"]["id"]
        for name in ("Retry candidate", "Retry survivor")
    ]
    mid = sdk._approve_merge(a, action="merge", target_id=b)["merge_id"]
    sdk.close()
    original = TortoiseSDK._update_merge_entity
    writes = []

    def inject(self, eid, *args, **kwargs):
        if "never_merge_with" in kwargs:
            writes.append(eid)
            if len(writes) == fail_at:
                raise RuntimeError("guard write unavailable")
        return original(self, eid, *args, **kwargs)

    url = f"/v1/sense-making/entities/{b}/unmerge"
    with monkeypatch.context() as patch:
        patch.setattr(TortoiseSDK, "_update_merge_entity", inject)
        failed = client.post(url, json={"merge_id": mid})
        assert failed.status_code >= 400
        assert writes == [b, a][:fail_at]
    retry = client.post(url, json={"merge_id": mid})
    assert retry.status_code == 200, retry.text
    assert retry.json()["merge_receipt"]["reversed"] is True
    assert client.post(url, json={"merge_id": mid}).status_code == 409
    sdk = seed_sdk()
    try:
        assert _guard_ids(sdk, a) == {b}
        assert _guard_ids(sdk, b) == {a}
    finally:
        sdk.close()


def test_grouped_hold_keeps_distinct_session_provenance(rest_env):
    client, seed_sdk, _ = rest_env
    sdk = seed_sdk()
    for session in ("first", "second", "second"):
        sdk._get_proj().g.query("MERGE (p:Point {id:$id})", params={"id": session + "_t0"})
        persist_entity_holds(sdk, [{"name": "Ledger", "kind": "core:plan"}],
                             session_id=session, source_turns=[f"{session} Ledger"])
    sdk.close()
    item, = _open_hold_items(client)
    assert set(item["source_ids"]) == {"first_t0", "second_t0"}
    occurrences = item["payload"]["occurrences"]
    assert [(o["session_id"], o["source_ids"], o["source_quote"],
             o["source_span"]["start"]) for o in occurrences] == [
        ("first", ["first_t0"], "first Ledger", 6),
        ("second", ["second_t0"], "second Ledger", 7),
    ]


def test_same_name_hold_persistence_is_per_kind_and_candidates(rest_env, monkeypatch):
    import tortoise.memory_consolidation as consolidation

    _, seed_sdk, _ = rest_env
    sdk = seed_sdk()
    candidates = [
        sdk.create_entity("object", f"Target {x}", objectKind="core:plan")["node"]["id"]
        for x in "AB"
    ]
    holds = [
        {"name": "Ledger", "kind": kind, "reason": v2.HOLD_VETOED,
         "candidates": [{"id": cid}]}
        for cid, kind in zip(candidates, ("core:plan", "core:Project"), strict=True)
    ]
    monkeypatch.setattr(v2, "resolve_entities", lambda *a, **kw: {"held": holds})
    original = consolidation._upsert_clarify_item

    def fail_one(*args, **kwargs):
        if kwargs["entity_ids"] == [candidates[1]]:
            raise RuntimeError("unavailable")
        return original(*args, **kwargs)

    monkeypatch.setattr(consolidation, "_upsert_clarify_item", fail_one)
    try:
        out = _run_hold_extraction(
            sdk, monkeypatch, mention="Ledger", kind="core:plan",
            extra_entities=[{"name": "Ledger", "kind": "core:Project"}],
            search_entities=[{"id": candidates[0], "name": "Target A", "kind": "core:plan"}],
            session_id="homonyms", turns=[{"role": "user", "content": "Ledger"}],
        )
        assert out["stats"]["held_persisted"] == 1
        success, failure = out["held_persistence"]["items"]
        assert "error" in failure
        held = [r for r in out["held"] if r["kind"] == "entity"]
        assert len(held) == 2
        assert sum(r["persisted"] for r in held) == 1
        by_kind = {r["mention_kind"]: r for r in held}
        assert by_kind["core:plan"]["hold_item_id"] == success["id"]
        assert by_kind["core:plan"]["candidate_ids"] == [candidates[0]]
        assert by_kind["core:Project"]["candidate_ids"] == [candidates[1]]
        assert not by_kind["core:Project"].get("hold_item_id")
    finally:
        sdk.close()


def test_kindless_withheld_hold_reports_its_persisted_item(rest_env, monkeypatch):
    """A withheld spelling held with NO resolved kind reports persisted=True.

    The `entities_unresolved` / fold-withheld arm appends its hold with
    ``kind: ""`` (S3 never resolved a kind), while the reported
    ``result["held"]`` record carries the entity's gate kind. Match them on the
    hold's own identity so the reported record names the durable item.
    """
    _, seed_sdk, _ = rest_env
    sdk = seed_sdk()
    embed = {
        "entities": [{"name": "Acme", "kind": "core:plan"}],
        "events": [], "points": [], "operators": [],
        "chain_notes": [], "link_before_create": [],
    }
    empty_gaps = {
        "entities": [], "events": [], "points": [], "operators": [],
        "chain_notes": [], "link_before_create": [],
    }

    def responder(system: str, user: str) -> str:
        if "STORY SUMMARIZER" in system:
            return "Acme signed the deal."
        if "GRAPH MAPPER" in system:
            return json.dumps(embed)
        if "GAP REVIEWER" in system:
            return json.dumps(empty_gaps)
        if "ENTITY RESOLUTION" in system:
            return json.dumps({"resolutions": [], "new": []})
        raise AssertionError(f"unexpected system prompt: {system[:80]}")

    class _Model:
        def complete(self, *, system: str, user: str) -> str:
            return responder(system, user)

    monkeypatch.setattr(
        v2, "search_graph",
        lambda sdk_, embed_list, story, **kw: {
            "mode": "real", "degraded": False, "reason": None,
            "entities": [], "entities_unresolved": ["Acme"],
            "points": [], "events": [], "queries_run": 4,
            "query_coverage": {
                "derived": {"object": 0, "event": 0, "point": 0},
                "ran": {"object": 0, "event": 0, "point": 0},
                "failed": {"object": 0, "event": 0, "point": 0},
            },
        },
    )
    try:
        out = v2.extract_session_v2(
            _Model(), [{"role": "user", "content": "Acme signed the deal."}],
            sdk=sdk, session_id="kindless-hold",
        )
        assert out["stats"]["held_persisted"] == 1
        held = [r for r in out["held"] if r["kind"] == v2._HELD_ENTITY_KIND]
        assert len(held) == 1, held
        items = out["held_persistence"]["items"]
        assert len(items) == 1 and "error" not in items[0], items
        assert held[0]["persisted"] is True, held[0]
        assert held[0]["hold_item_id"] == items[0]["id"]
    finally:
        sdk.close()
