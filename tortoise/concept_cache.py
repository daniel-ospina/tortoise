"""SKOS ConceptScheme & Concept in-memory cache, DAG validator, and governance rules (#15781).

Parent epic: #15705 (Unified SKOS ConceptScheme & Concept taxonomy).
Phase 1 foundation — 100% additive alongside existing ``kind`` / ``:Tag`` code.

Key invariants enforced here:
- Deterministic IDs for ``core`` / ``pack`` concepts (``cpt_<sha256[:16]>``) and
  ULID IDs for ``runtime`` concepts (``cpt_<ulid>``).
- Acyclic ``BROADER`` hierarchy (DAG): self-loops and ancestor cycles are
  refused with :class:`BroaderCycleError`.
- Downward-only read expansion (:meth:`ConceptCache.read_filter_concepts`)
  over narrower concepts + ``EXACT_MATCH`` equivalence closure, never walking
  ``BROADER`` upward or ``RELATED``, and never returning ``draft`` concepts.
- Bounded membership expansion (:meth:`ConceptCache.expand_membership`): up +
  down + ``EXACT_MATCH`` without sibling-branch pollution.
- Inherited behavior resolution (:meth:`ConceptCache.effective_behavior`)
  walking upward along ``BROADER`` with multi-parent conflict detection
  (:class:`BehaviorConflictError`).
- Three per-scheme governance modes (``open``, ``governed``, ``locked``):
  brand-new ``behavior`` is pack/admin-only across all modes.
"""
from __future__ import annotations

import json
import logging
from collections import deque
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from tortoise.ids import (
    concept_id_for_origin,
    deterministic_concept_id,
    deterministic_scheme_id,
    mint_concept_id,
)

_logger = logging.getLogger(__name__)

VALID_SCHEME_ROLES = frozenset({"kind", "topic"})
VALID_GOVERNANCE_MODES = frozenset({"open", "governed", "locked"})
VALID_CONCEPT_STATUSES = frozenset({"live", "draft", "deprecated", "superseded"})
VALID_CONCEPT_ORIGINS = frozenset({"core", "pack", "runtime"})
VALID_ALTITUDES = frozenset({"spine", "execution", "ops"})
ALTITUDE_ORDER: tuple[str, ...] = ("spine", "execution", "ops")
SKOS_REL_TYPES = frozenset({"BROADER", "RELATED", "EXACT_MATCH"})
PACK_OR_ADMIN_ORIGINS = frozenset({"core", "pack"})
DEFAULT_TOPIC_SCHEME_SLUG = "core:topics"
DEFAULT_TOPIC_SCHEME_ID = deterministic_scheme_id(DEFAULT_TOPIC_SCHEME_SLUG)
TOPIC_ENTITY_LABELS = frozenset({"Point", "Object", "Subject", "Event", "Source"})


class SkosError(ValueError):
    """Base error for SKOS taxonomy invariants."""


class BroaderCycleError(SkosError):
    """Raised when a ``BROADER`` edge would introduce a cycle or self-loop."""


class GovernanceError(SkosError):
    """Raised when a write violates the scheme's governance mode or origin rules."""


class BehaviorConflictError(SkosError):
    """Raised when multiple ``BROADER`` parents declare conflicting behavior keys."""


def _normalize_label(text: str) -> str:
    return " ".join(str(text).strip().lower().split())


def _normalize_alt_labels(raw: Any) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, str):
        stripped = raw.strip()
        return (stripped,) if stripped else ()
    if isinstance(raw, Iterable):
        out: list[str] = []
        seen: set[str] = set()
        for item in raw:
            if isinstance(item, str):
                s = item.strip()
                if s and s not in seen:
                    seen.add(s)
                    out.append(s)
        return tuple(out)
    return ()


def _normalize_behavior(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {}
    if isinstance(raw, Mapping):
        out = {str(k): v for k, v in raw.items()}
        if "altitude" in out and out["altitude"] is not None:
            alt = out["altitude"]
            if not isinstance(alt, str) or alt not in VALID_ALTITUDES:
                raise SkosError(
                    f"invalid concept behavior altitude {alt!r}; "
                    f"expected one of {', '.join(ALTITUDE_ORDER)}"
                )
        return out
    raise GovernanceError(f"concept behavior must be a mapping, got {type(raw).__name__}")


@dataclass(frozen=True)
class ConceptSchemeRecord:
    """In-memory representation of a SKOS ``ConceptScheme``."""

    id: str
    slug: str
    role: str
    governance_mode: str = "open"
    title: str = ""
    description: str | None = None

    def __post_init__(self) -> None:
        if not self.id or not self.slug:
            raise SkosError("ConceptScheme requires non-empty id and slug")
        if self.role not in VALID_SCHEME_ROLES:
            raise SkosError(f"invalid ConceptScheme role {self.role!r}")
        if self.governance_mode not in VALID_GOVERNANCE_MODES:
            raise SkosError(f"invalid governance_mode {self.governance_mode!r}")


@dataclass(frozen=True)
class ConceptRecord:
    """In-memory representation of a SKOS ``Concept``."""

    id: str
    scheme_id: str
    scheme_role: str
    slug: str
    pref_label: str
    alt_labels: tuple[str, ...] = ()
    definition: str | None = None
    scope_note: str | None = None
    status: str = "live"
    origin: str = "runtime"
    pack_id: str | None = None
    behavior: dict[str, Any] = field(default_factory=dict)
    superseded_by: str | None = None
    scheme_slug: str = ""

    def __post_init__(self) -> None:
        if not self.id or not self.scheme_id or not self.slug or not self.pref_label:
            raise SkosError("Concept requires non-empty id, scheme_id, slug, pref_label")
        if self.scheme_role not in VALID_SCHEME_ROLES:
            raise SkosError(f"invalid scheme_role {self.scheme_role!r}")
        if self.status not in VALID_CONCEPT_STATUSES:
            raise SkosError(f"invalid Concept status {self.status!r}")
        if self.origin not in VALID_CONCEPT_ORIGINS:
            raise SkosError(f"invalid Concept origin {self.origin!r}")


def _ro_query(graph: Any):
    """Return ``graph.ro_query`` if present, else fall back to ``graph.query``."""
    ro = getattr(graph, "ro_query", None)
    return ro if ro is not None else graph.query


class ConceptCache:
    """In-memory SKOS ConceptScheme & Concept cache with DAG and governance checks."""

    def __init__(self) -> None:
        self._schemes: dict[str, ConceptSchemeRecord] = {}
        self._schemes_by_slug: dict[str, str] = {}
        self._concepts: dict[str, ConceptRecord] = {}
        self._concepts_by_scheme_slug: dict[tuple[str, str], str] = {}
        # Adjacency maps keyed by concept_id:
        # _broader[child] -> {parent, ...}; _narrower[parent] -> {child, ...}
        self._broader: dict[str, set[str]] = {}
        self._narrower: dict[str, set[str]] = {}
        self._related: dict[str, set[str]] = {}
        self._exact_match: dict[str, set[str]] = {}
        self._version: int = 0
        self._invalidation_hooks: list[Callable[[int], Any]] = []

    @classmethod
    def graph_revision(cls, graph: Any) -> Any:
        """Return the graph's current SKOS taxonomy revision token (``None`` if unset).

        Taxonomy writers bump ``Meta {key:'skos_revision'}.token`` in the same
        statement as the taxonomy change, so comparing this value detects
        writes made by other workers without relying on an in-memory bump.
        """
        rows = _ro_query(graph)(
            "MATCH (m:Meta {key:'skos_revision'}) RETURN m.token"
        ).result_set
        return rows[0][0] if rows else None

    @classmethod
    def snapshot_for_projection(cls, projection: Any) -> ConceptCache:
        """Read the projection's last committed taxonomy, including other writers' changes.

        The token lives in the graph and changes in the same statement as the
        taxonomy. A rebuild cannot accidentally reuse a previous generation.
        Compare again after loading so a racing write never poisons the cache.
        """
        graph = projection.g

        token = cls.graph_revision(graph)
        previous = getattr(projection, "_topic_snapshot", None)
        if previous is not None and previous[0] is graph and previous[1] == token:
            return previous[2]
        for _ in range(3):
            cache = cls.load_from_graph(graph)
            after = cls.graph_revision(graph)
            if token == after:
                projection._topic_snapshot = (graph, token, cache)
                return cache
            token = after
        raise SkosError("taxonomy changed repeatedly during load; retry the operation")

    def for_resolution(self) -> ConceptCache:
        """Stage creations, aliases and links privately until the journal accepts them."""
        staged = ConceptCache()
        staged._schemes = self._schemes.copy()
        staged._schemes_by_slug = self._schemes_by_slug.copy()
        staged._concepts = self._concepts.copy()
        staged._concepts_by_scheme_slug = self._concepts_by_scheme_slug.copy()
        staged._broader = {k: v.copy() for k, v in self._broader.items()}
        staged._narrower = {k: v.copy() for k, v in self._narrower.items()}
        staged._exact_match = {k: v.copy() for k, v in self._exact_match.items()}
        staged._related = {k: v.copy() for k, v in self._related.items()}
        return staged

    @property
    def version(self) -> int:
        return self._version

    def register_invalidation_hook(self, callback: Callable[[int], Any]) -> None:
        """Register a listener invoked whenever the cache mutates or invalidates."""
        self._invalidation_hooks.append(callback)

    def invalidate(self) -> int:
        """Bump in-memory generation and notify registered invalidation hooks.

        This covers standalone caches built from events or mutated in place.
        Projection-backed reads use :meth:`snapshot_for_projection`, whose cache
        is keyed on the graph's ``Meta {key:'skos_revision'}.token`` and refreshes
        automatically after another worker writes taxonomy state.
        """
        self._version += 1
        for cb in list(self._invalidation_hooks):
            cb(self._version)
        return self._version

    def clear(self) -> None:
        """Drop all cached schemes, concepts, and edges and invalidate."""
        self._schemes.clear()
        self._schemes_by_slug.clear()
        self._concepts.clear()
        self._concepts_by_scheme_slug.clear()
        self._broader.clear()
        self._narrower.clear()
        self._related.clear()
        self._exact_match.clear()
        self.invalidate()

    def get_scheme(self, scheme_id: str) -> ConceptSchemeRecord | None:
        return self._schemes.get(scheme_id)

    def get_scheme_by_slug(self, slug: str) -> ConceptSchemeRecord | None:
        sid = self._schemes_by_slug.get(slug)
        return self._schemes.get(sid) if sid else None

    def get_concept(self, concept_id: str) -> ConceptRecord | None:
        return self._concepts.get(concept_id)

    def broader_parents(self, concept_id: str) -> tuple[str, ...]:
        return tuple(sorted(self._broader.get(concept_id, ())))

    def narrower_children(self, concept_id: str) -> tuple[str, ...]:
        return tuple(sorted(self._narrower.get(concept_id, ())))

    # ── Mutations (cache state) ──────────────────────────────────────────────

    def ensure_default_topic_scheme(
        self,
        *,
        governance_mode: str = "open",
    ) -> ConceptSchemeRecord:
        """Ensure the default ``core:topics`` scheme exists in the cache."""
        existing = self._schemes.get(DEFAULT_TOPIC_SCHEME_ID) or self.get_scheme_by_slug(
            DEFAULT_TOPIC_SCHEME_SLUG
        )
        if existing is not None:
            return existing
        return self.upsert_scheme(
            scheme_id=DEFAULT_TOPIC_SCHEME_ID,
            slug=DEFAULT_TOPIC_SCHEME_SLUG,
            role="topic",
            governance_mode=governance_mode,
            title="Topics",
            description="Default workspace topic taxonomy",
        )

    def upsert_scheme(
        self,
        *,
        slug: str,
        role: str,
        governance_mode: str = "open",
        title: str = "",
        description: str | None = None,
        scheme_id: str | None = None,
    ) -> ConceptSchemeRecord:
        sid = scheme_id or deterministic_scheme_id(slug)
        scheme = ConceptSchemeRecord(
            id=sid,
            slug=slug,
            role=role,
            governance_mode=governance_mode,
            title=title or slug,
            description=description,
        )
        self._schemes[sid] = scheme
        self._schemes_by_slug[slug] = sid
        self.invalidate()
        return scheme

    def upsert_concept(
        self,
        *,
        scheme_id: str,
        slug: str,
        pref_label: str,
        concept_id: str | None = None,
        scheme_role: str | None = None,
        scheme_slug: str | None = None,
        alt_labels: Iterable[str] = (),
        definition: str | None = None,
        scope_note: str | None = None,
        status: str = "live",
        origin: str = "runtime",
        pack_id: str | None = None,
        behavior: Mapping[str, Any] | None = None,
        superseded_by: str | None = None,
    ) -> ConceptRecord:
        scheme = self._schemes.get(scheme_id)
        resolved_role = scheme_role or (scheme.role if scheme else None)
        if resolved_role is None:
            raise SkosError(f"cannot determine scheme_role for unknown scheme {scheme_id!r}")
        resolved_scheme_slug = scheme_slug or (scheme.slug if scheme else "")
        cid = concept_id
        if not cid:
            if not resolved_scheme_slug:
                raise SkosError("scheme_slug is required when minting deterministic concept id")
            cid = concept_id_for_origin(origin, resolved_scheme_slug, slug)
        rec = ConceptRecord(
            id=cid,
            scheme_id=scheme_id,
            scheme_role=resolved_role,
            slug=slug,
            pref_label=pref_label,
            alt_labels=_normalize_alt_labels(alt_labels),
            definition=definition,
            scope_note=scope_note,
            status=status,
            origin=origin,
            pack_id=pack_id,
            behavior=_normalize_behavior(behavior),
            superseded_by=superseded_by,
            scheme_slug=resolved_scheme_slug,
        )
        self._concepts[cid] = rec
        self._concepts_by_scheme_slug[(scheme_id, slug)] = cid
        self.invalidate()
        return rec

    def update_concept(
        self,
        concept_id: str,
        *,
        pref_label: str | None = None,
        alt_labels: Iterable[str] | None = None,
        definition: str | None = None,
        scope_note: str | None = None,
        status: str | None = None,
        behavior: Mapping[str, Any] | None = None,
    ) -> ConceptRecord:
        cur = self._concepts.get(concept_id)
        if cur is None:
            raise SkosError(f"unknown Concept {concept_id!r}")
        updated = ConceptRecord(
            id=cur.id,
            scheme_id=cur.scheme_id,
            scheme_role=cur.scheme_role,
            slug=cur.slug,
            pref_label=pref_label if pref_label is not None else cur.pref_label,
            alt_labels=_normalize_alt_labels(alt_labels) if alt_labels is not None else cur.alt_labels,
            definition=definition if definition is not None else cur.definition,
            scope_note=scope_note if scope_note is not None else cur.scope_note,
            status=status if status is not None else cur.status,
            origin=cur.origin,
            pack_id=cur.pack_id,
            behavior=_normalize_behavior(behavior) if behavior is not None else dict(cur.behavior),
            superseded_by=cur.superseded_by,
            scheme_slug=cur.scheme_slug,
        )
        self._concepts[concept_id] = updated
        self.invalidate()
        return updated

    def preview_merge_alt_labels(
        self,
        source_id: str,
        target_id: str,
        *,
        allow_core_pack: bool = False,
        extra_alt_labels: Iterable[str] = (),
        absorb_source_labels: bool = True,
    ) -> tuple[str, ...]:
        """Validate merge preconditions and return normalized merged ``alt_labels`` without mutating cache."""
        if not source_id or not target_id or source_id == target_id:
            raise SkosError(f"merge_concept requires two distinct concept ids, got {source_id!r}, {target_id!r}")
        src = self._concepts.get(source_id)
        tgt = self._concepts.get(target_id)
        if src is None or tgt is None:
            raise SkosError(f"merge_concept requires existing concepts ({source_id!r}, {target_id!r})")
        if not allow_core_pack and src.origin in PACK_OR_ADMIN_ORIGINS:
            raise GovernanceError(
                f"core/pack Concept {source_id!r} cannot be auto-merged into {target_id!r}"
            )

        tgt_norm = _normalize_label(tgt.pref_label)
        merged_alts: list[str] = []
        seen_norms: set[str] = set()
        source_labels = (src.pref_label, *src.alt_labels) if absorb_source_labels else ()
        for candidate in (*tgt.alt_labels, *source_labels, *_normalize_alt_labels(extra_alt_labels)):
            if not isinstance(candidate, str):
                continue
            s = candidate.strip()
            norm = _normalize_label(s)
            if not s or norm == tgt_norm or norm in seen_norms:
                continue
            seen_norms.add(norm)
            merged_alts.append(s)
        return tuple(merged_alts)

    def merge_concept(
        self,
        source_id: str,
        target_id: str,
        *,
        allow_core_pack: bool = False,
        extra_alt_labels: Iterable[str] = (),
        absorb_source_labels: bool = True,
    ) -> ConceptRecord:
        """Merge *source_id* into *target_id*, absorbing aliases & moving SKOS links."""
        merged_alts = self.preview_merge_alt_labels(
            source_id,
            target_id,
            allow_core_pack=allow_core_pack,
            extra_alt_labels=extra_alt_labels,
            absorb_source_labels=absorb_source_labels,
        )
        src = self._concepts[source_id]
        tgt = self._concepts[target_id]

        # Re-point SKOS edges without creating self-loops or BROADER cycles.
        for parent in list(self._broader.get(source_id, ())):
            self._broader.get(source_id, set()).discard(parent)
            self._narrower.get(parent, set()).discard(source_id)
            if parent != target_id and not self.would_create_broader_cycle(target_id, parent):
                self._broader.setdefault(target_id, set()).add(parent)
                self._narrower.setdefault(parent, set()).add(target_id)
        for child in list(self._narrower.get(source_id, ())):
            self._narrower.get(source_id, set()).discard(child)
            self._broader.get(child, set()).discard(source_id)
            if child != target_id and not self.would_create_broader_cycle(child, target_id):
                self._broader.setdefault(child, set()).add(target_id)
                self._narrower.setdefault(target_id, set()).add(child)
        for peer in list(self._related.get(source_id, ())):
            self._related.get(source_id, set()).discard(peer)
            self._related.get(peer, set()).discard(source_id)
            if peer != target_id:
                self._related.setdefault(target_id, set()).add(peer)
                self._related.setdefault(peer, set()).add(target_id)
        for peer in list(self._exact_match.get(source_id, ())):
            self._exact_match.get(source_id, set()).discard(peer)
            self._exact_match.get(peer, set()).discard(source_id)
            if peer != target_id:
                self._exact_match.setdefault(target_id, set()).add(peer)
                self._exact_match.setdefault(peer, set()).add(target_id)

        updated_tgt = ConceptRecord(
            id=tgt.id,
            scheme_id=tgt.scheme_id,
            scheme_role=tgt.scheme_role,
            slug=tgt.slug,
            pref_label=tgt.pref_label,
            alt_labels=tuple(merged_alts),
            definition=tgt.definition,
            scope_note=tgt.scope_note,
            status=tgt.status,
            origin=tgt.origin,
            pack_id=tgt.pack_id,
            behavior=dict(tgt.behavior),
            superseded_by=tgt.superseded_by,
            scheme_slug=tgt.scheme_slug,
        )
        self._concepts[target_id] = updated_tgt
        self._concepts[source_id] = ConceptRecord(
            id=src.id,
            scheme_id=src.scheme_id,
            scheme_role=src.scheme_role,
            slug=src.slug,
            pref_label=src.pref_label,
            alt_labels=src.alt_labels,
            definition=src.definition,
            scope_note=src.scope_note,
            status="superseded",
            origin=src.origin,
            pack_id=src.pack_id,
            behavior=dict(src.behavior),
            superseded_by=target_id,
            scheme_slug=src.scheme_slug,
        )
        if self._concepts_by_scheme_slug.get((src.scheme_id, src.slug)) == source_id:
            self._concepts_by_scheme_slug.pop((src.scheme_id, src.slug), None)
        self.invalidate()
        return updated_tgt

    def supersede_concept(
        self,
        concept_id: str,
        *,
        superseded_by: str | None = None,
    ) -> ConceptRecord | None:
        cur = self._concepts.get(concept_id)
        if cur is None:
            return None
        updated = ConceptRecord(
            id=cur.id,
            scheme_id=cur.scheme_id,
            scheme_role=cur.scheme_role,
            slug=cur.slug,
            pref_label=cur.pref_label,
            alt_labels=cur.alt_labels,
            definition=cur.definition,
            scope_note=cur.scope_note,
            status="superseded",
            origin=cur.origin,
            pack_id=cur.pack_id,
            behavior=dict(cur.behavior),
            superseded_by=superseded_by if superseded_by is not None else cur.superseded_by,
            scheme_slug=cur.scheme_slug,
        )
        self._concepts[concept_id] = updated
        self.invalidate()
        return updated

    # ── DAG Cycle Detection & Edges ──────────────────────────────────────────

    def would_create_broader_cycle(self, child_id: str, parent_id: str) -> bool:
        """Return True iff adding ``(child_id)-[:BROADER]->(parent_id)`` creates a cycle."""
        if not child_id or not parent_id:
            return False
        if child_id == parent_id:
            return True
        # Walk upward from parent_id along existing BROADER links; if we can
        # reach child_id, adding child_id -> parent_id closes a cycle.
        visited: set[str] = {parent_id}
        queue: deque[str] = deque([parent_id])
        while queue:
            cur = queue.popleft()
            for anc in self._broader.get(cur, ()):
                if anc == child_id:
                    return True
                if anc not in visited:
                    visited.add(anc)
                    queue.append(anc)
        return False

    def link_concepts(
        self,
        src_id: str,
        rel_type: str,
        tgt_id: str,
        *,
        strict_endpoints: bool = True,
    ) -> None:
        """Record a SKOS edge ``(src_id)-[rel_type]->(tgt_id)`` after cycle checks."""
        if rel_type not in SKOS_REL_TYPES:
            raise SkosError(f"unsupported SKOS relation type {rel_type!r}")
        if not src_id or not tgt_id:
            raise SkosError("SKOS link endpoints must be non-empty ids")
        if strict_endpoints and (src_id not in self._concepts or tgt_id not in self._concepts):
            raise SkosError(f"SKOS link requires existing endpoints ({src_id!r}, {tgt_id!r})")

        if rel_type == "BROADER":
            if self.would_create_broader_cycle(src_id, tgt_id):
                raise BroaderCycleError(
                    f"SKOS BROADER cycle refused: adding {src_id!r} -> {tgt_id!r} creates a cycle"
                )
            self._broader.setdefault(src_id, set()).add(tgt_id)
            self._narrower.setdefault(tgt_id, set()).add(src_id)
        elif rel_type == "RELATED":
            self._related.setdefault(src_id, set()).add(tgt_id)
            self._related.setdefault(tgt_id, set()).add(src_id)
        elif rel_type == "EXACT_MATCH":
            self._exact_match.setdefault(src_id, set()).add(tgt_id)
            self._exact_match.setdefault(tgt_id, set()).add(src_id)
        self.invalidate()

    # ── 3-Mode Per-Scheme Governance ─────────────────────────────────────────

    def create_governed_concept(
        self,
        *,
        scheme_id: str,
        slug: str,
        pref_label: str,
        alt_labels: Iterable[str] = (),
        definition: str | None = None,
        scope_note: str | None = None,
        origin: str = "runtime",
        pack_id: str | None = None,
        behavior: Mapping[str, Any] | None = None,
        broader_ids: Iterable[str] = (),
        requested_status: str | None = None,
        concept_id: str | None = None,
    ) -> ConceptRecord:
        """Create and link a Concept while enforcing per-scheme governance rules.

        Governance matrix:
        - Brand-new ``behavior`` on ``origin='runtime'`` is **refused in all
          modes** (``behavior`` is pack/admin-only).
        - ``origin in ('core', 'pack')`` (pack/admin authored): allowed in every
          mode, assigned deterministic ID ``cpt_<sha256[:16]>`` (unless overridden),
          defaults to ``status='live'``, allows explicit ``behavior``.
        - ``origin == 'runtime'``:
          * ``locked``: refused (:class:`GovernanceError`).
          * ``governed``: creates proposal with ``status='draft'`` (refuses
            explicit ``requested_status='live'``).
          * ``open``: creates ``status='live'``. For ``role='kind'``, requires at
            least one existing ``BROADER`` parent in the same scheme, verifies no
            parent-behavior conflict, and inherits parent ``behavior``.
        """
        if origin not in VALID_CONCEPT_ORIGINS:
            raise SkosError(f"invalid Concept origin {origin!r}")
        scheme = self._schemes.get(scheme_id)
        if scheme is None:
            raise GovernanceError(f"unknown ConceptScheme {scheme_id!r}")

        parsed_behavior = _normalize_behavior(behavior)
        parents = tuple(dict.fromkeys(p for p in broader_ids if p))

        if origin == "runtime":
            if parsed_behavior:
                raise GovernanceError(
                    "brand-new behavior is pack/admin-only and refused for runtime concepts"
                )
            if scheme.governance_mode == "locked":
                raise GovernanceError(
                    f"scheme {scheme.slug!r} is locked; runtime writes are read-only"
                )
            if scheme.governance_mode == "governed":
                if requested_status == "live":
                    raise GovernanceError(
                        f"scheme {scheme.slug!r} is governed; runtime concepts must start as draft"
                    )
                resolved_status = "draft"
            else:
                # open mode
                resolved_status = requested_status or "live"
                if scheme.role == "kind" and not parents:
                    raise GovernanceError(
                        f"open kind scheme {scheme.slug!r} requires an existing BROADER "
                        f"parent for runtime sub-kind {slug!r}"
                    )
            # Validate parents exist and sit in the same scheme for runtime sub-kinds
            for pid in parents:
                parent = self._concepts.get(pid)
                if parent is None:
                    raise GovernanceError(f"BROADER parent {pid!r} does not exist")
                if scheme.role == "kind" and parent.scheme_id != scheme.id:
                    raise GovernanceError(
                        f"narrower sub-kind parent {pid!r} belongs to a different scheme"
                    )
        else:
            # core / pack
            for pid in parents:
                if pid not in self._concepts:
                    raise GovernanceError(f"BROADER parent {pid!r} does not exist")
            resolved_status = requested_status or "live"

        # Compute/verify inherited behavior before mutating state so conflicts abort cleanly.
        if origin == "runtime" and parents:
            parent_behaviors = [self.effective_behavior(pid) for pid in parents]
            _check_parent_behavior_conflicts(slug, parents, parent_behaviors, {})
            resolved_behavior = {}
        else:
            resolved_behavior = parsed_behavior

        cid = concept_id or (
            deterministic_concept_id(scheme.slug, slug)
            if origin in PACK_OR_ADMIN_ORIGINS
            else mint_concept_id()
        )
        for pid in parents:
            if self.would_create_broader_cycle(cid, pid):
                raise BroaderCycleError(
                    f"SKOS BROADER cycle refused for {cid!r} -> {pid!r}"
                )

        rec = self.upsert_concept(
            concept_id=cid,
            scheme_id=scheme.id,
            scheme_role=scheme.role,
            scheme_slug=scheme.slug,
            slug=slug,
            pref_label=pref_label,
            alt_labels=alt_labels,
            definition=definition,
            scope_note=scope_note,
            status=resolved_status,
            origin=origin,
            pack_id=pack_id,
            behavior=resolved_behavior,
        )
        for pid in parents:
            self.link_concepts(cid, "BROADER", pid)
        return rec

    def validate_runtime_update(
        self,
        concept_id: str,
        *,
        origin: str = "runtime",
        behavior: Mapping[str, Any] | None = None,
    ) -> None:
        """Enforce governance mode and pack/admin-only behavior on concept mutations."""
        cur = self._concepts.get(concept_id)
        if cur is None:
            raise SkosError(f"unknown Concept {concept_id!r}")
        scheme = self._schemes.get(cur.scheme_id)
        if scheme is None:
            raise GovernanceError(f"unknown ConceptScheme {cur.scheme_id!r}")
        if origin == "runtime":
            if scheme.governance_mode == "locked":
                raise GovernanceError(
                    f"scheme {scheme.slug!r} is locked; runtime mutations are refused"
                )
            if behavior is not None and _normalize_behavior(behavior) != cur.behavior:
                raise GovernanceError(
                    "modifying or setting behavior is pack/admin-only and refused at runtime"
                )

    # ── Traversals & Behavior Resolution ─────────────────────────────────────

    def _exact_match_closure(self, seeds: Iterable[str]) -> set[str]:
        visited: set[str] = set(seeds)
        queue: deque[str] = deque(visited)
        while queue:
            cur = queue.popleft()
            for peer in self._exact_match.get(cur, ()):
                if peer not in visited:
                    visited.add(peer)
                    queue.append(peer)
        return visited

    def _is_readable(
        self,
        cid: str,
        *,
        include_superseded: bool,
        include_deprecated: bool = False,
    ) -> bool:
        rec = self._concepts.get(cid)
        if rec is None:
            return False
        if rec.status == "draft":
            return False
        if not include_superseded and rec.status == "superseded":
            return False
        return not (not include_deprecated and rec.status == "deprecated")

    def read_filter_concepts(
        self,
        concept_id: str,
        *,
        include_superseded: bool = True,
        include_deprecated: bool = False,
    ) -> frozenset[str]:
        """Return concept IDs for downward read filtering + ``EXACT_MATCH`` closure.

        - Walks downward only (``narrower`` = reverse of ``BROADER``) plus
          symmetric ``EXACT_MATCH`` equivalence edges.
        - Never traverses ``BROADER`` upward and never traverses ``RELATED``.
        - Excludes ``draft`` concepts (and ``superseded`` / ``deprecated`` unless
          the corresponding include flag is True).
        """
        if not self._is_readable(
            concept_id,
            include_superseded=include_superseded,
            include_deprecated=include_deprecated,
        ):
            return frozenset()
        visited: set[str] = {concept_id}
        queue: deque[str] = deque([concept_id])
        while queue:
            cur = queue.popleft()
            neighbors = set(self._narrower.get(cur, ())) | set(self._exact_match.get(cur, ()))
            for nxt in neighbors:
                if nxt not in visited and self._is_readable(
                    nxt,
                    include_superseded=include_superseded,
                    include_deprecated=include_deprecated,
                ):
                    visited.add(nxt)
                    queue.append(nxt)
        return frozenset(visited)

    def follow_superseded(self, concept_id: str) -> ConceptRecord | None:
        """Follow ``superseded_by`` links from *concept_id* to its live survivor."""
        cur = self._concepts.get(concept_id)
        seen: set[str] = {concept_id}
        while cur is not None and cur.status == "superseded" and cur.superseded_by:
            if cur.superseded_by in seen:
                return None
            seen.add(cur.superseded_by)
            cur = self._concepts.get(cur.superseded_by)
        if cur is None or cur.status != "live":
            return None
        return cur

    def resolve_filter_concepts_for_label(self, tag: str) -> frozenset[str]:
        """Resolve *tag* (ID or label) to downward ``BROADER*`` + ``EXACT_MATCH`` live Concept IDs."""
        tag_str = str(tag).strip()
        if not tag_str:
            return frozenset()
        roots: list[ConceptRecord] = []
        if tag_str.startswith("cpt_"):
            rec = self.get_concept(tag_str)
            if rec is not None:
                roots.append(rec)
        if not roots:
            roots = list(
                self.resolve_by_label(tag_str, include_draft=False, include_superseded=True)
            )
        expanded: set[str] = set()
        for root in roots:
            cur = self.follow_superseded(root.id)
            if cur is None:
                continue
            expanded |= set(self.read_filter_concepts(cur.id, include_superseded=False))
        return frozenset(expanded)

    def expand_membership(
        self,
        concept_id: str,
        *,
        include_superseded: bool = False,
        include_deprecated: bool = False,
    ) -> frozenset[str]:
        """Expand *concept_id* upward (``BROADER``), downward (narrower), and via ``EXACT_MATCH``.

        Does not bounce from an ancestor down into unrelated sibling subtrees.
        Excludes ``draft`` concepts (and ``superseded`` / ``deprecated`` unless
        requested).
        """
        if not self._is_readable(
            concept_id,
            include_superseded=include_superseded,
            include_deprecated=include_deprecated,
        ):
            return frozenset()

        eq_seed = {
            c for c in self._exact_match_closure([concept_id])
            if self._is_readable(
                c,
                include_superseded=include_superseded,
                include_deprecated=include_deprecated,
            )
        }

        upward: set[str] = set(eq_seed)
        q_up: deque[str] = deque(eq_seed)
        while q_up:
            cur = q_up.popleft()
            for parent in self._broader.get(cur, ()):
                if parent not in upward and self._is_readable(
                    parent,
                    include_superseded=include_superseded,
                    include_deprecated=include_deprecated,
                ):
                    upward.add(parent)
                    q_up.append(parent)

        downward: set[str] = set(eq_seed)
        q_down: deque[str] = deque(eq_seed)
        while q_down:
            cur = q_down.popleft()
            for child in self._narrower.get(cur, ()):
                if child not in downward and self._is_readable(
                    child,
                    include_superseded=include_superseded,
                    include_deprecated=include_deprecated,
                ):
                    downward.add(child)
                    q_down.append(child)

        combined = {
            c for c in self._exact_match_closure(upward | downward)
            if self._is_readable(
                c,
                include_superseded=include_superseded,
                include_deprecated=include_deprecated,
            )
        }
        return frozenset(combined)

    def _effective_behavior_entries(self, concept_id: str) -> dict[str, tuple[Any, str]]:
        """Resolve effective ``behavior`` items paired with the defining Concept ID."""
        memo: dict[str, dict[str, tuple[Any, str]]] = {}
        visiting: set[str] = set()

        def _resolve(cid: str) -> dict[str, tuple[Any, str]]:
            if cid in memo:
                return dict(memo[cid])
            if cid in visiting:
                raise BroaderCycleError(f"cycle encountered resolving behavior at {cid!r}")
            rec = self._concepts.get(cid)
            if rec is None:
                raise SkosError(f"unknown Concept {cid!r}")
            visiting.add(cid)
            try:
                parents = sorted(self._broader.get(cid, ()))
                parent_entries = [_resolve(pid) for pid in parents]
                parent_maps = [{k: v for k, (v, _) in pm.items()} for pm in parent_entries]
                own = dict(rec.behavior)
                _check_parent_behavior_conflicts(cid, parents, parent_maps, own)
                merged: dict[str, tuple[Any, str]] = {}
                for pe in parent_entries:
                    for pk, pv in pe.items():
                        merged[pk] = pv
                for k, v in own.items():
                    merged[k] = (v, cid)
                memo[cid] = merged
                return dict(merged)
            finally:
                visiting.remove(cid)

        return _resolve(concept_id)

    def effective_behavior(self, concept_id: str) -> dict[str, Any]:
        """Resolve effective ``behavior`` by walking upward along ``BROADER``.

        - Child properties override/extend parent properties.
        - If multiple ``BROADER`` parents specify conflicting values for a key not
          explicitly overridden on the child, raises :class:`BehaviorConflictError`.
        """
        return {k: v for k, (v, _) in self._effective_behavior_entries(concept_id).items()}

    def effective_behavior_sources(self, concept_id: str) -> dict[str, str]:
        """Return ``{behavior_key: defining_concept_id}`` along ``BROADER``."""
        return {k: src for k, (_, src) in self._effective_behavior_entries(concept_id).items()}

    def effective_altitude(self, concept_id: str) -> str | None:
        """Resolve inherited ``behavior.altitude`` along ``BROADER`` (#10061 / #16667).

        Fail-closed: raises :class:`BehaviorConflictError` when multiple ``BROADER``
        parents specify conflicting altitudes and the child does not override.
        """
        alt = self.effective_behavior(concept_id).get("altitude")
        return str(alt) if isinstance(alt, str) and alt in VALID_ALTITUDES else None

    def resolve_altitude(
        self,
        kind: str | None,
        *,
        scheme_id: str | None = None,
    ) -> str | None:
        """Resolve effective ``altitude`` for a concept ID, slug, or label."""
        if not isinstance(kind, str) or not kind.strip():
            return None
        cleaned = kind.strip()
        if cleaned.startswith("cpt_") and cleaned in self._concepts:
            return self.effective_altitude(cleaned)
        rec = self.resolve_kind_or_other(cleaned, scheme_id=scheme_id)
        if rec is None:
            return None
        if rec.slug == "core:other" and cleaned.lower() not in ("other", "core:other"):
            return None
        return self.effective_altitude(rec.id)

    def concepts_in_scheme(
        self,
        scheme_id: str,
        *,
        include_draft: bool = False,
        include_deprecated: bool = False,
        include_superseded: bool = False,
    ) -> tuple[ConceptRecord, ...]:
        """Return all Concepts in *scheme_id* matching the status filters."""
        out: list[ConceptRecord] = []
        for rec in self._concepts.values():
            if rec.scheme_id != scheme_id:
                continue
            if rec.status == "draft" and not include_draft:
                continue
            if rec.status == "deprecated" and not include_deprecated:
                continue
            if rec.status == "superseded" and not include_superseded:
                continue
            out.append(rec)
        out.sort(key=lambda r: (r.slug, r.id))
        return tuple(out)

    def resolve_by_label(
        self,
        text: str,
        *,
        scheme_id: str | None = None,
        include_draft: bool = False,
        include_deprecated: bool = False,
        include_superseded: bool = False,
    ) -> tuple[ConceptRecord, ...]:
        """Resolve concepts matching *text* on ``slug``, ``pref_label``, or ``alt_labels``."""
        needle = _normalize_label(text)
        if not needle:
            return ()
        scored: list[tuple[int, str, ConceptRecord]] = []
        for rec in self._concepts.values():
            if scheme_id is not None and rec.scheme_id != scheme_id:
                continue
            if rec.status == "draft" and not include_draft:
                continue
            if rec.status == "deprecated" and not include_deprecated:
                continue
            if rec.status == "superseded" and not include_superseded:
                continue
            tier: int | None = None
            if _normalize_label(rec.slug) == needle:
                tier = 0
            elif _normalize_label(rec.pref_label) == needle:
                tier = 1
            elif any(_normalize_label(a) == needle for a in rec.alt_labels):
                tier = 2
            if tier is not None:
                scored.append((tier, rec.id, rec))
        scored.sort(key=lambda item: (item[0], item[1]))
        return tuple(item[2] for item in scored)

    def resolve_kind_or_other(
        self,
        text: str | None,
        *,
        scheme_id: str | None = None,
        include_deprecated: bool = False,
    ) -> ConceptRecord | None:
        """Resolve *text* to a Concept in this cache, falling back to ``core:other``.

        Returns ``None`` if *text* is empty or blank. When *text* matches no
        concept in the cache (and fallback ``core:other`` exists in cache),
        returns the ``core:other`` ConceptRecord; otherwise checks the static
        resolver for deterministic Concept ID lookup inside this cache.
        """
        if not isinstance(text, str) or not text.strip():
            return None
        matches = self.resolve_by_label(
            text,
            scheme_id=scheme_id,
            include_deprecated=include_deprecated,
        )
        if matches:
            return matches[0]
        if ":" not in text.strip():
            prefixed = self.resolve_by_label(
                f"core:{text.strip()}",
                scheme_id=scheme_id,
                include_deprecated=include_deprecated,
            )
            if prefixed:
                return prefixed[0]
        from tortoise.skos_kind_resolver import (
            CORE_OTHER_CONCEPT_ID,
            resolve_kind_concept_id,
        )

        det_id = resolve_kind_concept_id(text)
        if det_id and det_id != CORE_OTHER_CONCEPT_ID:
            rec = self._concepts.get(det_id)
            if (
                rec is not None
                and (include_deprecated or rec.status != "deprecated")
                and rec.status != "draft"
            ):
                return rec
        return self._concepts.get(CORE_OTHER_CONCEPT_ID)

    # ── Event Folding & Store Hydration ──────────────────────────────────────

    def apply_event(self, event: Mapping[str, Any]) -> None:
        """Apply one SKOS journal record to this in-memory cache."""
        t = event.get("type")
        if t == "ConceptSchemeUpserted":
            slug = str(event.get("slug") or "")
            sid = str(event.get("id") or deterministic_scheme_id(slug))
            self.upsert_scheme(
                scheme_id=sid,
                slug=slug,
                role=str(event.get("role") or "topic"),
                governance_mode=str(event.get("governance_mode") or "open"),
                title=str(event.get("title") or slug),
                description=event.get("description"),
            )
        elif t == "ConceptCreated":
            scheme_id = str(event.get("scheme_id") or event.get("schemeId") or "")
            scheme = self._schemes.get(scheme_id)
            origin = str(event.get("origin") or "runtime")
            slug = str(event.get("slug") or "")
            scheme_slug = str(
                event.get("scheme_slug") or (scheme.slug if scheme else "")
            )
            cid = str(
                event.get("id")
                or concept_id_for_origin(origin, scheme_slug, slug)
            )
            self.upsert_concept(
                concept_id=cid,
                scheme_id=scheme_id,
                scheme_role=str(
                    event.get("scheme_role")
                    or event.get("schemeRole")
                    or (scheme.role if scheme else "topic")
                ),
                scheme_slug=scheme_slug,
                slug=slug,
                pref_label=str(event.get("pref_label") or event.get("prefLabel") or slug),
                alt_labels=event.get("alt_labels", event.get("altLabels", ())),
                definition=event.get("definition"),
                scope_note=event.get("scope_note", event.get("scopeNote")),
                status=str(event.get("status") or "live"),
                origin=origin,
                pack_id=event.get("pack_id") or event.get("packId"),
                behavior=event.get("behavior"),
            )
        elif t == "ConceptUpdated":
            cid = str(event.get("id") or "")
            self.update_concept(
                cid,
                pref_label=event.get("pref_label", event.get("prefLabel")),
                alt_labels=event.get("alt_labels", event.get("altLabels")),
                definition=event.get("definition"),
                scope_note=event.get("scope_note", event.get("scopeNote")),
                status=event.get("status"),
                behavior=event.get("behavior"),
            )
        elif t == "ConceptSuperseded":
            cid = str(event.get("id") or "")
            sup_by = (
                event.get("superseded_by", event.get("supersededBy"))
                or event.get("merged_into", event.get("mergedInto"))
            )
            absorbed = event.get("absorbed_alt_labels", event.get("absorbedAltLabels")) or ()
            if (
                sup_by
                and cid in self._concepts
                and sup_by in self._concepts
                and cid != sup_by
                and (
                    "merged_into" in event
                    or "mergedInto" in event
                    or "absorbed_alt_labels" in event
                    or "absorbedAltLabels" in event
                )
            ):
                self.merge_concept(
                    cid,
                    str(sup_by),
                    allow_core_pack=True,
                    # The journal carries the accepted aliases. Like the graph and
                    # record folds, never infer additional ones during replay.
                    extra_alt_labels=absorbed,
                    absorb_source_labels=False,
                )
            else:
                self.supersede_concept(
                    cid,
                    superseded_by=sup_by,
                )
        elif t == "ConceptLinked":
            src_id = str(event.get("src_id") or event.get("srcId") or event.get("src") or "")
            tgt_id = str(event.get("tgt_id") or event.get("tgtId") or event.get("tgt") or "")
            rel_type = str(
                event.get("rel_type") or event.get("edge_type") or event.get("relType") or ""
            )
            self.link_concepts(src_id, rel_type, tgt_id, strict_endpoints=False)

    @classmethod
    def from_events(cls, events: Iterable[Mapping[str, Any]]) -> ConceptCache:
        """Build a :class:`ConceptCache` from a sequence of journal events."""
        cache = cls()
        for ev in events:
            cache.apply_event(ev)
        return cache

    @classmethod
    def load_from_graph(cls, graph: Any) -> ConceptCache:
        """Hydrate a :class:`ConceptCache` from FalkorDB ``:ConceptScheme`` and ``:Concept`` nodes."""
        cache = cls()
        ro_query = _ro_query(graph)
        schemes = ro_query(
            "MATCH (s:ConceptScheme) "
            "RETURN s.id, s.slug, s.role, s.governanceMode, s.title, s.description"
        ).result_set
        for row in schemes:
            if not isinstance(row, (list, tuple)) or len(row) < 6:
                _logger.warning("ConceptCache.load_from_graph skipping malformed ConceptScheme row: %r", row)
                continue
            sid, slug, role, gov, title, desc = row[:6]
            cache.upsert_scheme(
                scheme_id=sid,
                slug=slug,
                role=role,
                governance_mode=gov or "open",
                title=title or slug,
                description=desc,
            )
        concepts = ro_query(
            "MATCH (c:Concept) "
            "RETURN c.id, c.schemeId, c.schemeRole, c.slug, c.prefLabel, "
            "       c.altLabels, c.status, c.origin, c.packId, c.behaviorJson, "
            "       c.supersededBy, c.definition, c.scopeNote"
        ).result_set
        for row in concepts:
            if not isinstance(row, (list, tuple)) or len(row) < 13:
                _logger.warning("ConceptCache.load_from_graph skipping malformed Concept row: %r", row)
                continue
            cid, sid, srole, slug, pref, alts, status, origin, pack_id, beh_json, sup_by, defn, scope_note = row[:13]
            beh = json.loads(beh_json) if isinstance(beh_json, str) and beh_json else None
            cache.upsert_concept(
                concept_id=cid,
                scheme_id=sid,
                scheme_role=srole,
                slug=slug,
                pref_label=pref,
                alt_labels=alts or (),
                definition=defn,
                scope_note=scope_note,
                status=status or "live",
                origin=origin or "runtime",
                pack_id=pack_id,
                behavior=beh if isinstance(beh, Mapping) else None,
                superseded_by=sup_by,
            )
        edges = ro_query(
            "MATCH (a:Concept)-[r:BROADER|RELATED|EXACT_MATCH]->(b:Concept) "
            "RETURN a.id, type(r), b.id"
        ).result_set
        for row in edges:
            if not isinstance(row, (list, tuple)) or len(row) < 3:
                _logger.warning("ConceptCache.load_from_graph skipping malformed Concept relation row: %r", row)
                continue
            src_id, rel, tgt_id = row[:3]
            cache.link_concepts(src_id, rel, tgt_id, strict_endpoints=False)
        return cache

    @classmethod
    def load_from_record(
        cls,
        cur: Any,
        *,
        org_id: str,
        graph_id: str,
    ) -> ConceptCache:
        """Hydrate a :class:`ConceptCache` from Postgres SKOS record tables (#16500).

        Expects *cur* to be already tenant-scoped under RLS (via
        :func:`tortoise.record_projection.scope_connection`). Runs three
        parameterized queries against ``public.concept_scheme``,
        ``public.concept`` (explicitly omitting ``embedding`` / ``embedding_vec``),
        and ``public.relation`` (``BROADER``, ``RELATED``, ``EXACT_MATCH``).
        """
        from .cache_projection import _rows

        cache = cls()

        def _decode_json(val: Any) -> Any:
            if isinstance(val, str):
                text = val.strip()
                if not text:
                    return None
                try:
                    return json.loads(text)
                except ValueError:
                    return None
            return val

        scheme_rows = _rows(
            cur,
            "SELECT id, slug, role, governance_mode, title, description "
            "FROM public.concept_scheme "
            "WHERE org_id = %s AND graph_id = %s",
            (org_id, graph_id),
        )
        for row in scheme_rows:
            if not isinstance(row, Mapping) or not row.get("id") or not row.get("slug"):
                _logger.warning(
                    "ConceptCache.load_from_record skipping malformed concept_scheme row: %r",
                    row,
                )
                continue
            sid = row["id"]
            slug = row["slug"]
            cache.upsert_scheme(
                scheme_id=sid,
                slug=slug,
                role=row.get("role") or "topic",
                governance_mode=row.get("governance_mode") or "open",
                title=row.get("title") or slug,
                description=row.get("description"),
            )

        concept_rows = _rows(
            cur,
            "SELECT id, scheme_id, slug, pref_label, alt_labels, definition, "
            "       status, origin, pack_id, behavior, superseded_by, props "
            "FROM public.concept "
            "WHERE org_id = %s AND graph_id = %s",
            (org_id, graph_id),
        )
        for row in concept_rows:
            if not isinstance(row, Mapping) or not row.get("id") or not row.get("scheme_id"):
                _logger.warning(
                    "ConceptCache.load_from_record skipping malformed concept row: %r",
                    row,
                )
                continue
            cid = row["id"]
            sid = row["scheme_id"]
            slug = row.get("slug") or ""
            pref = row.get("pref_label") or slug
            decoded_alts = _decode_json(row.get("alt_labels"))
            alts = decoded_alts if isinstance(decoded_alts, (list, tuple)) else ()
            decoded_beh = _decode_json(row.get("behavior"))
            beh = decoded_beh if isinstance(decoded_beh, Mapping) else None
            decoded_props = _decode_json(row.get("props"))
            scope_note = None
            if isinstance(decoded_props, Mapping):
                raw_sn = decoded_props.get("scope_note", decoded_props.get("scopeNote"))
                if isinstance(raw_sn, str):
                    scope_note = raw_sn
            scheme = cache.get_scheme(sid)
            scheme_role = scheme.role if scheme is not None else "topic"
            cache.upsert_concept(
                concept_id=cid,
                scheme_id=sid,
                scheme_role=scheme_role,
                slug=slug,
                pref_label=pref,
                alt_labels=alts,
                definition=row.get("definition"),
                scope_note=scope_note,
                status=row.get("status") or "live",
                origin=row.get("origin") or "runtime",
                pack_id=row.get("pack_id"),
                behavior=beh,
                superseded_by=row.get("superseded_by"),
            )

        rel_rows = _rows(
            cur,
            "SELECT src_key, rel_type, tgt_key "
            "FROM public.relation "
            "WHERE org_id = %s AND graph_id = %s "
            "  AND rel_type IN ('BROADER', 'RELATED', 'EXACT_MATCH') "
            "  AND src_label = 'Concept' "
            "  AND tgt_label = 'Concept'",
            (org_id, graph_id),
        )
        for row in rel_rows:
            if not isinstance(row, Mapping) or not row.get("src_key") or not row.get("tgt_key"):
                _logger.warning(
                    "ConceptCache.load_from_record skipping malformed concept relation row: %r",
                    row,
                )
                continue
            cache.link_concepts(
                row["src_key"], row["rel_type"], row["tgt_key"], strict_endpoints=False,
            )

        return cache


def expand_filter_kind_concept_ids(
    kind_or_kinds: str | Iterable[str],
    *,
    primary_cache: ConceptCache | None = None,
    fallback_cache: ConceptCache | None = None,
    entity_type: str | None = None,
) -> list[str]:
    """Expand *kind_or_kinds* downward (``narrower*`` + ``EXACT_MATCH``) across caches (#15784, #16500).

    Shared pure-Python implementation used by ``TortoiseSDK._resolve_filter_kind_concept_ids``,
    ``record_serve.read_points_filtered``, and ``hosted_api.list_points`` so FalkorDB and
    Postgres record reads agree on downward expansion and live deprecation overrides.
    """
    from .skos_kind_resolver import legacy_alias_concept_ids, resolve_kind_concept_id

    raw_list = [kind_or_kinds] if isinstance(kind_or_kinds, str) else list(kind_or_kinds)
    cleaned = [k.strip() for k in raw_list if isinstance(k, str) and k.strip()]
    if not cleaned:
        return []

    caches = [c for c in (primary_cache, fallback_cache) if c is not None]
    table = (
        entity_type
        if entity_type in ("object", "subject", "point", "event", "source", "document")
        else None
    )
    seed_cids: set[str] = set()
    for k in cleaned:
        cid = None
        if caches:
            for cache in caches:
                cid = resolve_kind_concept_id(
                    k,
                    table=table,
                    concept_cache=cache,
                    fallback_to_other=False,
                )
                if cid:
                    break
        else:
            cid = resolve_kind_concept_id(
                k,
                table=table,
                concept_cache=None,
                fallback_to_other=False,
            )
        if cid:
            seed_cids.add(cid)
        # #16871: a promoted kind's pre-promotion rows still carry the retired
        # Concept's id (e.g. old dev:risk) — include those seeds so a
        # concept-id-only read filter still matches historical rows.
        for alias_cid in legacy_alias_concept_ids(k, table=table):
            seed_cids.add(alias_cid)
    if not seed_cids:
        return []
    if not caches:
        return sorted(seed_cids)

    def _concept_readable(cid: str) -> bool:
        if primary_cache is not None and cid in primary_cache._concepts:
            return primary_cache._is_readable(
                cid, include_superseded=True, include_deprecated=False,
            )
        if fallback_cache is not None and cid in fallback_cache._concepts:
            return fallback_cache._is_readable(
                cid, include_superseded=True, include_deprecated=False,
            )
        return True

    out_cids: set[str] = set(seed_cids)
    queue: list[str] = [cid for cid in seed_cids if _concept_readable(cid)]
    while queue:
        cur_cid = queue.pop(0)
        neighbors: set[str] = set()
        for cache in caches:
            neighbors |= set(cache._narrower.get(cur_cid, ()))
            neighbors |= set(cache._exact_match.get(cur_cid, ()))
        for nxt in neighbors:
            if nxt not in out_cids and _concept_readable(nxt):
                out_cids.add(nxt)
                queue.append(nxt)
    return sorted(out_cids)


def _check_parent_behavior_conflicts(
    child_label: str,
    parent_ids: Iterable[str],
    parent_behaviors: list[dict[str, Any]],
    own_override: Mapping[str, Any],
) -> None:
    seen: dict[str, tuple[str, Any]] = {}
    for pid, beh in zip(parent_ids, parent_behaviors, strict=True):
        for k, v in beh.items():
            if k in own_override:
                continue
            if k in seen:
                prev_pid, prev_val = seen[k]
                if prev_val != v:
                    raise BehaviorConflictError(
                        f"Concept {child_label!r} inherits conflicting behavior for key {k!r}: "
                        f"parent {prev_pid!r}={prev_val!r} vs parent {pid!r}={v!r}"
                    )
            else:
                seen[k] = (pid, v)
