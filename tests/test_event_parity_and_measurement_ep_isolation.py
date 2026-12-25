"""Wave 3B.2: Decision Event parity & definitional measurement EP isolation.

Verifies three behaviors:
  1. Definitional goal-measurement links (`measuredBy` / `hasTarget`) are NOT
     EP evidence factors — wiring a Goal to an Indicator/Target never moves the
     Goal's EP confidence (`docs/ONTOLOGY.md` §8 goal-measurement spine).
  2. A decision `:Event` keyed by `eventId` resolves real non-zero structural
     groundedness through `fetch_node_grounding` and
     `canonical_drift._entity_importance`.
  3. Probabilistic supersession + Lock-In + Restore work on a Decision `:Event`
     while preserving the Event decision-state table and reporting downstream
     `selectedIn` WorkItems / `dependsOn` Decisions non-destructively.
"""
from __future__ import annotations

import os

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
os.environ.setdefault("RATE_LIMIT_DISABLED", "1")

import pytest

from tortoise import canonical_drift
from tortoise.probabilistic_supersession import (
    BAND_LIKELY_SUPERSEDED,
    BAND_SETTLED,
    BAND_UNVERIFIED_CHALLENGE,
    approve_and_lock_in_supersession,
    corroborate_supersession,
    evaluate_and_record_supersession,
    fetch_node_grounding,
    make_transition_id,
    restore_superseded_node,
)
from tortoise.projection_eviction import _graph_query
from tortoise.sdk import TortoiseSDK


@pytest.fixture
def sdk(tmp_path):
    client = TortoiseSDK(
        db_path=str(tmp_path / "event_parity.db"),
        event_log_path=str(tmp_path / "events.jsonl"),
    )
    try:
        yield client
    finally:
        client.close()


def _attach_source_to_node(
    sdk: TortoiseSDK,
    node_id: str,
    url: str,
    *,
    tier: str = "T1",
) -> str:
    src = sdk.register_source(
        url,
        "document",
        title=f"Source {url}",
        credibilityTier=tier,
    )
    sid = src.get("id") or (src.get("node") or {}).get("id") or url
    _graph_query(
        sdk._get_proj().g,
        "MATCH (n) WHERE (n.id = $nid OR n.eventId = $nid OR n.url = $nid) "
        "MATCH (s:Source) WHERE s.id = $sid OR s.url = $url "
        "MERGE (n)-[:references]->(s)",
        {"nid": node_id, "sid": sid, "url": url},
    )
    return sid


def _node_row(sdk: TortoiseSDK, node_id: str) -> dict:
    rows = sdk._get_proj().g.ro_query(
        "MATCH (n) WHERE (n.id = $nid OR n.eventId = $nid OR n.url = $nid) "
        "RETURN labels(n), properties(n) LIMIT 1",
        params={"nid": node_id},
    ).result_set
    assert rows, f"no node found for {node_id!r}"
    return {"labels": list(rows[0][0] or ()), "props": dict(rows[0][1] or {})}


# ── 1. Definitional measurement links are EP-inert ───────────────────────────

def test_measurement_links_do_not_move_goal_ep_confidence(sdk):
    goal_id = sdk.create_entity(
        "object", "Goal: reduce latency", objectKind="core:goal", status="live"
    )["node"]["id"]
    ind_id = sdk.create_entity(
        "object", "Indicator: p95 latency", objectKind="core:indicator", status="live"
    )["node"]["id"]
    tgt_id = sdk.create_entity(
        "object", "Target: p95 <= 200ms", objectKind="core:target", status="live"
    )["node"]["id"]

    # A real evidential factor gives the Goal a non-default belief.
    evidence = sdk.create_entity(
        "point", "Latency is a strategic requirement", status="live"
    )["node"]["id"]
    sdk._set_point_baseline(evidence, 8.0, 2.0)
    sdk._create_operator("IMPL", evidence, [goal_id], direction="bidirectional")

    ep = sdk._get_ep()
    n, _converged = ep.run([goal_id], max_hops=2)
    assert n > 0
    before = _node_row(sdk, goal_id)["props"]
    before_posterior = (
        float(before["posterior_alpha"]),
        float(before["posterior_beta"]),
    )
    before_conf = float(before["confidence"])
    assert before_conf != pytest.approx(0.5)

    # Definitional measurement wiring (bidirectional default: worst case if it
    # were treated as a factor).
    sdk.link_entities("measuredBy", goal_id, ind_id)
    sdk.link_entities("hasTarget", goal_id, tgt_id)
    sdk.link_entities("hasTarget", ind_id, tgt_id)

    ep2 = sdk._get_ep()
    factors = ep2._affected_factors({goal_id})
    factor_pairs = {tuple(f[2]) for f in factors}
    assert (goal_id, ind_id) not in factor_pairs, factors
    assert (goal_id, tgt_id) not in factor_pairs, factors
    assert (ind_id, tgt_id) not in factor_pairs, factors

    ep2.run([goal_id], max_hops=2)
    after = _node_row(sdk, goal_id)["props"]
    after_posterior = (
        float(after["posterior_alpha"]),
        float(after["posterior_beta"]),
    )
    after_conf = float(after["confidence"])
    assert after_posterior == pytest.approx(before_posterior, rel=1e-6, abs=1e-9)
    assert after_conf == pytest.approx(before_conf, rel=1e-6, abs=1e-9)


def test_definitional_measurement_links_stay_ep_inert_on_operator_affected_and_cache_paths(sdk):
    """The definitional measurement spine never moves EP confidence, however it is written.

    Covers the three paths a single direct-edge filter leaves open:
    operator-mediated ``measuredBy`` / ``hasTarget``; the affected-set traversal
    dragging a far endpoint in (and recomputing its belief); and stale persisted
    edge messages on an excluded edge seeding the tilt cache.
    """
    # Indicator with a real persisted confidence (supported by a strong source).
    ind_id = sdk.create_entity(
        "object", "Indicator: p95 latency", objectKind="core:indicator", status="live"
    )["node"]["id"]
    evidence = sdk.create_entity(
        "point", "Indicator is well supported", status="live"
    )["node"]["id"]
    sdk._set_point_baseline(evidence, 9.0, 1.0)
    sdk._create_operator("IMPL", evidence, [ind_id], direction="bidirectional")
    sdk._get_ep().run([ind_id], max_hops=2)
    ind_before = float(_node_row(sdk, ind_id)["props"]["confidence"])
    assert ind_before != pytest.approx(0.5)

    # Operator-mediated definitional links are not epistemic factors.
    goal_id = sdk.create_entity(
        "object", "Goal: reliability", objectKind="core:goal", status="live"
    )["node"]["id"]
    target_id = sdk.create_entity(
        "object", "Target: 99.9%", objectKind="core:target", status="live"
    )["node"]["id"]
    sdk._create_operator("IMPL", goal_id, [ind_id], label="measuredBy", direction="<->")
    sdk._create_operator("IMPL", goal_id, [target_id], label="hasTarget", direction="<->")
    ep = sdk._get_ep()
    factors = ep._affected_factors({goal_id})
    assert not any(f[4] in ("measuredBy", "hasTarget") for f in factors), factors
    goal_before = _node_row(sdk, goal_id)["props"].get("confidence")
    ep.run([goal_id], max_hops=2)
    goal_after = _node_row(sdk, goal_id)["props"].get("confidence")
    assert goal_after == goal_before
    ind_after = float(_node_row(sdk, ind_id)["props"]["confidence"])
    assert ind_after == pytest.approx(ind_before)

    # Direct definitional edges neither admit the far endpoint into the affected
    # set nor let stale persisted messages on the excluded edge bias the goal.
    goal2 = sdk.create_entity(
        "object", "Goal2: throughput", objectKind="core:goal", status="live"
    )["node"]["id"]
    ind2 = sdk.create_entity(
        "object", "Indicator2: rps", objectKind="core:indicator", status="live"
    )["node"]["id"]
    neutral = sdk.create_entity(
        "point", "Neutral goal evidence", status="live"
    )["node"]["id"]
    sdk._set_point_baseline(neutral, 5.0, 5.0)
    sdk._create_operator("IMPL", neutral, [goal2], direction="bidirectional")
    sdk.link_entities("measuredBy", goal2, ind2)
    ep2 = sdk._get_ep()
    ep2.run([goal2], max_hops=1)
    assert ind2 not in ep2._last_affected
    clean_conf = float(_node_row(sdk, goal2)["props"]["confidence"])
    _graph_query(
        sdk._get_proj().g,
        "MATCH (a)-[r]->(b) WHERE a.id = $a AND b.id = $b AND r.label = 'measuredBy' "
        "SET r.back_msg_alpha = 3.0, r.back_msg_beta = 0.2, "
        "    r.msg_alpha = 0.2, r.msg_beta = 3.0",
        {"a": goal2, "b": ind2},
    )
    sdk._get_ep().run([goal2], max_hops=1)
    stale_conf = float(_node_row(sdk, goal2)["props"]["confidence"])
    assert stale_conf == pytest.approx(clean_conf, rel=1e-4, abs=1e-6)

    # The forward-message probe anchors on `o:Point`, so a direct
    # `measuredBy` edge between two :Point nodes must also ignore a stale
    # persisted message when the destination is affected through its own factor.
    p_src = sdk.create_entity(
        "point", "Measurement source point", status="live"
    )["node"]["id"]
    p_dst = sdk.create_entity(
        "point", "Measurement target point", status="live"
    )["node"]["id"]
    p_ev = sdk.create_entity(
        "point", "Measurement target evidence", status="live"
    )["node"]["id"]
    sdk._set_point_baseline(p_ev, 9.0, 1.0)
    sdk._create_operator("IMPL", p_ev, [p_dst], direction="bidirectional")
    sdk.link_entities("measuredBy", p_src, p_dst)
    sdk._get_ep().run([p_dst], max_hops=2)
    p_clean = float(_node_row(sdk, p_dst)["props"]["confidence"])
    _graph_query(
        sdk._get_proj().g,
        "MATCH (a)-[r]->(b) WHERE a.id = $a AND b.id = $b AND r.label = 'measuredBy' "
        "SET r.msg_alpha = 3.0, r.msg_beta = 0.2",
        {"a": p_src, "b": p_dst},
    )
    sdk._get_ep().run([p_dst], max_hops=2)
    p_stale = float(_node_row(sdk, p_dst)["props"]["confidence"])
    assert p_stale == pytest.approx(p_clean, rel=1e-4, abs=1e-6)

    # The anchors/dream selector must not admit definitional edges/operators
    # either, so compute_confidence(anchors=[goal]) never seeds the far endpoint.
    assert sdk._select_subgraph([goal_id], max_hops=2) == ([], set())
    ind2_ev = sdk.create_entity(
        "point", "Indicator2 evidence", status="live"
    )["node"]["id"]
    sdk._set_point_baseline(ind2_ev, 9.0, 1.0)
    sdk._create_operator("IMPL", ind2_ev, [ind2], direction="bidirectional")
    sdk._get_ep().run([ind2], max_hops=2)
    ind2_before = float(_node_row(sdk, ind2)["props"]["confidence"])
    assert sdk._select_subgraph([goal2], max_hops=2)[1] == set()
    sdk._compute_confidence(anchors=[goal2], max_hops=2)
    assert ind2 not in (sdk._get_ep()._last_affected or set())
    ind2_after = float(_node_row(sdk, ind2)["props"]["confidence"])
    assert ind2_after == pytest.approx(ind2_before, rel=1e-9, abs=1e-9)


# ── 2. Decision Event (eventId-keyed) groundedness parity ────────────────────

def test_decision_event_keyed_by_event_id_has_real_groundedness(sdk):
    event_id = "decision-event-groundedness-1"
    _graph_query(
        sdk._get_proj().g,
        "CREATE (e:Event {eventId: $eid, eventKind: 'decision', status: 'live', "
        "  name: 'Adopt canary rollout', altitude: 'spine'})",
        {"eid": event_id},
    )
    source_ids = [
        _attach_source_to_node(
            sdk, event_id,
            f"https://docs.example.test/decision-{idx}", tier=tier,
        )
        for idx, tier in enumerate(("T1", "T1", "T2"), start=1)
    ]
    assert len(set(source_ids)) == 3

    proj = sdk._get_proj()
    grounding, locked = fetch_node_grounding(proj, event_id)
    assert locked is False
    assert float(grounding.get("score") or 0.0) > 0.0, grounding
    assert grounding.get("stage") in ("emerging", "established"), grounding

    props = _node_row(sdk, event_id)["props"]
    assert "id" not in props  # purely eventId-keyed legacy shape
    importance = canonical_drift._entity_importance(
        proj, event_id, ["Event"], props
    )
    # altitude='spine' contributes 0.5; real grounding adds the other 0.5*score.
    assert importance > 0.5, importance

    # Control: same kind/altitude with no sources has zero grounding and only
    # the altitude half of importance.
    bare_id = "decision-event-bare-1"
    _graph_query(
        proj.g,
        "CREATE (e:Event {eventId: $eid, eventKind: 'decision', status: 'live', "
        "  name: 'Bare decision', altitude: 'spine'})",
        {"eid": bare_id},
    )
    bare_grounding, _ = fetch_node_grounding(proj, bare_id)
    assert float(bare_grounding.get("score") or 0.0) == 0.0
    bare_importance = canonical_drift._entity_importance(
        proj, bare_id, ["Event"], _node_row(sdk, bare_id)["props"]
    )
    assert importance > bare_importance

    # Secondary-key resolution: a node carrying both id and a DIFFERENT eventId
    # resolves by either key (writer parity), not only coalesce's first value.
    dual_canonical_id = "event-canonical-dual-1"
    dual_event_id = "legacy-event-secondary-1"
    _graph_query(
        proj.g,
        "CREATE (e:Event {id: $cid, eventId: $eid, "
        "  eventKind: 'decision', status: 'live', name: 'Dual-key decision', "
        "  altitude: 'spine', createdAt: '2025-01-01T00:00:00Z', "
        "  supersessionLockedIn: true})",
        {"cid": dual_canonical_id, "eid": dual_event_id},
    )
    _attach_source_to_node(
        sdk, dual_event_id, "https://docs.example.test/dual-1", tier="T1"
    )
    _graph_query(
        proj.g,
        "MATCH (e:Event {id: $cid}) "
        "OPTIONAL MATCH (e)-[:references]->(ds:Source) "
        "REMOVE ds.ingestedAt, ds.createdAt, ds.sourceDate "
        "WITH e "
        "CREATE (p:Point {id: 'dual-claim-1', content: 'Supporting claim', status: 'live'}) "
        "CREATE (s:Source {id: 'dual-claim-src-1', url: 'https://docs.example.test/dual-claim-1', "
        "  credibilityTier: 'T2', sourceKind: 'document'}) "
        "CREATE (g:Object {id: 'dual-goal-1', name: 'Dual Key Goal', "
        "  objectKind: 'core:goal', status: 'live'}) "
        "CREATE (p)-[:aboutEvent]->(e), (p)-[:references]->(s), (e)-[:addresses]->(g)",
        {"cid": dual_canonical_id},
    )
    dual_g_by_id, locked_by_id = fetch_node_grounding(proj, dual_canonical_id)
    dual_g_by_eid, locked_by_eid = fetch_node_grounding(proj, dual_event_id)
    assert locked_by_id is True
    assert locked_by_eid is True
    assert dual_g_by_eid == dual_g_by_id
    assert dual_g_by_eid["goal_links"] >= 1, dual_g_by_eid
    assert dual_g_by_eid["distinct_sources"] >= 2, dual_g_by_eid
    assert dual_g_by_eid["distinct_neighbor_kinds"] >= 1, dual_g_by_eid
    assert dual_g_by_eid["recency_factor"] < 1.0, dual_g_by_eid
    assert float(dual_g_by_eid.get("score") or 0.0) > 0.0, dual_g_by_eid

    # A :Source sharing the Event's url must not win the meta lookup
    # (the Event stays locked-in; the Source carries no lock-in flag).
    shared_url = "https://docs.example.test/shared-url"
    sdk.register_source(shared_url, "document", title="Shared source")
    _graph_query(
        proj.g,
        "MATCH (e:Event {id:$cid}) SET e.url = $u",
        {"cid": dual_canonical_id, "u": shared_url},
    )
    _by_url, locked_by_url = fetch_node_grounding(proj, shared_url)
    assert locked_by_url is True

    # Creation order must not let the :Source win the same url lookup.
    late_url = "https://docs.example.test/shared-url-late"
    sdk.register_source(late_url, "document", title="Shared source late")
    _graph_query(
        proj.g,
        "CREATE (e:Event {id: 'late-url-event-1', eventId: 'late-url-event-1', "
        "  eventKind: 'decision', status: 'live', name: 'Late url decision', "
        "  altitude: 'spine', url: $u, supersessionLockedIn: true})",
        {"u": late_url},
    )
    _late_by_url, locked_late_by_url = fetch_node_grounding(proj, late_url)
    assert locked_late_by_url is True

    # A legacy url-keyed :Source (id = url) must not win either.
    legacy_url = "https://docs.example.test/shared-url-legacy"
    _graph_query(
        proj.g,
        "CREATE (s:Source {id: $u, url: $u, credibilityTier: 'T2', "
        "  sourceKind: 'document'})",
        {"u": legacy_url},
    )
    _graph_query(
        proj.g,
        "CREATE (e:Event {id: 'legacy-url-event-1', eventId: 'legacy-url-event-1', "
        "  eventKind: 'decision', status: 'live', name: 'Legacy url decision', "
        "  altitude: 'spine', url: $u, supersessionLockedIn: true})",
        {"u": legacy_url},
    )
    _legacy_by_url, locked_legacy_by_url = fetch_node_grounding(proj, legacy_url)
    assert locked_legacy_by_url is True


# ── 3. Decision Event supersession / Lock-In / Restore ───────────────────────

def _seed_established_decision_event(sdk: TortoiseSDK, name: str) -> str:
    decision_id = sdk.create_entity(
        "event", name, eventKind="decision", status="live"
    )["node"]["id"]
    for idx, tier in enumerate(("T1", "T1", "T2"), start=1):
        _attach_source_to_node(
            sdk, decision_id,
            f"https://docs.example.test/{name.lower().replace(' ', '-')}-{idx}",
            tier=tier,
        )
    return decision_id


def test_decision_event_probabilistic_supersession_lock_in_restore_and_downstream(sdk):
    old_id = _seed_established_decision_event(sdk, "Adopt Legacy Gateway")
    new_id = sdk.create_entity(
        "event", "Adopt New Gateway", eventKind="decision", status="live"
    )["node"]["id"]

    # A concluded decision that selected a WorkItem (the selection door stamps
    # endedAt, so this is the 'concluded, live' row of the decision table).
    work_item_id = sdk.create_entity(
        "object", "Implement new gateway migration",
        objectKind="core:WorkItem", status="live",
    )["node"]["id"]
    sdk.link_entities("selectedIn", work_item_id, old_id)

    # A downstream Decision that depends on the superseded decision.
    downstream_id = sdk.create_entity(
        "event", "Migrate traffic to new gateway", eventKind="decision", status="live"
    )["node"]["id"]
    sdk.link_entities("dependsOn", downstream_id, old_id)

    old_before = _node_row(sdk, old_id)["props"]
    assert old_before.get("status", "live") == "live"
    assert old_before.get("endedAt")

    # Band 1: single low-authority challenge keeps predecessor live.
    should_settle, band1 = evaluate_and_record_supersession(
        sdk, old_id, new_id, label="Event",
        extra_sources=[{"id": "chat-mention-1", "sourceKind": "agentSession"}],
    )
    assert should_settle is False
    assert band1["band"] == BAND_UNVERIFIED_CHALLENGE
    assert set(band1["needs_review"]) == {work_item_id, downstream_id}
    old_band1 = _node_row(sdk, old_id)["props"]
    assert old_band1.get("status", "live") == "live"
    assert old_band1.get("supersessionBand") == BAND_UNVERIFIED_CHALLENGE

    # Band 2: independent corroboration moves to likely_superseded, predecessor
    # still preserved.
    band2 = corroborate_supersession(
        sdk, old_id, new_id,
        sources=[{"id": "corroboration-src-2", "credibilityTier": "T1"}],
    )
    assert band2["band"] == BAND_LIKELY_SUPERSEDED
    assert _node_row(sdk, old_id)["props"].get("status", "live") == "live"

    # Lock-In settles to Band 3: Event status becomes superseded with lineage,
    # decision-table requirement (endedAt set) satisfied, no Point-only props or
    # CORRECTS edge written, and downstream work reported non-destructively.
    locked = approve_and_lock_in_supersession(
        sdk, old_id, new_id=new_id, actor_id="owner-actor", reason="ratified",
    )
    assert locked["band"] == BAND_SETTLED
    assert locked["locked_in"] is True
    assert locked["superseded"] is True
    assert set(locked["needs_review"]) == {work_item_id, downstream_id}
    assert {d["id"] for d in locked["needs_review_details"]} == {
        work_item_id, downstream_id,
    }

    old_after = _node_row(sdk, old_id)["props"]
    assert old_after["status"] == "superseded"
    assert old_after.get("endedAt")
    assert old_after.get("supersededBy") == "Adopt New Gateway"
    assert old_after.get("supersededAt")
    assert old_after.get("supersessionLockedIn") is True
    assert not old_after.get("outdated")
    assert old_after.get("eventKind") == "decision"

    proj = sdk._get_proj()
    corrects = proj.g.ro_query(
        "MATCH ()-[r:CORRECTS]->(old:Event {id: $oid}) RETURN count(r)",
        params={"oid": old_id},
    ).result_set[0][0]
    assert corrects == 0

    # Non-destructive: downstream WorkItem and dependent Decision survive intact.
    work_row = _node_row(sdk, work_item_id)
    assert work_row["props"].get("status", "live") == "live"
    assert proj.g.ro_query(
        "MATCH (w:Object {id: $wid})-[:selectedIn]->(d:Event {id: $did}) "
        "RETURN count(*)",
        params={"wid": work_item_id, "did": old_id},
    ).result_set[0][0] == 1
    dep_row = _node_row(sdk, downstream_id)
    assert dep_row["props"].get("status", "live") == "live"
    assert proj.g.ro_query(
        "MATCH (dep:Event {id: $dep})-[:INPUT {idx: 0}]->"
        "(op:Point {is_operator: true, op_type: 'coherence', label: 'dependsOn'})"
        "-[r:IMPL]->(d:Event {id: $did}) "
        "WHERE r.idx > 0 "
        "RETURN count(op)",
        params={"dep": downstream_id, "did": old_id},
    ).result_set[0][0] == 1

    # Restore returns cleanly to the prior active (concluded, live) state.
    restored = restore_superseded_node(
        sdk, old_id, actor_id="owner-actor", reason="undo",
    )
    assert restored["status"] == "live"
    assert restored["label"] == "Event"
    old_restored = _node_row(sdk, old_id)["props"]
    assert old_restored["status"] == "live"
    assert old_restored.get("endedAt") == old_before.get("endedAt")
    assert old_restored.get("supersededBy") is None
    assert old_restored.get("supersededAt") is None
    assert old_restored.get("supersessionLockedIn") is False
    assert old_restored.get("supersessionBand") is None
    assert not old_restored.get("outdated")
    assert old_restored.get("eventKind") == "decision"

    # Automatic SPRT Band-3 settlement works on a Decision Event too.
    settled = corroborate_supersession(
        sdk, old_id, new_id,
        sources=[
            {"id": "auto-src-1", "credibilityTier": "T1"},
            {"id": "auto-src-2", "credibilityTier": "T1"},
            {"id": "auto-src-3", "credibilityTier": "T2"},
        ],
        verifications=1,
    )
    assert settled["superseded"] is True
    assert settled["band"] == BAND_SETTLED
    assert _node_row(sdk, old_id)["props"]["status"] == "superseded"
    assert set(settled["needs_review"]) == {work_item_id, downstream_id}
    restore_superseded_node(sdk, old_id, actor_id="owner-actor", reason="undo-2")
    assert _node_row(sdk, old_id)["props"]["status"] == "live"


def test_open_decision_event_supersession_stamps_and_restore_clears_ended_at(sdk):
    old_id = _seed_established_decision_event(sdk, "Decide On-Prem")
    new_id = _seed_established_decision_event(sdk, "Decide Cloud")
    old_before = _node_row(sdk, old_id)["props"]
    assert old_before.get("status", "live") == "live"
    assert not old_before.get("endedAt")

    locked = approve_and_lock_in_supersession(
        sdk, old_id, new_id=new_id, actor_id="owner-actor", reason="switched",
    )
    assert locked["band"] == BAND_SETTLED
    old_locked = _node_row(sdk, old_id)["props"]
    assert old_locked["status"] == "superseded"
    # Replaced-before-concluding row requires endedAt to be set.
    assert old_locked.get("endedAt")
    assert old_locked.get("supersededBy") == "Decide Cloud"

    restore_superseded_node(sdk, old_id, actor_id="owner-actor", reason="undo")
    old_restored = _node_row(sdk, old_id)["props"]
    assert old_restored["status"] == "live"
    assert not old_restored.get("endedAt")
    assert old_restored.get("supersededBy") is None
    assert old_restored.get("supersessionStampedEndedAt") is None


def test_terminal_event_supersession_guards_and_visibility_filtering(sdk):
    old_id = _seed_established_decision_event(sdk, "Adopt Alpha")
    new_id = _seed_established_decision_event(sdk, "Adopt Beta")
    other_id = _seed_established_decision_event(sdk, "Adopt Gamma")
    live_a = _seed_established_decision_event(sdk, "Adopt Delta")

    approve_and_lock_in_supersession(sdk, old_id, new_id=new_id, actor_id="owner")

    # A terminal Event is never re-superseded: lineage and prior status survive.
    with pytest.raises(ValueError, match="already terminal"):
        corroborate_supersession(sdk, old_id, other_id, verifications=1)
    with pytest.raises(ValueError, match="already terminal"):
        approve_and_lock_in_supersession(sdk, old_id, new_id=other_id, actor_id="owner")
    old_after = _node_row(sdk, old_id)["props"]
    assert old_after["status"] == "superseded"
    assert old_after["supersededBy"] == "Adopt Beta"
    assert old_after["supersessionPriorStatus"] == "live"
    assert _node_row(sdk, other_id)["props"].get("supersessionTargetId") is None

    # Invalid successors are refused (terminal, missing, wrong family, self) on
    # both the settle path and the Band 1/2 contention path.
    object_id = sdk.create_entity(
        "object", "Not a decision event", objectKind="core:note", status="live",
    )["node"]["id"]
    for bad in (old_id, "does-not-exist", object_id, live_a):
        with pytest.raises(ValueError):
            approve_and_lock_in_supersession(sdk, live_a, new_id=bad, actor_id="owner")
        with pytest.raises(ValueError):
            evaluate_and_record_supersession(
                sdk, live_a, bad, label="Event",
                extra_sources=[{"id": "bad-cand-src", "sourceKind": "agentSession"}],
            )
    live_a_props = _node_row(sdk, live_a)["props"]
    assert live_a_props.get("status", "live") == "live"
    assert live_a_props.get("supersessionBand") is None

    # Restore returns to the true prior status (live), not a dead-word fallback.
    restore_superseded_node(sdk, old_id, actor_id="owner")
    restored = _node_row(sdk, old_id)["props"]
    assert restored["status"] == "live"
    assert restored.get("supersededBy") is None

    # Restore refuses a record with no supersession state: a called-off or draft
    # decision keeps its lifecycle word instead of becoming concluded/live.
    called_off_id = sdk.create_entity(
        "event", "Called off", eventKind="decision", status="live"
    )["node"]["id"]
    sdk.update_knowledge(
        called_off_id, status="deprecated", endedAt="2025-01-01T00:00:00Z"
    )
    with pytest.raises(ValueError, match="no supersession state"):
        restore_superseded_node(sdk, called_off_id, actor_id="owner")
    called_off_props = _node_row(sdk, called_off_id)["props"]
    assert called_off_props["status"] == "deprecated"
    assert called_off_props["endedAt"] == "2025-01-01T00:00:00Z"
    draft_id = sdk.create_entity(
        "event", "Draft decision", eventKind="decision", status="draft"
    )["node"]["id"]
    with pytest.raises(ValueError, match="no supersession state"):
        restore_superseded_node(sdk, draft_id, actor_id="owner")
    assert _node_row(sdk, draft_id)["props"]["status"] == "draft"

    # Downstream neighbours outside the caller's visibility scope are not named.
    work_item_id = sdk.create_entity(
        "object", "Hidden migration", objectKind="core:WorkItem", status="live",
    )["node"]["id"]
    sdk.link_entities("selectedIn", work_item_id, live_a)
    hidden = type("Visibility", (), {"allowed_ids": {live_a, new_id}})()
    locked = approve_and_lock_in_supersession(
        sdk, live_a, new_id=new_id, actor_id="owner", visibility=hidden,
    )
    assert locked["superseded"] is True
    assert locked["needs_review"] == []
    assert locked["needs_review_details"] == []


def test_event_settle_refuses_unlanded_write(sdk, monkeypatch):
    old_id = _seed_established_decision_event(sdk, "Adopt Unlanded")
    new_id = _seed_established_decision_event(sdk, "Adopt Unlanded 2")
    monkeypatch.setattr(sdk, "update_knowledge", lambda *a, **k: {})
    with pytest.raises(ValueError, match="matched no row"):
        approve_and_lock_in_supersession(
            sdk, old_id, new_id=new_id, actor_id="owner"
        )


def test_restore_admits_only_a_superseded_predecessor_under_any_key(sdk):
    proj = sdk._get_proj()
    old_id = sdk.create_entity("point", "Old latency budget is 500ms")["node"]["id"]
    new_id = sdk.create_entity("point", "New latency budget is 200ms")["node"]["id"]
    sdk.supersede_knowledge(old_id, new_id)
    # The successor carries supersessionBand/lock-in too; it is not a predecessor.
    with pytest.raises(ValueError, match="no supersession state"):
        restore_superseded_node(sdk, new_id)

    # A predecessor left live by a lost Band-1 challenge and later archived must
    # not be reactivated by restoring it.
    challenged_id = sdk.create_entity(
        "object", "Challenged goal", objectKind="core:goal"
    )["node"]["id"]
    challenger_id = sdk.create_entity(
        "object", "Challenger goal", objectKind="core:goal"
    )["node"]["id"]
    evaluate_and_record_supersession(
        sdk, challenged_id, challenger_id, label="Object",
        extra_sources=[{"id": "chat-mention-1", "sourceKind": "agentSession"}],
    )
    _graph_query(
        proj.g,
        "MATCH (n:Object {id:$nid}) SET n.status = 'archived'",
        {"nid": challenged_id},
    )
    with pytest.raises(ValueError, match="no supersession state"):
        restore_superseded_node(sdk, challenged_id)
    assert _node_row(sdk, challenged_id)["props"]["status"] == "archived"

    # A genuinely superseded predecessor retired to 'archived' keeps that word.
    retired_id = sdk.create_entity("point", "Retired predecessor")["node"]["id"]
    retired_new = sdk.create_entity("point", "Retiring successor")["node"]["id"]
    sdk.supersede_knowledge(retired_id, retired_new)
    _graph_query(
        proj.g,
        "MATCH (n:Point {id:$nid}) SET n.status = 'archived'",
        {"nid": retired_id},
    )
    with pytest.raises(ValueError, match="no supersession state"):
        restore_superseded_node(sdk, retired_id)
    assert _node_row(sdk, retired_id)["props"]["status"] == "archived"

    # A url alias resolves to the canonical node and performs the real write.
    alias_old = sdk.create_entity(
        "point", "Aliased predecessor", url="https://ex.test/alias-old"
    )["node"]["id"]
    alias_new = sdk.create_entity("point", "Aliased successor")["node"]["id"]
    sdk.supersede_knowledge(alias_old, alias_new)
    restored = restore_superseded_node(sdk, "https://ex.test/alias-old")
    assert restored["status"] == "live"
    assert _node_row(sdk, alias_old)["props"]["status"] == "live"

    # Invalidation (outdated + CORRECTS, status still live) is not a supersession.
    inv_a = sdk.create_entity("point", "Invalidated claim")["node"]["id"]
    inv_b = sdk.create_entity("point", "Corrected claim")["node"]["id"]
    sdk.update_knowledge(
        inv_a, invalid_at="2025-01-01T00:00:00Z", corrected_by_id=inv_b
    )
    with pytest.raises(ValueError, match="no supersession state"):
        restore_superseded_node(sdk, inv_a)
    assert proj.g.ro_query(
        "MATCH (:Point)-[r:CORRECTS]->(p:Point {id:$i}) RETURN count(r)",
        params={"i": inv_a},
    ).result_set == [[1]]

    # A dual-key successor addressed by its secondary key is still stamped.
    dual_old = _seed_established_decision_event(sdk, "Adopt Dual Old")
    dual_new = sdk.create_entity(
        "event", "Adopt Dual New", eventKind="decision", status="live"
    )["node"]["id"]
    _graph_query(
        proj.g,
        "MATCH (e:Event {id:$id}) SET e.eventId = 'ev-new-legacy-1'",
        {"id": dual_new},
    )
    approve_and_lock_in_supersession(
        sdk, make_transition_id(dual_old, "ev-new-legacy-1"), actor_id="u1"
    )
    dual_new_props = _node_row(sdk, dual_new)["props"]
    assert dual_new_props.get("supersessionLockedIn") is True
    assert dual_new_props.get("supersessionBand") == BAND_SETTLED

    # Two distinct nodes may share a url; a shared lookup key is not identity.
    shared_a = sdk.create_entity(
        "point", "Shared url A", url="https://ex.test/shared"
    )["node"]["id"]
    shared_b = sdk.create_entity(
        "point", "Shared url B", url="https://ex.test/shared"
    )["node"]["id"]
    sdk.supersede_knowledge(shared_a, shared_b)
    assert _node_row(sdk, shared_a)["props"]["status"] == "superseded"

    # A stale transition id must not redirect the restore to another successor.
    with pytest.raises(ValueError, match="does not match the current candidate"):
        restore_superseded_node(sdk, make_transition_id(retired_id, shared_b))

    # A shared url does not amalgamate two distinct nodes' grounding.
    _attach_source_to_node(
        sdk, shared_a, "https://docs.example.test/shared-a-src", tier="T1"
    )
    _attach_source_to_node(
        sdk, shared_b, "https://docs.example.test/shared-b-src", tier="T1"
    )
    g_a, _ = fetch_node_grounding(proj, shared_a)
    g_b, _ = fetch_node_grounding(proj, shared_b)
    assert g_a["distinct_sources"] == g_b["distinct_sources"] == 1


    # A stale transition id cannot direct an approve at a different successor.
    stale_old = sdk.create_entity(
        "object", "Stale approve old", objectKind="core:goal"
    )["node"]["id"]
    stale_cand = sdk.create_entity(
        "object", "Stale approve candidate", objectKind="core:goal"
    )["node"]["id"]
    stale_other = sdk.create_entity(
        "object", "Stale approve other", objectKind="core:goal"
    )["node"]["id"]
    for idx in range(1, 4):
        _attach_source_to_node(
            sdk, stale_old, f"https://docs.example.test/stale-{idx}", tier="T1"
        )
    should_settle, _ = evaluate_and_record_supersession(
        sdk, stale_old, stale_cand, label="Object",
        extra_sources=[{"id": "stale-chal-1", "sourceKind": "agentSession"}],
    )
    assert should_settle is False
    with pytest.raises(ValueError, match="does not match the current candidate"):
        approve_and_lock_in_supersession(
            sdk, make_transition_id(stale_old, stale_other), actor_id="u1"
        )


def test_approve_refuses_already_superseded_and_invalidated_targets(sdk):
    a = sdk.create_entity("object", "Approve A", objectKind="core:goal")["node"]["id"]
    b = sdk.create_entity("object", "Approve B", objectKind="core:goal")["node"]["id"]
    c = sdk.create_entity("object", "Approve C", objectKind="core:goal")["node"]["id"]
    approve_and_lock_in_supersession(sdk, a, new_id=b, actor_id="u1")
    with pytest.raises(ValueError, match="already terminal"):
        approve_and_lock_in_supersession(sdk, a, new_id=c, actor_id="u1")
    assert _node_row(sdk, a)["props"].get("supersededBy") == "Approve B"
    other_props = _node_row(sdk, c)["props"]
    assert other_props.get("supersessionTargetId") is None
    assert not other_props.get("supersessionLockedIn")

    # A Point's `outdated` marker (invalidation) is not supersession state.
    p = sdk.create_entity("point", "Invalidated target")["node"]["id"]
    b2 = sdk.create_entity("point", "Corrector")["node"]["id"]
    c2 = sdk.create_entity("point", "Challenger")["node"]["id"]
    sdk.update_knowledge(p, invalid_at="2025-01-01T00:00:00Z", corrected_by_id=b2)
    for idx in range(1, 4):
        _attach_source_to_node(
            sdk, p, f"https://docs.example.test/inv-{idx}", tier="T1"
        )
    should_settle, _ = evaluate_and_record_supersession(
        sdk, p, c2, label="Point",
        extra_sources=[{"id": "inv-chal-1", "sourceKind": "agentSession"}],
    )
    assert should_settle is False
    with pytest.raises(ValueError, match="already terminal"):
        approve_and_lock_in_supersession(sdk, p, new_id=c2, actor_id="u1")
    p_props = _node_row(sdk, p)["props"]
    assert p_props.get("supersessionBand") != BAND_SETTLED
    assert not p_props.get("supersessionLockedIn")


def test_batch_grounding_keeps_neighbour_sharing_a_lookup_key(sdk):
    from tortoise.sense_making import _batch_compute_spine_grounding

    proj = sdk._get_proj()
    anchor = sdk.create_entity(
        "object", "Anchor goal", objectKind="core:goal", status="live"
    )["node"]["id"]
    _graph_query(
        proj.g,
        "MATCH (o:Object {id:$a}) "
        "CREATE (p:Point {eventId: $a, content: 'neighbour', status: 'live'}) "
        "CREATE (o)-[:related]->(p)",
        {"a": anchor},
    )
    grounding, _ = fetch_node_grounding(proj, anchor)
    batch = _batch_compute_spine_grounding(
        proj.g,
        [{
            "id": anchor,
            "layer": "Object",
            "raw_props": {
                "id": anchor,
                "status": "live",
                "createdAt": "2026-01-01T00:00:00Z",
                "updatedAt": "2026-01-02T00:00:00Z",
            },
        }],
    )
    kinds = batch[anchor][0]["distinct_neighbor_kinds"]
    assert kinds == grounding["distinct_neighbor_kinds"] == 1


def test_sup_prefixed_id_source_grounding_and_corroborate_guard(sdk):
    from tortoise.probabilistic_supersession import resolve_transition_target

    proj = sdk._get_proj()
    # A canonical id that looks like a transition id resolves as the node itself.
    _graph_query(
        proj.g,
        "CREATE (s:Object {id:'sup__alpha-node__beta-node', name:'Sup Prefixed', "
        "objectKind:'core:goal', status:'live', supersessionCandidateId:'beta-node'})",
    )
    _graph_query(
        proj.g,
        "CREATE (b:Object {id:'beta-node', name:'Beta', objectKind:'core:goal', status:'live'})",
    )
    resolved = resolve_transition_target(proj, "sup__alpha-node__beta-node")
    assert resolved.old_id == "sup__alpha-node__beta-node"
    assert resolved.new_id == "beta-node"
    # A literal id shaped like a v2 transition also resolves to itself.
    _graph_query(
        proj.g,
        "CREATE (l:Point {id:'sup2.YQ.Yg', content:'literal', status:'live'})",
    )
    literal = resolve_transition_target(proj, "sup2.YQ.Yg")
    assert literal.old_id == "sup2.YQ.Yg"

    # A :Source document still resolves its grounding (parity with batch).
    _graph_query(
        proj.g,
        "CREATE (s:Source {id:'doc-1', url:'https://docs.example.test/doc-1', "
        "credibilityTier:'T1', sourceKind:'document'})",
    )
    _graph_query(
        proj.g,
        "MATCH (s:Source {id:'doc-1'}) "
        "CREATE (p:Point {id:'doc-claim-1', content:'claim', status:'live'}) "
        "CREATE (p)-[:references]->(s)",
    )
    source_grounding, _ = fetch_node_grounding(proj, "doc-1")
    assert source_grounding["distinct_neighbor_kinds"] >= 1

    # A :Source created first must not win a url tie against an epistemic node.
    shared_url = "https://docs.example.test/order-url"
    sdk.register_source(shared_url, "document", title="Early source")
    _graph_query(
        proj.g,
        "CREATE (e:Event {id:'ev-order-1', eventKind:'decision', status:'live', "
        "name:'Ordered decision', url:$u, supersessionLockedIn:true})",
        {"u": shared_url},
    )
    _order_grounding, order_locked = fetch_node_grounding(proj, shared_url)
    assert order_locked is True

    # A URL-only :Source (no id) must not outrank an epistemic node sharing the url.
    url_only = "https://docs.example.test/url-only-order"
    _graph_query(
        proj.g,
        "CREATE (s:Source {url:$u, sourceKind:'document', credibilityTier:'T1'}) "
        "CREATE (e:Event {id:'ev-order-2', eventKind:'decision', status:'live', "
        "name:'Ordered URL only', url:$u, supersessionLockedIn:true})",
        {"u": url_only},
    )
    _url_only_grounding, url_only_locked = fetch_node_grounding(proj, url_only)
    assert url_only_locked is True

    # A superseded predecessor's recorded successor lineage cannot be rewritten.
    a = sdk.create_entity("object", "Corrob A", objectKind="core:goal")["node"]["id"]
    b = sdk.create_entity("object", "Corrob B", objectKind="core:goal")["node"]["id"]
    c = sdk.create_entity("object", "Corrob C", objectKind="core:goal")["node"]["id"]
    approve_and_lock_in_supersession(sdk, a, new_id=b, actor_id="u1")
    with pytest.raises(ValueError, match="already terminal"):
        corroborate_supersession(sdk, a, c, verifications=1)
    assert _node_row(sdk, a)["props"].get("supersessionCandidateId") == b


def test_visible_state_does_not_treat_inbound_lock_as_outgoing_approval(sdk):
    from tortoise.probabilistic_supersession import read_visible_supersession_state

    proj = sdk._get_proj()
    a = sdk.create_entity("point", "Vis A")["node"]["id"]
    b = sdk.create_entity("point", "Vis B")["node"]["id"]
    c = sdk.create_entity("point", "Vis C")["node"]["id"]
    for idx in range(1, 4):
        _attach_source_to_node(
            sdk, b, f"https://docs.example.test/vis-{idx}", tier="T1"
        )
    should_settle, _ = evaluate_and_record_supersession(
        sdk, b, c, label="Point",
        extra_sources=[{"id": "secret-src", "sourceKind": "agentSession"}],
    )
    assert should_settle is False
    approve_and_lock_in_supersession(sdk, a, new_id=b, actor_id="u")
    b_props = _node_row(sdk, b)["props"]

    class _Vis:
        allowed_ids = frozenset({b, c})

        def allows_node(self, nid):
            return nid in self.allowed_ids

    state = read_visible_supersession_state(proj, b_props, visibility=_Vis())
    assert state is None or (state["band"] != BAND_SETTLED and not state["locked_in"])


def test_cache_keeps_direct_messages_from_points_with_measurement_display_labels(sdk):
    source = sdk.create_entity("point", "Ordinary source")["node"]["id"]
    target = sdk.create_entity("point", "Ordinary target")["node"]["id"]
    _graph_query(
        sdk._get_proj().g,
        "MATCH (a:Point {id:$a}), (b:Point {id:$b}) "
        "SET a.label = 'measuredBy' "
        "CREATE (a)-[:IMPL {msg_alpha: 2.0, msg_beta: 3.0, "
        "                   back_msg_alpha: 4.0, back_msg_beta: 5.0}]->(b)",
        {"a": source, "b": target},
    )
    ep = sdk._get_ep()
    ep._load_cache({source, target})
    assert ep._msg_cache[(source, target, "IMPL")] == (2.0, 3.0)
    assert ep._back_cache[(source, target, "IMPL")] == (4.0, 5.0)
