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

MIGRATION_PATH = (
    REPO_ROOT
    / "supabase"
    / "migrations"
    / "20261212000010_record_skos_concept_foundation.sql"
)


def _embedded_proj(name: str) -> FalkorProjection:
    return FalkorProjection(
        os.path.join(tempfile.mkdtemp(prefix="tortoise_15781_"), name),
        graph_name="test",
    )


def _raw_write(proj: FalkorProjection, cypher: str, params: dict | None = None) -> None:
    with _replay_write_scope():
        methodcaller("query", cypher, params=params or {})(proj.g)


# ── 1. Migration structure & PGlite-safe DDL contract ────────────────────────

def test_migration_schema_node_identity_indexes_rls_and_trigger() -> None:
    sql = MIGRATION_PATH.read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS public.concept_scheme" in sql
    assert "CREATE TABLE IF NOT EXISTS public.concept" in sql
    assert "CHECK (role IN ('kind', 'topic'))" in sql
    assert "CHECK (governance_mode IN ('open', 'governed', 'locked'))" in sql
    assert "CHECK (status IN ('live', 'draft', 'superseded'))" in sql
    assert "CHECK (origin IN ('core', 'pack', 'runtime'))" in sql

    # Every canonical prior label + 'Concept' -> 'id' preserved on node_identity.
    for lbl in ("Point", "Event", "Subject", "Object", "Source", "Session", "Concept"):
        assert re.search(rf"WHEN\s+'{lbl}'\s+THEN\s+'id'", sql), lbl
        assert f"'{lbl}'" in sql

    # Avoid `chk_concept_node_key_is_contract_key` so existing NODE_TABLES contract pins stay exact.
    assert "chk_concept_key_matches_id" in sql

    # GIN + B-tree + guarded pgvector HNSW (must not emit bare CREATE EXTENSION vector).
    assert "CREATE EXTENSION" not in rp._strip_sql_comments(sql)
    assert "idx_concept_alt_labels_gin" in sql
    assert "USING gin (alt_labels)" in sql
    assert "idx_concept_pref_label" in sql
    assert "lower(pref_label)" in sql
    assert "idx_concept_embedding_vec_hnsw" in sql
    assert "public.vector_cosine_ops" in sql

    # Cycle prevention trigger + RLS + grants.
    assert "public.prevent_broader_cycle()" in sql
    assert "trg_relation_prevent_broader_cycle" in sql
    assert "concept_scheme_app_tenant" in sql
    assert "concept_app_tenant" in sql
    assert "tortoise_record_app" in sql


# ── 2. Deterministic & runtime Concept IDs ───────────────────────────────────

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

def test_record_projection_emits_skos_plan_and_read_record_view_isolates_concepts(
    monkeypatch,
) -> None:
    events, _ids = _sample_skos_journal()
    plan = rp.replay_plan(events, org_id="org-1", graph_id="graph-1", position=False)
    sqls = [stmt.sql for stmt in plan]
    assert any("INSERT INTO public.concept_scheme" in s for s in sqls)
    assert any("INSERT INTO public.node_identity" in s and "'Concept'" in s for s in sqls)
    assert any("INSERT INTO public.concept " in s for s in sqls)
    assert any("UPDATE public.concept SET pref_label" in s for s in sqls)
    assert any("UPDATE public.concept SET status = 'superseded'" in s for s in sqls)
    assert any("INSERT INTO public.relation" in s and "'Concept'" in s for s in sqls)

    seen_sql: list[str] = []

    def _fake_rows(cur, sql, params):
        seen_sql.append(sql)
        if "FROM public.relation" in sql:
            return []
        return []

    monkeypatch.setattr(cp, "_rows", _fake_rows)
    monkeypatch.setattr(cp._rp, "scope_connection", lambda conn, org: conn)
    cp.read_record_view(object(), org_id="org-1", graph_id="graph-1")
    rel_queries = [s for s in seen_sql if "FROM public.relation" in s]
    assert rel_queries
    assert "src_label <> 'Concept'" in rel_queries[0]
    assert "tgt_label <> 'Concept'" in rel_queries[0]

    seen_sql.clear()
    cp.read_skos_view(object(), org_id="org-1", graph_id="graph-1")
    assert any("FROM public.concept_scheme" in s for s in seen_sql)
    assert any("FROM public.concept" in s for s in seen_sql)
    assert any("src_label = 'Concept' AND tgt_label = 'Concept'" in s for s in seen_sql)


# ── 4b. A replayed ConceptCreated keeps what it does not carry ───────────────

def test_a_replay_without_behavior_or_scheme_role_keeps_the_stored_values() -> None:
    """Both stores keep the payload an omitted field does not restate (#16015).

    Core/pack Concept ids are DETERMINISTIC by design (``deterministic_concept_id``:
    "re-seeding … produces the exact same canonical ID"), so a re-seed IS a replay of
    ``ConceptCreated`` over an existing Concept. The graph fold has always coalesced
    (``_upsert_concept``: ``behaviorJson=coalesce(...)``), so the RECORD must too —
    otherwise the System of Record (Q1=B) silences the pack/admin-only ``behavior``
    payload that nothing can re-derive, and the two stores answer the governance
    question differently.
    """
    proj = _embedded_proj("replay_carry.db")
    cid = deterministic_concept_id("kinds", "claim")
    cs_id = deterministic_scheme_id("kinds")
    for ev in (
        {"type": "ConceptSchemeUpserted", "id": cs_id, "slug": "kinds", "role": "kind"},
        {"type": "ConceptCreated", "id": cid, "scheme_id": cs_id, "scheme_role": "kind",
         "slug": "claim", "pref_label": "Claim", "origin": "core",
         "behavior": {"ep_prior": 0.5}},
        # The re-seed: same canonical id, neither field restated.
        {"type": "ConceptCreated", "id": cid, "scheme_id": cs_id,
         "slug": "claim", "pref_label": "Claim", "origin": "core"},
    ):
        proj.apply(ev)
    row = proj.g.ro_query(
        "MATCH (c:Concept {id:$id}) RETURN c.behaviorJson, c.schemeRole", {"id": cid}
    ).result_set
    behavior_json, scheme_role = row[0]
    assert json.loads(behavior_json) == {"ep_prior": 0.5}, behavior_json
    assert scheme_role == "kind", scheme_role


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

def test_broader_dag_cycle_refusal_in_cache_and_falkordb(tmp_path: Path) -> None:
    cache = ConceptCache()
    cs = cache.upsert_scheme(slug="topics", role="topic", governance_mode="open")
    a = cache.upsert_concept(scheme_id=cs.id, slug="a", pref_label="A", origin="core")
    b = cache.upsert_concept(scheme_id=cs.id, slug="b", pref_label="B", origin="core")
    c = cache.upsert_concept(scheme_id=cs.id, slug="c", pref_label="C", origin="core")

    with pytest.raises(BroaderCycleError):
        cache.link_concepts(a.id, "BROADER", a.id)

    cache.link_concepts(a.id, "BROADER", b.id)
    cache.link_concepts(b.id, "BROADER", c.id)
    with pytest.raises(BroaderCycleError):
        cache.link_concepts(c.id, "BROADER", a.id)

    # FalkorDB apply() and rebuild_all() refuse both self-loops and transitive cycles.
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

    proj_rb = _embedded_proj("cycles_rb.db")
    cycle_dir = _write_jsonl_dir(
        tmp_path,
        "cycles_jsonl",
        [
            *base_events,
            {"type": "ConceptLinked", "src_id": c.id, "rel_type": "BROADER", "tgt_id": a.id},
        ],
    )
    with pytest.raises(BroaderCycleError):
        proj_rb.rebuild_all(cycle_dir, confirm_destructive=True)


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
    # The third mechanism is STORED as IMPL (`MECHANISM_REL_TYPES`), so it passes too.
    assert mechanism_rel_type("coherence") in EP_TRAVERSAL_RELS
    assert _validate_ep_rel(mechanism_rel_type("coherence")) == "IMPL"
    for rel in SKOS_INERT_RELS:
        with pytest.raises(ValueError, match="SKOS-inert"):
            _validate_ep_rel(rel)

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
