"""Contract and end-to-end proofs for #17545 (AD-6i, AD-5).

Covers:
  - symmetric probabilistic canonical drift evidence (confirming + contradicting)
    moving reality_confidence both ways while officialState stays untouched;
  - caller visibility scoping for drift/merge/attention surfaces;
  - the deferred ``reconcile`` (10) and ``attention`` (2) MCP toolsets with
    exact read/write/admin tier dispatch;
  - 2-step preview-confirm ``unmerge_entity`` (with never_merge guard and
    rebuild/EP replay) and ``writeback_drift``;
  - public SDK parity for every deferred tool;
  - Attention Stream daily cap, owner routing, confirm/snooze loop.
"""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tests.test_13036_capstone_v2 import seeded as _capstone_seeded
from tortoise.attention_stream import (
    register_attention_source,
    reset_attention_sources,
)
from tortoise.canonical_drift import (
    encode_official_state,
    evaluate_entity_drift,
    fetch_entity_signals,
    read_visible_drift_state,
    register_canonical_system,
    register_writeback_adapter,
    reset_canonical_systems,
    reset_writeback_adapters,
    unregister_writeback_adapter,
)
from tortoise.consistency import check_consistency
from tortoise.ep_visibility import ep_visibility_scope
from tortoise.memory_consolidation import _upsert_clarify_item, compute_voi
from tortoise.sdk import TortoiseSDK
from tortoise.sense_making import SenseMakingNotFoundError

seeded = _capstone_seeded


@pytest.fixture(autouse=True)
def _clean_registries():
    reset_canonical_systems()
    reset_writeback_adapters()
    reset_attention_sources()
    yield
    reset_canonical_systems()
    reset_writeback_adapters()
    reset_attention_sources()


def _days_ago(days: float) -> str:
    return (datetime.now(UTC) - timedelta(days=days)).isoformat()


def _canonical_entity(sdk: TortoiseSDK, name: str, ext: str) -> str:
    register_canonical_system("CRM 17545")
    return sdk.create_entity(
        "object", name, objectKind="core:Project",
        canonicalSystem="CRM 17545", externalId=ext,
        lastSyncedAt="2026-01-01T00:00:00+00:00",
        officialState=encode_official_state({
            "status": "open", "stage": "Negotiation", "amount": 50000,
        }),
    )["node"]["id"]


def _raw_props(sdk: TortoiseSDK, eid: str) -> dict:
    rows = sdk._get_proj().g.ro_query(
        "MATCH (n) WHERE n.id = $id RETURN properties(n) LIMIT 1",
        params={"id": eid},
    ).result_set
    return dict(rows[0][0] or {}) if rows else {}


def _graph_counts(sdk: TortoiseSDK) -> tuple[int, int]:
    rows = sdk._get_proj().g.ro_query(
        "MATCH (n) WITH count(n) AS nodes "
        "MATCH ()-[r]->() RETURN nodes, count(r)"
    ).result_set
    return int(rows[0][0]), int(rows[0][1])


# ── 1. Symmetric drift evidence ─────────────────────────────────────────────

def test_symmetric_drift_evidence_moves_confidence_both_ways(seeded, monkeypatch):
    monkeypatch.setenv("TORTOISE_DASHBOARD_URL", "https://dash.example.test")
    door, _s, sdk = seeded
    eid = _canonical_entity(sdk, "Northwind 17545", "DEAL-17545-1")
    official_before = _raw_props(sdk, eid)["officialState"]

    obs = _days_ago(0.5)
    _, contra = door.call("tortoise_write_tool", {
        "name": "add_drift_evidence",
        "arguments": {
            "entity_id": eid, "stance": "contradicts",
            "text": "Deal was cancelled by the customer",
            "source_url": "https://evidence.example.test/contra-1",
            "tier": "T1", "observed_at": obs,
        },
    })
    assert not contra.get("error"), contra
    conf_contra = contra["reality_confidence"]
    assert contra["status"] == "drift"
    assert contra["evidence_counts"] == {"contradicting": 1, "confirming": 0}
    assert contra["official_state"] == {
        "status": "open", "stage": "Negotiation", "amount": 50000,
    }
    assert _raw_props(sdk, eid)["officialState"] == official_before

    _, confirm = door.call("tortoise_write_tool", {
        "name": "add_drift_evidence",
        "arguments": {
            "entity_id": eid, "stance": "confirms",
            "text": "Account confirmed the deal is still open",
            "source_url": "https://evidence.example.test/confirm-1",
            "tier": "T1", "observed_at": obs,
        },
    })
    assert not confirm.get("error"), confirm
    conf_both = confirm["reality_confidence"]
    assert conf_both > conf_contra
    assert confirm["evidence_counts"] == {"contradicting": 1, "confirming": 1}
    assert confirm["status"] == "drift"
    assert _raw_props(sdk, eid)["officialState"] == official_before

    _, contra2 = door.call("tortoise_write_tool", {
        "name": "add_drift_evidence",
        "arguments": {
            "entity_id": eid, "stance": "contradicts",
            "text": "The customer churned and will not renew",
            "source_url": "https://evidence.example.test/contra-2",
            "tier": "T2", "observed_at": obs,
        },
    })
    assert contra2["reality_confidence"] < conf_both
    assert contra2["evidence_counts"] == {"contradicting": 2, "confirming": 1}
    assert _raw_props(sdk, eid)["officialState"] == official_before

    _, queue = door.call("tortoise_read_tool", {
        "name": "list_drift", "arguments": {"limit": 50},
    })
    row = next(it for it in queue["items"] if it["entity_id"] == eid)
    assert row["evidence_counts"] == {"contradicting": 2, "confirming": 1}
    assert row["reality_confidence"] == contra2["reality_confidence"]
    assert len(row["confirming_signals"]) == 1
    assert len(row["contradicting_signals"]) == 2

    # Clean entity + confirming-only signal stays clean and max-confidence.
    clean = _canonical_entity(sdk, "Contoso Clean 17545", "DEAL-17545-2")
    _, conf_only = door.call("tortoise_write_tool", {
        "name": "add_drift_evidence",
        "arguments": {
            "entity_id": clean, "stance": "confirms",
            "text": "Account confirmed the deal is still open",
            "source_url": "https://evidence.example.test/clean-confirm",
            "tier": "T1", "observed_at": obs,
        },
    })
    assert conf_only["status"] == "clean"
    assert conf_only["reality_confidence"] == 1.0
    assert conf_only["evidence_counts"] == {"contradicting": 0, "confirming": 1}
    assert _raw_props(sdk, clean)["officialState"] == official_before


def test_drift_visibility_scoping_hidden_evidence_never_moves_confidence(seeded):
    _door, _s, sdk = seeded
    eid = _canonical_entity(sdk, "Visibility 17545", "DEAL-17545-VIS")
    obs = _days_ago(0.5)
    visible = sdk.add_drift_evidence(
        eid, stance="contradicts", text="Deal cancelled",
        source_url="https://evidence.example.test/vis-contra", tier="T1",
        observed_at=obs,
    )
    hidden = sdk.add_drift_evidence(
        eid, stance="confirms", text="Deal still open",
        source_url="https://evidence.example.test/hidden-confirm", tier="T1",
        observed_at=obs,
    )
    full_conf = hidden["reality_confidence"]
    assert hidden["evidence_counts"] == {"contradicting": 1, "confirming": 1}

    # Hidden entity is itself in the drift queue before scoping, so its absence
    # under the restricted scope is a discriminating entity-filter assertion.
    hidden_eid = _canonical_entity(sdk, "Hidden 17545", "DEAL-17545-HIDDEN")
    hidden_entity_drift = sdk.add_drift_evidence(
        hidden_eid, stance="contradicts", text="Hidden entity cancelled",
        source_url="https://evidence.example.test/hidden-entity-contra", tier="T1",
        observed_at=obs,
    )
    assert hidden_entity_drift["has_drift"] is True

    visible_ids = frozenset({eid, visible["signal_id"]})
    with ep_visibility_scope(visible_ids):
        # Each visibility layer independently drops hidden signals: fetch and
        # evaluate must both refuse hidden evidence (a single mutant is killed).
        fetched = fetch_entity_signals(sdk._get_proj(), eid)
        assert hidden["signal_id"] not in {s["id"] for s in fetched}
        evaluated = evaluate_entity_drift(
            eid,
            {**_raw_props(sdk, eid), "id": eid},
            [{
                "id": hidden["signal_id"],
                "labels": ["Point"],
                "text": "Deal still open",
                "credibility_tier": "T1",
                "observed_at": obs,
                "props": {
                    "driftEvidenceStance": "confirms",
                    "confirmsOfficialState": True,
                    "observedAt": obs,
                },
            }],
            vis_set=visible_ids,
            now=datetime.now(UTC),
        )
        assert evaluated is not None
        assert [s["id"] for s in evaluated["confirming_signals"]] == []
        scoped = sdk.list_drift(limit=50)
        row = next(it for it in scoped["items"] if it["entity_id"] == eid)
        assert row["reality_confidence"] < full_conf
        assert [s["id"] for s in row["confirming_signals"]] == []
        assert {s["id"] for s in row["contradicting_signals"]} == {
            visible["signal_id"]
        }
        blob = json.dumps(scoped)
        assert hidden["signal_id"] not in blob
        assert hidden_entity_drift["signal_id"] not in blob
        # Hidden entity is absent and write paths fail closed.
        assert all(it["entity_id"] != hidden_eid for it in scoped["items"])
        assert all(it["entity_id"] != hidden_eid for it in sdk.list_drift(limit=50)["items"])
        with pytest.raises(SenseMakingNotFoundError):
            sdk.add_drift_evidence(
                hidden_eid, stance="contradicts", text="should fail", tier="T1",
                observed_at=obs,
            )

    # A scoped write reports the new attachment (and only it) in the refresh.
    with ep_visibility_scope(frozenset({eid})):
        scoped_write = sdk.add_drift_evidence(
            eid, stance="contradicts", text="Scoped contradiction",
            source_url="https://evidence.example.test/scoped-write",
            tier="T1", observed_at=obs,
        )
        assert scoped_write["has_drift"] is True
        assert scoped_write["status"] == "drift"
        assert scoped_write["evidence_counts"] == {
            "contradicting": 1, "confirming": 0,
        }
        assert scoped_write["reality_confidence"] < 1.0


# ── 2. Tier gating and deferred tool catalog ────────────────────────────────

EXPECTED_DEFERRED = {
    "list_merge_candidates": ("reconcile", "read"),
    "list_link_suggestions": ("reconcile", "read"),
    "list_drift": ("reconcile", "read"),
    "review_reconciliation": ("reconcile", "read"),
    "add_drift_evidence": ("reconcile", "write"),
    "corroborate_supersession": ("reconcile", "write"),
    "triage_drift": ("reconcile", "write"),
    "merge_entities": ("reconcile", "admin"),
    "unmerge_entity": ("reconcile", "admin"),
    "writeback_drift": ("reconcile", "admin"),
    "list_attention_items": ("attention", "read"),
    "confirm_or_snooze_attention": ("attention", "write"),
}


def test_deferred_reconcile_and_attention_catalog_and_tiers(seeded):
    from tortoise import mcp_v2

    by_name = {t.name: (t.toolset, t.risk) for t in mcp_v2._DEFERRED}
    for name, expected in EXPECTED_DEFERRED.items():
        assert by_name.get(name) == expected, name
    assert "reconcile" in mcp_v2.TOOLSETS and "attention" in mcp_v2.TOOLSETS

    door, _s, sdk = seeded
    status, disc = door.call("tortoise_discover_tools", {"domain": "reconcile"})
    assert status == 200 and disc["count"] == 10
    status, disc_att = door.call("tortoise_discover_tools", {"domain": "attention"})
    assert status == 200 and disc_att["count"] == 2
    status, all_disc = door.call("tortoise_discover_tools", {})
    assert status == 200 and all_disc["count"] == 38

    # read/write/admin exact separation through the three dispatchers
    for name, (_toolset, risk) in EXPECTED_DEFERRED.items():
        wrong_arms = []
        if risk != "read":
            wrong_arms.append(("tortoise_read_tool", "read"))
        if risk != "write":
            wrong_arms.append(("tortoise_write_tool", "write"))
        if risk != "admin":
            wrong_arms.append(("tortoise_admin_tool", "admin"))
        for arm, _tier in wrong_arms:
            _, res = door.call(arm, {"name": name, "arguments": {}})
            assert res.get("code") == "tier_mismatch", (name, arm, res)

    # Public SDK parity: every tool has a callable public method.
    from tools.sdk_surface_declaration import load_declaration

    declared = set(load_declaration()["__all__"])
    for name in EXPECTED_DEFERRED:
        assert name in declared, name
        assert callable(getattr(sdk, name, None)), name


# ── 3. Read surfaces (read-only contract #438) ──────────────────────────────

def test_list_merge_link_suggestions_and_review_reconciliation(seeded, monkeypatch):
    monkeypatch.setenv("TORTOISE_DASHBOARD_URL", "https://dash.example.test")
    door, _s, sdk = seeded
    # Content dedup candidate (review queue state on a draft Point).
    draft = sdk._create_point("statement", "A pending duplicate claim", dedup=False)
    sdk._get_proj().g.query(
        "MATCH (n:Point {id:$id}) SET n.dedup_candidate = true, "
        "n.dedup_target_id = $target, n.dedup_method = 'embedding', "
        "n.dedup_similarity = 0.91, n.status = 'draft'",
        params={"id": draft["id"], "target": draft["id"]},
    )
    before_merge_read = _graph_counts(sdk)
    _, merges = door.call("tortoise_read_tool", {
        "name": "list_merge_candidates",
        "arguments": {"candidate_type": "content", "limit": 10},
    })
    assert merges["read_only"] is True
    assert any(row.get("id") == draft["id"] for row in merges["items"])
    assert _graph_counts(sdk) == before_merge_read

    before_link_read = _graph_counts(sdk)
    _, links = door.call("tortoise_read_tool", {
        "name": "list_link_suggestions",
        "arguments": {"kind": "all", "mode": "both", "limit": 10},
    })
    assert links["read_only"] is True
    assert "connections" in links and "cross_lens" in links
    assert set(links["cross_lens"].keys()) >= {"candidates", "count"}
    assert _graph_counts(sdk) == before_link_read

    eid = _canonical_entity(sdk, "Review 17545", "DEAL-17545-REV")
    sdk.add_drift_evidence(
        eid, stance="contradicts", text="Deal was cancelled",
        source_url="https://evidence.example.test/rev-contra", tier="T1",
        observed_at=_days_ago(0.5),
    )
    before_review = _graph_counts(sdk)
    _, review = door.call("tortoise_read_tool", {
        "name": "review_reconciliation", "arguments": {"limit": 10},
    })
    assert review["read_only"] is True
    assert "Reconciliation review" in review["summary"]
    assert review["counts"]["drift"] >= 1
    assert review["workspace_url"] and "#/map/data-model" in review["workspace_url"]
    assert "drawer=clarify" in review["workspace_url"]
    # #438: none of the read arms writes.
    assert _graph_counts(sdk) == before_review


def test_list_merge_candidates_keeps_visible_external_id_pair_under_scope(seeded):
    _door, _s, sdk = seeded
    shared = [{"provider": "github", "id": "repo-17545"}]
    a = sdk.create_entity(
        "object", "External Match Alpha 17545", objectKind="core:Project",
        props={"externalIds": shared},
    )["node"]["id"]
    b = sdk.create_entity(
        "object", "External Match Beta 17545", objectKind="core:Project",
        props={"externalIds": shared},
    )["node"]["id"]
    raw = sdk.list_merge_candidates(candidate_type="entity", limit=50)
    pair = {a, b}
    assert any(
        pair <= {row.get("candidate_id"), row.get("existing_id")}
        for row in raw["items"]
    )
    with ep_visibility_scope(frozenset(pair)):
        scoped = sdk.list_merge_candidates(candidate_type="entity", limit=50)
    assert any(
        pair <= {row.get("candidate_id"), row.get("existing_id")}
        for row in scoped["items"]
    )


def test_list_link_suggestions_prune_redacts_hidden_operator(seeded):
    _door, _s, sdk = seeded
    archived = sdk._create_point(
        "statement", "Archived endpoint 17545", status="archived", dedup=False,
    )["id"]
    live = sdk._create_point(
        "statement", "Live endpoint 17545", status="live", dedup=False,
    )["id"]
    operator_id = sdk._create_operator("IMPL", archived, [live])["id"]

    raw = sdk.list_link_suggestions(
        kind="connections", mode="prune", limit=50
    )
    assert operator_id in json.dumps(raw)

    with ep_visibility_scope(frozenset({archived, live})):
        scoped = sdk.list_link_suggestions(
            kind="connections", mode="prune", limit=50
        )
    assert operator_id not in json.dumps(scoped)
    scoped_rows = scoped["connections"].get("prune") or []
    assert scoped_rows and all("via" not in row["detail"] for row in scoped_rows)


# ── 4. Write surfaces ───────────────────────────────────────────────────────

def test_triage_drift_snooze_dismiss_restore(seeded):
    door, _s, sdk = seeded
    eid = _canonical_entity(sdk, "Triage 17545", "DEAL-17545-TRIAGE")
    sdk.add_drift_evidence(
        eid, stance="contradicts", text="Deal was cancelled",
        source_url="https://evidence.example.test/triage-contra", tier="T1",
        observed_at=_days_ago(0.5),
    )
    _, queue = door.call("tortoise_read_tool", {"name": "list_drift", "arguments": {}})
    assert any(it["entity_id"] == eid for it in queue["items"])

    _, snoozed = door.call("tortoise_write_tool", {
        "name": "triage_drift",
        "arguments": {"entity_id": eid, "action": "snooze", "reason": "waiting"},
    })
    assert snoozed["status"] == "snoozed"
    _, queue = door.call("tortoise_read_tool", {"name": "list_drift", "arguments": {}})
    assert all(it["entity_id"] != eid for it in queue["items"])

    _, restored = door.call("tortoise_write_tool", {
        "name": "triage_drift",
        "arguments": {"entity_id": eid, "action": "restore"},
    })
    assert restored["status"] == "drift"
    _, queue = door.call("tortoise_read_tool", {"name": "list_drift", "arguments": {}})
    assert any(it["entity_id"] == eid for it in queue["items"])

    _, dismissed = door.call("tortoise_write_tool", {
        "name": "triage_drift",
        "arguments": {"entity_id": eid, "action": "dismiss", "reason": "known"},
    })
    assert dismissed["status"] == "dismissed"
    _, restored2 = door.call("tortoise_write_tool", {
        "name": "triage_drift",
        "arguments": {"entity_id": eid, "action": "restore"},
    })
    assert restored2["status"] == "drift"


def test_corroborate_supersession_tool_advances_band(seeded):
    door, _s, sdk = seeded
    old = sdk.create_entity(
        "object", "Pricing Engine 17545 v1",
        objectKind="product-strategy:product", status="live",
    )["node"]["id"]
    goal = sdk.create_entity(
        "object", "Goal for Pricing 17545", objectKind="core:goal", status="live",
    )["node"]["id"]
    sdk.link_entities("addresses", old, goal, direction="->")
    source_ids = []
    for idx, tier in enumerate(("T1", "T1", "T2"), start=1):
        src = sdk.register_source(
            f"https://docs.example.test/pricing-17545/{idx}",
            "document", title=f"Pricing spec {idx}", credibilityTier=tier,
        )
        sid = src.get("id") or src.get("url")
        source_ids.append(sid)
        sdk._get_proj().g.query(
            "MATCH (o:Object {id:$oid}) MATCH (s:Source) "
            "WHERE s.id=$sid OR s.url=$sid MERGE (o)-[:references]->(s)",
            params={"oid": old, "sid": sid},
        )
    new = sdk.create_entity(
        "object", "Pricing Engine 17545 v2",
        objectKind="product-strategy:product", status="live",
    )["node"]["id"]
    first = sdk.supersede_knowledge(old, new)
    assert first["superseded"] is False
    band_before = first["band"]

    _, res = door.call("tortoise_write_tool", {
        "name": "corroborate_supersession",
        "arguments": {
            "old_id": old, "new_id": new,
            "sources": [source_ids[0]], "verifications": 1,
        },
    })
    assert not res.get("error"), res
    assert res["corroboration_count"] >= 1
    assert res["verifications"] >= 1
    assert res["transition_id"]
    assert res["band"] != band_before or res["confidence"] > first["confidence"]


def test_corroborate_supersession_and_merge_enforce_visibility_scope(seeded):
    _door, _s, sdk = seeded
    old = sdk.create_entity(
        "object", "Scope Target 17545 v1",
        objectKind="product-strategy:product", status="live",
    )["node"]["id"]
    goal = sdk.create_entity(
        "object", "Goal for Scope Target 17545", objectKind="core:goal",
        status="live",
    )["node"]["id"]
    sdk.link_entities("addresses", old, goal, direction="->")
    visible_sids = []
    for idx, tier in enumerate(("T1", "T1", "T2"), start=1):
        src = sdk.register_source(
            f"https://docs.example.test/scope-target-17545/{idx}",
            "document", title=f"Scope spec {idx}", credibilityTier=tier,
        )
        sid = src.get("id") or src.get("url")
        visible_sids.append(sid)
        sdk._get_proj().g.query(
            "MATCH (o:Object {id:$oid}) MATCH (s:Source) "
            "WHERE s.id=$sid OR s.url=$sid MERGE (o)-[:references]->(s)",
            params={"oid": old, "sid": sid},
        )
    new = sdk.create_entity(
        "object", "Scope Target 17545 v2",
        objectKind="product-strategy:product", status="live",
    )["node"]["id"]
    first = sdk.supersede_knowledge(old, new)
    assert first["superseded"] is False
    hidden_src = sdk.register_source(
        "https://hidden.example.test/scope-17545", "document",
        title="Hidden corroboration", credibilityTier="T4",
    )
    hidden_sid = hidden_src.get("id") or hidden_src.get("url")
    sdk._get_proj().g.query(
        "MATCH (o:Object {id:$oid}) MATCH (s:Source) "
        "WHERE s.id=$sid OR s.url=$sid MERGE (o)-[:references]->(s)",
        params={"oid": new, "sid": hidden_sid},
    )
    before_old = _raw_props(sdk, old)
    before_new = _raw_props(sdk, new)

    with ep_visibility_scope(frozenset({old})), pytest.raises(ValueError):
        sdk.corroborate_supersession(old, new)
    assert _raw_props(sdk, old) == before_old

    # Hidden target is rejected without mutating either endpoint.
    with ep_visibility_scope(frozenset({old})), pytest.raises(ValueError):
        sdk.corroborate_supersession(old, new, verifications=1)
    assert _raw_props(sdk, new) == before_new

    # A hidden attached source must not enter the stored supersession evidence.
    from tortoise import probabilistic_supersession as ps

    scope = frozenset({old, new, *visible_sids})
    with ep_visibility_scope(scope):
        res = sdk.corroborate_supersession(old, new)
        inner = ps.corroborate_supersession(
            sdk, old, new, sources=[hidden_sid]
        )
    # Hidden challenge sources attached to new_id are preserved in the stored
    # evidence view (so a scoped write never deletes unseen evidence) but never
    # appear in the caller's response or visible counts.
    stored = str(_raw_props(sdk, old).get("supersessionSources") or "")
    assert hidden_sid in stored
    assert hidden_sid not in json.dumps(res)
    assert hidden_sid not in json.dumps(inner)
    assert res["superseded"] is False
    assert res["corroboration_count"] == 0
    assert res["band"] == first["band"]
    assert inner["superseded"] is False
    assert inner["corroboration_count"] == 0

    # A later scoped write must preserve prior hidden-source evidence instead
    # of erasing it from the stored record.
    full = sdk.corroborate_supersession(
        old, new, sources=[hidden_sid], verifications=0
    )
    assert full["superseded"] is False
    stored_full = str(_raw_props(sdk, old).get("supersessionSources") or "")
    assert hidden_sid in stored_full
    with ep_visibility_scope(scope):
        scoped_again = sdk.corroborate_supersession(old, new)
    assert scoped_again["corroboration_count"] == 0
    stored_after = str(_raw_props(sdk, old).get("supersessionSources") or "")
    assert hidden_sid in stored_after

    # A scoped no-op write preserves the full-evidence aggregate fields while
    # returning only visibility-safe response values (no hidden verification
    # count or hidden source id).
    full2 = sdk.corroborate_supersession(
        old, new, sources=[hidden_sid], verifications=1
    )
    assert full2["superseded"] is False
    stored_fields = (
        "supersessionBand", "supersessionLLR", "supersessionConfidence",
        "supersessionRatio", "supersessionVerifications",
    )
    before_full = {
        k: _raw_props(sdk, old).get(k) for k in stored_fields
    }
    assert int(before_full["supersessionVerifications"] or 0) >= 1
    with ep_visibility_scope(scope):
        scoped_noop = sdk.corroborate_supersession(old, new)
    assert scoped_noop["superseded"] is False
    assert scoped_noop["verifications"] == 0
    assert scoped_noop["band"] == before_full["supersessionBand"]
    assert hidden_sid not in json.dumps(scoped_noop)
    assert {
        k: _raw_props(sdk, old).get(k) for k in stored_fields
    } == before_full
    assert hidden_sid in str(
        _raw_props(sdk, old).get("supersessionSources") or ""
    )

    # Hiding the target's grounding sources must not turn the visible
    # low-grounding check into an immediate-settle action (P1 fail-open).
    old_status_before = _raw_props(sdk, old).get("status")
    with ep_visibility_scope(frozenset({old, new})):
        narrow = sdk.corroborate_supersession(old, new)
    assert narrow["superseded"] is False
    assert narrow["band"] != "settled"
    assert _raw_props(sdk, old).get("status") == old_status_before

    survivor = sdk.create_entity(
        "object", "Visible Survivor 17545", objectKind="core:Project",
    )["node"]["id"]
    candidate = sdk.create_entity(
        "object", "Hidden Candidate 17545", objectKind="core:Project",
    )["node"]["id"]
    with ep_visibility_scope(frozenset({survivor})), pytest.raises(ValueError):
        sdk.merge_entities(candidate, action="merge", target_id=survivor)
    assert _raw_props(sdk, candidate).get("resolved_from") is None


def test_scoped_supersede_low_grounding_reports_authoritative_settled_band(seeded):
    _door, _s, sdk = seeded
    old = sdk.create_entity(
        "object", "Low Grounding 17545 v1",
        objectKind="product-strategy:product", status="live",
    )["node"]["id"]
    new = sdk.create_entity(
        "object", "Low Grounding 17545 v2",
        objectKind="product-strategy:product", status="live",
    )["node"]["id"]
    with ep_visibility_scope(frozenset({old, new})):
        res = sdk.supersede_knowledge(old, new)
    assert res["superseded"] is True
    assert res["band"] == "settled"
    raw_old = _raw_props(sdk, old)
    assert raw_old.get("status") == "superseded"
    assert raw_old.get("supersessionBand") == "settled"


def test_partial_identity_source_and_scoped_read_verification_redaction(seeded):
    _door, _s, sdk = seeded
    # ── URL-visible / id-hidden source still corroborates, id never leaks ──
    old = sdk.create_entity(
        "object", "Partial Source 17545 v1",
        objectKind="product-strategy:product", status="live",
    )["node"]["id"]
    goal = sdk.create_entity(
        "object", "Goal for Partial Source 17545", objectKind="core:goal",
        status="live",
    )["node"]["id"]
    sdk.link_entities("addresses", old, goal, direction="->")
    for idx, tier in enumerate(("T1", "T1", "T2"), start=1):
        src = sdk.register_source(
            f"https://docs.example.test/partial-source-17545/{idx}",
            "document", title=f"Partial spec {idx}", credibilityTier=tier,
        )
        sid = src.get("id") or src.get("url")
        sdk._get_proj().g.query(
            "MATCH (o:Object {id:$oid}) MATCH (s:Source) "
            "WHERE s.id=$sid OR s.url=$sid MERGE (o)-[:references]->(s)",
            params={"oid": old, "sid": sid},
        )
    new = sdk.create_entity(
        "object", "Partial Source 17545 v2",
        objectKind="product-strategy:product", status="live",
    )["node"]["id"]
    first = sdk.supersede_knowledge(old, new)
    assert first["superseded"] is False
    url_only_url = "https://vis-url.example/17545"
    url_only = sdk.register_source(
        url_only_url, "document", title="URL visible source",
        credibilityTier="T1",
    )
    url_only_id = url_only.get("id") or url_only.get("url")
    sdk._get_proj().g.query(
        "MATCH (o:Object {id:$oid}) MATCH (s:Source) "
        "WHERE s.url=$url MERGE (o)-[:references]->(s)",
        params={"oid": new, "url": url_only_url},
    )
    with ep_visibility_scope(frozenset({old, new, url_only_url})):
        purl = sdk.corroborate_supersession(
            old, new, sources=[url_only_url], verifications=0
        )
    assert purl["corroboration_count"] == 1
    assert url_only_id not in json.dumps(purl)
    stored_sources = json.loads(
        str(_raw_props(sdk, old).get("supersessionSources") or "[]")
    )
    assert len(stored_sources) == 1
    assert _raw_props(sdk, old).get("supersessionLLR") == purl["llr"]
    assert any(
        value == url_only_url for value in stored_sources[0].values()
    )
    from tortoise.probabilistic_supersession import (
        read_visible_supersession_state,
        strip_hidden_supersession_props,
    )
    raw_after_partial = _raw_props(sdk, old)
    with ep_visibility_scope(frozenset({old, new, url_only_url})):
        same_scope_state = read_visible_supersession_state(
            sdk._get_proj(), raw_after_partial, visibility=None
        )
        stripped_partial = strip_hidden_supersession_props(
            dict(raw_after_partial)
        )
    assert same_scope_state is not None
    assert same_scope_state["corroboration_count"] == 1
    assert url_only_id not in json.dumps(stripped_partial)
    assert any(
        value == url_only_url
        for item in json.loads(stripped_partial["supersessionSources"])
        for value in item.values()
    )

    # add_drift_evidence reuses a URL-visible / id-hidden Source without
    # rejecting it or leaking the hidden id.
    canonical_eid = _canonical_entity(
        sdk, "Partial Canonical 17545", "DEAL-PARTIAL-17545"
    )
    obs = _days_ago(0.5)
    with ep_visibility_scope(frozenset({canonical_eid, url_only_url})):
        evidence = sdk.add_drift_evidence(
            canonical_eid, stance="contradicts", text="Deal was cancelled",
            source_url=url_only_url, tier="T1", observed_at=obs,
        )
    assert url_only_id not in json.dumps(evidence)
    assert evidence["source_id"] != url_only_id
    assert evidence["evidence_counts"]["contradicting"] == 1

    # Provenance tier inheritance works with URL-only Source visibility.
    prov_eid = _canonical_entity(
        sdk, "Partial Provenance 17545", "DEAL-PARTIAL-PROV"
    )
    prov_pid = sdk.create_entity(
        "point", "Deal cancelled with inherited provenance tier",
        pointKind="statement", status="live", dedup=False,
        observedAt=obs, driftEvidenceStance="contradicts",
        contradictsOfficialState=True, confirmsOfficialState=False,
    )["node"]["id"]
    sdk.link_entities("aboutObject", prov_pid, prov_eid)
    sdk.link_entities("references", prov_pid, url_only_id)
    with ep_visibility_scope(frozenset({prov_eid, prov_pid, url_only_url})):
        prov_state = read_visible_drift_state(
            sdk._get_proj(),
            {**_raw_props(sdk, prov_eid), "id": prov_eid},
            labels=["Object"],
        )
    assert prov_state is not None
    assert prov_state["evidence_counts"]["contradicting"] == 1
    assert prov_state["contradicting_signals"][0]["credibility_tier"] == "T1"

    # ── Scoped read hides hidden-source verification counts ──
    old2 = sdk.create_entity(
        "object", "Redacted Read 17545 v1",
        objectKind="product-strategy:product", status="live",
    )["node"]["id"]
    goal2 = sdk.create_entity(
        "object", "Goal for Redacted Read 17545", objectKind="core:goal",
        status="live",
    )["node"]["id"]
    sdk.link_entities("addresses", old2, goal2, direction="->")
    for idx, tier in enumerate(("T1", "T1", "T2"), start=1):
        src = sdk.register_source(
            f"https://docs.example.test/redacted-read-17545/{idx}",
            "document", title=f"Redacted spec {idx}", credibilityTier=tier,
        )
        sid = src.get("id") or src.get("url")
        sdk._get_proj().g.query(
            "MATCH (o:Object {id:$oid}) MATCH (s:Source) "
            "WHERE s.id=$sid OR s.url=$sid MERGE (o)-[:references]->(s)",
            params={"oid": old2, "sid": sid},
        )
    new2 = sdk.create_entity(
        "object", "Redacted Read 17545 v2",
        objectKind="product-strategy:product", status="live",
    )["node"]["id"]
    first2 = sdk.supersede_knowledge(old2, new2)
    assert first2["superseded"] is False
    hidden_src = sdk.register_source(
        "https://hidden.example.test/redacted-read-17545", "document",
        title="Hidden challenge", credibilityTier="T4",
    )
    hidden_sid = hidden_src.get("id") or hidden_src.get("url")
    sdk._get_proj().g.query(
        "MATCH (o:Object {id:$oid}) MATCH (s:Source) "
        "WHERE s.id=$sid OR s.url=$sid MERGE (o)-[:references]->(s)",
        params={"oid": new2, "sid": hidden_sid},
    )
    vis_src = sdk.register_source(
        "https://visible.example.test/redacted-read-17545", "document",
        title="Visible challenge", credibilityTier="T4",
    )
    vis_sid = vis_src.get("id") or vis_src.get("url")
    full = sdk.corroborate_supersession(
        old2, new2, sources=[vis_sid], verifications=1
    )
    assert full["superseded"] is False
    from tortoise.probabilistic_supersession import (
        read_visible_supersession_state,
    )
    raw_old2 = _raw_props(sdk, old2)
    with ep_visibility_scope(frozenset({old2, new2, vis_sid})):
        state = read_visible_supersession_state(
            sdk._get_proj(), raw_old2,
            visibility=None,
        )
    assert state is not None
    assert state["verifications"] == 0
    assert state["corroboration_count"] == 1
    assert state["llr"] < full["llr"]
    assert hidden_sid not in json.dumps(state)

    # Verification-only corroboration (no stored source identity) also fails
    # closed under a scope rather than disclosing its hidden verification count.
    old3 = sdk.create_entity(
        "object", "Verification Only 17545 v1",
        objectKind="product-strategy:product", status="live",
    )["node"]["id"]
    goal3 = sdk.create_entity(
        "object", "Goal for Verification Only 17545", objectKind="core:goal",
        status="live",
    )["node"]["id"]
    sdk.link_entities("addresses", old3, goal3, direction="->")
    for idx, tier in enumerate(("T1", "T1", "T2"), start=1):
        src = sdk.register_source(
            f"https://docs.example.test/verification-only-17545/{idx}",
            "document", title=f"Verification spec {idx}", credibilityTier=tier,
        )
        sid = src.get("id") or src.get("url")
        sdk._get_proj().g.query(
            "MATCH (o:Object {id:$oid}) MATCH (s:Source) "
            "WHERE s.id=$sid OR s.url=$sid MERGE (o)-[:references]->(s)",
            params={"oid": old3, "sid": sid},
        )
    new3 = sdk.create_entity(
        "object", "Verification Only 17545 v2",
        objectKind="product-strategy:product", status="live",
    )["node"]["id"]
    first3 = sdk.supersede_knowledge(old3, new3)
    assert first3["superseded"] is False
    verif_only = sdk.corroborate_supersession(old3, new3, verifications=1)
    assert verif_only["superseded"] is False
    raw3 = _raw_props(sdk, old3)
    assert json.loads(str(raw3.get("supersessionSources") or "[]")) == []
    assert int(raw3.get("supersessionVerifications") or 0) == 1
    with ep_visibility_scope(frozenset({old3, new3})):
        state3 = read_visible_supersession_state(
            sdk._get_proj(), raw3, visibility=None
        )
        stripped3 = strip_hidden_supersession_props(dict(raw3))
    assert state3 is None
    assert "supersessionBand" not in stripped3
    assert "supersessionVerifications" not in stripped3


def test_cross_lens_pool_keeps_url_less_source_unfiltered(seeded):
    _door, _s, sdk = seeded
    pid = sdk._create_point(
        "statement", "URL-less source lens point 17545", dedup=False,
    )["id"]
    sdk._get_proj().g.query(
        "MATCH (p:Point {id:$pid}) SET p.embedding = [1.0, 0.0, 0.0, 0.0] "
        "CREATE (s:Source {id:'src_no_url_17545', sourceKind:'document', "
        "title:'No URL Source'}) "
        "CREATE (p)-[:extractedFrom]->(s)",
        params={"pid": pid},
    )
    pool = sdk._cross_lens_pool()
    assert pool[pid]["source_id"] == "src_no_url_17545"
    assert pool[pid]["source"] == "src_no_url_17545"
    assert pool[pid]["sourceKind"] == "document"


def test_review_reconciliation_explicit_visibility_policy_filters_merges(
    seeded, monkeypatch,
):
    _door, _s, sdk = seeded
    from tortoise.reconciliation_surface import review_reconciliation

    class _Policy:
        allowed_ids = frozenset({"visible-row-17545"})

        def allows_node(self, node_id):
            return node_id in self.allowed_ids

    def fake_review(kind="connections", **kwargs):
        if kind == "dedup":
            return [{
                "id": "visible-row-17545",
                "existing_id": "hidden-row-17545",
                "name": "secret hidden row",
            }]
        return {"add": [], "prune": []}

    monkeypatch.setattr(sdk, "_review_link_candidates", fake_review)
    res = review_reconciliation(
        sdk, limit=10, visibility=_Policy()
    )
    assert res["merge_candidates"]["entity"]["items"] == []
    assert "hidden-row-17545" not in res["summary"]
    assert "secret hidden row" not in res["summary"]

    # Explicit visible_ids also filter the drift arm.
    hidden_drift_eid = _canonical_entity(
        sdk, "Hidden Drift Review 17545", "DEAL-HIDDEN-REVIEW"
    )
    sdk.add_drift_evidence(
        hidden_drift_eid, stance="contradicts", text="Hidden drift evidence",
        source_url="https://evidence.example.test/hidden-review",
        tier="T1", observed_at=_days_ago(0.5),
    )
    res_empty = review_reconciliation(
        sdk, limit=10, visible_ids=frozenset()
    )
    assert res_empty["drift"]["total"] == 0
    assert res_empty["counts"]["drift"] == 0
    assert hidden_drift_eid not in res_empty["summary"]
    assert "Hidden Drift Review 17545" not in res_empty["summary"]

    # tied_with hidden survivor ids drop the visible row fail-closed.
    from tortoise.reconciliation_surface import _visible_rows

    tied_rows = [{
        "candidate_id": "vis-c", "existing_id": "vis-s",
        "target_id": "vis-s", "tied_with": ["hidden-t"],
        "name": "Visible candidate", "existing_name": "Visible survivor",
    }]
    assert _visible_rows(
        tied_rows, visible_ids=["vis-c", "vis-s"]
    ) == []


def test_list_link_suggestions_threshold_validated_and_forwarded(seeded, monkeypatch):
    _door, _s, sdk = seeded
    with pytest.raises(ValueError):
        sdk.list_link_suggestions(kind="connections", threshold=2.0)
    with pytest.raises(ValueError):
        sdk._review_link_candidates(kind="connections", threshold=-0.1)
    seen: dict = {}

    def fake_review(kind="connections", **kwargs):
        seen["kind"] = kind
        seen.update(kwargs)
        return {"add": [], "prune": []}

    monkeypatch.setattr(sdk, "_review_link_candidates", fake_review)
    sdk.list_link_suggestions(
        kind="connections", mode="both", limit=5, threshold=0.93
    )
    assert seen["threshold"] == 0.93
    assert seen["limit"] == 5

    seen_conn: dict = {}

    def fake_conn(**kwargs):
        seen_conn.update(kwargs)
        return {"add": [], "prune": []}

    monkeypatch.undo()
    monkeypatch.setattr(sdk, "_review_connections", fake_conn)
    sdk._review_link_candidates(
        kind="connections", mode="add", limit=3, threshold=0.88
    )
    assert seen_conn["similarity_threshold"] == 0.88
    assert seen_conn["add_limit"] == 3


def test_review_reconciliation_propagates_scrubbed_scan_failure(seeded, monkeypatch):
    door, _s, sdk = seeded

    def boom(*_args, **_kwargs):
        raise RuntimeError("connection failed at bolt://secret-host:9999")

    monkeypatch.setattr(
        type(sdk), "_review_link_candidates", boom
    )
    with pytest.raises(RuntimeError):
        sdk.review_reconciliation(limit=5)
    _, err = door.call("tortoise_read_tool", {
        "name": "review_reconciliation", "arguments": {"limit": 5},
    })
    assert err.get("error") or err.get("code")
    assert "secret-host" not in json.dumps(err)


def test_reconcile_visible_rows_drops_hidden_flat_and_detail_ids(seeded, monkeypatch):
    _door, _s, sdk = seeded
    hidden_id = "hidden-row-id-17545"

    def fake_review(kind="connections", **kwargs):
        if kind == "dedup":
            return [{
                "id": "visible-row-17545",
                "existing_id": hidden_id,
                "name": "leaked row",
            }]
        return {
            "add": [{
                "from": "visible-from-17545",
                "to": "visible-to-17545",
                "detail": {"via": hidden_id},
            }],
            "prune": [],
        }

    monkeypatch.setattr(sdk, "_review_link_candidates", fake_review)
    scope = frozenset({
        "visible-row-17545", "visible-from-17545", "visible-to-17545",
    })
    with ep_visibility_scope(scope):
        merges = sdk.list_merge_candidates(candidate_type="content", limit=10)
        links = sdk.list_link_suggestions(
            kind="connections", mode="both", limit=10
        )
    assert merges["items"] == []
    assert links["connections"]["add"] == []


def test_attention_provider_visibility_actions_and_error_reporting(seeded):
    _door, _s, sdk = seeded
    e1 = sdk.create_entity(
        "object", "Provider Visible 17545", objectKind="core:Project",
    )["node"]["id"]
    e2 = sdk.create_entity(
        "object", "Provider Hidden 17545", objectKind="core:Project",
    )["node"]["id"]
    from tortoise.attention_stream import (
        register_attention_source,
        reset_attention_sources,
    )

    def _lister(_sdk, **_kwargs):
        return [
            {
                "id": "provider_visible_17545",
                "entity_ids": [e1],
                "workspace_url": (
                    "https://dash.example.test/#/map/data-model/"
                    f"{e1}?graph=g_abcd1234ef567890&product=beta-sdk"
                ),
                "voi_score": 0.9,
                "confidence": 0.8,
                "impact": 0.9,
                "secret_field": "must not surface",
                "metadata": {"safe": "ok"},
                "details": {"note": "ok"},
                "evidence": {"kind": "ok"},
                "summary": "See https://docs.example.test/postmortem/42",
            },
            {
                "id": "provider_hidden_17545",
                "entity_ids": [e2],
                "voi_score": 0.99,
                "confidence": 0.9,
                "impact": 0.9,
            },
            {
                "id": "provider_hidden_flat_17545",
                "entity_ids": [e1],
                "entity_id": e2,
                "voi_score": 0.98,
                "confidence": 0.9,
                "impact": 0.9,
            },
            {
                "id": "provider_nested_hidden_17545",
                "entity_ids": [e1],
                "metadata": {"entity_ids": [e2]},
                "voi_score": 0.97,
                "confidence": 0.9,
                "impact": 0.9,
            },
            {
                "id": "provider_query_hidden_17545",
                "entity_ids": [e1],
                "workspace_url": (
                    "https://dash.example.test/#/map/goals?entityId=" + e2
                ),
                "voi_score": 0.96,
                "confidence": 0.9,
                "impact": 0.9,
            },
            {
                "id": "provider_route_only_goals_17545",
                "entity_ids": [e1],
                "workspace_url": (
                    "https://dash.example.test/#/map/goals"
                    "?graph=g_abcd1234ef567890"
                ),
                "voi_score": 0.7,
                "confidence": 0.8,
                "impact": 0.8,
            },
            {
                "id": "provider_route_only_work_17545",
                "entity_ids": [e1],
                "workspace_url": (
                    "https://dash.example.test/#/map/work"
                    "?graph=g_abcd1234ef567890"
                ),
                "voi_score": 0.65,
                "confidence": 0.8,
                "impact": 0.8,
            },
            {
                "id": "provider_route_only_spine_17545",
                "entity_ids": [e1],
                "workspace_url": (
                    "https://dash.example.test/#/map/spine"
                    "?graph=g_abcd1234ef567890"
                ),
                "voi_score": 0.6,
                "confidence": 0.8,
                "impact": 0.8,
            },
            {
                "id": "provider_hidden_url_17545",
                "entity_ids": [e1],
                "workspace_url": "https://dash.example.test/#/map/" + e2,
                "voi_score": 0.97,
                "confidence": 0.9,
                "impact": 0.9,
            },
            {
                "id": "provider_hidden_query_id_17545",
                "entity_ids": [e1],
                "workspace_url": "https://dash.example.test/#/map/goals?id=" + e2,
                "voi_score": 0.97,
                "confidence": 0.9,
                "impact": 0.9,
            },
            {
                "id": "provider_hidden_nested_entity_17545",
                "entity_ids": [e1],
                "metadata": {"entity": e2},
                "voi_score": 0.97,
                "confidence": 0.9,
                "impact": 0.9,
            },
            {
                "id": "provider_hidden_nested_targets_17545",
                "entity_ids": [e1],
                "metadata": {"target_ids": [e2]},
                "voi_score": 0.97,
                "confidence": 0.9,
                "impact": 0.9,
            },
            {
                "id": "provider_hidden_nested_url_17545",
                "entity_ids": [e1],
                "metadata": {
                    "urls": [
                        "https://dash.example.test/#/map/data-model/" + e2,
                    ],
                },
                "voi_score": 0.97,
                "confidence": 0.9,
                "impact": 0.9,
            },
            {
                "id": "provider_hidden_multisegment_17545",
                "entity_ids": [e1],
                "workspace_url": (
                    "https://dash.example.test/#/map/data-model/"
                    f"{e1}/{e2}"
                ),
                "voi_score": 0.97,
                "confidence": 0.9,
                "impact": 0.9,
            },
            {
                "id": "provider_hidden_middle_segment_17545",
                "entity_ids": [e1],
                "workspace_url": (
                    "https://dash.example.test/#/map/data-model/"
                    f"{e2}/{e1}"
                ),
                "voi_score": 0.97,
                "confidence": 0.9,
                "impact": 0.9,
            },
            {
                "id": "provider_hidden_relative_query_17545",
                "entity_ids": [e1],
                "workspace_url": "?entityId=" + e2,
                "voi_score": 0.97,
                "confidence": 0.9,
                "impact": 0.9,
            },
            {
                "id": "provider_hidden_relative_path_17545",
                "entity_ids": [e1],
                "workspace_url": "/map/data-model/" + e2,
                "voi_score": 0.97,
                "confidence": 0.9,
                "impact": 0.9,
            },
            {
                "id": "provider_hidden_relative_fragment_17545",
                "entity_ids": [e1],
                "workspace_url": "#entityId=" + e2,
                "voi_score": 0.97,
                "confidence": 0.9,
                "impact": 0.9,
            },
            {
                "id": "provider_malformed_url_17545",
                "entity_ids": [e1],
                "workspace_url": "http://[bad",
                "voi_score": 0.97,
                "confidence": 0.9,
                "impact": 0.9,
            },
        ]

    def _confirm(_sdk, _item_id, **_kwargs):
        return {"confirmed": True}

    def _broken_lister(_sdk, **_kwargs):
        raise RuntimeError("provider unavailable at postgres://secret")

    register_attention_source(
        "confirm_only", lister=_lister, confirm=_confirm
    )
    register_attention_source(
        "broken_provider", lister=_broken_lister, confirm=_confirm
    )
    try:
        from tortoise.attention_stream import (
            _provider_item_visible,
            _provider_url_visible,
        )
        with ep_visibility_scope(frozenset({e1})):
            listed = sdk.list_attention_items(limit=5)
            assert _provider_item_visible({
                "id": "nested-entity-dict",
                "entity_ids": [e1, {"id": e2}],
            }) is False
            assert _provider_item_visible({
                "id": "nested-owner-route",
                "entity_ids": [e1],
                "owner_route": {"owner": e2},
            }) is False
            assert _provider_item_visible({
                "id": "nested-owner",
                "entity_ids": [e1],
                "owner": e2,
            }) is False
            assert _provider_item_visible({
                "id": "p",
                "entity_ids": [e1],
                "owner": [e2],
            }) is False
            assert _provider_item_visible({
                "id": [e2],
                "entity_ids": [e1],
            }) is False
            assert _provider_item_visible({
                "id": {"x": e2},
                "entity_ids": [e1],
            }) is False
            assert _provider_url_visible(
                "https://dash.example.test/" + e2 + "#/map/data-model/" + e1
            ) is False
            assert _provider_url_visible(
                "https://dash.example.test/#data-model?id=" + e2
            ) is False
            assert _provider_item_visible({
                "id": "nested-url-map",
                "entity_ids": [e1],
                "metadata": {
                    "url": {"raw": "#/map/data-model/" + e2},
                },
            }) is False
            assert _provider_url_visible("#entityId=" + e1) is True
            assert _provider_url_visible("#section-2") is True
            assert _provider_url_visible("#entityId=" + e2) is False
            assert _provider_url_visible(
                "https://dash.example.test/?entityId=" + e2 + "#section-2"
            ) is False
            assert _provider_url_visible(
                "https://dash.example.test/#data-model/" + e2
            ) is False
            assert _provider_item_visible({
                "id": "query-plus-anchor",
                "entity_ids": [e1],
                "workspace_url": (
                    "https://dash.example.test/?entityId=" + e2 + "#overview"
                ),
            }) is False
        ids = [it["id"] for it in listed["items"]]
        assert "provider_visible_17545" in ids
        assert "provider_hidden_17545" not in ids
        assert "provider_hidden_flat_17545" not in ids
        assert "provider_hidden_url_17545" not in ids
        assert "provider_nested_hidden_17545" not in ids
        assert "provider_query_hidden_17545" not in ids
        assert "provider_hidden_query_id_17545" not in ids
        assert "provider_hidden_nested_entity_17545" not in ids
        assert "provider_hidden_nested_targets_17545" not in ids
        assert "provider_hidden_nested_url_17545" not in ids
        assert "provider_hidden_multisegment_17545" not in ids
        assert "provider_hidden_middle_segment_17545" not in ids
        assert "provider_hidden_relative_query_17545" not in ids
        assert "provider_hidden_relative_path_17545" not in ids
        assert "provider_hidden_relative_fragment_17545" not in ids
        assert "provider_malformed_url_17545" not in ids
        assert any(
            err["source"] == "confirm_only"
            and err["error"] == "ValueError"
            for err in listed["provider_errors"]
        )
        assert "provider_route_only_goals_17545" in ids
        assert "provider_route_only_work_17545" in ids
        assert "provider_route_only_spine_17545" in ids
        visible = next(
            it for it in listed["items"] if it["id"] == "provider_visible_17545"
        )
        assert visible["actions"] == ["confirm"]
        assert "graph=g_abcd1234ef567890" in visible["workspace_url"]
        assert "secret_field" not in json.dumps(listed)
        assert "metadata" not in visible
        assert "details" not in visible
        assert "evidence" not in visible
        assert listed["degraded"] is True
        assert any(
            err["source"] == "broken_provider"
            and err["error"] == "RuntimeError"
            for err in listed["provider_errors"]
        )
        assert "postgres://secret" not in json.dumps(listed)
    finally:
        reset_attention_sources()


def test_add_drift_evidence_durable_and_per_attachment(tmp_path):
    events = tmp_path / "events"
    events.mkdir()
    log = events / "events.jsonl"
    sdk = TortoiseSDK(db_path=str(tmp_path / "drift_17545.db"), event_log_path=str(log))
    try:
        register_canonical_system("CRM 17545")
        eid = sdk.create_entity(
            "object", "Durable Drift 17545", objectKind="core:Project",
            canonicalSystem="CRM 17545", externalId="DEAL-17545-DUR",
            lastSyncedAt="2026-01-01T00:00:00+00:00",
            officialState=encode_official_state({"status": "open"}),
        )["node"]["id"]
        other = sdk.create_entity(
            "object", "Shared URL Target 17545", objectKind="core:Project",
            canonicalSystem="CRM 17545", externalId="DEAL-17545-SHARED",
            lastSyncedAt="2026-01-01T00:00:00+00:00",
            officialState=encode_official_state({"status": "open"}),
        )["node"]["id"]
        obs = _days_ago(0.5)
        shared_url = "https://evidence.example.test/shared-doc-17545"
        contra = sdk.add_drift_evidence(
            eid, stance="contradicts", text="Deal was cancelled",
            source_url=shared_url, tier="T1", observed_at=obs,
        )
        src_props = _raw_props(sdk, contra["source_id"])
        confirm = sdk.add_drift_evidence(
            eid, stance="confirms", text="Account confirmed the deal is open",
            source_url=shared_url, tier="T2", observed_at=obs,
        )
        assert confirm["signal_id"] != contra["signal_id"]
        assert _raw_props(sdk, confirm["source_id"]) == src_props
        assert confirm["evidence_counts"] == {"contradicting": 1, "confirming": 1}
        other_res = sdk.add_drift_evidence(
            other, stance="contradicts", text="Other deal churned",
            source_url=shared_url, tier="T4", observed_at=obs,
        )
        assert other_res["evidence_counts"] == {"contradicting": 1, "confirming": 0}
        assert _raw_props(sdk, other_res["source_id"]) == src_props
        assert confirm["reality_confidence"] > contra["reality_confidence"]

        sdk._get_proj().rebuild_all(events, confirm_destructive=True)
        register_canonical_system("CRM 17545")
        queue = sdk.list_drift(limit=50)
        after = next(it for it in queue["items"] if it["entity_id"] == eid)
        assert after["evidence_counts"] == {"contradicting": 1, "confirming": 1}
        assert after["reality_confidence"] == confirm["reality_confidence"]
        assert {s["id"] for s in after["confirming_signals"]} == {confirm["signal_id"]}
        assert {s["id"] for s in after["contradicting_signals"]} == {contra["signal_id"]}
        assert all(
            s["credibility_tier"] == "T2" for s in after["confirming_signals"]
        )
        after_other = next(it for it in queue["items"] if it["entity_id"] == other)
        assert after_other["evidence_counts"] == {
            "contradicting": 1, "confirming": 0,
        }
        assert after_other["contradicting_signals"][0]["credibility_tier"] == "T4"
        assert _raw_props(sdk, eid)["officialState"] == encode_official_state(
            {"status": "open"}
        )
    finally:
        sdk.close()


def test_merge_entities_with_merge_receipt_provenance(seeded):
    door, _s, sdk = seeded
    survivor = sdk.create_entity(
        "object", "Fabrikam Holdings 17545", objectKind="core:Project",
    )["node"]["id"]
    candidate = sdk.create_entity(
        "object", "Fabrikam Holding 17545", objectKind="core:Project",
    )["node"]["id"]
    _, merged = door.call("tortoise_admin_tool", {
        "name": "merge_entities",
        "arguments": {
            "candidate_id": candidate, "action": "merge",
            "target_id": survivor,
        },
    })
    assert not merged.get("error"), merged
    assert merged["action"] == "merge"
    receipt = merged["merge_receipt"]
    assert receipt["survivor_id"] == survivor
    assert receipt["merged_id"] == candidate
    assert receipt["merge_id"] == merged["merge_id"]
    assert "fabrikam holding 17545" in (receipt["added_aliases"] or [])

    survivor2 = sdk.create_entity(
        "object", "Tailspin Labs 17545", objectKind="core:Project",
    )["node"]["id"]
    candidate2 = sdk.create_entity(
        "object", "Tailspin Lab 17545", objectKind="core:Project",
    )["node"]["id"]
    _, rejected = door.call("tortoise_admin_tool", {
        "name": "merge_entities",
        "arguments": {"candidate_id": candidate2, "action": "reject"},
    })
    assert not rejected.get("error"), rejected
    assert rejected["action"] == "reject"
    assert rejected["candidate_type"] == "entity"
    assert _raw_props(sdk, candidate2).get("resolved_from") is None
    assert _raw_props(sdk, survivor2).get("resolved_from") is None


# ── 5. Two-step admin mutations ─────────────────────────────────────────────

def test_unmerge_entity_two_step_restores_entity_and_edges(seeded):
    door, _s, sdk = seeded
    survivor = sdk.create_entity(
        "object", "Adventure Works 17545", objectKind="core:Project",
    )["node"]["id"]
    candidate = sdk.create_entity(
        "object", "Adventure Work 17545", objectKind="core:Project",
    )["node"]["id"]
    claim = sdk._create_point(
        "statement", "A claim about Adventure Work 17545", dedup=False,
    )["id"]
    sdk._get_proj().g.query(
        "MATCH (p:Point {id:$pid}), (o:Object {id:$oid}) "
        "MERGE (p)-[:aboutObject]->(o)",
        params={"pid": claim, "oid": candidate},
    )
    merged = sdk.merge_entities(candidate, action="merge", target_id=survivor)
    assert merged["merge_receipt"]["repointed_edges"]
    assert _raw_props(sdk, candidate)["resolved_from"] == survivor

    _, preview = door.call("tortoise_admin_tool", {
        "name": "unmerge_entity", "arguments": {"merged_id": candidate},
    })
    assert preview["dry_run"] is True and preview["preview"] is True
    assert preview["reversed"] is False
    assert preview["merge_id"] == merged["merge_id"]
    assert preview["never_merge_guard_pair"] == [candidate, survivor]
    assert preview["confirmation"]
    # Preview wrote nothing.
    assert _raw_props(sdk, candidate)["resolved_from"] == survivor

    _, bad = door.call("tortoise_admin_tool", {
        "name": "unmerge_entity",
        "arguments": {"merged_id": candidate, "confirmation": "not-a-token"},
    })
    assert bad.get("error")
    assert _raw_props(sdk, candidate)["resolved_from"] == survivor

    # A receipt-state change after preview invalidates the bound token.
    raw_receipt = _raw_props(sdk, candidate).get("merge_receipt")
    receipt_obj = json.loads(raw_receipt) if isinstance(raw_receipt, str) else dict(raw_receipt)
    mutated = dict(receipt_obj)
    mutated["added_aliases"] = [*(mutated.get("added_aliases") or []), "tampered"]
    sdk._get_proj().g.query(
        "MATCH (n:Object {id:$id}) SET n.merge_receipt = $rec",
        params={"id": candidate, "rec": json.dumps(mutated)},
    )
    _, stale = door.call("tortoise_admin_tool", {
        "name": "unmerge_entity",
        "arguments": {"merged_id": candidate, "confirmation": preview["confirmation"]},
    })
    assert stale.get("error")
    assert _raw_props(sdk, candidate)["resolved_from"] == survivor
    sdk._get_proj().g.query(
        "MATCH (n:Object {id:$id}) SET n.merge_receipt = $rec",
        params={"id": candidate, "rec": raw_receipt},
    )

    _, done = door.call("tortoise_admin_tool", {
        "name": "unmerge_entity",
        "arguments": {
            "merged_id": candidate, "confirmation": preview["confirmation"],
        },
    })
    assert not done.get("error"), done
    assert done["reversed"] is True
    assert done["dry_run"] is False and done["preview"] is False
    assert done["merge_id"] == merged["merge_id"]

    cand_raw = _raw_props(sdk, candidate)
    assert cand_raw.get("resolved_from") is None
    assert cand_raw.get("status") == "live"
    assert survivor in (cand_raw.get("never_merge_with") or [])
    surv_raw = _raw_props(sdk, survivor)
    assert candidate in (surv_raw.get("never_merge_with") or [])
    assert "adventure work 17545" not in (surv_raw.get("aliases") or [])
    edge_rows = sdk._get_proj().g.ro_query(
        "MATCH (p:Point {id:$pid})-[:aboutObject]->(o:Object) "
        "RETURN o.id", params={"pid": claim},
    ).result_set
    assert [row[0] for row in edge_rows] == [candidate]

    # Duplicate reversal refuses cleanly (stale token/preview).
    _, dup_preview = door.call("tortoise_admin_tool", {
        "name": "unmerge_entity", "arguments": {"merged_id": candidate},
    })
    assert dup_preview.get("error") or dup_preview.get("code")


def test_unmerge_entity_preview_and_result_are_visibility_scoped(seeded):
    _door, _s, sdk = seeded
    survivor = sdk.create_entity(
        "object", "Scoped Survivor 17545", objectKind="core:Project",
    )["node"]["id"]
    candidate = sdk.create_entity(
        "object", "Scoped Candidate 17545", objectKind="core:Project",
    )["node"]["id"]
    visible_claim = sdk._create_point(
        "statement", "Visible claim about scoped candidate", dedup=False,
    )["id"]
    hidden_claim = sdk._create_point(
        "statement", "Hidden claim about scoped candidate", dedup=False,
    )["id"]
    for pid in (visible_claim, hidden_claim):
        sdk._get_proj().g.query(
            "MATCH (p:Point {id:$pid}), (o:Object {id:$oid}) "
            "MERGE (p)-[:aboutObject]->(o)",
            params={"pid": pid, "oid": candidate},
        )
    merged = sdk.merge_entities(candidate, action="merge", target_id=survivor)
    scope = frozenset({survivor, candidate, visible_claim})
    with ep_visibility_scope(scope):
        preview = sdk.unmerge_entity(merged_id=candidate)
        assert preview["would_restore"]["edges_restored"] == 1
        assert hidden_claim not in json.dumps(preview)
        done = sdk.unmerge_entity(
            merged_id=candidate, confirmation=preview["confirmation"]
        )
        assert done["reversed"] is True
        assert hidden_claim not in json.dumps(done)
        receipt = done["merge_receipt"]
        assert hidden_claim not in json.dumps(receipt)
    # The hidden edge is restored in the graph even though its id is filtered
    # from the caller-scoped preview/result payloads.
    rows = sdk._get_proj().g.ro_query(
        "MATCH (p:Point {id:$pid})-[:aboutObject]->(o:Object) RETURN o.id",
        params={"pid": hidden_claim},
    ).result_set
    assert [row[0] for row in rows] == [candidate]
    assert merged["merge_id"] == done["merge_id"]


def test_unmerge_sdk_replay_and_consistency_clean(tmp_path):
    events = tmp_path / "events"
    events.mkdir()
    db = tmp_path / "reconcile_17545.db"
    log = events / "events.jsonl"
    sdk = TortoiseSDK(db_path=str(db), event_log_path=str(log))
    try:
        survivor = sdk.create_entity(
            "object", "Northwind Traders 17545", objectKind="core:Project",
        )["node"]["id"]
        candidate = sdk.create_entity(
            "object", "Northwind Trader 17545", objectKind="core:Project",
        )["node"]["id"]
        claim = sdk._create_point(
            "statement", "Claim about Northwind Trader 17545", dedup=False,
        )["id"]
        sdk._get_proj().g.query(
            "MATCH (p:Point {id:$pid}), (o:Object {id:$oid}) "
            "MERGE (p)-[:aboutObject]->(o)",
            params={"pid": claim, "oid": candidate},
        )
        merged = sdk.merge_entities(candidate, action="merge", target_id=survivor)
        preview = sdk.unmerge_entity(merge_id=merged["merge_id"])
        assert preview["dry_run"] is True and preview["confirmation"]
        done = sdk.unmerge_entity(
            merge_id=merged["merge_id"], confirmation=preview["confirmation"]
        )
        assert done["reversed"] is True
        assert _raw_props(sdk, candidate).get("resolved_from") is None
        # Journal contains EntityMergeReversed and replay agrees with the graph.
        lines = [
            json.loads(line)
            for line in Path(log).read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert any(
            ev.get("type") == "EntityMergeReversed"
            and ev.get("merge_id") == merged["merge_id"]
            for ev in lines
        )
        consistency = check_consistency(str(log), sdk._get_proj())
        assert consistency["ok"], consistency
        sdk._get_proj().rebuild_all(events, confirm_destructive=True)
        assert _raw_props(sdk, candidate).get("resolved_from") is None
        assert _raw_props(sdk, candidate).get("status") == "live"
        assert survivor in (_raw_props(sdk, candidate).get("never_merge_with") or [])
    finally:
        sdk.close()


def test_writeback_drift_two_step_preview_confirm(seeded, monkeypatch):
    door, _s, sdk = seeded
    eid = _canonical_entity(sdk, "Writeback 17545", "DEAL-17545-WB")
    sdk.add_drift_evidence(
        eid, stance="contradicts", text="Deal was cancelled",
        source_url="https://evidence.example.test/wb-contra", tier="T1",
        observed_at=_days_ago(0.5),
    )
    sdk.add_drift_evidence(
        eid, stance="confirms", text="Account confirmed the deal is still open",
        source_url="https://evidence.example.test/wb-confirm", tier="T1",
        observed_at=_days_ago(0.5),
    )
    calls: list[dict] = []

    def _adapter(request: dict) -> dict:
        calls.append(request)
        return {
            "confirmed": True, "mode": "adapter", "dry_run": False,
            "synced_at": request["requested_at"],
        }

    register_writeback_adapter("CRM 17545", _adapter)
    try:
        official_before = _raw_props(sdk, eid)["officialState"]
        _, preview = door.call("tortoise_admin_tool", {
            "name": "writeback_drift",
            "arguments": {"entity_id": eid, "reason": "push correction"},
        })
        assert preview["dry_run"] is True and preview["preview"] is True
        assert preview["confirmation"]
        assert preview["signal_count"] == 1
        assert preview["evidence_counts"] == {"contradicting": 1, "confirming": 1}
        assert calls == []
        assert _raw_props(sdk, eid)["lastSyncedAt"] == "2026-01-01T00:00:00+00:00"

        _, bad = door.call("tortoise_admin_tool", {
            "name": "writeback_drift",
            "arguments": {"entity_id": eid, "confirmation": "wrong"},
        })
        assert bad.get("error")
        assert calls == []

        # Mutating the payload state after preview invalidates the digest token.
        contra2 = sdk.add_drift_evidence(
            eid, stance="contradicts", text="Deal was cancelled again",
            source_url="https://evidence.example.test/wb-contra-2", tier="T2",
            observed_at=_days_ago(0.5),
        )
        _, stale = door.call("tortoise_admin_tool", {
            "name": "writeback_drift",
            "arguments": {
                "entity_id": eid, "reason": "push correction",
                "confirmation": preview["confirmation"],
            },
        })
        assert stale.get("error")
        assert calls == []

        _, preview2 = door.call("tortoise_admin_tool", {
            "name": "writeback_drift",
            "arguments": {"entity_id": eid, "reason": "push correction"},
        })
        assert preview2["signal_count"] == 2

        # Target-identity changes after preview also invalidate the token.
        sdk._get_proj().g.query(
            "MATCH (n:Object {id:$id}) SET n.externalId = $new",
            params={"id": eid, "new": "DEAL-17545-WB-NEW"},
        )
        _, stale_target = door.call("tortoise_admin_tool", {
            "name": "writeback_drift",
            "arguments": {
                "entity_id": eid, "reason": "push correction",
                "confirmation": preview2["confirmation"],
            },
        })
        assert stale_target.get("error")
        assert calls == []
        sdk._get_proj().g.query(
            "MATCH (n:Object {id:$id}) SET n.externalId = $old",
            params={"id": eid, "old": "DEAL-17545-WB"},
        )

        # Signal content/tier changes after preview invalidate the token too.
        sdk._get_proj().g.query(
            "MATCH (p:Point {id:$id}) SET p.credibilityTier = 'T4', "
            "p.content = 'tampered'",
            params={"id": contra2["signal_id"]},
        )
        _, stale_signal = door.call("tortoise_admin_tool", {
            "name": "writeback_drift",
            "arguments": {
                "entity_id": eid, "reason": "push correction",
                "confirmation": preview2["confirmation"],
            },
        })
        assert stale_signal.get("error")
        assert calls == []
        sdk._get_proj().g.query(
            "MATCH (p:Point {id:$id}) SET p.credibilityTier = 'T2', "
            "p.content = 'Deal was cancelled again'",
            params={"id": contra2["signal_id"]},
        )

        _, done = door.call("tortoise_admin_tool", {
            "name": "writeback_drift",
            "arguments": {
                "entity_id": eid, "reason": "push correction",
                "confirmation": preview2["confirmation"],
            },
        })
        assert not done.get("error"), done
        assert done["preview"] is False
        assert done["writeback"]["confirmed"] is True
        assert done["writeback"]["signal_count"] == 2
        assert done["status"] == "clean"
        assert done["reconverged"] is True
        assert len(calls) == 1
        assert len(calls[0]["contradicting_signals"]) == 2
        assert "confirming_signals" not in calls[0]
        assert _raw_props(sdk, eid)["officialState"] == official_before
        assert _raw_props(sdk, eid)["lastSyncedAt"] > "2026-01-01T00:00:00+00:00"
    finally:
        unregister_writeback_adapter("CRM 17545")


# ── 6. Attention Stream ─────────────────────────────────────────────────────

def test_attention_clarify_owner_routing_hides_hidden_ids(seeded):
    _door, _s, sdk = seeded
    e1 = sdk.create_entity(
        "object", "Owner Visible 17545", objectKind="core:Project",
    )["node"]["id"]
    e2 = sdk.create_entity(
        "object", "Owner Hidden 17545", objectKind="core:Project",
    )["node"]["id"]
    proj = sdk._get_proj()
    _upsert_clarify_item(
        proj, item_id="owner_payload_17545", kind="merge_entities",
        summary="Payload owner card", confidence=0.8, impact=0.8,
        voi_score=compute_voi(0.8, 0.8), entity_ids=[e1], source_ids=[],
        payload={
            "candidate_id": e1, "survivor_id": e1, "owner": e2,
        },
        pattern_key="owner-payload-17545",
        now_iso=datetime.now(UTC).isoformat(),
    )
    proj.g.query(
        "MATCH (n:Object {id:$id}) SET n.owner = $owner",
        params={"id": e1, "owner": e2},
    )
    _upsert_clarify_item(
        proj, item_id="owner_entity_17545", kind="merge_entities",
        summary="Entity owner card", confidence=0.7, impact=0.7,
        voi_score=compute_voi(0.7, 0.7), entity_ids=[e1], source_ids=[],
        payload={"candidate_id": e1, "survivor_id": e1},
        pattern_key="owner-entity-17545",
        now_iso=datetime.now(UTC).isoformat(),
    )
    with ep_visibility_scope(frozenset({e1})):
        listed = sdk.list_attention_items(limit=5)
    blob = json.dumps(listed)
    assert e2 not in blob
    ids = {it["id"] for it in listed["items"]}
    assert {"owner_payload_17545", "owner_entity_17545"} <= ids
    for item in listed["items"]:
        if item["id"] in ("owner_payload_17545", "owner_entity_17545"):
            assert item["owner"] is None
            assert item["routed_to"] is None
            assert item["owner_route"]["basis"] == "unassigned"


def test_list_link_suggestions_cross_lens_recomputes_filtered_counts(seeded, monkeypatch):
    _door, _s, sdk = seeded
    hidden_row = {
        "src": "hidden-src-17545",
        "dst": "hidden-dst-17545",
        "similarity": 0.9,
        "lenses": ["hidden-src-17545"],
        "src_source": "hidden-src-17545",
        "dst_source": "hidden-dst-17545",
    }

    def fake_review(kind="cross_lens", **kwargs):
        return {
            "candidates": [hidden_row],
            "count": 1,
            "truncated": True,
            "routing": "truth",
        }

    monkeypatch.setattr(sdk, "_review_link_candidates", fake_review)
    from tortoise.reconciliation_surface import (
        list_link_suggestions as surface_list_link_suggestions,
    )
    res = surface_list_link_suggestions(
        sdk, kind="cross_lens", limit=10,
        visible_ids=frozenset({"vis-17545"}),
    )
    cross = res["cross_lens"]
    assert cross["candidates"] == []
    assert cross["count"] == 0
    assert "truncated" not in cross


def test_attention_stream_cap_owner_confirm_snooze(seeded, monkeypatch):
    monkeypatch.setenv("TORTOISE_DASHBOARD_URL", "https://dash.example.test")
    door, _s, sdk = seeded
    e1 = sdk.create_entity(
        "object", "Attention A 17545", objectKind="core:Project",
    )["node"]["id"]
    e2 = sdk.create_entity(
        "object", "Attention B 17545", objectKind="core:Project",
    )["node"]["id"]
    proj = sdk._get_proj()
    for idx in range(7):
        _upsert_clarify_item(
            proj, item_id=f"att_17545_{idx}", kind="merge_entities",
            summary=f"Confirm merge {idx}", confidence=0.5 + idx * 0.05,
            impact=0.5 + idx * 0.05,
            voi_score=compute_voi(0.5 + idx * 0.05, 0.5 + idx * 0.05),
            entity_ids=[e1, e2], source_ids=[],
            payload={
                "candidate_id": e1, "survivor_id": e2,
                **({"owner": "steward@example.test"} if idx == 1 else {}),
            },
            pattern_key=f"att-17545-{idx}",
            now_iso=datetime.now(UTC).isoformat(),
        )

    provider_calls: list[str] = []

    def _lister(sdk_, *, visibility=None, graph_id=None, hosted=False):
        return [{
            "id": "support_drift_17545_1",
            "source": "support_drift",
            "kind": "support_drift",
            "title": "Support for commitment moved",
            "summary": "The evidence behind the commitment weakened",
            "confidence": 0.2,
            "impact": 1.0,
            "voi_score": compute_voi(1.0, 0.2),
            "entity_ids": [e1],
            "owner": "strategy@example.test",
            "workspace_url": "https://dash.example.test/#/map/decisions",
        }]

    def _confirm(sdk_, item_id, **_kw):
        provider_calls.append(item_id)
        return {"confirmed": True}

    register_attention_source(
        "support_drift", lister=_lister, confirm=_confirm
    )

    _, listed = door.call("tortoise_read_tool", {
        "name": "list_attention_items", "arguments": {"limit": 10},
    })
    assert listed["read_only"] is True
    assert listed["cap"] == 5
    assert listed["count"] == 5
    assert listed["total_open"] == 8
    assert len(listed["items"]) == 5
    scores = [it["voi_score"] for it in listed["items"]]
    assert scores == sorted(scores, reverse=True)
    assert listed["workspace_url"] and "drawer=clarify" in listed["workspace_url"]
    # Provider item with highest score is surfaced and routed to its owner.
    top = listed["items"][0]
    assert top["id"] == "support_drift_17545_1"
    assert top["owner"] == "strategy@example.test"
    assert top["workspace_url"] == "https://dash.example.test/#/map/decisions"
    routed = next(it for it in listed["items"] if it["id"] == "att_17545_1")
    assert routed["owner"] == "steward@example.test"
    assert routed["owner_route"]["basis"] == "payload"

    # Hidden peer hides Clarify items; provider item stays only because its
    # sole entity is visible. Hidden Clarify ids cannot be confirmed.
    with ep_visibility_scope(frozenset({e1})):
        scoped = sdk.list_attention_items(limit=5)
        assert [it["id"] for it in scoped["items"]] == ["support_drift_17545_1"]
        with pytest.raises(ValueError):
            sdk.confirm_or_snooze_attention("att_17545_0", action="confirm")

    _, confirmed = door.call("tortoise_write_tool", {
        "name": "confirm_or_snooze_attention",
        "arguments": {"item_id": "support_drift_17545_1", "action": "confirm"},
    })
    assert confirmed["status"] == "accepted"
    assert provider_calls == ["support_drift_17545_1"]

    # Clarify item confirm via the existing Clarify action writer.
    _, confirmed2 = door.call("tortoise_write_tool", {
        "name": "confirm_or_snooze_attention",
        "arguments": {"item_id": "att_17545_0", "action": "confirm"},
    })
    assert not confirmed2.get("error"), confirmed2
    assert confirmed2["status"] == "accepted"
    assert confirmed2["result"]["accepted_ids"] == ["att_17545_0"]

    # Clarify item snooze hides it until include_snoozed.
    _, snoozed = door.call("tortoise_write_tool", {
        "name": "confirm_or_snooze_attention",
        "arguments": {
            "item_id": "att_17545_1", "action": "snooze", "days": 7,
        },
    })
    assert snoozed["status"] == "snoozed"
    _, listed2 = door.call("tortoise_read_tool", {
        "name": "list_attention_items", "arguments": {"limit": 5},
    })
    assert all(it["id"] != "att_17545_1" for it in listed2["items"])
    _, listed3 = door.call("tortoise_read_tool", {
        "name": "list_attention_items",
        "arguments": {"limit": 5, "include_snoozed": True},
    })
    snoozed_row = next(it for it in listed3["items"] if it["id"] == "att_17545_1")
    assert snoozed_row["owner"] == "steward@example.test"
    assert snoozed_row["owner_route"]["basis"] == "payload"
