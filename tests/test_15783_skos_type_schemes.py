"""#15783 — #15705 Phase 3: unify all core & pack kinds onto SKOS Type Schemes.

Covers the Phase 3 behavior contract end-to-end:
1. All 6 Type Schemes (`core:objectTypes`, `core:subjectTypes`, `core:pointTypes`,
   `core:eventTypes`, `core:sourceTypes`, `core:documentGenres`) + Core + all 7
   shipped packs seeded deterministically, implementing all 10 owner-approved
   hierarchy rulings + `core:budget` (with `altLabels`) + `core:spec`.
2. `"deprecated"` lifecycle status in `ConceptCache.VALID_CONCEPT_STATUSES`,
   `core:tag` & 8 legacy `pointKinds` seeded `deprecated` while `core:statement` is
   `live`, excluded by default from active extraction/menus (`include_deprecated=False`)
   and included for legacy read/replay compat (`include_deprecated=True`).
3. Dual YAML compiler (`ontology.concepts:` + legacy YAML) and `BehaviorConflictError`
   guard across multi-parent `BROADER` inheritance.
4. `PackRegistry` integration (`concept_cache`, `expand_kind`, `read_filter_kinds`)
   and `StatusFoldIndex` Concept-ID dispatch + upward `BROADER` inheritance +
   collision isolation across packs sharing bare kind names.
5. `effective_value_fields` and `source_credibility.resolve_tier` Concept-ID
   inheritance (preserving `#398` `agentSession` guard).
6. `value_extractor.compile_kind_index_spec` (`altLabels`, deprecated exclusion,
   `#15715` kindDef-less kNN suppression for `dev:api` under `product-strategy:interface`).
7. FalkorDB `apply()` vs `rebuild_all()` parity + `HAS_KIND`/`HAS_GENRE` dual-write
   + `core:other` fallback + `EntityKindSet` + Postgres `record_projection` parity.
"""
from __future__ import annotations

import os
import sys
import tempfile
from operator import methodcaller
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from tortoise import record_projection as rp  # noqa: E402
from tortoise.concept_cache import (  # noqa: E402
    VALID_CONCEPT_STATUSES,
    BehaviorConflictError,
    ConceptCache,
)
from tortoise.ids import (  # noqa: E402
    deterministic_concept_id,
    deterministic_scheme_id,
)
from tortoise.kind_layers import resolve_layer_kind_concept  # noqa: E402
from tortoise.log import EventLog  # noqa: E402
from tortoise.pack_registry import (  # noqa: E402
    PackManifest,
    PackRegistry,
    default_packs_dir,
)
from tortoise.pack_values import effective_value_fields  # noqa: E402
from tortoise.projection import FalkorProjection  # noqa: E402
from tortoise.sdk import TortoiseSDK  # noqa: E402
from tortoise.skos_kind_resolver import (  # noqa: E402
    ALL_TYPE_SCHEME_SLUGS,
    CORE_OTHER_CONCEPT_ID,
    SCHEME_IDS,
    resolve_kind_concept_id,
)
from tortoise.skos_type_seeder import (  # noqa: E402
    build_type_scheme_seed_events,
    compile_manifest_ontology,
    get_default_concept_cache,
    seed_concept_cache,
    seed_type_schemes_to_store,
)
from tortoise.source_credibility import resolve_tier  # noqa: E402
from tortoise.status_folds import build_status_fold_index  # noqa: E402
from tortoise.value_extractor import compile_kind_index_spec  # noqa: E402


def _cid(scheme_slug: str, slug: str) -> str:
    return deterministic_concept_id(scheme_slug, slug)


def _broader_ids(cache: ConceptCache, scheme_slug: str, slug: str) -> set[str]:
    return set(cache.broader_parents(_cid(scheme_slug, slug)))


def _narrower_ids(cache: ConceptCache, scheme_slug: str, slug: str) -> set[str]:
    return set(cache.narrower_children(_cid(scheme_slug, slug)))


def test_type_schemes_seeded_and_all_10_owner_rulings_applied() -> None:
    cache = get_default_concept_cache()
    # All 6 Type Schemes exist with canonical cs_* IDs
    for slug in ALL_TYPE_SCHEME_SLUGS:
        sid = SCHEME_IDS[slug]
        assert sid == deterministic_scheme_id(slug)
        assert cache.get_scheme(sid) is not None, f"Missing scheme {slug}"

    obj = "core:objectTypes"
    subj = "core:subjectTypes"
    pt = "core:pointTypes"
    doc = "core:documentGenres"

    # Ruling 1: Problem <- bug, technicalDebt, customerProblem; incident & risk -> Object
    problem_narrower = _narrower_ids(cache, obj, "core:Problem")
    for child in ("dev:bug", "dev:technicalDebt", "product-strategy:customerProblem"):
        assert _cid(obj, child) in problem_narrower
    assert _cid(obj, "core:Object") in _broader_ids(cache, obj, "dev:incident")
    assert _cid(obj, "dev:incident") not in problem_narrower
    # #16871: `risk` is promoted to a core:objectTypes concept directly under
    # core:Object, and `dev:risk` survives only as a read alias.
    assert _cid(obj, "core:Object") in _broader_ids(cache, obj, "core:risk")
    assert _cid(obj, "core:risk") not in problem_narrower
    assert cache.get_concept(_cid(obj, "dev:risk")) is None
    assert resolve_kind_concept_id("dev:risk", table="object") == _cid(obj, "core:risk")
    for risk_label in ("risk", "dev:risk", "threat", "hazard"):
        hits = cache.resolve_by_label(risk_label, scheme_id=SCHEME_IDS[obj])
        assert hits and hits[0].id == _cid(obj, "core:risk"), risk_label

    # Ruling 2: feature & requirement detached under Object; condition -> requirement;
    # core:rule promoted to core:objectTypes directly under core:Object (RELATED <-> core:standard, #14936)
    for detached in ("product-strategy:feature", "product-strategy:requirement"):
        assert _cid(obj, "core:Object") in _broader_ids(cache, obj, detached)
    assert _cid(obj, "product-strategy:requirement") in _broader_ids(
        cache, obj, "venture:condition"
    )
    assert _cid(obj, "core:Object") in _broader_ids(cache, obj, "core:rule")
    assert _cid(obj, "core:standard") not in _broader_ids(cache, obj, "core:rule")
    assert _cid(obj, "core:standard") in set(cache._related.get(_cid(obj, "core:rule"), ()))
    for rule_label in ("rule", "agent-ops:rule", "policy", "principle"):
        hits = cache.resolve_by_label(rule_label, scheme_id=SCHEME_IDS[obj])
        assert hits and hits[0].id == _cid(obj, "core:rule")
    assert cache.get_concept(_cid(obj, "agent-ops:rule")) is None
    assert resolve_kind_concept_id("agent-ops:rule", table="object") == _cid(obj, "core:rule")

    # Ruling 3: customer & competitor in core:subjectTypes under core:Subject; audience RELATED customerSegment
    subj_narrower = _narrower_ids(cache, subj, "core:Subject")
    for sk in ("product-strategy:customer", "product-strategy:competitor"):
        assert _cid(subj, sk) in subj_narrower
        assert cache.get_concept(_cid(subj, sk)).scheme_id == SCHEME_IDS[subj]
    rel_ids = set(cache._related.get(_cid(obj, "marketing:audience"), ()))
    assert _cid(obj, "product-strategy:customerSegment") in rel_ids

    # Ruling 4: Project, WorkItem, sprint
    proj_narrower = _narrower_ids(cache, obj, "core:Project")
    for ch in ("dev:epic", "venture:program", "marketing:campaign"):
        assert _cid(obj, ch) in proj_narrower
    wi_narrower = _narrower_ids(cache, obj, "core:WorkItem")
    for ch in (
        "dev:issue",
        "dev:pullRequest",
        "pm:card",
        "marketing:content",
        "venture:actionItem",
    ):
        assert _cid(obj, ch) in wi_narrower
    # #16665: `pm:card` is the declared supertype of `pm:issue`, so `pm:issue`
    # is a direct narrower of `pm:card` (not a WorkItem sibling) and still
    # reaches WorkItem transitively through `expand_kind`.
    assert _cid(obj, "pm:issue") in _narrower_ids(cache, obj, "pm:card")
    assert _cid(obj, "pm:issue") not in wi_narrower
    exact_ids = cache._exact_match_closure({_cid(obj, "dev:issue")})
    assert _cid(obj, "pm:issue") in exact_ids
    # #16665: capability is under core:Object, not the nil fallback bucket.
    assert _cid(obj, "core:Object") in _broader_ids(
        cache, obj, "product-strategy:capability")
    assert _cid(obj, "core:other") not in _broader_ids(
        cache, obj, "product-strategy:capability")
    assert _cid(obj, "core:Object") in _broader_ids(cache, obj, "pm:sprint")

    # Ruling 5: api -> interface; software -> component; database -> infrastructure; code -> Object
    assert _cid(obj, "product-strategy:interface") in _broader_ids(cache, obj, "dev:api")
    assert _cid(obj, "product-strategy:component") in _broader_ids(cache, obj, "dev:software")
    assert _cid(obj, "dev:infrastructure") in _broader_ids(cache, obj, "dev:database")
    assert _cid(obj, "core:Object") in _broader_ids(cache, obj, "dev:code")

    # Ruling 6: agreement <- fundingAgreement, mandate; investment/tranche/asset -> Object
    agr_narrower = _narrower_ids(cache, obj, "core:agreement")
    assert _cid(obj, "venture:fundingAgreement") in agr_narrower
    assert _cid(obj, "portfolio:mandate") in agr_narrower
    for sib in ("venture:investment", "venture:tranche", "venture:asset"):
        assert _cid(obj, "core:Object") in _broader_ids(cache, obj, sib)

    # Ruling 7: documentGenres + core:spec (exact directional broader/narrower assertions)
    assert _cid(doc, "dev:runbook") in _broader_ids(cache, doc, "dev:deployRunbook")
    assert _broader_ids(cache, doc, "dev:deployRunbook") == {_cid(doc, "dev:runbook")}
    assert _cid(doc, "dev:deployRunbook") in _narrower_ids(cache, doc, "dev:runbook")
    for rootless_genre in (
        "dev:runbook",
        "marketing:contentCalendar",
        "marketing:performanceReport",
        "marketing:brandGuide",
    ):
        assert _broader_ids(cache, doc, rootless_genre) == set(), (
            f"{rootless_genre} must remain rootless (broader=[])"
        )
    reg = PackRegistry(default_packs_dir())
    reg.load_all()
    assert reg.read_filter_kinds("Document") == ["Document", "core:Document"]
    assert _cid(doc, "core:research") in _broader_ids(cache, doc, "product-strategy:marketResearch")
    assert _cid(doc, "core:research") in _broader_ids(cache, doc, "product-strategy:competitiveAnalysis")
    assert _cid(doc, "core:brief") in _broader_ids(cache, doc, "marketing:contentBrief")
    spec_narrower = _narrower_ids(cache, doc, "core:spec")
    for sp_kind in (
        "product-strategy:productSpec",
        "product-strategy:featureSpec",
        "dev:apiSpec",
        "dev:architectureDoc",
    ):
        assert _cid(doc, sp_kind) in spec_narrower

    # Ruling 8: theme & keyword stay in objectTypes; core:tag retired (deprecated)
    assert cache.get_concept(_cid(obj, "dev:theme")) is not None
    assert cache.get_concept(_cid(obj, "marketing:keyword")) is not None
    tag = cache.get_concept(_cid(obj, "core:tag"))
    assert tag is not None and tag.status == "deprecated"

    # Ruling 9: core:statement live; 8 legacy pointKinds deprecated
    stmt = cache.get_concept(_cid(pt, "core:statement"))
    assert stmt is not None and stmt.status == "live"
    for legacy_pt in (
        "vision",
        "goal",
        "plan",
        "strategy",
        "target",
        "decision",
        "observation",
        "hypothesis",
    ):
        c = cache.get_concept(_cid(pt, f"core:{legacy_pt}"))
        assert c is not None and c.status == "deprecated"

    # Scope addition: core:budget with altLabels
    budget = cache.get_concept(_cid(obj, "core:budget"))
    assert budget is not None and budget.status == "live"
    assert _cid(obj, "core:Object") in _broader_ids(cache, obj, "core:budget")
    for label in ("spending envelope", "budget envelope", "cost budget"):
        resolved = cache.resolve_by_label(label, scheme_id=SCHEME_IDS[obj])
        assert resolved and resolved[0].id == budget.id

    # Unknown kind resolves to core:other via resolve_kind_or_other & skos_kind_resolver
    fallback = cache.resolve_kind_or_other("nonexistentKindXYZ", scheme_id=SCHEME_IDS[obj])
    assert fallback is not None and fallback.id == CORE_OTHER_CONCEPT_ID
    assert resolve_kind_concept_id("completelyUnknownKind", table="object") == CORE_OTHER_CONCEPT_ID


def test_deprecated_status_exclusion_and_legacy_reads() -> None:
    assert "deprecated" in VALID_CONCEPT_STATUSES
    cache = get_default_concept_cache()
    obj_scheme = SCHEME_IDS["core:objectTypes"]
    pt_scheme = SCHEME_IDS["core:pointTypes"]

    # Active extraction / prompt views exclude deprecated concepts by default
    assert all(c.status != "deprecated" for c in cache.concepts_in_scheme(obj_scheme))
    assert all(c.status != "deprecated" for c in cache.concepts_in_scheme(pt_scheme))
    assert not cache.resolve_by_label("tag", scheme_id=obj_scheme, include_deprecated=False)
    assert not cache.resolve_by_label("vision", scheme_id=pt_scheme, include_deprecated=False)

    # Legacy read/replay path includes deprecated when include_deprecated=True
    assert any(
        c.id == _cid("core:objectTypes", "core:tag")
        for c in cache.concepts_in_scheme(obj_scheme, include_deprecated=True)
    )
    assert any(
        c.id == _cid("core:pointTypes", "core:vision")
        for c in cache.resolve_by_label("vision", scheme_id=pt_scheme, include_deprecated=True)
    )


def test_dual_yaml_compiler_and_behavior_conflict_guard() -> None:
    # Native ontology.concepts compilation with bare sibling broader & cross-scheme links
    native_manifest = {
        "namespace": "custom",
        "ontology": {
            "concepts": {
                "objectTypes": [
                    {
                        "slug": "custom:feature",
                        "prefLabel": "Feature",
                        "broader": ["core:Object"],
                    },
                    {
                        "slug": "custom:widget",
                        "prefLabel": "Widget",
                        "altLabels": ["gizmo"],
                        "broader": ["feature", "customer", "agent-ops:rule"],
                        "related": ["product-strategy:customer"],
                        "exactMatch": ["pm:issue"],
                        "behavior": {"values": [{"key": "price", "type": "number"}]},
                    },
                ]
            }
        },
    }
    specs = compile_manifest_ontology(native_manifest)
    widget_spec = specs[("core:objectTypes", "custom:widget")]
    assert "gizmo" in widget_spec.alt_labels
    assert ("core:objectTypes", "custom:feature") in widget_spec.broader
    assert ("core:subjectTypes", "product-strategy:customer") in widget_spec.broader
    assert ("core:objectTypes", "core:rule") in widget_spec.broader
    assert ("core:subjectTypes", "product-strategy:customer") in widget_spec.related
    assert ("core:objectTypes", "pm:issue") in widget_spec.exact_match
    assert widget_spec.behavior == {"values": [{"key": "price", "type": "number"}]}

    # A local parent shadows the global customer alias in either declaration order.
    for kinds in (["vip", "customer"], ["customer", "vip"]):
        local = compile_manifest_ontology({
            "namespace": "acme",
            "ontology": {"objectKinds": kinds, "subclassOf": {"vip": "customer"}},
        })
        assert local[("core:objectTypes", "acme:vip")].broader == [
            ("core:objectTypes", "acme:customer"),
        ]

    for kinds in (["vip", "client"], ["client", "vip"]):
        chain = compile_manifest_ontology({
            "namespace": "acme",
            "ontology": {
                "objectKinds": kinds,
                "subclassOf": {"vip": "client", "client": "customer"},
                "concepts": {"objectTypes": [{"slug": "offer", "related": ["vip"]}]},
            },
        })
        vip = ("core:subjectTypes", "acme:vip")
        client = ("core:subjectTypes", "acme:client")
        assert chain[("core:objectTypes", "acme:offer")].related == [vip]
        assert chain[vip].broader == [client]
        assert chain[client].broader == [("core:subjectTypes", "product-strategy:customer")]

    # Multi-parent conflicting behavior raises BehaviorConflictError
    cache = ConceptCache()
    scheme_id = SCHEME_IDS["core:objectTypes"]
    cache.apply_event({
        "type": "ConceptSchemeCreated",
        "id": scheme_id,
        "slug": "core:objectTypes",
        "title": "Object Types",
        "role": "kind",
        "governance_mode": "open",
        "origin": "core",
    })
    for slug, bhv in (
        ("p:a", {"statuses": ["open", "closed"]}),
        ("p:b", {"statuses": ["queued", "done"]}),
        ("p:child", {}),
    ):
        cache.apply_event({
            "type": "ConceptCreated",
            "id": _cid("core:objectTypes", slug),
            "scheme_id": scheme_id,
            "slug": slug,
            "pref_label": slug,
            "origin": "pack",
            "status": "live",
            "behavior": bhv,
        })
    for parent in ("p:a", "p:b"):
        cache.apply_event({
            "type": "ConceptLinked",
            "src_id": _cid("core:objectTypes", "p:child"),
            "tgt_id": _cid("core:objectTypes", parent),
            "rel_type": "BROADER",
        })
    with pytest.raises(BehaviorConflictError):
        cache.effective_behavior(_cid("core:objectTypes", "p:child"))


def test_pack_registry_uses_concept_cache_for_expansion_and_filters() -> None:
    reg = PackRegistry(default_packs_dir())
    reg.load_all()
    assert reg.concept_cache is not None
    expanded_problem = set(reg.expand_kind("Problem"))
    assert {"dev:bug", "dev:technicalDebt", "product-strategy:customerProblem"}.issubset(expanded_problem)
    assert "dev:incident" not in expanded_problem
    assert "dev:risk" not in expanded_problem
    assert "core:risk" not in expanded_problem

    filter_problem = set(reg.read_filter_kinds("Problem"))
    assert {"dev:bug", "dev:technicalDebt", "product-strategy:customerProblem"}.issubset(filter_problem)
    assert "dev:incident" not in filter_problem

    filter_subj = set(reg.read_filter_kinds("Subject"))
    assert {"product-strategy:customer", "product-strategy:competitor"}.issubset(filter_subj)

    # Ruling 7 + #15783: genres expand within core:documentGenres without leaking into Document
    from tortoise.pack_registry import CANONICAL_DOCUMENT_KINDS

    doc_expanded = set(reg.expand_kind("Document"))
    assert not ((set(CANONICAL_DOCUMENT_KINDS) - {"Document"}) & doc_expanded)
    assert not ((set(CANONICAL_DOCUMENT_KINDS) - {"Document"}) & set(reg.read_filter_kinds("Document")))
    assert {"research", "core:research", "product-strategy:marketResearch",
            "product-strategy:competitiveAnalysis"} <= set(reg.expand_kind("research"))
    assert {"spec", "core:spec", "product-strategy:productSpec", "product-strategy:featureSpec",
            "dev:apiSpec", "dev:architectureDoc"} <= set(reg.expand_kind("spec"))
    assert {"brief", "core:brief", "marketing:contentBrief"} <= set(reg.expand_kind("brief"))
    assert {"dev:runbook", "dev:deployRunbook"} <= set(reg.expand_kind("dev:runbook"))


def test_status_fold_concept_id_inheritance_and_no_bare_collision() -> None:
    cache = seed_concept_cache()
    # Add venture:grantTranche BROADER -> venture:tranche (which declares a pipeline)
    obj_scheme = SCHEME_IDS["core:objectTypes"]
    grant_tranche_id = _cid("core:objectTypes", "venture:grantTranche")
    tranche_id = _cid("core:objectTypes", "venture:tranche")
    cache.apply_event({
        "type": "ConceptCreated",
        "id": grant_tranche_id,
        "scheme_id": obj_scheme,
        "slug": "venture:grantTranche",
        "pref_label": "grantTranche",
        "alt_labels": ["venture:grantTranche", "grantTranche"],
        "origin": "pack",
        "pack_id": "venture",
        "status": "live",
        "behavior": {},
    })
    cache.apply_event({
        "type": "ConceptLinked",
        "src_id": grant_tranche_id,
        "tgt_id": tranche_id,
        "rel_type": "BROADER",
    })

    # Add two packs that declare the same bare kind name `ticket` with disjoint pipelines
    p_alpha = PackManifest(
        namespace="alpha",
        name="Alpha",
        version="1.0.0",
        tier="starter",
        description="Alpha test pack",
        path=Path("/tmp/alpha"),
        object_kinds={"ticket"},
        kind_defs={
            "ticket": {
                "statuses": ["alpha_new", "alpha_done"],
                "folds": [{"event": "AlphaClosed", "status": "alpha_done"}],
            }
        },
    )
    p_beta = PackManifest(
        namespace="beta",
        name="Beta",
        version="1.0.0",
        tier="starter",
        description="Beta test pack",
        path=Path("/tmp/beta"),
        object_kinds={"ticket"},
        kind_defs={
            "ticket": {
                "statuses": ["beta_open", "beta_closed"],
                "folds": [{"event": "BetaResolved", "status": "beta_closed"}],
            }
        },
    )
    base_reg = PackRegistry(default_packs_dir())
    base_reg.load_all()
    # Build index including shipped packs + custom grantTranche inheriting pipeline from venture:tranche
    idx = build_status_fold_index(base_reg.packs, concept_cache=cache)
    assert tranche_id in idx.pipelines_by_concept
    assert grant_tranche_id in idx.pipelines_by_concept
    assert idx.pipeline_for("venture:grantTranche", kind_concept_id=grant_tranche_id) == idx.pipeline_for("venture:tranche", kind_concept_id=tranche_id)
    assert idx.statuses_for("venture:grantTranche", kind_concept_id=grant_tranche_id) == idx.statuses_for("venture:tranche", kind_concept_id=tranche_id)
    assert grant_tranche_id in idx.owns_concept_ids

    colliding_cache = ConceptCache()
    colliding_cache.apply_event({
        "type": "ConceptSchemeCreated",
        "id": obj_scheme,
        "slug": "core:objectTypes",
        "title": "Object Types",
        "role": "kind",
        "governance_mode": "open",
        "origin": "core",
    })
    alpha_cid = _cid("core:objectTypes", "alpha:ticket")
    beta_cid = _cid("core:objectTypes", "beta:ticket")
    for cid, ns, st, ev_name, end_st in (
        (alpha_cid, "alpha", ["alpha_new", "alpha_done"], "AlphaClosed", "alpha_done"),
        (beta_cid, "beta", ["beta_open", "beta_closed"], "BetaResolved", "beta_closed"),
    ):
        colliding_cache.apply_event({
            "type": "ConceptCreated",
            "id": cid,
            "scheme_id": obj_scheme,
            "slug": f"{ns}:ticket",
            "pref_label": "ticket",
            "alt_labels": [f"{ns}:ticket", "ticket"],
            "origin": "pack",
            "pack_id": ns,
            "status": "live",
            "behavior": {"statuses": st, "folds": [{"event": ev_name, "status": end_st}]},
        })
    c_idx = build_status_fold_index(
        {"alpha": p_alpha, "beta": p_beta},
        concept_cache=colliding_cache,
    )
    assert c_idx.statuses_for("alpha:ticket", kind_concept_id=alpha_cid) == ("alpha_new", "alpha_done")
    assert c_idx.statuses_for("beta:ticket", kind_concept_id=beta_cid) == ("beta_open", "beta_closed")
    assert [f.status for f in c_idx.folds_for_event("AlphaClosed", kind_concept_id=alpha_cid)] == ["alpha_done"]
    assert c_idx.folds_for_event("AlphaClosed", kind_concept_id=beta_cid) == []


def test_value_fields_and_source_credibility_inherit_via_concept_cache() -> None:
    cache = seed_concept_cache()
    obj_scheme = SCHEME_IDS["core:objectTypes"]
    src_scheme = SCHEME_IDS["core:sourceTypes"]

    # effective_value_fields inherits parent valueFields across BROADER
    sec_cap_id = _cid("core:objectTypes", "portfolio:sectorCap")
    alloc_id = _cid("core:objectTypes", "portfolio:allocationTarget")
    cache.apply_event({
        "type": "ConceptCreated",
        "id": sec_cap_id,
        "scheme_id": obj_scheme,
        "slug": "portfolio:sectorCap",
        "pref_label": "sectorCap",
        "origin": "pack",
        "status": "live",
        "behavior": {},
    })
    cache.apply_event({
        "type": "ConceptLinked",
        "src_id": sec_cap_id,
        "tgt_id": alloc_id,
        "rel_type": "BROADER",
    })
    parent_fields = effective_value_fields(
        "allocationTarget", concept_cache=cache, concept_id=alloc_id
    )
    inherited = effective_value_fields(
        "sectorCap", concept_cache=cache, concept_id=sec_cap_id
    )
    assert inherited == parent_fields and len(inherited) > 0

    # source_credibility inherits credibilityTier while preserving #398 agentSession low guard
    parent_src = _cid("core:sourceTypes", "pack:curatedSource")
    child_src = _cid("core:sourceTypes", "pack:childCuratedSource")
    cache.apply_event({
        "type": "ConceptCreated",
        "id": parent_src,
        "scheme_id": src_scheme,
        "slug": "pack:curatedSource",
        "pref_label": "curatedSource",
        "origin": "pack",
        "status": "live",
        "behavior": {"credibilityTier": "T1"},
    })
    cache.apply_event({
        "type": "ConceptCreated",
        "id": child_src,
        "scheme_id": src_scheme,
        "slug": "pack:childCuratedSource",
        "pref_label": "childCuratedSource",
        "origin": "pack",
        "status": "live",
        "behavior": {},
    })
    cache.apply_event({
        "type": "ConceptLinked",
        "src_id": child_src,
        "tgt_id": parent_src,
        "rel_type": "BROADER",
    })
    assert resolve_tier(None, "childCuratedSource", concept_cache=cache, kind_concept_id=child_src) == "T1"
    # #398 invariant preserved: agentSession resolves neutral even with ConceptCache inheritance
    assert resolve_tier(
        None,
        "agentSession",
        concept_cache=cache,
        kind_concept_id=child_src,
    ) is None


def test_value_extractor_alt_labels_deprecated_filter_and_15715(tmp_path: Path) -> None:
    spec = compile_kind_index_spec()
    assert "core:tag" not in spec
    assert spec["core:plan"]["section"] == "objects"
    assert spec["core:decision"]["section"] == "events"
    assert "core:budget" in spec
    assert "spending envelope" in spec["core:budget"]["text"].lower()
    assert "spending envelope" in spec["core:budget"]["synonyms"]
    # #15715 suppression: dev:api suppressed in favor of product-strategy:interface,
    # while active subtypes dev:software and dev:database stay in the spec.
    assert "product-strategy:interface" in spec
    assert "dev:api" not in spec
    assert "dev:software" in spec
    assert "dev:database" in spec
    # Deprecated pack concepts are excluded from active kNN extraction
    pack_dir = tmp_path / "packs"
    custom_dir = pack_dir / "custom"
    custom_dir.mkdir(parents=True)
    (custom_dir / "manifest.yaml").write_text(
        "namespace: custom\nname: Custom\nversion: 0.1.0\ntier: free\n"
        "description: Custom\n"
        "ontology:\n"
        "  extends: core\n"
        "  objectKinds: [legacyKind, activeKind]\n"
        "  subclassOf:\n"
        "    legacyKind: Object\n"
        "    activeKind: Object\n"
        "  concepts:\n"
        "    - slug: custom:legacyKind\n"
        "      status: deprecated\n"
        "    - slug: custom:activeKind\n"
        "      altLabels: [live syn]\n",
        encoding="utf-8",
    )
    from tortoise.value_extractor import _clear_kind_spec_cache

    _clear_kind_spec_cache()
    try:
        custom_spec = compile_kind_index_spec(packs_dir=pack_dir)
        assert "custom:activeKind" in custom_spec
        assert "live syn" in custom_spec["custom:activeKind"]["synonyms"]
        assert "custom:legacyKind" not in custom_spec
    finally:
        _clear_kind_spec_cache()
    # Kind layer mapping uses ConceptCache for canonical ID resolution
    resolved = resolve_layer_kind_concept("budget", layer="semantic")
    assert resolved == _cid("core:objectTypes", "core:budget")


def test_falkor_projection_dual_write_parity_and_record_projection() -> None:
    db_dir = tempfile.mkdtemp(prefix="tortoise_15783_fk_")
    log_path = os.path.join(db_dir, "events.jsonl")
    log = EventLog(log_path)
    proj = FalkorProjection(os.path.join(db_dir, "g.db"), graph_name="test")

    seed_summary = seed_type_schemes_to_store(projection=proj, journal=log)
    assert seed_summary["schemes"] == len(ALL_TYPE_SCHEME_SLUGS)

    events = [
        {
            "type": "ObjectRegistered",
            "id": "obj_1",
            "name": "Payment Latency Bug",
            "objectKind": "bug",
            "summary": "p99 spike",
        },
        {
            "type": "ObjectRegistered",
            "id": "obj_unknown",
            "name": "Mystery Item",
            "objectKind": "mysteryUnmappedKind",
        },
        {
            "type": "SubjectAdded",
            "id": "subj_1",
            "name": "Acme Corp",
            "subjectKind": "customer",
        },
        {
            "type": "PointAdded",
            "id": "pt_1",
            "point": {
                "id": "pt_1",
                "content": "P99 latency must stay below 150ms",
                "pointKind": "statement",
            },
            "aboutEntityIds": ["obj_1"],
        },
        {
            "type": "EventRecorded",
            "id": "evt_1",
            "event": {
                "id": "evt_1",
                "eventId": "evt_1",
                "eventKind": "deployment",
                "summary": "Deployed v2",
                "startedAt": "2026-12-12T10:00:00Z",
            },
        },
        {
            "type": "SourceCreated",
            "id": "src_1",
            "url": "https://example.com/rfc",
            "sourceKind": "document",
            "documentKind": "apiSpec",
            "title": "API Spec",
        },
        {
            "type": "EntityKindSet",
            "entityId": "obj_unknown",
            "entityLabel": "Object",
            "kindConceptId": _cid("core:objectTypes", "core:budget"),
        },
    ]
    for ev in events:
        log.append(ev)
        proj.apply(ev)

    # Verify live Falkor properties & HAS_KIND/HAS_GENRE edges
    rows = methodcaller(
        "query",
        "MATCH (o:Object {id:'obj_1'})-[:HAS_KIND]->(c:Concept) RETURN o.kindConceptId, c.id",
    )(proj.g).result_set
    assert rows == [[_cid("core:objectTypes", "dev:bug"), _cid("core:objectTypes", "dev:bug")]]

    unknown_rows = methodcaller(
        "query",
        "MATCH (o:Object {id:'obj_unknown'})-[:HAS_KIND]->(c:Concept) RETURN o.kindConceptId, c.id",
    )(proj.g).result_set
    assert unknown_rows == [[_cid("core:objectTypes", "core:budget"), _cid("core:objectTypes", "core:budget")]]

    subj_rows = methodcaller(
        "query",
        "MATCH (s:Subject {id:'subj_1'})-[:HAS_KIND]->(c:Concept) RETURN s.kindConceptId, c.id",
    )(proj.g).result_set
    assert subj_rows == [[_cid("core:subjectTypes", "product-strategy:customer"), _cid("core:subjectTypes", "product-strategy:customer")]]

    src_rows = methodcaller(
        "query",
        "MATCH (s:Source {id:'src_1'})-[:HAS_KIND]->(kc:Concept), (s)-[:HAS_GENRE]->(gc:Concept) "
        "RETURN s.kindConceptId, kc.id, s.genreConceptId, gc.id",
    )(proj.g).result_set
    assert src_rows == [[
        _cid("core:sourceTypes", "core:document"),
        _cid("core:sourceTypes", "core:document"),
        _cid("core:documentGenres", "dev:apiSpec"),
        _cid("core:documentGenres", "dev:apiSpec"),
    ]]

    # Live == rebuild_all parity check on HAS_KIND / HAS_GENRE & kindConceptId
    proj_rebuild = FalkorProjection(os.path.join(db_dir, "rebuild.db"), graph_name="test")
    try:
        proj_rebuild.rebuild_all(db_dir, confirm_destructive=True)
        live_pairs = methodcaller(
            "query",
            "MATCH (n)-[r:HAS_KIND|HAS_GENRE]->(c:Concept) "
            "RETURN labels(n)[0], n.id, type(r), c.id ORDER BY n.id, type(r)",
        )(proj.g).result_set
        reb_pairs = methodcaller(
            "query",
            "MATCH (n)-[r:HAS_KIND|HAS_GENRE]->(c:Concept) "
            "RETURN labels(n)[0], n.id, type(r), c.id ORDER BY n.id, type(r)",
        )(proj_rebuild.g).result_set
        assert live_pairs == reb_pairs and len(live_pairs) >= 6

        # _upsert_document metered-genre #5140 guard preserves genreConceptId & HAS_GENRE
        doc_url = "https://example.com/metered-report"
        proj.apply({
            "type": "DocumentCreated",
            "ts": "2026-12-12T01:00:00Z",
            "id": doc_url,
            "title": "Q4 Spec",
            "document_kind": "spec",
        })
        proj.apply({
            "type": "DocumentCreated",
            "ts": "2026-12-12T02:00:00Z",
            "id": doc_url,
            "title": "Q4 Spec Retried",
            "document_kind": "transcript",
        })
        metered_rows = methodcaller(
            "query",
            "MATCH (s:Source {url: $u})-[:HAS_GENRE]->(c:Concept) "
            "RETURN s.documentKind, s.genreConceptId, c.id",
            params={"u": doc_url},
        )(proj.g).result_set
        spec_cid = resolve_kind_concept_id("spec", table="document")
        assert metered_rows == [[
            "spec",
            spec_cid,
            spec_cid,
        ]]
    finally:
        proj_rebuild.close()
        proj.close()

    # Record projection dual-write & EntityKindSet verification (pure SQL plan)
    plan_stmts = []
    for ev in events:
        plan_stmts.extend(rp.mutations_for(ev, org_id="o1", graph_id="g1"))

    def _col_map(stmt: rp.Statement) -> dict[str, object]:
        return (
            dict(zip(stmt.param_columns, stmt.params, strict=True))
            if stmt.param_columns
            else {}
        )

    # Unrecognized objectKind on ObjectRegistered omits kind_concept_id (fallback_to_other=False),
    # matching the live FalkorDB writer (_resolve_live_kind_concept_id(..., fallback_to_other=False)).
    unknown_stmt = next(
        s for s in plan_stmts
        if "public.object" in s.sql and _col_map(s).get("id") == "obj_unknown"
    )
    assert _col_map(unknown_stmt).get("kind_concept_id") is None
    assert not any(
        "public.relation" in s.sql and "HAS_KIND" in s.params and "obj_unknown" in s.params
        for s in rp.mutations_for(events[1], org_id="o1", graph_id="g1")
    )
    # Recognized objectKind on ObjectRegistered sets kind_concept_id AND emits HAS_KIND DELETE+INSERT.
    bug_obj_stmts = rp.mutations_for(events[0], org_id="o1", graph_id="g1")
    bug_stmt = next(s for s in bug_obj_stmts if "public.object" in s.sql)
    assert _col_map(bug_stmt)["kind_concept_id"] == _cid("core:objectTypes", "dev:bug")
    assert any(
        "DELETE FROM public.relation" in s.sql and "HAS_KIND" in s.params
        for s in bug_obj_stmts
    )
    assert any(
        "INSERT INTO public.relation" in s.sql and "HAS_KIND" in s.params
        and _cid("core:objectTypes", "dev:bug") in s.params
        for s in bug_obj_stmts
    )
    # Customer Subject gets core:subjectTypes concept ID + HAS_KIND relation
    cust_stmt = next(
        s for s in plan_stmts
        if "public.subject" in s.sql and _col_map(s).get("id") == "subj_1"
    )
    assert _col_map(cust_stmt)["kind_concept_id"] == _cid("core:subjectTypes", "product-strategy:customer")
    # SourceCreated with recognized sourceKind + documentKind emits both HAS_KIND and HAS_GENRE
    src_stmts = rp.mutations_for(events[5], org_id="o1", graph_id="g1")
    assert any(
        "INSERT INTO public.relation" in s.sql and "HAS_KIND" in s.params
        and _cid("core:sourceTypes", "core:document") in s.params
        for s in src_stmts
    )
    assert any(
        "INSERT INTO public.relation" in s.sql and "HAS_GENRE" in s.params
        and _cid("core:documentGenres", "dev:apiSpec") in s.params
        for s in src_stmts
    )
    # EntityMutated with recognized vs unrecognized objectKind
    em_recognized = rp.mutations_for(
        {
            "type": "EntityMutated",
            "op": "revise",
            "label": "Object",
            "id": "obj_1",
            "state": {"objectKind": "budget"},
        },
        org_id="o1",
        graph_id="g1",
    )
    assert any(
        "UPDATE public.object" in s.sql and _cid("core:objectTypes", "core:budget") in s.params
        for s in em_recognized
    )
    assert any(
        "INSERT INTO public.relation" in s.sql and "HAS_KIND" in s.params
        and _cid("core:objectTypes", "core:budget") in s.params
        for s in em_recognized
    )
    em_unrecognized = rp.mutations_for(
        {
            "type": "EntityMutated",
            "op": "revise",
            "label": "Object",
            "id": "obj_1",
            "state": {"objectKind": "mysteryUnmappedKind"},
        },
        org_id="o1",
        graph_id="g1",
    )
    assert not any("public.relation" in s.sql for s in em_unrecognized)
    # DocumentCreated with recognized documentKind emits HAS_GENRE
    doc_stmts = rp.mutations_for(
        {
            "type": "DocumentCreated",
            "id": "https://example.com/brief.md",
            "url": "https://example.com/brief.md",
            "documentKind": "brief",
            "title": "Q4 Brief",
        },
        org_id="o1",
        graph_id="g1",
    )
    assert any(
        "INSERT INTO public.relation" in s.sql and "HAS_GENRE" in s.params
        and _cid("core:documentGenres", "core:brief") in s.params
        for s in doc_stmts
    )
    # PointRevised emits HAS_KIND when pointKind/kindConceptId changes, and omits it for content-only edits
    pr_kind = rp.mutations_for(
        {"type": "PointRevised", "id": "pt_1", "pointKind": "observation"},
        org_id="o1",
        graph_id="g1",
    )
    assert any(
        "UPDATE public.point" in s.sql and _cid("core:pointTypes", "core:observation") in s.params
        for s in pr_kind
    )
    assert any(
        "INSERT INTO public.relation" in s.sql and "HAS_KIND" in s.params
        and _cid("core:pointTypes", "core:observation") in s.params
        for s in pr_kind
    )
    pr_content_only = rp.mutations_for(
        {"type": "PointRevised", "id": "pt_1", "new_content": "Updated claim"},
        org_id="o1",
        graph_id="g1",
    )
    assert not any("public.relation" in s.sql for s in pr_content_only)
    # EntityKindSet produces object kind_concept_id UPDATE + HAS_KIND public.relation upsert
    eks_stmts = rp.mutations_for(events[-1], org_id="o1", graph_id="g1")
    assert any(
        "public.object" in s.sql and _cid("core:objectTypes", "core:budget") in s.params
        for s in eks_stmts
    )
    assert any(
        "public.relation" in s.sql and "HAS_KIND" in s.params
        for s in eks_stmts
    )
    assert any(
        "DELETE FROM public.relation" in s.sql and "tgt_key <> %s" in s.sql
        for s in eks_stmts
    )

    assert len(build_type_scheme_seed_events()) > 100


def test_sdk_live_kind_updates_and_rebuild_parity(tmp_path):
    """Live update / PointRevised / EntityMutated clean up stale HAS_KIND edges and match rebuild_all."""
    from operator import methodcaller

    from tortoise.projection import FalkorProjection, _replay_write_scope
    from tortoise.skos_type_seeder import seed_type_schemes_to_store

    sdk_dir = str(tmp_path / "sdk_live")
    sdk = TortoiseSDK(sdk_dir, event_log_path=str(tmp_path / "sdk_events.jsonl"))
    try:
        with _replay_write_scope():
            seed_type_schemes_to_store(
                projection=sdk._get_proj(),
                journal=sdk._get_event_log(),
            )
        ent_res = sdk.create_entity("object", "API Latency", objectKind="budget")
        ent_id = ent_res["node"]["id"]
        sdk._update_entity(ent_id, objectKind="bug")
        pt_res = sdk._create_point("statement", "Some claim")
        pt_id = pt_res["id"]
        sdk._update_point(pt_id, pointKind="observation")
        src_res = sdk.register_source("https://example.com/budget-rfc", "document", documentKind="apiSpec")
        assert src_res

        live_sdk_edges = methodcaller(
            "query",
            "MATCH (n)-[r:HAS_KIND|HAS_GENRE]->(c:Concept) "
            "RETURN labels(n)[0], n.id, type(r), c.id ORDER BY n.id, type(r), c.id",
        )(sdk._get_proj().g).result_set
        assert ["Object", ent_id, "HAS_KIND", _cid("core:objectTypes", "dev:bug")] in live_sdk_edges
        assert ["Object", ent_id, "HAS_KIND", _cid("core:objectTypes", "core:budget")] not in live_sdk_edges
        assert ["Point", pt_id, "HAS_KIND", _cid("core:pointTypes", "core:observation")] in live_sdk_edges
        assert ["Point", pt_id, "HAS_KIND", _cid("core:pointTypes", "core:statement")] not in live_sdk_edges
    finally:
        sdk.close()

    sdk_reb = FalkorProjection(str(tmp_path / "sdk_reb.db"), graph_name="test")
    try:
        sdk_reb.rebuild_all(str(tmp_path), confirm_destructive=True)
        reb_sdk_edges = methodcaller(
            "query",
            "MATCH (n)-[r:HAS_KIND|HAS_GENRE]->(c:Concept) "
            "RETURN labels(n)[0], n.id, type(r), c.id ORDER BY n.id, type(r), c.id",
        )(sdk_reb.g).result_set
        assert live_sdk_edges == reb_sdk_edges
    finally:
        sdk_reb.close()


def test_runtime_pack_values_and_source_credibility_inherit_via_concept_cache(tmp_path):
    """compile_value_brief & sdk source prior resolve BROADER behavior inheritance."""
    from operator import methodcaller

    from tortoise.projection import _replay_write_scope
    from tortoise.sdk import _get_kind_expander
    from tortoise.skos_type_seeder import seed_type_schemes_to_store
    from tortoise.value_extractor import compile_value_brief

    tenant_manifest = """
name: acme
namespace: acme
version: "1.0.0"
ontology:
  objectKinds: [specialTarget]
  subclassOf:
    specialTarget: portfolio:allocationTarget
  kindDefs:
    specialTarget:
      description: "Custom portfolio target subtype inheriting parent values"
"""
    brief = compile_value_brief(tenant_manifests={"acme": tenant_manifest})
    special = brief["acme:specialTarget"]
    assert special.get("values"), "expected inherited values from portfolio:allocationTarget"

    # Source credibility: Concept in core:sourceTypes inheriting credibilityTier via BROADER
    store_dir = str(tmp_path / "cred_db")
    sdk = TortoiseSDK(store_dir, event_log_path=str(tmp_path / "cred.jsonl"))
    cc = _get_kind_expander().concept_cache
    orig_concepts = dict(cc._concepts)
    orig_broader = dict(cc._broader)
    orig_narrower = dict(cc._narrower)
    try:
        with _replay_write_scope():
            seed_type_schemes_to_store(
                projection=sdk._get_proj(),
                journal=sdk._get_event_log(),
            )

            parent_src_cid = _cid("core:sourceTypes", "core:T1")
            child_src_cid = _cid("core:sourceTypes", "acme:preprint")
            from operator import methodcaller

            methodcaller(
                "query",
                "MATCH (p:Concept {id: $pid}) "
                "CREATE (c:Concept {id: $cid, slug: 'acme:preprint', prefLabel: 'Preprint', "
                "schemeId: p.schemeId, status: 'live'}) "
                "CREATE (c)-[:BROADER]->(p) "
                "RETURN c.id",
                params={"pid": parent_src_cid, "cid": child_src_cid},
            )(sdk._get_proj().g)
        cc.apply_event({
            "type": "ConceptCreated",
            "id": child_src_cid,
            "scheme_id": SCHEME_IDS["core:sourceTypes"],
            "slug": "acme:preprint",
            "pref_label": "Preprint",
            "alt_labels": ["acme:preprint", "preprint"],
            "origin": "pack",
            "pack_id": "acme",
            "status": "live",
            "behavior": {},
        })
        cc.apply_event({
            "type": "ConceptLinked",
            "src_id": child_src_cid,
            "tgt_id": parent_src_cid,
            "rel_type": "BROADER",
        })
        src_url = "https://arxiv.org/abs/2612.00001"
        sdk.register_source(src_url, "preprint")
        methodcaller(
            "query",
            "MATCH (s:Source {url: $u}) SET s.kindConceptId = $kcid",
            params={"u": src_url, "kcid": child_src_cid},
        )(sdk._get_proj().g)
        prior = sdk._compute_source_prior(src_url)
        assert prior is not None and prior["tier"] == "T1"
    finally:
        cc._concepts = orig_concepts
        cc._broader = orig_broader
        cc._narrower = orig_narrower
        sdk.close()


def test_behavior_conflict_degrades_in_aggregators_while_cache_stays_fail_closed(caplog):
    """ConceptCache.effective_behavior still raises BehaviorConflictError; aggregators degrade with warning."""
    import logging

    import pytest

    from tortoise.concept_cache import BehaviorConflictError
    from tortoise.source_credibility import resolve_tier

    cache = seed_concept_cache()
    obj_scheme = SCHEME_IDS["core:objectTypes"]
    src_scheme = SCHEME_IDS["core:sourceTypes"]

    # Create two Object concepts with conflicting behavior keys + child without override
    p1_id = _cid("core:objectTypes", "acme:parentOne")
    p2_id = _cid("core:objectTypes", "acme:parentTwo")
    child_id = _cid("core:objectTypes", "acme:conflictedChild")
    tranche_id = _cid("core:objectTypes", "venture:tranche")
    for cid, slug, behavior in (
        (
            p1_id,
            "acme:parentOne",
            {
                "statuses": ["open", "closed"],
                "values": [{"name": "budget", "valueKind": "money"}],
            },
        ),
        (
            p2_id,
            "acme:parentTwo",
            {
                "statuses": ["draft", "final"],
                "values": [{"name": "pct", "valueKind": "percent"}],
            },
        ),
        (
            child_id,
            "acme:conflictedChild",
            {"values": [{"name": "localFee", "valueKind": "money"}]},
        ),
    ):
        cache.apply_event({
            "type": "ConceptCreated",
            "id": cid,
            "scheme_id": obj_scheme,
            "slug": slug,
            "pref_label": slug.split(":", 1)[-1],
            "alt_labels": [slug, slug.split(":", 1)[-1]],
            "origin": "pack",
            "pack_id": "acme",
            "status": "live",
            "behavior": behavior,
        })
    for pid in (p1_id, p2_id):
        cache.apply_event({
            "type": "ConceptLinked",
            "src_id": child_id,
            "tgt_id": pid,
            "rel_type": "BROADER",
        })

    # 1. ConceptCache.effective_behavior remains strictly fail-closed
    with pytest.raises(BehaviorConflictError):
        cache.effective_behavior(child_id)

    # 2. build_status_fold_index degrades with warning & continues serving healthy kinds
    base_reg = PackRegistry(default_packs_dir())
    base_reg.load_all()
    with caplog.at_level(logging.WARNING):
        idx = build_status_fold_index(base_reg.packs, concept_cache=cache)
    assert tranche_id in idx.pipelines_by_concept
    assert child_id not in idx.statuses_by_concept
    assert any(
        child_id in rec.message and "acme:conflictedChild" in rec.message
        for rec in caplog.records
    )

    # 3. effective_value_fields logs warning & falls back to child's own behavior values
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        eff_vals = effective_value_fields(
            "acme:conflictedChild", concept_cache=cache, concept_id=child_id,
        )
    assert [v["name"] for v in eff_vals] == ["localFee"]
    assert any(child_id in rec.message for rec in caplog.records)

    # 4. resolve_tier logs warning & falls back to child's own credibilityTier
    s_p1 = _cid("core:sourceTypes", "acme:srcOne")
    s_p2 = _cid("core:sourceTypes", "acme:srcTwo")
    s_child = _cid("core:sourceTypes", "acme:srcConflicted")
    for cid, slug, tier in (
        (s_p1, "acme:srcOne", "T1"),
        (s_p2, "acme:srcTwo", "T3"),
        (s_child, "acme:srcConflicted", None),
    ):
        cache.apply_event({
            "type": "ConceptCreated",
            "id": cid,
            "scheme_id": src_scheme,
            "slug": slug,
            "pref_label": slug.split(":", 1)[-1],
            "alt_labels": [slug],
            "origin": "pack",
            "pack_id": "acme",
            "status": "live",
            "behavior": {"credibilityTier": tier} if tier else {},
        })
    for pid in (s_p1, s_p2):
        cache.apply_event({
            "type": "ConceptLinked",
            "src_id": s_child,
            "tgt_id": pid,
            "rel_type": "BROADER",
        })
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        resolved = resolve_tier(None, "document", concept_cache=cache, kind_concept_id=s_child)
    assert resolved is None
    assert any(s_child in rec.message for rec in caplog.records)


def test_case_insensitive_kind_resolution_and_sdk_auto_seed(tmp_path: Path, caplog):
    """The Python resolver accepts all aliases. The record suite exercises PostgreSQL."""
    import logging

    from tortoise.skos_kind_resolver import TABLE_KIND_MAPS

    for tbl, aliases in TABLE_KIND_MAPS.items():
        for raw_key, expected_cid in aliases.items():
            assert resolve_kind_concept_id(raw_key.upper(), table=tbl) == expected_cid
            assert resolve_kind_concept_id(raw_key.swapcase(), table=tbl) == expected_cid

    # applied == 0 when no store is passed
    dry = seed_type_schemes_to_store()
    assert dry["applied"] == 0
    assert dry["backfilled_relations"] == 0

    # _link_entity_kind_concept logs a warning when matched == 0 (missing Concept / entity)
    proj = FalkorProjection(str(tmp_path / "warn.db"), graph_name="test")
    try:
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            linked = proj._link_entity_kind_concept(
                "Object", "id", "missing_obj", "HAS_KIND", "cpt_nonexistent",
            )
        assert linked == 0
        assert any("_link_entity_kind_concept" in r.message for r in caplog.records)
    finally:
        proj.close()

    # Production SDK auto-seeds ConceptSchemes & Concepts once per instance on write without journal bloat
    sdk_dir = str(tmp_path / "sdk_autoseed")
    log_path = str(tmp_path / "sdk_autoseed.jsonl")
    sdk = TortoiseSDK(sdk_dir, event_log_path=log_path)
    try:
        ent = sdk.create_entity("object", "AutoSeed Bug", objectKind="bug")["node"]
        schemes = methodcaller(
            "query", "MATCH (cs:ConceptScheme) RETURN count(cs)",
        )(sdk._get_proj().g).result_set
        assert schemes and int(schemes[0][0]) == 6
        edge_rows = methodcaller(
            "query",
            "MATCH (o:Object {id: $id})-[:HAS_KIND]->(c:Concept) RETURN o.kindConceptId, c.id",
            params={"id": ent["id"]},
        )(sdk._get_proj().g).result_set
        assert edge_rows == [[_cid("core:objectTypes", "dev:bug"), _cid("core:objectTypes", "dev:bug")]]
        # A type assignment alone must not make a new Object a retrieval hub.
        from tortoise.subgraph import _hub_degrees

        assert _hub_degrees(sdk._get_proj().g, {ent["id"]}).get(ent["id"], 0) == 0
        # Journal stayed free of ConceptSchemeUpserted bloat
        assert sdk._type_schemes_seeded is True

        # Re-ingesting an existing github_issue :Source with default sourceKind='document'
        # preserves its stored kindConceptId and HAS_KIND edge (_upsert_source ON MATCH).
        gh_url = "https://github.com/org/repo/issues/42"
        sdk._create_source(gh_url, "github_issue", title="Issue 42")
        sdk._get_proj()._upsert_source({
            "url": gh_url,
            "title": "Issue 42 updated",
            "contentHash": "hash_v2",
        })
        gh_rows = methodcaller(
            "query",
            "MATCH (s:Source {url: $url})-[:HAS_KIND]->(c:Concept) "
            "RETURN s.sourceKind, s.kindConceptId, c.id",
            params={"url": gh_url},
        )(sdk._get_proj().g).result_set
        expected_gh_cid = _cid("core:sourceTypes", "core:github_issue")
        assert gh_rows == [["github_issue", expected_gh_cid, expected_gh_cid]]
    finally:
        sdk.close()


def test_custom_pack_runtime_subkind_folds_and_pre_upgrade_consistency(
    tmp_path: Path, monkeypatch,
) -> None:
    """Custom packs, runtime sub-kinds, live fallback_to_other=False, and consistency parity."""
    from operator import methodcaller

    import yaml

    from tortoise import consistency, domain_loader
    from tortoise.projection import _replay_write_scope
    from tortoise.skos_kind_resolver import resolve_kind_concept_id

    # Live fallback_to_other=False returns None for unregistered kinds instead of core:other
    assert resolve_kind_concept_id("completelyUnknownKind", table="object", fallback_to_other=False) is None

    # 1. Runtime narrower sub-kind (grantTranche BROADER -> venture:tranche) inherits stage fold
    sdk = TortoiseSDK(str(tmp_path / "runtime_fold"), event_log_path=str(tmp_path / "runtime_fold.jsonl"))
    try:
        sdk._ensure_type_schemes_seeded()
        grant_cid = "cpt_runtime_grant_tranche"
        tranche_cid = _cid("core:objectTypes", "venture:tranche")
        with _replay_write_scope():
            sdk._get_proj().apply({
                "type": "ConceptCreated",
                "id": grant_cid,
                "scheme_id": SCHEME_IDS["core:objectTypes"],
                "scheme_slug": "core:objectTypes",
                "scheme_role": "kind",
                "slug": "venture:grantTranche",
                "pref_label": "grantTranche",
                "alt_labels": ["grantTranche"],
                "origin": "runtime",
                "status": "live",
            })
            sdk._get_proj().apply({
                "type": "ConceptLinked",
                "src_id": grant_cid,
                "tgt_id": tranche_cid,
                "rel_type": "BROADER",
            })

        grant_obj = sdk.create_entity("object", "Alpha Grant", objectKind="grantTranche")["node"]
        assert grant_obj["kindConceptId"] == grant_cid
        assert grant_obj["kindConceptId"] != CORE_OTHER_CONCEPT_ID

        sdk.create_entity(
            "event",
            "Disbursement 1",
            eventKind="disbursement",
            object="Alpha Grant",
        )
        rows = methodcaller(
            "query",
            "MATCH (o:Object {id: $id}) RETURN o.pipelineStageId, o.pipelineStageKey, o.isClosed",
            params={"id": grant_obj["id"]},
        )(sdk._get_proj().g).result_set
        assert rows == [["released", "venture:tranche", True]]

        # Pre-upgrade :Point (journal record also lacks kindConceptId) produces zero divergence
        legacy_pid = "pt-legacy-pre15783"
        sdk._get_event_log().append({
            "type": "PointAdded",
            "point": {
                "id": legacy_pid,
                "content": "Pre-upgrade point parity",
                "pointKind": "statement",
                "status": "live",
                "is_operator": False,
                "ep_alpha": 1.0,
                "ep_beta": 1.0,
            },
        })
        with _replay_write_scope():
            methodcaller(
                "query",
                "CREATE (p:Point {id: $id, content: 'Pre-upgrade point parity', "
                "pointKind: 'statement', status: 'live', is_operator: false, "
                "ep_alpha: 1.0, ep_beta: 1.0})",
                params={"id": legacy_pid},
            )(sdk._get_proj().g)
        report = consistency.check_consistency(str(sdk._get_event_log().path), sdk._get_proj())
        assert report["divergent_point_count"] == 0, report
        assert "kindConceptId" in report["one_sided_fields"]
    finally:
        sdk.close()

    # 2. Custom pack declaring status lifecycle + fold (no core:other veto) & pack sub-kind
    custom_packs_dir = tmp_path / "custom_packs"
    acme_dir = custom_packs_dir / "acme"
    acme_dir.mkdir(parents=True)
    (acme_dir / "manifest.yaml").write_text(
        yaml.safe_dump({
            "namespace": "acme",
            "name": "Acme Pack",
            "version": "1.0.0",
            "ontology": {
                "extends": "core",
                "objectKinds": ["widget", "proWidget"],
                "eventKinds": ["ship"],
                "concepts": {
                    "objectTypes": [
                        {"slug": "acme:proWidget", "broader": ["widget"]},
                    ]
                },
                "kindDefs": {
                    "widget": {
                        "description": "Custom trackable widget.",
                        "statuses": ["queued", "shipped"],
                        "folds": [{"event": "acme:ship", "status": "shipped"}],
                    }
                },
            },
        }),
        encoding="utf-8",
    )
    monkeypatch.setenv("TORTOISE_PACKS_DIR", str(custom_packs_dir))
    monkeypatch.setattr(domain_loader, "_registry", None)
    try:
        sdk_custom = TortoiseSDK(
            str(tmp_path / "custom_fold"),
            event_log_path=str(tmp_path / "custom_fold.jsonl"),
        )
        try:
            w_node = sdk_custom.create_entity("object", "Widget One", objectKind="acme:widget")["node"]
            pw_node = sdk_custom.create_entity("object", "Pro Widget One", objectKind="acme:proWidget")["node"]
            assert w_node["kindConceptId"] == _cid("core:objectTypes", "acme:widget")
            assert pw_node["kindConceptId"] == _cid("core:objectTypes", "acme:proWidget")
            sdk_custom.create_entity("event", "Ship Widgets", eventKind="acme:ship", object="Widget One")
            sdk_custom.create_entity("event", "Ship Pro", eventKind="acme:ship", object="Pro Widget One")
            w_rows = methodcaller(
                "query",
                "MATCH (o:Object) WHERE o.id IN $ids RETURN o.id, o.status ORDER BY o.id",
                params={"ids": sorted([w_node["id"], pw_node["id"]])},
            )(sdk_custom._get_proj().g).result_set
            expected = sorted([[w_node["id"], "shipped"], [pw_node["id"], "shipped"]])
            assert w_rows == expected
        finally:
            sdk_custom.close()
    finally:
        monkeypatch.setattr(domain_loader, "_registry", None)


def test_f1_f3_source_writers_sync_has_kind_and_preserve_non_transcript_genre(
    tmp_path,
) -> None:
    """F1 & F3: _event_plain_merge, connector, and session Source writers sync HAS_KIND
    across live == rebuild_all and preserve non-transcript documentKind/genreConceptId."""
    from tortoise.log import EventLog
    from tortoise.projection import FalkorProjection, _replay_write_scope

    db_path = str(tmp_path / "f1f3.db")
    log_dir = tmp_path / "journal"
    log_dir.mkdir(parents=True)
    log_path = str(log_dir / "events.jsonl")

    sdk = TortoiseSDK(db_path, event_log_path=log_path)
    try:
        proj = sdk._get_proj()
        brief_cid = resolve_kind_concept_id("brief", table="document")
        doc_src_cid = resolve_kind_concept_id("document", table="source")
        sess_src_cid = resolve_kind_concept_id("agentSession", table="source")
        gh_src_cid = resolve_kind_concept_id("github_issue", table="source")
        assert brief_cid and doc_src_cid and sess_src_cid and gh_src_cid

        # 1. Non-transcript document source via register_source:
        doc_res = sdk.register_source(
            "https://example.com/brief-live.md",
            "document",
            documentKind="brief",
            title="Brief Live",
        )
        assert doc_res["genreConceptId"] == brief_cid

        # 2 & 3. Event plain merge + Connector Source materialization set kindConceptId and HAS_KIND
        with _replay_write_scope():
            proj.apply({
                "event_id": "evt-plain-1",
                "type": "EventRecorded",
                "id": "evt-plain-1",
                "name": "Kickoff",
                "eventKind": "meeting",
                "object": "doc-transcript-1",
                "objectType": "Document",
            })
            proj._materialize_connector_source(
                {
                    "sourceKind": "github_issue",
                    "sourceUrl": "https://github.com/acme/repo/issues/42",
                    "url": "https://github.com/acme/repo/issues/42",
                },
                "evt-plain-1",
            )

        # 4. Session source materialization sets HAS_KIND -> agentSession concept
        sdk._materialize_session_source(
            "sess-f1-1",
            None,
            "2026-12-13T00:00:00Z",
            [{"role": "user", "content": "Hello F1"}],
        )

        rows = methodcaller(
            "query",
            "MATCH (s:Source)-[:HAS_KIND]->(c:Concept) "
            "RETURN s.url, c.id ORDER BY s.url",
        )(proj.g).result_set
        edge_by_url = {r[0]: r[1] for r in rows}
        assert edge_by_url["https://github.com/acme/repo/issues/42"] == gh_src_cid
        assert edge_by_url["doc-transcript-1"] == doc_src_cid
        assert edge_by_url["session:sess-f1-1"] == sess_src_cid

        # F3: Event plain merge ON MATCH against a brief document preserves brief genreConceptId
        sdk.register_source(
            "doc-brief-preserve",
            "document",
            documentKind="brief",
            title="Keep Brief",
        )
        with _replay_write_scope():
            proj.apply({
                "event_id": "evt-plain-2",
                "type": "EventRecorded",
                "id": "evt-plain-2",
                "name": "Review",
                "eventKind": "meeting",
                "object": "doc-brief-preserve",
                "objectType": "Document",
            })
        b_rows = methodcaller(
            "query",
            "MATCH (s:Source {url: 'doc-brief-preserve'}) "
            "OPTIONAL MATCH (s)-[:HAS_GENRE]->(g:Concept) "
            "RETURN s.documentKind, s.genreConceptId, g.id",
        )(proj.g).result_set
        assert b_rows == [["brief", brief_cid, brief_cid]]

        # Rebuild parity check for session + brief document sources
        log = EventLog(log_path)
        rebuilt = FalkorProjection(str(tmp_path / "f1f3_rebuilt.db"))
        try:
            rebuilt.rebuild(log, confirm_destructive=True)
            rebuilt_sess = methodcaller(
                "query",
                "MATCH (s:Source {url: 'session:sess-f1-1'})-[:HAS_KIND]->(c:Concept) "
                "RETURN c.id",
            )(rebuilt.g).result_set
            assert rebuilt_sess == [[sess_src_cid]]
        finally:
            rebuilt.close()
    finally:
        sdk.close()


def test_f2_rolled_back_or_refused_write_retries_seeding_on_next_write(
    monkeypatch,
) -> None:
    """F2: a refused/rolled-back write must not mark _SEEDED_RECORD_TENANTS."""
    from tests.test_record_writer_seam import FakeConnection
    from tortoise import record_writer, skos_type_seeder

    calls: list[tuple[str, str, bool]] = []

    def fake_seed(conn, *, org_id="", graph_id="", cache_key="", defer_mark=False, backfill_relations=True):
        calls.append((org_id, graph_id, defer_mark))
        return {"applied": 1}

    marks: list[tuple[str, str, str]] = []

    def fake_mark(*, org_id="", graph_id="", cache_key=""):
        marks.append((cache_key, org_id, graph_id))

    class _FakeConn(FakeConnection):
        def __init__(self, *, fail_commit: bool = False):
            super().__init__()
            self.fail_commit = fail_commit

        def commit(self):
            if self.fail_commit:
                raise RuntimeError("simulated commit failure")
            super().commit()

    monkeypatch.setattr(skos_type_seeder, "ensure_record_type_schemes_seeded", fake_seed)
    monkeypatch.setattr(skos_type_seeder, "mark_record_type_schemes_seeded", fake_mark)
    monkeypatch.setenv(record_writer.RECORD_DSN_ENV, "postgresql://fake/db")
    monkeypatch.setattr(record_writer, "_default_connect", lambda dsn: _FakeConn(fail_commit=True))

    res1 = record_writer.write_live_record(
        {"type": "ObjectRegistered", "id": "o1", "name": "Obj", "objectKind": "workflow"},
        seq=1,
        tenant=("org-f2", "graph-f2"),
    )
    assert res1 is not None and res1.refusal == "write_failed"
    assert len(calls) == 1 and calls[0][2] is True
    assert marks == []

    # Second write succeeds and commits -> now marks tenant seeded
    monkeypatch.setattr(record_writer, "_default_connect", lambda dsn: _FakeConn(fail_commit=False))
    res2 = record_writer.write_live_record(
        {"type": "ObjectRegistered", "id": "o1", "name": "Obj", "objectKind": "workflow"},
        seq=1,
        tenant=("org-f2", "graph-f2"),
    )
    assert res2 is not None and res2.outcome is record_writer.RecordWriteOutcome.APPLIED
    assert len(calls) == 2
    assert len(marks) == 1 and marks[0][1:] == ("org-f2", "graph-f2")


def test_f6_pack_registry_get_subclasses_matches_skos_rulings() -> None:
    """F6: PackRegistry.get_subclasses derives from ConceptCache (no stale CORE_SUBCLASSES contradiction)."""
    from pathlib import Path

    from tortoise.pack_registry import PackRegistry

    reg = PackRegistry(Path("packs"))
    reg.load_all()
    problem_subs = set(reg.get_subclasses("Problem"))
    assert {"dev:bug", "dev:technicalDebt", "product-strategy:customerProblem"} <= problem_subs
    assert "dev:incident" not in problem_subs
    assert "dev:risk" not in problem_subs
    assert "core:risk" not in problem_subs
    work_subs = set(reg.get_subclasses("WorkItem"))
    assert {"dev:issue", "dev:pullRequest", "pm:card", "marketing:content", "venture:actionItem"} <= work_subs
    assert "product-strategy:feature" not in work_subs
    assert "product-strategy:requirement" not in work_subs
    assert "pm:sprint" not in work_subs
    assert "product-strategy:customer" in set(reg.get_subclasses("Subject"))
    assert "product-strategy:competitor" in set(reg.get_subclasses("Subject"))


def test_p2_rebuild_recover_point_revised_and_update_entity_parity(tmp_path: Path) -> None:
    """[P2] 1/2/4: runtime BROADER across rebuild_all & recover_from_log,
    PointRevised kindConceptId consistency parity, and _update_entity state emission."""
    import json
    from operator import methodcaller

    from tortoise import consistency
    from tortoise.log import EventLog
    from tortoise.projection import FalkorProjection, _replay_write_scope

    # [P2] 1: Runtime ConceptCreated + ConceptLinked BROADER -> venture:tranche
    # + ObjectRegistered + EventRecorded stage fold match across live, rebuild_all, recover_from_log
    log_dir = tmp_path / "p2_1_log"
    log_dir.mkdir(parents=True)
    log_path = str(log_dir / "events.jsonl")
    sdk = TortoiseSDK(str(tmp_path / "p2_1_live.db"), event_log_path=log_path)
    try:
        sdk._ensure_type_schemes_seeded()
        grant_cid = "cpt_p2_runtime_grant"
        tranche_cid = _cid("core:objectTypes", "venture:tranche")
        c_ev = {
            "type": "ConceptCreated",
            "id": grant_cid,
            "scheme_id": SCHEME_IDS["core:objectTypes"],
            "scheme_slug": "core:objectTypes",
            "scheme_role": "kind",
            "slug": "venture:grantTranche",
            "pref_label": "grantTranche",
            "alt_labels": ["grantTranche"],
            "origin": "runtime",
            "status": "live",
        }
        # The pack parent has a deterministic ID even when omitted in the journal.
        parent_slug = "venture:fundingTranche"
        parent_cid = _cid("core:objectTypes", parent_slug)
        parent_ev = {
            "type": "ConceptCreated", "origin": "pack", "slug": parent_slug,
            "scheme_id": SCHEME_IDS["core:objectTypes"],
            "scheme_slug": "core:objectTypes", "scheme_role": "kind",
        }
        links = [
            {"type": "ConceptLinked", "src_id": src, "tgt_id": tgt, "rel_type": "BROADER"}
            for src, tgt in ((parent_cid, tranche_cid), (grant_cid, parent_cid))
        ]
        log = sdk._get_event_log()
        with _replay_write_scope():
            for event in (parent_ev, c_ev, *links):
                log.append(event)
                sdk._get_proj().apply(event)

        grant_obj = sdk.create_entity("object", "Beta Grant", objectKind="grantTranche")["node"]
        sdk.create_entity(
            "event",
            "Disbursement P2",
            eventKind="disbursement",
            object="Beta Grant",
        )
        stage_q = (
            "MATCH (o:Object {id: $id}) "
            "RETURN o.pipelineStageId, o.pipelineStageKey, o.isClosed"
        )
        broader_q = (
            "MATCH (s:Concept {id: $src})-[:BROADER]->(t:Concept {id: $tgt}) "
            "RETURN count(*)"
        )
        assert methodcaller("query", stage_q, params={"id": grant_obj["id"]})(
            sdk._get_proj().g
        ).result_set == [["released", "venture:tranche", True]]
        assert methodcaller(
            "query", broader_q, params={"src": grant_cid, "tgt": parent_cid},
        )(sdk._get_proj().g).result_set == [[1]]

        # [P2] 2: PointRevised updates pointKind -> check_consistency ok=True
        pt = sdk.create_entity("point", "Revise kind check", pointKind="statement")["node"]
        sdk._update_point(pt["id"], pointKind="observation")
        rep = consistency.check_consistency(log_path, sdk._get_proj())
        assert rep["ok"] is True, rep
        assert rep["divergent_point_count"] == 0, rep

        # [P2] 4: _update_entity(objectKind=...) / _update_entity(documentKind=...) emit derived IDs
        upd_obj = sdk.create_entity("object", "Upd Entity Obj", objectKind="workflow")["node"]
        sdk._update_entity(upd_obj["id"], objectKind="bug")
        upd_src = sdk.register_source(
            "https://example.com/p2-4-src", "document", documentKind="report", title="P2 4",
        )
        sdk._update_entity(upd_src["id"], documentKind="brief")
        muts = [
            json.loads(line)
            for line in Path(log_path).read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        obj_muts = [
            e for e in muts if e.get("type") == "EntityMutated" and e.get("id") == upd_obj["id"]
        ]
        src_muts = [
            e for e in muts if e.get("type") == "EntityMutated" and e.get("id") == upd_src["id"]
        ]
        assert obj_muts and obj_muts[-1]["state"]["kindConceptId"] == _cid(
            "core:objectTypes", "dev:bug",
        )
        assert src_muts and src_muts[-1]["state"]["genreConceptId"] == _cid(
            "core:documentGenres", "core:brief",
        )
    finally:
        sdk.close()

    # Verify rebuild_all reproduces runtime BROADER edge and folded stage
    rebuilt_all = FalkorProjection(str(tmp_path / "p2_1_rebuilt_all.db"))
    try:
        rebuilt_all.rebuild_all(str(log_dir), confirm_destructive=True)
        assert methodcaller(
            "query", broader_q, params={"src": grant_cid, "tgt": parent_cid},
        )(rebuilt_all.g).result_set == [[1]]
        assert methodcaller("query", stage_q, params={"id": grant_obj["id"]})(
            rebuilt_all.g
        ).result_set == [["released", "venture:tranche", True]]
    finally:
        rebuilt_all.close()

    # Verify recover_from_log reproduces runtime BROADER edge and folded stage
    rec_proj = FalkorProjection(str(tmp_path / "p2_1_recover.db"))
    try:
        rec_proj._wipe_all_nodes(confirm_destructive=True, operation="test recover")
        rec = consistency.recover_from_log(str(log_dir), rec_proj)
        assert rec["recovered"] is True, rec
        assert methodcaller(
            "query", broader_q, params={"src": grant_cid, "tgt": parent_cid},
        )(rec_proj.g).result_set == [[1]]
        assert methodcaller("query", stage_q, params={"id": grant_obj["id"]})(
            rec_proj.g
        ).result_set == [["released", "venture:tranche", True]]
    finally:
        rec_proj.close()

    # Verify rebuild() (_replay_log) reproduces runtime BROADER edge and folded stage
    rebuilt_one = FalkorProjection(str(tmp_path / "p2_1_rebuild.db"))
    try:
        rebuilt_one.rebuild(EventLog(log_path), confirm_destructive=True)
        assert methodcaller(
            "query", broader_q, params={"src": grant_cid, "tgt": parent_cid},
        )(rebuilt_one.g).result_set == [[1]]
        assert methodcaller("query", stage_q, params={"id": grant_obj["id"]})(
            rebuilt_one.g
        ).result_set == [["released", "venture:tranche", True]]
    finally:
        rebuilt_one.close()


def test_p2_resolver_strict_scheme_pref_only_and_seeding_degradation(
    tmp_path: Path, monkeypatch, caplog,
) -> None:
    """[P2] resolver never crosses schemes or matches altLabels; [P3] consistency catches
    explicitly journaled kindConceptId loss & failed graph seeding degrades without aborting."""
    import logging
    from operator import methodcaller

    from tortoise import consistency, skos_type_seeder
    from tortoise.projection import _replay_write_scope
    from tortoise.skos_kind_resolver import (
        CORE_OTHER_CONCEPT_ID,
        resolve_kind_concept_id,
    )

    cache = seed_concept_cache()
    # "policy" is only an altLabel of core:rule, NOT a slug or prefLabel -> never maps to core:rule
    assert resolve_kind_concept_id("policy", table="object", concept_cache=cache, fallback_to_other=False) is None
    assert resolve_kind_concept_id("policy", table="object", concept_cache=cache, fallback_to_other=True) == CORE_OTHER_CONCEPT_ID
    assert resolve_kind_concept_id("policy", table="object", concept_cache=cache, fallback_to_other=True) != _cid(
        "core:objectTypes", "core:rule",
    )
    # Cross-scheme subject kind must NEVER resolve when table="object"
    assert resolve_kind_concept_id("core:organization", table="object", concept_cache=cache, fallback_to_other=False) is None
    assert resolve_kind_concept_id("core:organization", table="object", concept_cache=cache, fallback_to_other=True) == CORE_OTHER_CONCEPT_ID

    # Explicitly journaled kindConceptId removed from graph node MUST still flag a divergence
    log_path = str(tmp_path / "explicit_kcid.jsonl")
    sdk = TortoiseSDK(str(tmp_path / "explicit_kcid.db"), event_log_path=log_path)
    try:
        pt = sdk.create_entity("point", "Explicit kcid check", pointKind="statement")["node"]
        with _replay_write_scope():
            methodcaller(
                "query",
                "MATCH (p:Point {id: $id}) REMOVE p.kindConceptId",
                params={"id": pt["id"]},
            )(sdk._get_proj().g)
        rep = consistency.check_consistency(log_path, sdk._get_proj())
        assert rep["ok"] is False, rep
        assert rep["divergent_point_count"] == 1
        assert "kindConceptId" in rep["divergent_points"][0]["fields"]
    finally:
        sdk.close()

    # Best-effort graph seeding failure warns and retries instead of failing a valid write
    seed_dir = tmp_path / "seed_fail_dir"
    seed_dir.mkdir(parents=True)
    sdk2 = TortoiseSDK(str(seed_dir / "seed_fail.db"), event_log_path=str(seed_dir / "seed_fail.jsonl"))
    try:
        attempts = {"n": 0}

        def flaky_seed(proj, **kw):
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise RuntimeError("transient seed outage")
            return 0

        monkeypatch.setattr(skos_type_seeder, "ensure_graph_type_schemes_seeded", flaky_seed)
        with caplog.at_level(logging.WARNING):
            p1 = sdk2._create_point("statement", "Survives seed outage")
        assert p1["id"]
        assert not getattr(sdk2, "_type_schemes_seeded", False)
        assert any("did not run" in rec.message for rec in caplog.records)
        p2 = sdk2._create_point("statement", "Retries seed on next write")
        assert p2["id"]
        assert attempts["n"] >= 2
        assert getattr(sdk2, "_type_schemes_seeded", False) is True
    finally:
        sdk2.close()


def test_track_b_negative_miss_cache_entity_kind_set_id_and_apply_one_revise(
    tmp_path: Path, monkeypatch,
) -> None:
    """Track B: negative-miss cache avoids repeated graph loads; EntityKindSet keys on indexed
    `node_key` (= id); _apply_one PointRevised resolves pointKind directly."""
    from tortoise.concept_cache import ConceptCache
    from tortoise.projection import FalkorProjection, _apply_one, _live_write_scope

    # 1. Negative-miss cache on _resolve_live_kind_concept_id
    proj = FalkorProjection(str(tmp_path / "neg_miss.db"), graph_name="test")
    try:
        seed_type_schemes_to_store(projection=proj)
        load_calls = {"n": 0}
        orig_load = ConceptCache.load_from_graph

        @classmethod
        def counted_load(cls, g):
            load_calls["n"] += 1
            return orig_load(g)

        monkeypatch.setattr(ConceptCache, "load_from_graph", counted_load)

        # First lookup per unknown kind does initial load + at most 1 refresh
        assert proj._resolve_live_kind_concept_id("event", table="point") is None
        after_first_event = load_calls["n"]
        assert after_first_event <= 2
        # Repeated lookups for "event" hit negative-miss cache with 0 extra graph loads
        for _ in range(5):
            assert proj._resolve_live_kind_concept_id("event", table="point") is None
            assert proj._resolve_live_kind_concept_id("  EVENT ", table="point") is None
        assert load_calls["n"] == after_first_event

        # Second distinct unknown kind triggers at most 1 refresh, then is cached too
        assert proj._resolve_live_kind_concept_id("assessment", table="point") is None
        after_first_assess = load_calls["n"]
        assert after_first_assess == after_first_event + 1
        for _ in range(5):
            assert proj._resolve_live_kind_concept_id("assessment", table="point") is None
        assert load_calls["n"] == after_first_assess

        # Upserting a new Concept for "assessment" clears _unresolved_kind_misses
        with _live_write_scope():
            proj._upsert_concept({
                "id": _cid("core:pointTypes", "custom:assessment"),
                "scheme_id": SCHEME_IDS["core:pointTypes"],
                "slug": "custom:assessment",
                "pref_label": "assessment",
                "origin": "runtime",
                "status": "live",
            })
        assert proj._resolve_live_kind_concept_id("assessment", table="point") == _cid(
            "core:pointTypes", "custom:assessment",
        )
        # EntityKindSet matches live writers with fallback_to_other=False
        assert proj._fold_entity_kind_set({
            "type": "EntityKindSet",
            "entityId": "obj_missing_1",
            "entityLabel": "Object",
            "objectKind": "unmapped_legacy_kind_xyz",
        }) == 0
    finally:
        proj.close()

    # 2. EntityKindSet matches Object/Subject on indexed `node_key` (= id) and writes relation
    kcid = _cid("core:objectTypes", "core:budget")
    obj_eks = rp.mutations_for(
        {
            "type": "EntityKindSet",
            "entityId": "obj_stable_id_1",
            "entityLabel": "Object",
            "kindConceptId": kcid,
        },
        org_id="o1",
        graph_id="g1",
    )
    assert any(
        "UPDATE public.object SET kind_concept_id = %s WHERE org_id = %s AND graph_id = %s AND node_key = %s"
        in s.sql
        and s.params == (kcid, "o1", "g1", "obj_stable_id_1")
        for s in obj_eks
    )
    assert any(
        "INSERT INTO public.relation" in s.sql
        and "FROM (SELECT node_key FROM public.object WHERE org_id = %s AND graph_id = %s AND node_key = %s) src"
        in s.sql
        and "obj_stable_id_1" in s.params
        for s in obj_eks
    )
    import pytest as _pytest

    with _pytest.raises(rp.RecordProjectionError):
        rp.mutations_for(
            {
                "type": "EntityKindSet",
                "entityId": "obj_stable_id_1",
                "entityLabel": "Object",
                "objectKind": "unmapped_legacy_kind_xyz",
            },
            org_id="o1",
            graph_id="g1",
        )

    # 3. _apply_one PointRevised directly resolves pointKind -> kindConceptId
    pts: dict[str, dict] = {}
    _apply_one(pts, {
        "type": "PointAdded",
        "id": "p_rev_1",
        "point": {"id": "p_rev_1", "content": "Initial", "pointKind": "statement"},
    })
    _apply_one(pts, {
        "type": "PointRevised",
        "id": "p_rev_1",
        "pointKind": "observation",
    })
    assert pts["p_rev_1"]["pointKind"] == "observation"
    assert pts["p_rev_1"]["kindConceptId"] == _cid("core:pointTypes", "core:observation")
    # Revising to an unmapped legacy pointKind preserves existing kindConceptId (coalesce parity with _revise_point)
    _apply_one(pts, {
        "type": "PointRevised",
        "id": "p_rev_1",
        "pointKind": "unmapped_legacy_kind_xyz",
    })
    assert pts["p_rev_1"]["pointKind"] == "unmapped_legacy_kind_xyz"
    assert pts["p_rev_1"]["kindConceptId"] == _cid("core:pointTypes", "core:observation")


def test_upsert_effective_kcid_link_source_to_entity_and_stub_memoization(
    tmp_path: Path, monkeypatch,
) -> None:
    """[P2]/[P3] _upsert_* RETURN effective kindConceptId, link_source_to_entity syncs HAS_KIND
    only when source_kind is provided, and _resolve_source_kind_concept_id memoizes misses."""
    from operator import methodcaller

    from tortoise.concept_cache import ConceptCache
    from tortoise.projection import FalkorProjection, _live_write_scope
    from tortoise.projection.edges import _resolve_source_kind_concept_id

    proj = FalkorProjection(str(tmp_path / "eff_kcid.db"), graph_name="test")
    try:
        seed_type_schemes_to_store(projection=proj)
        bug_cid = _cid("core:objectTypes", "dev:bug")
        cust_cid = _cid("core:subjectTypes", "product-strategy:customer")
        stmt_cid = _cid("core:pointTypes", "core:statement")
        slack_cid = _cid("core:sourceTypes", "core:slack_message")
        gh_cid = _cid("core:sourceTypes", "core:github_issue")

        with _live_write_scope():
            # _upsert_object preserves stored kindConceptId & syncs HAS_KIND on unmapped re-mention
            proj._upsert_object({"id": "obj_eff_1", "name": "Obj Eff", "objectKind": "dev:bug"})
            proj._upsert_object({"id": "obj_eff_1", "name": "Obj Eff", "objectKind": "unmapped_xyz"})
            assert methodcaller(
                "query",
                "MATCH (o:Object {id: 'obj_eff_1'})-[:HAS_KIND]->(c:Concept) RETURN o.kindConceptId, c.id",
            )(proj.g).result_set == [[bug_cid, bug_cid]]

            # _upsert_subject preserves stored kindConceptId & syncs HAS_KIND on unmapped re-mention
            proj._upsert_subject({"id": "subj_eff_1", "name": "Subj Eff", "subject_kind": "customer"})
            proj._upsert_subject({"id": "subj_eff_1", "name": "Subj Eff", "subject_kind": "unmapped_xyz"})
            assert methodcaller(
                "query",
                "MATCH (s:Subject {id: 'subj_eff_1'})-[:HAS_KIND]->(c:Concept) RETURN s.kindConceptId, c.id",
            )(proj.g).result_set == [[cust_cid, cust_cid]]

            # _upsert_point_props preserves stored kindConceptId & syncs HAS_KIND on unmapped re-mention
            proj._upsert_point_props({"id": "pt_eff_1", "content": "Claim", "pointKind": "statement"})
            proj._upsert_point_props({"id": "pt_eff_1", "content": "Claim", "pointKind": "unmapped_xyz"})
            assert methodcaller(
                "query",
                "MATCH (p:Point {id: 'pt_eff_1'})-[:HAS_KIND]->(c:Concept) RETURN p.kindConceptId, c.id",
            )(proj.g).result_set == [[stmt_cid, stmt_cid]]

            # link_source_to_entity with explicit source_kind="slack_message" sets prop & HAS_KIND
            slack_url = "https://example.com/slack-msg-1"
            methodcaller(
                "link_source_to_entity", slack_url, "obj_eff_1", "Object",
                source_kind="slack_message",
            )(proj)
            assert methodcaller(
                "query",
                "MATCH (s:Source {url: $u})-[:HAS_KIND]->(c:Concept) RETURN s.kindConceptId, c.id",
                params={"u": slack_url},
            )(proj.g).result_set == [[slack_cid, slack_cid]]

            # link_source_to_entity with omitted source_kind=None leaves kindConceptId NULL & 0 HAS_KIND
            untyped_url = "https://example.com/untyped-src-1"
            methodcaller(
                "link_source_to_entity", untyped_url, "obj_eff_1", "Object",
                source_kind=None,
            )(proj)
            assert methodcaller(
                "query",
                "MATCH (s:Source {url: $u}) OPTIONAL MATCH (s)-[r:HAS_KIND]->(:Concept) "
                "RETURN s.kindConceptId, count(r)",
                params={"u": untyped_url},
            )(proj.g).result_set == [[None, 0]]

            # Later _upsert_source can stamp real sourceKind & HAS_KIND on the kind-less stub
            proj._upsert_source({
                "url": untyped_url,
                "sourceKind": "github_issue",
                "title": "GH Issue",
            })
            assert methodcaller(
                "query",
                "MATCH (s:Source {url: $u})-[:HAS_KIND]->(c:Concept) RETURN s.kindConceptId, c.id",
                params={"u": untyped_url},
            )(proj.g).result_set == [[gh_cid, gh_cid]]

            # _resolve_source_kind_concept_id memoizes misses per graph until invalidated
            load_calls = {"n": 0}
            orig_load = ConceptCache.load_from_graph

            @classmethod
            def counted_load(cls, g):
                load_calls["n"] += 1
                return orig_load(g)

            monkeypatch.setattr(ConceptCache, "load_from_graph", counted_load)
            proj._invalidate_graph_concept_cache()
            for _ in range(5):
                assert _resolve_source_kind_concept_id(proj.g, "custom_unknown_src") is None
            assert load_calls["n"] == 1

            # Upserting the custom source Concept clears the memoized miss cache
            proj._upsert_concept({
                "id": _cid("core:sourceTypes", "custom:unknown_src"),
                "scheme_id": SCHEME_IDS["core:sourceTypes"],
                "slug": "custom_unknown_src",
                "pref_label": "Custom Unknown Src",
                "origin": "runtime",
                "status": "live",
            })
            assert _resolve_source_kind_concept_id(proj.g, "custom_unknown_src") == _cid(
                "core:sourceTypes", "custom:unknown_src",
            )
            assert load_calls["n"] == 2
    finally:
        proj.close()


def test_status_fold_owns_state_authoritative_kcid_and_object_kind_forms_scope() -> None:
    """[P2] owns_state honors authoritative kind_concept_id and never matches altLabels;
    [P3] _object_kind_forms includes core:budget and excludes document-genre core:spec."""
    from tortoise.extractor_v2 import _object_kind_forms
    from tortoise.pack_registry import PackRegistry

    reg = PackRegistry(REPO_ROOT / "packs")
    reg.load_all()
    idx = reg.status_fold_index

    assert idx.owns_state("product") is False
    assert idx.owns_state("product-strategy:product") is False
    assert idx.owns_state("requirement") is False
    assert idx.owns_state("product-strategy:requirement") is False

    product_cid = _cid("core:objectTypes", "product-strategy:product")
    assert idx.owns_state("product", kind_concept_id=product_cid) is False
    assert idx.owns_state("venture:asset") is True
    assert idx.owns_state("venture:tranche") is True
    assert idx.owns_state("dev:bug") is False

    # Authoritative kind_concept_id never falls through when a colliding bare name exists
    custom_cache = seed_concept_cache()
    grant_cid = _cid("core:objectTypes", "venture:grantTranche")
    tranche_cid = _cid("core:objectTypes", "venture:tranche")
    custom_cache.apply_event({
        "type": "ConceptCreated",
        "id": grant_cid,
        "scheme_id": SCHEME_IDS["core:objectTypes"],
        "slug": "venture:grantTranche",
        "pref_label": "Grant Tranche",
        "origin": "runtime",
        "status": "live",
        "behavior": {},
    })
    custom_cache.apply_event({
        "type": "ConceptLinked",
        "src_id": grant_cid,
        "rel_type": "BROADER",
        "tgt_id": tranche_cid,
    })
    colliding_asset_cid = _cid("core:objectTypes", "custom:product")
    custom_cache.apply_event({
        "type": "ConceptCreated",
        "id": colliding_asset_cid,
        "scheme_id": SCHEME_IDS["core:objectTypes"],
        "slug": "custom:product",
        "pref_label": "product",
        "origin": "runtime",
        "status": "live",
        "behavior": {"statuses": ["custom_open", "custom_closed"]},
    })
    c_idx = build_status_fold_index(reg.packs, concept_cache=custom_cache)
    assert c_idx.owns_state("venture:grantTranche", kind_concept_id=grant_cid) is True
    assert c_idx.owns_state("product", kind_concept_id=product_cid) is False
    assert c_idx.statuses_for("product", kind_concept_id=product_cid) == ()
    assert c_idx.pipeline_for("product", kind_concept_id=product_cid) is None
    assert c_idx.owns_state("product", kind_concept_id=colliding_asset_cid) is True

    # _object_kind_forms includes core:budget/core:risk and omits document genre core:spec
    forms = _object_kind_forms({})
    assert "budget" in forms and "core:budget" in forms
    assert "risk" in forms and "core:risk" in forms
    assert "spec" not in forms and "core:spec" not in forms


def test_pack_point_kinds_agree_across_live_and_journal_folds(tmp_path: Path, monkeypatch) -> None:
    from contextlib import closing
    from copy import deepcopy

    import yaml

    from tortoise import domain_loader
    from tortoise.consistency import _fold_journal, check_consistency
    from tortoise.projection import InMemoryProjection, _apply_one, fold

    packs = tmp_path / "packs"
    (packs / "acme").mkdir(parents=True)
    (packs / "acme" / "manifest.yaml").write_text(yaml.safe_dump({
        "name": "Acme Pack", "namespace": "acme", "version": "1.0.0",
        "ontology": {"extends": "core", "pointKinds": ["widget"]},
    }), encoding="utf-8")
    kind = "acme:widget"
    expected = dict.fromkeys(("added", "revised", "state", "set"), _cid("core:pointTypes", kind))
    events = [
        {"type": "PointAdded", "point": {
            "id": key, "content": key, "pointKind": kind if key == "added" else "statement",
        }} for key in expected
    ] + [
        {"type": "PointRevised", "id": "revised", "pointKind": kind},
        {"type": "EntityMutated", "op": "revise", "label": "Point", "id": "state",
         "state": {"pointKind": kind}},
        {"type": "EntityKindSet", "entityLabel": "Point", "entityId": "set", "kind": kind},
    ]

    def ids(points):
        return {key: row.get("kindConceptId") for key, row in points.items()}

    memory = InMemoryProjection()
    with monkeypatch.context() as active:
        active.setenv("TORTOISE_PACKS_DIR", str(packs))
        active.setattr(domain_loader, "_registry", None)
        cache = domain_loader._get_registry().concept_cache
        log = EventLog(str(tmp_path / "events.jsonl"))
        with closing(FalkorProjection(str(tmp_path / "live.db"), graph_name="pack_points")) as proj:
            for event in events:
                log.append(deepcopy(event))
                proj.apply(deepcopy(event))
                memory.apply(deepcopy(event))
            assert dict(proj.g.ro_query("MATCH (p:Point) RETURN p.id, p.kindConceptId").result_set) == expected
            assert not check_consistency(str(log.path), proj, record_state=False)["divergent_points"]
        for points in (memory.points, fold(deepcopy(events)), _fold_journal(deepcopy(events))):
            assert ids(points) == expected
        memory.rebuild(log, confirm_destructive=False)
        assert ids(memory.points) == expected

    # A new fold uses the current packs. A caller replaying with an explicit
    # catalog must still resolve every event against that catalog.
    assert fold(deepcopy(events[:1]))["added"].get("kindConceptId") is None
    injected = {}
    pins = set()
    for event in deepcopy(events):
        _apply_one(injected, event, pinned_kinds=pins, concept_cache=cache, resolve_added_kind=True)
    assert ids(injected) == expected


def test_promoted_point_types_follow_the_surviving_lifetime(tmp_path: Path) -> None:
    """A promotion can be the first, only or last snapshot of a Point."""
    from contextlib import closing
    from copy import deepcopy
    from unittest.mock import patch

    log = EventLog(str(tmp_path / "events.jsonl"))
    goal = _cid("core:pointTypes", "core:goal")
    statement = _cid("core:pointTypes", "core:statement")
    observation = resolve_kind_concept_id("observation", table="point")
    events = []
    before, after = [], []
    for event_type in ("PointPromoted", "OperatorPromoted"):
        for inferred in (True, False):
            for order in ("only", "before_delete", "after_delete"):
                key = f"{event_type}_{inferred}_{order}"
                point = {"id": key, "content": key}
                promote = {"type": event_type, "point": {
                    **point, "pointKind": "goal", "kindConceptId": goal,
                }}
                if inferred:
                    promote["_skos_inferred"] = ["kind"]
                add = {"type": "PointAdded", "point": {**point, "pointKind": "statement"}}
                delete = {"type": "EntityMutated", "op": "delete", "label": "Point", "id": key}
                if order == "only":
                    # An assignment before the first real snapshot had no target.
                    events.append({"type": "PointRevised", "id": key, "kindConceptId": statement})
                    events.append(promote)
                elif order == "before_delete":
                    events.extend([add, promote, delete, deepcopy(add)])
                else:
                    events.extend([add, delete, promote, {"type": "PointAdded", "point": point}])
                kind, cid = ("statement", statement) if order == "before_delete" else ("goal", goal)
                before.append([key, kind, cid, cid])
                revised = observation if inferred or order == "before_delete" else goal
                after.append([key, "observation", revised, revised])

    # Only state patches accept the raw point_kind alias. An unrecognized
    # later kind must not cause replay to derive an ID the live writer ignored.
    events.extend([
        {"type": "PointPromoted", "point": {"id": "alias", "content": "text", "point_kind": "goal"}},
        {"type": "PointAdded", "point": {"id": "alias", "content": "text", "pointKind": "custom:unmapped"}},
    ])
    before.append(["alias", "custom:unmapped", None, None])
    after.append(["alias", "observation", observation, observation])
    with closing(FalkorProjection(str(tmp_path / "promotions.db"), graph_name="test")) as proj:
        def types():
            return proj.g.ro_query(
                "MATCH (n:Point) OPTIONAL MATCH (n)-[:HAS_KIND]->(c:Concept) "
                "RETURN n.id, n.pointKind, n.kindConceptId, c.id ORDER BY n.id"
            ).result_set

        def emit(event):
            log.append(event)
            proj.apply(deepcopy(event))

        for event in events:
            emit(event)
        assert types() == sorted(before)
        proj.rebuild(log, confirm_destructive=True)
        assert types() == sorted(before)

        # Graph-only creations have no Add in the journal. A promotion
        # copies the effective ID, including any earlier explicit assignment.
        for entity in ("Point", "Operator"):
            for case, assignment, cid, revised in (
                ("inferred", None, statement, observation),
                ("same", statement, statement, statement),
                ("explicit", goal, goal, goal),
                ("revised", None, goal, goal),
            ):
                key = f"{entity}_{case}"
                payload: dict = {"id": key, "content": key, "pointKind": "statement"}
                if entity == "Operator":
                    payload["operator"] = {"op_type": "IMPL", "inputs": []}
                if assignment:
                    payload["kindConceptId"] = assignment
                proj.apply({"type": entity + "Added", "point": deepcopy(payload)})
                if case == "revised":
                    emit({"type": "PointRevised", "id": key, "kindConceptId": goal})
                if case in ("explicit", "revised"):
                    emit({"type": entity + "Promoted", "_skos_inferred": ["kind"],
                          "point": {**payload, "kindConceptId": goal}})
                before.append([key, "statement", cid, cid])
                after.append([key, "observation", revised, revised])
        # Only a recognized legacy kind derives an ID. It stays revisable.
        for key, raw, cid in (
            ("legacy", "statement", statement), ("unknown", "custom:unmapped", None),
        ):
            proj.g.query("CREATE (:Point {id:$id, content:$id, pointKind:$kind})",
                         params={"id": key, "kind": raw})
            before.append([key, raw, cid, cid])
            after.append([key, "observation", observation, observation])
        # A malformed promotion cannot suppress reconstruction of valid rows.
        log.append({"type": "PointPromoted", "point": {"id": ["invalid"]}})

        def set_pin(value):
            proj._exec_skos_cypher(
                proj.g, "MATCH (m:Meta {key:'skos:Point:Point_same'}) SET m.kind=$value",
                {"value": value},
            )

        intact = types()
        set_pin(123)
        with pytest.raises(RuntimeError, match="BEFORE"):
            proj.rebuild_all(str(tmp_path), confirm_destructive=True)
        assert types() == intact
        set_pin(statement)

        # Interrupt after a graph-only Point becomes visible but before its
        # relationships are restored. A retry must preserve even an explicit
        # assignment that currently equals the inferred one.
        sync = proj._sync_entity_kind_concept_edges

        def interrupt(label, field, key, **kwargs):
            if label == "Point" and key == "Point_same":
                raise InterruptedError("interrupted before linking Point")
            return sync(label, field, key, **kwargs)

        with (
            patch.object(proj, "_sync_entity_kind_concept_edges", interrupt),
            pytest.raises(InterruptedError, match="interrupted before linking Point"),
        ):
            proj.rebuild_all(str(tmp_path), confirm_destructive=True)
        assert proj.g.ro_query(
            "MATCH (n:Point {id:'Point_same'}) RETURN n.kindConceptId"
        ).result_set == [[statement]]
        for _ in range(2):
            proj.rebuild_all(str(tmp_path), confirm_destructive=True)
            assert types() == sorted(before)
        for key, *_ in before:
            emit({"type": "PointRevised", "id": key, "pointKind": "observation"})
        assert types() == sorted(after)
        proj.rebuild_all(str(tmp_path), confirm_destructive=True)
        assert types() == sorted(after)


def test_deduplicated_graph_only_points_keep_type_assignments_on_rebuild(tmp_path: Path) -> None:
    """Adding evidence to a survivor must not change who controls its type."""
    from contextlib import closing
    from unittest.mock import patch

    from tortoise.projection import _replay_write_scope

    goal = _cid("core:pointTypes", "core:goal")
    statement = _cid("core:pointTypes", "core:statement")
    observation = _cid("core:pointTypes", "core:observation")
    journal = tmp_path / "journal"
    journal.mkdir()
    with closing(TortoiseSDK(
        str(tmp_path / "fold.db"), event_log_path=str(journal / "events.jsonl"),
        _skip_embed_warmup=True,
    )) as sdk:
        sdk._ensure_type_schemes_seeded()
        proj = sdk._get_proj()
        for key, assigned in (("explicit", goal), ("same", statement), ("inferred", None)):
            content = f"Graph-only claim for the {key} case."
            point = {"id": key, "pointKind": "statement", "content": content}
            if assigned:
                point["kindConceptId"] = assigned
            # Restore a Point whose creation predates the current journal.
            with _replay_write_scope():
                proj.apply({"type": "PointAdded", "point": point})
                proj.apply({"type": "ConfidenceChanged", "id": key,
                            "posterior_alpha": 9.0, "posterior_beta": 1.0})
            hit = sdk._create_point("statement", content, dedup=True, extractedFrom=f"session:{key}")
            assert hit["id"] == key
            if key == "inferred":
                continue  # Only the pre-rebuild snapshot knows this belief.
            # The journal can be ahead of the cache at restart. Preserving
            # an assignment must not undo a later belief update or clear.
            sdk._get_event_log().append({
                "type": "ConfidenceChanged", "id": key,
                "posterior_alpha": None if key == "same" else 1.0,
                "posterior_beta": None if key == "same" else 3.0,
            })

        def types():
            return proj.g.ro_query(
                "MATCH (p:Point) OPTIONAL MATCH (p)-[:HAS_KIND]->(c:Concept) "
                "RETURN p.id, p.kindConceptId, c.id ORDER BY p.id"
            ).result_set

        before = [["explicit", goal, goal], ["inferred", statement, statement], ["same", statement, statement]]
        assert types() == before
        # Interrupt after the graph has been cleared. The retry has only
        # the durable snapshot and the journal to reconstruct the survivor.
        with (
            patch.object(proj, "_upsert_point_props", side_effect=InterruptedError("before first Point")),
            pytest.raises(InterruptedError, match="before first Point"),
        ):
            proj.rebuild_all(str(journal), confirm_destructive=True)
        assert types() == []
        proj.rebuild_all(str(journal), confirm_destructive=True)
        assert types() == before
        assert proj.g.ro_query(
            "MATCH (p:Point) RETURN p.id, p.posterior_alpha, p.posterior_beta ORDER BY p.id"
        ).result_set == [["explicit", 1.0, 3.0], ["inferred", 9.0, 1.0], ["same", None, None]]
        for key, *_ in before:
            sdk._update_point(key, pointKind="observation")
        after = [["explicit", goal, goal], ["inferred", observation, observation], ["same", statement, statement]]
        assert types() == after
        proj.rebuild_all(str(journal), confirm_destructive=True)
        assert types() == after


def _evict_sources(proj: FalkorProjection, urls: list[str]) -> None:
    """Drop only the cache copies and confirm every requested Source was present."""
    from tortoise.projection import _replay_write_scope

    with _replay_write_scope():
        removed = proj.g.query(
            "MATCH (s:Source) WHERE s.url IN $urls DETACH DELETE s RETURN count(s)",
            params={"urls": urls},
        )
    assert removed.result_set == [[len(urls)]]


def test_explicit_types_survive_eviction_but_end_on_deletion(tmp_path: Path) -> None:
    """#16191 — replay keeps the last explicit assignment until the id is deleted."""
    from contextlib import closing
    from copy import deepcopy

    from tortoise.projection import InMemoryProjection, fold
    from tortoise.source_identity import deterministic_source_id

    goal = _cid("core:pointTypes", "core:goal")
    statement = _cid("core:pointTypes", "core:statement")
    brief = resolve_kind_concept_id("brief", table="document")
    plan = resolve_kind_concept_id("planDoc", table="document")
    assert brief and plan and plan != brief

    def point(key, **props):
        return {"type": "PointAdded", "point": {"id": key, "content": key, **props}}

    document = resolve_kind_concept_id("document", table="source")
    transcript = resolve_kind_concept_id("transcript", table="document")
    assert document and transcript and transcript != brief
    issue = _cid("core:sourceTypes", "core:github_issue")
    review = _cid("core:eventTypes", "core:review")
    connector = "https://example.test/connector"
    corpus = "https://example.test/corpus"
    retired = "https://example.test/original"
    former = "https://example.test/old"
    current = "https://example.test/new"
    derived_id = deterministic_source_id(former)
    report = "report.md"
    moved_report = "moved-report.md"
    extraction = "https://example.test/extraction"
    variant = "https://example.test/variant?utm_source=first"
    evicted_sources = ["doc_abc", connector, corpus, current, extraction, variant, "session:one"]
    old = [
        point(key, pointKind="goal", kindConceptId=goal)
        for key in ("keep", "merged", "cold", "deleted", "bare", "id_only")
    ]
    old += [
        {"type": "DocumentCreated", "id": "doc_abc", "title": "Decision",
         "document_kind": "transcript", "genreConceptId": brief},
        {"type": "SourceCreated", "url": connector, "sourceKind": "document",
         "kindConceptId": issue},
        {"type": "SourceCreated", "id": "src_corpus", "url": retired,
         "sourceKind": "document", "kindConceptId": issue, "genreConceptId": brief},
        {"type": "EntityMutated", "op": "revise", "label": "Source", "id": "src_corpus",
         "state": {"url": corpus, "canonicalUrl": corpus}},
        # Unlike src_corpus, this Source's old URL still computes its immutable ID.
        {"type": "SourceCreated", "url": former, "sourceKind": "document",
         "kindConceptId": issue, "genreConceptId": brief},
        {"type": "EntityMutated", "op": "revise", "label": "Source", "id": derived_id,
         "state": {"url": current, "canonicalUrl": current}},
        {"type": "SourceCreated", "url": report, "sourceKind": "document",
         "kindConceptId": issue, "genreConceptId": brief},
        {"type": "EntityMutated", "op": "revise", "label": "Source",
         "id": deterministic_source_id(report),
         "state": {"url": moved_report, "canonicalUrl": moved_report}},
        {"type": "SourceCreated", "id": "src_extract", "url": extraction, "sourceKind": "document",
         "kindConceptId": issue, "genreConceptId": brief},
        {"type": "SourceCreated", "id": "src_variant", "url": variant, "sourceKind": "document",
         "kindConceptId": issue, "genreConceptId": brief},
        {"type": "SourceCreated", "id": "src_opaque", "url": "session:one",
         "sourceKind": "document", "documentKind": "brief",
         "kindConceptId": issue, "genreConceptId": brief},
        {"type": "EntityKindSet", "entityLabel": "Point", "entityId": "merged",
         "kindConceptId": goal},
        {"type": "PointRevised", "id": "deleted", "kindConceptId": goal},
        # An inferred snapshot can repeat the current ID without taking
        # ownership of it. A later explicit snapshot can replace it.
        {**point("revised", pointKind="statement", kindConceptId=statement),
         "_skos_inferred": ["kind"]},
        {"type": "PointRevised", "id": "revised", "kindConceptId": goal},
        {**point("revised", pointKind="statement", kindConceptId=goal),
         "_skos_inferred": ["kind"]},
        point("replaced", pointKind="statement"),
        {"type": "PointRevised", "id": "replaced", "kind_concept_id": goal},
        {"type": "EntityKindSet", "entityLabel": "Point", "entityId": "replaced",
         "kindConceptId": goal},
        point("replaced", pointKind="statement", kindConceptId=statement),
        # A repeated creation can change the raw kind without resolving
        # a replacement. A recognized one supersedes an earlier inference.
        point("unknown", pointKind="statement"),
        {"type": "PointRevised", "id": "unknown", "pointKind": "goal",
         "kindConceptId": goal, "_skos_inferred": ["kind"]},
        point("unknown", pointKind="custom:unknown"),
        point("raw", pointKind="statement"),
        {"type": "EntityKindSet", "entityLabel": "Point", "entityId": "raw", "kind": "goal"},
        point("raw", pointKind="statement", kindConceptId=" "),
        point("alias", pointKind="statement"),
        {"type": "PointRevised", "id": "alias", "kindConceptId": " ", "kind_concept_id": goal},
        {"type": "PointRevised", "id": "alias", "pointKind": "observation"},
        point("state", pointKind="statement"),
        {"type": "EntityMutated", "op": "revise", "label": "Point", "id": "state",
         "state": {"kindConceptId": goal}},
        {"type": "EntityMutated", "op": "revise", "label": "Point", "id": "state",
         "state": {"kindConceptId": None, "pointKind": "observation"}},
        point("state", pointKind="statement"),
        point("inferred", pointKind="statement"),
        {"type": "EntityMutated", "op": "revise", "label": "Point", "id": "inferred",
         "state": {"pointKind": "goal"}},
        point("inferred", pointKind="custom:unknown"),
        point("set", pointKind="statement"),
        {"type": "EntityKindSet", "entityLabel": "Point", "entityId": "set",
         "kind_concept_id": " ", "kindConceptId": goal},
        {"type": "PointRevised", "id": "set", "pointKind": "statement"},
        {"type": "SourceCreated", "id": "src_keep", "url": "https://example.test/kept",
         "sourceKind": "document", "documentKind": "brief",
         "kindConceptId": document, "genreConceptId": brief},
    ]
    deletes = [
        {"type": "PointsMerged", "keep_id": "keep", "merge_ids": ["merged", "cold", "bare"]},
        {"type": "EntityMutated", "op": "delete", "label": "Point", "id": "deleted"},
        {"type": "EntityMutated", "op": "delete", "label": "Point", "id": "id_only"},
        {"type": "SessionDeleted", "id": "one"},
    ]
    new = [
        point(key, pointKind="statement")
        for key in ("merged", "cold", "deleted")
    ] + [
        point("bare"),
        point("id_only", kindConceptId=statement),
        # These references supply no Source assignments. Even the explicit
        # review classification belongs to the Event alone.
        {"type": "EventRecorded", "id": "e_abc", "eventKind": "decision",
         "kindConceptId": review,
         "objectType": "Document", "object": "doc_abc", "sourceUrl": connector},
        {"type": "EventRecorded", "id": "e_retired", "eventKind": "decision", "sourceUrl": retired},
        {"type": "EventRecorded", "id": "e_former", "eventKind": "decision", "sourceUrl": former},
        {"type": "EventRecorded", "id": "e_by_id", "eventKind": "decision", "sourceUrl": derived_id},
        # A Document reference uses its literal id, even if it was once another Source's URL.
        {"type": "EventRecorded", "id": "e_report", "eventKind": "decision",
         "objectType": "Document", "object": report},
        {"type": "DocumentCreated", "id": "doc_child", "title": "Child", "source_url": corpus},
        point("keep", pointKind="custom:unknown", extractedFrom=extraction),
        {"type": "EntityMutated", "op": "revise", "label": "Source", "id": "src_keep",
         "state": {"title": "v2", "kindConceptId": None, "genreConceptId": " ",
                   "documentKind": "unregistered"}},
        {"type": "SourceCreated", "id": "src_opaque", "url": "session:one",
         "sourceKind": "document", "documentKind": "planDoc"},
        {"type": "PointRevised", "id": "revised", "pointKind": "observation"},
        {"type": "PointRevised", "id": "replaced", "pointKind": "observation"},
        # Restore by id, revise just the genre, then restore through a URL variant.
        {"type": "EventRecorded", "id": "e_id", "eventKind": "decision",
         "objectType": "Document", "object": "src_variant"},
        {"type": "EntityKindSet", "entityLabel": "Source", "entityId": "src_variant",
         "genreConceptId": plan},
    ]
    again = {"type": "EventRecorded", "id": "e_url", "eventKind": "decision",
             "sourceUrl": "https://example.test/variant?utm_source=again"}
    events = old + deletes + new + [again]
    log = EventLog(str(tmp_path / "events.jsonl"))
    for event in events:
        log.append(event)

    expected = [[key, cid, cid] for key, cid in (
        ("alias", goal), ("bare", None), ("cold", statement), ("deleted", statement),
        ("id_only", statement), ("inferred", goal), ("keep", goal),
        ("merged", statement), ("raw", statement), ("replaced", statement),
        ("revised", goal), ("set", goal), ("state", goal), ("unknown", goal),
    )]
    with closing(FalkorProjection(str(tmp_path / "live.db"), graph_name="test")) as proj:
        def check_types():
            assert proj.g.ro_query(
                "MATCH (n:Point) OPTIONAL MATCH (n)-[:HAS_KIND]->(c:Concept) "
                "RETURN n.id, n.kindConceptId, c.id ORDER BY n.id"
            ).result_set == expected
            assert proj.g.ro_query(
                "MATCH (n:Point) WHERE n.id IN ['bare', 'id_only'] "
                "RETURN n.id, n.pointKind ORDER BY n.id"
            ).result_set == [["bare", None], ["id_only", None]]
            assert proj.g.ro_query(
                "MATCH (s:Source {id:'src_keep'})-[:HAS_KIND]->(c:Concept), "
                "(s)-[:HAS_GENRE]->(d:Concept) "
                "RETURN s.title, s.kindConceptId, c.id, s.genreConceptId, d.id"
            ).result_set == [["v2", document, document, brief, brief]]

            assert proj.g.ro_query(
                "MATCH (e:Event {eventId:'e_abc'})-[:HAS_KIND]->(c:Concept) "
                "RETURN e.kindConceptId, c.id"
            ).result_set == [[review, review]]
            assert proj.g.ro_query(
                "MATCH (s:Source)-[:references]->(:Event {eventId:'e_url'}) "
                "RETURN s.id, s.url"
            ).result_set == [["src_variant", variant]]
            assert proj.g.ro_query(
                "MATCH (:Event {eventId:'e_report'})-[:produces]->(s:Source) "
                "OPTIONAL MATCH (s)-[:HAS_KIND]->(k:Concept) "
                "OPTIONAL MATCH (s)-[:HAS_GENRE]->(g:Concept) "
                "RETURN s.id, s.url, s.kindConceptId, k.id, s.genreConceptId, g.id"
            ).result_set == [[report, report, document, document, transcript, transcript]]
            assert proj.g.ro_query(
                "MATCH (e:Event) WHERE e.eventId IN ['e_former','e_by_id'] "
                "OPTIONAL MATCH (s:Source)-[:references]->(e) "
                "RETURN e.eventId, s.id, s.url, s.canonicalUrl ORDER BY e.eventId"
            ).result_set == [["e_by_id", derived_id, current, current], ["e_former", None, None, None]]
            assert proj.g.ro_query(
                "MATCH (s:Source) WHERE s.url IN $urls "
                "OPTIONAL MATCH (s)-[:HAS_KIND]->(k:Concept) "
                "OPTIONAL MATCH (s)-[:HAS_GENRE]->(g:Concept) "
                "RETURN s.id, s.kindConceptId, k.id, s.genreConceptId, g.id ORDER BY s.url",
                params={"urls": [*evicted_sources, retired, former, again["sourceUrl"]]},
            ).result_set == [
                ["doc_abc", document, document, brief, brief],
                [deterministic_source_id(connector), issue, issue, None, None],
                ["src_corpus", issue, issue, brief, brief],
                ["src_extract", issue, issue, brief, brief],
                [derived_id, issue, issue, brief, brief],
                [deterministic_source_id(retired), document, document, None, None],
                ["src_variant", issue, issue, plan, plan],
                ["src_opaque", document, document, plan, plan],
            ]

        for event in old:
            proj.apply(deepcopy(event))
        # Drop the cache copies only. The keeper has no deletion record.
        proj.g.query("MATCH (n:Point) WHERE n.id IN ['keep', 'cold', 'deleted'] DETACH DELETE n")
        _evict_sources(proj, [*evicted_sources, moved_report])
        for event in deletes + new:
            proj.apply(deepcopy(event))
        _evict_sources(proj, [variant])
        proj.apply(deepcopy(again))
        check_types()
        proj.rebuild(log, confirm_destructive=True)
        check_types()
        proj.rebuild_all(str(tmp_path), confirm_destructive=True)
        check_types()
        # A rebuild must preserve the assignment for future writes as well.
        for key in ("revised", "replaced"):
            proj.apply({"type": "PointRevised", "id": key, "pointKind": "decision"})
        check_types()

    memory = InMemoryProjection()
    for event in deepcopy(events):
        memory.apply(event)
    from tortoise.consistency import _fold_journal

    derived: set[str] = set()
    journal = _fold_journal(deepcopy(events), derived_kcid_ids=derived)
    assert "raw" in derived and not derived.intersection({"alias", "set", "state"})
    for points in (memory.points, fold(deepcopy(events)), journal):
        assert {key: row.get("kindConceptId") for key, row in points.items()} == {
            key: cid for key, cid, _ in expected
        }


def test_source_renames_keep_types_with_the_original_id(tmp_path: Path) -> None:
    """A reused address starts independently, including after eviction and replay."""
    from contextlib import closing

    from tortoise.source_identity import deterministic_source_id

    issue = _cid("core:sourceTypes", "core:github_issue")
    brief = resolve_kind_concept_id("brief", table="document")
    document = resolve_kind_concept_id("document", table="source")
    assert brief and document and document != issue
    journal = tmp_path / "journal"
    journal.mkdir()
    log_path = str(journal / "events.jsonl")
    log = EventLog(log_path)
    cases = []
    owners = {}
    for mode in ("sdk", "by_url", "by_id", "collision", "reuse"):
        key = f"src_{mode}"
        old = f"https://example.test/old-{mode}"
        current = f"https://example.test/new-{mode}"
        url = current + "?utm_source=first"
        owners[mode] = deterministic_source_id(old)
        if mode == "reuse":
            key = owners[mode]
        if mode == "collision":
            key = collision_url = old
        if mode == "by_url":
            current = "https://example.test/explicit-canonical"
        cases.append((mode, key, old, current, url))
        log.append({"type": "SourceCreated", "id": key, "url": old, "sourceKind": "document",
                    "kindConceptId": issue, "genreConceptId": brief})
        if mode != "sdk":
            # Older journals name a Source by URL or omit the derived field.
            state = {"url": url}
            if mode == "by_url":
                state["canonicalUrl"] = current
            log.append({"type": "EntityMutated", "label": "Source", "op": "revise",
                        "id": old if mode == "by_url" else key, "state": state})

    with closing(TortoiseSDK(str(tmp_path / "rename.db"), event_log_path=log_path,
                             _skip_embed_warmup=True)) as sdk:
        proj = sdk._get_proj()
        proj.rebuild(log, confirm_destructive=True)
        _, _, before, _, after = cases[0]
        assert sdk.update_knowledge(before, url=after)["url"] == after
        assert proj.g.ro_query(
            "MATCH (s:Source) WHERE s.id IN $ids "
            "RETURN s.id, s.url, s.canonicalUrl ORDER BY s.id",
            params={"ids": [case[1] for case in cases]},
        ).result_set == sorted([key, url, current] for _, key, _, current, url in cases)

        reused = cases[-1][2]
        owners["reuse"] = sdk.register_source(reused, "document")["id"]
        assert owners["reuse"] != deterministic_source_id(reused)

        def check_links():
            for mode, key, old, current, url in cases:
                assert proj.g.ro_query(
                    "MATCH (s:Source)-[:references]->(e:Event) WHERE e.eventId IN $events "
                    "OPTIONAL MATCH (s)-[:HAS_KIND]->(k:Concept) "
                    "OPTIONAL MATCH (s)-[:HAS_GENRE]->(g:Concept) "
                    "RETURN e.eventId, s.id, s.url, s.canonicalUrl, "
                    "s.kindConceptId, k.id, s.genreConceptId, g.id ORDER BY e.eventId",
                    params={"events": [mode + "_new", mode + "_old"]},
                ).result_set == [
                    [mode + "_new", key, url, current, issue, issue, brief, brief],
                    [mode + "_old", owners[mode], old, old,
                     document, document, None, None],
                ]

        owners["collision"] = sdk.register_source("https://example.test/other", "document")["id"]
        sdk.update_knowledge(owners["collision"], url=collision_url)
        _evict_sources(proj, [reused, *(case[4] for case in cases)])
        # A cold ID still outranks the identical URL of a live replacement.
        assert sdk.update_knowledge(collision_url, kindConceptId=issue, genreConceptId=brief) == {}
        assert not sdk._delete(collision_url)
        _evict_sources(proj, [collision_url])
        for mode, _, old, current, _ in cases:
            for suffix, ref in (("_old", old), ("_new", current)):
                sdk._apply_and_journal(proj, {"type": "EventRecorded", "id": mode + suffix,
                                              "eventKind": "decision", "sourceUrl": ref})
        check_links()
        proj.rebuild(log, confirm_destructive=True)
        check_links()
        proj.rebuild_all(str(journal), confirm_destructive=True)
        check_links()


def test_source_registration_keeps_a_current_owner_after_eviction(tmp_path: Path) -> None:
    """A confirmed title edit must survive the same journal replay as a warm re-registration."""
    from contextlib import closing

    journal = str(tmp_path / "events.jsonl")
    with closing(TortoiseSDK(str(tmp_path / "registration.db"), event_log_path=journal,
                             _skip_embed_warmup=True)) as sdk:
        proj = sdk._get_proj()
        issue = resolve_kind_concept_id("github_issue", table="source")
        assert issue
        expected = []
        for mode in ("cold", "inferred", "warm"):
            url = f"https://example.test/{mode}"
            if mode == "inferred":
                owner = sdk.register_source(url, "github_issue")["id"]
            else:
                owner = sdk.register_source(url, "document", kindConceptId=issue)["id"]
            canonical = url + "/canonical"
            sdk.update_knowledge(owner, canonicalUrl=canonical)
            if mode != "warm":
                _evict_sources(proj, [url])
            assert sdk.register_source(url, "document")["id"] == owner
            edited = sdk.update_knowledge(url if mode == "inferred" else owner, title=mode)
            assert (edited["id"], edited["title"]) == (owner, mode)
            sdk._apply_and_journal(proj, {"type": "EventRecorded", "id": mode,
                                          "eventKind": "decision", "sourceUrl": canonical})
            raw_kind = "github_issue" if mode == "inferred" else "document"
            expected.append([url, owner, mode, issue, issue, raw_kind, canonical])

        def check():
            assert proj.g.ro_query(
                "MATCH (s:Source) OPTIONAL MATCH (s)-[:HAS_KIND]->(c:Concept) "
                "RETURN s.url,s.id,s.title,s.kindConceptId,c.id,s.sourceKind,s.canonicalUrl ORDER BY s.url"
            ).result_set == expected
            assert proj.g.ro_query(
                "MATCH (s:Source)-[:references]->(e:Event) RETURN e.eventId,s.id ORDER BY e.eventId"
            ).result_set == [[row[2], row[1]] for row in expected]

        check()
        proj.rebuild(EventLog(journal), confirm_destructive=True)
        check()
