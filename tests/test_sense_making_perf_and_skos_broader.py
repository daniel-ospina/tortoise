"""Focused regressions for Sense-Making performance, Spine balance & SKOS broader."""
from __future__ import annotations

import re
from operator import methodcaller
from typing import Any

import pytest

from tortoise import ranking
from tortoise import relation_guards as rg
from tortoise.relation_guards import ACCEPT, REVERSED_PAIR, UNDECLARED_PAIR, relation_pair_verdict
from tortoise.sense_making import (
    SenseMakingNotFoundError,
    _batch_compute_spine_grounding,
    _batch_work_children,
    _cascade_children_step,
    _collect_related_decisions,
    _spine_kind_priority,
    business_spine_projection,
    entity_neighborhood_projection,
    focus_bar_options,
    goal_cascade_projection,
    work_cascade_projection,
)


class _RecordingGraph:
    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.queries: list[str] = []
        self.calls: list[tuple[str, dict[str, Any] | None]] = []

    def ro_query(self, cypher: str, *args: Any, **kwargs: Any) -> Any:
        q = str(cypher)
        self.queries.append(q)
        self.calls.append((q, kwargs.get("params")))
        return self._inner.ro_query(cypher, *args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


_COALESCE_IN = re.compile(r"coalesce\([^)]*\)\s+IN\s+\$", re.IGNORECASE)
_COALESCE_EQ = re.compile(r"coalesce\([^)]*\)\s*(?<![<>!])=\s*\$", re.IGNORECASE)


def _assert_indexed_scalar_queries(queries: list[str]) -> None:
    for q in queries:
        assert "properties(" not in q, q
        assert not _COALESCE_IN.search(q), q
        assert not _COALESCE_EQ.search(q), q


def _explain_all_arms(
    raw_g: Any,
    calls: list[tuple[str, dict[str, Any] | None]],
) -> int:
    """Explain EVERY recorded query arm (both UNWIND and single-anchor) and
    require zero All Node Scan / Node By Label Scan regressions."""
    checked = 0
    for q, params in calls:
        for arm in re.split(r"\s+UNION(?:\s+ALL)?\s+", q):
            arm_s = arm.strip()
            if not arm_s:
                continue
            plan = [str(line).strip() for line in raw_g.explain(arm_s, params=params)]
            assert not any("All Node Scan" in line for line in plan), (
                f"FalkorDB flipped query arm to All Node Scan:\n{arm_s}\nPLAN: {plan}"
            )
            assert not any("Node By Label Scan" in line for line in plan), (
                f"FalkorDB flipped query arm to Node By Label Scan:\n{arm_s}\nPLAN: {plan}"
            )
            assert any("Node By Index Scan" in line for line in plan), (
                f"Expected Node By Index Scan on query arm:\n{arm_s}\nPLAN: {plan}"
            )
            checked += 1
    return checked


def _explain_unwind_arms(
    raw_g: Any,
    calls: list[tuple[str, dict[str, Any] | None]],
) -> int:
    """Explain every UNWIND arm recorded and require an index-backed anchor."""
    checked = 0
    for q, params in calls:
        if "UNWIND " not in q:
            continue
        for arm in re.split(r"\s+UNION(?:\s+ALL)?\s+", q):
            if "UNWIND " not in arm:
                continue
            plan = [str(line).strip() for line in raw_g.explain(arm, params=params)]
            assert not any("All Node Scan" in line for line in plan), (
                f"FalkorDB flipped UNWIND arm to All Node Scan:\n{arm}\nPLAN: {plan}"
            )
            assert not any("Node By Label Scan" in line for line in plan), (
                f"FalkorDB flipped UNWIND arm to Node By Label Scan:\n{arm}\nPLAN: {plan}"
            )
            assert any("Node By Index Scan" in line for line in plan), (
                f"Expected Node By Index Scan on indexed UNWIND arm:\n{arm}\nPLAN: {plan}"
            )
            checked += 1
    return checked


def _write(sdk: Any, cypher: str, params: dict[str, Any] | None = None) -> Any:
    return methodcaller("query", cypher, params=params)(sdk._get_proj().g)


def test_spine_grounding_uses_label_indexed_scalar_queries(
    sdk_factory, monkeypatch
) -> None:
    sdk = sdk_factory()
    try:
        product = sdk.create_entity(
            "object", "Living Product", objectKind="product-strategy:product"
        )["node"]["id"]
        claim = sdk.create_entity("point", "Product claim", status="live")["node"]["id"]
        _write(
            sdk,
            "MATCH (p:Object {id:$pid}), (c:Point {id:$cid}) "
            "CREATE (c)-[:aboutObject]->(p)",
            {"pid": product, "cid": claim},
        )
        for i in (1, 2, 3):
            _write(
                sdk,
                "MATCH (n:Object {id:$pid}) "
                "CREATE (s:Source {id:$sid, url:$url, credibilityTier:'T1', "
                "sourceKind:'document', title:$title, "
                "embedding:[0.1,0.2,0.3], text:'large blob'}) "
                "CREATE (n)-[:references]->(s)",
                {
                    "pid": product,
                    "sid": f"src_{i}",
                    "url": f"https://example.com/{i}",
                    "title": f"Spec {i}",
                },
            )
        _write(
            sdk,
            "MATCH (p:Object {id:$pid}), (c:Point {id:$cid}) "
            "CREATE (cs:Source {id:'claim_src', url:'https://example.com/claim', "
            "credibilityTier:'T2', sourceKind:'document', embedding:[9.9]}) "
            "CREATE (c)-[:references]->(cs)",
            {"pid": product, "cid": claim},
        )

        proj = sdk._get_proj()
        recorder = _RecordingGraph(proj.g)
        monkeypatch.setattr(proj, "g", recorder)
        captured_sources: list[list[dict[str, Any]]] = []
        original = ranking.compute_structural_grounding

        def _spy(**kwargs: Any) -> dict[str, Any]:
            captured_sources.append(list(kwargs.get("sources") or []))
            return original(**kwargs)

        monkeypatch.setattr(ranking, "compute_structural_grounding", _spy)
        result = _batch_compute_spine_grounding(
            proj.g,
            [{
                "id": product,
                "layer": "Object",
                "raw_props": {
                    "id": product,
                    "createdAt": "2026-01-01T00:00:00Z",
                    "updatedAt": "2026-01-02T00:00:00Z",
                },
            }],
        )
        assert result[product][0]["distinct_sources"] == 4
        _assert_indexed_scalar_queries(recorder.queries)
        assert recorder.queries, "grounding must issue queries"
        srcs = captured_sources[0]
        assert srcs
        assert all("embedding" not in s and "text" not in s for s in srcs)
        assert any(s.get("credibilityTier") == "T1" for s in srcs)
    finally:
        sdk.close()


def test_spine_balanced_buckets_scalar_projection_revenue_stream_and_priority(
    sdk_factory, monkeypatch
) -> None:
    sdk = sdk_factory()
    try:
        # Many items in two primary buckets would starve the rest under a global slice.
        for i in range(30):
            sdk.create_entity(
                "object", f"BBB Product {i:02d}", objectKind="product-strategy:product"
            )
            sdk.create_entity(
                "object", f"BBB Segment {i:02d}",
                objectKind="product-strategy:customerSegment",
            )
        pain = sdk.create_entity(
            "object", "Zzz Pain Point", objectKind="product-strategy:customerProblem"
        )["node"]["id"]
        journey = sdk.create_entity(
            "object", "Zzz Journey", objectKind="product-strategy:userJourney"
        )["node"]["id"]
        channel = sdk.create_entity(
            "object", "Zzz Channel", objectKind="marketing:channel"
        )["node"]["id"]
        infra = sdk.create_entity(
            "object", "Zzz Infra", objectKind="dev:infrastructure"
        )["node"]["id"]
        rev = sdk.create_entity(
            "object", "AAA Revenue", objectKind="finance:revenueStream"
        )["node"]["id"]
        rule = sdk.create_entity(
            "object", "Zzz Governance Rule", objectKind="core:rule"
        )["node"]["id"]

        proj = sdk._get_proj()
        recorder = _RecordingGraph(proj.g)
        monkeypatch.setattr(proj, "g", recorder)
        res = business_spine_projection(sdk, limit=14)
        _assert_indexed_scalar_queries(recorder.queries)
        assert res["total_count"] > res["limit"]
        assert res["truncated"] is True

        by_bucket: dict[str, set[str]] = {}
        for card in res["items"]:
            if card["column"]:
                by_bucket.setdefault(card["column"], set()).add(card["id"])
            if card["strip"]:
                by_bucket.setdefault(card["strip"], set()).add(card["id"])
        for bucket in (
            "markets_segments",
            "pain_points_jobs",
            "products_features",
            "journeys_workflows",
            "marketing_positioning",
            "system_architecture",
            "governance_constraints",
        ):
            assert by_bucket.get(bucket), f"balanced page starved {bucket}"
        assert pain in by_bucket["pain_points_jobs"]
        assert journey in by_bucket["journeys_workflows"]
        assert channel in by_bucket["marketing_positioning"]
        assert infra in by_bucket["system_architecture"]
        assert rule in by_bucket["governance_constraints"]
        assert rev in by_bucket["products_features"]

        # Deterministic pagination across offset.
        res2 = business_spine_projection(sdk, limit=14)
        assert [c["id"] for c in res2["items"]] == [c["id"] for c in res["items"]]
        page2 = business_spine_projection(sdk, limit=14, offset=14)
        assert page2["items"]
        assert not ({c["id"] for c in res["items"]} & {c["id"] for c in page2["items"]})

        # Primary spine kinds sort ahead of internal operational kinds on ties.
        assert _spine_kind_priority("product-strategy:product") < _spine_kind_priority(
            "core:role"
        )
        assert _spine_kind_priority("finance:revenueStream") == 0
    finally:
        sdk.close()


def test_spine_markets_segments_excludes_internal_actors_and_ranks_primary_kinds_first(
    sdk_factory,
) -> None:
    """#17142: internal roles/agents/teams/people are not market actors, and a
    primary business kind surfaces ahead of another kind even when that other
    entity out-scores it."""
    sdk = sdk_factory()
    try:
        internal_ids = [
            sdk.create_entity("object", "AAA Agent", objectKind="core:agent")["node"]["id"],
            sdk.create_entity("object", "BBB Role", objectKind="core:role")["node"]["id"],
            sdk.create_entity("object", "CCC Team", objectKind="core:team")["node"]["id"],
            sdk.create_entity(
                "object", "DDD Person", objectKind="core:naturalPerson"
            )["node"]["id"],
        ]
        market = sdk.create_entity(
            "object", "ZZZ Market", objectKind="product-strategy:market"
        )["node"]["id"]
        org = sdk.create_entity(
            "object", "AAA Organization", objectKind="core:organization"
        )["node"]["id"]

        # Give the org a much stronger grounding signal than the market.
        goal = sdk.create_entity(
            "object", "Org Goal", objectKind="core:goal"
        )["node"]["id"]
        decision = sdk.create_entity(
            "event", "Org Decision", eventKind="decision"
        )["node"]["id"]
        sdk.link_entities("related", org, goal)
        sdk.link_entities("related", org, decision)
        proj = sdk._get_proj()
        for i in range(3):
            proj.g.query(
                "MERGE (s:Source {id: $sid}) SET s.url = $url, "
                "s.credibilityTier = 'T1', s.sourceKind = 'document' "
                "WITH s MATCH (n:Object {id: $nid}) MERGE (n)-[:references]->(s)",
                params={"sid": f"src-org-{i}", "url": f"https://ex.test/{i}",
                        "nid": org},
            )

        res = business_spine_projection(sdk, limit=50)
        col = next(c for c in res["columns"] if c["id"] == "markets_segments")
        ids = [item["id"] for item in col["items"]]
        assert market in ids and org in ids
        assert not set(ids) & set(internal_ids)
        # Primary business kind (market, priority 0) before organization (1).
        assert ids.index(market) < ids.index(org)
    finally:
        sdk.close()


def test_focus_bar_and_spine_drop_code_symbol_labels(sdk_factory) -> None:
    """#17142: legacy code symbols must not surface in the Product filter or map,
    whatever kind they carry (the filter reads kinds the admission guard never
    classifies, plus tag and owner options)."""
    sdk = sdk_factory()
    try:
        product = sdk.create_entity(
            "object", "Real Product", objectKind="product-strategy:product"
        )["node"]["id"]
        area = sdk.create_entity(
            "object", "FalkorDB projection", objectKind="product-strategy:component"
        )["node"]["id"]
        software = sdk.create_entity(
            "object", "FalkorDB Graph Engine", objectKind="dev:software"
        )["node"]["id"]
        segment = sdk.create_entity(
            "object", "Series A Technical Founders", objectKind="product-strategy:customerSegment"
        )["node"]["id"]
        owner = sdk.create_entity(
            "subject", "Platform Reliability", subjectKind="core:Team"
        )["node"]["id"]
        leaks = [
            sdk.create_entity(
                "object", name, objectKind=kind
            )["node"]["id"]
            for name, kind in (
                ("_absorbed_point_result", "product-strategy:component"),
                (":Source canonical id", "product-strategy:component"),
                ("BusinessModelMap", "product-strategy:component"),
                ("getWorkCascade", "product-strategy:component"),
                ("cut_commit_verdict()", "product-strategy:component"),
                ("entity_resolver.py", "dev:software"),
                ("cut_commit_verdict()", "dev:software"),
                ("_absorbed_point_result", "product-strategy:customerSegment"),
            )
        ]
        leak_owner = sdk.create_entity(
            "subject", "entity_resolver.py", subjectKind="core:Team"
        )["node"]["id"]
        g = sdk._get_proj().g
        g.query(
            "CREATE (t:Tag {id:'tag_leak', name:'_absorbed_point_result'})"
            "CREATE (k:Tag {id:'tag_real', name:'checkout'})"
            "WITH t, k MATCH (a:Object {id:$aid}), (b:Object {id:$bid}) "
            "MERGE (a)-[:TAGGED]->(t) MERGE (b)-[:TAGGED]->(k)",
            params={"aid": product, "bid": area},
        )

        opts = focus_bar_options(sdk)
        product_ids = {p["id"] for p in opts["products"]}
        product_labels = {p["label"] for p in opts["products"]}
        assert {product, area, software} <= product_ids
        assert not product_ids & set(leaks)
        assert "_absorbed_point_result" not in product_labels
        assert "checkout" in product_labels

        segment_ids = {s["id"] for s in opts["segments"]}
        assert segment in segment_ids
        assert not segment_ids & set(leaks)

        owner_ids = {o["id"] for o in opts["owners"]}
        assert owner in owner_ids
        assert leak_owner not in owner_ids

        spine = business_spine_projection(sdk, limit=50)
        spine_ids = {c["id"] for c in spine["items"]}
        assert area in spine_ids
        assert not spine_ids & set(leaks)
    finally:
        sdk.close()


def test_focus_bar_prioritizes_products_over_components_and_is_scalar(
    sdk_factory, monkeypatch
) -> None:
    sdk = sdk_factory()
    try:
        for i in range(5):
            sdk.create_entity(
                "object", f"AAA Component {i}",
                objectKind="product-strategy:component",
            )
        product = sdk.create_entity(
            "object", "Zzz Product", objectKind="product-strategy:product"
        )["node"]["id"]
        proj = sdk._get_proj()
        recorder = _RecordingGraph(proj.g)
        monkeypatch.setattr(proj, "g", recorder)
        opts = focus_bar_options(sdk, limit=5)
        _assert_indexed_scalar_queries(recorder.queries)
        assert product in {p["id"] for p in opts["products"]}
    finally:
        sdk.close()


def test_work_and_goal_cascade_batch_queries_are_indexed_and_scalar(
    sdk_factory, monkeypatch
) -> None:
    sdk = sdk_factory()
    try:
        goal = sdk.create_entity(
            "object", "Cut onboarding time", objectKind="core:goal", goalState="active"
        )["node"]["id"]
        epic = sdk.create_entity(
            "object", "Onboarding Epic", objectKind="dev:epic", status="live"
        )["node"]["id"]
        task = sdk.create_entity(
            "object", "Wire onboarding", objectKind="core:WorkItem", status="live"
        )["node"]["id"]
        sdk.link_entities("addresses", epic, goal, direction="->")
        sdk.link_entities("hasPart", epic, task)
        _write(
            sdk,
            "MATCH (e:Object {id:$eid}) SET e.embedding = [1.0, 2.0], "
            "e.text = 'large child blob'",
            {"eid": epic},
        )

        proj = sdk._get_proj()
        recorder = _RecordingGraph(proj.g)
        monkeypatch.setattr(proj, "g", recorder)
        work = work_cascade_projection(sdk, group_by="goal")
        _assert_indexed_scalar_queries(recorder.queries)
        assert [g["id"] for g in work["groups"]] == [goal]

        children = _batch_work_children(
            proj.g,
            [goal],
            structural_out={"hasPart", "contains"},
            structural_in={"addresses", "partOfSprint", "realises"},
        )
        assert [c["child_id"] for c in children[goal]] == [epic]
        child_props = children[goal][0]["child_props"]
        assert "embedding" not in child_props and "text" not in child_props
        assert child_props.get("name") == "Onboarding Epic"

        recorder.queries.clear()
        steps = _cascade_children_step(
            proj.g,
            goal,
            structural_out={"hasPart", "contains"},
            structural_in={"addresses", "partOfSprint", "realises"},
        )
        _assert_indexed_scalar_queries(recorder.queries)
        assert any(s["child_id"] == epic for s in steps)
        step_props = next(s["child_props"] for s in steps if s["child_id"] == epic)
        assert "embedding" not in step_props and "text" not in step_props

        cascade = goal_cascade_projection(sdk, goal, depth=1)
        assert cascade["root"]["id"] == goal
        node_by_id = {n["id"]: n for n in cascade["nodes"]}
        assert epic in node_by_id
    finally:
        sdk.close()


def test_relation_guards_skos_broader_accepts_descendant_and_reverse() -> None:
    ok_haspart = relation_pair_verdict(
        "hasPart", "product-strategy:market", "gtm:icp",
        from_label="Object", to_label="Object",
    )
    assert ok_haspart.outcome == ACCEPT
    assert ok_haspart.payload is None

    ok_targets = relation_pair_verdict(
        "targets", "product-strategy:product", "gtm:icp",
        from_label="Object", to_label="Object",
    )
    assert ok_targets.outcome == ACCEPT

    rev = relation_pair_verdict(
        "hasPart", "gtm:icp", "product-strategy:market",
        from_label="Object", to_label="Object",
    )
    assert rev.outcome == REVERSED_PAIR
    assert rev.payload and rev.payload["rule"] == rg.RULE_REVERSED
    assert "hasPart" in rev.payload["declaredBetweenTheseKinds"]

    # A pure declared= override stays pure (no registry broader expansion).
    declared = {"hasPart": (("product-strategy:market",
                             "product-strategy:customerSegment"),)}
    pure = relation_pair_verdict(
        "hasPart", "product-strategy:market", "gtm:icp",
        from_label="Object", to_label="Object", declared=declared,
    )
    assert pure.outcome == UNDECLARED_PAIR

    # Registry-loaded declarations passed explicitly (SDK / connection dispatch)
    # still inherit SKOS broader endpoints.
    from tortoise.relation_guards import declared_relation_pairs
    loaded = relation_pair_verdict(
        "hasPart", "product-strategy:market", "gtm:icp",
        from_label="Object", to_label="Object",
        declared=declared_relation_pairs(), inherit_skos_broader=True,
    )
    assert loaded.outcome == ACCEPT

    # Both endpoints narrower than a declared pair pass the scope gate
    # (pm:issue inherits pm:card / core:WorkItem); multiple inherited pairs
    # remain ambiguous and abstain rather than picking one.
    both_narrow = relation_pair_verdict("hasPart", "pm:issue", "pm:issue")
    assert both_narrow.outcome == rg.ABSTAIN
    assert both_narrow.reason == rg.ABSTAIN_AMBIGUOUS_PAIR

    # Sub-kinds of an unambiguous declared pair are accepted via inheritance.
    inherited = relation_pair_verdict(
        "hasPart", "dev:epic", "dev:issue",
        from_label="Object", to_label="Object",
    )
    assert inherited.outcome == ACCEPT

    # A bare label shared by two namespaces must not inherit either chain.
    ambiguous = relation_pair_verdict("blocks", "issue", "pm:card")
    assert ambiguous.outcome != ACCEPT


def test_relation_guards_broader_fails_open_when_registry_unavailable(monkeypatch) -> None:
    import tortoise.domain_loader as dl

    def _boom():
        raise RuntimeError("registry down")

    monkeypatch.setattr(dl, "_get_registry", _boom)
    assert rg._skos_broader_ancestors("gtm:icp") == frozenset()
    # With declarations injected, the registry read is the only failure and the
    # exact declared pair still evaluates rather than raising or abstaining.
    declared = {"hasPart": (("product-strategy:market",
                             "product-strategy:customerSegment"),)}
    assert relation_pair_verdict(
        "hasPart", "product-strategy:market", "product-strategy:customerSegment",
        from_label="Object", to_label="Object", declared=declared,
        inherit_skos_broader=True,
    ).outcome == ACCEPT
    assert relation_pair_verdict("hasPart", "product-strategy:market", "gtm:icp").outcome == rg.ABSTAIN


def test_pack_manifest_gaps_and_finance_product_strategy_relations() -> None:
    from tortoise.pack_registry import CORE_RELATIONS, PackRegistry, default_packs_dir

    reg = PackRegistry(default_packs_dir())
    assert reg.load_all() == 9, reg.errors
    assert reg.errors == {}
    assert reg.unresolved_refs == {}
    finance = {(r["predicate"], r["fromKind"], r["toKind"]) for r in reg.get_pack("finance").relations}
    assert ("ownedBy", "finance:revenueStream", "Subject") in finance
    assert ("produces", "product-strategy:product", "finance:revenueStream") in finance
    core = {(r["predicate"], r["fromKind"], r["toKind"]) for r in CORE_RELATIONS}
    assert ("related", "core:risk", "core:goal") in core
    ps = {
        (r.get("predicate"), r.get("fromKind"), r.get("toKind"))
        for r in reg.get_pack("product-strategy").relations
    }
    assert ("related", "core:risk", "product-strategy:component") in ps
    assert ("related", "core:risk", "product-strategy:product") in ps
    assert relation_pair_verdict(
        "ownedBy", "finance:revenueStream", "core:team",
        from_label="Object", to_label="Subject",
    ).outcome == ACCEPT
    assert relation_pair_verdict(
        "produces", "product-strategy:product", "finance:revenueStream",
        from_label="Object", to_label="Object",
    ).outcome == ACCEPT


def test_target_quantity_and_dynamic_skos_values_survive_scalar_projection(
    sdk_factory, monkeypatch
) -> None:
    sdk = sdk_factory()
    try:
        goal = sdk.create_entity(
            "object", "Fast Query Latency", objectKind="core:goal", goalState="active"
        )["node"]["id"]
        ind = sdk.create_entity(
            "object", "P95 Latency", objectKind="core:indicator", status="live"
        )["node"]["id"]
        target = sdk.create_entity(
            "object", "Under 150ms", objectKind="core:target", status="live"
        )["node"]["id"]
        _write(
            sdk,
            "MATCH (t:Object {id:$tid}) "
            "SET t.quantityMinor = 150, t.quantityExponent = 0, t.unit = 'ms', "
            "t.comparator = '<=', t.embedding = [0.5, 0.6]",
            {"tid": target},
        )
        sdk.link_entities("measuredBy", goal, ind)
        sdk.link_entities("hasTarget", ind, target)

        proj = sdk._get_proj()
        recorder = _RecordingGraph(proj.g)
        monkeypatch.setattr(proj, "g", recorder)
        cascade = goal_cascade_projection(sdk, goal, depth=1)
        _assert_indexed_scalar_queries(recorder.queries)

        indicators = cascade.get("indicators") or []
        assert indicators, "goal cascade must include measuredBy indicator"
        targets = indicators[0].get("targets") or []
        assert targets, "indicator must include hasTarget target"
        assert targets[0]["id"] == target
        assert targets[0]["quantity"] == 150.0

        # SKOS behavior.values fields (e.g. portfolio:allocationTarget -> targetPct)
        # also survive scalar projection through _ro_resolve_entity -> _model_project_node.
        _write(
            sdk,
            "CREATE (n:Object {id:'obj_alloc_target', name:'Core Equity Weight', "
            "objectKind:'portfolio:allocationTarget', status:'live', targetPct:25, "
            "embedding:[0.1, 0.2]})",
        )
        nbr = entity_neighborhood_projection(sdk, "obj_alloc_target")
        focal = nbr["entity"]
        assert focal["id"] == "obj_alloc_target"
        assert focal.get("values", {}).get("Target Pct") == 25
    finally:
        sdk.close()


def test_event_id_parents_and_related_decisions_survive_indexed_arms(
    sdk_factory, monkeypatch
) -> None:
    sdk = sdk_factory()
    try:
        epic = sdk.create_entity(
            "object", "Event-Backed Epic", objectKind="dev:epic", status="live"
        )["node"]["id"]
        _write(
            sdk,
            "CREATE (ev:Event {eventId:'ev_work_parent_01', name:'Launch Milestone', "
            "eventKind:'core:milestone', status:'live'})",
        )
        _write(
            sdk,
            "MATCH (c:Object {id:$eid}), (ev:Event {eventId:'ev_work_parent_01'}) "
            "CREATE (c)-[:addresses]->(ev)",
            {"eid": epic},
        )
        _write(
            sdk,
            "CREATE (dec:Event {eventId:'ev_dec_01', name:'Approve Launch', "
            "eventKind:'core:decision', status:'live'}) "
            "WITH dec "
            "MATCH (ev:Event {eventId:'ev_work_parent_01'}) "
            "CREATE (ev)-[:consideredIn]->(dec)",
        )

        proj = sdk._get_proj()
        recorder = _RecordingGraph(proj.g)
        monkeypatch.setattr(proj, "g", recorder)

        children = _batch_work_children(
            proj.g,
            ["ev_work_parent_01"],
            structural_out={"hasPart", "contains"},
            structural_in={"addresses", "partOfSprint", "realises"},
        )
        assert [c["child_id"] for c in children.get("ev_work_parent_01", [])] == [epic]
        _assert_indexed_scalar_queries(recorder.queries)

        recorder.queries.clear()
        related = _collect_related_decisions(proj.g, ["ev_work_parent_01"])
        assert any(d["decision_id"] == "ev_dec_01" for d in related)
        _assert_indexed_scalar_queries(recorder.queries)

        recorder.queries.clear()
        lazy = work_cascade_projection(sdk, parent_id="ev_work_parent_01")
        assert [item["id"] for item in lazy["items"]] == [epic]
        assert all(not _COALESCE_IN.search(q) for q in recorder.queries)
    finally:
        sdk.close()


def test_focus_bar_product_tie_break_is_deterministic_by_id(sdk_factory) -> None:
    sdk = sdk_factory()
    try:
        _write(
            sdk,
            "CREATE (a:Object {id:'prod_z', name:'Same Product', "
            "objectKind:'product-strategy:product', status:'live'}) "
            "CREATE (b:Object {id:'prod_a', name:'Same Product', "
            "objectKind:'product-strategy:product', status:'live'})",
        )
        opts = focus_bar_options(sdk, limit=10)
        same_ids = [p["id"] for p in opts["products"] if p["label"] == "Same Product"]
        assert same_ids == ["prod_a", "prod_z"]
    finally:
        sdk.close()


def test_batch_unwind_queries_compile_to_index_scan_never_all_node_scan(
    sdk_factory, monkeypatch
) -> None:
    """Every UNWIND batch arm in sense_making.py must isolate its indexed lookup
    behind a `WITH` barrier so FalkorDB never flips the plan into an
    `All Node Scan` or `Node By Label Scan` inside `Unwind`."""
    from tortoise.sense_making import _collect_owners_for_entities

    sdk = sdk_factory()
    try:
        prod = sdk.create_entity(
            "object", "Plan Audit Product", objectKind="product-strategy:product"
        )["node"]["id"]
        goal = sdk.create_entity(
            "object", "Plan Audit Goal", objectKind="core:goal", goalState="active"
        )["node"]["id"]
        epic = sdk.create_entity(
            "object", "Plan Audit Epic", objectKind="dev:epic", status="live"
        )["node"]["id"]
        owner = sdk.create_entity(
            "subject", "Plan Audit Team", subjectKind="core:team"
        )["node"]["id"]
        sdk.link_entities("addresses", epic, goal, direction="->")
        sdk.link_entities("ownedBy", prod, owner)

        proj = sdk._get_proj()
        raw_g = proj.g
        recorder = _RecordingGraph(raw_g)
        monkeypatch.setattr(proj, "g", recorder)

        business_spine_projection(sdk, limit=50)
        _batch_work_children(
            proj.g,
            [goal],
            structural_out={"hasPart", "contains"},
            structural_in={"addresses", "partOfSprint", "realises"},
        )
        _collect_related_decisions(proj.g, [goal])
        _collect_owners_for_entities(
            proj.g,
            [prod],
            caches=(),
            registry=None,
            meta_cache={},
            catalog={},
            include_drafts=False,
            visibility=None,
        )

        unwind_arms: list[tuple[str, dict[str, Any] | None]] = []
        for q, params in recorder.calls:
            if "UNWIND " not in q:
                continue
            for arm in q.split(" UNION "):
                if "UNWIND " in arm:
                    unwind_arms.append((arm.strip(), params))
        assert unwind_arms, "expected UNWIND batch queries to be exercised"

        indexed_arm_re = re.compile(
            r"MATCH\s+\(\w+:(Object|Subject|Point|Event|Source)\s+\{(id|eventId|url):"
        )
        checked_indexed = 0
        for arm, params in unwind_arms:
            plan = [str(line).strip() for line in raw_g.explain(arm, params=params)]
            assert not any("All Node Scan" in line for line in plan), (
                f"FalkorDB flipped UNWIND arm to All Node Scan:\n{arm}\nPLAN: {plan}"
            )
            if indexed_arm_re.search(arm):
                checked_indexed += 1
                assert not any("Node By Label Scan" in line for line in plan), (
                    f"FalkorDB flipped indexed UNWIND arm to Node By Label Scan:\n"
                    f"{arm}\nPLAN: {plan}"
                )
                assert any("Node By Index Scan" in line for line in plan), (
                    f"Expected Node By Index Scan on indexed UNWIND arm:\n{arm}\nPLAN: {plan}"
                )
        assert checked_indexed >= 10
    finally:
        sdk.close()


def test_filtered_and_nested_projections_are_scalar_indexed_and_unwind_arms_explain(
    sdk_factory, monkeypatch
) -> None:
    """Filtered focus projections, Spine goal scope and full Goal Cascade issue
    only indexed scalar queries; every UNWIND arm explains to Node By Index Scan."""
    sdk = sdk_factory()
    try:
        product = sdk.create_entity(
            "object", "Filter Product", objectKind="product-strategy:product"
        )["node"]["id"]
        segment = sdk.create_entity(
            "object", "Filter Segment",
            objectKind="product-strategy:customerSegment",
        )["node"]["id"]
        owner = sdk.create_entity(
            "subject", "Filter Team", subjectKind="core:team"
        )["node"]["id"]
        goal = sdk.create_entity(
            "object", "Filtered Goal", objectKind="core:goal", goalState="active"
        )["node"]["id"]
        epic = sdk.create_entity(
            "object", "Filtered Epic", objectKind="dev:epic", status="live"
        )["node"]["id"]
        task = sdk.create_entity(
            "object", "Filtered Task", objectKind="core:WorkItem", status="live"
        )["node"]["id"]
        ind = sdk.create_entity(
            "object", "Filtered Indicator", objectKind="core:indicator", status="live"
        )["node"]["id"]
        tgt = sdk.create_entity(
            "object", "Filtered Target", objectKind="core:target", status="live"
        )["node"]["id"]
        dec = sdk.create_entity(
            "event", "Filtered Decision", eventKind="core:decision", status="live"
        )["node"]["id"]
        reading = sdk.create_entity(
            "event", "Filtered Reading", eventKind="measurement", status="live"
        )["node"]["id"]
        sdk.link_entities("addresses", product, goal, direction="->")
        sdk.link_entities("targets", product, segment)
        sdk.link_entities("ownedBy", goal, owner)
        sdk.link_entities("addresses", epic, goal, direction="->")
        sdk.link_entities("hasPart", epic, task)
        sdk.link_entities("measuredBy", goal, ind)
        sdk.link_entities("hasTarget", ind, tgt)
        sdk.link_entities("consideredIn", goal, dec)
        _write(
            sdk,
            "MATCH (i:Object {id:$iid}), (e:Event {id:$eid}) "
            "CREATE (e)-[:aboutObject]->(i) "
            "SET e.value = 5.0, e.unit = 'ms', e.startedAt = '2026-01-01T00:00:00Z'",
            {"iid": ind, "eid": reading},
        )

        proj = sdk._get_proj()
        raw_g = proj.g
        recorder = _RecordingGraph(raw_g)
        monkeypatch.setattr(proj, "g", recorder)

        business_spine_projection(
            sdk, product="Filter Product", limit=50
        )
        business_spine_projection(
            sdk, segment="Filter Segment", limit=50
        )
        business_spine_projection(
            sdk, owner="Filter Team", limit=50
        )
        business_spine_projection(sdk, goal_id=goal, limit=50)
        _assert_indexed_scalar_queries(recorder.queries)
        assert not any(re.search(r":Document\b", q) for q in recorder.queries), recorder.queries
        checked_spine = _explain_unwind_arms(raw_g, recorder.calls)
        assert checked_spine > 0

        recorder.queries.clear()
        recorder.calls.clear()
        cascade = goal_cascade_projection(sdk, goal, depth=2)
        _assert_indexed_scalar_queries(recorder.queries)
        assert not any(re.search(r":Document\b", q) for q in recorder.queries), recorder.queries
        assert cascade["root"]["id"] == goal
        assert cascade["indicators"] and cascade["indicators"][0]["readings"]
        assert any(d["decision_id"] == dec for d in cascade["related_decisions"])
        assert task in {n["id"] for n in cascade["nodes"]}
        checked_cascade = _explain_all_arms(raw_g, recorder.calls)
        assert checked_cascade > 0

        # Also explain newly converted UNWIND arms across list/decision/model paths.
        from tortoise.sense_making import (
            decision_argument_graph,
            list_sense_making_decisions,
            list_sense_making_goals,
            model_kind_instances,
        )

        recorder.queries.clear()
        recorder.calls.clear()
        list_sense_making_goals(sdk)
        list_sense_making_decisions(sdk)
        decision_argument_graph(sdk, dec)
        _assert_indexed_scalar_queries(recorder.queries)
        model_kind_instances(sdk, "core:goal")
        checked_extra = _explain_unwind_arms(raw_g, recorder.calls)
        assert checked_extra > 0
    finally:
        sdk.close()


def test_skos_scalar_map_consumer_includes_pack_declared_values(sdk_factory) -> None:
    """_skos_value_fields / _entity_scalar_map must carry pack-declared
    behavior.values fields (e.g. portfolio targetPct) into scalar-map consumers."""
    from types import SimpleNamespace

    from tortoise.sense_making import (
        _entity_scalar_map,
        _skos_value_fields,
    )

    assert "targetPct" in _skos_value_fields()
    assert "targetPct: n.targetPct" in _entity_scalar_map("n")
    fake_cache = SimpleNamespace(
        _concepts={
            "c1": SimpleNamespace(
                behavior={"values": [{"name": "dynamicPackField"}]}
            )
        }
    )
    fake_registry = SimpleNamespace(concept_cache=fake_cache)
    assert "dynamicPackField" in _skos_value_fields(
        caches=(fake_cache,), registry=fake_registry
    )

    sdk = sdk_factory()
    try:
        parent = sdk.create_entity(
            "object", "SKOS Parent Project", objectKind="core:Project"
        )["node"]["id"]
        child = sdk.create_entity(
            "object", "SKOS Scalar Child", objectKind="core:WorkItem", status="live"
        )["node"]["id"]
        _write(
            sdk,
            "MATCH (c:Object {id:$cid}) SET c.targetPct = 42",
            {"cid": child},
        )
        sdk.link_entities("hasPart", parent, child)
        children = _batch_work_children(
            sdk._get_proj().g,
            [parent],
            structural_out={"hasPart"},
            structural_in={"addresses"},
        )
        assert [c["child_id"] for c in children[parent]] == [child]
        assert children[parent][0]["child_props"].get("targetPct") == 42
    finally:
        sdk.close()


def test_ro_resolve_entity_preserves_graph_local_skos_behavior_values(sdk_factory) -> None:
    """_ro_resolve_entity must forward graph-local SKOS concept caches so
    custom behavior.values fields are projected on entity_neighborhood_projection."""
    from tortoise.sense_making import entity_neighborhood_projection

    sdk = sdk_factory()
    try:
        _write(
            sdk,
            "MERGE (s:ConceptScheme {id: $sid, slug: $sslug, role: $role}) "
            "CREATE (c:Concept {id: $cid, schemeId: s.id, slug: $cslug, "
            "prefLabel: $pl, schemeRole: $role, status: $st, behaviorJson: $bj})"
            "-[:inScheme]->(s)",
            {
                "sid": "cs_object_types",
                "sslug": "core:objectTypes",
                "role": "kind",
                "cid": "c_custom_widget",
                "cslug": "custom:widget",
                "pl": "Widget",
                "st": "live",
                "bj": '{"values":[{"name":"customWidgetScore","label":"Widget Score"}]}',
            },
        )
        sdk._get_proj()._topic_snapshot = None
        # `custom:widget` is a graph-local historical kind, not a pack-declared
        # Object type; seed the row directly so the projection read is measured.
        obj_id = "obj-custom-widget-alpha"
        sdk._get_proj()._upsert_object({
            "id": obj_id,
            "name": "Custom Widget Alpha",
            "objectKind": "custom:widget",
            "object_kind": "custom:widget",
        })
        _write(
            sdk,
            "MATCH (o:Object {id:$oid}) SET o.customWidgetScore = 99",
            {"oid": obj_id},
        )
        nb = entity_neighborhood_projection(sdk, obj_id)
        values = nb["entity"].get("values") or {}
        assert values.get("Custom Widget Score") == 99
    finally:
        sdk.close()


def test_url_keyed_nodes_survive_indexed_arms(sdk_factory) -> None:
    """A url-keyed Object identity must resolve through the indexed url arms
    (pre-diff coalesce(id, eventId, url) semantics) in batch, anchor and
    single-entity doors."""
    from tortoise.sense_making import (
        business_spine_projection,
        decision_argument_graph,
        entity_history_and_sources,
    )

    sdk = sdk_factory()
    try:
        epic = sdk.create_entity(
            "object", "URL Parent Epic", objectKind="dev:epic", status="live"
        )["node"]["id"]
        product = sdk.create_entity(
            "object", "URL Scope Product",
            objectKind="product-strategy:product", status="live",
        )["node"]["id"]
        _write(
            sdk,
            "CREATE (p:Object {url:'https://ex.test/parent', name:'URL Parent', "
            "objectKind:'core:goal', status:'live'})",
        )
        _write(
            sdk,
            "MATCH (p:Object {url:'https://ex.test/parent'}), (c:Object {id:$cid}) "
            "CREATE (c)-[:addresses]->(p)",
            {"cid": epic},
        )
        parent_goal = sdk.create_entity(
            "object", "URL Parent Goal", objectKind="core:goal", status="live"
        )["node"]["id"]
        parent_goal_url = "https://ex.test/parent-goal-url"
        _write(
            sdk,
            "CREATE (pg:Object {url:$u, name:'URL Parent Goal', objectKind:'core:goal', status:'live'}) "
            "WITH pg MATCH (p:Object {url:'https://ex.test/parent'}) "
            "CREATE (pg)-[:hasPart]->(p)",
            {"u": parent_goal_url},
        )
        rel_item = sdk.create_entity(
            "object", "URL Related Note", objectKind="core:goal", status="live"
        )["node"]["id"]
        _write(
            sdk,
            "MATCH (p:Object {url:'https://ex.test/parent'}), (c:Object {id:$cid}) "
            "CREATE (c)-[:addresses]->(p)",
            {"cid": product},
        )
        _write(
            sdk,
            "MATCH (pg:Object {id:$pgid}), (p:Object {url:'https://ex.test/parent'}) "
            "CREATE (pg)-[:hasPart]->(p)",
            {"pgid": parent_goal},
        )
        _write(
            sdk,
            "MATCH (p:Object {url:'https://ex.test/parent'}), (r:Object {id:$rid}) "
            "CREATE (p)-[:related]->(r)",
            {"rid": rel_item},
        )
        # URL-only indicator + 5.0 ms measurement + URL-only attached & standalone targets
        ind_url = "https://ex.test/ind"
        tgt_attached_url = "https://ex.test/tgt-attached"
        tgt_orphan_url = "https://ex.test/tgt-orphan"
        _write(
            sdk,
            "CREATE (ind:Object {url:$iurl, name:'URL Latency', objectKind:'core:indicator', status:'live'}), "
            "(ta:Object {url:$taurl, name:'Under 10ms', objectKind:'core:target', comparator:'<=', threshold:10.0, status:'live'}), "
            "(to:Object {url:$tourl, name:'Goal Target', objectKind:'core:target', comparator:'>=', threshold:1.0, status:'live'}), "
            "(m:Event {id:'meas-url-1', eventKind:'measurement', value:5.0, unit:'ms', startedAt:'2026-12-20T00:00:00Z', status:'live'}) "
            "WITH ind, ta, to, m "
            "MATCH (p:Object {url:$purl}) "
            "CREATE (p)-[:measuredBy]->(ind), (ind)-[:hasTarget]->(ta), (p)-[:hasTarget]->(to), (m)-[:aboutObject]->(ind)",
            {
                "iurl": ind_url,
                "taurl": tgt_attached_url,
                "tourl": tgt_orphan_url,
                "purl": "https://ex.test/parent",
            },
        )
        children = _batch_work_children(
            sdk._get_proj().g,
            ["https://ex.test/parent"],
            structural_out={"hasPart", "contains"},
            structural_in={"addresses", "partOfSprint", "realises"},
        )
        assert [c["child_id"] for c in children.get("https://ex.test/parent", [])] == [epic]

        spine = business_spine_projection(sdk, goal_id="https://ex.test/parent", limit=50)
        assert any(item["id"] == product for item in spine["items"])

        url = "https://ex.test/parent"
        assert entity_neighborhood_projection(sdk, url)["entity"]["id"] == url
        assert entity_history_and_sources(sdk, url)["entity"]["id"] == url
        cascade = goal_cascade_projection(sdk, url, depth=1)
        assert cascade["root"]["id"] == url
        assert any(node["id"] == epic for node in cascade["nodes"])
        assert any(ctx["id"] == parent_goal for ctx in cascade["parent_contexts"])
        assert any(ctx["id"] == parent_goal_url for ctx in cascade["parent_contexts"]), (
            cascade["parent_contexts"]
        )
        assert any(nbr["id"] == rel_item for nbr in cascade["related_neighbors"])
        ind_entry = next((ind for ind in cascade["indicators"] if ind["id"] == ind_url), None)
        assert ind_entry is not None, cascade["indicators"]
        assert ind_entry["readings_unavailable"] is False
        assert any(r["value"] == 5.0 for r in ind_entry["readings"]), ind_entry["readings"]
        assert any(t["id"] == tgt_attached_url for t in ind_entry["targets"]), ind_entry["targets"]
        assert cascade["measurement_status"] != "no_target", cascade["measurement_status"]
        assert any(t["id"] == tgt_orphan_url for t in cascade["targets"]), cascade["targets"]
        assert any(item["id"] == epic for item in work_cascade_projection(sdk, parent_id=url)["items"])

        # Assert URL indicator uses the indexed anchor (kills M2 even when the
        # unanchored fallback query could still return the same reading via label scan).
        from tortoise.goal_judgement import _indicator_anchor, latest_readings

        raw_g = sdk._get_proj().g
        assert _indicator_anchor(raw_g, ind_url) == ("Object", "url")
        rec_g = _RecordingGraph(raw_g)
        sdk._get_proj().g = rec_g
        try:
            url_readings = latest_readings(sdk, ind_url)
            assert [r.value for r in url_readings] == [5.0]
        finally:
            sdk._get_proj().g = raw_g
        about_calls = [
            (q, p) for q, p in rec_g.calls if "aboutObject" in q and "EXPLAIN" not in q
        ]
        assert about_calls, rec_g.queries
        assert _explain_all_arms(raw_g, about_calls) >= 2

        # URL-only decisions stay out of decision_argument_graph until participation
        # and ranking lookups support URL identity (prevents misleading is_concluded/selected=[]).
        decision_url = "https://ex.test/decision"
        _write(
            sdk,
            "CREATE (:Event {url:$url, name:'URL Decision', eventKind:'decision', status:'live'})",
            {"url": decision_url},
        )
        with pytest.raises(SenseMakingNotFoundError):
            decision_argument_graph(sdk, decision_url)
    finally:
        sdk.close()


def test_id_beats_url_collision_in_goal_cascade(sdk_factory) -> None:
    """When a Point's id equals a URL-only Object's url, resolution precedence
    must match across root lookup and anchored child queries."""
    sdk = sdk_factory()
    try:
        shared_key = "https://ex.test/collision"
        epic = sdk.create_entity(
            "object", "URL Object Child", objectKind="dev:epic", status="live"
        )["node"]["id"]
        _write(
            sdk,
            "CREATE (p:Object {url:$k, name:'URL Object', objectKind:'core:goal', status:'live'})",
            {"k": shared_key},
        )
        _write(
            sdk,
            "MATCH (p:Object {url:$k}), (c:Object {id:$cid}) CREATE (c)-[:addresses]->(p)",
            {"k": shared_key, "cid": epic},
        )
        _write(
            sdk,
            "CREATE (:Point {id:$k, content:'Colliding Point', status:'live'})",
            {"k": shared_key},
        )

        cascade = goal_cascade_projection(sdk, shared_key, depth=1)
        assert cascade["root"]["layer"] == "Point"
        assert cascade["root"]["id"] == shared_key
        assert cascade["nodes"] == []
    finally:
        sdk.close()


def test_op_type_only_operator_does_not_shadow_url_object_anchor(sdk_factory) -> None:
    """A Point carrying op_type (without is_operator) must be excluded from
    _resolve_indexed_anchor so it cannot shadow a URL-only Object."""
    sdk = sdk_factory()
    try:
        shared_key = "https://ex.test/op-collision"
        epic = sdk.create_entity(
            "object", "URL Object Child Via Op Collision", objectKind="dev:epic", status="live"
        )["node"]["id"]
        _write(
            sdk,
            "CREATE (p:Object {url:$k, name:'URL Object', objectKind:'core:goal', status:'live'})",
            {"k": shared_key},
        )
        _write(
            sdk,
            "MATCH (p:Object {url:$k}), (c:Object {id:$cid}) CREATE (c)-[:addresses]->(p)",
            {"k": shared_key, "cid": epic},
        )
        _write(
            sdk,
            "CREATE (:Point {id:$k, op_type:'IMPL', status:'live'})",
            {"k": shared_key},
        )

        cascade = goal_cascade_projection(sdk, shared_key, depth=1)
        assert cascade["root"]["layer"] == "Object"
        assert cascade["root"]["id"] == shared_key
        assert any(node["id"] == epic for node in cascade["nodes"])
    finally:
        sdk.close()


@pytest.mark.parametrize("kind", ["object_id", "object_url", "event_id"])
def test_latest_readings_excludes_superseded_readings_for_all_indicator_identities(
    sdk_factory, kind: str
) -> None:
    """Both supersession sweep queries in latest_readings must reuse the resolved
    anchor predicate so retracted successors still suppress superseded readings
    on Object.url and Event.eventId indicators."""
    from tortoise.goal_judgement import latest_readings

    sdk = sdk_factory()
    try:
        ind_key = f"https://ex.test/sup-ind/{kind}" if kind == "object_url" else f"sup-ind-{kind}"
        if kind == "object_id":
            _write(sdk, "CREATE (:Object {id:$k, objectKind:'core:indicator', status:'live'})", {"k": ind_key})
            match_ind = "MATCH (o:Object {id:$k})"
        elif kind == "object_url":
            _write(sdk, "CREATE (:Object {url:$k, objectKind:'core:indicator', status:'live'})", {"k": ind_key})
            match_ind = "MATCH (o:Object {url:$k})"
        else:
            _write(sdk, "CREATE (:Event {eventId:$k, eventKind:'indicator', status:'live'})", {"k": ind_key})
            match_ind = "MATCH (o:Event {eventId:$k})"

        _write(
            sdk,
            f"{match_ind} "
            "CREATE (m1:Event {id:$m1, eventKind:'measurement', value:5.0, unit:'ms', "
            "  startedAt:'2026-12-20T00:00:00Z', status:'live'}), "
            "(m2:Event {id:$m2, eventKind:'measurement', value:9.0, unit:'ms', "
            "  startedAt:'2026-12-21T00:00:00Z', status:'retracted', supersedesEventId:$m1}), "
            "(m3:Event {id:$m3, eventKind:'measurement', value:7.0, unit:'ms', "
            "  startedAt:'2026-12-22T00:00:00Z', status:'live'}) "
            "CREATE (m1)-[:aboutObject]->(o), (m2)-[:aboutObject]->(o), (m3)-[:aboutObject]->(o)",
            {
                "k": ind_key,
                "m1": f"m1-{kind}",
                "m2": f"m2-{kind}",
                "m3": f"m3-{kind}",
            },
        )
        # The superseded m1 is dropped and the live m3 survives, so a door that
        # fails to anchor the indicator cannot pass by returning an empty list.
        assert [r.value for r in latest_readings(sdk, ind_key)] == [7.0]
    finally:
        sdk.close()


def test_indicator_anchor_precedence_matches_entity_resolution(sdk_factory) -> None:
    """An id shared by a Point and an Object resolves to the same layer through
    both the root resolver and the indicator anchor."""
    from tortoise.goal_judgement import _indicator_anchor
    from tortoise.sense_making import _resolve_indexed_anchor

    sdk = sdk_factory()
    try:
        shared = "shared-id-collision"
        _write(
            sdk,
            "CREATE (:Point {id:$k, content:'Colliding Point', status:'live'}), "
            "(:Object {id:$k, name:'Colliding Object', status:'live'})",
            {"k": shared},
        )
        g = sdk._get_proj().g
        assert _resolve_indexed_anchor(g, shared) == ("Point", "id")
        assert _indicator_anchor(g, shared) == ("Point", "id")
    finally:
        sdk.close()


def test_op_type_only_operator_does_not_shadow_url_indicator_readings(sdk_factory) -> None:
    """An operator Point carrying op_type (without is_operator) must not shadow
    a URL-only indicator inside _indicator_anchor."""
    from tortoise.goal_judgement import _indicator_anchor

    sdk = sdk_factory()
    try:
        goal_id = sdk.create_entity("object", "Op Ind Goal", objectKind="core:goal", status="live")["node"]["id"]
        ind_url = "https://ex.test/op-shadow-ind"
        tgt_url = "https://ex.test/op-shadow-tgt"
        _write(
            sdk,
            "CREATE (:Point {id:$iurl, op_type:'IMPL', status:'live'}), "
            "(ind:Object {url:$iurl, name:'Shadowed Latency', objectKind:'core:indicator', status:'live'}), "
            "(t:Object {url:$turl, name:'Under 10ms', objectKind:'core:target', comparator:'<=', threshold:10.0, status:'live'}), "
            "(m:Event {id:'m-op-shadow', eventKind:'measurement', value:5.0, unit:'ms', startedAt:'2026-12-20T00:00:00Z', status:'live'}) "
            "WITH ind, t, m "
            "MATCH (g:Object {id:$gid}) "
            "CREATE (g)-[:measuredBy]->(ind), (ind)-[:hasTarget]->(t), (m)-[:aboutObject]->(ind)",
            {"gid": goal_id, "iurl": ind_url, "turl": tgt_url},
        )
        assert _indicator_anchor(sdk._get_proj().g, ind_url) == ("Object", "url")
        cascade = goal_cascade_projection(sdk, goal_id, depth=1)
        ind_entry = next((ind for ind in cascade["indicators"] if ind["id"] == ind_url), None)
        assert ind_entry is not None, cascade["indicators"]
        assert ind_entry["readings_unavailable"] is False
        assert [r["value"] for r in ind_entry["readings"]] == [5.0]
        assert any(t["id"] == tgt_url for t in ind_entry["targets"])
    finally:
        sdk.close()


def test_source_sharing_url_with_indicator_does_not_hijack_targets_or_readings(
    sdk_factory,
) -> None:
    """When a Source shares its url with a URL-only Object indicator, target,
    feed and reading queries must preserve the indicator's own layer identity."""
    sdk = sdk_factory()
    try:
        goal_id = sdk.create_entity(
            "object", "Source Collision Goal", objectKind="core:goal", status="live"
        )["node"]["id"]
        shared_url = "https://ex.test/shared-ind-source"
        real_tgt_url = "https://ex.test/real-target"
        wrong_tgt_url = "https://ex.test/wrong-target"
        real_feed_url = "https://feed.example.test/shared-real-feed"
        wrong_feed_url = "https://feed.example.test/shared-wrong-feed"
        _write(
            sdk,
            "CREATE (ind:Object {url:$u, name:'URL Indicator', objectKind:'core:indicator', status:'live'}), "
            "(src:Source {url:$u, name:'Colliding Source'}), "
            "(feed:Source {url:$furl, name:'Real Feed', sourceKind:'dashboard'}), "
            "(wrong_feed:Source {url:$wfurl, name:'Wrong Feed', sourceKind:'dashboard'}), "
            "(rt:Object {url:$rturl, name:'Real Target', objectKind:'core:target', comparator:'<=', threshold:10.0, status:'live'}), "
            "(wt:Object {url:$wturl, name:'Wrong Target', objectKind:'core:target', comparator:'<=', threshold:1.0, status:'live'}), "
            "(m:Event {id:'m-shared-src', eventKind:'measurement', value:5.0, unit:'ms', amountMinor:500, currency:'USD', startedAt:'2026-12-20T00:00:00Z', status:'live'}), "
            "(mw:Event {id:'m-shared-src-wrong', eventKind:'measurement', value:99.0, unit:'ms', amountMinor:9900, currency:'EUR', startedAt:'2026-12-21T00:00:00Z', status:'live'}) "
            "WITH ind, src, feed, wrong_feed, rt, wt, m, mw "
            "MATCH (g:Object {id:$gid}) "
            "CREATE (g)-[:measuredBy]->(ind), (ind)-[:hasTarget]->(rt), (src)-[:hasTarget]->(wt), "
            "       (ind)-[:references]->(feed), (src)-[:references]->(wrong_feed), "
            "       (m)-[:aboutObject]->(ind), (mw)-[:aboutObject]->(src)",
            {
                "gid": goal_id,
                "u": shared_url,
                "rturl": real_tgt_url,
                "wturl": wrong_tgt_url,
                "furl": real_feed_url,
                "wfurl": wrong_feed_url,
            },
        )
        cascade = goal_cascade_projection(sdk, goal_id, depth=1)
        ind_entry = next((ind for ind in cascade["indicators"] if ind["id"] == shared_url), None)
        assert ind_entry is not None, cascade["indicators"]
        assert [t["id"] for t in ind_entry["targets"]] == [real_tgt_url]
        assert [r["value"] for r in ind_entry["readings"]] == [5.0]
        assert ind_entry["readings"][0]["amount_minor"] == 500
        assert ind_entry["readings"][0]["currency"] == "USD"
        feed_ids = {s["id"] for s in ind_entry["feed"]["sources"]}
        assert real_feed_url in feed_ids, ind_entry["feed"]["sources"]
        assert wrong_feed_url not in feed_ids, ind_entry["feed"]["sources"]
        from tortoise.sense_making import _supplement_reading_fallbacks

        fb = _supplement_reading_fallbacks(
            sdk._get_proj().g,
            shared_url,
            ["m-shared-src", "m-shared-src-wrong"],
            indicator_label="Object",
            indicator_anchor=("Object", "url"),
        )
        assert "m-shared-src" in fb
        assert "m-shared-src-wrong" not in fb
    finally:
        sdk.close()


def test_latest_readings_enforces_operator_exclusion_on_fallback_and_shared_url(
    sdk_factory,
) -> None:
    """Operator Points must be excluded from latest_readings both on fallback
    (when _indicator_anchor returns None) and when sharing a url with a valid Point."""
    from tortoise.goal_judgement import _indicator_anchor, latest_readings
    from tortoise.sense_making import entity_history_and_sources

    sdk = sdk_factory()
    try:
        op_url = "https://ex.test/op-only-ind"
        shared_url = "https://ex.test/shared-point-op-ind"
        _write(
            sdk,
            "CREATE (op1:Point {url:$opu, op_type:'IMPL', status:'live'}), "
            "(m1:Event {id:'m-op-only', eventKind:'measurement', value:42.0, unit:'ms', startedAt:'2026-12-20T00:00:00Z', status:'live'}), "
            "(p:Point {url:$su, content:'Valid indicator', status:'live'}), "
            "(op2:Point {url:$su, op_type:'IMPL', status:'live'}), "
            "(mp:Event {id:'m-valid-pt', eventKind:'measurement', value:10.0, unit:'ms', startedAt:'2026-12-20T00:00:00Z', status:'live'}), "
            "(mvold:Event {id:'m-valid-old', eventKind:'measurement', value:3.0, unit:'ms', startedAt:'2026-12-19T00:00:00Z', status:'live'}), "
            "(mvsup:Event {id:'m-valid-sup', eventKind:'measurement', value:4.0, unit:'ms', startedAt:'2026-12-19T12:00:00Z', status:'retracted', supersedesEventId:'m-valid-old'}), "
            "(mop:Event {id:'m-op-pt', eventKind:'measurement', value:51.0, unit:'ms', startedAt:'2026-12-20T00:00:00Z', status:'live'}), "
            "(sop:Event {id:'op-sup-event', eventKind:'measurement', value:99.0, unit:'ms', startedAt:'2026-12-21T00:00:00Z', status:'retracted', supersedesEventId:'m-valid-pt'}) "
            "CREATE (m1)-[:aboutObject]->(op1), (mp)-[:aboutObject]->(p), (mvold)-[:aboutObject]->(p), (mvsup)-[:aboutObject]->(p), (mop)-[:aboutObject]->(op2), (sop)-[:aboutObject]->(op2)",
            {"opu": op_url, "su": shared_url},
        )
        assert _indicator_anchor(sdk._get_proj().g, op_url) is None
        assert latest_readings(sdk, op_url) == []
        assert [r.value for r in latest_readings(sdk, shared_url)] == [10.0]

        # An operator Point created before a valid Point sharing its url must not
        # shadow the valid entity through the single-entity resolver.
        shadow_url = "https://ex.test/shadowed-by-op"
        _write(
            sdk,
            "CREATE (op:Point {url:$u, op_type:'IMPL', status:'live'}), "
            "(p:Point {url:$u, content:'Valid shadowed point', status:'live'})",
            {"u": shadow_url},
        )
        history = entity_history_and_sources(sdk, shadow_url)
        assert history["entity"]["id"] == shadow_url
        assert history["entity"]["layer"] == "Point"
    finally:
        sdk.close()


def test_url_only_indicator_history_reads_boundary_and_readings(
    sdk_factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """entity_history_and_sources must resolve definition_boundary and readings
    for URL-only non-Source indicators and honor definitionChangedAt, even when
    a colliding operator Point carries that URL as its id."""
    from tortoise import sense_making
    from tortoise.goal_judgement import Target, definition_boundary, judge
    from tortoise.sense_making import entity_history_and_sources

    sdk = sdk_factory()
    try:
        ind_url = "https://ex.test/url-hist-ind"
        _write(
            sdk,
            "CREATE (ind:Object {url:$u, name:'URL Hist Metric', objectKind:'core:indicator', status:'live'}), "
            "(m:Event {id:'m-url-hist', eventKind:'measurement', value:5.0, unit:'ms', "
            "  startedAt:'2026-12-10T00:00:00Z', status:'live'}) "
            "CREATE (m)-[:aboutObject]->(ind)",
            {"u": ind_url},
        )
        orig_latest_readings = sense_making.latest_readings
        captured_anchors: list[tuple[str, str] | None] = []

        def _spy_latest_readings(*args: Any, **kwargs: Any) -> Any:
            captured_anchors.append(kwargs.get("indicator_anchor"))
            return orig_latest_readings(*args, **kwargs)

        monkeypatch.setattr(sense_making, "latest_readings", _spy_latest_readings)
        hist = entity_history_and_sources(sdk, ind_url)
        assert captured_anchors == [("Object", "url")]
        assert hist["boundary_unreadable"] is False
        assert hist["readings_unavailable"] is False
        assert [r["value"] for r in hist["readings"]] == [5.0]

        _write(
            sdk,
            "MATCH (ind:Object {url:$u}) SET ind.definitionChangedAt = '2026-12-15T00:00:00Z'",
            {"u": ind_url},
        )
        hist_after = entity_history_and_sources(sdk, ind_url)
        assert hist_after["boundary_unreadable"] is False
        assert hist_after["readings_unavailable"] is False
        assert hist_after["readings"] == []

        goal_id = sdk.create_entity(
            "object", "Boundary Collision Goal", objectKind="core:goal", status="live"
        )["node"]["id"]
        _write(
            sdk,
            "CREATE (:Point {id:$u, op_type:'IMPL', status:'live'})",
            {"u": ind_url},
        )
        assert definition_boundary(sdk, ind_url) == "2026-12-15T00:00:00Z"
        hist_col = entity_history_and_sources(sdk, ind_url)
        assert hist_col["boundary_unreadable"] is False
        assert hist_col["readings_unavailable"] is False
        assert hist_col["readings"] == []
        judgement = judge(
            sdk,
            goal_id=goal_id,
            indicator_id=ind_url,
            target=Target(comparator="<=", threshold=10.0, dwell=1),
        )
        assert judgement.state == "unknown"
    finally:
        sdk.close()


def test_same_layer_object_id_does_not_hijack_url_indicator_measurements(
    sdk_factory,
) -> None:
    """When measuredBy resolves a URL-only Object indicator and an unrelated
    Object carries that URL as its id, target/reading/feed lookups stay pinned
    to the URL-only indicator while unresolved latest_readings keeps id-first order."""
    from tortoise.goal_judgement import latest_readings

    sdk = sdk_factory()
    try:
        goal_id = sdk.create_entity(
            "object", "Same Layer Goal", objectKind="core:goal", status="live"
        )["node"]["id"]
        shared_u = "https://ex.test/same-layer-ind"
        real_feed = "https://feed.example.test/real-feed"
        wrong_feed = "https://feed.example.test/wrong-feed"
        _write(
            sdk,
            "CREATE (ind:Object {url:$u, name:'Right URL Ind', objectKind:'core:indicator', status:'live'}), "
            "(other:Object {id:$u, name:'Wrong ID Ind', objectKind:'core:indicator', status:'live'}), "
            "(rf:Source {url:$rf, name:'Real Feed', sourceKind:'dashboard'}), "
            "(wf:Source {url:$wf, name:'Wrong Feed', sourceKind:'dashboard'}), "
            "(rt:Object {id:'right-target', name:'Right Target', objectKind:'core:target', comparator:'<=', threshold:10.0, status:'live'}), "
            "(wt:Object {id:'wrong-target', name:'Wrong Target', objectKind:'core:target', comparator:'<=', threshold:1.0, status:'live'}), "
            "(mr:Event {id:'m-same-right', eventKind:'measurement', value:5.0, unit:'ms', startedAt:'2026-12-20T00:00:00Z', status:'live'}), "
            "(mpoll:Event {id:'m-same-right', eventKind:'note', amountMinor:9900, currency:'EUR', status:'live'}), "
            "(mr2:Event {id:'m-same-right-amt', eventKind:'measurement', value:6.0, unit:'ms', amountMinor:500, currency:'USD', startedAt:'2026-12-19T00:00:00Z', status:'live'}), "
            "(mw:Event {id:'m-same-wrong', eventKind:'measurement', value:99.0, unit:'ms', amountMinor:9900, currency:'EUR', startedAt:'2026-12-20T00:00:00Z', status:'live'}) "
            "WITH ind, other, rf, wf, rt, wt, mr, mpoll, mr2, mw "
            "MATCH (g:Object {id:$gid}) "
            "CREATE (g)-[:measuredBy]->(ind), "
            "       (ind)-[:hasTarget]->(rt), (other)-[:hasTarget]->(wt), "
            "       (ind)-[:references]->(rf), (other)-[:references]->(wf), "
            "       (mr)-[:aboutObject]->(ind), (mr2)-[:aboutObject]->(ind), "
            "       (mpoll)-[:aboutObject]->(other), (mw)-[:aboutObject]->(other)",
            {"gid": goal_id, "u": shared_u, "rf": real_feed, "wf": wrong_feed},
        )
        cascade = goal_cascade_projection(sdk, goal_id, depth=1)
        ind_entry = next((ind for ind in cascade["indicators"] if ind["id"] == shared_u), None)
        assert ind_entry is not None, cascade["indicators"]
        assert [t["id"] for t in ind_entry["targets"]] == ["right-target"]
        assert [r["value"] for r in ind_entry["readings"]] == [5.0, 6.0]
        assert ind_entry["readings"][0]["amount_minor"] is None
        assert ind_entry["readings"][0]["currency"] is None
        assert ind_entry["readings"][1]["amount_minor"] == 500
        assert ind_entry["readings"][1]["currency"] == "USD"
        feed_ids = {s["id"] for s in ind_entry["feed"]["sources"]}
        assert real_feed in feed_ids
        assert wrong_feed not in feed_ids
        from tortoise.sense_making import _supplement_reading_fallbacks

        fb = _supplement_reading_fallbacks(
            sdk._get_proj().g,
            shared_u,
            ["m-same-right-amt", "m-same-wrong"],
            indicator_label="Object",
            indicator_anchor=("Object", "url"),
        )
        assert "m-same-right-amt" in fb
        assert "m-same-wrong" not in fb

        # Unresolved input retains global id-first precedence.
        assert [r.value for r in latest_readings(sdk, shared_u)] == [99.0]
    finally:
        sdk.close()


@pytest.mark.parametrize("operator_first", [True, False])
def test_same_label_op_type_point_url_collision_both_insertion_orders(
    sdk_factory,
    operator_first: bool,
) -> None:
    """Same-label op_type-only Point colliding by URL with a valid Point must be
    excluded before LIMIT 1 and during anchor rebinding regardless of creation order."""
    sdk = sdk_factory()
    try:
        shared_u = "https://ex.test/same-label-op-point"
        create_valid = (
            "CREATE (p:Point {url:$u, pointKind:'goal', content:'Valid Goal', status:'live'}), "
            "(c:Object {id:'valid-child', name:'Valid Child', objectKind:'core:epic', status:'live'}) "
            "CREATE (p)-[:hasPart]->(c)"
        )
        create_op = (
            "CREATE (op:Point {url:$u, op_type:'IMPL', content:'Op Node', status:'live'}), "
            "(oc:Object {id:'op-child', name:'Op Child', objectKind:'core:epic', status:'live'}) "
            "CREATE (op)-[:hasPart]->(oc)"
        )
        first, second = (create_op, create_valid) if operator_first else (create_valid, create_op)
        _write(sdk, first, {"u": shared_u})
        _write(sdk, second, {"u": shared_u})

        cascade = goal_cascade_projection(sdk, shared_u, depth=1)
        node_ids = {n["id"] for n in cascade["nodes"]}
        assert "valid-child" in node_ids, cascade["nodes"]
        assert "op-child" not in node_ids, cascade["nodes"]
    finally:
        sdk.close()


@pytest.mark.parametrize("excl_label", ["Tag", "Concept", "ConceptScheme", "GraphEvent"])
def test_definition_boundary_excludes_hybrid_labels_and_matches_eligible_anchor(
    sdk_factory,
    excl_label: str,
) -> None:
    """definition_boundary must exclude hybrid Concept/ConceptScheme/Tag/GraphEvent
    nodes (which sdk.get_entity returns without labels) and align with the same
    eligible anchor used by latest_readings and judge."""
    from tortoise.goal_judgement import (
        BOUNDARY_UNREADABLE,
        Target,
        definition_boundary,
        judge,
    )
    from tortoise.sense_making import entity_history_and_sources

    sdk = sdk_factory()
    try:
        u = f"https://ex.test/hybrid-boundary-{excl_label.lower()}"
        _write(sdk, f"CREATE (:Point:{excl_label} {{id:$u, status:'live'}})", {"u": u})
        assert definition_boundary(sdk, u) is BOUNDARY_UNREADABLE

        goal_id = sdk.create_entity(
            "object", f"Hybrid Goal {excl_label}", objectKind="core:goal", status="live"
        )["node"]["id"]
        _write(
            sdk,
            "CREATE (ind:Object {url:$u, name:'URL Ind', objectKind:'core:indicator', "
            "  definitionChangedAt:'2026-12-15T00:00:00Z', status:'live'}), "
            "(m:Event {id:$mid, eventKind:'measurement', value:5.0, unit:'ms', "
            "  startedAt:'2026-12-10T00:00:00Z', status:'live'}) "
            "CREATE (m)-[:aboutObject]->(ind)",
            {"u": u, "mid": f"m-hybrid-{excl_label.lower()}"},
        )
        assert definition_boundary(sdk, u) == "2026-12-15T00:00:00Z"
        hist = entity_history_and_sources(sdk, u)
        assert hist["boundary_unreadable"] is False
        assert hist["readings_unavailable"] is False
        assert hist["readings"] == []
        j = judge(
            sdk,
            goal_id=goal_id,
            indicator_id=u,
            target=Target(comparator="<=", threshold=10.0, dwell=1),
        )
        assert j.state == "unknown"

        # Eligible cross-layer collision: Object{id:'col-a', url:$obj_u} vs Subject{id:'col-a'}.
        col_id = f"col-a-{excl_label.lower()}"
        obj_u = f"https://ex.test/col-obj-{excl_label.lower()}"
        _write(
            sdk,
            "CREATE (s:Subject {id:$cid, name:'Subject Collide', status:'live'}), "
            "(o:Object {id:$cid, url:$ou, name:'Object Ind', objectKind:'core:indicator', "
            "  definitionChangedAt:'2026-12-15T00:00:00Z', status:'live'}), "
            "(m:Event {id:$mid, eventKind:'measurement', value:5.0, unit:'ms', "
            "  startedAt:'2026-12-10T00:00:00Z', status:'live'}) "
            "CREATE (m)-[:aboutObject]->(o)",
            {"cid": col_id, "ou": obj_u, "mid": f"m-col-{excl_label.lower()}"},
        )
        assert definition_boundary(sdk, col_id) == "2026-12-15T00:00:00Z"
        hist_col = entity_history_and_sources(sdk, obj_u)
        assert hist_col["boundary_unreadable"] is False
        assert hist_col["readings_unavailable"] is False
        assert hist_col["readings"] == []
        j_col = judge(
            sdk,
            goal_id=goal_id,
            indicator_id=col_id,
            target=Target(comparator="<=", threshold=10.0, dwell=1),
        )
        assert j_col.state == "unknown"
    finally:
        sdk.close()


@pytest.mark.parametrize("other_first", [True, False])
def test_shared_url_id_bearing_object_does_not_blend_into_url_only_indicator(
    sdk_factory,
    other_first: bool,
) -> None:
    """When a URL-only Object indicator shares its url with an ID-bearing Object,
    cascade, history, and judge must stay pinned to the URL-only node."""
    from tortoise.goal_judgement import Target, judge
    from tortoise.sense_making import entity_history_and_sources

    sdk = sdk_factory()
    try:
        goal_id = sdk.create_entity(
            "object", "Shared URL Pin Goal", objectKind="core:goal", status="live"
        )["node"]["id"]
        u = "https://ex.test/shared-url-two-objects"
        rf = "https://feed.example.test/pin-real-feed"
        wf = "https://feed.example.test/pin-wrong-feed"
        create_ind = (
            "CREATE (ind:Object {url:$u, name:'Right URL Ind', objectKind:'core:indicator', "
            "  definitionChangedAt:'2026-12-15T00:00:00Z', status:'live'}), "
            "(rf:Source {url:$rf, name:'Real Feed', sourceKind:'dashboard'}), "
            "(rt:Object {id:'pin-right-tgt', name:'Right Target', objectKind:'core:target', comparator:'<=', threshold:10.0, status:'live'}), "
            "(m_old:Event {id:'pin-m-old', eventKind:'measurement', value:5.0, unit:'ms', startedAt:'2026-12-10T00:00:00Z', status:'live'}) "
            "WITH ind, rf, rt, m_old "
            "MATCH (g:Object {id:$gid}) "
            "CREATE (g)-[:measuredBy]->(ind), (ind)-[:hasTarget]->(rt), "
            "       (ind)-[:references]->(rf), (m_old)-[:aboutObject]->(ind)"
        )
        create_other = (
            "CREATE (other:Object {id:'another', url:$u, name:'Other ID Object', status:'live'}), "
            "(wf:Source {url:$wf, name:'Wrong Feed', sourceKind:'dashboard'}), "
            "(wt:Object {id:'pin-wrong-tgt', name:'Wrong Target', objectKind:'core:target', comparator:'<=', threshold:1.0, status:'live'}), "
            "(m_other:Event {id:'pin-m-other', eventKind:'measurement', value:77.0, unit:'ms', startedAt:'2026-12-20T00:00:00Z', status:'live'}) "
            "CREATE (other)-[:hasTarget]->(wt), (other)-[:references]->(wf), (m_other)-[:aboutObject]->(other)"
        )
        first, second = (create_other, create_ind) if other_first else (create_ind, create_other)
        _write(sdk, first, {"gid": goal_id, "u": u, "rf": rf, "wf": wf})
        _write(sdk, second, {"gid": goal_id, "u": u, "rf": rf, "wf": wf})

        cascade = goal_cascade_projection(sdk, goal_id, depth=1)
        ind_entry = next((ind for ind in cascade["indicators"] if ind["id"] == u), None)
        assert ind_entry is not None, cascade["indicators"]
        assert [t["id"] for t in ind_entry["targets"]] == ["pin-right-tgt"]
        assert ind_entry["readings"] == []
        feed_ids = {s["id"] for s in ind_entry["feed"]["sources"]}
        assert rf in feed_ids
        assert wf not in feed_ids

        hist = entity_history_and_sources(sdk, u)
        assert hist["readings"] == []

        j = judge(
            sdk,
            goal_id=goal_id,
            indicator_id=u,
            target=Target(comparator="<=", threshold=10.0, dwell=1),
        )
        assert j.state == "unknown"

        _write(
            sdk,
            "MATCH (ind:Object {url:$u}) WHERE ind.id IS NULL "
            "CREATE (m_new:Event {id:'pin-m-new', eventKind:'measurement', value:6.0, unit:'ms', "
            "  startedAt:'2026-12-21T00:00:00Z', status:'live'}) "
            "CREATE (m_new)-[:aboutObject]->(ind)",
            {"u": u},
        )
        cascade_after = goal_cascade_projection(sdk, goal_id, depth=1)
        ind_after = next((ind for ind in cascade_after["indicators"] if ind["id"] == u), None)
        assert ind_after is not None
        assert [r["value"] for r in ind_after["readings"]] == [6.0]
        assert [r["value"] for r in entity_history_and_sources(sdk, u)["readings"]] == [6.0]
        j_after = judge(
            sdk,
            goal_id=goal_id,
            indicator_id=u,
            target=Target(comparator="<=", threshold=10.0, dwell=1),
        )
        assert j_after.state == "met"
    finally:
        sdk.close()


@pytest.mark.parametrize("excl_label", ["Tag", "Concept", "ConceptScheme", "GraphEvent"])
def test_supplement_reading_fallbacks_excludes_hybrid_labels(
    sdk_factory,
    excl_label: str,
) -> None:
    """_supplement_reading_fallbacks must exclude hybrid Concept/ConceptScheme/
    Tag/GraphEvent nodes both through goal_cascade_projection and directly."""
    from tortoise.sense_making import _supplement_reading_fallbacks

    sdk = sdk_factory()
    try:
        goal_id = sdk.create_entity(
            "object", f"Hybrid Supp Goal {excl_label}", objectKind="core:goal", status="live"
        )["node"]["id"]
        u = f"https://ex.test/hybrid-supp-{excl_label.lower()}"
        _write(
            sdk,
            f"CREATE (ind:Object {{url:$u, name:'URL Ind', objectKind:'core:indicator', status:'live'}}), "
            f"(hyb:Object:{excl_label} {{url:$u, name:'Hybrid Node', status:'live'}}), "
            "(m:Event {id:'m-hyb-supp', eventKind:'measurement', value:5.0, unit:'ms', "
            "  startedAt:'2026-12-20T00:00:00Z', status:'live'}), "
            "(n:Event {id:'m-hyb-supp', eventKind:'note', amountMinor:9900, currency:'EUR', status:'live'}) "
            "WITH ind, hyb, m, n "
            "MATCH (g:Object {id:$gid}) "
            "CREATE (g)-[:measuredBy]->(ind), (m)-[:aboutObject]->(ind), (n)-[:aboutObject]->(hyb)",
            {"gid": goal_id, "u": u},
        )
        cascade = goal_cascade_projection(sdk, goal_id, depth=1)
        ind_entry = next((ind for ind in cascade["indicators"] if ind["id"] == u), None)
        assert ind_entry is not None, cascade["indicators"]
        assert [r["value"] for r in ind_entry["readings"]] == [5.0]
        assert ind_entry["readings"][0]["amount_minor"] is None
        assert ind_entry["readings"][0]["currency"] is None

        # Direct call without indicator_gid must also exclude the hybrid node
        # (attach a hybrid-only event so the valid node does not match it).
        _write(
            sdk,
            f"MATCH (hyb:Object:{excl_label} {{url:$u}}) "
            "CREATE (ho:Event {id:'m-hyb-only', eventKind:'note', amountMinor:7700, currency:'GBP', status:'live'}) "
            "CREATE (ho)-[:aboutObject]->(hyb)",
            {"u": u},
        )
        fb = _supplement_reading_fallbacks(
            sdk._get_proj().g,
            u,
            ["m-hyb-only"],
            indicator_label="Object",
            indicator_anchor=("Object", "url"),
        )
        assert "m-hyb-only" not in fb
    finally:
        sdk.close()


@pytest.mark.parametrize("other_first", [True, False])
def test_shared_url_does_not_blend_cascade_children_parents_or_neighborhood(
    sdk_factory,
    other_first: bool,
) -> None:
    """When a URL-only goal shares its url with an ID-bearing Object, cascade
    children, parent contexts, and neighborhood hops must stay pinned to the
    URL-only node's internal graph id in both insertion orders."""
    from tortoise.sense_making import (
        _resolve_indexed_anchor_node,
        _ro_resolve_batch,
        _ro_resolve_entity,
    )

    sdk = sdk_factory()
    try:
        u = "https://ex.test/shared-url-structure"
        create_good = (
            "CREATE (g:Object {url:$u, name:'good', objectKind:'core:goal', status:'live'}), "
            "(gp:Object {id:'goodp0', name:'Good Parent', objectKind:'core:goal', status:'live'}), "
            "(gc:Object {id:'goodc0', name:'Good Child', objectKind:'core:epic', status:'live'}) "
            "CREATE (gp)-[:hasPart]->(g), (g)-[:hasPart]->(gc)"
        )
        create_bad = (
            "CREATE (b:Object {id:'other', url:$u, name:'bad', objectKind:'core:goal', status:'live'}), "
            "(bp:Object {id:'badp0', name:'Bad Parent', objectKind:'core:goal', status:'live'}), "
            "(bc:Object {id:'badc0', name:'Bad Child', objectKind:'core:epic', status:'live'}) "
            "CREATE (bp)-[:hasPart]->(b), (b)-[:hasPart]->(bc)"
        )
        first, second = (create_bad, create_good) if other_first else (create_good, create_bad)
        _write(sdk, first, {"u": u})
        _write(sdk, second, {"u": u})

        g = sdk._get_proj().g
        expected_gid = int(
            g.ro_query(
                "MATCH (n:Object {url:$u}) WHERE n.id IS NULL RETURN id(n)",
                params={"u": u},
            ).result_set[0][0]
        )
        assert _resolve_indexed_anchor_node(g, u) == ("Object", "url", expected_gid)
        assert _ro_resolve_batch(g, [u])[u]["title"] == "good"

        cascade = goal_cascade_projection(sdk, u, depth=1)
        assert cascade["root"]["title"] == "good"
        assert {n["id"] for n in cascade["nodes"]} == {"goodc0"}
        assert {p["id"] for p in cascade["parent_contexts"]} == {"goodp0"}

        hood = entity_neighborhood_projection(sdk, u)
        assert hood["entity"]["title"] == "good"
        assert {n["id"] for n in hood["nodes"]} == {"goodp0", "goodc0"}
        assert {lg["id"] for lg in hood["linked_goals"]} == {"goodp0"}

        # When a Source shares a URL with a URL-only Object, batch resolution
        # must match single-entity resolution (preferring Source.url).
        src_u = "https://ex.test/shared-source-url"
        _write(
            sdk,
            "CREATE (:Object {url:$su, name:'URL Obj', objectKind:'core:goal', status:'live'}), "
            "(:Source {url:$su, title:'URL Src', sourceKind:'document', credibilityTier:'T1'})",
            {"su": src_u},
        )
        single = _ro_resolve_entity(g, src_u)
        assert single is not None and "Source" in single[0]
        assert _ro_resolve_batch(g, [src_u])[src_u]["layer"] == "Source"
    finally:
        sdk.close()


def test_url_resolved_object_goal_keeps_its_own_indicators_under_id_collision(
    sdk_factory,
) -> None:
    """When a goal is resolved by URL and its canonical id collides with a
    higher-precedence Point, the cascade must keep the Object's own indicators."""
    sdk = sdk_factory()
    try:
        alias_url = "https://ex.test/alias-goal-collide"
        _write(
            sdk,
            "CREATE (p:Point {id:'collide', content:'wrong', status:'live'}), "
            "(g:Object {id:'collide', url:$u, name:'right', objectKind:'core:goal', status:'live'}), "
            "(a:Object {id:'bad-ind', name:'Bad Ind', objectKind:'core:indicator', status:'live'}), "
            "(b:Object {id:'good-ind', name:'Good Ind', objectKind:'core:indicator', status:'live'}), "
            "(m:Event {id:'bad-measurement', eventKind:'measurement', value:99.0, unit:'ms', "
            "  startedAt:'2026-12-20T00:00:00Z', status:'live'}) "
            "CREATE (p)-[:measuredBy]->(a), (g)-[:measuredBy]->(b), (m)-[:aboutObject]->(a)",
            {"u": alias_url},
        )
        cascade = goal_cascade_projection(sdk, alias_url, depth=1)
        assert cascade["root"]["title"] == "right"
        assert [ind["id"] for ind in cascade["indicators"]] == ["good-ind"]
        assert cascade["indicators"][0]["readings"] == []
    finally:
        sdk.close()


@pytest.mark.parametrize("hybrid_first", [True, False])
def test_hybrid_graph_event_indicator_does_not_suppress_valid_indicator(
    sdk_factory,
    hybrid_first: bool,
) -> None:
    """A hybrid Object:GraphEvent sharing a url with an eligible Object indicator
    must be excluded in measuredBy discovery before deduplicating seen_ind."""
    from tortoise.goal_judgement import latest_readings

    sdk = sdk_factory()
    try:
        goal_url = "https://ex.test/hybrid-ge-goal"
        ind_url = "https://ex.test/hybrid-ge-ind"
        _write(
            sdk,
            "CREATE (:Object {url:$gu, name:'URL Goal', objectKind:'core:goal', status:'live'})",
            {"gu": goal_url},
        )
        create_hyb = (
            "MATCH (g:Object {url:$gu}) "
            "CREATE (h:Object:GraphEvent {url:$iu, name:'bad', objectKind:'core:indicator', status:'live'}), "
            "(mh:Event {id:'ge-bad-m', eventKind:'measurement', value:7.0, unit:'ms', "
            "  startedAt:'2026-12-20T00:00:00Z', status:'live'}) "
            "CREATE (g)-[:measuredBy]->(h), (mh)-[:aboutObject]->(h)"
        )
        create_good = (
            "MATCH (g:Object {url:$gu}) "
            "CREATE (ind:Object {url:$iu, name:'good', objectKind:'core:indicator', status:'live'}), "
            "(mg:Event {id:'ge-good-m', eventKind:'measurement', value:7.0, unit:'ms', "
            "  startedAt:'2026-12-21T00:00:00Z', status:'live'}) "
            "CREATE (g)-[:measuredBy]->(ind), (mg)-[:aboutObject]->(ind)"
        )
        first, second = (create_hyb, create_good) if hybrid_first else (create_good, create_hyb)
        _write(sdk, first, {"gu": goal_url, "iu": ind_url})
        _write(sdk, second, {"gu": goal_url, "iu": ind_url})

        cascade = goal_cascade_projection(sdk, goal_url, depth=1)
        assert len(cascade["indicators"]) == 1
        ind_entry = cascade["indicators"][0]
        assert ind_entry["title"] == "good"
        assert [r["reading_id"] for r in ind_entry["readings"]] == ["ge-good-m"]
        assert [r.reading_id for r in latest_readings(sdk, ind_url)] == ["ge-good-m"]
    finally:
        sdk.close()


def test_indicator_gid_without_anchor_still_checks_indicator_identity(sdk_factory) -> None:
    """When indicator_gid is supplied without an anchor, definition_boundary and
    latest_readings must still verify the node matches indicator_id."""
    from tortoise.goal_judgement import (
        BOUNDARY_UNREADABLE,
        _resolve_indicator_node,
        definition_boundary,
        latest_readings,
    )

    sdk = sdk_factory()
    try:
        _write(
            sdk,
            "CREATE (o:Object {id:'live-gid-chk', name:'Live Ind', objectKind:'core:indicator', "
            "  definitionChangedAt:'2026-12-14T00:00:00Z', status:'live'}), "
            "(m:Event {id:'m-gid-chk', eventKind:'measurement', value:9.0, unit:'ms', "
            "  startedAt:'2026-12-20T00:00:00Z', status:'live'}) "
            "CREATE (m)-[:aboutObject]->(o)",
        )
        resolved = _resolve_indicator_node(sdk._get_proj().g, "live-gid-chk")
        assert resolved is not None
        gid = resolved[2]

        assert definition_boundary(sdk, "missing", indicator_gid=gid) is BOUNDARY_UNREADABLE
        assert latest_readings(sdk, "missing", indicator_gid=gid) == []

        assert definition_boundary(sdk, "live-gid-chk", indicator_gid=gid) == "2026-12-14T00:00:00Z"
        assert [r.value for r in latest_readings(sdk, "live-gid-chk", indicator_gid=gid)] == [9.0]
    finally:
        sdk.close()


def test_shared_url_does_not_blend_related_decisions_model_edges_or_work_children(
    sdk_factory,
) -> None:
    """A colliding node sharing the root's url must not contribute related
    decisions, neighborhood edges, or work-cascade children."""
    from tortoise.sense_making import work_cascade_projection

    sdk = sdk_factory()
    try:
        u = "https://ex.test/shared-url-decisions-work"
        _write(
            sdk,
            "CREATE (good:Object {url:$u, name:'good', objectKind:'core:goal', status:'live'}), "
            "(other:Object {id:'other', url:$u, name:'bad', objectKind:'core:goal', status:'live'}), "
            "(gp:Object {id:'goodp0', name:'Good Parent', objectKind:'core:goal', status:'live'}), "
            "(gc:Object {id:'goodc0', name:'Good Child', objectKind:'dev:epic', status:'live'}), "
            "(bc:Object {id:'badc0', name:'Bad Child', objectKind:'dev:epic', status:'live'}), "
            "(baddec:Event {id:'dec-bad', eventKind:'decision', title:'Bad Decision', status:'live'}) "
            "CREATE (gp)-[:hasPart]->(good), (good)-[:hasPart]->(gc), (other)-[:hasPart]->(bc), "
            "(other)-[:consideredIn]->(baddec), (other)-[:produces]->(gp)",
            {"u": u},
        )
        cascade = goal_cascade_projection(sdk, u, depth=1)
        assert cascade["root"]["title"] == "good"
        assert {n["id"] for n in cascade["nodes"]} == {"goodc0"}
        assert all(d["decision_id"] != "dec-bad" for d in cascade["related_decisions"])

        hood = entity_neighborhood_projection(sdk, u)
        edge_pairs = {(e["from_id"], e["to_id"], e["predicate"]) for e in hood["edges"]}
        assert ("goodp0", u, "hasPart") in edge_pairs
        assert (u, "goodp0", "produces") not in edge_pairs

        work = work_cascade_projection(sdk, parent_id=u, include_drafts=True)
        item_ids = {it["id"] for it in work.get("items", [])}
        assert "goodc0" in item_ids, work.get("items")
        assert "badc0" not in item_ids, work.get("items")
    finally:
        sdk.close()


def test_url_resolved_object_goal_why_block_is_pinned_and_ignores_colliding_point_judgement(
    sdk_factory,
) -> None:
    """A URL-resolved Object goal must assemble its why-block from its own gid:
    it must never inherit a colliding Point's derived judgement, and URL-only
    root and parent Object goals must receive their own derived judgements."""
    sdk = sdk_factory()
    try:
        u_collide = "https://ex.test/why-collide-goal"
        u_only = "https://ex.test/why-url-only-goal"
        u_parent = "https://ex.test/why-url-only-parent"
        u_child = "https://ex.test/why-url-only-child"
        _write(
            sdk,
            "CREATE (g:Object {id:'collide-goal', url:$uc, name:'Obj Goal', "
            "  objectKind:'core:goal', status:'live'}), "
            "(pt:Point {id:'collide-goal', content:'Colliding Point', status:'live'}), "
            "(pj:Point {id:'j-pt', content:'Point Met', claimClass:'derived', "
            "  judgementState:'met', judgementReason:'point ok', "
            "  evaluatedAt:'2026-12-20T00:00:00Z', status:'live'}), "
            "(pop:Point {id:'op-pt', is_operator:true, op_type:'IMPL', status:'live'}) "
            "CREATE (pj)-[:INPUT {idx:0}]->(pop)-[:IMPL {idx:1}]->(pt)",
            {"uc": u_collide},
        )
        _write(
            sdk,
            "CREATE (ug:Object {url:$uo, name:'URL Only Goal', "
            "  objectKind:'core:goal', status:'live'}), "
            "(uj:Point {id:'j-uo', content:'URL Goal Met', claimClass:'derived', "
            "  judgementState:'met', judgementReason:'url ok', "
            "  evaluatedAt:'2026-12-21T00:00:00Z', status:'live'}), "
            "(uop:Point {id:'op-uo', is_operator:true, op_type:'IMPL', status:'live'}) "
            "CREATE (uj)-[:INPUT {idx:0}]->(uop)-[:IMPL {idx:1}]->(ug)",
            {"uo": u_only},
        )
        _write(
            sdk,
            "CREATE (pg:Object {url:$up, name:'URL Only Parent', "
            "  objectKind:'core:goal', status:'live'}), "
            "(cg:Object {url:$uch, name:'URL Only Child', "
            "  objectKind:'core:goal', status:'live'}), "
            "(prj:Point {id:'j-par', content:'Parent Met', claimClass:'derived', "
            "  judgementState:'met', judgementReason:'parent ok', "
            "  evaluatedAt:'2026-12-22T00:00:00Z', status:'live'}), "
            "(prop:Point {id:'op-par', is_operator:true, op_type:'IMPL', status:'live'}) "
            "CREATE (pg)-[:hasPart]->(cg), "
            "(prj)-[:INPUT {idx:0}]->(prop)-[:IMPL {idx:1}]->(pg)",
            {"up": u_parent, "uch": u_child},
        )

        # Colliding Point's judgement must NOT leak onto the URL-resolved Object goal.
        col = goal_cascade_projection(sdk, u_collide, depth=1)
        assert col["root"]["title"] == "Obj Goal"
        assert col["root"]["why"] is not None
        assert not (col["root"]["why"].get("assessment") or [])
        assert col["root"]["measurement_status"] != "met"

        # URL-only root Object goal must get its own derived judgement.
        uo = goal_cascade_projection(sdk, u_only, depth=1)
        assert uo["root"]["title"] == "URL Only Goal"
        assert uo["root"]["why"] is not None
        assert [a["state"] for a in uo["root"]["why"].get("assessment", [])] == ["met"]
        assert uo["root"]["measurement_status"] == "met"

        # URL-only parent Object goal in parent_contexts must also get its own judgement.
        ch = goal_cascade_projection(sdk, u_child, depth=1)
        parent = next((p for p in ch["parent_contexts"] if p["id"] == u_parent), None)
        assert parent is not None, ch["parent_contexts"]
        assert parent["measurement_status"] == "met", parent
    finally:
        sdk.close()


def test_related_decisions_ignores_colliding_point_and_hybrid_graph_event_hop(
    sdk_factory,
) -> None:
    """Related decisions must follow only the pinned Object goal (not a colliding
    Point) and must exclude hybrid GraphEvent hop-2 nodes and decision events."""
    sdk = sdk_factory()
    try:
        u = "https://ex.test/rd-goal"
        _write(
            sdk,
            "CREATE (g:Object {id:'collide-rd', url:$u, name:'Real Goal', "
            "  objectKind:'core:goal', status:'live'}), "
            "(pt:Point {id:'collide-rd', content:'Colliding Point', status:'live'}), "
            "(d_bad1:Event {id:'bad-dec-1', eventKind:'decision', title:'Bad Pt Dec', status:'live'}), "
            "(hyb:Object:GraphEvent {id:'hyb-opt', name:'Hyb Opt', status:'live'}), "
            "(d_bad2:Event {id:'bad-dec-2', eventKind:'decision', title:'Bad Hyb Dec', status:'live'}), "
            "(d_bad3:Event:GraphEvent {id:'bad-dec-3', eventKind:'decision', title:'Bad GE Dec', status:'live'}), "
            "(good:Object {id:'good-opt', name:'Good Opt', status:'live'}), "
            "(d_good:Event {id:'good-dec', eventKind:'decision', title:'Good Dec', status:'live'}), "
            "(pt)-[:consideredIn]->(d_bad1), "
            "(g)-[:addresses]->(hyb), (hyb)-[:consideredIn]->(d_bad2), "
            "(g)-[:consideredIn]->(d_bad3), "
            "(g)-[:addresses]->(good), (good)-[:consideredIn]->(d_good)",
            {"u": u},
        )
        cascade = goal_cascade_projection(sdk, u, depth=1)
        dec_ids = {d["decision_id"] for d in cascade["related_decisions"]}
        assert "good-dec" in dec_ids, cascade["related_decisions"]
        assert "bad-dec-1" not in dec_ids, cascade["related_decisions"]
        assert "bad-dec-2" not in dec_ids, cascade["related_decisions"]
        assert "bad-dec-3" not in dec_ids, cascade["related_decisions"]
    finally:
        sdk.close()


@pytest.mark.parametrize("hybrid_first", [True, False])
def test_entity_neighborhood_excludes_hybrid_graph_event_edges_both_orders(
    sdk_factory,
    hybrid_first: bool,
) -> None:
    """A hybrid Object:GraphEvent sharing a focal URL must not contribute edges
    to entity_neighborhood_projection regardless of node creation order."""
    sdk = sdk_factory()
    try:
        u = "https://ex.test/hood-hybrid-url"
        create_hyb = (
            "CREATE (h:Object:GraphEvent {url:$u, name:'Hyb', objectKind:'core:goal', status:'live'}) "
            "WITH h MATCH (gp:Object {id:'goodp0'}) "
            "CREATE (h)-[:produces]->(gp)"
        )
        create_good = (
            "CREATE (g:Object {url:$u, name:'Good', objectKind:'core:goal', status:'live'}) "
            "WITH g MATCH (gp:Object {id:'goodp0'}) "
            "CREATE (gp)-[:hasPart]->(g)"
        )
        _write(sdk, "CREATE (:Object {id:'goodp0', name:'Good Neighbor', objectKind:'core:goal', status:'live'})")
        first, second = (create_hyb, create_good) if hybrid_first else (create_good, create_hyb)
        _write(sdk, first, {"u": u})
        _write(sdk, second, {"u": u})

        hood = entity_neighborhood_projection(sdk, u)
        edge_triples = {(e["from_id"], e["to_id"], e["predicate"]) for e in hood["edges"]}
        assert ("goodp0", u, "hasPart") in edge_triples, edge_triples
        assert all(p != "produces" for _, _, p in edge_triples), edge_triples
    finally:
        sdk.close()


def test_entity_history_revisions_work_for_url_only_object_and_point_under_collision(
    sdk_factory,
    monkeypatch,
) -> None:
    """entity_history_and_sources must follow revisions from the resolved node's
    gid for both URL-only Objects (supersededBy) and URL-only Points (CORRECTS),
    never drifting onto a colliding GraphEvent node."""
    from tortoise.sense_making import entity_history_and_sources

    sdk = sdk_factory()
    try:
        ov2 = "https://ex.test/rev-obj-v2"
        ov1 = "https://ex.test/rev-obj-v1"
        _write(
            sdk,
            "CREATE (:Object:GraphEvent {id:$ov2, name:'Bad Obj', status:'live'}), "
            "(:Object {url:$ov2, name:'Obj V2', objectKind:'core:goal', status:'live'}), "
            "(:Object {url:$ov1, name:'Obj V1', objectKind:'core:goal', status:'deprecated', "
            "  supersededBy:'Obj V2', supersededAt:'2026-12-10T00:00:00Z'})",
            {"ov2": ov2, "ov1": ov1},
        )
        pv2 = "https://ex.test/rev-pt-v2"
        pv1 = "https://ex.test/rev-pt-v1"
        _write(
            sdk,
            "CREATE (:Point:GraphEvent {id:$pv2, content:'Bad Pt', status:'live'}), "
            "(p2:Point {url:$pv2, content:'Pt V2', status:'live', createdAt:'2026-12-12T00:00:00Z'}), "
            "(p1:Point {url:$pv1, content:'Pt V1', status:'superseded', createdAt:'2026-12-10T00:00:00Z'}) "
            "CREATE (p2)-[:CORRECTS]->(p1)",
            {"pv2": pv2, "pv1": pv1},
        )

        from tortoise import probabilistic_supersession

        monkeypatch.setattr(
            probabilistic_supersession,
            "read_visible_supersession_state",
            lambda *args, **kwargs: None,
        )
        monkeypatch.setattr(
            probabilistic_supersession,
            "fetch_node_grounding",
            lambda *args, **kwargs: ({}, False),
        )
        proj = sdk._get_proj()
        raw_g = proj.g
        rec = _RecordingGraph(raw_g)
        proj.g = rec
        try:
            obj_hist = entity_history_and_sources(sdk, ov2)
            assert [r["id"] for r in obj_hist["revisions"]] == [ov2, ov1], obj_hist["revisions"]
            assert [r["title"] for r in obj_hist["revisions"]] == ["Obj V2", "Obj V1"]

            pt_hist = entity_history_and_sources(sdk, pv2)
            assert [r["id"] for r in pt_hist["revisions"]] == [pv2, pv1], pt_hist["revisions"]
            assert [r["title"] for r in pt_hist["revisions"]] == ["Pt V2", "Pt V1"]
        finally:
            proj.g = raw_g
        _explain_all_arms(raw_g, rec.calls)
    finally:
        sdk.close()


def test_latest_readings_explicit_anchor_miss_fails_closed(sdk_factory) -> None:
    """When indicator_anchor is explicitly given and does not match (or is
    unrecognized), latest_readings must fail closed and return []."""
    from tortoise.goal_judgement import latest_readings

    sdk = sdk_factory()
    try:
        _write(
            sdk,
            "CREATE (o:Object {id:'anchor-miss-ind', name:'Anchor Ind', "
            "  objectKind:'core:indicator', status:'live'}), "
            "(m:Event {id:'m-anchor-miss', eventKind:'measurement', value:42.0, unit:'ms', "
            "  startedAt:'2026-12-20T00:00:00Z', status:'live'}) "
            "CREATE (m)-[:aboutObject]->(o)",
        )
        assert latest_readings(sdk, "anchor-miss-ind", indicator_anchor=("Object", "url")) == []
        assert latest_readings(sdk, "anchor-miss-ind", indicator_anchor=("Object", "bogus")) == []
        assert [
            r.value
            for r in latest_readings(sdk, "anchor-miss-ind", indicator_anchor=("Object", "id"))
        ] == [42.0]
        # Explicit unrecognized/invalid anchors fail closed even when gid is supplied;
        # omitted anchor with a valid gid still resolves.
        from tortoise.goal_judgement import BOUNDARY_UNREADABLE, definition_boundary

        ind_gid = sdk._get_proj().g.ro_query(
            "MATCH (o:Object {id:'anchor-miss-ind'}) RETURN id(o)"
        ).result_set[0][0]
        assert latest_readings(
            sdk, "anchor-miss-ind",
            indicator_anchor=("Object", "bogus"), indicator_gid=ind_gid,
        ) == []
        assert latest_readings(
            sdk, "anchor-miss-ind",
            indicator_anchor=("Source", "eventId"), indicator_gid=ind_gid,
        ) == []
        assert definition_boundary(
            sdk, "anchor-miss-ind",
            indicator_anchor=("Source", "eventId"), indicator_gid=ind_gid,
        ) is BOUNDARY_UNREADABLE
        assert [
            r.value
            for r in latest_readings(
                sdk, "anchor-miss-ind",
                indicator_anchor=None, indicator_gid=ind_gid,
            )
        ] == [42.0]
    finally:
        sdk.close()


def test_business_spine_excludes_hybrid_graph_event_product(sdk_factory) -> None:
    """business_spine_projection candidate arms must exclude hybrid Object:GraphEvent nodes."""
    sdk = sdk_factory()
    try:
        _write(
            sdk,
            "CREATE (:Object:GraphEvent {id:'hyb-prod', name:'Hybrid Prod', "
            "  objectKind:'product-strategy:product', status:'live'}), "
            "(:Object {id:'real-prod', name:'Real Prod', "
            "  objectKind:'product-strategy:product', status:'live'})",
        )
        spine = business_spine_projection(sdk, limit=50)
        item_ids = {it["id"] for it in spine["items"]}
        assert "real-prod" in item_ids, spine["items"]
        assert "hyb-prod" not in item_ids, spine["items"]
    finally:
        sdk.close()


@pytest.mark.parametrize("parallel", [False, True])
def test_url_keyed_why_block_hides_variance_when_incident_evidence_is_hidden(
    sdk_factory,
    monkeypatch,
    parallel: bool,
) -> None:
    """R1 P1-1: a URL-keyed Object with a hidden coherence neighbor must omit
    variance just like an ID-keyed Object, in both assemble_why_blocks paths
    and through goal_cascade_projection with ep_visibility_scope."""
    import tortoise.why as why_mod
    from tortoise.ep_visibility import ep_visibility_scope

    sdk = sdk_factory()
    try:
        proj = sdk._get_proj()
        monkeypatch.setattr(proj, "_is_embedded", not parallel, raising=False)
        u = "https://ex.test/vis-url-obj"
        _write(
            sdk,
            "CREATE (oi:Object {id:'vis-id-obj', name:'ID Obj', objectKind:'core:goal', "
            "  ep_alpha:7.0, ep_beta:3.0, status:'live'}), "
            "(ou:Object {url:$u, name:'URL Obj', objectKind:'core:goal', "
            "  ep_alpha:7.0, ep_beta:3.0, status:'live'}), "
            "(hp:Point {id:'vis-hidden-pt', content:'Hidden', status:'live'}) "
            "CREATE (hp)-[:coherence {direction:'->'}]->(oi), "
            "(hp)-[:coherence {direction:'->'}]->(ou)",
            {"u": u},
        )
        ugid = sdk._get_proj().g.ro_query(
            "MATCH (o:Object {url:$u}) RETURN id(o)", params={"u": u}
        ).result_set[0][0]
        vis = frozenset({"vis-id-obj", u})
        blocks = why_mod.assemble_why_blocks(
            sdk._get_proj(),
            ["vis-id-obj", u],
            visible_ids=vis,
            node_pins={u: (("Object", "url"), int(ugid), u)},
        )
        assert "variance" not in blocks["vis-id-obj"]["ep"], blocks["vis-id-obj"]["ep"]
        assert "variance" not in blocks[u]["ep"], blocks[u]["ep"]

        with ep_visibility_scope(vis):
            cascade = goal_cascade_projection(sdk, u, depth=1)
        assert "variance" not in cascade["root"]["why"]["ep"], cascade["root"]["why"]["ep"]
    finally:
        sdk.close()


@pytest.mark.parametrize("parallel", [False, True])
def test_pinned_url_only_point_supersession_ignores_colliding_graph_event(
    sdk_factory,
    monkeypatch,
    parallel: bool,
) -> None:
    """R1 P1-2: a pinned URL-only Point must load its own CORRECTS supersession
    state and never inherit a colliding Point:GraphEvent's status/successor."""
    import tortoise.why as why_mod

    sdk = sdk_factory()
    try:
        proj = sdk._get_proj()
        monkeypatch.setattr(proj, "_is_embedded", not parallel, raising=False)
        u = "https://ex.test/ss-url-point"
        _write(
            sdk,
            "CREATE (old:Point {id:'ss-old-pt', content:'Real older claim', status:'superseded'}), "
            "(real:Point {url:$u, content:'Real URL point', status:'live'}), "
            "(hyb:Point:GraphEvent {id:$u, content:'Fake hybrid', status:'superseded'}), "
            "(fake_new:Point {id:'ss-fake-new', content:'WRONG successor', status:'live'}) "
            "CREATE (real)-[:CORRECTS]->(old), (fake_new)-[:CORRECTS]->(hyb)",
            {"u": u},
        )
        pgid = sdk._get_proj().g.ro_query(
            "MATCH (p:Point {url:$u}) WHERE NOT p:GraphEvent RETURN id(p)",
            params={"u": u},
        ).result_set[0][0]
        blocks = why_mod.assemble_why_blocks(
            sdk._get_proj(),
            [u],
            node_pins={u: (("Point", "url"), int(pgid), u)},
        )
        ss = blocks[u].get("supersession") or {}
        assert ss.get("status") == "live", ss
        assert ss.get("superseded_by") is None, ss
        assert [s["point_id"] for s in (ss.get("supersedes") or [])] == ["ss-old-pt"], ss
    finally:
        sdk.close()


def test_related_decisions_pins_event_metadata_and_counts_against_hybrid_collision(
    sdk_factory,
) -> None:
    """R1 P1-3: related decisions must reload metadata and participation counts
    from the exact matched Event gid, and exclude op_type decisions and
    Point:GraphEvent operators."""
    sdk = sdk_factory()
    try:
        _write(
            sdk,
            "CREATE (g:Object {id:'rd-pin-goal', name:'Pin Goal', objectKind:'core:goal', status:'live'}), "
            "(d_real:Event {eventId:'rd-dup-d', eventKind:'decision', name:'real-open', status:'live'}), "
            "(d_fake:Event:GraphEvent {id:'rd-dup-d', eventKind:'decision', name:'fake', "
            "  endedAt:'2026-12-01T00:00:00Z', status:'live'}), "
            "(opt_fake:Object {id:'rd-fake-opt', name:'Fake Opt', objectKind:'core:option', status:'live'}), "
            "(d_op:Event {id:'rd-op-dec', eventKind:'decision', op_type:'IMPL', name:'Op Dec', status:'live'}), "
            "(hop_hyb:Point:GraphEvent {id:'rd-hyb-op', is_operator:true, op_type:'IMPL', status:'live'}), "
            "(o_via_hyb:Object {id:'rd-hyb-target', name:'Hyb Target', status:'live'}), "
            "(d_via_hyb:Event {id:'rd-via-hyb-dec', eventKind:'decision', name:'Via Hyb', status:'live'}) "
            "CREATE (g)-[:consideredIn]->(d_real), "
            "(opt_fake)-[:selectedIn]->(d_fake), "
            "(g)-[:consideredIn]->(d_op), "
            "(g)-[:INPUT {idx:0}]->(hop_hyb)-[:IMPL {idx:1}]->(o_via_hyb), "
            "(o_via_hyb)-[:consideredIn]->(d_via_hyb)",
        )
        cascade = goal_cascade_projection(sdk, "rd-pin-goal", depth=1)
        by_id = {d["decision_id"]: d for d in cascade["related_decisions"]}
        assert "rd-dup-d" in by_id, by_id
        assert by_id["rd-dup-d"]["title"] == "real-open", by_id["rd-dup-d"]
        assert by_id["rd-dup-d"]["is_finished"] is False, by_id["rd-dup-d"]
        assert by_id["rd-dup-d"]["is_concluded"] is False, by_id["rd-dup-d"]
        assert by_id["rd-dup-d"]["selected_count"] == 0, by_id["rd-dup-d"]
        assert "rd-op-dec" not in by_id, by_id
        assert "rd-via-hyb-dec" not in by_id, by_id
    finally:
        sdk.close()


@pytest.mark.parametrize("decoy_tasks", [0, 2])
def test_work_cascade_expansion_preserves_grandchildren_under_child_url_collision(
    sdk_factory,
    decoy_tasks: int,
) -> None:
    """R1 P1-4: Mode 1 work expansion must propagate child gids into grand_map
    so a colliding Object sharing a URL-only child's url cannot erase or inflate
    child_count and work_progress."""
    from tortoise.sense_making import work_cascade_projection

    sdk = sdk_factory()
    try:
        _write(
            sdk,
            "CREATE (p:Object {id:'wc-par', name:'Parent', objectKind:'core:goal', status:'live'}), "
            "(c:Object {url:'wc-child', name:'Real Child', objectKind:'dev:epic', status:'live'}), "
            "(t:Object {id:'wc-real-task', name:'Real Task', objectKind:'dev:issue', status:'live'}), "
            "(decoy:Object {id:'wc-child', name:'Decoy', objectKind:'dev:epic', status:'live'}) "
            "CREATE (p)-[:hasPart]->(c), (c)-[:hasPart]->(t)",
        )
        for idx in range(decoy_tasks):
            _write(
                sdk,
                "MATCH (d:Object {id:'wc-child'}) "
                "CREATE (dt:Object {id:$tid, name:$nm, objectKind:'dev:issue', status:'live'}) "
                "CREATE (d)-[:hasPart]->(dt)",
                {"tid": f"wc-decoy-task-{idx}", "nm": f"Decoy Task {idx}"},
            )
        work = work_cascade_projection(sdk, parent_id="wc-par", include_drafts=True)
        assert len(work["items"]) == 1, work["items"]
        item = work["items"][0]
        assert item["id"] == "wc-child", item
        assert item["title"] == "Real Child", item
        assert item["child_count"] == 1, item
        assert item["work_progress"]["total"] == 1, item
    finally:
        sdk.close()


def test_neighborhood_alias_collision_keeps_roles_edges_and_linked_entities_consistent(
    sdk_factory,
) -> None:
    """R1 P2-1: when two distinct nodes share an id, entity_neighborhood_projection
    must pick one canonical winner before accumulating roles, linked entities,
    and pins."""
    sdk = sdk_factory()
    try:
        _write(
            sdk,
            "CREATE (f:Object {id:'nh-focal', name:'Focal', objectKind:'dev:epic', status:'live'}), "
            "(g:Object {id:'nh-alias', name:'Alias Goal', objectKind:'core:goal', status:'live'}), "
            "(tm:Subject {id:'nh-alias', name:'Alias Team', subjectKind:'core:team', status:'live'}) "
            "CREATE (f)-[:hasPart]->(g), (tm)-[:serves]->(f), (f)-[:dependsOn]->(tm)",
        )
        hood = entity_neighborhood_projection(sdk, "nh-focal", edge_roles=["containment"])
        assert [n["id"] for n in hood["nodes"]] == ["nh-alias"], hood["nodes"]
        assert hood["nodes"][0]["title"] == "Alias Goal", hood["nodes"][0]
        assert [(e["from_id"], e["to_id"], e["predicate"]) for e in hood["edges"]] == [
            ("nh-focal", "nh-alias", "hasPart")
        ], hood["edges"]
        assert [lg["id"] for lg in hood["linked_goals"]] == ["nh-alias"], hood["linked_goals"]
        # Losing Team's gate role (dependsOn) must never leak onto the winning Goal.
        gate_hood = entity_neighborhood_projection(sdk, "nh-focal", edge_roles=["gate"])
        assert gate_hood["nodes"] == [], gate_hood["nodes"]
    finally:
        sdk.close()


def test_point_with_url_and_event_id_preserves_pinned_gid_across_why_and_decisions(
    sdk_factory,
) -> None:
    """R1 P2-2: a Point carrying url='u' and eventId='k' must keep its ('Point','url')
    arm and gid even though its display key is 'k', never drifting onto Point {id:'k'}."""
    sdk = sdk_factory()
    try:
        _write(
            sdk,
            "CREATE (p1:Point {url:'pt-url-u', eventId:'pt-key-k', content:'Real U', "
            "  ep_alpha:9.0, ep_beta:1.0, posterior_alpha:9.0, posterior_beta:1.0, "
            "  confidence:0.9, status:'live'}), "
            "(p2:Point {id:'pt-key-k', content:'Wrong K', "
            "  ep_alpha:1.0, ep_beta:9.0, posterior_alpha:1.0, posterior_beta:9.0, "
            "  confidence:0.1, status:'live'}), "
            "(d_other:Event {id:'pt-dec-other', eventKind:'decision', name:'Other Dec', status:'live'}) "
            "CREATE (p2)-[:consideredIn]->(d_other)",
        )
        cascade = goal_cascade_projection(sdk, "pt-url-u", depth=1)
        assert cascade["root"]["title"] == "Real U", cascade["root"]
        mean = cascade["root"]["why"]["ep"]["confidence_mean"]
        assert mean > 0.7, cascade["root"]["why"]["ep"]
        assert all(d["decision_id"] != "pt-dec-other" for d in cascade["related_decisions"]), (
            cascade["related_decisions"]
        )
    finally:
        sdk.close()


def test_collect_model_edges_between_rejects_mismatched_target_pin(sdk_factory) -> None:
    """R1 P2-3: _collect_model_edges_between must validate reused target pins
    against their declared (label, prop, lookup) before mapping bgid -> bid."""
    from tortoise.sense_making import (
        _build_relation_catalog,
        _collect_model_edges_between,
        _concept_caches_for_proj,
        _safe_registry,
    )

    sdk = sdk_factory()
    try:
        _write(
            sdk,
            "CREATE (a:Object {id:'me-a', name:'A', objectKind:'dev:epic', status:'live'}), "
            "(b:Object {url:'me-b', name:'B', objectKind:'dev:epic', status:'live'}), "
            "(c:Subject {id:'me-c', name:'C', subjectKind:'core:team', status:'live'}) "
            "CREATE (a)-[:hasPart]->(b), (a)-[:produces]->(c)",
        )
        proj = sdk._get_proj()
        g = proj.g
        a_gid = g.ro_query("MATCH (a:Object {id:'me-a'}) RETURN id(a)").result_set[0][0]
        b_gid = g.ro_query("MATCH (b:Object {url:'me-b'}) RETURN id(b)").result_set[0][0]
        c_gid = g.ro_query("MATCH (c:Subject {id:'me-c'}) RETURN id(c)").result_set[0][0]
        registry = _safe_registry()
        caches = _concept_caches_for_proj(proj, registry)
        meta_cache: dict = {}
        catalog = _build_relation_catalog(registry, caches=caches, meta_cache=meta_cache)
        nodes_by_id = {
            "me-a": {"id": "me-a", "layer": "Object", "kind": "dev:epic", "title": "A"},
            "me-b": {"id": "me-b", "layer": "Object", "kind": "dev:epic", "title": "B"},
        }
        edges = _collect_model_edges_between(
            g,
            ["me-a", "me-b"],
            nodes_by_id,
            caches=caches,
            registry=registry,
            meta_cache=meta_cache,
            catalog=catalog,
            visibility=None,
            pinned_nodes={
                "me-a": (("Object", "id"), int(a_gid), "me-a"),
                "me-b": (("Object", "url"), int(b_gid), "me-b"),
            },
        )
        triples = {(e["from_id"], e["to_id"], e["predicate"]) for e in edges}
        assert ("me-a", "me-b", "hasPart") in triples, triples
        assert ("me-a", "me-b", "produces") not in triples, triples

        # R2 P2: valid lookup/gid pair belonging to an unrelated public id fails closed.
        spoof_edges = _collect_model_edges_between(
            g,
            ["me-a", "me-b"],
            nodes_by_id,
            caches=caches,
            registry=registry,
            meta_cache=meta_cache,
            catalog=catalog,
            visibility=None,
            pinned_nodes={
                "me-a": (("Object", "id"), int(a_gid), "me-a"),
                "me-b": (("Subject", "id"), int(c_gid), "me-c"),
            },
        )
        spoof_triples = {(e["from_id"], e["to_id"], e["predicate"]) for e in spoof_edges}
        assert spoof_triples == set(), spoof_triples

        # Shape-valid pin with wrong gid fails closed instead of raw re-resolution.
        stale_edges = _collect_model_edges_between(
            g,
            ["me-a", "me-b"],
            nodes_by_id,
            caches=caches,
            registry=registry,
            meta_cache=meta_cache,
            catalog=catalog,
            visibility=None,
            pinned_nodes={
                "me-a": (("Object", "id"), int(a_gid), "me-a"),
                "me-b": (("Object", "url"), int(c_gid), "me-b"),
            },
        )
        assert stale_edges == [], stale_edges

        # Omitting "me-b" from pinned_nodes still resolves it through the unpinned path.
        omitted_edges = _collect_model_edges_between(
            g,
            ["me-a", "me-b"],
            nodes_by_id,
            caches=caches,
            registry=registry,
            meta_cache=meta_cache,
            catalog=catalog,
            visibility=None,
            pinned_nodes={"me-a": (("Object", "id"), int(a_gid), "me-a")},
        )
        omitted_triples = {
            (e["from_id"], e["to_id"], e["predicate"]) for e in omitted_edges
        }
        assert ("me-a", "me-b", "hasPart") in omitted_triples, omitted_triples
        assert ("me-a", "me-b", "produces") not in omitted_triples, omitted_triples

        # Same-URL pair: gid comparison must discriminate between two Object {url:'me-dup-b'} nodes.
        _write(
            sdk,
            "MATCH (a:Object {id:'me-a'}) "
            "CREATE (b1:Object {url:'me-dup-b', name:'Dup1', objectKind:'dev:epic', status:'live'}), "
            "(b2:Object {url:'me-dup-b', name:'Dup2', objectKind:'dev:epic', status:'live'}) "
            "CREATE (a)-[:hasPart]->(b1), (a)-[:produces]->(b2)",
        )
        b2_gid = g.ro_query(
            "MATCH (:Object {id:'me-a'})-[:produces]->(b2:Object {url:'me-dup-b'}) RETURN id(b2)"
        ).result_set[0][0]
        dup_nodes = {
            "me-a": {"id": "me-a", "layer": "Object", "kind": "dev:epic", "title": "A"},
            "me-dup-b": {"id": "me-dup-b", "layer": "Object", "kind": "dev:epic", "title": "Dup2"},
        }
        dup_edges = _collect_model_edges_between(
            g,
            ["me-a", "me-dup-b"],
            dup_nodes,
            caches=caches,
            registry=registry,
            meta_cache=meta_cache,
            catalog=catalog,
            visibility=None,
            pinned_nodes={
                "me-a": (("Object", "id"), int(a_gid), "me-a"),
                "me-dup-b": (("Object", "url"), int(b2_gid), "me-dup-b"),
            },
        )
        dup_triples = {(e["from_id"], e["to_id"], e["predicate"]) for e in dup_edges}
        assert ("me-a", "me-dup-b", "produces") in dup_triples, dup_triples
        assert ("me-a", "me-dup-b", "hasPart") not in dup_triples, dup_triples
    finally:
        sdk.close()


def test_pinned_why_block_supersession_hybrid_point_object(sdk_factory) -> None:
    """Hybrid :Point:Object pinned via ('Object', 'id') still receives its own
    supersession state and respects compact_non_point gating using labels(n)."""
    from tortoise.why import assemble_why_blocks

    sdk = sdk_factory()
    try:
        hyb = "hyb-why-ss"
        _write(
            sdk,
            "CREATE (h:Point:Object {id:$h, objectKind:'core:goal', content:'Hybrid', "
            "  status:'superseded', createdAt:'2026-12-11T00:00:00Z'}), "
            "(hold:Point {id:'hyb-old', content:'Hybrid Older', status:'superseded'}), "
            "(hsup:Point {id:'hyb-sup', content:'Hybrid Support', status:'live'}) "
            "CREATE (h)-[:CORRECTS]->(hold), (hsup)-[:IMPL]->(h)",
            {"h": hyb},
        )
        hgid = sdk._get_proj().g.ro_query(
            "MATCH (n:Point:Object {id:$h}) RETURN id(n)", params={"h": hyb},
        ).result_set[0][0]
        hblocks = assemble_why_blocks(
            sdk._get_proj(),
            [hyb],
            node_pins={hyb: (("Object", "id"), int(hgid), hyb)},
            compact_non_point=True,
        )
        hss = hblocks[hyb]["supersession"]
        assert hss["supersedes"] == [
            {"point_id": "hyb-old", "content_snippet": "Hybrid Older"}
        ], hss
        assert [s["point_id"] for s in hblocks[hyb]["support_chain"]] == ["hyb-sup"], hblocks[hyb]
    finally:
        sdk.close()


def test_work_children_pin_one_parent_per_id_cross_label(sdk_factory) -> None:
    """_batch_work_children without parent_groups resolves a parent to ONE
    canonical node across labels so a cross-label URL collision cannot blend children."""
    sdk = sdk_factory()
    try:
        u = "https://ex.test/work-cross-label-url"
        _write(
            sdk,
            "CREATE (p:Object {url:$u, name:'Parent', objectKind:'core:goal', status:'live'}), "
            "(pt:Point {url:$u, content:'Colliding Point', status:'live'}), "
            "(goodc:Object {id:'goodc-only', name:'Good Child', objectKind:'dev:epic', status:'live'}), "
            "(badc:Object {id:'badc-only', name:'Bad Child', objectKind:'dev:epic', status:'live'}) "
            "CREATE (p)-[:hasPart]->(goodc), (pt)-[:hasPart]->(badc)",
            {"u": u},
        )
        children = _batch_work_children(
            sdk._get_proj().g,
            [u],
            structural_out={"hasPart"},
            structural_in=set(),
        )
        assert [c["child_id"] for c in children.get(u, [])] == ["goodc-only"]
    finally:
        sdk.close()


def test_unpinned_why_block_resolves_url_only_entity_through_indexed_fallback(
    sdk_factory,
) -> None:
    """Without node_pins, a URL-only Point still gets its own why block and
    revision supersession via the indexed URL fallback."""
    from tortoise.why import assemble_why_blocks

    sdk = sdk_factory()
    try:
        u = "https://ex.test/why-unpinned-url-only"
        _write(
            sdk,
            "CREATE (p:Point {url:$u, content:'URL Only Claim', status:'live', "
            "  createdAt:'2026-12-10T00:00:00Z'}), "
            "(old:Point {id:'u-old', content:'URL Only Older', status:'superseded'}) "
            "CREATE (p)-[:CORRECTS]->(old)",
            {"u": u},
        )
        blocks = assemble_why_blocks(sdk._get_proj(), [u])
        assert u in blocks, blocks
        assert blocks[u]["point_id"] == u
        assert blocks[u]["supersession"]["supersedes"] == [
            {"point_id": "u-old", "content_snippet": "URL Only Older"}
        ]
    finally:
        sdk.close()


def test_owners_follow_resolved_node_not_url_collider(sdk_factory) -> None:
    """_collect_owners_for_entities must pin the resolved node by gid so a
    colliding node sharing the URL cannot contribute its owner."""
    from tortoise.sense_making import _collect_owners_for_entities

    sdk = sdk_factory()
    try:
        u = "https://ex.test/owner-collision"
        _write(
            sdk,
            "CREATE (good:Object {url:$u, name:'Good Target', objectKind:'core:goal', status:'live'}), "
            "(bad:Object {id:'owner-bad', url:$u, name:'Bad', objectKind:'core:goal', status:'live'}), "
            "(owngood:Subject {id:'own-good', name:'Good Owner', subjectKind:'core:team', status:'live'}), "
            "(ownbad:Subject {id:'own-bad', name:'Bad Owner', subjectKind:'core:team', status:'live'}) "
            "CREATE (good)-[:ownedBy]->(owngood), (bad)-[:ownedBy]->(ownbad)",
            {"u": u},
        )
        owners = _collect_owners_for_entities(
            sdk._get_proj().g,
            [u],
            caches=(),
            registry=None,
            meta_cache={},
            catalog={},
            include_drafts=True,
            visibility=None,
            layer_groups={"Object": [u]},
        )
        assert [o["id"] for o in owners.get(u, [])] == ["own-good"], owners
    finally:
        sdk.close()


def test_neighborhood_edge_for_eventid_only_point_neighbor(sdk_factory) -> None:
    """A neighbor whose canonical identity is a non-Event eventId must keep
    its edge (pinned by its known gid) instead of dropping or binding a collider."""
    sdk = sdk_factory()
    try:
        e = "neighbor-eventid"
        _write(
            sdk,
            "CREATE (f:Object {id:'focal-neighbor', name:'Focal', "
            "  objectKind:'core:goal', status:'live'}), "
            "(p:Point {eventId:$e, content:'EventId Point', status:'live'}), "
            "(coll:Event {eventId:$e, id:'collider-event', eventKind:'note', "
            "  name:'Collider Event', status:'live'}) "
            "CREATE (f)-[:related]->(p)",
            {"e": e},
        )
        proj = sdk._get_proj()
        raw_g = proj.g
        rec = _RecordingGraph(raw_g)
        proj.g = rec
        try:
            hood = entity_neighborhood_projection(sdk, "focal-neighbor")
        finally:
            proj.g = raw_g
        edge_pairs = {(x["from_id"], x["to_id"], x["predicate"]) for x in hood["edges"]}
        assert any(
            x["from_id"] == "focal-neighbor" and x["to_id"] == e
            for x in hood["edges"]
        ), edge_pairs
        assert all(x["to_id"] != "collider-event" for x in hood["edges"]), edge_pairs
        _explain_unwind_arms(raw_g, rec.calls)
    finally:
        sdk.close()


def test_fetch_point_epistemic_state_pinned_and_unpinned_filter_alike(
    sdk_factory,
) -> None:
    """Pinned and unpinned EP-state reads apply the same eligibility filters to
    the Point and its CORRECTS neighbours."""
    from tortoise.search_engine import fetch_point_epistemic_state

    sdk = sdk_factory()
    try:
        _write(
            sdk,
            "CREATE (p:Point {id:'parity-p', content:'Parity', status:'live'}), "
            "(ok:Point {id:'parity-old-ok', content:'Old Ok', status:'superseded'}), "
            "(ou:Point {url:'https://ex.test/parity-old-url', content:'Old Url', "
            "  status:'superseded'}), "
            "(ge:Point:GraphEvent {id:'parity-old-ge', content:'Old GE', status:'live'}) "
            "CREATE (p)-[:CORRECTS]->(ok), (p)-[:CORRECTS]->(ou), (p)-[:CORRECTS]->(ge)",
        )
        g = sdk._get_proj().g
        gid = g.ro_query(
            "MATCH (p:Point {id:'parity-p'}) RETURN id(p)"
        ).result_set[0][0]
        unpinned = fetch_point_epistemic_state(g, ["parity-p"])
        pinned = fetch_point_epistemic_state(
            g, ["parity-p"], node_pins={"parity-p": (("Point", "id"), int(gid))},
        )
        expected = {"parity-old-ok", "https://ex.test/parity-old-url"}
        assert {s["id"] for s in unpinned["parity-p"]["supersedes"]} == expected
        assert {s["id"] for s in pinned["parity-p"]["supersedes"]} == expected
        assert unpinned["parity-p"]["status"] == pinned["parity-p"]["status"]
    finally:
        sdk.close()


def test_visibility_fails_closed_on_stale_pin(sdk_factory) -> None:
    """A shape-valid pin whose lookup no longer matches (gid still right) must
    count the claim as hidden rather than reporting no hidden incident edges."""
    from tortoise.ep_visibility import claims_with_hidden_incident_edges

    sdk = sdk_factory()
    try:
        _write(
            sdk,
            "CREATE (p:Point {id:'stale-pin-p', content:'Stale', status:'live'})",
        )
        g = sdk._get_proj().g
        gid = g.ro_query(
            "MATCH (p:Point {id:'stale-pin-p'}) RETURN id(p)"
        ).result_set[0][0]
        assert claims_with_hidden_incident_edges(
            g, ["stale-pin-p"], frozenset({"stale-pin-p"}),
            node_pins={"stale-pin-p": (("Point", "id"), int(gid))},
        ) == set()
        assert claims_with_hidden_incident_edges(
            g, ["stale-pin-p"], frozenset({"stale-pin-p"}),
            node_pins={"stale-pin-p": (("Point", "id"), int(gid), "wrong-lookup")},
        ) == {"stale-pin-p"}
    finally:
        sdk.close()


def test_goal_cascade_preserves_hybrid_and_pure_eventid_children_via_index(
    sdk_factory,
) -> None:
    """R3 P1: hybrid :Object:Event {eventId} and pure :Object {eventId} keep
    their indexed eventId pins across goal cascade expansion without inheriting
    a colliding Point's children or decisions, and plan as Node By Index Scan."""
    sdk = sdk_factory()
    try:
        _write(
            sdk,
            "CREATE (a:Object {id:'r3-root', objectKind:'core:goal', name:'Root', status:'live'}), "
            "(b:Object:Event {eventId:'r3-k', objectKind:'core:goal', name:'Actual child', status:'live'}), "
            "(c:Point {id:'r3-k', content:'Collider', status:'live'}), "
            "(d:Object {id:'r3-wrong', name:'Wrong grandchild', objectKind:'core:goal', status:'live'}), "
            "(a)-[:hasPart]->(b), (c)-[:hasPart]->(d)",
        )
        c1 = goal_cascade_projection(sdk, "r3-root", depth=1)
        b_nodes = [n for n in c1["nodes"] if n["id"] == "r3-k"]
        assert len(b_nodes) == 1, c1["nodes"]
        assert b_nodes[0]["child_count"] == 0, b_nodes[0]
        assert b_nodes[0]["has_more_children"] is False, b_nodes[0]

        c2 = goal_cascade_projection(sdk, "r3-root", depth=2)
        assert "r3-wrong" not in {n["id"] for n in c2["nodes"]}, c2["nodes"]

        _write(
            sdk,
            "MATCH (b:Object:Event {eventId:'r3-k'}) "
            "CREATE (gc:Object {id:'r3-real-gc', name:'Real grandchild', objectKind:'core:goal', status:'live'}) "
            "CREATE (b)-[:hasPart]->(gc)",
        )
        c1_gc = goal_cascade_projection(sdk, "r3-root", depth=1)
        b_gc = [n for n in c1_gc["nodes"] if n["id"] == "r3-k"]
        assert b_gc[0]["child_count"] == 1, b_gc[0]
        assert b_gc[0]["has_more_children"] is True, b_gc[0]

        c2_gc = goal_cascade_projection(sdk, "r3-root", depth=2)
        c2_gc_ids = {n["id"] for n in c2_gc["nodes"]}
        assert "r3-real-gc" in c2_gc_ids, c2_gc_ids
        assert "r3-wrong" not in c2_gc_ids, c2_gc_ids

        # Pure :Object {eventId:'r3-k2'} (indexed via Object.eventId under 14-arm pins).
        _write(
            sdk,
            "CREATE (a2:Object {id:'r3-root2', objectKind:'core:goal', name:'Root2', status:'live'}), "
            "(b2:Object {eventId:'r3-k2', objectKind:'core:goal', name:'Pure EventId Obj', status:'live'}), "
            "(c2:Point {id:'r3-k2', content:'Collider2', status:'live'}), "
            "(d2:Object {id:'r3-wrong2', name:'Wrong2', objectKind:'core:goal', status:'live'}), "
            "(dec2:Event {id:'r3-wrong-dec2', eventKind:'decision', name:'Wrong Dec', status:'live'}) "
            "CREATE (a2)-[:hasPart]->(b2), (c2)-[:hasPart]->(d2), (c2)-[:consideredIn]->(dec2)",
        )
        p1 = goal_cascade_projection(sdk, "r3-root2", depth=1)
        b2_nodes = [n for n in p1["nodes"] if n["id"] == "r3-k2"]
        assert len(b2_nodes) == 1, p1["nodes"]
        assert b2_nodes[0]["child_count"] == 0, b2_nodes[0]
        assert b2_nodes[0]["has_more_children"] is False, b2_nodes[0]
        assert p1["related_decisions"] == [], p1["related_decisions"]

        p2 = goal_cascade_projection(sdk, "r3-root2", depth=2)
        assert "r3-wrong2" not in {n["id"] for n in p2["nodes"]}, p2["nodes"]
        assert p2["related_decisions"] == [], p2["related_decisions"]

        _write(
            sdk,
            "MATCH (b2:Object {eventId:'r3-k2'}) "
            "CREATE (gc2:Object {id:'r3-real-gc2', name:'Real GC2', objectKind:'core:goal', status:'live'}) "
            "CREATE (b2)-[:hasPart]->(gc2)",
        )
        proj = sdk._get_proj()
        raw_g = proj.g
        rec = _RecordingGraph(raw_g)
        proj.g = rec
        try:
            p2_gc = goal_cascade_projection(sdk, "r3-root2", depth=2)
        finally:
            proj.g = raw_g
        p2_gc_ids = {n["id"] for n in p2_gc["nodes"]}
        assert "r3-real-gc2" in p2_gc_ids, p2_gc_ids
        assert "r3-wrong2" not in p2_gc_ids, p2_gc_ids
        assert p2_gc["related_decisions"] == [], p2_gc["related_decisions"]
        anchor_calls = [c for c in rec.calls if "id(p) = $_parent_gid" in c[0]]
        assert anchor_calls, rec.calls
        _explain_all_arms(raw_g, anchor_calls)
    finally:
        sdk.close()


def test_goal_cascade_parent_contexts_follow_eventid_only_ancestors(sdk_factory) -> None:
    """R4 P1: an eventId-only parent of the cascade root must keep its pin so
    the grandparent is reached, and a colliding Event.eventId must not leak an
    unrelated parent into parent_contexts."""
    sdk = sdk_factory()
    try:
        _write(
            sdk,
            "CREATE (r:Object {id:'r4-root', objectKind:'core:goal', name:'Root', status:'live'}), "
            "(p:Object {eventId:'r4-k', objectKind:'core:goal', name:'EventId Parent', status:'live'}), "
            "(gp:Object {id:'r4-grand', objectKind:'core:goal', name:'Grandparent', status:'live'}), "
            "(col:Event {id:'r4-coll', eventId:'r4-k', eventKind:'note', name:'Collider', status:'live'}), "
            "(wp:Object {id:'r4-wrong', objectKind:'core:goal', name:'Wrong Parent', status:'live'}) "
            "CREATE (p)-[:hasPart]->(r), (gp)-[:hasPart]->(p), (wp)-[:hasPart]->(col)",
        )
        cascade = goal_cascade_projection(sdk, "r4-root", depth=2)
        parent_ids = {p["id"] for p in cascade["parent_contexts"]}
        assert {"r4-k", "r4-grand"} <= parent_ids, cascade["parent_contexts"]
        assert "r4-wrong" not in parent_ids, cascade["parent_contexts"]
    finally:
        sdk.close()


def test_ep_visibility_and_pin_helpers_reject_malformed_gids(sdk_factory) -> None:
    """R3 P2: malformed gids (non-tuple, string, negative, float, bool) must
    fail closed in ep_visibility and never raise ValueError across any pinned
    read helper."""
    from tortoise.decision_lifecycle import decision_participation_counts
    from tortoise.ep_visibility import claims_with_hidden_incident_edges
    from tortoise.search_engine import fetch_point_epistemic_state
    from tortoise.sense_making import _resolve_entity_pins
    from tortoise.why import assemble_why_blocks

    sdk = sdk_factory()
    try:
        _write(
            sdk,
            "CREATE (q:Point {id:'vis-q', content:'Q', status:'live'}), "
            "(clean:Point {id:'clean-q', content:'Clean Q', status:'live'}), "
            "(hid:Point {id:'hid-p', content:'H', status:'live'}), "
            "(rdec:Event {id:'real-dec', eventKind:'decision', name:'Real Dec', status:'live'}), "
            "(ropt:Object {id:'real-dec-opt', name:'Real Opt', status:'live'}) "
            "CREATE (hid)-[:IMPL]->(q), (ropt)-[:selectedIn]->(rdec)",
        )
        proj = sdk._get_proj()
        g = proj.g
        bad_pins = [
            None,
            "not-a-tuple",
            (("Point", "id"), "bad", "vis-q"),
            (("Point", "id"), -1, "vis-q"),
            (("Point", "id"), 1.5, "vis-q"),
            (("Point", "id"), True, "vis-q"),
            (("Point", "id"), 2**63, "vis-q"),
            ((["Point"], "id"), 1, "vis-q"),
            (("Point", ["id"]), 1, "vis-q"),
            ((["Event"], "id"), 1, "vis-q"),
        ]
        for bad_pin in bad_pins:
            hidden = claims_with_hidden_incident_edges(
                g, ["vis-q"], frozenset({"vis-q"}), node_pins={"vis-q": bad_pin}
            )
            assert hidden == {"vis-q"}, (bad_pin, hidden)
            assert assemble_why_blocks(
                proj, ["vis-q"], node_pins={"vis-q": bad_pin}
            ) == {}, bad_pin
            outcome: dict[str, bool] = {}
            assert fetch_point_epistemic_state(
                g, ["vis-q"], node_pins={"vis-q": bad_pin}, outcome=outcome
            ) == {}, bad_pin
            assert outcome == {"executed": True, "failed": False}, (bad_pin, outcome)
            assert decision_participation_counts(
                g, ["vis-q"], decision_pins={"vis-q": bad_pin}
            ) == {"vis-q": {"selected_count": 0, "option_count": 0}}, bad_pin

        # Absent pin vs explicit None on clean claim and real decision.
        assert claims_with_hidden_incident_edges(
            g, ["clean-q"], frozenset({"clean-q"}), node_pins={}
        ) == set()
        assert claims_with_hidden_incident_edges(
            g, ["clean-q"], frozenset({"clean-q"}), node_pins={"clean-q": None}
        ) == {"clean-q"}
        assert decision_participation_counts(g, ["real-dec"]) == {
            "real-dec": {"selected_count": 1, "option_count": 1}
        }
        assert decision_participation_counts(
            g, ["real-dec"], decision_pins={"real-dec": None}
        ) == {"real-dec": {"selected_count": 0, "option_count": 0}}
        assert decision_participation_counts(
            g, ["real-dec"], decision_pins={"real-dec": (("Event", "id"), 2**63, "real-dec")}
        ) == {"real-dec": {"selected_count": 0, "option_count": 0}}

        from tortoise.goal_judgement import (
            BOUNDARY_UNREADABLE,
            _resolve_indicator_node,
            definition_boundary,
            latest_readings,
        )
        from tortoise.sense_making import (
            _cascade_children_step,
            _collect_indicator_surface,
            _collect_related_decisions,
            _fetch_parent_contexts,
            _query_indexed_anchor,
            _resolve_indexed_anchor_node,
            _safe_registry,
            _supplement_reading_fallbacks,
        )

        _write(
            sdk,
            "CREATE (pi:Object {id:'pop-ind', name:'Pop Ind', objectKind:'core:indicator', "
            "  definitionChangedAt:'2026-12-10T00:00:00Z', status:'live'}), "
            "(pm:Event {id:'pop-m', eventKind:'measurement', name:'Pop Reading', "
            "  value:9.0, unit:'ms', startedAt:'2026-12-20T00:00:00Z', status:'live'}), "
            "(pc:Object {id:'pop-child', name:'Pop Child', objectKind:'dev:epic', status:'live'}), "
            "(pp:Object {id:'pop-parent', name:'Pop Parent', objectKind:'core:goal', status:'live'}) "
            "CREATE (pm)-[:aboutObject]->(pi), (pc)-[:addresses]->(pp), (pp)-[:measuredBy]->(pi)",
        )
        pop_ind_gid = int(
            g.ro_query("MATCH (o:Object {id:'pop-ind'}) RETURN id(o)").result_set[0][0]
        )
        pop_child_gid = int(
            g.ro_query("MATCH (o:Object {id:'pop-child'}) RETURN id(o)").result_set[0][0]
        )
        pop_parent_gid = int(
            g.ro_query("MATCH (o:Object {id:'pop-parent'}) RETURN id(o)").result_set[0][0]
        )
        # Positive controls ensure invalid/coercion checks below genuinely fail closed.
        assert _resolve_indicator_node(g, "pop-ind", indicator_anchor=("Object", "id")) is not None
        assert [
            r.value
            for r in latest_readings(
                sdk, "pop-ind", indicator_anchor=("Object", "id"), indicator_gid=pop_ind_gid
            )
        ] == [9.0]
        assert (
            definition_boundary(
                sdk, "pop-ind", indicator_anchor=("Object", "id"), indicator_gid=pop_ind_gid
            )
            == "2026-12-10T00:00:00Z"
        )
        assert "pop-m" in _supplement_reading_fallbacks(
            g, "pop-ind", ["pop-m"],
            indicator_anchor=("Object", "id"), indicator_gid=pop_ind_gid,
        )
        assert any(
            p.get("id") == "pop-parent"
            for p in _fetch_parent_contexts(
                sdk, g, "pop-child", root_anchor=("Object", "id"), root_gid=pop_child_gid
            )
        )
        inds_ok, _ = _collect_indicator_surface(
            sdk, g, "pop-parent", registry=_safe_registry(),
            goal_anchor=("Object", "id"), goal_gid=pop_parent_gid,
        )
        assert any(i.get("id") == "pop-ind" for i in inds_ok), inds_ok
        children_ok = _cascade_children_step(
            g, "pop-parent",
            structural_out={"addresses"}, structural_in={"addresses"},
            registry=_safe_registry(), parent_anchor=("Object", "id"), parent_gid=pop_parent_gid,
        )
        assert any(e.get("child_id") == "pop-child" for e in children_ok), children_ok

        # String/float forms of a real populated gid must fail closed (no int() coercion).
        for coerced_gid in (str(pop_ind_gid), pop_ind_gid + 0.5):
            assert latest_readings(
                sdk, "pop-ind", indicator_anchor=("Object", "id"), indicator_gid=coerced_gid
            ) == [], coerced_gid
            assert definition_boundary(
                sdk, "pop-ind", indicator_anchor=("Object", "id"), indicator_gid=coerced_gid
            ) is BOUNDARY_UNREADABLE, coerced_gid

        vis_gid = int(
            g.ro_query("MATCH (q:Point {id:'vis-q'}) RETURN id(q)").result_set[0][0]
        )
        for bad_gid in ("bad", "1", -1, 1.5, True, 2**63):
            assert _query_indexed_anchor(
                g, "n", "nid", "vis-q", ["RETURN n.id"],
                resolved=("Point", "id"), node_gid=bad_gid,
            ) == [], bad_gid
            assert _supplement_reading_fallbacks(
                g, "pop-ind", ["pop-m"],
                indicator_anchor=("Object", "id"), indicator_gid=bad_gid,
            ) == {}, bad_gid
            assert _fetch_parent_contexts(
                sdk, g, "pop-child", root_anchor=("Object", "id"), root_gid=bad_gid,
            ) == [], bad_gid
            assert latest_readings(
                sdk, "pop-ind", indicator_anchor=("Object", "id"), indicator_gid=bad_gid,
            ) == [], bad_gid
            assert definition_boundary(
                sdk, "pop-ind", indicator_anchor=("Object", "id"), indicator_gid=bad_gid,
            ) is BOUNDARY_UNREADABLE, bad_gid

        # Invalid/unhashable anchors fail closed with or without gid on populated nodes.
        for bad_anchor in (("Source", "eventId"), (["Object"], "id")):
            assert _resolve_indexed_anchor_node(g, "pop-ind", anchor=bad_anchor) is None
            assert _resolve_indicator_node(g, "pop-ind", indicator_anchor=bad_anchor) is None
            for cand_gid in (None, vis_gid):
                assert _query_indexed_anchor(
                    g, "n", "nid", "vis-q", ["RETURN n.id"],
                    resolved=bad_anchor, node_gid=cand_gid,
                ) == [], (bad_anchor, cand_gid)
            for cand_gid in (None, pop_ind_gid):
                assert _supplement_reading_fallbacks(
                    g, "pop-ind", ["pop-m"],
                    indicator_anchor=bad_anchor, indicator_gid=cand_gid,
                ) == {}, (bad_anchor, cand_gid)
                assert latest_readings(
                    sdk, "pop-ind", indicator_anchor=bad_anchor, indicator_gid=cand_gid,
                ) == [], (bad_anchor, cand_gid)
                assert definition_boundary(
                    sdk, "pop-ind", indicator_anchor=bad_anchor, indicator_gid=cand_gid,
                ) is BOUNDARY_UNREADABLE, (bad_anchor, cand_gid)
            for cand_gid in (None, pop_parent_gid):
                assert _collect_indicator_surface(
                    sdk, g, "pop-parent", registry=_safe_registry(),
                    goal_anchor=bad_anchor, goal_gid=cand_gid,
                ) == ([], []), (bad_anchor, cand_gid)
                assert _cascade_children_step(
                    g, "pop-parent",
                    structural_out={"addresses"}, structural_in={"addresses"},
                    registry=_safe_registry(), parent_anchor=bad_anchor, parent_gid=cand_gid,
                ) == [], (bad_anchor, cand_gid)
            for cand_gid in (None, pop_child_gid):
                assert _fetch_parent_contexts(
                    sdk, g, "pop-child", root_anchor=bad_anchor, root_gid=cand_gid,
                ) == [], (bad_anchor, cand_gid)

        _write(
            sdk,
            "CREATE (pt:Point {id:'stale-dec-col', content:'Col', status:'live'}), "
            "(dec:Event {id:'stale-dec-ev', eventKind:'decision', name:'Wrong Dec', status:'live'}) "
            "CREATE (pt)-[:consideredIn]->(dec)",
        )
        assert _collect_related_decisions(
            g,
            ["stale-dec-col"],
            pinned_nodes={"stale-dec-col": (("Object", "id"), 9999999, "stale-dec-col")},
        ) == []
        for bad_ent_pin in (
            None,
            "not-a-tuple",
            ((["Point"], "id"), 1, "vis-q"),
            (("Point", ["id"]), 1, "vis-q"),
            (("Point", "id"), 2**63, "vis-q"),
        ):
            assert _resolve_entity_pins(
                g,
                ["vis-q"],
                pinned_nodes={"vis-q": bad_ent_pin},
            ) == {}, bad_ent_pin
    finally:
        sdk.close()


def test_unpinned_why_resolution_follows_canonical_arm_precedence(
    sdk_factory,
) -> None:
    """Unpinned why-blocks resolve a raw key by the canonical
    ``_entity_resolution_arms`` precedence (id arms before url arms, then
    secondary/gid) — the same winner the pinned doors resolve: an eligible
    id-bearing collider takes the key, and two url-only nodes sharing a url
    resolve by arm order (Object.url before Point.url)."""
    from tortoise.why import assemble_why_blocks

    sdk = sdk_factory()
    try:
        u = "https://ex.test/why-eligible-collider"
        _write(
            sdk,
            "CREATE (urlonly:Point {url:$u, content:'URL Only', status:'live', "
            "  ep_alpha:9.0, ep_beta:1.0, posterior_alpha:9.0, posterior_beta:1.0, "
            "  confidence:0.9}), "
            "(collider:Point {id:$u, content:'Id Collider', status:'live', "
            "  ep_alpha:1.0, ep_beta:9.0, posterior_alpha:1.0, posterior_beta:9.0, "
            "  confidence:0.1})",
            {"u": u},
        )
        blocks = assemble_why_blocks(sdk._get_proj(), [u])
        assert blocks[u]["ep"]["confidence_mean"] < 0.3, blocks[u]["ep"]
        assert goal_cascade_projection(sdk, u, depth=1)["root"]["title"] == "Id Collider"

        v = "https://ex.test/why-eligible-cross-label"
        _write(
            sdk,
            "CREATE (urlonly2:Point {url:$v, content:'URL Only 2', status:'live', "
            "  ep_alpha:9.0, ep_beta:1.0, posterior_alpha:9.0, posterior_beta:1.0, "
            "  confidence:0.9}), "
            "(collider2:Object {id:$v, name:'Cross Collider', status:'live', "
            "  ep_alpha:1.0, ep_beta:9.0, posterior_alpha:1.0, posterior_beta:9.0, "
            "  confidence:0.1})",
            {"v": v},
        )
        blocks2 = assemble_why_blocks(sdk._get_proj(), [v])
        assert blocks2[v]["ep"]["confidence_mean"] < 0.3, blocks2[v]["ep"]
        assert goal_cascade_projection(sdk, v, depth=1)["root"]["title"] == "Cross Collider"

        # Reverse cross-label order: Point id collider precedes Object url-only.
        w = "https://ex.test/why-eligible-reverse-label"
        _write(
            sdk,
            "CREATE (urlonly3:Object {url:$w, name:'URL Only Obj', status:'live', "
            "  ep_alpha:9.0, ep_beta:1.0, posterior_alpha:9.0, posterior_beta:1.0, "
            "  confidence:0.9}), "
            "(collider3:Point {id:$w, content:'Point Collider', status:'live', "
            "  ep_alpha:1.0, ep_beta:9.0, posterior_alpha:1.0, posterior_beta:9.0, "
            "  confidence:0.1})",
            {"w": w},
        )
        blocks3 = assemble_why_blocks(sdk._get_proj(), [w])
        assert blocks3[w]["ep"]["confidence_mean"] < 0.3, blocks3[w]["ep"]
        assert goal_cascade_projection(sdk, w, depth=1)["root"]["title"] == "Point Collider"

        # Unhinted multi-label Point:Object URL-only wins over earlier pure Point by min URL rank.
        h = "https://ex.test/why-multilabel-min-rank"
        _write(
            sdk,
            "CREATE (p:Point {url:$h, content:'Earlier Point', status:'live', "
            "  ep_alpha:1.0, ep_beta:9.0, posterior_alpha:1.0, posterior_beta:9.0, "
            "  confidence:0.1})",
            {"h": h},
        )
        _write(
            sdk,
            "CREATE (hyb:Point:Object {url:$h, name:'Later Hybrid', status:'live', "
            "  ep_alpha:9.0, ep_beta:1.0, posterior_alpha:9.0, posterior_beta:1.0, "
            "  confidence:0.9})",
            {"h": h},
        )
        g = sdk._get_proj().g
        p_gid = int(g.ro_query("MATCH (p:Point {url:$h}) WHERE NOT p:Object RETURN id(p)", {"h": h}).result_set[0][0])
        hyb_gid = int(g.ro_query("MATCH (o:Point:Object {url:$h}) RETURN id(o)", {"h": h}).result_set[0][0])
        assert p_gid < hyb_gid
        blocks_h = assemble_why_blocks(sdk._get_proj(), [h])
        assert blocks_h[h]["ep"]["confidence_mean"] > 0.7, blocks_h[h]["ep"]

        # Hinted second label on hybrid Point:Object still admits the hybrid over a later pure Object.
        h2 = "https://ex.test/why-multilabel-second-hint"
        _write(
            sdk,
            "CREATE (hyb2:Point:Object {url:$h2, name:'Earlier Hybrid', status:'live', "
            "  ep_alpha:9.0, ep_beta:1.0, posterior_alpha:9.0, posterior_beta:1.0, "
            "  confidence:0.9})",
            {"h2": h2},
        )
        _write(
            sdk,
            "CREATE (o2:Object {url:$h2, name:'Later Object', status:'live', "
            "  ep_alpha:1.0, ep_beta:9.0, posterior_alpha:1.0, posterior_beta:9.0, "
            "  confidence:0.1})",
            {"h2": h2},
        )
        blocks_h2 = assemble_why_blocks(sdk._get_proj(), [h2], labels_by_id={h2: "Object"})
        assert blocks_h2[h2]["ep"]["confidence_mean"] > 0.7, blocks_h2[h2]["ep"]
    finally:
        sdk.close()


def test_explicit_url_pins_enforce_canonical_visibility(sdk_factory) -> None:
    """Explicit URL pins must still enforce visibility against the node's
    canonical identity rather than admitting the alias alone."""
    from tortoise.ep_visibility import claims_with_hidden_incident_edges
    from tortoise.search_engine import fetch_point_epistemic_state
    from tortoise.why import assemble_why_blocks

    sdk = sdk_factory()
    try:
        alias = "alias-vis-url"
        _write(
            sdk,
            "CREATE (p:Point {id:'other-canon-id', url:$u, content:'Hidden Canon', "
            "  status:'live', ep_alpha:9.0, ep_beta:1.0, "
            "  posterior_alpha:9.0, posterior_beta:1.0, confidence:0.9})",
            {"u": alias},
        )
        proj = sdk._get_proj()
        g = proj.g
        gid = int(
            g.ro_query("MATCH (p:Point {url:$u}) RETURN id(p)", {"u": alias}).result_set[0][0]
        )
        pins = {alias: (("Point", "url"), gid)}
        assert assemble_why_blocks(
            proj, [alias], visible_ids={alias}, node_pins=pins
        ) == {}
        assert fetch_point_epistemic_state(
            g, [alias], visible_ids={alias}, node_pins=pins
        ) == {}
        assert claims_with_hidden_incident_edges(
            g, [alias], frozenset({alias}), node_pins=pins
        ) == {alias}

        vis_both = {alias, "other-canon-id"}
        blocks_ok = assemble_why_blocks(
            proj, [alias], visible_ids=vis_both, node_pins=pins
        )
        assert alias in blocks_ok and blocks_ok[alias]["ep"]["confidence_mean"] > 0.7
        state_ok = fetch_point_epistemic_state(
            g, [alias], visible_ids=vis_both, node_pins=pins
        )
        assert alias in state_ok
        assert claims_with_hidden_incident_edges(
            g, [alias], frozenset(vis_both), node_pins=pins
        ) == set()
    finally:
        sdk.close()


def test_unpinned_why_preserves_winner_gid_across_duplicate_ids_graphevent_and_batch_visibility(
    sdk_factory,
) -> None:
    """R9 P2: unpinned why-block resolution must preserve the winning gid across
    duplicate eligible ids, ineligible GraphEvent colliders, and batch-dependent
    visibility checks."""
    from tortoise.why import assemble_why_blocks

    sdk = sdk_factory()
    try:
        # 1. Duplicate eligible Points sharing id: loser's supporter must not leak.
        _write(
            sdk,
            "CREATE (p1:Point {id:'dup-id-why', content:'Winner', status:'live', "
            "  ep_alpha:9.0, ep_beta:1.0, posterior_alpha:9.0, posterior_beta:1.0, "
            "  confidence:0.9})",
        )
        _write(
            sdk,
            "CREATE (p2:Point {id:'dup-id-why', content:'Loser', status:'live', "
            "  ep_alpha:1.0, ep_beta:9.0, posterior_alpha:1.0, posterior_beta:9.0, "
            "  confidence:0.1}), "
            "(sup:Point {id:'loser-sup', content:'Loser Supporter', status:'live'}) "
            "CREATE (sup)-[:IMPL]->(p2)",
        )
        proj = sdk._get_proj()
        dup_blocks = assemble_why_blocks(proj, ["dup-id-why"])
        assert dup_blocks["dup-id-why"]["ep"]["confidence_mean"] > 0.7, dup_blocks
        assert dup_blocks["dup-id-why"].get("support_chain", []) == [], dup_blocks

        # 2. Ineligible Point:GraphEvent collider sharing id: its supporter must not leak.
        _write(
            sdk,
            "CREATE (p3:Point {id:'ge-id-why', content:'Live Point', status:'live', "
            "  ep_alpha:9.0, ep_beta:1.0, posterior_alpha:9.0, posterior_beta:1.0, "
            "  confidence:0.9}), "
            "(ge:Point:GraphEvent {id:'ge-id-why', content:'GraphEvent Collider', status:'live'}), "
            "(sup2:Point {id:'ge-sup', content:'GE Supporter', status:'live'}) "
            "CREATE (sup2)-[:IMPL]->(ge)",
        )
        ge_blocks = assemble_why_blocks(proj, ["ge-id-why"])
        assert ge_blocks["ge-id-why"].get("support_chain", []) == [], ge_blocks

        # 3. Object/Subject ID collision: adding unrelated Subject must not change Object visibility.
        _write(
            sdk,
            "CREATE (obj:Object {id:'os-batch-id', name:'Win Obj', status:'live', "
            "  ep_alpha:9.0, ep_beta:1.0, posterior_alpha:9.0, posterior_beta:1.0, "
            "  confidence:0.9}), "
            "(subj:Subject {id:'os-batch-id', name:'Lose Subj', status:'live'}), "
            "(hid:Point {id:'os-hid', content:'Hidden', status:'live'}), "
            "(other:Subject {id:'os-other-subj', name:'Other Subj', status:'live'}) "
            "CREATE (hid)-[:IMPL]->(subj)",
        )
        vis = {"os-batch-id", "os-other-subj"}
        solo = assemble_why_blocks(proj, ["os-batch-id"], visible_ids=vis)
        batched = assemble_why_blocks(
            proj, ["os-batch-id", "os-other-subj"], visible_ids=vis
        )
        assert solo["os-batch-id"]["ep"]["confidence_mean"] == (
            batched["os-batch-id"]["ep"]["confidence_mean"]
        ), (solo, batched)
        assert solo["os-batch-id"]["ep"].get("variance") == (
            batched["os-batch-id"]["ep"].get("variance")
        ), (solo, batched)
        assert batched["os-batch-id"]["ep"].get("variance") is not None, batched
    finally:
        sdk.close()


def test_unpinned_why_block_ignores_ineligible_id_collider(sdk_factory) -> None:
    """Unpinned why resolution excludes ineligible colliders (GraphEvent) so a
    url-only real node still gets its own block via the indexed URL fallback."""
    from tortoise.why import assemble_why_blocks

    sdk = sdk_factory()
    try:
        u = "https://ex.test/why-ineligible-collider"
        _write(
            sdk,
            "CREATE (bad:Point:GraphEvent {id:$u, content:'Bad Collider', status:'live'}), "
            "(good:Point {url:$u, content:'Good Real', status:'live'}), "
            "(oldbad:Point {id:'old-bad-collider', content:'Old Bad', status:'superseded'}), "
            "(oldgood:Point {id:'old-good-real', content:'Old Good', status:'superseded'}) "
            "CREATE (bad)-[:CORRECTS]->(oldbad), (good)-[:CORRECTS]->(oldgood)",
            {"u": u},
        )
        blocks = assemble_why_blocks(sdk._get_proj(), [u])
        assert u in blocks, blocks
        assert blocks[u]["supersession"]["supersedes"] == [
            {"point_id": "old-good-real", "content_snippet": "Old Good"}
        ]
    finally:
        sdk.close()


def test_cascade_eventid_only_point_child_stays_on_its_gid_under_collider(
    sdk_factory,
) -> None:
    """An eventId-only Point child pin must carry into depth-2 cascade expansion
    instead of re-resolving by raw id onto a colliding Point."""
    sdk = sdk_factory()
    try:
        k = "cascade-pt-child-key"
        _write(
            sdk,
            "CREATE (root:Object {id:'cascade-pt-root', name:'Root Goal', "
            "  objectKind:'core:goal', status:'live'}), "
            "(child:Point {eventId:$k, content:'Real Child', status:'live'}), "
            "(collider:Point {id:$k, content:'Collider Child', status:'live'}), "
            "(goodgrand:Object {id:'pt-grand-good', name:'Grand Good', "
            "  objectKind:'dev:epic', status:'live'}), "
            "(badgrand:Object {id:'pt-grand-bad', name:'Grand Bad', "
            "  objectKind:'dev:epic', status:'live'}) "
            "CREATE (root)-[:hasPart]->(child), (child)-[:hasPart]->(goodgrand), "
            "(collider)-[:hasPart]->(badgrand)",
            {"k": k},
        )
        cascade = goal_cascade_projection(sdk, "cascade-pt-root", depth=2)
        node_ids = {n["id"] for n in cascade["nodes"]}
        assert "pt-grand-good" in node_ids, node_ids
        assert "pt-grand-bad" not in node_ids, node_ids
    finally:
        sdk.close()


def test_pinned_eventid_only_point_why_block_and_stale_pin_fail_closed(
    sdk_factory,
) -> None:
    """A pinned non-Event eventId Point gets its why block, while a stale pin
    fails closed instead of re-resolving onto a collider."""
    from tortoise.why import assemble_why_blocks

    sdk = sdk_factory()
    try:
        k = "why-eventid-point"
        _write(
            sdk,
            "CREATE (p:Point {eventId:$k, content:'Pinned Point', status:'live', "
            "  ep_alpha:9.0, ep_beta:1.0, posterior_alpha:9.0, posterior_beta:1.0, "
            "  confidence:0.9}), "
            "(collider:Object {url:$k, name:'Collider', status:'live', "
            "  ep_alpha:1.0, ep_beta:9.0, posterior_alpha:1.0, posterior_beta:9.0, "
            "  confidence:0.1})",
            {"k": k},
        )
        g = sdk._get_proj().g
        gid = g.ro_query(
            "MATCH (p:Point {eventId:$k}) RETURN id(p)", params={"k": k},
        ).result_set[0][0]
        blocks = assemble_why_blocks(
            sdk._get_proj(), [k],
            node_pins={k: (("Point", "eventId"), int(gid), k)},
        )
        assert k in blocks, blocks
        assert blocks[k]["ep"]["confidence_mean"] > 0.7, blocks[k]["ep"]
        stale = assemble_why_blocks(
            sdk._get_proj(), [k],
            node_pins={k: (("Point", "eventId"), int(gid), "wrong-lookup")},
        )
        assert stale == {}, stale
    finally:
        sdk.close()


def test_pinned_eventid_only_event_stays_non_explainable(sdk_factory) -> None:
    """The #11928 pin holds on the pinned path too: an eventId-only Event must
    not become explainable merely because a door supplied a node pin."""
    from tortoise.why import assemble_why_blocks

    sdk = sdk_factory()
    try:
        _write(
            sdk,
            "CREATE (e:Event {eventId:'KEYLESS-PIN', name:'keyless', "
            "  eventKind:'note', status:'live'})",
        )
        g = sdk._get_proj().g
        gid = g.ro_query(
            "MATCH (e:Event {eventId:'KEYLESS-PIN'}) RETURN id(e)"
        ).result_set[0][0]
        blocks = assemble_why_blocks(
            sdk._get_proj(), ["KEYLESS-PIN"],
            node_pins={"KEYLESS-PIN": (("Event", "eventId"), int(gid))},
        )
        assert blocks == {}
    finally:
        sdk.close()


def test_rejected_eventid_and_source_pins_do_not_inherit_colliding_point_why_block(
    sdk_factory,
) -> None:
    """R2 P1: explicitly supplied pins rejected by _normalize_pin (Event.eventId
    or Source) must stay excluded rather than falling back to unpinned lookup
    where a colliding Point could supply another node's why-block."""
    from tortoise.why import assemble_why_blocks

    sdk = sdk_factory()
    try:
        _write(
            sdk,
            "CREATE (:Event {eventId:'ev-col-key', url:'ev-col-url', eventKind:'note', "
            "  name:'The Event', status:'live'}), "
            "(:Source {id:'src-col-key', name:'The Source', url:'https://ex.test/src-col'}), "
            "(:Point {id:'ev-col-key', content:'wrong ev pt', ep_alpha:9.0, ep_beta:1.0, status:'live'}), "
            "(:Point {id:'src-col-key', content:'wrong src pt', ep_alpha:9.0, ep_beta:1.0, status:'live'})",
        )
        g = sdk._get_proj().g
        ev_gid = g.ro_query(
            "MATCH (e:Event {eventId:'ev-col-key'}) RETURN id(e)"
        ).result_set[0][0]
        src_gid = g.ro_query(
            "MATCH (s:Source {id:'src-col-key'}) RETURN id(s)"
        ).result_set[0][0]

        ev_blocks = assemble_why_blocks(
            sdk._get_proj(),
            ["ev-col-key"],
            node_pins={"ev-col-key": (("Event", "eventId"), int(ev_gid), "ev-col-key")},
        )
        assert ev_blocks == {}, ev_blocks

        src_blocks = assemble_why_blocks(
            sdk._get_proj(),
            ["src-col-key"],
            node_pins={"src-col-key": (("Source", "id"), int(src_gid), "src-col-key")},
        )
        assert src_blocks == {}, src_blocks

        cascade = goal_cascade_projection(sdk, "ev-col-url", depth=1)
        assert cascade["root"]["title"] == "The Event", cascade["root"]
        assert cascade["root"]["why"] is None, cascade["root"]["why"]
    finally:
        sdk.close()


def test_decision_participation_counts_pins_hybrid_and_rejects_non_event_collider(
    sdk_factory,
) -> None:
    """Hybrid URL-only :Object:Event decisions resolve via their indexed arm,
    while pure non-Event pins stay isolated from colliding :Event nodes."""
    from tortoise.decision_lifecycle import decision_participation_counts

    sdk = sdk_factory()
    try:
        hyb_url = "https://ex.test/hyb-dec-u"
        col_id = "dec-col-subj"
        _write(
            sdk,
            "CREATE (h:Object:Event {url:$u, eventKind:'decision', name:'Hybrid Dec', status:'live'}), "
            "(ho:Object {id:'hyb-dec-opt', name:'Hybrid Opt', status:'live'}), "
            "(s:Subject {id:$c, name:'Pure Subject', status:'live'}), "
            "(so:Object {id:'subj-dec-opt', name:'Subj Opt', status:'live'}), "
            "(se:Source:Event {eventId:'src-ev-id', eventKind:'decision', name:'Src Ev', status:'live'}), "
            "(seo:Object {id:'src-ev-opt', name:'Src Ev Opt', status:'live'}), "
            "(e:Event {id:$c, eventKind:'decision', name:'Colliding Event', status:'live'}), "
            "(eo:Object {id:'col-dec-opt', name:'Colliding Opt', status:'live'}) "
            "CREATE (ho)-[:selectedIn]->(h), (so)-[:selectedIn]->(s), "
            "(seo)-[:selectedIn]->(se), (eo)-[:selectedIn]->(e)",
            {"u": hyb_url, "c": col_id},
        )
        raw_g = sdk._get_proj().g
        hyb_gid = raw_g.ro_query(
            "MATCH (h:Object:Event {url:$u}) RETURN id(h)", params={"u": hyb_url}
        ).result_set[0][0]
        subj_gid = raw_g.ro_query(
            "MATCH (s:Subject {id:$c}) RETURN id(s)", params={"c": col_id}
        ).result_set[0][0]
        se_gid = raw_g.ro_query(
            "MATCH (se:Source:Event {eventId:'src-ev-id'}) RETURN id(se)"
        ).result_set[0][0]

        rec = _RecordingGraph(raw_g)
        hyb_counts = decision_participation_counts(
            rec,
            [hyb_url],
            decision_pins={hyb_url: (("Object", "url"), int(hyb_gid), hyb_url)},
        )
        assert hyb_counts == {
            hyb_url: {"selected_count": 1, "option_count": 1}
        }, hyb_counts
        _explain_all_arms(raw_g, rec.calls)

        subj_counts = decision_participation_counts(
            raw_g,
            [col_id],
            decision_pins={col_id: (("Subject", "id"), int(subj_gid), col_id)},
        )
        assert subj_counts == {
            col_id: {"selected_count": 0, "option_count": 0}
        }, subj_counts

        invalid_counts = decision_participation_counts(
            raw_g,
            ["src-ev-id"],
            decision_pins={"src-ev-id": (("Source", "eventId"), int(se_gid), "src-ev-id")},
        )
        assert invalid_counts == {
            "src-ev-id": {"selected_count": 0, "option_count": 0}
        }, invalid_counts
    finally:
        sdk.close()


def test_decision_participation_unpinned_filters_match_pinned(sdk_factory) -> None:
    """The unpinned decision read applies the same eligibility filters as the
    pinned read, so an operator option is excluded on both paths."""
    from tortoise.decision_lifecycle import decision_participation_counts

    sdk = sdk_factory()
    try:
        did = "dec-parity-elig"
        _write(
            sdk,
            "CREATE (e:Event {id:$d, eventKind:'decision', name:'Parity Dec', status:'live'}), "
            "(ge:Event:GraphEvent {id:'dec-par-ge', eventKind:'decision', name:'GraphEvent Dec', status:'live'}), "
            "(good:Object {id:'dec-par-opt', name:'Good Opt', status:'live'}), "
            "(empty_id:Object {id:'', url:'https://ex.test/empty-id-opt', name:'URL Opt', status:'live'}), "
            "(op:Point {id:'dec-par-op', is_operator:true, status:'live'}), "
            "(geo:Object {id:'dec-par-ge-opt', name:'GE Opt', status:'live'}) "
            "CREATE (good)-[:selectedIn]->(e), (empty_id)-[:selectedIn]->(e), "
            "(op)-[:selectedIn]->(e), (geo)-[:selectedIn]->(ge)",
            {"d": did},
        )
        g = sdk._get_proj().g
        gid = g.ro_query(
            "MATCH (e:Event {id:$d}) RETURN id(e)", params={"d": did},
        ).result_set[0][0]
        unpinned = decision_participation_counts(g, [did, "dec-par-ge"])
        pinned = decision_participation_counts(
            g, [did], decision_pins={did: (("Event", "id"), int(gid), did)},
        )
        assert unpinned[did] == pinned[did] == {
            "selected_count": 2, "option_count": 2
        }, (unpinned, pinned)
        assert unpinned["dec-par-ge"] == {
            "selected_count": 0, "option_count": 0
        }, unpinned
    finally:
        sdk.close()


def test_source_pin_does_not_leak_colliding_point_state_or_hidden_edges(
    sdk_factory,
) -> None:
    """A pure :Source pin must neither leak a colliding :Point's epistemic state
    nor mark the Source hidden due to the Point's hidden incoming edge."""
    from tortoise.ep_visibility import claims_with_hidden_incident_edges
    from tortoise.search_engine import fetch_point_epistemic_state

    sdk = sdk_factory()
    try:
        src_url = "https://ex.test/src-col-u"
        _write(
            sdk,
            "CREATE (s:Source {url:$u, name:'Pure Source'}), "
            "(p:Point {id:$u, content:'Colliding Point', status:'superseded'}), "
            "(hid:Point {id:'hidden-src-peer', content:'Hidden Peer', status:'live'}) "
            "CREATE (hid)-[:IMPL]->(p)",
            {"u": src_url},
        )
        g = sdk._get_proj().g
        src_gid = g.ro_query(
            "MATCH (s:Source {url:$u}) RETURN id(s)", params={"u": src_url}
        ).result_set[0][0]
        pins = {src_url: (("Source", "url"), int(src_gid), src_url)}

        state = fetch_point_epistemic_state(g, [src_url], node_pins=pins)
        assert state == {}, state

        hidden = claims_with_hidden_incident_edges(
            g, [src_url], frozenset({src_url}), node_pins=pins
        )
        assert src_url not in hidden, hidden
    finally:
        sdk.close()


def test_why_blocks_labels_by_id_prunes_resolved_before_url_fallback(
    sdk_factory,
) -> None:
    """When labels_by_id resolves an id-keyed Point, assemble_why_blocks must
    prune it before the URL fallback so a colliding URL Object is never read."""
    from tortoise.why import assemble_why_blocks

    sdk = sdk_factory()
    try:
        key = "hint-col"
        _write(
            sdk,
            "CREATE (p:Point {id:$k, content:'Real Point', status:'live', "
            "  ep_alpha:9.0, ep_beta:1.0, posterior_alpha:9.0, posterior_beta:1.0, "
            "  confidence:0.9}), "
            "(oldp:Point {id:'hint-old-point', content:'Old Real', status:'superseded'}), "
            "(o:Object {url:$k, name:'Colliding URL Object', status:'live', "
            "  ep_alpha:1.0, ep_beta:9.0, posterior_alpha:1.0, posterior_beta:9.0, "
            "  confidence:0.1}), "
            "(oldo:Point {id:'hint-old-obj', content:'Old Bad', status:'superseded'}) "
            "CREATE (p)-[:CORRECTS]->(oldp), (o)-[:CORRECTS]->(oldo)",
            {"k": key},
        )
        blocks = assemble_why_blocks(
            sdk._get_proj(), [key], labels_by_id={key: "Point"}
        )
        assert key in blocks, blocks
        assert blocks[key]["ep"]["confidence_mean"] > 0.7, blocks[key]["ep"]
        assert blocks[key]["supersession"]["supersedes"] == [
            {"point_id": "hint-old-point", "content_snippet": "Old Real"}
        ], blocks[key]
    finally:
        sdk.close()


def test_why_url_fallback_respects_labels_by_id_and_canonical_visibility(
    sdk_factory,
) -> None:
    """R4 P1: URL fallback must honor labels_by_id and check visible_ids against
    the candidate node's canonical identity rather than its alias URL."""
    from tortoise.why import assemble_why_blocks

    sdk = sdk_factory()
    try:
        alias = "why-alias-u"
        _write(
            sdk,
            "CREATE (p:Point {id:'elsewhere-point', url:$u, content:'P', ep_alpha:1.0, ep_beta:9.0, "
            "  posterior_alpha:1.0, posterior_beta:9.0, status:'live'}), "
            "(o:Object {id:'elsewhere-obj', url:$u, name:'O', ep_alpha:9.0, ep_beta:1.0, "
            "  posterior_alpha:9.0, posterior_beta:1.0, status:'live'})",
            {"u": alias},
        )
        proj = sdk._get_proj()
        # Both canonical nodes are visible, so only labels_by_id keeps Point over Object.
        hinted = assemble_why_blocks(
            proj,
            [alias],
            labels_by_id={alias: "Point"},
            visible_ids={alias, "elsewhere-point", "elsewhere-obj"},
        )
        assert alias in hinted, hinted
        assert hinted[alias]["ep"]["confidence_mean"] < 0.3, hinted[alias]["ep"]

        # No label hint, so only canonical visibility excludes elsewhere-obj.
        vis_only = assemble_why_blocks(
            proj,
            [alias],
            visible_ids={alias, "elsewhere-point"},
        )
        assert alias in vis_only, vis_only
        assert vis_only[alias]["ep"]["confidence_mean"] < 0.3, vis_only[alias]["ep"]
    finally:
        sdk.close()


def test_ro_resolve_batch_preserves_global_arm_order_and_packed_snapshot_contract(
    sdk_factory,
) -> None:
    """Global arm precedence holds across _ro_resolve_batch tiers, and pinned
    snapshot unpacking validates aggregate cardinality/types and emits 26 cols."""
    from tortoise.search_engine import (
        _POINT_IDENTITY,
        _unpack_pinned_snapshot_rows,
        fetch_point_epistemic_state,
    )
    from tortoise.sense_making import _ro_resolve_batch

    sdk = sdk_factory()
    try:
        key = "batch-global-arm-key"
        _write(
            sdk,
            "CREATE (o:Object {url:$k, name:'Obj Url', status:'live'}), "
            "(p:Point {eventId:$k, content:'Pt EvId', status:'live'}), "
            "(s:Point {id:'snap-pt', content:'Snap Content', status:'live'})",
            {"k": key},
        )
        g = sdk._get_proj().g
        resolved = _ro_resolve_batch(g, [key])
        assert resolved[key]["layer"] == "Object", resolved

        # Snapshot helper: 29-col packed row -> exact 26-col row; malformed packs raise.
        snap = ((1, "live", False, False, None, None), "Snap Content", None)
        valid_dec = ["snap-pt"] + [None] * 25 + list(snap)
        unpacked = _unpack_pinned_snapshot_rows(
            [(1, [("snap-pt", [valid_dec])])],
            {"snap-pt": snap},
        )
        assert len(unpacked) == 1 and len(unpacked[0]) == 26, unpacked
        for bad_packed in (
            [],
            [(1, [("snap-pt", [valid_dec])]), (1, [("snap-pt", [valid_dec])])],
            [(2, [("snap-pt", [valid_dec])])],
            [(1, (("snap-pt", [valid_dec]),))],
            [(1, [("snap-pt", (valid_dec,))])],
        ):
            with pytest.raises(ValueError):
                _unpack_pinned_snapshot_rows(bad_packed, {"snap-pt": snap})

        row = g.ro_query(
            f"MATCH (n:Point {{id:'snap-pt'}}) RETURN id(n), {_POINT_IDENTITY}, n.content, n.pointKind"
        ).result_set[0]
        live_snap = (row[1], row[2], row[3])
        state = fetch_point_epistemic_state(
            g,
            ["snap-pt"],
            snapshots={"snap-pt": live_snap},
            node_pins={"snap-pt": (("Point", "id"), int(row[0]), "snap-pt")},
        )
        assert "snap-pt" in state and state["snap-pt"]["status"] == "live", state
    finally:
        sdk.close()
