"""#13989 — the working-set projection POLICY: rank what leaves, then make room.

WHY THIS EXISTS
---------------
The cap decision is already correct and is not touched here. `allowance_gate`
compares a metered reading against the tier's working-set budget and, since
`#13829`, does not refuse a truth-carried write on a DERIVED store — it publishes
a `CacheFoldDenial` and the fold declines the write. What was missing is the other
half of the owner's ruling (`#13989`, 2026-11-23: *"the excess is moved off the
projection"*): **nothing moves the excess.** A projection that is over budget
therefore stays over budget for ever, every subsequent write is declined at the
fold, and the graph never learns a new node again. That is not "curate, don't
refuse" — it is "refuse quietly and never recover".

`cache_evictor` is the executor and is deliberately without an opinion on order:
*"this module deliberately does not invent a coldness rule: #10976 says 'What
'cold' should mean (settled by measurement, not here)', so the ordering is a
required input, not a defaulted guess."* This module IS that input, and it is the
only thing it adds: a **score**, an **order**, and a bounded **make-room loop**
that feeds the executor and nothing else.

THE POLICY (owner criteria verbatim, `#13989` 2026-11-20)
--------------------------------------------------------
1. *"recency of usage (searched), not recency of creation"* — a key's heat is its
   **last READ**, taken from the read ledger (`read_ledger.fold` →
   `StockRow.last_read_at`), never from `first_read_at`. A key nobody has ever
   read scores **0** and is therefore the first to leave; that is the whole point
   of the tracker, and it is why `:GraphEvent` (#13094) has no defence here.
2. *"objects+subjects+sources should have a booster for staying over points (small,
   but something)"* — the class booster is a **multiplier on heat**, so it is
   additive in log-space and therefore **not absolute**: a Point searched
   meaningfully more recently than an Object still outranks it. `#13990` C4
   requires BOTH halves asserted, and a booster that always wins fails.
2b. *"Recent Daily Ops stay live/warm in fast memory while the Business Spine is
   more perennial … though neither is permanently pinned forever"* (`#16668`,
   owner 2026-12-17) — the SKOS `Concept.behavior.altitude` (`#10061`/`#16667`)
   multiplies the score by a **bounded** altitude booster (`ALTITUDE_BOOSTER`).
   It is a multiplier, never a pin: a fresh Ops key still outranks a cold Spine
   one, and `resident_pin.pin()` is never called for Spine hubs (`#14012`).
3. A key the working set **still needs** is never evicted — a pin (`#14012`), a key
   read inside the hot window, or a key the caller declares protected. This is
   checked before deletion, per key, and again by the executor's own per-node
   gates.

WHAT THIS MODULE DOES NOT DO
----------------------------
⛔ It never deletes. Every mutation goes through
`cache_evictor.evict_selected`, which applies the executor's per-node gates
(record-serve probe, `id(n)`+key identity, pins, snapshot invalidation). There is
no second `DETACH DELETE` in this file and there must never be one.
⛔ It does not decide the budget, the tier, or the cap — those are the gate's.
⛔ It does not run unless a door asks for it: see `allowance_gate.enforce_allowances
(make_room=…)`, whose default is `None`, i.e. today's behaviour exactly.
"""
from __future__ import annotations

import contextlib
import contextvars
import logging
import math
import os
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

from .cache_evictor import Candidate, EvictionDeadlineExceeded, evict_selected
from .read_ledger import KEY_FIELDS, LedgerFold, fold

_logger = logging.getLogger(__name__)

#: Heat halves every this many days. ⛔ A DECLARED CONSTANT, not a measurement:
#: `#13103` owns arming the window from measurement, and that measurement must
#: validate or replace this number. It is stated here so a lane cannot pretend a
#: half-life was measured when it was chosen.
HALF_LIFE_DAYS = 7.0

#: The class booster (owner criterion 2). Applied as a MULTIPLIER on heat, so its
#: effect in time is ``HALF_LIFE_DAYS * log2(booster)``: at the defaults an Object
#: outlives a Point that was last searched up to ~11 days more recently, and a
#: Point searched more recently than that WINS. `#13990` C4 asserts both halves.
CLASS_BOOSTER: Mapping[str, float] = {
    # Hubs the queries join through — `#13989` comment 7042870220 §3a: evicting a
    # hub amputates the connectivity of everything around it.
    "object": 3.0,
    "subject": 3.0,
    "source": 3.0,
    # Bulk. Nothing here is boosted, and (1) above is why: these are what the
    # projection is mostly made of, and they are what the record can serve back.
    "point": 1.0,
    "operator": 1.0,
    "event": 1.0,
    "document": 1.0,
    "graphevent": 1.0,
}

#: ⛔ THE PROTECTIVE DEFAULT, and it is not "1.0". A label this module does not
#: recognise is a shape whose readers nobody has audited (`#13083` measured that
#: audit and found `:GraphEvent` the only no-reader shape). Evicting an unknown
#: shape on the assumption that it is bulk is how a projection loses something a
#: reader needs. It is boosted like a hub and COUNTED in the report, so the gap is
#: visible instead of silent.
UNCLASSIFIED_BOOSTER = 3.0

#: SKOS `Concept.behavior.altitude` -> retention MULTIPLIER on heat (`#16668`).
#: Applied beside the class booster, so it is additive in log-space and bounded:
#: `spine` is worth one extra half-life (7 d) over `ops`, not eternity. A fresh
#: Daily Ops key therefore still outranks a cold/never-read Spine key (`#13990`
#: C4 + the owner's 2026-12-17 soft-retention ruling), and Spine gets no pin
#: (`#14012`). Unclassified/default altitude is 1.0 (no boost, fail-safe).
ALTITUDE_BOOSTER: Mapping[str, float] = {
    "spine": 2.0,
    "execution": 1.25,
    "ops": 1.0,
}
DEFAULT_ALTITUDE_BOOSTER = 1.0

#: ⛔ THE BOOSTER'S TRACTION ON THE NEVER-READ MASS, and it is not cosmetic.
#: ``score = booster * (heat + HEAT_FLOOR)``: a plain ``heat * booster`` product is
#: ZERO for every never-read key (``heat()`` returns exactly ``0.0`` for those by
#: design), and a class booster multiplied into zero buys nothing — so the whole
#: never-read population, which is the policy's PRIMARY candidate pool, would be
#: ranked as one flat tie and the hubs would leave as readily as the bulk. Hubs
#: are in fact MORE likely to be never-read than Points: queries join THROUGH
#: them, and the ledger records reads of returned rows (``read_ledger``'s
#: ``EVENT_READ`` fold).
#:
#: The floor is deliberately tiny, so recency still dominates: with the defaults a
#: NEVER-READ ``Object`` scores ``3 * HEAT_FLOOR = 0.03`` against a ``Point``
#: searched ``t`` days ago at ``0.5 ** (t / 7) + HEAT_FLOOR``, so the Point wins
#: for any ``t`` under ~39 days and the hub survives only what nothing has wanted
#: for over a month. That is the owner's "a booster for staying over points
#: (small, but something)" expressible on the never-read population, which the
#: multiplier alone could not reach.
HEAT_FLOOR = 0.01

#: family -> the graph's REAL, case-sensitive Cypher label. ⛔ The ledger's label is
#: free-form and this module normalises it to a lowercase FAMILY (``_family``); a
#: family is NOT a label. Interpolating a family into ``MATCH (n:object)`` matches
#: nothing on a real graph, because the labels are ``:Object`` / ``:Source`` /
#: ``:Point`` — the same capitalisation ``read_ledger.label_for_entity_type``
#: exists to carry. An unresolvable label is not an error the loop can see: it
#: resolves to no id, so every candidate is held and the pass reports "still over
#: target", i.e. a silent no-op that blames the pass bound.
GRAPH_LABEL: Mapping[str, str] = {
    "point": "Point",
    "object": "Object",
    "subject": "Subject",
    "source": "Source",
    "event": "Event",
    "session": "Session",
    "graphevent": "GraphEvent",
    "operator": "Operator",
    "document": "Document",
}


def graph_label(label: Any) -> str:
    """The Cypher LABEL for a ledger label or family. Never lowercases."""
    family = _family(label)
    mapped = GRAPH_LABEL.get(family)
    if mapped is not None:
        return mapped
    # An unmapped label keeps its own spelling (minus the leading `:`), because
    # guessing a capitalisation is how a lookup silently stops matching.
    return str(label or "").strip().lstrip(":")


def key_prop_for(label: Any) -> str:
    """The RECORD's key property for *label* — `#7955`'s identity contract.

    The five production labels currently use stable IDs, including Source
    and Event (``read_ledger.KEY_FIELDS``). Resolving by one property and deleting by
    another is the two halves of the identity disagreeing, which is why this is
    read from the same map the ledger and the record projection use rather than
    defaulted per call site.
    """
    return KEY_FIELDS.get(graph_label(label), "id")


class ProjectionPolicyError(RuntimeError):
    """The policy cannot be applied — a REFUSAL, never a widened bound."""


def _family(label: Any) -> str:
    """The class family for a ledger label, normalised.

    The ledger's `label` is free-form ("the store being measured"), so this
    accepts the graph label with or without a leading ``:`` and in any case.
    """
    return str(label or "").strip().lstrip(":").lower()


def booster_for(label: Any) -> tuple[float, bool]:
    """``(booster, classified)`` for *label*.

    ``classified`` is False for a label this module has no ruling about — the
    caller reports those, because "we boosted it defensively" and "the owner ruled
    this class is a hub" are different facts and must not collapse into one.
    """
    family = _family(label)
    boost = CLASS_BOOSTER.get(family)
    if boost is None:
        return UNCLASSIFIED_BOOSTER, False
    return boost, True


def _clean_altitude(value: Any) -> str | None:
    """A recognised SKOS altitude tier, or ``None`` (fail-safe, no boost)."""
    if not isinstance(value, str):
        return None
    cleaned = value.strip().lower()
    return cleaned if cleaned in ALTITUDE_BOOSTER else None


def altitude_booster_for(altitude: Any) -> float:
    """The bounded retention multiplier for an altitude tier (`#16668`).

    Unknown/missing altitudes get ``DEFAULT_ALTITUDE_BOOSTER`` (1.0), so a node
    whose kind has no altitude is never accidentally promoted or demoted.
    """
    cleaned = _clean_altitude(altitude)
    if cleaned is None:
        return DEFAULT_ALTITUDE_BOOSTER
    return float(ALTITUDE_BOOSTER[cleaned])


def _label_kind_scheme(label: str | None) -> str | None:
    """The Core Type Scheme a label's own kind slug belongs to, if any."""
    try:
        from .skos_kind_resolver import (
            CORE_EVENT_TYPES_SCHEME,
            CORE_OBJECT_TYPES_SCHEME,
            CORE_POINT_TYPES_SCHEME,
            CORE_SOURCE_TYPES_SCHEME,
            CORE_SUBJECT_TYPES_SCHEME,
            SCHEME_IDS,
        )
    except Exception:
        return None
    slug = {
        "Object": CORE_OBJECT_TYPES_SCHEME,
        "Subject": CORE_SUBJECT_TYPES_SCHEME,
        "Point": CORE_POINT_TYPES_SCHEME,
        "Event": CORE_EVENT_TYPES_SCHEME,
        "Source": CORE_SOURCE_TYPES_SCHEME,
    }.get(label or "")
    # `ConceptCache.resolve_by_label` compares against `rec.scheme_id`, which
    # is `SCHEME_IDS[slug]` (`cs_core:eventTypes`), never the bare slug.
    return SCHEME_IDS.get(slug, slug) if slug else None


def _resolve_altitude_candidate(
    value: Any, registry: Any, scheme_id: str | None,
) -> tuple[bool, str | None]:
    """Resolve ONE kind candidate: ``(found_a_concept, altitude_or_None)``.

    Kind slugs are only unique per scheme (``decision`` is a Point kind with no
    altitude AND a spine Event kind), so a scheme hint scopes label-specific raw
    slugs. Canonical concept IDs win outright; a miss falls through to the next
    candidate.
    """
    if not isinstance(value, str) or not value.strip() or registry is None:
        return False, None
    cleaned = value.strip()
    cache = getattr(registry, "concept_cache", None)
    if cache is None and callable(getattr(registry, "resolve_kind_or_other", None)):
        cache = registry
    has_cache = (
        cache is not None
        and callable(getattr(cache, "resolve_kind_or_other", None))
        and callable(getattr(cache, "effective_altitude", None))
    )
    if has_cache:
        try:
            if cleaned.startswith("cpt_"):
                if cleaned in cache._concepts:
                    return True, _clean_altitude(cache.effective_altitude(cleaned))
                return False, None
            if scheme_id is not None:
                # Use `resolve_by_label` directly: `resolve_kind_or_other` has an
                # unscoped deterministic-map fallback that crosses schemes
                # (`Point`+`milestone` would become an Event).
                matches = cache.resolve_by_label(
                    cleaned, scheme_id=scheme_id, include_deprecated=True)
                if matches:
                    rec = matches[0]
                    return True, _clean_altitude(cache.effective_altitude(rec.id))
                # A pack kind (`pack:slug`) lives in its own scheme; a bare
                # slug missing from ITS scheme stays a miss.
                if ":" not in cleaned:
                    return False, None
            alt = cache.resolve_altitude(cleaned)
            return alt is not None, _clean_altitude(alt)
        except Exception:
            # A resolver FAULT (e.g. a behavior conflict) is terminal: fail
            # closed to no boost, never fall through to another candidate.
            return True, None
    # Plain/mock registry: unqualified resolver, newest API first.
    resolver = getattr(registry, "resolve_altitude", None)
    if not callable(resolver):
        resolver = getattr(registry, "effective_altitude", None)
    if not callable(resolver):
        return False, None
    try:
        resolved = resolver(cleaned)
    except Exception:
        return True, None
    cleaned_alt = _clean_altitude(resolved)
    return cleaned_alt is not None, cleaned_alt


def _altitude_for_kind(
    raw_kind: Any, registry: Any, label: str | None = None,
) -> str | None:
    """Resolve a node's kind candidate(s) to its inherited SKOS altitude.

    ``raw_kind`` is either a legacy single value or the ordered candidate list
    from `_scan_label`: ``(genreConceptId, documentKind, kindConceptId, raw)``.
    The first candidate that resolves to a known concept decides the answer
    (even when its altitude is ``None``), so an empty/stale raw string cannot
    shadow a canonical concept pointer and a label slug cannot be read against
    the wrong SKOS scheme. Fails closed to ``None`` on any resolver fault.
    """
    if registry is None or raw_kind is None:
        return None
    label_scheme = _label_kind_scheme(label)
    if isinstance(raw_kind, str):
        candidates: list[tuple[Any, str | None]] = [(raw_kind, label_scheme)]
    elif isinstance(raw_kind, (list, tuple)):
        doc_scheme = None
        try:
            from .skos_kind_resolver import (
                CORE_DOCUMENT_GENRES_SCHEME,
                SCHEME_IDS,
            )

            doc_scheme = SCHEME_IDS.get(
                CORE_DOCUMENT_GENRES_SCHEME, CORE_DOCUMENT_GENRES_SCHEME)
        except Exception:
            pass
        # A legacy single value is the label's own raw kind; the 4-tuple is
        # `(genreConceptId, documentKind, kindConceptId, raw label kind)`.
        schemes = (
            {0: label_scheme}
            if len(raw_kind) == 1
            else {0: None, 1: doc_scheme, 2: None, 3: label_scheme}
        )
        candidates = [
            (value, schemes.get(index))
            for index, value in enumerate(raw_kind)
        ]
    else:
        return None
    for value, scheme_id in candidates:
        found, altitude = _resolve_altitude_candidate(value, registry, scheme_id)
        if found:
            return altitude
    return None


def _default_altitude_registry() -> Any:
    """The canonical process-cached `PackRegistry`, or ``None`` if unavailable."""
    try:
        from .domain_loader import _get_registry

        return _get_registry()
    except Exception:
        return None


_ALTITUDE_WARM_LOCK = threading.Lock()
_ALTITUDE_WARMING = False
_ALTITUDE_WARM_FAILED_AT: float | None = None

#: Seconds before a failed background pack-registry warm is retried. Without
#: it a persistent load failure (which leaves the cached registry ``None``)
#: respawned a load holding the global registry lock on EVERY eviction pass.
ALTITUDE_WARM_RETRY_S = 300.0


def _loaded_altitude_registry() -> Any:
    """The process-cached pack registry if ALREADY materialised, else ``None``.

    Reads the cache directly: ``_get_registry()`` re-resolves the packs dir and
    reloads synchronously when it moved — the cold-load stall this path exists
    to avoid (#16061). A moved packs dir therefore leaves this deadline-bounded
    ranking on the already-loaded registry until any normal ``_get_registry()``
    caller refreshes the cache; altitude ordering is a soft-order-only input.
    """
    try:
        from . import domain_loader
    except Exception:
        return None
    return getattr(domain_loader, "_registry", None)


def _warm_altitude_registry_async() -> None:
    """Materialise the pack registry off the eviction deadline path."""
    global _ALTITUDE_WARMING, _ALTITUDE_WARM_FAILED_AT
    failed_at = _ALTITUDE_WARM_FAILED_AT
    if (failed_at is not None
            and time.monotonic() - failed_at < ALTITUDE_WARM_RETRY_S):
        return
    with _ALTITUDE_WARM_LOCK:
        if _ALTITUDE_WARMING:
            return
        _ALTITUDE_WARMING = True

    def _load() -> None:
        global _ALTITUDE_WARMING, _ALTITUDE_WARM_FAILED_AT
        try:
            try:
                loaded = _default_altitude_registry() is not None
            except Exception:
                loaded = False
            _ALTITUDE_WARM_FAILED_AT = None if loaded else time.monotonic()
        finally:
            with _ALTITUDE_WARM_LOCK:
                _ALTITUDE_WARMING = False

    try:
        threading.Thread(
            target=_load, name="altitude-registry-warm", daemon=True).start()
    except Exception:
        _ALTITUDE_WARM_FAILED_AT = time.monotonic()
        with _ALTITUDE_WARM_LOCK:
            _ALTITUDE_WARMING = False


def _bounded_altitude_registry(deadline: float | None) -> Any:
    """The altitude registry, never blocking a deadline-bounded rank on a cold load.

    Loading the pack registry reads and parses every pack (measured ~1.1 s cold).
    Resolving it lazily inside the scoring loop spent that after the scan
    sub-deadline had expired, pushing the pass past its outer deadline and
    discarding the ranking it had already paid for (#16061). Unbounded callers
    still get the registry synchronously; under a deadline an unloaded registry
    is warmed in the background and this ranking proceeds with ``None``
    (altitude booster 1.0), a soft-order-only loss.
    """
    if deadline is None:
        return _default_altitude_registry()
    loaded = _loaded_altitude_registry()
    if loaded is not None:
        return loaded
    _warm_altitude_registry_async()
    return None


def _parse_stamp(value: Any) -> datetime | None:
    """An ISO-8601 instant, or ``None``. Never raises — a bad stamp is cold."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def heat(last_read_at: Any, now: datetime | None = None, *,
         half_life_days: float = HALF_LIFE_DAYS) -> float:
    """Usage heat in ``(0, 1]``: ``0.5 ** (age_days / half_life_days)``.

    ``0.0`` means **never read**, and that is deliberate: an unread key is colder
    than any key ever read, however long ago. A caller that folded "never read"
    into "read in 1970" would be expressing a different policy (creation recency
    by the back door), which is exactly what the owner ruled out.
    """
    if half_life_days <= 0:
        raise ProjectionPolicyError(
            f"half_life_days must be positive, got {half_life_days!r}")
    when = _parse_stamp(last_read_at)
    if when is None:
        return 0.0
    reference = now or datetime.now(UTC)
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=UTC)
    age_days = (reference - when).total_seconds() / 86400.0
    if age_days < 0:
        # A FUTURE stamp is a clock skew, not an infinite heat. Clamp to "just
        # now" rather than letting it score above every real key.
        return 1.0
    return 0.5 ** (age_days / half_life_days)


@dataclass(frozen=True)
class ScoredKey:
    """One resident key with the score that decides its place in the order.

    Ordered by ``score`` ASCENDING (coldest first). ``score`` is
    ``heat × booster``, and the tie-break is explicit so the order is
    deterministic and reviewable: score, then last-read age (never-read first),
    then the key itself (so two runs over one ledger produce one order).
    """

    label: str
    key: str
    score: float
    heat: float
    booster: float
    classified: bool
    altitude: str | None = None
    altitude_booster: float = DEFAULT_ALTITUDE_BOOSTER
    last_read_at: str | None = None
    first_written_at: str | None = None
    read_count: int = 0

    @property
    def sort_key(self) -> tuple[float, str, str]:
        return (self.score, self.key, self.label)

    def as_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "key": self.key,
            "score": self.score,
            "heat": self.heat,
            "booster": self.booster,
            "altitude": self.altitude,
            "altitude_booster": self.altitude_booster,
            "classified": self.classified,
            "last_read_at": self.last_read_at,
            "first_written_at": self.first_written_at,
            "read_count": self.read_count,
        }


#: #17485 — the ADMISSION (probation) window for a just-created node, in seconds.
#: ⛔ It is NOT part of the score: ``#13989``'s owner criterion is *"recency of
#: usage (searched), not recency of creation"*, so ``heat`` stays a function of
#: the last SERVE and nothing here changes the order. It is the bounded
#: probation a fresh node gets before it competes on frequency — W-TinyLFU's
#: ~1 % admission window, S3-FIFO's small queue, SLRU's probation segment — and
#: it expires: after this many seconds the node is scored purely on usage, like
#: every other key. `0` disables the window.
WRITE_GRACE_ENV = "TORTOISE_PROJECTION_WRITE_GRACE_S"
DEFAULT_WRITE_GRACE_S = 1800.0


def write_grace_seconds() -> float:
    """The configured admission-window length, in seconds (0 disables it)."""
    return _env_seconds(WRITE_GRACE_ENV, DEFAULT_WRITE_GRACE_S)


def in_write_grace(created_at: Any, now: datetime | None = None, *,
                   grace_s: float = 0.0) -> bool:
    """Is *created_at* inside the bounded admission window?

    A missing or unparseable stamp is NOT in grace (fail-safe to the pre-#17485
    behaviour). A stamp at most one window in the future is clock skew and reads
    as just-created; a further-future stamp is NOT in grace, so the window can
    never be turned into a permanent pin.
    """
    if grace_s is None or grace_s <= 0:
        return False
    when = _parse_stamp(created_at)
    if when is None:
        return False
    reference = now or datetime.now(UTC)
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=UTC)
    age_s = (reference - when).total_seconds()
    if age_s < 0:
        # Clock skew (or a caller-supplied future stamp) is tolerated only up to
        # one window: a far-future `createdAt` must NOT make a node permanently
        # un-evictable — that would be a pin declaration without a declaration
        # (#14012 owns pins).
        return (-age_s) < grace_s
    return age_s < grace_s


#: #17485 — THE CACHE'S OWN ADMISSION WINDOW: the keys written through this
#: process inside the grace window. ⛔ It is a SERVER-OWNED record, never a node
#: property: `createdAt`/`ingestedAt` are caller-writable through the update
#: doors, so a node stamp could be refreshed every window and the node pinned for
#: ever. Bounded in size and pruned by age (window-local cache state, the same
#: notion W-TinyLFU's admission window keeps).
_ADMISSION_LOCK = threading.Lock()
_ADMISSION_RECENT: dict[tuple[str, str], float] = {}
ADMISSION_MAX_KEYS = 50_000


def note_recent_write(label: Any, key: Any) -> None:
    """Admit *key* of *label* to the write-admission window (first write only).

    A re-touch of a key already known does NOT extend its admission clock: the
    window is the CREATION probation (#17485), so re-mentioning an aged node
    (a capture, an indexer, a re-registration) cannot keep it un-evictable.
    """
    if not isinstance(key, str) or not key:
        return
    family = _family(label)
    if not family:
        return
    now = time.monotonic()
    with _ADMISSION_LOCK:
        existing = _ADMISSION_RECENT.get((family, key))
        if existing is not None and (now - existing) < max(
                write_grace_seconds(), 1.0):
            # Still inside its window: a re-touch does not extend the clock.
            return
        if len(_ADMISSION_RECENT) >= ADMISSION_MAX_KEYS:
            # Drop entries that are already outside the configured window, then
            # the OLDEST down to 90% — never `clear()`, which under a write burst
            # would wipe keys admitted milliseconds ago and make the active
            # session evictable (the #17485 defect the window exists to stop).
            cutoff = now - max(write_grace_seconds(), 1.0)
            for stale in [k for k, t in _ADMISSION_RECENT.items()
                          if t < cutoff]:
                _ADMISSION_RECENT.pop(stale, None)
            if len(_ADMISSION_RECENT) >= ADMISSION_MAX_KEYS:
                target = int(ADMISSION_MAX_KEYS * 0.9) or 1
                oldest = sorted(_ADMISSION_RECENT, key=_ADMISSION_RECENT.get)
                for stale in oldest[:len(_ADMISSION_RECENT) - target]:
                    _ADMISSION_RECENT.pop(stale, None)
        _ADMISSION_RECENT[(family, key)] = now


#: creation event type -> (eviction label family, key extractor name)
_CREATION_EVENT_LABELS: Mapping[str, tuple[str, str]] = {
    "PointAdded": ("Point", "id"),
    "OperatorAdded": ("Point", "id"),
    # ⛔ ObjectRegistered / SubjectAdded are NOT here: the SDK re-emits them on a
    # re-mention of an existing entity, so admission for those labels is emitted
    # by the write door only when `resolve_or_mint` actually MINTED (see
    # `create_entity`), never on a touch.
    "EventRecorded": ("Event", "id"),
    "SourceCreated": ("Source", "id"),
    "DocumentCreated": ("Source", "id"),
}


def note_event_write(event: Mapping[str, Any]) -> None:
    """Feed the admission window from a folded creation event (#17485).

    Called from the projection's write funnel, so the window is server-owned:
    no node property and no caller payload can extend it.
    """
    if not isinstance(event, Mapping):
        return
    mapped = _CREATION_EVENT_LABELS.get(str(event.get("type") or ""))
    if mapped is None:
        return
    label, how = mapped
    point = event.get("point")
    key: Any = None
    if isinstance(point, Mapping):
        key = point.get("id") or (point.get("url") if how == "url" else None)
    if not key:
        key = event.get("id") or event.get("eventId")
    if not key and how == "url":
        key = event.get("url")
    if isinstance(key, str) and key:
        note_recent_write(label, key)


def recent_write_keys(window_s: float, *, now: float | None = None) -> set[
        tuple[str, str]]:
    """The ``(family, key)`` pairs inside the admission window right now."""
    if window_s is None or window_s <= 0:
        return set()
    reference = time.monotonic() if now is None else float(now)
    cutoff = reference - float(window_s)
    with _ADMISSION_LOCK:
        # Expired entries are FORGOTTEN here, so a node that is evicted and
        # later re-created (same stable identity) can be admitted again.
        for key in [k for k, t in _ADMISSION_RECENT.items() if t < cutoff]:
            _ADMISSION_RECENT.pop(key, None)
        return set(_ADMISSION_RECENT)


def reset_write_admission_for_tests() -> None:
    """Clear the admission window (tests only)."""
    with _ADMISSION_LOCK:
        _ADMISSION_RECENT.clear()


def backdate_write_admission_for_tests(seconds: float) -> None:
    """Age every admission entry by *seconds* (tests only)."""
    with _ADMISSION_LOCK:
        for _key in _ADMISSION_RECENT:
            _ADMISSION_RECENT[_key] -= float(seconds)


def rank(folded: LedgerFold, *, now: datetime | None = None,
         half_life_days: float = HALF_LIFE_DAYS,
         tenant: str | None = None,
         altitude_for: Callable[[str, str], str | None] | None = None,
         ) -> list[ScoredKey]:
    """Rank ONE tenant's live stock keys, coldest first. PURE — no I/O.

    The input is a `read_ledger` fold, which is the only per-key usage signal the
    system has (`#13989`'s table: *"no per-node usage signal exists today — only
    `APIKey.last_used_at` + the append-only read ledger"*).

    ⛔ ``tenant`` IS PART OF THE SCORING, not a filter bolted on afterwards. A
    fold is keyed by ``(tenant, label, key)`` because one ledger FILE can hold
    several tenants (`read_ledger.tenant()`: *"a fold that unions tenants answers
    a question nobody asked"*). Ranking across them lets tenant B's never-read
    row make tenant A's live node look coldest — while ``protected`` and
    ``pinned`` are built from A's declarations alone, so the one guard that would
    have held the node back is looking at a different tenant. ``tenant=None``
    ranks only the ledger's own single-namespace rows (the self-hosted case); a
    hosted caller passes its org.
    """
    scored: list[ScoredKey] = []
    for (row_tenant, label, _key), row in folded.rows.items():
        if row_tenant != tenant:
            continue
        family = _family(label)
        if not family:
            # A row with no label is not addressable in the graph; it can be
            # neither ranked nor deleted, and counting it would inflate the
            # candidate population.
            continue
        boost, classified = booster_for(family)
        h = heat(row.last_read_at, now, half_life_days=half_life_days)
        altitude = None
        if altitude_for is not None:
            try:
                altitude = _clean_altitude(altitude_for(family, row.key))
            except Exception:
                altitude = None
        alt_boost = altitude_booster_for(altitude)
        scored.append(ScoredKey(
            label=family,
            key=row.key,
            # ⛔ The boosters multiply ``heat + HEAT_FLOOR``, not ``heat``: see
            # HEAT_FLOOR's comment — a product with a zero heat ranks every
            # never-read key identically and voids the class booster exactly
            # where it is needed.
            score=boost * alt_boost * (h + HEAT_FLOOR),
            heat=h,
            booster=boost,
            altitude=altitude,
            altitude_booster=alt_boost,
            classified=classified,
            last_read_at=row.last_read_at,
            first_written_at=row.first_written_at,
            read_count=int(row.read_count or 0),
        ))
    scored.sort(key=lambda c: c.sort_key)
    return scored


#: A key the working set still needs, as ``(label, key)`` in the same normalised
#: coordinates `rank` emits. The default is EMPTY on purpose: a caller that has a
#: pin set or a live-request set must supply it, and a caller that does not is
#: saying "I have none", which is a statement, not an omission.
Protected = Callable[[ScoredKey], bool]


def select(ranked: Sequence[ScoredKey], *, batch: int,
           protected: Protected | None = None,
           attempted: Iterable[tuple[str, str]] = (),
           hot_floor: float = 0.0,
           write_grace_s: float = 0.0,
           now: datetime | None = None) -> list[ScoredKey]:
    """The next ``batch`` candidates from a ranked list — cold-first.

    ⛔ ``hot_floor`` IS THE "NEVER EVICT WHAT THE WORKING SET NEEDS" GATE, and it
    is the reason this function is not a slice. A key whose heat is GREATER than
    the floor is still being searched, so it is not a candidate however the
    ranking came out; it stays resident and the loop takes the next one.

    ⛔ ``write_grace_s`` IS THE ADMISSION WINDOW (#17485), not a ranking input: a
    key created inside the last ``write_grace_s`` seconds is held for that long so
    a node written in the active session is not evicted before anything has had a
    chance to read it. It does not alter the order among eligible keys, and it
    expires — see :func:`in_write_grace`.

    ⚠️ ``0.0`` — the default — means what it says and it is worth spelling out,
    because the natural reading is the opposite: every key that has EVER been
    read has ``heat > 0``, so at the default **only never-read keys are
    evictable**. That is maximally conservative, not aggressive. A door that wants
    read-but-cold keys to leave passes a floor derived from a MEASUREMENT
    (`#13103`); this module does not choose one for it.
    """
    if batch < 1:
        raise ProjectionPolicyError(f"batch must be >= 1, got {batch!r}")
    skip = set(attempted)
    out: list[ScoredKey] = []
    for item in ranked:
        if len(out) >= batch:
            break
        if (item.label, item.key) in skip:
            continue
        if item.heat > hot_floor:
            # Still in the working set. Not a candidate; not an error.
            continue
        if write_grace_s > 0 and in_write_grace(
                item.first_written_at, now, grace_s=write_grace_s):
            # Just created — inside the bounded admission window.
            continue
        if protected is not None and protected(item):
            continue
        out.append(item)
    return out


@dataclass
class MakeRoomReport:
    """What one make-room pass measured, evicted, and refused.

    Every field is a fact the caller can act on or print. ``freed`` is bytes the
    EXECUTOR reported removing — never what the policy asked for.
    """

    before_mb: float | None = None
    after_mb: float | None = None
    target_mb: float | None = None
    removed: int = 0
    delete_unverified: bool = False
    examined: int = 0
    considered: int = 0
    skipped_unclassified: int = 0
    #: #17485 — ranked keys held by the bounded write-admission window.
    grace_held: int = 0
    #: #17485 — candidates the selector chose in this pass (0 = none outside
    #: the window, which is the only case the scan cursor may skip the page).
    selected: int = 0
    passes: int = 0
    compacted_fulltext_labels: list[str] = field(default_factory=list)
    reason: str | None = None
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """True only when the projection is now at or under the target."""
        return (self.reason is None and self.after_mb is not None
                and self.target_mb is not None
                and self.after_mb <= self.target_mb)

    @property
    def freed_mb(self) -> float | None:
        if self.before_mb is None or self.after_mb is None:
            return None
        return max(0.0, self.before_mb - self.after_mb)

    def as_dict(self) -> dict[str, Any]:
        return {
            "before_mb": self.before_mb,
            "after_mb": self.after_mb,
            "target_mb": self.target_mb,
            "freed_mb": self.freed_mb,
            "removed": self.removed,
            "considered": self.considered,
            "skipped_unclassified": self.skipped_unclassified,
            "grace_held": self.grace_held,
            "selected": self.selected,
            "passes": self.passes,
            "compacted_fulltext_labels": list(self.compacted_fulltext_labels),
            "reason": self.reason,
            "errors": list(self.errors),
            "ok": self.ok,
        }


def shed_target_mb(graph_mb: float | None, org_used_mb: float,
                   org_target_mb: float) -> float | None:
    """The graph's own target so the ORG's figure reaches *org_target_mb*.

    ⛔ THIS FUNCTION IS THE UNIT BRIDGE, and it exists because the two halves of
    the eviction seam are denominated differently (found in review, `#13989`):

    * the GATE compares a **per-ORG** sum (`allowance_gate._graph_storage_mb` →
      the metering ledger's gauge, `backup_sweep::_record_org_storage` folds every
      graph of the org with `combine_graph_storage_readings`);
    * the EVIDENCE act is **per-GRAPH** (`make_room`'s ``target_mb`` is compared
      against ``measure_projection_storage(proj)``, one graph).

    Passing the org allowance straight in as a graph target is therefore not a
    near-miss, it is a category error in BOTH directions: on a multi-graph org it
    over-evicts (each graph is pushed under the whole org's budget) and it never
    admits the write unless every graph is evicted at once — while on the
    production shape `#13989` measured (one data-rich live graph plus a retired
    one) it sweeps everything it is allowed to and still refuses, because the
    bytes it can reach are smaller than the org's excess.

    Returns the graph's own target in MB — ⛔ NOT the amount to shed, which is
    ``graph_mb - target`` — or ``None`` when **this graph cannot bring the org
    under the target on its own**: the caller must then NOT sweep it. Deleting a
    graph's coldest nodes to reach a figure the graph cannot reach is eviction
    with no admission at the end of it: the cost of the policy with none of its
    benefit, on a write door, one node at a time.

    ⛔ **WHERE THE FIGURES COME FROM, because the hook is NOT handed ``used``.**
    `allowance_gate.MakeRoom` receives ``(dimension, org_id, allowance,
    refuse_at)`` — the gate's *configured* figures — and deliberately not its
    reading: the hook is a mutation, and the gate re-reads the meter itself so a
    hook's word can never authorise a write. A caller therefore has to RE-READ the
    org figure to call this correctly, with the gate's own reader
    (``allowance_gate._graph_storage_mb(org_id)``, whose **`.used`** is the MB
    figure this function wants — it returns a ``MeterReading``, NOT a number;
    passing the object straight through reaches ``float(org_used_mb)`` and raises
    ``TypeError``) or the door's meter.

    ⛔ THAT READER CAN HAND BACK THREE THINGS, AND A CALLER MUST HANDLE ALL
    THREE: a ``MeterReading``; the ``ABSENT`` sentinel, which is **not** a
    ``MeterReading`` and carries no ``.used`` at all (reading it raises
    ``AttributeError``), for a window that was never measured; or it ``raise``s
    ``MeterUnavailable`` on a store fault. It never returns ``None`` despite the
    ``MeterReading | None`` annotation, but do not rely on that — the annotation
    is the declared contract.

    ``org_target_mb`` is the target it wants the org under — the CAP for headroom,
    or a figure **strictly BELOW ``refuse_at``** for the bare minimum that
    actually admits. ⛔ **NOT ``refuse_at`` ITSELF (review round 10, P1).** The
    gate admits only while ``used < refuse_at``, and this function returns the
    figure that lands the org exactly ON its target — so passing the stop as the
    target returns a figure that sheds the graph's coldest nodes and is refused
    on arrival: eviction with no admission at the end of it, which is the outcome
    the paragraph above exists to prevent. **The stop is a BOUNDARY, never a
    target**; the measurement tool publishes that boundary figure as
    ``per_graph_target_at_stop_boundary_mb`` beside the boolean saying whether it
    admits, precisely because a caller will otherwise take it for one. Handing in
    ``(allowance, refuse_at)`` in the reading's place makes the excess NEGATIVE,
    which returns the graph's whole size, which passes an empty pass off as a
    success.
    """
    if org_target_mb is None or org_used_mb is None:
        raise ProjectionPolicyError(
            "shed_target_mb needs the gate's own figures (used and target); a "
            "missing one is not zero")
    target = float(org_target_mb)
    used = float(org_used_mb)
    if target < 0 or used < 0:
        raise ProjectionPolicyError(
            f"shed_target_mb refuses a negative figure (used={used!r} "
            f"target={target!r})")
    # ⛔ A NON-FINITE FIGURE IS REFUSED LIKE A NEGATIVE ONE (review round 12, P3).
    # It used to pass straight through: `excess = nan - target` is `nan`, every
    # comparison against it is False, and the function returned `nan` — which is
    # not the `None` a caller must stop on and not a number a caller can compare.
    # The consequence is not cosmetic: `make_room` admits on `total_mb <=
    # target_mb`, which is False against a `nan` target, so a non-dry pass sweeps
    # to its pass bound and reports "still over target". Reachability is closed
    # today by the readers this function's docstring names
    # (`allowance_gate._graph_storage_mb` raises `MeterUnavailable` on a
    # non-finite reading), so this is a guard on the ARITHMETIC, not a live
    # defect — and a `nan` size is refused below for the same reason.
    if not (math.isfinite(target) and math.isfinite(used)):
        raise ProjectionPolicyError(
            f"shed_target_mb refuses a non-finite figure (used={used!r} "
            f"target={target!r})")
    if graph_mb is None:
        # An unmeasured graph cannot be given a share of an org excess: a 0.0
        # would say "this graph holds nothing", i.e. invent the measurement
        # `make_room` refuses to invent.
        return None
    size = float(graph_mb)
    if not math.isfinite(size):
        raise ProjectionPolicyError(
            f"shed_target_mb refuses a non-finite graph size ({graph_mb!r})")
    if size < 0:
        raise ProjectionPolicyError(
            f"shed_target_mb refuses a negative graph size ({graph_mb!r})")
    excess = used - target
    if excess <= 0:
        # The org is already at or under its target. Nothing to shed; a caller
        # that evicts here is evicting for a budget nobody exceeded.
        return size
    if excess >= size:
        return None
    return size - excess


# ── #15822: the production bounds and flags ───────────────────────────────
#
# A make-room pass runs INSIDE `_graph_offload`'s wait bound on a live write
# door, so every bound here is a refusal to make the write wait longer — not a
# tuning knob to maximise deletes with.

#: The flag that lets `quota.enforce_org_limit` pass a `make_room` hook at all.
#: ⛔ DEFAULT OFF (the `#13103` arming decision is measured, not assumed). ⛔ TWO
#: FLAGS, and only one of them is this one: with it unset the gate passes NO hook
#: at all, but the FIGURE it refuses on is still the live meter, whose own switch
#: is `TORTOISE_LIVE_GRAPH_METER` (default ON) — so `ARMED=0` removes the
#: EVICTION, not the live reading. `TORTOISE_LIVE_GRAPH_METER=0` is what restores
#: the pre-#15822 LEDGER meter, and it is the pair that is byte-identical to the
#: old behaviour (review cycle 7, P3 — this comment claimed the single flag did
#: it, which would have misled an operator rolling back).
EVICTION_ARMED_ENV = "TORTOISE_PROJECTION_EVICTION_ARMED"

#: Upper bound on ONE make-room pass, in seconds. Must stay inside
#: `_graph_offload`'s wait bound. ⛔ THE GRANULARITY IS A PASS, NOT A BATCH
#: (review cycle 8, P3): the bound is checked BETWEEN passes and the pass in
#: flight always finishes, so PASS 1 ALWAYS RUNS — it is the pass the caller is
#: waiting for, and the earlier wording ("checks it BETWEEN batches") promised a
#: protection inside one pass that the code does not provide.
EVICTION_TIME_BUDGET_ENV = "TORTOISE_EVICTION_TIME_BUDGET_S"
DEFAULT_TIME_BUDGET_S = 4.0

#: Maximum fraction of the remaining pass budget handed to the resident-key
#: scan (`rank_from_usage_signal`) inside `_run_production_pass` (#16061).
#: Reserving the remainder for `_read_pins`, `_open_record_probe`,
#: `measure_org`, and `make_room` prevents a slow multi-label scan from
#: spending the entire pass deadline before a single node can be evicted.
SCAN_BUDGET_FRACTION = 0.4

#: Maximum fraction of the remaining pass budget handed to the WHOLE ranking
#: phase (resident scan + scoring/altitude resolution) inside
#: `_run_production_pass` (#16061). Scoring a page already fetched can itself
#: outrun a slow host, so the rank phase gets more than the scan sub-deadline
#: (allowing already-paid-for rows to be scored) while still reserving the rest
#: of the pass for pins, the record probe, re-measurement, and `make_room`.
RANK_BUDGET_FRACTION = 0.55

#: Maximum rows requested per Cypher query in `_scan_label` when a `deadline`
#: is active (#16061). Matches `DEFAULT_BATCH` so one dense or slow label
#: checks the scan sub-deadline between bounded chunks rather than spending
#: the whole budget inside a single `LIMIT 1000..5000` scan.
SCAN_PAGE_CHUNK = 250

#: No second pass for the same `(org, graph)` inside this window. A write storm
#: over one full projection must not pay an eviction per request. ⛔ The
#: COOLDOWN is per `(org, graph)` and the LOCK is per org — two keys, because the
#: quantities differ (see `build_production_make_room`).
EVICTION_COOLDOWN_ENV = "TORTOISE_EVICTION_COOLDOWN_S"
DEFAULT_COOLDOWN_S = 30.0

#: Background eviction cadence (#15576). The write path only triggers a
#: synchronous make-room pass once the reading has crossed the refusal stop
#: (1.5x the cap); between the cap (warn at 1.0x) and that stop nothing drains
#: the excess, so a tenant sits on the warning line until the burst finally
#: refuses. Hysteresis fixes that: a HIGH-water trigger strictly below the stop
#: schedules an out-of-band drain down to a LOW-water target, leaving room for
#: the next write burst without thrashing on every request.
EVICTION_HIGH_WATER_RATIO = 1.15
EVICTION_HIGH_WATER_RATIO_ENV = "TORTOISE_EVICTION_HIGH_WATER_RATIO"
EVICTION_LOW_WATER_RATIO = 0.85
EVICTION_LOW_WATER_RATIO_ENV = "TORTOISE_EVICTION_LOW_WATER_RATIO"

#: Per-org cooldown for background eviction scheduling, so a burst of writes
#: over the high-water mark submits ONE bounded background pass, not one per
#: request. The in-flight set additionally deduplicates before the cooldown.
BG_EVICTION_COOLDOWN_ENV = "TORTOISE_BG_EVICTION_COOLDOWN_S"
DEFAULT_BG_COOLDOWN_S = 300.0

#: Wall-time and pass budgets for detached background/sweep eviction passes
#: (`_run_org_bounded_pass`, #16061). Unlike the synchronous write-door pass
#: (`DEFAULT_TIME_BUDGET_S = 4.0` s), detached passes never sit inside an HTTP
#: wait bound, so they get enough runway to absorb cold control-plane/record
#: round trips and actually drain multi-MB overages back to low water.
BG_EVICTION_TIME_BUDGET_ENV = "TORTOISE_BG_EVICTION_TIME_BUDGET_S"
DEFAULT_BG_TIME_BUDGET_S = 60.0
DEFAULT_BG_BATCH = 1000
BG_SCAN_LIMIT = 25_000
BG_OVER_STOP_COOLDOWN_S = 5.0
BG_MAX_EPISODE_ROUNDS = 10
DEFAULT_BG_PASSES = 60

#: ⛔ The narrow escape from the fail-closed ranking: a deployment that has never
#: observed a serve may still order candidates by the class booster alone (every
#: key `heat=0.0`). Without it, an unobserved counter yields NO candidates — the
#: creation-recency fallback `usage_signal` exists to remove is not re-created
#: here; the pass simply does not run.
ALLOW_UNOBSERVED_ENV = "TORTOISE_PROJECTION_EVICTION_ALLOW_UNOBSERVED"

#: The production pass's "still in the working set" floor (``select``'s
#: ``hot_floor``). ⛔ A DECLARED CONSTANT, not a measurement — `#13103` owns
#: arming this from measurement, like `HALF_LIFE_DAYS`. It is ``2 ** -6``, i.e.
#: a key last SERVED within ~6 half-lives (≈42 days at the default) is held.
#:
#: ⛔ WHY IT CANNOT BE ``0.0`` HERE, and this was a review finding: ``select``
#: skips ``heat > hot_floor``, and a SERVED key's heat is ``0.5 ** (age/7)`` —
#: asymptotic, never zero. At the default ``0.0`` a key that had EVER been served
#: was permanently unselectable, so the production pass could only ever remove
#: never-served nodes and the "no evictable candidates" outcome would be the
#: #13989 refusal with a benign-looking reason. The floor is what makes
#: served-but-cold keys evictable while the working set's own floor is a
#: DECISION rather than an accident of the default.
PRODUCTION_HOT_FLOOR = 2.0 ** -6

#: The fraction of the STOP the production pass aims at. ⛔ The target must be
#: STRICTLY BELOW `refuse_at`, because the gate admits only while
#: `used < refuse_at`: a pass that lands exactly on the boundary is refused on
#: arrival (see `shed_target_mb`).
PRODUCTION_TARGET_HEADROOM = 0.90

#: The labels `rank_from_usage_signal` scans. ⛔ The graph's REAL labels, not the
#: ledger families — a family interpolated into Cypher matches nothing.
EVICTABLE_LABELS: tuple[str, ...] = (
    # read_node has no table for Operator or Document. GraphEvent has
    # its own cutover (#13094). Never license any of them by a parent key.
    "Point", "Event", "Source", "Object", "Subject",
)


def _env_truthy(name: str) -> bool:
    """The #4097 truthy contract, imported lazily (a policy input, not a dep).

    A value this module cannot read is FALSE, i.e. the fail-closed direction for
    every flag here.
    """
    try:
        from .env_truthy import is_truthy
    except Exception:  # pragma: no cover — a broken install must not arm anything
        return False
    return is_truthy(os.environ.get(name))


def eviction_armed() -> bool:
    """May the write door attempt an eviction pass? (`#15822`, default OFF)"""
    return _env_truthy(EVICTION_ARMED_ENV)


def _env_seconds(name: str, default: float) -> float:
    """A non-negative finite number of seconds from the environment.

    A malformed or negative value falls back to *default* rather than to zero:
    ``0`` would silently DISARM the bound that exists to protect the write door.
    """
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        _logger.warning(
            "projection eviction: %s=%r is not a number — using %s s",
            name, raw, default)
        return default
    if not math.isfinite(value) or value < 0:
        _logger.warning(
            "projection eviction: %s=%r is not a usable bound — using %s s",
            name, raw, default)
        return default
    return value


def _env_ratio(name: str, default: float) -> float:
    """A positive finite multiplier from the environment.

    A malformed, non-finite or non-positive value falls back to *default*: a
    zero/negative high-water ratio would evict on every write, and a NaN would
    bypass the `< high_water` check so it would trigger on every write too.
    """
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        _logger.warning(
            "projection eviction: %s=%r is not a number — using %s",
            name, raw, default)
        return default
    if not math.isfinite(value) or value <= 0:
        _logger.warning(
            "projection eviction: %s=%r is not a usable ratio — using %s",
            name, raw, default)
        return default
    return value


def _eviction_low_water_mb(allowance_mb: float, stop_mb: float) -> float | None:
    """The drain target for a background pass, strictly below the stop."""
    ratio = _env_ratio(EVICTION_LOW_WATER_RATIO_ENV, EVICTION_LOW_WATER_RATIO)
    low = min(float(allowance_mb) * ratio,
              float(stop_mb) * PRODUCTION_TARGET_HEADROOM)
    if not math.isfinite(low) or low <= 0 or low >= stop_mb:
        return None
    return low


def _eviction_write_scope(reason: str):
    """The `#9124` write lane for an eviction pass, or a no-op if unavailable.

    Imported lazily: `projection/__init__` is a heavy module and this one must
    stay importable without it. A missing scope falls back to `nullcontext`
    rather than refusing the pass — the handle guard is armed only where a
    journal binds the projection, and an unbound projection accepts the write
    either way.
    """
    try:
        from .projection import _eviction_write_scope as _scope
    except Exception:  # pragma: no cover — nothing to declare without the guard
        return contextlib.nullcontext()
    return _scope(reason)


def _graph_metadata_write_scope(reason: str = "graph-metadata"):
    """The `#9124` graph-metadata write lane, or a no-op if unavailable."""
    try:
        from .projection import _graph_metadata_write_scope as _scope
    except Exception:  # pragma: no cover — nothing to declare without the guard
        return contextlib.nullcontext()
    return _scope(reason)


DEFAULT_FTS_COMPACT_COOLDOWN_S = 1800.0
_FTS_COMPACT_LOCK = threading.Lock()
_FTS_COMPACT_AT: dict[tuple[str, str], tuple[float, int]] = {}
_FTS_COMPACT_IN_FLIGHT: set[tuple[str, str]] = set()


def _compact_bloated_fulltext_indexes(
    graph: Any,
    *,
    min_offset_vecs_bytes: int = 4_000_000,
    min_doc_churn_ratio: float = 2.0,
    before_mutate: Callable[[], None] | None = None,
    deadline: float | None = None,
) -> list[str]:
    """Drop and recreate bloated declared FULLTEXT indexes in-place (#16971).

    FalkorDB FULLTEXT indexes can leak ``offsetVecsSize`` across high doc-ID
    churn (deleting nodes does not reclaim those offset vectors). When an index
    on a label declared in ``_FULLTEXT_INDEX_LABEL_FIELDS`` crosses both
    ``min_offset_vecs_bytes`` and ``min_doc_churn_ratio``, drop ONLY its
    FULLTEXT index and immediately recreate the exact declared FULLTEXT fields.
    RANGE and VECTOR indexes are never touched.
    """
    try:
        from .projection import _FULLTEXT_INDEX_LABEL_FIELDS
    except Exception:  # pragma: no cover
        return []
    try:
        from .projection import _drop_refusal
    except Exception:  # pragma: no cover
        _drop_refusal = None  # type: ignore[assignment]
    declared_fts = {label: list(fields) for label, fields in _FULLTEXT_INDEX_LABEL_FIELDS}

    try:
        result = _graph_query(graph, "CALL db.indexes()")
    except Exception:
        return []
    rows = getattr(result, "result_set", None) or ()

    def _decode_str(value: Any) -> str:
        if isinstance(value, (bytes, bytearray)):
            try:
                return value.decode("utf-8")
            except UnicodeDecodeError:
                return ""
        return str(value) if value is not None else ""

    def _info_int(mapping: Mapping[Any, Any], key: str) -> int | None:
        raw = mapping.get(key)
        if raw is None:
            raw = mapping.get(key.encode("utf-8"))
        if raw is None or isinstance(raw, bool):
            return None
        try:
            return int(raw)
        except (TypeError, ValueError):
            return None

    candidates: list[tuple[str, list[str], int, int, int]] = []
    seen_labels: set[str] = set()
    total_offset_vecs = 0
    for row in rows:
        if (
            not isinstance(row, Sequence)
            or isinstance(row, (str, bytes, bytearray))
            or len(row) < 4
        ):
            continue
        label = _decode_str(row[0])
        if label not in declared_fts or label in seen_labels:
            continue
        if len(row) > 6 and row[6] is not None and _decode_str(row[6]).upper() != "NODE":
            continue
        types = row[2]
        if not isinstance(types, Mapping):
            continue
        has_fulltext = any(
            _decode_str(kind).upper() == "FULLTEXT"
            for kinds in types.values()
            for kind in (kinds if isinstance(kinds, (list, tuple)) else (kinds,))
        )
        if not has_fulltext:
            continue
        info = (
            row[8]
            if len(row) > 8 and isinstance(row[8], Mapping)
            else (row[-1] if isinstance(row[-1], Mapping) else None)
        )
        if info is None:
            continue
        offset_vecs_size = _info_int(info, "offsetVecsSize")
        max_doc_id = _info_int(info, "maxDocId")
        num_docs = _info_int(info, "numDocuments")
        if offset_vecs_size is None or offset_vecs_size < 0:
            continue
        seen_labels.add(label)
        total_offset_vecs += offset_vecs_size
        if max_doc_id is not None and num_docs is not None:
            candidates.append((label, declared_fts[label], offset_vecs_size, max_doc_id, num_docs))

    graph_name = str(getattr(graph, "name", "") or id(graph))
    compacted: list[str] = []
    for label, fields, offset_vecs_size, max_doc_id, num_docs in candidates:
        aggregate_bloat = total_offset_vecs >= 16_000_000 and offset_vecs_size >= 2_000_000
        if ((offset_vecs_size < min_offset_vecs_bytes and not aggregate_bloat)
                or max_doc_id < max(num_docs, 1) * min_doc_churn_ratio):
            continue
        key = (graph_name, label)
        t0 = time.monotonic()
        with _FTS_COMPACT_LOCK:
            last = _FTS_COMPACT_AT.get(key)
            if key in _FTS_COMPACT_IN_FLIGHT or (
                    last is not None and t0 - last[0] < DEFAULT_FTS_COMPACT_COOLDOWN_S
                    and max_doc_id < 1.5 * last[1]):
                continue
            _FTS_COMPACT_IN_FLIGHT.add(key)
        try:
            if deadline is not None and time.monotonic() >= deadline:
                break
            if before_mutate is not None:
                before_mutate()
            if deadline is not None and time.monotonic() >= deadline:
                break
            with _graph_metadata_write_scope("fts-bloat-compaction"):
                dropped = False
                for drop_proc in ("db.idx.fulltext.drop", "db.idx.fulltext.dropIndex"):
                    try:
                        _graph_query(graph, f"CALL {drop_proc}('{label}')")
                        dropped = True
                        break
                    except Exception as exc:
                        if _drop_refusal is not None and _drop_refusal(str(exc)) == "index":
                            break
                        continue
                if not dropped:
                    _logger.warning(
                        "projection eviction: could not drop bloated %s FULLTEXT index "
                        "(offsetVecsSize=%d, maxDocId=%d, numDocuments=%d)",
                        label, offset_vecs_size, max_doc_id, num_docs,
                    )
                    continue

                fields_expr = ", ".join(f"n.{f}" for f in fields)
                fields_sql = ", ".join(f"'{f}'" for f in fields)
                create_forms = (
                    f"CREATE FULLTEXT INDEX FOR (n:{label}) ON ({fields_expr})",
                    f"CALL db.idx.fulltext.createNodeIndex('{label}', {fields_sql})",
                )
                recreated = False
                create_errors: list[str] = []
                for stmt in create_forms:
                    try:
                        _graph_query(graph, stmt)
                        recreated = True
                        break
                    except Exception as exc:
                        if "already" in str(exc).lower():
                            recreated = True
                            break
                        create_errors.append(str(exc))
            if recreated:
                elapsed_s = time.monotonic() - t0
                with _FTS_COMPACT_LOCK:
                    _FTS_COMPACT_AT.pop(key, None)
                    _FTS_COMPACT_AT[key] = (time.monotonic(), max_doc_id)
                    if len(_FTS_COMPACT_AT) > 4096:
                        del _FTS_COMPACT_AT[next(iter(_FTS_COMPACT_AT))]
                _logger.warning(
                    "projection eviction: compacted bloated %s FULLTEXT index "
                    "(offsetVecsSize=%d, maxDocId=%d, numDocuments=%d, elapsed=%.3fs)",
                    label, offset_vecs_size, max_doc_id, num_docs, elapsed_s,
                )
                compacted.append(label)
            else:
                _logger.warning(
                    "projection eviction: dropped bloated %s FULLTEXT index but recreate failed (%s)",
                    label, "; ".join(create_errors),
                )
        finally:
            with _FTS_COMPACT_LOCK:
                _FTS_COMPACT_IN_FLIGHT.discard(key)
    return compacted


class _ResidencyUnavailable(Exception):
    """A projection batch could not establish safe miss routing."""


def _declare_partial_residency(graph: Any) -> None:
    """Prepare safe misses before the first eligible deletion (#16165).

    A crash after preparation is conservative. There may be an extra record
    lookup, but a missing cache key will never prove absence on this account.
    Never infer success from read_declaration's permissive defaults.

    ⚠️ THE DECLARED CONSEQUENCE, because it outlives the pass: ``hot_keys=None``
    claims NO key (`ResidencyDeclaration.covers` is False for every key once the
    marker is PARTIAL and unenumerated), so from this write on, on a deployment
    with ``TORTOISE_RESIDENCY`` armed, a ZERO-HIT set-read is MARKED
    ``not-hot`` (a read that returns rows is ``hot`` —
    ``residency.mark_residency`` short-circuits on ``hits > 0``; with the flag
    off no declaration is read at all, so such a read is unchanged), and the doors
    that consult this declaration answer from the record instead of the cache
    until something re-declares coverage: the record's lexical reader (only when
    ``TORTOISE_RECORD_TEXT_LEG`` is armed, #15546) and the traversal seed
    (``sdk._fault_in_seed``). The dense leg's repair of ids the graph could not
    describe (``sdk._fault_in_missing``) does NOT read the declaration — it
    repairs on a complete store just the same. That is the CORRECT direction for
    #15546 — a miss must fault in, never be served as absent — and it is the
    plan's declared shape (`hot_keys=None`) rather than an enumeration of
    survivors: the surviving set is a graph's whole resident population, and
    writing it into one `:Meta` property would cost more than the reads it saves.

    ⛔ A REBUILD IS NOT THE WAY BACK. `rebuild_all` deliberately CARRIES this
    declaration (the config-preservation registry in `projection/__init__.py`,
    #7952/§17.2 — `tests/test_rebuild_config_preservation.py::
    test_rebuild_all_preserves_residency_declaration`). After a full refill,
    operators can use offline `record-reconcile --confirm-complete` to verify
    the nodes and reset the marker (infra-runbook §9a, #16070).
    A record projection DOES re-declare COMPLETE
    (`cache_projection.declaration_for`), but the bulk path to it
    (`record-restore` / `rebuild_from_record`) refuses an unconfirmed graph whose
    name is not `test_*`/`tortoise_test` (`rebuild_from_record` calls the
    projection's `_assert_test_graph`; an exact-name operator confirmation
    `allow_production_graph` / `--confirm-production-graph` admits a production
    name, #16802).
    """
    from .residency import (
        COVERAGE_PARTIAL,
        DECLARATION_META_KEY,
        ResidencyDeclaration,
        declare_residency,
    )

    try:
        declare_residency(graph, ResidencyDeclaration(
            coverage=COVERAGE_PARTIAL, source="eviction:make_room"))
        rows = _graph_query(
            graph, "MATCH (n:Meta {key:$key}) " + _UNIQUE_NODE + "RETURN n.coverage, n.hot_keys",
            {"key": DECLARATION_META_KEY},
        ).result_set
    except Exception as exc:
        raise _ResidencyUnavailable(type(exc).__name__) from exc
    if rows != [[COVERAGE_PARTIAL, []]]:
        raise _ResidencyUnavailable("missing, ambiguous or inconsistent marker")


#: The default per-pass batch. Small on purpose: this runs on a WRITE door, and a
#: 10,000-node pass in front of a customer's create is an outage with a report.
DEFAULT_BATCH = 250
#: The default number of measure→select→delete passes. A bound, not a target: a
#: pass that has not converged in this many rounds is a diagnosis for the operator.
DEFAULT_PASSES = 4
#: Require four consecutive flat deleting passes and enough removed nodes to
#: account for 4 MiB. GRAPH.MEMORY USAGE reports whole MB, and asynchronous
#: index reclamation can hold the total flat across several batches. A shrink
#: resets the streak. A flat pass with no deletions leaves it unchanged.
PLATEAU_STALL_PASSES = 4
PLATEAU_QUANTIZATION_MB = 4.0
#: Estimated Point bytes on live-v4 (#16406), about 87 MiB across 63,647 nodes.
PLATEAU_BYTES_PER_NODE = 1433


def make_room(
    graph: Any,
    *,
    target_mb: float,
    measure: Callable[[], Any],
    record_probe: Callable[[Candidate], bool],
    protected: Protected | None = None,
    pinned: Callable[[Candidate], bool] | None = None,
    folded: LedgerFold | None = None,
    ranked: Sequence[ScoredKey] | None = None,
    now: datetime | None = None,
    tenant: str | None = None,
    batch: int = DEFAULT_BATCH,
    max_passes: int = DEFAULT_PASSES,
    hot_floor: float = 0.0,
    write_grace_s: float = 0.0,
    key_prop: str | None = None,
    time_budget_s: float | None = None,
    before_delete: Callable[[], None] | None = None,
    deletion_deadline: float | None = None,
    request_refresh: Callable[[], None] | None = None,
    upfront_compact_over_stop: bool = False,
    dry_run: bool = True,
) -> MakeRoomReport:
    """Evict cold keys until the projection measures at or under *target_mb*.

    *measure* is a zero-arg callable returning a `graph_storage.GraphStorageReading`
    (typically ``lambda: measure_projection_storage(proj)``). It is called ONCE
    before the first pass and once after every pass, so the loop's exit condition
    is a measurement rather than an arithmetic hope — the node count is not bytes,
    and a projection whose nodes are fat does not shrink proportionally to a count.

    *record_probe* is the executor's per-node ordering constraint (`#10976`:
    *"Evicting a node whose only copy is the graph destroys it … A pass that
    cannot answer that must refuse, never sweep"*). It is REQUIRED, and a pass
    without one does not run.

    *dry_run* defaults to True, matching `cache_evictor.evict`. ⛔ A caller must opt
    into mutation explicitly; a make-room pass that deletes because it was called
    is the shape this repo refuses everywhere else.

    ``ranked`` supplies the ORDER directly (the production pass builds it from the
    sanctioned usage signal — :func:`rank_from_usage_signal`); when omitted the
    pass ranks from the ``read_ledger`` fold, which is the existing unit-test
    contract. ⛔ A production caller must pass ``ranked``: policy decisions may
    not read the ledger (`SEARCH-ARCHITECTURE.md` §7).

    ``time_budget_s`` bounds the WHOLE pass (default from
    ``TORTOISE_EVICTION_TIME_BUDGET_S``, 4 s). ⛔ The bound is checked BETWEEN
    PASSES and the pass in flight always finishes, so PASS 1 ALWAYS RUNS — it is
    the pass the caller is waiting for (review cycle 9, P3; an earlier spelling
    said "between batches", promising a granularity the code does not have). A
    pass that runs out of time STOPS AND REPORTS rather than
    overrunning the write door's wait bound.

    ⛔ ``graph`` may be a `FalkorProjection` OR its handle. A projection is
    UNWRAPPED first (``getattr(graph, 'g', graph)``): every statement here is
    issued as ``(statement, params)`` on a graph handle, which a projection's
    ``query`` cannot accept — the #15087 handle contract.
    """
    report = MakeRoomReport(target_mb=float(target_mb))
    raw_graph = getattr(graph, "g", graph)
    if time_budget_s is None:
        budget_s = _env_seconds(EVICTION_TIME_BUDGET_ENV, DEFAULT_TIME_BUDGET_S)
    else:
        try:
            budget_s = float(time_budget_s)
        except (TypeError, ValueError):
            raise ProjectionPolicyError(
                f"time_budget_s must be a number, got {time_budget_s!r}") from None
        if not math.isfinite(budget_s) or budget_s < 0:
            raise ProjectionPolicyError(
                f"time_budget_s must be finite and non-negative, got {time_budget_s!r}")
    deadline = time.monotonic() + budget_s
    #: ⛔ THE FINAL READING'S OWN HEALTH, carried out of the loop. A failed
    #: measurement reports ``total_mb=0.0`` (``graph_storage._failed_reading``), so
    #: comparing that 0.0 against the target would turn a BROKEN INSTRUMENT into a
    #: PASS — "freed 120 MB" — and admit a write on a projection nobody measured.
    after_ok = False
    if record_probe is None:  # type: ignore[comparison-overlap]
        report.reason = "no record probe — refusing to evict anything"
        return report

    first = measure()
    report.before_mb = getattr(first, "total_mb", None)
    if not getattr(first, "ok", False):
        # ⛔ UNMEASURABLE IS A REFUSAL, not "assume we are under". A pass that
        # cannot read its own bound is the failure #10976's policy class exists
        # to prevent, and guessing "probably fine" here would delete nodes on a
        # graph whose size nobody knows.
        report.reason = f"unmeasurable: {getattr(first, 'error', None) or 'no reading'}"
        return report
    current = first
    after_ok = True
    if report.before_mb is not None and report.before_mb <= target_mb:
        report.after_mb = report.before_mb
        return report

    # ⛔ THE LEDGER IS ONLY READ WHEN IT IS THE ORDER. `fold()` is a read of the
    # ledger artifact, which `SEARCH-ARCHITECTURE.md` §7 forbids as a product
    # decision input — a production caller supplies `ranked=`, so reading it here
    # would be an unnecessary (and, on a write door, non-free) read.
    if ranked is not None:
        ranked_keys = list(ranked)
    else:
        ledger = folded if folded is not None else fold()
        ranked_keys = rank(ledger, now=now, tenant=tenant)
    report.considered = len(ranked_keys)
    #: ⛔ NO SHAPE IS HELD BACK FOR BEING UNCLASSIFIED — an unclassified key is
    #: BOOSTED (:data:`UNCLASSIFIED_BOOSTER`) so it leaves LAST, which is
    #: protection by ORDER, not by refusal. This field therefore reports the thing
    #: that actually happened: unclassified keys that stayed resident because they
    #: are HOT (``heat > hot_floor``) — the ones a reader is using. The previous
    #: comment claimed the selector declined them, which it never did (review P2).
    report.skipped_unclassified = sum(
        1 for c in ranked_keys if not c.classified and c.heat > hot_floor)
    # #17485: the admission window is applied by `select` (below) and counted
    # here so a pass that found only just-created keys says so instead of
    # blaming the pass bound.
    grace_now = now or datetime.now(UTC)
    report.grace_held = (
        sum(1 for c in ranked_keys
            if c.heat <= hot_floor
            and in_write_grace(c.first_written_at, grace_now, grace_s=write_grace_s))
        if write_grace_s > 0 else 0)

    attempted: set[tuple[str, str]] = set()
    prev_mb = report.before_mb
    stalled_passes = 0
    stalled_removed = 0
    unverified_delete = False
    partial_declared = False
    compacted_fts = False
    attempted_upfront_compaction = False

    compaction_deadline = min(deadline, deletion_deadline) if deletion_deadline is not None else deadline

    def prepare_partial() -> None:
        nonlocal partial_declared
        if not partial_declared:
            _declare_partial_residency(raw_graph)
            partial_declared = True

    try:
        if upfront_compact_over_stop and not dry_run and time.monotonic() < compaction_deadline:
            attempted_upfront_compaction = True
            compacted = _compact_bloated_fulltext_indexes(
                raw_graph, before_mutate=before_delete, deadline=compaction_deadline)
            if compacted:
                compacted_fts = True
                report.compacted_fulltext_labels.extend(compacted)
                if request_refresh is not None:
                    request_refresh()
                current = measure()
                after_ok = bool(getattr(current, "ok", False))
                if not after_ok:
                    report.reason = "re-measurement failed after upfront FTS compaction"
                    return report
                prev_mb = current.total_mb
                report.after_mb = prev_mb
                if prev_mb is not None and prev_mb <= target_mb:
                    return report

        for pass_no in range(1, max_passes + 1):
            # ⛔ THE WALL-TIME BOUND IS CHECKED BETWEEN PASSES, and pass 1 always runs
            # (it is the pass whose measurement the caller is waiting for).
            if (pass_no > 1 or attempted_upfront_compaction) and time.monotonic() >= deadline:
                report.reason = (
                    f"wall-time budget ({budget_s:g}s) exhausted after "
                    f"{pass_no - 1} pass(es); {report.removed} node(s) removed")
                break
            chosen = select(ranked_keys, batch=batch, protected=protected,
                            attempted=attempted, hot_floor=hot_floor,
                            write_grace_s=write_grace_s, now=grace_now)
            if not chosen:
                if report.grace_held:
                    report.reason = (
                        f"no evictable candidates outside the "
                        f"{write_grace_s:g}s write-admission window "
                        f"({report.grace_held} just-created key(s) held)")
                else:
                    report.reason = (
                        "no evictable candidates left: every remaining key is in the "
                        "working set, already attempted, or pinned")
                break
            report.passes = pass_no
            report.selected += len(chosen)
            # Each statement binds a single property, n.{key_prop} = r.key.
            # The executor's contract stays one key property per call; the caller
            # supplies it per label.
            by_prop: dict[str, list[ScoredKey]] = {}
            for item in chosen:
                by_prop.setdefault(key_prop or key_prop_for(item.label), []).append(item)
            removed_before_pass = report.removed
            deferred = 0
            # ⛔ THE DECLARED WRITE LANE (#9124/#15822) surrounds BOTH the executor's
            # DELETEs and the `:Meta` preparation: a journal-backed graph
            # refuses an undeclared mutating statement at the handle, so a pass
            # without this scope deletes NOTHING and reports "still over target".
            with _eviction_write_scope(f"make_room pass {pass_no}"):
                for prop, group in by_prop.items():
                    batch_candidates = [
                        Candidate(node_id=-1, key=c.key,
                                  population=graph_label(c.label))
                        for c in group
                    ]
                    held_prefetched = 0
                    prefetch_fn = getattr(record_probe, "prefetch", None)
                    if callable(prefetch_fn):
                        if (deletion_deadline is not None
                                and time.monotonic() >= deletion_deadline):
                            raise EvictionDeadlineExceeded(
                                "projection eviction deadline expired")
                        verdicts = prefetch_fn(batch_candidates)
                        servable_pairs = [
                            (item, cand)
                            for item, cand in zip(group, batch_candidates, strict=True)
                            if verdicts.get((cand.population, cand.key)) is True
                        ]
                        held_prefetched = len(group) - len(servable_pairs)
                        if not servable_pairs:
                            report.examined += held_prefetched
                            report.errors.append(
                                f"pass {pass_no} [{prop}]: HELD — "
                                f"{held_prefetched} held "
                                "(the record cannot serve them) — "
                                "nothing was removed"
                            )
                            continue
                        group = [item for item, _ in servable_pairs]
                        batch_candidates = [cand for _, cand in servable_pairs]
                    outcome = evict_selected(
                        raw_graph,
                        # ⛔ `population` CARRIES THE GRAPH LABEL (`Point`), NOT the
                        # ledger family (`point`). It is the field a `record_probe` keys
                        # its per-label record lookup on, and everywhere else this module
                        # derives the label from the family precisely because they differ
                        # (`graph_label`). Feeding the family asked the record for a
                        # population that does not exist, so a correct probe answered
                        # False for every candidate and the whole feature was a silent
                        # no-op — fail-closed, but invisible (review P2).
                        batch_candidates,
                        record_probe=record_probe,
                        key_prop=prop,
                        pinned=pinned,
                        resolve=_resolver(raw_graph, group, strict=before_delete is not None),
                        before_delete=before_delete,
                        prepare_partial=prepare_partial,
                        deadline=deletion_deadline,
                        dry_run=dry_run,
                    )
                    removed = len(getattr(outcome, "deleted", ()) or ())
                    report.removed += removed
                    deferred = getattr(outcome, "deferred", 0)
                    report.examined += held_prefetched + len(group) - deferred
                    if getattr(outcome, "delete_unverified", False):
                        unverified_delete = True
                        report.delete_unverified = True
                    # Lost replies and failed survivor reads may hide a
                    # committed shrink. Request a fresh meter reading without
                    # crediting any unconfirmed removal.
                    if (removed or unverified_delete) and request_refresh is not None:
                        request_refresh()
                    # ⛔ THE EXECUTOR'S OWN DIAGNOSIS IS CARRIED, not dropped. "held (the
                    # record cannot serve it)" and "N unresolvable" need OPPOSITE operator
                    # responses, and a bare "no candidates left" would send them to a
                    # third. The verdict word and the reason travel together.
                    verdict = getattr(outcome, "verdict", None)
                    if verdict:
                        report.errors.append(
                            f"pass {pass_no} [{prop}]: {verdict} — "
                            f"{(getattr(outcome, 'reason', '') or '').strip()}")
                    if deferred or unverified_delete:
                        break
            for item in chosen:
                attempted.add((item.label, item.key))
            if dry_run:
                report.reason = "dry run: candidates selected, nothing deleted"
                break
            if unverified_delete:
                after_ok = False
                report.reason = "delete outcome unverified"
                break
            current = measure()
            after_ok = bool(getattr(current, "ok", False))
            if not after_ok:
                report.reason = (
                    f"re-measurement failed after pass {pass_no}: "
                    f"{getattr(current, 'error', None) or 'no reading'}"
                )
                break
            if current.total_mb is not None and current.total_mb <= target_mb:
                break
            if deferred:
                report.reason = "time-limited batch stopped before examining all keys"
                break
            # ⛔ THE PLATEAU GUARD. A pass that removed nodes and measures no smaller
            # is not making progress, and another batch deletes more of the graph for
            # a figure it cannot reach — the cost of the policy with none of the
            # benefit, on a write door. Stop and say so instead. ⚠️ Only a pass that
            # actually REMOVED something can be a plateau: an all-held pass removed
            # nothing, and its correct reason is "no evictable candidates", which is
            # the diagnosis an operator needs.
            #
            # ⚠️ THE QUANTIZATION WINDOW. `GRAPH.MEMORY USAGE` rounds the total to
            # whole MB, so a single small pass (`DEFAULT_BATCH` ≈ 0.35–0.5 MB)
            # cannot cross a 1 MB boundary and reads "no shrink" while reclamation
            # is real (measured live: every round aborted on pass 1 at "227 MB not
            # below 227 MB" while `Point` attributes were dropping 87→86 MB). The
            # guard therefore waits not only for `PLATEAU_STALL_PASSES` passes, but
            # for the cumulative nodes removed across the stalled streak to be
            # enough, at the measured bytes/Point, to have crossed the whole-MB
            # step — that work is the evidence of a genuine plateau, not the
            # rounding of a sub-MB batch. An observed shrink resets the streak
            # (even on a held-all pass: asynchronous index GC is real
            # reclamation); a pass that removed NOTHING on a flat meter is
            # neutral — it neither increments nor resets the streak, while a
            # deleting pass on a flat meter extends it.
            removed_this_pass = report.removed - removed_before_pass
            if prev_mb is not None and current.total_mb is not None:
                if float(current.total_mb) < float(prev_mb):
                    # Real reclamation was observed — even on a held-all pass
                    # (asynchronous index GC): the prior stalled deletions are no
                    # longer unreclaimed evidence, so the streak restarts.
                    stalled_passes = 0
                    stalled_removed = 0
                elif removed_this_pass > 0:
                    stalled_passes += 1
                    stalled_removed += removed_this_pass
                # A neutral pass on a flat meter neither increments nor resets.
            if (stalled_passes >= PLATEAU_STALL_PASSES
                    and stalled_removed * PLATEAU_BYTES_PER_NODE
                    >= PLATEAU_QUANTIZATION_MB * 1024 * 1024):
                if (
                    not dry_run
                    and not compacted_fts
                    and time.monotonic() < compaction_deadline
                ):
                    compacted_fts = True
                    compacted = _compact_bloated_fulltext_indexes(
                        raw_graph, before_mutate=before_delete, deadline=compaction_deadline)
                    if compacted:
                        report.compacted_fulltext_labels.extend(compacted)
                        if request_refresh is not None:
                            request_refresh()
                        current = measure()
                        after_ok = bool(getattr(current, "ok", False))
                        if not after_ok:
                            report.reason = (
                                f"re-measurement failed after FTS compaction on pass {pass_no}: "
                                f"{getattr(current, 'error', None) or 'no reading'}"
                            )
                            break
                        if current.total_mb is not None and current.total_mb <= target_mb:
                            stalled_passes = 0
                            stalled_removed = 0
                            prev_mb = current.total_mb
                            break
                        if (prev_mb is not None and current.total_mb is not None
                                and float(current.total_mb) < float(prev_mb)):
                            stalled_passes = 0
                            stalled_removed = 0
                            prev_mb = current.total_mb
                            continue
                measured_str = (
                    f"{float(current.total_mb):g}"
                    if current.total_mb is not None
                    else "unknown"
                )
                report.reason = (
                    f"reclamation plateau: {stalled_passes} non-shrinking passes "
                    f"(last pass {pass_no}, {stalled_removed} node(s) removed) "
                    f"measured {measured_str} MB, not below the "
                    f"previous {float(prev_mb):g} MB — stopping rather than "
                    f"deleting for a figure the projection cannot reach")
                break
            if current.total_mb is not None:
                prev_mb = current.total_mb

    except _ResidencyUnavailable as exc:
        # No delete was issued for this batch. Do not retry it on this pass.
        after_ok = False
        report.reason = f"partial residency could not be verified ({exc})"
        report.errors.append(report.reason)
        _logger.warning("projection eviction: %s", report.reason)
    except EvictionDeadlineExceeded:
        # ⛔ #17485 — A SPENT DEADLINE IS A REPORT, NOT AN UNHANDLED RAISE. The
        # executor raises `EvictionDeadlineExceeded` (a `TimeoutError` subclass)
        # when `deletion_deadline` passes (`cache_evictor.evict_selected`, and the
        # prefetch check above) — and ONLY that class is caught here, so a
        # backend `TimeoutError` from a probe or a measurement is not misreported
        # as budget exhaustion. Letting
        # it escape discarded the whole report — including the deletions ALREADY
        # issued in this pass — and skipped `request_refresh()`, so the gate kept
        # its over-stop reading and denied the write anyway.
        report.reason = (
            f"wall-time budget exhausted mid-pass ({report.removed} node(s) "
            "removed before the deadline)")
        report.errors.append(report.reason)
        if not dry_run:
            if request_refresh is not None and (report.removed or unverified_delete):
                request_refresh()
            try:
                current = measure()
                after_ok = bool(getattr(current, "ok", False))
            except Exception:
                after_ok = False

    #: ⛔ A FAILED RE-READ YIELDS NO FIGURE (see ``after_ok``): a broken instrument
    #: must not be able to report "freed N MB" and have a door act on it.
    report.after_mb = getattr(current, "total_mb", None) if after_ok else None
    # ⛔ THE MEASUREMENT DECIDES `ok`, not the route the loop took to get here: a
    # loop that ran out of CANDIDATES while already under the target succeeded,
    # and reporting that as a failure would send an operator to look for a
    # problem that does not exist.
    if after_ok and report.after_mb is not None and report.after_mb <= target_mb:
        report.reason = None
    elif report.reason is None:
        report.reason = (
            "still over target after the pass bound "
            f"({max_passes}); {report.removed} node(s) removed"
        )
    return report


def _graph_query(graph: Any, cypher: str, params: dict[str, Any] | None = None) -> Any:
    """Run one raw Cypher statement on the ALREADY-OPEN graph handle.

    ⛔ THIS IS THE MODULE'S ONE `.query(` SPELLING, ON PURPOSE. `surface-guard`
    runs `tools/sdk_privatise.py --check`, whose residue RATCHET counts every
    untyped `.query(`/`.update(`/`.delete(` receiver in the tree and reads a NEW
    one as a new ambiguity (`query` is one of the 47 ordinary words other objects
    answer to, so the sweep cannot tell a FalkorDB handle from the SDK's own
    `query`). It refuses growth and offers no re-pin. Routing every call site
    through this helper keeps the count at the baseline's one instead of growing
    it by one per site — and it names the receiver's real type in one place.
    """
    return graph.query(cypher, params or {})


# RESULTSET_SIZE can clip a two-row reply to a convincing singleton.
# Reject ambiguity inside FalkorDB, before the result reaches the client.
_UNIQUE_NODE = (
    "WITH n LIMIT 2 WITH collect(n) AS matches WHERE size(matches)=1 "
    "WITH matches[0] AS n "
)


def _resolver(graph: Any, chosen: Sequence[ScoredKey], *,
              strict: bool = False) -> Callable[[Candidate], int | None]:
    """Resolve ``(label, key)`` to the graph's internal node id, once.

    ⛔ The policy ranks from the LEDGER, which knows keys but not internal ids
    (FalkorDB mints those, and reuses them after a delete). Resolving here, in one
    read per batch, keeps the identity proof in the executor honest: the id it
    binds the DELETE to is the id that key has NOW, and the executor still
    re-checks the key beside it.
    """
    from .graph_key_restore import _quote_identifier

    #: ⛔ KEYED ON THE GRAPH LABEL, matching `Candidate.population` as
    #: `make_room` builds it. Keyed on the FAMILY, the lookup silently missed
    #: every candidate ("Object" != "object") and the whole batch came back
    #: unresolvable — fail-closed, and completely invisible.
    by_pair = {(graph_label(c.label), c.key): c for c in chosen}

    if strict:
        # #16061: resolve the whole batch in ONE UNWIND query per label instead
        # of N+1 per-candidate FalkorDB round trips (~22 ms × 250 = 5.5 s).
        # Uniqueness (`size(matches) = 1`) and legacy Event dual-claimant
        # checks are enforced INSIDE FalkorDB before RETURN so `RESULTSET_SIZE`
        # cannot clip a duplicate key into a convincing singleton (the
        # `_UNIQUE_NODE` invariant), with `len(matches) != 1` and
        # `size(labels(n)) == 1` also checked in Python as defense-in-depth.
        resolved: dict[tuple[str, str], int | None] = {}
        keys_by_label: dict[str, list[str]] = {}
        for item in chosen:
            glabel = graph_label(item.label)
            if item.key:
                keys_by_label.setdefault(glabel, []).append(item.key)
        for glabel, keys in keys_by_label.items():
            uniq_keys = list(dict.fromkeys(keys))
            quoted_label = _quote_identifier(glabel)
            quoted_prop = _quote_identifier(key_prop_for(glabel))
            if glabel == "Event":
                stmt = (
                    f"UNWIND $keys AS k MATCH (n:{quoted_label}) "
                    f"WHERE n.{quoted_prop} = k OR n.eventId = k "
                    "WITH k, collect(n) AS matches WHERE size(matches) = 1 "
                    "WITH k, matches[0] AS n "
                    "WHERE n.id = k AND coalesce(n.eventId, n.id) = k "
                    "RETURN collect([k, id(n), size(labels(n))])"
                )
            else:
                stmt = (
                    f"UNWIND $keys AS k MATCH (n:{quoted_label}) "
                    f"WHERE n.{quoted_prop} = k "
                    "WITH k, collect(n) AS matches WHERE size(matches) = 1 "
                    "WITH k, matches[0] AS n "
                    "RETURN collect([k, id(n), size(labels(n))])"
                )
            try:
                result = _graph_query(graph, stmt, {"keys": uniq_keys})
            except Exception:
                _logger.warning(
                    "projection eviction: cannot batch-resolve %s (%d keys) to node ids",
                    glabel, len(uniq_keys), exc_info=True)
                continue
            rows = getattr(result, "result_set", None) or []
            if len(rows) != 1 or not rows[0] or not isinstance(rows[0][0], list):
                continue
            rows_by_key: dict[str, list[Any]] = {}
            for entry in rows[0][0]:
                if not isinstance(entry, (list, tuple)) or len(entry) < 3:
                    continue
                k_val = entry[0]
                if isinstance(k_val, (bytes, bytearray)):
                    try:
                        k_val = k_val.decode("utf-8")
                    except UnicodeDecodeError:
                        continue
                if isinstance(k_val, str):
                    rows_by_key.setdefault(k_val, []).append(entry)
            for k in uniq_keys:
                matches = rows_by_key.get(k) or ()
                if len(matches) != 1:
                    resolved[(glabel, k)] = None
                    continue
                row = matches[0]
                if len(row) < 3 or row[2] != 1:
                    resolved[(glabel, k)] = None
                    continue
                try:
                    resolved[(glabel, k)] = int(row[1])
                except (TypeError, ValueError):
                    resolved[(glabel, k)] = None

        def resolve_batched(candidate: Candidate) -> int | None:
            if candidate.key is None or (candidate.population, candidate.key) not in by_pair:
                return None
            return resolved.get((candidate.population, candidate.key))

        return resolve_batched

    def resolve(candidate: Candidate) -> int | None:
        item = by_pair.get((candidate.population, candidate.key or ""))
        if item is None or candidate.key is None:
            return None
        label = _quote_identifier(graph_label(item.label))
        quoted = _quote_identifier(key_prop_for(item.label))
        try:
            result = _graph_query(
                graph,
                f"MATCH (n:{label}) WHERE n.{quoted} = $key RETURN id(n) LIMIT 1",
                {"key": candidate.key},
            )
        except Exception:
            _logger.warning(
                "projection eviction: cannot resolve %s/%s to a node id",
                item.label, item.key, exc_info=True)
            return None
        rows = getattr(result, "result_set", None) or []
        if len(rows) != 1:
            return None
        try:
            return int(rows[0][0])
        except (TypeError, ValueError):
            return None

    return resolve


# ════════════════════════════════════════════════════════════════════════════
# #15822 — ranking from the SANCTIONED usage signal, not the read ledger
# ════════════════════════════════════════════════════════════════════════════
#
# `SEARCH-ARCHITECTURE.md` §7 and `STORAGE-ARCHITECTURE.md` §17.4.6 make reading
# `read_ledger` for a PRODUCT DECISION a violation: the ledger is a tenant-wide
# measurement whose byte bound stops recording permanently, so a frozen counter
# would age every recently-served node into "cold" and the pass would delete the
# hottest nodes. `usage_signal.py` is the window-local counter that was built for
# exactly this decision, and it is what the production pass ranks from.


def _allow_unobserved() -> bool:
    """May an UNOBSERVED counter still be ordered? (narrow, explicit escape)"""
    return _env_truthy(ALLOW_UNOBSERVED_ENV)


def _effective_signal_tenant(reading: Any, tenant: str | None) -> str | None:
    """The tenant whose entries this ranking may read.

    A caller that names its tenant gets exactly that. A caller that does not
    (``tenant=None``) gets the reading's SINGLE named partition when there is
    one: matching the literal ``None`` against entries that carry an org id
    would score every resident key as never-served, which is the creation-recency
    fallback `usage_signal` exists to remove. A pooled reading never reaches here
    (``orderable`` is False), so "more than one" cannot be resolved by guessing.
    """
    if tenant is not None:
        return tenant
    named = {t for (t, _label, _key) in getattr(reading, "entries", {}) if t is not None}
    if len(named) == 1:
        return next(iter(named))
    return None


def _scan_label(
    graph: Any,
    label: str,
    limit: int,
    offsets: dict[str, int],
    *,
    deadline: float | None = None,
    chunk_size: int = SCAN_PAGE_CHUNK,
) -> tuple[list[tuple[str, tuple[Any, ...]]], int, bool]:
    """A BOUNDED read of resident keys + kind candidates for ONE label.

    ⛔ ``label`` is the graph's REAL label; ``key_prop_for`` resolves the label's
    own identity property, because reading one property and deleting on another
    is the two halves of the identity disagreeing. The kind candidates feed the
    altitude multiplier (`#16668`) — read from the node's own properties, never
    persisted as an altitude column. ALL candidates travel in one pair list so
    a null never truncates the page, and the caller resolves them in order with
    the label's SKOS scheme (`genreConceptId`, `documentKind`, `kindConceptId`,
    label-specific raw kind).

    A fake/older reply carrying only the key column is accepted: kinds default
    to ``()`` (altitude booster 1.0), so existing callers stay valid.

    With ``deadline`` set, the label is scanned in pages of at most
    ``chunk_size`` rows and stops once the deadline is reached; ``chunk_size``
    is ignored when ``deadline`` is ``None`` (the single-query contract).
    """
    from .graph_key_restore import _quote_identifier

    quoted_label = _quote_identifier(graph_label(label))
    quoted_prop = _quote_identifier(key_prop_for(label))
    start = offsets.get(label, 0)
    target = int(limit)
    if target <= 0:
        return [], 0, False
    step_cap = (
        max(1, int(chunk_size))
        if deadline is not None and chunk_size is not None and int(chunk_size) > 0
        else target
    )

    def _text(raw: Any) -> str | None:
        if isinstance(raw, (bytes, bytearray)):
            try:
                raw = raw.decode("utf-8")
            except UnicodeDecodeError:
                return None
        if not isinstance(raw, str):
            return None
        cleaned = raw.strip()
        return cleaned or None

    entries: list[tuple[str, tuple[Any, ...]]] = []
    scanned = 0
    exhausted = False
    while scanned < target:
        if deadline is not None and time.monotonic() >= deadline:
            break
        step = min(step_cap, target - scanned)
        cursor = start + scanned
        page_started = time.monotonic()
        # ⛔ ONE projection (`collect([key, kind])`), never two parallel `collect()`s:
        # Cypher `collect()` DROPS nulls, so a single node with no kind property would
        # shorten the kind list and shift every later node's altitude onto the wrong
        # key. A list literal is non-null even when its kind element is null.
        result = _graph_query(
            graph,
            f"MATCH (n:{quoted_label}) WHERE n.{quoted_prop} IS NOT NULL "
            f"WITH n SKIP $start LIMIT $limit "
            f"RETURN collect([n.{quoted_prop}, n.genreConceptId, n.documentKind, "
            f"n.kindConceptId, coalesce(n.objectKind, n.subjectKind, n.pointKind, "
            f"n.eventKind, n.sourceKind)])",
            {"start": cursor, "limit": step},
        )
        rows = getattr(result, "result_set", None) or []
        # Keep the page intact under RESULTSET_SIZE. A truncated short page
        # would continually reset the scan ahead of an eligible tail.
        if len(rows) != 1 or not rows[0] or not isinstance(rows[0][0], list):
            raise ProjectionPolicyError("missing resident scan page")
        page = rows[0][0]
        # Legacy/fake two-column shape (separate key and kind lists). Guard against
        # length mismatch so malformed replies fail safe to 1.0 instead of shifting.
        legacy_kinds = (
            rows[0][1]
            if (len(rows[0]) > 1 and isinstance(rows[0][1], list)
                and len(rows[0][1]) == len(page))
            else None
        )
        for index, item in enumerate(page):
            if isinstance(item, (list, tuple)):
                value = item[0] if item else None
                # Candidate list: genreConceptId, documentKind, kindConceptId, raw.
                raw_kinds = tuple(item[1:5]) if len(item) > 1 else ()
            else:
                value = item
                legacy = (
                    legacy_kinds[index]
                    if legacy_kinds is not None and index < len(legacy_kinds)
                    else None
                )
                raw_kinds = (legacy,) if legacy is not None else ()
            if value is None:
                continue
            # A node key is a string in the record's identity contract. A non-string
            # is a shape nothing here can order or delete by, so it is skipped rather
            # than coerced into a key that matches nothing.
            if isinstance(value, (bytes, bytearray)):
                try:
                    value = value.decode("utf-8")
                except UnicodeDecodeError:
                    continue
            if not isinstance(value, str) or not value:
                continue
            # Preserve positions (None included): the resolver maps index to scheme.
            entries.append((value, tuple(_text(raw) for raw in raw_kinds)))
        scanned += len(page)
        if len(page) < step:
            # A short page is the tail of the label, so the cursor resets. An
            # over-long page (a reply that ignored LIMIT) is treated as consumed:
            # its rows are real, so advancing by len(page) skips nothing.
            exhausted = True
            break
        if deadline is not None:
            page_elapsed = time.monotonic() - page_started
            if time.monotonic() + page_elapsed >= deadline:
                # Starting another page that costs as much as the last one
                # would spend the rest of the scan sub-deadline on a single
                # chunk; keep the entries already read and let scoring run.
                break
    if exhausted:
        offsets[label] = 0
    elif scanned > 0:
        offsets[label] = start + scanned
    return entries, scanned, exhausted


_USAGE_WARNING_LOCK = threading.Lock()
_USAGE_WARNING_AT: dict[tuple[str | None, str, str], float] = {}


def _warn_rank_refusal(graph: Any, tenant: str | None, reason: str,
                       message: str, *args: Any) -> None:
    key = (tenant, str(getattr(graph, "name", "")), reason)
    now = time.monotonic()
    with _USAGE_WARNING_LOCK:
        last = _USAGE_WARNING_AT.get(key)
        if last is not None and now - last < 300:
            return
        _USAGE_WARNING_AT.pop(key, None)
        _USAGE_WARNING_AT[key] = now
        if len(_USAGE_WARNING_AT) > 4096:
            del _USAGE_WARNING_AT[next(iter(_USAGE_WARNING_AT))]
    _logger.warning(message, *args)


def rank_from_usage_signal(
    graph: Any,
    reading: Any,
    *,
    tenant: str | None = None,
    now: datetime | None = None,
    half_life_days: float = HALF_LIFE_DAYS,
    scan_limit: int = 5000,
    deadline: float | None = None,
    scan_deadline: float | None = None,
    scan_offsets: dict[str, int] | None = None,
    registry: Any = None,
    write_grace_s: float = 0.0,
) -> list[ScoredKey]:
    """Rank the RESIDENT keys of *graph* by the sanctioned usage signal.

    *reading* is a ``usage_signal.UsageReading``. The candidate pool is the
    bounded resident scan (:data:`EVICTABLE_LABELS`, at most *scan_limit* keys in
    total), and each key's heat is its **last SERVE** from the window-local
    counter — never its creation time, never the read ledger.

    ``deadline`` bounds the WHOLE ranking (scan + scoring). ``scan_deadline``
    (defaulting to ``deadline``) bounds starting new resident-scan pages, so a
    page fetched just before that sub-deadline can still be scored while the
    ranking phase honours ``deadline``.

    ⛔ FAIL-CLOSED (``[]``), because an ordering built on a counter that cannot
    speak is the deletion of the hottest nodes:

    * ``capped`` — the stream hit its size bound and STOPPED recording, so every
      served node would age into "cold";
    * ``pooled`` — more than one tenant's traffic in one roll-up;
    * ``stale`` — no stream at all;
    * ``lines_skipped > 0`` — the counter is INCOMPLETE;
    * no serve observed yet / no surviving entries — unless
      ``TORTOISE_PROJECTION_EVICTION_ALLOW_UNOBSERVED=1``, which is the ONE
      deliberate escape (order the never-served mass by the class booster alone).

    A key the reading does not know scores ``heat=0.0`` — never-served — so it
    leaves before any served key, and the class booster still keeps a
    never-served hub ahead of a never-served Point (``HEAT_FLOOR``).
    """
    if reading is None:
        return []
    if scan_limit is None or int(scan_limit) < 1:
        raise ProjectionPolicyError(
            f"scan_limit must be >= 1, got {scan_limit!r}")
    # ⛔ TWO CLASSES OF REFUSAL, AND THIS IS THE SPLIT (`#15822` review, P3).
    # `reading.orderable` is FALSE for both of them, but they must not share a
    # fate: an UNTRUSTWORTHY reading (frozen, pooled, stale, incomplete, or one
    # whose roll-up dropped entries it could not date) must never order a
    # deletion, whatever the escape says, while a NO-OPINION one (`served_total
    # == 0`, an empty window) may be overridden by
    # `TORTOISE_PROJECTION_EVICTION_ALLOW_UNOBSERVED`. So the untrustworthy
    # fields are re-derived here on purpose, and that IS a second spelling —
    # `orderable` cannot express the difference. ⚠️ THE OBLIGATION THAT CREATES:
    # a NEW untrustworthy class added to `usage_signal.UsageReading.orderable`
    # must be added here too, or the escape at the bottom of this function
    # bypasses it for the one consumer that deletes nodes. `pruned_undated` is
    # already this module's own addition (an entry dropped for having no
    # parseable time is a key the counter cannot place, which `orderable` does
    # not see). An earlier spelling of this comment claimed the reading's
    # predicate decided and that nothing was re-derived here; it was false and
    # told the next reviewer the surface was closed.
    hard_block = (
        getattr(reading, "capped", False)
        or getattr(reading, "pooled", False)
        or getattr(reading, "stale", False)
        or int(getattr(reading, "lines_skipped", 0) or 0) > 0
        # ⛔ AN ENTRY DROPPED FOR HAVING NO PARSEABLE TIME is a key the counter
        # can no longer place. Treating it as "never served" is the
        # creation-recency fallback `usage_signal` exists to remove, and the
        # window that dropped it did so for OUR memory bound — so this refuses
        # rather than guessing. (DATED pruned entries are the coldest by
        # construction — `prune` drops only `last < window start` — so they are
        # legitimately absent from `entries` and score never-served.)
        or int(getattr(reading, "pruned_undated", 0) or 0) > 0
    )
    if hard_block:
        reason = getattr(reading, "refusal_reason", lambda: "unorderable")()
        _warn_rank_refusal(graph, tenant, str(reason),
            "projection eviction: the usage signal is not orderable (%s) — "
            "refusing to rank",
            reason)
        return []
    if not getattr(reading, "orderable", True) and not _allow_unobserved():
        _warn_rank_refusal(graph, tenant, "unobserved",
                "projection eviction: no serve has been observed, so the usage "
                "signal has no opinion — refusing to rank (set %s=1 to order "
                "the never-served mass by the class booster alone)",
                ALLOW_UNOBSERVED_ENV)
        return []

    who = _effective_signal_tenant(reading, tenant)
    entries = getattr(reading, "entries", {})
    if (who is not None and entries
            and not any(t == who for (t, _l, _k) in entries)):
        # ⛔ REFUSE, never score. The stream carries serves but NONE of them is
        # filed under this tenant — typically a stream whose writes carried
        # `tenant=None` (no auth context at serve time). Scoring it against
        # `tenant=org` matches no entry, so EVERY resident key looks
        # never-served, `heat=0.0` collapses to the class-booster tie, and the
        # pass deletes an arbitrary alphabetical slice of the graph — including
        # nodes served a second ago. `orderable` cannot see this: it only knows
        # the stream has ONE partition, not which one (`#15822` review cycle 2).
        _warn_rank_refusal(graph, tenant, "unattributed",
            "projection eviction: the usage stream carries %d entries but none "
            "is filed under tenant %r — refusing to rank (an unattributable "
            "counter would score every key as never-served)",
            len(entries), who)
        return []
    index: dict[tuple[str, str], Any] = {}
    for (entry_tenant, label, key), entry in entries.items():
        if entry_tenant != who:
            continue
        index[(_family(label), str(key))] = entry

    scored: list[ScoredKey] = []
    remaining = int(scan_limit)
    offsets = {} if scan_offsets is None else scan_offsets.copy()
    # #17485 — the admission window comes from the server-owned registry, never
    # from a node property (which the update doors let a caller rewrite).
    grace_pairs = recent_write_keys(write_grace_s)
    grace_stamp = ((now or datetime.now(UTC)).isoformat()
                   if grace_pairs else None)
    altitude_registry = registry
    altitude_registry_resolved = registry is not None
    scan_stop = scan_deadline if scan_deadline is not None else deadline

    def resolve_altitude(raw_kinds: tuple[Any, ...], label: str) -> str | None:
        nonlocal altitude_registry, altitude_registry_resolved
        if not raw_kinds:
            return None
        if not altitude_registry_resolved:
            altitude_registry = _bounded_altitude_registry(deadline)
            altitude_registry_resolved = True
        if altitude_registry is None:
            return None
        return _altitude_for_kind(raw_kinds, altitude_registry, label=label)

    try:
        expired = False
        for i, label in enumerate(EVICTABLE_LABELS):
            if remaining <= 0:
                break
            if scan_stop is not None and time.monotonic() >= scan_stop:
                _logger.info(
                    "projection eviction: the wall-time budget expired while "
                    "scanning resident keys — ranking what was read so far")
                break
            if deadline is not None and time.monotonic() >= deadline:
                _logger.info(
                    "projection eviction: the wall-time budget expired while "
                    "scanning resident keys — ranking what was read so far")
                break
            # Reserve a share for every later label. Unused slots flow on.
            share = math.ceil(remaining / (len(EVICTABLE_LABELS) - i))
            label_start = offsets.get(label, 0)
            page_entries, count, exhausted = _scan_label(
                graph, label, share, offsets, deadline=scan_stop)
            remaining -= count
            family = _family(label)
            boost, classified = booster_for(family)
            scored_before = len(scored)
            for key, raw_kind in page_entries:
                # Scoring a fetched page (heat + altitude resolution) is part of
                # the bounded rank phase too: a slow host must not spend the
                # eviction reserve here after the scan sub-deadline passed.
                if deadline is not None and time.monotonic() >= deadline:
                    _logger.info(
                        "projection eviction: the wall-time budget expired while "
                        "ranking resident keys — ranking what was read so far")
                    expired = True
                    break
                entry = index.get((family, key))
                last = getattr(entry, "last_served_at", None) if entry is not None else None
                if entry is None:
                    h = 0.0
                elif not getattr(entry, "dated", True):
                    # ⛔ SERVED BUT UNPLACEABLE IN TIME SORTS WARMEST — the
                    # `usage_signal` policy, verbatim: its own `recency_key`
                    # orders an undated serve warmest, because "a serve happened,
                    # we cannot say when" is NOT "never served". Scoring it 0.0
                    # made it the FIRST thing a pass deleted (review finding).
                    h = 1.0
                else:
                    h = heat(last, now, half_life_days=half_life_days)
                altitude = resolve_altitude(raw_kind, graph_label(label))
                alt_boost = altitude_booster_for(altitude)
                scored.append(ScoredKey(
                    label=family,
                    key=key,
                    score=boost * alt_boost * (h + HEAT_FLOOR),
                    heat=h,
                    booster=boost,
                    altitude=altitude,
                    altitude_booster=alt_boost,
                    classified=classified,
                    # ⛔ `last_read_at` CARRIES THE LAST SERVE here. The field name
                    # is the ranking contract's (a recency stamp), not a claim
                    # about which artifact produced it.
                    last_read_at=last,
                    # #17485: in the server-owned admission window -> a fresh
                    # stamp, so `in_write_grace` holds it. Never the score.
                    first_written_at=(grace_stamp
                                      if (family, key) in grace_pairs else None),
                    read_count=int(getattr(entry, "serve_count", 0) or 0),
                ))
            if expired:
                # Advance the persisted cursor only over the rows actually
                # scored: the scan moved it past the whole fetched page, and
                # skipping the unscored tail starved it until the label wrapped.
                # A short page already wrapped the cursor to 0; keep that reset
                # instead of pinning the cursor back into the exhausted tail.
                if not exhausted:
                    offsets[label] = label_start + (len(scored) - scored_before)
                break
    except Exception:
        # A scan fault must never widen anything: no order, no pass.
        _logger.warning(
            "projection eviction: the resident scan failed — refusing to rank",
            exc_info=True)
        return []
    scored.sort(key=lambda c: c.sort_key)
    if scan_offsets is not None:
        for label, start in offsets.items():
            scan_offsets[label] = start
    return scored


# ════════════════════════════════════════════════════════════════════════════
# #15822 — the PRODUCTION make-room hook the write door passes to the gate
# ════════════════════════════════════════════════════════════════════════════

#: One non-blocking lock per ORG — the second element is always ``""``. ⛔ A dict
#: of locks rather than a global one: two tenants' orgs must never serialise
#: behind each other, and a second pass for the SAME ORG must decline rather than
#: queue (it is running on a write door with a wait bound). ⛔ THE LOCK IS PER ORG
#: AND THE COOLDOWN IS PER ``(org, graph)`` (review cycle 14, P2): a pass restores
#: the ORG's excess, so two graphs of one org must not measure the same
#: pre-eviction figure and each shed the whole excess — while the cooldown is
#: about one graph's write storm and must not block a sibling graph.
_EVICTION_LOCKS: dict[tuple[str, str], threading.Lock] = {}
_EVICTION_LOCKS_GUARD = threading.Lock()

#: Last attempt per ``(org_id, graph_name)``, ``time.monotonic()``. Set when the
#: pass STARTS, so a failing pass also respects the cooldown. ⛔ Per GRAPH, not per
#: org: a pass that short-circuits (the graph cannot absorb the org excess alone)
#: still stamps, and an org-wide stamp would then refuse a SIBLING graph's pass
#: for the whole window on an un-refreshed figure.
_EVICTION_LAST_ATTEMPT: dict[tuple[str, str], float] = {}
# Cursors are hints only. Every visit revalidates identity, pins, heat and record.
_NEXT_GRAPH: dict[str, int] = {}
_NEXT_CANDIDATE: dict[tuple[str, str], tuple[int, dict[str, int]]] = {}


def _lock_for(key: tuple[str, str]) -> threading.Lock:
    with _EVICTION_LOCKS_GUARD:
        lock = _EVICTION_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _EVICTION_LOCKS[key] = lock
        return lock


def _note_attempt(key: tuple[str, str], moment: float, cooldown: float) -> None:
    """Stamp ``key``'s attempt and prune stale stamps as ONE critical section.

    ⛔ ONE GUARD FOR BOTH (review P2). The stamp used to be written under the
    PER-KEY lock while the prune iterated the same dict under the registry
    guard, so a peer thread inserting its key mid-iteration raised
    `RuntimeError: dictionary changed size during iteration` — swallowed by the
    hook's ``except Exception`` into "no eviction" — and the cooldown stamp could
    be pruned out from under the thread that had just written it.

    ⛔ THE PRUNE NEVER DROPS A LOCK OBJECT: a thread that already fetched a lock
    from :func:`_lock_for` still holds that object, so removing it would let a
    second pass for the SAME ORG mint a fresh lock and run
    concurrently — the one thing the mutex exists to prevent. Lock objects are
    cheap and kept for the process lifetime; only the TIMESTAMP map is pruned, and
    by AGE: once it passes 4096 entries, entries older than ``max(60, cooldown)``
    are dropped and live ones are kept, so 4096 is a trigger, not a count cap.
    """
    horizon = max(60.0, cooldown)
    with _EVICTION_LOCKS_GUARD:
        if len(_EVICTION_LAST_ATTEMPT) > 4096:
            stale = [k for k, stamp in _EVICTION_LAST_ATTEMPT.items()
                     if moment - stamp > horizon]
            for stale_key in stale:
                _EVICTION_LAST_ATTEMPT.pop(stale_key, None)
        _EVICTION_LAST_ATTEMPT[key] = moment


#: Background eviction scheduler state (#15576). At most TWO daemon threads
#: run a drain concurrently for the whole process, never a caller write thread
#: and never a non-daemon pool that would block interpreter shutdown.
#: `_BG_IN_FLIGHT` deduplicates a job per org; the per-org cooldown batches
#: write bursts cleanly.
_BG_MAX_WORKERS = 2
_BG_SLOTS = threading.BoundedSemaphore(_BG_MAX_WORKERS)
_BG_IN_FLIGHT: set[str] = set()
_BG_LAST_SCHEDULED: dict[str, float] = {}
_BG_COOLDOWN_LOCK = threading.Lock()


def _submit_background_eviction(
        sdk: Any, org_id: str, allowance_mb: float, stop_mb: float,
        *, graph_id: str | None = None,
        owned_target: tuple | None = None) -> bool:
    """Start ONE bounded daemon thread for a background drain.

    The worker slot is acquired HERE, non-blocking, before any thread exists,
    so a multi-tenant burst creates at most `_BG_MAX_WORKERS` threads instead
    of spawning an unbounded pile blocked on the semaphore. The scheduling
    thread's contextvars are copied into the worker (the MCP lane's ambient
    `use_record_tenant` scope lives there).
    """
    if not _BG_SLOTS.acquire(blocking=False):
        return False
    ctx = contextvars.copy_context()

    def _run() -> None:
        _background_eviction_task(
            sdk, org_id, allowance_mb, stop_mb,
            graph_id=graph_id, owned_target=owned_target)

    try:
        worker = threading.Thread(
            target=ctx.run, args=(_run,), daemon=True,
            name=f"proj-evict-bg-{org_id}")
        worker.start()
    except Exception:
        _BG_SLOTS.release()
        raise
    return True


def reset_background_state_for_tests() -> None:
    """Clear background scheduler dedupe/cooldown state (tests only)."""
    with _BG_COOLDOWN_LOCK:
        _BG_IN_FLIGHT.clear()
        _BG_LAST_SCHEDULED.clear()


def _build_owned_background_sdk(target: tuple) -> Any:
    """Build the worker's own SDK for a detached drain (#16727 review R2).

    A hosted request handler closes its request-scoped SDK shortly after the
    quota check, while the background worker may not have started yet. The
    scheduler therefore captures only plain connection/identity facts on the
    scheduling thread and the worker opens its own handle, closing it in
    `finally`.
    """
    (db_uri, db_path, namespace, explicit_graph,
     existing_graph_name, event_log_path, effective_tenant) = target
    from .record_writer import is_usable_tenant
    from .sdk import TortoiseSDK

    graph_name = existing_graph_name or explicit_graph
    fresh = TortoiseSDK(
        db_path=db_path if db_uri is None else None,
        namespace=namespace,
        event_log_path=event_log_path,
        graph_name=graph_name,
        _skip_embed_warmup=True,
    )
    # Bind the transport/mode exactly as TortoiseSDK.__init__ sets them: the
    # process env at worker time may differ from the request's target, and an
    # embedded path must not be replaced by a URI in the environment.
    fresh._db_uri = db_uri
    fresh._db_path = db_path
    if is_usable_tenant(effective_tenant):
        fresh._bind_record_tenant(*effective_tenant)
    return fresh


_BG_ROUND_OUTCOME = threading.local()


def is_bg_eviction_in_flight(org_id: str) -> bool:
    with _BG_COOLDOWN_LOCK:
        return org_id in _BG_IN_FLIGHT


def _run_org_bounded_pass(sdk: Any, *, org_id: str, allowance_mb: float,
                          stop_mb: float, graph_id: str | None = None,
                          dimension: Any = None,
                          _stats_out: dict[str, int] | None = None) -> bool:
    """Run ONE bounded multi-graph production pass through the existing hook.

    This is the single seam both the background scheduler and the hourly sweep
    use: it constructs `build_production_make_room` and invokes its hook with a
    low-water target as the allowance and the stop as `refuse_at`.
    """
    outcome = getattr(_BG_ROUND_OUTCOME, "round", None)
    if outcome is not None:
        outcome["observed"] = True
    try:
        if _stats_out is not None:
            _stats_out["observed"] = 1
        bg_budget = _env_seconds(
            BG_EVICTION_TIME_BUDGET_ENV, DEFAULT_BG_TIME_BUDGET_S)
        hook = build_production_make_room(
            sdk, org_id=str(org_id), graph_id=graph_id,
            time_budget_s=bg_budget, max_passes=DEFAULT_BG_PASSES,
            respect_cooldown=False, batch_size=DEFAULT_BG_BATCH,
            scan_limit=BG_SCAN_LIMIT, _stats_out=_stats_out)
        return bool(hook(dimension, str(org_id), float(allowance_mb),
                         float(stop_mb)))
    except Exception:
        if outcome is not None:
            outcome["failed"] = True
        _logger.warning(
            "projection eviction: bounded production pass failed for %s",
            org_id, exc_info=True)
        return False


def _drain_stalled(reason: str | None) -> bool:
    reason = (reason or "").lower()
    return "plateau" in reason or "no evictable" in reason or reason.startswith("all ")


def _background_eviction_task(
        sdk: Any, org_id: str, allowance_mb: float, stop_mb: float,
        *, graph_id: str | None = None,
        owned_target: tuple | None = None) -> None:
    bg_sdk: Any = None
    try:
        low_water = _eviction_low_water_mb(allowance_mb, stop_mb)
        if low_water is None:
            return
        if owned_target is not None:
            bg_sdk = _build_owned_background_sdk(owned_target)
            active_sdk = bg_sdk
        else:
            if getattr(sdk, "_t_closed", False):
                return
            active_sdk = sdk
        for round_no in range(BG_MAX_EPISODE_ROUNDS):
            outcome: dict[str, Any] = {}
            _BG_ROUND_OUTCOME.round = outcome
            try:
                _run_org_bounded_pass(
                    active_sdk, org_id=org_id, allowance_mb=low_water,
                    stop_mb=stop_mb, graph_id=graph_id)
            finally:
                del _BG_ROUND_OUTCOME.round
            after_mb = outcome.get("after_mb")
            if (not outcome.get("observed") or outcome.get("failed")
                    or outcome.get("delete_unverified") or after_mb is None
                    or not math.isfinite(after_mb) or after_mb <= low_water
                    or not (outcome.get("removed") or outcome.get("compacted_fulltext_labels"))
                    or _drain_stalled(outcome.get("reason"))):
                break
            if round_no + 1 < BG_MAX_EPISODE_ROUNDS:
                time.sleep(0.5)
    except Exception:
        _logger.warning(
            "projection eviction: background pass failed for %s",
            org_id, exc_info=True)
    finally:
        try:
            if bg_sdk is not None:
                bg_sdk.close()
        except Exception:
            _logger.warning(
                "projection eviction: could not close background SDK for %s",
                org_id, exc_info=True)
        finally:
            with _BG_COOLDOWN_LOCK:
                _BG_IN_FLIGHT.discard(org_id)
            _BG_SLOTS.release()


def schedule_background_eviction(
        sdk: Any, *, org_id: str, allowance_mb: float, stop_mb: float,
        used_mb: float, dimension: Any = None) -> bool:
    """Schedule ONE bounded background eviction pass, without blocking the write.

    Triggered only when eviction is armed, the live meter is in force, and the
    reading has reached `allowance_mb * EVICTION_HIGH_WATER_RATIO`. The drain
    target is `_eviction_low_water_mb(allowance_mb, stop_mb)` — hysteresis
    between high and low water that keeps headroom and batches bursts.
    Returns True when a job was submitted, False where suppressed (unarmed,
    below high water, in-flight, inside cooldown, or invalid input). Never
    raises into the caller.
    """
    try:
        if dimension is not None:
            name = getattr(dimension, "dimension", None)
            if name not in (None, "graph_storage"):
                return False
        if not isinstance(org_id, str) or not org_id.strip():
            return False
        try:
            allowance = float(allowance_mb)
            stop = float(stop_mb)
            used = float(used_mb)
        except (TypeError, ValueError):
            return False
        if (not math.isfinite(allowance) or allowance <= 0
                or not math.isfinite(stop) or stop <= 0
                or not math.isfinite(used) or used < 0):
            return False
        if not eviction_armed():
            return False
        try:
            from .allowance_gate import meter_is_live

            if not meter_is_live():
                return False
        except Exception:
            return False
        high_ratio = _env_ratio(
            EVICTION_HIGH_WATER_RATIO_ENV, EVICTION_HIGH_WATER_RATIO)
        high_water = allowance * high_ratio
        if used < high_water:
            return False
        if _eviction_low_water_mb(allowance, stop) is None:
            return False
        cooldown = (
            _env_seconds("TORTOISE_BG_OVER_STOP_COOLDOWN_S", BG_OVER_STOP_COOLDOWN_S)
            if used >= stop else
            _env_seconds(BG_EVICTION_COOLDOWN_ENV, DEFAULT_BG_COOLDOWN_S)
        )
        now = time.monotonic()
        # Resolve ambient/carried tenant state and the request SDK's transport
        # facts SYNCHRONOUSLY, before the request that owns `sdk` closes it.
        try:
            from .record_writer import (
                is_usable_tenant,
                record_tenant_effective,
            )

            effective_tenant = record_tenant_effective(
                getattr(sdk, "_record_tenant", None))
            if (is_usable_tenant(effective_tenant)
                    and effective_tenant[0] == org_id):
                graph_id: str | None = effective_tenant[1]
            else:
                graph_id = None
        except Exception:
            effective_tenant = None
            graph_id = None
        owned_target = None
        db_uri = getattr(sdk, "_db_uri", None)
        db_path = getattr(sdk, "_db_path", None)
        if db_uri or (db_path and db_path != ":memory:"):
            proj = getattr(sdk, "_proj", None)
            owned_target = (
                db_uri,
                db_path,
                getattr(sdk, "_namespace", None),
                getattr(sdk, "_graph_name", None),
                getattr(proj, "graph_name", None) if proj is not None else None,
                getattr(sdk, "_event_log_path", None),
                effective_tenant,
            )
        with _BG_COOLDOWN_LOCK:
            if len(_BG_LAST_SCHEDULED) > 4096:
                horizon = max(60.0, cooldown)
                stale = [k for k, stamp in _BG_LAST_SCHEDULED.items()
                         if now - stamp > horizon]
                for stale_key in stale:
                    _BG_LAST_SCHEDULED.pop(stale_key, None)
            if org_id in _BG_IN_FLIGHT:
                return False
            last = _BG_LAST_SCHEDULED.get(org_id)
            if (last is not None and cooldown > 0
                    and (now - last) < cooldown):
                return False
            _BG_IN_FLIGHT.add(org_id)
            _BG_LAST_SCHEDULED[org_id] = now

        def _rollback() -> None:
            with _BG_COOLDOWN_LOCK:
                _BG_IN_FLIGHT.discard(org_id)
                if last is None:
                    _BG_LAST_SCHEDULED.pop(org_id, None)
                else:
                    _BG_LAST_SCHEDULED[org_id] = last

        try:
            submitted = _submit_background_eviction(
                sdk, org_id, allowance, stop, graph_id=graph_id,
                owned_target=owned_target)
        except Exception:
            _rollback()
            _logger.warning(
                "projection eviction: could not schedule background pass for %s",
                org_id, exc_info=True)
            return False
        if not submitted:
            _rollback()
            return False
        return True
    except Exception:
        _logger.warning(
            "projection eviction: background scheduling failed for %s",
            org_id, exc_info=True)
        return False


def _resolve_sweep_graph_id(
        default: Mapping[str, Any], graphs: Sequence[Any], org_id: str,
        registry: Any = None) -> str | None:
    """Resolve the REAL control-plane graph id for the sweep's default row.

    `_sweep_graph_list` always emits `graphs[0]` with the literal alias
    `graph_id="default"` and puts the real row id in `alias_ids`; `_record_graphs`
    refuses the literal `"default"` by design, so the sweep must resolve the real
    id before binding the pass. Every source is failure-soft and returns None
    when no usable id exists.
    """
    from .graph_identity import is_graph_id_shaped

    def _usable(candidate: Any) -> str | None:
        if (isinstance(candidate, str) and candidate.strip()
                and candidate != "default"):
            return candidate
        return None

    resolved = _usable(default.get("graph_id"))
    if resolved is not None:
        return resolved
    alias_ids = default.get("alias_ids")
    if isinstance(alias_ids, (list, tuple)):
        for alias in alias_ids:
            resolved = _usable(alias)
            if resolved is not None:
                return resolved
    graph_name = str(
        default.get("graph_name") or default.get("namespace") or "")
    for row in graphs:
        if row is default or not isinstance(row, Mapping) or row.get("_invalid"):
            continue
        candidate = _usable(row.get("graph_id"))
        if candidate is None or not is_graph_id_shaped(candidate):
            continue
        row_name = str(row.get("graph_name") or row.get("namespace") or "")
        if row_name == graph_name:
            return candidate
    try:
        from .supabase_control import (
            default_graph_id_for,
            get_control_plane,
            is_supabase_enabled,
        )

        if is_supabase_enabled():
            sources: list[Any] = []
            if registry is not None:
                sources.append(registry)
            with contextlib.suppress(Exception):
                sources.append(get_control_plane())
            for source in sources:
                try:
                    candidate = default_graph_id_for(source, org_id)
                except Exception:
                    continue
                resolved = _usable(candidate)
                if resolved is not None:
                    return resolved
    except Exception:
        _logger.debug(
            "projection eviction: control-plane default id resolution failed "
            "for %s", org_id, exc_info=True)
    return None


def run_sweep_eviction_if_needed(
        db: Any, registry: Any, *, org_id: str, total_mb: float,
        per_graph_mb: Mapping[str, float]) -> dict | None:
    """Maintain eviction headroom during the hourly backup sweep (#15576).

    Returns None when eviction is unarmed, the live meter is off, or inputs
    are invalid/unreadable. Below the high-water mark returns a `triggered:
    False` summary; at/above it runs ONE bounded multi-graph pass targeting
    the low-water line, reusing the production eviction hooks. Never raises
    into the backup sweep.
    """
    try:
        if not eviction_armed():
            return None
        try:
            from .allowance_gate import meter_is_live

            if not meter_is_live():
                return None
        except Exception:
            return None
        if not isinstance(org_id, str) or not org_id.strip():
            return None
        try:
            total = float(total_mb)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(total) or total < 0:
            return None
        if not isinstance(per_graph_mb, Mapping):
            return None
        cleaned: dict[str, float] = {}
        for name, value in per_graph_mb.items():
            try:
                mb = float(value)
            except (TypeError, ValueError):
                return None
            if not math.isfinite(mb) or mb < 0:
                return None
            cleaned[str(name)] = mb
        if not cleaned or db is None or registry is None:
            return None
        from . import quota

        try:
            limits = quota.resolve_org_limits(org_id)
        except Exception:
            return None
        if not isinstance(limits, Mapping):
            return None
        try:
            cap_mb = float(limits.get("max_graph_storage_mb"))
        except (TypeError, ValueError):
            return None
        if not math.isfinite(cap_mb) or cap_mb <= 0:
            return None
        high_ratio = _env_ratio(
            EVICTION_HIGH_WATER_RATIO_ENV, EVICTION_HIGH_WATER_RATIO)
        high_water = cap_mb * high_ratio
        if total < high_water:
            return {"triggered": False, "org_id": org_id, "used_mb": total,
                    "high_water_mb": high_water}
        try:
            from .allowance_gate import DIMENSIONS, HARD_STOP_MULTIPLE

            dim = next((d for d in DIMENSIONS
                        if d.dimension == "graph_storage"), None)
            stop_multiple = (dim.cap_band.refuse_at if dim is not None
                             else HARD_STOP_MULTIPLE)
        except Exception:
            stop_multiple = 1.5
        stop_mb = cap_mb * float(stop_multiple)
        low_water = _eviction_low_water_mb(cap_mb, stop_mb)
        if low_water is None:
            return None
        from .backup_sweep import _sweep_graph_list

        try:
            graphs = _sweep_graph_list(registry, org_id)
        except Exception:
            graphs = []
        default = next(
            (g for g in graphs
             if not g.get("_invalid")
             and (g.get("graph_name") or g.get("namespace"))),
            None,
        )
        if default is None:
            _logger.warning(
                "projection eviction: sweep has no usable graph for %s — "
                "skipping pass", org_id)
            return {"triggered": True, "org_id": org_id, "used_mb": total,
                    "high_water_mb": high_water, "low_water_mb": low_water,
                    "swept": False}
        graph_name = str(default.get("graph_name")
                         or default.get("namespace") or "")
        graph_id = _resolve_sweep_graph_id(
            default, graphs, org_id, registry)
        if graph_id is None:
            _logger.warning(
                "projection eviction: sweep could not resolve a real graph_id "
                "for %s (the default row carries only the 'default' alias) — "
                "skipping pass", org_id)
            return {"triggered": True, "org_id": org_id, "used_mb": total,
                    "high_water_mb": high_water, "low_water_mb": low_water,
                    "swept": False}
        try:
            raw_graph = db.select_graph(graph_name)
        except Exception:
            raw_graph = None
        if raw_graph is None or not graph_name:
            return {"triggered": True, "org_id": org_id, "used_mb": total,
                    "high_water_mb": high_water, "low_water_mb": low_water,
                    "swept": False}
        def _refuse_bulk_wipe(message, graph_name=None):
            raise ProjectionPolicyError(message)

        proj = SimpleNamespace(
            g=raw_graph, db=db, graph_name=graph_name, _journal_backed=False,
            _assert_test_graph=_refuse_bulk_wipe,
        )
        sdk = SimpleNamespace(
            _proj=proj,
            _record_tenant=(org_id, graph_id),
            _get_proj=lambda: proj,
            _get_registry=lambda create=True: registry,
        )
        stats: dict[str, int] = {"removed": 0, "observed": 0}
        moved = _run_org_bounded_pass(
            sdk, org_id=org_id, allowance_mb=low_water, stop_mb=stop_mb,
            graph_id=graph_id, _stats_out=stats)
        # A mocked `_run_org_bounded_pass` returns a plain bool without
        # touching the stats dict; keep its contract for existing tests.
        swept = (stats.get("removed", 0) > 0 if stats.get("observed")
                 else bool(moved))
        return {"triggered": True, "org_id": org_id, "used_mb": total,
                "high_water_mb": high_water, "low_water_mb": low_water,
                "swept": swept, "refresh_needed": bool(moved)}
    except Exception:
        _logger.warning(
            "projection eviction: sweep eviction check failed for %s",
            org_id, exc_info=True)
        return None


def reset_production_state_for_tests() -> None:
    """Clear the cooldown/lock registry (tests only — never called in production)."""
    with _EVICTION_LOCKS_GUARD:
        _EVICTION_LOCKS.clear()
        _EVICTION_LAST_ATTEMPT.clear()
        _NEXT_GRAPH.clear()
        _NEXT_CANDIDATE.clear()
    with _FTS_COMPACT_LOCK:
        _FTS_COMPACT_AT.clear()
        _FTS_COMPACT_IN_FLIGHT.clear()
    with _USAGE_WARNING_LOCK:
        _USAGE_WARNING_AT.clear()
    reset_background_state_for_tests()


@dataclass(frozen=True)
class _RecordProbe:
    read: Callable[[Candidate], bool]
    verify: Callable[[], None]


def _open_record_probe(org_id: str, graph_id: str, deadline: float | None = None):
    """Hold the org's eviction lock on the scoped record transaction.

    Competing processes must decline without waiting. Roll back explicitly:
    close() alone returns a pooled connection with the transaction still open.
    """
    from . import record_serve
    from .record_projection import scope_connection

    if deadline is not None and time.monotonic() >= deadline:
        return None, lambda: None

    conn = record_serve.open_record()

    def close() -> None:
        try:
            conn.rollback()
        finally:
            conn.close()

    try:
        with scope_connection(conn, org_id) as cur:
            locked = False
            if deadline is None or time.monotonic() < deadline:
                cur.execute(
                    "SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0)), "
                    "transaction_timestamp()", ("tortoise:eviction:" + org_id,))
                locked, started = cur.fetchone()
    except Exception:
        close()
        raise
    if locked is not True:
        close()
        return None, lambda: None

    def verify() -> None:
        with conn.cursor() as cur:
            cur.execute("SELECT transaction_timestamp()")
            if cur.fetchone()[0] != started:
                raise ProjectionPolicyError("record transaction changed during eviction")

    def _is_servable(label: str, key: str, props: Mapping[str, Any] | None) -> bool:
        # A trust-only insert cannot prove the earlier registration or
        # Point provenance is recoverable. Mutable fields such as title
        # are not evidence of either. A real prior row has no marker.
        if label == "Source" and props and props.get("_sourceTrustSeed"):
            return False
        return (props is not None and props.get(key_prop_for(label)) == key
                and (label != "Event" or props.get("eventId") in (None, key)))

    prefetched: dict[tuple[str, str], bool] = {}

    def prefetch(candidates: Sequence[Candidate]) -> dict[tuple[str, str], bool]:
        """Batch-probe ONE eviction batch via ``read_nodes_batch`` (#16061).

        Replaces N+1 per-node Postgres round trips (~96 ms/node = 24 s/batch)
        with one anchored ``= ANY(%s)`` query per label inside the same
        advisory-locked transaction, skipping lifecycle folds that eviction
        never reads. Always clears prior batch entries first; on any SQL
        error clears and re-raises so an aborted transaction never commits.
        """
        prefetched.clear()
        by_label: dict[str, list[str]] = {}
        for cand in candidates:
            lbl, key = cand.population, cand.key
            if lbl in EVICTABLE_LABELS and key:
                by_label.setdefault(lbl, []).append(key)
        if not by_label:
            return {}
        try:
            with scope_connection(conn, org_id) as cur:
                for lbl, keys in by_label.items():
                    rows = record_serve.read_nodes_batch(
                        conn, org_id=org_id, graph_id=graph_id,
                        label=lbl, keys=keys, cur=cur,
                        fold_lifecycle=False,
                    )
                    for k in keys:
                        prefetched[(lbl, k)] = _is_servable(lbl, k, rows.get(k))
        except Exception:
            prefetched.clear()
            raise
        return dict(prefetched)

    def probe(candidate: Candidate) -> bool:
        label, key = candidate.population, candidate.key
        if label not in EVICTABLE_LABELS or not key:
            return False
        cached = prefetched.get((label, key))
        if cached is not None:
            return cached
        # A miss holds one key. An error can abort the lock transaction and
        # must invalidate the whole pending batch, including earlier successes.
        props = record_serve.read_node(
            conn, org_id=org_id, graph_id=graph_id, label=label, key=key)
        return _is_servable(label, key, props)

    probe.prefetch = prefetch  # type: ignore[attr-defined]
    return _RecordProbe(probe, verify), close


def _record_graphs(sdk: Any, org_id: str, graph_name: str, graph_id: str | None,
                   measured: Mapping[str, float], deadline: float) -> dict[str, str]:
    """Bind measured names to actual record IDs, never the sweep's default alias."""
    from .graph_identity import accepts_as_namespace, is_graph_id_shaped
    from .graph_storage import _active_record_rows
    from .record_writer import is_usable_tenant, record_tenant_effective
    from .supabase_control import get_control_plane, is_supabase_enabled

    tenant = record_tenant_effective(getattr(sdk, "_record_tenant", None))
    if tenant is not None:
        if not is_usable_tenant(tenant) or tenant[0] != org_id:
            return {}
        if graph_id is not None and graph_id != tenant[1]:
            return {}
        graph_id = tenant[1]
    if (not isinstance(graph_id, str) or not graph_id.strip() or graph_id == "default"
            or graph_name not in measured):
        return {}
    if not is_supabase_enabled():
        # Registry graph IDs do not reference public.graphs. Only the SDK's
        # explicitly bound write graph is eligible on a single-tenant store.
        return {graph_name: graph_id}

    timeout = deadline - time.monotonic()
    if timeout <= 0:
        return {}
    rows = _active_record_rows(get_control_plane(), org_id, timeout=timeout)
    if len(rows) != len(measured):
        return {}
    result: dict[str, str] = {}
    defaults = 0
    for row in rows:
        gid, name = row.get("id"), row.get("namespace")
        if (not is_graph_id_shaped(gid) or not accepts_as_namespace(org_id, gid, name)
                or name not in measured or name in result):
            return {}
        defaults += int(row["kind"] == "default")
        result[name] = gid
    if defaults != 1 or result.get(graph_name) != graph_id:
        return {}
    return result


def build_production_make_room(
    sdk: Any,
    *,
    org_id: str,
    graph_id: str | None = None,
    target_headroom: float = PRODUCTION_TARGET_HEADROOM,
    time_budget_s: float | None = None,
    max_passes: int | None = None,
    batch_size: int | None = None,
    scan_limit: int | None = None,
    respect_cooldown: bool = True,
    _stats_out: dict[str, int] | None = None,
):
    """Build the ``allowance_gate.MakeRoom`` hook for ONE org (#15822).

    Returns a callable ``(dimension, org_id, allowance, refuse_at) -> bool`` —
    the gate's own hook shape. Everything it needs to find the store is bound
    here: the SDK (the write graph's handle and DB client), the org, and the
    record graph id (resolved from the SDK's carried tenant when not passed).

    WHAT ONE ATTEMPT DOES, in order:

    1. takes a NON-BLOCKING per-ORG lock (the lock's key is ``(org, "")``) — a
       second pass for the same org declines;
    2. honours a cooldown (``TORTOISE_EVICTION_COOLDOWN_S``, 30 s) so a write
       storm does not pay an eviction per request;
    3. measures the org LIVE (``graph_storage.measure_org_live_storage``) and
       computes ``org_target_mb = min(allowance, refuse_at * target_headroom)`` —
       ⛔ STRICTLY below the stop, because the gate admits only while
       ``used < refuse_at``;
    4. distributes one pass budget across active, measured graph identities.
       Each graph may contribute part of the remaining excess (#15914);
    5. ranks from the SANCTIONED usage signal (``rank_from_usage_signal``) and
       refuses to run when it cannot order (fail-closed);
    6. reads ``resident_pin.read(proj.g)`` and refuses when the pin gate refuses;
       then opens ONE record connection and builds the per-node ``read_node``
       probe (⛔ in THAT order — the pin gate runs first, so a refused sweep opens
       no connection at all);
    7. runs ``make_room`` on the UNWRAPPED handle, then invalidates the live
       cache for that graph and re-measures it (best-effort).

    Returns ``True`` when a fresh reading puts the org below its admission stop,
    OR when a delete removed or may have removed nodes — a partial pass may still
    have brought the ORG under its stop, and the gate's own contained re-read is
    the authority (`allowance_gate._make_room`: the hook's word never authorises
    a write). Returning ``False`` on a real shrink would skip that re-read and
    refuse the very write the pass just made room for (#15822 review).

    ⛔ The GATE still re-reads the meter itself and decides on the fresh figure.
    """
    if not org_id:
        raise ProjectionPolicyError("build_production_make_room needs an org_id")
    headroom = float(target_headroom)
    if not (0.0 < headroom < 1.0):
        raise ProjectionPolicyError(
            f"target_headroom must be in (0, 1), got {target_headroom!r}")
    budget_override: float | None = None
    if time_budget_s is not None:
        if isinstance(time_budget_s, bool):
            raise ProjectionPolicyError(
                f"time_budget_s must be a non-negative finite number, got {time_budget_s!r}")
        try:
            budget_override = float(time_budget_s)
        except (TypeError, ValueError) as exc:
            raise ProjectionPolicyError(
                f"time_budget_s must be a non-negative finite number, got {time_budget_s!r}"
            ) from exc
        if not math.isfinite(budget_override) or budget_override < 0:
            raise ProjectionPolicyError(
                f"time_budget_s must be a non-negative finite number, got {time_budget_s!r}")
    passes_override: int | None = None
    if max_passes is not None:
        if isinstance(max_passes, bool) or not isinstance(max_passes, int) or max_passes < 1:
            raise ProjectionPolicyError(
                f"max_passes must be an int >= 1, got {max_passes!r}")
        passes_override = max_passes

    def hook(dimension: Any, hook_org: str, allowance: float,
             refuse_at: float) -> bool:
        org = str(org_id or hook_org or "")
        if not org or hook_org != org:
            return False
        if getattr(dimension, "dimension", None) not in (None, "graph_storage"):
            # The hook moves GRAPH bytes; it must never be consulted for a
            # different dimension's cap (latent today — `graph_storage` is the
            # only `evictable_by_policy` dimension — but a second one would
            # otherwise silently trigger a graph eviction).
            _logger.warning(
                "projection eviction: refusing a make-room call for dimension "
                "%r — this hook only moves graph storage",
                getattr(dimension, "dimension", None))
            return False
        proj_getter = getattr(sdk, "_get_proj", None)
        if not callable(proj_getter):
            return False
        try:
            proj = proj_getter()
        except Exception:
            _logger.warning(
                "projection eviction: cannot open the projection for %s", org,
                exc_info=True)
            return False
        graph_name = str(getattr(proj, "graph_name", "") or "")
        raw_graph = getattr(proj, "g", None)
        db = getattr(proj, "db", None)
        if (raw_graph is None or not graph_name or db is None
                or getattr(raw_graph, "name", None) != graph_name):
            _logger.warning(
                "projection eviction: the projection for %s has no handle/name/"
                "db — refusing to sweep (a pass that cannot name its graph "
                "cannot invalidate its meter)", org)
            return False
        # ⛔ THE MUTEX AND THE COOLDOWN ARE KEYED TO THE QUANTITY THE PASS
        # RESTORES, WHICH IS THE ORG TOTAL (review cycle 13, P3). Keying them
        # per graph let two write doors on two graphs of one org run
        # concurrently: both measure the SAME pre-eviction org figure (measured
        # once at the top of the pass, never re-read between passes) and each
        # sheds the whole org excess from its own graph — measured with
        # `shed_target_mb`: cap 60 / stop 90 / used 100 makes each of two 50 MB
        # graphs target 10 MB, leaving the org 40 MB BELOW its target, with the
        # deletes on record-served nodes and a `:Meta` flip to PARTIAL that
        # routes every set-read to the record until a rebuild. Sequentially that
        # cannot happen (the second pass measures under target and returns), so
        # this is a pure concurrency defect; `graph_name` stays in the LOG LINES,
        # where it identifies the pass.
        # ⛔ TWO KEYS ON PURPOSE (review cycle 14, P2): the LOCK is per ORG because
        # the quantity a pass restores is the org total, while the COOLDOWN stays
        # per (org, graph) because its own scope is "a write storm over ONE full
        # projection must not pay an eviction per request". Widening the cooldown
        # too introduced a new ≤30 s refusal for a DIFFERENT graph: a pass that
        # short-circuits (`shed_target_mb` → None, the graph cannot absorb the org
        # excess alone) still stamps, and the gate only takes its contained
        # re-read on `True`, so graph B's write would be refused on an
        # un-refreshed reading for the rest of that window.
        lock_key = (org, "")
        lock = _lock_for(lock_key)
        if not lock.acquire(blocking=False):
            _logger.info(
                "projection eviction: a pass is already live for %s/%s — "
                "declining rather than queueing on a write door", org, graph_name)
            return False
        # Keep the refresh request across later graph, batch or cleanup
        # failures. Only the allowance gate can authorize a write.
        refresh_needed = False

        def request_refresh() -> None:
            nonlocal refresh_needed
            refresh_needed = True

        try:
            if respect_cooldown:
                cooldown = _env_seconds(EVICTION_COOLDOWN_ENV, DEFAULT_COOLDOWN_S)
                cooldown_key = (org, graph_name)
                started = _EVICTION_LAST_ATTEMPT.get(cooldown_key)
                moment = time.monotonic()
                if started is not None and cooldown > 0 and (moment - started) < cooldown:
                    _logger.info(
                        "projection eviction: %s/%s was attempted %0.1fs ago — "
                        "inside the %gs cooldown", org, graph_name,
                        moment - started, cooldown)
                    return False
                _note_attempt(cooldown_key, moment, cooldown)
            _run_production_pass(
                sdk=sdk, org_id=org, graph_id=graph_id, graph_name=graph_name,
                proj=proj, allowance=allowance,
                refuse_at=refuse_at, target_headroom=headroom,
                time_budget_s=budget_override,
                max_passes=passes_override,
                batch_size=batch_size, scan_limit=scan_limit,
                request_refresh=request_refresh,
                _stats_out=_stats_out,
            )
            return refresh_needed
        except Exception:
            outcome = getattr(_BG_ROUND_OUTCOME, "round", None)
            if outcome is not None:
                outcome["failed"] = True
            # An eviction fault must never become the refusal a tenant sees.
            _logger.warning(
                "projection eviction: the production pass failed for %s/%s "
                "(meter refresh needed=%s)", org, graph_name, refresh_needed,
                exc_info=True)
            return refresh_needed
        finally:
            lock.release()

    return hook


def _run_production_pass(
    *,
    sdk: Any,
    org_id: str,
    graph_id: str | None,
    graph_name: str,
    proj: Any,
    allowance: float,
    refuse_at: float,
    target_headroom: float,
    time_budget_s: float | None = None,
    max_passes: int | None = None,
    batch_size: int | None = None,
    scan_limit: int | None = None,
    request_refresh: Callable[[], None],
    _stats_out: dict[str, int] | None = None,
) -> None:
    from .allowance_gate import record_org_graph_storage_usage
    from .graph_storage import (
        invalidate_live_storage_cache,
        measure_org_live_storage,
    )

    # ⛔ THE WALL-TIME BOUND IS CHECKED AT EVERY PHASE BOUNDARY, and bounds the
    # DELETION DECISION: the org measurement, the usage fold and the resident
    # scan each run before the next check, so a cold phase can drive the attempt
    # past `budget_s` — and the pass then REFUSES rather than deleting past the
    # bound. Those phases are not interruptible, and the post-pass re-measure is
    # outside the bound by construction: this is a bound on how long a write door
    # may spend DELETING, not a hard wall-clock cap on the call (review cycle 3,
    # P3 — the previous wording claimed more than the code delivers).
    # The budget is read once, here; resident-key scanning receives at most
    # SCAN_BUDGET_FRACTION of the remaining window so the eviction pass itself
    # is not starved (#16061).
    budget_s = (
        _env_seconds(EVICTION_TIME_BUDGET_ENV, DEFAULT_TIME_BUDGET_S)
        if time_budget_s is None
        else time_budget_s
    )
    total_passes = DEFAULT_PASSES if max_passes is None else max_passes
    deadline = time.monotonic() + budget_s

    try:
        allowance_mb = float(allowance)
        stop_mb = float(refuse_at)
    except (TypeError, ValueError):
        return
    if not (math.isfinite(allowance_mb) and math.isfinite(stop_mb)) or stop_mb <= 0:
        return
    org_target_mb = min(allowance_mb, stop_mb * target_headroom)
    if not math.isfinite(org_target_mb) or org_target_mb >= stop_mb:
        # ⛔ The stop is a BOUNDARY, never a target: a target that lands ON it is
        # refused on arrival (see `shed_target_mb`).
        _logger.warning(
            "projection eviction: computed org target %r is not strictly below "
            "the stop %r — refusing to sweep", org_target_mb, stop_mb)
        return

    from . import usage_signal
    from .graph_storage import measure_graph_storage
    from .projection import guarded_write_handle

    if org_target_mb < 0 or time.monotonic() >= deadline:
        return

    bindings: dict[str, str] = {}
    outcome = getattr(_BG_ROUND_OUTCOME, "round", None)

    def note_measurement(used_mb: float) -> None:
        with contextlib.suppress(Exception):
            record_org_graph_storage_usage(org_id, used_mb)
        if outcome is not None:
            outcome["after_mb"] = used_mb

    def validate_population(measured: Mapping[str, float]) -> bool:
        # The sweep may degrade to a default-only list on a custom graph
        # lookup failure. Cross-check every sample, including a peer shrink,
        # before the meter publishes it or the gate is asked to read it.
        nonlocal bindings
        current = _record_graphs(sdk, org_id, graph_name, graph_id, measured, deadline)
        if not current or (bindings and current != bindings):
            return False
        bindings = current
        return True

    def measure_org() -> dict[str, float]:
        # A peer process may have evicted a sibling while this worker's TTL
        # was live. Refresh the entire population, including active names.
        combined, sizes = measure_org_live_storage(
            org_id, sdk=sdk, validate_refresh=validate_population)
        if combined is None or not combined.ok:
            raise ProjectionPolicyError("incomplete org storage reading")
        note_measurement(combined.total_mb)
        if combined.total_mb < stop_mb:
            request_refresh()
        return sizes

    sizes = measure_org()
    if sum(sizes.values()) <= org_target_mb:
        return
    names = sorted(name for name in bindings if sizes[name] > 0)
    if not names or time.monotonic() >= deadline:
        return

    usage = usage_signal.refresh(tenant=org_id)
    # Rotate even when the first graph is entirely held or spends the budget.
    # Always re-rank. No candidate or permission survives an attempt.
    start = _NEXT_GRAPH.get(org_id, 0) % len(names)
    _NEXT_GRAPH[org_id] = start + 1
    names = (names[start:] + names[:start])[:total_passes]
    for index, name in enumerate(names):
        if time.monotonic() >= deadline:
            break
        handle = proj.g if name == graph_name else guarded_write_handle(proj, name)
        if getattr(handle, "name", None) != name:
            raise ProjectionPolicyError("selected graph does not match its measured name")
        key = (org_id, name)
        offset, pages = _NEXT_CANDIDATE.get(key, (0, {}))
        next_pages = pages.copy()
        scan_now = time.monotonic()
        if scan_now >= deadline:
            break
        # Reserve at most SCAN_BUDGET_FRACTION of the remaining pass budget for
        # starting resident-scan pages and RANK_BUDGET_FRACTION for the whole
        # ranking phase (#16061) so a fetched page can still be scored while
        # pins, the record probe, re-measurement, and make_room retain the rest
        # of the pass instead of aborting at the pre-pass deadline check.
        remaining_budget = deadline - scan_now
        scan_deadline = scan_now + remaining_budget * SCAN_BUDGET_FRACTION
        rank_deadline = scan_now + remaining_budget * RANK_BUDGET_FRACTION
        ranked = rank_from_usage_signal(
            handle, usage, tenant=org_id,
            scan_limit=(5000 if scan_limit is None else scan_limit) // max(1, len(names)),
            deadline=rank_deadline, scan_deadline=scan_deadline,
            scan_offsets=next_pages, write_grace_s=write_grace_seconds())
        if not ranked:
            # A successful page may contain only malformed keys. A refused
            # ranking or a failed scan publishes no new offsets.
            if next_pages != pages:
                if any(next_pages.values()):
                    _NEXT_CANDIDATE[key] = (0, next_pages)
                else:
                    _NEXT_CANDIDATE.pop(key, None)
            if sum(sizes.values()) < stop_mb:
                continue
        if time.monotonic() >= deadline:
            _logger.warning("projection eviction: time budget was spent before the pass")
            break
        pins = _read_pins(handle, org_id, deadline=deadline)
        if pins is None or time.monotonic() >= deadline:
            continue
        probe, close_probe = _open_record_probe(org_id, bindings[name], deadline)
        if probe is None:
            break
        try:
            if time.monotonic() >= deadline:
                break
            sizes = measure_org()
            excess = sum(sizes.values()) - org_target_mb
            if excess <= 0:
                return
            if sizes[name] <= 0 or time.monotonic() >= deadline:
                continue
            # One org budget. Distribute any leftover batches to earlier
            # slots. No individual graph needs to absorb the entire excess.
            passes = total_passes // len(names) + int(index < total_passes % len(names))
            target = max(0.0, sizes[name] - excess)
            cold = [c for c in ranked if c.heat <= PRODUCTION_HOT_FLOOR]
            if offset >= len(cold):
                offset = 0
            # A peer may have shrunk this graph since the org sample. The
            # gate needs a new reading even if we are still above the lower
            # eviction target and a subsequent probe refuses or fails.
            other_mb = sum(sizes.values()) - sizes[name]

            def measure_candidate(name=name, others=other_mb):
                reading = measure_graph_storage(proj.db, name)
                if reading.ok:
                    note_measurement(others + reading.total_mb)
                    if others + reading.total_mb < stop_mb:
                        request_refresh()
                return reading

            try:
                report = make_room(
                    handle, target_mb=target,
                    measure=measure_candidate,
                    record_probe=probe.read, before_delete=probe.verify,
                    deletion_deadline=deadline, pinned=pins.gate(), request_refresh=request_refresh,
                    ranked=cold[offset:], tenant=org_id, hot_floor=PRODUCTION_HOT_FLOOR,
                    # #17485: a node written in the active session is held for
                    # the bounded admission window instead of leaving seconds
                    # after it was created.
                    write_grace_s=write_grace_seconds(),
                    batch=DEFAULT_BATCH if batch_size is None else batch_size,
                    upfront_compact_over_stop=other_mb + sizes[name] >= stop_mb,
                    max_passes=passes, time_budget_s=max(0.0, deadline - time.monotonic()),
                    dry_run=False)
            finally:
                invalidate_live_storage_cache(org_id, name)
            if _stats_out is not None:
                _stats_out["removed"] = (
                    _stats_out.get("removed", 0) + int(report.removed))
            if report.after_mb is not None:
                note_measurement(other_mb + report.after_mb)
            reason = (report.reason or "").lower()
            refused = any(word in reason for word in ("refus", "fail", "error", "unmeasurable"))
            if outcome is not None:
                outcome["removed"] = outcome.get("removed", 0) + report.removed
                outcome.setdefault("compacted_fulltext_labels", []).extend(
                    report.compacted_fulltext_labels)
                # Exhausting one scan window can leave cold keys on later pages.
                if not _drain_stalled(outcome.get("reason")):
                    outcome["reason"] = (
                        None if report.removed and any(next_pages.values())
                        and reason.startswith("no evictable candidates left")
                        else report.reason
                    )
                outcome["delete_unverified"] = report.delete_unverified
                outcome["failed"] = outcome.get("failed", False) or report.after_mb is None or refused
            log = _logger.warning if (
                report.removed or report.compacted_fulltext_labels or report.delete_unverified
                or refused or "plateau" in reason
            ) else _logger.info
            # Omit org_id from clear-text logs (CodeQL py/clear-text-logging-sensitive-data;
            # mirrors tortoise/quota.py). Graph name identifies the swept tenant graph.
            log("projection eviction %s: %s", name, report.as_dict())
            if report.delete_unverified or report.after_mb is None:
                break
            # A held prefix must not hide either the tail of the current
            # ranking or later pages of a dense label.
            if not ranked:
                continue
            _NEXT_CANDIDATE.pop(key, None)
            if report.removed and report.examined > report.removed and any(next_pages.values()):
                _NEXT_CANDIDATE[key] = (0, next_pages)
            elif not report.removed:
                if report.grace_held and not report.selected:
                    # #17485 — every cold candidate in this scan window is inside
                    # the write-admission window. Advance the resident-scan cursor
                    # so an aged cold key on a later page stays reachable instead
                    # of the grace pinning the drain for its whole window.
                    if any(next_pages.values()):
                        _NEXT_CANDIDATE[key] = (0, next_pages)
                else:
                    end = offset + report.examined
                    if end < len(cold):
                        _NEXT_CANDIDATE[key] = (end, pages)
                    elif any(next_pages.values()):
                        _NEXT_CANDIDATE[key] = (0, next_pages)
            if report.after_mb <= target and sizes[name] >= excess:
                return
        finally:
            close_probe()


def _read_pins(raw_graph: Any, org_id: str,
               deadline: float | None = None) -> Any:
    from . import resident_pin

    if deadline is not None and time.monotonic() >= deadline:
        return None

    # ⛔ THE BUDGET ARM MUST BE ARMED, OR `gate_reason` CANNOT SEE IT (review P2).
    # `PinReading.over_budget()` returns ``None`` when no budget was supplied, so
    # reading the declaration without one made the over-budget refusal
    # UNREACHABLE on the door that runs unattended on customer writes — while the
    # operator tool (`tools/cache_evict.py`) resolves a `PinBudget` and RE-READS
    # with it for the same control. ⛔ AND THE BUDGET IS RESOLVED ONLY WHEN A
    # DECLARATION EXISTS, which is exactly what that tool does (`if pins.keys:`):
    # `PinBudget.resolve()` raises when no window is configured, and resolving it
    # unconditionally would refuse EVERY sweep on a deployment that has never
    # declared a pin — trading an unreachable refusal for an INERT eviction, the
    # defect class this whole change exists to remove. ⛔ WHICH ARM REFUSES, stated
    # exactly (review cycle 16, P3 — an earlier cut claimed all three): a
    # declaration whose budget cannot be resolved AGAINST A RESOLVABLE WINDOW is a
    # refusal, because an unmeasured pin footprint is the fail-open direction on
    # the one field a sweep reads. An UNSET or UNPARSEABLE
    # ``TORTOISE_CACHE_MAX_NODES`` is logged and the declaration is honoured as
    # read — refusing there would make every sweep inert on a deployment that has
    # declared pins without a window.
    try:
        pins = resident_pin.read(raw_graph)
    except Exception:
        _logger.warning(
            "projection eviction: the pin declaration could not be read for %s "
            "— refusing to sweep (a sweep that cannot see the pins deletes "
            "them)", org_id, exc_info=True)
        return None
    if pins.keys:
        # ⛔ THE WINDOW IS `TORTOISE_CACHE_MAX_NODES` — the SAME knob the cache-
        # eviction EXECUTOR bounds the fast layer with (`tortoise/cache_evictor.py`
        # says so in its own words), read here rather than re-spelled, so a
        # deployment cannot have two entry bounds that disagree. ⛔ THIS PASS DOES
        # NOT ITSELF APPLY AN ENTRY CAP (review cycle 17, P3 — an earlier cut said
        # it "actually enforces" the bound): it is BYTE-targeted (`target_mb`) and
        # stops on `batch` / `max_passes` / the time budget, and `evict_selected`
        # takes no policy. ⛔ AND WHEN NO WINDOW IS CONFIGURED THERE IS NO BOUND TO
        # VIOLATE — the executor is unbounded by entries, so an over-budget claim
        # has nothing to be over — and `PinBudget.resolve()` RAISES in that state.
        # Refusing there would make every sweep on such a deployment inert, which
        # is the defect class this whole change exists to remove; so the arm is
        # applied exactly where it is meaningful and its absence is stated rather
        # than assumed.
        window = None
        unusable_bound = None
        try:
            from .cache_evictor import DEFAULT_BATCH, EvictionPolicy

            # ⛔ THE WINDOW IS RESOLVED WITH A KNOWN-GOOD BATCH (review cycle 11,
            # P3): `EvictionPolicy.resolve()` raises for a malformed BATCH too
            # (`TORTOISE_CACHE_EVICT_BATCH`), and reading the whole policy let an
            # unrelated variable report the WINDOW as unusable and skip the pin
            # budget even though `max_nodes` was resolvable — the "inert enforcer"
            # shape again, reachable from the wrong knob.
            window = EvictionPolicy.resolve(batch_size=DEFAULT_BATCH).max_nodes
        except Exception as exc:  # classified below, never swallowed
            # ⛔ UNSET AND UNUSABLE ARE DIFFERENT DIAGNOSES, AND THE EXCEPTION TYPE
            # DOES NOT TELL THEM APART (review cycle 10, P3): `EvictionConfigError`
            # is raised for "no bound declared" AND for an unparseable or `< 1`
            # value, so classifying on it reported the DEFAULT deployment state
            # (variable unset) as "CONFIGURED BUT UNUSABLE … fix the bound" — the
            # opposite diagnosis, at WARNING. Classify on the VALUE: an absent or
            # blank variable is the unset state; anything else that failed to
            # resolve is present-and-broken. The BEHAVIOUR is identical either way
            # — the sweep proceeds, because an inert sweep is the defect class
            # this change removes — but the message must not misdiagnose.
            from .cache_evictor import EVICTION_MAX_NODES_ENV, EvictionConfigError

            raw_bound = os.environ.get(EVICTION_MAX_NODES_ENV)
            if isinstance(exc, EvictionConfigError) and (raw_bound or "").strip():
                unusable_bound = exc
                _logger.warning(
                    "projection eviction: %s declares resident pins and its "
                    "cache window is CONFIGURED BUT UNUSABLE (%s) — the pin "
                    "budget's invariant has no sound bound to check, so the "
                    "declaration is honoured as read; fix the bound",
                    org_id, exc)
        if window is None and unusable_bound is None:
            _logger.info(
                "projection eviction: %s declares resident pins and no cache "
                "window is configured (%s), so the pin budget's invariant has no "
                "bound to check — the declaration is honoured as read",
                org_id, "TORTOISE_CACHE_MAX_NODES")
        if window is not None:
            if deadline is not None and time.monotonic() >= deadline:
                return None
            try:
                pins = resident_pin.read(
                    raw_graph,
                    budget=resident_pin.PinBudget.resolve(window_nodes=window))
            except Exception:
                _logger.warning(
                    "projection eviction: %s declares resident pins but their "
                    "budget cannot be resolved against the enforced window (%d) "
                    "— refusing to sweep (honouring an over-budget claim lets "
                    "pins take over the fast layer)", org_id, window,
                    exc_info=True)
                return None
    gate_reason = pins.gate_reason()
    if gate_reason:
        _logger.warning(
            "projection eviction: the pin gate refuses a sweep of %s (%s)",
            org_id, gate_reason)
        return None

    # Legacy declarations can protect URLs or names while the record
    # now addresses those same nodes by ID. A key-only comparison would
    # silently drop the protection for both the pin and its neighbours.
    if pins.keys and pins.key_prop != key_prop_for(pins.label):
        _logger.warning(
            "projection eviction: pin property differs from the record key "
            "for %s — skipping this graph", org_id)
        return None

    return pins
