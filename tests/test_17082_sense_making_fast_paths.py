"""#17082 — empty-graph early exits and reduced round trips in sense-making reads."""
from __future__ import annotations

from typing import Any

from tortoise.sense_making import (
    _concept_caches_for_proj,
    business_model_blueprint,
    business_spine_projection,
    focus_bar_options,
    search_entities,
    work_cascade_projection,
)


class _RecordingGraph:
    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.queries: list[str] = []

    def ro_query(self, cypher: str, *args: Any, **kwargs: Any) -> Any:
        self.queries.append(str(cypher))
        return self._inner.ro_query(cypher, *args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def _record(sdk: Any, monkeypatch: Any) -> _RecordingGraph:
    proj = sdk._get_proj()
    recorder = _RecordingGraph(proj.g)
    monkeypatch.setattr(proj, "g", recorder)
    return recorder


def test_empty_graph_reads_exit_early_with_exact_empty_shapes(sdk_factory, monkeypatch):
    sdk = sdk_factory()
    try:
        rec = _record(sdk, monkeypatch)
        bp = business_model_blueprint(sdk)
        assert bp["total_entities"] == 0
        assert bp["kinds"] == []
        assert bp["edges"] == []
        assert bp["focus_options"]["products"] == []
        assert bp["focus_options"]["segments"] == []
        assert bp["focus_options"]["owners"] == []
        assert [x["value"] for x in bp["focus_options"]["lifecycles"]] == [
            "active", "include_drafts", "include_completed", "all"
        ]
        assert "properties(" not in " ".join(rec.queries)
        assert len(rec.queries) <= 2, rec.queries

        rec.queries.clear()
        focus = focus_bar_options(sdk)
        assert focus["products"] == [] and focus["segments"] == [] and focus["owners"] == []
        assert len(rec.queries) <= 2, rec.queries

        rec.queries.clear()
        spine = business_spine_projection(sdk, limit=50)
        assert spine["items"] == [] and spine["total_count"] == 0
        assert spine["columns"] and spine["strips"]
        assert all(col["items"] == [] and col["total"] == 0 for col in spine["columns"])
        assert all(strip["items"] == [] and strip["total"] == 0 for strip in spine["strips"])
        assert spine["focus_options"]["products"] == []
        assert len(rec.queries) <= 2, rec.queries

        rec.queries.clear()
        work = work_cascade_projection(sdk, group_by="goal")
        assert work["mode"] == "roots" and work["groups"] == []
        assert work["total_groups"] == 0 and work["has_more"] is False
        assert work["unlinked"]["items"] == [] and work["unlinked"]["total_count"] == 0
        assert work["focus_options"]["products"] == []
        assert len(rec.queries) <= 2, rec.queries

        rec.queries.clear()
        found = search_entities(sdk, "onboarding")
        assert found == {"items": [], "query": "onboarding", "count": 0}
        assert len(rec.queries) <= 1, rec.queries
    finally:
        sdk.close()


def test_focus_bar_combines_queries_and_preserves_products_segments_owners_and_tags(
    sdk_factory, monkeypatch
):
    sdk = sdk_factory()
    try:
        product = sdk.create_entity(
            "object", "Core Platform", objectKind="product-strategy:product"
        )["node"]["id"]
        segment = sdk.create_entity(
            "object", "Enterprise", objectKind="product-strategy:customerSegment"
        )["node"]["id"]
        owner = sdk.create_entity(
            "subject", "Reliability Squad", subjectKind="core:Team"
        )["node"]["id"]
        alias_product = sdk.create_entity(
            "object", "Same Label", objectKind="product-strategy:product"
        )["node"]["id"]
        sdk._get_proj().g.query(
            "CREATE (c:Concept {id:'cpt_topic', schemeId:'cs_topic', slug:'core:topic', "
            "prefLabel:'Core Platform', name:'Core Platform', status:'live'}) "
            "WITH c MATCH (o:Object {id:$pid}) CREATE (o)-[:TAGGED]->(c)",
            params={"pid": product},
        )
        sdk._get_proj().g.query(
            "CREATE (c:Concept {id:'cpt_focus', schemeId:'cs_topic', slug:'focus:topic', "
            "prefLabel:'Focus Topic', name:'Focus Topic', status:'live'}) "
            "WITH c MATCH (o:Object {id:$pid}) CREATE (o)-[:TAGGED]->(c)",
            params={"pid": alias_product},
        )

        rec = _record(sdk, monkeypatch)
        opts = focus_bar_options(sdk, limit=20)
        assert len(rec.queries) == 1, rec.queries
        assert "properties(" not in rec.queries[0]
        product_ids = {p["id"] for p in opts["products"]}
        product_labels = [p["label"] for p in opts["products"]]
        assert product in product_ids and alias_product in product_ids
        assert segment in {s["id"] for s in opts["segments"]}
        assert owner in {o["id"] for o in opts["owners"]}
        # A tag colliding with a product label is omitted; a unique tag appears.
        assert product_labels.count("Core Platform") == 1
        assert "Focus Topic" in product_labels
        assert any(p.get("source") == "topic" and p["label"] == "Focus Topic" for p in opts["products"])
    finally:
        sdk.close()


def test_populated_blueprint_and_spine_keep_semantics_and_query_work_bounded(
    sdk_factory, monkeypatch
):
    sdk = sdk_factory()
    try:
        product = sdk.create_entity(
            "object", "Living Product", objectKind="product-strategy:product"
        )["node"]["id"]
        sdk.create_entity(
            "object", "Daily Ops Task", objectKind="core:WorkItem", status="live"
        )
        rec = _record(sdk, monkeypatch)
        bp = business_model_blueprint(sdk, include_empty=False)
        assert bp["total_entities"] >= 2
        assert any(k["canonical_kind"] == "product-strategy:product" for k in bp["kinds"])
        # No full-graph properties() payloads; edge queries are scalar.
        assert "properties(" not in " ".join(rec.queries)

        rec.queries.clear()
        spine = business_spine_projection(sdk, limit=200)
        assert product in {item["id"] for item in spine["items"]}
        assert all("properties(" not in q for q in rec.queries)
        assert any("$spine_kinds" in q for q in rec.queries), (
            "spine candidate scan must push the SKOS spine-kind filter into Cypher"
        )
        # The empty-graph read guard plus spine reads stay well below the old
        # per-endpoint query fan-out (concept snapshot + catalog + focus combos).
        assert len(rec.queries) < 30, len(rec.queries)
    finally:
        sdk.close()


def test_spine_kind_prefilter_includes_legacy_aliases_and_superseded_kinds(
    sdk_factory, monkeypatch
):
    sdk = sdk_factory()
    try:
        g = sdk._get_proj().g
        # Legacy alias: resolves via TABLE_KIND_MAPS to core:workflow (spine).
        g.query(
            "CREATE (n:Object {id:'legacy_wf', name:'Legacy Workflow', "
            "objectKind:'product-strategy:workflow', status:'live'})"
        )
        # Graph-local custom kind whose old spelling is superseded into a spine kind.
        g.query(
            "MERGE (s:ConceptScheme {id:'cs_object_types', "
            "slug:'core:objectTypes', role:'kind'}) "
            "CREATE (live:Concept {id:'cpt_live_wf', schemeId:'cs_object_types', "
            "schemeRole:'kind', slug:'custom:workflow', prefLabel:'Workflow', "
            "altLabels:['custom:oldkind'], status:'live', origin:'runtime', "
            "behaviorJson:'{\"altitude\":\"spine\"}'}) "
            "CREATE (old:Concept {id:'cpt_old_kind', schemeId:'cs_object_types', "
            "schemeRole:'kind', slug:'custom:oldkind', prefLabel:'Old Kind', "
            "status:'superseded', origin:'runtime', supersededBy:'cpt_live_wf'})"
        )
        g.query(
            "CREATE (n:Object {id:'superseded_wf', name:'Superseded Workflow', "
            "objectKind:'custom:oldkind', status:'live'})"
        )
        sdk._get_proj()._topic_snapshot = None

        rec = _record(sdk, monkeypatch)
        spine = business_spine_projection(sdk, limit=200)
        ids = {item["id"] for item in spine["items"]}
        assert "legacy_wf" in ids, "legacy alias kind must not be filtered out"
        assert "superseded_wf" in ids, "superseded-to-spine kind must not be filtered out"
        by_id = {item["id"]: item for item in spine["items"]}
        assert by_id["legacy_wf"]["column"] == "journeys_workflows"
        assert by_id["superseded_wf"]["column"] == "journeys_workflows"
        assert any("$spine_kinds" in q for q in rec.queries)
    finally:
        sdk.close()


def test_taxonomy_invalidation_honors_projection_cache_after_concept_write(sdk_factory):
    sdk = sdk_factory()
    try:
        proj = sdk._get_proj()
        first = _concept_caches_for_proj(proj)
        assert not any(c.get_concept("cpt_new_topic") for c in first)
        proj.g.query(
            "MERGE (s:ConceptScheme {id:'cs_object_types', "
            "slug:'core:objectTypes', role:'kind'}) "
            "CREATE (c:Concept {id:'cpt_new_topic', schemeId:'cs_object_types', "
            "schemeRole:'kind', slug:'custom:newtopic', prefLabel:'New Topic', "
            "status:'live', origin:'runtime'})"
        )
        # Writers that materialize taxonomy nodes without bumping skos_revision
        # rely on this projection-local invalidation hook.
        proj._invalidate_graph_concept_cache()
        after = _concept_caches_for_proj(proj)
        assert any(c.get_concept("cpt_new_topic") is not None for c in after)
    finally:
        sdk.close()
