"""#17449 (W5) — marketing:talkingPoint, portfolio read/cursor, OutcomeSink contract, D6 seed."""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from tortoise.ep_visibility import ep_visibility_scope
from tortoise.kind_pair_binding import kind_pair_verdict
from tortoise.outcome_sink import (
    FORBIDDEN_RAW_CORPUS_KEYS,
    OUTCOME_SINK_SCHEMA_VERSION,
    D4RawCorpusRefusal,
    OutcomeSink,
    OutcomeSinkConflictError,
    OutcomeSinkRefusal,
    OutcomeSinkScopeError,
    OutcomeSinkValidationError,
    validate_outcome_sink_payload,
)
from tortoise.pack_registry import PackRegistry, default_packs_dir
from tortoise.sdk import TortoiseSDK
from tortoise.skos_kind_resolver import SCHEME_IDS
from tortoise.talking_points import (
    MARKETING_TALKING_POINT_KIND,
    TALKING_POINTS_SCHEMA_VERSION,
    InvalidCursorError,
    KnowledgeProvider,
    KnowledgeProviderProtocol,
    TalkingPointScopeError,
    poll_talking_points,
    read_talking_points,
    resolve_graph_scope,
)
from tortoise.talking_points_seed import (
    SEED_FIXTURE_COUNT_RANGE,
    load_seed_fixture,
    seed_talking_points,
)


def _sdk(tmp_path: Path, name: str, *, namespace: str | None = None) -> TortoiseSDK:
    base = tmp_path / f"sdk-{name}"
    base.mkdir(parents=True, exist_ok=True)
    return TortoiseSDK(
        str(base / "graph.db"),
        namespace=namespace,
        event_log_path=str(base / "events.jsonl"),
    )


def _valid_outcome_payload() -> dict:
    return {
        "schema_version": OUTCOME_SINK_SCHEMA_VERSION,
        "receipt_id": "receipt-001",
        "post_id": "post-001",
        "workspace_id": "workspace-default",
        "account": "@daniel",
        "platform": "twitter",
        "artifact_kind": "original",
        "format": "text",
        "draft_tps": ["tp-category-01", "tp-category-02"],
        "final_tps": ["tp-category-01", "tp-category-03"],
        "added_tps": ["tp-category-03"],
        "removed_tps": ["tp-category-02"],
        "retained_tps": ["tp-category-01"],
        "edit_classification": "polish",
        # A non-roundtrip double: graph property storage rounds it, so exact
        # replay must tolerate the stored representation (idempotency).
        "edit_distance": 1 / 3,
        "tier": "own_follower",
        "published_at": "2026-12-26T12:00:00Z",
        "metrics_snapshot": {
            "window": "24h",
            "impressions": 1200,
            "likes": 42,
            "replies": 5,
            "reposts": 3,
            "saves": 4,
            "profile_visits": 17,
            "follow_backs": 2,
        },
    }


def _event_rows(sdk: TortoiseSDK) -> list:
    return sdk._get_proj().g.query(
        "MATCH (e:Event) WHERE e.outcomeSinkKey IS NOT NULL "
        "RETURN e.eventId, e.outcomeSinkKey"
    ).result_set


# ── Pack manifest / ontology conformance ────────────────────────────────────

def test_marketing_talking_point_manifest_registry_and_ontology_conformance():
    reg = PackRegistry(default_packs_dir())
    assert reg.load_all() == 9
    assert reg.errors == {}
    assert reg.unresolved_refs == {}

    marketing = reg.get_pack("marketing")
    assert marketing is not None
    assert "talkingPoint" in marketing.point_kinds
    assert "talkingPoint" not in marketing.object_kinds

    cache = reg.concept_cache
    pt_scheme = SCHEME_IDS["core:pointTypes"]
    hits = cache.resolve_by_label("marketing:talkingPoint", scheme_id=pt_scheme)
    assert hits and hits[0].slug == "marketing:talkingPoint"
    tp = hits[0]
    broader = {cache.get_concept(cid).slug for cid in cache.broader_parents(tp.id)}
    assert "core:statement" in broader
    assert reg.effective_altitude("marketing:talkingPoint") == "spine"

    # `supports`/`refutes` are universal core epistemic operators, not pack
    # relation rows: declaring them closes them over {marketing, core} and
    # refuses core statement/goal edges graph-wide (#11656). Their live write
    # round-trips are exercised in the SDK test below.

    # `tests` is core-reserved and reaches talkingPoint via BROADER core:statement.
    tests_verdict = kind_pair_verdict(
        predicate="tests",
        from_kind="core:WorkItem",
        to_kind=MARKETING_TALKING_POINT_KIND,
        from_label="Object",
        to_label="Point",
        registry=reg,
    )
    assert tests_verdict.verdict == "ok", tests_verdict


def test_talking_point_and_core_operator_links_work_via_sdk(tmp_path):
    sdk = _sdk(tmp_path, "links")
    try:
        campaign = sdk.create_entity(
            "object", "Launch campaign", objectKind="marketing:campaign",
        )["node"]["id"]
        value_prop = sdk.create_entity(
            "object", "Faster launches",
            objectKind="product-strategy:valueProposition",
        )["node"]["id"]
        tp_a = sdk.create_entity(
            "point", "Claim about launch", pointKind=MARKETING_TALKING_POINT_KIND,
            talkingPointId="tp-link-1", confidence=0.7,
            posterior_alpha=2.4275, posterior_beta=1.0404,
            updatedAt="2026-12-26T00:00:00Z",
            updated_at="2026-12-26T00:00:00Z",
        )["node"]["id"]
        tp_b = sdk.create_entity(
            "point", "Second claim", pointKind=MARKETING_TALKING_POINT_KIND,
            talkingPointId="tp-link-2", confidence=0.6,
            posterior_alpha=2.0, posterior_beta=1.0,
            updatedAt="2026-12-26T00:00:00Z",
            updated_at="2026-12-26T00:00:00Z",
        )["node"]["id"]
        tp_c = sdk.create_entity(
            "point", "Third claim", pointKind=MARKETING_TALKING_POINT_KIND,
            talkingPointId="tp-link-3", confidence=0.6,
            posterior_alpha=2.0, posterior_beta=1.0,
            updatedAt="2026-12-26T00:00:00Z",
            updated_at="2026-12-26T00:00:00Z",
        )["node"]["id"]
        work = sdk.create_entity(
            "object", "Work item", objectKind="core:WorkItem",
        )["node"]["id"]
        stmt_a = sdk.create_entity(
            "point", "Statement A", pointKind="statement",
        )["node"]["id"]
        stmt_b = sdk.create_entity(
            "point", "Statement B", pointKind="statement",
        )["node"]["id"]
        stmt_c = sdk.create_entity(
            "point", "Statement C", pointKind="statement",
        )["node"]["id"]
        goal = sdk.create_entity(
            "point", "Goal A", pointKind="goal",
        )["node"]["id"]

        for relation, src, dst in [
            ("supports", tp_a, tp_b),
            # #12067 allows one mechanism per node pair; refutes uses its own pair.
            ("refutes", tp_b, tp_c),
            ("supports", tp_a, value_prop),
            ("aboutObject", tp_a, campaign),
            ("tests", work, tp_a),
            ("supports", stmt_a, stmt_b),
            ("supports", goal, stmt_b),
            ("refutes", stmt_a, stmt_c),
        ]:
            # Pass the relation as the edge label too, so the #11656
            # kind-pair gate is exercised with the predicate the pack could
            # wrongly close (a bare semantics-only call skips that gate).
            kwargs = ({"label": relation}
                      if relation in ("supports", "refutes") else {})
            linked = sdk.link_entities(relation, src, dst, **kwargs)
            assert isinstance(linked, dict) and linked.get("error") is None, (
                relation, linked)

        about_edges = sdk._get_proj().g.query(
            "MATCH (a:Point {id: $a})-[:aboutObject]->(o:Object {id: $o}) "
            "RETURN count(*)",
            params={"a": tp_a, "o": campaign},
        ).result_set
        assert about_edges[0][0] == 1
        test_edges = sdk._get_proj().g.query(
            "MATCH (w:Object {id: $w})-[:tests]->(p:Point {id: $p}) RETURN count(*)",
            params={"w": work, "p": tp_a},
        ).result_set
        assert test_edges[0][0] == 1
    finally:
        sdk.close()


# ── Portfolio read, cursor, filters, graph isolation ────────────────────────

def test_d6_seed_fixture_is_validated_and_idempotent(tmp_path):
    items = load_seed_fixture()
    lo, hi = SEED_FIXTURE_COUNT_RANGE
    assert lo <= len(items) <= hi
    assert len({item["talking_point_id"] for item in items}) == len(items)
    assert all(set(item) == {
        "talking_point_id", "statement", "ep_confidence", "ep_variance",
        "status", "invalidation_reason", "updated_at", "tags",
    } for item in items)
    assert all(item["status"] == "active" for item in items)

    sdk = _sdk(tmp_path, "seed")
    try:
        dry = seed_talking_points(sdk, dry_run=True)
        assert dry["dry_run"] is True and dry["created"] == 0
        assert len(dry["planned"]) == len(items)
        assert read_talking_points(sdk) == []

        first = seed_talking_points(sdk)
        assert first["created"] == len(items) and first["skipped"] == 0
        second = seed_talking_points(sdk)
        assert second["created"] == 0 and second["skipped"] == len(items)
        assert len(read_talking_points(sdk)) == len(items)
        events = sdk._get_proj().g.query(
            "MATCH (n:Point {pointKind: $kind}) RETURN count(n)",
            params={"kind": MARKETING_TALKING_POINT_KIND},
        ).result_set
        assert events[0][0] == len(items)

        with pytest.raises(TalkingPointScopeError):
            seed_talking_points(sdk, graph_id="foreign-graph")
    finally:
        sdk.close()


def test_d6_seed_refuses_restricted_visibility_and_reports_authoritative_counts(tmp_path):
    sdk = _sdk(tmp_path, "seed-visibility")
    try:
        first = seed_talking_points(sdk)
        assert first["created"] == 10 and first["skipped"] == 0
        sdk._get_proj().g.query(
            "MATCH (n:Point {talkingPointId:'tp-category-01'}) "
            "SET n.talkingPointStatus='retracted', n.status='retracted'",
        )
        with ep_visibility_scope(frozenset()), pytest.raises(TalkingPointScopeError):
            seed_talking_points(sdk)

        items = read_talking_points(sdk)
        assert len(items) == 10
        by_id = {item["talking_point_id"]: item for item in items}
        assert by_id["tp-category-01"]["status"] == "retracted"

        rerun = seed_talking_points(sdk)
        assert rerun["created"] == 0 and rerun["skipped"] == 10
        assert rerun["created_ids"] == []
        assert set(rerun["skipped_ids"]) == set(by_id)
    finally:
        sdk.close()

    # A pre-existing same-identity Point (no talkingPointId) is merged, not
    # minted: seed must report it skipped rather than falsely created.
    merged = _sdk(tmp_path, "seed-merged")
    try:
        fixture = load_seed_fixture()
        seed_first = fixture[0]
        merged.create_entity(
            "point", seed_first["statement"],
            pointKind=MARKETING_TALKING_POINT_KIND,
            key=f"seed:{seed_first['talking_point_id']}",
        )
        outcome = seed_talking_points(merged)
        assert outcome["created"] == len(fixture) - 1
        assert outcome["skipped"] == 1
        assert seed_first["talking_point_id"] in outcome["skipped_ids"]
    finally:
        merged.close()

def test_portfolio_read_mapping_filters_cursor_order_and_scope(tmp_path):
    sdk = _sdk(tmp_path, "portfolio")
    try:
        seed_talking_points(sdk)
        items = read_talking_points(sdk)
        assert len(items) == 10
        expected_keys = {
            "talking_point_id", "statement", "ep_confidence", "ep_variance",
            "status", "invalidation_reason", "updated_at", "tags",
        }
        assert all(set(item) == expected_keys for item in items)
        by_id = {item["talking_point_id"]: item for item in items}
        assert by_id["tp-category-01"]["ep_confidence"] == pytest.approx(0.86)
        assert by_id["tp-category-01"]["ep_variance"] == pytest.approx(0.028)
        assert by_id["tp-category-01"]["updated_at"] == "2026-12-20T09:00:00Z"
        assert by_id["tp-category-01"]["tags"] == ["category-architecture", "positioning"]
        assert by_id["tp-category-01"]["status"] == "active"
        assert by_id["tp-category-01"]["invalidation_reason"] is None
        # Deterministic (updated_at, talking_point_id) ordering.
        assert [(i["updated_at"], i["talking_point_id"]) for i in items] == sorted(
            (i["updated_at"], i["talking_point_id"]) for i in items
        )

        # Same-timestamp tie is broken by talking_point_id; invalidated mapping works.
        sdk.create_entity(
            "point", "Invalidated tie claim", pointKind=MARKETING_TALKING_POINT_KIND,
            talkingPointId="tp-zz-invalid",
            confidence=0.41, posterior_alpha=1.0, posterior_beta=1.44,
            talkingPointStatus="invalidated",
            invalidationReason="contradicted by new evidence",
            updatedAt="2026-12-23T08:45:00Z",
            updated_at="2026-12-23T08:45:00Z",
            createdAt="2026-12-23T08:45:00Z",
            status="live",
            tags=["invalidation", "category-architecture"],
        )
        sdk.create_entity(
            "point", "Retracted claim", pointKind=MARKETING_TALKING_POINT_KIND,
            talkingPointId="tp-retracted",
            confidence=0.2, posterior_alpha=0.4, posterior_beta=1.6,
            talkingPointStatus="retracted",
            invalidationReason="withdrawn",
            updatedAt="2026-12-26T00:00:00Z",
            updated_at="2026-12-26T00:00:00Z",
            createdAt="2026-12-26T00:00:00Z",
            status="retracted",
            tags=["retracted"],
        )

        since = poll_talking_points(sdk, since="2026-12-23T08:45:00Z")
        assert since["schema_version"] == TALKING_POINTS_SCHEMA_VERSION
        assert [i["talking_point_id"] for i in since["items"]] == [
            "tp-epistemic-03", "tp-zz-invalid", "tp-channel-01",
            "tp-channel-02", "tp-category-05", "tp-retracted",
        ]
        assert since["cursor"] == "2026-12-26T00:00:00Z"

        invalidated = read_talking_points(sdk, status="invalidated")
        assert [i["talking_point_id"] for i in invalidated] == ["tp-zz-invalid"]
        assert invalidated[0]["invalidation_reason"] == "contradicted by new evidence"
        assert invalidated[0]["status"] == "invalidated"

        retracted = read_talking_points(sdk, status=["retracted"])
        assert [i["talking_point_id"] for i in retracted] == ["tp-retracted"]
        assert retracted[0]["status"] == "retracted"
        assert retracted[0]["invalidation_reason"] == "withdrawn"

        tagged = read_talking_points(
            sdk, status="active", tags="category-architecture",
        )
        assert {i["talking_point_id"] for i in tagged} == {
            "tp-category-01", "tp-category-02", "tp-category-05",
        }
        assert read_talking_points(
            sdk, status="invalidated", tags=["category-architecture", "invalidation"],
        )[0]["talking_point_id"] == "tp-zz-invalid"

        for bad_cursor in (
            "not-a-timestamp", "2026-12-26", "2026-12-26T12:00:00",
            "2026-13-01T00:00:00Z", "2026-12-26 12:00:00Z", 123,
        ):
            with pytest.raises(InvalidCursorError):
                poll_talking_points(sdk, since=bad_cursor)
        with pytest.raises(ValueError):
            read_talking_points(sdk, status="bogus")

        # Existing SDK read layer still reaches the raw talking-point rows.
        listed = sdk._list_knowledge(
            kind="claim", point_kind=MARKETING_TALKING_POINT_KIND, limit=100,
            include_retracted=True,
        )
        assert listed["total"] == 12

        provider = KnowledgeProvider(sdk)
        assert isinstance(provider, KnowledgeProviderProtocol)
        env = provider.poll_talking_points(since="2026-12-25T00:00:00Z")
        assert env["schema_version"] == TALKING_POINTS_SCHEMA_VERSION
        assert [i["talking_point_id"] for i in env["items"]] == [
            "tp-category-05", "tp-retracted",
        ]

        # Foreign-marked node inside this graph's database is never leaked.
        foreign_id = sdk.create_entity(
            "point", "Foreign graph claim", pointKind=MARKETING_TALKING_POINT_KIND,
            talkingPointId="tp-foreign", confidence=0.5,
            posterior_alpha=2.0, posterior_beta=2.0,
            updatedAt="2026-12-26T01:00:00Z",
            updated_at="2026-12-26T01:00:00Z",
        )["node"]["id"]
        sdk._get_proj().g.query(
            "MATCH (n:Point {id: $id}) SET n.graphId = 'other-tenant'",
            params={"id": foreign_id},
        )
        assert "tp-foreign" not in {
            i["talking_point_id"] for i in read_talking_points(sdk)
        }

        # Explicit foreign graph_id crosses the scoped SDK and fails closed.
        with pytest.raises(TalkingPointScopeError):
            read_talking_points(sdk, graph_id="other-tenant")
    finally:
        sdk.close()

    # Separate graph handles never leak into each other.
    sdk_a = _sdk(tmp_path, "iso-a")
    sdk_b = _sdk(tmp_path, "iso-b")
    try:
        sdk_a.create_entity(
            "point", "Only A", pointKind=MARKETING_TALKING_POINT_KIND,
            talkingPointId="tp-only-a", confidence=0.6,
            posterior_alpha=3.0, posterior_beta=2.0,
            updatedAt="2026-12-26T02:00:00Z",
            updated_at="2026-12-26T02:00:00Z",
        )
        sdk_b.create_entity(
            "point", "Only B", pointKind=MARKETING_TALKING_POINT_KIND,
            talkingPointId="tp-only-b", confidence=0.6,
            posterior_alpha=3.0, posterior_beta=2.0,
            updatedAt="2026-12-26T02:00:00Z",
            updated_at="2026-12-26T02:00:00Z",
        )
        assert [i["talking_point_id"] for i in read_talking_points(sdk_a)] == ["tp-only-a"]
        assert [i["talking_point_id"] for i in read_talking_points(sdk_b)] == ["tp-only-b"]
    finally:
        sdk_a.close()
        sdk_b.close()

    # A namespace SDK resolves to the canonical graph it actually opens.
    ns_sdk = _sdk(tmp_path, "ns-scope", namespace="acme")
    try:
        canonical = ns_sdk._get_proj().graph_name
        assert canonical != "acme"
        assert resolve_graph_scope(ns_sdk) == canonical
        ns_sdk.create_entity(
            "point", "Scoped claim", pointKind=MARKETING_TALKING_POINT_KIND,
            talkingPointId="tp-scoped", confidence=0.6,
            posterior_alpha=3.0, posterior_beta=2.0,
            updatedAt="2026-12-26T07:00:00Z", updated_at="2026-12-26T07:00:00Z",
        )
        assert [
            i["talking_point_id"]
            for i in read_talking_points(ns_sdk, graph_id=canonical)
        ] == ["tp-scoped"]
        with pytest.raises(TalkingPointScopeError):
            read_talking_points(ns_sdk, graph_id="acme")
    finally:
        ns_sdk.close()


def test_talking_point_scope_rejects_unverified_or_disagreeing_wrapper(tmp_path):
    sdk = _sdk(tmp_path, "scope-wrapper", namespace="acme")
    try:
        seed_talking_points(sdk)
        real_g = sdk._get_proj().g
        canonical = sdk._get_proj().graph_name
        assert canonical != "acme"
        assert resolve_graph_scope(sdk) == canonical

        # A wrapper's declared graph_id must not stand in for the bound graph's
        # own identity — alone or paired with a caller graph_id.
        wrapper = SimpleNamespace(g=real_g, graph_id="foreign")
        with pytest.raises(TalkingPointScopeError):
            read_talking_points(wrapper, graph_id="foreign")
        with pytest.raises(TalkingPointScopeError):
            read_talking_points(wrapper)

        class _NoIdentityGraph:
            def ro_query(self, *_args, **_kwargs):
                raise AssertionError("must not query an unverified graph")

        unverifiable = SimpleNamespace(g=_NoIdentityGraph(), graph_id=canonical)
        with pytest.raises(TalkingPointScopeError):
            read_talking_points(unverifiable, graph_id=canonical)
        with pytest.raises(TalkingPointScopeError):
            read_talking_points(unverifiable)

        # Projection identity disagreeing with the bound handle fails closed.
        disagreeing = SimpleNamespace(
            _get_proj=lambda: SimpleNamespace(
                graph_name="claimed-graph", g=real_g,
            ),
        )
        assert resolve_graph_scope(disagreeing) is None
        with pytest.raises(TalkingPointScopeError):
            read_talking_points(disagreeing, graph_id="claimed-graph")
    finally:
        sdk.close()


def test_talking_point_lifecycle_visibility_and_robustness(tmp_path):
    sdk = _sdk(tmp_path, "lifecycle")
    try:
        seed_talking_points(sdk)
        cursor = poll_talking_points(sdk)["cursor"]

        def _node_id(tp_id: str) -> str:
            return sdk._get_proj().g.query(
                "MATCH (n:Point {talkingPointId:$tp}) RETURN n.id",
                params={"tp": tp_id},
            ).result_set[0][0]

        # Canonical EP state is authoritative over non-canonical ep_* props.
        ep_node = _node_id("tp-category-02")
        sdk._get_proj().g.query(
            "MATCH (n:Point {id:$id}) SET n.ep_confidence=0.99, "
            "n.ep_variance=0.001, n.confidence=0.2, "
            "n.posterior_alpha=2.0, n.posterior_beta=8.0",
            params={"id": ep_node},
        )
        row = {i["talking_point_id"]: i for i in read_talking_points(sdk)}["tp-category-02"]
        assert row["ep_confidence"] == pytest.approx(0.2)
        assert row["ep_variance"] == pytest.approx(2 * 8 / ((2 + 8) ** 2 * (2 + 8 + 1)))

        # Terminal 'outdated' status maps to invalidated, not active.
        sdk._get_proj().g.query(
            "MATCH (n:Point {id:$id}) SET n.status='outdated'",
            params={"id": ep_node},
        )
        row = {i["talking_point_id"]: i for i in read_talking_points(sdk)}["tp-category-02"]
        assert row["status"] == "invalidated"

        # A lifecycle transition after seeding advances the cursor.
        retract_node = _node_id("tp-category-03")
        sdk.update_knowledge(retract_node, valid_until="2026-12-27T00:00:00Z")
        polled = poll_talking_points(sdk, since=cursor, status="retracted")
        assert "tp-category-03" in {i["talking_point_id"] for i in polled["items"]}

        # Missing EP estimate is an explicit null, not a fabricated 0.5 / 1/12.
        bare_id = sdk.create_entity(
            "point", "Bare claim", pointKind=MARKETING_TALKING_POINT_KIND,
            talkingPointId="tp-bare",
            updatedAt="2026-12-26T03:00:00Z", updated_at="2026-12-26T03:00:00Z",
        )["node"]["id"]
        bare = {i["talking_point_id"]: i for i in read_talking_points(sdk)}["tp-bare"]
        assert bare["ep_confidence"] is None and bare["ep_variance"] is None

        # Caller EP-visibility scope is honored, including an empty (hide-all) scope.
        with ep_visibility_scope(frozenset({bare_id})):
            visible = read_talking_points(sdk)
        assert [i["talking_point_id"] for i in visible] == ["tp-bare"]
        with ep_visibility_scope(frozenset()):
            assert read_talking_points(sdk) == []

        # Blank status filter is ignored rather than matching nothing.
        assert len(read_talking_points(sdk, status="")) == len(read_talking_points(sdk))

        # Extreme-offset cursor is a typed error, not a raw OverflowError.
        with pytest.raises(InvalidCursorError):
            poll_talking_points(sdk, since="0001-01-01T00:00:00+01:00")

        # One corrupt stored timestamp is skipped rather than failing the whole read.
        sdk.create_entity(
            "point", "Corrupt stamp", pointKind=MARKETING_TALKING_POINT_KIND,
            talkingPointId="tp-corrupt",
            updatedAt="2026-12-26T04:00:00Z", updated_at="2026-12-26T04:00:00Z",
        )
        sdk._get_proj().g.query(
            "MATCH (n:Point {talkingPointId:'tp-corrupt'}) "
            "SET n.updatedAt='not-a-date', n.updated_at='not-a-date'",
        )
        ids = {i["talking_point_id"] for i in read_talking_points(sdk)}
        assert "tp-corrupt" not in ids and "tp-bare" in ids

        # Duplicate talkingPointId rows keep per-node visibility: an earlier
        # visible node with a hidden incident edge keeps its variance suppressed
        # even when a later visible node shares the same talkingPointId.
        dup_a = sdk.create_entity(
            "point", "Dup A", pointKind=MARKETING_TALKING_POINT_KIND,
            talkingPointId="tp-dup", confidence=0.7,
            posterior_alpha=7.0, posterior_beta=3.0,
            updatedAt="2026-12-26T05:00:00Z", updated_at="2026-12-26T05:00:00Z",
        )["node"]["id"]
        dup_hidden = sdk.create_entity(
            "point", "Dup hidden peer", pointKind=MARKETING_TALKING_POINT_KIND,
            talkingPointId="tp-hidden-peer", confidence=0.5,
            posterior_alpha=1.0, posterior_beta=1.0,
            updatedAt="2026-12-26T05:00:00Z", updated_at="2026-12-26T05:00:00Z",
        )["node"]["id"]
        # Hidden peer supports the visible node (visible node receives flow).
        sdk.link_entities("supports", dup_hidden, dup_a)
        dup_d = sdk.create_entity(
            "point", "Dup D", pointKind=MARKETING_TALKING_POINT_KIND,
            talkingPointId="tp-dup", confidence=0.6,
            posterior_alpha=6.0, posterior_beta=4.0,
            updatedAt="2026-12-26T06:00:00Z", updated_at="2026-12-26T06:00:00Z",
        )["node"]["id"]
        with ep_visibility_scope(frozenset({dup_a, dup_d})):
            dup_rows = [
                i for i in read_talking_points(sdk)
                if i["talking_point_id"] == "tp-dup"
            ]
        by_stamp = {i["updated_at"]: i for i in dup_rows}
        assert len(dup_rows) == 2
        assert by_stamp["2026-12-26T05:00:00Z"]["ep_variance"] is None
        assert by_stamp["2026-12-26T06:00:00Z"]["ep_variance"] is not None
    finally:
        sdk.close()


def test_selfhost_rest_talking_points_route_uses_contract(tmp_path, monkeypatch):
    from fastapi import HTTPException

    from tortoise import selfhost_api

    sdk = _sdk(tmp_path, "rest")
    close_calls: list[int] = []
    real_close = sdk.close

    def _counting_close() -> None:
        close_calls.append(1)
        real_close()

    monkeypatch.setattr(sdk, "close", _counting_close)
    try:
        seed_talking_points(sdk)
        monkeypatch.setattr(selfhost_api, "_sdk", lambda: sdk)
        body = asyncio.run(selfhost_api.list_talking_points(tag="category-architecture"))
        assert close_calls
        assert body["schema_version"] == TALKING_POINTS_SCHEMA_VERSION
        assert body["count"] == 3
        with pytest.raises(HTTPException) as exc:
            asyncio.run(selfhost_api.list_talking_points(since="not-iso"))
        assert exc.value.status_code == 400
        with pytest.raises(HTTPException) as exc:
            asyncio.run(selfhost_api.list_talking_points(status="bogus"))
        assert exc.value.status_code == 400
    finally:
        real_close()


def test_hosted_rest_talking_points_route_uses_contract(tmp_path, monkeypatch):
    from fastapi import HTTPException

    import tortoise.hosted_api as hosted_api

    monkeypatch.delenv("TORTOISE_RECORD_SERVE", raising=False)
    sdk = _sdk(tmp_path, "hosted-rest")
    close_calls: list[int] = []
    real_close = sdk.close

    def _counting_close() -> None:
        close_calls.append(1)
        real_close()

    monkeypatch.setattr(sdk, "close", _counting_close)
    try:
        seed_talking_points(sdk)
        offload_kwargs: dict = {}

        async def _fake_offload(org, **kwargs):
            offload_kwargs.update(kwargs)
            return sdk

        monkeypatch.setattr(hosted_api, "_data_sdk_offloaded", _fake_offload)
        body = asyncio.run(
            hosted_api.list_talking_points(org={}, tag="category-architecture"),
        )
        assert offload_kwargs.get("attach_projection") is True
        assert close_calls
        assert body["schema_version"] == TALKING_POINTS_SCHEMA_VERSION
        assert body["count"] == 3
        active = asyncio.run(
            hosted_api.list_talking_points(
                org={}, status="active", tag="category-architecture",
            ),
        )
        assert active["count"] == 3
        with pytest.raises(HTTPException) as exc:
            asyncio.run(hosted_api.list_talking_points(org={}, since="not-iso"))
        assert exc.value.status_code == 400
        with pytest.raises(HTTPException) as exc:
            asyncio.run(hosted_api.list_talking_points(org={}, status="bogus"))
        assert exc.value.status_code == 400
        with pytest.raises(HTTPException) as exc:
            asyncio.run(hosted_api.list_talking_points(
                org={"legacy_full_access": False, "key_id": "k1",
                     "scopes": ["points:read"]},
                tag="category-architecture",
            ))
        assert exc.value.status_code == 403

        async def _open_fails(org, **kwargs):
            raise hosted_api._ProjectionOpenError("store will not open")

        monkeypatch.setattr(hosted_api, "_data_sdk_offloaded", _open_fails)
        with pytest.raises(HTTPException) as exc:
            asyncio.run(hosted_api.list_talking_points(org={}))
        assert exc.value.status_code == 503
        assert exc.value.detail["error_code"] == "graph_unavailable"
    finally:
        real_close()


def test_rest_talking_points_routes_reject_mismatched_graph_id(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import tortoise.hosted_api as hosted_api
    from tortoise import selfhost_api

    sdk = _sdk(tmp_path, "rest-graph-id")
    real_close = sdk.close
    try:
        seed_talking_points(sdk)
        scope = resolve_graph_scope(sdk)
        assert scope
        monkeypatch.setattr(sdk, "close", lambda: None)

        # Registered selfhost ASGI route.
        monkeypatch.setattr(selfhost_api, "_sdk", lambda: sdk)
        monkeypatch.delenv("TORTOISE_API_KEY", raising=False)
        selfhost_app = FastAPI()
        selfhost_app.include_router(selfhost_api.router)
        sh = TestClient(selfhost_app)
        assert sh.get("/v1/talking-points").status_code == 200
        assert sh.get(
            "/v1/talking-points", params={"graph_id": scope},
        ).json()["count"] == 10
        r = sh.get("/v1/talking-points", params={"graph_id": "foreign"})
        assert r.status_code == 403 and "items" not in r.json()
        r = sh.get("/v1/talking-points?graph_id=")
        assert r.status_code == 400 and "items" not in r.json()

        # Registered hosted ASGI route.
        prev = dict(hosted_api.app.dependency_overrides)
        hosted_api.app.dependency_overrides[hosted_api.get_current_org_gated] = (
            lambda: {}
        )

        async def _fake_offload(_org, *, attach_projection=False):
            return sdk

        monkeypatch.setattr(hosted_api, "_data_sdk_offloaded", _fake_offload)
        try:
            hc = TestClient(hosted_api.app)
            assert hc.get("/v1/talking-points").status_code == 200
            assert hc.get(
                "/v1/talking-points", params={"graph_id": scope},
            ).json()["count"] == 10
            r = hc.get("/v1/talking-points", params={"graph_id": "foreign"})
            assert r.status_code == 403 and "items" not in r.json()
            r = hc.get("/v1/talking-points?graph_id=")
            assert r.status_code == 400 and "items" not in r.json()
        finally:
            hosted_api.app.dependency_overrides.clear()
            hosted_api.app.dependency_overrides.update(prev)
    finally:
        real_close()


# ── OutcomeSink contract ────────────────────────────────────────────────────

def test_outcome_sink_valid_ingestion_idempotency_and_graph_reading(tmp_path):
    payload = _valid_outcome_payload()
    normalized = validate_outcome_sink_payload(payload)
    assert normalized == payload
    nullable_tier = dict(payload, tier=None)
    assert validate_outcome_sink_payload(nullable_tier)["tier"] is None

    sdk = _sdk(tmp_path, "sink")
    try:
        scope = resolve_graph_scope(sdk)
        assert scope
        sink = OutcomeSink(
            graph_id=scope, sdk=sdk, store_path=tmp_path / "sink.sqlite",
        )
        first = sink.ingest(payload)
        assert first["accepted"] is True and first["duplicate"] is False
        assert first["status"] == "accepted"
        assert sink.count == 1
        assert len(_event_rows(sdk)) == 1

        second = sink.ingest(payload)
        assert second["accepted"] is False and second["duplicate"] is True
        assert second["event_id"] == first["event_id"]
        assert sink.count == 1
        assert len(_event_rows(sdk)) == 1

        # Different metrics window is a distinct snapshot (same receipt).
        other_window = _valid_outcome_payload()
        other_window["metrics_snapshot"]["window"] = "72h"
        third = sink.ingest(other_window)
        assert third["accepted"] is True and sink.count == 2
        assert len(_event_rows(sdk)) == 2

        # A fresh sink against the same SDK still dedupes from the graph event.
        fresh = OutcomeSink(graph_id=scope, sdk=sdk)
        assert fresh.ingest(payload)["duplicate"] is True
        assert len(_event_rows(sdk)) == 2

        # SDK-named scope is honoured, and a foreign graph_id fails closed.
        auto = OutcomeSink(sdk=sdk)
        auto_result = auto.ingest(payload)
        assert auto_result["duplicate"] is True
        assert auto_result["graph_id"] == scope
        with pytest.raises(OutcomeSinkScopeError):
            OutcomeSink(graph_id="other-graph", sdk=sdk).ingest(payload)

        # Same key with changed metrics is a conflict, not a silent drop.
        changed = _valid_outcome_payload()
        changed["metrics_snapshot"]["likes"] = 999
        with pytest.raises(OutcomeSinkConflictError):
            fresh.ingest(changed)

        # Concurrent ingestion of one key accepts exactly once and calls writer once.
        import threading
        import time

        calls: list[dict] = []

        def _writer(p: dict) -> None:
            calls.append(p)
            time.sleep(0.05)

        race_payload = _valid_outcome_payload()
        race_payload["receipt_id"] = "receipt-race"
        race_sink = OutcomeSink(
            graph_id=scope, sdk=sdk, writer=_writer,
            store_path=tmp_path / "race.sqlite",
        )
        results: list[dict] = []
        threads = [
            threading.Thread(target=lambda: results.append(race_sink.ingest(race_payload)))
            for _ in range(2)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert len(calls) == 1
        assert sorted(r["accepted"] for r in results) == [False, True]
    finally:
        sdk.close()

    # Key includes graph_id and receipt_id + window (durable SQLite ledger).
    store = tmp_path / "ledger.sqlite"
    sink = OutcomeSink(store_path=store)
    assert sink.ingest(payload, graph_id="graph-a")["accepted"] is True
    assert sink.ingest(payload, graph_id="graph-a")["duplicate"] is True
    assert sink.ingest(payload, graph_id="graph-b")["accepted"] is True
    assert sink.count == 2
    assert sink.stored_keys() == [
        ("graph-a", "receipt-001", "24h"),
        ("graph-b", "receipt-001", "24h"),
    ]
    with pytest.raises(OutcomeSinkScopeError):
        OutcomeSink(graph_id="graph-a").ingest(payload, graph_id="graph-b")


def test_outcome_sink_lookup_failure_never_overwrites_accepted_outcome(tmp_path):
    sdk = _sdk(tmp_path, "sink-lookup")
    try:
        scope = resolve_graph_scope(sdk)
        assert scope
        payload = _valid_outcome_payload()
        ledger = tmp_path / "lookup.sqlite"
        first = OutcomeSink(
            graph_id=scope, sdk=sdk, store_path=ledger,
        ).ingest(payload)
        assert first["accepted"] is True

        changed = _valid_outcome_payload()
        changed["metrics_snapshot"]["likes"] = 999

        class _ReadFailingGraph:
            def ro_query(self, *_args, **_kwargs):
                raise RuntimeError("read unavailable")

        class _WrapperSDK:
            def __init__(self, inner, graph_name, graph):
                self._inner = inner
                self._graph_name = graph_name
                self._graph = graph

            @property
            def _record_tenant(self):
                return self._inner._record_tenant

            def _pg_record_scope(self):
                return self._inner._pg_record_scope()

            def _get_proj(self):
                return SimpleNamespace(
                    graph_name=self._graph_name, g=self._graph,
                )

            def create_entity(self, *args, **kwargs):
                return self._inner.create_entity(*args, **kwargs)

        writer_calls: list[dict] = []
        failing_sink = OutcomeSink(
            graph_id=scope,
            sdk=_WrapperSDK(
                sdk, sdk._get_proj().graph_name, _ReadFailingGraph(),
            ),
            writer=writer_calls.append,
        )
        with pytest.raises(RuntimeError, match="read unavailable"):
            failing_sink.ingest(changed)
        assert writer_calls == []
        likes_rows = sdk._get_proj().g.query(
            "MATCH (e:Event {outcomeSinkKey: $k}) RETURN e.likes",
            params={"k": first["key"]},
        ).result_set
        assert likes_rows[0][0] == 42
        with sqlite3.connect(ledger) as conn:
            stored = conn.execute(
                "SELECT payload_json FROM outcome_sink_receipts",
            ).fetchone()
        assert json.loads(stored[0])["metrics_snapshot"]["likes"] == 42

        # A successful lookup returning zero rows is still genuine absence: a
        # fresh receipt through a graph-only sink is accepted and written once.
        class _EmptyResult:
            def __init__(self) -> None:
                self.result_set: list = []

        class _EmptyGraph:
            def ro_query(self, *_args, **_kwargs):
                return _EmptyResult()

        empty_writer_calls: list[dict] = []
        fresh_payload = _valid_outcome_payload()
        fresh_payload["receipt_id"] = "receipt-fresh"
        fresh_sink = OutcomeSink(
            graph_id=scope,
            sdk=_WrapperSDK(sdk, sdk._get_proj().graph_name, _EmptyGraph()),
            writer=empty_writer_calls.append,
        )
        fresh_result = fresh_sink.ingest(fresh_payload)
        assert fresh_result["accepted"] is True
        assert len(empty_writer_calls) == 1
        assert len(_event_rows(sdk)) == 2
    finally:
        sdk.close()


_TP_LIST_FIELDS = (
    "draft_tps", "final_tps", "added_tps", "removed_tps", "retained_tps",
)


def _mutate_writer_payload(data: dict) -> None:
    data["metrics_snapshot"]["likes"] = -1
    for field in _TP_LIST_FIELDS:
        data[field].clear()
        data[field].append("mutated-tp")


def test_outcome_sink_writer_mutation_cannot_corrupt_graph_payload(tmp_path):
    sdk = _sdk(tmp_path, "writer-graph-mutation")
    try:
        scope = resolve_graph_scope(sdk)
        assert scope
        payload = _valid_outcome_payload()
        snapshot = json.loads(json.dumps(payload))
        writer_calls: list[dict] = []

        def _writer(data: dict) -> None:
            writer_calls.append(data)
            _mutate_writer_payload(data)

        sink = OutcomeSink(graph_id=scope, sdk=sdk, writer=_writer)
        first = sink.ingest(payload)
        assert first["accepted"] is True
        assert len(writer_calls) == 1
        assert payload == snapshot
        assert writer_calls[0]["metrics_snapshot"]["likes"] == -1
        assert writer_calls[0]["draft_tps"] == ["mutated-tp"]

        rows = sdk._get_proj().g.query(
            "MATCH (e:Event {outcomeSinkKey: $k}) RETURN e.likes, "
            "e.draftTps, e.finalTps, e.addedTps, e.removedTps, e.retainedTps",
            params={"k": first["key"]},
        ).result_set
        assert rows[0][0] == 42
        for idx, field in enumerate(_TP_LIST_FIELDS, start=1):
            assert json.loads(rows[0][idx]) == snapshot[field]

        retry = sink.ingest(payload)
        assert retry["status"] == "duplicate"
        assert retry["accepted"] is False
    finally:
        sdk.close()


def test_outcome_sink_writer_mutation_cannot_corrupt_sqlite_ledger(tmp_path):
    store = tmp_path / "writer-mutation.sqlite"
    payload = _valid_outcome_payload()
    snapshot = json.loads(json.dumps(payload))
    writer_calls: list[dict] = []

    def _writer(data: dict) -> None:
        writer_calls.append(data)
        _mutate_writer_payload(data)

    sink = OutcomeSink(
        graph_id="graph-ledger", store_path=store, writer=_writer,
    )
    first = sink.ingest(payload)
    assert first["accepted"] is True
    assert len(writer_calls) == 1
    assert payload == snapshot
    assert writer_calls[0]["metrics_snapshot"]["likes"] == -1

    with sqlite3.connect(store) as conn:
        row = conn.execute(
            "SELECT payload_json FROM outcome_sink_receipts",
        ).fetchone()
    stored = json.loads(row[0])
    assert stored["metrics_snapshot"]["likes"] == 42
    for field in _TP_LIST_FIELDS:
        assert stored[field] == snapshot[field]

    retry = sink.ingest(payload)
    assert retry["status"] == "duplicate"
    assert retry["accepted"] is False


@pytest.mark.parametrize(
    "raw_key",
    ["body", "post_body", "post_text", "reply_text", "raw_text",
     "scraped_feed", "competitor_posts"],
)
def test_outcome_sink_d4_refuses_raw_corpus_with_zero_writes(tmp_path, raw_key):
    sdk = _sdk(tmp_path, f"d4-{raw_key}")
    try:
        store = tmp_path / f"d4-{raw_key}.sqlite"
        sink = OutcomeSink(graph_id="graph-1", sdk=sdk, store_path=store)
        payload = _valid_outcome_payload()
        payload[raw_key] = "raw daily corpus text"
        with pytest.raises(D4RawCorpusRefusal) as exc:
            sink.ingest(payload)
        assert exc.value.code == "d4_raw_corpus_refused"
        assert exc.value.field == f"payload.{raw_key}"
        assert sink.count == 0
        assert not store.exists()
        assert _event_rows(sdk) == []
    finally:
        sdk.close()


def test_outcome_sink_refuses_unknown_keys_and_nested_raw_with_zero_writes(tmp_path):
    sdk = _sdk(tmp_path, "unknown")
    try:
        stderr_store = tmp_path / "unknown.sqlite"
        sink = OutcomeSink(graph_id="graph-1", sdk=sdk, store_path=stderr_store)

        payload = _valid_outcome_payload()
        payload["unexpected_field"] = "value"
        with pytest.raises(OutcomeSinkValidationError) as exc:
            sink.ingest(payload)
        assert exc.value.field == "payload.unexpected_field"
        assert isinstance(exc.value, OutcomeSinkRefusal)

        nested = _valid_outcome_payload()
        nested["metrics_snapshot"]["raw_text"] = "scraped"
        with pytest.raises(D4RawCorpusRefusal):
            sink.ingest(nested)

        nested_unknown = _valid_outcome_payload()
        nested_unknown["metrics_snapshot"]["extra_metric"] = 1
        with pytest.raises(OutcomeSinkValidationError):
            sink.ingest(nested_unknown)

        assert sink.count == 0
        assert not stderr_store.exists()
        assert _event_rows(sdk) == []
        assert {"body", "post_body", "post_text", "reply_text", "raw_text",
                "scraped_feed", "competitor_posts"} <= FORBIDDEN_RAW_CORPUS_KEYS
    finally:
        sdk.close()


@pytest.mark.parametrize(
    "mutation",
    [
        lambda p: p.update(schema_version="dmeer.outcome_sink.v2"),
        lambda p: p.update(platform="facebook"),
        lambda p: p.update(artifact_kind="quote"),
        lambda p: p.update(format="video"),
        lambda p: p.update(edit_classification="rewritten"),
        lambda p: p.update(tier="cold_outreach"),
        lambda p: p.update(edit_distance=1.2),
        lambda p: p.update(edit_distance=-0.01),
        lambda p: p.update(edit_distance=True),
        lambda p: p.update(edit_distance=float("nan")),
        lambda p: p.update(edit_distance=float("inf")),
        lambda p: p.update(published_at="2026-12-26"),
        lambda p: p.update(published_at="not-a-timestamp"),
        lambda p: p.update(published_at="2026-12-26T12:00:00"),
        lambda p: p.update(draft_tps="tp-1"),
        lambda p: p.update(final_tps=[1]),
        lambda p: p.update(added_tps=["tp-category-01", "tp-category-03"]),
        lambda p: p.update(removed_tps=["tp-category-21"]),
        lambda p: p.update(retained_tps=["tp-category-01", "tp-category-01"]),
        lambda p: p["metrics_snapshot"].update(window="48h"),
        lambda p: p["metrics_snapshot"].update(impressions=-1),
        lambda p: p["metrics_snapshot"].update(likes=1.0),
        lambda p: p["metrics_snapshot"].update(replies=True),
        lambda p: p["metrics_snapshot"].update(reposts="10"),
        lambda p: p["metrics_snapshot"].pop("saves"),
        lambda p: p.pop("receipt_id"),
    ],
)
def test_outcome_sink_rejects_invalid_schema_enum_range_and_timestamps(mutation):
    payload = _valid_outcome_payload()
    mutation(payload)
    with pytest.raises(OutcomeSinkValidationError):
        validate_outcome_sink_payload(payload)


def test_talking_points_allowed_scope_ids_accepts_verified_alias_and_rejects_foreign_and_invalid(
    tmp_path,
):
    sdk = _sdk(tmp_path, "allowed-scopes", namespace="org_o1_g_0123456789abcdef")
    try:
        seed_talking_points(sdk)
        scope = resolve_graph_scope(sdk)
        assert scope

        # Stamp three seeded nodes: canonical scope, verified public alias, foreign ID.
        rows = sdk._get_proj().g.query(
            "MATCH (n:Point) WHERE n.pointKind = $k RETURN n.talkingPointId ORDER BY n.talkingPointId LIMIT 3",
            params={"k": MARKETING_TALKING_POINT_KIND},
        ).result_set
        tp_canon, tp_public, tp_foreign = (r[0] for r in rows)
        for tid, gid in (
            (tp_canon, scope),
            (tp_public, "g_public_01"),
            (tp_foreign, "g_foreign"),
        ):
            sdk._get_proj().g.query(
                "MATCH (n:Point {talkingPointId: $tid}) SET n.graph_id = $gid",
                params={"tid": tid, "gid": gid},
            )

        default_ids = {i["talking_point_id"] for i in read_talking_points(sdk)}
        assert tp_canon in default_ids
        assert tp_public not in default_ids
        assert tp_foreign not in default_ids

        aliased_ids = {
            i["talking_point_id"]
            for i in read_talking_points(sdk, allowed_scope_ids={scope, "g_public_01"})
        }
        assert tp_canon in aliased_ids
        assert tp_public in aliased_ids
        assert tp_foreign not in aliased_ids

        polled = poll_talking_points(sdk, allowed_scope_ids={scope, "g_public_01"})
        polled_ids = {i["talking_point_id"] for i in polled["items"]}
        assert tp_canon in polled_ids
        assert tp_public in polled_ids
        assert tp_foreign not in polled_ids

        for bad_allowed in ("g_public_01", [""], ["  "], [123]):
            with pytest.raises(TalkingPointScopeError):
                read_talking_points(sdk, allowed_scope_ids=bad_allowed)  # type: ignore[arg-type]
    finally:
        sdk.close()


def _exempt_from_uri_redirect(monkeypatch) -> None:
    """Add this module's stem to TORTOISE_TEST_NO_REDIRECT (#18046).

    Epic #1647's docker-lane redirect rewrites an explicit ``graph_name``
    onto a session+path-hashed ``test_graph_<hex>`` name whenever
    ``TORTOISE_DB_URI`` is in the ambient env — which every CI shard and
    ``tools/test_lane.py`` export. The hosted public-``graph_id`` contract
    below is ABOUT the literal canonical namespace ``org_<org_id>_g_<hex>``
    binding a credential, so that rewrite makes the assertions a fiction.
    ``TORTOISE_TEST_NO_REDIRECT`` is the documented seam
    (``tests/test_org_graph_open_tripwire.py``); it is read at construction
    time, so this must run before any SDK is built.
    """
    stems = {s.strip() for s in
             os.environ.get("TORTOISE_TEST_NO_REDIRECT", "").split(",")
             if s.strip()}
    stems.add(Path(__file__).stem)
    monkeypatch.setenv("TORTOISE_TEST_NO_REDIRECT", ",".join(sorted(stems)))


def test_hosted_and_selfhost_talking_points_public_graph_id_and_sanitized_403(
    tmp_path, monkeypatch,
):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import tortoise.hosted_api as hosted_api
    import tortoise.supabase_control as supabase_control
    import tortoise.talking_points as tp
    from tortoise import selfhost_api

    _exempt_from_uri_redirect(monkeypatch)
    monkeypatch.delenv("TORTOISE_RECORD_SERVE", raising=False)

    org_id = "o1"
    pub_gid = "g_0123456789abcdef"
    canon_ns = f"org_{org_id}_{pub_gid}"
    stale_ns = f"org_{org_id}_g_stale"

    base = tmp_path / "hosted-tp"
    base.mkdir(parents=True, exist_ok=True)
    sdk = TortoiseSDK(
        str(base / "graph.db"),
        graph_name=canon_ns,
        event_log_path=str(base / "events.jsonl"),
    )
    stale_sdk = TortoiseSDK(
        str(base / "stale.db"),
        graph_name=stale_ns,
        event_log_path=str(base / "stale-events.jsonl"),
    )
    real_close = sdk.close
    real_stale_close = stale_sdk.close
    close_calls: list[str] = []

    def _track_close(label: str) -> None:
        close_calls.append(label)

    try:
        seed_talking_points(sdk)
        assert resolve_graph_scope(sdk) == canon_ns
        assert resolve_graph_scope(stale_sdk) == stale_ns
        monkeypatch.setattr(sdk, "close", lambda: _track_close("main"))
        monkeypatch.setattr(stale_sdk, "close", lambda: _track_close("stale"))
        monkeypatch.setattr(supabase_control, "is_supabase_enabled", lambda: True)

        # Verify OpenAPI schema retains the declared graph_id parameter.
        get_params = [
            p["name"]
            for p in hosted_api.app.openapi()["paths"]["/v1/talking-points"]["get"]["parameters"]
        ]
        assert "graph_id" in get_params

        # Self-hosted GET /v1/talking-points sanitizes 403 error detail.
        monkeypatch.setattr(selfhost_api, "_sdk", lambda: sdk)
        monkeypatch.delenv("TORTOISE_API_KEY", raising=False)
        selfhost_app = FastAPI()
        selfhost_app.include_router(selfhost_api.router)
        sh = TestClient(selfhost_app)
        sh_403 = sh.get("/v1/talking-points", params={"graph_id": "foreign"})
        assert sh_403.status_code == 403
        assert sh_403.json()["detail"] == "Graph scope does not match the authorized graph."
        assert canon_ns not in sh_403.text

        # Hosted allow tests: graph-bound and org-wide promoted default credentials.
        bound_org = {
            "org_id": org_id,
            "graph_id": pub_gid,
            "graph_namespace": canon_ns,
            "scopes": ["graphs:read"],
            "legacy_full_access": True,
        }
        org_wide_org = {
            "org_id": org_id,
            "default_graph_id": pub_gid,
            "graph_namespace": canon_ns,
            "scopes": ["graphs:read"],
            "legacy_full_access": True,
        }
        sentinel_org = {
            "org_id": org_id,
            "default_graph_id": "default",
            "graph_namespace": canon_ns,
            "scopes": ["graphs:read"],
            "legacy_full_access": True,
        }

        poll_calls: list[dict] = []
        real_poll = tp.poll_talking_points

        def _spy_poll(target_sdk, **kwargs):
            poll_calls.append(dict(kwargs))
            return real_poll(target_sdk, **kwargs)

        monkeypatch.setattr(tp, "poll_talking_points", _spy_poll)

        current_org: dict = {"value": bound_org}
        current_sdk: dict = {"value": sdk}
        prev = dict(hosted_api.app.dependency_overrides)
        hosted_api.app.dependency_overrides[hosted_api.get_current_org_gated] = (
            lambda: current_org["value"]
        )

        async def _fake_offload(_org, *, attach_projection=False):
            return current_sdk["value"]

        monkeypatch.setattr(hosted_api, "_data_sdk_offloaded", _fake_offload)
        try:
            hc = TestClient(hosted_api.app)

            # Graph-bound canonical + public alias return identical envelope and pass canonical scope.
            sdk._record_tenant = (org_id, pub_gid)
            canon_resp = hc.get("/v1/talking-points", params={"graph_id": canon_ns})
            assert canon_resp.status_code == 200
            canon_body = canon_resp.json()
            assert "graph_id" not in canon_body

            poll_calls.clear()
            pub_resp = hc.get("/v1/talking-points", params={"graph_id": pub_gid})
            assert pub_resp.status_code == 200
            pub_body = pub_resp.json()
            assert pub_body["items"] == canon_body["items"]
            assert pub_body["count"] == canon_body["count"]
            assert pub_body["cursor"] == canon_body["cursor"]
            assert poll_calls[-1]["graph_id"] == canon_ns
            assert poll_calls[-1]["allowed_scope_ids"] == frozenset({canon_ns, pub_gid})

            # Org-wide promoted default credential accepts its verified public default_graph_id.
            current_org["value"] = org_wide_org
            poll_calls.clear()
            ow_resp = hc.get("/v1/talking-points", params={"graph_id": pub_gid})
            assert ow_resp.status_code == 200
            assert ow_resp.json()["items"] == canon_body["items"]
            assert ow_resp.json()["count"] == canon_body["count"]
            assert poll_calls[-1]["graph_id"] == canon_ns
            assert poll_calls[-1]["allowed_scope_ids"] == frozenset({canon_ns, pub_gid})

            # Literal "default" sentinel is never admitted as a public alias.
            current_org["value"] = sentinel_org
            sdk._record_tenant = None
            close_calls.clear()
            r_sent = hc.get("/v1/talking-points", params={"graph_id": "default"})
            assert r_sent.status_code == 403
            assert r_sent.json()["detail"] == "Graph scope does not match the authorized graph."
            assert "org_o1" not in r_sent.text
            assert close_calls == ["main"]

            # Repeated ?graph_id= returns HTTP 400.
            current_org["value"] = bound_org
            sdk._record_tenant = (org_id, pub_gid)
            r_rep = hc.get("/v1/talking-points?graph_id=a&graph_id=b")
            assert r_rep.status_code == 400

            # Isolated deny 1: foreign graph_id (matching ns and tenant).
            close_calls.clear()
            r_foreign = hc.get("/v1/talking-points", params={"graph_id": "g_foreign_9999"})
            assert r_foreign.status_code == 403
            assert r_foreign.json()["detail"] == "Graph scope does not match the authorized graph."
            assert "org_o1" not in r_foreign.text
            assert close_calls == ["main"]

            # Isolated deny 2: stale SDK (ns_matches=False; matching tenant & expected_tenant[1]).
            stale_sdk._record_tenant = (org_id, pub_gid)
            current_sdk["value"] = stale_sdk
            close_calls.clear()
            r_stale = hc.get("/v1/talking-points", params={"graph_id": pub_gid})
            assert r_stale.status_code == 403
            assert r_stale.json()["detail"] == "Graph scope does not match the authorized graph."
            assert "org_o1" not in r_stale.text
            assert close_calls == ["stale"]

            # Isolated deny 3: unbound SDK (_record_tenant is None while expected_tenant is non-None; matching ns).
            current_sdk["value"] = sdk
            sdk._record_tenant = None
            close_calls.clear()
            r_unbound = hc.get("/v1/talking-points", params={"graph_id": pub_gid})
            assert r_unbound.status_code == 403
            assert r_unbound.json()["detail"] == "Graph scope does not match the authorized graph."
            assert "org_o1" not in r_unbound.text
            assert close_calls == ["main"]

            # Isolated deny 4: mismatched tenant (matching ns).
            sdk._record_tenant = ("o2", "g_other")
            close_calls.clear()
            r_mismatch = hc.get("/v1/talking-points", params={"graph_id": pub_gid})
            assert r_mismatch.status_code == 403
            assert r_mismatch.json()["detail"] == "Graph scope does not match the authorized graph."
            assert "org_o1" not in r_mismatch.text
            assert close_calls == ["main"]

            # Isolated deny 5: namespace-carrying TalkingPointScopeError (talking_points.py:439-441)
            # proves hosted GET 403 sanitizes internal namespace strings.
            sdk._record_tenant = (org_id, pub_gid)
            bad_wrapper = SimpleNamespace(
                _get_proj=sdk._get_proj,
                graph_id="g_declared_mismatch",
                _record_tenant=(org_id, pub_gid),
                close=lambda: _track_close("wrapper"),
            )
            current_sdk["value"] = bad_wrapper
            close_calls.clear()
            r_leak = hc.get("/v1/talking-points")
            assert r_leak.status_code == 403
            assert r_leak.json()["detail"] == "Graph scope does not match the authorized graph."
            assert "org_o1" not in r_leak.text
            assert close_calls == ["wrapper"]
        finally:
            hosted_api.app.dependency_overrides.clear()
            hosted_api.app.dependency_overrides.update(prev)
    finally:
        real_close()
        real_stale_close()


def _tp_record_row(
    node_key: str,
    tp_id: str,
    statement: str,
    *,
    updated_at: str = "2027-01-01T12:00:00+00:00",
    point_kind: str | None = "marketing:talkingPoint",
    kind_concept_id: str | None = None,
    props_extra: dict | None = None,
    status: str = "active",
    tags: list[str] | None = None,
    ep_variance: float | None = None,
    graph_id_prop: str | None = None,
) -> dict:
    from tortoise.record_projection import table_columns

    props: dict = {
        "talking_point_id": tp_id,
        "statement": statement,
        "ep_confidence": 0.72,
    }
    if ep_variance is not None:
        props["ep_variance"] = ep_variance
    if graph_id_prop is not None:
        props["graphId"] = graph_id_prop
    if props_extra:
        props.update(props_extra)
    row = dict.fromkeys(table_columns()["point"])
    row.update(
        {
            "org_id": "o1",
            "graph_id": "g_0123456789abcdef",
            "node_key": node_key,
            "id": node_key,
            "content": statement,
            "point_kind": point_kind,
            "kind_concept_id": kind_concept_id,
            "status": status,
            "tags": list(tags) if tags is not None else ["distilled"],
            "outdated": False,
            "is_operator": False,
            "op_type": None,
            "created_at": updated_at,
            "updated_at": updated_at,
            "ingested_at": updated_at,
            "props": props,
        }
    )
    return row


def _tp_projected_props(
    node_key: str,
    tp_id: str,
    statement: str,
    *,
    updated_at: str = "2027-01-01T12:00:00+00:00",
    point_kind: str | None = "marketing:talkingPoint",
    status: str = "active",
    tags: list[str] | None = None,
    ep_variance: float | None = None,
    graph_id_prop: str | None = None,
    props_extra: dict | None = None,
) -> dict:
    row = _tp_record_row(
        node_key,
        tp_id,
        statement,
        updated_at=updated_at,
        point_kind=point_kind,
        status=status,
        tags=tags,
        ep_variance=ep_variance,
        graph_id_prop=graph_id_prop,
        props_extra=props_extra,
    )
    projected = dict(row["props"])
    projected.setdefault("id", node_key)
    projected.setdefault("status", status)
    projected.setdefault("tags", list(tags) if tags is not None else ["distilled"])
    projected.setdefault("content", statement)
    projected.setdefault("updatedAt", updated_at)
    projected.setdefault("updated_at", updated_at)
    if point_kind is not None:
        projected["pointKind"] = point_kind
    return projected


def _make_fake_record_conn(
    rows: list[dict],
    events: list[str],
    sql_log: list[tuple[str, tuple]],
):
    class _FakeCur:
        description = None

        def __init__(self) -> None:
            self._result: list[dict] = []

        def execute(self, sql: str, params=()) -> None:
            sql_log.append((sql, tuple(params)))
            if "SELECT count(*)" in sql:
                self._result = [{"n": len(rows)}]
            elif "FROM public.point p" in sql:
                self._result = list(rows)
            else:
                self._result = []

        def fetchall(self) -> list[dict]:
            return list(self._result)

        def fetchone(self):
            return self._result[0] if self._result else None

        def close(self) -> None:
            events.append("cur.close")

    class _FakeConn:
        def cursor(self, **_kw):
            return _FakeCur()

        def close(self) -> None:
            events.append("conn.close")

    return _FakeConn()


def test_talking_points_record_listing_real_sql_projection_and_wire_conversion(monkeypatch):
    import tortoise.record_serve as record_serve
    import tortoise.talking_points as tp

    canonical_row = _tp_record_row(
        "pt-canon",
        "tp-canon",
        "Canonical talking point",
        updated_at="2027-01-01T10:00:00+00:00",
        point_kind=tp.MARKETING_TALKING_POINT_KIND,
    )
    legacy_row = _tp_record_row(
        "pt-legacy",
        "tp-legacy",
        "Legacy talking point",
        updated_at="2027-01-01T11:00:00+00:00",
        point_kind=None,
        props_extra={"kind": tp.MARKETING_TALKING_POINT_KIND},
    )
    concept_only_row = _tp_record_row(
        "pt-concept",
        "tp-concept",
        "Concept-only row excluded by _match_kind",
        updated_at="2027-01-01T12:00:00+00:00",
        point_kind=None,
        kind_concept_id="cpt_tp",
    )
    events: list[str] = []
    sql_log: list[tuple[str, tuple]] = []
    conn = _make_fake_record_conn([canonical_row, legacy_row, concept_only_row], events, sql_log)

    raw_rows, total = record_serve.read_points_listing(
        conn,
        org_id="o1",
        graph_id="g_0123456789abcdef",
        expanded_kinds=[tp.MARKETING_TALKING_POINT_KIND],
        include_retracted=True,
        include_operators=False,
        include_legacy_kind=True,
        offset=0,
        limit=None,
        cur=conn.cursor(),
        visible_ids=None,
    )
    assert total == 3
    page_sqls = [sql for sql, _ in sql_log if "FROM public.point p" in sql]
    assert len(page_sqls) == 1
    assert "p.point_kind = ANY(%s)" in page_sqls[0]
    assert "p.props ->> 'kind' = ANY(%s)" in page_sqls[0]

    env = tp.poll_talking_points_from_record_rows(
        raw_rows,
        allowed_scope_ids=frozenset({"org_o1_g_0123456789abcdef", "g_0123456789abcdef"}),
    )
    assert env["schema_version"] == tp.TALKING_POINTS_SCHEMA_VERSION
    assert [i["talking_point_id"] for i in env["items"]] == ["tp-canon", "tp-legacy"]
    assert env["count"] == 2
    assert env["cursor"] == "2027-01-01T11:00:00+00:00"
    assert env["items"][0]["statement"] == "Canonical talking point"
    assert env["items"][1]["statement"] == "Legacy talking point"


@pytest.mark.parametrize("mode", ["record", "prefer"])
def test_hosted_talking_points_armed_mode_serves_record_off_loop_without_sdk_open(
    monkeypatch, mode,
):
    from fastapi.testclient import TestClient

    import tortoise.hosted_api as hosted_api
    import tortoise.record_serve as record_serve
    import tortoise.supabase_control as supabase_control
    import tortoise.talking_points as tp
    from tortoise.monitoring import record_read_timeout_s

    monkeypatch.setenv("TORTOISE_RECORD_SERVE", mode)
    monkeypatch.setattr(supabase_control, "is_supabase_enabled", lambda: True)
    monkeypatch.setattr(hosted_api, "_resolve_record_tenant", lambda _org: ("o1", "g_0123456789abcdef"))

    events: list[str] = []
    sdk_opens: list[int] = []
    offload_meta: list[dict] = []
    loop_threads: list[threading.Thread] = []

    async def _forbid_sdk(_org, **_kw):
        sdk_opens.append(1)
        raise AssertionError("_data_sdk_offloaded must not run on armed record-first hit")

    async def _cp_ok(fn, **_kw):
        events.append("graph_owned")
        return None

    real_read_offload = hosted_api._read_offload

    async def _spy_read_offload(fn, *, op, unavailable=None, timeout=None, pool="read"):
        loop_threads.append(threading.current_thread())
        offload_meta.append({"op": op, "timeout": timeout, "pool": pool})
        return await real_read_offload(
            fn, op=op, unavailable=unavailable, timeout=timeout, pool=pool,
        )

    real_poll_rows = tp.poll_talking_points_from_record_rows

    def _spy_poll_rows(raw_rows, **kw):
        assert loop_threads and threading.current_thread() is not loop_threads[0], (
            "poll_talking_points_from_record_rows ran on the HTTP event loop"
        )
        assert "cur.close" in events and "conn.close" in events, (
            "DB handles must be closed before shaping rows"
        )
        events.append("shape_off_loop")
        return real_poll_rows(raw_rows, **kw)

    sample_rows = [
        _tp_projected_props(
            "pt-1", "tp-1", "First point",
            updated_at="2027-01-01T10:00:00+00:00",
            graph_id_prop="g_0123456789abcdef",
        ),
        _tp_projected_props(
            "pt-2", "tp-2", "Second point",
            updated_at="2027-01-01T11:00:00+00:00",
            graph_id_prop="org_o1_g_0123456789abcdef",
        ),
    ]

    def _fake_scope(conn, org_id):
        assert org_id == "o1"
        return conn.cursor()

    class _CloseTrackingConn:
        def cursor(self, **_kw):
            class _C:
                def close(self):
                    events.append("cur.close")
            return _C()

        def close(self):
            events.append("conn.close")

    monkeypatch.setattr(hosted_api, "_data_sdk_offloaded", _forbid_sdk)
    monkeypatch.setattr(hosted_api, "_cp_offload", _cp_ok)
    monkeypatch.setattr(hosted_api, "_read_offload", _spy_read_offload)
    monkeypatch.setattr(record_serve, "open_record", _CloseTrackingConn)
    monkeypatch.setattr(
        record_serve,
        "read_points_listing",
        lambda *_a, **_kw: (list(sample_rows), len(sample_rows)),
    )
    monkeypatch.setattr("tortoise.record_projection.scope_connection", _fake_scope)
    monkeypatch.setattr(tp, "poll_talking_points_from_record_rows", _spy_poll_rows)

    async def _no_vis(_org, _req):
        return None

    monkeypatch.setattr(hosted_api, "_bind_http_ep_visibility_async", _no_vis)
    monkeypatch.setattr("tortoise.ep_visibility.resolve_visible_ids", lambda: None)

    bound_org = {
        "org_id": "o1",
        "graph_id": "g_0123456789abcdef",
        "default_graph_id": "default",
        "graph_namespace": "org_o1_g_0123456789abcdef",
        "scopes": ["graphs:read"],
        "legacy_full_access": True,
    }
    prev = dict(hosted_api.app.dependency_overrides)
    hosted_api.app.dependency_overrides[hosted_api.get_current_org_gated] = lambda: bound_org
    try:
        hc = TestClient(hosted_api.app)
        for params in ({}, {"graph_id": "g_0123456789abcdef"}, {"graph_id": "org_o1_g_0123456789abcdef"}):
            events.clear()
            offload_meta.clear()
            resp = hc.get("/v1/talking-points", params=params)
            assert resp.status_code == 200, resp.text
            body = resp.json()
            assert [i["talking_point_id"] for i in body["items"]] == ["tp-1", "tp-2"]
            assert body["count"] == 2
            assert body["cursor"] == "2027-01-01T11:00:00+00:00"
            assert sdk_opens == []
            assert len(offload_meta) == 1
            assert offload_meta[0]["op"] == "list_talking_points.record"
            assert offload_meta[0]["timeout"] == record_read_timeout_s()
            assert events == ["graph_owned", "cur.close", "conn.close", "shape_off_loop"]
    finally:
        hosted_api.app.dependency_overrides.clear()
        hosted_api.app.dependency_overrides.update(prev)


def test_hosted_talking_points_record_scope_and_policy_fail_closed(monkeypatch):
    from fastapi import HTTPException
    from fastapi.testclient import TestClient

    import tortoise.hosted_api as hosted_api
    import tortoise.record_serve as record_serve
    import tortoise.supabase_control as supabase_control
    import tortoise.talking_points as tp
    from tortoise.key_permissions import EffectiveKeyPolicy

    # Direct unit checks on _check_hosted_talking_point_record_scope
    base_org = {
        "org_id": "o1",
        "graph_id": "g_pub",
        "graph_namespace": "org_o1_g_pub",
        "scopes": ["graphs:read"],
        "legacy_full_access": True,
    }
    assert hosted_api._check_hosted_talking_point_record_scope(
        base_org, ("o1", "g_pub"), "g_pub",
    ) == frozenset({"org_o1_g_pub", "g_pub"})

    # Policy denial (direct helper guard)
    deny_policy = EffectiveKeyPolicy(
        write_mode="none",
        write_graph_id=None,
        read_mode="selected",
        read_graph_ids=frozenset({"g_other"}),
        is_legacy_full=False,
        is_restricted=True,
    )
    with pytest.raises(HTTPException) as exc:
        hosted_api._check_hosted_talking_point_record_scope(
            {**base_org, "_effective_policy": deny_policy}, ("o1", "g_pub"), None,
        )
    assert exc.value.status_code == 403
    assert exc.value.detail["error_code"] == "GRAPH_SCOPE_DENIED"

    # Malformed bound graph_id: "default", blank, non-str
    for bad_gid in ("default", "   ", 123):
        with pytest.raises(tp.TalkingPointScopeError):
            hosted_api._check_hosted_talking_point_record_scope(
                {**base_org, "graph_id": bad_gid}, ("o1", "g_pub"), None,
            )

    # Default "default" sentinel must not admit "default" as a scope
    org_default_sentinel = {
        "org_id": "o1",
        "default_graph_id": "default",
        "graph_namespace": "org_o1",
        "scopes": ["graphs:read"],
        "legacy_full_access": True,
    }
    assert hosted_api._check_hosted_talking_point_record_scope(
        org_default_sentinel, ("o1", "g_real"), None,
    ) == frozenset({"org_o1"})
    with pytest.raises(tp.TalkingPointScopeError):
        hosted_api._check_hosted_talking_point_record_scope(
            org_default_sentinel, ("o1", "g_real"), "default",
        )

    # Tenant public ID mismatch
    with pytest.raises(tp.TalkingPointScopeError):
        hosted_api._check_hosted_talking_point_record_scope(
            base_org, ("o1", "g_wrong"), None,
        )

    # Foreign query_graph_id
    with pytest.raises(tp.TalkingPointScopeError):
        hosted_api._check_hosted_talking_point_record_scope(
            base_org, ("o1", "g_pub"), "g_foreign",
        )

    # Empty allowed scopes (when neither namespace nor public graph ID resolves)
    with monkeypatch.context() as mp:
        mp.setattr(hosted_api, "_data_graph_name", lambda _org: None)
        mp.setattr(hosted_api, "_policy_data_target_id", lambda _org: None)
        with pytest.raises(tp.TalkingPointScopeError):
            hosted_api._check_hosted_talking_point_record_scope(
                {"org_id": "o1", "scopes": ["graphs:read"], "legacy_full_access": True},
                ("o1", "g_pub"),
                None,
            )

    # End-to-end project narrowing via _require_scope + foreign-row exclusion + sanitized 403
    monkeypatch.setenv("TORTOISE_RECORD_SERVE", "record")
    monkeypatch.setattr(supabase_control, "is_supabase_enabled", lambda: True)
    monkeypatch.setattr(hosted_api, "_resolve_record_tenant", lambda _org: ("o1", "g_pub"))

    async def _cp_ok(fn, **_kw):
        return None

    async def _no_vis(_org, _req):
        return None

    class _Conn:
        def cursor(self, **_kw):
            class _C:
                def close(self):
                    pass
            return _C()

        def close(self):
            pass

    monkeypatch.setattr(hosted_api, "_cp_offload", _cp_ok)
    monkeypatch.setattr(hosted_api, "_bind_http_ep_visibility_async", _no_vis)
    monkeypatch.setattr("tortoise.ep_visibility.resolve_visible_ids", lambda: None)
    monkeypatch.setattr(record_serve, "open_record", _Conn)
    monkeypatch.setattr("tortoise.record_projection.scope_connection", lambda c, _o: c.cursor())
    monkeypatch.setattr(
        record_serve,
        "read_points_listing",
        lambda *_a, **_kw: (
            [
                _tp_projected_props("pt-ok", "tp-ok", "Allowed", graph_id_prop="g_pub"),
                _tp_projected_props("pt-foreign", "tp-foreign", "Foreign", graph_id_prop="g_other"),
            ],
            2,
        ),
    )

    current_org = {"value": base_org}
    prev = dict(hosted_api.app.dependency_overrides)
    hosted_api.app.dependency_overrides[hosted_api.get_current_org_gated] = lambda: current_org["value"]
    try:
        hc = TestClient(hosted_api.app)
        r_ok = hc.get("/v1/talking-points", params={"graph_id": "g_pub"})
        assert r_ok.status_code == 200
        assert [i["talking_point_id"] for i in r_ok.json()["items"]] == ["tp-ok"]

        r_foreign = hc.get("/v1/talking-points", params={"graph_id": "g_other"})
        assert r_foreign.status_code == 403
        assert r_foreign.json()["detail"] == "Graph scope does not match the authorized graph."
        assert "org_o1" not in r_foreign.text

        current_org["value"] = {**base_org, "_effective_policy": deny_policy}
        r_policy = hc.get("/v1/talking-points", params={"graph_id": "g_pub"})
        assert r_policy.status_code == 403
    finally:
        hosted_api.app.dependency_overrides.clear()
        hosted_api.app.dependency_overrides.update(prev)


@pytest.mark.parametrize("mode", ["record", "prefer"])
@pytest.mark.parametrize(
    ("case", "expected_status", "expected_code"),
    [
        ("stale", 404, "GRAPH_NOT_FOUND"),
        ("inactive", 404, "GRAPH_NOT_FOUND"),
        ("foreign_owner", 404, "GRAPH_NOT_FOUND"),
        ("missing_namespace", 403, "GRAPH_NOT_FOUND"),
        ("namespace_drift", 403, "GRAPH_MISMATCH"),
    ],
)
def test_hosted_talking_points_record_graph_ownership_fail_closed(
    monkeypatch, mode, case, expected_status, expected_code,
):
    from fastapi.testclient import TestClient

    import tortoise.hosted_api as hosted_api
    import tortoise.record_serve as record_serve
    import tortoise.supabase_control as supabase_control

    monkeypatch.setenv("TORTOISE_RECORD_SERVE", mode)
    monkeypatch.setattr(supabase_control, "is_supabase_enabled", lambda: True)
    monkeypatch.setattr(hosted_api, "_resolve_record_tenant", lambda _org: ("o1", "g_pub"))

    record_opens: list[int] = []
    sdk_opens: list[int] = []
    cp_ops: list[str] = []

    class _FakeCP:
        def query(self, table, *, select, filters):
            assert table == "graphs"
            fdict = {k: v for k, _op, v in filters}
            assert fdict["status"] == "active"
            assert fdict["org_id"] == "o1"
            if case in ("stale", "inactive", "foreign_owner"):
                return []
            if case == "namespace_drift":
                return [{"id": "g_pub", "namespace": "org_o1_g_drifted"}]
            return [{"id": "g_pub", "namespace": "org_o1_g_pub"}]

    monkeypatch.setattr(supabase_control, "get_control_plane", lambda: _FakeCP())

    async def _cp_exec(fn, *, op, **_kw):
        cp_ops.append(op)
        return fn()

    async def _forbid_sdk(_org, **_kw):
        sdk_opens.append(1)
        raise AssertionError("SDK must not open on ownership denial")

    def _forbid_record():
        record_opens.append(1)
        raise AssertionError("record must not open on ownership denial")

    async def _no_vis(_org, _req):
        return None

    monkeypatch.setattr(hosted_api, "_cp_offload", _cp_exec)
    monkeypatch.setattr(hosted_api, "_data_sdk_offloaded", _forbid_sdk)
    monkeypatch.setattr(record_serve, "open_record", _forbid_record)
    monkeypatch.setattr(hosted_api, "_bind_http_ep_visibility_async", _no_vis)

    org = {
        "org_id": "o1",
        "graph_id": "g_pub",
        "graph_namespace": None if case == "missing_namespace" else "org_o1_g_pub",
        "scopes": ["graphs:read"],
        "legacy_full_access": True,
    }
    prev = dict(hosted_api.app.dependency_overrides)
    hosted_api.app.dependency_overrides[hosted_api.get_current_org_gated] = lambda: org
    try:
        hc = TestClient(hosted_api.app)
        resp = hc.get("/v1/talking-points")
        assert resp.status_code == expected_status, resp.text
        assert resp.json()["detail"]["error_code"] == expected_code
        assert record_opens == []
        assert sdk_opens == []
        if case != "missing_namespace":
            assert cp_ops == ["list_talking_points.graph_owned"]
    finally:
        hosted_api.app.dependency_overrides.clear()
        hosted_api.app.dependency_overrides.update(prev)


def test_hosted_talking_points_registry_wrapper_and_reachable_modes(monkeypatch):
    from fastapi import HTTPException
    from fastapi.testclient import TestClient

    import tortoise.hosted_api as hosted_api
    import tortoise.record_serve as record_serve
    import tortoise.supabase_control as supabase_control

    monkeypatch.setattr(supabase_control, "is_supabase_enabled", lambda: False)

    # 1. Direct unit test of registry _graph_offload arm on helper
    graph_ops: list[str] = []

    async def _fake_graph_offload(fn, *, op, **_kw):
        graph_ops.append(op)
        return fn()

    asserted: list[tuple] = []
    monkeypatch.setattr(hosted_api, "_graph_offload", _fake_graph_offload)
    monkeypatch.setattr(
        hosted_api, "_assert_graph_owned",
        lambda org, gid, ns: asserted.append((org["org_id"], gid, ns)),
    )
    bound_org = {
        "org_id": "o1",
        "graph_id": "g_pub",
        "graph_namespace": "org_o1_g_pub",
        "scopes": ["graphs:read"],
        "legacy_full_access": True,
    }
    asyncio.run(hosted_api._assert_hosted_talking_point_graph_owned_off_loop(bound_org))
    assert graph_ops == ["list_talking_points.graph_owned"]
    assert asserted == [("o1", "g_pub", "org_o1_g_pub")]

    # 2. Reachable registry MODE_RECORD route -> 500, zero SDK open, zero record read
    record_opens: list[int] = []
    sdk_opens: list[int] = []

    async def _no_vis(_org, _req):
        return None

    def _forbid_record():
        record_opens.append(1)
        raise AssertionError("record must not open for registry credentials")

    async def _sdk_denies(_org, **_kw):
        sdk_opens.append(1)
        raise HTTPException(
            status_code=404,
            detail={"error_code": "GRAPH_NOT_FOUND", "message": "graph not found for key"},
        )

    monkeypatch.setattr(hosted_api, "_bind_http_ep_visibility_async", _no_vis)
    monkeypatch.setattr(record_serve, "open_record", _forbid_record)
    monkeypatch.setattr(hosted_api, "_data_sdk_offloaded", _sdk_denies)

    prev = dict(hosted_api.app.dependency_overrides)
    hosted_api.app.dependency_overrides[hosted_api.get_current_org_gated] = lambda: bound_org
    try:
        hc = TestClient(hosted_api.app)
        monkeypatch.setenv("TORTOISE_RECORD_SERVE", "record")
        r_rec = hc.get("/v1/talking-points")
        assert r_rec.status_code == 500
        assert "no record tenant" in r_rec.text
        assert sdk_opens == []
        assert record_opens == []

        # 3. Reachable registry MODE_PREFER route -> falls back to SDK (_data_sdk runs ownership)
        monkeypatch.setenv("TORTOISE_RECORD_SERVE", "prefer")
        r_pref = hc.get("/v1/talking-points")
        assert r_pref.status_code == 404
        assert r_pref.json()["detail"]["error_code"] == "GRAPH_NOT_FOUND"
        assert sdk_opens == [1]
        assert record_opens == []
    finally:
        hosted_api.app.dependency_overrides.clear()
        hosted_api.app.dependency_overrides.update(prev)


def test_hosted_talking_points_record_visibility_and_variance_redaction(monkeypatch):
    from fastapi.testclient import TestClient

    import tortoise.hosted_api as hosted_api
    import tortoise.record_serve as record_serve
    import tortoise.supabase_control as supabase_control

    monkeypatch.setenv("TORTOISE_RECORD_SERVE", "record")
    monkeypatch.setattr(supabase_control, "is_supabase_enabled", lambda: True)
    monkeypatch.setattr(hosted_api, "_resolve_record_tenant", lambda _org: ("o1", "g_pub"))

    record_opens: list[int] = []
    sdk_opens: list[int] = []

    async def _cp_ok(fn, **_kw):
        return None

    async def _no_vis(_org, _req):
        return None

    async def _forbid_sdk(_org, **_kw):
        sdk_opens.append(1)
        raise AssertionError("SDK must not open")

    class _Conn:
        def cursor(self, **_kw):
            class _C:
                def close(self):
                    pass
            return _C()

        def close(self):
            pass

    def _open():
        record_opens.append(1)
        return _Conn()

    monkeypatch.setattr(hosted_api, "_cp_offload", _cp_ok)
    monkeypatch.setattr(hosted_api, "_bind_http_ep_visibility_async", _no_vis)
    monkeypatch.setattr(hosted_api, "_data_sdk_offloaded", _forbid_sdk)
    monkeypatch.setattr(record_serve, "open_record", _open)
    monkeypatch.setattr("tortoise.record_projection.scope_connection", lambda c, _o: c.cursor())

    vis_state: dict = {"ids": frozenset()}
    monkeypatch.setattr("tortoise.ep_visibility.resolve_visible_ids", lambda: vis_state["ids"])
    monkeypatch.setattr(
        record_serve,
        "read_points_listing",
        lambda *_a, **_kw: (
            [
                _tp_projected_props("pt-vis", "tp-vis", "Visible", ep_variance=0.04, graph_id_prop="g_pub"),
                _tp_projected_props("pt-hid", "tp-hid", "Hidden", ep_variance=0.09, graph_id_prop="g_pub"),
            ],
            2,
        ),
    )

    org = {
        "org_id": "o1",
        "graph_id": "g_pub",
        "graph_namespace": "org_o1_g_pub",
        "scopes": ["graphs:read"],
        "legacy_full_access": True,
    }
    prev = dict(hosted_api.app.dependency_overrides)
    hosted_api.app.dependency_overrides[hosted_api.get_current_org_gated] = lambda: org
    try:
        hc = TestClient(hosted_api.app)
        # Empty visible_ids short-circuits with zero DB/SDK open
        r_empty = hc.get("/v1/talking-points", params={"since": "2027-01-01T00:00:00+00:00"})
        assert r_empty.status_code == 200
        assert r_empty.json()["items"] == []
        assert r_empty.json()["cursor"] == "2027-01-01T00:00:00+00:00"
        assert record_opens == []
        assert sdk_opens == []

        # Non-empty visible_ids drops hidden row and redacts ep_variance=0.04 -> None
        vis_state["ids"] = frozenset({"pt-vis"})
        r_scoped = hc.get("/v1/talking-points")
        assert r_scoped.status_code == 200
        items = r_scoped.json()["items"]
        assert [i["talking_point_id"] for i in items] == ["tp-vis"]
        assert items[0]["ep_variance"] is None
        assert sdk_opens == []
    finally:
        hosted_api.app.dependency_overrides.clear()
        hosted_api.app.dependency_overrides.update(prev)


@pytest.mark.parametrize(
    ("fault", "expected_status", "expected_code"),
    [
        ("no_tenant", 500, None),
        ("unavailable", 503, "record_unavailable"),
        ("bound_miss", 503, "record_unavailable"),
        ("refused", 503, "record_unavailable"),
        ("cache_needed", 503, "record_unavailable"),
        ("serve_error", 500, None),
        ("cache_proj_error", 500, None),
        ("record_proj_error", 500, None),
    ],
)
def test_hosted_talking_points_record_mode_fails_closed_without_fallback(
    monkeypatch, fault, expected_status, expected_code,
):
    from fastapi.testclient import TestClient

    import tortoise.hosted_api as hosted_api
    import tortoise.record_serve as record_serve
    import tortoise.supabase_control as supabase_control
    from tortoise.cache_projection import CacheProjectionError
    from tortoise.record_projection import RecordProjectionError

    monkeypatch.setenv("TORTOISE_RECORD_SERVE", "record")
    monkeypatch.setattr(supabase_control, "is_supabase_enabled", lambda: True)
    monkeypatch.setattr(
        hosted_api, "_resolve_record_tenant",
        lambda _org: None if fault == "no_tenant" else ("o1", "g_pub"),
    )

    sdk_opens: list[int] = []

    async def _cp_ok(fn, **_kw):
        return None

    async def _no_vis(_org, _req):
        return None

    async def _forbid_sdk(_org, **_kw):
        sdk_opens.append(1)
        raise AssertionError("MODE_RECORD must never fall back to SDK")

    async def _refused_offload(fn, *, op, unavailable=None, **_kw):
        if fault == "refused":
            exc = RuntimeError("refused")
            exc.refused = True  # type: ignore[attr-defined]
            raise unavailable(exc)
        return fn()

    def _raise_record():
        if fault == "unavailable":
            raise record_serve.RecordUnavailable("pg down")
        if fault == "bound_miss":
            raise record_serve.RecordReadBoundMiss("slow")
        if fault == "cache_needed":
            raise record_serve.CacheAnswerRequired("record-miss")
        if fault == "serve_error":
            raise record_serve.RecordServeError("bad serve")
        if fault == "cache_proj_error":
            raise CacheProjectionError("bad cache proj")
        if fault == "record_proj_error":
            raise RecordProjectionError("bad record proj")
        raise AssertionError(f"unexpected fault {fault}")

    monkeypatch.setattr(hosted_api, "_cp_offload", _cp_ok)
    monkeypatch.setattr(hosted_api, "_bind_http_ep_visibility_async", _no_vis)
    monkeypatch.setattr("tortoise.ep_visibility.resolve_visible_ids", lambda: None)
    monkeypatch.setattr(hosted_api, "_data_sdk_offloaded", _forbid_sdk)
    monkeypatch.setattr(hosted_api, "_read_offload", _refused_offload)
    monkeypatch.setattr(record_serve, "open_record", _raise_record)

    org = {
        "org_id": "o1",
        "graph_id": "g_pub",
        "graph_namespace": "org_o1_g_pub",
        "scopes": ["graphs:read"],
        "legacy_full_access": True,
    }
    prev = dict(hosted_api.app.dependency_overrides)
    hosted_api.app.dependency_overrides[hosted_api.get_current_org_gated] = lambda: org
    try:
        hc = TestClient(hosted_api.app)
        resp = hc.get("/v1/talking-points")
        assert resp.status_code == expected_status, resp.text
        if expected_code is not None:
            assert resp.json()["detail"]["error_code"] == expected_code
        assert sdk_opens == []
    finally:
        hosted_api.app.dependency_overrides.clear()
        hosted_api.app.dependency_overrides.update(prev)


@pytest.mark.parametrize(
    ("case", "expected_counts", "expected_status"),
    [
        ("no_tenant", (0, 0, 1, 1), 200),
        ("refused", (1, 0, 1, 1), 200),
        ("unavailable", (1, 1, 1, 1), 200),
        ("bound_miss", (1, 1, 1, 1), 200),
        ("cache_needed", (1, 1, 1, 1), 200),
        ("cache_fails", (1, 1, 1, 0), 503),
        ("bad_since_400", (0, 0, 0, 0), 400),
        ("bad_scope_403", (0, 0, 0, 0), 403),
        ("ownership_404", (0, 0, 0, 0), 404),
        ("serve_error_500", (1, 1, 0, 0), 500),
    ],
)
def test_hosted_talking_points_prefer_mode_fallback_and_no_fallback_on_4xx(
    tmp_path, monkeypatch, case, expected_counts, expected_status,
):
    from fastapi import HTTPException
    from fastapi.testclient import TestClient

    import tortoise.hosted_api as hosted_api
    import tortoise.record_serve as record_serve
    import tortoise.supabase_control as supabase_control
    import tortoise.talking_points as tp

    _exempt_from_uri_redirect(monkeypatch)
    monkeypatch.setenv("TORTOISE_RECORD_SERVE", "prefer")
    monkeypatch.setattr(supabase_control, "is_supabase_enabled", lambda: True)
    monkeypatch.setattr(
        hosted_api, "_resolve_record_tenant",
        lambda _org: None if case == "no_tenant" else ("o1", "g_pub"),
    )

    offload_submissions = 0
    db_open_calls = 0
    cache_only_calls = 0
    note_fallback_calls: list[str] = []
    record_reader_calls = 0

    sdk = _sdk(tmp_path, f"prefer-{case}", namespace="org_o1_g_pub")
    real_close = sdk.close
    try:
        seed_talking_points(sdk)
        sdk._record_tenant = ("o1", "g_pub")

        def _forbid_reentry(*_a, **_kw):
            nonlocal record_reader_calls
            record_reader_calls += 1
            raise AssertionError("MODE_PREFER fallback must run cache-only")

        monkeypatch.setattr(sdk, "_record_serve_skos_read", _forbid_reentry)
        monkeypatch.setattr(sdk, "close", lambda: None)

        async def _cp_exec(fn, **_kw):
            if case == "ownership_404":
                raise HTTPException(
                    status_code=404,
                    detail={"error_code": "GRAPH_NOT_FOUND", "message": "graph not found for key"},
                )
            return None

        async def _no_vis(_org, _req):
            return None

        async def _fake_sdk(_org, **_kw):
            if case == "cache_fails":
                raise hosted_api._ProjectionOpenError("cache down")
            return sdk

        real_poll = tp.poll_talking_points

        def _spy_poll(target_sdk, **kw):
            assert kw.get("use_record_serve") is False
            return real_poll(target_sdk, **kw)

        async def _spy_read_offload(fn, *, op, unavailable=None, **_kw):
            nonlocal offload_submissions, cache_only_calls
            if op == "list_talking_points.record":
                offload_submissions += 1
                if case == "refused":
                    exc = RuntimeError("refused")
                    exc.refused = True  # type: ignore[attr-defined]
                    raise unavailable(exc)
                return fn()
            cache_only_calls += 1
            return fn()

        def _open_record():
            nonlocal db_open_calls
            db_open_calls += 1
            if case == "unavailable":
                raise record_serve.RecordUnavailable("pg down")
            if case == "bound_miss":
                raise record_serve.RecordReadBoundMiss("slow")
            if case == "cache_needed":
                raise record_serve.CacheAnswerRequired("record-miss")
            if case == "cache_fails":
                raise record_serve.RecordUnavailable("pg down")
            if case == "serve_error_500":
                raise record_serve.RecordServeError("boom")
            raise AssertionError(f"unexpected open_record for {case}")

        monkeypatch.setattr(hosted_api, "_cp_offload", _cp_exec)
        monkeypatch.setattr(hosted_api, "_bind_http_ep_visibility_async", _no_vis)
        monkeypatch.setattr("tortoise.ep_visibility.resolve_visible_ids", lambda: None)
        monkeypatch.setattr(hosted_api, "_data_sdk_offloaded", _fake_sdk)
        monkeypatch.setattr(hosted_api, "_read_offload", _spy_read_offload)
        monkeypatch.setattr(record_serve, "open_record", _open_record)
        monkeypatch.setattr(record_serve, "note_fallback", note_fallback_calls.append)
        monkeypatch.setattr(tp, "poll_talking_points", _spy_poll)

        org = {
            "org_id": "o1",
            "graph_id": "g_pub",
            "graph_namespace": "org_o1_g_pub",
            "scopes": ["graphs:read"],
            "legacy_full_access": True,
        }
        prev = dict(hosted_api.app.dependency_overrides)
        hosted_api.app.dependency_overrides[hosted_api.get_current_org_gated] = lambda: org
        try:
            hc = TestClient(hosted_api.app)
            params = {}
            if case == "bad_since_400":
                params = {"since": "not-iso"}
            elif case == "bad_scope_403":
                params = {"graph_id": "g_other"}
            resp = hc.get("/v1/talking-points", params=params)
            assert resp.status_code == expected_status, resp.text
            if case == "cache_fails":
                # _data_sdk_offloaded raised before _read_offload ran
                assert (offload_submissions, db_open_calls, len(note_fallback_calls)) == (1, 1, 0)
            else:
                assert (
                    offload_submissions,
                    db_open_calls,
                    cache_only_calls,
                    len(note_fallback_calls),
                ) == expected_counts
            assert record_reader_calls == 0
        finally:
            hosted_api.app.dependency_overrides.clear()
            hosted_api.app.dependency_overrides.update(prev)
    finally:
        real_close()


def test_hosted_talking_points_record_filters_cursor_sort_and_tag_semantics(monkeypatch):
    from fastapi.testclient import TestClient

    import tortoise.hosted_api as hosted_api
    import tortoise.record_serve as record_serve
    import tortoise.supabase_control as supabase_control

    monkeypatch.setenv("TORTOISE_RECORD_SERVE", "record")
    monkeypatch.setattr(supabase_control, "is_supabase_enabled", lambda: True)
    monkeypatch.setattr(hosted_api, "_resolve_record_tenant", lambda _org: ("o1", "g_pub"))

    db_opens: list[int] = []
    sdk_opens: list[int] = []

    async def _cp_ok(fn, **_kw):
        return None

    async def _no_vis(_org, _req):
        return None

    async def _forbid_sdk(_org, **_kw):
        sdk_opens.append(1)
        raise AssertionError("SDK must not open")

    class _Conn:
        def cursor(self, **_kw):
            class _C:
                def close(self):
                    pass
            return _C()

        def close(self):
            pass

    def _open():
        db_opens.append(1)
        return _Conn()

    rows = [
        _tp_projected_props("pt-b", "tp-b", "B", updated_at="2027-01-01T10:00:00+00:00", status="active", tags=["alpha"], graph_id_prop="g_pub"),
        _tp_projected_props("pt-a", "tp-a", "A", updated_at="2027-01-01T10:00:00+00:00", status="active", tags=["alpha"], graph_id_prop="g_pub"),
        _tp_projected_props("pt-c", "tp-c", "C", updated_at="2027-01-01T12:00:00+00:00", status="retracted", tags=["beta"], graph_id_prop="g_pub"),
    ]

    monkeypatch.setattr(hosted_api, "_cp_offload", _cp_ok)
    monkeypatch.setattr(hosted_api, "_bind_http_ep_visibility_async", _no_vis)
    monkeypatch.setattr("tortoise.ep_visibility.resolve_visible_ids", lambda: None)
    monkeypatch.setattr(hosted_api, "_data_sdk_offloaded", _forbid_sdk)
    monkeypatch.setattr(record_serve, "open_record", _open)
    monkeypatch.setattr("tortoise.record_projection.scope_connection", lambda c, _o: c.cursor())
    monkeypatch.setattr(record_serve, "read_points_listing", lambda *_a, **_kw: (list(rows), len(rows)))

    org = {
        "org_id": "o1",
        "graph_id": "g_pub",
        "graph_namespace": "org_o1_g_pub",
        "scopes": ["graphs:read"],
        "legacy_full_access": True,
    }
    prev = dict(hosted_api.app.dependency_overrides)
    hosted_api.app.dependency_overrides[hosted_api.get_current_org_gated] = lambda: org
    try:
        hc = TestClient(hosted_api.app)

        # Invalid filters rejected BEFORE any DB or SDK open
        for bad_params in (
            {"since": "not-iso"},
            {"status": "bogus"},
            {"tag": "   "},
            {"graph_id": "   "},
            [("graph_id", "g_pub"), ("graph_id", "g_pub")],
        ):
            r = hc.get("/v1/talking-points", params=bad_params)
            assert r.status_code == 400, f"{bad_params} -> {r.status_code}: {r.text}"
        assert db_opens == []
        assert sdk_opens == []

        # tag="" is unfiltered; sort is (updated_at, talking_point_id)
        r_all = hc.get("/v1/talking-points", params={"tag": ""})
        assert r_all.status_code == 200
        assert [i["talking_point_id"] for i in r_all.json()["items"]] == ["tp-a", "tp-b", "tp-c"]
        assert r_all.json()["cursor"] == "2027-01-01T12:00:00+00:00"

        # Filtered status + tag
        r_filt = hc.get("/v1/talking-points", params={"status": "active", "tag": "alpha"})
        assert r_filt.status_code == 200
        assert [i["talking_point_id"] for i in r_filt.json()["items"]] == ["tp-a", "tp-b"]

        # Empty envelope cursor == since
        future = "2027-02-01T00:00:00+00:00"
        r_empty = hc.get("/v1/talking-points", params={"since": future})
        assert r_empty.status_code == 200
        assert r_empty.json()["items"] == []
        assert r_empty.json()["cursor"] == future
    finally:
        hosted_api.app.dependency_overrides.clear()
        hosted_api.app.dependency_overrides.update(prev)


def test_selfhost_talking_points_graph_id_query(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from tortoise import selfhost_api

    sdk = _sdk(tmp_path, "repeated-graph-id")
    monkeypatch.setattr("tortoise.talking_points._graph_scope_id", lambda _sdk: "a")
    real_close = sdk.close
    monkeypatch.setattr(sdk, "close", lambda: None)
    monkeypatch.setattr(selfhost_api, "_sdk", lambda: sdk)
    monkeypatch.delenv("TORTOISE_API_KEY", raising=False)
    app = FastAPI()
    app.include_router(selfhost_api.router)
    try:
        with TestClient(app) as client:
            repeated = client.get("/v1/talking-points?graph_id=a&graph_id=b")
            assert repeated.status_code == 400
            assert repeated.json() == {"detail": "Repeated graph_id query parameter is refused."}
            assert client.get("/v1/talking-points?graph_id=a").status_code == 200

        parameters = app.openapi()["paths"]["/v1/talking-points"]["get"]["parameters"]
        assert any(p["name"] == "graph_id" and p["in"] == "query" for p in parameters)
    finally:
        real_close()
