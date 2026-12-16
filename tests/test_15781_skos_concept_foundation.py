"""#15781 — #15705 Phase 1: SKOS ConceptScheme & Concept foundation.

Covers:
1. Postgres migration ``20261212000010_skos_concept_foundation.sql`` schema,
   indexes, RLS/grants, ``node_identity`` extension (preserving all 6 prior
   canonical labels + ``Concept -> id``), and ``prevent_broader_cycle`` trigger.
2. Deterministic IDs (``cpt_<sha256[:16]>`` for ``core``/``pack``) and runtime
   ULID IDs (``cpt_<ulid>`` for ``runtime``).
3. FalkorDB live ``apply()`` vs ``rebuild_all()`` parity across all 5 SKOS
   journal event types, range index declarations, and **zero ``embedding``
   property stored on FalkorDB ``:Concept`` nodes**.
4. Postgres ``record_projection.replay_plan`` statement emission for all 5
   SKOS event types and ``cache_projection.read_record_view`` / ``read_skos_view``.
5. ``ConceptCache`` traversals (``read_filter_concepts``, ``expand_membership``,
   ``effective_behavior`` inheritance + multi-parent conflict detection,
   ``resolve_by_label``, cache version + invalidation hooks).
6. DAG cycle refusal on ``BROADER`` (self-loops and transitive cycles) in both
   ``ConceptCache`` and FalkorDB projections.
7. 3-mode governance (``open``, ``governed``, ``locked``) and pack/admin-only
   ``behavior`` enforcement across all modes.
8. EP-inertness boundary: ``tortoise.ep.BeliefEngine`` never traverses or
   mutates via ``BROADER``, ``RELATED``, or ``EXACT_MATCH``.
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from operator import methodcaller
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from tortoise import cache_projection as cp  # noqa: E402
from tortoise import record_projection as rp  # noqa: E402
from tortoise.concept_cache import (  # noqa: E402
    BehaviorConflictError,
    BroaderCycleError,
    ConceptCache,
    GovernanceError,
)
from tortoise.ep import (  # noqa: E402
    EP_TRAVERSAL_RELS,
    SKOS_INERT_RELS,
    TortoiseEP,
    _validate_ep_rel,
    mechanism_rel_type,
)
from tortoise.ids import (  # noqa: E402
    concept_id_for_origin,
    deterministic_concept_id,
    deterministic_scheme_id,
    mint_concept_id,
)
from tortoise.log import EventLog  # noqa: E402
from tortoise.projection import (  # noqa: E402
    _NO_POINT_FOLD,
    _RANGE_INDEX_LABEL_PROPS,
    FalkorProjection,
    _replay_write_scope,
)
from tortoise.security import KNOWN_REL_TYPES  # noqa: E402


def _embedded_proj(name: str) -> FalkorProjection:
    return FalkorProjection(
        os.path.join(tempfile.mkdtemp(prefix="tortoise_15781_"), name),
        graph_name="test",
    )


def _raw_write(proj: FalkorProjection, cypher: str, params: dict | None = None) -> None:
    with _replay_write_scope():
        methodcaller("query", cypher, params=params or {})(proj.g)


# ── 1. Deterministic & runtime Concept IDs ───────────────────────────────────

def test_concept_id_helpers() -> None:
    cid1 = deterministic_concept_id("point-kinds", "claim")
    cid2 = deterministic_concept_id("point-kinds", "claim")
    assert cid1 == cid2
    assert re.fullmatch(r"cpt_[0-9a-f]{16}", cid1), cid1
    assert cid1 != deterministic_concept_id("point-kinds", "fact")
    assert cid1 != deterministic_concept_id("topics", "claim")

    assert concept_id_for_origin("core", "point-kinds", "claim") == cid1
    assert concept_id_for_origin("pack", "point-kinds", "claim") == cid1

    rt1 = mint_concept_id()
    rt2 = concept_id_for_origin("runtime", "topics", "custom-topic")
    assert rt1.startswith("cpt_") and rt2.startswith("cpt_")
    assert rt1 != rt2 and len(rt1) > 20
    assert deterministic_scheme_id("point-kinds") == "cs_point-kinds"


# ── 3. FalkorDB live vs rebuild_all parity + zero embeddings + range indexes ─

def _sample_skos_journal() -> tuple[list[dict], dict[str, str]]:
    cs_kind = deterministic_scheme_id("point-kinds")
    cs_topic = deterministic_scheme_id("domain-topics")
    c_root = deterministic_concept_id("point-kinds", "belief-claim")
    c_leaf = deterministic_concept_id("point-kinds", "kpi-claim")
    c_eq = deterministic_concept_id("domain-topics", "ai-ml")
    c_topic = mint_concept_id()
    c_old = deterministic_concept_id("domain-topics", "legacy-ml")
    ids = {
        "cs_kind": cs_kind,
        "cs_topic": cs_topic,
        "c_root": c_root,
        "c_leaf": c_leaf,
        "c_eq": c_eq,
        "c_topic": c_topic,
        "c_old": c_old,
    }
    events = [
        {
            "type": "ConceptSchemeUpserted",
            "id": cs_kind,
            "slug": "point-kinds",
            "role": "kind",
            "governance_mode": "open",
            "title": "Point Kinds",
        },
        {
            "type": "ConceptSchemeUpserted",
            "id": cs_topic,
            "slug": "domain-topics",
            "role": "topic",
            "governance_mode": "governed",
            "title": "Domain Topics",
        },
        {
            "type": "ConceptCreated",
            "id": c_root,
            "scheme_id": cs_kind,
            "scheme_role": "kind",
            "scheme_slug": "point-kinds",
            "slug": "belief-claim",
            "pref_label": "Belief Claim",
            "alt_labels": ["Claim"],
            "status": "live",
            "origin": "core",
            "behavior": {"ep_prior": 0.65, "half_life_days": 90},
            "embedding": [0.1] * 8,
        },
        {
            "type": "ConceptCreated",
            "id": c_leaf,
            "scheme_id": cs_kind,
            "scheme_role": "kind",
            "scheme_slug": "point-kinds",
            "slug": "kpi-claim",
            "pref_label": "KPI Claim",
            "alt_labels": ["Metric Claim"],
            "status": "live",
            "origin": "pack",
            "pack_id": "pack_finance",
            "embedding": [0.2] * 8,
        },
        {
            "type": "ConceptCreated",
            "id": c_eq,
            "scheme_id": cs_topic,
            "scheme_role": "topic",
            "scheme_slug": "domain-topics",
            "slug": "ai-ml",
            "pref_label": "AI & ML",
            "alt_labels": ["Machine Learning"],
            "status": "live",
            "origin": "core",
        },
        {
            "type": "ConceptCreated",
            "id": c_topic,
            "scheme_id": cs_topic,
            "scheme_role": "topic",
            "scheme_slug": "domain-topics",
            "slug": "llm-agents",
            "pref_label": "LLM Agents",
            "status": "draft",
            "origin": "runtime",
        },
        {
            "type": "ConceptCreated",
            "id": c_old,
            "scheme_id": cs_topic,
            "scheme_role": "topic",
            "scheme_slug": "domain-topics",
            "slug": "legacy-ml",
            "pref_label": "Legacy ML",
            "status": "live",
            "origin": "pack",
        },
        {
            "type": "ConceptUpdated",
            "id": c_eq,
            "pref_label": "AI and Machine Learning",
            "alt_labels": ["Machine Learning", "Artificial Intelligence"],
        },
        {
            "type": "ConceptSuperseded",
            "id": c_old,
            "superseded_by": c_eq,
        },
        {
            "type": "ConceptLinked",
            "src_id": c_leaf,
            "rel_type": "BROADER",
            "tgt_id": c_root,
        },
        {
            "type": "ConceptLinked",
            "src_id": c_topic,
            "rel_type": "BROADER",
            "tgt_id": c_eq,
        },
        {
            "type": "ConceptLinked",
            "src_id": c_leaf,
            "rel_type": "RELATED",
            "tgt_id": c_eq,
        },
        {
            "type": "ConceptLinked",
            "src_id": c_old,
            "rel_type": "EXACT_MATCH",
            "tgt_id": c_eq,
        },
    ]
    return events, ids


def _write_jsonl_dir(tmp_path: Path, name: str, events: list[dict]) -> str:
    log_dir = tmp_path / name
    log_dir.mkdir(parents=True, exist_ok=True)
    with (log_dir / "events.jsonl").open("w", encoding="utf-8") as fh:
        for i, ev in enumerate(events):
            row = {"seq": i + 1, "ts": "2026-12-12T00:00:00Z", **ev}
            fh.write(json.dumps(row) + "\n")
    return str(log_dir)


def _graph_skos_snapshot(proj: FalkorProjection) -> tuple[list, list, list]:
    schemes = proj.g.ro_query(
        "MATCH (s:ConceptScheme) "
        "RETURN s.id, s.slug, s.role, s.governanceMode, s.title ORDER BY s.id"
    ).result_set
    concepts = proj.g.ro_query(
        "MATCH (c:Concept) "
        "RETURN c.id, c.schemeId, c.schemeRole, c.slug, c.prefLabel, "
        "       c.altLabels, c.status, c.supersededBy, keys(c) ORDER BY c.id"
    ).result_set
    edges = proj.g.ro_query(
        "MATCH (a:Concept)-[r:BROADER|RELATED|EXACT_MATCH]->(b:Concept) "
        "RETURN a.id, type(r), b.id ORDER BY a.id, type(r), b.id"
    ).result_set
    return schemes, concepts, edges


def test_falkordb_live_vs_rebuild_all_parity_indexes_and_zero_embeddings(
    tmp_path: Path,
) -> None:
    events, ids = _sample_skos_journal()

    range_map = dict(_RANGE_INDEX_LABEL_PROPS)
    assert set(range_map["Concept"]) >= {"id", "slug", "prefLabel", "schemeId"}
    assert set(range_map["ConceptScheme"]) >= {"id", "slug"}
    for prop in ("id", "slug", "prefLabel", "schemeId"):
        assert ("Concept", prop, "RANGE") in FalkorProjection._REQUIRED_RANGE_INDEXES
    assert {"BROADER", "RELATED", "EXACT_MATCH"} <= KNOWN_REL_TYPES
    assert {
        "ConceptSchemeUpserted", "ConceptCreated", "ConceptUpdated",
        "ConceptSuperseded", "ConceptLinked",
    } <= _NO_POINT_FOLD

    proj_live = _embedded_proj("live.db")
    for ev in events:
        proj_live.apply(ev)

    proj_replay = _embedded_proj("replay.db")
    log_dir = _write_jsonl_dir(tmp_path, "skos_replay", events)
    proj_replay.rebuild_all(log_dir, confirm_destructive=True)

    proj_apply_replay = _embedded_proj("apply_replay.db")
    proj_apply_replay.rebuild(
        EventLog(os.path.join(log_dir, "events.jsonl")), confirm_destructive=True
    )

    live_snap = _graph_skos_snapshot(proj_live)
    replay_snap = _graph_skos_snapshot(proj_replay)
    assert live_snap == replay_snap
    assert _graph_skos_snapshot(proj_apply_replay) == live_snap

    concepts = live_snap[1]
    assert len(concepts) == 5
    for row in concepts:
        node_keys = row[-1]
        assert "embedding" not in node_keys, f"embedding leaked onto FalkorDB :Concept: {row}"
        assert "embedding_vec" not in node_keys

    by_id = {row[0]: row for row in concepts}
    assert by_id[ids["c_eq"]][4] == "AI and Machine Learning"
    assert set(by_id[ids["c_eq"]][5]) == {"Machine Learning", "Artificial Intelligence"}
    assert by_id[ids["c_old"]][6] == "superseded"
    assert by_id[ids["c_old"]][7] == ids["c_eq"]

    # ConceptCache loaded from graph matches journal fold.
    from_graph = ConceptCache.load_from_graph(proj_live.g)
    from_events = ConceptCache.from_events(events)
    assert from_graph.effective_behavior(ids["c_leaf"]) == {"ep_prior": 0.65, "half_life_days": 90}
    assert from_events.effective_behavior(ids["c_leaf"]) == {"ep_prior": 0.65, "half_life_days": 90}
    assert ids["c_topic"] not in from_graph.read_filter_concepts(ids["c_eq"])


# ── 4. Postgres record_projection & cache_projection parity ──────────────────

def test_record_projection_emits_skos_plan_and_merges_concept_props() -> None:
    """All 5 SKOS event types emit record mutations, and ConceptCreated merges props (#16039)."""
    events, _ids = _sample_skos_journal()
    plan = rp.replay_plan(events, org_id="org-1", graph_id="graph-1", position=False)
    sqls = [stmt.sql for stmt in plan]
    assert any("INSERT INTO public.concept_scheme" in s for s in sqls)
    assert any("INSERT INTO public.node_identity" in s and "'Concept'" in s for s in sqls)
    assert any("INSERT INTO public.concept " in s for s in sqls)
    assert any("UPDATE public.concept SET pref_label" in s for s in sqls)
    assert any("UPDATE public.concept SET status = 'superseded'" in s for s in sqls)
    assert any("INSERT INTO public.relation" in s and "'Concept'" in s for s in sqls)

    # Item 2 (#16039): a partial ConceptCreated re-upsert merges props (||)
    # rather than replacing them so earlier tail keys survive.
    cs_id = deterministic_scheme_id("kinds")
    cid = deterministic_concept_id("kinds", "claim")
    reupsert_plan = rp.replay_plan(
        [
            {
                "type": "ConceptCreated",
                "id": cid,
                "scheme_id": cs_id,
                "slug": "claim",
                "pref_label": "Claim",
                "origin": "core",
                "scope_note": "initial scope note",
                "custom_tail_key": "preserve-me",
            },
            {
                "type": "ConceptCreated",
                "id": cid,
                "scheme_id": cs_id,
                "slug": "claim",
                "pref_label": "Claim",
                "origin": "core",
            },
        ],
        org_id="org-1",
        graph_id="graph-1",
        position=False,
    )
    concept_inserts = [s for s in reupsert_plan if "INSERT INTO public.concept " in s.sql]
    assert len(concept_inserts) == 2
    for stmt in concept_inserts:
        assert "props = public.concept.props || EXCLUDED.props" in stmt.sql
        assert "props = EXCLUDED.props" not in stmt.sql
    first_tail = json.loads(concept_inserts[0].params[-1])
    second_tail = json.loads(concept_inserts[1].params[-1])
    assert first_tail == {"scope_note": "initial scope note", "custom_tail_key": "preserve-me"}
    assert second_tail == {}


def test_direct_record_view_with_concept_in_nodes_reports_complete_coverage() -> None:
    """Direct RecordView carrying Concept in view.nodes reconciles coverage (#16039, #16198)."""
    proj = _embedded_proj("direct_cov.db")
    direct = cp.RecordView(
        nodes=(
            cp.RecordNode("Source", "src-cov-1", {"id": "src-cov-1", "extra": "kept"}),
            cp.RecordNode("Concept", "cpt-cov-genre", {"id": "cpt-cov-genre", "slug": "brief"}),
        ),
        relations=(
            cp.RecordRelation(
                "HAS_GENRE", "Source", "src-cov-1", "Concept", "cpt-cov-genre",
                idx=1, props={"weight": 2},
            ),
        ),
    )
    full_report = proj.rebuild_from_record(direct, confirm_destructive=True)
    assert full_report["nodes_selected"] == 2
    assert full_report["nodes_written"] == 2
    assert full_report["coverage"] == cp.COVERAGE_COMPLETE

    bounded_report = proj.rebuild_from_record(direct, confirm_destructive=True, limit=1)
    assert bounded_report["nodes_selected"] == 1
    assert bounded_report["nodes_written"] == 1
    assert bounded_report["coverage"] == cp.COVERAGE_PARTIAL

    # Mixed view with both a Concept in view.nodes and dedicated skos_concepts
    # must count only planned node_keys without double-counting skos_concepts.
    mixed = cp.RecordView(
        nodes=direct.nodes,
        relations=direct.relations,
        skos_schemes=({"id": "cs_kinds", "slug": "kinds", "role": "kind"},),
        skos_concepts=(
            {
                "id": "cpt-cov-kind",
                "scheme_id": "cs_kinds",
                "slug": "doc",
                "pref_label": "Doc",
                "status": "live",
                "origin": "core",
            },
        ),
    )
    mixed_report = proj.rebuild_from_record(mixed, confirm_destructive=True)
    assert mixed_report["nodes_selected"] == 2
    assert mixed_report["nodes_written"] == 2
    assert mixed_report["coverage"] == cp.COVERAGE_COMPLETE


# ── 4b. A replayed ConceptCreated keeps what it does not carry ───────────────

def test_a_replay_without_behavior_or_scheme_role_keeps_the_stored_values() -> None:
    """Both stores keep the payload an omitted field does not restate (#16015, #16039).

    Core/pack Concept ids are DETERMINISTIC by design (``deterministic_concept_id``:
    "re-seeding … produces the exact same canonical ID"), so a re-seed IS a replay of
    ``ConceptCreated`` over an existing Concept. On first create, omitting
    ``scheme_role`` derives it from the existing ``:ConceptScheme`` node's ``role``
    (falling back to ``"topic"`` only when the scheme does not exist) so
    ``ConceptCache.load_from_graph`` and ``ConceptCache.from_events`` agree.
    """
    proj = _embedded_proj("replay_carry.db")
    cid = deterministic_concept_id("kinds", "claim")
    cid_omitted = deterministic_concept_id("kinds", "hypothesis")
    cid_orphan = deterministic_concept_id("missing-scheme", "orphan")
    cs_id = deterministic_scheme_id("kinds")
    events = [
        {"type": "ConceptSchemeUpserted", "id": cs_id, "slug": "kinds", "role": "kind"},
        {"type": "ConceptCreated", "id": cid, "scheme_id": cs_id, "scheme_role": "kind",
         "slug": "claim", "pref_label": "Claim", "origin": "core",
         "behavior": {"ep_prior": 0.5}},
        # The re-seed: same canonical id, neither field restated.
        {"type": "ConceptCreated", "id": cid, "scheme_id": cs_id,
         "slug": "claim", "pref_label": "Claim", "origin": "core"},
        # Item 5 (#16039): first create omitting scheme_role on a `kind` scheme.
        {"type": "ConceptCreated", "id": cid_omitted, "scheme_id": cs_id,
         "slug": "hypothesis", "pref_label": "Hypothesis", "origin": "core"},
        # Fallback when scheme does not exist -> "topic".
        {"type": "ConceptCreated", "id": cid_orphan, "scheme_id": "cs_missing",
         "slug": "orphan", "pref_label": "Orphan", "origin": "runtime"},
    ]
    for ev in events:
        proj.apply(ev)
    row = proj.g.ro_query(
        "MATCH (c:Concept {id:$id}) RETURN c.behaviorJson, c.schemeRole", {"id": cid}
    ).result_set
    behavior_json, scheme_role = row[0]
    assert json.loads(behavior_json) == {"ep_prior": 0.5}, behavior_json
    assert scheme_role == "kind", scheme_role

    omitted_row = proj.g.ro_query(
        "MATCH (c:Concept {id:$id}) RETURN c.schemeRole", {"id": cid_omitted}
    ).result_set
    assert omitted_row == [["kind"]], omitted_row

    orphan_row = proj.g.ro_query(
        "MATCH (c:Concept {id:$id}) RETURN c.schemeRole", {"id": cid_orphan}
    ).result_set
    assert orphan_row == [["topic"]], orphan_row

    from_graph = ConceptCache.load_from_graph(proj.g)
    from_events = ConceptCache.from_events(events)
    assert from_graph.get_concept(cid_omitted).scheme_role == "kind"
    assert from_events.get_concept(cid_omitted).scheme_role == "kind"
    assert from_graph.get_concept(cid_orphan).scheme_role == "topic"
    assert from_events.get_concept(cid_orphan).scheme_role == "topic"


# ── 5. ConceptCache traversal, label lookup, & invalidation ──────────────────

def test_concept_cache_traversal_label_lookup_and_invalidation() -> None:
    cache = ConceptCache()
    versions: list[int] = []
    cache.register_invalidation_hook(versions.append)

    cs = cache.upsert_scheme(slug="entity-kinds", role="kind", governance_mode="open")
    entity = cache.upsert_concept(
        scheme_id=cs.id, slug="entity", pref_label="Entity", origin="core"
    )
    person = cache.upsert_concept(
        scheme_id=cs.id, slug="person", pref_label="Person", origin="core"
    )
    org = cache.upsert_concept(
        scheme_id=cs.id, slug="organization", pref_label="Organization",
        alt_labels=["Company", "Org"], origin="core",
    )
    saas = cache.upsert_concept(
        scheme_id=cs.id, slug="saas-company", pref_label="SaaS Company", origin="pack"
    )
    ai_saas = cache.upsert_concept(
        scheme_id=cs.id, slug="ai-saas", pref_label="AI SaaS", origin="pack"
    )
    ml_vendor = cache.upsert_concept(
        scheme_id=cs.id, slug="ml-vendor", pref_label="ML Vendor", origin="pack"
    )
    llm_startup = cache.upsert_concept(
        scheme_id=cs.id, slug="llm-startup", pref_label="LLM Startup", origin="runtime"
    )
    draft_child = cache.upsert_concept(
        scheme_id=cs.id, slug="pending-subkind", pref_label="Pending Subkind",
        status="draft", origin="runtime",
    )
    vc = cache.upsert_concept(
        scheme_id=cs.id, slug="venture-capital", pref_label="Venture Capital", origin="core"
    )

    cache.link_concepts(person.id, "BROADER", entity.id)
    cache.link_concepts(org.id, "BROADER", entity.id)
    cache.link_concepts(saas.id, "BROADER", org.id)
    cache.link_concepts(ai_saas.id, "BROADER", saas.id)
    cache.link_concepts(ai_saas.id, "EXACT_MATCH", ml_vendor.id)
    cache.link_concepts(llm_startup.id, "BROADER", ml_vendor.id)
    cache.link_concepts(draft_child.id, "BROADER", saas.id)
    cache.link_concepts(org.id, "RELATED", vc.id)

    # read_filter_concepts: downward + EXACT_MATCH only; ignores BROADER parent, RELATED, draft.
    filtered = cache.read_filter_concepts(org.id)
    assert filtered == {org.id, saas.id, ai_saas.id, ml_vendor.id, llm_startup.id}
    assert entity.id not in filtered
    assert vc.id not in filtered
    assert draft_child.id not in filtered
    assert cache.read_filter_concepts(draft_child.id) == frozenset()

    # expand_membership: up + down + EXACT_MATCH, without leaking to cousin Person branch or RELATED VC.
    expanded = cache.expand_membership(ai_saas.id)
    assert expanded == {entity.id, org.id, saas.id, ai_saas.id, ml_vendor.id, llm_startup.id}
    assert person.id not in expanded
    assert vc.id not in expanded
    assert draft_child.id not in expanded

    # Label resolution across slug / prefLabel / altLabels, respecting draft visibility.
    assert [c.id for c in cache.resolve_by_label("  company ")] == [org.id]
    assert [c.id for c in cache.resolve_by_label("ai-saas")] == [ai_saas.id]
    assert cache.resolve_by_label("Pending Subkind") == ()
    assert [c.id for c in cache.resolve_by_label("Pending Subkind", include_draft=True)] == [
        draft_child.id
    ]
    assert versions and versions[-1] == cache.version


# ── 6. effective_behavior inheritance & conflict detection ───────────────────

def test_effective_behavior_inheritance_and_conflict_detection() -> None:
    cache = ConceptCache()
    cs = cache.upsert_scheme(slug="kinds", role="kind", governance_mode="open")
    root = cache.upsert_concept(
        scheme_id=cs.id, slug="root", pref_label="Root", origin="core",
        behavior={"ep_prior": 0.7, "retention_days": 365},
    )
    mid = cache.upsert_concept(
        scheme_id=cs.id, slug="mid", pref_label="Mid", origin="core",
        behavior={"retention_days": 90},
    )
    leaf = cache.upsert_concept(
        scheme_id=cs.id, slug="leaf", pref_label="Leaf", origin="runtime",
    )
    cache.link_concepts(mid.id, "BROADER", root.id)
    cache.link_concepts(leaf.id, "BROADER", mid.id)
    assert cache.effective_behavior(leaf.id) == {"ep_prior": 0.7, "retention_days": 90}

    # Conflicting diamond parents refuse unless resolved explicitly on child.
    pa = cache.upsert_concept(
        scheme_id=cs.id, slug="pa", pref_label="PA", origin="pack",
        behavior={"retention_days": 30},
    )
    pb = cache.upsert_concept(
        scheme_id=cs.id, slug="pb", pref_label="PB", origin="pack",
        behavior={"retention_days": 180},
    )
    conflict_child = cache.upsert_concept(
        scheme_id=cs.id, slug="conflict-child", pref_label="Conflict Child", origin="runtime"
    )
    cache.link_concepts(conflict_child.id, "BROADER", pa.id)
    cache.link_concepts(conflict_child.id, "BROADER", pb.id)
    with pytest.raises(BehaviorConflictError, match="retention_days"):
        cache.effective_behavior(conflict_child.id)


# ── 7. DAG cycle refusal on BROADER ──────────────────────────────────────────

def test_broader_dag_cycle_refusal_in_cache_and_falkordb(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    cache = ConceptCache()
    cs = cache.upsert_scheme(slug="topics", role="topic", governance_mode="open")
    a = cache.upsert_concept(scheme_id=cs.id, slug="a", pref_label="A", origin="core")
    b = cache.upsert_concept(scheme_id=cs.id, slug="b", pref_label="B", origin="core")
    c = cache.upsert_concept(scheme_id=cs.id, slug="c", pref_label="C", origin="core")
    d = cache.upsert_concept(scheme_id=cs.id, slug="d", pref_label="D", origin="core")

    with pytest.raises(BroaderCycleError):
        cache.link_concepts(a.id, "BROADER", a.id)

    cache.link_concepts(a.id, "BROADER", b.id)
    cache.link_concepts(b.id, "BROADER", c.id)
    with pytest.raises(BroaderCycleError):
        cache.link_concepts(c.id, "BROADER", a.id)

    # Live FalkorDB apply() refuses both self-loops and transitive cycles.
    proj = _embedded_proj("cycles.db")
    base_events = [
        {"type": "ConceptSchemeUpserted", "id": cs.id, "slug": "topics", "role": "topic"},
        {"type": "ConceptCreated", "id": a.id, "scheme_id": cs.id, "scheme_role": "topic",
         "slug": "a", "pref_label": "A", "origin": "core"},
        {"type": "ConceptCreated", "id": b.id, "scheme_id": cs.id, "scheme_role": "topic",
         "slug": "b", "pref_label": "B", "origin": "core"},
        {"type": "ConceptCreated", "id": c.id, "scheme_id": cs.id, "scheme_role": "topic",
         "slug": "c", "pref_label": "C", "origin": "core"},
        {"type": "ConceptLinked", "src_id": a.id, "rel_type": "BROADER", "tgt_id": b.id},
        {"type": "ConceptLinked", "src_id": b.id, "rel_type": "BROADER", "tgt_id": c.id},
    ]
    for ev in base_events:
        proj.apply(ev)

    with pytest.raises(BroaderCycleError):
        proj.apply({"type": "ConceptLinked", "src_id": a.id, "rel_type": "BROADER", "tgt_id": a.id})
    with pytest.raises(BroaderCycleError):
        proj.apply({"type": "ConceptLinked", "src_id": c.id, "rel_type": "BROADER", "tgt_id": a.id})

    # Item 3 (#16039): journal replay (rebuild_all / rebuild) is total — cyclic
    # BROADER events are skipped with a warning and the rest of the journal completes.
    cycle_events = [
        *base_events,
        {"type": "ConceptLinked", "src_id": a.id, "rel_type": "BROADER", "tgt_id": a.id},
        {"type": "ConceptLinked", "src_id": c.id, "rel_type": "BROADER", "tgt_id": a.id},
        {"type": "ConceptCreated", "id": d.id, "scheme_id": cs.id, "scheme_role": "topic",
         "slug": "d", "pref_label": "D", "origin": "core"},
        {"type": "ConceptLinked", "src_id": d.id, "rel_type": "BROADER", "tgt_id": c.id},
    ]
    cycle_dir = _write_jsonl_dir(tmp_path, "cycles_jsonl", cycle_events)

    proj_rb = _embedded_proj("cycles_rb.db")
    with caplog.at_level("WARNING", logger="tortoise.projection.edges"):
        proj_rb.rebuild_all(cycle_dir, confirm_destructive=True)
    assert any("skipping cyclic SKOS BROADER" in rec.message for rec in caplog.records)
    broader_edges = proj_rb.g.ro_query(
        "MATCH (s:Concept)-[:BROADER]->(t:Concept) RETURN s.id, t.id ORDER BY s.id, t.id"
    ).result_set
    assert sorted(tuple(row) for row in broader_edges) == sorted([
        (a.id, b.id),
        (b.id, c.id),
        (d.id, c.id),
    ])

    proj_ev_rb = _embedded_proj("cycles_ev_rb.db")
    proj_ev_rb.rebuild(
        EventLog(os.path.join(cycle_dir, "events.jsonl")), confirm_destructive=True
    )
    ev_broader_edges = proj_ev_rb.g.ro_query(
        "MATCH (s:Concept)-[:BROADER]->(t:Concept) RETURN s.id, t.id ORDER BY s.id, t.id"
    ).result_set
    assert sorted(tuple(row) for row in ev_broader_edges) == sorted([
        (a.id, b.id),
        (b.id, c.id),
        (d.id, c.id),
    ])


# ── 8. Three governance modes & pack/admin-only behavior ─────────────────────

def test_three_governance_modes_and_pack_only_behavior() -> None:
    cache = ConceptCache()
    open_kinds = cache.upsert_scheme(slug="open-kinds", role="kind", governance_mode="open")
    open_topics = cache.upsert_scheme(slug="open-topics", role="topic", governance_mode="open")
    governed = cache.upsert_scheme(slug="gov-topics", role="topic", governance_mode="governed")
    locked = cache.upsert_scheme(slug="locked-kinds", role="kind", governance_mode="locked")

    # Pack/admin authoring works across ALL 3 modes and permits behavior.
    root_kind = cache.create_governed_concept(
        scheme_id=open_kinds.id, slug="claim", pref_label="Claim",
        origin="core", behavior={"ep_prior": 0.6},
    )
    assert root_kind.status == "live"
    assert root_kind.id == deterministic_concept_id("open-kinds", "claim")

    locked_core = cache.create_governed_concept(
        scheme_id=locked.id, slug="event-root", pref_label="Event Root",
        origin="pack", pack_id="pack_core", behavior={"ep_weight": 1.0},
    )
    assert locked_core.status == "live"

    # Brand-new behavior on runtime origin is refused in ALL 3 modes.
    for scheme in (open_kinds, open_topics, governed, locked):
        with pytest.raises(GovernanceError, match="pack/admin-only"):
            cache.create_governed_concept(
                scheme_id=scheme.id, slug="rt-with-beh", pref_label="RT Beh",
                origin="runtime", behavior={"custom": True},
                broader_ids=(root_kind.id,) if scheme is open_kinds else (),
            )

    # open + kind: runtime sub-kind requires existing BROADER parent, creates as live, inherits behavior.
    with pytest.raises(GovernanceError, match="requires an existing BROADER parent"):
        cache.create_governed_concept(
            scheme_id=open_kinds.id, slug="root-orphan", pref_label="Orphan Kind", origin="runtime"
        )
    sub_kind = cache.create_governed_concept(
        scheme_id=open_kinds.id, slug="metric-claim", pref_label="Metric Claim",
        origin="runtime", broader_ids=(root_kind.id,),
    )
    assert sub_kind.status == "live"
    assert sub_kind.id.startswith("cpt_")
    assert cache.effective_behavior(sub_kind.id) == {"ep_prior": 0.6}

    # open + topic: runtime topic created as live without parent requirement.
    open_topic = cache.create_governed_concept(
        scheme_id=open_topics.id, slug="pricing", pref_label="Pricing", origin="runtime"
    )
    assert open_topic.status == "live"

    # governed: runtime proposals start as draft; explicit live refused.
    proposal = cache.create_governed_concept(
        scheme_id=governed.id, slug="quantum", pref_label="Quantum", origin="runtime"
    )
    assert proposal.status == "draft"
    with pytest.raises(GovernanceError, match="governed"):
        cache.create_governed_concept(
            scheme_id=governed.id, slug="quantum2", pref_label="Quantum 2",
            origin="runtime", requested_status="live",
        )

    # locked: runtime creation and updates refused.
    with pytest.raises(GovernanceError, match="locked"):
        cache.create_governed_concept(
            scheme_id=locked.id, slug="locked-rt", pref_label="Locked RT",
            origin="runtime", broader_ids=(locked_core.id,),
        )
    with pytest.raises(GovernanceError, match="locked"):
        cache.validate_runtime_update(locked_core.id, origin="runtime")


# ── 9. EP-inertness boundary ─────────────────────────────────────────────────

def test_ep_never_traverses_skos_edges() -> None:
    # A legacy operator whose `op_type` is outside the closed mechanism set keeps
    # IMPL's potential (`mechanism_rel_type`'s documented fallback, and
    # `_MECHANISM_POTENTIALS.get(op_type, phi_impl)`), so the SKOS guard must not
    # turn that read path into a raise (#16015 review P1).
    assert _validate_ep_rel(mechanism_rel_type("hasPart")) == "hasPart"
    assert _validate_ep_rel("_legacy_2") == "_legacy_2"
    # The third mechanism is STORED as IMPL (`MECHANISM_REL_TYPES`), so it passes too.
    assert mechanism_rel_type("coherence") in EP_TRAVERSAL_RELS
    assert _validate_ep_rel(mechanism_rel_type("coherence")) == "IMPL"
    # An admitted `is_operator=true` operator with missing `op_type` (None) defaults
    # to IMPL rather than interpolating `None` or aborting the EP run.
    assert mechanism_rel_type(None) == "IMPL"
    assert _validate_ep_rel(mechanism_rel_type(None)) == "IMPL"
    for rel in SKOS_INERT_RELS:
        with pytest.raises(ValueError, match="SKOS-inert"):
            _validate_ep_rel(rel)
    # Item 7 (#16039): invalid/injectable rel_type strings fail cleanly with ValueError.
    for bad_rel in ("", "1BAD", "IMPL]->(x) DELETE x//", "IMPL\n", "a-b", "a b", None):
        with pytest.raises(ValueError, match="invalid relation type"):
            _validate_ep_rel(bad_rel)  # type: ignore[arg-type]

    proj = _embedded_proj("ep_inert.db")
    cs_id = deterministic_scheme_id("topics")
    c1 = deterministic_concept_id("topics", "alpha")
    c2 = deterministic_concept_id("topics", "beta")
    events = [
        {"type": "ConceptSchemeUpserted", "id": cs_id, "slug": "topics", "role": "topic"},
        {"type": "ConceptCreated", "id": c1, "scheme_id": cs_id, "scheme_role": "topic",
         "slug": "alpha", "pref_label": "Alpha", "origin": "core"},
        {"type": "ConceptCreated", "id": c2, "scheme_id": cs_id, "scheme_role": "topic",
         "slug": "beta", "pref_label": "Beta", "origin": "core"},
        {"type": "ConceptLinked", "src_id": c1, "rel_type": "BROADER", "tgt_id": c2},
    ]
    for ev in events:
        proj.apply(ev)

    # Create two epistemic Points (p1 -> IMPL op -> p2), plus a disconnected Point p3
    # linked to Concepts via BROADER/RELATED/EXACT_MATCH to verify EP ignores SKOS edges.
    _raw_write(
        proj,
        "CREATE (:Point {id:'p1', content:'p1', status:'live', ep_alpha:5.0, ep_beta:1.0}), "
        "       (:Point {id:'p2', content:'p2', status:'live', ep_alpha:1.0, ep_beta:1.0}), "
        "       (:Point {id:'p3', content:'p3', status:'live', ep_alpha:1.0, ep_beta:1.0, "
        "                baseline_set:true, baseline_alpha:1.0, baseline_beta:1.0})",
    )
    _raw_write(
        proj,
        "MATCH (p1:Point {id:'p1'}), (p2:Point {id:'p2'}), "
        "      (p3:Point {id:'p3'}), (c1:Concept {id:$c1}), (c2:Concept {id:$c2}) "
        "CREATE (p1)-[:IMPL {weight:0.8, msg_alpha:0.0, msg_beta:0.0, "
        "       back_msg_alpha:0.0, back_msg_beta:0.0}]->(p2) "
        "CREATE (p1)-[:RELATED]->(c1) "
        "CREATE (c1)-[:BROADER]->(p3) "
        "CREATE (c2)-[:EXACT_MATCH]->(p3)",
        {"c1": c1, "c2": c2},
    )

    engine = TortoiseEP(proj)
    affected = engine._affected_claims(["p1"])
    assert affected == {"p1", "p2"}
    assert c1 not in affected and c2 not in affected and "p3" not in affected

    engine.run(["p1"])
    p3_row = proj.g.ro_query("MATCH (p:Point {id:'p3'}) RETURN p.ep_alpha, p.ep_beta").result_set
    assert p3_row == [[1.0, 1.0]]

    # An admitted `is_operator: true` operator with missing `op_type` (None) must
    # still propagate to completion without aborting on `_validate_ep_rel(None)`.
    _raw_write(
        proj,
        "CREATE (:Point {id:'op_notype', content:'op', status:'live', is_operator:true, weight:0.8}), "
        "       (:Point {id:'p4', content:'p4', status:'live', ep_alpha:1.0, ep_beta:1.0})",
    )
    _raw_write(
        proj,
        "MATCH (op:Point {id:'op_notype'}), (p1:Point {id:'p1'}), (p4:Point {id:'p4'}) "
        "CREATE (op)-[:IMPL {role:'src', msg_alpha:0.0, msg_beta:0.0}]->(p1) "
        "CREATE (op)-[:IMPL {role:'tgt', msg_alpha:0.0, msg_beta:0.0}]->(p4)",
    )
    engine.run(["p1"])
    p4_row = proj.g.ro_query("MATCH (p:Point {id:'p4'}) RETURN p.ep_alpha, p.ep_beta").result_set
    assert p4_row and p4_row[0][0] > 1.0


# ── 10. Cross-worker skos_revision cache coherence (#16039 Item 4) ──────────

def test_active_concept_cache_refreshes_across_workers_on_skos_revision(
    tmp_path: Path,
) -> None:
    """Two workers on one graph see each other's taxonomy writes via skos_revision."""
    from tortoise.ids import deterministic_concept_id, deterministic_scheme_id
    from tortoise.projection import FalkorProjection

    db_path = str(tmp_path / "shared_active_cache.db")
    scheme_id = deterministic_scheme_id("shared-workers")
    concept_id = deterministic_concept_id("shared-workers", "alpha")
    worker_a = FalkorProjection(db_path, graph_name="test")
    worker_b = FalkorProjection(db_path, graph_name="test")
    try:
        worker_a.apply({
            "type": "ConceptSchemeUpserted",
            "id": scheme_id,
            "slug": "shared-workers",
            "role": "topic",
            "governance_mode": "open",
            "title": "Shared Workers",
        })
        worker_a.apply({
            "type": "ConceptCreated",
            "id": concept_id,
            "scheme_id": scheme_id,
            "scheme_role": "topic",
            "scheme_slug": "shared-workers",
            "slug": "alpha",
            "pref_label": "Alpha",
            "origin": "runtime",
            "status": "live",
        })

        first = worker_a._active_concept_cache()
        assert first.get_scheme(scheme_id).governance_mode == "open"
        assert first.get_concept(concept_id).pref_label == "Alpha"
        token_before = ConceptCache.graph_revision(worker_a.g)

        # Worker B (separate FalkorProjection on the same graph) mutates the
        # scheme governance mode and renames the concept, bumping skos_revision.
        worker_b.apply({
            "type": "ConceptSchemeUpserted",
            "id": scheme_id,
            "slug": "shared-workers",
            "role": "topic",
            "governance_mode": "governed",
            "title": "Shared Workers",
        })
        worker_b.apply({
            "type": "ConceptUpdated",
            "id": concept_id,
            "pref_label": "Alpha Renamed",
        })
        assert ConceptCache.graph_revision(worker_a.g) != token_before

        # Worker A must see the update without refresh=True or a process restart.
        second = worker_a._active_concept_cache()
        assert second is not first
        assert second.get_scheme(scheme_id).governance_mode == "governed"
        assert second.get_concept(concept_id).pref_label == "Alpha Renamed"
    finally:
        worker_a.close()
        worker_b.close()


def test_source_kind_graph_cache_refreshes_across_workers_on_skos_revision(
    tmp_path: Path,
) -> None:
    """Source-kind negative misses invalidate when another worker bumps skos_revision."""
    from tortoise.ids import deterministic_concept_id, deterministic_scheme_id
    from tortoise.projection import FalkorProjection
    from tortoise.projection.edges import _resolve_source_kind_concept_id

    db_path = str(tmp_path / "shared_source_cache.db")
    scheme_id = deterministic_scheme_id("core:sourceTypes")
    concept_id = deterministic_concept_id("core:sourceTypes", "custom:unknown_src")
    worker_a = FalkorProjection(db_path, graph_name="test")
    worker_b = FalkorProjection(db_path, graph_name="test")
    try:
        worker_a.apply({
            "type": "ConceptSchemeUpserted",
            "id": scheme_id,
            "slug": "core:sourceTypes",
            "role": "kind",
            "governance_mode": "open",
            "title": "Source Types",
        })
        # Warm Worker A's per-graph cache and memoize a negative miss.
        assert _resolve_source_kind_concept_id(worker_a.g, "custom_unknown_src") is None
        assert _resolve_source_kind_concept_id(worker_a.g, "custom_unknown_src") is None
        token_before = ConceptCache.graph_revision(worker_a.g)

        # Worker B adds the missing source kind -> skos_revision token advances.
        worker_b.apply({
            "type": "ConceptCreated",
            "id": concept_id,
            "scheme_id": scheme_id,
            "scheme_role": "kind",
            "scheme_slug": "core:sourceTypes",
            "slug": "custom_unknown_src",
            "pref_label": "Custom Unknown Src",
            "origin": "runtime",
            "status": "live",
        })
        assert ConceptCache.graph_revision(worker_a.g) != token_before

        # Worker A's cached miss must be discarded and the new concept resolve.
        assert _resolve_source_kind_concept_id(worker_a.g, "custom_unknown_src") == concept_id
    finally:
        worker_a.close()
        worker_b.close()


def test_dream_topic_consolidation_does_not_poison_shared_snapshot_on_fold_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#16039 Item 4: dream merges must stage on a copy so a failed fold leaves `_topic_snapshot` intact."""
    from contextlib import closing

    from tortoise.dream import Dreamer
    from tortoise.sdk import TortoiseSDK

    db_path = str(tmp_path / "dream_snapshot_isolation.db")
    with closing(TortoiseSDK(db_path, event_log_path=str(tmp_path / "events.jsonl"), _skip_embed_warmup=True)) as sdk:
        proj = sdk._get_proj()
        # Seed two distinct runtime Topic Concepts via the sanctioned SDK write door.
        sdk._create_point("statement", "alpha billing alert", tags=["alpha-billing"])
        sdk._create_point("statement", "beta invoice alert", tags=["beta-invoicing"])

        # Warm the shared projection snapshot before dream runs.
        warmed = ConceptCache.snapshot_for_projection(proj)
        topic_ids = sorted(
            rec.id for rec in warmed._concepts.values()
            if rec.scheme_role == "topic" and rec.origin == "runtime" and rec.status == "live"
        )
        assert len(topic_ids) == 2

        # Present identical embeddings to dream + force _fold_concept_superseded to fail mid-merge.
        sdk._concept_vectors = {cid: [1.0, 0.0] for cid in topic_ids}

        def _boom(*_a, **_kw):
            raise RuntimeError("simulated FalkorDB write fault")

        monkeypatch.setattr(proj, "_fold_concept_superseded", _boom)
        engine = Dreamer(sdk)
        with pytest.raises(RuntimeError, match="simulated FalkorDB write fault"):
            engine.consolidate_topics()

        # Shared snapshot must remain unpoisoned under the unchanged skos_revision token.
        after = ConceptCache.snapshot_for_projection(proj)
        for cid in topic_ids:
            assert after.get_concept(cid).status == "live"
            assert after.get_concept(cid).superseded_by is None


# ── 11. Pre-SKOS public.point.tags Postgres backfill & rebuild_from_record (#16497) ─

def test_16497_record_skos_topics_backfill_and_rebuild_from_record(tmp_path: Path) -> None:
    """#16497: Postgres backfill of pre-SKOS point.tags into core:topics & rebuild_from_record."""
    import shutil
    import subprocess

    from tortoise.ids import deterministic_tag_id

    mig_name = "20261216140000_record_skos_topics_backfill.sql"
    assert mig_name in rp.RECORD_MIGRATIONS

    expected_ai = deterministic_tag_id("  AI\u00a0Safety\t")
    expected_ops = deterministic_tag_id("\u2003Data\u202fOps\u205f")
    expected_clean = deterministic_tag_id("Clean Tag")
    existing_ulid = "cpt_18f0a1b2c3-ulidruntime1"
    existing_det = deterministic_tag_id("Existing-Topic")
    sup_live = "cpt_sup_live"
    sup_old = "cpt_sup_old"

    pglite_mod = REPO_ROOT / "supabase" / "tests" / "pglite" / "node_modules" / "@electric-sql" / "pglite"
    node_bin = shutil.which("node")

    if node_bin and pglite_mod.exists():
        # Execute the real record migration chain + backfill (twice, proving idempotency)
        # in PGlite and feed the exact resulting rows into FalkorProjection.rebuild_from_record.
        script = r"""
import { PGlite } from '@electric-sql/pglite';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';

const [migDir, filesJson] = process.argv.slice(1);
const files = JSON.parse(filesJson);
const db = new PGlite();
await db.exec(`
  CREATE ROLE anon NOLOGIN;
  CREATE ROLE authenticated NOLOGIN;
  CREATE ROLE service_role NOLOGIN BYPASSRLS;
  GRANT USAGE ON SCHEMA public TO anon, authenticated, service_role;
  CREATE TABLE public.organizations (id text PRIMARY KEY, name text NOT NULL, graph_name text);
  CREATE TABLE public.graphs (
    id text PRIMARY KEY, org_id text NOT NULL REFERENCES public.organizations(id),
    name text NOT NULL, namespace text, UNIQUE (org_id, id)
  );
`);
const backfillName = '20261216140000_record_skos_topics_backfill.sql';
for (const name of files) {
  if (name === backfillName) break;
  const sql = readFileSync(join(migDir, name), 'utf8');
  const uncommented = sql.replace(/--[^\n]*/g, '');
  if (/\bCREATE\s+EXTENSION\b[^;]*\bvector\b/i.test(uncommented)) continue;
  if (/\bvector\(\d+\)/i.test(uncommented) && !/\bIF\s+EXISTS\s*\(\s*SELECT\s+1\s+FROM\s+pg_extension\b/i.test(uncommented)) continue;
  await db.exec(sql);
}
await db.exec(`
  INSERT INTO public.organizations (id, name, graph_name) VALUES ('o1', 'o1', 'org_o1');
  INSERT INTO public.graphs (id, org_id, name, namespace) VALUES ('g1', 'o1', 'g1', 'org_o1_g1');
  INSERT INTO public.concept_scheme (org_id, graph_id, id, slug, role, governance_mode, title)
    VALUES ('o1', 'g1', 'cs_core:topics', 'core:topics', 'topic', 'open', 'Topics');
  INSERT INTO public.node_identity (org_id, graph_id, node_label, node_key) VALUES
    ('o1', 'g1', 'Concept', 'cpt_18f0a1b2c3-ulidruntime1'),
    ('o1', 'g1', 'Concept', 'cpt_sup_live'),
    ('o1', 'g1', 'Concept', 'cpt_sup_old'),
    ('o1', 'g1', 'Point', 'pt-ws'),
    ('o1', 'g1', 'Point', 'pt-dirty'),
    ('o1', 'g1', 'Point', 'pt-nonarray'),
    ('o1', 'g1', 'Point', 'pt-reuse');
  INSERT INTO public.concept (org_id, graph_id, node_key, id, scheme_id, slug, pref_label, status, origin, superseded_by) VALUES
    ('o1', 'g1', 'cpt_18f0a1b2c3-ulidruntime1', 'cpt_18f0a1b2c3-ulidruntime1', 'cs_core:topics', 'existing-topic', 'Existing Topic', 'live', 'runtime', NULL),
    ('o1', 'g1', 'cpt_sup_live', 'cpt_sup_live', 'cs_core:topics', 'machine learning', 'Machine Learning', 'live', 'runtime', NULL),
    ('o1', 'g1', 'cpt_sup_old', 'cpt_sup_old', 'cs_core:topics', 'legacy-ml', 'Legacy ML', 'superseded', 'runtime', 'cpt_sup_live');
  INSERT INTO public.point (org_id, graph_id, node_key, id, content, point_kind, status, is_operator, cache_tier, tags) VALUES
    ('o1', 'g1', 'pt-ws', 'pt-ws', 'Whitespace point', 'statement', 'live', false, 'graph',
     jsonb_build_array(E'  AI\u00a0Safety\t', E'\u3000ai   safety\n', E'\u2003Data\u202fOps\u205f')),
    ('o1', 'g1', 'pt-dirty', 'pt-dirty', 'Dirty tags point', 'statement', 'live', false, 'graph',
     jsonb_build_array('', E' \t\u3000\u00a0', 42, true, NULL, '{"x":1}'::jsonb, 'Clean Tag')),
    ('o1', 'g1', 'pt-nonarray', 'pt-nonarray', 'Non-array tags', 'statement', 'live', false, 'graph',
     '{"not":"an-array"}'::jsonb),
    ('o1', 'g1', 'pt-reuse', 'pt-reuse', 'Reuse point', 'statement', 'live', false, 'graph',
     '["Existing-Topic", "LEGACY-ML"]'::jsonb);
`);
const backfillSql = readFileSync(join(migDir, backfillName), 'utf8');
const runBackfill = async () => {
  await db.exec('BEGIN');
  await db.exec(backfillSql);
  await db.exec('COMMIT');
};
await runBackfill();
const snap = async () => ({
  schemes: (await db.query(`SELECT id, slug, role, governance_mode, title, description FROM public.concept_scheme ORDER BY id`)).rows,
  identities: (await db.query(`SELECT node_key FROM public.node_identity WHERE node_label = 'Concept' ORDER BY node_key`)).rows.map((r) => r.node_key),
  concepts: (await db.query(`SELECT id, scheme_id, slug, pref_label, alt_labels, definition, status, origin, pack_id, behavior, superseded_by, props FROM public.concept ORDER BY node_key`)).rows,
  points: (await db.query(`SELECT id, content, point_kind, status, is_operator, tags, props FROM public.point ORDER BY node_key`)).rows,
  relations: (await db.query(`SELECT rel_type, src_label, src_key, tgt_label, tgt_key, idx, props FROM public.relation WHERE rel_type = 'TAGGED' ORDER BY src_key, tgt_key`)).rows,
});
const first = await snap();
await runBackfill();
const second = await snap();
console.log(JSON.stringify({ first, second }));
await db.close();
"""
        proc = subprocess.run(
            [
                node_bin,
                "--input-type=module",
                "-e",
                script,
                str(REPO_ROOT / "supabase" / "migrations"),
                json.dumps(sorted(rp.RECORD_MIGRATIONS)),
            ],
            cwd=str(REPO_ROOT / "supabase" / "tests" / "pglite"),
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"PGlite backfill script failed:\n{proc.stderr}"
        payload = json.loads(proc.stdout)
        first, second = payload["first"], payload["second"]
        assert first == second, "re-running backfill migration must be 100% idempotent"

        # Zero orphan node_identity rows (deterministic ID for existing ULID slug was never inserted).
        concept_ids = {c["id"] for c in first["concepts"]}
        assert set(first["identities"]) == concept_ids
        assert existing_det not in concept_ids
        assert {expected_ai, expected_ops, expected_clean, existing_ulid, sup_live, sup_old} == concept_ids

        tagged_pairs = [(r["src_key"], r["tgt_key"]) for r in first["relations"]]
        assert tagged_pairs == sorted([
            ("pt-dirty", expected_clean),
            ("pt-reuse", existing_ulid),
            ("pt-reuse", sup_live),
            ("pt-ws", expected_ai),
            ("pt-ws", expected_ops),
        ])

        view = cp.RecordView(
            nodes=tuple(
                cp.node_from_row(
                    "Point",
                    {"node_key": p["id"], "node_label": "Point", **p},
                )
                for p in first["points"]
            ),
            relations=(),
            skos_schemes=tuple(first["schemes"]),
            skos_concepts=tuple(first["concepts"]),
            skos_relations=tuple(first["relations"]),
        )
    else:
        # DB-free shard fallback: construct the exact post-backfill RecordView
        # and verify rebuild_from_record materializes every (:Point)-[:TAGGED]->(:Concept) edge.
        view = cp.RecordView(
            nodes=(
                cp.node_from_row("Point", {
                    "node_key": "pt-ws", "node_label": "Point", "id": "pt-ws",
                    "content": "Whitespace point", "point_kind": "statement",
                    "status": "live", "is_operator": False,
                    "tags": ["  AI\u00a0Safety\t", "\u3000ai   safety\n", "\u2003Data\u202fOps\u205f"],
                    "props": {},
                }),
                cp.node_from_row("Point", {
                    "node_key": "pt-dirty", "node_label": "Point", "id": "pt-dirty",
                    "content": "Dirty tags point", "point_kind": "statement",
                    "status": "live", "is_operator": False,
                    "tags": ["", " \t\u3000\u00a0", "Clean Tag"],
                    "props": {},
                }),
                cp.node_from_row("Point", {
                    "node_key": "pt-nonarray", "node_label": "Point", "id": "pt-nonarray",
                    "content": "Non-array tags", "point_kind": "statement",
                    "status": "live", "is_operator": False,
                    "props": {},
                }),
                cp.node_from_row("Point", {
                    "node_key": "pt-reuse", "node_label": "Point", "id": "pt-reuse",
                    "content": "Reuse point", "point_kind": "statement",
                    "status": "live", "is_operator": False,
                    "tags": ["Existing-Topic", "LEGACY-ML"],
                    "props": {},
                }),
            ),
            relations=(),
            skos_schemes=({
                "id": "cs_core:topics", "slug": "core:topics", "role": "topic",
                "governance_mode": "open", "title": "Topics",
                "description": "Default open Topic ConceptScheme for Point and entity tags",
            },),
            skos_concepts=(
                {"id": expected_ai, "scheme_id": "cs_core:topics", "slug": "ai safety",
                 "pref_label": "AI Safety", "alt_labels": [], "status": "live", "origin": "runtime", "props": {}},
                {"id": expected_ops, "scheme_id": "cs_core:topics", "slug": "data ops",
                 "pref_label": "Data Ops", "alt_labels": [], "status": "live", "origin": "runtime", "props": {}},
                {"id": expected_clean, "scheme_id": "cs_core:topics", "slug": "clean tag",
                 "pref_label": "Clean Tag", "alt_labels": [], "status": "live", "origin": "runtime", "props": {}},
                {"id": existing_ulid, "scheme_id": "cs_core:topics", "slug": "existing-topic",
                 "pref_label": "Existing Topic", "alt_labels": [], "status": "live", "origin": "runtime", "props": {}},
                {"id": sup_live, "scheme_id": "cs_core:topics", "slug": "machine learning",
                 "pref_label": "Machine Learning", "alt_labels": [], "status": "live", "origin": "runtime", "props": {}},
                {"id": sup_old, "scheme_id": "cs_core:topics", "slug": "legacy-ml",
                 "pref_label": "Legacy ML", "alt_labels": [], "status": "superseded",
                 "superseded_by": sup_live, "origin": "runtime", "props": {}},
            ),
            skos_relations=(
                {"rel_type": "TAGGED", "src_label": "Point", "src_key": "pt-dirty",
                 "tgt_label": "Concept", "tgt_key": expected_clean, "idx": 0, "props": {}},
                {"rel_type": "TAGGED", "src_label": "Point", "src_key": "pt-reuse",
                 "tgt_label": "Concept", "tgt_key": existing_ulid, "idx": 0, "props": {}},
                {"rel_type": "TAGGED", "src_label": "Point", "src_key": "pt-reuse",
                 "tgt_label": "Concept", "tgt_key": sup_live, "idx": 0, "props": {}},
                {"rel_type": "TAGGED", "src_label": "Point", "src_key": "pt-ws",
                 "tgt_label": "Concept", "tgt_key": expected_ai, "idx": 0, "props": {}},
                {"rel_type": "TAGGED", "src_label": "Point", "src_key": "pt-ws",
                 "tgt_label": "Concept", "tgt_key": expected_ops, "idx": 0, "props": {}},
            ),
        )

    proj = FalkorProjection(str(tmp_path / "rebuild_16497.db"), graph_name="test")
    try:
        proj.rebuild_from_record(view, confirm_destructive=True)
        projected = proj.g.ro_query(
            "MATCH (p:Point)-[:TAGGED]->(c:Concept) "
            "RETURN p.id, c.id, c.slug ORDER BY p.id, c.id"
        ).result_set
        assert projected == sorted([
            ["pt-dirty", expected_clean, "clean tag"],
            ["pt-reuse", existing_ulid, "existing-topic"],
            ["pt-reuse", sup_live, "machine learning"],
            ["pt-ws", expected_ai, "ai safety"],
            ["pt-ws", expected_ops, "data ops"],
        ])
    finally:
        proj.close()
