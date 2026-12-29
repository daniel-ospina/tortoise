"""Coarse-grained regression suite for #16632:

1. ``:Object.externalIds`` door validation, FalkorDB-safe compact JSON scalar
   storage, read decode, update, direct replay fold, and ``rebuild_all`` parity
   with ``:Subject.externalIds`` (#15707 slice 2).
2. Deterministic ``externalIds``-first entity resolution in
   ``tortoise/entity_resolver.py`` for both ``:Object`` and ``:Subject``,
   including dissimilar-name matching, merge ``externalIds`` union preservation
   (bounded at 32), 3+ shared-handle cluster survivor selection (#16607 parity),
   and fail-closed ``#2730 §6.7`` guards (conflicting distinct targets,
   conflicting declared kinds, previously rejected pairs, and terminal/merged
   entities).
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from tortoise.entity_resolver import (
    apply_entity_merge,
    entity_candidates,
    entity_pair_for,
    follow_resolved_from,
    resolve_entity_name,
)
from tortoise.projection.entities import (
    EXTERNAL_ID_MAX_ENTRIES,
)
from tortoise.sdk import TortoiseSDK


@pytest.fixture
def sdk(tmp_path):
    db = tmp_path / "er_16632.db"
    log = tmp_path / "events.jsonl"
    inst = TortoiseSDK(db_path=str(db), event_log_path=str(log))
    try:
        yield inst
    finally:
        inst.close()


def _create_raw(sdk: TortoiseSDK, label: str, eid: str, name: str,
                kind_prop: str, kind: str, *,
                ts: str = "2026-01-01T00:00:00Z",
                external_ids: list[dict] | str | None = None,
                status: str | None = None) -> None:
    """Seed an entity node via the projection upsert with deterministic createdAt."""
    ev: dict = {
        "id": eid,
        "name": name,
        "canonical_name": name.lower(),
        kind_prop: kind,
        "object_kind" if label == "Object" else "subject_kind": kind,
        "createdAt": ts,
    }
    if status is not None:
        ev["status"] = status
    if external_ids is not None:
        ev["externalIds"] = external_ids
    proj = sdk._get_proj()
    if label == "Object":
        proj._upsert_object(ev)
    else:
        proj._upsert_subject(ev)


def test_object_external_ids_round_trip_refusal_and_rebuild_parity(sdk):
    """`:Object.externalIds` matches `:Subject.externalIds` across create, read,
    update, malformed-payload refusal, direct fold replay, and `rebuild_all`.
    """
    records = [
        {"provider": "linear", "id": "ENG-42"},
        {"provider": "hubspot", "id": "deal-9001", "permanence": "permanent"},
        # Duplicate pair verifies canonical dedup + sort.
        {"provider": "linear", "id": "ENG-42"},
    ]
    # Exercise MCP-style nested props= dict on create_entity(type="object", ...).
    created = sdk.create_entity(
        "object",
        "Enterprise Renewal Q4",
        props={"objectKind": "document", "externalIds": records},
    )
    oid = created["node"]["id"]
    expected = [
        {"id": "deal-9001", "permanence": "permanent", "provider": "hubspot"},
        {"id": "ENG-42", "provider": "linear"},
    ]

    # Graph node must hold ONE compact JSON scalar (never an array of maps, #7369).
    stored = sdk._get_proj().g.ro_query(
        "MATCH (n:Object {id:$i}) RETURN n.externalIds",
        params={"i": oid},
    ).result_set[0][0]
    assert isinstance(stored, str), f"expected JSON scalar, got {stored!r}"
    assert json.loads(stored) == [
        {"id": "deal-9001", "permanence": "permanent", "provider": "hubspot"},
        {"id": "ENG-42", "provider": "linear"},
    ]

    # Both public `get_entity` and internal `_get_entity` return decoded records
    # without inventing `permanence` when omitted.
    assert created["node"]["externalIds"] == expected
    assert sdk.get_entity(oid)["externalIds"] == expected
    assert sdk._get_entity(oid)["externalIds"] == expected

    # Journal rebuild must reproduce byte-identical graph bytes and decoded read.
    sdk._get_proj().rebuild_all(
        str(Path(sdk._event_log_path).parent),
        confirm_destructive=True,
    )
    after = sdk._get_proj().g.ro_query(
        "MATCH (n:Object {id:$i}) RETURN n.externalIds",
        params={"i": oid},
    ).result_set[0][0]
    assert after == stored
    assert sdk.get_entity(oid)["externalIds"] == expected

    # Update door replaces externalIds and survives a second rebuild.
    sdk.update_knowledge(
        oid,
        externalIds=[{"provider": "stripe", "id": "sub_abc", "permanence": "temporary"}],
    )
    assert sdk.get_entity(oid)["externalIds"] == [
        {"id": "sub_abc", "permanence": "temporary", "provider": "stripe"},
    ]
    sdk._get_proj().rebuild_all(
        str(Path(sdk._event_log_path).parent),
        confirm_destructive=True,
    )
    assert sdk.get_entity(oid)["externalIds"] == [
        {"id": "sub_abc", "permanence": "temporary", "provider": "stripe"},
    ]

    # Direct replay fold (`_upsert_object`) normalizes list-form payloads safely.
    proj = sdk._get_proj()
    proj._upsert_object({
        "id": "obj-fold-form",
        "name": "Folded Repo",
        "object_kind": "document",
        "externalIds": [{"provider": "github", "id": "org/repo-1"}],
    })
    folded_stored = proj.g.ro_query(
        "MATCH (n:Object {id:'obj-fold-form'}) RETURN n.externalIds",
    ).result_set[0][0]
    assert isinstance(folded_stored, str)
    assert json.loads(folded_stored) == [{"id": "org/repo-1", "provider": "github"}]

    # Malformed payloads must fail closed with the exact #15707 AX ValueError
    # on both create and update, leaving no node on create refusal.
    bad_cases = (
        ("not-a-list", "expected a list"),
        ([{"provider": "stripe"}], "id: it is required"),
        ([{"id": "sub_1"}], "provider: it is required"),
        ([{"provider": "stripe", "id": "sub_1", "permanence": "forever"}], "vocabulary"),
        ([{"provider": "stripe", "id": "sub_1", "permanence": 42}], "vocabulary"),
        ([{"provider": "stripe", "id": "x" * 600}], "the bound is"),
        ([{"provider": "p", "id": str(i)} for i in range(33)], "the bound is 32"),
        ([{"provider": "stripe", "id": "sub_1", "extra": "nope"}], "unknown field(s)"),
    )
    for bad, needle in bad_cases:
        with pytest.raises(ValueError) as exc_create:
            sdk.create_entity("object", "NeverWrittenObject", props={"externalIds": bad})
        assert needle in str(exc_create.value) and "externalIds" in str(exc_create.value)
        with pytest.raises(ValueError) as exc_update:
            sdk.update_knowledge(oid, externalIds=bad)
        assert needle in str(exc_update.value) and "externalIds" in str(exc_update.value)

    assert proj.g.ro_query(
        "MATCH (n:Object {name:'NeverWrittenObject'}) RETURN count(n)"
    ).result_set[0][0] == 0
    # Existing Object's externalIds remain untouched after refused updates.
    assert sdk.get_entity(oid)["externalIds"] == [
        {"id": "sub_abc", "permanence": "temporary", "provider": "stripe"},
    ]


def test_external_ids_first_resolution_and_merge_union_for_objects_and_subjects(sdk):
    """Shared `(provider, id)` matches dissimilar names at score 1.0 BEFORE
    name/blocking/fuzzy/semantic rungs for both `:Object` and `:Subject`,
    outranks name-only ties, enforces label isolation, and preserves merged
    `externalIds` union (bounded at 32).
    """
    # 1) Two `:Object` entities with dissimilar names sharing normalized
    #    `(stripe, cus_123)` (case difference in provider + extra distinct handles).
    _create_raw(
        sdk, "Object", "obj-acme-1", "Acme Technologies, Inc.", "objectKind", "document",
        ts="2026-01-01T00:00:00Z",
        external_ids=[
            {"provider": "Stripe", "id": "cus_123"},
            {"provider": "hubspot", "id": "deal_1"},
        ],
    )
    _create_raw(
        sdk, "Object", "obj-acme-2", "Acme Labs", "objectKind", "document",
        ts="2026-01-02T00:00:00Z",
        external_ids=[
            {"provider": "stripe", "id": "cus_123", "permanence": "permanent"},
            {"provider": "linear", "id": "ENG-77"},
        ],
    )
    # Unrelated `:Object` sharing exact display name "Acme Labs" WITHOUT the
    # externalId: `external_id` rung must outrank name-only `exact` match.
    _create_raw(
        sdk, "Object", "obj-name-only", "Acme Labs", "objectKind", "document",
        ts="2025-12-01T00:00:00Z",
    )

    # 2) Two `:Subject` entities with zero lexical overlap sharing `(okta, usr_99)`.
    _create_raw(
        sdk, "Subject", "sub-acme-1", "Acme Technologies, Inc.", "subjectKind", "organization",
        ts="2026-01-01T00:00:00Z",
        external_ids=[{"provider": "okta", "id": "usr_99"}],
    )
    _create_raw(
        sdk, "Subject", "sub-acme-2", "Zeta Holdings", "subjectKind", "organization",
        ts="2026-01-02T00:00:00Z",
        external_ids=[
            {"provider": "OKTA", "id": "usr_99"},
            {"provider": "github", "id": "zeta-org"},
        ],
    )

    # 3) Cross-label isolation: `:Object` and `:Subject` sharing `(github, cross-1)`
    #    must NEVER pair with each other.
    _create_raw(
        sdk, "Object", "obj-cross", "Cross Repo", "objectKind", "document",
        ts="2026-01-01T00:00:00Z",
        external_ids=[{"provider": "github", "id": "cross-1"}],
    )
    _create_raw(
        sdk, "Subject", "sub-cross", "Cross Team", "subjectKind", "organization",
        ts="2026-01-02T00:00:00Z",
        external_ids=[{"provider": "github", "id": "cross-1"}],
    )

    queue = {
        r["candidate_id"]: r
        for r in sdk._review_link_candidates("dedup", candidate_type="entity", limit=100)
    }

    # `:Object` external_id match beats older name-only exact match (`obj-name-only`).
    obj_row = queue["obj-acme-2"]
    assert obj_row["existing_id"] == "obj-acme-1"
    assert obj_row["method"] == "external_id"
    assert obj_row["match_reason"] == "external_id"
    assert obj_row["similarity"] == 1.0
    assert obj_row["auto_mergeable"] is True
    assert obj_row["ambiguous"] is False
    assert obj_row["matched_external_ids"] == [{"provider": "stripe", "id": "cus_123"}]

    # `:Subject` external_id match works with zero lexical/blocking overlap.
    sub_row = queue["sub-acme-2"]
    assert sub_row["existing_id"] == "sub-acme-1"
    assert sub_row["method"] == "external_id"
    assert sub_row["match_reason"] == "external_id"
    assert sub_row["similarity"] == 1.0
    assert sub_row["auto_mergeable"] is True
    assert sub_row["ambiguous"] is False
    assert sub_row["matched_external_ids"] == [{"provider": "okta", "id": "usr_99"}]

    # Cross-label pair is never emitted.
    assert "sub-cross" not in queue and "obj-cross" not in queue

    # Single-name resolver consults supplied `external_ids` FIRST.
    g = sdk._get_proj().g
    resolved = resolve_entity_name(
        g, "Subject", "Completely Different Display Name",
        external_ids=[{"provider": "github", "id": "zeta-org"}],
    )
    assert resolved["resolution"] == "external_id"
    assert resolved["entity_id"] == "sub-acme-2"
    assert resolved["requires_review"] is False

    # Merging both pairs via `approve_merge` preserves deduplicated `externalIds` union.
    obj_verdict = sdk._approve_merge("obj-acme-2", action="merge")
    assert obj_verdict["wired"] is True
    assert obj_verdict["survived_id"] == "obj-acme-1"
    assert obj_verdict["method"] == "external_id"
    survivor_obj_ext = sdk.get_entity("obj-acme-1")["externalIds"]
    assert survivor_obj_ext == [
        {"id": "cus_123", "permanence": "permanent", "provider": "Stripe"},
        {"id": "deal_1", "provider": "hubspot"},
        {"id": "ENG-77", "provider": "linear"},
    ]

    sub_verdict = sdk._approve_merge("sub-acme-2", action="merge")
    assert sub_verdict["wired"] is True
    assert sub_verdict["survived_id"] == "sub-acme-1"
    survivor_sub_ext = sdk.get_entity("sub-acme-1")["externalIds"]
    assert survivor_sub_ext == [
        {"id": "zeta-org", "provider": "github"},
        {"id": "usr_99", "provider": "okta"},
    ]

    # Cap guard: merging two entities whose combined handles exceed 32 stays
    # bounded at EXTERNAL_ID_MAX_ENTRIES (32) and keeps survivor handles first.
    _create_raw(
        sdk, "Object", "obj-cap-s", "Cap Survivor", "objectKind", "document",
        ts="2026-01-01T00:00:00Z",
        external_ids=[{"provider": "prov-s", "id": f"s-{i:02d}"} for i in range(20)],
    )
    _create_raw(
        sdk, "Object", "obj-cap-c", "Cap Candidate", "objectKind", "document",
        ts="2026-01-02T00:00:00Z",
        external_ids=[{"provider": "prov-c", "id": f"c-{i:02d}"} for i in range(20)],
    )
    cap_res = apply_entity_merge(
        sdk, "obj-cap-c", "obj-cap-s", method="external_id", similarity=1.0,
    )
    cap_ext = sdk.get_entity("obj-cap-s")["externalIds"]
    assert len(cap_ext) == EXTERNAL_ID_MAX_ENTRIES
    assert len(cap_res["externalIds"]) == EXTERNAL_ID_MAX_ENTRIES
    survivor_ids = {r["id"] for r in cap_ext if r["provider"] == "prov-s"}
    assert len(survivor_ids) == 20


def test_external_ids_cluster_survivor_and_safety_guards(sdk, monkeypatch):
    """3+ entities sharing an externalId cluster resolve to one oldest survivor
    (#16607 parity), while conflicting targets, conflicting kinds, rejected pairs,
    and terminal/merged entities remain fail-closed (#2730 §6.7).
    """
    # 1) 3-entity shared externalId cluster with dissimilar names; oldest has
    #    lexicographically largest id (`obj-z`) to prove `(createdAt, id)` order.
    _create_raw(
        sdk, "Object", "obj-z", "Acme Technologies, Inc.", "objectKind", "document",
        ts="2026-01-01T00:00:00Z",
        external_ids=[
            {"provider": "stripe", "id": "cus_cluster"},
            {"provider": "crm", "id": "crm-1"},
        ],
    )
    _create_raw(
        sdk, "Object", "obj-a", "Acme Labs", "objectKind", "document",
        ts="2026-01-02T00:00:00Z",
        external_ids=[
            {"provider": "stripe", "id": "cus_cluster"},
            {"provider": "billing", "id": "bill-2"},
        ],
    )
    _create_raw(
        sdk, "Object", "obj-m", "Delta Venture Co", "objectKind", "document",
        ts="2026-01-03T00:00:00Z",
        external_ids=[
            {"provider": "Stripe", "id": "cus_cluster"},
            {"provider": "support", "id": "zendesk-3"},
        ],
    )

    # 2) Conflicting distinct targets: candidate carries TWO different externalIds
    #    pointing to two genuinely distinct non-matching entities.
    _create_raw(
        sdk, "Object", "dist-1", "Alpha Primary", "objectKind", "document",
        ts="2026-01-01T00:00:00Z",
        external_ids=[{"provider": "stripe", "id": "cus_alpha"}],
    )
    _create_raw(
        sdk, "Object", "dist-2", "Beta Secondary", "objectKind", "document",
        ts="2026-01-02T00:00:00Z",
        external_ids=[{"provider": "hubspot", "id": "hs_beta"}],
    )
    _create_raw(
        sdk, "Object", "dist-cand", "Gamma Ambiguous", "objectKind", "document",
        ts="2026-01-03T00:00:00Z",
        external_ids=[
            {"provider": "stripe", "id": "cus_alpha"},
            {"provider": "hubspot", "id": "hs_beta"},
        ],
    )

    # 3) Conflicting declared kinds (`role` vs `naturalPerson`) sharing one handle.
    _create_raw(
        sdk, "Subject", "kind-1", "Ops Lead", "subjectKind", "role",
        ts="2026-01-01T00:00:00Z",
        external_ids=[{"provider": "okta", "id": "ok_kind"}],
    )
    _create_raw(
        sdk, "Subject", "kind-2", "Jordan Rivera", "subjectKind", "naturalPerson",
        ts="2026-01-02T00:00:00Z",
        external_ids=[{"provider": "okta", "id": "ok_kind"}],
    )

    # 4) Terminal (`superseded`) entity sharing a handle must NEVER be matched.
    _create_raw(
        sdk, "Object", "term-old", "Retired Vendor", "objectKind", "document",
        ts="2025-01-01T00:00:00Z",
        status="superseded",
        external_ids=[{"provider": "stripe", "id": "cus_term"}],
    )
    _create_raw(
        sdk, "Object", "term-live", "Active Vendor", "objectKind", "document",
        ts="2026-01-02T00:00:00Z",
        external_ids=[{"provider": "stripe", "id": "cus_term"}],
    )

    # 5) Previously rejected pair guard (plus 3rd sibling stays ambiguous).
    _create_raw(
        sdk, "Object", "rej-1", "Northwind One", "objectKind", "document",
        ts="2026-01-01T00:00:00Z",
        external_ids=[{"provider": "erp", "id": "nw-1"}],
    )
    _create_raw(
        sdk, "Object", "rej-2", "Southwind Two", "objectKind", "document",
        ts="2026-01-02T00:00:00Z",
        external_ids=[{"provider": "erp", "id": "nw-1"}],
    )

    g = sdk._get_proj().g
    queue = {
        r["candidate_id"]: r
        for r in sdk._review_link_candidates("dedup", candidate_type="entity", limit=100)
    }

    # Cluster siblings point cleanly to oldest survivor `obj-z` and merge newest-first.
    for cid in ("obj-a", "obj-m"):
        row = queue[cid]
        assert row["existing_id"] == "obj-z"
        assert row["method"] == "external_id"
        assert row["ambiguous"] is False
        assert "tied_with" not in row

    for cid in ("obj-m", "obj-a"):
        verdict = sdk._approve_merge(cid, action="merge")
        assert verdict["wired"] is True
        assert verdict["survived_id"] == "obj-z"
    for cid in ("obj-a", "obj-m"):
        assert follow_resolved_from(g, "Object", cid) == "obj-z"
    assert sdk.get_entity("obj-z")["externalIds"] == [
        {"id": "bill-2", "provider": "billing"},
        {"id": "crm-1", "provider": "crm"},
        {"id": "cus_cluster", "provider": "stripe"},
        {"id": "zendesk-3", "provider": "support"},
    ]

    # Conflicting distinct targets must stay ambiguous and refuse blind merge.
    dist_row = queue["dist-cand"]
    assert dist_row["ambiguous"] is True
    assert dist_row["tied_with"] == ["dist-2"]
    with pytest.raises(ValueError, match="refusing to guess"):
        sdk._approve_merge("dist-cand", action="merge")

    # Conflicting declared kinds are never auto_mergeable and keep kind_mismatch=True.
    kind_row = queue["kind-2"]
    assert kind_row["method"] == "external_id"
    assert kind_row["kind_mismatch"] is True
    assert kind_row["auto_mergeable"] is False

    # Terminal entity never enters the queue.
    assert "term-live" not in queue and "term-old" not in queue

    # Rejecting (rej-2, rej-1) suppresses the pair AND prevents collapsing a 3rd
    # entity carrying the same externalId onto the rejected pair.
    rej_verdict = sdk._approve_merge("rej-2", action="reject")
    assert rej_verdict["action"] == "reject"
    assert rej_verdict["target_id"] == "rej-1"
    after_rej = {
        r["candidate_id"]: r
        for r in sdk._review_link_candidates("dedup", candidate_type="entity", limit=100)
    }
    assert "rej-2" not in after_rej

    _create_raw(
        sdk, "Object", "rej-3", "Eastwind Three", "objectKind", "document",
        ts="2026-01-03T00:00:00Z",
        external_ids=[{"provider": "erp", "id": "nw-1"}],
    )
    after_rej3 = {
        r["candidate_id"]: r
        for r in sdk._review_link_candidates("dedup", candidate_type="entity", limit=100)
    }
    assert after_rej3["rej-3"]["ambiguous"] is True
    assert after_rej3["rej-3"]["tied_with"] == ["rej-2"]
    with pytest.raises(ValueError, match="refusing to guess"):
        entity_pair_for(g, "rej-3")

    # Verify `entity_candidates` handles BOTH decoded list-of-dicts AND raw JSON
    # strings (while skipping blank/malformed entries) directly on scanned rows.
    from tortoise import entity_resolver

    synthetic = [
        {
            "id": "syn-1", "label": "Object", "name": "Foo One",
            "canonical_name": "foo one", "folded": "foo one",
            "kind": "document", "createdAt": "2026-01-01T00:00:00Z",
            "dedup_reviewed": "", "dedup_target_id": None,
            "dedup_rejected_targets": None,
            "externalIds": json.dumps([
                {"provider": "  Notion ", "id": " page-42 "},
                {"provider": "", "id": "blank"},
            ]),
        },
        {
            "id": "syn-2", "label": "Object", "name": "Bar Completely Different",
            "canonical_name": "bar completely different",
            "folded": "bar completely different",
            "kind": "document", "createdAt": "2026-01-02T00:00:00Z",
            "dedup_reviewed": "", "dedup_target_id": None,
            "dedup_rejected_targets": None,
            "externalIds": [
                "not-a-dict",
                {"provider": "notion", "id": "page-42"},
            ],
        },
    ]
    monkeypatch.setattr(entity_resolver, "scan_entities", lambda _g, **_kw: synthetic)
    syn_rows = entity_candidates(None, include_semantic=False, limit=None)
    assert len(syn_rows) == 1
    assert syn_rows[0]["candidate_id"] == "syn-2"
    assert syn_rows[0]["existing_id"] == "syn-1"
    assert syn_rows[0]["method"] == "external_id"
    assert syn_rows[0]["similarity"] == 1.0
    assert syn_rows[0]["matched_external_ids"] == [{"provider": "notion", "id": "page-42"}]
