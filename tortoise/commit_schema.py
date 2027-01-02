"""Layer-1 commit contract — the SHARED schema module (epic #909, slice 5a).

The single source of truth for the POST /v1/sessions/commit payload
(plan §6.1, epic docs/epics/2026-08-11-epic909-value-first-mining/04-plan.md).
The local value-first extractor MIRRORS this module (payload serialization +
client_commit_id computation) and the hosted endpoint VALIDATES with it
(Layer-1 422s) — §5.2 item 4 ("kind sources collapse to ONE") holds because
both sides import the same Pydantic models and the same canonicalization.

Module contents:
  1. Pydantic models for the full §6.1 payload (CommitPayload and nested).
  2. Closed-vocab compilation from PackRegistry at RUNTIME — NOT snapshotted
     (seam note: #949/#950/#951 land later without re-opening this module;
     ``get_vocab()`` reflects the installed packs, ``refresh_vocab()``
     recompiles without a code change).
  3. Layer-1 deterministic validation — required-fields split (400 class) vs
     shape/semantic violations (422 class with field reasons, §4.5 table).
  4. Canonicalization — deterministic JSON + client_commit_id recompute via
     the existing ``ids.content_hash()`` (plan §6.1 canonicalization note;
     :CommitRecord EXTENDS the IngestKey/begin_ingest pattern).
  5. L2 reconciliation computed IN MEMORY (no writes — the write path is the
     endpoint's job, #953 slice 5b): points by pt_<sha>, entities by
     (name, kind), operators by (src, dst, op_type) — net-new non-episodic
     delta = the budget numerator.
  6. Budget accounting (THE AUTHORITATIVE §6.1 block): soft 15 → WARN /
     >25 → held[] (first adjudication only, PL3) / >50 → 402 fail-closed /
     supersede-only deltas exempt (R-14) / MERGE + dedup burn zero.

400 vs 422 (cap resolution — plan §4.5 + issue #952 decision): the per-type
payload caps (MAX_PAYLOAD_POINTS / MAX_ENTITIES / MAX_OPERATORS) are Layer-1
→ 422; the 400 status is RESERVED for missing required payload fields.
``validate_payload_dict`` returns code ``missing_required_fields`` for the
400 class; everything else is 422-class.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import threading
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Literal  # noqa: UP035

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from ._gate_memo import GateMemo
from .file_indexer import provenance_basename
from .ids import content_hash, session_id_refusal
from .pack_registry import (
    CANONICAL_POINT_KINDS,
    CORE_KINDS,
    CORE_SUBJECT_KINDS,
    DECISION_POINT_KINDS,
    PackRegistry,
    registered_source_types,
)
from .quota import (
    MAX_ENTITIES,
    MAX_EVENTS,
    MAX_OPERATORS,
    MAX_PAYLOAD_POINTS,
    MAX_PROVENANCE_REFS,
    MAX_SOURCES,
    MAX_VALUE_POINTS_PER_SESSION,
)

_logger = logging.getLogger(__name__)

__all__ = [  # noqa: RUF022
    # constants
    "BUDGET_SOFT", "BUDGET_HARD", "BUDGET_CEILING",
    "REQUIRED_FIELDS", "VALID_COMMIT_STATUSES",
    # vocab
    "Vocab", "CORE_POINT_KINDS",
    "compile_vocab", "get_vocab", "refresh_vocab",
    # models
    "ProvenanceRef", "Source", "Entity", "Point", "Mention", "OperatorTarget",
    "Operator", "ConflictRecord", "ExtractorInfo", "TelemetryExtractor", "TelemetryModel",
    "TelemetryCounts", "Telemetry", "CommitPayload",
    # Layer-1
    "Layer1Result", "Layer1Error", "missing_required_fields", "shape_errors",
    "validate_layer1", "validate_payload_dict", "atomicity_violations",
    # domain integrity rules (#405)
    "validate_domain_rules", "domain_block_warnings", "_infer_payload_domain",
    # canonicalization
    "canonical_payload", "compute_client_commit_id", "point_content_id",
    # ingest budget (#4051 §3.1)
    "declared_commit_write_count", "commit_ingest_charge_bytes",
    "payload_envelope_bytes", "COMMIT_INGEST_BYTES_PER_NODE",
    # reconciliation
    "GraphState", "PointReconcile", "EntityReconcile", "OperatorReconcile",
    "ReconcileResult", "reconcile_payload",
    # budget + L1 record semantics
    "BudgetDecision", "adjudicate_budget", "CommitRecordState",
    "is_l1_replay", "is_first_adjudication", "plan_commit", "CommitPlan",
]


# ── Budget constants (authoritative §6.1 block — imported from quota.py) ──

BUDGET_SOFT = MAX_VALUE_POINTS_PER_SESSION["soft"]       # 15 → WARN telemetry
BUDGET_HARD = MAX_VALUE_POINTS_PER_SESSION["hard"]       # 25 → held[] (PL3)
BUDGET_CEILING = MAX_VALUE_POINTS_PER_SESSION["ceiling"]  # 50 → 402 fail-closed


# ── Closed vocab (compiled from PackRegistry at RUNTIME — seam note) ──────
# The pointKind/sourceKind closed vocabs are compiled from the installed
# expansion packs every time the process needs them. Nothing here is
# snapshotted: #949/#950/#951 (pack manifests landing in later slices) change
# the compiled vocab WITHOUT touching this module. Core values mirror
# ONTOLOGY §5 (pointKind incl. `event` — amendment §4.3 #9; sourceKind —
# the extensible source TYPE vocabulary incl. `agentSession`, amendment #6).

CORE_POINT_KINDS: frozenset[str] = frozenset(
    CANONICAL_POINT_KINDS | {"humanApproval", "event"}
)
# The CORE source-kind leg has no module constant on purpose (#2742). It used
# to be `CORE_SOURCE_KINDS`, an import-time frozenset over the MUTABLE
# `source_credibility.SOURCE_KIND_DEFAULTS`, so a `register_source_kind_default`
# call after import was accepted by pack validation (which reads the registry
# live) but stayed rejected by the Layer-1 gate until the process restarted.
# `registered_source_types()` is the same union (`KNOWN_SOURCE_TYPES` ∪ every
# registered kind, incl. the explicitly-registered `agentSession`) and is the
# helper pack validation already reads, so `compile_vocab()` calls it directly:
# one definition, read live. A second snapshot is the same defect with a longer
# fuse.

# The canonical core event-kind set (ONTOLOGY §5 + the derived session
# events). #1933 (epic #1891): this module-level set is the CORE BASE the
# pack-aware Layer-1 event vocabulary unions with (it used to be a local
# inside validate_layer1; hoisted so Vocab can reference it).
EVENT_KINDS: frozenset[str] = frozenset({
    "decision", "occurrence", "deployment", "review",
    "extraction", "meeting", "experiment", "friction", "turn",
    "sessionCaptured", "AgentSession", "documentCreated",
    "roleCreated", "pointAdded", "humanApproval",
    # #2767: `milestone` is a core EVENT kind (ONTOLOGY §5 — a milestone is
    # REACHED at a moment), and ConversationMiner's significant-finding
    # fallback emits `event_kind="milestone"`. Listed here so this set matches
    # §5 and declares a kind the miner writes.
    "milestone",
})


@dataclass(frozen=True)
class Vocab:
    """The compiled closed vocabulary the Layer-1 gate validates against."""

    point_kinds: frozenset[str]
    source_kinds: frozenset[str]
    # #1933 (epic #1891): pack event kinds — the Layer-1 event gate used a
    # HARDCODED set, so a mined pack event (e.g. agent-ops:ruleRevised →
    # bare ``ruleRevised`` after the extractor's FIX-A stripping) 422'd.
    event_kinds: frozenset[str] = frozenset(EVENT_KINDS)
    # #5202: the FOURTH kind-bearing section — ``entities[].kind``, which the
    # hosted door persists verbatim as the Object's ``objectKind``. Empty by
    # default so a hand-built ``Vocab()`` stays permissive; a real compile
    # always fills it (``_entity_kind_vocab``) and the gate then closes.
    object_kinds: frozenset[str] = frozenset()

    def __contains__(self, kind: str) -> bool:  # pragmatic: Vocab ⊇ kind
        return (kind in self.point_kinds or kind in self.source_kinds
                or kind in self.event_kinds or kind in self.object_kinds)


def compile_vocab(packs_dir: Path | str | None = None,
                  installed_namespaces: Collection[str] | None = None, *,
                  tenant_manifests: Mapping[str, str] | None = None) -> Vocab:
    """Compile the closed vocab from PackRegistry at RUNTIME.

    Point kinds = core §5 point kinds (incl. ``humanApproval`` + ``event``)
    ∪ pack-declared pointKinds in BOTH bare and ``ns:kind`` namespaced form
    (the value brief may serialize either; the registry's canonical form is
    the namespaced one — pack_registry.list_all_kinds). Source kinds =
    ontology §5 source-type vocabulary (KNOWN_SOURCE_TYPES ∪ registered
    SOURCE_KIND_DEFAULTS incl. tier forms ∪ ``agentSession``) ∪ pack-declared
    extraction sourceTypes. Event kinds = the canonical core set ∪ each
    pack's declared eventKinds in BOTH bare and ``ns:kind`` form (#1933 —
    the extractor strips event kinds to bare form in the payload).

    ``installed_namespaces`` (#2714 layer 1 — APPROVAL) gates the PACK legs
    to one graph's installed set: ``None`` = no gate (the catalog union —
    today's behaviour, and the mandatory back-compat path when a graph has
    no ``:PackInstall`` records, indicator 3); a collection = only those
    namespaces contribute pack pointKinds/sourceTypes/eventKinds. The CORE
    legs (CORE_POINT_KINDS / ``registered_source_types()`` / EVENT_KINDS) are
    never gated — a graph always accepts core vocabulary. This is the WRITE-gate
    twin of ``compile_value_brief``'s prompt-side gate: both accept the
    output of the same resolver (``pack_state.graph_installed_namespaces``),
    so the set the extractor is *offered* and the set it may *write* are
    derived from one decision.

    ``tenant_manifests`` is the optional ``{namespace: manifest_yaml}`` tenant
    overlay (``pack_manifest_store.tenant_view()``'s ``yaml``); its declared
    kinds join every pack leg like any catalog pack's, and a digest of the
    overlay is part of the memo key.

    ``get_vocab``/``refresh_vocab`` still compile the union (a process-global
    default), but the PRODUCTION callers now pass a graph-scoped vocab
    explicitly (#5163): the hosted commit door
    (``hosted_api.commit_session``) compiles
    ``compile_vocab(installed_namespaces=graph_installed_namespaces(sdk))``
    before ``validate_payload_dict``, and the SDK's client-side pre-check
    (``TortoiseSDK._commit_session_v2``) does the same — so Layer-1 enforces
    per-graph approval on the live commit path. What remains is the
    per-graph pack SELECTION surface (#2728).

    **Scope of that claim:** Layer-1 gates ``points[].pointKind``,
    ``events[].eventKind``, ``sources[].sourceKind`` AND — since #5202 —
    ``entities[].kind``, the field the hosted door persists verbatim
    (``hosted_api``: ``objectKind=er.entity.kind``). The object kinds were the
    one kind-bearing section with no membership test, so the production census
    held ``core:workItem`` (a cased variant of canonical ``core:WorkItem``)
    alongside it; the vocabulary is the declared entity-kind set (core kinds ∪
    the gated packs' declared kinds, in bare and namespaced form — see
    ``_entity_kind_vocab``).

    The approval set this gate is handed is no longer writable by the DOORS it
    gates: #8380 gated ``POST /v1/objects`` / ``POST /v1/subjects``; #5475
    gated the SDK/entity + point funnels (``sdk._create_entity``,
    ``sdk.create_point``), this door's own ``entities[].kind`` leg (pre-write),
    the SDK UPDATE doors (``sdk.update_point`` / ``sdk._update_entity``,
    formerly #8968) and the journal-first seam — ``api.EventAPI._emit``,
    ``sdk._apply_and_journal``, ``sdk._doc_write`` and ``mining``'s own
    emitter — each BEFORE its journal append (formerly #8982); #9068 added the
    snake-spelling leg of the ``create_*`` props screen (the camel-only screen
    missed ``props={"object_kind": …}``) and the connector folds (``github`` /
    ``linear`` / ``slack`` ``ingest`` + both webhook arms, gated as a BATCH
    before the first ``apply``). #9068 also RE-PINS five doors as regressions
    rather than newly closing them — the three #8982 seams
    (``sdk._apply_and_journal``, ``api.EventAPI._emit`` and
    ``sdk.link_source_to_entity``'s ``sourceKind`` leg) and the two #8968
    UPDATE doors (``update_point`` / ``_update_entity``).
    ⛔ That is NOT every write into a mined property — do not read it as one.
    Still outside it (#9068 carries the measurements): replay/``rebuild_all`` is
    deliberately ungated (the journal is the RECONSTRUCTION SOURCE — never a
    durability authority, which lives only in ``docs/durability-posture.md`` —
    so a record already in it reproduces faithfully); and a set of writers
    never meets a door at all — ``tortoise/pipeline.py``'s
    ``SET p.kind = <pipeline_key>`` (still ungated, and harmless to the approval
    set since #9068 scopes the mining leg's bare ``kind`` read to the ontology
    labels — a pipeline KEY is not an ontology kind), raw-Cypher / offline
    re-typing (``tortoise/migrate_kinds.py``, ``tortoise/retype.py``), and the
    projection's OWN two sinks, which do NOT share an exposure:
    ``FalkorProjection.apply`` refuses a direct write only when
    ``_journal_backed`` (so it is open on a **journal-less** projection, where
    the cache IS the store), while ``link_source_to_entity`` writes the caller's
    ``sourceKind`` with **no ``_journal_backed`` check at all** (open on both
    shapes — a journal-backed SDK widens too) and its only refusal is in the
    ``sdk.link_source_to_entity`` **wrapper**. #9068's connector gates sit in
    FRONT of the connectors' calls, not in front of either sink: the gaps are
    measured, pinned XFAIL and NOT closed.
    (``sdk.ingest_corpus`` writes its remaining fields with raw Cypher too, but
    its one mined input — ``eventKind`` — IS gated, and the rest are snake-case
    keys ``graph_kind_namespaces`` does not mine, so it is not a widening path.)

    Memoized per gate (#5163 review, P1). ``compile_vocab`` runs
    ``PackRegistry.load_all()`` — a filesystem walk + YAML parse of every
    manifest, measured at ~40 ms — and the hosted commit door is
    ``async``, so calling it per request puts that work INLINE ON THE EVENT
    LOOP. That is the #3086/#3060 regression class ("nothing heavy on the
    loop"); the door previously reached the memoized ``get_vocab()`` and so
    paid ~0 ms. The memo is keyed by the installed-namespace gate, with
    ``None`` as a real key for the ungated union, and is invalidated by
    ``refresh_vocab`` (packs installed/updated at runtime).
    """
    if packs_dir is None:
        gate_key = (None if installed_namespaces is None
                    else frozenset(installed_namespaces))
        if tenant_manifests is None:
            tenant_key = None
        else:
            _h = hashlib.sha256()
            for _ns in sorted(tenant_manifests):
                _h.update(str(_ns).encode("utf-8"))
                _h.update(b"\0")
                _h.update(str(tenant_manifests[_ns]).encode("utf-8"))
                _h.update(b"\0")
            tenant_key = _h.hexdigest()
        key = (gate_key, tenant_key)
        cached = _vocab_gate_cache.get(key)
        if cached is not None:
            return cached
        vocab = _compile_vocab_uncached(None, installed_namespaces,
                                        tenant_manifests=tenant_manifests)
        # Atomic evict-and-insert under the memo's own lock (#5339 review):
        # the first-cut `len`/`next(iter)`/`pop` was a check-then-act that a
        # concurrent capture worker could lose, raising KeyError out of the
        # write gate. `put_if_absent` also refreshes recency (LRU).
        return _vocab_gate_cache.put_if_absent(key, vocab)
    return _compile_vocab_uncached(packs_dir, installed_namespaces,
                                   tenant_manifests=tenant_manifests)


def _compile_vocab_uncached(packs_dir: Path | str | None,
                            installed_namespaces: Collection[str] | None,
                            *, tenant_manifests: Mapping[str, str] | None = None
                            ) -> Vocab:
    """The raw compile — see ``compile_vocab`` for the contract."""
    if packs_dir is None:
        from tortoise.pack_registry import default_packs_dir
        packs_dir = default_packs_dir()
    registry = PackRegistry(packs_dir)
    registry.load_all()
    _gate = None if installed_namespaces is None else set(installed_namespaces)
    pack_point: set[str] = set()
    pack_sources: set[str] = set()
    pack_events: set[str] = set()
    pack_objects: set[str] = set()
    for ns, pack in registry.packs.items():
        if _gate is not None and ns not in _gate:
            continue
        pack_point.update(pack.point_kinds)
        pack_point.update(f"{ns}:{k}" for k in pack.point_kinds)
        pack_sources.update(pack.extraction.get("sourceTypes") or [])
        pack_events.update(pack.event_kinds)
        pack_events.update(f"{ns}:{k}" for k in pack.event_kinds)
        # #5202: the entity (objectKind) leg — every kind a commit payload's
        # ``entities[]`` may legitimately carry from this pack, in bare and
        # ``ns:kind`` form. Mirrors the extractor's declared set (the master's
        # kind sections + the installed packs' declared kinds): an entity gate
        # narrower than the producer would 422 our own captures.
        declared = set(pack.object_kinds or ()) | \
            set(pack.subject_kinds or ()) | \
            set(pack.document_kinds or ()) | \
            set(pack.point_kinds or ()) | \
            set(pack.event_kinds or ())
        if isinstance(pack.kind_defs, dict):
            declared |= set(pack.kind_defs)
        for k in declared:
            pack_objects.add(k)
            pack_objects.add(f"{ns}:{k}")
    if tenant_manifests:
        from .pack_registry import load_pack_yaml, normalize_concepts_ontology
        for ns, manifest_yaml in tenant_manifests.items():
            if _gate is not None and ns not in _gate:
                continue
            try:
                raw = load_pack_yaml(str(manifest_yaml)) or {}
                if not isinstance(raw, dict):
                    continue
                raw_onto = raw.get("ontology") or {}
                if not isinstance(raw_onto, dict):
                    continue
                onto = normalize_concepts_ontology(raw_onto, ns)
            except Exception:  # noqa: BLE001, RUF100 — one malformed
                continue  # tenant manifest must not take down the compile
            point_axis = onto.get("pointKinds")
            if isinstance(point_axis, list):
                for k in point_axis:
                    if isinstance(k, str):
                        pack_point.add(k)
                        pack_point.add(f"{ns}:{k}")
            event_axis = onto.get("eventKinds")
            if isinstance(event_axis, list):
                for k in event_axis:
                    if isinstance(k, str):
                        pack_events.add(k)
                        pack_events.add(f"{ns}:{k}")
            extraction = raw.get("extraction")
            if isinstance(extraction, dict):
                sources = extraction.get("sourceTypes")
                if isinstance(sources, list):
                    for source in sources:
                        if isinstance(source, str):
                            pack_sources.add(source)
            declared = set()
            for attr in ("objectKinds", "subjectKinds", "documentKinds",
                         "pointKinds", "eventKinds"):
                axis = onto.get(attr)
                if isinstance(axis, list):
                    declared.update(k for k in axis if isinstance(k, str))
            if isinstance(onto.get("kindDefs"), dict):
                declared.update(k for k in onto["kindDefs"]
                                if isinstance(k, str))
            for k in declared:
                pack_objects.add(k)
                pack_objects.add(f"{ns}:{k}")
    # `dev:risk` is a RETIRED pack spelling kept as a read alias; admit it only
    # where the dev pack is installed (mirrors extractor_v2._object_kind_forms).
    if _gate is None or "dev" in _gate:
        pack_objects.add("dev:risk")
    return Vocab(
        point_kinds=frozenset(CORE_POINT_KINDS | pack_point),
        source_kinds=frozenset(registered_source_types() | pack_sources),
        event_kinds=frozenset(EVENT_KINDS | pack_events),
        object_kinds=_entity_kind_vocab(pack_objects),
    )


def _entity_kind_vocab(pack_kinds: set[str]) -> frozenset[str]:
    """The closed ``entities[].kind`` (objectKind) vocabulary (#5202).

    The core kind universe (``CORE_KINDS`` ∪ the §5 Subject kinds) in bare and
    ``core:``-namespaced form, plus the gated packs' declared kinds (already
    paired bare/namespaced by the caller). Case is NOT folded: canonical
    spelling is what the gate is for — ``core:workItem`` is the misspelling
    #5202 exists to reject, and the extractor normalises a case variant to the
    declared spelling before the payload is built.
    """
    core = CORE_KINDS | CORE_SUBJECT_KINDS
    return frozenset(
        set(core) | {f"core:{k}" for k in core} | set(pack_kinds)
    )


_vocab_lock = threading.Lock()
_vocab_cache: Vocab | None = None

#: Gate-keyed memo (#5163 review, P1): without it the hosted commit door pays
#: ~40 ms of registry load + YAML parse per request ON THE EVENT LOOP. ``None``
#: is a real key — the ungated catalogue union. Cleared by ``refresh_vocab``.
#:
#: Bounded, LRU and thread-safe via ``GateMemo`` (``tortoise/_gate_memo.py``):
#: the key space is tenant-growable (``graph_kind_namespaces`` mines namespaces
#: from the graph's data, and ``POST /v1/objects`` persists an unvalidated
#: ``objectKind``), and the first-cut inline ``len``/``pop`` cap was a
#: check-then-act that could raise ``KeyError`` out of the write gate
#: (#5339 review).
_vocab_gate_cache = GateMemo()


def get_vocab() -> Vocab:
    """Lazily compiled closed vocab (thread-safe). Runtime, not snapshotted."""
    global _vocab_cache
    if _vocab_cache is None:
        with _vocab_lock:
            if _vocab_cache is None:
                _vocab_cache = _compile_vocab_uncached(None, None)
    return _vocab_cache


def refresh_vocab() -> Vocab:
    """Recompile the vocab (packs installed/updated at runtime)."""
    global _vocab_cache
    with _vocab_lock:
        # Every gated entry is stale once the packs change (#5163 review).
        _vocab_gate_cache.clear()
        _vocab_cache = _compile_vocab_uncached(None, None)
    return _vocab_cache


# ── Pydantic models — the full §6.1 payload ──────────────────────────────

# extra="forbid" everywhere: the §6.1 contract is exact; a stray field is
# client drift and must 422, not be silently dropped (the local mirror uses
# the same models, so drift is caught on the client side too).


class ProvenanceRef(BaseModel):
    """Local file provenance — path is BASENAME only (privacy, W-7).

    ``contentHash`` (#4005) is the client-computed sha256 of the RAW's
    normalized text (``file_indexer.derive_source_content_hash``) — the
    index entry's integrity anchor. Privacy-safe under W-7: a hash is not the
    raw and never leaves the machine as content. Optional for back-compat
    (old clients send none); the server NEVER substitutes ``hash(url)`` —
    absent stays absent (see the hosted Source bridge).
    """

    model_config = ConfigDict(extra="forbid")

    path: str = Field(min_length=1)
    spans: list[str] = Field(default_factory=list)
    contentHash: str | None = None

    @field_validator("path")
    @classmethod
    def _basename_required(cls, v: str) -> str:
        # #4005 review P1/P2: a basename-less path (``/``, ``.``, ``..``,
        # ``a/.``) used to pass Layer-1 and then either raise mid-write (a
        # redacted 500 after the Session/Document/Event were already
        # written) or fall through the writer's basename map and mint a
        # bare-basename Source. Reject it here, before any write.
        if not provenance_basename(v):
            raise ValueError(
                "path must carry a basename component (W-7: basenames only; "
                f"got {v!r})"
            )
        return v


class Source(BaseModel):
    """EXTERNAL referenced artifact (R4 chain) — the session Source itself
    is derived from provenance_refs server-side, not sent."""

    model_config = ConfigDict(extra="forbid")

    sourceKind: str = Field(min_length=1)
    url: str = Field(min_length=1)
    credibilityTier: str | None = None
    contentHash: str | None = None


class Entity(BaseModel):
    """Object node payload form (mapped to objectKind at write, §4.1)."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    kind: str = Field(min_length=1)
    passes_frequency_gate: bool = True


class SlotRef(BaseModel):
    """A typed participant-slot reference (#1418, #1370 S1 contract).

    D6's ``entity_id`` is the (name, kind) merge key — client payloads
    carry no entity ids; the write path resolves/binds by (name, kind).
    Per-slot confidence is an LLM soft score (D4: calibrated, not magic) —
    the #1370 write path applies the threshold gates, not this schema.
    """

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    kind: str = Field(min_length=1)
    confidence: float = Field(ge=0.0, le=1.0)


class ParticipantSlots(BaseModel):
    """Typed participant slots (#1418) — subject/object/event roles, same
    schema for all three (the #1370 D2 vocabulary: no "agent";
    ``Subject ≡ prov:Agent``).

    The ``event`` slot binds CONTENT aboutness (event-as-content, #1417 B2)
    — a claim *about* an event — never provenance. Additive-optional on
    Point/CommitEvent so pre-#1418 payloads validate unchanged.
    """

    model_config = ConfigDict(extra="forbid")

    subject: list[SlotRef] = Field(default_factory=list)
    object: list[SlotRef] = Field(default_factory=list)
    event: list[SlotRef] = Field(default_factory=list)


# E4 (#5007): the store's integer ceiling — a span offset is written to a
# FalkorDB node, whose integers are int64. An offset past this is silently
# clamped on write, so the committed address and the stored address diverge
# and a consumer re-fetching with the committed offset is out of range.
SPAN_OFFSET_MAX = 2**63 - 1


def validate_span(span_start: object, span_end: object) -> None:
    """E4 (#5007): a span is an ADDRESS, so it must be complete and sane.

    THE ONE HOME for the rule, called by the ``Point`` model validator AND by
    every SDK write path (``create_point`` / ``update_point``). It has to live
    on both: the model only guards the commit-schema path, while
    ``create_point``/``update_point`` carry these two props through their
    generic passthrough and would otherwise persist exactly the half-written,
    inverted, stringly-typed or clamped address that the field comment
    declares impossible (#5007 review P2).

    Raises ValueError — callers that want a 422/ValueError boundary get one.
    """
    if (span_start is None) != (span_end is None):
        raise ValueError(
            "span_start and span_end must be provided together "
            "(a half span is not an address)"
        )
    if span_start is None:
        return
    # bool first: `isinstance(True, int)` is True, and `True` is not an offset.
    for _name, _v in (("span_start", span_start), ("span_end", span_end)):
        if isinstance(_v, bool) or not isinstance(_v, int):
            raise ValueError(
                f"{_name} must be an integer character offset (got {_v!r})"
            )
        if not 0 <= _v <= SPAN_OFFSET_MAX:
            raise ValueError(
                f"{_name} ({_v}) is outside the storeable offset range "
                f"0..{SPAN_OFFSET_MAX}"
            )
    if span_end <= span_start:
        raise ValueError(
            f"span_end ({span_end}) must be greater than span_start ({span_start})"
        )


def span_content_hash(text: object) -> str:
    """#2684: the CONTENT IDENTITY of a verbatim span.

    THE ONE HOME for the rule, like ``validate_span`` for the address half.

    A span's ADDRESS (``source_turn_id`` + ``span_start``/``span_end``) is
    turn-local: the same sentence quoted into a meeting transcript and a CRM
    note lands at different offsets in different turns, so the address alone
    cannot tell a consumer those two points are the same evidence (#17492's
    echo-chamber grouping). This is the address-independent identity — a
    SHA-256 over the span's own words, normalised the way the verbatim anchor
    already matches them: whitespace runs collapsed, lowercased
    (``extractor_v2._verbatim_span_in_turn`` matches ``\\s+``-joined tokens
    case-insensitively, so a quote that anchors in two sources differs only
    by case/whitespace).

    ⛔ Derived from the TEXT the span addresses, never from offsets or a turn
    id — including either would make two copies in different turns hash
    differently, which is the only thing this identity exists to detect.
    Punctuation is NOT normalised: the anchor requires it to match, so a
    differing stop mark is a different verbatim span (conservative).
    A caller holding a ``Point`` passes its stored ``quote``: for an
    extractor-anchored point that is the addressed text's own tokens (the
    anchor matched the quote inside the turn, whitespace/case only), so the
    hash of the quote equals the hash of ``turn_text[span_start:span_end]``.
    """
    return content_hash(" ".join(str(text or "").split()).lower())


def verbatim_span_hash(quote: object, span_start: object,
                       span_end: object) -> str | None:
    """#2684: the span content identity (``span_content_hash``) of a point
    that CARRIES a valid span address, or ``None`` otherwise.

    The presence gate IS ``validate_span``'s address rule: a half pair, a
    non-integer offset, a bool, an out-of-range offset, an inverted pair or a
    zero-length span is NOT an address, so it carries no identity (the states
    the write doors refuse are exactly the ones this refuses to hash). The
    addressed text must also be non-empty. A quote with NO span is a
    paraphrase the overlap band resolved — never a verbatim address — so it
    has no span identity, rather than hashing to a value a genuinely spanned
    point could collide with.
    """
    if quote is None or not str(quote).strip():
        return None
    try:
        validate_span(span_start, span_end)
    except ValueError:
        return None
    if span_start is None:
        return None
    return span_content_hash(quote)


def validate_validity_window(valid_from: object, valid_to: object) -> None:
    """#5374: a Point's validity window must be well-formed when it is ordered.

    THE ONE HOME for the rule. It is the validity-window analogue of
    :func:`validate_span`: the span guard covers the integer character-offset
    axis, this one covers the temporal interval.

    The predicate is the read path's own. ``get_historical_knowledge``'s ``_covers``
    orders the two bounds with ``tortoise.search_engine._created_sort_key``
    and gates presence with ``is not None``; this guard uses the SAME measure
    and the SAME presence predicate. (The read path's START bound additionally
    requires ORDERABILITY since #6140 — a start that names no instant is an
    OPEN start there — which this guard matches from its own side by refusing
    only a DECIDABLE inversion, so both skip a bound that names no instant.)
    A persisted inverted window (``valid_to < valid_from``) then covers no
    instant and the point silently disappears from every temporal query.

    Absent bounds are legal — a window may be open-ended — so only a present,
    orderable pair can be inverted. A bound that ``_created_sort_key`` cannot
    order (it buckets as ``(1, <text>)``) is deliberately not refused here;
    unparseable bounds are a separate concern with their own guard (#5360).
    An unparseable bound is not what hides a point either (since #6140 an
    unorderable START is an OPEN start and an unorderable END over-covers — see
    the paragraph below); hiding happens through a PARSEABLE end sorting before
    the probe instant. Refusing an unparseable pair here would be a behaviour
    change outside this issue. Equality is well-formed: a zero-length
    ``[t, t]`` window is legal.

    ⚠ HOST-DEPENDENT FOR A ZONE-LESS DATE-TIME (#11646, recorded not endorsed).
    A producer-shaped bound (``2023/05/20 (Sat) 02:21``) is a zone-less
    date-TIME, and #3982 recorded that such a value stays NAIVE, so its epoch is
    read in the READER's zone. #11646 made that shape ORDERABLE here for the
    first time — before it, the value bucketed as unparseable and this guard
    skipped the pair on every host. What it decides now depends on which bound
    is the naive one, so state it exactly rather than as one predicate:

    * producer as the START, other bound a stated instant (the pinned pair):
      refusal is ``reader_offset < separation``, where ``separation`` is the
      NAIVE bound's WALL CLOCK minus the other bound's instant (here 02:21 over
      an anchored UTC midnight = 2h21 = 8460 s). ⚠ It is the SEPARATION, not the
      difference of the two sort keys: the key of the naive bound has already
      absorbed the reader's offset (measured at ``Africa/Johannesburg``, where
      the key difference is 1260 s while the true threshold is 8460 s, so a
      formula written in keys predicts the wrong verdict for both orientations);
    * producer as the END: the same separation, and the comparison INVERTS —
      ``reader_offset > separation``;
    * BOTH bounds producer-shaped: ONE host reads both, so the reader's offset
      CANCELS — EXCEPT where the pair straddles an OFFSET TRANSITION on that
      host (a DST change OR a permanent standard-offset change) that leaves one
      of the two local times in a NONEXISTENT HOUR AND the OTHER bound is read at
      the POST-transition offset — which happens only for a WALL-INVERTED pair
      whose END is in the gap, or a non-inverted pair whose START is in the gap
      and whose END is after it. A bound in the gap is read at the PRE-transition
      offset, so a non-inverted END pair and a WALL-INVERTED START pair read BOTH
      bounds at that same offset and cannot move (``02:50`` and ``01:50`` on
      2023-03-12 are both -08:00). Given different offsets, WHEN the verdict
      moves follows the orientation, because only the NONEXISTENT bound is
      shifted:
        - non-existent bound is the END: a WALL-INVERTED pair flips when
          ``separation <= shift`` — the shift un-inverts it into a well-formed
          window of length ``shift - separation``, zero-length exactly at
          equality (measured at a 60 min shift: 20, 30 and 60 min separations
          flip, 61 min does not). A NON-inverted END pair never
          flips: the gap host reads the same separation-long window as a
          transition-free host, because BOTH bounds land on the SAME
          pre-transition offset;
        - non-existent bound is the START, the other bound AFTER the
          transition: the flip needs ``separation < shift``. At EXACTLY the shift
          the GAP host reads a zero-length window while a transition-free host
          reads a shift-long one, and BOTH accept, so the hosts agree (measured:
          20 and 59 min flip, 60 min agrees);
        - a WALL-INVERTED START pair never flips: both bounds land on the SAME
          pre-transition offset, so the gap host reads the same inverted window
          as any other host (measured: ``("… 02:50", "… 01:50")`` on 2023-03-12
          is refused everywhere).
      Measured instances: the US spring-forward pair is REFUSED at ``UTC`` and
      ``Asia/Kolkata`` and ACCEPTED at ``America/Los_Angeles`` — the pair being
      ``("2023/03/12 (Sun) 03:10", "2023/03/12 (Sun) 02:50")``; and
      ``Asia/Pyongyang``'s PERMANENT +08:30 → +09:00 change (2018-05-05, no DST
      either side) does the same to a 20 min pair under its 30 min shift — so
      the class is NOT DST-specific.

    For a MIXED pair (one bound zone-less, one stated), two hosts therefore
    disagree only when the separation falls between their offsets, and WHICH end
    is closed follows from the orientation — it is closed at the offset of the
    host that ACCEPTS: ``O_low < separation <= O_high``
    when the producer's shape is the START (the lower-offset host refuses), and
    ``O_low <= separation < O_high`` when it is the END (the higher-offset host
    refuses). Measured: for the END pair ``("2023-05-20", "2023/05/20 (Sat)
    02:00")`` (separation 7200 s) ``Africa/Johannesburg`` (+02:00) ACCEPTS and
    ``Asia/Kolkata`` (+05:30) REFUSES — the LOWER of those two offsets EQUALS
    the separation, so a direction-blind "the higher offset inclusive" rule
    would mispredict it. The OFFSETS decide it, and the distance alone decides
    nothing (measured: the pair ``("2023/05/20 (Sat) 02:21", "2023-05-20")`` is
    refused at ``UTC`` and ``America/Los_Angeles`` and accepted at
    ``Asia/Kolkata``, while ``…, "2023-05-19"`` and ``…, "2023-05-21"`` agree on
    all three; two hosts 1h apart disagree about a pair 13h30 apart, and a pair
    20h apart answers the same on every host). That is the recorded #3982
    reading meeting a newly-orderable shape, not a new rule.
    Changing that reading is a REOPEN of #3982; giving the producer's shape its
    own deterministic anchor instead is the SEPARATE decision recorded on
    #11646 (it would make this guard deterministic without touching #3982's
    dashed date-TIME reading, at the cost of a slash-vs-dashed asymmetry), and
    is not a reopen. Either way it is escalated as a decision rather than fixed
    here. The divergence is PINNED for BOTH orientations —
    ``tests/test_11646_producer_date_shape.py::test_a_mixed_producer_pair_is_host_dependent_and_that_is_recorded``
    asserts, at FOUR zones, the producer-as-START verdict (UTC refused,
    ``Asia/Kolkata`` accepted, ``America/Los_Angeles`` refused,
    ``Africa/Johannesburg`` refused) AND the producer-as-END verdict (accepted /
    refused / accepted / accepted, in that order), so a change that moves either
    reds before it can move silently. The both-naive case, the 7200 s END pair
    and ALL FOUR offset-transition arms (wall-inverted END, non-inverted END,
    START in the gap with its END after it, wall-inverted START) are recorded
    here and asserted in the same test.

    #6140 — an unorderable START is not refused here, and this function does
    not warn about it either. Its caller
    ``sdk._refuse_inverted_point_window`` is what MERGES a caller's bound with
    the STORED opposite one before delegating (this function still checks only
    the pair it is given — see the Scope note below), so a warning here would
    also fire on the stored side of an update that is not writing it. The
    warning therefore belongs to that caller, which is the only place that knows
    the value was just given to us. What the ruling settles is the meaning —
    reading A: a start that names no instant means **no start was recorded**, so
    the window is OPEN BELOW (``-(inf)``), which is what ``_covers`` does.

    Scope note: this checks the pair it is GIVEN. It does not merge a caller's
    bound with a stored opposite bound, so a writer that updates one edge of an
    existing window is not covered by this call alone (#5359).

    Who calls it: ``invalidate_point``, through
    ``TortoiseSDK._assert_window_start_not_inverted``. That site already
    refused the same inversion (#5358), so pointing it here re-homes the
    comparison without adding a refusal. The remaining live Point writers that
    persist a window are wired by their own issues: ``supersede_point`` by
    #4021 (and its ``_preview_supersede`` parity by #5506), and
    ``create_point`` / ``update_point`` caller props plus
    ``mining._temporal_wire`` by #5359 — which routes all three through
    ``sdk._refuse_inverted_point_window``, merging a caller's PARTIAL bound
    with the stored opposite bound before delegating here. The projection
    fold/replay writers
    deliberately do NOT call it: a rebuild must REPLAY windows that already
    exist, including ones that were inverted before a guard existed, so a fold
    that refused would turn a legacy corruption into a FAILED RESTORE — before
    the repair path exists. Detecting and repairing such windows is the read
    path's and audit's concern (#5361). This declaration therefore states the
    contract; it does not by itself cover every writer.

    Raises ValueError — callers that want a 422/ValueError boundary get one.
    """
    if valid_from is None or valid_to is None:
        return
    # Imported locally: this module sits on the Layer-1 commit path and needs
    # only its own models and validators there, so the heavyweight
    # ``search_engine`` import stays off that path — including for the
    # one-sided call above, which cannot reach an inversion verdict.
    from .search_engine import _created_sort_key
    k_from = _created_sort_key(valid_from)
    k_to = _created_sort_key(valid_to)
    if k_from[0] != 0 or k_to[0] != 0:
        # Unparseable/unorderable bound — a separate concern (#5360). Both
        # sides must be parseable instants before an inversion is decidable.
        return
    if k_from[1] > k_to[1]:
        raise ValueError(
            f"validFrom ({valid_from!r}) is after validTo ({valid_to!r}) — an "
            "inverted validity window covers no instant and the point is "
            "unreachable from every temporal query"
        )


class Mention(BaseModel):
    """A phrase that POINTS at something instead of naming it (**#11021**).

    A mention is **not** an entity and never becomes one: it is recorded on the
    claim that used it, with the surface the claim used and the span it
    addressed, so a reader can see what the sentence meant without a node being
    minted for a pronoun. It is the DM1 property shape
    (``docs/epics/2026-11-05-5087-extractor-v4/05-plan.md``): ``surface``,
    ``span_start``, ``span_end``, ``kind_guess`` — and deliberately **no
    ``claim_id``**, because the point carrying the property IS the claim.

    ⛔ **WHERE IT LIVES — PAYLOAD FIRST, THEN THE CLAIM POINT (#11239).** The
    record reaches **four** in-memory surfaces and then the node, and they are not
    interchangeable (review at `5da3575b7a`, P2):

    - the extraction payload — ``points[].mentions``, built by
      ``extractor_v2._mentions_for_claim``;
    - the run's evidence block — ``result["mentions"]["records"]``, assembled in
      ``extract_session_v2``;
    - **the producer channel** — ``result["embed_list"]["mentions"]`` and
      ``result["s2_embed"]["mentions"]``. ⚠️ These two are NOT one kind (review at
      ``b791a3eb2``, P3 — the earlier text ranked both as raw on every path, which
      is false for the armed one):
      ``embed_list`` is ``route_mentions``' own output, and ``s2_embed`` is
      REBOUND to it once the cue is armed (``extract_session_v2`` assigns
      ``result["s2_embed"] = embed_list`` after the route), so armed they carry
      ``_mention_record``'s VERIFIED records — a re-derived ``rule_id``, a
      cue-derived span and a deduped list. On the **fail-open** path
      (``route_mentions`` raised) they carry the model's entry verbatim, an
      unverified ``rule_id`` and span included. Read them as "what S2 chose", never
      as the clamped committed shape the first two surfaces publish.

    Only the first two go through ``extractor_v2._clamped_mention``, which
    re-derives ``rule_id`` against ``referentiality.judge``, cuts ``claim_ref``
    through the write's own window, and ships a declared ``quote``/``narrative``
    address only where that text still puts the surface at those offsets — with
    ONE stated exception, applied by BOTH builders: an ABSENT ``narrative`` is an
    unknowable haystack, so that declaration ships UNCHECKED rather than demoted
    (an absent ``quote`` is a definite mismatch). ``span_source`` ``model`` is not
    a verification: it is the honest label for "the model asserted these bytes"
    (an unverified offset pair survives under it — it is demoted, never dropped).

    ⛔ **WHICH WRITE DOORS CARRY IT — ONE list, ONE verdict each (#11239,
    review R5 on PR #11795).** An earlier version of this paragraph enumerated
    the doors and then contradicted itself: it listed
    ``hosted_api._execute_commit_writes`` among the doors that do NOT carry the
    field, then said in the next sentence that it does, and it described the
    carrier as a ``mentions=`` kwarg when the code sets ``point_props``. The
    verdicts below are the HEAD's code, one per door:

    - hosted REST ``CreatePointRequest`` / ``hosted_api.create_point`` — **NOT
      carried**. The model has no ``mentions`` field, and the route's
      ``sdk.create_point`` call forwards ``content``/``kind``/``tags``/``dedup``
      plus ``confidence``/``authoredBy``/``credibility`` — never the record.
    - self-host REST ``selfhost_api.CreatePointRequest`` / its ``create_point``
      route — **NOT carried**. A SEPARATE model and route, not an alias;
      ``#4032`` frames the pair as parity mirrors, so a hosted-only addition
      would re-open the divergence. Its route forwards no ``mentions`` either.
    - ``hosted_api._execute_commit_writes`` — **CARRIED on both of its CREATE
      legs** (the supersede leg and the plain-create leg), by setting
      ``point_props["mentions"]`` and only when the payload carries a
      non-empty record list. ⛔ Never ``mentions=_mention_props or None`` on the
      call: on a dedup hit a ``None`` in a generic prop REMOVES the property.
      ⚠️ Its **MERGE leg does NOT carry it**: `reconcile_payload` picks `merge`
      for same id + same content (the ordinary re-commit of an existing claim)
      and that leg is a zero-budget `SET p.updatedAt` bump that writes no prop
      and journals nothing, so a cue-ON re-capture over a claim first captured
      cue-OFF records nothing. Declared deliberately, tracked as `#11811`, and
      pinned by
      `tests/test_commit_endpoint.py::test_the_merge_leg_drops_a_stated_record_and_that_is_declared`.
    - the SDK capture seam (``_extract_session_v2``'s create branch) —
      **CARRIED**, into ``create_point``'s ``props`` exactly as it carries
      ``validFrom``. Create branch only, so a dedup hit writes nothing
      (first-writer).
    - the generic ``update_entity`` surface (``_update_entity``'s ``:Point``
      branch) — **CARRIED**, and journalled as ``PointRevised(mentions=…)`` so
      a rebuild reproduces it (review R1 on PR #11795: journaled here rather
      than left as a live-only third door).
    - ``EventAPI.add_point`` (``tortoise/api.py``) — **CARRIED**, and it is the
      door that makes the PROJECTION's encode load-bearing rather than
      defensive: `add_point` updates the point dict and journals
      ``PointAdded(point=p)`` with the payload's LIST spelling and calls no
      encoder of its own, so ``_upsert_point_props``'s call is the only one on
      its path (measured: neutering it stores nothing, live and replay). Pinned
      by ``tests/test_mention_write_11239.py::test_the_event_api_door_carries_a_mention_to_the_point``.

    ⛔ NO ARITHMETIC HERE ON PURPOSE — three rounds of this paragraph shipped a
    count that its own bullet list refuted. Read the verdicts above: the doors
    marked **CARRIED** are the carrier set, and the SDK Point doors
    (``sdk.create_point`` / ``sdk.update_point``) carry a caller-supplied value
    too — they are listed under "which call is load-bearing" in
    ``projection/entities.py`` rather than as payload doors. Every carried leg is
    **stored, never advertised**, so a graph read after a capture holds the claim
    AND the mentions it used.

    ⛔ Still NOT part of ``sdk._CAPTURE_PASSTHROUGH_PROPS``: that set is the
    public capture **RESPONSE** surface (``#2949`` response parity), and widening
    it would advertise a field no client model declares. The value is stored on
    the node only. On the node it is ONE compact JSON scalar —
    ``projection.entities.encode_json_record_props`` — because no path stores an
    array of maps (the projection denies it; a raw ``SET n += $p`` gets it
    degraded to ``null`` by the driver, ``#7369``); the payload keeps the record
    shape, and
    ``consistency._uncarried`` reads the same declaration so an armed capture no
    longer reports a ``_UNCARRIED_LIST`` it will never persist.

    ``tests/test_referentiality_11021.py::test_the_mention_record_reaches_the_
    claim_point_and_says_so`` pins the boundary from BOTH sides, so this docstring
    cannot quietly become a lie in either direction.

    ``span_start``/``span_end`` are the same "pointer, not payload" pair the
    Point carries (E4 / ``#5007``): all-or-nothing and ``end > start``, or both
    absent. Absent means "the surface was not uniquely locatable in the text the
    extraction saw" — never a fabricated offset, because an address that names
    the wrong bytes is worse than no address.
    """

    model_config = ConfigDict(extra="forbid")

    surface: str = Field(min_length=1, max_length=200)
    claim_ref: str = ""              # the claim's own content (no `claim_id` — DM1)
    quote: str = Field(default="", max_length=200)
    span_start: int | None = Field(default=None, ge=0, le=SPAN_OFFSET_MAX)
    span_end: int | None = Field(default=None, ge=0, le=SPAN_OFFSET_MAX)
    #: Which text the offsets address: ``"quote"`` (the claim's own verbatim
    #: quote), ``"narrative"`` (the compiled story the extraction saw), or
    #: ``"model"`` (the extraction model supplied them). A bare offset that does
    #: not say which space it is in is not an address — the Point's own span is
    #: quote-inside-turn, so the two are not interchangeable.
    span_source: Literal["", "quote", "narrative", "model"] = ""
    kind_guess: str | None = Field(default=None, max_length=60)
    rule_id: str = ""                # which rule held it — no silent hold

    @model_validator(mode="after")
    def _span_is_an_address(self) -> Mention:
        validate_span(self.span_start, self.span_end)
        return self


class Point(BaseModel):
    """A single extracted point — content-addressed id, closed kind vocab."""

    model_config = ConfigDict(extra="forbid")

    id: str
    content: str = Field(min_length=1, max_length=1000)
    pointKind: str = Field(min_length=1)
    reason: Literal["NEW", "REVISES"]  # CONNECTS/RESOLVES CUT in v1 (§6.1)
    confidence: float
    c_cal: float
    about_entities: list[str] = Field(default_factory=list)
    source_ref: str = Field(min_length=1)  # REQUIRED — resolves to a Source
    quote: str = Field(default="", max_length=200)
    when: str = Field(default="", max_length=40)  # "" = undated (E1, #1533)
    search_keys: list[str] = Field(default_factory=list)  # E3: 2-4 aliases + verbatim tokens
    source_turn_id: int | None = Field(default=None, ge=0)  # E3: 0-based conversation turn index
    # E4 (#5007) — the verbatim SPAN link: character offsets into the Source's
    # raw text, so a consumer can RE-FETCH the exact sentence at answer time.
    # ⛔ A POINTER, not a payload (D10 §9.5 / R3): the raw text stays in raw
    # storage (Supabase) and its location is addressed by these offsets — the
    # span TEXT is never stored on the Point. A half span is not an address,
    # so the two are all-or-nothing and `span_end` must be past `span_start`.
    span_start: int | None = Field(default=None, ge=0, le=SPAN_OFFSET_MAX)
    span_end: int | None = Field(default=None, ge=0, le=SPAN_OFFSET_MAX)
    status: Literal["live", "draft"] = "draft"
    tier: Literal["A", "B"] | None = Field(
        default=None,
        description="Tier-A state-value marker (approved E2) — classification "
                    "hint; absence = Tier-B default",
    )
    slots: ParticipantSlots | None = None  # #1418: typed participant slots
    # #11021: the phrases this claim POINTED with but did not NAME. Additive-
    # optional, so a pre-#11021 payload validates unchanged, and the write path
    # never promotes a member to an :Object — a mention is a record, not a node.
    # ⛔ NOT a declared REST field, and NOT part of the capture RESPONSE surface
    # (`sdk._CAPTURE_PASSTHROUGH_PROPS`) — it is a writer-produced record, not a
    # client field. It IS persisted on the node since #11239:
    # `projection.entities.encode_json_record_props` stores it as one compact
    # JSON scalar, and the write doors that carry it are enumerated with one
    # verdict each in `Mention`'s docstring (the carrier set is the list of
    # doors marked CARRIED there — deliberately no count, which three rounds
    # proved cannot be kept true).
    mentions: list[Mention] = Field(default_factory=list)

    @model_validator(mode="after")
    def _span_is_an_address(self) -> Point:
        """E4 (#5007): a span is a pointer, so it must be COMPLETE and sane.

        All-or-nothing: `source_turn_id` + one offset is not an address, and a
        consumer that cannot re-fetch is exactly the failure the fourth layer
        exists to prevent. Empty spans are also rejected (`end > start`) — a
        zero-length address names no text.
        """
        validate_span(self.span_start, self.span_end)
        return self

    @field_validator("when")
    @classmethod
    def _iso_date_prefix(cls, v: str) -> str:
        """E1 (#1533): the occurrence-time slot is an ISO date (YYYY-MM-DD
        prefix — bare date or full datetime, matching the extractor's
        _valid_iso_date gate); "" = undated. Junk is rejected at the Layer-1
        contract so a direct client cannot store garbage as p.when."""
        if not v:
            return v
        if not re.match(r"^\d{4}-\d{2}-\d{2}([Tt ].*)?$", v.strip()):
            raise ValueError("when must be an ISO date (YYYY-MM-DD...) or empty")
        return v

    @field_validator("search_keys")
    @classmethod
    def _search_keys(cls, v: list[str]) -> list[str]:
        if v is None:
            return []
        out: list[str] = []
        for k in v:
            k = str(k).strip()
            if not k or len(k) > 60:
                raise ValueError("search_keys entries must be 1-60 characters")
            if k not in out:
                out.append(k)
        if len(out) > 4:
            raise ValueError("search_keys allows at most 4 entries")
        return out

    @field_validator("id")
    @classmethod
    def _content_addressed_id(cls, v: str) -> str:
        if not v.startswith("pt_"):
            raise ValueError(
                "point id must use the content-addressed pt_<sha> form"
            )
        return v


class OperatorTarget(BaseModel):
    """MITIGATES edge-identity triple — the operator MERGE key (PL1).

    #4937: this identifies the operator BRIDGE a mitigation attacks; it is
    not a peer of the ``Operator`` it belongs to.

    #12067: a bridge can also be a COHERENCE operator. Both mechanisms are
    stored on the ``:IMPL`` edge type (`ep.MECHANISM_REL_TYPES`), so the
    ``src``/``dst``/edge half of the key is unchanged — only the mechanism the
    operator NODE declares differs, and a mitigation that named ``IMPL`` for a
    pair carrying ``coherence`` missed its target and was dropped.
    """

    model_config = ConfigDict(extra="forbid")

    src: str
    dst: str
    op_type: Literal["IMPL", "coherence"] = "IMPL"


class Operator(BaseModel):
    """Epistemic operator record — IMPL / NAND / coherence, or the MITIGATES bridge-attack.

    ``op_type`` is the WIRE vocabulary of the commit payload's ``operators``
    array. Its four values are NOT four operator kinds:

    * ``IMPL`` / ``NAND`` / ``coherence`` — the THREE mechanism kinds (a reified
      operator Point, ``is_operator: true``, carrying direction + an optional
      label). ``coherence`` reuses the ``:IMPL`` edge type for storage; the
      mechanism of record is this node's ``op_type`` (#12067).
    * ``MITIGATES`` — the wire spelling of a **bridge-attack**: ``target``
      names the operator bridge it damps and ``strength`` is the LEGACY #2315
      number, which the engine GRADES onto the closed ``decrease`` ladder of the
      signed modulator (#14936; ``weights.py``): 0.10 ⇒ ×0.80, 0.30 ⇒ ×0.625,
      0.50 ⇒ ×0.50 at full premise confidence — never a boost. It prices
      ``w_eff = w * m``, ``m`` from ``weights.MITIGATION_MODULATOR_LADDER``.
      ⛔ ``w_eff = w × (1 − strength)`` is NOT the engine's arithmetic any more:
      it is exact only at 0.20 / 0.375 / 0.50 of the legacy scale, so a stated
      0.30 prices ×0.625 and not the ×0.70 that formula predicts (#15666
      review). The commit path routes this
      record to ``mitigate_operator``, which writes a mitigation Point +
      ``(op)-[:mitigated_by]->(m)`` — NEVER a generic operator (#4937, the F1
      ruling on #2552). The spelling is retained for backward compatibility
      with older clients/extractors; ``target``/``strength`` are REQUIRED on
      it precisely because it is not a peer operator.

    No op_<sha> ids (PL1).
    """

    model_config = ConfigDict(extra="forbid")

    src: str
    dst: str
    # #12067: the mechanism set is closed at THREE, and the wire contract must
    # carry every mechanism the SDK accepts — a payload carrying a coherence
    # operator is shape-valid (`validate_payload_dict` is what both the hosted
    # API and the SDK's client-side pre-check run), so leaving the third value
    # out made the commit surface disagree with `create_operator`.
    op_type: Literal["IMPL", "NAND", "coherence", "MITIGATES"]
    # #7852: the Layer-1 direction vocabulary — the model's four values plus
    # the two legacy aliases. Must stay equal to `live.ACCEPTED_DIRECTION_VALUES`;
    # `tests/test_direction_storage_7852.py` pins the two sets, so widening one
    # without the other reds instead of silently rejecting a valid token.
    direction: Literal["unidirectional", "bidirectional", "->", "<-", "<->", "-"] | None = None
    target: OperatorTarget | None = None
    strength: float | None = Field(default=None, ge=0.10, le=0.50)


class ExtractorInfo(BaseModel):
    """Top-level extractor block (SINGLE copy, §6.1)."""

    model_config = ConfigDict(extra="forbid")

    version: str = Field(min_length=1)
    mode: str = Field(min_length=1)
    calibration_version: str = Field(min_length=1)


class TelemetryExtractor(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: str = Field(min_length=1)
    mode: str = Field(min_length=1)
    calibration_version: str | None = None  # T11 (#1272): persist the calibration stamp


class TelemetryModel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: str = Field(min_length=1)
    id: str = Field(min_length=1)
    cfg_hash: str | None = None


class TelemetryCounts(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kept: int = 0
    candidate: int = 0
    segment: int = 0
    window: int = 0
    empty_windows: int = 0


class Telemetry(BaseModel):
    """Extraction telemetry — NO conversation content, NO graph-side counts
    (server derives merge/supersede/held/draft/live from Session counters)."""

    model_config = ConfigDict(extra="forbid")

    extractor: TelemetryExtractor
    model: TelemetryModel
    counts: TelemetryCounts = Field(default_factory=TelemetryCounts)
    keep_ratio: float | None = None   # T11: None = not measured (server derives)
    dedup_hits: int | None = None     # T11: None = not measured (server derives)
    frontier_calls: int = 0
    llm_cost_usd: float | None = None
    extraction_ms: int = 0
    retry_count: int = 0
    last_error_code: str | None = None
    confidence_histogram: list[int] | None = None  # T11: None = not measured

    @field_validator("confidence_histogram")
    @classmethod
    def _ten_buckets(cls, v: list[int] | None) -> list[int] | None:
        if v is None:
            return None
        if len(v) != 10:
            raise ValueError(
                "confidence_histogram must have exactly 10 buckets (0.1 steps)"
            )
        return v


class CommitEvent(BaseModel):
    """An episodic record — an Event NODE (issue #1013: NEVER a point with
    pointKind event). eventKind from the ontology vocabulary."""

    model_config = ConfigDict(extra="forbid")

    id: str
    eventKind: str = Field(min_length=1)
    content: str = Field(min_length=1, max_length=1000)
    edu_index: int | None = None
    confidence: float = 0.9
    about_entities: list[str] = Field(default_factory=list)
    source_ref: str = Field(min_length=1)  # REQUIRED — resolves to a Source
    captured_at: str | None = None
    started_at: str | None = Field(default=None, max_length=40)  # valid time (E1, #1533) — matches captured_at convention
    slots: ParticipantSlots | None = None  # #1418: typed participant slots
    # #16631: typed reading value & unit on Event commit payloads (additive-optional;
    # pre-#16631 payloads omit both and keep byte-identical canonical hashes).
    value: float | None = None
    unit: str | None = Field(default=None, max_length=60)

    @field_validator("value", mode="before")
    @classmethod
    def _finite_numeric_value(cls, v: Any) -> float | None:
        if v is None:
            return None
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise ValueError("value must be a finite real number (not bool)")
        out = float(v)
        if not math.isfinite(out):
            raise ValueError("value must be a finite real number")
        return out

    @field_validator("unit")
    @classmethod
    def _trimmed_unit(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip()
        return cleaned or None

    @field_validator("started_at")
    @classmethod
    def _iso_date_prefix(cls, v: str | None) -> str | None:
        """E1 (#1533): the Event valid-time payload field is an ISO date
        (YYYY-MM-DD prefix — bare date or full datetime, matching the
        extractor's _valid_iso_date gate). Junk is rejected at the Layer-1
        contract so a direct client cannot store garbage as e.startedAt."""
        if v is None:
            return None
        s = v.strip()
        if not re.match(r"^\d{4}-\d{2}-\d{2}([Tt ].*)?$", s):
            raise ValueError("started_at must be an ISO date (YYYY-MM-DD...)")
        return v

    @field_validator("id")
    @classmethod
    def _content_addressed_id(cls, v: str) -> str:
        if not v.startswith("ev_"):
            raise ValueError(
                "event id must use the content-addressed ev_<sha> form"
            )
        return v


class SupersessionRecord(BaseModel):
    """A client-derived supersession (#1350, decision 1a): the extractor
    observed 'B replaces A' in the conversation. The server persists it as
    an ObjectSuperseded event (projection folds it into Object.status) or,
    for POINT-level refs (E5 #1537 — ``superseded``/``supersedes_by`` are
    content-addressed ``pt_<sha>`` ids, dispatched by prefix at the write
    sites), as a CORRECTS edge via the canonical ``supersede_point()``. Additive-
    optional so old clients' payloads still validate (no migration) — with
    ONE deliberate exception (#2243): ``evidence`` is capped at 200 chars, so
    a client that previously sent longer evidence now gets a 422. The two ref
    fields stay uncapped on purpose (see the note below)."""

    model_config = ConfigDict(extra="forbid")

    # ⛔ ``superseded``/``supersedes_by`` are DELIBERATELY UNCAPPED (#2243):
    # they carry entity NAMES, and an Object name is IDENTITY — the write
    # path MERGEs on it and stores it VERBATIM. #5370/#5390 removed the
    # fold's own 200-char cap on the successor name precisely because it was
    # LOSSY (a >200-char successor folded to a prefix that names NO Object,
    # so a live successor rendered "no successor record found"). A
    # ``max_length`` here would 422 that reproduced, supported case instead.
    # ``evidence`` is free text (no identity role) and IS capped, mirroring
    # ``Point.quote`` (≤200, :382) so a malformed batch cannot embed MBs
    # inside the 8 MiB body cap.
    #
    # RESIDUAL (known, deliberate): the uncapped ref fields are interpolated
    # into the per-record WARN lines (commit_ops.py:525/551/596/633), so a
    # single WARN can still be body-cap-scale. What the caps DO bound is the
    # WARN COUNT (≤ MAX_OPERATORS records), which is the amplification the
    # issue describes; per-WARN size stays bounded only by the 8 MiB request
    # cap.
    superseded: str = Field(min_length=1)   # existing entity id OR name
    supersedes_by: str = Field(min_length=1)  # the new entity's name
    evidence: str = Field(default="", max_length=200)


class ConflictRecord(BaseModel):
    """A cross-capture competing-evidence conflict (#14198 / Decision A).

    ``src`` is an emitted point id of this commit (``pt_<sha>``); ``dst`` is
    an existing prior graph point id (``pt_<sha>``). Kept separate from
    ``operators[]`` so Layer-1 preserves endpoint closure on ``operators[]``
    while allowing both write doors to materialize the NAND edge. Additive-
    optional so older payloads remain valid and hash-identical.
    """

    model_config = ConfigDict(extra="forbid")

    src: str = Field(min_length=1)
    dst: str = Field(min_length=1)
    # The SAME vocabulary `Operator.direction` accepts — `create_operator`
    # refuses anything outside `live.ACCEPTED_DIRECTION_VALUES`, and an
    # operator write it refuses is swallowed by `apply_payload_operators`,
    # so a token it does not know is a conflict edge that silently never lands.
    direction: Literal[
        "unidirectional", "bidirectional", "->", "<-", "<->", "-"
    ] = "unidirectional"
    label: str | None = Field(default=None, max_length=200)

    @field_validator("src", "dst")
    @classmethod
    def _point_id_form(cls, v: str) -> str:
        if not v.startswith("pt_"):
            raise ValueError(
                "conflict endpoint must use the pt_<sha> point id form"
            )
        return v


class CommitPayload(BaseModel):
    """The full POST /v1/sessions/commit request body (§6.1)."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["1"] = "1"
    session_id: str = Field(min_length=1)  # client-stable
    client_commit_id: str = Field(min_length=1)  # SHA-256 over canonical JSON
    captured_at: str  # ISO8601 (bi-temporal capture, amendment §4.3 #2)
    extractor: ExtractorInfo
    summary: str = ""  # Document.summary
    story_arc: str = ""  # Document.story_arc (amendment §4.3 #4)
    provenance_refs: list[ProvenanceRef] = Field(default_factory=list)
    sources: list[Source] = Field(default_factory=list)
    entities: list[Entity] = Field(default_factory=list)
    points: list[Point] = Field(default_factory=list)
    events: list[CommitEvent] = Field(default_factory=list)  # #1013: Event nodes
    operators: list[Operator] = Field(default_factory=list)
    supersessions: list[SupersessionRecord] = Field(default_factory=list)  # #1350
    conflicts: list[ConflictRecord] = Field(default_factory=list)  # #14198
    telemetry: Telemetry

    @field_validator("session_id")
    @classmethod
    def _non_blank_session_id(cls, v: str) -> str:
        # #4005 review P1: ``session_id=" "`` passed ``min_length=1`` and
        # then raised inside the write's Source derivation AFTER the Session
        # counters, Document and Event were written — a redacted 500 with the
        # CommitRecord stuck ``partial`` and a non-converging retry. The id is
        # the Source's collision domain, so reject a blank one at Layer-1.
        #
        # #8290 review P1: this door used to be the FOURTH of four caller-id
        # doors and the only one that judged the id with its own ad-hoc test
        # instead of the shared predicate. It is not a cosmetic difference:
        # the payload's id is written VERBATIM as a ``:Session``
        # (``hosted_api._execute_commit_writes`` / the budget-held path) and as
        # an ``AgentSession`` Event under the same id, so an id inside the
        # RESERVED demo namespace would be filed here and then hidden by every
        # session read surface — written, durable (the replay fold is
        # BLANK-ONLY by #9594/#9553, so it survives), and invisible to its
        # owner. Delegating to ``ids.session_id_refusal`` keeps ONE predicate
        # across all three caller-id doors — and, since #11576's review, one REASON
        # plus THIS door's own REMEDY (``may_mint=False``): its ``session_id`` is
        # required, so the mint advice the other TWO doors give is a remedy this
        # one rejects.
        #
        # ⛔ Deliberately NOT widened: ``projection._writable_container_id`` (the
        # REPLAY half) stays BLANK-ONLY — #9594/#9553 govern it, and a replay that
        # started refusing rows an older tree legitimately wrote would LOSE those
        # rows.
        #
        # ``is not None``, never truthiness: a refusal is a STRING and every
        # sibling door compares it that way, so an empty refusal can never
        # silently read as "admit" here either — the polarity this door exists
        # to share. (The module already imports ``session_id_refusal`` from
        # ``.ids`` beside ``content_hash``; no local re-import.)
        refusal = session_id_refusal(v, may_mint=False)
        if refusal is not None:
            raise ValueError(refusal)
        return v

    @field_validator("captured_at")
    @classmethod
    def _iso8601(cls, v: str) -> str:
        try:
            datetime.fromisoformat(v)
        except ValueError:
            raise ValueError("captured_at must be an ISO 8601 timestamp")  # noqa: B904
        return v


# ── #4051 §3.1: the per-org ingest charge ────────────────────────────────
# The input to ``quota.commit_ingest_admit``. Computed from the PAYLOAD, never
# from metering: the PL4 figure (``plan.reconcile.net_new``) is
# points+entities+operators only, so an ``events[]``-only commit meters 0 while
# minting a :Event per entry — a budget keyed on it would be bypassable by the
# very hole it exists to bound.

#: Nodes the write phase mints for EVERY commit, before any payload entry:
#: the ``:CommitRecord`` idempotency anchor (``commit_idempotency._MERGE_CYPHER``
#: — merged before ANY gate on this handler, so a refused request mints it
#: too), the ``:Session`` MERGE, its transcript ``:Source`` (D10 — a document IS
#: a ``:Source``) and the AgentSession ``:Event``
#: (``hosted_api._execute_commit_writes`` steps 1-3). The last three are exactly
#: the labels `_count_resource("points")` does NOT match, which is why a
#: ``points: []`` commit was invisible to every quota (#4051).
_COMMIT_FIXED_NODES = 4

#: The planning figure the repo's own cost basis uses for ONE node
#: (``product/pricing.json`` → ``billing.cost_basis.bytes_per_node`` = 1024).
#: Deliberately NOT a price and NOT a cap input — ``tortoise/graph_storage.py``
#: records that the ``bytes_per_node`` constant and ``max_graph_nodes`` are
#: owner territory and stay untouched. This is a RATE unit: it converts "how
#: many nodes will this request leave behind" into stored bytes, so a
#: node-counting loop cannot be cheap merely because each node is small.
#: A test ties the value to pricing.json, so an owner retune of the cost basis
#: cannot silently leave this rate charging the old figure.
COMMIT_INGEST_BYTES_PER_NODE = 1024

#: Nodes ONE ``points[]`` entry costs at most. The write phase
#: (``hosted_api._execute_commit_writes`` §5/§6b) takes one of three reconcile
#: actions per entry, and they do NOT mint the same number of nodes:
#:
#: * ``new`` → the ``:Point`` + its ``PointAdded`` ``:GraphEvent`` = **2**;
#: * ``supersede`` → the successor ``:Point`` + its ``PointAdded``, **and** the
#:   predecessor's ``PointSuperseded`` ``:GraphEvent``
#:   (``sdk.supersede_point``, hosted_api §6b) = **3**;
#: * ``merge`` → ``MATCH (p:Point {id:$pid}) SET p.updatedAt`` only = **0**.
#:
#: Charging **3** per entry is therefore the upper bound over every action, and
#: it is deliberate that the payload-only signature cannot tell them apart: an
#: entry is charged for the WORST shape it can take. Review cycle 3 measured the
#: 2-node flat rate under-charging a superseding point by exactly one node — the
#: fail-OPEN direction — so the rate follows the reconcile actions, not the
#: payload shape. (Over-charging a ``merge`` entry by 3 nodes is the accepted
#: direction; it delays a request where under-charging would remove the bound.)
_COMMIT_POINT_ENTRY_NODES = 3

#: ``operators[]`` — 2 nodes for ``IMPL``/``NAND`` (``sdk.create_operator``:
#: the operator ``:Point`` + its ``OperatorAdded`` ``:GraphEvent``), **3** for a
#: ``MITIGATES`` bridge-attack: ``sdk.mitigate_operator`` CREATEs the mitigation
#: ``:Point`` and then emits BOTH ``PointAdded`` and ``OperatorAdded`` for it —
#: two durability records, not one. The mitigation Point is in no other lane
#: (it is not a ``points[]`` entry), so this entry must carry it.
_COMMIT_OPERATOR_ENTRY_NODES = 2
_COMMIT_MITIGATES_ENTRY_NODES = 3

#: ``supersessions[]`` — the canonical ``pt_<sha>`` fold routes to
#: ``sdk.supersede_point`` (one ``PointSuperseded`` ``:GraphEvent``) and the
#: entity fold to ``ObjectSuperseded``; two also covers the edge/status writes
#: that mint no node.
_COMMIT_SUPERSESSION_ENTRY_NODES = 2

_COMMIT_FLAT_NODE_LANES = ("entities", "events")

#: Step 4 retains the Source, its ownership metadata and the binding that
#: makes a registration retry safe. The fixed transcript uses another writer.
_COMMIT_REGISTERED_SOURCE_NODES = 3


def _operator_op_type(op) -> str:
    """The wire ``op_type`` of one ``operators[]`` entry, model or raw dict."""
    if isinstance(op, dict):
        return str(op.get("op_type") or "")
    return str(getattr(op, "op_type", "") or "")


def declared_commit_write_count(payload) -> int:
    """Graph NODES one commit payload will mint — a declared UPPER bound.

    * ``_COMMIT_FIXED_NODES`` — the ``:CommitRecord`` anchor, ``:Session``, its
      transcript ``:Source`` and the AgentSession ``:Event``;
    * three nodes per registration (Source, ownership and retry binding).
      Step 4 registers each ``sources[]`` entry and one session Source when
      ``provenance_refs`` is non-empty, regardless of the number of spans;
    * ``entities[]``/``events[]``: one node per entry;
    * ``points[]``: ``_COMMIT_POINT_ENTRY_NODES`` (3) per entry — the bound over
      the ``new``/``supersede``/``merge`` reconcile actions;
    * ``operators[]``: 3 for a ``MITIGATES`` bridge-attack, 2 otherwise;
    * ``supersessions[]``: ``_COMMIT_SUPERSESSION_ENTRY_NODES`` (2) per entry.

    Each lane's rate is the WORST shape that entry can take, because the
    function is a pure function of the REQUEST (it must be computable and
    testable without the graph, and must not move as the graph changes) — it
    deliberately does not read ``plan.reconcile``, whose per-entry action is
    only known after reconciliation and would make the same request charge
    differently depending on what the tenant already wrote.

    ``provenance_refs[]`` entries are otherwise NOT charged one-for-one: beyond
    that single registration they grow the session ``:Source``'s stored
    ``provenance_spans`` property rather than minting nodes, and their count is
    already bounded by ``quota.MAX_PROVENANCE_REFS`` — the payload term of
    :func:`commit_ingest_charge_bytes` charges the bytes they actually add.

    UPPER, deliberately, in both directions that can be wrong: a MERGE that
    finds an existing node mints nothing, and the ``:GraphEvent`` term is
    charged per ENTRY rather than per actual event, so a replay-heavy or
    dedup-heavy client is charged for more than it writes. That is the
    fail-closed direction for a throttle (over-charging delays a request;
    under-charging removes the bound). A payload shape that mints MORE nodes
    than this returns is a defect: the charge must never be cheaper than the
    write — pinned against the GRAPH by
    ``tests/test_commit_endpoint.py::TestCommitOrgIngestBound``,
    ``test_the_charge_is_never_cheaper_than_the_write``, on a ``new``, a
    ``supersede`` and a ``MITIGATES`` shape.
    """
    total = _COMMIT_FIXED_NODES
    registered_sources = len(getattr(payload, "sources", None) or ())
    if getattr(payload, "provenance_refs", None):
        registered_sources += 1
    total += _COMMIT_REGISTERED_SOURCE_NODES * registered_sources
    for lane in _COMMIT_FLAT_NODE_LANES:
        total += len(getattr(payload, lane, None) or ())
    total += _COMMIT_POINT_ENTRY_NODES * len(getattr(payload, "points", None) or ())
    total += _COMMIT_SUPERSESSION_ENTRY_NODES * len(
        getattr(payload, "supersessions", None) or ())
    total += _COMMIT_OPERATOR_ENTRY_NODES * len(
        getattr(payload, "conflicts", None) or ())
    for op in getattr(payload, "operators", None) or ():
        total += (_COMMIT_MITIGATES_ENTRY_NODES
                  if _operator_op_type(op) == "MITIGATES"
                  else _COMMIT_OPERATOR_ENTRY_NODES)
    return total


def commit_ingest_charge_bytes(payload) -> int:
    """The stored BYTES one commit is charged against its org's ingest budget.

    ``max(payload bytes, nodes it will mint × 1024)``:

    * the **payload term** stops the fat-property bypass — ``summary`` and
      ``story_arc`` carry no field cap (Layer-1 caps point content/quote and the
      event/source/entity counts, not these two), so a commit of three nodes
      carrying an 8 MiB summary would add megabytes for a few hundred bytes of
      node charge. It is the **whole re-serialized §6.1 request body**
      (``model_dump_json()``), NOT the ``canonical_payload`` subset the server
      hashes for ``client_commit_id`` — that one omits ``sources``,
      ``provenance_refs``, ``telemetry``, ``extractor`` and each point's
      ``confidence``/``c_cal``/``status``/``reason``, so charging it would
      understate the bytes a client actually sends (``docs/INGEST_CONTRACT.md``
      §9 states the unit in these terms);
    * the **node floor** stops the reverse — a ``points: []`` commit's ~840 B
      body mints ~4 KB of nodes (``_COMMIT_FIXED_NODES`` = 4), which is the
      cheapest iteration of the very loop #4051 is about (measured pre-fix:
      unbounded).

    Serializing the payload costs one pass; the commit path ALSO canonicalizes
    a JSON subset per request, but only to hash ``client_commit_id`` — this
    charge deliberately measures the full body instead. It runs on the
    endpoint's worker thread (``asyncio.to_thread(_commit_sync)``), never on
    the event loop.

    ⛔ THE PAYLOAD TERM CAN NEVER BE ``0``. ``model_dump_json`` RAISES on a value
    it cannot render as UTF-8 — a lone surrogate (``"\\ud800"``, carried as a
    JSON escape by any body and accepted by the schema) does it, and the field
    carrying it need not be one the request is charged for: ``telemetry``'s
    free-form strings are excluded from ``canonical_payload`` and are never
    METERED, so a 500 KB ``summary`` used to write while the charge collapsed to
    the node floor — the fail-OPEN direction for a throttle, one endpoint away
    from the capture lane's identical hole (#4051 §3.1, found by review of
    PR #11214). ``payload_envelope_bytes`` renders the same model through
    ``json.dumps`` with ``ensure_ascii``, which ESCAPES a lone surrogate instead
    of raising, and encodes with ``surrogatepass``, which cannot fail on any
    ``str`` a JSON body can produce.
    """
    return max(payload_envelope_bytes(payload),
               declared_commit_write_count(payload) * COMMIT_INGEST_BYTES_PER_NODE)


def payload_envelope_bytes(model) -> int:
    """Bytes of a validated request model — and it can never come out ``0``.

    Shared by BOTH session write lanes' charges (commit: this module; capture:
    ``hosted_api.capture_ingest_charge_bytes``), because they spend ONE per-org
    window: an under-count on either is a free write on both.

    The fast path is ``model_dump_json`` (the canonical re-serialization). Its
    fallback must never be ``0``: a body the fast path cannot render is still a
    body that gets stored, so returning ``0`` charges the node floor only and
    removes the bound. ``json.dumps`` with ``ensure_ascii`` ESCAPES a lone
    surrogate instead of raising, and ``surrogatepass`` cannot fail on any
    ``str`` a JSON body can carry — so the fallback OVER-counts the escape
    rather than under-counting the write.
    """
    try:
        return len(model.model_dump_json().encode("utf-8"))
    except Exception:  # never shrink to 0; model_dump() is the only branch
        # that can still raise (the docstring scopes the guarantee to any ``str``
        # a JSON body can carry, not to the model itself)
        return len(json.dumps(model.model_dump(), default=str,
                              ensure_ascii=True)
                   .encode("utf-8", "surrogatepass"))


# ── Layer-1 validation (deterministic) ────────────────────────────────────

# Required fields (plan §4.5) — missing any of these is the 400 class;
# every other Layer-1 violation is 422 (per-type caps resolution, #952).
REQUIRED_FIELDS: tuple[str, ...] = (
    "schema_version", "session_id", "client_commit_id", "captured_at",
    "extractor", "points", "telemetry",
)

VALID_COMMIT_STATUSES: tuple[str, ...] = ("fully_written", "held", "partial")


@dataclass
class Layer1Result:
    """Outcome of the Layer-1 gate.

    errors maps field paths → human-readable reasons (the 422
    ``{detail: {field: [reasons], code?}}`` shape); code is
    ``commit_id_mismatch`` / ``calibration_mismatch`` / None.

    warnings (#405) — additive domain-rule violations (intra-payload,
    warn-first): the commit STILL WRITES; warnings ride the 200 response
    (``warnings[]``). Each warning: {rule, kind, ref, message, fix, severity}
    where severity is the resolved chain enforcement (warn/retry/block).
    Block-severity warnings (Phase B, wired-but-inactive in prod — no
    production chain is 'block') reject the commit in the endpoint.
    """

    ok: bool
    errors: dict[str, list[str]] = field(default_factory=dict)
    code: str | None = None
    warnings: list[dict] = field(default_factory=list)


class Layer1Error(ValueError):
    """Raised by helpers that need a Layer-1 result carried on the exception
    (the endpoint catches it → 422)."""

    def __init__(self, result: Layer1Result):
        super().__init__(str(result.errors))
        self.result = result


def missing_required_fields(raw: dict) -> list[str]:
    """400-class check — required payload fields present (plan §4.5)."""
    return [f for f in REQUIRED_FIELDS if raw.get(f) in (None, "")]


def shape_errors(exc: ValidationError) -> dict[str, list[str]]:
    """Pydantic shape violations → {field-path: [reasons]} (422 class).

    List indices render as ``points[0].content`` (matching the semantic
    layer's key convention).
    """
    errors: dict[str, list[str]] = {}
    for e in exc.errors():
        out = ""
        for part in e["loc"]:
            if isinstance(part, int):
                out += f"[{part}]"
            elif out:
                out += f".{part}"
            else:
                out = str(part)
        errors.setdefault(out, []).append(e["msg"])
    return errors


# ── Atomicity shape (deterministic — no coordination cues, ≤1 commissive) ─

_COORDINATION_CUE = re.compile(r"\b(and|but|or)\b", re.IGNORECASE)
_NUMBERED_LIST_ITEM = re.compile(r"\b\d{1,2}[.)]\s*[A-Za-z]")
_COMMISSIVE_PREDICATES = re.compile(
    r"\b(will|shall|commit(?:s|ted|ting)?|agree(?:s|d)?|promise(?:s|d)?|"
    r"pledge(?:s|d)?)\b",
    re.IGNORECASE,
)


def atomicity_violations(content: str, point_kind: str) -> list[str]:
    """Deterministic atomicity-shape check (plan §4.5 / E9 semantics).

    A point must be a single assertion: coordination cues (and/but/or) or a
    serial-list enumeration (≥2 commas, or ≥2 numbered items) indicate a
    compound assertion; a decision-class point commits to at most ONE thing
    (≤1 commissive predicate — DECISION_POINT_KINDS per pack_registry).
    Heuristic by design — the deterministic mirror of the enforcer's E9.

    T5 carve-out (#1272): ``pointKind == "statement"`` (the extraction-only
    kind) skips the coordination-cue and comma checks — LLM-synthesized
    argument sentences naturally carry commas/connectives and the R2
    atomicity contract's purpose is decision-class atomicity (the commissive
    check, which already never fires for statement). The statement carve-out
    is documented, not silent: the construct path emits statement points
    from the summary's argument wiring.
    """
    violations: list[str] = []
    if point_kind == "statement":
        # T5 carve-out (#1272): argument sentences are naturally
        # compound-looking (commas/connectives) and R2's atomicity purpose
        # is decision-class atomicity — the commissive check never fires for
        # statement (∉ DECISION_POINT_KINDS). The carve-out is documented,
        # not silent: construct-path statement points are LLM-synthesized
        # argument wiring from the summary.
        return violations
    if _COORDINATION_CUE.search(content):
        violations.append("coordination cue (and/but/or) — compound, "
                          "non-atomic assertion")
    commas = content.count(",")
    if commas >= 2:
        violations.append(
            f"serial-list enumeration ({commas} comma-separated items) — "
            "compound assertion")
    numbered = _NUMBERED_LIST_ITEM.findall(content)
    if len(set(numbered)) >= 2:
        violations.append("numbered-list enumeration — compound assertion")
    if point_kind in DECISION_POINT_KINDS:
        commits = _COMMISSIVE_PREDICATES.findall(content)
        if len(commits) > 1:
            violations.append(
                f"{len(commits)} commissive predicates on a decision-class "
                "point — compound commitment (max 1)")
    return violations


def _point_key(p: Any) -> str:
    return _f(p, "id")


def _bare_kind(k: Any) -> str:
    """Bare + case-folded kind — the (name, kind) slot-entity matching key.
    Entities merge by (name, kind) with namespace-preserving spelling
    ("core:plan" vs "plan" are the same entity), so slot references match
    against the bare form."""
    return str(k or "").strip().rsplit(":", 1)[-1].lower()


def _slot_role_refs(slots: Any) -> list[tuple[str, Any]]:
    """(role, ref) pairs for the entity-role slots (subject/object).

    The ``event`` slot is event-as-content (#1417 B2) — its binding belongs
    to the #1417 ``aboutEvent`` work, which ``subject_binding._ROLE_TARGET``
    deliberately excludes, and NOTHING resolves it against entities: not
    Layer-1 and not the #1370 write path (a slot name like "the Aug 3
    meeting" is not an entity name and must not 422 on that basis).
    #11021 P3-a.
    Accepts ParticipantSlots models or plain dicts (the local extractor
    mirrors payloads as dicts); non-dict refs are skipped defensively.
    """
    if not slots:
        return []
    if isinstance(slots, dict):
        get = lambda role: slots.get(role) or []  # noqa: E731
    else:
        get = lambda role: getattr(slots, role) or []  # noqa: E731
    return [(role, ref) for role in ("subject", "object") for ref in get(role)
            if _f(ref, "name", "")]


def _f(obj: Any, name: str, default: Any = None) -> Any:
    """Read a field off a Pydantic model or a plain dict."""
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def validate_layer1(
    payload: CommitPayload, vocab: Vocab | None = None
) -> Layer1Result:
    """Deterministic Layer-1 semantic validation over a parsed payload.

    Checks (plan §4.5 / §6.1 Layer-1 block): per-type payload caps; closed
    vocab for pointKind + sourceKind (runtime-compiled); referential
    integrity (operator src/dst ∈ emitted point ids; about_entities ⊆
    entities; source_ref ∈ {session source} ∪ emitted sources[]); MITIGATES
    shape (target ∈ emitted IMPL operator keys ∧ strength ∈ [0.10, 0.50]);
    NAND direction REQUIRED; atomicity shape; client_commit_id recomputed and
    matched (→ code commit_id_mismatch). Content/quote caps + scalar enums
    are enforced by the Pydantic models (shape_errors) before this runs.
    """
    vocab = vocab or get_vocab()
    errors: dict[str, list[str]] = {}

    def add(field_key: str, reason: str) -> None:
        errors.setdefault(field_key, []).append(reason)

    # Per-type payload caps — Layer-1 → 422 (issue #952 cap resolution;
    # independent of the budget ceiling which counts NET-NEW → 402).
    if len(payload.points) > MAX_PAYLOAD_POINTS:
        add("points", f"payload point count {len(payload.points)} exceeds "
            f"MAX_PAYLOAD_POINTS ({MAX_PAYLOAD_POINTS})")
    if len(payload.entities) > MAX_ENTITIES:
        add("entities", f"entity count {len(payload.entities)} exceeds "
            f"MAX_ENTITIES ({MAX_ENTITIES})")
    if len(payload.operators) > MAX_OPERATORS:
        add("operators", f"operator count {len(payload.operators)} exceeds "
            f"MAX_OPERATORS ({MAX_OPERATORS})")
    # Supersessions (#2243): bound the batch too. The write path's
    # ``apply_supersessions`` emits ONE WARN PER RECORD (fail-open), so an
    # unbounded batch amplifies into a warning storm; this count cap is the
    # load-bearing half of the fix. It mirrors the operators cap (also
    # MAX_OPERATORS=500) and is the same order as entities (MAX_ENTITIES=500).
    if len(payload.supersessions) > MAX_OPERATORS:
        add("supersessions", f"supersession count "
            f"{len(payload.supersessions)} exceeds MAX_OPERATORS "
            f"({MAX_OPERATORS})")
    if len(payload.conflicts) > MAX_OPERATORS:
        add("conflicts", f"conflict count "
            f"{len(payload.conflicts)} exceeds MAX_OPERATORS "
            f"({MAX_OPERATORS})")
    # #4051 (§3.3): the collections the per-type caps above missed — they grow
    # stored data ONE ENTRY at a time (a node per ``events[]``/``sources[]``
    # entry; for ``provenance_refs[]`` a longer stored ``provenance_spans``
    # property, plus one more entry in the TRANSIENT ``session_ref_urls``
    # lookup map, which is never persisted), so with NO count cap the only
    # bound on ONE request was the 8 MiB body cap — the per-request multiplier
    # on the commit lane's unbounded-growth defect. Same class and same 422 as
    # the caps above: a request-SHAPE bound, not a retention one (#4010/#3853
    # untouched — these bound a REQUEST, never what a tenant may keep). What
    # each entry grows, and the ``spans``-size residual the ref COUNT does not
    # bound, are named in ``quota.MAX_EVENTS``.
    if len(payload.events) > MAX_EVENTS:
        add("events", f"event count {len(payload.events)} exceeds "
            f"MAX_EVENTS ({MAX_EVENTS})")
    if len(payload.sources) > MAX_SOURCES:
        add("sources", f"source count {len(payload.sources)} exceeds "
            f"MAX_SOURCES ({MAX_SOURCES})")
    if len(payload.provenance_refs) > MAX_PROVENANCE_REFS:
        add("provenance_refs", f"provenance ref count "
            f"{len(payload.provenance_refs)} exceeds MAX_PROVENANCE_REFS "
            f"({MAX_PROVENANCE_REFS})")

    # Atomicity shape (per point).
    for i, pt in enumerate(payload.points):
        for violation in atomicity_violations(pt.content, pt.pointKind):
            add(f"points[{i}].atomicity", violation)

    emitted_point_ids = {p.id for p in payload.points}
    emitted_event_ids = {e.id for e in payload.events}  # A1b (#1272): events are valid operator endpoints
    entity_names = {e.name for e in payload.entities}
    # (name, kind) keys — the D6 merge key for typed-slot resolution (#1418):
    # a slot must match the emitted entity's (name, bare kind), not just the
    # name ("core:plan" ≡ "plan" via _bare_kind)
    entity_keys = {(e.name, _bare_kind(e.kind)) for e in payload.entities}
    # The session Source identity is the CANONICAL ``session:<session_id>``
    # (#4005) — the same url the capture path materializes and delete_session
    # deletes. Layer-1 therefore accepts a point/event ``source_ref`` when it
    # names either a provenance basename (the W-7 client spelling) or an
    # emitted ``sources[]`` url. BOTH sides of this set (and the writer's
    # ``session_ref_urls`` map) derive the basename through the ONE shared
    # ``file_indexer.provenance_basename`` primitive — they used to disagree
    # on ``"."``/``"a/."`` and let a Layer-1-accepted ``source_ref`` fall
    # through to a bare-basename Source (#4005 review P2).
    session_source_ids = {provenance_basename(r.path)
                          for r in payload.provenance_refs}
    source_urls = {s.url for s in payload.sources}
    emitted_operator_keys = {
        (o.src, o.dst, o.op_type) for o in payload.operators
    }

    # Events (#1013): eventKind in the closed event vocab (core ∪ pack
    # eventKinds — #1933, epic #1891: the Layer-1 gate used a hardcoded
    # local set, so a mined pack event like ``ruleRevised`` 422'd);
    # about_entities referential; source_ref required.
    for i, ev in enumerate(payload.events):
        if ev.eventKind not in vocab.event_kinds:
            add(f"events[{i}].eventKind",
                f"eventKind {ev.eventKind!r} not in the ontology event vocabulary")
        for name in ev.about_entities:
            if name not in entity_names:
                add(f"events[{i}].about_entities",
                    f"entity {name!r} not in the emitted entities[]")
        for role, ref in _slot_role_refs(ev.slots):
            if (_f(ref, "name"), _bare_kind(_f(ref, "kind"))) not in entity_keys:
                add(f"events[{i}].slots.{role}",
                    f"slot {role} {_f(ref, 'name')!r} (kind "
                    f"{_f(ref, 'kind')!r}) does not resolve to an emitted "
                    "(name, kind) entity")
        if not ev.source_ref:
            add(f"events[{i}].source_ref", "source_ref is REQUIRED (R4)")

    # Closed vocab — pointKind AND sourceKind (ontology §5, amendment #5/#6).
    for i, pt in enumerate(payload.points):
        if pt.pointKind not in vocab.point_kinds:
            add(f"points[{i}].pointKind",
                f"pointKind {pt.pointKind!r} not in the compiled closed vocab "
                "(refresh the value brief — calibration_version)")
    for i, s in enumerate(payload.sources):
        if s.sourceKind not in vocab.source_kinds:
            add(f"sources[{i}].sourceKind",
                f"sourceKind {s.sourceKind!r} not in the ontology §5 "
                "source-type vocabulary")
    # ... and the FOURTH kind-bearing section (#5202). ``Entity.kind`` is only
    # ``Field(min_length=1)``, and the hosted door persists it verbatim as the
    # Object's ``objectKind`` — so before this check a mis-cased canonical
    # spelling (``core:workItem``) or a kind no vocabulary declares reached the
    # graph as if the gate had admitted it. Empty ``object_kinds`` means the
    # caller built a ``Vocab`` by hand (a compile always fills it) — skip
    # rather than reject everything.
    if vocab.object_kinds:
        for i, e in enumerate(payload.entities):
            if e.kind not in vocab.object_kinds:
                add(f"entities[{i}].kind",
                    f"entity kind {e.kind!r} not in the compiled object-kind "
                    "vocabulary (declared spelling + this graph's installed "
                    "packs — refresh the value brief)")

    # Referential integrity.
    for i, pt in enumerate(payload.points):
        unknown = sorted({n for n in pt.about_entities if n not in entity_names})
        if unknown:
            add(f"points[{i}].about_entities",
                f"about_entities reference unknown entities: {unknown}")
        for role, ref in _slot_role_refs(pt.slots):
            if (_f(ref, "name"), _bare_kind(_f(ref, "kind"))) not in entity_keys:
                add(f"points[{i}].slots.{role}",
                    f"slot {role} {_f(ref, 'name')!r} (kind "
                    f"{_f(ref, 'kind')!r}) does not resolve to an emitted "
                    "(name, kind) entity")
        if pt.source_ref not in session_source_ids and \
                pt.source_ref not in source_urls:
            add(f"points[{i}].source_ref",
                f"source_ref {pt.source_ref!r} does not resolve to the "
                "session source or an emitted source[] entry")

    for i, op in enumerate(payload.operators):
        if op.src not in emitted_point_ids and op.src not in emitted_event_ids:
            add(f"operators[{i}].src",
                f"src {op.src!r} is not an emitted point or event id")
        if op.dst not in emitted_point_ids and op.dst not in emitted_event_ids:
            add(f"operators[{i}].dst",
                f"dst {op.dst!r} is not an emitted point or event id")
        if op.op_type == "NAND" and not op.direction:
            add(f"operators[{i}].direction",
                "direction is REQUIRED on NAND (extractor default "
                "unidirectional; mutual restatement explicit)")
        if op.op_type == "MITIGATES":
            if op.target is None:
                add(f"operators[{i}].target",
                    "target is REQUIRED on MITIGATES (the edge-identity "
                    "triple {src, dst, op_type: IMPL})")
            elif (op.target.src, op.target.dst, op.target.op_type) \
                    not in emitted_operator_keys:
                tkey = (op.target.src, op.target.dst, op.target.op_type)
                add(f"operators[{i}].target",
                    f"target {tkey} is not an emitted operator of this "
                    "commit (v1: MITIGATES targets must be same-commit)")
            if op.strength is None:
                add(f"operators[{i}].strength",
                    "strength is REQUIRED on MITIGATES ([0.10, 0.50] — "
                    "extractor bias)")

    for i, c in enumerate(payload.conflicts):
        if c.src not in emitted_point_ids:
            add(f"conflicts[{i}].src",
                f"src {c.src!r} is not an emitted point id")
        if c.dst == c.src:
            add(f"conflicts[{i}].dst",
                f"dst {c.dst!r} must not equal src")

    # client_commit_id recomputed and matched — the id is NOT opaque (§6.1).
    expected = compute_client_commit_id(
        payload.session_id, payload.points, payload.entities,
        payload.operators, payload.summary, payload.story_arc,
        payload.events,   # #1013: events are part of the canonical
        payload.supersessions,  # #1350: supersessions are too (replay-safe)
        payload.conflicts,  # #14198: conflicts included only when non-empty
    )
    if payload.client_commit_id != expected:
        add("client_commit_id",
            f"recomputed canonical hash {expected} does not match the "
            "submitted client_commit_id — recompute over the canonical "
            "payload (confidence/c_cal/status/reason/timestamps excluded)")

    if not errors:
        return Layer1Result(ok=True)
    # 422 code semantics (DE2E-7): a recompute mismatch is always
    # commit_id_mismatch; vocab violations are a stale-brief signature →
    # calibration_mismatch (client refreshes its value brief).
    code: str | None = None
    if "client_commit_id" in errors:
        code = "commit_id_mismatch"
    elif any(k.endswith(".pointKind") or k.endswith(".sourceKind")
             for k in errors):
        code = "calibration_mismatch"
    elif any(k.startswith("entities[") and k.endswith(".kind")
             for k in errors):
        # #5202: an entity kind outside the vocabulary is the same stale-brief
        # signature as an unknown pointKind/sourceKind.
        code = "calibration_mismatch"
    return Layer1Result(ok=False, errors=errors, code=code)


def validate_payload_dict(
    raw: dict, vocab: Vocab | None = None, *, domain: str | None = None
) -> tuple[Layer1Result, CommitPayload | None]:
    """Full Layer-1 gate over a raw JSON body.

    400 class → code ``missing_required_fields`` (endpoint maps to 400 —
    reserved for missing required payload fields). Every other violation is
    422 class with field reasons (the endpoint maps to 422).

    ``domain`` (optional, #405): the orchestrator-known domain for the
    payload-local integrity rules; when None the fail-safe kind inference
    runs (no-match/multi-match → rules skipped).
    """
    if not isinstance(raw, dict):
        return Layer1Result(
            ok=False,
            errors={"payload": ["request body must be a JSON object"]},
        ), None
    missing = missing_required_fields(raw)
    if missing:
        return Layer1Result(
            ok=False,
            errors={"required": [
                f"missing required field {f!r}" for f in missing
            ]},
            code="missing_required_fields",
        ), None
    try:
        payload = CommitPayload.model_validate(raw)
    except ValidationError as exc:
        return Layer1Result(ok=False, errors=shape_errors(exc)), None
    result = validate_layer1(payload, vocab=vocab)
    if result.ok:
        # #405: additive, warn-first domain rules (intra-payload only — no
        # graph I/O in the commit path by construction). A valid payload
        # carries warnings[] on the 200; violations never fail the write.
        result.warnings = validate_domain_rules(payload, domain=domain)
    return result, payload


def validate_domain_rules(
    payload: CommitPayload, domain: str | None = None
) -> list[dict]:
    """Run the domain's ``payload_local`` validators (issue #405, Phase A).

    Additive + warn-first: the commit STILL WRITES; results ride the 200
    response as ``warnings[]``. A validator exception is logged and skipped —
    a broken rule must never fail a write (guardrails).

    ``domain`` is passed by the orchestration layer when known; the
    fail-safe fallback infers it from the payload's pointKinds (pack overlap)
    and SKIPS (with a log) when no-match or multi-match — never a wrong
    attribution. Each warning is stamped with ``severity`` — the resolved
    chain enforcement for the rule's chain (warn/retry/block; ``block`` is
    Phase B, wired-but-inactive in prod).
    """
    if domain is None:
        domain = _infer_payload_domain(payload)
    if domain is None:
        return []
    from .domain_loader import SURFACE_PAYLOAD_LOCAL, domain_validators
    from .domain_validators import resolve_rule_severity

    warnings: list[dict] = []
    for spec in domain_validators(domain, surface=SURFACE_PAYLOAD_LOCAL):
        try:
            found = spec["fn"](payload)
        except Exception:
            _logger.exception(
                "payload-local domain validator failed (domain=%s chain=%s) "
                "— skipped", domain, spec.get("chain_id"))
            continue
        for w in found:
            w = dict(w)
            w["severity"] = resolve_rule_severity(
                domain, spec.get("chain_id"), w.get("rule"))
            warnings.append(w)
    return warnings


def domain_block_warnings(warnings: list[dict]) -> list[dict]:
    """Phase B selector — warnings whose resolved severity is 'block' reject
    the commit (4xx). Wired-but-inactive in production: no production chain
    is 'block' today; only synthetic/test rules exercise this path."""
    return [w for w in warnings if w.get("severity") == "block"]


def _infer_payload_domain(payload: CommitPayload) -> str | None:
    """Fail-safe kind-based domain inference for the commit path (#405).

    Scores each loaded pack by how many of the payload's pointKinds (bare
    names) appear in the pack's OWN point kinds. Exactly one unique top
    scorer with score ≥ 1 → that domain. No-match or multi-match (tie) →
    None (skip + log) — never a wrong attribution.
    """
    from .domain_loader import known_domains, pack_kind_overlap

    kinds = [p.pointKind for p in payload.points]
    if not kinds:
        return None
    scored = [(d, pack_kind_overlap(d, "pointKind", kinds))
              for d in known_domains()]
    scored.sort(key=lambda kv: -kv[1])
    if not scored or scored[0][1] == 0:
        return None
    if len(scored) > 1 and scored[1][1] == scored[0][1]:
        _logger.warning(
            "commit domain inference multi-match (kinds=%s) — skipping "
            "payload-local domain rules (#405)", kinds)
        return None
    return scored[0][0]


# ── Canonicalization (deterministic across clients) ───────────────────────

def _round3(value: Any) -> Any:
    """Floats rounded to 3 decimals, recursively (canonical determinism)."""
    if isinstance(value, float):
        return round(value, 3)
    if isinstance(value, dict):
        return {k: _round3(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_round3(v) for v in value]
    return value


def _op_canonical(o: Any) -> dict:
    """Operator canonical dict — target normalized to a plain dict."""
    target = _f(o, "target")
    if target is not None and not isinstance(target, dict):
        target = {
            "src": target.src,
            "dst": target.dst,
            "op_type": target.op_type,
        }
    out = {
        "src": _f(o, "src"),
        "dst": _f(o, "dst"),
        "op_type": _f(o, "op_type"),
    }
    direction = _f(o, "direction")
    if direction is not None:
        out["direction"] = direction
    if target is not None:
        out["target"] = target
    strength = _f(o, "strength")
    if strength is not None:
        out["strength"] = strength
    return out


def _slots_canonical(slots: Any) -> list[dict] | None:
    """Canonical slot form — sorted {role, name, kind} triples with per-slot
    confidence EXCLUDED (LLM artifact — same rule as confidence/c_cal).

    Returns None when the item carries no non-empty slots so the additive
    contract never changes a pre-#1418 payload's commit id (the
    supersessions pattern). Accepts ParticipantSlots models or plain dicts.
    """
    if not slots:
        return None
    if isinstance(slots, dict):
        get = lambda role: slots.get(role) or []  # noqa: E731
    else:
        get = lambda role: getattr(slots, role) or []  # noqa: E731
    out = [{"role": role, "name": _f(r, "name"), "kind": _f(r, "kind")}
           for role in ("subject", "object", "event") for r in get(role)
           if _f(r, "name", "")]
    return sorted(out, key=lambda x: (x["role"], x["name"], x["kind"])) or None


def _point_canonical(p: Any) -> dict:
    """Canonical point entry — slots + E3 fields folded in only when present
    (#1418 / #1350 additive pattern)."""
    out = {
        "id": _f(p, "id"),
        "content": _f(p, "content"),
        "pointKind": _f(p, "pointKind"),
        "about_entities": sorted(_f(p, "about_entities", []) or []),
        "source_ref": _f(p, "source_ref"),
        "quote": _f(p, "quote", "") or "",
    }
    slots = _slots_canonical(_f(p, "slots"))
    if slots:
        out["slots"] = slots
    # #1350 additive parity: E3 keys fold in ONLY when present — a pre-E3
    # payload's client_commit_id stays byte-identical (the additive contract
    # must not change the id of a payload that never had them).
    if _f(p, "search_keys", []) or []:
        out["search_keys"] = sorted(_f(p, "search_keys", []) or [])
    if _f(p, "source_turn_id", None) is not None:
        out["source_turn_id"] = _f(p, "source_turn_id")
    # E4 (#5007): the span link folds in ONLY when present — a payload with no
    # span keeps a byte-identical canonical entry (the #1350 additive contract).
    ss, se = _f(p, "span_start", None), _f(p, "span_end", None)
    if ss is not None and se is not None:
        out["span_start"] = ss
        out["span_end"] = se
    return out


def _event_canonical(e: Any) -> dict:
    """Canonical event entry — slots and typed reading value/unit folded in only when present (#1418, #16631)."""
    out = {
        "id": _f(e, "id"),
        "eventKind": _f(e, "eventKind"),
        "content": _f(e, "content"),
        "about_entities": sorted(_f(e, "about_entities") or []),
    }
    slots = _slots_canonical(_f(e, "slots"))
    if slots:
        out["slots"] = slots
    # #16631: mirror the `CommitEvent` validators on the plain-dict path so a
    # valid payload hashes identically whether hashed from a model or a raw
    # dict: `1` and `1.0` are the same value, and a padded/blank unit is the
    # trimmed/omitted unit. Without this a payload carrying `value=1` or
    # `unit=" ms "` got one client_commit_id from the client and another from
    # the server's validated model, and was refused 422 commit_id_mismatch.
    val = _f(e, "value", None)
    if val is not None:
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            val = float(val)
        out["value"] = val
    unit = _f(e, "unit", None)
    if unit is not None:
        if isinstance(unit, str):
            unit = unit.strip() or None
        if unit is not None:
            out["unit"] = unit
    return out


def canonical_payload(
    session_id: str,
    points: Iterable[Any],
    entities: Iterable[Any],
    operators: Iterable[Any],
    summary: str,
    story_arc: str,
    events: Iterable[Any] = (),
    supersessions: Iterable[Any] = (),
    conflicts: Iterable[Any] = (),
) -> str:
    """Deterministic canonical JSON over the §6.1 commitment fields.

    Rules (plan §6.1 canonicalization block): sorted keys at every level
    (json sort_keys), arrays sorted by point/entity/operator id, floats
    rounded to 3 decimals, and confidence/c_cal/status/reason/timestamps
    EXCLUDED (LLM artifacts). client_commit_id = content_hash of this string.
    Accepts CommitPayload models or plain dicts (the local extractor mirrors
    with dicts; the endpoint validates with models).
    """
    canonical = {
        "session_id": session_id,
        "summary": summary or "",
        "story_arc": story_arc or "",
        "points": [
            _point_canonical(p) for p in sorted(points, key=_point_key)
        ],
        "entities": [
            {
                "name": _f(e, "name"),
                "kind": _f(e, "kind"),
                "passes_frequency_gate": bool(
                    _f(e, "passes_frequency_gate", True)),
            }
            for e in sorted(entities, key=lambda e: _f(e, "name"))
        ],
        "operators": [
            _op_canonical(o)
            for o in sorted(
                operators,
                key=lambda o: (_f(o, "src"), _f(o, "dst"), _f(o, "op_type")),
            )
        ],
        "events": [
            _event_canonical(e)
            for e in sorted(events, key=lambda x: _f(x, "id"))
        ],
    }
    # #1350: supersessions are part of the canonical ONLY when present — a
    # pre-#1350 client computed its id over a canonical WITHOUT this key, so
    # emitting "supersessions":[] would 422 every old commit (the additive
    # contract must not change the id of a payload that never had them).
    if supersessions:
        canonical["supersessions"] = [
            {
                "superseded": _f(s, "superseded"),
                "supersedes_by": _f(s, "supersedes_by"),
                "evidence": _f(s, "evidence", "") or "",
            }
            for s in sorted(supersessions,
                            key=lambda x: (_f(x, "superseded"),
                                            _f(x, "supersedes_by")))
        ]
    if conflicts:
        canonical["conflicts"] = [
            {
                "src": _f(c, "src"),
                "dst": _f(c, "dst"),
                "direction": _f(c, "direction", "unidirectional") or "unidirectional",
                **({"label": _f(c, "label")} if _f(c, "label") else {}),
            }
            for c in sorted(
                conflicts,
                key=lambda x: (
                    _f(x, "src"),
                    _f(x, "dst"),
                    _f(x, "direction", "unidirectional") or "unidirectional",
                    _f(x, "label") or "",
                ),
            )
        ]
    return json.dumps(_round3(canonical), sort_keys=True, separators=(",", ":"))


def compute_client_commit_id(
    session_id: str,
    points: Iterable[Any],
    entities: Iterable[Any],
    operators: Iterable[Any],
    summary: str,
    story_arc: str,
    events: Iterable[Any] = (),
    supersessions: Iterable[Any] = (),
    conflicts: Iterable[Any] = (),
) -> str:
    """SHA-256 over the canonical payload (ids.content_hash — the existing
    idempotency-key primitive, plan §6.1). Events are part of the canonical
    (issue #1013): changing an event changes the commit id. Supersessions
    are part of the canonical too (#1350): a changed supersession changes
    the id — the Object status fold is replay-safe on the same id."""
    return content_hash(
        canonical_payload(session_id, points, entities, operators,
                          summary, story_arc, events, supersessions,
                          conflicts)
    )


def point_content_id(content: str) -> str:
    """Content-addressed point id — pt_<sha> (amendment §4.3 #10).

    Used for supersede candidates: a re-capture with changed content gets a
    NEW content-addressed id and supersedes the old point (CORRECTS +
    outdated — the write is #953's job; this slice only computes the
    candidate id, plan §3.3).
    """
    return f"pt_{content_hash(content)}"


# ── L2 reconciliation (IN MEMORY — no writes) ─────────────────────────────

@dataclass
class GraphState:
    """Same-session graph state the endpoint loads for L2 (the read surface
    the write path in #953 will use; pure dataclass here so reconciliation
    stays deterministic and unit-testable)."""

    points: dict[str, str] = field(default_factory=dict)  # pt id → content
    entities: set[tuple[str, str]] = field(default_factory=set)  # (name, kind)
    operators: set[tuple[str, str, str]] = field(default_factory=set)
    # (src, dst, op_type) — the operator MERGE key (PL1)
    is_episodic: bool = False  # quota discriminator (amendment §4.3 #13)
    value_nodes_created: int = 0  # prior cumulative budget numerator
    value_nodes_held: int = 0  # held count lives on the Session (telemetry)

    @classmethod
    def empty(cls) -> "GraphState":  # noqa: UP037
        return cls()


@dataclass
class PointReconcile:
    point: Point
    action: str  # "merge" | "supersede" | "new"
    existing_id: str | None = None
    supersede_id: str | None = None  # recomputed pt_<sha> for supersede


@dataclass
class EntityReconcile:
    entity: Entity
    action: str  # "merge" | "new"


@dataclass
class OperatorReconcile:
    operator: Operator
    action: str  # "merge" | "new"


@dataclass
class ReconcileResult:
    """L2 reconciliation — computed IN MEMORY, nothing written (W-3 [3])."""

    points: list[PointReconcile] = field(default_factory=list)
    entities: list[EntityReconcile] = field(default_factory=list)
    operators: list[OperatorReconcile] = field(default_factory=list)

    @property
    def net_new(self) -> int:
        """Net-new non-episodic delta = the budget numerator.

        MERGE/dedup burn zero; supersede-only deltas do NOT increment
        net-new (R-14 exemption, DE2E-7 bump-then-re-capture fixture).
        """
        return (
            sum(1 for p in self.points if p.action == "new")
            + sum(1 for e in self.entities if e.action == "new")
            + sum(1 for o in self.operators if o.action == "new")
        )


def reconcile_payload(
    payload: CommitPayload, state: GraphState
) -> ReconcileResult:
    """L2 MERGE reconciliation (W-3 [3]) — purely in memory.

    - points by pt_<sha>: same id + same content → MERGE bump (zero budget);
      same id + CHANGED content → supersede CANDIDATE (new content-addressed
      id + supersede_point later — the WRITE is #953's, PL2); unknown id →
      new.
    - entities by (name, kind); operators by (src, dst, op_type).
    """
    result = ReconcileResult()
    for pt in payload.points:
        existing = state.points.get(pt.id)
        if existing is None:
            result.points.append(PointReconcile(pt, "new"))
        elif existing == pt.content:
            result.points.append(
                PointReconcile(pt, "merge", existing_id=pt.id))
        else:
            result.points.append(PointReconcile(
                pt, "supersede", existing_id=pt.id,
                supersede_id=point_content_id(pt.content)))
    for e in payload.entities:
        key = (e.name, e.kind)
        result.entities.append(
            EntityReconcile(e, "merge" if key in state.entities else "new"))
    for op in payload.operators:
        key = (op.src, op.dst, op.op_type)
        result.operators.append(
            OperatorReconcile(op,
                              "merge" if key in state.operators else "new"))
    return result


# ── Budget accounting (THE AUTHORITATIVE §6.1 block) ──────────────────────

@dataclass
class BudgetDecision:
    """Budget adjudication for one commit attempt.

    outcome: "ok" (write; warn flag may be set) | "held" (PL3 — nothing
    written, held[] returned) | "fail" (402 — nothing written).
    """

    outcome: str
    cumulative_after: int
    warn: bool = False
    held_point_ids: list[str] = field(default_factory=list)
    reason: str | None = None


def adjudicate_budget(
    *,
    prior_created: int,
    delta: int,
    first_adjudication: bool,
    point_ids: Iterable[str] = (),
) -> BudgetDecision:
    """Per-session cumulative budget check on the RECONCILED net-new delta.

    Authoritative semantics (plan §6.1 BUDGET block + W-4 + PL3):
      - soft 15 → WARN (items still written);
      - >25 → held[] — the hard band applies at FIRST adjudication of a
        client_commit_id ONLY (a commit consuming zero budget — supersede-
        only / merge-only, R-14 — is never held); re-submissions of a
        seen-but-not-fully-written commit (status held|partial) are checked
        against the 50 CEILING only (PL3 promotion semantics — a hold is a
        deferral, not a re-adjudication);
      - >50 → 402 fail-closed, nothing written; a re-submission that would
        push cumulative past 50 ALSO 402s (DE2E-7 Session C — held items
        remain held client-side, never dropped);
      - episodic sessions are exempt (the quota discriminator).
    Order matters (W-3 [4]): the ceiling check runs post-reconciliation,
    pre-write — it counts net-new, which only the reconciliation knows.
    """
    cumulative = prior_created + delta
    if cumulative > BUDGET_CEILING:
        return BudgetDecision(
            "fail", cumulative,
            reason=f"budget ceiling exceeded: {prior_created} + {delta} = "
                   f"{cumulative} > {BUDGET_CEILING} — nothing written (402); "
                   "held items remain held client-side (PL3)",
        )
    # The hard band holds only commits that CONSUME budget (delta > 0): a
    # supersede-only or merge-only commit (net-new 0, R-14) is always
    # written — holding it would trap re-captures after a calibration bump
    # (DE2E-7 R-14 fixture asserts the superseded points are written).
    if delta > 0 and cumulative > BUDGET_HARD and first_adjudication:
        return BudgetDecision(
            "held", cumulative, warn=True,
            held_point_ids=list(point_ids),
            reason=f"hard band exceeded: cumulative {cumulative} > "
                   f"{BUDGET_HARD} — items held, NOT written (PL3); "
                   "re-submission checks the 50-ceiling only",
        )
    warn = delta > 0 and cumulative > BUDGET_SOFT
    return BudgetDecision(
        "ok", cumulative, warn=warn,
        reason=("soft band crossed — WARN telemetry" if warn else None),
    )


# ── :CommitRecord state + L1 replay semantics ─────────────────────────────

@dataclass(frozen=True)
class CommitRecordState:
    """In-memory mirror of the :CommitRecord graph node (§4.1).

    client_commit_id is the UNIQUE MERGE key — one node per commit attempt;
    the MERGE is also the atomic concurrency serialization point (W-3 [2],
    §5.4). status: fully_written | held | partial. Division of labor: the
    record carries per-commit adjudication state + billing; the Session
    counters carry the budget numerator (value_nodes_held lives on the
    Session, NOT here — §4.1).

    ``value_nodes_declared`` (#4704) is NOT a second numerator — it is THIS
    payload's OWN declaration: the net-new the write phase added to
    ``Session.value_nodes_created``, stamped in the SAME statement that
    added it. NULL ⇒ the payload has not declared yet (its write phase is
    still ahead of it, or it was held); an int ⇒ it has, and that int is
    what it declared. ``plan_commit`` reads it so a retry of a
    partially-written payload counts the payload ONCE instead of
    re-counting a remainder its own declaration already covers.
    """

    client_commit_id: str
    session_id: str
    status: str  # fully_written | held | partial (VALID_COMMIT_STATUSES)
    write_ops_billed: int = 0
    written_at: str | None = None
    value_nodes_declared: int | None = None


def is_l1_replay(record: CommitRecordState | None) -> bool:
    """L1 replay: record exists AND status == fully_written → duplicate
    (200 {duplicate: true}, zero writes, zero write-ops billed, PL4). A
    record with status held|partial is NOT a replay (PL3 — re-adjudicated
    against the 50-ceiling only)."""
    return record is not None and record.status == "fully_written"


def is_first_adjudication(record: CommitRecordState | None) -> bool:
    """First adjudication of a client_commit_id — the hard-25 band applies
    here only (PL3). A seen-but-not-fully-written record (held|partial) is
    a deferral, not a re-adjudication."""
    return record is None


@dataclass
class CommitPlan:
    """The full adjudication a commit attempt needs — L1 replay check, L2
    reconciliation and the budget decision, all computed before any write
    (the endpoint #953 executes the plan: writes + counters + metering)."""

    payload: CommitPayload
    duplicate: bool  # L1 replay → zero writes, zero write-ops (PL4)
    first_adjudication: bool
    reconcile: ReconcileResult | None
    budget: BudgetDecision


def plan_commit(
    payload: CommitPayload,
    state: GraphState,
    record: CommitRecordState | None,
) -> CommitPlan:
    """Adjudicate a commit attempt deterministically (W-3 [2]-[4] in memory).

    L1 replay (record fully_written) short-circuits: duplicate=True, no
    reconciliation, budget decision informational. Otherwise: L2 in-memory
    reconciliation → net-new delta → budget check (ceiling pre-write).
    """
    if is_l1_replay(record):
        return CommitPlan(
            payload=payload,
            duplicate=True,
            first_adjudication=False,
            reconcile=None,
            budget=BudgetDecision(
                "ok", state.value_nodes_created,
                reason="L1 replay — duplicate, zero writes, zero write-ops "
                       "billed (PL4)",
            ),
        )
    reconcile = reconcile_payload(payload, state)
    # The budget numerator is net-new NON-EPISODIC nodes (plan §6.1). The
    # Session's own is_episodic flag is the QUOTA discriminator, NOT a budget
    # exemption — value points from the commit endpoint are non-episodic and
    # always count (review fix, PR #953: the previous exemption let a held
    # re-submission bypass the ceiling — Session C).
    #
    # #4704 — a payload that has ALREADY DECLARED its counters
    # (`record.value_nodes_declared`) is already FULLY inside
    # `state.value_nodes_created`, while `reconcile.net_new` is only its
    # REMAINDER (what the failed write had not landed yet — the landed part
    # now reconciles to zero). Adding that remainder to a prior that already
    # contains the whole payload double-counts ONE payload inside the very
    # decision that adjudicates it: both the cumulative and the delta the
    # soft-band WARN is derived from. The declared TOTAL is used instead, so
    # `(prior - declared) + declared` IS `state.value_nodes_created` — the
    # same number the clean attempt computed as `prior + net_new`. That keeps
    # PL3's contract (a re-submission "checks the 50-ceiling only") reading
    # the SAME numbers the first attempt read, and makes the retry's `warn`
    # the clean attempt's warn instead of a fresh verdict off an inflated
    # total.
    #
    # The CEILING is not what this half protects: a first adjudication that is
    # WRITTEN always satisfied `prior + net_new <= 25` (the hard band holds
    # above that), so the double-count could never cross 50 on the retry. The
    # inflation the issue's impact section describes is the PERSISTED one —
    # every LATER commit reading an inflated `prior_created` — and that half
    # is the writer's own :CommitRecord-stamped guard.
    declared = record.value_nodes_declared if record is not None else None
    if declared is None:
        delta = reconcile.net_new
        prior_created = state.value_nodes_created
    else:
        delta = declared
        prior_created = state.value_nodes_created - declared
    budget = adjudicate_budget(
        prior_created=prior_created,
        delta=delta,
        first_adjudication=is_first_adjudication(record),
        point_ids=[
            pr.point.id for pr in reconcile.points
            if pr.action in ("new", "supersede")
        ],
    )
    return CommitPlan(
        payload=payload,
        duplicate=False,
        first_adjudication=record is None,
        reconcile=reconcile,
        budget=budget,
    )
