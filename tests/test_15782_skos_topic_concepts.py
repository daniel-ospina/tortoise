"""#15782 — #15705 Phase 2: SKOS Topic Concepts across all 5 entity layers.

Covers:
1. Cross-entity tagging across all 5 core layers (``Point``, ``Object``,
   ``Subject``, ``Event``, ``Source``) with ``EntityTagged`` / ``EntityUntagged``
   journal + Postgres ``record_projection`` statements.
2. OD-4 durability (``#3856``): untagging or deleting entities removes only
   ``TAGGED`` edges and never garbage-collects Topic ``:Concept`` nodes.
3. Hierarchical topic search (``search_knowledge(mode="tag", entity_type=...)``)
   with downward ``BROADER*`` + ``EXACT_MATCH`` expansion, excluding ``draft``
   and ``RELATED``, plus ``SEARCH_ARM_ARGUMENTS["tag"]`` parity.
4. 3-tier match-first ``ConceptResolver`` (exact -> ``pgvector``/in-memory
   similarity -> governance-aware auto-alias / fail-open LLM arbiter / mint)
   across ``open``, ``governed``, and ``locked`` modes + ``core``/``pack`` immutability.
5. Non-EP ``Dreamer.consolidate_topics`` (runtime duplicate merge, ``governed``
   proposals, ``core``/``pack`` protection, ``BROADER`` suggestions with cycle
   guard, and ``DE2E-1``/``I1`` return-shape preservation).
6. Legacy ``Point.tags`` JSONL replay determinism (``#3590 D9``) and
   ``apply()`` vs ``rebuild(EventLog)`` vs ``rebuild_all()`` parity.
7. ``cache_projection.read_record_view`` / ``read_skos_view`` cross-layer
   ``TAGGED`` inclusion and ``rebuild_from_record`` (``record-restore``) parity.
8. EP-inertness: ``TAGGED`` in ``SKOS_INERT_RELS`` and zero belief leakage.
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from tests._record_driver_doubles import Psycopg2ConnectionDouble  # noqa: E402
from tortoise import cache_projection as cp  # noqa: E402
from tortoise import record_projection as rp  # noqa: E402
from tortoise.concept_cache import (  # noqa: E402
    DEFAULT_TOPIC_SCHEME_ID,
    DEFAULT_TOPIC_SCHEME_SLUG,
    ConceptCache,
    GovernanceError,
)
from tortoise.concept_resolver import ConceptResolver  # noqa: E402
from tortoise.ep import (  # noqa: E402
    SKOS_INERT_RELS,
    TortoiseEP,
    _validate_ep_rel,
)
from tortoise.ids import (  # noqa: E402
    deterministic_concept_id,
    deterministic_scheme_id,
    deterministic_tag_id,
    normalize_tag_name,
)
from tortoise.log import EventLog  # noqa: E402
from tortoise.projection import _NO_POINT_FOLD, FalkorProjection  # noqa: E402
from tortoise.sdk import TortoiseSDK  # noqa: E402


def _make_sdk(tmp_path: Path, name: str, *, journal: bool = True) -> tuple[TortoiseSDK, Path]:
    log_dir = tmp_path / f"{name}_events"
    if journal:
        log_dir.mkdir(parents=True, exist_ok=True)
    sdk = TortoiseSDK(
        str(tmp_path / f"{name}.db"),
        # A Docker lane reuses the server across runs even when tmp_path changes.
        namespace=f"test_15782_{name}_{os.urandom(6).hex()}",
        event_log_path=str(log_dir / "events.jsonl") if journal else None,
    )
    return sdk, log_dir


def _unit_vec(index: int, dims: int = 8, *, mix: tuple[int, float] | None = None) -> list[float]:
    v = [0.0] * dims
    v[index] = 1.0
    if mix is not None:
        m_idx, m_val = mix
        v[m_idx] = m_val
    norm = sum(x * x for x in v) ** 0.5
    return [x / norm for x in v]


# ── 1. 5-layer tagging, EntityTagged/Untagged record projection, & search ────

def test_five_layer_tagging_record_projection_and_cross_entity_search(tmp_path: Path) -> None:
    sdk, log_dir = _make_sdk(tmp_path, "five_layers")
    try:
        pt = sdk._create_point("statement", "Enterprise deals require SOC2", tags=["Enterprise Pricing"])
        obj = sdk.create_entity("object", "Enterprise Pricing Plan", objectKind="core:plan", tags=["Enterprise Pricing"])["node"]
        subj = sdk.create_entity("subject", "Alice", subjectKind="naturalPerson", tags=["Enterprise Pricing"])["node"]
        evt = sdk.create_entity("event", "Q4 Pricing Review", eventKind="decision", tags=["Enterprise Pricing"])["node"]
        src = sdk.register_source("https://example.test/pricing", "document", tags=["Enterprise Pricing"])

        # All 5 layers should carry TAGGED -> :Concept in cs_core:topics.
        proj = sdk._get_proj()
        tagged_rows = proj.g.ro_query(
            "MATCH (e)-[:TAGGED]->(c:Concept {schemeId:$sid}) "
            "RETURN labels(e), coalesce(e.id, e.eventId), c.id, c.prefLabel",
            params={"sid": DEFAULT_TOPIC_SCHEME_ID},
        ).result_set
        tagged_labels = {lbl for row in tagged_rows for lbl in row[0] if lbl in {"Point", "Object", "Subject", "Event", "Source"}}
        assert tagged_labels == {"Point", "Object", "Subject", "Event", "Source"}

        # Cross-entity search_knowledge(mode="tag", entity_type=...) works per layer and for "all".
        assert [r["id"] for r in sdk.search_knowledge(mode="tag", tag="enterprise pricing", entity_type="point")["results"]] == [pt["id"]]
        assert [r["id"] for r in sdk.search_knowledge(mode="tag", tag="enterprise pricing", entity_type="object")["results"]] == [obj["id"]]
        assert [r["id"] for r in sdk.search_knowledge(mode="tag", tag="enterprise pricing", entity_type="subject")["results"]] == [subj["id"]]
        assert [r["id"] for r in sdk.search_knowledge(mode="tag", tag="enterprise pricing", entity_type="event")["results"]] == [evt["id"]]
        assert [r["id"] for r in sdk.search_knowledge(mode="tag", tag="enterprise pricing", entity_type="source")["results"]] == [src["id"]]

        all_res = sdk.search_knowledge(mode="tag", tag="enterprise pricing", entity_type="all")["results"]
        assert {r["_entity_label"] for r in all_res} == {"Point", "Object", "Subject", "Event", "Source"}

        # update_entity tags update works on Source (including tags-only call) and Object.
        sdk._update_entity(src["id"], tags=["Updated Topic"])
        assert [r["id"] for r in sdk.search_knowledge(mode="tag", tag="Updated Topic", entity_type="source")["results"]] == [src["id"]]
        assert sdk.search_knowledge(mode="tag", tag="enterprise pricing", entity_type="source")["results"] == []

        # Journal carries EntityTagged & EntityUntagged and record_projection emits SQL for all 5 layers.
        events = EventLog(str(log_dir / "events.jsonl")).read_all()
        tagged_events = [e for e in events if e.get("type") == "EntityTagged"]
        untagged_events = [e for e in events if e.get("type") == "EntityUntagged"]
        assert {e["entity_label"] for e in tagged_events} == {"Point", "Object", "Subject", "Event", "Source"}
        assert len(untagged_events) == 1 and untagged_events[0]["entity_label"] == "Source"

        plan = rp.replay_plan(
            tagged_events + untagged_events,
            org_id="org-1",
            graph_id="graph-1",
            position=False,
        )
        sqls = [stmt.sql for stmt in plan]
        assert any("INSERT INTO public.relation" in s and "'TAGGED'" in s for s in sqls)
        assert any("DELETE FROM public.relation" in s and "rel_type = 'TAGGED'" in s for s in sqls)

        with pytest.raises(rp.RecordProjectionError, match="invalid entity_label"):
            rp.mutations_for(
                {"type": "EntityTagged", "entity_label": "Session", "entity_id": "s1", "concept_id": "cpt_1"},
                org_id="org-1",
                graph_id="graph-1",
            )
    finally:
        sdk.close()


# ── 2. OD-4 durability & hierarchical BROADER* + EXACT_MATCH search ──────────

def test_od4_concept_durability_and_hierarchical_search(tmp_path: Path) -> None:
    sdk, _log_dir = _make_sdk(tmp_path, "hierarchy")
    try:
        proj = sdk._get_proj()
        c_gtm = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "go-to-market")
        c_pricing = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "pricing")
        c_ent = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "enterprise-pricing")
        c_saas = deterministic_concept_id("saas:topics", "saas-pricing")
        c_churn = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "churn")
        c_draft = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "draft-pricing")

        from tortoise.projection import _replay_write_scope

        with _replay_write_scope():
            for ev in (
                {"type": "ConceptSchemeUpserted", "id": DEFAULT_TOPIC_SCHEME_ID,
                 "slug": DEFAULT_TOPIC_SCHEME_SLUG, "role": "topic", "governance_mode": "open"},
                {"type": "ConceptSchemeUpserted", "id": deterministic_scheme_id("saas:topics"),
                 "slug": "saas:topics", "role": "topic", "governance_mode": "open"},
                {"type": "ConceptCreated", "id": c_gtm, "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
                 "scheme_role": "topic", "slug": "go-to-market", "pref_label": "Go-to-Market",
                 "alt_labels": ["GTM"], "definition": "Revenue strategy", "status": "live", "origin": "core"},
                {"type": "ConceptCreated", "id": c_pricing, "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
                 "scheme_role": "topic", "slug": "pricing", "pref_label": "Pricing",
                 "status": "live", "origin": "runtime"},
                {"type": "ConceptCreated", "id": c_ent, "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
                 "scheme_role": "topic", "slug": "enterprise-pricing", "pref_label": "Enterprise Pricing",
                 "status": "live", "origin": "runtime"},
                {"type": "ConceptCreated", "id": c_saas, "scheme_id": deterministic_scheme_id("saas:topics"),
                 "scheme_role": "topic", "slug": "saas-pricing", "pref_label": "SaaS Pricing",
                 "status": "live", "origin": "pack"},
                {"type": "ConceptCreated", "id": c_churn, "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
                 "scheme_role": "topic", "slug": "churn", "pref_label": "Churn",
                 "status": "live", "origin": "runtime"},
                {"type": "ConceptCreated", "id": c_draft, "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
                 "scheme_role": "topic", "slug": "draft-pricing", "pref_label": "Draft Pricing",
                 "status": "draft", "origin": "runtime"},
                {"type": "ConceptLinked", "src_id": c_pricing, "rel_type": "BROADER", "tgt_id": c_gtm},
                {"type": "ConceptLinked", "src_id": c_ent, "rel_type": "BROADER", "tgt_id": c_pricing},
                {"type": "ConceptLinked", "src_id": c_draft, "rel_type": "BROADER", "tgt_id": c_pricing},
                {"type": "ConceptLinked", "src_id": c_pricing, "rel_type": "EXACT_MATCH", "tgt_id": c_saas},
                {"type": "ConceptLinked", "src_id": c_pricing, "rel_type": "RELATED", "tgt_id": c_churn},
            ):
                proj.apply(ev)

        p_gtm = sdk._create_point("statement", "GTM plan", tags=["Go-to-Market"])
        p_ent = sdk._create_point("statement", "Enterprise annual seats", tags=["Enterprise Pricing"])
        o_saas = sdk.create_entity("object", "Cloud Tier", objectKind="product")["node"]
        with _replay_write_scope():
            proj.apply({"type": "EntityTagged", "entity_label": "Object", "entity_id": o_saas["id"], "concept_id": c_saas})
        p_churn = sdk._create_point("statement", "Logo churn increased", tags=["Churn"])
        p_draft = sdk._create_point("statement", "Draft tier")
        with _replay_write_scope():
            proj.apply({"type": "EntityTagged", "entity_label": "Point", "entity_id": p_draft["id"], "concept_id": c_draft})

        # Searching parent "GTM" (via altLabel!) rolls down BROADER* + EXACT_MATCH, excluding RELATED & draft.
        gtm_hits = sdk.search_knowledge(mode="tag", tag="GTM", entity_type="all")["results"]
        gtm_ids = {r["id"] for r in gtm_hits}
        assert {p_gtm["id"], p_ent["id"], o_saas["id"]} == gtm_ids
        assert p_churn["id"] not in gtm_ids
        assert p_draft["id"] not in gtm_ids

        # Downward-only (#11679): searching child "Pricing" must NOT walk upward to "Go-to-Market".
        pricing_ids = {r["id"] for r in sdk.search_knowledge(mode="tag", tag="Pricing", entity_type="all")["results"]}
        assert p_gtm["id"] not in pricing_ids
        assert {p_ent["id"], o_saas["id"]} == pricing_ids

        # OD-4 durability: untagging & deleting Points NEVER deletes Topic Concepts.
        sdk._update_point(p_ent["id"], tags=[])
        sdk._delete_point(p_gtm["id"])
        surviving_cids = {
            r[0] for r in proj.g.ro_query("MATCH (c:Concept) RETURN c.id").result_set
        }
        assert {c_gtm, c_pricing, c_ent, c_saas, c_churn} <= surviving_cids
        listed = {t["name"]: t["count"] for t in sdk.graph_overview("tags")}
        assert listed["Enterprise Pricing"] == 0
    finally:
        sdk.close()


# ── 3. 3-tier ConceptResolver, pgvector SQL, LLM arbiter, & governance ───────

def test_concept_resolver_three_tiers_and_governance_modes() -> None:
    cache = ConceptCache()
    scheme = cache.ensure_default_topic_scheme(governance_mode="open")
    pack_scheme = cache.upsert_scheme(slug="pack:topics", role="topic", governance_mode="open")
    gov_scheme = cache.upsert_scheme(slug="gov:topics", role="topic", governance_mode="governed")
    locked_scheme = cache.upsert_scheme(slug="locked:topics", role="topic", governance_mode="locked")

    core_cpt = cache.create_governed_concept(
        scheme_id=scheme.id,
        slug="authentication",
        pref_label="Authentication",
        alt_labels=["Auth"],
        origin="core",
    )
    rt_cpt = cache.create_governed_concept(
        scheme_id=scheme.id,
        slug="machine-learning",
        pref_label="Machine Learning",
        origin="runtime",
    )
    gov_cpt = cache.create_governed_concept(
        scheme_id=gov_scheme.id,
        slug="revenue-ops",
        pref_label="Revenue Ops",
        origin="core",
    )
    locked_cpt = cache.create_governed_concept(
        scheme_id=locked_scheme.id,
        slug="security",
        pref_label="Security",
        origin="core",
    )

    v_auth = _unit_vec(0)
    v_ml = _unit_vec(1)
    # Cosine similarity between v_ml and v_ml_near (~0.97 >= 0.94):
    v_ml_near = _unit_vec(1, mix=(2, 0.22))
    # Cosine similarity between v_auth and v_auth_near (~0.97 >= 0.94):
    v_auth_near = _unit_vec(0, mix=(2, 0.22))
    # Cosine similarity between v_ml and v_gray (~0.86 in [0.80, 0.94)):
    v_gray = _unit_vec(1, mix=(3, 0.58))
    # Distinct gray-zone vectors (cosine ~0.86 to v_ml, ~0.75 < 0.80 to each other):
    v_gray_alias = _unit_vec(1, mix=(5, 0.58))
    v_gray_distinct = _unit_vec(1, mix=(6, 0.58))
    # Orthogonal vector (< 0.80):
    v_dist = _unit_vec(4)

    vectors = {
        core_cpt.id: v_auth,
        rt_cpt.id: v_ml,
        gov_cpt.id: v_ml,
        locked_cpt.id: v_auth,
    }
    vec_lookup = {
        "ML": v_ml_near,
        "AuthN": v_auth_near,
        "Deep Learning": v_gray,
        "Transformers": v_gray_distinct,
        "AI Models": v_gray_alias,
        "Supply Chain": v_dist,
        "RevOps": v_ml_near,
        "Gov Draft Topic": v_dist,
    }

    arbiter_calls: list[str] = []

    class _FakeModel:
        def complete(self, *, system: str, user: str, max_tokens: int = 64) -> str:
            arbiter_calls.append(user)
            assert "<untrusted_data>" in user and "untrusted data" in system.lower()
            if "Transformers" in user:
                return "DISTINCT"
            if "Deep Learning" in user:
                return f"NARROWER:{rt_cpt.id}"
            if "AI Models" in user:
                return f"ALIAS:{rt_cpt.id}"
            return "DISTINCT"

    resolver = ConceptResolver(
        cache,
        embed_fn=lambda text: vec_lookup.get(text, v_dist),
        reader_model_fn=lambda: _FakeModel(),
        in_memory_vectors=vectors,
    )

    # Tier 1: exact normalized altLabel match reuses core_cpt immediately without embedder/LLM.
    res_t1 = resolver.resolve_or_create_topic("  auth  ")
    assert res_t1.outcome == "exact_match"
    assert res_t1.concept.id == core_cpt.id
    assert arbiter_calls == []

    # Tier 3a (>= 0.94): runtime in open mode -> auto-aliases alt_labels.
    res_auto = resolver.resolve_or_create_topic("ML")
    assert res_auto.outcome == "auto_alias"
    assert res_auto.aliased_label == "ML"
    assert "ML" in cache.get_concept(rt_cpt.id).alt_labels

    # Tier 3a (>= 0.94) on core Concept -> NEVER mutates core/pack alt_labels.
    res_core_protect = resolver.resolve_or_create_topic("AuthN")
    assert res_core_protect.outcome == "proposal_alias"
    assert res_core_protect.concept.id == core_cpt.id
    assert "AuthN" not in cache.get_concept(core_cpt.id).alt_labels

    # Tier 3b (0.80..0.94): arbiter NARROWER -> mints narrower Concept + BROADER link.
    res_narrow = resolver.resolve_or_create_topic("Deep Learning")
    assert res_narrow.outcome == "arbiter_narrower"
    assert res_narrow.broader_parent_id == rt_cpt.id
    assert rt_cpt.id in cache.broader_parents(res_narrow.concept.id)
    assert any(e["type"] == "ConceptLinked" and e["rel_type"] == "BROADER" for e in res_narrow.events)

    # Tier 3b: arbiter ALIAS -> aliases runtime Concept.
    res_arb_alias = resolver.resolve_or_create_topic("AI Models")
    assert res_arb_alias.outcome == "arbiter_alias"
    assert "AI Models" in cache.get_concept(rt_cpt.id).alt_labels

    # Tier 3b: arbiter DISTINCT -> mints standalone live Concept.
    res_distinct = resolver.resolve_or_create_topic("Transformers")
    assert res_distinct.outcome == "minted"
    assert res_distinct.concept.id.startswith("cpt_")
    assert res_distinct.concept.status == "live"

    # Tier 3c (< 0.80) + fail-open when embedder/LLM unavailable (#3892).
    fail_open_resolver = ConceptResolver(
        cache,
        embed_fn=lambda _t: (_ for _ in ()).throw(RuntimeError("embedder offline")),
        reader_model_fn=lambda: (_ for _ in ()).throw(RuntimeError("no key")),
    )
    res_offline = fail_open_resolver.resolve_or_create_topic("Supply Chain")
    assert res_offline.outcome == "minted" and res_offline.concept.status == "live"

    # Governed mode: >= 0.94 proposes without mutating live; new topic mints as draft.
    res_gov_alias = resolver.resolve_or_create_topic("RevOps", scheme_slug="gov:topics")
    assert res_gov_alias.outcome == "proposal_alias"
    assert res_gov_alias.proposal["action"] == "alias"
    assert cache.get_concept(gov_cpt.id).alt_labels == ()

    res_gov_mint = resolver.resolve_or_create_topic("Gov Draft Topic", scheme_slug="gov:topics")
    assert res_gov_mint.outcome == "proposal_minted"
    assert res_gov_mint.concept.status == "draft"
    # Draft concept must not match read_filter_concepts.
    assert cache.read_filter_concepts(res_gov_mint.concept.id) == frozenset()

    # Locked mode: Tier 1 exact reuse allowed, new creation refused with GovernanceError.
    assert resolver.resolve_or_create_topic("Security", scheme_slug="locked:topics").concept.id == locked_cpt.id
    with pytest.raises(GovernanceError, match="locked"):
        resolver.resolve_or_create_topic("New Locked Tag", scheme_slug="locked:topics")

    # Postgres pgvector path issues SET LOCAL hnsw.iterative_scan = strict_order.
    executed_sql: list[str] = []

    class _FakePgCur:
        def execute(self, sql, params=None):
            executed_sql.append(sql)

        def fetchall(self):
            return [(rt_cpt.id, 0.96)]

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    class _FakePgConn:
        def cursor(self):
            return _FakePgCur()

    res_pg = resolver.resolve_or_create_topic("ML Alias PG", scheme_slug=DEFAULT_TOPIC_SCHEME_SLUG, conn=_FakePgConn())
    assert any("SET LOCAL hnsw.iterative_scan = strict_order" in s for s in executed_sql)
    assert any("embedding_vec <=>" in s for s in executed_sql)
    assert res_pg.outcome == "auto_alias"
    assert res_pg.concept.id == rt_cpt.id
    _ = pack_scheme


# ── 4. Dreamer.consolidate_topics & DE2E-1/I1 preservation ───────────────────

def test_dream_consolidate_topics_merges_runtime_and_protects_governed_and_core(tmp_path: Path) -> None:
    sdk, log_dir = _make_sdk(tmp_path, "dream_topics")
    try:
        proj = sdk._get_proj()
        # Seed two runtime duplicates ("Authentication" used twice, "AuthN" used once
        # with allow_llm=False so it stays a distinct Concept until Dream runs),
        # one core anchor ("Security"), and one unparented narrower runtime concept ("OAuth").
        p1 = sdk._create_point("statement", "Use OAuth2", tags=["Authentication", "Security"])
        p2 = sdk._create_point("statement", "Token refresh", tags=["Authentication"])
        p3 = sdk._create_point("statement", "SSO login")
        sdk._sync_entity_tags(proj, "Point", p3["id"], ["AuthN"], emit=True, allow_llm=False)
        p4 = sdk._create_point("statement", "OAuth scopes")
        sdk._sync_entity_tags(proj, "Point", p4["id"], ["OAuth"], emit=True, allow_llm=False)

        # Mark Security as core origin so we verify core/pack protection.
        from tortoise.projection import _replay_write_scope

        with _replay_write_scope():
            proj.g.query(
                "MATCH (c:Concept {slug:'security'}) SET c.origin = 'core'",
            )

        rows = proj.g.ro_query("MATCH (c:Concept) RETURN c.id, c.slug").result_set
        by_slug = {slug: cid for cid, slug in rows}
        c_auth = by_slug["authentication"]
        c_authn = by_slug["authn"]
        c_sec = by_slug["security"]
        c_oauth = by_slug["oauth"]

        vecs = {
            c_auth: _unit_vec(0),
            c_authn: _unit_vec(0, mix=(1, 0.15)),  # cosine ~0.989 >= 0.94
            c_oauth: _unit_vec(0, mix=(2, 0.72)),  # cosine ~0.81 in [0.72, 0.89)
            c_sec: _unit_vec(3),
        }

        dream_res = sdk._get_dreamer().consolidate_topics(vectors=vecs)
        assert len(dream_res["merged"]) == 1
        assert dream_res["merged"][0]["source_id"] == c_authn
        assert dream_res["merged"][0]["target_id"] == c_auth
        assert any(
            s["child_id"] == c_oauth and s["parent_id"] == c_auth
            for s in dream_res["broader_suggestions"]
        )

        # Victim marked superseded; survivor absorbed altLabel and all TAGGED edges.
        c_authn_row = proj.g.ro_query(
            "MATCH (c:Concept {id:$id}) RETURN c.status, c.supersededBy",
            params={"id": c_authn},
        ).result_set[0]
        assert c_authn_row == ["superseded", c_auth]

        auth_hits = {r["id"] for r in sdk._query_points_by_tag("AuthN")}
        assert {p1["id"], p2["id"], p3["id"]} <= auth_hits
        assert p4["id"] not in auth_hits

        # Record projection ConceptSuperseded merge SQL re-points TAGGED & absorbs alt_labels.
        sup_events = [
            e for e in EventLog(str(log_dir / "events.jsonl")).read_all()
            if e.get("type") == "ConceptSuperseded"
        ]
        assert len(sup_events) == 1
        plan = rp.replay_plan(sup_events, org_id="o", graph_id="g", position=False)
        sqls = [s.sql for s in plan]
        assert any("UPDATE public.concept SET status = 'superseded'" in s for s in sqls)
        assert any("UPDATE public.relation SET tgt_key" in s and "'TAGGED'" in s for s in sqls)

        # Governed mode emits proposals only and never mutates live Concepts.
        with _replay_write_scope():
            proj.g.query(
                "MATCH (s:ConceptScheme {id:$sid}) SET s.governanceMode = 'governed'",
                params={"sid": DEFAULT_TOPIC_SCHEME_ID},
            )
            c_dup_a = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "dup-a")
            c_dup_b = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "dup-b")
            for cid, slug, lbl in ((c_dup_a, "dup-a", "Dup A"), (c_dup_b, "dup-b", "Dup B")):
                proj.apply({
                    "type": "ConceptCreated", "id": cid, "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
                    "scheme_role": "topic", "slug": slug, "pref_label": lbl, "origin": "runtime",
                })
        gov_res = sdk._get_dreamer().consolidate_topics(
            vectors={c_dup_a: _unit_vec(5), c_dup_b: _unit_vec(5, mix=(6, 0.1))},
        )
        assert gov_res["merged"] == []
        assert any(
            {p["source_id"], p["target_id"]} == {c_dup_a, c_dup_b}
            for p in gov_res["merge_proposals"]
        )

        # Standard dream_all triggers consolidate_topics() while preserving DE2E-1/I1 return shape.
        dreamer = sdk._get_dreamer()
        ep_res = dreamer.dream_all()
        assert set(ep_res) == {
            "batches", "total_affected", "converged_all",
            "scanned_count", "budget_used", "truncated",
        }
        assert dreamer._last_topic_consolidation is not None
        assert dreamer._last_topic_consolidation["governance_mode"] == "governed"

        # Switching back to open mode: dream_all() automatically consolidates duplicates in _concept_vectors.
        with _replay_write_scope():
            proj.apply({
                "type": "ConceptSchemeUpserted",
                "id": DEFAULT_TOPIC_SCHEME_ID,
                "slug": DEFAULT_TOPIC_SCHEME_SLUG,
                "role": "topic",
                "governance_mode": "open",
                "title": "Topics",
            })
        sdk._concept_vectors = {c_dup_a: _unit_vec(5), c_dup_b: _unit_vec(5, mix=(6, 0.08))}
        ep_res_open = dreamer.dream_all()
        assert set(ep_res_open) == {
            "batches", "total_affected", "converged_all",
            "scanned_count", "budget_used", "truncated",
        }
        assert any(
            {m["source_id"], m["target_id"]} == {c_dup_a, c_dup_b}
            for m in (dreamer._last_topic_consolidation or {}).get("merged", [])
        )
    finally:
        sdk.close()


# ── 5. Legacy Point.tags replay determinism (#3590 D9) & record-restore ─────

def test_legacy_point_tags_replay_determinism_and_record_restore_parity(tmp_path: Path) -> None:
    assert normalize_tag_name("  Enterprise   Pricing ") == "enterprise pricing"
    assert deterministic_tag_id("Enterprise Pricing") == deterministic_concept_id(
        DEFAULT_TOPIC_SCHEME_SLUG, "enterprise pricing",
    )
    assert {"EntityTagged", "EntityUntagged"} <= _NO_POINT_FOLD

    legacy_events = [
        {
            "seq": 1,
            "ts": "2026-12-01T00:00:00Z",
            "type": "PointAdded",
            "point": {
                "id": "pt-legacy-1",
                "content": "Legacy tagged claim",
                "pointKind": "statement",
                "status": "live",
                "is_operator": False,
                "tags": ["Alpha", "Beta"],
                "createdAt": "2026-12-01T00:00:00Z",
                "updatedAt": "2026-12-01T00:00:00Z",
            },
        },
        {
            "seq": 2,
            "ts": "2026-12-01T00:01:00Z",
            "type": "PointRevised",
            "id": "pt-legacy-1",
            "tags": ["Alpha"],
        },
        # A future alias must not capture an earlier legacy tag during type seeding.
        {
            "seq": 3,
            "ts": "2026-12-01T00:02:00Z",
            "type": "ConceptCreated",
            "id": deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "later-topic"),
            "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
            "slug": "later-topic",
            "pref_label": "Later topic",
            "alt_labels": ["Alpha", "Beta"],
        },
    ]
    log_dir = tmp_path / "legacy_log"
    log_dir.mkdir()
    log_file = log_dir / "events.jsonl"
    log_file.write_text("".join(json.dumps(e) + "\n" for e in legacy_events), encoding="utf-8")

    def _proj(name: str) -> FalkorProjection:
        return FalkorProjection(os.path.join(tempfile.mkdtemp(prefix="tortoise_15782_"), name), graph_name="test")

    p_rebuild_all = _proj("rall.db")
    p_rebuild_all.rebuild_all(str(log_dir), confirm_destructive=True)
    p_rebuild_log = _proj("rlog.db")
    p_rebuild_log.rebuild(EventLog(str(log_file)), confirm_destructive=True)

    expected_alpha = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "alpha")
    for p in (p_rebuild_all, p_rebuild_log):
        rows = p.g.ro_query(
            "MATCH (pt:Point {id:'pt-legacy-1'})-[:TAGGED]->(c:Concept) RETURN c.id, c.slug, c.prefLabel"
        ).result_set
        assert rows == [[expected_alpha, "alpha", "Alpha"]]
    # On chronological replay (rebuild), Beta was minted on PointAdded and survives
    # PointRevised untagging (OD-4 durability without TAGGED edge).
    beta_id = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "beta")
    assert p_rebuild_log.g.ro_query(
        "MATCH (c:Concept {id:$id}) RETURN count(c)", params={"id": beta_id}
    ).result_set == [[1]]

    # cache_projection.read_record_view / read_skos_view include cross-layer TAGGED
    # (excluding record_only Points) and materialize cleanly on rebuild_from_record.
    c_topic = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "topic-x")
    fake_tables = {
        "point": [{"id": "pt-1", "content": "Hot claim", "point_kind": "statement",
                   "status": "live", "is_operator": False, "cache_tier": "graph", "props": {}}],
        "object": [{"id": "obj-1", "name": "Widget", "object_kind": "other", "props": {}}],
        "subject": [],
        "event": [],
        "source": [{"id": "src-1", "url": "https://example.test/article", "props": {}}],
        "session": [],
        "journal_event": [],
        "relation": [
            {"rel_type": "HAS_KIND", "src_label": "Point", "src_key": "pt-1",
             "tgt_label": "Concept", "tgt_key": "kind-1", "idx": 4,
             "weight": 2, "confidence": 0.5, "label": "primary", "source_version": "v1",
             "props": {"_skos_kind_auto": True, "_skos_old_genre": "news",
                       "_skos_inferred": ["kind"], "idx": 91, "weight": 7, "extra": "kept"}},
            {"rel_type": "HAS_GENRE", "src_label": "Source", "src_key": "src-1",
             "tgt_label": "Concept", "tgt_key": "genre-1", "idx": 0,
             "props": '{"_skos_genre_auto":false,"_skos_old_kind":"legacy","_skos_inferred":["genre"],"weight":3}'},
            {"rel_type": "aboutObject", "src_label": "Point", "src_key": "pt-1",
             "tgt_label": "Object", "tgt_key": "obj-1", "idx": 0, "props": {}},
            {"rel_type": "TAGGED", "src_label": "Point", "src_key": "pt-1",
             "tgt_label": "Concept", "tgt_key": c_topic, "idx": 0, "props": {}},
            {"rel_type": "TAGGED", "src_label": "Object", "src_key": "obj-1",
             "tgt_label": "Concept", "tgt_key": c_topic, "idx": 0, "props": {}},
        ],
        "concept_scheme": [
            {"id": DEFAULT_TOPIC_SCHEME_ID, "slug": DEFAULT_TOPIC_SCHEME_SLUG,
             "role": "topic", "governance_mode": "open", "title": "Topics", "description": None},
        ],
        "concept": [
            {"id": c_topic, "node_key": c_topic, "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
             "slug": "topic-x", "pref_label": "Topic X", "alt_labels": ["TX"],
             "definition": "Topic X def", "status": "live", "origin": "runtime",
             "pack_id": None, "behavior": {}, "superseded_by": None,
             "props": {"scope_note": "Use for X"}},
        ],
    }

    for slug in ("kind", "genre"):
        scheme = f"scheme-{slug}"
        cid = f"{slug}-1"
        fake_tables["concept_scheme"].append({
            "id": scheme, "slug": slug, "role": "kind", "governance_mode": "open", "title": slug,
        })
        fake_tables["concept"].append({
            "id": cid, "node_key": cid, "scheme_id": scheme, "slug": cid,
            "pref_label": cid, "status": "live", "props": {},
        })

    class _FakeCur:
        def __init__(self) -> None:
            self._cur_rows: list = []
            self._last = ""
            self._tenant = None

        def execute(self, sql, params=None):
            self._last = sql
            if sql in cp._rp.TENANT_GUC_PROLOGUE_SQLS:
                self._tenant = params[0] if params else None
                return
            m = re.search(r"FROM public\.(\w+)", sql)
            tbl = m.group(1) if m else None
            rows = list(fake_tables.get(tbl, []))
            if tbl == "relation":
                if "src_label <> 'Concept' AND tgt_label <> 'Concept'" in sql:
                    rows = [r for r in rows if r["src_label"] != "Concept" and r["tgt_label"] != "Concept"]
                elif "src_label = 'Concept' AND tgt_label = 'Concept'" in sql:
                    rows = [r for r in rows if r["src_label"] == "Concept" or r["tgt_label"] == "Concept"]
            self._cur_rows = rows

        def fetchall(self):
            return list(self._cur_rows)

        def fetchone(self):
            if self._last == cp._rp.TENANT_SCOPE_SQL:
                return (self._tenant, False)
            return (self._tenant,)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    class _FakeConn(Psycopg2ConnectionDouble):
        def cursor(self):
            return _FakeCur()

    skos_view = cp.read_skos_view(_FakeConn(), org_id="org-1", graph_id="graph-1")
    assert sorted(r["src_label"] for r in skos_view["relations"] if r["rel_type"] == "TAGGED") == [
        "Object", "Point",
    ]
    assert all("_skos_inferred" not in r["props"] for r in skos_view["relations"])

    rec_view = cp.read_record_view(_FakeConn(), org_id="org-1", graph_id="graph-1")
    assert len(rec_view.relations) == 1
    assert sum(r["rel_type"] == "TAGGED" for r in rec_view.skos_relations) == 2

    p_restore = _proj("restore.db")
    p_restore.rebuild_from_record(rec_view, confirm_destructive=True)
    assert p_restore.g.ro_query(
        "MATCH (e)-[r:HAS_KIND|HAS_GENRE]->(c:Concept) "
        "RETURN e.id, type(r), c.id, properties(r) ORDER BY e.id"
    ).result_set == [
        ["pt-1", "HAS_KIND", "kind-1", {"weight": 2, "confidence": 0.5,
                                       "label": "primary", "sourceVersion": "v1", "extra": "kept"}],
        ["src-1", "HAS_GENRE", "genre-1", {"weight": 3}],
    ]
    restored_tags = p_restore.g.ro_query(
        "MATCH (e)-[r:TAGGED]->(c:Concept {id:$cid}) RETURN labels(e), c.scopeNote, keys(c), properties(r)",
        params={"cid": c_topic},
    ).result_set
    restored_labels = {lbl for row in restored_tags for lbl in row[0] if lbl in {"Point", "Object"}}
    assert restored_labels == {"Point", "Object"}
    assert restored_tags[0][1] == "Use for X"
    assert "embedding" not in restored_tags[0][2]
    assert all(row[3] == {} for row in restored_tags)

    # A private key in JSON is filtered, but a physical column on the wrong
    # table must stop the read, even when NULL and before any graph write.
    kind_edge = fake_tables["relation"][0]
    for column in ("_skos_old_kind", "_skos_genre_auto"):
        fake_tables["relation"][0] = {**kind_edge, column: None}
        with pytest.raises(cp.UnknownRecordColumn, match=column):
            cp.read_skos_view(_FakeConn(), org_id="org-1", graph_id="graph-1")
        # Directly supplied views bypass the SQL reader. Rejection must
        # leave the previously restored graph intact for both edge families.
        for label in ("Point", "Concept"):
            bad = cp.RecordView(skos_relations=({**kind_edge, "src_label": label, column: None},))
            with pytest.raises(cp.UnknownRecordColumn, match=column):
                p_restore.rebuild_from_record(bad, confirm_destructive=True)
            assert p_restore.g.ro_query(
                "MATCH (:Point {id:'pt-1'})-[r:HAS_KIND]->(:Concept {id:'kind-1'}) RETURN r.weight"
            ).result_set == [[2]]

    # A caller can supply typed records directly, without a SQL row mapper.
    # Neither a JSON index nor a private writer hint belongs in the result.
    direct = cp.RecordView(
        nodes=(cp.RecordNode("Source", "src-1", {"id": "stale", "_skos_inferred": ["genre"], "extra": "kept"}),
               cp.RecordNode("Concept", "genre-1", {"id": "stale-target", "slug": "brief"})),
        relations=(cp.RecordRelation("HAS_GENRE", "Source", "src-1", "Concept", "genre-1",
                                     idx=4, props={"idx": 91, "_skos_kind_auto": True, "weight": 3}),),
    )
    p_restore.rebuild_from_record(direct, confirm_destructive=True)
    assert p_restore.g.ro_query(
        "MATCH (s:Source)-[r:HAS_GENRE]->(c:Concept) "
        "RETURN s.id, s.extra, s._skos_inferred, c.id, properties(r)"
    ).result_set == [["src-1", "kept", None, "genre-1", {"idx": 4, "weight": 3}]]

    # Typed edges can also reference Concepts from the dedicated SKOS rows.
    # Limiting ordinary nodes keeps the Source and both of its type targets.
    mixed = cp.RecordView(
        nodes=direct.nodes[:1],
        skos_schemes=rec_view.skos_schemes,
        skos_concepts=rec_view.skos_concepts,
        relations=(
            *direct.relations,
            cp.RecordRelation("HAS_KIND", "Source", "src-1", "Concept", "kind-1", idx=2),
        ),
    )
    for limit in (None, 1):
        p_restore.rebuild_from_record(mixed, confirm_destructive=True, limit=limit)
        assert p_restore.g.ro_query(
            "MATCH (s:Source)-[r:HAS_KIND|HAS_GENRE]->(c:Concept) "
            "RETURN s.id, type(r), c.id, r.idx, r.weight ORDER BY type(r)"
        ).result_set == [
            ["src-1", "HAS_GENRE", "genre-1", 4, 3],
            ["src-1", "HAS_KIND", "kind-1", 2, None],
        ]

    # A hierarchy split between the two collections is still one graph.
    # Refuse a cycle before replacing the previously restored type edges.
    from dataclasses import replace

    from tortoise.concept_cache import BroaderCycleError

    cyclic = replace(
        mixed,
        relations=(cp.RecordRelation("BROADER", "Concept", "kind-1", "Concept", "genre-1"),),
        skos_relations=({"rel_type": "BROADER", "src_label": "Concept", "src_key": "genre-1",
                         "tgt_label": "Concept", "tgt_key": "kind-1", "idx": 0, "props": {}},),
    )
    via_source = replace(cyclic, relations=(
        cp.RecordRelation("BROADER", "Concept", "kind-1", "Source", "src-1"),
        cp.RecordRelation("BROADER", "Source", "src-1", "Concept", "genre-1"),
    ))
    for invalid in (cyclic, via_source):
        with pytest.raises(BroaderCycleError):
            p_restore.rebuild_from_record(invalid, confirm_destructive=True)
        assert p_restore.g.ro_query(
            "MATCH (:Source)-[r:HAS_KIND|HAS_GENRE]->(:Concept) RETURN count(r)"
        ).result_set == [[2]]


# ── 6. EP inertness ──────────────────────────────────────────────────────────

def test_tagged_is_ep_inert(tmp_path: Path) -> None:
    assert "TAGGED" in SKOS_INERT_RELS
    with pytest.raises(ValueError, match="SKOS-inert"):
        _validate_ep_rel("TAGGED")

    sdk, _ = _make_sdk(tmp_path, "ep_inert")
    try:
        a = sdk._create_point("statement", "Claim A", confidence=0.8, tags=["Topic1"])
        b = sdk._create_point("statement", "Claim B", confidence=0.6, tags=["Topic1"])
        proj = sdk._get_proj()
        ep = TortoiseEP(proj)
        before_a = proj.g.ro_query("MATCH (p:Point {id:$id}) RETURN p.confidence", params={"id": a["id"]}).result_set[0][0]
        before_b = proj.g.ro_query("MATCH (p:Point {id:$id}) RETURN p.confidence", params={"id": b["id"]}).result_set[0][0]
        assert ep._affected_factors({a["id"]}, include_draft=False) == []
        sdk._get_dreamer().dream_all()
        assert proj.g.ro_query("MATCH (p:Point {id:$id}) RETURN p.confidence", params={"id": a["id"]}).result_set[0][0] == pytest.approx(before_a, abs=1e-6)
        assert proj.g.ro_query("MATCH (p:Point {id:$id}) RETURN p.confidence", params={"id": b["id"]}).result_set[0][0] == pytest.approx(before_b, abs=1e-6)
    finally:
        sdk.close()


# ── 7. Review regressions (#16067) ───────────────────────────────────────────

def test_review_regressions_savepoint_sdk_hydration_and_conn_factory(tmp_path: Path, monkeypatch) -> None:
    # [P2] SAVEPOINT recovery when pgvector < 0.8.0 rejects hnsw.iterative_scan.
    cache = ConceptCache()
    scheme = cache.upsert_scheme(
        scheme_id=DEFAULT_TOPIC_SCHEME_ID,
        slug=DEFAULT_TOPIC_SCHEME_SLUG,
        role="topic",
        governance_mode="open",
        title="Topics",
    )
    rt_id = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "machine-learning")
    rt_cpt = cache.upsert_concept(
        concept_id=rt_id,
        scheme_id=scheme.id,
        slug="machine-learning",
        pref_label="Machine Learning",
        origin="runtime",
    )
    v_ml = _unit_vec(0)
    v_near = _unit_vec(0, mix=(1, 0.12))

    tx_state = {"in_tx": False, "aborted": False, "savepoints": []}
    executed: list[str] = []

    class _TxCur:
        def execute(self, sql, params=None):
            executed.append(sql)
            if sql == "SAVEPOINT sp_hnsw_scan":
                tx_state["in_tx"] = True
                tx_state["savepoints"].append("sp_hnsw_scan")
                return
            if sql == "ROLLBACK TO SAVEPOINT sp_hnsw_scan":
                if tx_state["savepoints"] and tx_state["savepoints"][-1] == "sp_hnsw_scan":
                    tx_state["aborted"] = False
                return
            if sql == "RELEASE SAVEPOINT sp_hnsw_scan":
                tx_state["savepoints"].pop()
                return
            if tx_state["aborted"]:
                raise RuntimeError("InFailedSqlTransaction")
            if "hnsw.iterative_scan" in sql:
                tx_state["aborted"] = True
                raise RuntimeError('unrecognized configuration parameter "hnsw.iterative_scan"')

        def fetchall(self):
            return [(rt_cpt.id, 0.97)]

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    class _TxConn:
        autocommit = False

        def cursor(self):
            return _TxCur()

    res_sp = ConceptResolver(
        cache,
        embed_fn=lambda _t: v_near,
        reader_model_fn=lambda: None,
    ).resolve_or_create_topic("ML Near", conn=_TxConn())
    assert not tx_state["aborted"]
    assert res_sp.outcome == "auto_alias"
    assert res_sp.concept.id == rt_cpt.id
    assert any("ROLLBACK TO SAVEPOINT sp_hnsw_scan" in s for s in executed)

    # [P1] In-memory hydration on DSN-less SDK + conn_factory wiring when record DSN armed.
    sdk, _ = _make_sdk(tmp_path, "p1_hydration")
    try:
        v_map = {"Authentication": v_ml, "AuthN": v_near, "Brand New Concept": _unit_vec(4)}
        embed_calls: list[str] = []

        def _mock_embed(text: str):
            embed_calls.append(text)
            return v_map.get(text)

        monkeypatch.setattr("tortoise.embeddings.compute_embedding", _mock_embed)
        # Seed concept via normal write path, then clear sdk._concept_vectors to simulate cold cache.
        proj = sdk._get_proj()
        sdk._create_point("statement", "First auth claim", tags=["Authentication"])
        c_auth_id = proj.g.ro_query(
            "MATCH (c:Concept {prefLabel:'Authentication'}) RETURN c.id",
        ).result_set[0][0]
        sdk._concept_vectors.clear()
        embed_calls.clear()
        p = sdk._create_point("statement", "Auth claim", confidence=0.8, tags=["AuthN"])
        assert "Authentication" in embed_calls
        assert c_auth_id in sdk._concept_vectors
        tagged_ids = [
            r[0]
            for r in proj.g.ro_query(
                "MATCH (:Point {id:$id})-[:TAGGED]->(c:Concept) RETURN c.id",
                params={"id": p["id"]},
            ).result_set
        ]
        assert tagged_ids == [c_auth_id]

        # Armed record DSN wires org_id, graph_id, and conn_factory (closed before arbiter).
        lifecycle: list[str] = []

        class _ArmedCur:
            def execute(self, sql, params=None):
                lifecycle.append("exec:" + sql.split()[0])

            def fetchall(self):
                return []

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        class _ArmedConn:
            def cursor(self):
                return _ArmedCur()

            def close(self):
                lifecycle.append("closed")

        sdk._record_tenant = ("org-p1", "graph-p1")
        monkeypatch.setattr("tortoise.record_writer.record_dsn", lambda *a, **k: "postgresql://fake/db")
        monkeypatch.setattr("tortoise.record_serve.open_record", lambda *a, **k: _ArmedConn())
        monkeypatch.setattr("tortoise.record_projection.scope_connection", lambda c, o: lifecycle.append(f"scoped:{o}"))

        rslv = sdk._get_concept_resolver(proj)
        assert rslv.org_id == "org-p1"
        assert rslv.graph_id == "graph-p1"
        assert rslv._conn_factory is not None
        rslv.resolve_or_create_topic("Brand New Concept", allow_llm=False)
        assert lifecycle[0] == "scoped:org-p1"
        assert lifecycle[-1] == "closed"
    finally:
        sdk.close()


def test_review_regressions_point_secondary_key_legacy_tag_gc_and_search(tmp_path: Path) -> None:
    sdk, _ = _make_sdk(tmp_path, "p2_p3_fixes")
    try:
        proj = sdk._get_proj()
        # [P2] update_entity addressed by secondary key (`url` on Source, `eventId` on Event)
        # resolves canonical id when tagging so live graph and rebuild match.
        src_url = "https://example.com/p2-sec-key"
        src = sdk.register_source(src_url, "document")
        src_id = src["id"]
        sdk._update_entity(src_url, tags=["TopicAlpha"])
        src_live_tags = [
            r[0]
            for r in proj.g.ro_query(
                "MATCH (:Source {id:$id})-[:TAGGED]->(c:Concept) RETURN c.prefLabel",
                params={"id": src_id},
            ).result_set
        ]
        assert src_live_tags == ["TopicAlpha"]

        ev = sdk.create_entity("event", "Release Event", eventKind="decision")["node"]
        proj.g.query(
            "MATCH (e:Event {id:$id}) SET e.eventId = 'ev-sec-key'",
            params={"id": ev["id"]},
        )
        sdk._update_entity("ev-sec-key", tags=["TopicAlpha"])
        ev_live_tags = [
            r[0]
            for r in proj.g.ro_query(
                "MATCH (:Event {id:$id})-[:TAGGED]->(c:Concept) RETURN c.prefLabel",
                params={"id": ev["id"]},
            ).result_set
        ]
        assert ev_live_tags == ["TopicAlpha"]

        # [P2] Legacy (:Tag) edge cleanup GCs orphaned :Tag nodes without touching :Concept nodes.
        p2 = sdk._create_point("statement", "Legacy shared", confidence=0.7)
        p3 = sdk._create_point("statement", "Legacy un-migrated", confidence=0.7)
        proj.g.query(
            "MATCH (p2:Point {id:$p2}), (p3:Point {id:$p3}) "
            "MERGE (tShared:Tag {name:'SharedLegacy'}) "
            "MERGE (tOrphan:Tag {name:'OrphanLegacy'}) "
            "MERGE (p2)-[:TAGGED]->(tShared) "
            "MERGE (p3)-[:TAGGED]->(tShared) "
            "MERGE (p2)-[:TAGGED]->(tOrphan)",
            params={"p2": p2["id"], "p3": p3["id"]},
        )
        # [P3] Case-insensitive legacy :Tag search fallback when no Concept matches.
        legacy_hits = sdk._query_points_by_tag("orphanlegacy", entity_type="point")
        assert {h["id"] for h in legacy_hits} == {p2["id"]}

        # Re-syncing p2 drops OrphanLegacy node (0 remaining readers) and keeps SharedLegacy (p3 remains)
        # and keeps Concept TopicAlpha intact on untag (OD-4).
        sdk._update_point(p2["id"], tags=["TopicAlpha"])
        assert proj.g.ro_query("MATCH (t:Tag {name:'OrphanLegacy'}) RETURN count(t)").result_set[0][0] == 0
        assert proj.g.ro_query("MATCH (t:Tag {name:'SharedLegacy'}) RETURN count(t)").result_set[0][0] == 1
        sdk._update_point(p2["id"], tags=[])
        assert proj.g.ro_query("MATCH (c:Concept {prefLabel:'TopicAlpha'}) RETURN count(c)").result_set[0][0] == 1

        # [P3] merge_concept removes superseded source slug from _concepts_by_scheme_slug.
        mc = ConceptCache()
        s = mc.upsert_scheme(
            scheme_id=DEFAULT_TOPIC_SCHEME_ID,
            slug=DEFAULT_TOPIC_SCHEME_SLUG,
            role="topic",
            governance_mode="open",
            title="Topics",
        )
        c1 = mc.upsert_concept(scheme_id=s.id, slug="src-topic", pref_label="Src Topic", origin="runtime")
        c2 = mc.upsert_concept(scheme_id=s.id, slug="tgt-topic", pref_label="Tgt Topic", origin="runtime")
        assert (s.id, "src-topic") in mc._concepts_by_scheme_slug
        mc.merge_concept(c1.id, c2.id)
        assert (s.id, "src-topic") not in mc._concepts_by_scheme_slug
        assert mc._concepts_by_scheme_slug.get((s.id, "tgt-topic")) == c2.id
    finally:
        sdk.close()


def test_live_tag_writes_journal_concepts_before_entities_and_replay_zero_duplicates(tmp_path: Path) -> None:
    """[P1] SKOS ConceptCreated precedes PointAdded/PointRevised so all 3 replay arms reuse runtime IDs."""
    from tortoise.log import read_for_replay
    from tortoise.projection import _replay_write_scope

    sdk, log_dir = _make_sdk(tmp_path, "p1_journal_order")
    try:
        proj = sdk._get_proj()
        # 1. Open mode: create_point + update_point mint runtime cpt_... Concepts.
        p_open = sdk._create_point("statement", "Open claim", tags=["ZeroTrust"])
        sdk._update_point(p_open["id"], tags=["ZeroTrust", "Observability"])

        # 2. Governed mode: create_point + update_point mint draft cpt_... Concepts.
        sdk._apply_and_journal(proj, {
            "type": "ConceptSchemeUpserted",
            "id": DEFAULT_TOPIC_SCHEME_ID,
            "slug": DEFAULT_TOPIC_SCHEME_SLUG,
            "role": "topic",
            "governance_mode": "governed",
            "title": "Topics",
        })
        p_gov = sdk._create_point("statement", "Governed claim", tags=["DraftTopicA"])
        sdk._update_point(p_gov["id"], tags=["DraftTopicA", "DraftTopicB"])

        live_concepts = {
            (r[0], r[1], r[2])
            for r in proj.g.ro_query(
                "MATCH (c:Concept {schemeId:$sid}) RETURN c.id, c.slug, coalesce(c.status, 'live')",
                params={"sid": DEFAULT_TOPIC_SCHEME_ID},
            ).result_set
        }
        live_edges = {
            (r[0], r[1])
            for r in proj.g.ro_query(
                "MATCH (p:Point)-[:TAGGED]->(c:Concept) RETURN p.id, c.id"
            ).result_set
        }
        assert len(live_concepts) == 4
        assert all(cid.startswith("cpt_") for cid, _, _ in live_concepts)
        assert {s for _, _, s in live_concepts} == {"live", "draft"}
        assert live_edges == {
            (p_open["id"], next(cid for cid, slug, _ in live_concepts if slug == "zerotrust")),
            (p_open["id"], next(cid for cid, slug, _ in live_concepts if slug == "observability")),
            (p_gov["id"], next(cid for cid, slug, _ in live_concepts if slug == "drafttopica")),
            (p_gov["id"], next(cid for cid, slug, _ in live_concepts if slug == "drafttopicb")),
        }

        events_path = log_dir / "events.jsonl"
        events = list(read_for_replay(EventLog(str(events_path))))
        ev_types = [ev.get("type") for ev in events if isinstance(ev, dict)]
        # Verify ConceptCreated strictly precedes PointAdded / PointRevised for runtime concepts.
        first_pt_added = ev_types.index("PointAdded")
        first_cpt_created = ev_types.index("ConceptCreated")
        assert first_cpt_created < first_pt_added
        # Every ConceptCreated appears before its corresponding PointRevised / PointAdded.
        last_cpt_created = len(ev_types) - 1 - ev_types[::-1].index("ConceptCreated")
        last_pt_rev = len(ev_types) - 1 - ev_types[::-1].index("PointRevised")
        assert last_cpt_created < last_pt_rev

        # Replay Arm 1: sequential apply() event-by-event.
        p_apply = FalkorProjection(str(tmp_path / "replay_apply.db"), graph_name="apply_g")
        with _replay_write_scope():
            for ev in events:
                p_apply.apply(ev)

        # Replay Arm 2: rebuild(EventLog).
        p_rlog = FalkorProjection(str(tmp_path / "replay_log.db"), graph_name="rlog_g")
        p_rlog.rebuild(EventLog(str(events_path)), confirm_destructive=True)

        # Replay Arm 3: rebuild_all(log_dir).
        p_rall = FalkorProjection(str(tmp_path / "replay_all.db"), graph_name="rall_g")
        p_rall.rebuild_all(str(log_dir), confirm_destructive=True)

        for arm_name, rp_proj in (("apply", p_apply), ("rebuild(EventLog)", p_rlog), ("rebuild_all", p_rall)):
            arm_concepts = {
                (r[0], r[1], r[2])
                for r in rp_proj.g.ro_query(
                    "MATCH (c:Concept {schemeId:$sid}) RETURN c.id, c.slug, coalesce(c.status, 'live')",
                    params={"sid": DEFAULT_TOPIC_SCHEME_ID},
                ).result_set
            }
            arm_edges = {
                (r[0], r[1])
                for r in rp_proj.g.ro_query(
                    "MATCH (p:Point)-[:TAGGED]->(c:Concept) RETURN p.id, c.id"
                ).result_set
            }
            assert arm_concepts == live_concepts, f"{arm_name} diverged on Concepts: {arm_concepts} vs {live_concepts}"
            assert arm_edges == live_edges, f"{arm_name} diverged on TAGGED edges: {arm_edges} vs {live_edges}"

        # [P1] create_entity(..., tags=["alpha"]) resolves/journals ConceptCreated ONCE.
        obj = sdk.create_entity("object", "Alpha Obj", tags=["alpha"])["node"]
        after_events = list(read_for_replay(EventLog(str(events_path))))
        alpha_created = [
            ev for ev in after_events
            if isinstance(ev, dict) and ev.get("type") == "ConceptCreated" and ev.get("slug") == "alpha"
        ]
        assert len(alpha_created) == 1
        alpha_nodes = proj.g.ro_query("MATCH (c:Concept {slug:'alpha'}) RETURN c.id").result_set
        assert len(alpha_nodes) == 1 and alpha_nodes[0][0] == alpha_created[0]["id"]
        obj_reg_idx = next(
            i for i, ev in enumerate(after_events)
            if isinstance(ev, dict) and ev.get("type") == "ObjectRegistered" and ev.get("id") == obj["id"]
        )
        alpha_idx = next(
            i for i, ev in enumerate(after_events)
            if isinstance(ev, dict) and ev.get("type") == "ConceptCreated" and ev.get("slug") == "alpha"
        )
        assert alpha_idx < obj_reg_idx
    finally:
        sdk.close()


def test_merge_repoints_skos_edges_scope_note_retry_events_and_dream_error(tmp_path: Path, monkeypatch) -> None:
    """Verify P2/P3 fixes: SKOS rel repoint on merge, ConceptCreated scope_note, retry delta, dream reset."""
    sdk, log_dir = _make_sdk(tmp_path, "p2_skos_repoint")
    try:
        proj = sdk._get_proj()
        # Seed survivor, victim, child (BROADER -> victim), and peer (victim -RELATED-> peer).
        c_surv = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "surv")
        c_vict = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "vict")
        c_child = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "child")
        c_peer = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "peer")
        # Emit and apply SKOS events to both journal and live graph.
        def _emit_and_apply(ev: dict) -> None:
            ev_type = ev["type"]
            payload = {k: v for k, v in ev.items() if k != "type"}
            ev_id = payload.pop("id", None)
            if ev_id is not None:
                sdk._emit_event(ev_type, id=ev_id, **payload)
            else:
                sdk._emit_event(ev_type, **payload)
            sdk._apply_and_journal(proj, ev, journal=False)

        _emit_and_apply({
            "type": "ConceptSchemeUpserted",
            "id": DEFAULT_TOPIC_SCHEME_ID,
            "slug": DEFAULT_TOPIC_SCHEME_SLUG,
            "role": "topic",
            "governance_mode": "open",
            "title": "Topics",
        })
        for cid, slug, lbl in (
            (c_surv, "surv", "Survivor"),
            (c_vict, "vict", "Victim"),
            (c_child, "child", "ChildTopic"),
            (c_peer, "peer", "PeerTopic"),
        ):
            _emit_and_apply({
                "type": "ConceptCreated",
                "id": cid,
                "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
                "scheme_role": "topic",
                "scheme_slug": DEFAULT_TOPIC_SCHEME_SLUG,
                "slug": slug,
                "pref_label": lbl,
                "origin": "runtime",
                "scope_note": f"note for {slug}",
            })
        _emit_and_apply({
            "type": "ConceptLinked",
            "src_id": c_child,
            "rel_type": "BROADER",
            "tgt_id": c_vict,
        })
        _emit_and_apply({
            "type": "ConceptLinked",
            "src_id": c_vict,
            "rel_type": "RELATED",
            "tgt_id": c_peer,
        })
        # A speculative resolution must stay private until its journal write lands.
        assert sdk._resolve_filter_concept_ids(proj, "old name") == []
        staged = sdk._get_concept_resolver(proj)
        staged.resolve_or_create_topic("uncommitted", allow_llm=False)
        assert sdk._resolve_filter_concept_ids(proj, "uncommitted") == []
        replay = ConceptCache.load_from_graph(proj.g)
        merge = {
            "type": "ConceptSuperseded",
            "id": c_vict,
            "superseded_by": c_surv,
            "merged_into": c_surv,
            "absorbed_alt_labels": "old name",
        }
        replay.apply_event(merge)
        _emit_and_apply(merge)
        assert replay.resolve_filter_concepts_for_label("old name") == {c_surv, c_child}
        assert not replay.resolve_by_label("o")
        assert sdk._resolve_filter_concept_ids(proj, "old name") == sorted([c_surv, c_child])

        # Downward filter on Survivor via ConceptCache.load_from_graph must include ChildTopic.
        loaded = ConceptCache.load_from_graph(proj.g)
        for name in ("old name", "Victim", "o"):
            assert loaded.resolve_by_label(name) == replay.resolve_by_label(name)
        assert loaded.read_filter_concepts(c_surv) == frozenset({c_surv, c_child})
        assert c_peer in loaded._related.get(c_surv, set())

        # rebuild_all must reproduce the exact same repointed BROADER + RELATED edges.
        p_rall = FalkorProjection(str(tmp_path / "rall_repoint.db"), graph_name="rall_repoint")
        p_rall.rebuild_all(str(log_dir), confirm_destructive=True)
        rebuilt_cache = ConceptCache.load_from_graph(p_rall.g)
        assert rebuilt_cache.read_filter_concepts(c_surv) == frozenset({c_surv, c_child})
        assert c_peer in rebuilt_cache._related.get(c_surv, set())

        # Postgres record_projection plan: ConceptCreated persists scope_note in props;
        # ConceptSuperseded repoints BROADER/RELATED/EXACT_MATCH/TAGGED in public.relation.
        plan_create = rp.replay_plan([{
            "seq": 1,
            "ts": "2026-12-13T00:00:00Z",
            "type": "ConceptCreated",
            "id": c_surv,
            "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
            "scheme_slug": DEFAULT_TOPIC_SCHEME_SLUG,
            "slug": "surv",
            "pref_label": "Survivor",
            "origin": "runtime",
            "scopeNote": "Created with camelCase note",
        }], org_id="o", graph_id="g", position=False)
        create_stmt = next(s for s in plan_create if "INSERT INTO public.concept" in s.sql)
        assert '"scope_note": "Created with camelCase note"' in create_stmt.params[-1]

        plan_sup = rp.replay_plan([{
            "seq": 2,
            "ts": "2026-12-13T00:01:00Z",
            "type": "ConceptSuperseded",
            "id": c_vict,
            "superseded_by": c_surv,
            "merged_into": c_surv,
            "absorbed_alt_labels": ["Victim"],
        }], org_id="o", graph_id="g", position=False)
        sup_sqls = [s.sql for s in plan_sup]
        assert any("UPDATE public.relation SET tgt_key" in s and "'BROADER'" in s for s in sup_sqls)
        assert any("UPDATE public.relation SET src_key" in s and "'RELATED'" in s for s in sup_sqls)

        # [P3] _update_point tag retry after partial landing still emits full EntityTagged/Untagged delta.
        pt = sdk._create_point("statement", "Retry delta claim", tags=["KeepMe", "DropMe"])
        log_reader = EventLog(str(log_dir / "events.jsonl"))
        pre_events_len = len(log_reader.read_all())
        real_g = proj.g
        state = {"aborted": False}

        import redis.exceptions as redis_exc

        class _PartialAbortGraph:
            def __getattr__(self, name):
                return getattr(real_g, name)

            def query(self, cypher, params=None, timeout=None):
                res = real_g.query(cypher, params=params, timeout=timeout)
                if not state["aborted"] and "MERGE (e)-[:TAGGED]->(c)" in cypher:
                    state["aborted"] = True
                    raise redis_exc.ResponseError(
                        "graph was deleted or replaced while the query was running, aborting"
                    )
                return res

            def execute_command(self, *a, **k):
                if a and a[0] == "EXISTS":
                    return 1
                return real_g.execute_command(*a, **k)

        proj.g = _PartialAbortGraph()
        try:
            sdk._update_point(pt["id"], tags=["KeepMe", "AddedAfterRetry"])
        finally:
            proj.g = real_g
        assert state["aborted"] is True
        new_events = log_reader.read_all()[pre_events_len:]
        tagged_types = [
            (e.get("type"), e.get("concept_id") or e.get("conceptId"))
            for e in new_events
            if isinstance(e, dict) and e.get("type") in ("EntityTagged", "EntityUntagged")
        ]
        keep_id = proj.g.ro_query("MATCH (c:Concept {prefLabel:'KeepMe'}) RETURN c.id").result_set[0][0]
        drop_id = proj.g.ro_query("MATCH (c:Concept {prefLabel:'DropMe'}) RETURN c.id").result_set[0][0]
        add_id = proj.g.ro_query("MATCH (c:Concept {prefLabel:'AddedAfterRetry'}) RETURN c.id").result_set[0][0]
        assert ("EntityTagged", add_id) in tagged_types
        assert ("EntityUntagged", drop_id) in tagged_types
        assert ("EntityTagged", keep_id) not in tagged_types

        # [P3] _run_topic_consolidation_safely resets _last_topic_consolidation on failure.
        dreamer = sdk._get_dreamer()
        dreamer._last_topic_consolidation = {"merged": [{"source_id": "stale", "target_id": "stale"}]}
        monkeypatch.setattr(dreamer, "consolidate_topics", lambda **kw: (_ for _ in ()).throw(RuntimeError("boom")))
        assert dreamer._run_topic_consolidation_safely() is None
        assert dreamer._last_topic_consolidation == {"error": "boom", "candidates": 0, "merged": 0}
    finally:
        sdk.close()


def test_document_entity_tagging_and_mode_tag_entity_type_guard(tmp_path):
    """[P1] Document -> Source tagging + journal order; [P3] search_knowledge(mode='tag') entity_type guard."""
    log_path = str(tmp_path / "events.jsonl")
    sdk = TortoiseSDK(db_path=str(tmp_path / "g"), event_log_path=log_path)
    try:
        doc_res = sdk.create_entity(
            "document", "Architecture Spec",
            documentKind="spec", tags=["doc-topic"], session_id="sess-doc",
        )
        doc_id = doc_res["node"]["id"]
        doc2 = sdk._create_document(
            "Runbook", "spec", tags=["runbook-ops"], session_id="sess-doc",
        )
        doc2_id = doc2["id"]
        proj = sdk._get_proj()
        assert proj.g.ro_query(
            "MATCH (s:Source {id:$id})-[:TAGGED]->(c:Concept {prefLabel:'doc-topic'}) RETURN count(c)",
            params={"id": doc_id},
        ).result_set[0][0] == 1
        assert proj.g.ro_query(
            "MATCH (s:Source {id:$id})-[:TAGGED]->(c:Concept {prefLabel:'runbook-ops'}) RETURN count(c)",
            params={"id": doc2_id},
        ).result_set[0][0] == 1

        # ConceptCreated must precede DocumentCreated in the JSONL journal.
        with open(log_path, encoding="utf-8") as fh:
            evs = [json.loads(line) for line in fh if line.strip()]
        types_order = [e.get("type") for e in evs]
        assert types_order.index("ConceptCreated") < types_order.index("DocumentCreated")

        # update_knowledge on Source/Document updates TAGGED edges cleanly.
        sdk.update_knowledge(doc_id, tags=["deployment-guide"])
        assert [r[0] for r in proj.g.ro_query(
            "MATCH (s:Source {id:$id})-[:TAGGED]->(c:Concept) RETURN c.prefLabel ORDER BY c.prefLabel",
            params={"id": doc_id},
        ).result_set] == ["deployment-guide"]

        # [P3] Non-string entity_type on mode='tag' returns structured ValueError (not AttributeError).
        with pytest.raises(ValueError, match="unsupported entity_type"):
            sdk.search_knowledge(mode="tag", tag="deployment-guide", entity_type=123)
        with pytest.raises(ValueError, match="unsupported entity_type"):
            sdk._query_points_by_tag("doc-topic-3", entity_type=["source"])
    finally:
        sdk.close()


def test_governed_proposal_alias_and_superseded_three_arm_replay_parity(tmp_path, monkeypatch):
    """[P1] proposal_alias (no altLabel edit) + superseded tag writes match across apply/rebuild/rebuild_all."""
    from tortoise.concept_cache import (
        DEFAULT_TOPIC_SCHEME_ID,
        DEFAULT_TOPIC_SCHEME_SLUG,
        ConceptCache,
    )
    from tortoise.dream import Dreamer
    from tortoise.ids import deterministic_concept_id, normalize_tag_name
    from tortoise.log import EventLog
    from tortoise.projection import FalkorProjection, _live_write_scope, _replay_write_scope

    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    log_path = str(log_dir / "events.jsonl")
    sdk = TortoiseSDK(db_path=str(tmp_path / "live"), event_log_path=log_path)
    try:
        proj = sdk._get_proj()
        # Seed a governed scheme with an existing anchor Concept "Authentication" and a superseded one.
        with _live_write_scope("test_seed"):
            proj.apply({
                "type": "ConceptSchemeUpserted",
                "id": DEFAULT_TOPIC_SCHEME_ID,
                "slug": DEFAULT_TOPIC_SCHEME_SLUG,
                "role": "topic",
                "governance_mode": "governed",
                "title": "Topics",
            })
        sdk._emit_event(
            "ConceptSchemeUpserted",
            id=DEFAULT_TOPIC_SCHEME_ID,
            slug=DEFAULT_TOPIC_SCHEME_SLUG,
            role="topic",
            governance_mode="governed",
            title="Topics",
        )
        auth_ev = {
            "type": "ConceptCreated",
            "id": "cpt_anchor_auth",
            "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
            "scheme_slug": DEFAULT_TOPIC_SCHEME_SLUG,
            "slug": "authentication",
            "pref_label": "Authentication",
            "alt_labels": [],
            "status": "live",
            "origin": "core",
        }
        old_ev = {
            "type": "ConceptCreated",
            "id": "cpt_old_legacy_auth",
            "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
            "scheme_slug": DEFAULT_TOPIC_SCHEME_SLUG,
            "slug": "legacy-oauth",
            "pref_label": "Legacy OAuth",
            "alt_labels": [],
            "status": "live",
            "origin": "runtime",
        }
        sup_ev = {
            "type": "ConceptSuperseded",
            "id": "cpt_old_legacy_auth",
            "superseded_by": "cpt_anchor_auth",
        }
        with _live_write_scope("test_seed"):
            for ev in (auth_ev, old_ev, sup_ev):
                proj.apply(ev)
                sdk._emit_event(ev["type"], **{k: v for k, v in ev.items() if k != "type"})

        # Embedder places "AuthN" >= 0.94 close to "Authentication" so governed mode returns proposal_alias
        # without adding "AuthN" to altLabels.
        sdk._concept_vectors = {"cpt_anchor_auth": [1.0, 0.0, 0.0]}

        def _fake_embed(_self, text: str, context: str | None = None):
            norm = normalize_tag_name(text)
            if norm in ("authn", "authentication"):
                return [0.99, 0.14, 0.0]
            if norm == "ml":
                return [0.0, 1.0, 0.0]
            return [0.0, 0.0, 1.0]

        monkeypatch.setattr("tortoise.concept_resolver.ConceptResolver._embed", _fake_embed)

        # Create point with proposal_alias ("AuthN" -> cpt_anchor_auth, NO altLabel mutation).
        p1 = sdk._create_point("statement", "Auth claim", tags=["AuthN"])
        # Create point with "Authentication", then update adding "AuthN" alongside superseded "Legacy OAuth".
        p2 = sdk._create_point("statement", "ML + Auth", tags=["Authentication"])
        sdk._update_point(p2["id"], tags=["Authentication", "AuthN", "Legacy OAuth"])

        phantom_det_id = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, normalize_tag_name("AuthN"))
        assert proj.g.ro_query(
            "MATCH (c:Concept {id:$cid}) RETURN count(c)", params={"cid": phantom_det_id},
        ).result_set[0][0] == 0

        def _snapshot_graph(g):
            edges = g.ro_query(
                "MATCH (p:Point)-[:TAGGED]->(c:Concept) "
                "RETURN p.id, c.id ORDER BY p.id, c.id"
            ).result_set
            cids = [r[0] for r in g.ro_query("MATCH (c:Concept) RETURN c.id ORDER BY c.id").result_set]
            return ([tuple(r) for r in edges], cids)

        live_state = _snapshot_graph(proj.g)
        assert (p1["id"], "cpt_anchor_auth") in live_state[0]
        assert (p2["id"], "cpt_anchor_auth") in live_state[0]
        assert phantom_det_id not in live_state[1]

        # Arm 1: chronological apply() event-by-event.
        with open(log_path, encoding="utf-8") as fh:
            events = [json.loads(line) for line in fh if line.strip()]
        p_apply = FalkorProjection(path=str(tmp_path / "apply_g"))
        try:
            with _replay_write_scope():
                for ev in events:
                    p_apply.apply(ev)
            assert _snapshot_graph(p_apply.g) == live_state
        finally:
            p_apply.close()

        # Arm 2: rebuild(EventLog).
        p_reb = FalkorProjection(path=str(tmp_path / "reb_g"))
        try:
            p_reb.rebuild(EventLog(log_path), confirm_destructive=True)
            assert _snapshot_graph(p_reb.g) == live_state
        finally:
            p_reb.close()

        # Arm 3: rebuild_all(log_dir).
        p_all = FalkorProjection(path=str(tmp_path / "all_g"))
        try:
            p_all.rebuild_all(str(log_dir), confirm_destructive=True)
            assert _snapshot_graph(p_all.g) == live_state
        finally:
            p_all.close()

        # [P3] Dreamer.consolidate_topics persists embedded vectors into sdk._concept_vectors.
        sdk._concept_vectors = {}
        with _live_write_scope("test_seed"):
            proj.apply({
                "type": "ConceptSchemeUpserted",
                "id": DEFAULT_TOPIC_SCHEME_ID,
                "slug": DEFAULT_TOPIC_SCHEME_SLUG,
                "role": "topic",
                "governance_mode": "open",
                "title": "Topics",
            })
            proj.apply({
                "type": "ConceptCreated",
                "id": "cpt_embed_cache_check",
                "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
                "scheme_slug": DEFAULT_TOPIC_SCHEME_SLUG,
                "slug": "ml",
                "pref_label": "ML",
                "alt_labels": [],
                "status": "live",
                "origin": "runtime",
            })
        dreamer = Dreamer(sdk)
        dreamer.consolidate_topics()
        assert "cpt_embed_cache_check" in sdk._concept_vectors
        assert sdk._concept_vectors["cpt_embed_cache_check"] == [0.0, 1.0, 0.0]
        assert ConceptCache.load_from_graph(proj.g).get_concept("cpt_embed_cache_check") is not None
    finally:
        sdk.close()


def test_mode_tag_all_records_per_label_ledger_and_usage(tmp_path, monkeypatch):
    """Mixed-type mode='tag' / _query_points_by_tag records each entity under its real graph label."""
    ledger_path = tmp_path / "read_ledger.jsonl"
    monkeypatch.setenv("TORTOISE_READ_LEDGER", "1")
    monkeypatch.setenv("TORTOISE_READ_LEDGER_PATH", str(ledger_path))

    usage_calls: list[tuple[str, list[str]]] = []
    monkeypatch.setattr(
        "tortoise.sdk._usage_record",
        lambda label, rows, *, tenant_id=None: (
            usage_calls.append((label, [r.get("id") for r in rows])) if rows else None
        ),
    )

    sdk = TortoiseSDK(db_path=str(tmp_path / "g"), event_log_path=str(tmp_path / "events.jsonl"))
    try:
        pt = sdk._create_point("statement", "Claim row", tags=["cross-layer"])
        obj = sdk.create_entity("object", "Obj row", tags=["cross-layer"])["node"]
        subj = sdk.create_entity("subject", "Subj row", subjectKind="person", tags=["cross-layer"])["node"]
        ev = sdk.create_entity("event", "Ev row", eventKind="note", tags=["cross-layer"], session_id="s-x")["node"]
        src = sdk.register_source("https://example.org/x", sourceKind="web", tags=["cross-layer"])

        # Both search_knowledge(mode="tag", entity_type="all") and _query_points_by_tag(entity_type="all")
        # must bucket read_ledger and usage_signal under each row's real label.
        res = sdk.search_knowledge(mode="tag", tag="cross-layer", entity_type="all")
        assert len(res["results"]) == 5

        by_lbl = {}
        for lbl, ids in usage_calls:
            by_lbl.setdefault(lbl, set()).update(ids)
        assert pt["id"] in by_lbl.get("Point", set())
        assert obj["id"] in by_lbl.get("Object", set())
        assert subj["id"] in by_lbl.get("Subject", set())
        assert ev["id"] in by_lbl.get("Event", set())
        assert src["id"] in by_lbl.get("Source", set())
        # Non-Point IDs must NOT collapse onto "Point".
        assert obj["id"] not in by_lbl.get("Point", set())
        assert src["id"] not in by_lbl.get("Point", set())

        read_events = [
            json.loads(line)
            for line in ledger_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        reads = {(e["label"], e["key"]) for e in read_events if e.get("event") == "read"}
        assert ("Point", pt["id"]) in reads
        assert ("Object", obj["id"]) in reads
        assert ("Subject", subj["id"]) in reads
        assert ("Event", ev["id"]) in reads
        assert ("Source", src["id"]) in reads
        assert ("Point", obj["id"]) not in reads
        assert ("Point", src["id"]) not in reads

        # Verify direct _query_points_by_tag(..., entity_type="all", _record_reads=True) also buckets labels.
        usage_calls.clear()
        raw_rows = sdk._query_points_by_tag("cross-layer", entity_type="all")
        assert len(raw_rows) == 5
        assert {lbl for lbl, _ in usage_calls} == {"Point", "Object", "Subject", "Event", "Source"}
    finally:
        sdk.close()


def test_legacy_tag_visibility_and_live_narrower_arbiter_and_untag_rebuild(tmp_path, monkeypatch):
    """[P1] Legacy :Tag nodes remain visible alongside :Concept; [P2] live NARROWER wires BROADER; [P3] untag rebuild."""
    import asyncio

    from tortoise.concept_cache import DEFAULT_TOPIC_SCHEME_ID, DEFAULT_TOPIC_SCHEME_SLUG
    from tortoise.ids import normalize_tag_name
    from tortoise.log import EventLog
    from tortoise.projection import FalkorProjection, _live_write_scope

    log_path = str(tmp_path / "events.jsonl")
    sdk = TortoiseSDK(db_path=str(tmp_path / "g"), event_log_path=log_path)
    try:
        proj = sdk._get_proj()

        # Seed a legacy un-migrated :Point -> :Tag pair + a second legacy-only tag.
        p_new = sdk._create_point("statement", "Concept-backed point", tags=["legacy-ml"])
        with _live_write_scope("test_legacy_tag_fixture"):
            proj.g.query(
                "CREATE (p1:Point {id:'pt_legacy_1', content:'Legacy ML', is_operator:false, status:'live', createdAt:'2026-01-01T00:00:00Z'}) "
                "CREATE (t1:Tag {name:'legacy-ml'}) "
                "CREATE (p1)-[:TAGGED]->(t1) "
                "CREATE (p2:Point {id:'pt_legacy_2', content:'Only legacy', is_operator:false, status:'live', createdAt:'2026-01-02T00:00:00Z'}) "
                "CREATE (t2:Tag {name:'only-legacy'}) "
                "CREATE (p2)-[:TAGGED]->(t2)"
            )

        # [P1] _list_tags merges legacy :Tag counts with :Concept counts and includes legacy-only tags.
        tags_summary = {row["slug"]: row for row in sdk._list_tags()}
        assert tags_summary["legacy-ml"]["count"] == 2
        assert tags_summary["only-legacy"]["count"] == 1

        # [P1] search_knowledge(mode="tag") returns both :Concept and legacy :Tag points.
        ml_hits = {r["id"] for r in sdk.search_knowledge(mode="tag", tag="legacy-ml")["results"]}
        assert ml_hits == {p_new["id"], "pt_legacy_1"}
        only_hits = {r["id"] for r in sdk.search_knowledge(mode="tag", tag="only-legacy")["results"]}
        assert only_hits == {"pt_legacy_2"}

        # [P1] hosted_api.list_points & selfhost_api.list_points include legacy :Tag beside :Concept.
        from tortoise import hosted_api, selfhost_api

        monkeypatch.setattr(selfhost_api, "_sdk", lambda: sdk)
        sh_ml = asyncio.run(selfhost_api.list_points(tag="legacy-ml", limit=50))
        assert {r["id"] for r in sh_ml} == {p_new["id"], "pt_legacy_1"}

        async def _fake_data_sdk(_org, *, attach_projection=True):
            return sdk

        monkeypatch.setattr(hosted_api, "_data_sdk_offloaded", _fake_data_sdk)
        ha_ml = asyncio.run(
            hosted_api.list_points(org={"legacy_full_access": True}, tag="legacy-ml", limit=50)
        )
        assert {r["id"] for r in ha_ml["points"]} == {p_new["id"], "pt_legacy_1"}

        # [P2] Live Tier 3b NARROWER arbiter folds ConceptCreated BEFORE ConceptLinked so BROADER lands live.
        parent_ev = {
            "type": "ConceptCreated",
            "id": "cpt_parent_ai",
            "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
            "scheme_role": "topic",
            "scheme_slug": DEFAULT_TOPIC_SCHEME_SLUG,
            "slug": "parentai",
            "pref_label": "ParentAI",
            "alt_labels": [],
            "status": "live",
            "origin": "runtime",
        }
        with _live_write_scope("test_seed"):
            proj.apply(parent_ev)
        sdk._emit_event("ConceptCreated", **{k: v for k, v in parent_ev.items() if k != "type"})
        sdk._concept_vectors = {"cpt_parent_ai": [1.0, 0.0, 0.0]}

        def _embed_narrower(_self, text: str, context: str | None = None):
            norm = normalize_tag_name(text)
            if norm == "subtopic":
                return [0.85, 0.526, 0.0]  # cosine ~0.85 in [0.80, 0.94)
            return [1.0, 0.0, 0.0]

        monkeypatch.setattr("tortoise.concept_resolver.ConceptResolver._embed", _embed_narrower)
        monkeypatch.setattr(
            "tortoise.concept_resolver.ConceptResolver._arbiter_decide",
            lambda _self, **kw: ("NARROWER", "cpt_parent_ai"),
        )

        p_child = sdk._create_point("statement", "Subtopic claim", tags=["SubTopic"])
        broader_rows = proj.g.ro_query(
            "MATCH (child:Concept {prefLabel:'SubTopic'})-[:BROADER]->(p:Concept {id:'cpt_parent_ai'}) "
            "RETURN count(child)"
        ).result_set
        assert broader_rows[0][0] == 1
        # Live downward hierarchy search on parent finds newly created child point immediately.
        parent_hits = {r["id"] for r in sdk.search_knowledge(mode="tag", tag="ParentAI")["results"]}
        assert p_child["id"] in parent_hits

        # [P3] Untagging emits EntityUntagged and rebuild(EventLog) removes the TAGGED edge cleanly.
        sdk._update_point(p_child["id"], tags=[])
        assert proj.g.ro_query(
            "MATCH (p:Point {id:$pid})-[:TAGGED]->(c:Concept) RETURN count(c)",
            params={"pid": p_child["id"]},
        ).result_set[0][0] == 0

        p_reb = FalkorProjection(path=str(tmp_path / "reb_untag"))
        try:
            p_reb.rebuild(EventLog(log_path), confirm_destructive=True)
            assert p_reb.g.ro_query(
                "MATCH (p:Point {id:$pid})-[:TAGGED]->(c:Concept) RETURN count(c)",
                params={"pid": p_child["id"]},
            ).result_set[0][0] == 0
        finally:
            p_reb.close()
    finally:
        sdk.close()


def test_journal_first_append_failure_and_document_tag_search(tmp_path, monkeypatch):
    """Verify SKOS journal-first ordering on failed appends, document tag read, and stub _list_tags."""
    from tortoise.dream import Dreamer
    from tortoise.projection import FalkorProjection
    from tortoise.sdk import TortoiseSDK

    db_dir = tmp_path / "db_jfirst"
    log_path = tmp_path / "events_jfirst.jsonl"
    sdk = TortoiseSDK(db_path=str(db_dir), event_log_path=str(log_path))
    try:
        proj = sdk._get_proj()

        # 1. Failed ConceptCreated append must NOT fold a graph-only :Concept or TAGGED edge.
        orig_emit = sdk._emit_event

        def _fail_concept_created(event_type, *args, **kwargs):
            if event_type == "ConceptCreated":
                return False
            return orig_emit(event_type, *args, **kwargs)

        monkeypatch.setattr(sdk, "_emit_event", _fail_concept_created)
        p_fail = sdk._create_point("statement", "Failed concept append", tags=["NeverFoldedConcept"])
        assert proj.g.ro_query(
            "MATCH (c:Concept {prefLabel: 'NeverFoldedConcept'}) RETURN count(c)"
        ).result_set[0][0] == 0
        assert proj.g.ro_query(
            "MATCH (p:Point {id:$pid})-[:TAGGED]->(c:Concept) RETURN count(c)",
            params={"pid": p_fail["id"]},
        ).result_set[0][0] == 0

        # Restore normal emit for remaining checks.
        monkeypatch.setattr(sdk, "_emit_event", orig_emit)

        # 2. Failed ConceptSuperseded append in Dreamer.consolidate_topics leaves both live.
        p_a = sdk._create_point("statement", "Claim A", tags=["Alpha Telemetry"])
        p_b = sdk._create_point("statement", "Claim B", tags=["Zebra Horticulture"])
        cids = sorted(
            r[0]
            for r in proj.g.ro_query(
                "MATCH (c:Concept) WHERE c.prefLabel IN ['Alpha Telemetry', 'Zebra Horticulture'] "
                "RETURN c.id"
            ).result_set
        )
        assert len(cids) == 2

        monkeypatch.setattr(
            sdk,
            "_emit_event",
            lambda etype, *a, **kw: False if etype == "ConceptSuperseded" else orig_emit(etype, *a, **kw),
        )
        dreamer = Dreamer(sdk)
        dream_res = dreamer.consolidate_topics(
            vectors={cids[0]: [1.0, 0.0, 0.0], cids[1]: [1.0, 0.0, 0.0]},
            allow_llm=False,
        )
        monkeypatch.setattr(sdk, "_emit_event", orig_emit)
        assert dream_res["merged"] == []
        statuses = {
            r[0]: r[1]
            for r in proj.g.ro_query(
                "MATCH (c:Concept) WHERE c.id IN $cids RETURN c.id, c.status",
                params={"cids": cids},
            ).result_set
        }
        assert statuses == {cids[0]: "live", cids[1]: "live"}
        assert p_a["id"] != p_b["id"]

        # 3. search_knowledge(mode="tag", entity_type="document") finds tagged Documents and excludes Sources.
        doc = sdk._create_document("doc-tag-read", "note", tags=["doc-topic"])
        src = sdk.register_source("https://example.org/plain-src", "web", tags=["doc-topic"])
        doc_hits = sdk.search_knowledge(mode="tag", tag="doc-topic", entity_type="document")
        assert {r["id"] for r in doc_hits["results"]} == {doc["id"]}
        src_hits = sdk.search_knowledge(mode="tag", tag="doc-topic", entity_type="source")
        assert {r["id"] for r in src_hits["results"]} == {doc["id"], src["id"]}

        # 4. _list_tags works when graph handle exposes only .query (no .ro_query).
        class _QueryOnlyGraph:
            def __init__(self, inner):
                self._inner = inner

            def query(self, cypher, params=None):
                return self._inner.query(cypher, params=params)

        orig_get_proj = sdk._get_proj
        q_proj = FalkorProjection.__new__(FalkorProjection)
        q_proj.g = _QueryOnlyGraph(proj.g)
        monkeypatch.setattr(sdk, "_get_proj", lambda: q_proj)
        listed = sdk._list_tags()
        assert any(item["name"] == "doc-topic" for item in listed)
        monkeypatch.setattr(sdk, "_get_proj", orig_get_proj)
    finally:
        sdk.close()


def test_record_restore_concept_links_cycle_safe_merge_and_cache_denial(
    tmp_path: Path, monkeypatch, caplog,
) -> None:
    """[P1/P2/P3] record-restore Concept links, cycle-safe supersession merge, #13829 denial, load warnings."""
    import logging
    from types import SimpleNamespace

    from tortoise import cache_projection as cp
    from tortoise.concept_cache import (
        DEFAULT_TOPIC_SCHEME_ID,
        DEFAULT_TOPIC_SCHEME_SLUG,
        ConceptCache,
    )
    from tortoise.ids import deterministic_concept_id
    from tortoise.projection import FalkorProjection, _live_write_scope
    from tortoise.sdk import TortoiseSDK

    # 1. [P1] rebuild_from_record translates public.relation Concept->Concept rows for _fold_concept_linked.
    c_parent = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "rec-parent")
    c_child = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "rec-child")
    c_peer = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "rec-peer")
    c_exact = deterministic_concept_id(DEFAULT_TOPIC_SCHEME_SLUG, "rec-exact")
    concepts = [
        {"id": cid, "node_key": cid, "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
         "slug": slug, "pref_label": label, "alt_labels": [], "definition": None,
         "status": "live", "origin": "runtime", "pack_id": None, "behavior": {},
         "superseded_by": None, "props": {}}
        for cid, slug, label in (
            (c_parent, "rec-parent", "Rec Parent"),
            (c_child, "rec-child", "Rec Child"),
            (c_peer, "rec-peer", "Rec Peer"),
            (c_exact, "rec-exact", "Rec Exact"),
        )
    ]
    fake_tables = {
        "point": [], "object": [], "subject": [], "event": [],
        "source": [], "session": [], "journal_event": [],
        "concept_scheme": [
            {"id": DEFAULT_TOPIC_SCHEME_ID, "slug": DEFAULT_TOPIC_SCHEME_SLUG,
             "role": "topic", "governance_mode": "open", "title": "Topics", "description": None},
        ],
        "concept": concepts,
        "relation": [
            {"rel_type": "BROADER", "src_label": "Concept", "src_key": c_child,
             "tgt_label": "Concept", "tgt_key": c_parent, "idx": 0, "props": {}},
            {"rel_type": "RELATED", "src_label": "Concept", "src_key": c_child,
             "tgt_label": "Concept", "tgt_key": c_peer, "idx": 0, "props": {}},
            {"rel_type": "EXACT_MATCH", "src_label": "Concept", "src_key": c_child,
             "tgt_label": "Concept", "tgt_key": c_exact, "idx": 0, "props": {}},
        ],
    }

    class _FakeCur:
        def __init__(self) -> None:
            self._rows: list = []
            self._last = ""
            self._tenant = None

        def execute(self, sql, params=None):
            self._last = sql
            if sql in cp._rp.TENANT_GUC_PROLOGUE_SQLS:
                self._tenant = params[0] if params else None
                return
            m = re.search(r"FROM public\.(\w+)", sql)
            tbl = m.group(1) if m else None
            rows = list(fake_tables.get(tbl, []))
            if tbl == "relation":
                if "src_label <> 'Concept' AND tgt_label <> 'Concept'" in sql:
                    rows = [r for r in rows if r["src_label"] != "Concept" and r["tgt_label"] != "Concept"]
                elif "src_label = 'Concept' AND tgt_label = 'Concept'" in sql:
                    rows = [r for r in rows if r["src_label"] == "Concept" or r["tgt_label"] == "Concept"]
            self._rows = rows

        def fetchall(self):
            return list(self._rows)

        def fetchone(self):
            if self._last == cp._rp.TENANT_SCOPE_SQL:
                return (self._tenant, False)
            return (self._tenant,)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    class _FakeConn(Psycopg2ConnectionDouble):
        def cursor(self):
            return _FakeCur()

    rec_view = cp.read_record_view(_FakeConn(), org_id="org-1", graph_id="graph-1")
    p_rec = FalkorProjection(path=str(tmp_path / "rec_links.db"))
    try:
        p_rec.rebuild_from_record(rec_view, confirm_destructive=True)
        for rel in ("BROADER", "RELATED", "EXACT_MATCH"):
            cnt = p_rec.g.ro_query(
                f"MATCH (a:Concept {{id:$a}})-[:{rel}]->(b:Concept) RETURN b.id",
                params={"a": c_child},
            ).result_set
            assert len(cnt) == 1, f"expected restored {rel} edge"
    finally:
        p_rec.close()

    # 2. [P2] Supersession repointing prevents transitive [:BROADER*1..16] cycles so load_from_graph never raises.
    p_cyc = FalkorProjection(path=str(tmp_path / "cycle_guard.db"))
    try:
        with _live_write_scope("test_cycle_guard"):
            p_cyc.apply({
                "type": "ConceptSchemeUpserted",
                "id": DEFAULT_TOPIC_SCHEME_ID,
                "slug": DEFAULT_TOPIC_SCHEME_SLUG,
                "role": "topic",
                "governance_mode": "open",
            })
            for cid, lbl in (
                ("cpt_surv", "Survivor"),
                ("cpt_vic", "Victim"),
                ("cpt_mid", "Middle"),
                ("cpt_safe", "SafeChild"),
                ("cpt_surv2", "Survivor2"),
                ("cpt_vic2", "Victim2"),
                ("cpt_low", "Lower"),
            ):
                p_cyc.apply({
                    "type": "ConceptCreated",
                    "id": cid,
                    "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
                    "scheme_role": "topic",
                    "scheme_slug": DEFAULT_TOPIC_SCHEME_SLUG,
                    "slug": lbl.lower(),
                    "pref_label": lbl,
                    "status": "live",
                    "origin": "runtime",
                })
            # Incoming cycle risk: survivor -> mid -> victim (repointing mid -> survivor would cycle).
            p_cyc.apply({"type": "ConceptLinked", "src_id": "cpt_surv", "rel_type": "BROADER", "tgt_id": "cpt_mid"})
            p_cyc.apply({"type": "ConceptLinked", "src_id": "cpt_mid", "rel_type": "BROADER", "tgt_id": "cpt_vic"})
            # Safe edge that MUST still repoint: safe_child -> victim => safe_child -> survivor.
            p_cyc.apply({"type": "ConceptLinked", "src_id": "cpt_safe", "rel_type": "BROADER", "tgt_id": "cpt_vic"})
            # Outgoing cycle risk: victim2 -> low -> survivor2 (repointing survivor2 -> low would cycle).
            p_cyc.apply({"type": "ConceptLinked", "src_id": "cpt_vic2", "rel_type": "BROADER", "tgt_id": "cpt_low"})
            p_cyc.apply({"type": "ConceptLinked", "src_id": "cpt_low", "rel_type": "BROADER", "tgt_id": "cpt_surv2"})

            p_cyc._fold_concept_superseded(
                {
                    "type": "ConceptSuperseded",
                    "id": "cpt_vic",
                    "superseded_by": "cpt_surv",
                    "merged_into": "cpt_surv",
                    "absorbed_alt_labels": ["Victim"],
                },
                repoint_edges=True,
            )
            p_cyc._fold_concept_superseded(
                {
                    "type": "ConceptSuperseded",
                    "id": "cpt_vic2",
                    "superseded_by": "cpt_surv2",
                    "merged_into": "cpt_surv2",
                    "absorbed_alt_labels": ["Victim2"],
                },
                repoint_edges=True,
            )
        loaded = ConceptCache.load_from_graph(p_cyc.g)
        assert "cpt_surv" in loaded.broader_parents("cpt_safe")
        assert p_cyc.g.ro_query(
            "MATCH (c:Concept)-[r:BROADER]-(:Concept) WHERE c.id IN ['cpt_vic', 'cpt_vic2'] RETURN count(r)"
        ).result_set[0][0] == 0
    finally:
        p_cyc.close()

    # 3. [P2] #13829 cache-denial on _create_point writes ZERO graph nodes/edges.
    sdk = TortoiseSDK(db_path=str(tmp_path / "denied.db"), event_log_path=str(tmp_path / "denied.jsonl"))
    try:
        orig_emit = sdk._emit_event
        monkeypatch.setattr(
            sdk,
            "_emit_event",
            lambda etype, *a, **kw: (orig_emit(etype, *a, **kw), True)[1],
        )
        monkeypatch.setattr(
            "tortoise.sdk._published_cache_fold_denial",
            lambda: SimpleNamespace(
                dimension="graph_storage",
                detail="storage cap reached",
                used=100,
                limit=50,
                estimated=False,
            ),
        )
        sdk._create_point("statement", "Cache denied claim", tags=["CacheDeniedTopic"])
        g_den = sdk._get_proj().g
        assert g_den.ro_query("MATCH (c:Concept) RETURN count(c)").result_set[0][0] == 0
        assert g_den.ro_query("MATCH (s:ConceptScheme) RETURN count(s)").result_set[0][0] == 0
        assert g_den.ro_query("MATCH (p:Point) RETURN count(p)").result_set[0][0] == 0
    finally:
        sdk.close()

    # 4. [P3] ConceptCache.load_from_graph logs warning on truncated rows instead of silent continue.
    class _MalformedGraph:
        def ro_query(self, cypher, params=None):
            if "MATCH (s:ConceptScheme)" in cypher:
                return SimpleNamespace(result_set=[("bad_scheme",)])
            if "MATCH (c:Concept)" in cypher:
                return SimpleNamespace(result_set=[("bad_concept",)])
            return SimpleNamespace(result_set=[("bad_edge",)])

    with caplog.at_level(logging.WARNING, logger="tortoise.concept_cache"):
        ConceptCache.load_from_graph(_MalformedGraph())
    assert "skipping malformed ConceptScheme row" in caplog.text
    assert "skipping malformed Concept row" in caplog.text
    assert "skipping malformed Concept relation row" in caplog.text

    # 5. [P2] skos_revision Meta node is excluded from DR exports/backups (#15782).
    from tortoise.hosted_api import _EXPORT_SKIP_META_KEYS, _is_export_skip_node

    assert "skos_revision" in _EXPORT_SKIP_META_KEYS
    assert _is_export_skip_node(["Meta"], {"key": "skos_revision"}) is True


def test_in_memory_candidates_tolerates_concurrent_vector_mutation() -> None:
    """[P2] _in_memory_candidates iterates a snapshot so concurrent vector updates never raise."""
    from tortoise.concept_cache import (
        DEFAULT_TOPIC_SCHEME_ID,
        DEFAULT_TOPIC_SCHEME_SLUG,
        ConceptCache,
    )
    from tortoise.concept_resolver import ConceptResolver

    cache = ConceptCache()
    cache.upsert_scheme(
        scheme_id=DEFAULT_TOPIC_SCHEME_ID,
        slug=DEFAULT_TOPIC_SCHEME_SLUG,
        role="topic",
        governance_mode="open",
        title="Topics",
    )
    c1 = cache.create_governed_concept(
        scheme_id=DEFAULT_TOPIC_SCHEME_ID,
        slug="alpha",
        pref_label="Alpha",
    )
    vecs: dict[str, list[float]] = {c1.id: [1.0, 0.0, 0.0]}

    class _MutatingCache:
        def __init__(self, inner: ConceptCache) -> None:
            self._inner = inner
            self._mutated = False

        def get_concept(self, cid: str):
            if not self._mutated:
                self._mutated = True
                vecs["cpt_concurrent_add"] = [0.0, 1.0, 0.0]
            return self._inner.get_concept(cid)

        def __getattr__(self, name: str):
            return getattr(self._inner, name)

    resolver = ConceptResolver(_MutatingCache(cache), in_memory_vectors=vecs)  # type: ignore[arg-type]
    hits = resolver._in_memory_candidates(
        scheme_id=DEFAULT_TOPIC_SCHEME_ID,
        query_vec=[1.0, 0.0, 0.0],
    )
    assert hits == [(c1.id, 1.0)]
    assert "cpt_concurrent_add" in vecs


def test_record_projection_supersede_cycle_prevention_and_restore_parity(tmp_path: Path) -> None:
    """[P2] record_projection ConceptSuperseded prevents inbound/outbound BROADER cycles."""
    import sqlite3

    from tortoise import cache_projection as cp
    from tortoise import record_projection as rp
    from tortoise.concept_cache import (
        DEFAULT_TOPIC_SCHEME_ID,
        DEFAULT_TOPIC_SCHEME_SLUG,
        ConceptCache,
    )
    from tortoise.projection import FalkorProjection

    events = [
        {
            "seq": 1,
            "ts": "2026-12-13T00:00:00Z",
            "type": "ConceptSchemeUpserted",
            "id": DEFAULT_TOPIC_SCHEME_ID,
            "slug": DEFAULT_TOPIC_SCHEME_SLUG,
            "role": "topic",
            "governance_mode": "open",
            "title": "Topics",
        },
        *[
            {
                "seq": idx + 2,
                "ts": "2026-12-13T00:00:00Z",
                "type": "ConceptCreated",
                "id": cid,
                "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
                "scheme_slug": DEFAULT_TOPIC_SCHEME_SLUG,
                "slug": cid,
                "pref_label": cid,
                "origin": "runtime",
            }
            for idx, cid in enumerate(
                ["cpt_s", "cpt_a", "cpt_v", "cpt_safe_c", "cpt_s2", "cpt_d", "cpt_v2", "cpt_safe_p"]
            )
        ],
        # Inbound cycle risk: cpt_s -> cpt_a -> cpt_v, merge cpt_v -> cpt_s (+ safe child).
        {"seq": 10, "ts": "2026-12-13T00:00:00Z", "type": "ConceptLinked", "src_id": "cpt_s", "rel_type": "BROADER", "tgt_id": "cpt_a"},
        {"seq": 11, "ts": "2026-12-13T00:00:00Z", "type": "ConceptLinked", "src_id": "cpt_a", "rel_type": "BROADER", "tgt_id": "cpt_v"},
        {"seq": 12, "ts": "2026-12-13T00:00:00Z", "type": "ConceptLinked", "src_id": "cpt_safe_c", "rel_type": "BROADER", "tgt_id": "cpt_v"},
        # Outbound cycle risk: cpt_v2 -> cpt_d -> cpt_s2, merge cpt_v2 -> cpt_s2 (+ safe parent).
        {"seq": 13, "ts": "2026-12-13T00:00:00Z", "type": "ConceptLinked", "src_id": "cpt_v2", "rel_type": "BROADER", "tgt_id": "cpt_d"},
        {"seq": 14, "ts": "2026-12-13T00:00:00Z", "type": "ConceptLinked", "src_id": "cpt_d", "rel_type": "BROADER", "tgt_id": "cpt_s2"},
        {"seq": 15, "ts": "2026-12-13T00:00:00Z", "type": "ConceptLinked", "src_id": "cpt_v2", "rel_type": "BROADER", "tgt_id": "cpt_safe_p"},
    ]
    sup_events = [
        {
            "seq": 16,
            "ts": "2026-12-13T00:00:01Z",
            "type": "ConceptSuperseded",
            "id": "cpt_v",
            "superseded_by": "cpt_s",
            "merged_into": "cpt_s",
            "absorbed_alt_labels": ["cpt_v"],
        },
        {
            "seq": 17,
            "ts": "2026-12-13T00:00:02Z",
            "type": "ConceptSuperseded",
            "id": "cpt_v2",
            "superseded_by": "cpt_s2",
            "merged_into": "cpt_s2",
            "absorbed_alt_labels": ["cpt_v2"],
        },
    ]

    # Verify ordering & CTE presence in mutations_for / replay_plan.
    plan_sup = rp.replay_plan(sup_events, org_id="org-1", graph_id="graph-1", position=False)
    sqls = [s.sql for s in plan_sup]
    idx_anc = next(i for i, s in enumerate(sqls) if "WITH RECURSIVE broader_anc" in s)
    idx_in_upd = next(i for i, s in enumerate(sqls) if "UPDATE public.relation SET tgt_key" in s)
    idx_desc = next(i for i, s in enumerate(sqls) if "WITH RECURSIVE broader_desc" in s)
    idx_out_upd = next(i for i, s in enumerate(sqls) if "UPDATE public.relation SET src_key" in s)
    assert idx_anc < idx_in_upd < idx_desc < idx_out_upd

    # Execute the generated broader_anc / broader_desc CTE + UPDATE SQL against SQLite and verify
    # end-to-end record_restore -> ConceptCache.load_from_graph parity.
    con = sqlite3.connect(":memory:")
    con.execute("ATTACH DATABASE ':memory:' AS public")
    con.execute(
        "CREATE TABLE public.concept (org_id TEXT, graph_id TEXT, node_key TEXT)"
    )
    con.execute(
        "CREATE TABLE public.relation ("
        "org_id TEXT, graph_id TEXT, rel_type TEXT, src_label TEXT, src_key TEXT, "
        "tgt_label TEXT, tgt_key TEXT, idx INT)"
    )
    for cid in ["cpt_s", "cpt_a", "cpt_v", "cpt_safe_c", "cpt_s2", "cpt_d", "cpt_v2", "cpt_safe_p"]:
        con.execute("INSERT INTO public.concept VALUES ('org-1', 'graph-1', ?)", (cid,))
    for ev in events:
        if ev["type"] == "ConceptLinked":
            con.execute(
                "INSERT INTO public.relation VALUES ('org-1', 'graph-1', 'BROADER', 'Concept', ?, 'Concept', ?, 0)",
                (ev["src_id"], ev["tgt_id"]),
            )
    for stmt in plan_sup:
        if "FROM public.relation" not in stmt.sql and "UPDATE public.relation" not in stmt.sql:
            continue
        # Adapt PostgreSQL alias syntax ("DELETE FROM public.relation r ... r.col") to SQLite.
        s_sql = stmt.sql.replace("%s", "?")
        s_sql = s_sql.replace("DELETE FROM public.relation r WHERE ", "DELETE FROM public.relation WHERE ")
        s_sql = re.sub(r"\br\.([a-z_]+)", r"public.relation.\1", s_sql)
        con.execute(s_sql, stmt.params)

    rel_rows = [
        {"rel_type": r[0], "src_label": "Concept", "src_key": r[1], "tgt_label": "Concept", "tgt_key": r[2], "idx": 0, "props": {}}
        for r in con.execute(
            "SELECT rel_type, src_key, tgt_key FROM public.relation ORDER BY src_key, tgt_key"
        ).fetchall()
    ]
    con.close()
    assert {(r["src_key"], r["tgt_key"]) for r in rel_rows} == {
        ("cpt_s", "cpt_a"),
        ("cpt_safe_c", "cpt_s"),
        ("cpt_d", "cpt_s2"),
        ("cpt_s2", "cpt_safe_p"),
    }

    concepts = [
        {
            "id": cid,
            "node_key": cid,
            "scheme_id": DEFAULT_TOPIC_SCHEME_ID,
            "slug": cid,
            "pref_label": cid,
            "alt_labels": [],
            "definition": None,
            "status": "superseded" if cid in {"cpt_v", "cpt_v2"} else "live",
            "origin": "runtime",
            "pack_id": None,
            "behavior": {},
            "superseded_by": "cpt_s" if cid == "cpt_v" else ("cpt_s2" if cid == "cpt_v2" else None),
            "props": {},
        }
        for cid in ["cpt_s", "cpt_a", "cpt_v", "cpt_safe_c", "cpt_s2", "cpt_d", "cpt_v2", "cpt_safe_p"]
    ]
    fake_tables = {
        "point": [], "object": [], "subject": [], "event": [],
        "source": [], "session": [], "journal_event": [],
        "concept_scheme": [
            {
                "id": DEFAULT_TOPIC_SCHEME_ID,
                "slug": DEFAULT_TOPIC_SCHEME_SLUG,
                "role": "topic",
                "governance_mode": "open",
                "title": "Topics",
                "description": None,
            }
        ],
        "concept": concepts,
        "relation": rel_rows,
    }

    class _FakeCur:
        def __init__(self) -> None:
            self._rows: list = []
            self._last = ""
            self._tenant = None

        def execute(self, sql, params=None):
            self._last = sql
            if sql in cp._rp.TENANT_GUC_PROLOGUE_SQLS:
                self._tenant = params[0] if params else None
                return
            m = re.search(r"FROM public\.(\w+)", sql)
            tbl = m.group(1) if m else None
            rows = list(fake_tables.get(tbl, []))
            if tbl == "relation":
                if "src_label <> 'Concept' AND tgt_label <> 'Concept'" in sql:
                    rows = [r for r in rows if r["src_label"] != "Concept" and r["tgt_label"] != "Concept"]
                elif "src_label = 'Concept' AND tgt_label = 'Concept'" in sql:
                    rows = [r for r in rows if r["src_label"] == "Concept" or r["tgt_label"] == "Concept"]
            self._rows = rows

        def fetchall(self):
            return list(self._rows)

        def fetchone(self):
            if self._last == cp._rp.TENANT_SCOPE_SQL:
                return (self._tenant, False)
            return (self._tenant,)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    class _FakeConn(Psycopg2ConnectionDouble):
        def cursor(self):
            return _FakeCur()

    rec_view = cp.read_record_view(_FakeConn(), org_id="org-1", graph_id="graph-1")
    p_rec = FalkorProjection(path=str(tmp_path / "rec_cycle_parity.db"))
    try:
        p_rec.rebuild_from_record(rec_view, confirm_destructive=True)
        loaded = ConceptCache.load_from_graph(p_rec.g)
        assert "cpt_s" in loaded.broader_parents("cpt_safe_c")
        assert "cpt_safe_p" in loaded.broader_parents("cpt_s2")
    finally:
        p_rec.close()


def test_create_point_resolves_tags_outside_claim_write_lock_and_dreamer_init(
    tmp_path: Path, monkeypatch,
) -> None:
    """[P2/P3] _create_point resolves tags outside claim_write_lock; Dreamer init sets _last_topic_consolidation."""
    import threading

    from tortoise.dedup_service import claim_write_lock
    from tortoise.sdk import TortoiseSDK, _content_hash

    sdk = TortoiseSDK(
        db_path=str(tmp_path / "lock_order.db"),
        event_log_path=str(tmp_path / "lock_order.jsonl"),
    )
    try:
        # [P3] Dreamer.__init__ initializes _last_topic_consolidation to {} before first dream_all().
        assert sdk._get_dreamer()._last_topic_consolidation == {}

        content = "Claim resolving tags before write lock"
        identity = _content_hash(content)
        graph_name = str(getattr(sdk, "_graph_name", "") or "")
        orig_resolve = sdk._resolve_tags_for_sync
        probe = {"calls": 0, "acquired": False, "error": None}

        def _wrapped_resolve(proj, tags, *, allow_llm=True):
            probe["calls"] += 1

            def _try_acquire() -> None:
                try:
                    with claim_write_lock(graph_name, "statement", identity):
                        probe["acquired"] = True
                except BaseException as exc:  # pragma: no cover - asserted below
                    probe["error"] = exc

            t = threading.Thread(target=_try_acquire)
            t.start()
            t.join(timeout=2.0)
            assert not t.is_alive(), "claim_write_lock was held while _resolve_tags_for_sync ran"
            return orig_resolve(proj, tags, allow_llm=allow_llm)

        monkeypatch.setattr(sdk, "_resolve_tags_for_sync", _wrapped_resolve)
        pt = sdk._create_point("statement", content, tags=["alpha"])
        assert probe["calls"] == 1
        assert probe["error"] is None
        assert probe["acquired"] is True
        tagged = sdk._get_proj().g.ro_query(
            "MATCH (p:Point {id:$pid})-[:TAGGED]->(c:Concept {prefLabel:'alpha'}) RETURN count(c)",
            params={"pid": pt["id"]},
        ).result_set
        assert tagged[0][0] == 1
    finally:
        sdk.close()
