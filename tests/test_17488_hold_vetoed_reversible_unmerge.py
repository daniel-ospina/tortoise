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
from tortoise import extractor_v2 as v2
from tortoise.consistency import check_consistency
from tortoise.entity_hold import write_never_merge_guard
from tortoise.entity_resolver import entity_candidates
from tortoise.hosted_api import (
    TortoiseSDK,
    app,
    get_current_org_session_ungated,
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
) -> dict:
    """Run extract_session_v2 with a fake model until a mention is held."""
    embed = {
        "entities": [{"name": mention, "kind": kind}],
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
    merged = sdk.approve_merge(b_id, action="merge", target_id=a_id)
    merge_id = merged["merge_id"]
    post_point = sdk.create_entity(
        "point", "Claim added after the merge",
        pointKind="statement",
    )["node"]["id"]
    sdk.link_entities("aboutObject", post_point, a_id)
    sdk.close()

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
