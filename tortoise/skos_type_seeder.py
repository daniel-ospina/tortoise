"""Unified SKOS Type Scheme Seeder & Dual Manifest Compiler (#15783).

Ref: #15705 Phase 3 — unifies all core & expansion-pack entity/document/source
kinds onto the six governed SKOS Type Schemes:

- ``core:objectTypes`` (root ``core:Object``)
- ``core:subjectTypes`` (root ``core:Subject``)
- ``core:pointTypes`` (root ``core:Point``)
- ``core:eventTypes`` (root ``core:Event``)
- ``core:sourceTypes`` (root ``core:Source``)
- ``core:documentGenres`` (root ``core:Document``)

Supports dual compilation of:
1. Native SKOS ``ontology.concepts:`` blocks in pack manifests, AND
2. Legacy pack YAML (``objectKinds``, ``pointKinds``, ``eventKinds``,
   ``documentKinds``, ``sourceKinds``, ``subclassOf``, ``equivalentTo``,
   ``kindDefs``), applying the 10 owner-approved hierarchy rulings for the
   7 shipped packs without mutating ``docs/ONTOLOGY.md``.
"""

from __future__ import annotations

import contextlib
import copy
import json
import logging
import sys
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

from tortoise.concept_cache import (
    SKOS_REL_TYPES,
    ConceptCache,
    deterministic_concept_id,
    deterministic_scheme_id,
)
from tortoise.skos_kind_resolver import (
    ALL_TYPE_SCHEME_SLUGS,
    CORE_DOCUMENT_GENRES_SCHEME,
    CORE_EVENT_TYPES_SCHEME,
    CORE_OBJECT_TYPES_SCHEME,
    CORE_OTHER_SLUG,
    CORE_POINT_TYPES_SCHEME,
    CORE_SOURCE_TYPES_SCHEME,
    CORE_SUBJECT_TYPES_SCHEME,
    SCHEME_IDS,
)

log = logging.getLogger(__name__)

#: Metadata for each of the 6 Core Type Schemes.
SCHEME_SPECS: tuple[tuple[str, str, str, str], ...] = (
    (
        CORE_OBJECT_TYPES_SCHEME,
        "Object Types",
        "Semantic Object kind taxonomy rooted at core:Object.",
        "core:Object",
    ),
    (
        CORE_SUBJECT_TYPES_SCHEME,
        "Subject Types",
        "Semantic Subject kind taxonomy rooted at core:Subject.",
        "core:Subject",
    ),
    (
        CORE_POINT_TYPES_SCHEME,
        "Point Types",
        "Epistemic Point kind taxonomy rooted at core:Point.",
        "core:Point",
    ),
    (
        CORE_EVENT_TYPES_SCHEME,
        "Event Types",
        "Episodic Event kind taxonomy rooted at core:Event.",
        "core:Event",
    ),
    (
        CORE_SOURCE_TYPES_SCHEME,
        "Source Types",
        "Provenance Source kind taxonomy rooted at core:Source.",
        "core:Source",
    ),
    (
        CORE_DOCUMENT_GENRES_SCHEME,
        "Document Genres",
        "Document genre taxonomy rooted at core:Document.",
        "core:Document",
    ),
)

_SHIPPED_PACK_NAMESPACES: frozenset[str] = frozenset({
    "agent-ops",
    "dev",
    "finance",
    "gtm",
    "portfolio",
    "marketing",
    "product-strategy",
    "pm",
    "venture",
})

#: Core ``core:objectTypes`` kinds retired from active extraction menus (#16895).
#: ``tag`` retired in Phase 3 (#15783); ``user`` retired by decision
#: ``1a28e893245-9f5786e1b52e`` (Subject-vs-Object boundary — bulk individual
#: end-users stay in external systems of record). Both remain seeded and
#: readable/resolvable with ``status: deprecated`` for historical rows.
_DEPRECATED_CORE_OBJECT_KINDS: frozenset[str] = frozenset({"tag", "user"})


def deprecated_core_object_slugs() -> frozenset[str]:
    """Full slugs of core Object kinds retired from active extraction menus."""
    return frozenset(f"core:{kind}" for kind in _DEPRECATED_CORE_OBJECT_KINDS)

# CORE_DOCUMENT_GENRES_SCHEME is deliberately omitted so top-level document
# genres and pack documentKinds without overrides remain rootless (broader=[])
# and never leak into core:Document entity-kind expansion / read_filter_kinds.
_CORE_ENTITY_ROOT_BY_SCHEME: dict[str, str] = {
    CORE_OBJECT_TYPES_SCHEME: "core:Object",
    CORE_SUBJECT_TYPES_SCHEME: "core:Subject",
    CORE_POINT_TYPES_SCHEME: "core:Point",
    CORE_EVENT_TYPES_SCHEME: "core:Event",
    CORE_SOURCE_TYPES_SCHEME: "core:Source",
}

_SCHEME_FOR_CORE_PARENT_NAME: dict[str, str] = {
    # Object roots & children
    "Object": CORE_OBJECT_TYPES_SCHEME,
    "Problem": CORE_OBJECT_TYPES_SCHEME,
    "WorkItem": CORE_OBJECT_TYPES_SCHEME,
    "Project": CORE_OBJECT_TYPES_SCHEME,
    "agreement": CORE_OBJECT_TYPES_SCHEME,
    "standard": CORE_OBJECT_TYPES_SCHEME,
    "rule": CORE_OBJECT_TYPES_SCHEME,
    "risk": CORE_OBJECT_TYPES_SCHEME,
    "budget": CORE_OBJECT_TYPES_SCHEME,
    "indicator": CORE_OBJECT_TYPES_SCHEME,
    "target": CORE_OBJECT_TYPES_SCHEME,
    "goal": CORE_OBJECT_TYPES_SCHEME,
    "outcome": CORE_OBJECT_TYPES_SCHEME,
    "plan": CORE_OBJECT_TYPES_SCHEME,
    "strategy": CORE_OBJECT_TYPES_SCHEME,
    "skill": CORE_OBJECT_TYPES_SCHEME,
    "tool": CORE_OBJECT_TYPES_SCHEME,
    "user": CORE_OBJECT_TYPES_SCHEME,
    "workflow": CORE_OBJECT_TYPES_SCHEME,
    "other": CORE_OBJECT_TYPES_SCHEME,
    "tag": CORE_OBJECT_TYPES_SCHEME,
    # Subject
    "Subject": CORE_SUBJECT_TYPES_SCHEME,
    "naturalPerson": CORE_SUBJECT_TYPES_SCHEME,
    "legalPerson": CORE_SUBJECT_TYPES_SCHEME,
    "organization": CORE_SUBJECT_TYPES_SCHEME,
    "team": CORE_SUBJECT_TYPES_SCHEME,
    "role": CORE_SUBJECT_TYPES_SCHEME,
    "agent": CORE_SUBJECT_TYPES_SCHEME,
    # Point
    "Point": CORE_POINT_TYPES_SCHEME,
    "statement": CORE_POINT_TYPES_SCHEME,
    # Event
    "Event": CORE_EVENT_TYPES_SCHEME,
    # Source
    "Source": CORE_SOURCE_TYPES_SCHEME,
    # Document
    "Document": CORE_DOCUMENT_GENRES_SCHEME,
    "research": CORE_DOCUMENT_GENRES_SCHEME,
    "brief": CORE_DOCUMENT_GENRES_SCHEME,
    "spec": CORE_DOCUMENT_GENRES_SCHEME,
}

# Owner-approved hierarchy overrides for the 7 shipped packs (#15783 Rulings 1-8).
# Maps full kind slug -> (scheme_slug, broader_parent_slug).
_SHIPPED_PARENT_OVERRIDES: dict[str, tuple[str, str]] = {
    # Ruling 1: Problem subtree & detach incident/risk to Object
    "dev:bug": (CORE_OBJECT_TYPES_SCHEME, "core:Problem"),
    "dev:technicalDebt": (CORE_OBJECT_TYPES_SCHEME, "core:Problem"),
    "product-strategy:customerProblem": (CORE_OBJECT_TYPES_SCHEME, "core:Problem"),
    "dev:incident": (CORE_OBJECT_TYPES_SCHEME, "core:Object"),
    # Ruling 2: feature/requirement detached to Object; condition -> requirement;
    # core:rule lives directly under core:Object (linked RELATED <-> core:standard, #14936)
    "product-strategy:feature": (CORE_OBJECT_TYPES_SCHEME, "core:Object"),
    "product-strategy:requirement": (CORE_OBJECT_TYPES_SCHEME, "core:Object"),
    "venture:condition": (CORE_OBJECT_TYPES_SCHEME, "product-strategy:requirement"),
    # #16871: composable gtm pack; its ideal customer profile narrows the
    # product-strategy customer segment concept.
    "gtm:icp": (CORE_OBJECT_TYPES_SCHEME, "product-strategy:customerSegment"),
    # Ruling 3: customer/competitor moved to core:subjectTypes under core:Subject
    "product-strategy:customer": (CORE_SUBJECT_TYPES_SCHEME, "core:Subject"),
    "product-strategy:competitor": (CORE_SUBJECT_TYPES_SCHEME, "core:Subject"),
    # Ruling 4: Project / WorkItem consolidation; pm:sprint directly under Object
    "dev:epic": (CORE_OBJECT_TYPES_SCHEME, "core:Project"),
    "venture:program": (CORE_OBJECT_TYPES_SCHEME, "core:Project"),
    "marketing:campaign": (CORE_OBJECT_TYPES_SCHEME, "core:Project"),
    "dev:issue": (CORE_OBJECT_TYPES_SCHEME, "core:WorkItem"),
    "dev:pullRequest": (CORE_OBJECT_TYPES_SCHEME, "core:WorkItem"),
    # #16665: `pm:card` is the declared supertype of `pm:issue` (see the pack's
    # `card` definition), so `issue` sits under `card`, which sits under
    # `core:WorkItem`. `dev:issue` is EXACT_MATCH with `pm:issue`, so a WorkItem
    # read still reaches both spellings through the chain.
    "pm:issue": (CORE_OBJECT_TYPES_SCHEME, "pm:card"),
    "pm:card": (CORE_OBJECT_TYPES_SCHEME, "core:WorkItem"),
    "marketing:content": (CORE_OBJECT_TYPES_SCHEME, "core:WorkItem"),
    # #17449: marketing:talkingPoint specializes core:statement in core:pointTypes.
    "marketing:talkingPoint": (CORE_POINT_TYPES_SCHEME, "core:statement"),
    "venture:actionItem": (CORE_OBJECT_TYPES_SCHEME, "core:WorkItem"),
    "pm:sprint": (CORE_OBJECT_TYPES_SCHEME, "core:Object"),
    # Ruling 5: technical component/interface/infrastructure/code hierarchy
    "dev:api": (CORE_OBJECT_TYPES_SCHEME, "product-strategy:interface"),
    "dev:software": (CORE_OBJECT_TYPES_SCHEME, "product-strategy:component"),
    "dev:database": (CORE_OBJECT_TYPES_SCHEME, "dev:infrastructure"),
    "dev:code": (CORE_OBJECT_TYPES_SCHEME, "core:Object"),
    # Ruling 6: agreements & venture siblings under Object
    "venture:fundingAgreement": (CORE_OBJECT_TYPES_SCHEME, "core:agreement"),
    "portfolio:mandate": (CORE_OBJECT_TYPES_SCHEME, "core:agreement"),
    "venture:investment": (CORE_OBJECT_TYPES_SCHEME, "core:Object"),
    "venture:tranche": (CORE_OBJECT_TYPES_SCHEME, "core:Object"),
    "venture:asset": (CORE_OBJECT_TYPES_SCHEME, "core:Object"),
    # Ruling 7: core:documentGenres hierarchy
    "dev:deployRunbook": (CORE_DOCUMENT_GENRES_SCHEME, "dev:runbook"),
    "product-strategy:marketResearch": (CORE_DOCUMENT_GENRES_SCHEME, "core:research"),
    "product-strategy:competitiveAnalysis": (CORE_DOCUMENT_GENRES_SCHEME, "core:research"),
    "marketing:contentBrief": (CORE_DOCUMENT_GENRES_SCHEME, "core:brief"),
    "product-strategy:productSpec": (CORE_DOCUMENT_GENRES_SCHEME, "core:spec"),
    "product-strategy:featureSpec": (CORE_DOCUMENT_GENRES_SCHEME, "core:spec"),
    "dev:apiSpec": (CORE_DOCUMENT_GENRES_SCHEME, "core:spec"),
    "dev:architectureDoc": (CORE_DOCUMENT_GENRES_SCHEME, "core:spec"),
    # Ruling 8: theme & keyword directly under core:Object
    "dev:theme": (CORE_OBJECT_TYPES_SCHEME, "core:Object"),
    "marketing:keyword": (CORE_OBJECT_TYPES_SCHEME, "core:Object"),
    # Preserved pack-declared subtypes in core:objectTypes
    "dev:doraMetric": (CORE_OBJECT_TYPES_SCHEME, "core:indicator"),
    "portfolio:allocationTarget": (CORE_OBJECT_TYPES_SCHEME, "core:target"),
    # #16665: `capability` is a core business-spine Object kind. #15684 picked
    # `other` only as an honest placeholder while no better parent existed;
    # `core:Object` is the declared parent now (never the nil fallback bucket).
    "product-strategy:capability": (CORE_OBJECT_TYPES_SCHEME, "core:Object"),
}

_SHIPPED_RELATED_LINKS: tuple[tuple[str, str, str], ...] = (
    # Ruling 3: marketing:audience RELATED <-> product-strategy:customerSegment
    (
        CORE_OBJECT_TYPES_SCHEME,
        "marketing:audience",
        "product-strategy:customerSegment",
    ),
    # #14936 / Phase 3 reconciliation: core:rule RELATED <-> core:standard (distinct from BROADER)
    (
        CORE_OBJECT_TYPES_SCHEME,
        "core:rule",
        "core:standard",
    ),
)

_SHIPPED_EXACT_MATCH_LINKS: tuple[tuple[str, str, str], ...] = (
    # Ruling 4: dev:issue EXACT_MATCH <-> pm:issue
    (CORE_OBJECT_TYPES_SCHEME, "dev:issue", "pm:issue"),
)


@dataclass
class ConceptSeedSpec:
    """In-memory blueprint for one seeded SKOS Concept and its outgoing links."""

    scheme_slug: str
    slug: str
    pref_label: str
    alt_labels: list[str] = field(default_factory=list)
    definition: str | None = None
    scope_note: str | None = None
    origin: str = "core"
    status: str = "live"
    pack_id: str | None = None
    scheme_role: str = "kind"
    behavior: dict[str, Any] = field(default_factory=dict)
    broader: list[tuple[str, str]] = field(default_factory=list)  # (scheme_slug, slug)
    related: list[tuple[str, str]] = field(default_factory=list)
    exact_match: list[tuple[str, str]] = field(default_factory=list)

    @property
    def scheme_id(self) -> str:
        return SCHEME_IDS.get(self.scheme_slug) or deterministic_scheme_id(self.scheme_slug)

    @property
    def concept_id(self) -> str:
        return deterministic_concept_id(self.scheme_slug, self.slug)


def _human_label(name: str) -> str:
    """Turn a camelCase or prefixed slug into a clean human prefLabel."""
    bare = name.split(":", 1)[-1]
    if not bare:
        return name
    out: list[str] = []
    for i, ch in enumerate(bare):
        if i > 0 and ch.isupper() and (bare[i - 1].islower() or bare[i - 1].isdigit()):
            out.append(" ")
        out.append(ch)
    text = "".join(out).replace("_", " ").strip()
    if not text:
        return bare
    return text[0].upper() + text[1:]


def _dedupe_str_list(items: Iterable[Any], *, exclude: Iterable[str] = ()) -> list[str]:
    excl = {e.strip().lower() for e in exclude if isinstance(e, str) and e.strip()}
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if not isinstance(item, str):
            continue
        cleaned = item.strip()
        if not cleaned:
            continue
        key = cleaned.lower()
        if key in excl or key in seen:
            continue
        seen.add(key)
        out.append(cleaned)
    return out


def _kind_def_to_behavior_and_alts(
    kind_def: Mapping[str, Any],
) -> tuple[dict[str, Any], list[str], str | None]:
    """Convert a pack ``kindDefs`` entry to ``(behavior, alt_labels, definition)``."""
    behavior: dict[str, Any] = {"kindDefDeclared": True}
    for key in (
        "description",
        "synonyms",
        "examples",
        "nearMisses",
        "extractable",
        "storeAs",
        "enforcement",
        "statuses",
        "folds",
        "pipeline",
        "values",
        "credibilityTier",
        "altitude",
    ):
        if key in kind_def and kind_def[key] is not None:
            behavior[key] = kind_def[key]
    raw_syns = kind_def.get("synonyms") or []
    alts = [str(s).strip() for s in raw_syns if isinstance(s, str) and s.strip()]
    defn = kind_def.get("description")
    definition = str(defn).strip() if isinstance(defn, str) and defn.strip() else None
    return behavior, alts, definition


def _add_or_merge_spec(
    specs: dict[tuple[str, str], ConceptSeedSpec],
    spec: ConceptSeedSpec,
) -> ConceptSeedSpec:
    key = (spec.scheme_slug, spec.slug)
    existing = specs.get(key)
    if existing is None:
        specs[key] = spec
        return spec
    if spec.definition and not existing.definition:
        existing.definition = spec.definition
    if spec.scope_note and not existing.scope_note:
        existing.scope_note = spec.scope_note
    if spec.alt_labels:
        existing.alt_labels = _dedupe_str_list(
            [*existing.alt_labels, *spec.alt_labels],
            exclude=(existing.slug, existing.pref_label),
        )
    if spec.behavior:
        existing.behavior = {**existing.behavior, **spec.behavior}
    for rel_list_attr in ("broader", "related", "exact_match"):
        cur_list = getattr(existing, rel_list_attr)
        for edge in getattr(spec, rel_list_attr):
            if edge not in cur_list:
                cur_list.append(edge)
    return existing


def _build_core_specs() -> dict[tuple[str, str], ConceptSeedSpec]:
    """Build ConceptSeedSpecs for all 6 Core Type Schemes (Phase 3 rules)."""
    from tortoise.pack_registry import (
        CANONICAL_DOCUMENT_KINDS,
        CANONICAL_EVENT_KINDS,
        CANONICAL_OBJECT_KINDS,
        CORE_ADDITIONAL_OBJECT_KINDS,
        CORE_SUBCLASSES,
    )
    from tortoise.source_credibility import SOURCE_KIND_DEFAULTS

    specs: dict[tuple[str, str], ConceptSeedSpec] = {}

    # 1. Root Concepts for each of the 6 schemes
    _root_altitudes: dict[str, str] = {
        "core:Subject": "spine",
        "core:Event": "ops",
    }
    for scheme_slug, _title, _desc, root_slug in SCHEME_SPECS:
        bare_root = root_slug.split(":", 1)[-1]
        root_bhv: dict[str, Any] = {}
        if root_slug in _root_altitudes:
            root_bhv["altitude"] = _root_altitudes[root_slug]
        _add_or_merge_spec(
            specs,
            ConceptSeedSpec(
                scheme_slug=scheme_slug,
                slug=root_slug,
                pref_label=bare_root,
                alt_labels=[bare_root] if root_slug != bare_root else [],
                origin="core",
                status="live",
                pack_id="core",
                behavior=root_bhv,
            ),
        )

    # 2. core:objectTypes
    core_object_kinds = set(CANONICAL_OBJECT_KINDS) | set(CORE_ADDITIONAL_OBJECT_KINDS)
    core_obj_altitudes: dict[str, str] = {
        "goal": "spine",
        "strategy": "spine",
        "plan": "spine",
        "outcome": "spine",
        "indicator": "spine",
        "target": "spine",
        "rule": "spine",
        "risk": "ops",
        "standard": "spine",
        "agreement": "spine",
        "budget": "spine",
        "workflow": "spine",
        "skill": "spine",
        "tool": "spine",
        "user": "spine",
        "Project": "execution",
        "WorkItem": "ops",
        "Problem": "ops",
    }
    core_obj_alts: dict[str, tuple[str, ...]] = {
        "budget": ("budget", "spending envelope", "budget envelope", "cost budget"),
        "other": ("other", "Other"),
        "risk": ("risk", "dev:risk", "threat", "hazard"),
        "rule": (
            "rule",
            "agent-ops:rule",
            "policy",
            "principle",
            "directive",
            "invariant",
        ),
        "WorkItem": ("WorkItem", "work item"),
        "workflow": ("workflow",),
    }
    core_obj_defs: dict[str, str] = {
        "budget": "Spending envelope, cost cap, or financial allocation for a project or organization.",
        "other": "Universal fallback Object kind when no narrower type matches.",
        "Problem": "A defect, technical debt item, or customer problem needing resolution.",
        "WorkItem": "An actionable piece of work tracked to completion.",
        "Project": "A multi-item initiative, epic, program, or campaign.",
        "agreement": "A governing mandate, contract, or funding agreement.",
        "rule": (
            "An atomic, durable operational directive or invariant governing how "
            "people, teams, or systems act (distinct from core:standard). "
            "Encompasses principles and actionable policy clauses."
        ),
        "risk": (
            "An identified hazard or exposure that has not yet become an incident; "
            "a managed risk carries likelihood as its confidence and links to the "
            "requirement, goal, or component it threatens."
        ),
        "standard": "A formalized consensus specification or benchmark (distinct from core:rule).",
        "tag": "Retired legacy object tag kind (deprecated in Phase 3).",
        "user": (
            "Retired legacy object user kind (deprecated #16895): bulk individual "
            "end-users, leads, and contact rows stay in external systems of record "
            "and are referenced via Source provenance anchors and Indicator "
            "readings. Use product-strategy:customerSegment, gtm:icp, or "
            "marketing:audience for market/demand groupings; product-strategy:customer, "
            "core:naturalPerson, or core:role with externalIds for material "
            "commercial actors. Historical user nodes remain readable."
        ),
    }
    for kind in sorted(core_object_kinds):
        slug = f"core:{kind}"
        status = "deprecated" if kind in _DEPRECATED_CORE_OBJECT_KINDS else "live"
        alts = list(core_obj_alts.get(kind, (kind,)))
        obj_bhv: dict[str, Any] = {}
        if kind in core_obj_altitudes:
            obj_bhv["altitude"] = core_obj_altitudes[kind]
        _add_or_merge_spec(
            specs,
            ConceptSeedSpec(
                scheme_slug=CORE_OBJECT_TYPES_SCHEME,
                slug=slug,
                pref_label=_human_label(kind),
                alt_labels=_dedupe_str_list(alts, exclude=(slug, _human_label(kind))),
                definition=core_obj_defs.get(kind),
                origin="core",
                status=status,
                pack_id="core",
                behavior=obj_bhv,
                broader=[(CORE_OBJECT_TYPES_SCHEME, "core:Object")],
            ),
        )

    # 3. core:subjectTypes
    subj_alts: dict[str, tuple[str, ...]] = {
        "naturalPerson": ("naturalPerson", "person"),
        "organization": ("organization", "org"),
    }
    for kind in sorted(CORE_SUBCLASSES.get("Subject", ())):
        slug = f"core:{kind}"
        alts = list(subj_alts.get(kind, (kind,)))
        _add_or_merge_spec(
            specs,
            ConceptSeedSpec(
                scheme_slug=CORE_SUBJECT_TYPES_SCHEME,
                slug=slug,
                pref_label=_human_label(kind),
                alt_labels=_dedupe_str_list(alts, exclude=(slug, _human_label(kind))),
                origin="core",
                status="live",
                pack_id="core",
                broader=[(CORE_SUBJECT_TYPES_SCHEME, "core:Subject")],
            ),
        )

    # 4. core:pointTypes (Ruling 9: statement=live, 8 legacy pointKinds=deprecated)
    deprecated_point_kinds = {
        "vision", "goal", "plan", "strategy",
        "target", "decision", "observation", "hypothesis",
    }
    for kind in sorted(deprecated_point_kinds | {"statement"}):
        slug = f"core:{kind}"
        status = "deprecated" if kind in deprecated_point_kinds else "live"
        _add_or_merge_spec(
            specs,
            ConceptSeedSpec(
                scheme_slug=CORE_POINT_TYPES_SCHEME,
                slug=slug,
                pref_label=_human_label(kind),
                alt_labels=_dedupe_str_list([kind], exclude=(slug, _human_label(kind))),
                definition=(
                    "General epistemic claim, observation, or statement."
                    if kind == "statement"
                    else f"Legacy point kind '{kind}' (deprecated in #15783; use core:statement)."
                ),
                origin="core",
                status=status,
                pack_id="core",
                broader=[(CORE_POINT_TYPES_SCHEME, "core:Point")],
            ),
        )

    # 5. core:eventTypes
    core_event_altitudes: dict[str, str] = {
        "decision": "spine",
        "milestone": "execution",
        "experiment": "execution",
    }
    for kind in sorted(CANONICAL_EVENT_KINDS):
        slug = f"core:{kind}"
        alts = [kind]
        if kind == "deployment":
            alts.append("dev:deployment")
        ev_bhv: dict[str, Any] = {}
        if kind in core_event_altitudes:
            ev_bhv["altitude"] = core_event_altitudes[kind]
        _add_or_merge_spec(
            specs,
            ConceptSeedSpec(
                scheme_slug=CORE_EVENT_TYPES_SCHEME,
                slug=slug,
                pref_label=_human_label(kind),
                alt_labels=_dedupe_str_list(alts, exclude=(slug, _human_label(kind))),
                origin="core",
                status="live",
                pack_id="core",
                behavior=ev_bhv,
                broader=[(CORE_EVENT_TYPES_SCHEME, "core:Event")],
            ),
        )

    # 6. core:sourceTypes (#398: preserve null tier priors except T0..T4)
    from tortoise.pack_registry import KNOWN_SOURCE_TYPES

    all_source_kinds = set(KNOWN_SOURCE_TYPES) | set(SOURCE_KIND_DEFAULTS)
    for kind in sorted(all_source_kinds):
        slug = f"core:{kind}"
        tier = SOURCE_KIND_DEFAULTS.get(kind)
        behavior: dict[str, Any] = {}
        if tier is not None:
            behavior["credibilityTier"] = tier
        _add_or_merge_spec(
            specs,
            ConceptSeedSpec(
                scheme_slug=CORE_SOURCE_TYPES_SCHEME,
                slug=slug,
                pref_label=kind,
                alt_labels=_dedupe_str_list([kind], exclude=(slug, kind)),
                origin="core",
                status="live",
                pack_id="core",
                behavior=behavior,
                broader=[(CORE_SOURCE_TYPES_SCHEME, "core:Source")],
            ),
        )

    # 7. core:documentGenres (Ruling 7: includes new core:spec; top-level genres stay
    # rootless in SKOS rather than BROADER -> core:Document so Document entity expansion
    # never absorbs documentKind genres)
    core_doc_altitudes: dict[str, str] = {
        "spec": "spine",
        "research": "spine",
        "strategyDoc": "spine",
        "visionDoc": "spine",
        "decisionDoc": "spine",
        "brief": "execution",
        "roadmap": "execution",
        "planDoc": "execution",
        "experimentResults": "execution",
        "meetingNotes": "ops",
        "transcript": "ops",
        "handoff": "ops",
        "evidenceLog": "ops",
        "reflectPostmortem": "ops",
    }
    all_doc_genres = set(CANONICAL_DOCUMENT_KINDS) | {"spec", "research", "brief"}
    for kind in sorted(all_doc_genres):
        slug = f"core:{kind}"
        doc_bhv: dict[str, Any] = {}
        if kind in core_doc_altitudes:
            doc_bhv["altitude"] = core_doc_altitudes[kind]
        _add_or_merge_spec(
            specs,
            ConceptSeedSpec(
                scheme_slug=CORE_DOCUMENT_GENRES_SCHEME,
                slug=slug,
                pref_label=_human_label(kind),
                alt_labels=_dedupe_str_list([kind], exclude=(slug, _human_label(kind))),
                definition=(
                    "Technical or product specification genre (architecture, API, product, or feature spec)."
                    if kind == "spec"
                    else None
                ),
                origin="core",
                status="live",
                pack_id="core",
                behavior=doc_bhv,
                broader=[],
            ),
        )

    return specs


@lru_cache(maxsize=1)
def _canonical_type_refs() -> dict[str, tuple[str, str]]:
    """Index canonical slugs by ID. An alias itself hashes to a different ID."""
    from tortoise.skos_kind_resolver import TABLE_KIND_MAPS

    return {
        cid: (scheme, slug)
        for mapping in TABLE_KIND_MAPS.values()
        for slug, cid in mapping.items() if ":" in slug
        for scheme in ALL_TYPE_SCHEME_SLUGS
        if deterministic_concept_id(scheme, slug) == cid
    }


def _known_type_ref(
    slug: str,
    *,
    default_scheme: str,
    known_slugs_by_scheme: Mapping[str, set[str]],
) -> tuple[str, str] | None:
    if slug in known_slugs_by_scheme.get(default_scheme, ()):
        return default_scheme, slug
    for sch, slug_set in known_slugs_by_scheme.items():
        if slug in slug_set:
            return sch, slug
    from tortoise.skos_kind_resolver import _TABLE_DEFAULT_SCHEME, resolve_kind_concept_id

    table = next((t for t, scheme in _TABLE_DEFAULT_SCHEME.items() if scheme == default_scheme), None)
    cid = resolve_kind_concept_id(slug, table=table, fallback_to_other=False)
    if cid is None and table is not None:
        # An explicit cross-scheme link may target a different table.
        cid = resolve_kind_concept_id(slug, fallback_to_other=False)
    return _canonical_type_refs().get(cid) if cid else None


def _resolve_parent_ref(
    raw_parent: str,
    *,
    default_scheme: str,
    ns: str,
    known_slugs_by_scheme: Mapping[str, set[str]],
) -> tuple[str, str]:
    """Resolve a YAML parent reference to ``(scheme_slug, concept_slug)``."""
    cleaned = raw_parent.strip()
    if cleaned in _SCHEME_FOR_CORE_PARENT_NAME:
        scheme = _SCHEME_FOR_CORE_PARENT_NAME[cleaned]
        return scheme, f"core:{cleaned}"
    if cleaned.startswith("core:"):
        bare = cleaned.split(":", 1)[1]
        scheme = _SCHEME_FOR_CORE_PARENT_NAME.get(bare)
        if scheme:
            return scheme, cleaned
    if ":" in cleaned:
        return _known_type_ref(
            cleaned, default_scheme=default_scheme, known_slugs_by_scheme=known_slugs_by_scheme,
        ) or (default_scheme, cleaned)
    prefixed = f"{ns}:{cleaned}"
    if prefixed in known_slugs_by_scheme.get(default_scheme, ()):
        return default_scheme, prefixed
    for sch, slug_set in known_slugs_by_scheme.items():
        if prefixed in slug_set:
            return sch, prefixed
    resolved = _known_type_ref(
        cleaned, default_scheme=default_scheme, known_slugs_by_scheme=known_slugs_by_scheme,
    )
    if resolved:
        return resolved
    root = _CORE_ENTITY_ROOT_BY_SCHEME.get(default_scheme)
    return default_scheme, (root if root else prefixed)


def _resolve_concept_link_target(
    raw_target: str,
    *,
    default_scheme: str,
    ns: str,
    known_slugs_by_scheme: Mapping[str, set[str]],
) -> tuple[str, str]:
    """Resolve a native YAML ``related`` / ``exactMatch`` target to ``(scheme_slug, slug)``."""
    cleaned = raw_target.strip()
    if ":" in cleaned:
        if cleaned.startswith("core:"):
            bare = cleaned.split(":", 1)[1]
            core_sch = _SCHEME_FOR_CORE_PARENT_NAME.get(bare)
            if core_sch:
                return core_sch, cleaned
        return _known_type_ref(
            cleaned, default_scheme=default_scheme, known_slugs_by_scheme=known_slugs_by_scheme,
        ) or (default_scheme, cleaned)
    prefixed = f"{ns}:{cleaned}"
    if prefixed in known_slugs_by_scheme.get(default_scheme, ()):
        return default_scheme, prefixed
    for sch, slug_set in known_slugs_by_scheme.items():
        if prefixed in slug_set:
            return sch, prefixed
    if cleaned in _SCHEME_FOR_CORE_PARENT_NAME:
        return _SCHEME_FOR_CORE_PARENT_NAME[cleaned], f"core:{cleaned}"
    return _known_type_ref(
        cleaned, default_scheme=default_scheme, known_slugs_by_scheme=known_slugs_by_scheme,
    ) or (default_scheme, prefixed)


def _native_entries(
    ns: str, raw_concepts: Any,
) -> list[tuple[str, str, Mapping[str, Any]]]:
    """Parse declarations before resolving any references between the two formats."""
    entries: list[tuple[str | None, Mapping[str, Any]]] = []
    if isinstance(raw_concepts, list):
        for item in raw_concepts:
            if isinstance(item, Mapping):
                entries.append((None, item))
    elif isinstance(raw_concepts, Mapping):
        for k, v in raw_concepts.items():
            if isinstance(v, Mapping):
                entries.append((str(k), v))
            elif isinstance(v, list):
                scheme_hint = str(k).strip()
                if ":" not in scheme_hint:
                    scheme_hint = f"core:{scheme_hint}"
                for item in v:
                    if isinstance(item, Mapping):
                        enriched = dict(item)
                        if not any(sk in enriched for sk in ("scheme", "scheme_slug", "schemeSlug")):
                            enriched["scheme"] = scheme_hint
                        entries.append((None, enriched))

    parsed_entries: list[tuple[str, str, Mapping[str, Any]]] = []
    for key_slug, item in entries:
        raw_slug = str(item.get("slug") or key_slug or "").strip()
        if not raw_slug:
            continue
        slug = raw_slug if ":" in raw_slug else f"{ns}:{raw_slug}"
        scheme_role = str(
            item.get("schemeRole") or item.get("scheme_role") or "kind"
        ).strip() or "kind"
        scheme_slug = str(
            item.get("scheme")
            or item.get("scheme_slug")
            or item.get("schemeSlug")
            or CORE_OBJECT_TYPES_SCHEME
        ).strip()
        if scheme_slug not in ALL_TYPE_SCHEME_SLUGS and scheme_role != "topic":
            scheme_slug = CORE_OBJECT_TYPES_SCHEME
        parsed_entries.append((slug, scheme_slug, item))
    return parsed_entries


def _compile_native_concepts(
    parsed_entries: list[tuple[str, str, Mapping[str, Any]]],
    ns: str,
    specs: dict[tuple[str, str], ConceptSeedSpec],
    known_slugs_by_scheme: Mapping[str, set[str]],
) -> None:

    for slug, scheme_slug, item in parsed_entries:
        bare_tail = slug.split(":", 1)[-1]
        pref_label = str(
            item.get("prefLabel") or item.get("pref_label") or _human_label(bare_tail)
        ).strip()
        raw_alts = item.get("altLabels") or item.get("alt_labels") or []
        alt_labels = _dedupe_str_list(
            [bare_tail, *(raw_alts if isinstance(raw_alts, list) else [])],
            exclude=(slug, pref_label),
        )
        definition = item.get("definition") or item.get("description")
        scope_note = item.get("scopeNote") or item.get("scope_note")
        scheme_role = str(
            item.get("schemeRole") or item.get("scheme_role") or "kind"
        ).strip() or "kind"
        status = str(item.get("status") or "live").strip()
        behavior = dict(item["behavior"]) if isinstance(item.get("behavior"), Mapping) else {}
        for bk in (
            "statuses", "folds", "pipeline", "values", "credibilityTier", "altitude",
            "extractable", "storeAs", "enforcement", "examples", "nearMisses",
        ):
            if bk in item and item[bk] is not None and bk not in behavior:
                behavior[bk] = item[bk]
        spec = ConceptSeedSpec(
            scheme_slug=scheme_slug,
            slug=slug,
            pref_label=pref_label,
            alt_labels=alt_labels,
            definition=str(definition).strip() if isinstance(definition, str) and definition.strip() else None,
            scope_note=str(scope_note).strip() if isinstance(scope_note, str) and scope_note.strip() else None,
            origin="pack",
            status=status,
            pack_id=ns,
            scheme_role=scheme_role,
            behavior=behavior,
        )
        raw_broader = item.get("broader") or item.get("subclassOf") or []
        if isinstance(raw_broader, str):
            raw_broader = [raw_broader]
        if isinstance(raw_broader, list) and raw_broader:
            for parent_ref in raw_broader:
                if isinstance(parent_ref, str) and parent_ref.strip():
                    p_scheme, p_slug = _resolve_parent_ref(
                        parent_ref,
                        default_scheme=scheme_slug,
                        ns=ns,
                        known_slugs_by_scheme=known_slugs_by_scheme,
                    )
                    spec.broader.append((p_scheme, p_slug))
        else:
            root = _CORE_ENTITY_ROOT_BY_SCHEME.get(scheme_slug)
            if root and slug != root:
                spec.broader.append((scheme_slug, root))
        for rel_key, attr in (("related", "related"), ("exactMatch", "exact_match")):
            raw_targets = item.get(rel_key) or []
            if isinstance(raw_targets, str):
                raw_targets = [raw_targets]
            for tgt in raw_targets:
                if isinstance(tgt, str) and tgt.strip():
                    t_scheme, t_slug = _resolve_concept_link_target(
                        tgt,
                        default_scheme=scheme_slug,
                        ns=ns,
                        known_slugs_by_scheme=known_slugs_by_scheme,
                    )
                    getattr(spec, attr).append((t_scheme, t_slug))
        _add_or_merge_spec(specs, spec)


def _legacy_entries(
    ns: str, ont: Mapping[str, Any], known: dict[str, set[str]], apply_shipped_rulings: bool,
) -> list[tuple[str, str, str, tuple[str, str] | None]]:
    """Resolve inherited schemes before binding either legacy or native links."""
    raw_subclasses = ont.get("subclassOf") or {}
    category_schemes: tuple[tuple[str, str], ...] = (
        ("objectKinds", CORE_OBJECT_TYPES_SCHEME),
        ("subjectKinds", CORE_SUBJECT_TYPES_SCHEME),
        ("pointKinds", CORE_POINT_TYPES_SCHEME),
        ("eventKinds", CORE_EVENT_TYPES_SCHEME),
        ("sourceKinds", CORE_SOURCE_TYPES_SCHEME),
        ("documentKinds", CORE_DOCUMENT_GENRES_SCHEME),
    )

    declared = []
    for yaml_key, scheme in category_schemes:
        kinds = ont.get(yaml_key)
        if not isinstance(kinds, list):
            continue
        for raw_kind in kinds:
            kind = str(raw_kind).strip()
            if kind:
                declared.append((kind, kind if ":" in kind else f"{ns}:{kind}", scheme))

    # Each pass propagates the parent's scheme down one more level. Rebuild
    # the index so that moving a parent never leaves its old address behind.
    schemes = [scheme for _, _, scheme in declared]
    for _ in range(len(declared) + 1):
        index = {scheme: set(slugs) for scheme, slugs in known.items()}
        for (_, slug, _default), scheme in zip(declared, schemes, strict=True):
            index.setdefault(scheme, set()).add(slug)
        entries = []
        for kind, slug, default in declared:
            parent = None
            scheme = default
            if apply_shipped_rulings and slug in _SHIPPED_PARENT_OVERRIDES:
                parent = _SHIPPED_PARENT_OVERRIDES[slug]
                scheme = parent[0]
            elif kind in raw_subclasses:
                parent = _resolve_parent_ref(
                    str(raw_subclasses[kind]).strip(), default_scheme=default,
                    ns=ns, known_slugs_by_scheme=index,
                )
                scheme = parent[0]
            elif root := _CORE_ENTITY_ROOT_BY_SCHEME.get(default):
                parent = (default, root)
            entries.append((kind, slug, scheme, parent))
        resolved = [entry[2] for entry in entries]
        if resolved == schemes:
            for scheme, slugs in index.items():
                known[scheme] = slugs
            return entries
        schemes = resolved
    raise ValueError(f"Conflicting inherited type schemes in {ns}")


def _compile_legacy_pack(
    ns: str,
    ont: Mapping[str, Any],
    *,
    specs: dict[tuple[str, str], ConceptSeedSpec],
    entries: list[tuple[str, str, str, tuple[str, str] | None]],
    native_keys: set[tuple[str, str]] | None = None,
) -> None:
    """Compile legacy YAML keys into *specs* alongside Phase-3 rulings."""
    raw_kind_defs = ont.get("kindDefs") or {}
    raw_equiv = ont.get("equivalentTo") or {}
    native_owned = native_keys or set()

    for kind, full_slug, scheme_slug, parent_ref in entries:
        kd = raw_kind_defs.get(kind) if isinstance(raw_kind_defs, Mapping) else None
        behavior: dict[str, Any] = {}
        alts: list[str] = [kind]
        defn: str | None = None
        if isinstance(kd, Mapping):
            behavior, kd_alts, defn = _kind_def_to_behavior_and_alts(kd)
            alts.extend(kd_alts)
        if full_slug == "product-strategy:component":
            alts.extend(["component", "architecture"])
        pref = _human_label(kind)
        broader_arg = (
            []
            if (scheme_slug, full_slug) in native_owned
            else ([parent_ref] if parent_ref else [])
        )
        _add_or_merge_spec(
            specs,
            ConceptSeedSpec(
                scheme_slug=scheme_slug,
                slug=full_slug,
                pref_label=pref,
                alt_labels=_dedupe_str_list(alts, exclude=(full_slug, pref)),
                definition=defn,
                origin="pack",
                status="live",
                pack_id=ns,
                behavior=behavior,
                broader=broader_arg,
            ),
        )


    # Core kinds customized in a pack's kindDefs (e.g. product-strategy workflow)
    if isinstance(raw_kind_defs, Mapping):
        for kd_name, kd_val in raw_kind_defs.items():
            if not isinstance(kd_val, Mapping):
                continue
            core_key = ("core:objectTypes", f"core:{kd_name}")
            existing = specs.get(core_key)
            if existing is None:
                continue
            behavior, kd_alts, defn = _kind_def_to_behavior_and_alts(kd_val)
            _add_or_merge_spec(
                specs,
                ConceptSeedSpec(
                    scheme_slug=CORE_OBJECT_TYPES_SCHEME,
                    slug=f"core:{kd_name}",
                    pref_label=existing.pref_label,
                    alt_labels=kd_alts,
                    definition=defn,
                    origin=existing.origin,
                    status=existing.status,
                    pack_id=existing.pack_id,
                    behavior=behavior,
                ),
            )

    # equivalentTo links
    if isinstance(raw_equiv, Mapping):
        for kind, targets in raw_equiv.items():
            full_src = f"{ns}:{kind}" if ":" not in str(kind) else str(kind)
            src_spec = next((sp for (_, s), sp in specs.items() if s == full_src), None)
            if src_spec is None:
                continue
            target_list = targets if isinstance(targets, list) else [targets]
            for tgt in target_list:
                tgt_str = str(tgt).strip()
                if not tgt_str:
                    continue
                tgt_spec = next((sp for (_, s), sp in specs.items() if s == tgt_str), None)
                tgt_scheme = tgt_spec.scheme_slug if tgt_spec else src_spec.scheme_slug
                if (tgt_scheme, tgt_str) not in src_spec.exact_match:
                    src_spec.exact_match.append((tgt_scheme, tgt_str))


def compile_manifest_ontology(
    manifest_data: Mapping[str, Any],
    *,
    specs: dict[tuple[str, str], ConceptSeedSpec] | None = None,
    apply_shipped_rulings: bool = False,
) -> dict[tuple[str, str], ConceptSeedSpec]:
    """Compile one parsed YAML manifest dict into *specs* (dual loader)."""
    if specs is None:
        specs = _build_core_specs()
    ns = str(manifest_data.get("namespace") or "").strip()
    ont = manifest_data.get("ontology")
    if not ns or not isinstance(ont, Mapping):
        return specs
    native = _native_entries(ns, ont.get("concepts"))
    known: dict[str, set[str]] = {}
    for scheme, slug in specs:
        known.setdefault(scheme, set()).add(slug)
    for slug, scheme, _item in native:
        known.setdefault(scheme, set()).add(slug)
    legacy = _legacy_entries(ns, ont, known, apply_shipped_rulings)
    native_keys = {(scheme, slug) for slug, scheme, _item in native}
    _compile_native_concepts(native, ns, specs, known)
    _compile_legacy_pack(ns, ont, specs=specs, entries=legacy, native_keys=native_keys)
    return specs


def _specs_from_pack_manifests(
    packs: Mapping[str, Any] | None = None,
    *,
    packs_dir: Path | None = None,
    include_packs: bool = True,
    apply_shipped_rulings: bool = True,
) -> dict[tuple[str, str], ConceptSeedSpec]:
    """Assemble full ConceptSeedSpecs from Core + loaded or YAML-parsed packs."""
    specs = _build_core_specs()
    if not include_packs:
        return specs

    if packs is not None:
        for ns, pack in packs.items():
            ont = {
                "objectKinds": list(getattr(pack, "object_kinds", [])),
                "subjectKinds": list(getattr(pack, "subject_kinds", [])),
                "pointKinds": list(getattr(pack, "point_kinds", [])),
                "eventKinds": list(getattr(pack, "event_kinds", [])),
                "documentKinds": list(getattr(pack, "document_kinds", [])),
                "sourceKinds": list(getattr(pack, "source_kinds", [])),
                "subclassOf": dict(getattr(pack, "kind_subclasses", {})),
                "equivalentTo": dict(getattr(pack, "kind_equivalences", {})),
                "kindDefs": dict(getattr(pack, "kind_defs", {})),
            }
            raw_concepts = getattr(pack, "concepts", None)
            if raw_concepts is not None:
                ont["concepts"] = raw_concepts
            is_shipped = apply_shipped_rulings and (ns in _SHIPPED_PACK_NAMESPACES)
            compile_manifest_ontology(
                {"namespace": ns, "ontology": ont},
                specs=specs,
                apply_shipped_rulings=is_shipped,
            )
    else:
        import yaml

        base_dir = packs_dir or (Path(__file__).resolve().parent.parent / "packs")
        if base_dir.exists():
            for manifest_path in sorted(base_dir.glob("*/manifest.yaml")):
                folder = manifest_path.parent.name
                if folder.startswith("_") or folder.startswith("."):
                    continue
                data = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
                if not isinstance(data, Mapping):
                    continue
                ns = str(data.get("namespace") or "").strip()
                is_shipped = apply_shipped_rulings and (ns in _SHIPPED_PACK_NAMESPACES)
                compile_manifest_ontology(
                    data, specs=specs, apply_shipped_rulings=is_shipped,
                )

    if apply_shipped_rulings:
        for scheme_slug, src_slug, tgt_slug in _SHIPPED_RELATED_LINKS:
            src_spec = specs.get((scheme_slug, src_slug))
            tgt_spec = specs.get((scheme_slug, tgt_slug))
            if (
                src_spec is not None
                and tgt_spec is not None
                and (scheme_slug, tgt_slug) not in src_spec.related
            ):
                src_spec.related.append((scheme_slug, tgt_slug))
        for scheme_slug, src_slug, tgt_slug in _SHIPPED_EXACT_MATCH_LINKS:
            src_spec = specs.get((scheme_slug, src_slug))
            tgt_spec = specs.get((scheme_slug, tgt_slug))
            if (
                src_spec is not None
                and tgt_spec is not None
                and (scheme_slug, tgt_slug) not in src_spec.exact_match
            ):
                src_spec.exact_match.append((scheme_slug, tgt_slug))

    return specs


@lru_cache(maxsize=1)
def _default_type_scheme_seed_events() -> tuple[dict[str, Any], ...]:
    """The default (Core + 7 shipped packs) seed events, built once (#13722).

    Bypassed whenever the caller passes an explicit ``packs``/``packs_dir`` or
    disables packs/shipped rulings — those still compile fresh on every call.
    """
    return tuple(_build_type_scheme_seed_events(
        None, packs_dir=None, include_packs=True, apply_shipped_rulings=True))


def build_type_scheme_seed_events(
    packs: Mapping[str, Any] | None = None,
    *,
    packs_dir: Path | None = None,
    include_packs: bool = True,
    apply_shipped_rulings: bool = True,
) -> list[dict[str, Any]]:
    """Generate deterministic SKOS events for Core + Packs in topological order.

    The default argument set is served from an ``lru_cache``-memoized builder
    (#13722); a caller passing an explicit ``packs``/``packs_dir`` or a non-
    default flag bypasses the memo and compiles fresh as before. Returns fresh
    copies so a caller can mutate its own list safely.
    """
    if (packs is None and packs_dir is None and include_packs is True
            and apply_shipped_rulings is True):
        return [copy.deepcopy(ev) for ev in _default_type_scheme_seed_events()]
    return _build_type_scheme_seed_events(
        packs, packs_dir=packs_dir, include_packs=include_packs,
        apply_shipped_rulings=apply_shipped_rulings,
    )


def _build_type_scheme_seed_events(
    packs: Mapping[str, Any] | None = None,
    *,
    packs_dir: Path | None = None,
    include_packs: bool = True,
    apply_shipped_rulings: bool = True,
) -> list[dict[str, Any]]:
    """Generate deterministic SKOS events for Core + Packs in topological order."""
    specs = _specs_from_pack_manifests(
        packs,
        packs_dir=packs_dir,
        include_packs=include_packs,
        apply_shipped_rulings=apply_shipped_rulings,
    )
    events: list[dict[str, Any]] = []

    # 1. Schemes (core kind schemes + any custom pack topic schemes)
    known_scheme_slugs: set[str] = set()
    for scheme_slug, title, description, _root in SCHEME_SPECS:
        known_scheme_slugs.add(scheme_slug)
        events.append({
            "type": "ConceptSchemeUpserted",
            "id": deterministic_scheme_id(scheme_slug),
            "slug": scheme_slug,
            "role": "kind",
            "governance_mode": "governed",
            "title": title,
            "description": description,
        })
    for (_scheme_slug, _slug), spec in sorted(specs.items(), key=lambda kv: kv[0]):
        if spec.scheme_slug not in known_scheme_slugs:
            known_scheme_slugs.add(spec.scheme_slug)
            events.append({
                "type": "ConceptSchemeUpserted",
                "id": spec.scheme_id,
                "slug": spec.scheme_slug,
                "role": spec.scheme_role,
                "governance_mode": "open" if spec.scheme_role == "topic" else "governed",
                "title": _human_label(spec.scheme_slug),
                "description": "",
            })

    # 2. Concepts (nodes before edges)
    for (_scheme_slug, _slug), spec in sorted(specs.items(), key=lambda kv: kv[0]):
        ev: dict[str, Any] = {
            "type": "ConceptCreated",
            "id": spec.concept_id,
            "scheme_id": spec.scheme_id,
            "scheme_slug": spec.scheme_slug,
            "scheme_role": spec.scheme_role,
            "slug": spec.slug,
            "pref_label": spec.pref_label,
            "alt_labels": list(spec.alt_labels),
            "origin": spec.origin,
            "status": spec.status,
            "behavior": dict(spec.behavior),
        }
        if spec.definition is not None:
            ev["definition"] = spec.definition
        if spec.scope_note is not None:
            ev["scope_note"] = spec.scope_note
        if spec.pack_id is not None:
            ev["pack_id"] = spec.pack_id
        events.append(ev)

    # 3. Edges (BROADER / RELATED / EXACT_MATCH)
    seen_edges: set[tuple[str, str, str]] = set()
    for (_scheme_slug, _slug), spec in sorted(specs.items(), key=lambda kv: kv[0]):
        edge_groups: tuple[tuple[str, list[tuple[str, str]]], ...] = (
            ("BROADER", spec.broader),
            ("RELATED", spec.related),
            ("EXACT_MATCH", spec.exact_match),
        )
        for rel_type, targets in edge_groups:
            if rel_type not in SKOS_REL_TYPES:
                continue
            for tgt_scheme, tgt_slug in targets:
                tgt_spec = specs.get((tgt_scheme, tgt_slug))
                if tgt_spec is None:
                    continue
                edge_key = (spec.concept_id, rel_type, tgt_spec.concept_id)
                if edge_key in seen_edges:
                    continue
                seen_edges.add(edge_key)
                events.append({
                    "type": "ConceptLinked",
                    "src_id": spec.concept_id,
                    "tgt_id": tgt_spec.concept_id,
                    "rel_type": rel_type,
                })

    return events


def _concept_seed_event(spec: ConceptSeedSpec) -> dict[str, Any]:
    """Build one ``ConceptCreated`` event from a compiled ConceptSeedSpec."""
    ev: dict[str, Any] = {
        "type": "ConceptCreated",
        "id": spec.concept_id,
        "scheme_id": spec.scheme_id,
        "scheme_slug": spec.scheme_slug,
        "scheme_role": spec.scheme_role,
        "slug": spec.slug,
        "pref_label": spec.pref_label,
        "alt_labels": list(spec.alt_labels),
        "origin": spec.origin,
        "status": spec.status,
        "behavior": dict(spec.behavior),
    }
    if spec.definition is not None:
        ev["definition"] = spec.definition
    if spec.scope_note is not None:
        ev["scope_note"] = spec.scope_note
    if spec.pack_id is not None:
        ev["pack_id"] = spec.pack_id
    return ev


def build_custom_manifest_seed_events(
    manifest_data: Mapping[str, Any],
    *,
    available_manifests: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Build SKOS seed events for ONE tenant custom pack manifest (#16502).

    Uses the core + shipped-pack specs PLUS every other installed tenant
    manifest (``available_manifests``) as the parent/lookup table so custom
    concepts can inherit from or link to both core and shipped starter-pack
    concepts (e.g. ``broader: [dev:issue]`` or ``related: [product-strategy:customer]``)
    and to another installed tenant pack's concepts, then diffs against that
    base so ONLY the scheme/concept/link events the custom manifest introduces
    or customizes are emitted. Shipped-pack concepts are never re-emitted (the
    core pass already seeds them); a concept from ANOTHER installed tenant pack
    that this manifest links to IS emitted as its own target concept (with its
    links) so the link cannot be dropped when that sibling pack has not been
    seeded yet.
    The shipped-pack rulings are NOT applied to the custom manifest itself —
    tenant manifests are tenant-authored and must not inherit the shipped
    catalog's owner-approved overrides.
    """
    import yaml

    ns = str(manifest_data.get("namespace") or "").strip()
    ont = manifest_data.get("ontology")
    if not ns or not isinstance(ont, Mapping):
        return []
    base_specs = _specs_from_pack_manifests()
    shipped_keys = set(base_specs)
    installed_keys: set[tuple[str, str]] = set()
    for other_ns, yaml_text in sorted((available_manifests or {}).items()):
        if other_ns == ns or not isinstance(yaml_text, str):
            continue
        try:
            other_data = yaml.safe_load(yaml_text)
        except Exception:  # noqa: BLE001, RUF100
            continue
        if isinstance(other_data, Mapping):
            before_keys = set(base_specs)
            compile_manifest_ontology(
                other_data, specs=base_specs, apply_shipped_rulings=False,
            )
            installed_keys |= set(base_specs) - before_keys
    specs = {key: copy.deepcopy(spec) for key, spec in base_specs.items()}
    compile_manifest_ontology(
        manifest_data, specs=specs, apply_shipped_rulings=False,
    )
    custom_specs = {
        key: spec for key, spec in specs.items()
        if key not in base_specs or spec != base_specs[key]
    }
    if not custom_specs:
        return []
    # Another installed tenant pack's concept may be only a LINK TARGET. Seed
    # it too (with its own links) so the link cannot be silently dropped when
    # that sibling is not seeded yet (e.g. a later entry in the import's
    # pack_config) or a pre-existing custom pack was never seeded. Shipped-pack
    # targets are already seeded by the core pass and stay un-re-emitted.
    changed = True
    while changed:
        changed = False
        for spec in list(custom_specs.values()):
            for attr in ("broader", "related", "exact_match"):
                for tgt_scheme, tgt_slug in getattr(spec, attr):
                    key = (tgt_scheme, tgt_slug)
                    if (key in installed_keys and key not in shipped_keys
                            and key not in custom_specs):
                        tgt_spec = base_specs.get(key)
                        if tgt_spec is not None:
                            custom_specs[key] = tgt_spec
                            changed = True

    # Schemes referenced by the manifest's own concepts and by the targets of
    # the links those concepts declare (core schemes + any custom topic schemes).
    used_schemes: set[str] = set()
    scheme_specs: dict[str, ConceptSeedSpec] = {}
    edge_groups = ("broader", "related", "exact_match")
    for _key, spec in sorted(custom_specs.items(), key=lambda kv: kv[0]):
        used_schemes.add(spec.scheme_slug)
        scheme_specs.setdefault(spec.scheme_slug, spec)
        for attr in edge_groups:
            for tgt_scheme, tgt_slug in getattr(spec, attr):
                tgt_spec = specs.get((tgt_scheme, tgt_slug))
                if tgt_spec is not None:
                    used_schemes.add(tgt_spec.scheme_slug)
                    scheme_specs.setdefault(tgt_spec.scheme_slug, tgt_spec)

    events: list[dict[str, Any]] = []
    known_scheme_slugs: set[str] = set()
    for scheme_slug, title, description, _root in SCHEME_SPECS:
        if scheme_slug not in used_schemes:
            continue
        known_scheme_slugs.add(scheme_slug)
        events.append({
            "type": "ConceptSchemeUpserted",
            "id": deterministic_scheme_id(scheme_slug),
            "slug": scheme_slug,
            "role": "kind",
            "governance_mode": "governed",
            "title": title,
            "description": description,
        })
    for scheme_slug in sorted(used_schemes - known_scheme_slugs):
        spec = scheme_specs.get(scheme_slug)
        role = spec.scheme_role if spec is not None else "topic"
        events.append({
            "type": "ConceptSchemeUpserted",
            "id": deterministic_scheme_id(scheme_slug),
            "slug": scheme_slug,
            "role": role,
            "governance_mode": "open" if role == "topic" else "governed",
            "title": _human_label(scheme_slug),
            "description": "",
        })

    for _key, spec in sorted(custom_specs.items(), key=lambda kv: kv[0]):
        events.append(_concept_seed_event(spec))

    seen_edges: set[tuple[str, str, str]] = set()
    for _key, spec in sorted(custom_specs.items(), key=lambda kv: kv[0]):
        groups: tuple[tuple[str, list[tuple[str, str]]], ...] = (
            ("BROADER", spec.broader),
            ("RELATED", spec.related),
            ("EXACT_MATCH", spec.exact_match),
        )
        for rel_type, targets in groups:
            if rel_type not in SKOS_REL_TYPES:
                continue
            for tgt_scheme, tgt_slug in targets:
                tgt_spec = specs.get((tgt_scheme, tgt_slug))
                if tgt_spec is None:
                    continue
                edge_key = (spec.concept_id, rel_type, tgt_spec.concept_id)
                if edge_key in seen_edges:
                    continue
                seen_edges.add(edge_key)
                events.append({
                    "type": "ConceptLinked",
                    "src_id": spec.concept_id,
                    "tgt_id": tgt_spec.concept_id,
                    "rel_type": rel_type,
                })
    return events


def seed_concept_cache(
    packs: Mapping[str, Any] | None = None,
    *,
    packs_dir: Path | None = None,
    include_packs: bool = True,
    apply_shipped_rulings: bool = True,
    target_cache: ConceptCache | None = None,
) -> ConceptCache:
    """Hydrate and return a :class:`ConceptCache` with Core + Pack Type Schemes."""
    cache = target_cache if target_cache is not None else ConceptCache()
    for ev in build_type_scheme_seed_events(
        packs,
        packs_dir=packs_dir,
        include_packs=include_packs,
        apply_shipped_rulings=apply_shipped_rulings,
    ):
        cache.apply_event(ev)
    return cache


@lru_cache(maxsize=1)
def get_default_concept_cache() -> ConceptCache:
    """Return a cached :class:`ConceptCache` seeded with Core + shipped 7 packs."""
    return seed_concept_cache()


_SHIPPED_SCHEME_AND_CONCEPT_IDS: frozenset[str] | None = None
_SHIPPED_ENTITY_EVENT_TYPES: frozenset[str] = frozenset({
    "PointAdded",
    "OperatorAdded",
    "PointRevised",
    "PointPromoted",
    "OperatorPromoted",
    "ObjectRegistered",
    "SubjectAdded",
    "EventRecorded",
    "SourceCreated",
    "DocumentCreated",
    "EntityMutated",
    "EntityKindSet",
})


def _shipped_vocabulary_ids() -> frozenset[str]:
    global _SHIPPED_SCHEME_AND_CONCEPT_IDS
    if _SHIPPED_SCHEME_AND_CONCEPT_IDS is None:
        ids: set[str] = set(SCHEME_IDS.values())
        for ev in build_type_scheme_seed_events():
            ev_id = ev.get("id")
            if isinstance(ev_id, str) and ev_id:
                ids.add(ev_id)
        _SHIPPED_SCHEME_AND_CONCEPT_IDS = frozenset(ids)
    return _SHIPPED_SCHEME_AND_CONCEPT_IDS


def journal_needs_shipped_type_schemes(events: list[dict[str, Any]] | tuple[dict[str, Any], ...]) -> bool:
    """True when *events* writes entity/point rows or links against shipped SKOS IDs."""
    shipped_ids = _shipped_vocabulary_ids()
    for raw in events:
        if not isinstance(raw, dict):
            continue
        ev = raw.get("point") if isinstance(raw.get("point"), dict) and "type" not in raw else raw
        t = raw.get("type") or (ev.get("type") if isinstance(ev, dict) else None)
        if t in _SHIPPED_ENTITY_EVENT_TYPES:
            return True
        if t in (
            "ConceptSchemeUpserted",
            "ConceptCreated",
            "ConceptUpdated",
            "ConceptSuperseded",
            "ConceptLinked",
        ):
            for key in ("id", "scheme_id", "schemeId", "src_id", "srcId", "tgt_id", "tgtId"):
                val = raw.get(key)
                if isinstance(val, str) and val in shipped_ids:
                    return True
    return False


#: Shipped concepts a later vocabulary ruling RETIRED, with their replacement.
#: Kept out of `build_type_scheme_seed_events` because a `ConceptSuperseded`
#: event in the seed list would force `apply_skos_seed_events` off the batched
#: three-event-type path (#13722 budget); `seed_type_schemes_to_store` applies
#: these alongside the seed on the projection/journal path, and the record
#: migration retires the stored row for existing Postgres tenants (#16871).
_RETIRED_SHIPPED_CONCEPTS: tuple[tuple[str, str, str], ...] = (
    ("dev:risk", "core:risk", CORE_OBJECT_TYPES_SCHEME),
)


def retired_shipped_concept_events() -> list[dict[str, Any]]:
    """Idempotent ``ConceptSuperseded`` events for retired shipped concepts."""
    return [
        {
            "type": "ConceptSuperseded",
            "id": deterministic_concept_id(scheme, old),
            "superseded_by": deterministic_concept_id(scheme, new),
        }
        for old, new, scheme in _RETIRED_SHIPPED_CONCEPTS
    ]


#: Guard for the seed-state set AND the per-tenant lock registry below.
#: ⛔ NEVER held across DB I/O (#13722 Fix 1): the old process-global lock was
#: held for the whole seed (~500 round trips) so every tenant waiting on ANY
#: other tenant's seed serialized behind it. It is now acquired only to look
#: up/create/refcount/release a PER-KEY lock.
_RECORD_SEED_LOCK = threading.Lock()
#: ``(cache_key, org_id, graph_id) → [threading.Lock, refcount]``. Entries are
#: deleted when the last waiter/holder releases (refcount reaches 0), so the
#: registry cannot grow without bound.
_SEED_KEY_LOCKS: dict[tuple[str, str, str], list[Any]] = {}
_SEEDED_RECORD_TENANTS: set[tuple[str, str, str]] = set()
#: #16839: bounded per-tenant failure cooldown for best-effort live-write SKOS
#: seeding. When a savepointed probe/seed fails (e.g. `QueryCanceled/57014`),
#: immediate subsequent live writes skip seeding until the deadline expires
#: rather than burning the live statement timeout on every write.
RECORD_SEED_FAILURE_COOLDOWN_SECONDS: float = 60.0
RECORD_SEED_FAILURE_COOLDOWN_MAX_SECONDS: float = 600.0
#: Saturate the backoff exponent BEFORE the multiplication: `2 ** (streak - 1)`
#: is an unbounded int and raises `OverflowError` converting to float from
#: streak >= 1025, which would replace the real seed exception and leave the
#: cooldown unset (every later live write then retries with no backoff at
#: all). The cap (600s) is reached at streak 5, so 10 is already generous.
_RECORD_SEED_MAX_BACKOFF_EXPONENT: int = 10
_RECORD_SEED_COOLDOWN_UNTIL: dict[tuple[str, str, str], float] = {}
_RECORD_SEED_FAILURE_STREAK: dict[tuple[str, str, str], int] = {}
_RESPECT_RECORD_SEED_COOLDOWN: ContextVar[bool] = ContextVar(
    "skos_respect_record_seed_cooldown", default=False)
#: #16892: when active (interactive record writes via ``RecordWriter.write``),
#: ``ensure_record_type_schemes_seeded`` seeds only the bounded shipped
#: scheme/concept/link vocabulary (``backfill_relations=False``) and skips
#: the unbounded 6-table ``backfill_kind_concept_relations`` scan + org-wide
#: exclusive advisory lock inside the live-write savepoint.
_SKIP_RECORD_SEED_BACKFILL: ContextVar[bool] = ContextVar(
    "skos_skip_record_seed_backfill", default=False)


@contextlib.contextmanager
def _seed_key_lock(key: tuple[str, str, str]):
    """Serialize seeding for ONE ``(cache_key, org_id, graph_id)`` only (#13722)."""
    with _RECORD_SEED_LOCK:
        entry = _SEED_KEY_LOCKS.get(key)
        if entry is None:
            entry = [threading.Lock(), 0]
            _SEED_KEY_LOCKS[key] = entry
        entry[1] += 1
        lock = entry[0]
    acquired = False
    try:
        lock.acquire()
        acquired = True
        yield
    finally:
        try:
            if acquired:
                lock.release()
        finally:
            with _RECORD_SEED_LOCK:
                entry[1] -= 1
                if entry[1] <= 0 and _SEED_KEY_LOCKS.get(key) is entry:
                    del _SEED_KEY_LOCKS[key]

#: Set while ``ensure_record_type_schemes_seeded`` is provisioning a caller's
#: connection.  A generic unit-test double models the DB-API surface but is not
#: a real Postgres driver connection (psycopg2/psycopg3 both expose ``.info``);
#: provisioning on one would execute hundreds of fake seed statements inside a
#: plan-equality test.  The direct ``seed_type_schemes_to_store`` entry point is
#: NOT gated — only the best-effort provisioning helper applied to arbitrary
#: ``RecordWriter`` targets is.
_ENSURE_DRIVER_REQUIRED: ContextVar[bool] = ContextVar(
    "skos_ensure_driver_required", default=False)


class _SeedConnectionUnsupported(RuntimeError):
    """A non-driver connection was handed to best-effort SKOS provisioning."""


class _SeedCooldownActive(RuntimeError):
    """Best-effort live-write SKOS seeding is in per-tenant failure cooldown (#16839)."""


@contextlib.contextmanager
def _respect_record_seed_cooldown():
    """Opt a live-write caller into the bounded per-tenant failure cooldown (#16839)."""
    token = _RESPECT_RECORD_SEED_COOLDOWN.set(True)
    try:
        yield
    finally:
        _RESPECT_RECORD_SEED_COOLDOWN.reset(token)


@contextlib.contextmanager
def _skip_record_seed_backfill():
    """Opt a live-write caller out of full-table HAS_KIND/HAS_GENRE backfill (#16892)."""
    token = _SKIP_RECORD_SEED_BACKFILL.set(True)
    try:
        yield
    finally:
        _SKIP_RECORD_SEED_BACKFILL.reset(token)


def _seed_cooldown_remaining(key: tuple[str, str, str]) -> float:
    with _RECORD_SEED_LOCK:
        until = _RECORD_SEED_COOLDOWN_UNTIL.get(key)
        if until is None:
            return 0.0
        remaining = until - time.monotonic()
        if remaining <= 0.0:
            _RECORD_SEED_COOLDOWN_UNTIL.pop(key, None)
            return 0.0
        return remaining


def _note_record_seed_failure(key: tuple[str, str, str]) -> None:
    if RECORD_SEED_FAILURE_COOLDOWN_SECONDS <= 0.0:
        return
    with _RECORD_SEED_LOCK:
        streak = _RECORD_SEED_FAILURE_STREAK.get(key, 0) + 1
        _RECORD_SEED_FAILURE_STREAK[key] = streak
        delay = min(
            RECORD_SEED_FAILURE_COOLDOWN_SECONDS
            * (2 ** min(streak - 1, _RECORD_SEED_MAX_BACKOFF_EXPONENT)),
            RECORD_SEED_FAILURE_COOLDOWN_MAX_SECONDS,
        )
        _RECORD_SEED_COOLDOWN_UNTIL[key] = time.monotonic() + delay


def _clear_record_seed_failure(key: tuple[str, str, str]) -> None:
    with _RECORD_SEED_LOCK:
        _RECORD_SEED_COOLDOWN_UNTIL.pop(key, None)
        _RECORD_SEED_FAILURE_STREAK.pop(key, None)


def record_type_schemes_seed_in_cooldown(
    record_conn: Any,
    *,
    org_id: str = "",
    graph_id: str = "",
    cache_key: str = "",
) -> bool:
    """Whether best-effort live-write SKOS seeding is currently in failure cooldown."""
    key = (cache_key or str(id(record_conn)), org_id, graph_id)
    return _seed_cooldown_remaining(key) > 0.0


@lru_cache(maxsize=1)
def _default_seed_probe_rows() -> tuple[str, str, str]:
    """The shipped seed rows the DB probe compares against (#13722 Fix 2).

    Built with the SAME row validators the single and batched write paths use
    (:func:`record_projection._skos_scheme_row` / ``_skos_concept_row`` /
    ``_skos_link_row``), so the probe cannot drift from what seeding writes.
    Returned as three JSON arrays for ``jsonb_to_recordset``.
    """
    from tortoise.record_projection import (
        _skos_concept_row,
        _skos_link_row,
        _skos_scheme_row,
    )

    schemes: list[dict[str, Any]] = []
    concepts: list[dict[str, Any]] = []
    links: list[dict[str, Any]] = []
    for ev in _default_type_scheme_seed_events():
        ev_type = ev.get("type")
        if ev_type == "ConceptSchemeUpserted":
            row = _skos_scheme_row("", "", ev)
            schemes.append({
                "id": row[2], "slug": row[3], "role": row[4],
                "governance_mode": row[5], "title": row[6],
                "description": row[7],
            })
        elif ev_type == "ConceptCreated":
            _node_params, p = _skos_concept_row("", "", ev)
            concepts.append({
                "node_key": p[2], "scheme_id": p[4], "slug": p[5],
                "pref_label": p[6], "alt_labels": p[7],
                "definition": p[8], "status": p[9], "origin": p[10],
                "pack_id": p[11], "behavior": p[12],
                "embedding": p[13], "superseded_by": p[14],
                "superseded_at": (str(p[15]) if p[15] is not None else None),
                "props": p[16],
            })
        elif ev_type == "ConceptLinked":
            row = _skos_link_row("", "", ev)
            links.append({
                "rel_type": row[0], "props": row[1],
                "src_id": row[2], "tgt_id": row[3],
            })
    return json.dumps(schemes), json.dumps(concepts), json.dumps(links)


#: ONE tenant-scoped probe (#13722 Fix 2): verifies every shipped scheme,
#: concept AND link row against the stored vocabulary using the SAME overwrite
#: semantics the seed upserts use. Checking existence alone would let a release
#: that changes shipped labels/definitions/behaviors/edges leave every existing
#: tenant stale forever, so each expected row is compared field by field
#: (COALESCE-guarded columns only fail on a non-null expectation; ``behavior``
#: only when the shipped payload is non-empty; ``props`` by containment because
#: the upsert merges). Returns a single boolean.
_SKOS_DB_PROBE_SQL = (
    "WITH exp_scheme AS ("
    " SELECT * FROM jsonb_to_recordset(%s::jsonb) AS t("
    "  id text, slug text, role text, governance_mode text,"
    "  title text, description text)),"
    " exp_concept AS ("
    " SELECT * FROM jsonb_to_recordset(%s::jsonb) AS t("
    "  node_key text, scheme_id text, slug text, pref_label text,"
    "  alt_labels text, definition text, status text, origin text,"
    "  pack_id text, behavior text, embedding text, superseded_by text,"
    "  superseded_at text, props text)),"
    " exp_link AS ("
    " SELECT * FROM jsonb_to_recordset(%s::jsonb) AS t("
    "  rel_type text, props text, src_id text, tgt_id text))"
    " SELECT ("
    "  NOT EXISTS ("
    "   SELECT 1 FROM exp_scheme e"
    "   LEFT JOIN public.concept_scheme c"
    "    ON c.org_id = %s AND c.graph_id = %s AND c.id = e.id"
    "   WHERE c.id IS NULL"
    "    OR c.slug IS DISTINCT FROM e.slug"
    "    OR c.role IS DISTINCT FROM e.role"
    "    OR c.governance_mode IS DISTINCT FROM e.governance_mode"
    "    OR c.title IS DISTINCT FROM e.title"
    "    OR (e.description IS NOT NULL"
    "        AND c.description IS DISTINCT FROM e.description))"
    "  AND NOT EXISTS ("
    "   SELECT 1 FROM exp_concept e"
    "   LEFT JOIN public.concept c"
    "    ON c.org_id = %s AND c.graph_id = %s AND c.node_key = e.node_key"
    "   WHERE c.node_key IS NULL"
    "    OR c.scheme_id IS DISTINCT FROM e.scheme_id"
    "    OR c.slug IS DISTINCT FROM e.slug"
    "    OR c.pref_label IS DISTINCT FROM e.pref_label"
    "    OR c.alt_labels IS DISTINCT FROM e.alt_labels::jsonb"
    "    OR c.status IS DISTINCT FROM e.status"
    "    OR c.origin IS DISTINCT FROM e.origin"
    "    OR (e.definition IS NOT NULL"
    "        AND c.definition IS DISTINCT FROM e.definition)"
    "    OR (e.pack_id IS NOT NULL"
    "        AND c.pack_id IS DISTINCT FROM e.pack_id)"
    "    OR (e.behavior::jsonb <> '{}'::jsonb"
    "        AND c.behavior IS DISTINCT FROM e.behavior::jsonb)"
    "    OR (e.embedding IS NOT NULL"
    "        AND c.embedding IS DISTINCT FROM e.embedding::jsonb)"
    "    OR (e.superseded_by IS NOT NULL"
    "        AND c.superseded_by IS DISTINCT FROM e.superseded_by)"
    "    OR (e.superseded_at IS NOT NULL"
    "        AND c.superseded_at IS DISTINCT FROM e.superseded_at::timestamptz)"
    "    OR NOT (c.props @> e.props::jsonb))"
    "  AND NOT EXISTS ("
    "   SELECT 1 FROM exp_link e"
    "   LEFT JOIN public.relation r"
    "    ON r.org_id = %s AND r.graph_id = %s"
    "   AND r.rel_type = e.rel_type AND r.src_label = 'Concept'"
    "   AND r.src_key = e.src_id AND r.tgt_label = 'Concept'"
    "   AND r.tgt_key = e.tgt_id AND r.idx = 0"
    "   WHERE r.rel_type IS NULL"
    "    OR r.props IS DISTINCT FROM e.props::jsonb)"
    " ) AS seeded"
)


def _record_vocabulary_present(
    record_conn: Any, *, org_id: str = "", graph_id: str = "",
) -> bool | None:
    """Is the shipped vocabulary already seeded (and current) for this tenant?

    Returns ``True``/``False`` on a real boolean answer, ``None`` when the
    connection could not answer with one (a unit-test double's cursor).
    A real SQLSTATE propagates so #16800's SAVEPOINT rolls the aborted
    transaction back cleanly; a non-SQLSTATE error on a double falls through
    to seeding with ``None``.
    """
    from tortoise.record_projection import scope_connection

    scheme_json, concept_json, link_json = _default_seed_probe_rows()
    try:
        cursor = scope_connection(record_conn, org_id)
        try:
            cursor.execute(_SKOS_DB_PROBE_SQL, (
                scheme_json, concept_json, link_json,
                org_id, graph_id, org_id, graph_id, org_id, graph_id,
            ))
            row = cursor.fetchone()
        finally:
            close = getattr(cursor, "close", None)
            if callable(close):
                close()
    except Exception as exc:
        if getattr(exc, "pgcode", None) or getattr(exc, "sqlstate", None):
            raise
        return None
    value = (row.get("seeded") if isinstance(row, Mapping)
             else (row[0] if row else None))
    if value is True:
        return True
    if value is False:
        return False
    return None


def _has_driver_identity(conn: Any) -> bool:
    module = getattr(type(conn), "__module__", "") or ""
    # A Mock/MagicMock auto-creates a non-None `.info`, so reject unittest.mock
    # BEFORE any attribute probe or it is misread as a real driver.
    if module == "unittest.mock" or module.startswith("unittest.mock."):
        return False
    try:
        if getattr(conn, "info", None) is not None:
            return True
    except Exception:  # noqa: BLE001, RUF100
        # A raising `.info` is not evidence of a test double; fall through to
        # the remaining checks / module test below.
        pass
    # A pool/proxy wrapper may not forward `.info`; follow the common wrapped
    # handle attributes before refusing, so a legitimate wrapper is not
    # silently skipped as if it were a unit-test double.
    for attr in ("_raw", "_conn", "connection"):
        try:
            inner = getattr(conn, attr, None)
            if (inner is not None and inner is not conn
                    and getattr(inner, "info", None) is not None):
                return True
        except Exception:  # noqa: BLE001, RUF100
            continue
    # Production connections are NEVER skipped for lacking a shape we know:
    # only an object DEFINED IN A TEST MODULE is treated as a unit-test double
    # (the reason this guard exists — a fake conn must not execute hundreds of
    # seed statements inside a plan-equality test). An unrecognised production
    # wrapper/driver is seeded; if it cannot answer the statements the failure
    # is surfaced as a warning, not silently swallowed as "not a driver".
    if (module == "tests"
            or module.startswith(("tests.", "test_", "tests_"))):
        return False
    # A test helper imported under another name (e.g. ``tests/conftest.py``
    # loaded as ``conftest``) is still a test module: its source file lives in
    # THIS repo's ``tests`` directory. (Not just any ancestor named ``test`` —
    # a production driver installed under e.g. ``/tmp/test/.venv`` is not a
    # test double.)
    mod = sys.modules.get(module)
    mod_file = getattr(mod, "__file__", None) or ""
    if mod_file:
        try:
            rel = Path(mod_file).resolve().relative_to(
                Path(__file__).resolve().parents[1])
        except ValueError:
            rel = None
        if rel is not None and rel.parts and rel.parts[0] == "tests":
            return False
    return True

_BACKFILL_REL_SPECS: tuple[tuple[str, str, str, str], ...] = (
    ("object", "Object", "HAS_KIND", "kind_concept_id"),
    ("subject", "Subject", "HAS_KIND", "kind_concept_id"),
    ("point", "Point", "HAS_KIND", "kind_concept_id"),
    ("event", "Event", "HAS_KIND", "kind_concept_id"),
    ("source", "Source", "HAS_KIND", "kind_concept_id"),
    ("source", "Source", "HAS_GENRE", "genre_concept_id"),
)


_RECORD_SKOS_ADVISORY_LOCK_SQL = (
    "SELECT pg_advisory_xact_lock(hashtextextended('record-skos:' || %s, 0))"
)
_RECORD_SKOS_ADVISORY_SHARED_LOCK_SQL = (
    "SELECT pg_advisory_xact_lock_shared(hashtextextended('record-skos:' || %s, 0))"
)
_RECORD_SKOS_ADVISORY_TRY_LOCK_SQL = (
    "SELECT pg_try_advisory_xact_lock(hashtextextended('record-skos:' || %s, 0))"
)


def backfill_kind_concept_relations(
    record_conn: Any,
    *,
    org_id: str = "",
    graph_id: str = "",
    batch_size: int | None = None,
    _before_chunk: Callable[[], None] | None = None,
    _after_chunk: Callable[[int], None] | None = None,
) -> int:
    """Idempotently backfill ``HAS_KIND``/``HAS_GENRE`` rows in ``public.relation``.

    Scoped to ``(org_id, graph_id)`` so migration ``20261214022244`` (which sets
    ``kind_concept_id``/``genre_concept_id`` before concepts are seeded) can be
    completed once ``public.concept`` rows exist.

    When ``batch_size`` is ``None`` (default), each of the 6 entity tables runs
    as one unbounded ``INSERT ... SELECT`` statement on the caller's
    transaction. When ``batch_size`` is a positive integer, each table loops
    with ``LIMIT %s`` until fewer than ``batch_size`` candidate rows remain
    (or a chunk inserts 0 rows).
    """
    if batch_size is not None and batch_size <= 0:
        raise ValueError("batch_size must be a positive integer")
    inserted = 0
    limit_clause = "LIMIT %s " if batch_size is not None else ""
    if batch_size is None:
        with record_conn.cursor() as cur:
            for table, entity_label, rel_type, col in _BACKFILL_REL_SPECS:
                sql = (
                    "INSERT INTO public.relation "
                    "(org_id, graph_id, rel_type, src_label, src_key, tgt_label, tgt_key, idx, props) "
                    f"SELECT e.org_id, e.graph_id, %s, %s, e.node_key, 'Concept', e.{col}, 0, '{{}}'::jsonb "
                    f"FROM public.{table} e "
                    "JOIN public.concept c "
                    f"  ON c.org_id = e.org_id AND c.graph_id = e.graph_id AND c.node_key = e.{col} "
                    f"WHERE e.org_id = %s AND e.graph_id = %s AND e.{col} IS NOT NULL "
                    "AND NOT EXISTS ("
                    "  SELECT 1 FROM public.relation r "
                    "  WHERE r.org_id = e.org_id "
                    "    AND r.graph_id = e.graph_id "
                    "    AND r.rel_type = %s "
                    "    AND r.src_label = %s "
                    "    AND r.src_key = e.node_key "
                    "    AND r.tgt_label = 'Concept' "
                    f"    AND r.tgt_key = e.{col} "
                    "    AND r.idx = 0"
                    ") "
                    # A custom Concept outside this seed can be deleted while
                    # its node_identity survives. Hold the target until commit.
                    "FOR KEY SHARE OF c "
                    "ON CONFLICT (org_id, graph_id, rel_type, src_label, src_key, tgt_label, tgt_key, idx) "
                    "DO NOTHING"
                )
                cur.execute(
                    sql,
                    (rel_type, entity_label, org_id, graph_id, rel_type, entity_label),
                )
                if getattr(cur, "rowcount", None) and cur.rowcount > 0:
                    inserted += int(cur.rowcount)
        return inserted

    for table, entity_label, rel_type, col in _BACKFILL_REL_SPECS:
        # The chunk's outer SELECT returns BOTH the candidate batch size and the
        # number of rows actually inserted. ``ON CONFLICT DO NOTHING`` skips
        # can make ``rowcount`` smaller than the candidate batch even when the
        # table still has more rows, so terminating on ``rowcount < batch_size``
        # stopped early. Terminate on the candidate count instead.
        sql = (
            "WITH batch AS ("
            "SELECT e.org_id, e.graph_id, %s AS rel_type, %s AS src_label, "
            f"e.node_key AS src_key, 'Concept' AS tgt_label, e.{col} AS tgt_key, "
            "0 AS idx, '{}'::jsonb AS props "
            "FROM public.node_identity ni "
            f"JOIN public.{table} e "
            "  ON e.org_id = ni.org_id AND e.graph_id = ni.graph_id AND e.node_key = ni.node_key "
            "JOIN public.concept c "
            f"  ON c.org_id = e.org_id AND c.graph_id = e.graph_id AND c.node_key = e.{col} "
            f"WHERE ni.org_id = %s AND ni.graph_id = %s AND ni.node_label = %s "
            f"AND e.{col} IS NOT NULL "
            "AND NOT EXISTS ("
            "  SELECT 1 FROM public.relation r "
            "  WHERE r.org_id = e.org_id "
            "    AND r.graph_id = e.graph_id "
            "    AND r.rel_type = %s "
            "    AND r.src_label = %s "
            "    AND r.src_key = e.node_key "
            "    AND r.tgt_label = 'Concept' "
            f"    AND r.tgt_key = e.{col} "
            "    AND r.idx = 0"
            ") "
            f"ORDER BY ni.node_key {limit_clause}"
            # Match the DELETE FROM public.node_identity lock order and hold the
            # node_identity row and target Concept until commit.
            "FOR KEY SHARE OF ni FOR SHARE OF e FOR KEY SHARE OF c"
            "), ins AS ("
            "INSERT INTO public.relation "
            "(org_id, graph_id, rel_type, src_label, src_key, tgt_label, tgt_key, idx, props) "
            "SELECT org_id, graph_id, rel_type, src_label, src_key, tgt_label, "
            "tgt_key, idx, props FROM batch "
            "ON CONFLICT (org_id, graph_id, rel_type, src_label, src_key, tgt_label, tgt_key, idx) "
            "DO NOTHING RETURNING 1"
            ") "
            "SELECT (SELECT count(*) FROM batch) AS batch_count, "
            "(SELECT count(*) FROM ins) AS ins_count"
        )
        params = (
            rel_type, entity_label, org_id, graph_id, entity_label,
            rel_type, entity_label, batch_size,
        )
        while True:
            if _before_chunk is not None:
                _before_chunk()
            with record_conn.cursor() as cur:
                cur.execute(sql, params)
                fetchone = getattr(cur, "fetchone", None)
                row = fetchone() if callable(fetchone) else None
                if isinstance(row, Mapping):
                    batch_count = int(row.get("batch_count") or 0)
                    ins_count = int(row.get("ins_count") or 0)
                elif isinstance(row, (tuple, list)) and len(row) >= 2:
                    batch_count = int(row[0] or 0)
                    ins_count = int(row[1] or 0)
                else:
                    # Minimal doubles without a 2-column CTE row (``row is
                    # None`` or a 1-tuple like ``(True,)``): fall back to
                    # rowcount for inserted rows and treat it as a drained
                    # single chunk. ``batch_count = 0`` guarantees termination
                    # even when ``rowcount >= batch_size``.
                    try:
                        raw_rc = getattr(cur, "rowcount", 0)
                        rc = int(raw_rc) if raw_rc and raw_rc > 0 else 0
                    except (TypeError, ValueError):
                        rc = 0
                    batch_count = 0
                    ins_count = rc
            inserted += ins_count
            if _after_chunk is not None:
                _after_chunk(ins_count)
            # Terminate on the CANDIDATE batch, not the inserted count: one
            # ``ON CONFLICT DO NOTHING`` skip must not end the loop early.
            # ``ins_count == 0`` is a safety stop so a non-advancing snapshot
            # or mock cannot spin forever.
            if batch_count < batch_size or ins_count == 0:
                break
    return inserted


def seed_type_schemes_to_store(
    *,
    projection: Any = None,
    journal: Any = None,
    record_conn: Any = None,
    org_id: str = "",
    graph_id: str = "",
    packs: Mapping[str, Any] | None = None,
    include_packs: bool = True,
    apply_shipped_rulings: bool = True,
    backfill_relations: bool = True,
    already_scoped: bool = False,
) -> dict[str, int]:
    """Idempotently seed Type Schemes & Concepts into FalkorDB/Journal/Postgres.

    ``already_scoped`` is set by ``ensure_record_type_schemes_seeded`` after its
    DB existence probe has already run ``scope_connection(record_conn, org_id)``
    on this same transaction — avoiding a duplicate tenant-scope round trip when
    the probe misses and falls through to seeding (#13722 Fix 2).
    """
    if (
        record_conn is not None
        and _ENSURE_DRIVER_REQUIRED.get()
        and not _has_driver_identity(record_conn)
    ):
        raise _SeedConnectionUnsupported(
            "best-effort record provisioning requires a real DB-API driver "
            "connection; this target has no driver identity"
        )
    events = build_type_scheme_seed_events(
        packs, include_packs=include_packs, apply_shipped_rulings=apply_shipped_rulings,
    )
    retirements = retired_shipped_concept_events()
    applied = 0
    backfilled_relations = 0
    if journal is not None:
        for ev in events:
            journal.append(ev)
        for ev in retirements:
            journal.append(ev)
    if projection is not None:
        for ev in events:
            projection.apply(ev)
            applied += 1
        for ev in retirements:
            projection.apply(ev)
    if record_conn is not None:
        from tortoise.live_write import replay_seed_events

        if backfill_relations:
            # Take the same org lock as the legacy writer BEFORE touching
            # Concept rows, so neither can wait on a lock held by the other.
            # Under READ COMMITTED the scan sees earlier writers, and later
            # writers see the committed seed in their edge trigger (#16191).
            lock_sql = (
                "SELECT pg_advisory_xact_lock(hashtextextended('record-skos:' || %s, 0))"
            )
            if already_scoped:
                cur = record_conn.cursor()
                try:
                    cur.execute(lock_sql, (org_id,))
                finally:
                    close = getattr(cur, "close", None)
                    if callable(close):
                        close()
            else:
                from tortoise.record_projection import scope_connection

                with scope_connection(record_conn, org_id) as cur:
                    cur.execute(lock_sql, (org_id,))
        projected = replay_seed_events(
            events, record_conn, org_id=org_id, graph_id=graph_id,
        )
        if applied == 0:
            applied = projected
        if backfill_relations:
            backfilled_relations = backfill_kind_concept_relations(
                record_conn, org_id=org_id, graph_id=graph_id,
            )
    return {
        "schemes": sum(1 for e in events if e["type"] == "ConceptSchemeUpserted"),
        "concepts": sum(1 for e in events if e["type"] == "ConceptCreated"),
        "links": sum(1 for e in events if e["type"] == "ConceptLinked"),
        "events": len(events),
        "applied": applied,
        "backfilled_relations": backfilled_relations,
    }


def seed_custom_manifest_to_store(
    manifest_data: Mapping[str, Any],
    *,
    projection: Any = None,
    record_conn: Any = None,
    org_id: str = "",
    graph_id: str = "",
    backfill_relations: bool = True,
    available_manifests: Mapping[str, str] | None = None,
) -> dict[str, int]:
    """Seed ONE custom tenant pack manifest into FalkorDB and/or Postgres (#16502)."""
    if record_conn is not None and (not org_id or not graph_id):
        raise ValueError(
            "seed_custom_manifest_to_store needs org_id and graph_id for Postgres")
    events = build_custom_manifest_seed_events(
        manifest_data, available_manifests=available_manifests,
    )
    summary = {
        "schemes": sum(1 for e in events if e["type"] == "ConceptSchemeUpserted"),
        "concepts": sum(1 for e in events if e["type"] == "ConceptCreated"),
        "links": sum(1 for e in events if e["type"] == "ConceptLinked"),
        "events": len(events),
        "applied": 0,
        "backfilled_relations": 0,
    }
    if not events:
        return summary
    applied = 0
    backfilled_relations = 0
    if projection is not None:
        from tortoise.projection import _live_write_scope

        with _live_write_scope("custom_pack_seed"):
            for ev in events:
                projection.apply(ev)
                applied += 1
        invalidate = getattr(projection, "_invalidate_graph_concept_cache", None)
        if callable(invalidate):
            invalidate()
    if record_conn is not None:
        from tortoise.live_write import replay_seed_events
        from tortoise.record_projection import scope_connection

        # Same org lock as the core seeder/live writer, taken BEFORE touching
        # Concept rows so neither side can wait on a lock held by the other.
        with scope_connection(record_conn, org_id) as cur:
            cur.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended('record-skos:' || %s, 0))",
                (org_id,),
            )
        projected = replay_seed_events(
            events, record_conn, org_id=org_id, graph_id=graph_id,
        )
        if applied == 0:
            applied = projected
        if backfill_relations:
            backfilled_relations = backfill_kind_concept_relations(
                record_conn, org_id=org_id, graph_id=graph_id,
            )
    summary["applied"] = applied
    summary["backfilled_relations"] = backfilled_relations
    return summary


def seed_quiet_record_tenants(
    conn: Any,
    *,
    org_id: str | None = None,
    graph_id: str | None = None,
) -> dict[str, Any]:
    """Idempotently seed SKOS Type Schemes for quiet Postgres tenant graphs (#16502).

    A tenant that has only ever been read (or never written) has no
    ``cs_core:objectTypes`` scheme in ``public.concept_scheme``.  Seed every
    such graph's core vocabulary now, so a later first write never lands a
    ``HAS_KIND`` edge against missing concepts.

    When ``graph_id`` is provided it is seeded FIRST among any other quiet
    graphs of the org (#13722 Fix 4), so the graph that triggered provisioning
    is ready before unrelated quiet graphs are processed.

    Runs on the ``tortoise_record_app`` role (``NOBYPASSRLS``), which has no
    grant on ``public.graphs`` and reads ``public.record_cursor`` /
    ``public.concept_scheme`` under ``FORCE ROW LEVEL SECURITY``:

    * ``org_id`` is required (``ValueError`` if omitted, because
      ``tortoise_record_app`` cannot enumerate across orgs under RLS), the
      connection is scoped to ``org_id``, and provisioned graphs missing
      ``cs_core:objectTypes`` are read from ``public.record_cursor``.
    """
    from tortoise.record_projection import scope_connection

    scheme_id = SCHEME_IDS[CORE_OBJECT_TYPES_SCHEME]
    summary = {
        "schemes": 0,
        "concepts": 0,
        "links": 0,
        "events": 0,
        "applied": 0,
        "backfilled_relations": 0,
        "graphs": 0,
        "seeded_graphs": 0,
        "seeded": [],
    }

    def _seed_one(row_org: str, row_graph: str) -> None:
        result = seed_type_schemes_to_store(
            record_conn=conn,
            org_id=row_org,
            graph_id=row_graph,
            backfill_relations=True,
        )
        for key in ("schemes", "concepts", "links", "events", "applied",
                    "backfilled_relations"):
            summary[key] += int(result.get(key, 0) or 0)
        summary["graphs"] += 1
        summary["seeded_graphs"] += 1
        summary["seeded"].append((row_org, row_graph))

    if not org_id:
        raise ValueError(
            "seed_quiet_record_tenants requires org_id "
            "(tortoise_record_app cannot enumerate across orgs under RLS)"
        )

    sql = (
        "SELECT rc.org_id, rc.graph_id FROM public.record_cursor rc "
        "WHERE rc.org_id = %s AND NOT EXISTS ("
        "SELECT 1 FROM public.concept_scheme cs "
        "WHERE cs.org_id = rc.org_id AND cs.graph_id = rc.graph_id "
        "AND cs.id = %s"
        ") ORDER BY rc.org_id, rc.graph_id"
    )
    cur = scope_connection(conn, org_id)
    try:
        cur.execute(sql, (org_id, scheme_id))
        fetchall = getattr(cur, "fetchall", None)
        if callable(fetchall):
            rows = list(fetchall() or ())
        else:
            rows = []
            while True:
                row = cur.fetchone()
                if not row:
                    break
                rows.append(row)
    finally:
        close = getattr(cur, "close", None)
        if callable(close):
            close()

    if graph_id:
        rows.sort(key=lambda row: 0 if (
            row and len(row) >= 2
            and str(row[0]) == org_id and str(row[1]) == graph_id
        ) else 1)

    for row in rows:
        if not row or len(row) < 2:
            continue
        row_org, row_graph = str(row[0]), str(row[1])
        if not row_org or not row_graph:
            continue
        _seed_one(row_org, row_graph)
    return summary


def backfill_record_kind_relations(
    conn: Any,
    *,
    org_id: str,
    graph_id: str | None = None,
    batch_size: int = 2000,
) -> dict[str, Any]:
    """Bounded, out-of-band ``HAS_KIND``/``HAS_GENRE`` relation repair (#16892).

    Unlike :func:`seed_quiet_record_tenants`, this does NOT gate on
    ``NOT EXISTS (public.concept_scheme)`` — so tenants whose core SKOS
    vocabulary was seeded by a live write (with historical backfill skipped)
    are still reached and repaired.

    For each target graph (either the specified ``graph_id`` or all org graphs
    discovered from ``public.record_cursor`` under ``scope_connection``), runs
    chunked :func:`backfill_kind_concept_relations` with ``batch_size``. Before
    the chunk loop it performs at most one non-blocking
    ``pg_try_advisory_xact_lock`` drain probe, committing immediately so an
    acquired lock is held for under a millisecond and the backfill never enters
    Postgres's lock wait queue. Each chunk then takes the ``#16191`` org-wide
    *shared* advisory lock under ``scope_connection`` and commits when ``conn``
    supports ``commit()``: shared is compatible with live writes' ``skos_writer``
    trigger (``pg_advisory_xact_lock_shared``) while still serializing against
    the exclusive SKOS seeders (``seed_type_schemes_to_store`` /
    ``seed_custom_manifest_to_store``).

    Operators can invoke this directly on a ``tortoise_record_app`` connection:

        backfill_record_kind_relations(conn, org_id="org-...", graph_id=None, batch_size=2000)
    """
    from tortoise.record_projection import scope_connection

    if not org_id:
        raise ValueError(
            "backfill_record_kind_relations requires org_id "
            "(tortoise_record_app cannot enumerate across orgs under RLS)"
        )
    if batch_size <= 0:
        raise ValueError("batch_size must be a positive integer")

    probed_orgs: set[str] = set()
    probe_results: list[bool] = []
    summary: dict[str, Any] = {
        "org_id": org_id,
        "graphs": 0,
        "chunks": 0,
        "backfilled_relations": 0,
        "backfilled": [],
        "drain_probe_acquired": None,
    }
    commit_fn = getattr(conn, "commit", None)
    can_commit = callable(commit_fn)

    targets: list[tuple[str, str]]
    if graph_id:
        targets = [(org_id, graph_id)]
    else:
        sql = (
            "SELECT rc.org_id, rc.graph_id FROM public.record_cursor rc "
            "WHERE rc.org_id = %s "
            "ORDER BY rc.org_id, rc.graph_id"
        )
        cur = scope_connection(conn, org_id)
        try:
            cur.execute(sql, (org_id,))
            fetchall = getattr(cur, "fetchall", None)
            if callable(fetchall):
                rows = list(fetchall() or ())
            else:
                rows = []
                while True:
                    row = cur.fetchone()
                    if not row:
                        break
                    rows.append(row)
        finally:
            close = getattr(cur, "close", None)
            if callable(close):
                close()
        targets = [
            (str(row[0]), str(row[1]))
            for row in rows
            if row and len(row) >= 2 and str(row[0]) and str(row[1])
        ]

    for row_org, row_graph in targets:
        # One non-blocking drain probe per org before the chunk loop: never
        # enter Postgres's lock wait queue. Under autocommit there is no xact
        # lock; skip and let the result stay None. Commit immediately after
        # the cursor closes so any acquired lock is held for < 1 ms with zero
        # queries inside the transaction.
        if (
            can_commit
            and not getattr(conn, "autocommit", False)
            and row_org not in probed_orgs
        ):
            with scope_connection(conn, row_org) as probe_cur:
                probe_cur.execute(_RECORD_SKOS_ADVISORY_TRY_LOCK_SQL, (row_org,))
                fetchone = getattr(probe_cur, "fetchone", None)
                row = fetchone() if callable(fetchone) else None
                if isinstance(row, Mapping):
                    acquired = next(iter(row.values()), False)
                elif isinstance(row, (tuple, list)):
                    acquired = row[0] if row else False
                else:
                    acquired = row or False
                probe_results.append(bool(acquired))
                probed_orgs.add(row_org)
            commit_fn()

        def _before_chunk(_org: str = row_org) -> None:
            with scope_connection(conn, _org) as lock_cur:
                lock_cur.execute(_RECORD_SKOS_ADVISORY_SHARED_LOCK_SQL, (_org,))

        def _after_chunk(_rc: int) -> None:
            summary["chunks"] += 1
            if can_commit:
                commit_fn()

        graph_inserted = backfill_kind_concept_relations(
            conn,
            org_id=row_org,
            graph_id=row_graph,
            batch_size=batch_size,
            _before_chunk=_before_chunk,
            _after_chunk=_after_chunk,
        )
        summary["graphs"] += 1
        summary["backfilled_relations"] += graph_inserted
        summary["backfilled"].append((row_org, row_graph))
    summary["drain_probe_acquired"] = (
        all(probe_results) if probe_results else None
    )
    return summary


@lru_cache(maxsize=1)
def _shipped_graph_expectations() -> tuple[
        dict[str, tuple[Any, ...]], dict[str, tuple[Any, ...]],
        frozenset[tuple[str, str, str]]]:
    """Expected shipped schemes/concepts/links for the graph content probe."""
    schemes: dict[str, tuple[Any, ...]] = {}
    concepts: dict[str, tuple[Any, ...]] = {}
    links: set[tuple[str, str, str]] = set()
    for ev in _default_type_scheme_seed_events():
        t = ev.get("type")
        if t == "ConceptSchemeUpserted":
            slug = ev.get("slug")
            schemes[str(ev.get("id"))] = (
                slug,
                ev.get("role") or "topic",
                ev.get("governance_mode") or ev.get("governanceMode") or "open",
                ev.get("title") or slug,
                ev.get("description"),
            )
        elif t == "ConceptCreated":
            concepts[str(ev.get("id"))] = (
                ev.get("scheme_id"),
                ev.get("slug"),
                ev.get("pref_label"),
                tuple(str(a) for a in (ev.get("alt_labels") or ())),
                ev.get("status") or "live",
                ev.get("origin"),
                ev.get("pack_id"),
                ev.get("definition"),
                ev.get("scope_note"),
            )
        elif t == "ConceptLinked":
            links.add((
                str(ev.get("src_id")),
                str(ev.get("rel_type")),
                str(ev.get("tgt_id")),
            ))
    return schemes, concepts, frozenset(links)


def _graph_vocabulary_present(projection: Any, graph: Any) -> bool:
    """Is *graph* already carrying the current shipped SKOS vocabulary?

    A content probe over the shipped ids/links plus the retired-concept status
    (the graph counterpart of `_record_vocabulary_present`), so an upgraded
    graph is re-seeded when core:risk / the new packs are missing or the
    retired dev:risk Concept is still live (#16871).
    """
    exec_fn = getattr(projection, "_exec_skos_cypher", None)

    def _run(cypher: str, params: dict[str, Any]) -> list[Any]:
        if exec_fn is not None:
            res = exec_fn(graph, cypher, params)
        else:
            res = graph.ro_query(cypher, params=params)
        return list(getattr(res, "result_set", None) or ())

    exp_schemes, exp_concepts, exp_links = _shipped_graph_expectations()
    concept_ids = sorted(exp_concepts)
    try:
        scheme_rows = _run(
            "MATCH (cs:ConceptScheme) WHERE cs.id IN $ids RETURN cs.id, "
            "cs.slug, cs.role, cs.governanceMode, cs.title, cs.description",
            {"ids": sorted(exp_schemes)},
        )
        seen_schemes: set[str] = set()
        for r in scheme_rows:
            sid = str(r[0])
            seen_schemes.add(sid)
            expected = exp_schemes.get(sid)
            if expected is None:
                continue
            exp_slug, exp_role, exp_gov, exp_title, exp_desc = expected
            if (
                r[1] != exp_slug
                or r[2] != exp_role
                or r[3] != exp_gov
                or r[4] != exp_title
                or (exp_desc is not None and r[5] != exp_desc)
            ):
                return False
        if seen_schemes != set(exp_schemes):
            return False
        concept_rows = _run(
            "MATCH (c:Concept) WHERE c.id IN $ids RETURN c.id, c.schemeId, "
            "c.slug, c.prefLabel, c.altLabels, c.status, c.origin, c.packId, "
            "c.definition, c.scopeNote",
            {"ids": concept_ids},
        )
        seen: set[str] = set()
        for r in concept_rows:
            cid = str(r[0])
            seen.add(cid)
            expected = exp_concepts.get(cid)
            if expected is None:
                continue
            (
                exp_scheme_id, exp_slug, exp_pref_label, exp_alt_labels,
                exp_status, exp_origin, exp_pack_id, exp_definition,
                exp_scope_note,
            ) = expected
            if (
                r[1] != exp_scheme_id
                or r[2] != exp_slug
                or r[3] != exp_pref_label
                or tuple(str(a) for a in (r[4] or ())) != exp_alt_labels
                or r[5] != exp_status
                or r[6] != exp_origin
                or (exp_pack_id is not None and r[7] != exp_pack_id)
                or (exp_definition is not None and r[8] != exp_definition)
                or (exp_scope_note is not None and r[9] != exp_scope_note)
            ):
                return False
        if seen != set(concept_ids):
            return False
        link_rows = _run(
            "MATCH (a:Concept)-[r]->(b:Concept) "
            "WHERE a.id IN $ids AND b.id IN $ids "
            "AND type(r) IN ['BROADER','RELATED','EXACT_MATCH'] "
            "RETURN a.id, type(r), b.id",
            {"ids": concept_ids},
        )
        # Additive seeding MERGEs shipped edges and never deletes extras, so
        # require only that every expected link is present (#16883).
        actual_links = {(str(r[0]), str(r[1]), str(r[2])) for r in link_rows}
        if not exp_links <= actual_links:
            return False
        retired = retired_shipped_concept_events()
        if retired:
            old_ids = [ev["id"] for ev in retired]
            ret_rows = _run(
                "MATCH (c:Concept) WHERE c.id IN $ids "
                "RETURN c.id, c.status, c.supersededBy",
                {"ids": old_ids},
            )
            by_id = {ev["id"]: ev for ev in retired}
            for r in ret_rows:
                ev = by_id.get(str(r[0]))
                if ev is not None and (
                    r[1] != "superseded" or r[2] != ev["superseded_by"]):
                    return False
        return True
    except Exception:  # noqa: BLE001, RUF100 — unknown shape reads as stale
        return False


def ensure_graph_type_schemes_seeded(
    projection: Any, *, only_if_entities: bool = False,
) -> int:
    """Idempotently seed Type Schemes & Concepts into *projection* if not yet present."""
    if projection is None:
        return 0
    graph = getattr(projection, "g", None)
    if graph is None:
        return 0
    if _graph_vocabulary_present(projection, graph):
        return 0
    exec_fn = getattr(projection, "_exec_skos_cypher", None)
    if only_if_entities and exec_fn is not None:
        ent_res = exec_fn(
            graph,
            "MATCH (n) WHERE (n:Object OR n:Subject OR n:Point OR n:Event OR n:Source) "
            "AND (n.kindConceptId IS NOT NULL OR n.genreConceptId IS NOT NULL) "
            "RETURN count(n) LIMIT 1",
            {},
        )
        ent_rows = getattr(ent_res, "result_set", None) or ()
        if not (ent_rows and ent_rows[0] and int(ent_rows[0][0] or 0) > 0):
            return 0
    summary = seed_type_schemes_to_store(projection=projection)
    with contextlib.suppress(Exception):
        projection._type_schemes_seeded = True
    return int(summary.get("applied", 0))


def seed_tenant_manifest_type_schemes(projection: Any) -> int:
    """Re-seed uploaded tenant-pack SKOS into *projection* (#16537).

    A journal rebuild wipes ``:Concept``/``:ConceptScheme`` and replays only
    journal records, while ``:PackManifest`` nodes are restored from the
    config snapshot. Tenant pack SKOS is not journaled, so without this hook a
    rebuild silently drops uploaded vocabulary and skips ``HAS_KIND`` edges
    whose ``kindConceptId`` is a custom concept. Idempotent; best-effort.
    """
    if projection is None:
        return 0
    try:
        from tortoise.pack_manifest_store import _get_tenant_manifest_yamls

        class _ProjectionView:
            def _get_proj(self_inner):
                return projection

        manifests = _get_tenant_manifest_yamls(_ProjectionView())
    except Exception as exc:  # noqa: BLE001, RUF100
        log.warning(
            "tenant-pack SKOS re-seed could not read :PackManifest nodes (%s: %s)",
            type(exc).__name__, exc,
        )
        return 0
    if not manifests:
        return 0
    # Links from a custom manifest may target SHIPPED concepts (core / starter
    # packs). Ensure those exist even when the journal carried no kind-carrying
    # entity and the caller's `only_if_entities` gate skipped core seeding.
    with contextlib.suppress(Exception):
        ensure_graph_type_schemes_seeded(projection)
    import yaml

    applied = 0
    for _ns, yaml_text in sorted(manifests.items()):
        try:
            data = yaml.safe_load(yaml_text)
        except Exception:  # noqa: BLE001, RUF100
            continue
        if not isinstance(data, Mapping):
            continue
        try:
            events = build_custom_manifest_seed_events(
                data, available_manifests=manifests,
            )
            for ev in events:
                projection.apply(ev)
                applied += 1
        except Exception as exc:  # noqa: BLE001, RUF100
            log.warning(
                "tenant-pack SKOS re-seed skipped %s (%s: %s)",
                _ns, type(exc).__name__, exc,
            )
    if applied:
        invalidate = getattr(projection, "_invalidate_graph_concept_cache", None)
        if callable(invalidate):
            invalidate()
    return applied


def mark_record_type_schemes_seeded(
    *,
    org_id: str = "",
    graph_id: str = "",
    cache_key: str = "",
) -> None:
    """Record a tenant as seeded AFTER its Postgres transaction commits."""
    if not cache_key:
        return
    key = (cache_key, org_id, graph_id)
    with _RECORD_SEED_LOCK:
        _SEEDED_RECORD_TENANTS.add(key)
        _RECORD_SEED_COOLDOWN_UNTIL.pop(key, None)
        _RECORD_SEED_FAILURE_STREAK.pop(key, None)


def record_type_schemes_seeded(
    record_conn: Any,
    *,
    org_id: str = "",
    graph_id: str = "",
    cache_key: str = "",
) -> bool:
    """Whether best-effort SKOS provisioning already ran for this tenant."""
    key = (cache_key or str(id(record_conn)), org_id, graph_id)
    with _RECORD_SEED_LOCK:
        return key in _SEEDED_RECORD_TENANTS


def _run_locked_backfill_only(
    record_conn: Any,
    *,
    org_id: str,
    graph_id: str,
) -> dict[str, int]:
    """Acquire the #16191 org lock under ``scope_connection`` and run relation backfill only."""
    from tortoise.record_projection import scope_connection

    with scope_connection(record_conn, org_id) as cur:
        cur.execute(_RECORD_SKOS_ADVISORY_LOCK_SQL, (org_id,))
    backfilled = backfill_kind_concept_relations(
        record_conn, org_id=org_id, graph_id=graph_id,
    )
    return {
        "schemes": 0,
        "concepts": 0,
        "links": 0,
        "events": 0,
        "applied": 0,
        "backfilled_relations": backfilled,
    }


def ensure_record_type_schemes_seeded(
    record_conn: Any,
    *,
    org_id: str = "",
    graph_id: str = "",
    cache_key: str = "",
    defer_mark: bool = False,
    backfill_relations: bool | None = None,
) -> dict[str, int] | None:
    """Seed Postgres SKOS Type Schemes (+ optional ``HAS_KIND``/``HAS_GENRE`` backfill) once per tenant.

    Coordination is PER-KEY (``(cache_key, org_id, graph_id)``) and held across
    DB I/O only for that one key plus a short registry lock for the cache set
    (#13722 Fix 1). On an in-memory cache miss, ONE tenant-scoped probe checks
    whether every shipped scheme, concept and link row is present AND matches
    the current shipped vocabulary — content, not just IDs (#13722 Fix 2) — so
    a restart (or another process's seed) marks the tenant seeded after one
    probe, while a release that changes shipped SKOS content still re-seeds.

    When ``backfill_relations`` is ``None``, the default follows
    :data:`_SKIP_RECORD_SEED_BACKFILL`: live writes opt out via
    :func:`_skip_record_seed_backfill` so they seed only the bounded shipped
    vocabulary without running the 6-table historical relation scan or taking
    the org-wide exclusive advisory lock inside the savepoint (#16892), while
    explicit, provisioning, and pack-manifest callers preserve full ``#16191``
    advisory-locked backfill.

    When ``backfill_relations is True`` explicitly and core vocabulary is
    already present (in ``_SEEDED_RECORD_TENANTS`` or via DB probe), the
    redundant ``replay_seed_events`` is skipped, but the ``#16191`` exclusive
    advisory lock is still acquired under ``scope_connection`` and
    :func:`backfill_kind_concept_relations` still runs (#16892).
    """
    if record_conn is None:
        return None
    run_backfill = (
        not _SKIP_RECORD_SEED_BACKFILL.get()
        if backfill_relations is None
        else bool(backfill_relations)
    )
    key = (cache_key or str(id(record_conn)), org_id, graph_id)
    with _seed_key_lock(key):
        with _RECORD_SEED_LOCK:
            cached_seeded = key in _SEEDED_RECORD_TENANTS
        if cached_seeded:
            if backfill_relations is True:
                if not _has_driver_identity(record_conn):
                    raise _SeedConnectionUnsupported(
                        "best-effort record provisioning requires a real DB-API driver "
                        "connection; this target has no driver identity"
                    )
                return _run_locked_backfill_only(
                    record_conn, org_id=org_id, graph_id=graph_id,
                )
            return None
        respect_cooldown = _RESPECT_RECORD_SEED_COOLDOWN.get()
        if respect_cooldown and _seed_cooldown_remaining(key) > 0.0:
            raise _SeedCooldownActive(
                "SKOS seeding skipped while per-tenant failure cooldown is active"
            )
        token = _ENSURE_DRIVER_REQUIRED.set(True)
        already_scoped = False
        try:
            if _has_driver_identity(record_conn):
                present = _record_vocabulary_present(
                    record_conn, org_id=org_id, graph_id=graph_id,
                )
                if present is True:
                    summary = (
                        _run_locked_backfill_only(
                            record_conn, org_id=org_id, graph_id=graph_id,
                        )
                        if backfill_relations is True
                        else None
                    )
                    _clear_record_seed_failure(key)
                    if not defer_mark:
                        with _RECORD_SEED_LOCK:
                            _SEEDED_RECORD_TENANTS.add(key)
                    return summary
                if present is False:
                    # The probe's scope_connection already scoped this
                    # transaction; skip the duplicate in the seed below.
                    already_scoped = True
            summary = seed_type_schemes_to_store(
                record_conn=record_conn,
                org_id=org_id,
                graph_id=graph_id,
                backfill_relations=run_backfill,
                already_scoped=already_scoped,
            )
        except _SeedConnectionUnsupported:
            raise
        except Exception:
            if respect_cooldown:
                _note_record_seed_failure(key)
            raise
        finally:
            _ENSURE_DRIVER_REQUIRED.reset(token)
        _clear_record_seed_failure(key)
        if not defer_mark:
            with _RECORD_SEED_LOCK:
                _SEEDED_RECORD_TENANTS.add(key)
        return summary


def _find_core_other_slug() -> str:
    return CORE_OTHER_SLUG
