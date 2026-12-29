"""Eval Track 4 & behavioral tests for Wave 3C.1 (#16682):
Canonical Systems of Record, Dual-Layer Drift Engine & Reconciliation.

Proofs:
  1. Official State remains 100% untouched by fresher contradicting signals.
  2. Reality Confidence drops proportionally to contradicting-signal credibility
     and corroboration count (zero persisted EP mutation).
  3. Ranked drift queue surfaces the drifted item with parameterized
     ``system_name`` (zero hardcoded CRM / managed-provider names).
  4. ``WriteAuthorityPolicy`` fails closed 403 when ``can_writeback=False``;
     succeeds when ``can_writeback=True`` and the confirmed re-sync reconverges
     drift to clean.
  5. Snooze suppresses until ``lastSyncedAt`` advances (next sync); Dismiss +
     Undo/Restore cleanly reverses.
  6. ``#16596`` / perm-d7 non-interference: hidden contradicting signals or
     hidden canonical entities cannot leak a drift item or lower the
     caller-visible reality confidence.
  7. ``?drawer=drift`` deep-link is emitted cleanly (REST + MCP search/entity
     enrichment) with zero new MCP tools.

Runs against real embedded FalkorDB, real TortoiseSDK, real FastAPI TestClient,
and real MCP enrichment (zero formula mocks).
"""
from __future__ import annotations

import contextlib
import os
from datetime import UTC, datetime, timedelta

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
os.environ.setdefault("RATE_LIMIT_DISABLED", "1")

import pytest
from fastapi.testclient import TestClient

import tortoise.hosted_api as ha
import tortoise.mcp_server as mcp_server
import tortoise.sense_making_routes as sm_routes
from tortoise import canonical_drift
from tortoise.canonical_drift import (
    DRIFT_ACTION_PROPS,
    canonical_binding_from_props,
    encode_official_state,
    evaluate_entity_drift,
    read_visible_drift_state,
    register_canonical_system,
    register_writeback_adapter,
    reset_canonical_systems,
    reset_writeback_adapters,
    unregister_canonical_system,
    unregister_writeback_adapter,
)
from tortoise.ep_visibility import ep_visibility_scope, internal_ep_props_to_strip
from tortoise.hosted_api import TortoiseSDK, app, get_current_org_session_ungated
from tortoise.sense_making import build_workspace_url


@pytest.fixture(autouse=True)
def _clean_drift_registries():
    reset_canonical_systems()
    reset_writeback_adapters()
    yield
    reset_canonical_systems()
    reset_writeback_adapters()


def _base_org() -> dict:
    return {
        "org_id": "team-w3c1",
        "key_id": "key-w3c1",
        "tier": "pro",
        "graph_id": None,
        "graph_namespace": "team-w3c1",
        "scopes": ["graphs:read", "graphs:write"],
        "legacy_full_access": True,
        "membership_role": "owner",
        "actor_user_id": "owner-actor-16682",
        "max_users": 5,
        "max_graphs": 5,
        "max_points": 10000,
        "max_api_keys": 5,
        "max_sessions": None,
    }


@pytest.fixture
def drift_env(tmp_path, monkeypatch):
    db_file = str(tmp_path / "w3c1_drift.db")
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

    def _seed_sdk(ns: str = "team-w3c1") -> TortoiseSDK:
        return TortoiseSDK(db_path=db_file, namespace=ns)

    try:
        yield client, org_state, _seed_sdk, monkeypatch
    finally:
        app.dependency_overrides.pop(get_current_org_session_ungated, None)
        for ns in list(ha._FALLBACK_KEEPALIVE):
            anchor = ha._FALLBACK_KEEPALIVE.pop(ns, None)
            if anchor is not None:
                with contextlib.suppress(Exception):
                    anchor.close()


class _StaticVisibility:
    def __init__(self, allowed: set[str]):
        self.allowed_ids = frozenset(allowed)

    def allows_node(self, entity_id: str) -> bool:
        return entity_id in self.allowed_ids


class _ScopedWritebackPolicy:
    def __init__(self, allowed_writeback: set[str]):
        self._allowed = frozenset(allowed_writeback)

    def can_writeback(self, entity_id: str) -> bool:
        return entity_id in self._allowed


# ── Graph seeding helpers ────────────────────────────────────────────────────
def _days_ago(days: float) -> str:
    return (datetime.now(UTC) - timedelta(days=days)).isoformat()


_SYNC_BASE = "2026-01-01T00:00:00+00:00"
_OFFICIAL_STATE = {
    "status": "open",
    "stage": "negotiation",
    "owner": "account-exec",
    "amount": 42000,
}


def _create_canonical(
    sdk: TortoiseSDK,
    name: str,
    *,
    system: str | None = "External Tracker",
    external_id: str = "EXT-101",
    last_synced_at: str = _SYNC_BASE,
    official_state: dict | str | None = None,
    altitude: str | None = None,
    external_ids: list[dict] | None = None,
    object_kind: str = "core:Project",
) -> dict:
    row = official_state if official_state is not None else _OFFICIAL_STATE
    props: dict = {
        "objectKind": object_kind,
        "status": "live",
        "lastSyncedAt": last_synced_at,
        "officialState": encode_official_state(row),
    }
    if system is not None:
        props["canonicalSystem"] = system
        props["externalId"] = external_id
    if external_ids is not None:
        props["externalIds"] = external_ids
    if altitude is not None:
        props["altitude"] = altitude
    return sdk.create_entity("object", name, **props)["node"]


def _attach_source_signal(
    sdk: TortoiseSDK,
    entity_id: str,
    *,
    slug: str,
    text: str,
    tier: str = "T1",
    observed_at: str,
    contradicts: bool = True,
    observed_status: str | None = None,
) -> str:
    url = f"https://signals.example.test/{slug}"
    # Use the production evidence-age clock (``sourceDate``), not a test-only
    # ``observedAt`` prop on Sources.
    src = sdk.register_source(
        url, "document", title=text, tier=tier, sourceDate=observed_at
    )
    sid = str(src.get("id") or (src.get("node") or {}).get("id") or url)
    from tortoise.projection_eviction import _graph_query

    _graph_query(
        sdk._get_proj().g,
        "MATCH (n:Object {id:$nid}), (s:Source) WHERE s.id = $sid OR s.url = $url "
        "MERGE (s)-[:references]->(n) "
        "SET s.contradictsOfficialState = $flag, s.observedStatus = $obs_status",
        {
            "nid": entity_id,
            "sid": sid,
            "url": url,
            "flag": bool(contradicts),
            "obs_status": observed_status,
        },
    )
    return sid


def _attach_point_signal(
    sdk: TortoiseSDK,
    entity_id: str,
    *,
    text: str,
    tier: str | None = "T2",
    observed_at: str,
    contradicts_via: str = "flag",
    external_id: str = "EXT-101",
) -> str:
    pt = sdk.create_entity("point", text, pointKind="statement", status="live")["node"]
    pid = pt["id"]
    props_set = ["p.observedAt = $obs"]
    params: dict = {"nid": entity_id, "pid": pid, "obs": observed_at}
    if contradicts_via == "flag":
        props_set.append("p.contradictsOfficialState = true")
    elif contradicts_via == "status":
        props_set.append("p.observedStatus = 'closed'")
    elif contradicts_via == "ref":
        props_set.append("p.contradicts = $ext")
        params["ext"] = external_id
    if tier is not None:
        props_set.append("p.credibilityTier = $tier")
        params["tier"] = tier
    from tortoise.projection_eviction import _graph_query

    _graph_query(
        sdk._get_proj().g,
        "MATCH (n:Object {id:$nid}), (p:Point) WHERE p.id = $pid "
        "MERGE (p)-[:aboutObject]->(n) SET " + ", ".join(props_set),
        params,
    )
    return pid


def _raw_props(sdk: TortoiseSDK, entity_id: str) -> dict:
    rows = sdk._get_proj().g.ro_query(
        "MATCH (n:Object {id:$id}) RETURN properties(n)", params={"id": entity_id}
    ).result_set
    return dict(rows[0][0] or {})


# ── Proofs 1, 2, 3: Dual-layer invariants & ranked queue ─────────────────────
def test_eval_track4_official_state_untouched_reality_confidence_and_ranked_queue(drift_env):
    client, _org_state, seed_sdk, _monkeypatch = drift_env
    register_canonical_system("External Tracker")
    register_canonical_system("Demo System")

    sdk = seed_sdk()
    try:
        # Entity A: high-credibility single signal (T1) — big confidence drop
        high_id = _create_canonical(
            sdk, "Northwind Renewal", system="External Tracker", external_id="EXT-101",
            altitude="spine",
        )["id"]
        raw_before = _raw_props(sdk, high_id)
        _attach_source_signal(
            sdk, high_id, slug="northwind-t1", text="Northwind cancelled the renewal",
            tier="T1", observed_at=_days_ago(1),
        )

        # Entity B: low-credibility single signal (T4) — small confidence drop
        low_id = _create_canonical(
            sdk, "Contoso Upgrade", system="Demo System", external_id="DEMO-7",
            altitude="ops",
        )["id"]
        _attach_source_signal(
            sdk, low_id, slug="contoso-t4", text="Rumor: Contoso paused upgrade",
            tier="T4", observed_at=_days_ago(1),
        )

        # Entity C: two corroborating T2 signals — confidence drops below one T2
        corrob_id = _create_canonical(
            sdk, "Fabrikam Rollout", system="External Tracker", external_id="EXT-202",
            altitude="execution",
        )["id"]
        _attach_source_signal(
            sdk, corrob_id, slug="fabrikam-t2-a", text="Fabrikam rollout rolled back (ops note)",
            tier="T2", observed_at=_days_ago(1),
        )
        _attach_source_signal(
            sdk, corrob_id, slug="fabrikam-t2-b", text="Fabrikam rollout rolled back (support note)",
            tier="T2", observed_at=_days_ago(1),
        )
        single_t2_id = _create_canonical(
            sdk, "Tailspin Trial", system="External Tracker", external_id="EXT-303",
            altitude="execution",
        )["id"]
        _attach_source_signal(
            sdk, single_t2_id, slug="tailspin-t2", text="Tailspin trial stagnated",
            tier="T2", observed_at=_days_ago(1),
        )

        # Entity D & E: identical severity, differing altitude importance
        spine_tie_id = _create_canonical(
            sdk, "Adventure Works Spine", system="Demo System", external_id="DEMO-91",
            altitude="spine",
        )["id"]
        ops_tie_id = _create_canonical(
            sdk, "Adventure Works Ops", system="Demo System", external_id="DEMO-92",
            altitude="ops",
        )["id"]
        for eid, slug in ((spine_tie_id, "aw-spine"), (ops_tie_id, "aw-ops")):
            _attach_source_signal(
                sdk, eid, slug=slug, text="Contradicting note", tier="T3",
                observed_at=_days_ago(1),
            )

        # A public-OSS github canonical record detected via externalIds
        gh_id = _create_canonical(
            sdk, "GitHub Issue 42", system=None, external_ids=[{"provider": "github", "id": "GH-42"}],
            official_state={"status": "open"},
        )["id"]
        _attach_source_signal(
            sdk, gh_id, slug="gh-42", text="Issue 42 was closed upstream",
            tier="T2", observed_at=_days_ago(1),
        )

        r = client.get("/v1/sense-making/drift")
        assert r.status_code == 200, r.text
        body = r.json()
        by_id = {it["entity_id"]: it for it in body["items"]}
        assert {high_id, low_id, corrob_id, single_t2_id, spine_tie_id, ops_tie_id, gh_id} <= set(by_id)

        # Proof 1: Official State is 100% untouched (API + raw graph properties)
        high = by_id[high_id]
        assert high["official_state"] == _OFFICIAL_STATE
        assert high["official_state_preserved"] is True
        raw_after = _raw_props(sdk, high_id)
        assert raw_after["officialState"] == raw_before["officialState"]
        assert raw_after.get("status") == "live"
        assert raw_after.get("name") == "Northwind Renewal"
        assert raw_after["officialState"] == encode_official_state(_OFFICIAL_STATE)
        # Contradicting signal never replaced the official status
        assert _raw_props(sdk, gh_id)["officialState"] == '{"status":"open"}'

        # Proof 2: Reality Confidence drops proportionally to credibility/corroboration
        conf_high = by_id[high_id]["reality_confidence"]
        conf_low = by_id[low_id]["reality_confidence"]
        conf_corrob = by_id[corrob_id]["reality_confidence"]
        conf_single_t2 = by_id[single_t2_id]["reality_confidence"]
        assert 0.0 < conf_high < conf_single_t2 < conf_low < 1.0
        assert conf_high < 0.2  # T1 signal at full recency => heavy drop
        assert conf_corrob < conf_single_t2  # split-T2 corroboration drops further

        # Proof 3: parameterized system_name — strictly configured/registered names only
        assert high["system_name"] == "External Tracker"
        assert high["external_id"] == "EXT-101"
        assert high["headline"] == "Out of sync with External Tracker"
        assert by_id[low_id]["system_name"] == "Demo System"
        assert by_id[low_id]["headline"] == "Out of sync with Demo System"
        assert by_id[gh_id]["system_name"] == "GitHub"
        assert by_id[gh_id]["external_id"] == "GH-42"
        assert "drawer=drift" in (high.get("workspace_url") or "")
        assert high_id in (high.get("workspace_url") or "")
        allowed_systems = {"External Tracker", "Demo System", "GitHub"}
        for item in body["items"]:
            assert item["system_name"] in allowed_systems
            assert item["headline"] == f"Out of sync with {item['system_name']}"

        # Every item carries per-item capabilities with OSS fail-closed writeback
        assert high["capabilities"]["can_writeback"] is False
        assert high["capabilities"]["can_write"] is True

        # Ranked queue: high severity (T1) outranks lower severity (T4)
        order = [it["entity_id"] for it in body["items"]]
        assert order.index(high_id) < order.index(low_id)
        assert order.index(corrob_id) < order.index(single_t2_id) < order.index(low_id)

        # Importance tiebreak: identical severity + recency => spine before ops
        assert order.index(spine_tie_id) < order.index(ops_tie_id)
        assert by_id[spine_tie_id]["severity"] == by_id[ops_tie_id]["severity"]
        assert by_id[spine_tie_id]["importance"] > by_id[ops_tie_id]["importance"]
    finally:
        sdk.close()


def test_eval_track4_structural_contradiction_forms_and_clean_baseline(drift_env):
    """Point/Event signals can contradict via flag, status observation, or
    explicit binding reference; older-than-sync signals never drive drift."""
    client, _org_state, seed_sdk, _monkeypatch = drift_env
    sdk = seed_sdk()
    try:
        ent_id = _create_canonical(
            sdk, "Structural Check", system="External Tracker", external_id="EXT-500",
            official_state={"status": "open"},
        )["id"]
        # A point observed BEFORE lastSyncedAt does not drive drift
        _attach_point_signal(
            sdk, ent_id, text="Already incorporated note", tier="T1",
            observed_at="2025-12-01T00:00:00+00:00",
        )
        r_clean = client.get("/v1/sense-making/drift")
        assert r_clean.status_code == 200
        assert all(it["entity_id"] != ent_id for it in r_clean.json()["items"])

        # A fresher point contradicting via status observation surfaces the item
        _attach_point_signal(
            sdk, ent_id, text="Deal moved to closed-lost", tier="T2",
            observed_at="2026-06-10T00:00:00+00:00", contradicts_via="status",
        )
        r = client.get("/v1/sense-making/drift")
        item = next(it for it in r.json()["items"] if it["entity_id"] == ent_id)
        assert item["status"] == "drift"
        assert item["contradicting_signals"][0]["credibility_tier"] == "T2"
        assert item["official_state"] == {"status": "open"}

        # An explicit binding-reference contradiction also counts
        ent2 = _create_canonical(
            sdk, "Reference Check", system="Demo System", external_id="DEMO-500",
            official_state="active",
        )["id"]
        _attach_point_signal(
            sdk, ent2, text="System of record marked cancelled", tier="T1",
            observed_at="2026-06-11T00:00:00+00:00", contradicts_via="ref",
            external_id="DEMO-500",
        )
        r2 = client.get("/v1/sense-making/drift")
        assert any(it["entity_id"] == ent2 for it in r2.json()["items"])
        # No drift evaluated for non-canonical nodes
        plain = sdk.create_entity("object", "Plain entity", objectKind="core:Project")["node"]["id"]
        assert canonical_binding_from_props(_raw_props(sdk, plain)) is None

        # Legacy eventId-keyed canonical :Event is in the queue, and its tier is
        # inherited from a (Source)-[:references]->(Event) provenance link.
        from tortoise.projection_eviction import _graph_query

        g = sdk._get_proj().g
        _graph_query(
            g,
            "CREATE (e:Event {eventId: 'EV-ENT-1', canonicalSystem: 'External Tracker', "
            "externalId: 'EXT-EV-1', lastSyncedAt: $sync, officialState: 'open'}) "
            "CREATE (sig:Event {eventId: 'EV-SIG-1', observedStatus: 'closed', "
            "createdAt: $fresh}) "
            "CREATE (sig)-[:aboutEvent]->(e)",
            {"sync": _SYNC_BASE, "fresh": _days_ago(1)},
        )
        ev_url = "https://signals.example.test/ev-sig"
        sdk.register_source(
            ev_url, "document", title="Event contradiction", tier="T0",
            sourceDate=_days_ago(1),
        )
        _graph_query(
            g,
            "MATCH (sig:Event {eventId: 'EV-SIG-1'}), (s:Source {url: $url}) "
            "MERGE (s)-[:references]->(sig)",
            {"url": ev_url},
        )
        ev_items = client.get("/v1/sense-making/drift").json()["items"]
        ev_item = next(it for it in ev_items if it["entity_id"] == "EV-ENT-1")
        assert ev_item["status"] == "drift"
        assert ev_item["contradicting_signals"][0]["credibility_tier"] == "T0"

        # EventId-keyed action writes work and stay scoped to the resolved
        # label (a Source sharing the same id is not stamped).
        _graph_query(
            g,
            "CREATE (s:Source {id: 'EV-ENT-1', "
            "url: 'https://signals.example.test/shared-id'})",
            {},
        )
        r_ev = client.post("/v1/sense-making/drift/EV-ENT-1/snooze", json={})
        assert r_ev.status_code == 200, r_ev.text
        assert r_ev.json()["snoozed"] is True
        assert all(
            it["entity_id"] != "EV-ENT-1"
            for it in client.get("/v1/sense-making/drift").json()["items"]
        )
        other_row = g.ro_query(
            "MATCH (s:Source {id: 'EV-ENT-1'}) RETURN s.driftSnoozedAt"
        ).result_set
        assert other_row and other_row[0][0] is None

        # Evidence-age clock beats node metadata: a Source whose sourceDate is
        # BEFORE lastSyncedAt does not drive drift even though its node
        # timestamps are now; an unparseable observedAt does not shadow a valid
        # sourceDate, and an undated signal is never treated as fresh.
        stale_ent = _create_canonical(
            sdk, "Stale Evidence", system="External Tracker", external_id="EXT-520",
            official_state={"status": "open"},
        )["id"]
        stale_url = "https://signals.example.test/stale-source"
        sdk.register_source(
            stale_url, "document", title="Old call", tier="T1",
            sourceDate="2025-06-01T00:00:00+00:00",
        )
        _graph_query(
            g,
            "MATCH (n:Object {id:$nid}), (s:Source {url: $url}) "
            "MERGE (s)-[:references]->(n) "
            "SET s.contradictsOfficialState = true, s.observedStatus = 'closed', "
            "    s.observedAt = 'not-a-timestamp'",
            {"nid": stale_ent, "url": stale_url},
        )
        _graph_query(
            g,
            "MATCH (n:Object {id:$nid}) CREATE (p:Point {id: 'P-UNDATED-1', "
            "contradictsOfficialState: true})-[:aboutObject]->(n)",
            {"nid": stale_ent},
        )
        assert all(
            it["entity_id"] != stale_ent
            for it in client.get("/v1/sense-making/drift").json()["items"]
        )

        # Credibility inherited through the forward provenance arm
        # (signal)-[:extractedFrom]->(Source as provenance record).
        prov_ent = _create_canonical(
            sdk, "Provenance Arm", system="External Tracker", external_id="EXT-530",
            official_state={"status": "open"},
        )["id"]
        prov_url = "https://signals.example.test/prov-source"
        sdk.register_source(
            prov_url, "document", title="Authoritative call", tier="T0",
            sourceDate=_days_ago(1),
        )
        _graph_query(
            g,
            "MATCH (n:Object {id:$nid}), (s:Source {url: $url}) "
            "CREATE (p:Point {id: 'P-PROV-1', observedAt: $fresh, "
            "observedStatus: 'closed'})-[:aboutObject]->(n) "
            "MERGE (p)-[:extractedFrom]->(s)",
            {"nid": prov_ent, "url": prov_url, "fresh": _days_ago(1)},
        )
        prov_item = next(
            it for it in client.get("/v1/sense-making/drift").json()["items"]
            if it["entity_id"] == prov_ent
        )
        assert prov_item["contradicting_signals"][0]["credibility_tier"] == "T0"
    finally:
        sdk.close()


def test_signals_stay_with_the_requested_entity_and_visible_sources(drift_env):
    """#17754: even a caller who sees both neighborhoods must get only one."""
    from tortoise.projection_eviction import _graph_query

    _, _, seed_sdk, _ = drift_env
    with contextlib.closing(seed_sdk()) as sdk:
        proj = sdk._get_proj()
        fetch = canonical_drift.fetch_entity_signals
        observed = "2025-01-01T00:00:00+00:00"
        url = "https://signals.example.test/target"
        _graph_query(
            proj.g,
            "CREATE (o:Object {id:'obj'})<-[:aboutObject]-(p:Point {id:'claim'}), "
            "(p)-[:extractedFrom]->(:Source {id:'evidence', credibilityTier:'T1', sourceDate:$ts}), "
            "(o)<-[:aboutObject]-(:Point {id:'private'}), "
            "(o)<-[:aboutObject]-(:Point {id:'old', status:'retracted'}), "
            "(:Event {id:'primary', eventId:'event'})<-[:aboutEvent]-(:Point {id:'other'}), "
            "(:Source {id:'doc', url:$url})-[:mentions]->(:Point {id:'mentioned'})",
            {"ts": observed, "url": url},
        )

        signals = {s["id"]: s for s in fetch(proj, "obj")}
        assert set(signals) == {"claim", "private"}
        assert signals["claim"]["credibility_tier"] == "T1"
        assert signals["claim"]["observed_at"] == observed
        assert [s["id"] for s in fetch(proj, "event")] == ["other"]
        assert [s["id"] for s in fetch(proj, url)] == ["mentioned"]
        assert fetch(proj, "missing") == []

        visible = _StaticVisibility({"obj", "claim", "old", "other", "mentioned"})
        [claim] = fetch(proj, "obj", visibility=visible)
        assert claim["id"] == "claim"
        assert claim["credibility_tier"] is None
        assert claim["observed_at"] is None


def test_eval_track4_provenance_source_clock_prevents_backfill_refresh(drift_env):
    """A late-backfilled Point/Event created after sync must be dated by its
    evidence clock (own or caller-visible provenance :Source.sourceDate), not
    its node-creation metadata; hidden Sources donate neither clock nor tier."""
    client, _org_state, seed_sdk, _monkeypatch = drift_env
    sdk = seed_sdk()
    try:
        from tortoise.projection_eviction import _graph_query

        g = sdk._get_proj().g
        stale_ts = "2025-01-01T00:00:00+00:00"
        fresh_ts = _days_ago(1)
        created_after_sync = _days_ago(0.01)

        def _source(slug: str, tier: str, source_date: str) -> tuple[str, str]:
            url = f"https://signals.example.test/{slug}"
            src = sdk.register_source(
                url, "document", title=slug, tier=tier, sourceDate=source_date
            )
            sid = str(src.get("id") or (src.get("node") or {}).get("id") or url)
            return sid, url

        # 1. Reproduced defect: Point created after sync from old evidence.
        old_ent = _create_canonical(
            sdk, "Backfill Old", system="External Tracker", external_id="EXT-940",
            official_state={"status": "open"},
        )["id"]
        old_sid, old_url = _source("backfill-old", "T1", stale_ts)
        _graph_query(
            g,
            "MATCH (n:Object {id:$nid}), (s:Source {url:$url}) "
            "CREATE (p:Point {id:'P-BACKFILL-OLD', createdAt:$created, "
            "contradictsOfficialState:true})-[:aboutObject]->(n) "
            "MERGE (p)-[:references]->(s)",
            {"nid": old_ent, "url": old_url, "created": created_after_sync},
        )
        sigs = canonical_drift.fetch_entity_signals(sdk._get_proj(), old_ent)
        sig_props = next(s for s in sigs if s["id"] == "P-BACKFILL-OLD")
        assert sig_props["observed_at"] == stale_ts
        assert sig_props["credibility_tier"] == "T1"
        items = {
            it["entity_id"]: it
            for it in client.get("/v1/sense-making/drift").json()["items"]
        }
        assert old_ent not in items
        _ = old_sid

        # 2. Freshest caller-visible provenance Source still produces drift.
        fresh_ent = _create_canonical(
            sdk, "Backfill Fresh", system="External Tracker", external_id="EXT-941",
            official_state={"status": "open"},
        )["id"]
        _old_sid2, old_url2 = _source("backfill-old-2", "T4", stale_ts)
        _fresh_sid, fresh_url = _source("backfill-fresh", "T1", fresh_ts)
        _graph_query(
            g,
            "MATCH (n:Object {id:$nid}), (s1:Source {url:$old}), (s2:Source {url:$fresh}) "
            "CREATE (p:Point {id:'P-BACKFILL-FRESH', createdAt:$created, "
            "contradictsOfficialState:true})-[:aboutObject]->(n) "
            "MERGE (p)-[:references]->(s1) MERGE (p)-[:references]->(s2)",
            {
                "nid": fresh_ent,
                "old": old_url2,
                "fresh": fresh_url,
                "created": created_after_sync,
            },
        )
        fresh_sigs = canonical_drift.fetch_entity_signals(sdk._get_proj(), fresh_ent)
        fresh_sig = next(s for s in fresh_sigs if s["id"] == "P-BACKFILL-FRESH")
        assert fresh_sig["observed_at"] == fresh_ts
        assert fresh_sig["credibility_tier"] == "T1"
        items = {
            it["entity_id"]: it
            for it in client.get("/v1/sense-making/drift").json()["items"]
        }
        assert fresh_ent in items

        # 3. Hidden provenance Source donates neither clock nor tier.
        hidden_ent = _create_canonical(
            sdk, "Backfill Hidden", system="External Tracker", external_id="EXT-942",
            official_state={"status": "open"},
        )["id"]
        _hidden_sid, hidden_url = _source("backfill-hidden", "T0", fresh_ts)
        _graph_query(
            g,
            "MATCH (n:Object {id:$nid}), (s:Source {url:$url}) "
            "CREATE (p:Point {id:'P-BACKFILL-HIDDEN', createdAt:$created, "
            "contradictsOfficialState:true})-[:aboutObject]->(n) "
            "MERGE (p)-[:references]->(s)",
            {"nid": hidden_ent, "url": hidden_url, "created": stale_ts},
        )
        full_items = {
            it["entity_id"]: it
            for it in client.get("/v1/sense-making/drift").json()["items"]
        }
        assert hidden_ent in full_items
        restricted = canonical_drift.read_visible_drift_state(
            sdk._get_proj(),
            _raw_props(sdk, hidden_ent),
            visible_ids=frozenset({hidden_ent, "P-BACKFILL-HIDDEN"}),
        )
        assert restricted is not None
        assert restricted["status"] == "clean"
        assert restricted["contradicting_signals"] == []

        # 4. Event signals carry their own startedAt evidence clock.
        _graph_query(
            g,
            "CREATE (e:Event {eventId: 'EV-CLOCK-1', "
            "canonicalSystem: 'External Tracker', externalId: 'EXT-EV-CLOCK', "
            "lastSyncedAt: $sync, officialState: 'open'}) "
            "CREATE (sig:Event {eventId: 'EV-CLOCK-SIG', observedStatus: 'closed', "
            "startedAt: $fresh}) "
            "CREATE (sig)-[:aboutEvent]->(e)",
            {"sync": _SYNC_BASE, "fresh": fresh_ts},
        )
        ev_sigs = canonical_drift.fetch_entity_signals(
            sdk._get_proj(), "EV-CLOCK-1"
        )
        ev_sig = next(s for s in ev_sigs if s["id"] == "EV-CLOCK-SIG")
        assert ev_sig["observed_at"] == fresh_ts
        ev_items = {
            it["entity_id"]: it
            for it in client.get("/v1/sense-making/drift").json()["items"]
        }
        assert ev_items["EV-CLOCK-1"]["status"] == "drift"
    finally:
        sdk.close()


# ── Proof 4: WriteAuthorityPolicy fail-closed & writeback reconvergence ─────
def test_eval_track4_writeback_authority_fail_closed_and_reconverge(drift_env):
    client, _org_state, seed_sdk, monkeypatch = drift_env
    sdk = seed_sdk()
    try:
        ent_id = _create_canonical(
            sdk, "Writeback Target", system="External Tracker", external_id="EXT-700",
            official_state=_OFFICIAL_STATE,
        )["id"]
        _attach_source_signal(
            sdk, ent_id, slug="wb-signal", text="Account said the deal slipped",
            tier="T1", observed_at=_days_ago(1),
        )
        official_before = _raw_props(sdk, ent_id)["officialState"]

        # OSS default: WriteAuthorityPolicy absent -> can_writeback False -> 403 fail closed
        monkeypatch.setattr(sm_routes, "_resolve_write_authority", lambda _o: None)
        r_deny = client.post(f"/v1/sense-making/drift/{ent_id}/writeback", json={"reason": "try"})
        assert r_deny.status_code == 403, r_deny.text
        assert "INSUFFICIENT_WRITEBACK_AUTHORITY" in r_deny.text
        # Fail-closed did not advance sync, record intent, or touch official state
        raw_still = _raw_props(sdk, ent_id)
        assert raw_still["lastSyncedAt"] == _SYNC_BASE
        assert raw_still["officialState"] == official_before
        assert raw_still.get("driftWritebackAt") is None

        # Grant writeback authority via the OSS hook
        policy = _ScopedWritebackPolicy({ent_id})
        monkeypatch.setattr(sm_routes, "_resolve_write_authority", lambda _o: policy)
        queue = client.get("/v1/sense-making/drift").json()
        item = next(it for it in queue["items"] if it["entity_id"] == ent_id)
        assert item["capabilities"]["can_writeback"] is True

        # Default OSS writeback seam is a dry run: it records intent but never
        # confirms an external write, so drift must NOT reconverge falsely.
        r_dry = client.post(
            f"/v1/sense-making/drift/{ent_id}/writeback",
            json={"reason": "dry run attempt"},
        )
        assert r_dry.status_code == 200, r_dry.text
        dry = r_dry.json()
        assert dry["action"] == "writeback"
        assert dry["writeback"]["confirmed"] is False
        assert dry["writeback"]["dry_run"] is True
        assert dry["reconverged"] is False
        assert dry["status"] == "drift"
        raw_dry = _raw_props(sdk, ent_id)
        assert raw_dry["lastSyncedAt"] == _SYNC_BASE
        assert raw_dry["officialState"] == official_before

        # A registered provider-agnostic adapter that confirms the re-sync
        # advances lastSyncedAt so drift reconverges clean.
        writeback_calls: list[dict] = []

        def _confirming_adapter(request: dict) -> dict:
            writeback_calls.append(request)
            return {
                "confirmed": True,
                "mode": "adapter",
                "dry_run": False,
                "synced_at": request["requested_at"],
            }

        register_writeback_adapter("External Tracker", _confirming_adapter)
        r_ok = client.post(
            f"/v1/sense-making/drift/{ent_id}/writeback",
            json={"reason": "pushed corrected close date"},
        )
        assert r_ok.status_code == 200, r_ok.text
        ok = r_ok.json()
        assert ok["action"] == "writeback"
        assert ok["writeback"]["confirmed"] is True
        assert ok["writeback"]["dry_run"] is False
        assert ok["status"] == "clean"
        assert ok["reconverged"] is True
        assert ok["reversible"] is False
        assert "drawer=drift" in (ok.get("workspace_url") or "")
        assert ok["capabilities"]["can_writeback"] is True
        assert writeback_calls and writeback_calls[0]["external_id"] == "EXT-700"
        # Official state was NOT overwritten by the internal signal
        assert ok["official_state"] == _OFFICIAL_STATE
        raw_after = _raw_props(sdk, ent_id)
        assert raw_after["officialState"] == official_before
        assert raw_after["lastSyncedAt"] > _SYNC_BASE
        assert raw_after.get("driftWritebackAt") is not None
        assert '"confirmed":true' in str(raw_after.get("driftWritebackIntent") or "")

        # Drift reconverged clean: the item is gone from the ranked queue
        queue_after = client.get("/v1/sense-making/drift").json()
        assert all(it["entity_id"] != ent_id for it in queue_after["items"])
        unregister_writeback_adapter("External Tracker")

        # A registered provider-agnostic adapter whose re-sync is NOT confirmed
        # keeps the item in drift (no silent reconvergence)
        register_canonical_system("Demo System")
        ent2 = _create_canonical(
            sdk, "Unconfirmed Target", system="Demo System", external_id="DEMO-701",
        )["id"]
        _attach_source_signal(
            sdk, ent2, slug="wb2-signal", text="Still contradictory",
            tier="T2", observed_at=_days_ago(1),
        )
        calls: list[dict] = []

        def _unconfirmed_adapter(request: dict) -> dict:
            calls.append(request)
            return {"confirmed": False, "mode": "adapter"}

        register_writeback_adapter("Demo System", _unconfirmed_adapter)
        monkeypatch.setattr(
            sm_routes, "_resolve_write_authority", lambda _o: _ScopedWritebackPolicy({ent2})
        )
        r_unconf = client.post(f"/v1/sense-making/drift/{ent2}/writeback", json={})
        assert r_unconf.status_code == 200, r_unconf.text
        unconf = r_unconf.json()
        assert calls and calls[0]["external_id"] == "DEMO-701"
        assert unconf["writeback"]["confirmed"] is False
        assert unconf["reconverged"] is False
        assert unconf["status"] == "drift"
        assert any(
            it["entity_id"] == ent2
            for it in client.get("/v1/sense-making/drift").json()["items"]
        )
        unregister_writeback_adapter("Demo System")

        # A failed post-write reload surfaces an error and never reports a
        # false `reconverged: True` / `status: clean`.
        ent3 = _create_canonical(
            sdk, "Reload Fails", system="External Tracker", external_id="EXT-702",
        )["id"]
        _attach_source_signal(
            sdk, ent3, slug="wb3-signal", text="Contradiction for reload failure",
            tier="T2", observed_at=_days_ago(1),
        )
        register_writeback_adapter("External Tracker", _confirming_adapter)
        with monkeypatch.context() as mp:
            mp.setattr(
                sm_routes, "_resolve_write_authority",
                lambda _o: _ScopedWritebackPolicy({ent3}),
            )
            mp.setattr(
                canonical_drift, "_reload_props",
                lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("reload failed")),
            )
            r_fail = client.post(
                f"/v1/sense-making/drift/{ent3}/writeback", json={}
            )
            assert r_fail.status_code == 500, r_fail.text
        unregister_writeback_adapter("External Tracker")
    finally:
        sdk.close()


# ── Proof 5: Snooze-until-sync, Dismiss + Undo/Restore ───────────────────────
def test_eval_track4_snooze_until_sync_and_dismiss_restore_undo(drift_env):
    client, _org_state, seed_sdk, _monkeypatch = drift_env
    sdk = seed_sdk()
    try:
        ent_id = _create_canonical(
            sdk, "Snooze Target", system="External Tracker", external_id="EXT-800",
        )["id"]
        _attach_source_signal(
            sdk, ent_id, slug="snooze-sig", text="Contradicting note v1",
            tier="T2", observed_at=_days_ago(1),
        )
        assert any(
            it["entity_id"] == ent_id
            for it in client.get("/v1/sense-making/drift").json()["items"]
        )

        # Snooze suppresses the item from the queue
        r_snz = client.post(
            f"/v1/sense-making/drift/{ent_id}/snooze", json={"reason": "waiting on rep"}
        )
        assert r_snz.status_code == 200, r_snz.text
        snz = r_snz.json()
        assert snz["action"] == "snooze"
        assert snz["snoozed"] is True
        assert snz["status"] == "snoozed"
        assert "drawer=drift" in (snz.get("workspace_url") or "")
        assert all(
            it["entity_id"] != ent_id
            for it in client.get("/v1/sense-making/drift").json()["items"]
        )

        # Explicit un-snooze reverses it
        r_unsnz = client.post(
            f"/v1/sense-making/drift/{ent_id}/snooze", json={"snoozed": False}
        )
        assert r_unsnz.status_code == 200, r_unsnz.text
        assert r_unsnz.json()["action"] == "unsnooze"
        assert any(
            it["entity_id"] == ent_id
            for it in client.get("/v1/sense-making/drift").json()["items"]
        )

        # Snooze again, then a next sync advances lastSyncedAt (with a fresh
        # contradicting signal after it) -> the snooze expires automatically.
        assert client.post(
            f"/v1/sense-making/drift/{ent_id}/snooze", json={}
        ).status_code == 200
        from tortoise.projection_eviction import _graph_query

        _graph_query(
            sdk._get_proj().g,
            "MATCH (n:Object {id:$id}) SET n.lastSyncedAt = $sync",
            {"id": ent_id, "sync": "2026-07-01T00:00:00+00:00"},
        )
        _attach_source_signal(
            sdk, ent_id, slug="snooze-sig-v2", text="Fresh contradiction after sync",
            tier="T1", observed_at="2026-07-15T00:00:00+00:00",
        )
        items_after_sync = client.get("/v1/sense-making/drift").json()["items"]
        assert any(it["entity_id"] == ent_id for it in items_after_sync)

        # Dismiss hides the alert with audit metadata
        r_dis = client.post(
            f"/v1/sense-making/drift/{ent_id}/dismiss", json={"reason": "known stale"}
        )
        assert r_dis.status_code == 200, r_dis.text
        dis = r_dis.json()
        assert dis["action"] == "dismiss"
        assert dis["dismissed"] is True
        assert dis["status"] == "dismissed"
        assert dis["undo_window_seconds"] == 8
        assert all(
            it["entity_id"] != ent_id
            for it in client.get("/v1/sense-making/drift").json()["items"]
        )
        raw_dismissed = _raw_props(sdk, ent_id)
        assert raw_dismissed.get("driftDismissedAt") is not None
        assert raw_dismissed.get("driftDismissReason") == "known stale"

        # An equivalent ISO serialization of the same instant is NOT a new sync:
        # dismissal stays episode-scoped to the sync instant, not its spelling.
        _graph_query(
            sdk._get_proj().g,
            "MATCH (n:Object {id:$id}) SET n.lastSyncedAt = $sync",
            {"id": ent_id, "sync": "2026-07-01T00:00:00Z"},
        )
        assert all(
            it["entity_id"] != ent_id
            for it in client.get("/v1/sense-making/drift").json()["items"]
        )

        # Undo/Restore (8s toast) cleanly reverses dismissal back into the queue
        r_restore = client.post(
            f"/v1/sense-making/drift/{ent_id}/restore", json={"reason": "undo toast"}
        )
        assert r_restore.status_code == 200, r_restore.text
        restore = r_restore.json()
        assert restore["action"] == "restore"
        assert restore["restored"] is True
        assert restore["status"] == "drift"
        assert "drawer=drift" in (restore.get("workspace_url") or "")
        raw_restored = _raw_props(sdk, ent_id)
        assert raw_restored.get("driftDismissedAt") is None
        assert raw_restored.get("driftSnoozedAt") is None
        assert any(
            it["entity_id"] == ent_id
            for it in client.get("/v1/sense-making/drift").json()["items"]
        )

        # Missing entity id returns 404 (never 422) with no hidden details
        r_missing = client.post("/v1/sense-making/drift/does-not-exist-999/snooze", json={})
        assert r_missing.status_code == 404, r_missing.text
    finally:
        sdk.close()


# ── Proof 6: #16596 / perm-d7 non-interference ───────────────────────────────
def test_eval_track4_visibility_non_interference_no_drift_leak(drift_env):
    client, _org_state, seed_sdk, monkeypatch = drift_env
    sdk = seed_sdk()
    try:
        # Entity with a visible T4 signal AND a hidden T1 signal
        ent_id = _create_canonical(
            sdk, "Visibility Mixed", system="External Tracker", external_id="EXT-901",
        )["id"]
        vis_sig = _attach_source_signal(
            sdk, ent_id, slug="vis-t4", text="Visible low-credibility note",
            tier="T4", observed_at=_days_ago(1),
        )
        hidden_sig = _attach_source_signal(
            sdk, ent_id, slug="hidden-t1", text="Hidden authoritative contradiction",
            tier="T1", observed_at="2026-06-01T01:00:00+00:00",
        )

        # Entity whose ONLY contradicting signal is hidden
        only_hidden_id = _create_canonical(
            sdk, "Visibility Hidden Only", system="External Tracker", external_id="EXT-902",
        )["id"]
        hidden_only_sig = _attach_source_signal(
            sdk, only_hidden_id, slug="hidden-only", text="Hidden contradiction",
            tier="T1", observed_at=_days_ago(1),
        )

        # Entity completely hidden from the caller
        secret_ent_id = _create_canonical(
            sdk, "Visibility Secret Entity", system="External Tracker", external_id="EXT-903",
            official_state={"status": "open", "owner": "secret-owner"},
        )["id"]
        secret_sig = _attach_source_signal(
            sdk, secret_ent_id, slug="secret-sig", text="Secret contradiction",
            tier="T1", observed_at=_days_ago(1),
        )

        # 1. Full-visibility caller sees the hidden T1 lowering reality confidence
        full_items = {
            it["entity_id"]: it for it in client.get("/v1/sense-making/drift").json()["items"]
        }
        conf_full = full_items[ent_id]["reality_confidence"]
        assert len(full_items[ent_id]["contradicting_signals"]) == 2
        assert hidden_sig in {s["id"] for s in full_items[ent_id]["contradicting_signals"]}
        assert only_hidden_id in full_items

        # 2. Restricted caller: entity + visible T4 signal visible; hidden T1 hidden.
        #    Hidden T1 must NOT lower visible confidence or leak in the item.
        monkeypatch.setattr(
            sm_routes, "_resolve_read_visibility",
            lambda _o: _StaticVisibility({ent_id, only_hidden_id, vis_sig}),
        )
        restricted = client.get("/v1/sense-making/drift")
        assert restricted.status_code == 200, restricted.text
        r_items = {it["entity_id"]: it for it in restricted.json()["items"]}
        assert ent_id in r_items
        assert r_items[ent_id]["reality_confidence"] > conf_full
        assert {s["id"] for s in r_items[ent_id]["contradicting_signals"]} == {vis_sig}
        assert hidden_sig not in restricted.text
        assert "hidden-only" not in restricted.text
        # Entity whose only contradiction is hidden shows ZERO drift (absent)
        assert only_hidden_id not in r_items
        # Hidden canonical entity is absent from queue and its official state never leaks
        assert secret_ent_id not in r_items
        assert secret_ent_id not in restricted.text
        assert "secret-owner" not in restricted.text
        assert "EXT-903" not in restricted.text

        # 3. Hidden/missing entity action routes fail closed 404 without mutation
        r_hidden = client.post(
            f"/v1/sense-making/drift/{secret_ent_id}/snooze", json={}
        )
        assert r_hidden.status_code == 404, r_hidden.text
        assert "secret-owner" not in r_hidden.text
        assert "EXT-903" not in r_hidden.text
        assert _raw_props(sdk, secret_ent_id).get("driftSnoozedAt") is None
        assert client.post(
            f"/v1/sense-making/drift/{only_hidden_id}/dismiss", json={}
        ).status_code == 200  # entity itself is visible; dismissal allowed

        # 4. Hidden entity id on writeback fails closed 404 (no 403 oracle leak)
        r_wb_hidden = client.post(
            f"/v1/sense-making/drift/{secret_ent_id}/writeback", json={}
        )
        assert r_wb_hidden.status_code == 404, r_wb_hidden.text

        # 5. Raw property stripping: the drift action prop persisted on an
        #    entity is present in raw props and stripped on the scoped read
        #    surface (non-vacuous: only_hidden_id really carries it).
        _ = hidden_only_sig, secret_sig
        assert _raw_props(sdk, only_hidden_id).get("driftDismissedAt") is not None
        assert "driftDismissedAt" in internal_ep_props_to_strip(frozenset({only_hidden_id}))
        with ep_visibility_scope(frozenset({only_hidden_id})):
            raw_ent = sdk.get_entity(only_hidden_id)
            node_props = raw_ent.get("node") or raw_ent
            leaked = [k for k in DRIFT_ACTION_PROPS if k in node_props]
            assert leaked == [], f"drift state props leaked on get_entity: {leaked}"

        # 6. Engine-level read_visible_drift_state respects scope directly
        raw_props = _raw_props(sdk, ent_id)
        vis_only_hidden = read_visible_drift_state(
            sdk._get_proj(), raw_props, visible_ids=frozenset({ent_id, hidden_sig})
        )
        # hidden_sig alone would contradict, but vis_sig is hidden now... use a
        # scope that hides ONLY the hidden signal -> drift from visible T4 only.
        vis_without_hidden = read_visible_drift_state(
            sdk._get_proj(), raw_props, visible_ids=frozenset({ent_id, vis_sig})
        )
        assert vis_without_hidden is not None
        assert vis_without_hidden["status"] == "drift"
        assert vis_without_hidden["reality_confidence"] > conf_full
        assert vis_only_hidden is not None  # entity itself visible; signals out of scope

        # 7. evaluate_entity_drift hides fully invisible signals -> clean
        clean_eval = evaluate_entity_drift(
            only_hidden_id,
            _raw_props(sdk, only_hidden_id),
            [{"id": hidden_only_sig, "text": "x", "credibility_tier": "T1",
              "observed_at": "2026-06-01T00:00:00+00:00",
              "props": {"contradictsOfficialState": True}}],
            vis_set=frozenset({only_hidden_id}),
        )
        assert clean_eval is not None
        assert clean_eval["status"] == "clean"
        assert clean_eval["reality_confidence"] == 1.0
    finally:
        sdk.close()


# ── Proof 7: ?drawer=drift deep-link & 0 new MCP tools ───────────────────────
def test_eval_track4_drawer_drift_deep_link_and_zero_new_mcp_tools(tmp_path, monkeypatch):
    monkeypatch.setenv("TORTOISE_DASHBOARD_URL", "https://dash.example.test")
    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "w3c1_mcp.db"),
        event_log_path=str(events / "events.jsonl"),
    )
    monkeypatch.setattr(mcp_server, "_get_org_sdk", lambda: sdk)
    tok_mode = mcp_server._transport_mode.set("http")
    tok_org = mcp_server._current_org_id.set(mcp_server.SELFHOST_ORG_ID)
    try:
        ent_id = _create_canonical(
            sdk, "Deep Link Target", system="External Tracker", external_id="EXT-555",
            object_kind="product-strategy:product",
        )["id"]
        sig_id = _attach_source_signal(
            sdk, ent_id, slug="deeplink-sig", text="Contradiction for deep link",
            tier="T2", observed_at=_days_ago(1),
        )

        # Direct builder wires ?drawer=drift cleanly
        url = build_workspace_url("entity", ent_id, drawer="drift", hosted=True)
        assert url is not None
        assert ent_id in url and "drawer=drift" in url

        # MCP search enrichment attaches ?drawer=drift for visible drifted hit
        search_payload = {
            "result": [{"id": ent_id, "name": "Deep Link Target", "objectKind": "core:Project"}]
        }
        s_meta, s_url = mcp_server._build_ui_enrichment_sync(
            "tortoise_search_knowledge", {"query": "Deep Link"}, search_payload
        )
        assert s_url is not None and "drawer=drift" in s_url
        assert s_meta is not None and s_meta["kind"] == "canonical_drift"
        assert s_meta["drift"]["system_name"] == "External Tracker"
        assert s_meta["drift"]["status"] == "drift"

        # MCP entity enrichment attaches ?drawer=drift + canonicalDrift summary
        e_meta, e_url = mcp_server._build_ui_enrichment_sync(
            "tortoise_get_entity", {"id": ent_id}, {"node": {"id": ent_id}}
        )
        assert e_url is not None and "drawer=drift" in e_url
        assert e_meta is not None and e_meta["kind"] == "entity_summary"
        assert e_meta["canonicalDrift"]["system_name"] == "External Tracker"

        # #16596: when the contradicting signal is hidden from the caller, the
        # deep-link drawer is NOT emitted (zero drift leak)
        with ep_visibility_scope(frozenset({ent_id})):
            h_meta, h_url = mcp_server._build_ui_enrichment_sync(
                "tortoise_search_knowledge", {"query": "Deep Link"}, search_payload
            )
            assert h_meta is None
            assert h_url is not None and "drawer=drift" not in h_url
            he_meta, he_url = mcp_server._build_ui_enrichment_sync(
                "tortoise_get_entity", {"id": ent_id}, {"node": {"id": ent_id}}
            )
            assert he_meta is not None and "canonicalDrift" not in he_meta
            assert he_url is not None and "drawer=drift" not in he_url
        _ = sig_id

        # Goals/work-routed canonical entity carries canonicalDrift too
        goal_id = _create_canonical(
            sdk, "Deep Link Goal", system="External Tracker", external_id="EXT-556",
            object_kind="core:goal",
        )["id"]
        _attach_source_signal(
            sdk, goal_id, slug="deeplink-goal-sig", text="Goal contradiction",
            tier="T2", observed_at=_days_ago(1),
        )
        g_meta, g_url = mcp_server._build_ui_enrichment_sync(
            "tortoise_get_entity", {"id": goal_id}, {"node": {"id": goal_id}}
        )
        assert g_meta is not None and g_meta["kind"] == "goal_cascade"
        assert g_meta["canonicalDrift"]["system_name"] == "External Tracker"
        assert g_url is not None and "drawer=drift" in g_url

        # The UI-enriched tool set stays the pre-existing one (the MCP surface
        # itself is frozen by config/surface-manifest.yml in CI).
        assert "tortoise_search_knowledge" in mcp_server._UI_ENRICHED_TOOLS
        assert "tortoise_get_entity" in mcp_server._UI_ENRICHED_TOOLS
    finally:
        mcp_server._transport_mode.reset(tok_mode)
        mcp_server._current_org_id.reset(tok_org)
        sdk.close()


def test_eval_track4_contradiction_targeting_and_hidden_source_tier(drift_env):
    """A bare system name is not a contradiction target; a hidden :Source
    cannot donate its credibility tier to a visible signal."""
    _client, _org_state, seed_sdk, _monkeypatch = drift_env
    register_canonical_system("External Tracker")
    sdk = seed_sdk()
    try:
        from tortoise.projection_eviction import _graph_query

        # (a) contradicts naming only the system must not flag the entity;
        #     the qualified system:external_id form does.
        ent_id = _create_canonical(
            sdk, "Target Scope", system="External Tracker", external_id="EXT-911",
        )["id"]
        _attach_point_signal(
            sdk, ent_id, text="Names only the system", tier="T1",
            observed_at=_days_ago(1), contradicts_via="ref",
            external_id="External Tracker",
        )
        state = read_visible_drift_state(sdk._get_proj(), _raw_props(sdk, ent_id))
        assert state is not None and state["status"] == "clean", state
        qualified = _attach_point_signal(
            sdk, ent_id, text="Names the record", tier="T1",
            observed_at=_days_ago(1), contradicts_via="ref",
            external_id="External Tracker:EXT-911",
        )
        state = read_visible_drift_state(sdk._get_proj(), _raw_props(sdk, ent_id))
        assert state is not None and state["status"] == "drift"
        assert [s["id"] for s in state["contradicting_signals"]] == [qualified]

        # (b) a visible signal with no declared tier inherits T1 from a visible
        #     :Source — but NOT from a source hidden by the caller's scope.
        hidden_ent = _create_canonical(
            sdk, "Hidden Source Tier", system="External Tracker", external_id="EXT-912",
        )["id"]
        src = sdk.register_source(
            "https://signals.example.test/hidden-tier-source", "document",
            title="Hidden authoritative", tier="T1", sourceDate=_days_ago(1),
        )
        src_id = str(src.get("id") or (src.get("node") or {}).get("id") or "https://signals.example.test/hidden-tier-source")
        pt = sdk.create_entity("point", "Untiered signal", pointKind="statement", status="live")["node"]
        pid = pt["id"]
        _graph_query(
            sdk._get_proj().g,
            "MATCH (n:Object {id:$nid}), (p:Point {id:$pid}), (s:Source) "
            "WHERE s.id = $sid OR s.url = $sid "
            "MERGE (p)-[:aboutObject]->(n) MERGE (p)-[:references]->(s) "
            "SET p.observedAt = $obs, p.contradictsOfficialState = true",
            {"nid": hidden_ent, "pid": pid, "sid": src_id, "obs": _days_ago(1)},
        )
        raw = _raw_props(sdk, hidden_ent)
        full = read_visible_drift_state(sdk._get_proj(), raw)
        assert full is not None and full["status"] == "drift"
        assert full["contradicting_signals"][0]["credibility_tier"] == "T1"
        scoped = read_visible_drift_state(
            sdk._get_proj(), raw, visible_ids=frozenset({hidden_ent, pid})
        )
        assert scoped is not None and scoped["status"] == "drift"
        assert scoped["contradicting_signals"][0]["credibility_tier"] is None
        assert scoped["reality_confidence"] > full["reality_confidence"]
    finally:
        sdk.close()


def test_eval_track4_canonical_system_registry_is_provider_agnostic():
    """Registry starts with public OSS connectors only and accepts any system."""
    assert canonical_drift.registered_canonical_systems() == {
        "github": "GitHub",
        "linear": "Linear",
    }
    register_canonical_system("External Tracker")
    assert canonical_drift.canonical_system_display("external tracker") == "External Tracker"
    unregister_canonical_system("External Tracker")
    assert canonical_drift.canonical_system_display("External Tracker") == "External Tracker"
    # externalIds binding only recognizes registered systems (provider-agnostic)
    props = {"externalIds": [{"provider": "External Tracker", "id": "X-1"}]}
    assert canonical_binding_from_props(props) is None
    register_canonical_system("External Tracker")
    binding = canonical_binding_from_props(props)
    assert binding is not None
    assert binding["external_id"] == "X-1"
    assert binding["system_name"] == "External Tracker"


def test_drift_actions_and_existing_sync_log_original_signal(drift_env, monkeypatch):
    import json

    from tests.test_reconciliation_feedback import pending, submit

    client, _, seed, _ = drift_env
    sdk = seed()
    try:
        eid = _create_canonical(sdk, "Writeback Target", system="External Tracker", external_id="GH-700")["id"]
        _attach_source_signal(
            sdk, eid, slug="wb-signal", text="Account said the deal slipped", tier="T1", observed_at=_days_ago(1)
        )
        monkeypatch.setattr(
            sm_routes, "_resolve_write_authority", lambda _: _ScopedWritebackPolicy({eid})
        )
        (item,) = pending(client, "drift")
        for action in ("snooze", "dismiss"):
            res = submit(client, item, action)
            assert not pending(client, "drift")
            submit(client, item, "undo", undo_id=res["undo_id"])
            assert pending(client, "drift")
        for action in ("snooze", "restore", "dismiss", "restore"):
            response = client.post(f"/v1/sense-making/drift/{eid}/{action}", json={})
            assert response.status_code == 200, response.text
        for snoozed in (True, False):
            response = client.post(f"/v1/sense-making/drift/{eid}/snooze", json={"snoozed": snoozed})
            assert response.status_code == 200, response.text
        rows = sdk._get_proj().g.ro_query(
            "MATCH (f:ReconciliationFeedback) WHERE f.undone IS NOT NULL RETURN f.snapshot"
        ).result_set
        assert len(rows) == 5
        for (raw,) in rows:
            label = json.loads(raw)
            assert label["pair_ids"] == item["pair_ids"]
            assert label["features"]["signal_count"] == 1
        sync = client.post(f"/v1/sense-making/drift/{eid}/writeback", json={})
        assert sync.status_code == 200, sync.text
        assert sync.json()["writeback"]["dry_run"]
        assert "undo_id" not in sync.json()
        (row,) = (
            sdk._get_proj()
            .g.ro_query("MATCH (f:ReconciliationFeedback {verdict:'sync'}) RETURN f.snapshot")
            .result_set
        )
        snapshot = json.loads(row[0])
        assert snapshot["pair_ids"] == item["pair_ids"]
        assert snapshot["features"]["signal_count"] == 1
    finally:
        sdk.close()
