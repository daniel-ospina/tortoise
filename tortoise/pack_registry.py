"""Pack Registry — catalogs expansion packs from packs/*/manifest.yaml.

Loads all manifests at startup (no code execution). Validates against schema.
Provides queryable registry: "what packs are installed?" without importing connectors.

Design:
  - Manifest-first: parse YAML only. No connector code executed on load.
  - Idempotent: safe to re-run register(). Duplicates are skipped.
  - Independent layers: ontology, connector status, and tools are queryable separately.
  - Namespace enforcement: all kinds are prefixed with pack namespace on registration.
"""
from __future__ import annotations

import dataclasses
import difflib
import functools
import logging
import os
import re
from pathlib import Path
from typing import Any, TypeGuard

import yaml

# The direction vocabulary — the ONE home (#11083 reads it to accept a relation
# row's declared per-edge `direction`). `live.py` is the LEAF module (no imports
# of its own), so this costs the extraction path nothing.
#
# ⛔ `canonical_direction` is imported too, and `effective_direction` MUST resolve
# a declared token through it rather than testing membership itself: the write
# path accepts SIX tokens (`ACCEPTED_DIRECTION_VALUES` = the four model values +
# the two legacy aliases), so a reader that tested against `DIRECTION_VALUES`
# alone warned-and-ignored `unidirectional` while `create_operator` honoured it
# as `->` — the census and the writer disagreeing about one row, which is the
# divergence `live.py`'s one-normalizer invariant exists to prevent (#7852).
from .concept_cache import ALTITUDE_ORDER, VALID_ALTITUDES
from .live import ACCEPTED_DIRECTION_VALUES as _ACCEPTED_DIRECTION_VALUES
from .live import canonical_direction, is_default_direction
from .source_credibility import SOURCE_KIND_DEFAULTS, TIER_PRIORS
from .status_folds import (
    CORE_KIND_STATE_DECLS,
    StatusFoldIndex,
    bare_lifecycle_kind_collisions,
    build_status_fold_index,
    validate_core_state_decls,
    validate_status_decl,
)

log = logging.getLogger(__name__)

# Warn-once sentinel (epic #1891 WF-2, #1930): fallback/isolation warnings on
# the resolution hot path must fire once per key, not per call — keyed by
# (category, value...). Cleared per test via tests/conftest.py so caplog
# assertions are deterministic.
#: The SAFE YAML loader the shipped pack catalog is parsed with.
#:
#: ``yaml.safe_load`` always uses the pure-Python ``SafeLoader``; libyaml's
#: ``CSafeLoader`` is the SAME restricted constructor set (no arbitrary object
#: construction) built on the C parser — ~10x faster on the same text
#: (measured: the 8 shipped manifests 0.133 s vs 0.014 s). The cold catalog
#: compile parses those manifests ~40 times per process, and that parse was
#: the single largest term of a fresh process's FIRST point write (#10354:
#: 2.18 s of a 3.64 s cold write, inside the 10 s transport wait bound).
#: Fall back to ``yaml.SafeLoader`` where libyaml is absent, so behaviour never
#: depends on how the wheel was built.
_PACK_YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


def load_pack_yaml(text: str) -> Any:
    """Parse a pack-manifest body with the fastest SAFE YAML loader available."""
    return yaml.load(text, Loader=_PACK_YAML_LOADER)


_WARN_ONCE: set[tuple] = set()


def _warn_packs_once(key: tuple, msg: str, *args) -> None:
    """Log a warning at most once per ``key`` (module-level sentinel)."""
    if key in _WARN_ONCE:
        return
    _WARN_ONCE.add(key)
    log.warning(msg, *args)

# ── Canonical kind vocabularies (ONTOLOGY_v2.5 §1.1) ──────────────────────

CANONICAL_OBJECT_KINDS = frozenset({
    # Core work concepts
    "Project", "WorkItem", "Problem",  # Problem: deviation from desired state — problem-family parent
    # Universal
    "tag", "user", "skill", "tool",
    "workflow", "agreement", "standard", "other",
    # Commitment-state family (ONTOLOGY §5, state-centric 2026-08-12): the STATE
    # objects commitments produce (lifecycle + derived confidence). Lowercase,
    # like the rest of the §5 object vocabulary. #2727 aligned this set with
    # ONTOLOGY §5 and extractor_v2.CORE_OBJECT_KEYS — the three-way diff is now
    # empty (18 kinds each; 17 at #2727, then `rule` at #14936). `tag` was the
    # other silent omission; both were
    # missing while the §5 doc + extractor already carried them, which is why a
    # pack could not declare `subclassOf: target`.
    # `agent` left this set in #15707 (owner ruling 2026-12-09, 4C): it is an
    # ACTOR identity, so it is a §5 SUBJECT kind now. A harness/tool stays an
    # Object (`tool`) — the mechanism, not the asserting identity.
    # `document` was removed from all three by D10 (#5013, ONTOLOGY v3.15, #5022):
    # `objectKind: document` is retired — a document is a `:Source`, not a graph
    # node, so it is not a subclassable object kind. §5 dropped it first; this set
    # and extractor_v2.CORE_OBJECT_KEYS follow the doc (the doc is canonical).
    # NO §5 object kind is excluded from pack-subclassing: every member here is a
    # valid `subclassOf` parent (this set is the parent allowlist). Kinds the
    # ontology does NOT declare (e.g. `aggregate`/`cluster`) are deliberately
    # absent — the canonical set mirrors §5, it does not invent.
    # `indicator` (17th): promoted to core by #7860 step 1 (epic #11934) under the
    # owner ruling "promote `indicator` to a core Object kind" (2026-10-13, D1).
    # Before this, the kind existed ONLY as a `packs/dev` objectKind scoped to
    # DORA/DRIVE metrics, so a product-strategy goal could not reach a
    # measurement surface at all without installing the engineering pack — the
    # inversion #7860 exists to remove. `dev` keeps its scoping as a SUBCLASS
    # (`doraMetric: indicator`), because a pack that *declares* a core-owned name
    # is refused by the #2786 collision guard below and would take the whole pack
    # with it. Owner also ruled `metric` ≡ `indicator`, so no `metric` kind exists.
    "strategy", "plan", "goal", "target", "indicator",
    # #15642 (owner ruling 2026-12-09) — `outcome`: the REALISED end state, i.e.
    # what actually changed and why. Genus: a state. Differentia: it is the one
    # the work PRODUCED, so it is distinct from the three things it is confused
    # with — `goal` (the INTENDED end, which exists before the outcome does),
    # `indicator` (the MEASURE, a definition), and a reading of an indicator (one
    # measurement at a time — a number, not a change). You can move an indicator
    # without producing an outcome, which is why the business-architecture word
    # is kept rather than folded away.
    #
    # ⛔ It is an OBJECT kind, not a point or an event: an outcome is a state the
    # business HAS (with a lifecycle and derived confidence, §11), not a belief
    # argued about and not a moment. Some packs use `outcome:` as a LIFECYCLE
    # stage VALUE (`venture`'s `outcome: won`); that is a stage attribute and is
    # untouched by this row — no shipped pack declares `outcome` as a KIND, so
    # this reservation collides with nothing.
    "outcome",
    # #14936 (owner ruling 2026-12-12, Decision 1 Option 1): `rule` — an atomic,
    # durable operational directive or invariant governing how people, teams, or
    # systems act (distinct from `core:standard`, a formalized specification or
    # benchmark). It was reachable only as the `agent-ops` pack's `rule`, so a
    # business/operating-model source could not name it without installing the
    # agent pack. `agent-ops:rule` is retired into it (#2786 canonical name
    # uniqueness) and its stored rows stay readable via LEGACY_KIND_ALIASES below.
    "rule",
})

CANONICAL_EVENT_KINDS = frozenset({
    "meeting", "decision", "experiment", "deployment", "review",
    "friction", "extraction", "documentCreated", "roleCreated", "pointAdded",
    "sessionCaptured",  # #125 metadata-only session capture
    # #2767: a milestone is REACHED at a moment — a core event, not an Object.
    # Promoted from pm's `objectKinds` (and the base vocabulary's event list)
    # so the bare name has ONE canonical identity, and so the miner's
    # `event_kind="milestone"` write is declared.
    "milestone",
    # #2786 (AF-1): these four are ONTOLOGY §5 core event kinds, and the Layer-1
    # gate has always ACCEPTED them (`commit_schema.EVENT_KINDS`), but they were
    # missing here — the pack-facing half of the vocabulary — so a pack could not
    # reference them (`nearMisses`/`equivalentTo`/chain steps) and
    # `PackRegistry._all_known_kinds()` could not resolve them. Measured at
    # `4d9a0ddef`: `EVENT_KINDS - CANONICAL_EVENT_KINDS` = exactly this set.
    # §5 declares all four (`turn` = capture turn records, `occurrence` = generic
    # extracted occurrence, `AgentSession` = the canonical session-capture kind,
    # `humanApproval` = the #531 approval event), so there is no doc-side fix —
    # this set was the stale layer. Guard: tests/test_kind_vocabulary_consistency.py.
    #
    # ⚠ Not only a widening — these four names also become RESERVED, which is worth
    # knowing before adding the next one: (a) a pack that *declares* one of them in
    # its `ontology.eventKinds` is now refused ("already in canonical vocabulary —
    # no need to register", the pre-existing rule every canonical kind already
    # follows), and a manifest with an error is dropped by `load_all()`; (b) `tortoise
    # pack new` refuses them as namespaces (`_cmd_pack_new` lower-cases the canonical
    # set). No in-repo pack declares any of the four, so the blast radius is
    # third-party manifests — #2786 records the compatibility edge.
    "AgentSession", "humanApproval", "occurrence", "turn",
})

CANONICAL_POINT_KINDS = frozenset({
    "statement", "decision", "vision", "strategy", "plan", "goal",
    "target", "observation", "hypothesis",
})

CANONICAL_DOCUMENT_KINDS = frozenset({
    "research", "reflectPostmortem", "strategyDoc", "visionDoc",
    "planDoc", "decisionDoc", "meetingNotes", "experimentResults",
    "evidenceLog", "handoff", "transcript", "roadmap", "brief",
})

# DEPRECATED (#122): CANONICAL_ACTION_KINDS is no longer canonical.
# Action kinds are still valid in pack manifests but the centralized 17-value
# frozenset is unnecessary — packs declare their own actionKinds.
# Kept for backward compatibility; will be removed in a future version.
#
# ⚠️ "Packs declare their own" means pack-OWNED names (`myAction`), NOT these
# 17: the set is still part of the resolution universe — `CORE_KINDS` unions it
# and `_build_kind_expansions` roots it — so every name here is core-owned and a
# manifest declaring one (on this axis or any other) is refused by the #2786
# guard, which DROPS the pack. Retirement of the *constant* must keep the names
# in `KIND_OWNER_AXES` until nothing resolves them any more.
CANONICAL_ACTION_KINDS = frozenset({
    "research", "scope", "plan", "implement", "verify", "reflect",
    "decompose", "delegate", "loop", "brainstorm", "decide", "agree",
    "meet", "experiment", "deploy", "review", "other",
})

# The five manifest kind axes, in the order the validator walks them. ONE list:
# the declaration loop, the `all_pack_kinds` union and the two-category leg all
# read it, so an axis cannot silently lose a rule (a second hardcoded copy is
# what let `actionKinds` fall out of the guard during review).
KIND_FIELDS = ("objectKinds", "eventKinds", "pointKinds", "documentKinds",
               "actionKinds")

# Pack-DECLARATION entity vocabulary — NOT the graph-label vocabulary. This is the
# type a pack's edge (`from`/`to`) and a bare kind reference may name, and it is
# deliberately kept distinct from the labels a query leg serves:
#   * ``Document`` stays here ON PURPOSE (D10, ONTOLOGY v3.15 §4.4). A pack may
#     declare an edge from/to a document; the WRITE path routes that to a
#     ``:Source`` keyed ``url`` (``sdk._create_entity``), and the READ path maps
#     ``document`` → ``:Source`` (``security.ENTITY_TYPE_LABELS``). Removing the
#     spelling here would break pack declarations over a label that no longer
#     exists, so it is a declaration alias, not a live graph label.
#   * ``Action`` likewise names a declared kind, not a node label.
VALID_ENTITY_TYPES = frozenset({
    "Subject", "Object", "Action", "Point", "Event", "Document", "Source",
})

VALID_CARDINALITIES = frozenset({
    "one_to_one", "one_to_many", "many_to_one", "many_to_many",
})

VALID_PARAM_TYPES = frozenset({
    "string", "integer", "number", "boolean", "array", "object",
})

CANONICAL_KINDS = {
    "objectKinds": CANONICAL_OBJECT_KINDS,
    "eventKinds": CANONICAL_EVENT_KINDS,
    "pointKinds": CANONICAL_POINT_KINDS,
    "documentKinds": CANONICAL_DOCUMENT_KINDS,
    # "actionKinds": CANONICAL_ACTION_KINDS,  # DEPRECATED (#122)
}

# ── Manifest v3 vocabulary (research-r6 §3, epic #909) ────────────────────

# Core entity types (ONTOLOGY §1) — the five conceptual nodes plus Object/
# Action. Valid subclassOf parents AND expansion roots (R6 §6.2a: named
# Document/Source/Subject/Point/Event; Object/Action included so every parent
# the validator accepts also expands).
# Alias of VALID_ENTITY_TYPES (review P2, PR #978) — one source of truth.
CORE_ENTITY_TYPES = VALID_ENTITY_TYPES

#: Additional core:objectTypes SKOS concepts seeded alongside the §5 object
#: vocabulary (docs/ONTOLOGY.md "Additional core:objectTypes SKOS concepts").
#: `core:budget` is preserved in Core by the Track C #3/#4 decision; `core:risk`
#: is promoted from the dev pack (#16871) with `dev:risk` as a read alias. They
#: are core-owned kinds for pack-reference resolution and read expansion even
#: though the §5 fenced object block does not list them. `docs/ONTOLOGY.md` is
#: owner-gated and still names only `core:budget` there / describes `dev:risk` as
#: live; the doc update is tracked in #16881.
CORE_ADDITIONAL_OBJECT_KINDS = frozenset({"budget", "risk"})

# Everything a bare kind reference may resolve to without a namespace.
CORE_KINDS = (
    CANONICAL_OBJECT_KINDS | CORE_ADDITIONAL_OBJECT_KINDS
    | CANONICAL_EVENT_KINDS | CANONICAL_POINT_KINDS
    | CANONICAL_DOCUMENT_KINDS | CANONICAL_ACTION_KINDS | CORE_ENTITY_TYPES
)

# ── ONTOLOGY §6 — the CORE subclass table (core parentage) ─────────────────
# Which core kinds are subclasses of a core entity type. `get_subclasses` used
# to read ONLY the pack-declared `kind_subclasses`, so this declared parentage
# never reached the expansion table at all (#11000, Leg B). Measured at
# `86aaef8f0271`: `expand_kind("Object") == ["Object"]` and
# `expand_kind("Subject") == ["Subject"]` while §6 declares 16 Object
# subclasses and 5 Subject subclasses, and `get_subclasses("Subject") == []`.
#
# ⛔ These rows are NOT a second vocabulary — each is the canonical set that
# already exists, so a kind is added in ONE place and both readers follow:
#   * ``Object``  ← ``CANONICAL_OBJECT_KINDS``, the §5 object block (pinned
#     three ways against the doc and the extractor by
#     ``tests/test_pack_kinds.py::TestCanonicalObjectKindAlignment``);
#   * ``Subject`` ← ``kind_layers.subject_kind_names()`` — the #9964 ONE
#     authority for the subject vocabulary. It is spelled here rather than
#     imported because that authority pulls ``extractor_v2`` onto the pack-load
#     path, and it is pinned back to it by
#     ``tests/test_pack_registry_gaps.py::TestCoreHierarchy``.
#     ⚠️ THREE-WAY, not a simple doc copy — the doc is not internally
#     consistent here: §5's Subject block (`docs/ONTOLOGY.md` §5) and §6's
#     PROSE both list `other`; only §6's TABLE row omits it. The row follows
#     §6's table + the #9964 authority, which agree, and the missing pin is
#     now exact: §5-subject minus this row == `{"other"}`, asserted by
#     ``test_the_subject_row_matches_s5_except_the_nil_bucket``.
#     `other` is the NIL bucket, so `expand_kind("Subject")` deliberately does
#     NOT match `subjectKind='other'` — the fold's ON-CREATE default.
#   * ``Point``/``Event`` ← ``CANONICAL_POINT_KINDS``/``CANONICAL_EVENT_KINDS``
#     (§5's point and event vocabularies). ⚠️ §6's table has NO row for either,
#     so these two rows are an EXTENSION of §6 that this module makes, not a
#     transcription of it — recorded on #11000 and in the epic plan
#     (`docs/epics/2026-11-05-5087-extractor-v4/05-plan.md` §6), and proposed to
#     the doc's owner rather than edited in (`docs/ONTOLOGY.md` is
#     owner-gated). The relation is the same one §6 declares for Object; the
#     pin asserts §5 equality, NOT a §6 row, so the omission is visible rather
#     than inferred.
# ``Document`` is deliberately ABSENT: §6 states a document is **not** an
# Object subclass (it is a `:Source`, §4.4), so `expand_kind("Document")` keeps
# only its PACK subclasses. ``Source``/``Action`` have no declared core
# hierarchy either — `sourceKind` is its own axis, and `CANONICAL_ACTION_KINDS`
# is retired (#122).
#
# ORDER is sorted, not the doc's table order: the object/point/event sets are
# ``frozenset``s, and an unsorted ``tuple(frozenset)`` iterates in an order that
# varies with PYTHONHASHSEED — which would make `expand_kind`'s list order
# unstable across processes.
CORE_SUBCLASSES: dict[str, tuple[str, ...]] = {
    "Object": tuple(sorted(CANONICAL_OBJECT_KINDS)),
    "Subject": (
        # §6's table row == kind_layers.subject_kind_names() (#9964). `other`
        # is excluded by BOTH (it is the NIL bucket); §5's block and the
        # "Core subclass model (§6)" paragraph — which lives in §1, not §6 —
        # both list it, while §6's TABLE row omits it. That is the divergence,
        # and it is pinned exactly rather than described — see
        # test_the_subject_row_matches_s5_except_the_nil_bucket.
        # `agent` joined this row in #15707 (owner ruling 2026-12-09, 4C): it is
        # an ACTOR identity (PROV-O `prov:SoftwareAgent`), so it is a Subject
        # kind, not an Object kind. It is stripped of the `core:` prefix here
        # like the other rows — the namespaced spelling lives in
        # `extractor_v2.SUBJECTS`.
        "agent", "legalPerson", "naturalPerson", "organization", "role", "team",
    ),
    "Point": tuple(sorted(CANONICAL_POINT_KINDS)),
    "Event": tuple(sorted(CANONICAL_EVENT_KINDS)),
}

#: The core Subject kinds (`§6`'s Subject row, the same tuple the subclass model
#: above carries). An entity written through a commit payload may be one of
#: these — a session about "the team" writes an Object whose ``objectKind`` is
#: ``core:team`` and the #5202 entity-kind gate must admit it — so the
#: vocabulary in `commit_schema` reads this row rather than restating it.
CORE_SUBJECT_KINDS: frozenset[str] = frozenset(CORE_SUBCLASSES["Subject"])

#: Every core kind (plus the §5 Subject kinds ``CORE_KINDS`` omits), so the bare
#: and `core:`-prefixed spellings of a kind form ONE kind and a read in either
#: reaches rows stored under the other (#11000).
#:
#: ⚠️ Membership is deliberately the whole core vocabulary, NOT "the kinds this
#: tree happens to spell with a `core:` prefix": a majority of the members have
#: no `core:` spelling anywhere in the tree today. The prefix is LIVE for a subset
#: — the classifier's candidate index (`extractor_v2.CORE_OBJECT_KEYS` /
#: ``SUBJECTS`` / ``EVENTS``) and the open write doors
#: (`create_object(objectKind="core:organization")`) — and inert for the rest,
#: where the alias names a spelling that matches no stored row (which is harmless
#: and hash-seed stable). Sizing the set to the live subset was considered and
#: rejected: it would make the alias's coverage depend on a grep of today's call
#: sites, so a later door that starts emitting `core:` would silently lose its
#: rows — the exact defect (#11000) this constant exists to prevent.
#:
#: The Subject vocabulary is only in here through ``CORE_SUBCLASSES`` —
#: `organization`/`team`/`role`/`legalPerson`/`naturalPerson`/`agent` are §5
#: Subject kinds (`agent` joined them in #15707, owner ruling 2026-12-09, 4C)
#: and are NOT in ``CORE_KINDS`` (which is the pack-facing reference universe plus
#: the entity types). They are exactly the kinds `extractor_v2.SUBJECTS` spells
#: `core:organization`, so leaving them out made `expand_kind("Subject")` unable
#: to reach a `core:team` row — the spelling `create_subject` actually stores.
CORE_ALIASED_KINDS: frozenset[str] = frozenset(CORE_KINDS).union(
    *(frozenset(children) for children in CORE_SUBCLASSES.values())
)


def _reserved_test_relation(name: object) -> bool:
    from tortoise.relation_guards import _fold

    return _fold(name) in {"tests", "testedby"}


#: Core-to-core declared relations (#16667 Bridge 1 & Bridge 5).
#: Always active in ``PackRegistry.list_relations()`` regardless of which
#: expansion packs are installed, removing the residual dependency on
#: ``packs/dev/manifest.yaml`` for core goal/indicator/target/work-item links.
CORE_RELATIONS: tuple[dict[str, Any], ...] = (
    # Bridge 1 — Goals cascade & Strategy / Plan / Outcome / Budget / Rules
    {
        "predicate": "hasPart",
        "mechanism": "coherence",
        "semantics": "hasPart",
        "fromKind": "core:goal",
        "toKind": "core:goal",
        "cardinality": "one_to_many",
        "extractable": True,
    },
    {
        "predicate": "addresses",
        "mechanism": "IMPL",
        "semantics": "addresses",
        "fromKind": "core:goal",
        "toKind": "core:goal",
        "cardinality": "many_to_many",
        "extractable": True,
    },
    {
        "predicate": "addresses",
        "mechanism": "IMPL",
        "semantics": "addresses",
        "fromKind": "core:strategy",
        "toKind": "core:goal",
        "cardinality": "many_to_many",
        "extractable": True,
    },
    {
        "predicate": "addresses",
        "mechanism": "IMPL",
        "semantics": "addresses",
        "fromKind": "core:plan",
        "toKind": "core:goal",
        "cardinality": "many_to_many",
        "extractable": True,
    },
    {
        "predicate": "addresses",
        "mechanism": "IMPL",
        "semantics": "addresses",
        "fromKind": "core:plan",
        "toKind": "core:strategy",
        "cardinality": "many_to_many",
        "extractable": True,
    },
    {
        "predicate": "produces",
        "mechanism": "IMPL",
        "semantics": "produces",
        "direction": "->",
        "fromKind": "core:goal",
        "toKind": "core:outcome",
        "cardinality": "one_to_many",
        "extractable": True,
    },
    {
        "predicate": "addresses",
        "mechanism": "IMPL",
        "semantics": "addresses",
        "fromKind": "core:outcome",
        "toKind": "core:goal",
        "cardinality": "many_to_many",
        "extractable": True,
    },
    {
        "predicate": "ownedBy",
        "semantics": "ownedBy",
        "fromKind": "core:goal",
        "toKind": "Subject",
        "cardinality": "many_to_one",
        "extractable": True,
    },
    {
        "predicate": "measuredBy",
        "mechanism": "IMPL",
        "semantics": "addresses",
        "fromKind": "core:goal",
        "toKind": "core:indicator",
        "cardinality": "many_to_many",
        "extractable": True,
        "nearMisses": ["related", "targets"],
    },
    {
        "predicate": "hasTarget",
        "mechanism": "IMPL",
        "semantics": "addresses",
        "fromKind": "core:goal",
        "toKind": "core:target",
        "cardinality": "one_to_many",
        "extractable": True,
        "nearMisses": ["related", "targets"],
    },
    {
        "predicate": "hasTarget",
        "mechanism": "IMPL",
        "semantics": "addresses",
        "fromKind": "core:indicator",
        "toKind": "core:target",
        "cardinality": "one_to_many",
        "extractable": True,
        "nearMisses": ["related", "targets"],
    },
    {
        "predicate": "dependsOn",
        "mechanism": "coherence",
        "semantics": "dependsOn",
        "fromKind": "core:goal",
        "toKind": "core:budget",
        "cardinality": "many_to_one",
        "extractable": True,
    },
    {
        "predicate": "dependsOn",
        "mechanism": "coherence",
        "semantics": "dependsOn",
        "fromKind": "core:Project",
        "toKind": "core:budget",
        "cardinality": "many_to_one",
        "extractable": True,
    },
    {
        "predicate": "addresses",
        "mechanism": "IMPL",
        "semantics": "addresses",
        "fromKind": "core:Project",
        "toKind": "core:goal",
        "cardinality": "many_to_many",
        "extractable": True,
    },
    {
        "predicate": "addresses",
        "mechanism": "IMPL",
        "semantics": "addresses",
        "fromKind": "core:rule",
        "toKind": "Object",
        "cardinality": "many_to_many",
        "extractable": True,
    },
    {
        "predicate": "addresses",
        "mechanism": "IMPL",
        "semantics": "addresses",
        "fromKind": "core:standard",
        "toKind": "Object",
        "cardinality": "many_to_many",
        "extractable": True,
    },
    # Bridge 5 — Core WorkItem / Project nesting
    {
        "predicate": "hasPart",
        "mechanism": "coherence",
        "semantics": "hasPart",
        "fromKind": "core:Project",
        "toKind": "core:WorkItem",
        "cardinality": "one_to_many",
        "extractable": True,
    },
    {
        "predicate": "hasPart",
        "mechanism": "coherence",
        "semantics": "hasPart",
        "fromKind": "core:WorkItem",
        "toKind": "core:WorkItem",
        "cardinality": "one_to_many",
        "extractable": True,
    },
    # #17439 — WorkItem prerequisite DAG (`dependsOn`, coherence <-)
    {
        "predicate": "dependsOn",
        "mechanism": "coherence",
        "semantics": "dependsOn",
        "fromKind": "core:WorkItem",
        "toKind": "core:WorkItem",
        "cardinality": "many_to_many",
        "extractable": True,
    },
    # Core risk-to-goal relationship (moved from product-strategy pack)
    {
        "predicate": "related",
        "semantics": "related",
        "fromKind": "core:risk",
        "toKind": "core:goal",
        "cardinality": "many_to_many",
        "extractable": True,
    },
    # Core goal-cascade relationships (needed for #11656 endpoint-kind binding)
    {
        "predicate": "addresses",
        "mechanism": "IMPL",
        "semantics": "addresses",
        "fromKind": "core:WorkItem",
        "toKind": "core:goal",
        "cardinality": "many_to_many",
        "extractable": True,
    },
    {
        "predicate": "dependsOn",
        "mechanism": "coherence",
        "semantics": "dependsOn",
        "fromKind": "core:goal",
        "toKind": "core:goal",
        "cardinality": "many_to_many",
        "extractable": True,
    },
    # #17200 — `tests`: one directed neutral structural fact from intended work
    # (WorkItem/plan Object) or an actual experiment attempt (experiment Event)
    # to a non-operator statement Point. No mechanism/semantics: it never
    # propagates belief or trust and has no operator or inverse spelling.
    {
        "predicate": "tests",
        "direction": "->",
        "fromKind": "core:WorkItem",
        "toKind": "core:statement",
        "cardinality": "many_to_many",
        "extractable": False,
    },
    {
        "predicate": "tests",
        "direction": "->",
        "fromKind": "core:plan",
        "toKind": "core:statement",
        "cardinality": "many_to_many",
        "extractable": False,
    },
    {
        "predicate": "tests",
        "direction": "->",
        "fromKind": "core:experiment",
        "toKind": "core:statement",
        "cardinality": "many_to_many",
        "extractable": False,
    },
)


def validate_core_kind_state_decls():
    """#11927 — validate the CORE-OWNED state declaration table.

    Returns ``(errors, warnings)``; an empty ``errors`` is the whole contract.

    WHY THIS FUNCTION EXISTS AND LIVES HERE. A pack may not declare a core kind
    (the ``objectKinds`` guard above: *"already in canonical vocabulary — no need
    to register (core owns it …)"*), and ``validate_status_decl`` correctly
    refuses a pack's ``statuses``/``folds``/``pipeline`` on a kind that is not in
    that pack's ``objectKinds`` — because the fold would dispatch on
    ``acme:goal``, a kind that does not exist. So a core kind could not declare a
    change→state effect AT ALL by construction, which is the gap #11927 closes.
    ``status_folds.CORE_KIND_STATE_DECLS`` is the core-owned home for that
    declaration; this module holds the two vocabularies it must be checked
    against (``CANONICAL_OBJECT_KINDS`` for ownership, ``CANONICAL_EVENT_KINDS``
    for a fold's event), and ``status_folds`` cannot import them — it may not
    import this module (this module imports IT). This function is the joint.

    ⛔ THE GATE IS A TEST, and that is stated rather than implied: the table is
    only ever changed by a code edit in ``status_folds``, so the load-time
    manifest gate has no equivalent here. ``tests/test_core_state_decls_11927.py``
    asserts this returns no errors, and that test is what a bad declaration has
    to get past — a real gate, because it runs in CI.

    ⛔ AND THE HOT PATH RE-CHECKS ONE LEG, not "all of them": the premise this
    paragraph used to state (``build_status_fold_index`` "compiles the table
    without re-validating — it cannot, for the same import reason") stopped being
    true when #11927 added the core ``pipeline`` leg. ``status_folds`` imports
    ``pipeline.validate_pipeline_decl`` directly (``pipeline`` is not this
    module), so the builder re-validates THAT leg and refuses the malformed
    AXIS: an entry whose pipeline is malformed is skipped when it declares no
    ``statuses`` axis (the pack route's own rule, "a pack with a manifest error
    is dropped"), and otherwise compiled with the ``pipeline`` key DROPPED —
    the statuses axis is valid and independent, the kind keeps owning its state
    rather than silently falling back to the built-in connector fold, and a
    stage fold on it refuses later via ``apply_stage_fold``'s ``no-pipeline``.
    Every OTHER axis this function checks (kind ownership, fold events, fold
    statuses) still needs the vocabularies above and has no hot-path equivalent,
    so for those the test remains the only gate.
    """
    return validate_core_state_decls(
        CORE_KIND_STATE_DECLS,
        declared_object_kinds=CANONICAL_OBJECT_KINDS,
        declared_event_kinds=CANONICAL_EVENT_KINDS,
    )

# Kinds that persist in STORED graphs but are no longer DECLARED by any pack, so
# they cannot ride `equivalentTo` (whose targets must resolve to a declared
# kind). Read paths still expand through them, so a query keeps finding
# pre-migration data — `migrate_kinds` is an opt-in normaliser, never a
# precondition for a read (#6146).
# #7848 moved two kind declarations:
#   * `requirement` — dev pointKind → product-strategy objectKind, so the old
#     `dev:requirement` spelling lives on stored Points;
#   * `deployment`  — dev objectKind → core EVENT kind, so `dev:deployment`
#     lives on stored Objects (and the relation names `core:deployment`).
# A legacy spelling is a READ-ONLY alias: it is deliberately NOT in
# `known_kinds`, so writing it still warns.
LEGACY_KIND_ALIASES: dict[str, tuple[str, ...]] = {
    "requirement": ("dev:requirement",),
    "product-strategy:requirement": ("dev:requirement",),
    "deployment": ("dev:deployment",),
    # #15643 (owner ruling, #14936): `product-strategy:architecture` was replaced
    # by `component` + `interface` — it supplied no identity criterion and took
    # 31 % of assignments on a real document, supplying 11 of the 14 misses with
    # a stated gold label. Rows already stored with the old label are NOT
    # rewritten (this table is the READ path; `migrate_kinds` is an opt-in
    # normaliser, never a read precondition — #6146). The successor is
    # `component`: the ruling names it the chain's natural successor, and a
    # stored row describes a part of the built solution, which is what
    # `component` means.
    #
    # ⛔ BOTH stored spellings are listed under BOTH current keys, and that is
    # load-bearing rather than tidy: a stored row carries either form, and the
    # bare-name ↔ namespaced-name inheritance (`bare_inherits`) is built from
    # the DECLARED kinds BEFORE this table is applied — so an alias spelling this
    # table does not name in its own right never joins the equivalence class, and
    # `expand_kind("architecture")` answers NARROWER than
    # `expand_kind("product-strategy:architecture")` for one kind read two ways
    # (measured: registering only the namespaced form reds
    # `test_pack_registry_gaps.py::TestCoreHierarchy::
    # test_the_two_spellings_of_one_kind_answer_a_read_the_same`).
    "component": ("product-strategy:architecture", "architecture"),
    "product-strategy:component": ("product-strategy:architecture",
                                   "architecture"),
    # #14936 (owner ruling 2026-12-12, Decision 1 Option 1): `rule` is promoted
    # to a core Object kind and the `agent-ops` pack's `rule` objectKind is
    # retired into it (#2786 — a bare name has one canonical identity, and a pack
    # that declares a core-owned name is dropped with the whole pack). Rows
    # already stored as `agent-ops:rule` are NOT rewritten; BOTH current
    # spellings are listed under both keys, for the same load-bearing reason as
    # `component` above: a stored row carries either form, and the
    # bare-name ↔ namespaced-name equivalence is built from the DECLARED kinds
    # BEFORE this table is applied, so an alias spelling this table does not name
    # in its own right never joins the class, and one kind read two ways answers
    # NARROWER through one spelling.
    "rule": ("agent-ops:rule",),
    "core:rule": ("agent-ops:rule",),
    # #16871 (Track C) — `risk` is promoted to a core:objectTypes concept directly
    # under core:Object, and `dev:risk` is retired into it as a read alias. Both
    # current spellings carry the retired spelling, for the same load-bearing
    # reason as `rule` above: a stored `dev:risk` row must stay readable from
    # either core spelling, and the two core spellings must answer equally wide.
    "risk": ("dev:risk",),
    "core:risk": ("dev:risk",),
}

# kindDefs value keys (R6 §3.1/§3.5)
# `statuses`/`folds` are the #2729 lifecycle declaration: a pack declares a
# kind's status vocabulary and the event kinds that drive it (see
# `tortoise/status_folds.py` — the ONE home of the fold contract).
VALID_KINDDEF_KEYS = frozenset({
    "description", "synonyms", "examples", "nearMisses",
    "extractable", "storeAs", "enforcement",
    "statuses", "folds",
    # #2792: a stage-driven kind may declare its default stage lifecycle. The
    # canonical slot vocabulary and the shape rules live in
    # ``tortoise/pipeline.py`` (one home); this key only opts the kind in.
    "pipeline",
    # #2818: the per-kind VALUE FIELDS a kind carries — the declaration seam
    # #2782's value model needs (`fundingTranche` carries
    # `committedAmountMinor` as a `money` value). The vocabulary and the shape
    # rules live in ``tortoise/pack_values.py`` (one home); this key only opts
    # the kind in. It stays a CLOSED declaration — an unknown key inside an
    # entry, an unknown `valueKind`, or a namespaced name is a hard error.
    "values",
    # #16414: source credibility tier default (T0–T4, validated against
    # ``source_credibility.TIER_PRIORS``) declared on Source kind concepts.
    "credibilityTier",
    # #10061 / #16667: SKOS Concept.behavior.altitude (`spine` | `execution` | `ops`),
    # inherited along BROADER with fail-closed BehaviorConflictError on conflict.
    "altitude",
})

# storeAs values — what stream bucket a kind belongs to (R6 §3.1)
VALID_STORE_AS = frozenset({"claim", "decision", "entity", "tag", "event"})

# Enforcement ladder (R6 §5.3): warn | retry | block
VALID_ENFORCEMENT_LEVELS = frozenset({"warn", "retry", "block"})

# pointKinds whose inferred storeAs is `decision` (R6 §3.1)
DECISION_POINT_KINDS = frozenset({
    "decision", "vision", "strategy", "plan", "goal", "target", "humanApproval",
})

# sourceKind vocabulary (ONTOLOGY §4.6) — the §5 core types + connector kinds.
# NOT the full pack-validation set: extraction.sourceTypes validates against
# registered_source_types() (this ∪ the registered source-kind registry ∪ the
# escape hatch). #2726 superseded the R6 §6.1#3 "v1 restrict to conversation/
# document" resolution — a kind registered via register_source_kind_default is a
# first-class sourceKind and validates for packs too (the checks had drifted).
KNOWN_SOURCE_TYPES = frozenset({
    "conversation", "document",
    "github_issue", "slack_message", "linear_card",
})

# Escape hatch for future connectors (R6 §3.5): packs may reference these
# without a registry release. Anything outside registered_source_types() ∪
# SOURCE_TYPE_ESCAPE_HATCH is a validation error (typo protection).
# #2726 open decision (c) — "escape-hatch entries to remove": reviewed, none.
# #18082 shipped the Notion connector and registered `notion_page` (plus
# `notion_database_entry`) in SOURCE_KIND_DEFAULTS, so it left this hatch; the
# remaining three are still genuine future-connector placeholders.
SOURCE_TYPE_ESCAPE_HATCH = frozenset({
    "email", "webpage", "discord_message",
})

# Source kinds a pack may declare in extraction.sourceTypes. Computed LIVE from
# the canonical registry (never snapshotted at import) so a kind registered
# after import — e.g. a connector calling register_source_kind_default() at load
# time — is valid immediately, with no import-order dependence. The union is:
#   KNOWN_SOURCE_TYPES        — §5 core types + connector kinds
#   SOURCE_KIND_DEFAULTS      — every registered source kind (document,
#                               github_pr/linear_cycle #388, agentSession,
#                               meeting_summary, and
#                               meeting_transcript/meeting_minutes #2726)
# SOURCE_TYPE_ESCAPE_HATCH is unioned at the call site, not here.
# commit_schema.compile_vocab() uses THIS function for its core source-kind leg
# (#2742), so the pack check and the Layer-1 gate read one live definition. There
# is deliberately no `CORE_SOURCE_KINDS` snapshot: an import-time frozenset over
# the mutable registry was accepted by this check immediately but stayed rejected
# by the Layer-1 gate until a process restart — the two validators diverged for
# every runtime `register_source_kind_default` call.
# Before #2726 the check used KNOWN_SOURCE_TYPES alone, so a registered kind was
# valid in create_source/commit_schema but rejected in pack manifests — the
# drift class this closes. Tier-form registry keys (T0-T4) are accepted too: a
# source's sourceKind may legitimately BE a tier form (dual-write #398), so
# `sourceTypes: [T2]` is a meaningful activation predicate, not a typo.


def registered_source_types() -> frozenset[str]:
    """Every source kind currently valid in a pack's ``extraction.sourceTypes``.

    Live view (the registry is mutable via ``register_source_kind_default``),
    so callers must not cache the result across a registration. Does NOT include
    the escape hatch — the validation site unions that separately.
    """
    return KNOWN_SOURCE_TYPES | frozenset(SOURCE_KIND_DEFAULTS)


# The OWNER map — every KIND name core already owns, with the axis that owns it.
# This is NOT ``CANONICAL_KINDS`` alone: that dict deliberately has no
# ``actionKinds`` entry (#122 retired the axis's *canonical* status) while
# ``CORE_KINDS`` and ``_build_kind_expansions`` still treat the action names as
# core — bare-reference resolution and expansion roots. The owner map must cover
# every kind name the resolution universe owns: otherwise
# ``objectKinds: [implement]`` validates clean while ``expand_kind("implement")``
# merges core's action kind with the pack's object kind, which is the #2786
# divergence class one axis over (and a fail-open guard).
#
# ``CORE_ENTITY_TYPES`` (Object/Point/Event/Document/…) is deliberately ABSENT:
# an entity type is PascalCase, so the camelCase shape rule refuses a manifest
# declaring it before the owner check ever runs (and `pack new event` is NOT
# reserved — a namespace is a lowercase word, a different question).
KIND_OWNER_AXES: dict[str, frozenset[str]] = {
    **CANONICAL_KINDS,
    "objectKinds": CANONICAL_OBJECT_KINDS | CORE_ADDITIONAL_OBJECT_KINDS,
    "actionKinds": CANONICAL_ACTION_KINDS,
}


def canonical_kind_axes(kind: str) -> tuple[str, ...]:
    """Every category that ALREADY owns ``kind`` — empty when the name is free.

    ONE definition of "does core own this name", read by the pack-manifest
    collision check and by the CLI's namespace reservation
    (:func:`canonical_kind_words`). A name can be owned twice (`decision` is both
    a ``pointKinds`` and an ``eventKinds`` kind in ONTOLOGY §5), so this returns
    ALL owners rather than the first: naming one axis would send a pack author
    to declare a kind that core already owns elsewhere.

    The source axis is read LIVE through :func:`registered_source_types` (a
    connector may call ``register_source_kind_default`` at load time) and is
    reported as ``sourceKinds``. No caching on purpose — #2742 is the defect an
    import-time snapshot of that mutable registry caused. The canonical axes
    themselves are immutable frozensets, so reading them directly is not a
    snapshot of anything mutable.
    """
    axes = tuple(axis for axis, kinds in KIND_OWNER_AXES.items() if kind in kinds)
    if kind in registered_source_types():
        axes += ("sourceKinds",)
    return axes


def canonical_kind_words() -> frozenset[str]:
    """The casefolded view of :func:`canonical_kind_axes`' universe.

    For callers that compare a BARE WORD rather than a kind declaration — the
    CLI's namespace reservation, which must not collide with any word core owns
    on any axis. Derived from the same map so the two cannot drift (#2786); the
    live source registry is folded in here because a namespace must not shadow a
    connector's source kind either.
    """
    return frozenset([k.lower() for kinds in KIND_OWNER_AXES.values() for k in kinds]
                     + [k.lower() for k in registered_source_types()])


# Core mechanism predicates — valid chain-edge / enforcement targets without a
# pack relation. THE CLOSED MECHANISM SET (#12067, ONTOLOGY §8): `IMPL` =
# support, `NAND` = attack, `coherence` = coherence. Three, and no more —
# `create_operator` refuses a pair carrying two of them.
# `MITIGATES` is not a predicate: the F1 ruling
# (#2552, ontology v3.17, implemented by #4937 / PR #5225) retired it from the
# OPERATOR MENU, and a mitigation is a Point attached to the operator bridge it
# damps — `(op:Point {is_operator:true})-[:mitigated_by]->(m)`, ontology §3.9.
# `MITIGATES` does survive as a PAYLOAD op_type some writers still emit (see
# `commit_schema`), routed to `sdk.mitigate_operator`; that spelling is not this
# set, and the distinction matters. Admitting it HERE let a pack declare
# `chains[].edges: [MITIGATES]` and validate clean WITHOUT declaring a relation —
# advertising a chain edge the engine cannot build.
# (#4626 / #2766 / #5322)
CORE_PREDICATES = frozenset({"IMPL", "NAND", "coherence"})

#: The mechanisms a PACK DECLARATION can carry (#12067, #16956 / D3.3b-A):
#: `IMPL` and `NAND` travel on bare direct edges or operators, and `coherence`
#: travels via operator-minting carriage (`relation_write.RELATION_OPERATOR` and
#: `sdk.link_entities` / `create_operator(op_type="coherence")`) so every
#: dependency link stays mitigable. Matches `CORE_PREDICATES`.
CARRIABLE_PACK_MECHANISMS = frozenset({"IMPL", "NAND", "coherence"})

# ── Layer 2 — the semantics vocabulary (ONTOLOGY §8, #7852) ──────────────
# A relation has three layers: `mechanism` (how it acts — IMPL/NAND/coherence) +
# `direction` (which way it runs), `semantics` (what it MEANS), and the
# `predicate` (the specific verb). The semantics vocabulary is **CLOSED** —
# core is canonical and a pack aligns to it, so a value outside this set is a
# typo, never a new meaning, and validation names the valid alternatives
# (warn-not-block, per W2 — see `_validate`).
#
# A value is chosen by the CO-VARIANCE TEST: does the relationship make the
# two ends' confidence move together? `SEMANTICS_DIRECTIONS` records the one
# the value carries; the two sets are pinned equal, so a value cannot be added
# without stating the direction it records.
SEMANTICS_VALUES = frozenset({
    # epistemic — confidence moves along the edge
    "addresses", "supports", "refutes", "causes",
    "mutuallySupportive", "mutuallyExclusive",
    # structural / neutral
    "hasPart", "dependsOn", "transacts", "related",
    # core structural rows (ONTOLOGY §3.6) a pack may name as a meaning
    "ownedBy", "managedBy",
    # #14936 (Owner Decision 1, 2026-12-16, comment 7787853059): promote the
    # two genuine non-overlapping gaps (`authoredBy`, `participatesIn`) into
    # Layer-2 semantics. Both are structural (`—` in §8, absent from
    # `SEMANTICS_MECHANISMS`, mirroring `ownedBy`/`managedBy`): authorship and
    # event participation describe who created or attended something, not how
    # belief moves. Organisational membership (`memberOf`/`hasMember`) is NOT
    # added here — it folds onto `hasPart` with defined direction
    # (`group -[:hasPart]-> member`).
    "authoredBy", "participatesIn",
    # ── #15642 — THE PROVISIONING / USE HALF (owner ruling 2026-12-09) ──────
    # The closed set could say what was decided and why, and NOTHING about who
    # does what for whom: "I do this for you" and "I read your data" both
    # collapsed into `dependsOn`, which says neither. Three values, each with a
    # semantics the shipped set genuinely lacked — no existing value was widened
    # or merged to make room for them.
    #
    #   `realises`  concrete thing → the capability/requirement it embodies.
    #               The capability OUTLIVES the thing that implements it, which is
    #               what distinguishes it from `produces` (which makes the target
    #               an output, not a standing capability) and from `addresses`
    #               (too weak — it says "aimed at", not "embodies").
    #   `serves`    ACTIVE → ACTIVE. One doer PROVIDES something to another.
    #               Direction is PINNED: the edge records **provider → consumer**
    #               (see `SEMANTICS_DIRECTIONS` and `RELATION_DIRECTION_RULES`).
    #   `access`    ACTIVE → PASSIVE, and it REQUIRES a qualifier
    #               (`RELATION_QUALIFIER_VALUES`). The qualifier IS the point: a
    #               read and a write are different facts about one pair, and that
    #               is exactly the information `dependsOn` silently loses.
    #
    # ⛔ `realises` and `access` are STRUCTURAL (epistemically neutral) — they
    # say what a connection IS, not which way belief moves — so neither appears
    # in `SEMANTICS_MECHANISMS` (mirroring `related`/`transacts`/`ownedBy`/
    # `managedBy`/`authoredBy`/`participatesIn`). Per Canonical Ontology v3.50
    # §8 (`D3.3b-A`, #16956), `serves` carries one-way `coherence` (`->`)
    # matching `dependsOn` (`coherence <-`) under the one-fact, one-edge rule.
    "realises", "serves", "access",
    # #11083 — `produces` returns as a MEANING (not a label): production is not
    # causation. Owner ruling 2026-11-05 on epic #5087, relayed to this issue in
    # comment 6667121779, and recorded as an `OVERRIDES:` on #7848
    # (comment 6668793463). W3C PROV defines generation as production and states
    # explicitly that it does NOT assert a general causal relation, so folding
    # `produces` onto `causes` changed the meaning — and `causes` is `->` while
    # the shipped declaration (`venture:producedBy`, asset → program) runs the
    # other way, so the mapping inverted the direction too.
    #
    # ⛔ `funds` does NOT come back with it. The 2026-11-05 note promoted both;
    # #7848's correction (2026-11-08) WITHDREW `funds` on #2766's three-layer
    # test — nothing in the machine changes behaviour because a relation is a
    # funding relation, so it is a layer-3 LABEL riding on an existing meaning
    # (`funds` stays a key of `SEMANTICS_TRANSITION` below). Do not add it here.
    "produces",
})

# The direction each ruled semantics value records (ONTOLOGY §8, #7852):
# `->` source→target, `<-` target→source, `<->` both ways, `-` none (the
# connection exists and NO confidence transfers — direction and
# confidence-transfer are one axis). Every value in `SEMANTICS_VALUES` appears
# here — the two sets are pinned equal by a test, so a value cannot be added
# without stating the direction it records.
SEMANTICS_DIRECTIONS: dict[str, str] = {
    "addresses": "->",
    "supports": "->",
    "refutes": "->",
    "causes": "->",
    "dependsOn": "<-",
    "ownedBy": "->",
    "managedBy": "->",
    # #14936 (Owner Decision 1, 2026-12-16): `authoredBy` runs Entity -> Subject
    # (same sense as `ownedBy`/`managedBy`); `participatesIn` runs Subject ->
    # Event (ONTOLOGY §3.6 / §8).
    "authoredBy": "->",
    "participatesIn": "->",
    "mutuallySupportive": "<->",
    "mutuallyExclusive": "<->",
    "hasPart": "<-",
    "transacts": "-",
    "related": "-",
    # #11083 — the FIRST table value that produces `<-` (target→source). The
    # declared edge is `asset → program` and production runs program → asset, so
    # `->` would assert the asset caused the program. `<-` was already a valid
    # PER-EDGE token (`live.DIRECTION_VALUES`), so the write path needed no
    # change — only this row. Pinned by `tests/test_pack_logic_census_11083.py`.
    "produces": "<-",
    # ── #15642 (owner ruling 2026-12-09) — ALL THREE RUN `->` ────────────────
    # `->` is source→target, and each of these words already names its own
    # order: the concrete thing realises the capability, the PROVIDER serves the
    # CONSUMER, the doer accesses the thing. The direction is therefore not a
    # convention a caller may flip — it is what the verb means.
    #
    # ⛔ `serves` IS NOT SPELLED FROM THE OTHER END. "Y serves X" and "X
    # dependsOn Y" state ONE fact, so writing both would count it twice in
    # retrieval AND in belief propagation. `serves` is the one edge to write;
    # the consumer's dependency is IMPLIED and never written (enforced in
    # `relation_write.plan_relation_edges`, which refuses a stated `dependsOn`
    # that is the inverse spelling of a `serves` PLANNED for the same pair —
    # planned, not merely stated: a `serves` that planning refuses takes no
    # inverse with it).
    "realises": "->",
    "serves": "->",
    "access": "->",
}

# ── The relation QUALIFIER (#15642) — a second axis beside the meaning ────
# A qualifier says HOW a meaning applies when the meaning alone is ambiguous,
# and it is a CLOSED set for the same reason the meaning vocabulary is: a value
# outside it is a typo, never a new word. Today exactly one meaning requires
# one, and that requirement is the whole reason the set exists.
#
# ⛔ `access` WITHOUT a qualifier is NOT `access` — it is an unqualified "uses",
# i.e. `dependsOn` under another name, which is the collapse #15642 exists to
# undo. So the qualifier is REQUIRED there and its absence REFUSES the relation
# (`validate_relation_qualifier`), rather than being written with a silent
# default. `read-write` is its own value on purpose: "both" is a distinct fact
# from either single direction, and guessing it from a missing value is exactly
# the inference this vocabulary is closed to prevent.
RELATION_QUALIFIER_VALUES: frozenset[str] = frozenset({
    "read", "write", "read-write",
})

#: The meanings a qualifier is REQUIRED for. A superset of nothing else today:
#: `realises` and `serves` name their own relation completely, so a qualifier on
#: them carries no information and is refused rather than stored as decoration.
RELATION_QUALIFIER_REQUIRED: frozenset[str] = frozenset({"access"})


#: Case-folded views of the two closed sets, built ONCE so that every leg
#: asking :func:`qualifier_subject` folds IDENTICALLY. The extractor's own
#: predicate gate already treats a case variant as the same word ("a case
#: variant is the same word to every other stage") and the model is the author
#: of ``semantics:``, so `Access` must not answer a different question than
#: `access` — that made the record arm strip a qualifier the plan then demanded,
#: and false-blocked a correct pack declaration (#15737 review P1).
_QUALIFIER_REQUIRED_FOLDED: dict[str, str] = {
    word.casefold(): word for word in RELATION_QUALIFIER_REQUIRED
}
_SEMANTICS_VALUES_FOLDED: dict[str, str] = {
    word.casefold(): word for word in SEMANTICS_VALUES
}


def validate_relation_qualifier(
    predicate: str, qualifier: object,
) -> tuple[str | None, str | None]:
    """``(canonical_qualifier, refusal_reason)`` for one relation — #15642.

    ONE home for the rule, so the extraction channel, the pack-declaration
    validator and the narrative write leg cannot answer differently about the
    same record. Exactly one of the two return values is not ``None``:

      * ``(value, None)``   — accepted; ``value`` is the canonical spelling (an
        accepted qualifier comes back byte-identical, so a caller may use it as
        the write value).
      * ``(None, None)``    — no qualifier is needed and none was supplied.
      * ``(None, reason)``  — REFUSED, and ``reason`` says which correction to
        make. This covers the missing case for a required meaning, an
        out-of-vocabulary value, a non-string, AND a qualifier on a meaning that
        does not take one (a decoration, refused rather than stored).

    ⛔ The requirement is deliberately not "warn and keep": a warning on a
    missing qualifier would write an `access` edge whose whole content is the
    missing field, which is the `dependsOn` collapse this relation replaces.
    """
    name = str(predicate or "").strip()
    required = name in RELATION_QUALIFIER_REQUIRED
    if qualifier is None or (isinstance(qualifier, str) and not qualifier.strip()):
        if not required:
            return None, None
        return None, (
            f"'{name}' requires a qualifier and none was given — say HOW the "
            f"doer uses the thing ({', '.join(sorted(RELATION_QUALIFIER_VALUES))}). "
            f"An unqualified '{name}' is not a weaker fact, it is a different "
            f"one (#15642)"
        )
    if not isinstance(qualifier, str):
        return None, (
            f"'{name}' qualifier is {type(qualifier).__name__}, not a string — "
            f"must be one of {', '.join(sorted(RELATION_QUALIFIER_VALUES))}"
        )
    value = qualifier.strip()
    if value not in RELATION_QUALIFIER_VALUES:
        return None, (
            f"'{name}' qualifier '{value}' is not in the closed vocabulary — "
            f"must be one of {', '.join(sorted(RELATION_QUALIFIER_VALUES))}"
        )
    if not required:
        return None, (
            f"'{name}' takes no qualifier — the meaning names the relation "
            f"completely, so '{value}' would be stored as decoration. Keep a "
            f"qualifier for {', '.join(sorted(RELATION_QUALIFIER_REQUIRED))}"
        )
    return value, None


def qualifier_subject(declared_meaning: object, predicate: object) -> str:
    """The NAME the qualifier rule is asked about — the MEANING when the record
    declares a recognised one, else the stated VERB (#15737 review P2).

    ``RELATION_QUALIFIER_REQUIRED`` is by its own declaration *"the meanings a
    qualifier is REQUIRED for"* (``access``), and a relation carries TWO layers
    that DIVERGE in the shipped declarations — ``semantics`` (what it MEANS) and
    ``predicate`` (the specific verb), e.g. ``predicate: decomposesInto`` /
    ``semantics: hasPart`` (``packs/dev/manifest.yaml``). Asking the rule about
    the verb answered the wrong question in BOTH directions: a correct
    ``predicate: reads, semantics: access, qualifier: read`` was refused as
    "takes no qualifier", while ``semantics: access`` with NO qualifier loaded
    clean — the "declared and inert" shape the load-time check exists to close.

    ⛔ Only the legs that can see BOTH layers use this (the pack-declaration
    validator, the relation writer and the extractor's record arm). A generic
    DOOR has only the verb it was handed, and keeps
    :func:`bare_edge_refusal`, whose subject IS that verb.

    ⛔ DIVERGENCE IS CONSERVATIVE — a qualifier is REQUIRED when **either**
    layer requires it (#15737 review P2). Answering with the meaning alone let
    ``predicate: access`` (which REQUIRES one) be excused by a stated
    ``semantics: hasPart`` (which takes none), so ONE ``semantics:`` line
    un-armed the load-time gate ONTOLOGY §8 counts on. The two mistakes are not
    symmetric: refusing a declaration that was in fact valid is a false block a
    reader can see and argue with, while accepting a bare ``access`` is the
    ruling violation this whole rule exists to prevent — so the tie goes to
    REFUSE.
    """
    meaning = _canonical_meaning(declared_meaning, caller="qualifier_subject")
    if isinstance(meaning, str):
        meaning = meaning.strip() or None
    verb = str(predicate or "").strip()
    # ⛔ FOLDED HERE, in the rule's ONE home — never in a caller. The model
    # authors `semantics:`, so a case variant (`Access`, `ACCESS`) or stray
    # padding reaches these legs as written; an exact-spelling membership test
    # answered "declares nothing" and fell back to the verb, which made the
    # record arm strip a qualifier the plan then demanded and false-blocked a
    # correct pack declaration (#15737 review P1). Canonicalising the ANSWER
    # also means every leg names the SAME word in its refusal, so two warnings
    # about one declaration cannot appear to contradict each other — the
    # refusal names the CANONICAL spelling (`access`), never the spelling the
    # record happened to use.
    for layer in (verb, meaning):
        if not layer:
            continue
        canonical = _QUALIFIER_REQUIRED_FOLDED.get(layer.casefold())
        if canonical is not None:
            return canonical
    if meaning:
        canonical_meaning = _SEMANTICS_VALUES_FOLDED.get(meaning.casefold())
        if canonical_meaning is not None:
            return canonical_meaning
    return verb


def bare_edge_refusal(predicate: object) -> str | None:
    """Why a GENERIC structural door may not write ``predicate`` BARE, or None.

    ONE rule for every door that has no qualifier parameter (#14936 review
    P1-C). ``access`` is the only member, and the reason is structural rather
    than stylistic: the structural mint takes NO property parameter (§9.6,
    pinned by ``tests/test_references_boundary_5213.py``), so a door that
    cannot supply ``read``/``write``/``read-write`` can only write an
    UNQUALIFIED ``access`` — which says no more than ``dependsOn``/``uses``
    under another name (ONTOLOGY §8). It is refused, never written with a
    default.

    ⛔ SO WHERE DOES A QUALIFIED ``access`` LAND? The RELATION RECORD — the
    extraction/narrative channel, whose ``qualifier`` is validated by
    :func:`validate_relation_qualifier` BEFORE the edge is planned
    (``relation_write.plan_relation_edges``) and on pack declarations below.
    That leg writes through the private ``TortoiseSDK._create_edge`` for
    exactly this reason: the public verb is the generic door this function
    refuses. Carrying the qualifier ON the edge is a separate, still-open
    question (it needs an SDK surface change — #15642 residual 2), so today
    the qualifier lives on the relation record and the graph edge says only
    that the doer uses the thing.
    """
    name = str(predicate or "").strip()
    if name not in RELATION_QUALIFIER_REQUIRED:
        return None
    return (
        f"'{name}' carries a QUALIFIER and this door has no qualifier "
        f"parameter, so it must not write it bare: say HOW the doer uses the "
        f"thing ({', '.join(sorted(RELATION_QUALIFIER_VALUES))}) on the "
        f"relation RECORD (the extraction/narrative channel — a relation with "
        f"`src`/`dst`/`predicate='{name}'`/`qualifier`), which validates it "
        f"and then mints the edge. An unqualified '{name}' is not a weaker "
        f"fact, it is a different one (#15642, ONTOLOGY §8)"
    )


# ── The ruled DIRECTION of the #15642 relations, as the fact each word states ─
# `SEMANTICS_DIRECTIONS` above is the MACHINE value (all three run `->`); this
# map is the ruling in words, kept beside it so the direction cannot be read as
# an arbitrary convention that a caller may flip. Read to COMPARE, never to
# gate — the gate is the direction row.
RELATION_DIRECTION_RULES: dict[str, str] = {
    "realises": "concrete thing -> the capability/requirement it embodies",
    "serves": "PROVIDER -> CONSUMER (one edge; the consumer's dependency is "
              "implied and never written as `dependsOn`)",
    "access": "doer -> the thing it reads or writes",
    "produces": "the TARGET is the producer and brought the source into "
                "existence (recorded direction `<-`); one fact, one edge with "
                "`realises`",
    "hasPart": "WHOLE/GROUP -> PART/MEMBER (also covers organisational "
               "membership: `memberOf` reverses member -> group onto "
               "`group -[:hasPart]-> member`; `hasMember` normalises directly)",
    "authoredBy": "artifact/entity -> the Subject who authored it "
                  "(Entity -> Subject)",
    "participatesIn": "Subject -> the Event they take part in "
                      "(Subject -> Event)",
}

# ── One-line GENUS-DIFFERENTIA gloss per closed-vocabulary value (#15642) ──
# ONTOLOGY §8's table is the RULING and stays the long-form home; this map is
# the vocabulary's own short definition, in the module a writer reads. It is
# pinned equal to `SEMANTICS_VALUES` by a test, so a value cannot be added to
# the closed set without saying what it means — the direction map's rule, one
# layer over.
SEMANTICS_DESCRIPTIONS: dict[str, str] = {
    "addresses": "aimed at / applies to (scope) — one way, weak confidence",
    "supports": "positive evidence, one way",
    "refutes": "negative evidence, one way — the directed attack",
    "causes": "brought the target about — untyped causation",
    "mutuallySupportive": "each end reinforces the other",
    "mutuallyExclusive": "they rule each other out",
    "hasPart": "composition & membership — the whole/group contains its part/member (group -> member)",
    # ⛔ NARROWED by #15642 (owner ruling 2026-12-09). `dependsOn` is a
    # PREREQUISITE, not a generic "needs": the target must EXIST, or must have
    # HAPPENED, for this to work ("the deploy cannot run until the build
    # passes"). It is neither `serves` (the build does not PROVIDE anything to
    # the deploy) nor `access` (the deploy does not READ the build) — it
    # REQUIRES it. Without the narrowing this value becomes the next vague label
    # the model reaches for because it fits everything.
    "dependsOn": (
        "PREREQUISITE — the target must exist or must have happened for this "
        "to work (not a generic \"needs\": that is `serves` for provision or "
        "`access` for use)"
    ),
    "transacts": "a trade or exchange — association only",
    "related": "the deliberately ambiguous generic association",
    "ownedBy": "accountability — the target owns the source (§3.6)",
    "managedBy": "operational responsibility — the target runs the source (§3.6)",
    "authoredBy": "authorship — the target authored or created the source (§3.5–§3.6)",
    "participatesIn": "event participation — the source (Subject) takes part in the target (Event) (§3.6)",
    "produces": "production — the target brought the source into existence",
    "realises": "a concrete thing embodies the capability/requirement it realises",
    "serves": "provision — the source PROVIDES something to the target",
    "access": "use — the source reads or writes the target, as its qualifier says",
}

# ── Layer 1 — the MECHANISM each meaning declares (#9963) ──────────────
# `mechanism` is the model's "how does it act" leg: IMPL raises the target's
# confidence, NAND lowers it. ONTOLOGY §8's semantics table states it per
# meaning (#7852's canonical table), and it is RULED, not inferred: `addresses`
# and `causes` are IMPL, `hasPart` is IMPL, `refutes` and `mutuallyExclusive`
# are NAND. Over the values that declare one, the OPPOSITE spelling is a logic
# INVERSION: an IMPL wire labelled `refutes` RAISES the target exactly where the
# meaning says it must lower it (#9963 measured 0.6693602 vs 0.1314086 on one
# claim pair — identical declared meaning, only the mechanism differing — and
# the node recorded `direction_basis: 'semantics'`, i.e. the graph claimed the
# declared meaning WAS honoured).
#
# The four values ONTOLOGY §8 gives NO mechanism (`—`) are deliberately ABSENT:
# `related`, `transacts`, `ownedBy`, `managedBy` are structural/neutral — they
# say what the connection IS, not which way belief moves — so either mechanism
# may be spelled over them and reporting one would invent a ruling the model
# never made. (The layer-3 predicate is where `ownedBy`/`managedBy` carry their
# §3.6 shape; the Layer-2 meaning does not fix a belief polarity.)
#
# ⛔ Read to COMPARE, never to gate (#1934 governance D1/D2 — a recorded
# decision). A mismatched write LANDS with the caller's `op_type` and returns a
# structured warning; converting it into a refusal is a reopen for the owner,
# not a lane change (#9963 states the contract explicitly).
#
# Pinned by test to exactly ONTOLOGY §8's table (the mechanism column) and to a
# subset of `SEMANTICS_VALUES` / `CORE_PREDICATES`, so a vocabulary move cannot
# leave this map behind.
SEMANTICS_MECHANISMS: dict[str, str] = {
    "addresses": "IMPL",
    "causes": "IMPL",
    # Canonical Ontology v3.50 §8 (`D3.3b-A`, #16956 / #12067): `dependsOn`,
    # `hasPart`, and `serves` price downside-only necessity via `coherence`,
    # carried by operator-minting write paths so every dependency is mitigable.
    "dependsOn": "coherence",
    "hasPart": "coherence",
    "serves": "coherence",
    "supports": "IMPL",
    "mutuallySupportive": "IMPL",
    "refutes": "NAND",
    "mutuallyExclusive": "NAND",
    # #11083 — a production RAISES the target's confidence (the product exists
    # because the producer made it), so the mechanism is IMPL. The map stays
    # COMPARED, never gated (#1934's governance ruling, untouched here).
    "produces": "IMPL",
}

# Values shipped packs still declare, ruled to collapse onto the core
# vocabulary. Recognised (never an error, so a pack is not dropped
# mid-transition) and warned naming the canonical word. The pack alignment
# is #7848; no NEW declaration should use a key of this map.
SEMANTICS_TRANSITION: dict[str, str] = {
    "opposes": "mutuallyExclusive",
    "holds": "ownedBy",
    # ⛔ `funds` STAYS — it is a layer-3 LABEL, not a meaning (#7848 correction,
    # 2026-11-08, on #2766's "does the machine have to ACT on it?" test). The
    # 2026-11-05 note that promoted it into `SEMANTICS_VALUES` was withdrawn;
    # the durable `funds` relation rides on an existing meaning with `funds` as
    # its label. `produces` left this map — see `SEMANTICS_VALUES`.
    "funds": "transacts",
}

# ── #7551 — the operator-LABEL declared vocabulary ───────────────────────
# `create_operator`'s declaredness check answers ONE question: is this label
# **declared** — not "is it shaped like a verb", and (the defect) not "does an
# installed pack happen to declare it". It consulted pack relations ONLY, so
# EVERY core predicate read as undeclared and the warning carried no
# information: `supports` — the convention ONTOLOGY §8 gives evidence→claim —
# warned exactly like an invented name, and a lane with no reachable declared
# predicate invented one (`measures`; #7551, ≈25 such edges).
#
# The set is DERIVED, never re-transcribed, so it cannot drift from its two
# sources: the mechanism set (§3.9 / §8, `CORE_PREDICATES`)
# UNIONED with the CLOSED Layer-2 semantics vocabulary (§8) — the "(+ semantic
# label)" §3.9 admits. Widening the accepted vocabulary is therefore a change
# to `SEMANTICS_VALUES` or `CORE_PREDICATES` (and to §8's table, which the
# guard pins) — not a quiet addition here.
#
# A RETIRED spelling (`opposes` / `holds` / `funds`, see `SEMANTICS_TRANSITION`)
# is deliberately ABSENT: it must keep warning so the caller learns the canonical
# word.
#
# ⛔ NOT `produces`. `produces` LEFT `SEMANTICS_TRANSITION` when it became a
# Layer-2 meaning (#11083; `SEMANTICS_VALUES` above carries the reasoning), so it
# is in this derived union via `SEMANTICS_VALUES` and is DECLARED — it does not
# warn. A comment that still listed it as retired survived the change and told
# the next reader the opposite of what the code does.
#
# Declaredness is not shape. §8's reification table governs which edges ought
# to carry an operator; a `label` outside that shape is odd but still
# *declared*, and this check was never a shape gate (warn-not-block, #1934).
CORE_OPERATOR_LABELS = CORE_PREDICATES | SEMANTICS_VALUES


def declared_relation_predicates() -> frozenset[str] | None:
    """The declared relation-predicate vocabulary, in ONE home.

    ``CORE_OPERATOR_LABELS`` (§3.9's mechanism pair plus §8's closed semantics
    vocabulary) UNIONED with every predicate a loaded pack declares (#7551).
    Both the write path (``sdk.create_operator``'s warn-not-block declaredness
    check) and the extraction path (``extractor_v2._assemble_relations``' S5
    gate) answer from this call rather than each deriving the set — that second
    derivation is the defect #2766 records: *"the declared registry, the
    writer, the validator and the discoverable API each derived the relation
    vocabulary independently, and an edge no surface constrained was the only
    one that got through."*

    ``None`` means the union could not be read (registry unreadable). A caller
    must fail OPEN on it — keep its item and warn — because the destructive
    direction is dropping data this module could not judge. Never raises.

    Lazy import: ``domain_loader`` imports this module, so a module-level
    import would be a cycle.
    """
    try:
        from .domain_loader import _get_registry

        declared: set[str] = set(CORE_OPERATOR_LABELS)
        reg = _get_registry()
        if reg is not None:
            declared |= {r.get("predicate") for r in reg.list_relations()
                         if isinstance(r, dict) and r.get("predicate")}
        return frozenset(declared)
    except Exception:  # noqa: BLE001, RUF100 — never raise into a caller's gate
        return None


def declared_relation_packs() -> dict[str, tuple[str, ...]] | None:
    """``{predicate: (pack namespace, ...)}`` — WHO declares each predicate.

    The ATTRIBUTION half of :func:`declared_relation_predicates`, which answers
    only *whether* a predicate is declared. A read that shows an edge to a
    client has to answer the next question too — *"who says this predicate
    means anything?"* — and the answer already exists in every row
    ``PackRegistry.list_relations()`` returns (``{"pack": ns, "predicate": …}``
    is its own documented shape). This is that row set, indexed by predicate,
    so no caller re-derives it.

    ``None`` means the declarations could not be READ — no registry, an
    unreadable row set, or a row set that yielded no usable predicate at all.
    A caller must render the ABSENCE of the answer rather than invent one: for a
    READ that means *"no installed pack is named for this predicate"* is not the
    same statement as *"the registry could not be asked"*, and the two must not
    be flattened into one empty list (#14592 Phase A's own rule for the
    relations route).

    ⛔ The distinction is drawn on the WHOLE row set, not per row, and that is
    deliberate: one malformed row among many valid ones is skipped (it can only
    fail to ATTRIBUTE, and the other packs' rows still answer), while a row set
    that produced nothing usable is indistinguishable from an unreadable registry
    and is reported as such — the fail-closed direction, because the destructive
    claim here is "this predicate is declared by nobody". A row that declares a
    predicate but names NO pack keeps its key with an empty tuple: the predicate
    IS declared, and it is a true statement that no pack is named for it.

    Sorted and deduped per predicate: two packs may declare the same verb (that
    is legal — ``hasPart`` is declared by more than one), and a caller renders
    a SET, so an order that depended on pack-load order would make the same
    graph answer differently between deployments.

    Lazy import for the same cycle reason as :func:`declared_relation_predicates`:
    ``domain_loader`` imports this module.
    """
    try:
        from .domain_loader import _get_registry

        reg = _get_registry()
        if reg is None:
            return None
        rows = reg.list_relations()
        if not isinstance(rows, list):
            return None
    except Exception:  # noqa: BLE001, RUF100 — never raise into a caller's read
        return None
    out: dict[str, set[str]] = {}
    usable = 0
    for row in rows:
        if not isinstance(row, dict):
            continue
        predicate = row.get("predicate")
        if not isinstance(predicate, str) or not predicate.strip():
            continue
        usable += 1
        pack = row.get("pack")
        if not isinstance(pack, str) or not pack.strip():
            # A row with no pack cannot attribute anything; the predicate is
            # still DECLARED, so it keeps its key with no attributor rather than
            # vanishing from the map.
            out.setdefault(predicate.strip(), set())
            continue
        out.setdefault(predicate.strip(), set()).add(pack.strip())
    if rows and not usable:
        # Rows were returned and NOT ONE of them could be read: report the
        # absence of the answer, never the answer that nothing is declared.
        return None
    return {pred: tuple(sorted(packs)) for pred, packs in out.items()}

# ── Layer 3 — the relation write-path verdict (#2766) ─────────────────────
# A pack `ontology.relations[]` entry is only *real* if some runtime surface
# accepts its predicate. This is the ONE place that decides which declared
# paths apply — so pack load, `tortoise pack validate` and
# `PackRegistry.list_relations()` cannot disagree about it. (The SDK's own
# `list_relations()` door was retired in #12901 wave 1; the registry reader is
# the surviving surface, and this verdict is what it shares with the validator.)
# That disagreement is the
# defect #2766 reports: the declared registry, the writer, the validator and
# the discoverable API each derived the relation vocabulary independently, and
# an edge no surface constrained was the only one that got through.
#
# The verdict is about the DECLARATION, and the paths are the surfaces a
# relation's OWN declaration makes usable:
#
#   operator   — ``sdk.create_operator(op_type=<mechanism>, label=<predicate>)``
#                (the path ``sdk.ingest`` uses for ``connections[].label``).
#                Requires a declared ``mechanism`` (IMPL|NAND|coherence): the
#                mechanism is what tells a caller WHICH op_type the verb means,
#                so a
#                relation without one gives the operator path no declared
#                op_type. The predicate itself is a free Layer-3 label
#                (ONTOLOGY §8, #7852) and is deliberately NOT checked against a
#                vocabulary — any domain verb can ride a declared mechanism.
#   structural — ``sdk.create_edge(predicate, from_id, to_id)`` and the other
#                structural writers (``create_about_edge``, ``sdk.ingest``):
#                the unions of their predicate sets. Read from its single home
#                in the writer (``projection/edges.py::
#                STRUCTURAL_WRITE_PREDICATES``) so a predicate added or
#                removed THERE moves this verdict with it. It is not one of the
#                three subsets — reading only ``_VALID_EDGE_PREDICATES``
#                under-reported ``aboutPoint`` (create_about_edge) and
#                ``extractedFrom`` (ingest) as unwritable (#8285 review P1).
#
# ⛔ DO NOT READ THE VERDICT AS A RUNTIME REFUSAL — it is not one. The two
# writers are NOT symmetric:
#   * ``create_edge`` is STRICT: an unlisted predicate is refused ("Unknown
#     predicate").
#   * ``create_operator`` is WARN-NOT-BLOCK (#1934, and the owner's
#     2026-10-02 measurement on #2766): it accepts ANY label and warns only
#     when the label is not a declared predicate. So a relation reported
#     ``predicate-not-in-allowlist`` is still WRITABLE by a caller who passes
#     an explicit ``op_type`` — what is missing is a DECLARED mechanism (i.e.
#     what a caller would pass as ``op_type``), not the writer's acceptance.
#     The warning text and docs/EXPANSION_PACKS.md must say exactly that, and
#     nothing on this surface may claim the runtime drops the edge.
#
# A relation with neither declared path is no longer silently ambiguous: it is
# ``declaration-only`` when the manifest says so (``declarationOnly: true`` —
# an explicit author opt-in), and ``predicate-not-in-allowlist`` otherwise —
# the state this verdict exists to make loud. Warn-not-block (W2), the same
# contract the Layer-2 semantics check uses: a pack mid-alignment keeps
# loading, and `tortoise pack validate` names every relation whose declaration
# binds no mechanism.
RELATION_WRITABLE = "writable"
RELATION_DECLARATION_ONLY = "declaration-only"
RELATION_PREDICATE_NOT_IN_ALLOWLIST = "predicate-not-in-allowlist"
RELATION_WRITE_VERDICTS = (
    RELATION_WRITABLE,
    RELATION_DECLARATION_ONLY,
    RELATION_PREDICATE_NOT_IN_ALLOWLIST,
)


def relation_write_paths(rel: dict) -> tuple[str, ...]:
    """Name the DECLARED write paths a relation's declaration makes usable.

    The paths are the two surfaces a caller can reach with the relation AS
    DECLARED (see the block above): ``operator`` is gated on the declared
    ``mechanism`` — the declaration's own op_type — and ``structural`` reads
    the writer's own structural vocabulary (``STRUCTURAL_WRITE_PREDICATES``,
    the union of every writers' set). Empty means the declaration binds no
    path.

    ⛔ Empty is NOT "the runtime refuses it": ``create_operator`` accepts any
    label (warn-not-block, #1934), and what is missing is a declared mechanism
    — i.e. what a caller would pass as ``op_type``. See the block above and
    the load warning.
    """
    # Lazy: the pack registry is imported by the extraction path and must not
    # drag the whole projection package in behind it (measured ~60 ms). The
    # write vocabulary stays defined in ONE place — the writer — and is read
    # here. It is the UNION of the writers' structural sets (#8285 review P1):
    # `_VALID_EDGE_PREDICATES` alone excludes `aboutPoint` (create_about_edge)
    # and `extractedFrom` (ingest), both of which the runtime demonstrably
    # writes.
    from .projection.edges import STRUCTURAL_WRITE_PREDICATES

    predicate = rel.get("predicate") or ""
    paths: list[str] = []
    if rel.get("mechanism") in CORE_PREDICATES:
        paths.append("operator")
    if predicate in STRUCTURAL_WRITE_PREDICATES:
        paths.append("structural")
    return tuple(paths)


def relation_write_verdict(rel: dict) -> tuple[str, tuple[str, ...]]:
    """``(verdict, paths)`` for one declared relation — the single source of truth.

    Called by pack load (warn), ``tortoise pack validate`` (report) and
    ``list_relations()`` (the discoverable API), so all three answer from the
    same computation instead of each deriving its own contract (#2766).
    """
    paths = relation_write_paths(rel)
    if paths:
        return RELATION_WRITABLE, paths
    if rel.get("declarationOnly") is True:
        return RELATION_DECLARATION_ONLY, ()
    return RELATION_PREDICATE_NOT_IN_ALLOWLIST, ()


def effective_direction(rel: dict) -> str | None:
    """The direction a declared relation's row ACTUALLY records — per row (#11083).

    Two inputs, and the order between them is the whole point:

    1. the row's own ``direction``, resolved through
       :func:`tortoise.live.canonical_direction` — the ONE normalizer the write
       path also uses, so the six tokens a write accepts (the four model values
       plus the legacy ``unidirectional``/``bidirectional`` aliases) are ALL
       honoured here and normalized to the model's four. This is ruling (c)'s
       carrier: ``ownedBy``'s target is deliberately open (Subject **or**
       Object), so the predicate alone can no longer say whether
       ``investment --ownedBy--> fund`` means *the fund owns the investment*
       (`->`) or *the investment is a stake in it* (`<-`).

       ⛔ A membership test against ``live.DIRECTION_VALUES`` here would be a
       RE-SPELLING of the vocabulary at a call site — which ``live.py`` forbids
       — and it made the census and the writer disagree: a row declaring
       ``direction: unidirectional`` is warned-and-ignored here (so the meaning's
       ``<-`` is reported) while ``create_operator`` honours it as ``->``
       (``is_default_direction("unidirectional") is False`` → basis ``explicit``).
       One wrong sign, which is exactly the hazard the load-time warn exists for.

       ⛔ The declared token is honoured only when it DIFFERENTIATES, because
       that is the condition the writer applies (``sdk.py``: ``derived = …; if
       derived is not None and is_default_direction(direction): direction =
       derived``). ``<->``/``bidirectional`` is the signature default that means
       "not declared" (``live.is_default_direction``), so for a row declaring
       ``{semantics: produces, direction: <->}`` the MEANING wins and the graph
       stores ``<-``. Reporting the literal ``<->`` here would restore exactly
       the divergence above in the opposite direction, on a token a manifest
       spellings-check allows. ``-`` and the one-way tokens DO differentiate and
       therefore outrank the meaning, as they do at the writer.
    2. otherwise the Layer-2 meaning's direction through the SAME chain the write
       path uses: ``SEMANTICS_TRANSITION`` then ``SEMANTICS_DIRECTIONS``. A
       retired spelling is resolved here exactly as `sdk.create_operator`
       resolves it, so the census and the writer cannot disagree about a row.

    ``None`` means the row declares no RESOLVABLE direction: no ``direction`` and
    no meaning, a meaning outside the closed vocabulary, or a ``direction`` token
    the vocabulary does not recognise. It is never a default: a caller that needs
    a token must decide what absence means, which is what stops a plausible-
    looking `->` from standing in for a declaration nobody made.

    ⛔ This does NOT duplicate `TortoiseSDK._direction_from_semantics`: that one
    answers "which way does this MEANING run" for a WRITE, and cannot answer
    "which way did this DECLARED RELATION say". The declaration side needs the
    per-row override that function has no input for.
    """
    declared = rel.get("direction")
    canonical = canonical_direction(declared)
    semantics = rel.get("semantics")
    meaning = None
    if isinstance(semantics, str) and semantics:
        meaning = SEMANTICS_DIRECTIONS.get(
            SEMANTICS_TRANSITION.get(semantics, semantics))
    # The meaning outranks a NON-DECLARATION; everything else answers from the
    # declared token. ⛔ TWO RESIDUALS THE `... and not is_default_direction`
    # SHAPE LEAVES, both measured against `sdk.create_operator`:
    #   * a declared `<->` with NO meaning resolves to `None` there while the
    #     writer STORES `<->` (the semantics step never runs, and `direction` is
    #     not None, so nothing canonicalizes it) — a census cell claiming no
    #     sense for an edge the graph holds;
    #   * a junk token (`sideways`) falls through to the meaning, while the
    #     writer REFUSES it: `is_default_direction` deliberately does not treat a
    #     typo as absent, so the meaning never overwrites it and `create_operator`
    #     raises (`direction must be one of …`). A row whose write path raises has
    #     no sense to report.
    if meaning is not None and is_default_direction(declared):
        return meaning
    return canonical


class _Unset:
    """Sentinel for `declared_mechanisms(registry=…)` (#9963).

    ⛔ A plain ``None`` default cannot say "I already know there is no
    registry": it made a caller that HAS ruled a registry out trigger a second
    `_get_registry()` load, i.e. repeating the exact work it just avoided. Three
    states need three values — unset (load it), ``None`` (known absent), an
    object (use it).
    """

    __slots__ = ()


_UNSET = _Unset()


def _fact_repr(value: object) -> str:
    """``repr(value)`` as a plain ``str`` — BUILDABLE, and never raising.

    Every warn-once KEY component must be a ``str`` that is buildable without
    raising: a value whose ``__repr__`` throws would abort the caller's WRITE —
    from inside the very ``except`` that was catching something else. ``repr``
    is also the right identity, since the messages interpolate ``%r``.
    """
    try:
        text = repr(value)
        # `repr()` may return a `str` SUBCLASS (legal Python): normalise to an
        # exact `str`, or a subclass carrying `__hash__ = None` makes the KEY
        # unhashable — the same escape, one layer further down.
        return text if type(text) is str else str(text)
    except Exception:  # noqa: BLE001, RUF100 — warn-only path, never raise
        pass
    try:
        return f"<unrepr {type(value).__name__}>"
    except Exception:  # noqa: BLE001, RUF100 — even the FALLBACK is guarded:
        # a metaclass can refuse `__name__`, and this whole function's contract
        # is that nothing here can abort the caller's write.
        return "<unrepr object>"


def _fact_text(value: object) -> str:
    """``str(value)`` as a plain ``str`` — never raising (the RETURN-path half).

    The returned ``source`` strings are interpolated text too, so a ``str``
    SUBCLASS whose ``__str__`` raises would abort the caller's write from inside
    a plain f-string — the read half of the same hazard :func:`_fact_repr`
    guards on the warn path. A plain ``str`` is returned byte-identically (so no
    returned pair changes); the fallback is the guarded repr.
    """
    try:
        text = str(value)
        return text if type(text) is str else str(text)
    except Exception:  # noqa: BLE001, RUF100 — warn-only path, never raise
        return _fact_repr(value)


def _canonical_meaning(word: object, *, caller: str) -> str | None:
    """The CANONICAL spelling of a Layer-2 meaning — the ONE transition home.

    ``isinstance`` BEFORE the lookup, because ``SEMANTICS_TRANSITION.get`` raises
    ``TypeError`` on an unhashable key and this runs on the warn-only write path:
    a malformed argument must degrade to "declares nothing", not abort the
    caller's write. A ``str`` SUBCLASS may carry a ``__hash__`` that raises
    anything at all, and this is the argument half of that same NEVER-raises
    contract — the value is only ever returned or discarded, so no lookup
    failure may abort a write. LOGGED rather than merely swallowed: an argument
    this lookup cannot read declares nothing, which is a degradation of a
    governance disclosure ("logged" is a claim about the code).

    ``caller`` names the accessor in the warn key and message, so each caller
    reports its own degradation instead of one silently answering for both.
    """
    if not isinstance(word, str) or not word:
        return None
    try:
        return SEMANTICS_TRANSITION.get(word, word)
    except Exception as exc:  # noqa: BLE001, RUF100 — a `str` SUBCLASS may
        # carry a `__hash__` that raises; see the docstring's NEVER-raises half.
        # The warn KEY arm is the hyphenated accessor name, the established
        # spelling (`declared-mechanisms`).
        _warn_packs_once(
            (caller.replace("_", "-"), "word", type(exc).__name__,
             _fact_repr(word)),
            "%s: an argument this lookup cannot read (%s: %s) declares nothing "
            "for this write",
            caller, type(exc).__name__, _fact_repr(word))
        return None


def _declared_relation_rows(
    label: object, registry: object | _Unset | None, *, caller: str,
) -> list[dict]:
    """The pack relation rows that declare something for ``label`` — never raises.

    The ONE row walk both halves of a relation's declaration read — the
    MECHANISM (:func:`declared_mechanisms`) and its MEANING
    (:func:`declared_meanings`) — so the degrade-and-say-so discipline cannot
    drift between them, and neither can start reading a different set of rows
    than the other. #7852's triple is one declaration; it gets one walk.

    ``registry`` follows :func:`declared_mechanisms`' three-state convention
    (:data:`_UNSET` loads the process-wide default, ``None`` means "already
    known absent"), NOT ``pack_hierarchy``'s ``None``-means-default one. Each
    degradation is LOGGED under ``caller`` and never raised: a registry that
    will not load, a ``list_relations()`` that raises, a row that is not a
    mapping, and a row whose own ``.get`` throws are all named, because a
    silent skip reads as "no pack declares anything".
    """
    if not label:
        return []
    arm = caller.replace("_", "-")
    label_key = _fact_repr(label)
    if isinstance(registry, _Unset):
        try:
            from .domain_loader import _get_registry

            registry = _get_registry()
        except Exception as exc:  # noqa: BLE001, RUF100 — warn-not-block path
            # DEGRADE AND SAY SO (the norm this repo states at
            # `domain_loader.py:103`): swallowing this silently disables the
            # pack-declared half of a governance disclosure permanently, with no
            # instrument anywhere reporting it. Warn-only, once per (arm,
            # exception CLASS): a later, DIFFERENT failure is a different
            # degradation and must not be suppressed by the first for the life
            # of the process. ⛔ Both the KEY and the MESSAGE carry the GUARDED
            # text (`_fact_repr`): `log.warning`'s deferred `%`-formatting is
            # swallowed by the logging machinery, so a raw value whose
            # `__str__`/`__repr__` throws would emit an EMPTY record — while the
            # key was already added, poisoning it for the life of the process.
            _warn_packs_once(
                (arm, "registry", type(exc).__name__),
                "%s: the pack registry would not load (%s: %s) — the "
                "pack-declared half of this declaration is UNAVAILABLE, so "
                "only its semantics/label half is read",
                caller, type(exc).__name__, _fact_repr(exc))
            registry = None
    if registry is None:
        return []
    try:
        rows = list(registry.list_relations())  # type: ignore[attr-defined]
    except Exception as exc:  # noqa: BLE001, RUF100 — the WALK is warn-only too
        # The raise may come MID-ITERATION (`list()` is materialised): rows
        # already yielded are discarded with it, so the pack leg can lose
        # declarations it HAS read. The warning therefore reports the read as
        # failed — never as "there was nothing to read".
        _warn_packs_once(
            (arm, "relations", type(exc).__name__),
            "%s: pack relations could not be read (%s: %s) — the "
            "pack-declared half of this declaration is SKIPPED for this write",
            caller, type(exc).__name__, _fact_repr(exc))
        rows = []
    out: list[dict] = []
    for rel in rows:
        # Per-ROW isolation, not one guard around the walk: a single bad row
        # must not truncate the ones after it. The caller renders what this
        # returns as what the write DECLARES, so quietly losing a later
        # declaration is a wrong disclosure, not a shorter one — a row that
        # cannot be read is named in the log rather than dropped (2026-10-25
        # review, P2).
        try:
            if not isinstance(rel, dict):
                # The warn-once key carries the lookup and the row's type:
                # `_WARN_ONCE` is a module-level set never cleared in
                # production, so a key of the type alone would suppress the
                # FIRST degradation of a process for every later label.
                _warn_packs_once(
                    (arm, "row-type", label_key, type(rel).__name__),
                    "%s: skipped a pack relation row that is not a mapping "
                    "(%s) while looking up %s — that row's declaration is "
                    "SKIPPED for this write",
                    caller, type(rel).__name__, label_key)
                continue
            if rel.get("predicate") != label:
                continue
            out.append(rel)
        except Exception as exc:  # noqa: BLE001, RUF100 — warn-only, per row
            _warn_packs_once(
                (arm, "row", label_key, type(rel).__name__,
                 type(exc).__name__),
                "%s: skipped an unreadable pack relation row for %s (%s: %s)",
                caller, label_key, type(exc).__name__, _fact_repr(exc))
    return out


def declared_mechanisms(
    *,
    label: str | None = None,
    semantics: str | None = None,
    registry: object | _Unset | None = _UNSET,
) -> list[tuple[str, str]]:
    """The mechanism(s) a relation write's OWN declaration fixes (#9963).

    ONE lookup, because the three-layer triple (#7852: mechanism + semantics +
    direction) is checked by more than one creator and a per-call-site copy is
    how the legs drift apart. `create_operator` is the only caller TODAY; a
    second creator that checks two legs of the triple reads this instead of
    re-deriving it (the defect #9963 records is exactly a re-derivation that
    read `predicate` and THREW `mechanism` away — the rows it iterated already
    carried it).

    Returns ``[(mechanism, human-readable source), …]`` — the mechanisms the
    write DECLARES, each with where it came from. Empty means the write declares
    none, and then there is nothing to compare against.

    The sources, and why only these:

    * **the pack relation named by `label`** (indicator 2 of #9963). Its
      declaration IS the authority on what op_type that verb means, so a
      declared ``mechanism`` in :data:`CORE_PREDICATES` is returned verbatim.
      Matched on the PREDICATE only: a pack row that merely shares a semantics
      value is a different relation, and treating it as the meaning's
      mechanism would invent an ontology ruling #7852 never made (that is the
      over-warning :data:`SEMANTICS_MECHANISMS` exists to avoid).
    * **the declared `semantics`**, then the `label` read AS a meaning (the
      pre-#7852 spelling, where the Layer-2 word rode the label) — both only
      when the word is in :data:`SEMANTICS_MECHANISMS`, i.e. when ONTOLOGY §8
      gives the meaning a mechanism at all.

    A retired semantics word is canonicalized HERE, through
    :data:`SEMANTICS_TRANSITION`, on BOTH spellings — ``opposes`` is compared as
    ``mutuallyExclusive`` (NAND) whether it arrived as ``semantics`` or as the
    pre-#7852 ``label``. The write door already canonicalizes its `semantics`
    local before calling, and nothing canonicalizes `label` anywhere, so doing
    it on one side only disclosed the same meaning differently by spelling: the
    retired word as ``semantics`` warned and the same word as ``label`` was
    silent. Comparing the pre-canonical spelling would compare nothing, which is
    the wrong-order shape #9963 says to avoid — so this function does not depend
    on the caller's order to get it right.

    A pack relation's own ``mechanism`` is AUTHORITATIVE for its predicate, even
    when the relation's ``semantics`` is one ONTOLOGY §8 gives no mechanism
    (§8's ``—`` column is about the MEANING, and a pack overriding it states a
    ruling of its own: ``investment-portfolio-manager`` declares ``marks`` as
    ``mechanism: IMPL`` with ``semantics: related``). So a NAND write of `marks`
    IS reported — the pack says what that verb means, and §8-neutrality of its
    underlying meaning does not override the pack's declaration (pinned by test).

    ⛔ NEVER raises and never refuses: a registry that will not load, or one that
    yields a row this walk cannot read, degrades to what could be read (the core
    map alone in the worst case). The warn-not-block path must not turn a load
    failure — or a malformed row — into a write failure, so the ROW WALK is
    inside the guard, not just the load, and an unhashable `mechanism` is
    rejected rather than raising out of a frozenset membership test. Every
    degradation is LOGGED (`_warn_packs_once`), never silent: a pack leg that
    stopped disclosing must be visible somewhere other than the missing warning
    it would have produced. That covers all FIVE arms of the walk — the registry
    load, `list_relations()` raising, a row that is not a mapping, a row whose
    ``mechanism`` is present but unusable (not a `str`, or not in
    :data:`CORE_PREDICATES`), and a row whose read itself raises (the per-row
    `except`, e.g. one whose `.get` throws) — because "logged" is a claim about
    the code, not about the arm someone happened to be thinking of. The ONE drop
    that is deliberately silent is a row carrying no ``mechanism`` at all: that
    is the old-format shape (``project-management``), where nothing was declared
    and so nothing was lost. One outcome is PARTIAL rather than skipped: a
    ``list_relations()`` that raises MID-ITERATION loses the rows already
    materialised, so the warning reports the read as FAILED — never as "there
    was nothing to read".

    The same refusal covers the ARGUMENTS: `SEMANTICS_TRANSITION.get` is itself a
    dict lookup, so an unhashable `label`/`semantics` raises `TypeError` — the
    identical exception class the row walk is guarded against, on values this
    function never validated. A non-`str` argument therefore declares nothing
    (it is not a meaning) instead of aborting the caller's write; a good argument
    BESIDE a bad one is still read, so the caller keeps every declaration the
    walk could read. Unreachable from `create_operator`, which tests the same
    values against a set and a dict before calling — but the `registry=` seam
    exists for a second creator, and a contract stated as NEVER must hold for
    every input the signature admits, not only today's caller's.
    """
    found: list[tuple[str, str]] = []

    # The guarded text helpers live at module level (`_fact_repr` /
    # `_fact_text`) because the MEANING accessor interpolates the very same
    # values into its own warn keys and returned sources; the local names stay
    # as aliases so this function's body reads as it always has.
    _key_text = _fact_repr
    _safe_text = _fact_text

    label_key = _key_text(label)

    def _usable(mechanism: object) -> TypeGuard[str]:
        # `isinstance` BEFORE the membership test: `mechanism in CORE_PREDICATES`
        # raises TypeError on an unhashable value (a list from a malformed row),
        # which would abort the caller's write from a comparison documented never
        # to refuse one. A non-str is simply not a mechanism.
        return isinstance(mechanism, str) and mechanism in CORE_PREDICATES

    def _add(mechanism: object, source: str) -> None:
        if _usable(mechanism) and (mechanism, source) not in found:
            found.append((mechanism, source))

    # 1. the pack relation the caller NAMED, by predicate — the row WALK that
    #    loads the registry, reads `list_relations()` and logs every degradation
    #    is SHARED with `declared_meanings` (`_declared_relation_rows`), so the
    #    two halves of one declaration cannot read different rows or report a
    #    degradation differently.
    for rel in _declared_relation_rows(
            label, registry, caller="declared_mechanisms"):
        try:
            mechanism = rel.get("mechanism")
            # KEY PRESENCE, not nullness: an explicit `mechanism: null` is
            # PRESENT and is not a `str`, so it belongs to the arm the
            # docstring promises to log; only a row with no `mechanism` key
            # at all (the old-format shape) legitimately declares nothing.
            if "mechanism" in rel and not _usable(mechanism):
                # Present-but-unusable, as opposed to ABSENT: a row that
                # names a mechanism just said something, and dropping it
                # unread is the silent disable the docstring rules out. The
                # key carries the label AND the value, so a second, DIFFERENT
                # bad declaration is not suppressed by the first.
                _warn_packs_once(
                    ("declared-mechanisms", "row-mechanism", label_key,
                     _key_text(mechanism)),
                    "declared_mechanisms: the pack relation %s declares a "
                    "mechanism this walk cannot use (%s: %s) — that "
                    "declaration is SKIPPED for this write",
                    label_key, type(mechanism).__name__,
                    _key_text(mechanism))
                continue
            _add(mechanism,
                 f"the pack relation '{_safe_text(label)}' "
                 f"({rel.get('pack') or 'pack'})")
        except Exception as exc:  # noqa: BLE001, RUF100 — warn-only, per row
            _warn_packs_once(
                ("declared-mechanisms", "row", label_key,
                 type(rel).__name__, type(exc).__name__),
                "declared_mechanisms: skipped an unreadable pack relation row "
                "for %s (%s: %s)", label_key, type(exc).__name__,
                _key_text(exc))

    # 2. the declared MEANING — the Layer-2 word, whether it arrived as
    #    `semantics` or (pre-#7852 spelling) as the `label` itself. Both are
    #    canonicalized, so a retired word cannot mean two different things
    #    depending on which parameter carried it.
    def _canonical(word: object) -> str | None:
        # The canonicalisation HOME is module level (`_canonical_meaning`): the
        # MEANING accessor canonicalises through the same transition table, and
        # a second copy of it here is the re-derivation this module's own
        # docstring forbids.
        return _canonical_meaning(word, caller="declared_mechanisms")

    semantics_c = _canonical(semantics)
    label_c = _canonical(label)
    if semantics_c in SEMANTICS_MECHANISMS:
        retired = ("" if semantics_c == semantics
                   else f" (retired → '{_safe_text(semantics_c)}')")
        _add(SEMANTICS_MECHANISMS[semantics_c],
             f"the semantics '{_safe_text(semantics)}'{retired}")
    if label_c in SEMANTICS_MECHANISMS and label_c != semantics_c:
        retired = "" if label_c == label else f" (retired → '{_safe_text(label_c)}')"
        _add(SEMANTICS_MECHANISMS[label_c],
             f"the label '{_safe_text(label)}' (a Layer-2 meaning){retired}")

    return found


def declared_meanings(
    *,
    label: str | None = None,
    registry: object | _Unset | None = _UNSET,
) -> list[tuple[str, str]]:
    """The MEANING(s) a relation write's own PACK DECLARATION fixes (#11548).

    The Layer-2 half of the triple (#7852: mechanism + semantics + direction)
    whose mechanism half :func:`declared_mechanisms` answers. The pack relation
    row IS the declaration: ``predicate: partOf`` with ``semantics: hasPart``
    fixes what that verb MEANS, and the meaning is what ONTOLOGY §8's direction
    table is keyed on (:data:`SEMANTICS_DIRECTIONS`) — so a leg that consumes the
    row's mechanism but not its meaning stores an edge whose direction
    contradicts the declaration that licensed the write. That is not a cosmetic
    gap: the row is invisible to the leg's own direction lookup, so a declared
    ``<->`` (``hasPart``) or ``-`` (``related``/``transacts``) meaning is written
    as a one-way edge and EP propagates belief the ruling denies.

    Returns ``[(meaning, human-readable source), …]`` — the row's own
    ``semantics`` CANONICALIZED through :data:`SEMANTICS_TRANSITION` (a retired
    spelling such as ``funds`` collapses onto ``transacts``, ``opposes`` onto
    ``mutuallyExclusive``), then filtered to :data:`SEMANTICS_VALUES`: a word
    outside the closed vocabulary declares no meaning any reader here can rule
    on, and pack load already names it. Empty means the row declares NO meaning
    — never "the meaning is unknown", a state no row can be in.

    Matched on the PREDICATE only, deliberately and for the same reason
    :func:`declared_mechanisms` is: the pack's declaration is the authority on
    what its own verb means, and a row that merely shares a meaning with it is a
    DIFFERENT relation. ⛔ A kind-keyed lookup was considered and REJECTED, and
    the reason is a failure mode, not convenience: pack kinds are spelled through
    their own resolvers (``core:`` prefixes, cross-pack references), so an exact
    ``(fromKind, toKind)`` match that misses an alias would find no declaration
    and silently fall back to the one-way default — trading a hypothetical
    ambiguity for a real wrong direction. Measured on the shipped catalog
    (``_get_registry().list_relations()``), several predicates are declared more
    than once (``addresses`` among them), and the exact multiplicities are NOT
    restated here — they move with every pack declaration; re-derive them from
    ``_get_registry().list_relations()`` (the graded live declared population is
    ``docs/evidence/11083/pack-relation-census.json``, and the shape pins are in
    ``tests/test_11656_endpoint_kind_binding_scope.py``). ⛔ The residual this
    lookup does NOT resolve is named rather than denied: a predicate whose
    sibling rows diverge in sense or direction is answered by whichever row
    resolves first, so giving ONE ``addresses`` row a different sense applies it
    to ALL ``addresses`` rows. (An earlier
    version of this paragraph claimed the case did not exist at all and named
    ``assignedTo`` as a row that could never reach the direct writer; both were
    false against the shipped manifests — it carries ``mechanism: IMPL`` and
    ``semantics: managedBy`` and its write path is ``('operator',)`` — #11548
    review cycle 2.)

    The row walk, its degradation arms and their logging are SHARED with
    :func:`declared_mechanisms` (:func:`_declared_relation_rows`), and so is the
    canonicalisation (:func:`_canonical_meaning`) — the two halves of one
    declaration cannot drift apart, and a second transition table here is the
    re-derivation this module's docstring forbids.

    ⛔ NEVER raises: a registry that will not load, or a row this walk cannot
    read, degrades to what COULD be read (empty in the worst case) and is
    LOGGED. A direction chosen from a partial read is still a written edge; an
    exception here would abort a capture that was otherwise fine.
    """
    found: list[tuple[str, str]] = []
    label_key = _fact_repr(label)
    label_text = _fact_text(label)
    for rel in _declared_relation_rows(label, registry,
                                      caller="declared_meanings"):
        try:
            meaning = _canonical_meaning(rel.get("semantics"),
                                        caller="declared_meanings")
            if meaning is None or meaning not in SEMANTICS_VALUES:
                continue
            pair = (meaning,
                    f"the pack relation '{label_text}' "
                    f"({rel.get('pack') or 'pack'})")
            if pair not in found:
                found.append(pair)
        except Exception as exc:  # noqa: BLE001, RUF100 — warn-only, per row
            _warn_packs_once(
                ("declared-meanings", "row", label_key, type(rel).__name__,
                 type(exc).__name__),
                "declared_meanings: skipped an unreadable pack relation row "
                "for %s (%s: %s)", label_key, type(exc).__name__,
                _fact_repr(exc))
    return found


def declared_directions(
    *,
    label: str | None = None,
    registry: object | _Unset | None = _UNSET,
) -> list[tuple[str, str]]:
    """The DIRECTION(s) a relation write's own PACK DECLARATION records (#11548).

    The third leg of #7852's triple (mechanism + semantics + direction), and the
    one a write leg may not re-derive: :func:`effective_direction` is already
    THE per-row resolver — a DIFFERENTIATING declared token outranks the
    meaning, and the meaning is the fallback (indicator (c) of #11083, whose
    docstring states the rule this function exists to keep: *"the census and
    the writer cannot disagree about a row"*). So this function adds no rule of
    its own; it walks the SAME rows :func:`declared_mechanisms` and
    :func:`declared_meanings` walk (:func:`_declared_relation_rows`) and asks
    each one the resolver that the census already asks
    (``tools/pack_relation_census.py``'s ``effective_direction`` cell).

    ⛔ Why a leg needs it, measured: without it a writer that consumes the row's
    MEANING but not its own ``direction:`` writes the meaning's default on a row
    that declares the opposite — ``blocks`` (``packs/project-management``:
    ``semantics: dependsOn, direction: "<-"``) and ``holds``
    (``packs/venture``: ``mechanism: IMPL, direction: "<-"``) both landed ``->``,
    while the census reports ``<-`` for the same rows. EP then propagates belief
    the row exists to forbid — for ``holds`` it asserts *the company owns the
    investment* on a claim stating the reverse. ONTOLOGY §3.6 carries the sense
    per declaration and §8's ``ownedBy`` row says the declaration wins over the
    default, so this is the rule, not a refinement of it.

    Returns ``[(direction, human-readable source), …]``; empty means no row
    declares a RESOLVABLE direction (the three states ``None`` covers are named
    at :func:`effective_direction`). Matched on the PREDICATE only, for the
    reasons :func:`declared_meanings` records at length — the same lookup
    semantics, so the two halves of one declaration cannot diverge.

    ⛔ NEVER raises: a registry that will not load, or a row this walk cannot
    read, degrades to what COULD be read and is LOGGED (the shared walk's
    discipline). An exception here would abort a capture that was otherwise
    fine.
    """
    found: list[tuple[str, str]] = []
    label_key = _fact_repr(label)
    label_text = _fact_text(label)
    for rel in _declared_relation_rows(label, registry,
                                      caller="declared_directions"):
        try:
            direction = effective_direction(rel)
            if not direction:
                continue
            pair = (direction,
                    f"the pack relation '{label_text}' "
                    f"({rel.get('pack') or 'pack'})")
            if pair not in found:
                found.append(pair)
        except Exception as exc:  # noqa: BLE001, RUF100 — warn-only, per row
            _warn_packs_once(
                ("declared-directions", "row", label_key, type(rel).__name__,
                 type(exc).__name__),
                "declared_directions: skipped an unreadable pack relation row "
                "for %s (%s: %s)", label_key, type(exc).__name__,
                _fact_repr(exc))
    return found

# ── Manifest v3.1 (epic #909 §1.4/§1.5): extraction behaviour slots (#1026) ──
# Per-pack slots that let a pack shape extraction for its own domain while the
# engine stays pack-agnostic: the pack drives the extractor, the extractor holds
# no domain behaviour.
#
# ``entityCues`` is the DECLARATIVE slot — keyed by a KIND from the pack's
# vocabulary (its own, core, or a kind that resolves to exactly one other
# loaded pack), so a cue names a kind rather than a name pattern. SHAPE is
# checked per-manifest; RESOLUTION is checked across packs after load_all(),
# because a bare name is not decidable from one manifest alone.
VALID_EXTRACTION_KEYS = frozenset({
    "active", "sourceTypes", "enforcement",
    "entityCues", "relationTemplates", "valueGate", "promptFragments",
})

# ⛔ Refusals, named rather than left to the unknown-key rule.
# The design that motivated these two slots dropped artefacts at MINT by
# matching NAME PATTERNS. The owner ruling on #1026 chose the declarative slot
# instead: "keep the slot, as declared entity types only — the pack declares
# which kinds its artefacts are; no name patterns; nothing is dropped at mint."
# OVERRIDES: the common pack-filtering default (pattern-based exclusion at
# ingestion) — we drop nothing at mint; the pack declares kinds, and the value
# gate judges utterances.
# A pack author arriving with a vendor's pattern-filtering page is told WHY at
# the point of adoption, instead of being left to infer it from "unknown key".
REFUSED_EXTRACTION_KEYS = {
    "excludePatterns": (
        "name-pattern dropping is not part of v3.1 — the #1026 ruling is that "
        "nothing is dropped at mint; a pack declares its kinds instead "
        "(entityCues)"
    ),
    "entityPatterns": (
        "name-pattern dropping is not part of v3.1 — the #1026 ruling is that "
        "nothing is dropped at mint; a pack declares its kinds instead "
        "(entityCues)"
    ),
}

# Prompt-fragment budget (R6 §1.5 — "promptFragments token-capped").
# The count is a whitespace-word PROXY, not a tokenizer: this runs at manifest
# load, where no tokenizer is loaded, and the cap exists to stop a pack shipping
# a wall of prose into every value brief rather than to bound a real token
# budget. Deliberately generous — a fragment is one instruction snippet.
MAX_PROMPT_FRAGMENT_TOKENS = 120
MAX_PROMPT_FRAGMENTS_TOKENS = 600

# Character bounds ALONGSIDE the word proxy. The proxy counts whitespace
# tokens, so a whitespace-free blob of any size costs 1 — a minified payload or
# a long single-line code fragment would sail through both word caps. These
# bounds are what make the guard non-evadable by deleting the spaces.
MAX_PROMPT_FRAGMENT_CHARS = 4 * MAX_PROMPT_FRAGMENT_TOKENS
MAX_PROMPT_FRAGMENTS_CHARS = 4 * MAX_PROMPT_FRAGMENTS_TOKENS

#: `valueGate` keys the template documents. A mistyped gate key is silent dead
#: config of exactly the species the unknown-key rule exists to catch, so the
#: neighbouring slot's strictness is matched here.
VALID_VALUE_GATE_KEYS = frozenset({"keep", "drop"})


def prompt_token_proxy(text: str) -> int:
    """Whitespace-word count as a PROXY for a token count.

    Named "proxy" so no caller mistakes it for a token-accurate count. No
    tokenizer is loaded at manifest-load time, and the cap is a guard against a
    pack shipping a wall of prose into every brief it activates — not a budget
    that must be exact. Pair it with a CHARACTER bound (see
    ``MAX_PROMPT_FRAGMENT_CHARS``): a word count alone is evaded by removing
    the spaces.
    """
    return len(text.split())


def _as_map(value: Any) -> dict:
    """``value`` as a dict, else ``{}`` — never raises on a malformed section.

    Validation reports the shape error; normalization must still return the
    documented default shape, so a caller reading ``extraction`` never meets a
    non-dict where the manifest documents a map.
    """
    return dict(value) if isinstance(value, dict) else {}


def _as_list(value: Any) -> list:
    """``value`` as a list, else ``[]`` — never raises, never splits a string.

    ``list("abc")`` would silently become ``['a','b','c']``: the isinstance
    guard keeps malformed input visible as the shape error validation already
    reports for it, instead of manufacturing data the manifest never expressed.
    """
    return list(value) if isinstance(value, list) else []


def _kind_ref_shape_error(ref: Any) -> str | None:
    """Why ``ref`` is not a well-formed kind reference, else ``None``.

    SHAPE ONLY — deliberately not a resolution check. Whether a reference
    RESOLVES is a cross-pack question (a bare name may belong to exactly one
    other loaded pack), so it is decided by ``_validate_cross_pack_refs`` once
    every pack is loaded — the same division ``relations`` already uses, and
    the reason an unknown BARE name must NOT be rejected here.

    What it catches is the MALFORMATION itself. ``_resolve_kind_ref`` would
    report ``":kind"``, ``"ns:"`` and ``"a:b:c"`` only as the generic "does
    not resolve to any known kind", which does not say what is wrong with them;
    this check names it, at the per-manifest layer that drops the pack first.
    """
    if not isinstance(ref, str) or not ref.strip():
        return "must be a non-empty string"
    if ":" in ref:
        ns, _, kind = ref.partition(":")
        if not ns.strip() or not kind.strip() or ":" in kind:
            return "is not a well-formed 'namespace:kind' reference"
    return None


# ── Pack data model ───────────────────────────────────────────────────────

@dataclasses.dataclass
class PackManifest:
    """Parsed manifest for one expansion pack."""
    namespace: str
    name: str
    version: str
    tier: str
    description: str
    path: Path

    # Ontology
    object_kinds: list[str] = dataclasses.field(default_factory=list)
    subject_kinds: list[str] = dataclasses.field(default_factory=list)
    event_kinds: list[str] = dataclasses.field(default_factory=list)
    point_kinds: list[str] = dataclasses.field(default_factory=list)
    document_kinds: list[str] = dataclasses.field(default_factory=list)
    source_kinds: list[str] = dataclasses.field(default_factory=list)
    action_kinds: list[str] = dataclasses.field(default_factory=list)
    relations: list[dict] = dataclasses.field(default_factory=list)
    #: #14924 — the pack's DECLARED business-logic constraints (sum bounds, capacity,
    #: exclusivity). Kept beside `relations` because a constraint is a statement about
    #: the pack's own kinds; read by `tortoise.declared_constraints`, the ONE reader.
    #: An empty list means "this pack declares none" — never "constraints are off".
    constraints: list[dict] = dataclasses.field(default_factory=list)

    # Manifest v3 (R6 §3.1): per-kind extractor metadata, keyed by pack-local
    # kind name. Allowed value keys: description, synonyms, examples,
    # nearMisses, extractable, storeAs, enforcement, statuses, folds,
    # pipeline (#2792), values (#2818 — the per-kind value-field declaration;
    # vocabulary + shape rules in ``tortoise/pack_values.py``).
    kind_defs: dict[str, dict] = dataclasses.field(default_factory=dict)

    # Phase 3 (#15783): optional native SKOS ``ontology.concepts:`` declarations.
    concepts: list[dict] | dict | None = None

    # Manifest v3 (R6 §3.2): first-class business-logic chains.
    # [{id, name?, description?, steps[], enforcement?, edges?}]
    chains: list[dict] = dataclasses.field(default_factory=list)

    # Per-kind write guards (#12060) — OPTIONAL, sibling to kindDefs / relations /
    # chains. `[{kind, layer, onConfusion: [{when, pattern, redirect, fallback,
    # reason, fromKinds?, fromLayers?, linkPredicate?}]}]`.
    #
    # Carried here (not merely validated) because the WRITE path reads it:
    # `tortoise.kind_guards` compiles this block into redirections for a write
    # whose name matches a declared confusion. Absent means "no redirects" —
    # exactly today's behaviour, which is why third-party packs may omit it.
    # `packs/_template/` ships a worked example so a new pack starts with the
    # shape. The rules (target closure / required core fallback) are enforced in
    # `_validate` — at INSTALL, never at write (R3).
    guards: list[dict] = dataclasses.field(default_factory=list)

    # The pack's DECLARED business hierarchy: [{path: 'Theme → Epic', type: hasPart}].
    #
    # ⛔ Carried, not just validated (#11001). `_validate` has shape-checked this
    # list since R6, and until #11001 the parsed value was DROPPED here — the
    # declaration reached no producer, so `hierarchies` was config that could not
    # change the graph. The read is `tortoise.pack_hierarchy.declared_hierarchy`,
    # which resolves each entry to a namespaced (from_kind, predicate, to_kind)
    # and binds it to a write path from `relation_write_paths`. Nothing infers a
    # hierarchy that is not written here.
    hierarchies: list[dict] = dataclasses.field(default_factory=list)

    # Manifest v3 (R6 §3.4): extraction activation + enforcement config,
    # normalized — always present with defaults (backward compat: absent in
    # v2 manifests → active: true, sourceTypes: [], enforcement default warn).
    extraction: dict = dataclasses.field(
        default_factory=lambda: {
            "active": True,
            "sourceTypes": [],
            "enforcement": {
                "default": "warn",
                "kinds": {},
                "relations": {},
                "chains": {},
            },
            # v3.1 slots (#1026): present here too, so a manifest constructed
            # directly (tests, tooling) has the SAME shape _normalize_extraction
            # produces — a consumer indexing a slot must not KeyError on one of
            # the two paths. Pinned by test_dataclass_default_matches_normalize.
            "entityCues": {},
            "relationTemplates": [],
            "valueGate": {},
            "promptFragments": [],
        }
    )

    # Subclass declarations: {kind: parent_kind} — e.g., {"epic": "Project"}
    # Parent must exist in core CANONICAL_OBJECT_KINDS or another pack's kinds.
    kind_subclasses: dict[str, str] = dataclasses.field(default_factory=dict)

    # Equivalence declarations: {kind: [other_ns:kind, ...]} — e.g., {"issue": ["pm:issue"]}
    # Means "this pack's 'issue' is the same concept as 'pm:issue'."
    # Bidirectional: the registry makes it symmetric at query time.
    kind_equivalences: dict[str, list[str]] = dataclasses.field(default_factory=dict)

    # Relations: edge schema declarations
    # New format (preferred): {predicate, fromKind, toKind, mechanism, cardinality?}
    #   - predicate: domain verb — "addresses", "competesWith", "implements"
    #   - fromKind/toKind: specific pack kinds — "product-strategy:feature"
    #   - mechanism: IMPL or NAND — epistemic mechanism
    #   - cardinality: optional (one_to_one, one_to_many, many_to_one, many_to_many)
    # Old format (compat): {predicate, from, to, cardinality?}
    #   - from/to: entity types — "Object", "Subject"

    # Connectors
    connectors: list[dict] = dataclasses.field(default_factory=list)

    # Tools
    tools: list[dict] = dataclasses.field(default_factory=list)

    # Dependencies
    depends_on: list[str] = dataclasses.field(default_factory=list)

    # ── Manifest v3 read-side helpers (consumed by the value-brief compiler) ──

    def is_extractable(self, kind: str) -> bool:
        """kindDefs[].extractable — default True (R6 §3.1)."""
        kd = self.kind_defs.get(kind, {})
        if isinstance(kd, dict) and "extractable" in kd:
            return bool(kd["extractable"])
        return True

    def relation_is_extractable(self, rel: dict) -> bool:
        """relations[].extractable — default False (R6 §3.3)."""
        return bool(rel.get("extractable", False))

    def store_as(self, kind: str) -> str:
        """Resolved storeAs for a pack-local kind (R6 §3.1).

        Explicit kindDefs[].storeAs wins; otherwise inferred from list
        placement: pointKinds → claim (decision/vision/strategy/plan/goal/
        target/humanApproval → decision), objectKinds/documentKinds → entity,
        eventKinds → event.
        """
        kd = self.kind_defs.get(kind, {})
        if isinstance(kd, dict) and kd.get("storeAs"):
            return kd["storeAs"]
        if kind in self.point_kinds:
            return "decision" if kind in DECISION_POINT_KINDS else "claim"
        if kind in self.event_kinds:
            return "event"
        if kind in self.document_kinds or kind in self.object_kinds:
            return "entity"
        return "claim"

    def enforcement_for(self, kind: str) -> str:
        """Kind-level enforcement resolution order (R6 §3.4):
        kindDefs[].enforcement → extraction.enforcement.kinds → default → warn."""
        kd = self.kind_defs.get(kind, {})
        if isinstance(kd, dict) and kd.get("enforcement"):
            return kd["enforcement"]
        kinds_cfg = self.extraction["enforcement"].get("kinds", {})
        if kind in kinds_cfg:
            return kinds_cfg[kind]
        return self.extraction["enforcement"].get("default", "warn")

    def enforcement_for_relation(self, predicate: str) -> str:
        """Relation-level enforcement: extraction.enforcement.relations → default → warn."""
        rel_cfg = self.extraction["enforcement"].get("relations", {})
        return rel_cfg.get(predicate, self.extraction["enforcement"].get("default", "warn"))

    def enforcement_for_chain(self, chain_id: str) -> str:
        """Chain-level enforcement: chain.enforcement → extraction.enforcement.chains
        → default → warn (R6 §3.2/§3.4)."""
        for chain in self.chains:
            if chain.get("id") == chain_id and chain.get("enforcement"):
                return chain["enforcement"]
        chains_cfg = self.extraction["enforcement"].get("chains", {})
        return chains_cfg.get(chain_id, self.extraction["enforcement"].get("default", "warn"))

    def is_active_for(self, source_type: str) -> bool:
        """§3.4 activation: active AND (sourceTypes empty or contains source_type)."""
        if not self.extraction.get("active", True):
            return False
        source_types = self.extraction.get("sourceTypes") or []
        return not source_types or source_type in source_types


# ── Registry ──────────────────────────────────────────────────────────────


def env_packs_dir_value() -> str:
    """Raw stripped ``TORTOISE_PACKS_DIR`` value ('' when unset/blank).

    Blank/whitespace is treated as unset (config.py precedent for
    ``TORTOISE_DB_PATH``) — a blank value must never resolve to the process
    CWD (``Path('') == Path('.')``).
    """
    return os.environ.get("TORTOISE_PACKS_DIR", "").strip()


def _has_loadable_manifests(d: Path) -> bool:
    """True when the dir holds at least one loadable pack manifest.

    Applies the SAME namespace skip rules as ``PackRegistry.load_all``
    (``_``/``.``-prefixed dirs are scaffolding — e.g. ``packs/_template/``)
    so the resolver's emptiness definition can never diverge from the
    loader's: a dir with only ``_template/manifest.yaml`` is EMPTY and must
    fall through, never resolve (the silent-empty G1 class).
    """
    return any(
        m.is_file()
        for child in d.glob("*")
        if not child.name.startswith(("_", "."))
        for m in child.glob("manifest.yaml")
    )


def env_packs_dir() -> Path | None:
    """Resolve the ``TORTOISE_PACKS_DIR`` env leg (#1930, epic #1891 WF-2).

    Returns the dir when set+valid (exists, is a directory, holds ≥1 loadable
    manifest). Returns ``None`` when unset/blank (no warning) or when set but
    missing / not-a-dir / empty (logged warning, warn-once per value — the
    caller falls back to ``default_packs_dir()``). A set-but-broken value
    must never silently resolve to an empty registry (G1 class): the warning
    is the operator's diagnostic; ``registry.errors`` (and the all-broken
    fallback in ``domain_loader._get_registry``) cover manifest-level
    failures.
    """
    val = env_packs_dir_value()
    if not val:
        return None
    env_dir = Path(val).expanduser()
    if not env_dir.exists():
        _warn_packs_once(
            ("env-dir", val, "missing"),
            "TORTOISE_PACKS_DIR=%r does not exist — falling back to the "
            "default pack catalog", val)
        return None
    if not env_dir.is_dir():
        _warn_packs_once(
            ("env-dir", val, "not-a-dir"),
            "TORTOISE_PACKS_DIR=%r is not a directory — falling back to the "
            "default pack catalog", val)
        return None
    if not _has_loadable_manifests(env_dir):
        _warn_packs_once(
            ("env-dir", val, "empty"),
            "TORTOISE_PACKS_DIR=%r contains no pack manifests — falling back "
            "to the default pack catalog", val)
        return None
    return env_dir


def default_packs_dir(*, _skip_env: bool = False) -> Path:
    """Resolve the default packs directory (env → packaged → repo root).

    The resolution order (epic #1891 plan §5, WF-2; #1930):

    0. ``TORTOISE_PACKS_DIR`` (env) — self-host custom pack directory, when
       set+valid (exists + holds ≥1 loadable manifest). Set-but-missing /
       not-a-dir / empty → warn-once + fall through (never silent empty).
    1. Packaged default — ``<package>/packs`` (``site-packages/tortoise/packs``
       on a wheel install, where package-data ships the catalog). Chosen ONLY
       when it actually contains loadable manifests (same skip rules as
       ``load_all`` — ``_template`` alone is not a catalog): the source tree's
       ``tortoise/packs/`` holds the discovery stub (no yamls), so in dev and
       in the Docker build context this leg falls through.
    2. Repo root — ``<package>/../packs`` (dev/editable installs, and the
       Docker image's ``COPY packs/ packs/`` at ``/app``).

    All registry consumers resolve the catalog through this single primitive
    (previously each hardcoded ``Path(__file__).parent.parent / "packs"`` —
    which on a wheel install resolves ``site-packages/packs`` → zero packs,
    the silent empty-registry defect G1, #1929).

    ``_skip_env`` is the internal escape hatch for the registry-level
    all-broken fallback (``domain_loader._get_registry``): it re-resolves the
    default chain WITHOUT the env leg after the env dir proved unusable. Pure
    kwarg — no env/global mutation, safe on concurrent callers.
    """
    if not _skip_env:
        env_dir = env_packs_dir()
        if env_dir is not None:
            return env_dir
    packaged = Path(__file__).resolve().parent / "packs"
    if _has_loadable_manifests(packaged):
        return packaged
    repo_root = Path(__file__).resolve().parent.parent / "packs"
    if packaged.is_dir() and not repo_root.exists():
        # A packaged layout that ships ZERO manifests (package-data /
        # MANIFEST.in regression) falls back to a nonexistent repo-root leg —
        # the silent empty-registry defect class (G1). Keep the fallback
        # (dev/Docker must not break) but say it out loud; the publish
        # smokes are the hard gate.
        _warn_packs_once(
            ("packaged-stub", str(packaged), str(repo_root)),
            "packaged packs dir %s contains no manifests and repo-root "
            "fallback %s does not exist — registry will load 0 packs",
            packaged, repo_root,
        )
    return repo_root


def shipped_catalog_namespaces(packs_dir: Path | str | None = None) -> frozenset[str]:
    """Namespaces declared by the packs in the resolved catalog (#2728).

    A tenant manifest or a scaffolded pack must not reuse one of these: the
    catalog already compiles that namespace into ``compile_value_brief`` and
    ``compile_kind_index_spec``, so a tenant pack with the same namespace
    would split one namespace's identity between two texts (#3419 review, the
    `venture` split-identity defect). Reads the resolved catalog dir
    (``TORTOISE_PACKS_DIR`` → packaged → repo root), skipping scaffolding dirs
    the same way ``PackRegistry.load_all`` does, and fails open to an empty
    set per unreadable manifest.
    """
    root = Path(packs_dir) if packs_dir else default_packs_dir()
    out: set[str] = set()
    try:
        manifests = sorted(root.glob("*/manifest.yaml"))
    except OSError:
        return frozenset()
    for manifest in manifests:
        if manifest.parent.name.startswith(("_", ".")):
            continue
        try:
            raw = yaml.safe_load(manifest.read_text(encoding="utf-8")) or {}
        except Exception:
            continue
        if isinstance(raw, dict):
            ns = str(raw.get("namespace") or "").strip()
            if ns:
                out.add(ns)
    return frozenset(out)


_SCHEME_TO_KIND_FIELD: dict[str, str] = {
    "core:objectTypes": "objectKinds",
    "core:subjectTypes": "subjectKinds",
    "core:pointTypes": "pointKinds",
    "core:eventTypes": "eventKinds",
    "core:sourceTypes": "sourceKinds",
    "core:documentGenres": "documentKinds",
}

_LEGACY_ONTOLOGY_KEYS: tuple[str, ...] = (
    "objectKinds",
    "subjectKinds",
    "pointKinds",
    "eventKinds",
    "documentKinds",
    "sourceKinds",
    "actionKinds",
    "subclassOf",
    "equivalentTo",
    "kindDefs",
)

_PROMOTED_CONCEPT_BEHAVIOR_KEYS: tuple[str, ...] = (
    "statuses",
    "folds",
    "pipeline",
    "values",
    "credibilityTier",
    "altitude",
    "extractable",
    "storeAs",
    "enforcement",
    "examples",
    "nearMisses",
)


def _iter_concepts_entries(
    raw_concepts: Any, ns: str,
):
    """Yield ``(key_slug, raw_slug, full_slug, scheme_slug, scheme_role, item)``."""
    entries: list[tuple[str | None, dict[str, Any]]] = []
    if isinstance(raw_concepts, list):
        for item in raw_concepts:
            if isinstance(item, dict):
                entries.append((None, item))
    elif isinstance(raw_concepts, dict):
        for k, v in raw_concepts.items():
            if isinstance(v, dict):
                entries.append((str(k), v))
            elif isinstance(v, list):
                scheme_hint = str(k).strip()
                if ":" not in scheme_hint:
                    scheme_hint = f"core:{scheme_hint}"
                for item in v:
                    if isinstance(item, dict):
                        enriched = dict(item)
                        if not any(sk in enriched for sk in ("scheme", "scheme_slug", "schemeSlug")):
                            enriched["scheme"] = scheme_hint
                        entries.append((None, enriched))
    for key_slug, item in entries:
        raw_slug = str(item.get("slug") or key_slug or "").strip()
        if not raw_slug:
            continue
        full_slug = raw_slug if ":" in raw_slug else f"{ns}:{raw_slug}"
        scheme_role = str(
            item.get("schemeRole") or item.get("scheme_role") or "kind"
        ).strip() or "kind"
        scheme_slug = str(
            item.get("scheme")
            or item.get("scheme_slug")
            or item.get("schemeSlug")
            or "core:objectTypes"
        ).strip()
        yield key_slug, raw_slug, full_slug, scheme_slug, scheme_role, item


_CORE_SEEDED_CONCEPT_FALLBACK: frozenset[str] = frozenset({
    "Object", "Subject", "Point", "Event", "Source", "Document",
    "budget", "spec", "research", "brief", "statement",
    "T0", "T1", "T2", "T3", "T4",
})


@functools.lru_cache(maxsize=1)
def _load_core_seeded_concept_names() -> frozenset[str]:
    from tortoise.skos_type_seeder import build_type_scheme_seed_events

    names: set[str] = set(CORE_KINDS) | set(CORE_ENTITY_TYPES)
    seeded_any = False
    for ev in build_type_scheme_seed_events(packs_dir=None):
        if isinstance(ev, dict) and ev.get("type") == "ConceptCreated":
            slug = str(ev.get("slug") or "")
            if slug.startswith("core:"):
                bare = slug.split(":", 1)[1]
                if bare:
                    names.add(bare)
                    seeded_any = True
    if not seeded_any:
        raise RuntimeError("skos_type_seeder returned no core ConceptCreated events")
    return frozenset(names)


def _core_seeded_concept_names() -> frozenset[str]:
    """Bare slugs of all core concepts seeded across the six core Type Schemes.

    Caches only a successful non-empty seeder load so a transient bootstrap or
    seeder error returns the fallback without poisoning later validations.
    """
    try:
        return _load_core_seeded_concept_names()
    except Exception:
        # Fallback if seeder cannot be imported or fails during early bootstrap.
        return frozenset(
            set(CORE_KINDS) | set(CORE_ENTITY_TYPES) | _CORE_SEEDED_CONCEPT_FALLBACK
        )


_core_seeded_concept_names.cache_clear = _load_core_seeded_concept_names.cache_clear  # type: ignore[attr-defined]
_core_seeded_concept_names.cache_info = _load_core_seeded_concept_names.cache_info  # type: ignore[attr-defined]


def normalize_concepts_ontology(ont: dict[str, Any], ns: str) -> dict[str, Any]:
    """Project unified ``ontology.concepts:`` into legacy axis/kindDefs views.

    Preserves full compatibility with downstream pack consumers
    (``kindDefs``, ``objectKinds``, ``eventKinds``, ``pointKinds``,
    ``documentKinds``, ``subjectKinds``, ``sourceKinds``, ``subclassOf``,
    ``equivalentTo``) without duplicating declarations in YAML (#15784).
    """
    out: dict[str, Any] = dict(ont)
    raw_concepts = ont.get("concepts")
    if not raw_concepts:
        return out

    for axis in (
        "objectKinds",
        "subjectKinds",
        "pointKinds",
        "eventKinds",
        "documentKinds",
        "sourceKinds",
        "actionKinds",
    ):
        existing = ont.get(axis)
        out[axis] = list(existing) if isinstance(existing, list) else []

    out["kindDefs"] = (
        {k: dict(v) if isinstance(v, dict) else v for k, v in ont["kindDefs"].items()}
        if isinstance(ont.get("kindDefs"), dict)
        else {}
    )
    out["subclassOf"] = (
        dict(ont["subclassOf"]) if isinstance(ont.get("subclassOf"), dict) else {}
    )
    out["equivalentTo"] = (
        {k: list(v) if isinstance(v, list) else v for k, v in ont["equivalentTo"].items()}
        if isinstance(ont.get("equivalentTo"), dict)
        else {}
    )

    canonical_object_parents = (
        CANONICAL_OBJECT_KINDS | CORE_ADDITIONAL_OBJECT_KINDS
    )

    for _ks, _raw_slug, full_slug, scheme_slug, scheme_role, item in _iter_concepts_entries(
        raw_concepts, ns
    ):
        c_ns, _, bare = full_slug.partition(":")
        is_core_customization = (c_ns == "core")
        if not bare or (not is_core_customization and c_ns != ns):
            continue

        # Topic-role concepts live exclusively in SKOS topic schemes and must
        # never emit legacy entity kind lists, kindDefs, subclassOf, or equivalentTo.
        if scheme_role != "kind":
            continue

        raw_bhv = item.get("behavior")
        behavior: dict[str, Any] = dict(raw_bhv) if isinstance(raw_bhv, dict) else {}
        for bk in _PROMOTED_CONCEPT_BEHAVIOR_KEYS:
            if bk in item and item[bk] is not None and bk not in behavior:
                behavior[bk] = item[bk]

        axis: str | None = None
        if not is_core_customization:
            axis = (
                "pointKinds"
                if behavior.get("storeAs") == "claim"
                else _SCHEME_TO_KIND_FIELD.get(scheme_slug)
            )
            if axis and bare not in out[axis]:
                out[axis].append(bare)

        defn = item.get("definition") or item.get("description")
        raw_alts = item.get("altLabels") or item.get("alt_labels") or []
        ns_alias_tails = {
            str(a).split(":", 1)[1].strip().lower()
            for a in (raw_alts if isinstance(raw_alts, list) else [])
            if isinstance(a, str) and ":" in a
        }
        kd_alts: list[str] = []
        if isinstance(raw_alts, list):
            for a in raw_alts:
                if not isinstance(a, str):
                    continue
                cleaned = a.strip()
                if not cleaned or ":" in cleaned:
                    continue
                low = cleaned.lower()
                if low == bare.lower():
                    continue
                if low in ns_alias_tails:
                    continue
                if cleaned not in kd_alts:
                    kd_alts.append(cleaned)

        kd_spec: dict[str, Any] = {}
        if isinstance(defn, str) and defn.strip():
            kd_spec["description"] = defn.strip()
        if kd_alts:
            kd_spec["synonyms"] = kd_alts
        for k, v in behavior.items():
            if k in VALID_KINDDEF_KEYS and v is not None:
                kd_spec.setdefault(k, v)

        if kd_spec and (not is_core_customization or bare in CORE_KINDS):
            existing_kd = out["kindDefs"].get(bare)
            if isinstance(existing_kd, dict):
                out["kindDefs"][bare] = {**kd_spec, **existing_kd}
            else:
                out["kindDefs"][bare] = kd_spec

        if not is_core_customization:
            # Legacy `subclassOf` only accepts canonical Object parents
            # (`CANONICAL_OBJECT_KINDS`); Subject/Event/Point/Document/Source
            # broader links are preserved natively in `ontology.concepts` and
            # seeded as SKOS `BROADER` edges.
            raw_broader = item.get("broader") or item.get("subclassOf") or []
            if isinstance(raw_broader, str):
                raw_broader = [raw_broader]
            if isinstance(raw_broader, list):
                for p in raw_broader:
                    if not isinstance(p, str) or not p.strip():
                        continue
                    p_str = p.strip()
                    p_bare = p_str.split(":", 1)[1] if p_str.startswith("core:") else p_str
                    if p_bare in canonical_object_parents and bare not in out["subclassOf"]:
                        out["subclassOf"][bare] = p_bare
                        break

            raw_exact = item.get("exactMatch") or []
            if isinstance(raw_exact, str):
                raw_exact = [raw_exact]
            if isinstance(raw_exact, list):
                eq_targets = [
                    str(t).strip() for t in raw_exact
                    if isinstance(t, str) and ":" in t and str(t).strip()
                ]
                if eq_targets:
                    bucket = out["equivalentTo"].setdefault(bare, [])
                    if isinstance(bucket, list):
                        for t in eq_targets:
                            if t not in bucket:
                                bucket.append(t)

    return out


class PackRegistry:
    """Catalog of all installed expansion packs.

    Usage:
        registry = PackRegistry(packs_dir)
        registry.load_all()
        print(registry.list_packs())
        print(registry.list_all_kinds())
    """

    def __init__(self, packs_dir: Path | str):
        # #2729: warnings collected during `_validate` (which runs before the
        # PackManifest exists) and published in `load_all`. Reset per load.
        self._pending_lifecycle_warnings: dict[str, list[str]] = {}
        self.packs_dir = Path(packs_dir)
        self.packs: dict[str, PackManifest] = {}
        self.errors: dict[str, list[str]] = {}  # namespace → error messages
        # #2781: namespace → UNRESOLVED EXTERNAL REFERENCE messages. Distinct
        # from `errors` on purpose: an error isolates the pack (its manifest is
        # unusable), while an unresolved reference is a MISSING PEER — the
        # pack's own manifest is valid and it stays loaded, so one absent pack
        # cannot cascade through the catalog. Named "unresolved_refs" rather
        # than "warnings" because the hosted install path reads it as a
        # FAIL-CLOSED refusal (see pack_manifest_store.validate_manifest).
        self.unresolved_refs: dict[str, list[str]] = {}
        # #2729: namespace → NON-BLOCKING lifecycle declarations. A pack whose
        # declared `statuses` reuses a word from the shared/connector
        # vocabulary loads (the kind owns its own state — see
        # `status_folds.SHARED_CONNECTOR_STATUS_WORDS`), but the overlap must
        # be visible rather than silent. Errors (unknown fold status, orphan
        # fold event, malformed lists) still isolate the pack via `errors`.
        self.lifecycle_warnings: dict[str, list[str]] = {}
        # #2729: lazily compiled `StatusFoldIndex` (invalidated on reload).
        self._status_fold_index = None
        # #15783: lazily hydrated SKOS `ConceptCache` (invalidated on reload).
        self._concept_cache = None
        # #1930: set by domain_loader._get_registry when the TORTOISE_PACKS_DIR
        # leg was unusable (0 valid packs / load failure) and the registry
        # fell back to the default catalog — a queryable diagnostic for ops.
        self.fallback_note: str | None = None

    # ── Load ──────────────────────────────────────────────────────────

    def load_all(self) -> int:
        """Load all packs/*/manifest.yaml. Returns count of successfully loaded packs.

        Per-pack load isolation (R-16, epic #909): a manifest that fails
        validation fails THAT pack only — the registry keeps loading every
        other pack, and any pack with a recorded error (load-time or
        cross-pack) is excluded from self.packs so the compiled vocabulary
        (expansions, brief, register_kinds) only ever sees healthy packs.
        Errors remain queryable via self.errors.

        #2781 — a MISSING PEER is not a broken manifest, and it no longer
        cascades. Two buckets, deliberately separated:

          * ``self.errors``      — the manifest is unusable (schema/cross-pack
                                   typo). The pack is ISOLATED (removed from
                                   ``self.packs``).
          * ``self.unresolved_refs`` — the pack's own manifest is valid but a
                                   reference (or a declared ``depends_on``)
                                   names a pack that is not loaded. The pack
                                   STAYS loaded; the reference simply matches
                                   nothing, and the diagnostic names the
                                   missing pack. Availability over strictness:
                                   one absent pack must not take down the
                                   catalog (before #2781, dropping `pm` also
                                   dropped `dev` and `product-strategy`).

        The hosted INSTALL path is the fail-closed half of the same contract:
        ``pack_manifest_store.validate_manifest`` refuses an install whose refs
        or declared dependencies cannot be satisfied by the tenant's installed
        set (see ``_missing_pack_explanation`` for the exact clause split).
        """
        if not self.packs_dir.exists():
            return 0
        # Reset state up front (review P1, PR #978): a re-entry previously
        # accumulated stale errors and the isolation drop loop wiped every
        # pack that had ANY recorded error — including errors from an earlier
        # call. Reload must be idempotent.
        self.packs = {}
        self.errors = {}
        self.unresolved_refs = {}
        self.lifecycle_warnings = {}
        self.guard_warnings: dict[str, list[str]] = {}
        self._pending_lifecycle_warnings = {}
        self._status_fold_index = None
        self._concept_cache = None
        count = 0
        for manifest_path in sorted(self.packs_dir.glob("*/manifest.yaml")):
            ns = manifest_path.parent.name
            if ns.startswith("_") or ns.startswith("."):
                continue  # skip _template, hidden dirs
            try:
                manifest = self._load_one(manifest_path)
                if manifest.namespace in self.packs:
                    self.errors[ns] = [f"duplicate namespace: {manifest.namespace}"]
                    continue
                self.packs[manifest.namespace] = manifest
                count += 1
            except Exception as e:
                self.errors[ns] = [str(e)]
        self._validate_cross_pack_refs()
        # R-16 isolation: drop packs that failed cross-pack validation so the
        # compiled registry only contains healthy packs.
        for ns in [ns for ns, pack in self.packs.items() if ns in self.errors]:
            del self.packs[ns]
            count -= 1
        # Fixpoint (review P2, PR #978): a pack whose cross-pack references
        # pointed at a now-dropped pack must also be excluded — re-validate
        # against the surviving set so the compiled vocabulary never carries
        # dangling references.
        if self.errors:
            self._validate_cross_pack_refs()
            for ns in [ns for ns, pack in self.packs.items() if ns in self.errors]:
                del self.packs[ns]
                count -= 1
        # #2729: publish the non-blocking lifecycle warnings for SURVIVING
        # packs only (a pack isolated for a hard error has its warnings
        # dropped with it). `_pending_lifecycle_warnings` is the channel
        # `_validate` writes into — the PackManifest does not exist yet at
        # validation time.
        self.lifecycle_warnings = {
            ns: list(msgs)
            for ns, msgs in self._pending_lifecycle_warnings.items()
            if ns in self.packs
        }
        # #2729 review P2: a bare object-kind name a lifecycle is declared for
        # by more than one pack is ambiguous at the fold — the index matches
        # the bare spelling for BOTH packs (`kind_forms_for`) and the last
        # declaring pack wins. Record it on the same non-blocking channel: a
        # namespaced Object is never ambiguous, so this is a warning rather
        # than a pack-isolating error.
        for bare, owners in bare_lifecycle_kind_collisions(self.packs).items():
            for ns in owners:
                co_claimants = [o for o in owners if o != ns]
                self.lifecycle_warnings.setdefault(ns, []).append(
                    f"object kind '{bare}' is declared with a lifecycle by "
                    f"multiple packs ({', '.join(owners)}) — a BARE-spelled "
                    f"`objectKind` cannot be attributed to one of them, so "
                    f"the fold applies the last declaring pack's rule "
                    f"(co-claiming pack(s): {', '.join(co_claimants)}; use the "
                    f"namespaced spelling or declare the lifecycle in one "
                    f"pack)"
                )
        if self.lifecycle_warnings:
            _warn_packs_once(
                ("lifecycle-vocabulary", str(self.packs_dir),
                 tuple(sorted((ns, tuple(msgs))
                              for ns, msgs in self.lifecycle_warnings.items()))),
                "pack registry %s: %d pack(s) carry a non-blocking lifecycle "
                "declaration note — a `statuses` word shared with the connector "
                "vocabulary, or a bare object kind claimed by more than one "
                "pack (see registry.lifecycle_warnings): %s",
                self.packs_dir, len(self.lifecycle_warnings),
                "; ".join(f"{ns}: {msgs[0]}"
                          for ns, msgs in sorted(self.lifecycle_warnings.items())),
            )
        self._build_kind_expansions()
        # #1930 (epic #1891 WF-2 / E2E-2): a pack isolated by R-16 must never
        # be silent — every consumer surfaces the startup warning (registry.errors
        # stays the supplementary diagnostic). Warn-once per (dir, error-set)
        # signature so repeated loads of the same broken dir do not spam.
        if self.errors:
            _warn_packs_once(
                ("load-errors", str(self.packs_dir), tuple(sorted(self.errors))),
                "pack registry %s: %d pack(s) failed validation and were "
                "isolated (see registry.errors): %s",
                self.packs_dir, len(self.errors), ", ".join(sorted(self.errors)),
            )
        # #2781: an unresolved cross-pack reference must never be silent — but
        # it must not take the pack down either. Warn-once per (dir, message
        # set) so a repeated load of the same degraded dir does not spam.
        if self.unresolved_refs:
            _warn_packs_once(
                ("unresolved-refs", str(self.packs_dir),
                 tuple(sorted((ns, tuple(msgs))
                              for ns, msgs in self.unresolved_refs.items()))),
                "pack registry %s: %d pack(s) loaded with UNRESOLVED cross-pack "
                "references — the packs stay loaded; install the named pack(s) "
                "or declare them in depends_on (see registry.unresolved_refs): "
                "%s",
                self.packs_dir, len(self.unresolved_refs),
                "; ".join(
                    f"{ns}: {msgs[0]}"
                    for ns, msgs in sorted(self.unresolved_refs.items())),
            )
        return count

    @property
    def concept_cache(self):
        """#15783: compiled SKOS ``ConceptCache`` for Core + loaded packs."""
        if self._concept_cache is None:
            from tortoise.skos_type_seeder import seed_concept_cache

            self._concept_cache = seed_concept_cache(
                self.packs,
                apply_shipped_rulings=True,
            )
        return self._concept_cache

    def effective_altitude(self, kind: str | None) -> str | None:
        """Resolve effective SKOS ``behavior.altitude`` for *kind* (#10061 / #16667)."""
        return self.concept_cache.resolve_altitude(kind)

    def kind_altitudes(self) -> dict[str, str]:
        """Return ``{concept_slug: altitude}`` for all live kind concepts with an altitude."""
        cache = self.concept_cache
        out: dict[str, str] = {}
        for rec in cache._concepts.values():
            if rec.scheme_role != "kind" or rec.status != "live":
                continue
            alt = cache.effective_altitude(rec.id)
            if alt is not None:
                out[rec.slug] = alt
        return out

    @property
    def status_fold_index(self) -> StatusFoldIndex:
        """#2729: the compiled pack-declared ``event kind → status`` surface.

        Lazily built from the loaded (R-16-filtered) packs and cached on the
        registry; ``load_all`` resets the cache. Consumed by the projection's
        Object-status fold (``projection/entities.py::_fold_object_status``) —
        the ONE reader, so live writes and rebuild replay compile the same
        index from the same pack set.
        """
        if self._status_fold_index is None:
            self._status_fold_index = build_status_fold_index(
                self.packs, concept_cache=self.concept_cache,
            )
        return self._status_fold_index

    def _load_one(self, path: Path) -> PackManifest:
        raw = load_pack_yaml(path.read_text()) or {}
        errors = self._validate(raw)
        if errors:
            raise ValueError(f"Invalid manifest: {'; '.join(errors)}")

        ont_raw = raw.get("ontology", {})
        ns = raw["namespace"]
        if isinstance(ont_raw, dict) and not ont_raw.get("concepts"):
            legacy_used = [k for k in _LEGACY_ONTOLOGY_KEYS if ont_raw.get(k)]
            if legacy_used:
                _warn_packs_once(
                    ("legacy-pack-manifest-deprecated", ns),
                    "Pack '%s' uses deprecated legacy ontology keys (%s) without "
                    "ontology.concepts; migrate to unified ontology.concepts (#15784; "
                    "legacy YAML kept compatible for backup/restore #1936)",
                    ns, ", ".join(legacy_used),
                )
        ont = normalize_concepts_ontology(ont_raw, ns) if isinstance(ont_raw, dict) else {}
        return PackManifest(
            namespace=ns,
            name=raw["name"],
            version=raw.get("version", "0.1.0"),
            tier=raw.get("tier", "free"),
            description=raw.get("description", ""),
            path=path.parent,
            object_kinds=ont.get("objectKinds", []) or [],
            subject_kinds=ont.get("subjectKinds", []) or [],
            event_kinds=ont.get("eventKinds", []) or [],
            point_kinds=ont.get("pointKinds", []) or [],
            document_kinds=ont.get("documentKinds", []) or [],
            source_kinds=ont.get("sourceKinds", []) or [],
            action_kinds=ont.get("actionKinds", []) or [],
            relations=ont.get("relations", []),
            constraints=ont.get("constraints", []) or [],
            kind_defs=ont.get("kindDefs", {}),
            concepts=ont_raw.get("concepts") if isinstance(ont_raw, dict) else None,
            chains=ont.get("chains", []),
            guards=ont.get("guards", []) or [],
            hierarchies=ont.get("hierarchies", []),
            extraction=self._normalize_extraction(raw.get("extraction")),
            kind_subclasses=ont.get("subclassOf", {}),
            kind_equivalences=ont.get("equivalentTo", {}),
            connectors=raw.get("connectors", []),
            tools=raw.get("tools", []),
            depends_on=raw.get("depends_on", []),
        )

    @staticmethod
    def _normalize_extraction(ext: Any) -> dict:
        """Normalize the extraction section to its default shape (R6 §3.4).

        Absent in v2 manifests → active: true, no sourceTypes, warn default.
        """
        ext = ext if isinstance(ext, dict) else {}
        enforcement = _as_map(ext.get("enforcement"))
        return {
            "active": ext.get("active", True),
            "sourceTypes": _as_list(ext.get("sourceTypes")),
            "enforcement": {
                "default": enforcement.get("default", "warn"),
                "kinds": _as_map(enforcement.get("kinds")),
                "relations": _as_map(enforcement.get("relations")),
                "chains": _as_map(enforcement.get("chains")),
            },
            # v3.1 slots (#1026 §1.4). Empty when absent, so a v3 manifest
            # normalizes to the documented shape unchanged (additive, backward
            # compatible).
            "entityCues": {
                kind: _as_list(cues)
                for kind, cues in _as_map(ext.get("entityCues")).items()
            },
            "relationTemplates": _as_list(ext.get("relationTemplates")),
            "valueGate": _as_map(ext.get("valueGate")),
            "promptFragments": _as_list(ext.get("promptFragments")),
        }

    # ── Validate ───────────────────────────────────────────────────────

    def _validate(self, raw: dict) -> list[str]:
        errors: list[str] = []

        # Required top-level fields
        if not raw.get("namespace"):
            errors.append("missing required field: namespace")
        if not raw.get("name"):
            errors.append("missing required field: name")

        ns = raw.get("namespace", "")

        # Namespace format: no colons (would corrupt kind prefixing) and no
        # whitespace — `_validate` composes the kind form as `f"{ns}:{kind}"`,
        # so a space in the namespace produces exactly the whitespace-bearing
        # kind form the #2786 shape check refuses on the kind side. The hosted
        # path already rejects it (`pack_manifest_store._safe_namespace`); the
        # filesystem/`TORTOISE_PACKS_DIR` path did not.
        if ns and ":" in ns:
            errors.append("namespace must not contain ':'")
        if ns and any(ch.isspace() for ch in ns):
            errors.append("namespace must not contain whitespace")

        ont_raw = raw.get("ontology", {})
        # ⛔ A MALFORMED `ontology` OR MEMBER NAMES THE FIELD (round-13 review P3,
        # measured): `objectKinds:` null surfaced `"'NoneType' object is not
        # iterable"` and `relations: nope` surfaced `"'str' object has no
        # attribute 'get'"` — a stack trace with a status code, on the CLI gate
        # the guide tells authors to trust. The hosted pre-check had grown its own
        # duplicate of these checks; the duplication is gone and this is the ONE
        # place that refuses them, so the two surfaces cannot word it differently.
        if not isinstance(ont_raw, dict):
            errors.append(
                "ontology must be a mapping (extends / concepts / objectKinds / "
                f"documentKinds / guards / …) — got {type(ont_raw).__name__}")
            return errors
        if "concepts" in ont_raw and ont_raw["concepts"] is not None:
            _concepts_val = ont_raw["concepts"]
            if not isinstance(_concepts_val, (list, dict)):
                errors.append("ontology.concepts must be a list or mapping — got "
                              f"{type(_concepts_val).__name__}")
            else:
                errors.extend(self._validate_concepts(ont_raw["concepts"], ns))
        ont = normalize_concepts_ontology(ont_raw, ns) if not errors else ont_raw
        # ⛔ #14924 — a declared business-logic constraint is REFUSED here when it is
        # malformed, rather than skipped at read time. A pack whose constraint does
        # not load would otherwise look enforced while nothing checked it, which is
        # strictly worse than declaring nothing at all.
        _constraint_rows = ont.get("constraints")
        if _constraint_rows is not None:
            if not isinstance(_constraint_rows, (list, tuple)):
                errors.append(
                    "ontology.constraints must be a list — got "
                    f"{type(_constraint_rows).__name__}")
            else:
                from .declared_constraints import validate_constraint_rows

                _declared_kinds = {
                    str(_k).strip()
                    for _axis in (*KIND_FIELDS, "subjectKinds", "sourceKinds")
                    for _k in (ont.get(_axis) or ())
                    if isinstance(_k, str) and _k.strip()}
                errors.extend(validate_constraint_rows(
                    _constraint_rows, ns or "<pack>", declared_kinds=_declared_kinds))
        for _kf in KIND_FIELDS:
            if _kf in ont and not isinstance(ont[_kf], list):
                errors.append(f"ontology.{_kf} must be a list — got "
                              f"{type(ont[_kf]).__name__}")
        for _kf in ("relations", "chains", "hierarchies"):
            if _kf in ont and not isinstance(ont[_kf], list):
                errors.append(f"ontology.{_kf} must be a list — got "
                              f"{type(ont[_kf]).__name__}")
        for _kf in ("kindDefs", "subclassOf", "equivalentTo"):
            if _kf in ont and not isinstance(ont[_kf], dict):
                errors.append(f"ontology.{_kf} must be a mapping — got "
                              f"{type(ont[_kf]).__name__}")
        if "concepts" in ont and ont["concepts"] is not None:
            _concepts_val = ont["concepts"]
            if not isinstance(_concepts_val, (list, dict)):
                errors.append("ontology.concepts must be a list or mapping — got "
                              f"{type(_concepts_val).__name__}")
        # ⛔ AND THE ELEMENTS, one level below the container (round-13 review P3,
        # measured): `relations: [1]` passed the list arm and then surfaced
        # `"'int' object has no attribute 'get'"` from the loop below — the exact
        # stack-trace-with-a-status-code the block above exists to close, on the
        # surface the guide tells authors to trust. `chains`/`hierarchies`/
        # `kindDefs` already name their element/key defects; `relations` was the
        # single hole.
        _rels = ont.get("relations")
        if isinstance(_rels, list):
            for _i, _rel in enumerate(_rels):
                if not isinstance(_rel, dict):
                    errors.append(f"ontology.relations[{_i}]: expected a "
                                  f"mapping, got {type(_rel).__name__}")
        if errors:
            return errors

        # Collect all pack-declared kinds (used by relation + subclassOf +
        # kindDefs + extraction validation). Empty when ontology is absent.
        all_pack_kinds: set[str] = set()
        seen_chain_ids: set[str] = set()
        # names an axis declared but REFUSED as invalid (see the element loop);
        # consumed by the relation self-reference message below.
        _refused_axis_names: set[str] = set()

        # Validate ontology section
        if ont:
            # extends: core is a marker — no actual 'core' manifest file exists.
            # Kind declarations are validated against every canonical category
            # (``canonical_kind_axes``) and the subclassOf checks below.
            if ont.get("extends") != "core":
                errors.append("ontology.extends must be 'core'")

            for kind_field in KIND_FIELDS:
                # ⛔ THE TYPE IS ALREADY SETTLED ABOVE — this loop's old
                # `not isinstance(kinds, list)` arm became unreachable the moment
                # the block that returns early on a non-list landed (round-13
                # review P3): two gates where only one runs. Elements only.
                kinds = ont.get(kind_field, [])
                for k in kinds:
                    if not isinstance(k, str) or not k:
                        errors.append(f"ontology.{kind_field}: invalid kind value: {k}")
                        # ⛔ REMEMBER WHAT WAS REFUSED (round-16 review P3,
                        # measured): the relation self-reference check re-derived
                        # "declared badly" by SHAPE, which is type-sensitive, so
                        # the scalar spellings (`objectKinds: [1]` + a relation to
                        # `acme:1`) still got the false "not declared in this pack"
                        # beside the real error. Recording the name here is exact
                        # and shape-independent.
                        if isinstance(k, str):
                            _refused_axis_names.add(k)
                        elif isinstance(k, list):
                            # ⛔ NOT `if isinstance(x, str)` (round-17 review P3,
                            # measured): `[[widget, 1]]` + a relation to `acme:1`
                            # still said "not declared in this pack" for one
                            # member of a declaration it had just refused. Every
                            # member is recorded, stringified the way the message
                            # renders it.
                            _refused_axis_names.update(str(x) for x in k)
                        else:
                            _refused_axis_names.add(str(k))
                        continue
                    if k[0].isupper():
                        errors.append(
                            f"ontology.{kind_field}: '{k}' should be camelCase "
                            f"(lowercase first letter)"
                        )
                    # A declared kind is a BARE identifier: the registry prefixes it
                    # with the namespace (`f"{ns}:{k}"`), so a `:` double-prefixes, and
                    # whitespace/prose makes a name that cannot match a canonical word
                    # or a Cypher literal. Both spellings slipped past the collision
                    # check below — `" deployment"` and `"dev:deployment"` validated
                    # clean while carrying the #7848 deformation — so the shape check
                    # runs BEFORE the owner check, not instead of it.
                    elif any(ch.isspace() for ch in k) or ":" in k:
                        errors.append(
                            f"ontology.{kind_field}: '{k}' must be a bare kind name — "
                            f"no whitespace and no ':' (the registry prefixes the "
                            f"manifest's namespace)"
                        )
                    # D10 (#5013, ONTOLOGY v3.15, #5022) moved `document` from
                    # the object-kind axis to the SOURCE-kind axis (a document is
                    # a `:Source`), so the canonical-collision check must read that
                    # vocabulary too. Without it a pack could re-register
                    # `objectKinds: [document]`, and `pack.object_kinds` feeds
                    # extractor_v2's writable kind forms and the classification
                    # index — i.e. the retired kind would be writable again.
                    #
                    # #2786 (the durable half of #7848): the check reads EVERY
                    # category, not just the one being declared. Reading only the
                    # same axis let the shipped `dev` pack declare `deployment` —
                    # an ONTOLOGY §5 **eventKind** — in `objectKinds` and validate
                    # clean, which is why #7848 had to fix the declaration by hand
                    # with nothing to refuse the next one. `pack.object_kinds` is
                    # not inert (it feeds extractor_v2's writable kind forms and
                    # the classification index), and `_build_kind_expansions` keys
                    # expansion on the bare literal — so a deformed name is
                    # writable, and expandable, under the wrong axis.
                    else:
                        owners = canonical_kind_axes(k)
                        if owners:
                            errors.append(
                                f"ontology.{kind_field}: '{k}' is already in "
                                f"canonical vocabulary — no need to register "
                                f"(core owns it as {' and '.join(owners)})"
                            )

            # #2786: one bare kind name belongs to exactly ONE category inside a
            # pack. Two declarations claim two meanings for one word, and
            # `store_as()` resolves the collision by silent precedence (point
            # before event/document/object), so for the point-vs-rest pairs the
            # writer mints a :Point for a kind the same manifest declared an
            # :Object — a choice the manifest author never made. The rule is
            # per-manifest on purpose: the expansion table is keyed
            # `f"{ns}:{kind}"`, so the same bare name in the SAME category across
            # two packs collapses to one key and stays legal (§7 `equivalentTo`
            # exists for exactly that).
            category_of: dict[str, list[str]] = {}
            for kind_field in KIND_FIELDS:
                declared = ont.get(kind_field, [])
                if not isinstance(declared, list):
                    continue  # already reported above
                for k in declared:
                    if isinstance(k, str) and k:
                        category_of.setdefault(k, []).append(kind_field)
            for k, fields in category_of.items():
                # len(SET), not len(list): a kind listed twice in ONE axis is a
                # legal (if redundant) declaration — every consumer dedupes through
                # a set — and reporting it as "more than one category" would name
                # one category in the message.
                if len(set(fields)) > 1:
                    errors.append(
                        f"kind '{k}' is declared in more than one category "
                        f"({', '.join(sorted(set(fields)))}) — one bare name has "
                        f"one category (#2786)"
                    )

            # Collect all pack-declared kinds (used by relation, subclassOf,
            # kindDefs, and extraction validation)
            #
            # ⛔ ONLY STRINGS — an unhashable element (`objectKinds: [[widget]]`)
            # passed every container arm and then raised
            # `TypeError: unhashable type: 'list'` straight out of `_validate`,
            # whose `-> list[str]` contract forbids it (#8661, the "validator
            # not total" class). ⛔ Do NOT re-wrap this sentence onto a line
            # that BEGINS with `# type:` — mypy reads such a line as a TYPE
            # COMMENT, and `'list'` is not a type. ⛔ THE POSITION DECIDES WHICH TRAP
            # IT IS, measured on a bare repro (#14491) — and only one arm is
            # version-bounded:
            #   • STANDALONE, mid-body or module level (what this file hit) — mypy
            #     2.3.1: `error: Invalid syntax  [syntax]`, RED; mypy 2.4.1: no error,
            #     GREEN.
            #   • STANDALONE as the FIRST statement of a function body — mypy reads it
            #     as the FUNCTION's type comment, so BOTH 2.3.1 and 2.4.1 say
            #     `error: Syntax error in type comment "…"  [syntax]`.
            #   • INLINE, `x = 1  # type: 'list' …` on the assignment line — also
            #     `error: Syntax error in type comment "…"` on BOTH.
            # So `Syntax error in type comment` names the INLINE and the
            # first-in-block arms, NOT the mid-body one this file hit — position, not
            # inline-vs-standalone, is the discriminator.
            # The standing hygiene — never BEGIN a comment line with `# type:` — costs
            # nothing and holds on all three arms. Do NOT drop this note because a
            # 2.4.1 box is green today: `mypy` is installed UNPINNED by CI while
            # [tool.mypy]'s baseline was measured on 2.3.1, so the resolved version
            # moving backwards resumes the red and the next lane would be told the pin
            # is not the cause when it is.
            # `load_all`'s except turned it into
            # `✗ acme: unhashable type: 'list'` — no field, no index (round-14
            # review P2, measured). The element loop above already refuses a
            # non-string with a NAMED message, so this filter stops the set-build
            # from outrunning it. This closes the KIND-AXIS half of #8661; the
            # relations/namespace shapes of that class are recorded there.
            for kf in (*KIND_FIELDS, "subjectKinds", "sourceKinds"):
                all_pack_kinds.update(
                    k for k in (ont.get(kf) or []) if isinstance(k, str))

            # Pre-built core kind set for relation validation
            ALL_CORE_KINDS = CORE_KINDS

            # Validate relations (new format: fromKind/toKind/mechanism)
            for rel in ont.get("relations", []):
                pred = rel.get("predicate", "")
                if _reserved_test_relation(pred):
                    errors.append(f"ontology.relations: '{pred}' is reserved for core test targets")
                if not pred or not pred[0].islower():
                    errors.append(f"relation predicate '{pred}' must be camelCase")

                # #14936 review P1-C — THE QUALIFIER IS VALIDATED AT LOAD, by the
                # same one rule every write leg uses. `validate_relation_qualifier`
                # named a "pack-declaration validator" among its consumers and
                # NOTHING called it, so a pack could declare `access` with no
                # qualifier (or a decoration on `serves`) and still load clean —
                # and an unqualified `access` declaration is unwritable by design,
                # so the declaration would look shipped and do nothing. A REFUSAL,
                # not a warning: unlike an out-of-vocabulary `semantics` (whose
                # closed set is a target packs are still aligning to, #7852), the
                # qualifier is REQUIRED for the meaning — silently loading a
                # relation the runtime must drop is the "declared and inert"
                # failure the write-path verdict exists to prevent (#12067).
                # #15737 review P2 — the SUBJECT is the declared MEANING, not
                # the verb: the rule is declared over meanings, the two layers
                # diverge in the shipped packs, and keying on the verb both
                # refused correct declarations and let an unqualified
                # `semantics: access` through. See `qualifier_subject`.
                _qualifier, _qualifier_refusal = validate_relation_qualifier(
                    qualifier_subject(rel.get("semantics"), pred),
                    rel.get("qualifier"))
                if _qualifier_refusal is not None:
                    errors.append(f"relation '{pred}': {_qualifier_refusal}")

                # New format: fromKind/toKind (specific pack kinds)
                if "fromKind" in rel or "toKind" in rel:
                    if "fromKind" not in rel or "toKind" not in rel:
                        errors.append(
                            f"relation '{pred}': both fromKind and toKind required"
                        )
                    raw_mech = rel.get("mechanism")
                    if raw_mech is None:
                        from .projection.edges import STRUCTURAL_WRITE_PREDICATES

                        raw_sem = rel.get("semantics")
                        canon_sem = (
                            SEMANTICS_TRANSITION.get(raw_sem, raw_sem)
                            if isinstance(raw_sem, str) else None
                        )
                        neutral_semantics = (
                            SEMANTICS_VALUES - set(SEMANTICS_MECHANISMS)
                        )
                        is_neutral = (
                            canon_sem in neutral_semantics
                            or (
                                canon_sem is None
                                and pred not in SEMANTICS_MECHANISMS
                            )
                        )
                        if rel.get("declarationOnly") is True or (
                            is_neutral and pred in STRUCTURAL_WRITE_PREDICATES
                        ):
                            pass
                        elif is_neutral:
                            errors.append(
                                f"relation '{pred}': non-structural Layer-3 verbs "
                                f"must declare mechanism (IMPL, NAND, or coherence) "
                                f"or declarationOnly: true so they bind a write path"
                            )
                        else:
                            errors.append(
                                f"relation '{pred}': mechanism is required for "
                                f"epistemic relations and must be IMPL, NAND, or "
                                f"coherence (epistemically neutral structural "
                                f"relations may omit mechanism)"
                            )
                    elif raw_mech not in CARRIABLE_PACK_MECHANISMS:
                        errors.append(
                            f"relation '{pred}': mechanism must be IMPL, NAND, "
                            f"or coherence, got {raw_mech!r} (epistemically "
                            f"neutral structural relations may omit mechanism)"
                        )
                    # Referential integrity: fromKind/toKind must reference
                    # existing kinds (core CANONICAL or this pack's own kinds).
                    # Cross-pack refs validated in load_all() after all packs loaded.
                    for direction, kind_val in [("fromKind", rel.get("fromKind", "")),
                                                 ("toKind", rel.get("toKind", ""))]:
                        # ⛔ `not kind_val` WAS NOT "caught above" (round-18
                        # review P3, measured): the arm above tests KEY PRESENCE,
                        # not the value, so `fromKind: 0` / `false` / `''` / `[]`
                        # / `{}` / `null` validated `✓ Clean` and loaded, and the
                        # SDK read path then raised `TypeError: argument of type
                        # 'int' is not iterable` on a LATER traversal. The shape
                        # check belongs here, where the field is named.
                        if not isinstance(kind_val, str) or not kind_val.strip():
                            errors.append(
                                f"relation '{pred}': {direction} must be a "
                                f"non-empty string — got "
                                f"{type(kind_val).__name__}")
                            continue
                        if kind_val[0].isupper():
                            # Core PascalCase kind — must be in canonical vocab
                            if kind_val not in ALL_CORE_KINDS:
                                errors.append(
                                    f"relation '{pred}': {direction} '{kind_val}' is not "
                                    f"a known core kind"
                                )
                        elif ":" in kind_val:
                            # Prefixed kind: namespace:localKind
                            ref_ns, ref_kind = kind_val.split(":", 1)
                            if not ref_ns or not ref_kind:
                                errors.append(
                                    f"relation '{pred}': {direction} '{kind_val}' "
                                    f"has empty namespace or kind"
                                )
                            elif ref_ns == ns:  # noqa: SIM102
                                # Self-reference — must be in this pack's kinds
                                if ref_kind not in all_pack_kinds:
                                    # ⛔ "NOT DECLARED" IS FALSE WHEN IT IS
                                    # declared INVALIDLY (round-15 review P3,
                                    # measured): `objectKinds: [["widget"]]` plus a
                                    # relation to `acme:widget` printed this
                                    # alongside the real `invalid kind value`
                                    # error, sending the author to look for a
                                    # missing declaration that is right there.
                                    _declared_badly = ref_kind in \
                                        _refused_axis_names
                                    errors.append(
                                        f"relation '{pred}': {direction} '{kind_val}' "
                                        f"references '{ref_kind}' "
                                        + (
                                            "which is declared on a *Kinds axis "
                                            "but is not a VALID kind there (see "
                                            "the ontology.*Kinds error above)"
                                            if _declared_badly else
                                            "which is not declared in this pack"
                                        )
                                    )
                            # Cross-pack refs (ref_ns != ns): validate in load_all()
                        else:
                            # Unprefixed camelCase — not valid in new format
                            errors.append(
                                f"relation '{pred}': {direction} '{kind_val}' "
                                f"must be a core PascalCase kind or 'namespace:kind'"
                            )
                else:
                    # Old format: from/to (entity types) — backward compat
                    if rel.get("from") not in VALID_ENTITY_TYPES:
                        errors.append(
                            f"relation '{pred}': invalid 'from' type: {rel.get('from')}"
                        )
                    if rel.get("to") not in VALID_ENTITY_TYPES:
                        errors.append(
                            f"relation '{pred}': invalid 'to' type: {rel.get('to')}"
                        )

                if rel.get("cardinality") and rel["cardinality"] not in VALID_CARDINALITIES:
                    errors.append(
                        f"relation '{pred}': invalid cardinality: {rel.get('cardinality')}"
                    )

                # Manifest v3 (R6 §3.3): extractable must be a boolean when present
                if "extractable" in rel and not isinstance(rel["extractable"], bool):
                    errors.append(
                        f"relation '{pred}': 'extractable' must be a boolean"
                    )
                # #2766: the explicit declaration-only opt-in (see
                # `relation_write_verdict`). Shape only here; the effect on the
                # verdict is decided by the ONE resolver below.
                if "declarationOnly" in rel and not isinstance(rel["declarationOnly"], bool):
                    errors.append(
                        f"relation '{pred}': 'declarationOnly' must be a boolean"
                    )

                # #11083 — the two fields the census READS to state a row's
                # disposition. Both are VOCABULARY-shaped, so both are
                # warn-class (`_warn_packs_once`), never `errors`:
                # `_load_one` raises on any `_validate` error and `load_all` then
                # DELETES the pack, so an `errors` arm here would drop a whole
                # pack's kinds over one direction typo. The distinction is
                # deliberate and worth stating in the code: **shape errors drop
                # the pack; vocabulary-shaped fields warn.**
                #
                # `direction`: the per-edge sense ruling (c) makes load-bearing
                # (`ownedBy`'s target is open, so the direction says which end
                # owns which). A typo must NOT read as "no direction" — that is
                # a plausible wrong sign in the census — so it is named.
                # ⛔ The test is `canonical_direction`, not membership in the four
                # model values: the write path also accepts the two legacy
                # aliases, and warning those off would be false (the writer
                # honours them). Only junk returns `None` here — and junk is NOT
                # silently replaced by the meaning: `is_default_direction`
                # refuses to treat a typo as absent, so `create_operator` never
                # overwrites it and then REFUSES the write. The message says that,
                # because "ignored" was a claim the writer does not honour.
                if "direction" in rel:
                    direction_value = rel.get("direction")
                    if canonical_direction(direction_value) is None:
                        _warn_packs_once(
                            ("relation-direction-invalid", ns, pred),
                            "relation '%s': 'direction' %r is not a recognised "
                            "direction token (%s) — the write path REFUSES it "
                            "rather than resolving it from the declared "
                            "semantics, so this relation has no resolvable "
                            "sense (#11083)",
                            pred, direction_value,
                            ", ".join(sorted(_ACCEPTED_DIRECTION_VALUES)),
                        )

                # `declarationOnlyReason`: `declarationOnly: true` is an AUTHOR
                # OPT-IN that silences a real gap, so the reason must exist and
                # be printable by the census — otherwise the marker is a silencer
                # (#11083 R7).
                if "declarationOnlyReason" in rel:
                    reason = rel.get("declarationOnlyReason")
                    if not isinstance(reason, str) or not reason.strip():
                        _warn_packs_once(
                            ("relation-declaration-only-reason", ns, pred),
                            "relation '%s': 'declarationOnlyReason' must be a "
                            "non-empty string — it is what `tortoise pack "
                            "validate` and the #11083 census print to explain "
                            "why the declaration is unwritable",
                            pred,
                        )
                    elif rel.get("declarationOnly") is not True:
                        _warn_packs_once(
                            ("relation-declaration-only-reason-orphan", ns, pred),
                            "relation '%s': 'declarationOnlyReason' is recorded "
                            "but 'declarationOnly' is not true — the reason "
                            "explains a disposition the row does not claim",
                            pred,
                        )

                # Layer 2 (#7852, W2): the semantics vocabulary is CLOSED and
                # every declared value is checked against it —**warn-not-block**,
                # the contract W2 states and the repo's own precedent for an
                # open-vocabulary path (#1934). An out-of-vocabulary or retired
                # word, and a missing meaning, are warned WITH the valid
                # alternatives; none of them drops the pack (a refusal would
                # drop every pack that shares its kinds). The only hard error is
                # a shape error — a non-string value, which no vocabulary can
                # express.
                if "semantics" in rel:
                    semantics = rel.get("semantics")
                    if not isinstance(semantics, str) or not semantics:
                        errors.append(
                            f"relation '{pred}': 'semantics' must be a non-empty "
                            f"string"
                        )
                    elif _reserved_test_relation(semantics):
                        errors.append(
                            f"ontology.relations: '{semantics}' is reserved and cannot be an inference meaning")
                    elif semantics in SEMANTICS_TRANSITION:
                        _warn_packs_once(
                            ("relation-semantics-transition", ns, semantics),
                            "relation '%s': semantics %r is retired in favour of "
                            "%r (ONTOLOGY §8, #7852) — packs align to the core "
                            "vocabulary (#7848)",
                            pred, semantics, SEMANTICS_TRANSITION[semantics],
                        )
                    elif semantics not in SEMANTICS_VALUES:
                        # An OUT-OF-VOCABULARY word is flagged, never refused.
                        # W2's contract is warn-not-block (the repo's own
                        # precedent for an open-vocabulary write path, #1934):
                        # a refusal here would drop the pack — and the packs
                        # that share its kinds — on a single typo.
                        _warn_packs_once(
                            ("relation-semantics-unknown", ns, semantics),
                            "relation '%s': semantics %r is not in the core "
                            "vocabulary (ONTOLOGY §8, #7852) — valid values: %s",
                            pred, semantics, ", ".join(sorted(SEMANTICS_VALUES)),
                        )
                else:
                    # A missing meaning is flagged, never refused, in a
                    # transitional pack: completeness of the vocabulary is the
                    # target and a pack mid-alignment must keep loading.
                    _warn_packs_once(
                        ("relation-semantics-missing", ns, pred),
                        "relation '%s' declares no semantics — the Layer-2 "
                        "meaning (ONTOLOGY §8, #7852); valid values: %s",
                        pred, ", ".join(sorted(SEMANTICS_VALUES)),
                    )

                # #2766: the write-path verdict, emitted at pack load for EVERY
                # declared relation. A relation the runtime cannot write is no
                # longer silent — it is either declared `declarationOnly` or
                # reported here. Warn-not-block (W2): the pack still loads, and
                # `tortoise pack validate` prints the same verdict.
                write_verdict, write_paths = relation_write_verdict(rel)
                if write_verdict == RELATION_PREDICATE_NOT_IN_ALLOWLIST:
                    _warn_packs_once(
                        ("relation-not-writable", ns, pred),
                        "relation '%s': the declaration binds no write path — "
                        "'%s' is neither a structural edge predicate "
                        "(create_edge refuses it) nor carried by a declared "
                        "mechanism, so create_operator has no declared op_type "
                        "for it. This is a declaration gap, not a runtime "
                        "refusal: create_operator(op_type=..., label='%s') still "
                        "accepts the bare label (warn-not-block, #1934). Declare "
                        "`mechanism: IMPL|NAND`, use a structural predicate, or "
                        "mark it `declarationOnly: true` (#2766)",
                        pred, pred, pred,
                    )
                elif write_verdict == RELATION_WRITABLE \
                        and rel.get("declarationOnly") is True:
                    # A marker that cannot take effect is the silent divergence
                    # this verdict exists to remove — the runtime WILL write this
                    # relation, so say so rather than let the field lie.
                    _warn_packs_once(
                        ("relation-declaration-only-ignored", ns, pred),
                        "relation '%s': `declarationOnly: true` has no effect — "
                        "the runtime CAN write this relation via %s (#2766)",
                        pred, " + ".join(write_paths),
                    )

                # #7852: `nearMisses` names the sibling predicates/semantics a
                # relation is confused with, mirroring kindDefs (R6
                # §3.1/§3.5). SHAPE is checked here; RESOLUTION is cross-pack,
                # after every pack is loaded.
                if "nearMisses" in rel:
                    nms = rel.get("nearMisses")
                    if (not isinstance(nms, list)
                            or any(not isinstance(n, str) or not n for n in nms)):
                        errors.append(
                            f"relation '{pred}': 'nearMisses' must be a list of "
                            f"non-empty strings"
                        )

            # Validate hierarchies
            hierarchies = ont.get("hierarchies", [])
            if not isinstance(hierarchies, list):
                errors.append("ontology.hierarchies must be a list")
            else:
                for h in hierarchies:
                    if not isinstance(h, dict):
                        errors.append(
                            f"hierarchies: expected dict, got {type(h).__name__}"
                        )
                        continue
                    if not h.get("path"):
                        errors.append("hierarchies: entry missing 'path' field")
                    if _reserved_test_relation(h.get("type")):
                        errors.append(
                            f"ontology.hierarchies: '{h['type']}' is reserved for core test targets")
                    if not h.get("type"):
                        errors.append("hierarchies: entry missing 'type' field")

            # ── Manifest v3 (R6 §3.1/§3.5): kindDefs validation ──────────
            kind_defs = ont.get("kindDefs", {})
            if not isinstance(kind_defs, dict):
                errors.append("ontology.kindDefs must be a map keyed by kind name")
            else:
                for kind, spec in kind_defs.items():
                    if kind not in all_pack_kinds and kind not in CORE_KINDS:
                        errors.append(
                            f"kindDefs: '{kind}' is not declared in this pack's "
                            f"*Kinds lists (nor a core kind)"
                        )
                    if not isinstance(spec, dict):
                        errors.append(f"kindDefs: value for '{kind}' must be a map")
                        continue
                    for key in spec:
                        if key not in VALID_KINDDEF_KEYS:
                            errors.append(
                                f"kindDefs '{kind}': unknown key '{key}' (allowed: "
                                f"{', '.join(sorted(VALID_KINDDEF_KEYS))})"
                            )
                    if "description" in spec and not isinstance(spec["description"], str):
                        errors.append(
                            f"kindDefs '{kind}': 'description' must be a string "
                            f"(it is prompt material for the extractor, R6 §3.1)"
                        )
                    for list_field in ("synonyms", "examples", "nearMisses"):
                        if list_field in spec:
                            val = spec[list_field]
                            if (not isinstance(val, list)
                                    or not all(isinstance(x, str) and x for x in val)):
                                errors.append(
                                    f"kindDefs '{kind}': '{list_field}' must be a "
                                    f"list of non-empty strings"
                                )
                    if "extractable" in spec and not isinstance(spec["extractable"], bool):
                        errors.append(
                            f"kindDefs '{kind}': 'extractable' must be a boolean"
                        )
                    # ⛔ isinstance FIRST — `storeAs: [[1]]` raised `TypeError:
                    # unhashable type: 'list'` out of `_validate` (measured,
                    # round-16 review residual; the same class as the four
                    # membership tests below, which now guard it).
                    if ("storeAs" in spec
                            and (not isinstance(spec["storeAs"], str)
                                 or spec["storeAs"] not in VALID_STORE_AS)):
                        errors.append(
                            f"kindDefs '{kind}': 'storeAs' must be one of "
                            f"{', '.join(sorted(VALID_STORE_AS))}, "
                            f"got {spec['storeAs']!r}"
                        )
                    if ("enforcement" in spec
                            and (not isinstance(spec["enforcement"], str)
                                 or spec["enforcement"]
                                 not in VALID_ENFORCEMENT_LEVELS)):
                        errors.append(
                            f"kindDefs '{kind}': 'enforcement' must be one of "
                            f"{', '.join(sorted(VALID_ENFORCEMENT_LEVELS))}, "
                            f"got {spec['enforcement']!r}"
                        )
                    if ("credibilityTier" in spec
                            and (not isinstance(spec["credibilityTier"], str)
                                 or spec["credibilityTier"] not in TIER_PRIORS)):
                        errors.append(
                            f"kindDefs '{kind}': 'credibilityTier' must be one of "
                            f"{', '.join(sorted(TIER_PRIORS))}, "
                            f"got {spec['credibilityTier']!r}"
                        )
                    if ("altitude" in spec
                            and spec["altitude"] is not None
                            and (not isinstance(spec["altitude"], str)
                                 or spec["altitude"] not in VALID_ALTITUDES)):
                        errors.append(
                            f"kindDefs '{kind}': 'altitude' must be one of "
                            f"{', '.join(ALTITUDE_ORDER)}, "
                            f"got {spec['altitude']!r}"
                        )
                    # #2792: a declared stage pipeline is validated by the
                    # pipeline module (canonical slots, terminal outcomes,
                    # unique ids, a default that exists). Shape only — the
                    # per-graph override layer reads it at runtime.
                    if "pipeline" in spec:
                        from tortoise.pipeline import validate_pipeline_decl
                        for perr in validate_pipeline_decl(spec["pipeline"]):
                            errors.append(f"kindDefs '{kind}': {perr}")
                    # #2818: the per-kind VALUE FIELDS declaration. Shape and
                    # closed vocabulary live in ``pack_values`` (one home) so
                    # the validator, the brief compiler and the prompt
                    # renderers cannot drift. A malformed declaration is an
                    # ordinary validation error here — never a dropped pack or
                    # a TypeError on the way to the prompt.
                    if "values" in spec:
                        from tortoise.pack_values import validate_value_fields
                        errors.extend(validate_value_fields(kind, spec))
                    # #2729: the per-kind lifecycle declaration. Errors isolate
                    # the pack (unknown fold status / orphan fold event /
                    # malformed shape); the shared-vocabulary overlap is a
                    # warning stashed in `_pending_lifecycle_warnings` and
                    # published by `load_all` into `lifecycle_warnings` (the
                    # PackManifest does not exist yet at this point).
                    if "statuses" in spec or "folds" in spec \
                            or "pipeline" in spec:
                        # Filter to the string entries the ontology loop above
                        # has already validated: an unhashable entry here
                        # (``eventKinds: [[1]]``) would make ``set()`` raise
                        # ``TypeError`` out of ``_validate``, whose contract is
                        # to RETURN its error list. The invalid value is
                        # already recorded as an ``ontology.<field>`` error by
                        # the loop at the top of this section.
                        _decl_errors, _decl_warnings = validate_status_decl(
                            kind, spec,
                            namespace=ns,
                            declared_event_kinds={
                                k for k in ont.get("eventKinds", [])
                                if isinstance(k, str) and k},
                            declared_object_kinds={
                                k for k in ont.get("objectKinds", [])
                                if isinstance(k, str) and k},
                        )
                        errors.extend(_decl_errors)
                        if _decl_warnings:
                            self._pending_lifecycle_warnings.setdefault(
                                ns, []).extend(_decl_warnings)
                    # nearMisses targets resolve post-load (cross-pack pass)

            # ── Manifest v3 (R6 §3.2/§3.5): chains validation ────────────
            chains = ont.get("chains", [])
            if not isinstance(chains, list):
                errors.append("ontology.chains must be a list")
            else:
                for i, chain in enumerate(chains):
                    if not isinstance(chain, dict):
                        errors.append(f"chains[{i}]: expected a map, got {type(chain).__name__}")
                        continue
                    cid = chain.get("id", "")
                    if not isinstance(cid, str) or not cid:
                        errors.append(f"chains[{i}]: missing required 'id'")
                    elif cid in seen_chain_ids:
                        errors.append(f"chains: duplicate id '{cid}'")
                    else:
                        seen_chain_ids.add(cid)
                    steps = chain.get("steps", [])
                    if (not isinstance(steps, list) or not steps
                            or not all(isinstance(s, str) and s for s in steps)):
                        errors.append(
                            f"chains: '{cid or i}': 'steps' must be a non-empty "
                            f"list of kind names"
                        )
                    if ("enforcement" in chain
                            and (not isinstance(chain["enforcement"], str)
                                 or chain["enforcement"]
                                 not in VALID_ENFORCEMENT_LEVELS)):
                        errors.append(
                            f"chains: '{cid or i}': 'enforcement' must be one of "
                            f"{', '.join(sorted(VALID_ENFORCEMENT_LEVELS))}"
                        )
                    if "edges" in chain:
                        edges = chain["edges"]
                        if not isinstance(edges, list) or not all(
                                isinstance(e, str) and e for e in edges):
                            errors.append(
                                f"chains: '{cid or i}': 'edges' must be a list of "
                                f"predicate names"
                            )
                        else:
                            declared_preds = {
                                r.get("predicate") for r in ont.get("relations", [])
                            }
                            for edge in edges:
                                if edge not in declared_preds and edge not in CORE_PREDICATES:
                                    errors.append(
                                        f"chains: '{cid or i}': edge '{edge}' is not a "
                                        f"declared relation predicate nor a core "
                                        f"predicate ({', '.join(sorted(CORE_PREDICATES))})"
                                    )
                    # steps resolve post-load (cross-pack pass)

        # ── Manifest v3 (R6 §3.4/§3.5): extraction validation (top-level) ──
        extraction = raw.get("extraction")
        if extraction is not None and not isinstance(extraction, dict):
            errors.append("extraction must be a map")
            # Leave `extraction` a map for the sections below: the shape error is
            # already recorded, and the slot checks that follow cannot introspect
            # a non-map — they would raise instead of reporting.
            extraction = {}
        else:
            extraction = extraction or {}
            if "active" in extraction and not isinstance(extraction["active"], bool):
                errors.append("extraction.active must be a boolean")
            source_types = extraction.get("sourceTypes", [])
            if not isinstance(source_types, list) or not all(
                    isinstance(s, str) and s for s in source_types):
                errors.append("extraction.sourceTypes must be a list of strings")
            else:
                known_source_types = registered_source_types()
                for st in source_types:
                    if st not in known_source_types and st not in SOURCE_TYPE_ESCAPE_HATCH:
                        errors.append(
                            f"extraction.sourceTypes: '{st}' is not a known source "
                            f"type (known: {', '.join(sorted(known_source_types))}; "
                            f"escape hatch: {', '.join(sorted(SOURCE_TYPE_ESCAPE_HATCH))})"
                        )
            enforcement = extraction.get("enforcement", {})
            if not isinstance(enforcement, dict):
                errors.append("extraction.enforcement must be a map")
            else:
                for key in enforcement:
                    if key not in ("default", "kinds", "relations", "chains"):
                        errors.append(
                            f"extraction.enforcement: unknown key '{key}' "
                            f"(allowed: default, kinds, relations, chains)"
                        )
                if ("default" in enforcement
                        and (not isinstance(enforcement["default"], str)
                             or enforcement["default"]
                             not in VALID_ENFORCEMENT_LEVELS)):
                    errors.append(
                        f"extraction.enforcement.default must be one of "
                        f"{', '.join(sorted(VALID_ENFORCEMENT_LEVELS))}, "
                        f"got {enforcement['default']!r}"
                    )
                # Per-key overrides: level validated; keys typo-protected.
                declared_preds = {
                    r.get("predicate") for r in ont.get("relations", [])
                } if ont else set()
                for section, valid_keys, label in (
                        ("kinds", all_pack_kinds | CORE_KINDS, "kind"),
                        ("relations", declared_preds | CORE_PREDICATES, "predicate"),
                        ("chains", seen_chain_ids, "chain id"),
                ):
                    if section not in enforcement:
                        continue
                    mapping = enforcement[section]
                    if not isinstance(mapping, dict):
                        errors.append(
                            f"extraction.enforcement.{section} must be a map"
                        )
                        continue
                    for key, level in mapping.items():
                        if section == "relations" and _reserved_test_relation(key):
                            errors.append(
                                f"extraction.enforcement.relations: '{key}' is reserved for core test targets")
                        if (not isinstance(level, str)
                                or level not in VALID_ENFORCEMENT_LEVELS):
                            errors.append(
                                f"extraction.enforcement.{section}: level for "
                                f"'{key}' must be one of "
                                f"{', '.join(sorted(VALID_ENFORCEMENT_LEVELS))}, "
                                f"got {level!r}"
                            )
                        if key not in valid_keys:
                            errors.append(
                                f"extraction.enforcement.{section}: '{key}' is not "
                                f"a declared {label}"
                            )

        # ── Manifest v3.1 (R6 §1.4/§1.5, #1026): extraction behaviour slots ──
        # NOTE: this loop rejects EVERY key outside VALID_EXTRACTION_KEYS,
        # including the two named refusals. Before v3.1 the top-level
        # `extraction` map accepted anything, so a typo such as `sourceType`
        # (singular) parsed clean and silently did nothing.
        for key in extraction:
            if key in VALID_EXTRACTION_KEYS:
                continue
            if key in REFUSED_EXTRACTION_KEYS:
                errors.append(f"extraction.{key}: {REFUSED_EXTRACTION_KEYS[key]}")
            else:
                errors.append(
                    f"extraction: unknown key '{key}' (allowed: "
                    f"{', '.join(sorted(VALID_EXTRACTION_KEYS))})"
                )

        # entityCues: {kind: [surface cue, ...]} — the DECLARATIVE slot. The
        # key must be a WELL-FORMED kind reference; whether it RESOLVES is a
        # cross-pack question, answered in _validate_cross_pack_refs.
        entity_cues = extraction.get("entityCues")
        if entity_cues is not None and not isinstance(entity_cues, dict):
            errors.append(
                "extraction.entityCues must be a map of kind -> [cue, ...]")
        elif isinstance(entity_cues, dict):
            for kind, cues in entity_cues.items():
                shape = _kind_ref_shape_error(kind)
                if shape:
                    errors.append(f"extraction.entityCues: '{kind}' {shape}")
                if not isinstance(cues, list) or not all(
                        isinstance(c, str) and c.strip() for c in cues):
                    errors.append(
                        f"extraction.entityCues.{kind} must be a list of "
                        f"non-empty strings"
                    )

        # relationTemplates: pack-typical IMPL/NAND shapes. The mechanism
        # vocabulary is the pair `relations[].mechanism` already enforces.
        templates = extraction.get("relationTemplates")
        if templates is not None and not isinstance(templates, list):
            errors.append("extraction.relationTemplates must be a list")
        elif isinstance(templates, list):
            for i, tpl in enumerate(templates):
                if not isinstance(tpl, dict):
                    errors.append(
                        f"extraction.relationTemplates[{i}] must be a map")
                    continue
                for tkey in tpl:
                    if tkey not in ("predicate", "mechanism", "fromKind",
                                    "toKind", "description"):
                        errors.append(
                            f"extraction.relationTemplates[{i}]: unknown key "
                            f"'{tkey}' (allowed: predicate, mechanism, fromKind, "
                            f"toKind, description)"
                        )
                mechanism = tpl.get("mechanism")
                # IMPL|NAND|coherence — the closed mechanism set this check and
                # `relations[].mechanism` enforce. `MITIGATES` is RETIRED
                # (ONTOLOGY v3.17, #4937, the F1 ruling on #2552) and
                # `sdk.create_operator` refuses it, so accepting it here would
                # advertise, on the author-facing template, an edge the engine
                # cannot build. `CORE_PREDICATES` holds that same pair
                # (#2766 / #5322).
                # `predicate` is the one REFERENCE among these slots. The
                # sibling `ontology.relations` requires a non-empty camelCase
                # predicate and both kind sides, and a template naming none of
                # them describes nothing — but this field was checked by
                # NEITHER pass, so `{"predicate": 123}` and `{}` both
                # validated clean.
                template_pred = tpl.get("predicate")
                if not isinstance(template_pred, str) or not template_pred:
                    errors.append(
                        f"extraction.relationTemplates[{i}].predicate must be "
                        f"a non-empty string"
                    )
                elif not template_pred[0].islower():
                    errors.append(
                        f"extraction.relationTemplates[{i}].predicate "
                        f"'{template_pred}' must be camelCase"
                    )
                if ("fromKind" in tpl or "toKind" in tpl) and (
                    "fromKind" not in tpl or "toKind" not in tpl
                ):
                    errors.append(
                        f"extraction.relationTemplates[{i}]: both fromKind "
                        f"and toKind are required when either is given "
                        f"(a half-declared shape cannot be matched)"
                    )
                if (mechanism is not None
                        and mechanism not in CARRIABLE_PACK_MECHANISMS):
                    errors.append(
                        f"extraction.relationTemplates[{i}].mechanism must be "
                        f"IMPL, NAND, or coherence, got {mechanism!r}"
                    )
                for side in ("fromKind", "toKind"):
                    ref = tpl.get(side)
                    if ref is None:
                        continue
                    shape = _kind_ref_shape_error(ref)
                    if shape:
                        errors.append(
                            f"extraction.relationTemplates[{i}].{side}: "
                            f"'{ref}' {shape}"
                        )

        # valueGate: this pack's keep/drop HINTS for the value brief — what a
        # valuable utterance looks like in this domain. It is NOT a mint-time
        # drop rule: no hint can remove an artefact, only inform the
        # utterance-level value gate. CONSUMED (§ #4894):
        # ``compile_value_brief`` carries it into the brief's reserved
        # ``pack_hints`` section and extractor_v2 renders it into the S1/S2/S4
        # value-brief slot. It stays a hint — the mechanical, artefact-level
        # predicate is ``tortoise/value_gate.py``, and no hint becomes a rule.
        value_gate = extraction.get("valueGate")
        if value_gate is not None and not isinstance(value_gate, dict):
            errors.append("extraction.valueGate must be a map")
        elif isinstance(value_gate, dict):
            for gkey, gval in value_gate.items():
                if gkey not in VALID_VALUE_GATE_KEYS:
                    errors.append(
                        f"extraction.valueGate: unknown key '{gkey}' (allowed: "
                        f"{', '.join(sorted(VALID_VALUE_GATE_KEYS))})"
                    )
                if not isinstance(gval, list) or not all(
                        isinstance(g, str) and g.strip() for g in gval):
                    errors.append(
                        f"extraction.valueGate.{gkey} must be a list of "
                        f"non-empty strings"
                    )

        # promptFragments: pack-authored instruction snippets declared for the
        # value brief. CONSUMED (§ #4894) into the same S1/S2/S4 slot as the
        # `valueGate` hints. Capped on BOTH words and characters so a pack
        # cannot inflate every brief it activates — and cannot evade the word
        # cap by shipping one whitespace-free blob.
        fragments = extraction.get("promptFragments")
        if fragments is not None and not isinstance(fragments, list):
            errors.append("extraction.promptFragments must be a list")
        elif isinstance(fragments, list):
            total = 0
            total_chars = 0
            for i, frag in enumerate(fragments):
                if not isinstance(frag, str) or not frag.strip():
                    errors.append(
                        f"extraction.promptFragments[{i}] must be a non-empty "
                        f"string"
                    )
                    continue
                cost = prompt_token_proxy(frag)
                chars = len(frag)
                total += cost
                total_chars += chars
                if (cost > MAX_PROMPT_FRAGMENT_TOKENS
                        or chars > MAX_PROMPT_FRAGMENT_CHARS):
                    errors.append(
                        f"extraction.promptFragments[{i}] is ~{cost} words / "
                        f"{chars} chars (caps {MAX_PROMPT_FRAGMENT_TOKENS} "
                        f"words, {MAX_PROMPT_FRAGMENT_CHARS} chars)"
                    )
            if (total > MAX_PROMPT_FRAGMENTS_TOKENS
                    or total_chars > MAX_PROMPT_FRAGMENTS_CHARS):
                errors.append(
                    f"extraction.promptFragments total ~{total} words / "
                    f"{total_chars} chars (caps {MAX_PROMPT_FRAGMENTS_TOKENS} "
                    f"words, {MAX_PROMPT_FRAGMENTS_CHARS} chars)"
                )

        # Validate connectors
        for conn in raw.get("connectors", []):
            if not conn.get("source"):
                errors.append("connector missing 'source' field")
            if not conn.get("entrypoint"):
                errors.append(f"connector '{conn.get('source', '?')}' missing 'entrypoint'")

        # Validate tools
        for tool in raw.get("tools", []):
            if not tool.get("name"):
                errors.append("tool missing 'name' field")
            if not tool.get("entrypoint"):
                errors.append(f"tool '{tool.get('name', '?')}' missing 'entrypoint'")
            for pname, pspec in tool.get("params", {}).items():
                ptype = pspec.get("type", "") if isinstance(pspec, dict) else ""
                if ptype and ptype not in VALID_PARAM_TYPES:
                    errors.append(
                        f"tool '{tool.get('name', '?')}' param '{pname}': "
                        f"invalid type '{ptype}' (must be one of: "
                        f"{', '.join(sorted(VALID_PARAM_TYPES))})"
                    )

        # Validate tier
        tier = raw.get("tier", "free")
        if tier not in ("free", "premium"):
            errors.append(f"tier must be 'free' or 'premium', got: {tier}")

        # Validate subclassOf declarations
        subclass_of = ont.get("subclassOf", {})
        if not isinstance(subclass_of, dict):
            errors.append("ontology.subclassOf must be a dict")
        else:
            for child, parent in subclass_of.items():
                if child not in all_pack_kinds:
                    errors.append(
                        f"subclassOf: '{child}' is not declared in this pack's kinds"
                    )
                # Parent shape: PascalCase core entity types / named object
                # kinds (Subject…Source, Project, WorkItem, Problem) OR a
                # canonical lowercase object kind from ONTOLOGY §5 (tag,
                # strategy, plan, goal, target — #2727). The PascalCase
                # heuristic predates the commitment-state family and would
                # reject those valid parents; it is therefore scoped to refs
                # that are NOT canonical object kinds, so camelCase typos like
                # `workItem` still error (the membership check below is the
                # real typo guard).
                # The lowercase half of the vocabulary is the canonical
                # objectKind set (`tag`, `goal`, `target`, …). ⚠ `document` is
                # NOT in it and is NOT a valid parent: D10 (#5013, ONTOLOGY
                # v3.15 §4.4, #5022) retired `objectKind: document` — a document
                # is a `:Source`, so `Document` (the core entity type) is the
                # only document parent. This comment used to claim both were
                # valid parents and expanded separately; that stopped being true
                # at D10 and `tests/test_pack_kinds.py` pins the refusal (#11000
                # corrected the stale note while touching this pass).
                # The isinstance guard keeps a malformed manifest value (list,
                # int) on the shape-error path instead of raising TypeError out
                # of `_validate` (which surfaced as an opaque dropped-pack error).
                core_object_parents = (
                    CANONICAL_OBJECT_KINDS | CORE_ADDITIONAL_OBJECT_KINDS
                )
                if (not isinstance(parent, str) or not parent
                        or (not parent[0].isupper()
                            and parent not in core_object_parents)):
                    errors.append(
                        f"subclassOf: parent kind '{parent}' must be PascalCase "
                        f"or a canonical lowercase object kind "
                        f"(e.g. {', '.join(sorted(core_object_parents))})"
                    )
                # Check parent exists in core object kinds or core concepts.
                # isinstance guard: a non-string parent already failed the shape
                # check above — the frozenset membership test would otherwise
                # raise TypeError for an unhashable value (e.g. a list).
                core_parents = core_object_parents | CORE_ENTITY_TYPES
                if isinstance(parent, str) and parent not in core_parents:
                    errors.append(
                        f"subclassOf: parent kind '{parent}' not found in core "
                        f"ontology. Must be a core entity type or core objectKind."
                    )

        # Validate equivalentTo declarations
        equiv_to = ont.get("equivalentTo", {})
        if not isinstance(equiv_to, dict):
            errors.append("ontology.equivalentTo must be a dict")
        else:
            for kind, targets in equiv_to.items():
                if kind not in all_pack_kinds:
                    errors.append(
                        f"equivalentTo: '{kind}' is not declared in this pack's kinds"
                    )
                if not isinstance(targets, list):
                    errors.append(
                        f"equivalentTo: value for '{kind}' must be a list of "
                        f"'namespace:kind' strings"
                    )
                    continue
                for target in targets:
                    if not isinstance(target, str):
                        # `equivalentTo: {widget: [1]}` raised `TypeError:
                        # argument of type 'int' is not iterable` out of
                        # `_validate` — the neighbouring subclassOf loop already
                        # guards this shape (round-14 review P3, measured).
                        errors.append(
                            f"equivalentTo: target for '{kind}' must be a "
                            f"'namespace:kind' string — got "
                            f"{type(target).__name__}")
                        continue
                    if ":" not in target:
                        errors.append(
                            f"equivalentTo: '{target}' must use 'namespace:kind' format"
                        )

        # depends_on (#2781): the DECLARED pack-level dependency list. Consumed
        # by load_all (an absent declared dep is reported against the declaring
        # pack and — per #2781 — explains its unresolved references) and by the
        # hosted install validator (which refuses the install). SHAPE is checked
        # here so a malformed value is a schema error instead of a crash or a
        # phantom dependency in the consumer: `depends_on: pm` (a bare string)
        # iterates as characters and would report a dependency on `p`.
        depends_on = raw.get("depends_on") or []
        if not isinstance(depends_on, list) or not all(
                isinstance(d, str) and d.strip() for d in depends_on):
            errors.append(
                "depends_on must be a list of non-empty pack namespaces"
            )

        errors.extend(self._validate_guards(ont, ns, depends_on, all_pack_kinds))

        return errors

    def _validate_concepts(self, raw_concepts: Any, ns: str) -> list[str]:
        """Validate unified ``ontology.concepts:`` entry shapes."""
        from tortoise.skos_kind_resolver import ALL_TYPE_SCHEME_SLUGS

        errs: list[str] = []
        items: list[tuple[str | None, Any]] = []
        if isinstance(raw_concepts, list):
            for idx, entry in enumerate(raw_concepts):
                if not isinstance(entry, dict):
                    errs.append(f"ontology.concepts[{idx}]: expected a mapping, got {type(entry).__name__}")
                else:
                    items.append((None, entry))
        elif isinstance(raw_concepts, dict):
            for k, v in raw_concepts.items():
                if isinstance(v, dict):
                    items.append((str(k), v))
                elif isinstance(v, list):
                    for idx, entry in enumerate(v):
                        if not isinstance(entry, dict):
                            errs.append(
                                f"ontology.concepts.{k}[{idx}]: expected a mapping, "
                                f"got {type(entry).__name__}"
                            )
                        else:
                            enriched = dict(entry)
                            if not any(sk in enriched for sk in ("scheme", "scheme_slug", "schemeSlug")):
                                enriched["scheme"] = k if ":" in str(k) else f"core:{k}"
                            items.append((None, enriched))
                else:
                    errs.append(f"ontology.concepts.{k}: expected mapping or list, got {type(v).__name__}")

        _core_names = _core_seeded_concept_names()
        seen_slugs: set[tuple[str, str]] = set()
        for key_slug, entry in items:
            raw_slug = entry.get("slug") or key_slug
            if not isinstance(raw_slug, str) or not raw_slug.strip():
                errs.append("ontology.concepts: concept entry missing non-empty 'slug'")
                continue
            cleaned_slug = raw_slug.strip()
            if any(ch.isspace() for ch in cleaned_slug):
                errs.append(f"ontology.concepts '{cleaned_slug}': slug must not contain whitespace")
                continue
            if ":" in cleaned_slug:
                c_ns, bare = cleaned_slug.split(":", 1)
                if c_ns == "core":
                    if bare not in _core_names:
                        errs.append(
                            f"ontology.concepts '{cleaned_slug}': unknown core concept '{bare}'"
                        )
                elif ns and c_ns != ns:
                    errs.append(
                        f"ontology.concepts '{cleaned_slug}': concept must belong to "
                        f"namespace '{ns}' or be bare"
                    )
            else:
                bare = cleaned_slug
                if bare and bare[0].isupper():
                    errs.append(
                        f"ontology.concepts '{cleaned_slug}': bare slug should be camelCase"
                    )
                if bare and ":" not in cleaned_slug and canonical_kind_axes(bare):
                    owners = canonical_kind_axes(bare)
                    errs.append(
                        f"ontology.concepts '{cleaned_slug}': '{bare}' is already in "
                        f"canonical vocabulary (core owns it as {' and '.join(owners)}) — "
                        f"use 'core:{bare}' to extend a core concept"
                    )
            full_slug = cleaned_slug if ":" in cleaned_slug else f"{ns}:{cleaned_slug}"
            scheme_role = entry.get("schemeRole") or entry.get("scheme_role") or "kind"
            if not isinstance(scheme_role, str) or scheme_role not in ("kind", "topic"):
                errs.append(
                    f"ontology.concepts '{cleaned_slug}': 'schemeRole' must be 'kind' or 'topic'"
                )
                continue
            scheme_slug = str(
                entry.get("scheme")
                or entry.get("scheme_slug")
                or entry.get("schemeSlug")
                or "core:objectTypes"
            ).strip()
            if scheme_role == "kind" and scheme_slug not in ALL_TYPE_SCHEME_SLUGS:
                errs.append(
                    f"ontology.concepts '{cleaned_slug}': unknown kind scheme '{scheme_slug}' "
                    f"(expected one of {', '.join(sorted(ALL_TYPE_SCHEME_SLUGS))})"
                )
            dup_key = (scheme_slug, full_slug)
            if dup_key in seen_slugs:
                errs.append(f"ontology.concepts: duplicate concept '{full_slug}' in scheme '{scheme_slug}'")
            seen_slugs.add(dup_key)

            status_val = entry.get("status", "live")
            if not isinstance(status_val, str) or status_val not in ("live", "deprecated", "superseded"):
                errs.append(
                    f"ontology.concepts '{cleaned_slug}': invalid status {status_val!r}"
                )
            for str_field in ("definition", "description", "scopeNote", "scope_note", "prefLabel", "pref_label"):
                if str_field in entry and entry[str_field] is not None and not isinstance(entry[str_field], str):
                    errs.append(f"ontology.concepts '{cleaned_slug}': '{str_field}' must be a string")
            for list_field in ("altLabels", "alt_labels"):
                if list_field in entry and entry[list_field] is not None:
                    val = entry[list_field]
                    if not isinstance(val, list) or not all(isinstance(x, str) and x.strip() for x in val):
                        errs.append(
                            f"ontology.concepts '{cleaned_slug}': '{list_field}' must be a list of non-empty strings"
                        )
            for link_field in ("broader", "related", "exactMatch", "subclassOf"):
                if link_field in entry and entry[link_field] is not None:
                    val = entry[link_field]
                    vals = [val] if isinstance(val, str) else val
                    if not isinstance(vals, list) or not all(isinstance(x, str) and x.strip() for x in vals):
                        errs.append(
                            f"ontology.concepts '{cleaned_slug}': '{link_field}' must be a string or list of strings"
                        )
            if "behavior" in entry and entry["behavior"] is not None:
                bhv = entry["behavior"]
                if not isinstance(bhv, dict):
                    errs.append(f"ontology.concepts '{cleaned_slug}': 'behavior' must be a mapping")
                else:
                    for bk in bhv:
                        if bk not in VALID_KINDDEF_KEYS:
                            errs.append(
                                f"ontology.concepts '{cleaned_slug}': unknown behavior key '{bk}'"
                            )
                    if ("altitude" in bhv
                            and bhv["altitude"] is not None
                            and (not isinstance(bhv["altitude"], str)
                                 or bhv["altitude"] not in VALID_ALTITUDES)):
                        errs.append(
                            f"ontology.concepts '{cleaned_slug}': 'behavior.altitude' must be one of "
                            f"{', '.join(ALTITUDE_ORDER)}, got {bhv['altitude']!r}"
                        )
            if ("altitude" in entry
                    and entry["altitude"] is not None
                    and (not isinstance(entry["altitude"], str)
                         or entry["altitude"] not in VALID_ALTITUDES)):
                errs.append(
                    f"ontology.concepts '{cleaned_slug}': 'altitude' must be one of "
                    f"{', '.join(ALTITUDE_ORDER)}, got {entry['altitude']!r}"
                )
        return errs

    # ── manifest guards (#12060) ───────────────────────────────────────

    def _validate_guards(self, ont: dict, ns: str, depends_on: object,
                         all_pack_kinds: set[str]) -> list[str]:
        """``ontology.guards`` — R1/R3 enforcement, at INSTALL and not at write.

        Two refusals, and they are exactly the two failure modes that would
        otherwise surface as a broken write months later (#12060 R3):

        * **R3a target closure** — every ``redirect`` target must resolve into
          ``core``, THIS pack's own namespace, or a pack named in ``depends_on``.
          A target resolved from the catalog instead would name a kind the graph
          cannot legally write, because the catalog is a SUPERSET of any one
          graph's partition (#5163).
        ⛔ R3a CLOSES TWO DIFFERENT THINGS AND BOTH ARE CHECKED HERE, but not at
        the same place, because only one of them has an answer at install:

        * the target's **NAMESPACE** — here, below; and
        * the target's **KIND** — here for THIS pack's own namespace, because it
          is the one kind list a single manifest can answer for (and only its
          ROUTING axes: ``objectKinds``/``documentKinds`` are the homes
          ``entity_route`` maps, while ``eventKinds``/``pointKinds``/
          ``actionKinds`` declare no layer at all);
        * the ``core`` KIND and the ``depends_on`` KIND — in
          ``guard_table_problems()``, which ``tortoise pack validate`` runs over
          the whole validated directory and ``domain_loader`` reports as
          ``guard_warnings`` after a catalog load. (The hosted
          ``validate_manifest`` route does not ask: it refuses an
          ``ontology.guards`` block outright, because a tenant manifest's guards
          never reach the write-time table.) It abstains only for a pack target whose namespace
          is NOT loaded (``_layer_of_kind`` reads the process's ambient catalog,
          so a pack kind invisible to it would false-refuse every legitimate
          cross-pack guard — round-2 review P1).

        Both gaps were measured before they were closed (round-7 review), each as
        "installs ``✓ Clean``, then degrades to ``fallback`` on every match":
        ``redirect: acme:konpekt`` (nobody's question) and ``redirect:
        core:WrokItem`` on the hosted route (the table had no caller there).

        * **R3b a core fallback** — every ``onConfusion`` entry must declare a
          ``fallback`` that is a CORE kind. The fallback is what the write-time
          ladder degrades to when the target's pack is not installed (R4), so a
          guard without one can only abstain — and an installable guard that can
          never act is a declaration that lies.

        Everything else here is SHAPE (so a malformed entry is a schema error
        instead of a silently dead guard). ⛔ A guard is never a reason to refuse
        a WRITE (#1934) — this runs once, in front of the person who chose the
        dependency, which is the only place a cross-pack error belongs.

        Both spellings of a kind are accepted in ``redirect``/``fallback``: bare
        means this pack's kind (the convention every other manifest reference
        follows), EXCEPT for a core kind, which manifests spell bare
        (``core:WorkItem`` and ``WorkItem`` both resolve to core).
        """
        from tortoise.kind_guards import (
            WHEN_PREDICATES,
            _pattern_needs_compile,
            core_kind_names,
            kind_forms,
        )
        from tortoise.kind_layers import (
            LAYERS,
            NIL_KINDS,
            SECTION_LAYERS,
            core_sections,
        )

        # The CLOSED key sets of a guard entry and of one `onConfusion` entry —
        # exactly the keys `pack_guards` reads, so "parsed" and "accepted" cannot
        # drift. `message` is there because `pack_guards` takes it as an alias of
        # `reason`; anything NOT here is a typo that would otherwise be read as
        # absent (see the loud refusal at both levels).
        # ⛔ EVERY CORE KIND A WRITE MAY NAME — the UNION of both sources, and
        # neither alone. `CORE_KINDS` misses the entire §5 SUBJECT vocabulary
        # (`organization`, `team`, `role`, `naturalPerson`, `legalPerson`, …):
        # measured, 33 forms live only in `core_kind_names()`. `core_kind_names()`
        # in turn misses 44 forms — the SECTION names (`Object`, `Subject`,
        # `Document`, …) among them, alongside the event/document/action/point
        # kinds. Round 6 used `CORE_KINDS`
        # alone and therefore REFUSED `fromKinds: [core:organization]` — a live
        # scope, and precisely the misfiling vocabulary this feature exists to fix
        # (round-7 review P1, measured: the redirect fires and the same file
        # accepts `core:organization` as a `fallback`).
        # ⛔ AND NOT THE NIL BUCKET. `other`/`core:other` are in the vocabulary but
        # no write can DECLARE one — `_named_layer_kinds({'objectKind': 'other'})`
        # is empty, so the door hands the guard NO declared kind — which means a
        # scope on it can never fire. It is refused below, with the empty-list
        # form named as the way an author actually asks for the NIL mode.
        _CORE_ANY_FORM = ({f"core:{k}" for k in CORE_KINDS} | set(CORE_KINDS)
                          | set(core_kind_names()))
        _NIL_FORMS = frozenset(NIL_KINDS)
        _GUARD_KEYS = frozenset({"kind", "layer", "onConfusion"})
        _CONFUSION_KEYS = frozenset({
            "rule", "when", "pattern", "redirect", "fallback", "reason",
            "message", "fromKinds", "fromLayers", "linkPredicate",
        })

        errors: list[str] = []
        guards = ont.get("guards")
        if guards is None:
            return errors
        if not isinstance(guards, list):
            return ["ontology.guards must be a list"]

        core_names = core_kind_names()
        core_layer = {k: SECTION_LAYERS[sec]
                      for k, sec in core_sections().items()}
        # The pack's OWN declared kinds, by the axis that declares them. An axis
        # IS a layer for the object/point/event axes. Two axes declare NO layer,
        # and a guard may not claim one for a kind they own:
        #   * `documentKinds` — a SOURCE genre (D10), not a layer;
        #   * `actionKinds` — ONTOLOGY v3.0 dissolved Action, so a kind declared
        #     there names a declared kind and never a node label (`VALID_ENTITY_
        #     TYPES` records the same fact), and `kind_layers.LAYERS` has no
        #     action layer to route it to.
        # Leaving the second out of this map made the manifest's `layer` the one
        # guard field NOTHING verified for such a kind — a wrong value installed
        # clean (round-3 review P3).
        own_layer: dict[str, str] = {}
        for kind_field, layer in (("objectKinds", "object"),
                                  ("pointKinds", "point"),
                                  ("eventKinds", "event")):
            for k in ont.get(kind_field, []) or []:
                if isinstance(k, str) and k:
                    own_layer[k] = layer
        allowed_ns = {"core"} | {str(d).strip() for d in (depends_on or [])
                                 if isinstance(d, str) and d.strip()}
        if ns:
            allowed_ns.add(str(ns))

        def _resolve_ref(ref: str) -> tuple[str, str | None]:
            """``(qualified kind, namespace-or-None)`` for a manifest reference."""
            if ":" in ref:
                _ns = ref.split(":", 1)[0]
                return ref, (None if _ns == "core" else _ns)
            if ref in core_names:
                return f"core:{ref}", None
            return f"{ns}:{ref}", (ns or None)

        def _layer_of(ref: str) -> str | None:
            """The layer the declaration under validation says ``ref`` has."""
            bare = ref.split(":", 1)[-1]
            if ref in core_names or f"core:{ref}" in core_layer or ref in core_layer:
                return core_layer.get(ref) or core_layer.get(f"core:{ref}")
            return own_layer.get(bare)

        seen_rules: set[str] = set()
        for i, entry in enumerate(guards):
            where = f"ontology.guards[{i}]"
            if not isinstance(entry, dict):
                errors.append(f"{where}: expected a map, got "
                              f"{type(entry).__name__}")
                continue
            # ⛔ THE KEY NAMES ARE PART OF THE SCHEMA, not just the values.
            # A misspelled key is invisible to every `.get()` below, so the entry
            # validates clean and compiles with that feature silently OFF —
            # worse than a bad value, which at least abstains. Measured:
            # `linkpredicate:` (lowercase) shipped a guard that redirected to a
            # role kind with NO abstention, and `fromKind:` (no `s`) turned a
            # scoped guard into a NIL-mode one, both with `✓ Clean` and rc 0.
            _unknown = sorted(set(entry) - _GUARD_KEYS)
            if _unknown:
                errors.append(
                    f"{where}: unknown key(s) "
                    f"{', '.join(repr(k) for k in _unknown)} — a misspelled key "
                    f"is read as absent, so the guard compiles with that feature "
                    f"silently OFF (known: {', '.join(sorted(_GUARD_KEYS))})")
            kind_ref = entry.get("kind")
            if not isinstance(kind_ref, str) or not kind_ref.strip():
                errors.append(f"{where}: missing required 'kind'")
                kind_ref = None
            else:
                qualified, _kns = _resolve_ref(kind_ref.strip())
                bare = qualified.split(":", 1)[-1]
                if not (qualified in core_names
                        or f"core:{qualified}" in core_names
                        or bare in all_pack_kinds):
                    errors.append(
                        f"{where}: kind '{kind_ref}' is neither a core kind nor "
                        f"a kind this pack declares — a guard must be about a "
                        f"kind the pack owns")
            layer = entry.get("layer")
            if layer not in LAYERS:
                errors.append(
                    f"{where}.layer: must be one of "
                    f"{', '.join(LAYERS)} (got {layer!r})")
            elif isinstance(kind_ref, str) and kind_ref.strip():
                # ⛔ The documentKinds refusal was DEAD CODE where it used to
                # live — one `elif` further down, behind a branch that had
                # already claimed every non-empty `kind_ref`, so a pack that
                # declared `documentKinds: [contract]` AND a guard on `contract`
                # validated CLEAN (round-2 review P2, measured). A document is a
                # `:Source` (D10), not an entity layer, so there is nothing a
                # guard could redirect; the check now runs FIRST, where it can
                # fire.
                if (":" not in kind_ref.strip()
                        and kind_ref.strip() in (ont.get("documentKinds") or [])):
                    errors.append(
                        f"{where}.layer: '{kind_ref}' is a documentKind (a "
                        f":Source genre, D10) — not a guardable entity layer")
                elif (":" not in kind_ref.strip()
                        and kind_ref.strip() in (ont.get("actionKinds") or [])
                        and kind_ref.strip() not in own_layer):
                    # ⛔ The SAME shape as the documentKinds refusal above, and the
                    # same verdict. `actionKinds` declares no layer — ONTOLOGY
                    # v3.0 dissolved Action, so no door writes an action kind and
                    # no layer can be verified for one — so a guard on a kind
                    # declared ONLY on that axis claimed a layer nothing would
                    # ever check (round-3 review P3, measured: a manifest whose
                    # guard said `layer: object` for an `actionKinds` kind
                    # validated CLEAN). A bare kind the pack ALSO declares on a
                    # real axis keeps its ordinary layer check and is not refused
                    # here — the refusal is only for a kind that axis alone owns.
                    errors.append(
                        f"{where}.layer: '{kind_ref}' is an actionKind — that "
                        f"axis declares no layer (ONTOLOGY v3.0 dissolved "
                        f"Action), so a guard cannot claim a layer for it")
                else:
                    declared_layer = _layer_of(kind_ref.strip())
                    if declared_layer is not None and declared_layer != layer:
                        errors.append(
                            f"{where}.layer: '{kind_ref}' is declared on the "
                            f"{declared_layer} layer, not '{layer}'")

            confusions = entry.get("onConfusion")
            if not isinstance(confusions, list) or not confusions:
                errors.append(f"{where}.onConfusion: must be a non-empty list")
                continue
            for j, c in enumerate(confusions):
                cw = f"{where}.onConfusion[{j}]"
                if not isinstance(c, dict):
                    errors.append(f"{cw}: expected a map")
                    continue
                # ⛔ `is None`, NOT `or` (round-16 review P3, measured): `or`
                # conflated ABSENT with FALSY, so `rule: []` / `{}` / `0` / `false`
                # slipped past the refusal below and silently got the synthetic id
                # — 4 of 7 malformed shapes bypassing a guard whose own message
                # says "must be a non-empty string".
                rule = c.get("rule")
                if rule is None:
                    rule = f"{ns}:{kind_ref}:{j}"
                elif not isinstance(rule, str) or not rule.strip():
                    # ⛔ `rule: [r1]` raised `TypeError: unhashable type: 'list'`
                    # out of `_validate` — on THIS feature's own surface, one
                    # side of the seen_rules dedupe (round-15 review P2,
                    # measured). The id is echoed into every problem string, so a
                    # non-string one breaks the report as well as the dedupe.
                    errors.append(
                        f"{cw}.rule: must be a non-empty string — got "
                        f"{type(rule).__name__}")
                    rule = f"{ns}:{kind_ref}:{j}"
                if rule in seen_rules:
                    errors.append(f"{cw}: duplicate rule id '{rule}'")
                seen_rules.add(str(rule))
                when = c.get("when", "nameMatches")
                if when not in WHEN_PREDICATES:
                    errors.append(
                        f"{cw}.when: must be one of "
                        f"{', '.join(WHEN_PREDICATES)} (got {when!r})")
                pattern = c.get("pattern")
                # ⛔ ONE PREDICATE, BOTH GATES (review P2, measured): the
                # runtime skips a blank pattern (`re.compile("")` matches every
                # name, one guard then redirecting every write that declares no
                # kind), so accepting `"   "` here blessed a guard that could
                # never fire — `pack validate` said `✓ Clean` over a rule the
                # runtime dropped with only a log line.
                if not isinstance(pattern, str) or not pattern.strip():
                    errors.append(f"{cw}.pattern: required non-empty string")
                elif _pattern_needs_compile(str(when)):
                    # Only a REGEX predicate is compiled. `nameStartsWith` reads
                    # its pattern as a LITERAL (the runtime does not compile it),
                    # so compiling here refused a prefix that happens to contain
                    # a metacharacter — a legal rule rejected at install while
                    # the guard's own spec says the prefix is literal.
                    try:
                        re.compile(pattern, re.IGNORECASE)
                    except re.error as exc:
                        errors.append(f"{cw}.pattern: does not compile ({exc})")
                # ⛔ `message` IS AN ACCEPTED ALIAS (round-18 review P3, measured):
                # `_CONFUSION_KEYS` includes it precisely because `kind_guards`
                # reads `reason or message`, and the comment above that set says
                # the two cannot drift — but this arm demanded `reason` alone, so
                # a manifest spelling only `message` was refused at install while
                # the runtime would have honoured it. One owner of "which key
                # carries the reason", not two.
                _reason = c.get("reason")
                if _reason is None:
                    _reason = c.get("message")
                if not isinstance(_reason, str) or not _reason.strip():
                    errors.append(
                        f"{cw}.reason: required — a redirect the caller cannot "
                        f"explain is a redirect it cannot judge")

                target = c.get("redirect")
                if not isinstance(target, str) or not target.strip():
                    errors.append(f"{cw}.redirect: required")
                else:
                    _qualified, tns = _resolve_ref(target.strip())
                    _bare = _qualified.split(":", 1)[-1] if ":" in _qualified \
                        else _qualified
                    # ⛔ ONLY TWO AXES ARE HOMES. `entity_route` maps
                    # `objectKinds` and `documentKinds` into the entity layer;
                    # an `eventKinds`/`pointKinds`/`actionKinds` declaration is
                    # NOT a routable home (`actionKinds` contributes no spec entry
                    # at all). Measured, round-7 review: `redirect: acme:activate`
                    # with `actionKinds: [activate]` validated `✓ Clean` and then
                    # resolved to `fallback` with `skipped.reason =
                    # 'no-usable-home'` — the dead-guard shape this arm exists to
                    # close, reachable through three of the five axes. The SCOPE
                    # check (`fromKinds`, below) stays on `all_pack_kinds` on
                    # purpose: a scope is matched by the declared STRING (open
                    # vocabulary), a target needs a HOME.
                    #
                    # ⛔ AND `documentKinds` IS BOTH A HOME *AND* NOT A GUARDABLE
                    # LAYER, which looks contradictory until you ask which
                    # authority is speaking: `entity_route("dev:architectureDoc")
                    # == "object"` — the kind INDEX puts document kinds in the
                    # entity partition — while the guard-ON-a-kind check above
                    # refuses a `documentKinds` kind because D10 says a document
                    # write routes to a `:Source` keyed `url` on the DIRECT write
                    # path. A redirect HOME is a classifier target; D10 governs
                    # the write that a caller issues directly. Both hold, and the
                    # next reader holding D10 must not "tidy" the other away.
                    _routable_own = {
                        k for axis in ("objectKinds", "documentKinds")
                        for k in (ont.get(axis) or [])
                        if isinstance(k, str) and k}
                    if tns is not None and tns not in allowed_ns:
                        errors.append(
                            f"{cw}.redirect: '{target}' targets namespace "
                            f"'{tns}', which this pack neither owns nor declares "
                            f"in depends_on — either add the dependency or "
                            f"redirect to a core kind (R1/R3)")
                    elif tns is not None and tns == (ns or None) \
                            and _bare not in _routable_own:
                        # THIS PACK'S OWN NAMESPACE IS THE ONE KIND LIST INSTALL
                        # HAS IN HAND, so a typo here is knowable and must be
                        # refused — nothing else asks (the installed-set check is
                        # write-time, and it silently degrades). Measured before
                        # the arm: `redirect: acme:konpekt` printed `✓ Clean`,
                        # exit 0. A `core` typo is the TABLE's question, and a
                        # `depends_on` namespace belongs to the install route,
                        # which has every pack loaded (`guard_table_problems(
                        # pack_kinds=…)`) — so each defect has exactly ONE gate.
                        _axis = next(
                            (kf for kf in KIND_FIELDS
                             if _bare in (ont.get(kf) or [])), None)
                        if _axis and _axis not in ("objectKinds",
                                                   "documentKinds"):
                            errors.append(
                                f"{cw}.redirect: '{target}' is declared under "
                                f"ontology.{_axis}, which routes to no entity "
                                f"layer — it cannot be a redirect home, so the "
                                f"guard would degrade to its fallback on every "
                                f"match")
                        else:
                            errors.append(
                                f"{cw}.redirect: '{target}' is this pack's own "
                                f"namespace but names no kind it declares — the "
                                f"guard would degrade to its fallback on every "
                                f"match, and a redirect that never happens is a "
                                f"declaration that lies")
                fb = c.get("fallback")
                if not isinstance(fb, str) or not fb.strip():
                    errors.append(
                        f"{cw}.fallback: required — a guard whose target is "
                        f"unavailable must degrade to a CORE kind (R3)")
                else:
                    _fq, fns = _resolve_ref(fb.strip())
                    if fns is not None or not (
                            kind_forms(_fq) & core_names):
                        errors.append(
                            f"{cw}.fallback: '{fb}' is not a core kind — the "
                            f"fallback is the one home that always exists, so it "
                            f"cannot itself depend on a pack (R3)")
                # ⛔ THE CONTAINER FIRST (round-17 review P2, measured):
                # `fromKinds: 7` raised `TypeError: 'int' object is not
                # iterable` out of `_validate`, rendered by `load_all` as
                # `✗ acme: 'int' object is not iterable` — no field, no index.
                # And `or []` conflated FALSY with ABSENT exactly as the
                # `rule` arm above ONCE did (round 16 fixed it there; that arm
                # now refuses a falsy id by name):
                # `fromKinds: 0` / `false` / `{}`
                # loaded `✓ Clean` as NIL mode, and a scalar `'widget'` was
                # char-split into six one-letter "kinds".
                _fk_list = c.get("fromKinds")
                if _fk_list is not None and not isinstance(_fk_list, list):
                    errors.append(
                        f"{cw}.fromKinds: must be a list — got "
                        f"{type(_fk_list).__name__}")
                    _fk_list = []
                for fk in _fk_list or []:
                    if not isinstance(fk, str) or not fk.strip():
                        errors.append(f"{cw}.fromKinds: entries must be kinds")
                        continue
                    # ⛔ THE R1 CLOSURE, applied to the SCOPE and not only to the
                    # target. A bare entry means this pack's own kind (the
                    # manifest convention, and the spelling the `kind:` field of
                    # this same entry uses) — so qualify it exactly as
                    # `kind_guards._qualify` will, then hold it to the same
                    # closure `redirect` is held to. Unqualified, `fromKinds:
                    # [invoice]` compiled to a form no write can declare and the
                    # guard was DEAD in every mode while this gate printed
                    # `✓ Clean` — a false PASS on the gate whose own docstring
                    # says an installable guard that can never act is a
                    # declaration that lies (`kind_guards` round-3 review).
                    _fkq, _fkns = _resolve_ref(fk.strip())
                    if _fkns is not None and _fkns not in allowed_ns:
                        errors.append(
                            f"{cw}.fromKinds: '{fk}' names namespace "
                            f"'{_fkns}', which this pack neither owns nor "
                            f"declares in depends_on (R1)")
                    # ⛔ ``all_pack_kinds`` — every kind ANY axis of ANY pack
                    # declares — and NOT ``own_layer``. Round-5 narrowed this to
                    # the entity axes on the theory that ``_named_layer_kinds``
                    # (which does exclude ``documentKinds``/``actionKinds``)
                    # proved no write could declare one. It does not: that
                    # function reads the layer PROP's VALUE, and the value is
                    # caller input over a deliberately OPEN vocabulary. Measured
                    # (round-6 review P2): with
                    # ``documentKinds: [brief]`` + ``fromKinds: [brief]``,
                    # ``sdk.create_object('brief-9', objectKind='acme:brief')``
                    # REDIRECTED — the scope was live — while the narrowed gate
                    # had refused it at install. A gate that refuses a scope the
                    # runtime demonstrably fires is a FALSE BLOCK, the same
                    # category of lie as the dead guard it was meant to catch.
                    elif (_fkns is not None and _fkns == (ns or None)
                          and _fkq.split(":", 1)[-1] not in all_pack_kinds):
                        errors.append(
                            f"{cw}.fromKinds: '{fk}' is this pack's own "
                            f"namespace but no kind it declares — a scope no "
                            f"write to this pack can ever match")
                    # ⛔ AND A CORE SCOPE THAT NAMES NO CORE KIND — against the
                    # UNION of both core vocabularies (`_CORE_ANY_FORM`), never
                    # one of them: `core:brief` and `core:organization` are both
                    # declared core kinds, so a scope on either can fire and
                    # refusing it would be the same false block as the arm above.
                    # ``ns`` must be non-empty or `_resolve_ref` answers `":kind"`
                    # for a bare name and this arm would report a missing
                    # namespace as a core typo (round-6 review P3).
                    elif (_fkns is None and ns
                          and _fkq not in _CORE_ANY_FORM
                          and _fkq.split(":", 1)[-1] not in _CORE_ANY_FORM):
                        errors.append(
                            f"{cw}.fromKinds: '{fk}' is a core scope but names "
                            f"no core kind — a scope no write can ever match")
                    # ⛔ AND THE NIL BUCKET IS NOT A SCOPE. `other`/`core:other`
                    # ARE in the vocabulary, so the arm above accepts them — but
                    # no write can DECLARE one: `_named_layer_kinds` drops the NIL
                    # and the door hands the guard no declared kind, so a scope on
                    # it can NEVER fire (measured, round-7 review P2). The author
                    # who wanted the NIL mode wrote the wrong thing sympathetically:
                    # the empty list IS that mode, so the refusal names it.
                    elif (_fkq.split(":", 1)[-1] in _NIL_FORMS
                          or _fkq in _NIL_FORMS):
                        errors.append(
                            f"{cw}.fromKinds: '{fk}' is the NIL bucket — no write "
                            f"can DECLARE 'other', so this scope can never fire; "
                            f"an empty fromKinds is how a guard asks for the "
                            f"unnamed/NIL mode")
                # ⛔ A `linkPredicate` the runtime does not know is a guard that
                # abstains for ever, and one that names no key of
                # `LINK_PREDICATES` at all is a typo the install gate used to
                # accept (`holdRole` vs `holdsRole`) with a `✓ Clean` verdict.
                _lp = c.get("linkPredicate")
                if _lp is not None:
                    from tortoise.kind_guards import LINK_PREDICATES
                    if not isinstance(_lp, str) or _lp not in LINK_PREDICATES:
                        errors.append(
                            f"{cw}.linkPredicate: {_lp!r} is not a predicate the "
                            f"write path knows ({', '.join(sorted(LINK_PREDICATES))}) "
                            f"— an unknown one abstains for ever")
                # ⛔ AND THE KEY ITSELF. Checking the VALUE only covers the typo
                # the round set out to fix and not the one beside it: a
                # misspelled KEY (`linkpredicate:`, `fromKind:`) is invisible to
                # `c.get(...)`, so the entry validates clean and compiles with
                # the feature OFF — worse than a bad value, which at least
                # abstains. `linkpredicate:` therefore shipped a guard that
                # redirected to a role kind with NO abstention (measured: `✓
                # Clean`, rc 0, `link_predicate = None`, redirect applied), and
                # `fromKind:` (no `s`) turned a scoped guard into a NIL-mode one
                # silently. Unknown keys are refused, exactly as `pack_values`
                # refuses an unknown entry key.
                _unknown = sorted(set(c) - _CONFUSION_KEYS)
                if _unknown:
                    errors.append(
                        f"{cw}: unknown key(s) {', '.join(repr(k) for k in _unknown)} "
                        f"— a misspelled key is read as absent, so the guard "
                        f"compiles with that feature silently OFF (known: "
                        f"{', '.join(sorted(_CONFUSION_KEYS))})")
                _fl_list = c.get("fromLayers")
                if _fl_list is not None and not isinstance(_fl_list, list):
                    errors.append(
                        f"{cw}.fromLayers: must be a list — got "
                        f"{type(_fl_list).__name__}")
                    _fl_list = []
                elif isinstance(_fl_list, list) and not _fl_list:
                    # ⛔ AN EMPTY SCOPE IS A DEAD GUARD (round-19 review P2,
                    # measured): `fromLayers: []` matched no layer, so
                    # `from_layers=()` compiled a confusion that could never
                    # fire — and BOTH gates called it `✓ Clean`. `fromKinds: []`
                    # is different and stays legal: there `()` is the documented
                    # NIL mode, a real scope.
                    errors.append(
                        f"{cw}.fromLayers: must name at least one entity layer "
                        f"— an empty list can never match, so the guard would be "
                        f"dead; omit the key to guard both layers")
                for fl in _fl_list or []:
                    if fl not in ("subject", "object"):
                        errors.append(
                            f"{cw}.fromLayers: '{fl}' is not an entity layer")
        return errors

    # ── Cross-pack validation ──────────────────────────────────────────

    def check_guard_table(self) -> dict[str, list[str]]:
        """#12060 — the guard TABLE's coherence for the packs just loaded.

        ⛔ NOT inside :meth:`load_all`, and that is not style: the table's
        ``_layer_of_kind`` compiles the kind-index spec, which builds its OWN
        ``PackRegistry(...).load_all()`` (``value_extractor.compile_kind_index_spec``)
        — measured as a ``RecursionError`` that isolated two shipped packs and
        timed out every test that touched the catalog. Call it AFTER the load,
        where every pack is present, which is what ``domain_loader`` does.
        (That call site holds a NON-reentrant lock, so nothing on this path may
        call back into ``_get_registry``: it would deadlock rather than raise.)

        Covers the two questions ONE manifest cannot answer: the ``core`` target
        kind and the ``depends_on`` target kind (both need the table and the
        loaded set). ``_validate_guards`` answers the rest per manifest.

        NON-BLOCKING on purpose — the catalog load is deliberately fail-open for
        cross-pack questions (``unresolved_refs`` reports, ``validate_manifest``
        refuses, and ``tortoise pack validate`` is what gates). Silence is not an
        option either: a pack dropped into ``$TORTOISE_PACKS_DIR`` used to load
        clean with a guard that could never fire (round-8 review P2).
        """
        self.guard_warnings = {}
        try:
            from tortoise.kind_guards import guard_table_problems, pack_guards

            confusions: list = []
            for ns in sorted(self.packs):
                declared = getattr(self.packs[ns], "guards", None)
                # `is not None`: one gate for all three callers of `pack_guards`
                # (a manifest cannot carry a falsy non-sequence — `_validate`
                # refuses it — but three spellings of the same gate is how the
                # reader's warning became unreachable once already).
                if declared is not None:
                    confusions.extend(pack_guards(ns, declared))
            if not confusions:
                # ⛔ NO DECLARED GUARDS IS THE COMMON CASE, and the table compile
                # is not free: `_layer_of_kind` builds its own registry to read
                # the kind-index spec (measured +0.40 s per process on the 7-pack
                # catalog, and two extra `load_all` calls — a fallback-chain test
                # counts them). Nothing declared ⇒ nothing PACK-side to report.
                # ⛔ AND THAT INCLUDES THE CORE TABLE, deliberately: the core
                # confusions are a CONSTANT validated by this repo's own test
                # suite, not something a user's catalog load can answer for, so a
                # load does not pay the compile to re-check a static table. A
                # BROKEN core entry is still reported — by the leftover arm below —
                # as soon as any pack declares a guard.
                return self.guard_warnings
            kinds = {
                ns: list(getattr(self.packs[ns], "object_kinds", None) or [])
                + list(getattr(self.packs[ns], "document_kinds", None) or [])
                for ns in self.packs
            }
            # ⛔ ATTRIBUTED BY `declaring_pack`, NEVER BY STRING PREFIX (round-10
            # review P2, measured): the manifest's `rule` id is echoed verbatim
            # into every problem string and a BARE id is legitimate — the docs'
            # own example is `rule: repo-slug-is-not-a-person` — so a prefix match
            # on `"<ns>:"` found no owner and silently DROPPED the problem
            # (`guard_warnings == {}` for a guard with an unrouted target). Asking
            # the table one namespace at a time makes the attribution structural.
            #
            # ⛔ AND THE CORE TABLE'S OWN PROBLEMS ARE NOT A PACK'S (round-11
            # review P3, measured): `guard_table_problems` always seeds
            # `CORE_CONFUSIONS`, so the per-namespace call returns the core
            # problems too — they were appended to EVERY pack's bucket and logged
            # as `pack <ns>: guard — …`, blaming `acme` and `beta` for a defect in
            # neither manifest, and making the leftover arm below unreachable
            # (every core problem counted as "attributed"). Asked once, logged
            # once by the leftover arm; never bucketed to a pack.
            core_only = {p for p in guard_table_problems(
                [], include_catalog=False, pack_kinds=kinds)}
            # ⛔ `attributed` MUST START EMPTY. Seeding it with `core_only` was
            # the round-12 shape's own defect (round-12 review P2, measured): the
            # full-list call returns exactly `core_only ∪ ⋃_ns own(ns)`, so every
            # core problem counted as "already attributed" and the leftover arm —
            # the ONLY reporter a core problem has — became unreachable. The fix
            # moved core problems from *mis-blamed on every pack* to *silent*,
            # which is worse. They are excluded from every pack bucket above and
            # logged exactly once by the leftover arm below.
            attributed: set[str] = set()
            for ns in sorted(self.packs):
                own = [c for c in confusions if c.declaring_pack == ns]
                if not own:
                    continue
                for problem in guard_table_problems(
                        own, include_catalog=False, pack_kinds=kinds):
                    if problem in core_only:
                        continue
                    self.guard_warnings.setdefault(ns, []).append(problem)
                    attributed.add(problem)
            for problem in guard_table_problems(
                    confusions, include_catalog=False, pack_kinds=kinds):
                if problem not in attributed:
                    log.warning("pack catalog: guard — %s", problem)
        except Exception as exc:  # noqa: BLE001, RUF100 — advisory, never raises
            log.debug("pack_registry: guard-table check skipped (%s)", exc)
            return self.guard_warnings
        for ns in sorted(self.guard_warnings):
            for msg in self.guard_warnings[ns]:
                log.warning("pack %s: guard — %s", ns, msg)
        return self.guard_warnings

    def _validate_cross_pack_refs(self) -> None:
        """Validate that all kind references resolve across packs.

        Called after load_all() populates all packs. Checks:
          1. Every relation's fromKind/toKind values reference known kinds.
          2. Every equivalentTo target references a kind in another loaded pack.
          3. Every kindDefs nearMisses target resolves (R6 §3.5).
          4. Every chain step resolves — bare steps may be this pack's own
             kinds, core kinds, or kinds declared by exactly ONE other pack
             (ambiguous bare names are errors, R6 §3.2 / plan W-5 failure b).

        An UNRESOLVABLE reference lands in one of two buckets (#2781):

          * ``self.errors`` — a typo. The namespace resolves but the kind does
            not, or a bare name resolves nowhere and the declaring pack's own
            ``depends_on`` is fully satisfied. The pack is isolated.
          * ``self.unresolved_refs`` — a MISSING PACK. A namespaced ref whose
            namespace is not loaded, or any unresolvable ref whose declaring
            pack also has a ``depends_on`` entry that is not loaded. The pack
            stays loaded; the diagnostic names the missing pack.

        See ``_missing_pack_explanation`` for why those two clauses are
        evidence of absence rather than leniency.
        """
        # Rebuilt (never appended to): load_all re-runs this pass against the
        # post-isolation surviving set and unresolved keys keep their packs, so
        # an append would duplicate every message on the second pass.
        self.unresolved_refs = {}

        # Build the set of all known kinds (core + all packs)
        all_known = self._all_known_kinds()
        loaded = set(self.packs)

        # #2781: declared dependencies that are not loaded. This is BOTH a
        # report (below) and the evidence clause `_missing_pack_explanation`
        # uses to tell a MISSING PACK from a typo for a bare kind name.
        missing_deps: dict[str, list[str]] = {
            ns: [d for d in pack.depends_on if d not in loaded]
            for ns, pack in self.packs.items()
        }
        for ns, deps in missing_deps.items():
            for dep in deps:
                self.unresolved_refs.setdefault(ns, []).append(
                    f"depends_on: declared dependency '{dep}' is not loaded — "
                    f"install pack '{dep}' (the pack stays loaded; its "
                    f"references into '{dep}' are unresolved)"
                )

        # Bare-name index for single-namespace resolution (chain steps,
        # nearMisses): bare kind name → full 'ns:kind' forms.
        bare_index: dict[str, list[str]] = {}
        for full in all_known:
            if ":" in full:
                _ns, kind = full.split(":", 1)
                bare_index.setdefault(kind, []).append(full)

        # The relation nearMisses universe (#7852): a relation may be confused
        # with another predicate or with another semantics value, so both are
        # valid targets. Predicates are declared and matched BARE by contract
        # (#2030), so a target is bare too.
        all_predicates = set(CORE_PREDICATES) | set(SEMANTICS_VALUES)
        for _ns, _pack in self.packs.items():
            all_predicates.update(
                r.get("predicate") for r in _pack.relations if r.get("predicate")
            )

        # Check every relation's fromKind/toKind
        # Also validate acyclic depends_on DAG (Tarjan SCC, attributing every
        # member of every cycle), declared cross-pack depends_on, and pack
        # ownership (at least one endpoint belongs to the declaring pack).
        dep_adj: dict[str, list[str]] = {}
        for _ns in sorted(self.packs):
            _pack_obj = self.packs[_ns]
            _norm_deps = sorted({
                str(d).strip()
                for d in (_pack_obj.depends_on or [])
                if str(d).strip()
            })
            dep_adj[_ns] = [d for d in _norm_deps if d in self.packs]

        _tarjan_idx = 0
        _tarjan_indices: dict[str, int] = {}
        _tarjan_lowlink: dict[str, int] = {}
        _tarjan_stack: list[str] = []
        _tarjan_on_stack: set[str] = set()
        _cyclic_sccs: list[list[str]] = []

        def _strongconnect(v: str) -> None:
            nonlocal _tarjan_idx
            _tarjan_indices[v] = _tarjan_idx
            _tarjan_lowlink[v] = _tarjan_idx
            _tarjan_idx += 1
            _tarjan_stack.append(v)
            _tarjan_on_stack.add(v)
            for w in dep_adj.get(v, ()):
                if w not in _tarjan_indices:
                    _strongconnect(w)
                    _tarjan_lowlink[v] = min(_tarjan_lowlink[v], _tarjan_lowlink[w])
                elif w in _tarjan_on_stack:
                    _tarjan_lowlink[v] = min(_tarjan_lowlink[v], _tarjan_indices[w])
            if _tarjan_lowlink[v] == _tarjan_indices[v]:
                scc: list[str] = []
                while True:
                    w = _tarjan_stack.pop()
                    _tarjan_on_stack.remove(w)
                    scc.append(w)
                    if w == v:
                        break
                if len(scc) > 1 or (len(scc) == 1 and scc[0] in dep_adj.get(scc[0], ())):
                    _cyclic_sccs.append(sorted(scc))

        for _ns in sorted(self.packs):
            if _ns not in _tarjan_indices:
                _strongconnect(_ns)

        for _scc in _cyclic_sccs:
            _cycle_label = " -> ".join([*_scc, _scc[0]]) if len(_scc) == 1 else ", ".join(_scc)
            for _member in _scc:
                self.errors.setdefault(_member, []).append(
                    f"depends_on: circular pack dependency detected ({_cycle_label}) — "
                    f"move cross-pack relations into the dependent pack so "
                    f"depends_on stays acyclic"
                )

        for ns, pack in self.packs.items():
            rel_pack_kinds = self._pack_kind_set(pack)
            declared_deps = {str(d).strip() for d in (pack.depends_on or []) if str(d).strip()}
            for rel in pack.relations:
                pred = rel.get("predicate", "?")
                fk = rel.get("fromKind", "")
                tk = rel.get("toKind", "")
                if fk and tk:
                    end_namespaces = {
                        (val.split(":", 1)[0] if ":" in val else "core")
                        for val in (fk, tk)
                    }
                    if ns not in end_namespaces:
                        self.errors.setdefault(ns, []).append(
                            f"relation '{pred}' ({fk} -> {tk}) involves no kind owned by "
                            f"pack '{ns}' — Core <-> Core relations belong in "
                            f"CORE_RELATIONS; foreign relations belong in their owning pack"
                        )
                    for ref_ns in sorted(end_namespaces):
                        if ref_ns not in (ns, "core") and ref_ns in loaded and ref_ns not in declared_deps:
                            self.errors.setdefault(ns, []).append(
                                f"relation '{pred}' ({fk} -> {tk}) references pack "
                                f"'{ref_ns}' without declaring '{ref_ns}' in depends_on"
                            )
                for direction in ("fromKind", "toKind"):
                    kind_val = rel.get(direction, "")
                    if not kind_val:
                        continue  # old-format, already validated
                    # #7848: resolve through the SAME helper chains/nearMisses
                    # use, so a `core:<kind>` reference (a core camelCase kind
                    # such as `core:deployment`) resolves here too. The old
                    # `kind_val not in all_known` test rejected it, because
                    # `_all_known_kinds()` stores core kinds BARE — which left a
                    # pack unable to point a relation at a core camelCase kind
                    # without re-declaring it (the deformation #7848 fixes).
                    # WIDENING only: every previously-valid ref still resolves.
                    # (No `ambiguous` branch: `_validate` rejects an unprefixed
                    # camelCase relation ref before this pass, and only a bare
                    # ref can be ambiguous.)
                    status = self._resolve_kind_ref(
                        kind_val, rel_pack_kinds, all_known, bare_index)
                    if status == "unknown":
                        self._report_unresolved(
                            ns, f"relation '{pred}': {direction} '{kind_val}'",
                            kind_val, loaded, missing_deps[ns])

                # #7852: every relation nearMisses target resolves to a
                # declared predicate or a semantics value — the same split
                # kindDefs uses (shape per-manifest, resolution here, because a
                # bare name is not decidable from one manifest alone).
                # #9663: resolution shares the ONE #2781 bucket decision
                # (`_record_unresolved`) the relation ENDPOINTS above use, rather
                # than writing straight to `self.errors`. A relation may
                # legitimately name another pack's PREDICATE as its near-miss
                # (`constrainedBy` vs venture's `gatedBy`), and a pack that
                # DECLARED that dependency must be reported as having a missing
                # peer — not isolated as if it had a typo, which is what an error
                # here does. Measured on a catalog with `venture` removed:
                # `gatedBy` went to `errors` and `unresolved_refs` stayed empty,
                # so the whole pack was dropped with no diagnostic naming the
                # pack to install.
                #
                # #9663: that gate must NOT swallow a NAMESPACED ref here. The
                # universe this ref resolves against is predicates + semantics
                # values, and those are declared BARE by contract (#2030) — the
                # engine emits and matches them bare. `venture:holds` therefore
                # matches nothing a bare-conforming catalog can supply, so
                # "install pack 'venture'" cannot make it resolve;
                # `bare_only=True` keeps it fatal. (The one way it does resolve:
                # `_validate` only checks a declared predicate's first
                # character, so a pack could itself declare
                # `predicate: venture:holds` — nothing in the shipped catalog
                # does, and rejecting it is a behaviour change filed
                # separately, #9760.)
                # A BARE target still takes the gate, because naming a sibling
                # pack's predicate is the documented, legitimate use of
                # `depends_on` (`constrainedBy` vs venture's `gatedBy`).
                for target in rel.get("nearMisses", []) or []:
                    if target in all_predicates:
                        continue
                    self._record_unresolved(
                        ns,
                        f"relation '{pred}': nearMisses target '{target}' does "
                        f"not resolve to any declared predicate or semantics "
                        f"value (core or loaded pack)",
                        target, loaded, missing_deps[ns], bare_only=True)

            # Check every equivalentTo target resolves
            for kind, targets in pack.kind_equivalences.items():
                for target in targets:
                    if target not in all_known:
                        self._report_unresolved(
                            ns, f"equivalentTo: target '{target}' (for '{kind}')",
                            target, loaded, missing_deps[ns])

            # Manifest v3.1 (#1026): resolve every kind reference the v3.1
            # extraction slots declare. SHAPE was checked per-manifest in
            # _validate; RESOLUTION needs every pack loaded, which is why it
            # happens here — the same split `relations` uses. Without this the
            # slots were the one place a ref was accepted and handed to nobody,
            # so a dangling `ns:kind` validated clean.
            v31_kinds = self._pack_kind_set(pack)
            v31_extraction = pack.extraction or {}
            v31_refs: list[tuple[str, str]] = [
                (f"extraction.entityCues: '{kind}'", kind)
                for kind in (v31_extraction.get("entityCues") or {})
            ]
            for idx, tpl in enumerate(
                    v31_extraction.get("relationTemplates") or []):
                if not isinstance(tpl, dict):
                    continue
                for side in ("fromKind", "toKind"):
                    ref = tpl.get(side)
                    if isinstance(ref, str) and ref.strip():
                        v31_refs.append(
                            (f"extraction.relationTemplates[{idx}].{side}", ref))
            for label, ref in v31_refs:
                status = self._resolve_kind_ref(
                    ref, v31_kinds, all_known, bare_index)
                if status == "unknown":
                    self._report_unresolved(
                        ns, label, ref, loaded, missing_deps[ns])
                elif status == "ambiguous":
                    self.errors.setdefault(ns, []).append(
                        f"{label} is ambiguous — declared by multiple packs; "
                        f"use 'namespace:kind'"
                    )

            # Manifest v3 (R6 §3.1/§3.5): every nearMisses target resolves
            pack_kinds = self._pack_kind_set(pack)
            for kind, kd in pack.kind_defs.items():
                for target in kd.get("nearMisses", []):
                    status = self._resolve_kind_ref(
                        target, pack_kinds, all_known, bare_index
                    )
                    if status == "unknown":
                        self._report_unresolved(
                            ns, f"kindDefs '{kind}': nearMisses target '{target}'",
                            target, loaded, missing_deps[ns])
                    elif status == "ambiguous":
                        msg = (
                            f"kindDefs '{kind}': nearMisses target '{target}' is "
                            f"ambiguous — declared by multiple packs; "
                            f"use 'namespace:kind'"
                        )
                        self.errors.setdefault(ns, []).append(msg)

            # Manifest v3 (R6 §3.2/§3.5): every chain step resolves
            for chain in pack.chains:
                cid = chain.get("id", "?")
                for step in chain.get("steps", []):
                    status = self._resolve_kind_ref(
                        step, pack_kinds, all_known, bare_index
                    )
                    if status == "unknown":
                        self._report_unresolved(
                            ns, f"chain '{cid}': step '{step}'", step,
                            loaded, missing_deps[ns])
                    elif status == "ambiguous":
                        msg = (
                            f"chain '{cid}': step '{step}' is ambiguous — "
                            f"declared by multiple packs; use 'namespace:kind'"
                        )
                        self.errors.setdefault(ns, []).append(msg)

            # Phase 4 (#15784): validate unified ontology.concepts SKOS links
            if pack.concepts:
                _core_concept_names = _core_seeded_concept_names()
                # Topic-role concepts declared in loaded packs are valid SKOS link targets too.
                _all_declared_concepts: set[str] = set()
                _pack_declared_concepts: set[str] = set()
                for _p_ns, _p in self.packs.items():
                    if _p.concepts:
                        for _, _, _pfs, _, _, _ in _iter_concepts_entries(_p.concepts, _p_ns):
                            _all_declared_concepts.add(_pfs)
                            if _p_ns == ns:
                                _pack_declared_concepts.add(_pfs)
                                _pack_declared_concepts.add(_pfs.split(":", 1)[-1])
                for _ks, _rs, _fs, _sc, _sr, _item in _iter_concepts_entries(pack.concepts, ns):
                    for link_field in ("broader", "related", "exactMatch", "subclassOf"):
                        raw_targets = _item.get(link_field)
                        if not raw_targets:
                            continue
                        targets = [raw_targets] if isinstance(raw_targets, str) else raw_targets
                        if not isinstance(targets, list):
                            continue
                        for tgt in targets:
                            if not isinstance(tgt, str) or not tgt.strip():
                                continue
                            tgt_clean = tgt.strip()
                            if tgt_clean.startswith("core:"):
                                if tgt_clean[5:] in _core_concept_names:
                                    continue
                                self._report_unresolved(
                                    ns, f"concepts '{_fs}': {link_field} target '{tgt_clean}'",
                                    tgt_clean, loaded, missing_deps[ns],
                                )
                                continue
                            if tgt_clean in _pack_declared_concepts or tgt_clean in _all_declared_concepts:
                                continue
                            status = self._resolve_kind_ref(
                                tgt_clean, pack_kinds, all_known, bare_index
                            )
                            if status == "unknown":
                                self._report_unresolved(
                                    ns, f"concepts '{_fs}': {link_field} target '{tgt_clean}'",
                                    tgt_clean, loaded, missing_deps[ns],
                                )
                            elif status == "ambiguous":
                                self.errors.setdefault(ns, []).append(
                                    f"concepts '{_fs}': {link_field} target '{tgt_clean}' is "
                                    f"ambiguous — declared by multiple packs; use 'namespace:kind'"
                                )

    def _report_unresolved(
        self, ns: str, site: str, ref: str,
        loaded: set[str], missing_deps: list[str],
    ) -> None:
        """Record an unresolvable ``ref`` as FATAL or as an unresolved peer.

        ``site`` is the fully-qualified location prefix (e.g.
        ``"relation 'addresses': toKind 'pm:issue'"``); ``ref`` is the bare
        reference it carries. The FATAL half keeps the pre-#2781 message
        verbatim so existing diagnostics and their assertions are unchanged.
        """
        self._record_unresolved(
            ns, f"{site} does not resolve to any known kind (core or loaded pack)",
            ref, loaded, missing_deps)

    def _record_unresolved(
        self, ns: str, message: str, ref: str,
        loaded: set[str], missing_deps: list[str],
        bare_only: bool = False,
    ) -> None:
        """THE #2781 bucket decision, in one place (#9663 review).

        Every reference site (relation endpoints, `equivalentTo`, kindDefs and
        relation `nearMisses`, chain steps, v3.1 extraction slots) must answer
        the same question — is this reference a MISSING PEER (reported, pack
        survives) or a TYPO (fatal, pack isolated)? `_report_unresolved` used to
        be the only holder of that decision because it also owned the message;
        relation `nearMisses` needs a different message, so it re-implemented the
        branch — and a policy that lives in two places diverges the first time a
        third bucket is added, in the site nobody remembers. This helper owns the
        branch; callers own their wording.

        ``bare_only`` says the universe holds BARE names ONLY, so no namespaced
        spelling of ``ref`` exists at all and the gate must not explain it away
        (#9663). Predicates are exactly such a universe (#2030), so
        `venture:holds` in a relation `nearMisses` cannot be rescued by
        installing `venture`; downgrading it to a survivable gap would print
        advice that cannot make the reference resolve. It also matters to the
        VERDICT: `pack validate` reads `unresolved_refs` into its exit code
        (#9663), so a gap no installation can close would have reported a typo
        as an installable, fixable gap.
        """
        if bare_only and isinstance(ref, str) and ":" in ref:
            explanation = None  # namespaced in a bare universe ⇒ always a typo
        else:
            explanation = self._missing_pack_explanation(
                ref, loaded, missing_deps)
        if explanation is None:
            self.errors.setdefault(ns, []).append(message)
        else:
            self.unresolved_refs.setdefault(ns, []).append(
                f"{message} — {explanation}")

    @staticmethod
    def _missing_pack_explanation(
        ref: str, loaded: set[str], missing_deps: list[str],
    ) -> str | None:
        """Why an unresolvable ``ref`` is a MISSING PEER, not a typo (#2781).

        Returns the explanatory tail of the diagnostic, or ``None`` when the
        ref must stay a hard error (the pack is isolated). Two clauses, each
        carrying its own evidence:

          1. **A namespaced ref whose namespace is not loaded.** The namespace
             does not resolve at all, so the ref cannot be a misspelling
             *inside a present pack* — it names a pack that is simply not
             installed. (A namespaced ref into a PRESENT pack is excluded from
             this clause and every other: there the namespace resolves and only
             the kind can be wrong, which is a typo — `dev:isue` must stay
             fatal.)
          2. **The declaring pack has an unloaded ``depends_on`` entry.** A
             bare name carries no namespace, so its absence is not by itself
             evidence of anything; but a pack that DECLARED a dependency it
             does not have has already told us it expects a pack that is not
             there. That is the declaration doing work — the reason
             ``depends_on`` exists — and it is what turns a catalog-wide
             cascade into one reported, survivable gap.

        Neither clause weakens the typo guard where it can be exact: a bare
        name that resolves nowhere with a complete dependency set, and any
        ambiguous bare name, remain fatal (they go to ``errors``).
        """
        if not isinstance(ref, str):
            # Defence in depth: every caller's own SHAPE check rejects a
            # non-string reference before this pass, so this is unreachable
            # today — but `":" in ref` on a non-string would raise out of a
            # method whose contract is to RECORD a diagnostic. Treat it as
            # unexplained, which keeps it fatal.
            return None
        if ":" in ref:
            if ref.startswith("core:"):
                # A core ref never names a pack, so no declared dependency can
                # explain it away (the engine emits this spelling for core kinds
                # — see _resolve_kind_ref — and a bad kind after it is a typo).
                return None
            target_ns = ref.split(":", 1)[0]
            if target_ns in loaded:
                return None  # present namespace ⇒ only the kind can be wrong
            hint = ""
            close = difflib.get_close_matches(
                target_ns, sorted(loaded), n=1, cutoff=0.8)
            if close:
                hint = f" (did you mean '{close[0]}'?)"
            return (
                f"it references pack '{target_ns}', which is not loaded — "
                f"install pack '{target_ns}' or declare it in depends_on{hint}"
            )
        if missing_deps:
            names = ", ".join(f"'{d}'" for d in missing_deps)
            return (
                f"the pack declares depends_on {names}, which is not loaded — "
                f"install it if this name belongs to that pack"
            )
        return None

    @staticmethod
    def _pack_kind_set(pack: PackManifest) -> set[str]:
        """All kinds a pack declares across every axis."""
        kinds: set[str] = set()
        for kind_list in (pack.object_kinds, pack.subject_kinds,
                          pack.event_kinds, pack.point_kinds,
                          pack.document_kinds, pack.source_kinds,
                          pack.action_kinds):
            kinds.update(kind_list)
        return kinds

    def _all_known_kinds(self) -> set[str]:
        """Core kinds + every loaded pack's prefixed kinds."""
        all_known: set[str] = set(CORE_KINDS)
        for pack in self.packs.values():
            ns = pack.namespace
            for kind in self._pack_kind_set(pack):
                all_known.add(f"{ns}:{kind}")
        return all_known

    def _resolve_kind_ref(self, ref: str, pack_kinds: set[str],
                          all_known: set[str],
                          bare_index: dict[str, list[str]]) -> str:
        """Resolve a kind reference to "ok" | "unknown" | "ambiguous".

        Namespaced refs must be in all_known. Bare refs resolve against: the
        pack's own kinds, core kinds, then kinds declared by exactly one
        other pack (single-namespace); more than one match → ambiguous.
        """
        if ":" in ref:
            if ref.startswith("core:"):
                # `compile_value_brief` emits core kinds as `core:<kind>`
                # (`core:Project`), and a pack author is most likely to paste a
                # kind straight out of it. Accept the engine's OWN spelling by
                # normalizing to the bare kind, rather than reporting an
                # unresolvable ref for it. WIDENING only: this form was an
                # error before, so no existing valid ref changes meaning.
                return "ok" if ref[len("core:"):] in CORE_KINDS else "unknown"
            return "ok" if ref in all_known else "unknown"
        if ref in pack_kinds or ref in CORE_KINDS:
            return "ok"
        fulls = bare_index.get(ref, [])
        if len(fulls) == 1:
            return "ok"
        if not fulls:
            return "unknown"
        return "ambiguous"

    # Keep backward-compatible alias
    _validate_cross_pack_relations = _validate_cross_pack_refs

    # ── Query ──────────────────────────────────────────────────────────

    def pack_summaries(self) -> dict[str, dict]:
        """Stable shared-catalog read: namespace → {name, version, tier, description}.

        #318 (multi-tenant pack isolation): per-tenant activation records
        (pack_state.PackInstall) join against this catalog — the shared
        catalog stays READ-ONLY for tenants; only install-state is
        per-tenant. Keys are manifest namespaces (the catalog's canonical
        id — note the project-management pack dir declares namespace `pm`).
        Read-at-call-time contract: no caching here; callers resolve the
        catalog when they need it.
        """
        return {
            p.namespace: {
                "name": p.name,
                "version": p.version,
                "tier": p.tier,
                "description": p.description,
            }
            for p in self.packs.values()
        }

    def list_packs(self) -> list[dict]:
        """Return all installed packs with metadata. No connector code executed."""
        return [
            {
                "namespace": p.namespace,
                "name": p.name,
                "version": p.version,
                "tier": p.tier,
                "description": p.description,
                "kind_counts": {
                    "objectKinds": len(p.object_kinds),
                    "eventKinds": len(p.event_kinds),
                    "pointKinds": len(p.point_kinds),
                    "relations": len(p.relations),
                },
                "connector_count": len(p.connectors),
                "tool_count": len(p.tools),
            }
            for p in self.packs.values()
        ]

    def list_all_kinds(self) -> dict[str, list[str]]:
        """Return all registered kinds across all packs, keyed by kind field."""
        result: dict[str, list[str]] = {
            "objectKinds": [], "eventKinds": [], "pointKinds": [],
            "documentKinds": [], "actionKinds": [],
            "subjectKinds": [], "sourceKinds": [],
        }
        for p in self.packs.values():
            ns = p.namespace
            result["objectKinds"].extend(f"{ns}:{k}" for k in p.object_kinds)
            result["eventKinds"].extend(f"{ns}:{k}" for k in p.event_kinds)
            result["pointKinds"].extend(f"{ns}:{k}" for k in p.point_kinds)
            result["documentKinds"].extend(f"{ns}:{k}" for k in p.document_kinds)
            result["actionKinds"].extend(f"{ns}:{k}" for k in p.action_kinds)
            result["subjectKinds"].extend(f"{ns}:{k}" for k in p.subject_kinds)
            result["sourceKinds"].extend(f"{ns}:{k}" for k in p.source_kinds)
        return result

    def get_pack(self, namespace: str) -> PackManifest | None:
        """Get a pack by namespace."""
        return self.packs.get(namespace)

    def get_subclasses(self, parent_kind: str) -> list[str]:
        """Return every kind that is a subclass of parent_kind — CORE first, then pack.

        Example: get_subclasses("Project") → ["dev:epic", "venture:program"]
                 get_subclasses("Subject") → ["legalPerson", …, "organization"]

        #11000: the CORE half comes from ``CORE_SUBCLASSES`` (ONTOLOGY §6). This
        used to read ONLY pack-declared ``kind_subclasses``, so no core
        parentage was ever returned — ``get_subclasses("Subject") == []`` — and
        ``_build_kind_expansions`` (built from this method) could not widen a
        core root. Pack declarations are appended AFTER the core ones so the
        returned order is stable across loads.

        #11000: the argument is normalised to the BARE spelling, because
        ``expand_kind`` declares a core kind's bare and ``core:`` forms ONE kind
        (that is what makes the widening reach the rows the classifier writes,
        ``core:WorkItem``) — and this is the method that table is built from.
        Without the fold, ``get_subclasses("core:Subject")`` answered ``[]``
        while ``expand_kind("core:Subject")`` answered with the whole bucket: a
        wrong-empty for a caller that spells a kind the way `extractor_v2.SUBJECTS`
        does (``core:organization``, ``core:team``, …).
        """
        bare = parent_kind[5:] if parent_kind.startswith("core:") else parent_kind
        cache = self.concept_cache
        parent_recs = (
            cache.resolve_by_label(parent_kind)
            or cache.resolve_by_label(f"core:{bare}")
            or cache.resolve_by_label(bare)
        )
        parent_rec = next(
            (r for r in parent_recs if r.slug in (parent_kind, f"core:{bare}", bare)),
            parent_recs[0] if parent_recs else None,
        )
        if parent_rec is not None:
            core_subs: list[str] = []
            pack_subs: list[str] = []
            seen: set[str] = set()
            for child_cid in cache._narrower.get(parent_rec.id, ()):
                child_rec = cache.get_concept(child_cid)
                if child_rec is None:
                    continue
                is_core = child_rec.slug.startswith("core:")
                slug = child_rec.slug[5:] if is_core else child_rec.slug
                if slug not in seen:
                    seen.add(slug)
                    if is_core:
                        core_subs.append(slug)
                    else:
                        pack_subs.append(slug)
            return sorted(core_subs) + sorted(pack_subs)
        result = list(CORE_SUBCLASSES.get(bare, ()))
        for p in self.packs.values():
            ns = p.namespace
            for child, parent in p.kind_subclasses.items():
                if parent == bare:
                    result.append(f"{ns}:{child}")
        return result

    def expand_kind(self, kind: str) -> list[str]:
        """Expand a kind to its subclasses, superclasses, equivalents and spellings.

        Returns list of kind strings for Cypher IN clause.
        Example: expand_kind("WorkItem") → ["WorkItem", "dev:issue", "pm:issue", …]

        Four directions, all ADDITIVE:
          * **superclass** — a pack child expands to its declared `subclassOf`
            parent (`expand_kind("dev:issue")` carries `WorkItem`, #11000 Leg A);
          * **subclass** — a parent expands to its children, CORE (ONTOLOGY §6 via
            ``CORE_SUBCLASSES``) then pack (`expand_kind("Subject")` carries
            `organization`, `team`, …; #11000 Leg B);
          * **equivalent** — `equivalentTo`, bidirectionally (§7);
          * **spelling** — the bare and `core:` forms of a core kind are ONE kind
            (`WorkItem` ↔ `core:WorkItem`), because pack declarations spell it
            bare while the classifier's index and the open write doors spell it
            `core:`-prefixed and rows are stored either way.

        INVARIANT (#6146): the argument is ALWAYS in its own expansion —
        ``kind in expand_kind(kind)``, and the same holds for
        :meth:`read_filter_kinds`. Expansion is additive: it widens a kind to
        its subclasses and equivalents, it never replaces the caller's kind with
        namespace forms. Whichever set a caller filters with must not turn a
        valid kind into an empty result set, because a wrong-empty is
        indistinguishable from a true-empty to the caller.

        ⛔ This is the **MEMBERSHIP** set, not the read-filter set. It answers
        "is this kind a `<parent>`?" and therefore carries a child's ANCESTORS.
        A read filter asks the opposite question — "rows whose stored kind is
        this kind or NARROWER" — and feeding these values to
        ``n.pointKind IN [...]`` makes a narrow filter match broader-kinded
        rows. Read paths use :meth:`read_filter_kinds` (#11679).

        Pre-computed at load_all() time, O(1) dict lookup at query time.
        """
        if not hasattr(self, '_kind_expansions'):
            self._build_kind_expansions()
        return self._kind_expansions.get(kind, [kind])

    def read_filter_kinds(self, kind: str) -> list[str]:
        """The READ-FILTER set: every stored kind value a filter for ``kind``
        must match — the kind, its declared DESCENDANTS, its equivalents, and
        every stored spelling of those. **Never an ancestor.**

        ⚠️ One pre-existing asymmetry survives and is pinned, so the sentence
        above is not a guarantee it makes: a BARE parent kind reaches its
        namespaced children (``"dev:issue" in read_filter_kinds("issue")``), but
        a namespaced kind does not pick up the bare spelling
        (``"issue" not in read_filter_kinds("dev:issue")``). That direction
        predates #11679 — it is #6146-adjacent, is unchanged by this split, and
        is out of this PR's scope — but a reader auditing a wrong-empty should
        know it is still there
        (``test_a_bare_kind_filter_keeps_its_namespaced_rows``).

        Why this is a second surface and not a parameter on ``expand_kind``:
        the two callers of the kind hierarchy need opposite directions, and one
        list cannot be correct for both (#11679).

        * ``expand_kind`` — **membership**: ``"operator" in expand_kind(kind)``
          (``sdk._operator_scope_clauses``), i.e. "is this kind a `parent`?".
          Needs UP: the child's bucket must carry its ancestors.
        * ``read_filter_kinds`` — **read filter**: ``n.pointKind IN [...]``
          (``query``/``paginated_query``/``tortoise_fts_query``,
          ``domain_validators._expand``), i.e. "which rows are this kind or
          narrower?". Needs DOWN only.

        Two methods rather than one with a ``direction=`` argument on purpose: a
        boolean the next caller forgets is exactly how the two idioms collapsed
        into one list. The regression this closes was measured at ``d26f3c6d``:
        ``search(kind="product-strategy:feature", entity_type="object")``
        filtered ``objectKind IN [… 'WorkItem', 'core:WorkItem' …]`` and returned
        every ``core:WorkItem`` object the classifier had labelled.

        The set is GROWN from a snapshot of the DOWN-clean buckets taken before
        the closure (``down_base``) by the descendants walk only, then closed
        over equivalence — it is never derived by subtracting ancestors from
        the membership bucket. It happens to EQUAL
        ``expand_kind(kind)`` minus its ancestors (and their stored spellings),
        but that identity is a consequence of the construction, not the
        construction: subtraction would couple this table to the closure's
        source expression, so a third inheritance relation could put an ancestor
        in a bucket this table never walks up to notice. What the set BUYS is
        unchanged — everything that is not broader survives untouched: it
        equals the pre-#11667 read behaviour for a pack child
        (``read_filter_kinds("dev:issue") == ["dev:issue", "pm:issue"]``) while
        a root with no ancestors (``Object``, ``Subject``, ``Point``, ``Event``,
        ``Document``) is unchanged.

        The contract is over SET membership, not list order: the bucket is a
        list, but its ordering is an artefact, not a guarantee. Two mechanisms,
        measured over the 311 buckets: a bucket's PREFIX is pre-closure snapshot
        order (``down_base``: declaration, ``equivalentTo``, alias/bare append
        order), and only the buckets the closure actually grows gain a
        ``sorted(...)`` tail — 163 of 311 gain nothing at all, the example above
        among them (``gained.difference(bucket)`` is empty for it, so its order
        is written entirely by the ``equivalentTo`` block). ``sorted()`` could
        not order a bucket anyway: it sorts only the members being APPENDED, so
        they always land after what was already there. Compare with ``set(...)``.
        """
        if not hasattr(self, '_kind_read_filters'):
            self._build_kind_expansions()
        return self._kind_read_filters.get(kind, [kind])

    def _build_kind_expansions(self) -> None:
        """Build the pre-computed kind expansion table.

        Called once after load_all(). Maps each kind to [self] + subclasses +
        bidirectional equivalents.
        """
        expansions: dict[str, list[str]] = {}

        # The two relations the closure below walks, kept apart on purpose:
        # `direct_parents` is walked UP only, `direct_children` DOWN only, and
        # `equivalences` symmetrically inside both. `None`-free because every
        # lookup is `.get(...)`, `set()`-seeded by the helpers' defaults.
        direct_parents: dict[str, set[str]] = {}
        direct_children: dict[str, set[str]] = {}
        equivalences: dict[str, set[str]] = {}
        bare_inherits: dict[str, set[str]] = {}

        def _equivalent(a: str, b: str) -> None:
            """Record two NAMES of one kind (equivalentTo, alias, spelling)."""
            equivalences.setdefault(a, set()).add(b)
            equivalences.setdefault(b, set()).add(a)

        def _equivalence_class(kind: str) -> set[str]:
            seen = {kind}
            stack = [kind]
            while stack:
                for peer in equivalences.get(stack.pop(), ()):
                    if peer not in seen:
                        seen.add(peer)
                        stack.append(peer)
            return seen

        def _walk(kind: str, links) -> set[str]:
            """Every kind reachable in ONE direction (``links`` is equivalence-aware)."""
            seen: set[str] = set()
            stack = list(links(kind))
            while stack:
                current = stack.pop()
                if current in seen:
                    continue
                seen.add(current)
                stack.extend(links(current))
            return seen

        def _parents_of(kind: str) -> set[str]:
            out: set[str] = set()
            for peer in _equivalence_class(kind):
                out |= direct_parents.get(peer, set())
            return out

        def _children_of(kind: str) -> set[str]:
            out: set[str] = set()
            for peer in _equivalence_class(kind):
                out |= direct_children.get(peer, set())
            return out

        def _ancestors(kind: str) -> set[str]:
            return _walk(kind, _parents_of)

        def _descendants(kind: str) -> set[str]:
            return _walk(kind, _children_of)

        def _closure(kind: str, *, down_only: bool) -> set[str]:
            """Everything `kind` inherits or gathers, through the relations
            below and the equivalence class of every result.

            ONE home for the source expression (#11679 cycle 2). The two tables
            this builder produces differ ONLY in `down_only`: the membership set
            takes ancestors and descendants, the read-filter set takes
            descendants only. Keeping the expression in one function is what
            stops a future directional source being added to one walk and not
            the other — the harmful direction being a filter that silently drops
            a descendant (a wrong-empty, #6146).
            """
            gained: set[str] = set()
            sources = _equivalence_class(kind) | bare_inherits.get(kind, set())
            # A peer's bare-inherited members round-trip too, or one spelling of
            # one kind answers narrower than the other: `bare_inherits` is keyed
            # by the BARE name, so a pack that registers `objectKinds: [team]`
            # puts `synth:team` in `expand_kind("team")` and, without this, NOT
            # in `expand_kind("core:team")` — while
            # `test_core_prefixed_and_bare_spellings_are_one_kind` states they
            # are one kind.
            #
            # `bare_inherits` is keyed by the BARE tail of a single-segment
            # `ns:kind` name and valued by that full name — guaranteed by the
            # `bare_to_full` guard above, not assumed here. So a key never contains
            # ':' and a value always does: a value is never itself a key, and ONE
            # round is the whole closure. That is a property of the map's
            # CONSTRUCTION, and the guard is what keeps it true.
            #
            # It lives HERE, in the one home, and not at either call site: the
            # round-trip is part of the SOURCE expression, so the membership set
            # and the read-filter set must both see it. Applied to one walk only,
            # a read keyed on `core:team` would miss a row stored as `synth:team`
            # while `expand_kind("core:team")` carries it — a wrong-empty, which
            # is the failure direction `down_only` must never acquire (#6146).
            for peer in list(sources):
                sources |= bare_inherits.get(peer, set())
            for peer in sources:
                gained.add(peer)
                gained |= _descendants(peer)
                if not down_only:
                    gained |= _ancestors(peer)
            # …and the equivalence class of everything just gained, so an
            # ancestor's (or descendant's) stored legacy spelling arrives with it
            # (`expand_kind("Event")` gains `deployment` AND `dev:deployment`).
            for member in list(gained):
                gained |= _equivalence_class(member)
            return gained

        # Phase 3 (#15783): SKOS ConceptCache is the single source of truth for
        # BROADER hierarchy and EXACT_MATCH equivalences across Core + packs.
        # (`load_all()` already resets `self._concept_cache = None`, so callers
        # or test fixtures injecting a pre-built cache keep it.)
        cache = self.concept_cache
        for rec in cache._concepts.values():
            expansions.setdefault(rec.slug, [rec.slug])
            for parent_cid in cache._broader.get(rec.id, ()):
                parent_rec = cache.get_concept(parent_cid)
                if parent_rec is not None:
                    direct_parents.setdefault(rec.slug, set()).add(parent_rec.slug)
                    direct_children.setdefault(parent_rec.slug, set()).add(rec.slug)
            for peer_cid in cache._exact_match.get(rec.id, ()):
                peer_rec = cache.get_concept(peer_cid)
                if peer_rec is not None:
                    _equivalent(rec.slug, peer_rec.slug)

        # Preserve action kinds (which are outside entity SKOS Type Schemes).
        for core_act in CANONICAL_ACTION_KINDS:
            expansions.setdefault(core_act, [core_act])

        # The `core:`-prefixed spelling is one of the three equivalence families
        # (`equivalentTo`, `LEGACY_KIND_ALIASES`, and this seed), and a
        # first-class one: a core kind is spelled BARE (`WorkItem`) by pack
        # declarations and `core:`-prefixed (`core:WorkItem`) by the classifier's
        # candidate index (`extractor_v2.CORE_OBJECT_KEYS` / `SUBJECTS` /
        # `EVENTS`), by the open write doors
        # (`create_object(objectKind="core:organization")`), and
        # `subject_binding._normalize_kind` folds the prefix back for comparison.
        for kind in CORE_ALIASED_KINDS:
            _equivalent(kind, f"core:{kind}")
        # Ensure every seeded core concept (including #15783 additions such as
        # core:budget and core:spec) is symmetric between bare and core: forms.
        for rec in cache._concepts.values():
            if rec.slug.startswith("core:"):
                _equivalent(rec.slug.split(":", 1)[1], rec.slug)

        # Core kinds: expand to [self] + all SKOS descendants (all 6 roots & canonical sets)
        all_canonical: list[str] = []
        for kind_set in (CANONICAL_OBJECT_KINDS, CANONICAL_POINT_KINDS,
                          CANONICAL_EVENT_KINDS, CANONICAL_DOCUMENT_KINDS,
                          CANONICAL_ACTION_KINDS):
            all_canonical.extend(kind_set)
        all_canonical.extend(CORE_ENTITY_TYPES)
        all_canonical.extend(["budget", "spec"])
        all_canonical.extend(sorted(CORE_ADDITIONAL_OBJECT_KINDS))
        for parent in all_canonical:
            if parent not in expansions:
                expansions[parent] = [parent]

        # Pack kinds: ensure every declared pack kind has a membership bucket
        for p in self.packs.values():
            ns = p.namespace
            for kind_list in (p.object_kinds, p.subject_kinds, p.point_kinds,
                              p.event_kinds, p.document_kinds, p.source_kinds,
                              p.action_kinds):
                for kind in kind_list:
                    full = f"{ns}:{kind}"
                    expansions.setdefault(full, [full])

        # Apply equivalentTo: bidirectional (already in ConceptCache for shipped
        # packs; also preserve explicit pack equivalentTo targets cleanly).
        for p in self.packs.values():
            ns = p.namespace
            for kind, targets in p.kind_equivalences.items():
                full_kind = f"{ns}:{kind}"
                for target in targets:
                    if full_kind in expansions and target not in expansions[full_kind]:
                        expansions[full_kind].append(target)
                    if target not in expansions:
                        expansions[target] = [target]
                    if full_kind not in expansions[target]:
                        expansions[target].append(full_kind)
                    _equivalent(full_kind, target)

        # Bare-kind resolution: a bare kind name (e.g., "useCase") maps to all
        # pack-prefixed forms (e.g., "product-strategy:useCase").
        #
        # #6146: the bare form ITSELF is kept. Expansion is additive; an
        # expansion that DROPPED the argument made `query(kind=K)` build
        # `n.pointKind IN ['dev:issue','pm:issue']`, which matches no point
        # created with the bare `issue` kind — so a valid kind with live points
        # returned [] and the caller could not tell that from "no points".
        # `migrate_kinds` is a manual, opt-in normaliser (tortoise/migrate_kinds.py,
        # run by hand), never a precondition for a READ, so bare-kinded data is a
        # state the read path must serve rather than assume away.
        # ⚠ SINGLE-SEGMENT only. `bare_inherits` maps a bare kind name to that
        # kind's `ns:kind` forms, and the closure relies on "a value is never
        # itself a key" to close in ONE hop. A multi-segment name would break
        # that: an `equivalentTo` target is only required to CONTAIN ':'
        # (`_validate`), so `x:synth:team` splits to the tail `synth:team` — which
        # IS a key, for the real `synth:team` kind — and the closure would chain
        # an unrelated kind into the bucket — measured on a head WITHOUT this
        # guard, `expand_kind("team")` gained `synth:widget`. Those names stay in
        # `expansions` and remain reachable through `equivalences` — an
        # `equivalentTo` peer is still chained to its declaration, which is
        # correct — they simply never seed a `bare_inherits` chain.
        bare_to_full: dict[str, list[str]] = {}
        for full in expansions:
            if full.count(":") == 1:
                _ns, _kind = full.split(":", 1)
                bare_to_full.setdefault(_kind, []).append(full)
        for bare, fulls in bare_to_full.items():
            if bare in expansions:
                for f in fulls:
                    if f not in expansions[bare]:
                        expansions[bare].append(f)
            else:
                expansions[bare] = [bare, *fulls]
            # ⚠ ONE-DIRECTIONAL on purpose: through THIS map the bare form
            # INHERITS from its namespaced forms (see the closure pass), and the
            # namespaced bucket gains nothing back. That asymmetry is pre-existing
            # (#6146 keeps the bare form additive without making `dev:code` read a
            # `code` row) and is the negative control's anchor.
            # ⚠ It is a property of THIS MAP, not of "namespaced" in general: a
            # bare/namespaced pair that is ALSO recorded as an equivalence is
            # symmetric through `equivalences` — the `core:` alias seed does that
            # for every alias, and `LEGACY_KIND_ALIASES` for its pairs, which is
            # why `expand_kind("dev:deployment")` carries the bare `deployment`
            # while `expand_kind("dev:issue")` carries no bare `issue`.
            bare_inherits.setdefault(bare, set()).update(fulls)

        # Legacy read aliases derived from SKOS altLabels on successor Concepts
        # (#15784): any namespaced altLabel not itself a live concept slug (e.g.
        # ``agent-ops:rule`` on ``core:rule``, ``dev:requirement`` on
        # ``product-strategy:requirement``, ``dev:deployment`` on
        # ``core:deployment``, ``product-strategy:architecture`` on
        # ``product-strategy:component``), plus any bare tail altLabel pairing it
        # (``architecture``), bridges pre-migration stored spellings symmetrically
        # without hardcoding aliases in Python.
        kind_concepts = [c for c in cache._concepts.values() if c.scheme_role == "kind"]
        concept_slugs = {c.slug for c in kind_concepts}
        for rec in kind_concepts:
            ns_alts = [
                a for a in rec.alt_labels
                if ":" in a and a != rec.slug and a not in concept_slugs
            ]
            if not ns_alts:
                continue
            ns_tails = {a.split(":", 1)[1] for a in ns_alts}
            bare_tail = rec.slug.split(":", 1)[1] if ":" in rec.slug else rec.slug
            bare_aliases = [
                a for a in rec.alt_labels
                if ":" not in a and a != bare_tail and a in ns_tails
            ]
            aliases = [*ns_alts, *bare_aliases]
            for new_kind in (rec.slug, bare_tail):
                bucket = expansions.setdefault(new_kind, [new_kind])
                for old_kind in aliases:
                    if old_kind not in bucket:
                        bucket.append(old_kind)
                    old_bucket = expansions.setdefault(old_kind, [old_kind])
                    if new_kind not in old_bucket:
                        old_bucket.append(new_kind)
                    _equivalent(new_kind, old_kind)
        # Compatibility bridge for legacy (non-concepts:) YAML fixtures such as
        # historical backup manifests or pack_v3 test fixtures (#1936): only add
        # entries from LEGACY_KIND_ALIASES when at least one loaded pack uses
        # legacy (non-concepts:) YAML or no packs are loaded at all.
        _has_legacy_or_empty = (not self.packs) or any(
            not getattr(p, "concepts", None) for p in self.packs.values()
        )
        if _has_legacy_or_empty:
            for new_kind, legacy_kinds in LEGACY_KIND_ALIASES.items():
                bucket = expansions.setdefault(new_kind, [new_kind])
                for old_kind in legacy_kinds:
                    if old_kind not in bucket:
                        bucket.append(old_kind)
                    old_bucket = expansions.setdefault(old_kind, [old_kind])
                    if new_kind not in old_bucket:
                        old_bucket.append(new_kind)
                    _equivalent(new_kind, old_kind)

        # ── THE CLOSURE (#11000 R6): DIRECTIONAL, not a bucket union ───────
        # The declaration model is depth 2, not depth 1. `_validate` restricts a
        # `subclassOf` parent to `CANONICAL_OBJECT_KINDS | CORE_ENTITY_TYPES`, so
        # a pack kind is never a parent — but all 16 of the
        # `CANONICAL_OBJECT_KINDS` are themselves children of `Object` (the row's
        # members ARE that canonical set), so a declared pair is the chain
        # `pack kind ⊑ core child ⊑ Object`
        # (`dev:bug ⊑ Problem ⊑ Object`) — but not EVERY pair, historically:
        # `Document` is a `CORE_ENTITY_TYPES` member and not an `Object` child
        # (it has no `CORE_SUBCLASSES` row at all, by design), and
        # `product-strategy:architecture ⊑ Document` used to be the one declared
        # pair with no `Object` in its chain (#15643 removed that row with the
        # kind, so no shipped pack kind has a non-`Object` parent today — the
        # measurement below is kept as the record of why the walk is written the
        # way it is). Measured at the one-hop head: 16 of the
        # 17 declared pairs had a parent that is an `Object` child, and
        # `expand_kind("Object")` carried NONE of them — half-fixing the very
        # defect #11000 is. ⚠️ The instrument that reads `kind=` for OBJECTS is the
        # object entity read path — `tortoise_fts_query(..., entity_type="object")`
        # (the `tortoise_search` surface), whose object kind field is `objectKind`.
        # **NOT `sdk.query()`**, which is `MATCH (n:Point)` (`sdk.py`): it can
        # never return an `:Object`, so citing it as evidence that the widening
        # happened is vacuous. ⚠️ It is not inert either — `query(kind=…)` filters
        # `n.pointKind IN read_filter_kinds(kind)` (`sdk.py`; the DOWN set since
        # #11684), and `goal`/`plan`/`strategy`/`target` are DOWN children of
        # `Object` in `CORE_SUBCLASSES["Object"]`, so a `query(kind="Object")` DOES
        # return `:Point` rows with those `pointKind`s. It answers a DIFFERENT
        # question (`:Point` rows), before and after this fix — see DM4.
        #
        # ⛔ The closure must be DIRECTIONAL. A plain "add the members of every
        # member's bucket" fixpoint is WRONG: `WorkItem`'s bucket contains all
        # eight of its children, so walking down from an ancestor would put
        # `dev:pullRequest` in `expand_kind("dev:issue")` — precisely the
        # over-wide answer `test_a_child_gains_only_its_own_parent` exists to
        # prevent. Up and down are different relations and are kept apart:
        #
        #   * UP   — a child inherits its ancestors' NAMES (`dev:issue` gains
        #            `WorkItem`, then `Object`), never their other children;
        #   * DOWN — a root gathers all its descendants (`Object` gains
        #            `WorkItem`, then `dev:issue`/`dev:pullRequest`/…).
        #
        # Equivalence (`equivalentTo`, `LEGACY_KIND_ALIASES`, and the `core:`
        # alias seed above) is symmetric and is traversed inside BOTH, because
        # equivalent kinds have the same extension.
        #
        # ⚠ bare↔namespaced is NOT one relation, and sorting them matters — an
        # earlier version of this comment flattened them and was false:
        #   * bare ↔ `core:` IS an equivalence (the alias seed above), so
        #     `expand_kind("core:team")` carries the bare `team`.
        #   * bare ↔ PACK-namespaced is TWO things at once: the one-directional
        #     `bare_inherits` map, AND an equivalence for the few pairs
        #     `LEGACY_KIND_ALIASES` records. So `expand_kind("dev:deployment")`
        #     carries the bare `deployment` through `equivalences`, while
        #     `expand_kind("dev:issue")` carries no bare `issue` because that pair
        #     is not one of them.
        #
        # Termination is structural, not bounded by a counter: `direct_parents`
        # is acyclic (a pack kind is never a parent, and `CORE_SUBCLASSES` rows
        # are disjoint from its keys — both pinned), so both walks reach a
        # fixpoint. A cycle guard would be inert machinery over a state no
        # manifest can construct.
        # Every kind that appears in ANY relation must own a bucket BEFORE the
        # closure below iterates `expansions` — it walks a snapshot, so an
        # endpoint whose bucket is only created by a later pass is silently
        # skipped in the UP direction. Measured before this seed:
        # `expand_kind("team") == ["team", "core:team"]` — no `Subject`, although
        # `CORE_SUBCLASSES["Subject"]` declares it — because §5's five Subject
        # kinds sit in no canonical set, so nothing before the walk created their
        # bucket. This seed is now the only thing that creates it: the post-walk
        # `core:`-alias copy loop that also used to do so was measured inert and
        # deleted (see the `_equivalent` seed above), so this seed is the last
        # thing that creates a MEMBERSHIP bucket any more. The #11679 read-filter
        # build at the end of this builder runs after this point but creates no
        # key either: it grows from `down_base`, the bucket snapshot taken before
        # the closure below.
        # ⛔ The STORED-ROW fact this seed's cost rests on, measured rather than
        # assumed — a first version of this note claimed "no writer stores
        # `subjectKind='Subject'`", which is FALSE: `create_subject(subjectKind=
        # "Subject")` and `create_subject(subjectKind="core:Subject")` are both
        # accepted and STORED as written, so a root-kinded Subject row exists for
        # `expand_kind("team")`'s `Subject` member to reach.
        # ⚠️ The READ-PATH consequence that fact was written to name is
        # SUPERSEDED, and the split is the point: this widening was observable
        # through `n.subjectKind IN expand_kind(...)` until `#11684` gave reads
        # `read_filter_kinds` (DOWN only — measured at this head:
        # `read_filter_kinds("team") == ["team", "core:team"]`, no `Subject`), so
        # a `kind="team"` subject read no longer returns the root-kinded row in
        # either form. What the seed still buys is the MEMBERSHIP contract —
        # `expand_kind(child) ⊇ {child, parent}`, transitive — and an `IN` clause
        # must take `read_filter_kinds` (#11684): feeding it `expand_kind` is
        # exactly what made a narrow filter match broader-kinded rows.
        #
        # …and seeding it is CORRECT on the membership side, because the `Object`
        # row has had exactly this property since the §6 table was first read:
        # `create_object(objectKind="Object")` is likewise accepted and STORED, so
        # `"Object"` is a member of `expand_kind("dev:issue")` just as `Subject` is
        # a member of `expand_kind("team")`. The Subject row was the anomaly,
        # not the Object row. Declining the seed would leave the stated contract
        # (`expand_kind(child) ⊇ {child, parent}`, transitive) violated for one of
        # the four `CORE_SUBCLASSES` rows (`Object`/`Subject`/`Point`/`Event` — §6
        # declares only `Object`/`Document`/`Subject`, so `Point` AND `Event` are
        # this module's extension) while the other three already behave this way.
        # Applied for UNIFORMITY, with the membership widening named rather than
        # denied.
        for endpoint in (list(direct_parents) + list(direct_children)
                         + list(equivalences) + list(bare_inherits)):
            expansions.setdefault(endpoint, [endpoint])

        # The buckets are DOWN-clean at this point: `self` + a canonical root's
        # declared children (`get_subclasses`), equivalences, and the bare/legacy
        # spellings — the UP direction is added only by the closure below. Snapshot
        # them: the read-filter table is grown from THIS snapshot (see the end of
        # the builder), which is what makes it structurally incapable of carrying
        # an ancestor, rather than correct-by-subtraction.
        down_base: dict[str, list[str]] = {
            kind: list(bucket) for kind, bucket in expansions.items()}

        for kind in list(expansions):
            gained = _closure(kind, down_only=False)
            bucket = expansions[kind]
            for member in sorted(gained.difference(bucket)):
                bucket.append(member)

        # ── #11679: the READ-FILTER table, the other direction ─────────────
        # `expand_kind` is a MEMBERSHIP set (it carries a child's ANCESTORS, so
        # `"operator" in expand_kind(kind)` answers "is this kind a parent?").
        # A read filter asks the opposite question — "rows stored as this kind
        # or NARROWER" — so feeding ancestor names to `n.pointKind IN [...]`
        # made a narrow filter match broader-kinded rows.
        #
        # ⛔ Grown from `down_base` with the DOWN walk only — never by
        # subtracting the ancestors from the membership bucket. Subtraction
        # reads correct today but couples this table to the closure's `sources`
        # expression: a third inheritance relation would put an ancestor in a
        # bucket this table never walks up to notice, and `filter ⊆ membership`
        # plus `kind ∈ filter` both stay true while it happens. A positive walk
        # cannot produce an ancestor at all, whatever relation is added later.
        #
        # Same three ingredients as the UP walk, so the two tables agree on
        # everything that is not a direction: the equivalence class (§7
        # `equivalentTo`, bare↔namespaced, `core:` spellings, LEGACY_KIND_ALIASES)
        # and `bare_inherits`, then `_descendants` of each source, then the
        # equivalence class of everything gained (an ancestor's stored legacy
        # spelling rides the equivalence class, and so does a descendant's).
        # A COPY of the snapshot, not `dict(down_base)`: that is shallow, so the
        # growth loop below would append into `down_base`'s own lists and the
        # snapshot would no longer be the DOWN-clean one this comment promises.
        # Nothing reads `down_base` afterwards today, so this is not a live bug —
        # it keeps the structural guarantee true for the next reader.
        read_filters: dict[str, list[str]] = {
            kind: list(bucket) for kind, bucket in down_base.items()}
        for kind in list(read_filters):
            gained = _closure(kind, down_only=True)
            bucket = read_filters[kind]
            for member in sorted(gained.difference(bucket)):
                bucket.append(member)
        self._kind_read_filters = read_filters

        self._kind_expansions = expansions

    def list_tools(self) -> list[dict]:
        """Return all tools across all packs with their schemas."""
        tools: list[dict] = []
        for p in self.packs.values():
            for t in p.tools:
                tools.append({
                    "pack": p.namespace,
                    "name": t.get("name"),
                    "description": t.get("description"),
                    "entrypoint": t.get("entrypoint"),
                    "params": t.get("params", {}),
                })
        return tools

    def list_connectors(self) -> list[dict]:
        """Return all connectors with their config requirements."""
        connectors: list[dict] = []
        for p in self.packs.values():
            for c in p.connectors:
                connectors.append({
                    "pack": p.namespace,
                    "source": c.get("source"),
                    "sourceKind": c.get("sourceKind"),
                    "entrypoint": c.get("entrypoint"),
                    "required_config": c.get("config", {}).get("required", []),
                })
        return connectors

    def list_relations(self) -> list[dict]:
        """Return all relation declarations across core + packs with mechanisms.

        Example: [{"pack": "product-strategy", "predicate": "addresses",
                   "fromKind": "product-strategy:feature",
                   "toKind": "product-strategy:customerNeed",
                   "mechanism": "IMPL"}]
        """
        relations: list[dict] = []
        seen_core_triples: set[tuple[str | None, str | None, str | None]] = set()

        def _append_row(ns: str, r: dict[str, Any]) -> None:
            entry: dict[str, Any] = {"pack": ns, "predicate": r.get("predicate")}
            # New format
            if "fromKind" in r:
                entry["fromKind"] = r["fromKind"]
                entry["toKind"] = r["toKind"]
                if "mechanism" in r:
                    entry["mechanism"] = r["mechanism"]
                # Manifest v3 (R6 §3.3): extractable flag — default false
                entry["extractable"] = r.get("extractable", False)
            # Old format (backward compat)
            else:
                entry["from"] = r.get("from")
                entry["to"] = r.get("to")
            if r.get("cardinality"):
                entry["cardinality"] = r["cardinality"]
            if r.get("semantics"):
                entry["semantics"] = r["semantics"]
            if r.get("nearMisses"):
                entry["nearMisses"] = list(r["nearMisses"])
            if r.get("direction"):
                entry["direction"] = r["direction"]
            entry["effective_direction"] = effective_direction(r)
            if r.get("declarationOnly"):
                entry["declarationOnly"] = True
            if r.get("declarationOnlyReason"):
                entry["declarationOnlyReason"] = r["declarationOnlyReason"]
            write_verdict, write_paths = relation_write_verdict(r)
            entry["write_verdict"] = write_verdict
            entry["write_paths"] = list(write_paths)
            relations.append(entry)

        for r in CORE_RELATIONS:
            triple = (r.get("predicate"), r.get("fromKind"), r.get("toKind"))
            seen_core_triples.add(triple)
            _append_row("core", r)

        for p in self.packs.values():
            ns = p.namespace
            for r in p.relations:
                triple = (r.get("predicate"), r.get("fromKind"), r.get("toKind"))
                if "fromKind" in r and triple in seen_core_triples:
                    continue
                _append_row(ns, r)
        return relations

    # ── Register (idempotent) ──────────────────────────────────────────

    def register_kinds(self) -> dict[str, int]:
        """Register all pack kinds into the global ontology. Idempotent.

        Returns counts of kinds registered. Safe to call multiple times —
        duplicate registrations are skipped.
        """
        counts = {"registered": 0, "skipped": 0}
        seen: set[str] = set()
        for p in self.packs.values():
            ns = p.namespace
            for kind_list in [p.object_kinds, p.event_kinds, p.point_kinds,
                               p.document_kinds, p.action_kinds]:
                for k in kind_list:
                    key = f"{ns}:{k}"
                    if key in seen:
                        counts["skipped"] += 1
                    else:
                        seen.add(key)
                        counts["registered"] += 1
        return counts


# ── Self-check ────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import sys

    packs_dir = default_packs_dir()
    registry = PackRegistry(packs_dir)
    loaded = registry.load_all()

    print(f"Loaded {loaded} pack(s)")
    if registry.errors:
        print(f"Errors: {registry.errors}")
        sys.exit(1)

    print("\nPacks:")
    for p in registry.list_packs():
        print(f"  {p['namespace']}: {p['name']} v{p['version']} ({p['tier']})")

    print("\nAll kinds:")
    for field, kinds in registry.list_all_kinds().items():
        if kinds:
            print(f"  {field}: {', '.join(kinds)}")

    print("\nTools:")
    for t in registry.list_tools():
        print(f"  {t['pack']}/{t['name']}: {t['description']}")

    print("\nOK")

    # ── Error path tests ──
    errors = registry._validate({"name": "MissingNamespace"})
    assert errors, f"Expected errors for missing namespace, got none"  # noqa: F541
    print("  ✓ missing namespace detected")

    errors = registry._validate({"namespace": "bad:ns", "name": "X",
                                 "ontology": {"extends": "core"}})
    assert errors, f"Expected errors for colon in namespace"  # noqa: F541
    print("  ✓ namespace colon rejected")

    errors = registry._validate({"namespace": "x", "name": "X",
                                 "ontology": {"extends": "core",
                                              "eventKinds": ["BadCase"]}})
    assert any("camelCase" in e for e in errors), f"Expected camelCase error: {errors}"
    print("  ✓ camelCase enforced")

    errors = registry._validate({"namespace": "x", "name": "X",
                                 "ontology": {"extends": "core",
                                              "objectKinds": ["document"]}})
    assert any("canonical" in e for e in errors), f"Expected canonical error: {errors}"
    print("  ✓ canonical conflict detected")

    errors = registry._validate({"namespace": "x", "name": "X",
                                 "ontology": {"extends": "core"},
                                 "tools": [{"name": "t", "entrypoint": "f",
                                             "params": {"p": {"type": "badtype"}}}]})
    assert any("invalid type" in e for e in errors), f"Expected param type error: {errors}"
    print("  ✓ invalid tool param type detected")

    errors = registry._validate({"namespace": "x", "name": "X",
                                 "ontology": {"extends": "core"},
                                 "connectors": [{"source": "gh"}]})
    assert any("entrypoint" in e for e in errors), f"Expected entrypoint error: {errors}"
    print("  ✓ missing connector entrypoint detected")

    errors = registry._validate({"namespace": "x", "name": "X", "tier": "enterprise"})
    assert any("tier" in e for e in errors), f"Expected tier error: {errors}"
    print("  ✓ invalid tier rejected")

    print("\nAll validation checks passed")
