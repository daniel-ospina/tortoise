"""Hybrid search engine for Tortoise — RRF fusion of FTS + vector + structural queries.

Phase 0 (#7748): Foundation — FalkorDB indexes, RRF fusion, degradation chain,
3-tier query classifier, EP batch annotation, and tortoise_fts_query() API.
"""
from __future__ import annotations  # noqa: I001

import contextlib
import contextvars
import functools
import logging
import math
import os
import re
import struct
from decimal import Decimal
from fractions import Fraction
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, asdict, field
from typing import Any, Literal

from .calendar_date import (  # #11646
    _offset_is_impossible,
    calendar_datetime as _calendar_datetime,
)
from .env_truthy import is_truthy
from .ep_visibility import (
    is_id_visible,
    operator_visible_endpoints,
    resolve_visible_ids,
    visible_point_evidence_counts,
)
from .security import (
    entity_label,
    scrub_error_for_log,
    validate_entity_type,
)
from .validity import (  # #2350: ONE read-projection home
    _numeric_bound_names_an_instant,
    window_read_fields,
)
# #4889's fail-loud marker lives beside the producer it describes — see the note
# at its re-export below, where the two guards that once could not both hold in
# THIS file are explained (docs/architecture/STORAGE-ARCHITECTURE.md §13's
# headline sentence put this module at zero occurrences of the object-side
# predicate, and the marker must name it — the arm that re-ran that grep was
# DELETED with `#15474`, and the `#7948` census by `#14948` / `#15732`, so §13's
# read-site rows are hand-measured prose now and nothing reds a spelling here).
from .subject_binding import (
    SUBJECT_BINDING_UNAVAILABLE as SUBJECT_BINDING_UNAVAILABLE,
)
# #8316: the READ half of the stored-embedding shape seam. A caller-supplied
# embedding is stored VERBATIM as a plain Cypher `List` (PR #3018's recorded
# decision) and a read spelled `<alias>.embedding` makes
# `vec.euclideanDistance` raise for the WHOLE `MATCH` — one such node degrades
# the entire dense leg. Every dense read that can MEET a stored `List` must
# normalise through this helper (the HNSW index arm cannot meet one: a `List`
# node is not in the index at all — that cohort gap is #8429).
from .vector_write import stored_embedding_vector_expr

# #1391: terminal (no-longer-current) Point statuses EXCLUDED from every
# default read surface (FTS/vector/structural/operator + sdk query paths).
# #689 excluded only 'retracted'; supersede_point writes 'superseded' +
# 'outdated' (terminal per ONTOLOGY §512), 'deprecated' is used in practice
# (recall_state STATE_EXCLUDED_STATUS, EP criteria) and 'archived' is the
# same family — none must be served as current. Audit/history queries opt in
# via include_terminal (tortoise_fts_query), sdk.query/paginated_query
# (include_retracted=True) or an explicit status= filter.
#
# #2490: the POINT terminal VOCABULARY + WHERE composition live in
# tortoise/live.py (single source of truth — live.py:44
# TERMINAL_EXCLUDED_STATUSES + live.py `_terminal_excluded`). This module
# REBINDS the exported name so downstream consumers (fallback_snapshot) keep
# importing from here while the vocabulary itself never has a second literal
# definition (grep: no second literal terminal vocabulary in this file).
# #3301: the OBJECT family's canonical set is a DIFFERENT vocabulary
# (commit_ops.OBJECT_TERMINAL_STATUSES — no `outdated` member and no Point
# `draft`); `_status_vocab_for` below is the ONE dispatcher between the two
# families, so neither leg re-states the mapping.
from .commit_ops import OBJECT_TERMINAL_STATUSES
from .commit_ops import SUBJECT_TERMINAL_STATUSES  # #1423: the Subject family
# #3359: the capture-level graph-op meter is a ContextVar, and ContextVars do
# not cross into the ThreadPoolExecutor this module runs its retrieval legs on
# — without binding the legs to the caller's metering context, a capture's
# off-thread FTS/vector/structural reads are never counted.
from .graph_ops import bind_metering_context
# #4489: the per-leg retrieval meter. The legs note their OWN executions here
# (trace-INDEPENDENT by design), so a read that never opted into ``leg_trace``
# still reports which legs ran. Stdlib-only at import, so no cycle.
from . import retrieval_metering as _retrieval_metering
from .live import (
    TERMINAL_EXCLUDED_STATUSES,
    _terminal_excluded,
    _terminal_expression,
    _alive_flag,
    epistemic_disjunction,  # #6976: the traversal-position widening
    epistemic_label_queries,  # #6976: the id-anchored per-label sweep
    is_terminal_status,
    status_as_reported,  # #9974 R1: an absent status RENDERS as live
)


def _exclude_status_clause(alias: str,
                           excluded=TERMINAL_EXCLUDED_STATUSES,
                           *,
                           include_outdated_flag: bool = True) -> str:
    """Cypher WHERE fragment excluding ``excluded`` on ``alias`` (plus the
    ``outdated=true`` legacy flag unless ``include_outdated_flag=False``).
    ``excluded=()`` produces the empty string (no exclusion — the
    audit/full-scan opt-in).

    #2490/#3301: this is a thin SHIM. It chooses nothing and composes nothing;
    the vocabulary + flag decision lives in ``_status_vocab_for`` (the ONE
    place the family rule lives) and the composition in
    ``live._terminal_excluded``. The default path is byte-identical to the
    pre-change implementation, so the Point legs do not change.
    """
    if not excluded:
        return ""
    return _terminal_excluded(f"{alias}.status", excluded,
                              include_outdated_flag=include_outdated_flag)


def _status_vocab_for(label: str) -> tuple[frozenset, bool]:
    """#3301: the ONE place the family -> (excluded vocabulary, whether the
    legacy ``outdated`` conjunct applies) decision lives. Every leg calls
    this; none re-states the mapping.

    * ``Point`` -> the canonical ``TERMINAL_EXCLUDED_STATUSES`` and the
      legacy ``outdated`` flag conjunct (Points have both).
    * ``Object`` -> ``commit_ops.OBJECT_TERMINAL_STATUSES`` (the canonical
      OBJECT vocabulary — superseded / deprecated / archived / retracted)
      and NO flag conjunct: no Object writer sets ``outdated``, so the Point
      flag would hide an Object nobody can mark.
    * ``Subject`` -> #1423: ``commit_ops.SUBJECT_TERMINAL_STATUSES`` (the
      terminal members of ONTOLOGY §4.2's Subject vocabulary — superseded /
      deprecated / archived) and no flag conjunct. Before #1423 a Subject
      fell through to the OBJECT set by ACCIDENT of the fallback below while
      every leg's ``label in ("Point", "Object")`` gate skipped it entirely,
      so a superseded team/role/person stayed search-visible.

    The non-Point, non-Subject branch stays a fallback for a future family and
    returns the Object vocabulary — a family added without its own arm is
    therefore filtered with the WRONG vocabulary, which is why the two
    families above are named explicitly rather than inherited.

    #2598: ``draft`` is deliberately in NEITHER set. A draft is CURRENT, not
    dead (``live.CURRENT_POINT_STATUS_VALUES``), so every retrieval leg — and
    therefore ``recall_state``/``tortoise_recall``/``tortoise_search`` — RETURNS
    a draft. Recall never hides one; what #2598 fixed is how it RENDERS: the
    row is badged (``status`` + ``recall_ranking.draft``), carries no computed
    belief while EP has not measured it (``confidence: null`` /
    ``confidence_source: "uncomputed"``), and is ranked after every live row.
    Adding ``draft`` here would silently HIDE staged material instead — the
    opposite of what was asked for.
    """
    if label == "Point":
        return TERMINAL_EXCLUDED_STATUSES, True
    if label == "Subject":
        return SUBJECT_TERMINAL_STATUSES, False
    # #15147: an ``:Event`` carries the same four-word lifecycle as every other
    # knowledge kind (the reversal of #13100), so its read set is the OBJECT
    # family's — the two endings plus the legacy spellings a stored row may still
    # hold, with NO ``outdated`` flag conjunct (no Event writer sets the flag).
    # Named explicitly rather than inherited from the fallback below: an arm that
    # is only right by accident is the #1423 defect, and this file's own docstring
    # says a family added without its own arm is filtered with the WRONG
    # vocabulary. The value is shared with the Object arm because the vocabulary
    # IS the same four words (#11824 S0) — not because one family borrows another.
    if label == "Event":
        return OBJECT_TERMINAL_STATUSES, False
    # #3301: the OBJECT family's canonical set, imported at MODULE level —
    # commit_ops imports only ``.live`` and never ``search_engine``, so this
    # edge is acyclic (a module-level import, not a defensive lazy one).
    return OBJECT_TERMINAL_STATUSES, False


#: #1423: the canonical labels whose retrieval legs apply a terminal-status
#: exclusion. ONE declaration, read by all four legs AND the scope probe — the
#: per-site `("Point", "Object")` literal this replaces is the #2901 class
#: (a hand-written subset at a call site silently omits a family), and it was
#: exactly how `:Subject` stayed unfiltered while `_status_vocab_for` already
#: answered correctly for it. A family added to `_status_vocab_for` must be
#: added HERE too, or its terminal nodes stay search-visible.
#:
#: #15147 adds ``Event``. That is SAFE and is the intended model, not a hard
#: filter: ``excluded_statuses == ()`` / ``include_terminal=True`` is the caller's
#: "ended records IN" option and every leg honours it by emitting NO clause, so an
#: ended decision is hidden from search only when the caller asked for current
#: records — while the BY-NAME read returns it unconditionally. Hiding is a call
#: option, never a field on the record (lifecycle model §2, decision note §8.8).
_STATUS_FILTERED_LABELS: tuple[str, ...] = ("Point", "Object", "Subject", "Event")


# ── Circuit breaker (#249) ──────────────────────────────────────────────────
# Per-strategy breaker: trips after consecutive slow/failed queries so a
# wedged FalkorDB (or a pathological query) stops consuming caller time and
# DB resources. While OPEN the strategy short-circuits to degradation
# (empty results → RRF falls through to the next strategy / TF-IDF fallback).
# HALF_OPEN after cooldown lets exactly one probe through; success closes.
# Thread-safe: strategies run concurrently (degradation_chain's executor)
# and search calls share the module-level breakers.


class _CircuitBreaker:
    """Minimal thread-safe circuit breaker for a search strategy.

    State machine: CLOSED → (fail_threshold failures) → OPEN →
    (cooldown_seconds elapsed) → HALF_OPEN → (probe success) → CLOSED
    or (probe failure) → OPEN. At most one HALF_OPEN probe is in flight.

    A failure from an abandoned leg whose caller tore its handle transport
    down is not backend evidence (#15148); a late failure on a live handle
    still counts, so a wedged backend can still trip the breaker.
    """

    __slots__ = ("fail_threshold", "cooldown_seconds", "_fails", "_open_until",  # noqa: RUF023
                 "_probing", "_lock")

    def __init__(self, fail_threshold: int = 3, cooldown_seconds: float = 30.0):
        self.fail_threshold = fail_threshold
        self.cooldown_seconds = cooldown_seconds
        self._fails = 0
        self._open_until = 0.0  # 0.0 == CLOSED; monotonic deadline while OPEN
        self._probing = False
        self._lock = threading.Lock()

    def _allow_with_probe(self) -> tuple[bool, bool]:
        """(allowed, is_half_open_probe) — the one implementation of allow()."""
        with self._lock:
            if self._open_until == 0.0:
                return True, False  # CLOSED
            now = time.monotonic()
            if now < self._open_until:
                return False, False  # OPEN
            # Cooldown expired → HALF_OPEN; exactly one caller probes.
            if self._probing:
                return False, False
            self._probing = True
            return True, True

    def allow(self) -> bool:
        """True if a query may run: CLOSED, or the single HALF_OPEN probe."""
        return self._allow_with_probe()[0]

    def release_probe(self) -> None:
        """Return a HALF_OPEN probe permit without recording an outcome.

        A read that abandons its probe never records a success or failure; if
        the permit were not released `_probing` would stay True forever and
        latch the breaker shut (#15148).
        """
        with self._lock:
            self._probing = False

    def is_open(self) -> bool:
        """True if the breaker is currently OPEN (read-only status check)."""
        with self._lock:
            return 0.0 < self._open_until and time.monotonic() < self._open_until  # noqa: SIM300

    def record_success(self) -> None:
        with self._lock:
            self._fails = 0
            self._open_until = 0.0
            self._probing = False

    def record_failure(self) -> None:
        with self._lock:
            self._fails += 1
            self._probing = False
            if self._fails >= self.fail_threshold:
                self._open_until = time.monotonic() + self.cooldown_seconds
                logger.warning(
                    "Circuit breaker OPEN for search strategy (%d consecutive failures, "
                    "%.0fs cooldown)",
                    self._fails, self.cooldown_seconds,
                )

    def reset(self) -> None:
        with self._lock:
            self._fails = 0
            self._open_until = 0.0
            self._probing = False


_BREAKERS: dict[str, _CircuitBreaker] = {}
_BREAKERS_LOCK = threading.Lock()


def _breaker(name: str) -> _CircuitBreaker:
    """Get (creating if needed) the circuit breaker for a strategy."""
    with _BREAKERS_LOCK:
        b = _BREAKERS.get(name)
        if b is None:
            b = _CircuitBreaker()
            _BREAKERS[name] = b
        return b


def reset_circuit_breakers() -> None:
    """Reset all breaker state (used by tests and after DB recovery)."""
    for b in _BREAKERS.values():
        b.reset()


def _breaker_allow(name: str) -> bool:
    """True if the strategy may run (breaker CLOSED or the single HALF_OPEN
    probe). A granted HALF_OPEN permit is recorded on the leg's abandonment
    token so an abandoned probe can return it (#15148)."""
    allowed, is_probe = _breaker(name)._allow_with_probe()
    if is_probe:
        token = _LEG_ABANDONMENT.get()
        if token is not None:
            token.note_probe(name)
    return allowed


def _handle_torn_down(graph) -> bool:
    """Structured caller-teardown signal from the graph handle (#15148).

    Never exception text: a projection whose ``close()`` removed its transport
    reports it; a shared host pool outlives the projection and reports false.
    """
    for candidate in (graph, getattr(graph, "_proj", None)):
        if candidate is None:
            continue
        probe = getattr(candidate, "transport_closed", None)
        if callable(probe):
            return bool(probe())
    return False


class _LegAbandonment:
    """Structured abandonment signal for ONE retrieval leg of ONE read.

    Set by the consumer (``degradation_chain`` / ``_leg_executor``) when it
    declines the leg's outcome. A granted HALF_OPEN probe permit is returned at
    abandonment so a discarded probe cannot latch the breaker shut.
    """

    __slots__ = ("_abandoned", "_graph", "_lock", "_probes")

    def __init__(self, graph=None) -> None:
        self._lock = threading.Lock()
        self._abandoned = False
        self._graph = graph
        self._probes: set[str] = set()

    def note_probe(self, name: str) -> None:
        with self._lock:
            self._probes.add(name)
            abandoned = self._abandoned
        if abandoned and self.handle_torn_down():
            self.release_probes()

    def release_probes(self) -> None:
        """Return any HALF_OPEN permits this leg holds (no outcome recorded)."""
        with self._lock:
            probes = tuple(self._probes)
            self._probes.clear()
        for name in probes:
            _breaker(name).release_probe()

    def abandon(self) -> None:
        with self._lock:
            if self._abandoned:
                return
            self._abandoned = True
        # A live-handle probe is still in flight; its outcome will be recorded
        # and must keep the single-probe contract. Only a torn-down handle's
        # outcome is discarded, so only that permit is returned here.
        if self.handle_torn_down():
            self.release_probes()

    def is_abandoned(self) -> bool:
        with self._lock:
            return self._abandoned

    def handle_torn_down(self) -> bool:
        return _handle_torn_down(self._graph)


_LEG_ABANDONMENT: contextvars.ContextVar[_LegAbandonment | None] = (
    contextvars.ContextVar("tortoise_leg_abandonment", default=None))


def _bind_leg_abandonment(token: _LegAbandonment, fn):
    """Run ``fn`` in the worker thread under its leg's abandonment token."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        reset = _LEG_ABANDONMENT.set(token)
        try:
            return fn(*args, **kwargs)
        finally:
            _LEG_ABANDONMENT.reset(reset)

    return wrapper


def _breaker_record(name: str, success: bool) -> None:
    """Record an outcome. Success closes the breaker; failure counts toward
    tripping (a HALF_OPEN probe that fails re-opens immediately).

    A failure from an abandoned leg whose caller tore the handle's transport
    down (#15148) is not backend evidence: it must not poison the shared breaker
    for every tenant. A failure from a leg whose handle is still live — a
    genuinely wedged backend timing out after the read deadline — still counts,
    preserving the wedged-DB protection.
    """
    token = _LEG_ABANDONMENT.get()
    if (token is not None and not success and token.is_abandoned()
            and token.handle_torn_down()):
        logger.debug(
            "ignoring %s breaker failure from a teardown-abandoned leg", name)
        token.release_probes()
        return
    b = _breaker(name)
    if success:
        b.record_success()
    else:
        b.record_failure()

logger = logging.getLogger(__name__)


# ── #15905: actionable query-cap refusals ───────────────────────────────────
# A bounded search/query path that hits its cap must NAME the cap, the numeric
# limit and the narrowing action — never let a caller retry the same oversize
# query blindly (#8447's refusal clause, one step earlier than a truncation
# marker). :func:`format_cap_error` is the ONE spelling; :class:
# `QueryCapExceededError` carries it for callers that want an exception.


def format_cap_error(cap_name: str, limit_value, *,
                     observed=None, hint: str = "") -> str:
    """An actionable cap-refusal message: the exact cap, the limit, the hint.

    ``cap_name`` names the bound (``timeout_ms``, ``limit``, ``corpus_cap``);
    ``limit_value`` is the numeric value the path enforces; ``observed`` is the
    measured value when one exists (an elapsed ms, a row count); ``hint`` is the
    concrete narrowing action for the caller.
    """
    msg = f"query cap exceeded: {cap_name}={limit_value}"
    if observed is not None:
        msg += f" (observed={observed})"
    if hint:
        msg += f" — {hint}"
    return msg


class QueryCapExceededError(ValueError):
    """A bounded search/query path hit its cap and refused to answer (#15905).

    Raised by the bounded query entry points when a caller's ``limit`` is
    outside the enforced 1-10000 cap (see :meth:`TortoiseSDK._tortoise_fts_query`,
    ``_recall_state`` and ``_recall_gaps``), instead of silently reinterpreting
    the ask. The post-hoc timeout and corpus-cap warnings keep their recorded
    log-and-continue/decline contracts (#561, #8486) and format through
    :func:`format_cap_error` too. The message always names the cap, the limit,
    the observed value and the narrowing action. Subclasses ``ValueError`` for
    parity with the existing limit-validation contract.
    """

    def __init__(self, cap_name: str, limit_value, *,
                 observed=None, hint: str = ""):
        self.cap_name = cap_name
        self.limit_value = limit_value
        self.observed = observed
        self.hint = hint
        super().__init__(format_cap_error(
            cap_name, limit_value, observed=observed, hint=hint))


# ── Data model ───────────────────────────────────────────────────────────────

@dataclass
class SearchScores:
    fts: float | None = None
    vector: float | None = None
    structural: float | None = None
    rrf: float = 0.0


#: Per-arm raw-score floors accepted by :func:`validate_min_scores` (#16914).
#: ``structural`` scores a constant (no relevance signal) and ``rrf`` is the
#: fused rank score — neither is a raw per-arm floor.
MIN_SCORE_ARMS = frozenset({"vector", "fts"})


def validate_min_scores(min_scores: Mapping[str, object] | None) -> dict[str, float]:
    """Validate internal per-arm raw-score floors (#16914).

    Floors name raw arm scores (``vector`` cosine similarity, ``fts`` lexical
    score). Unsupported keys are refused with ``ValueError`` rather than
    silently ignored, matching the strict floor contract of the per-arm search
    surfaces. ``None`` (the default) returns an empty floor map so existing
    callers are unchanged. A ``None`` value for a supported arm is treated as
    unset.
    """
    if min_scores is None:
        return {}
    if not isinstance(min_scores, Mapping):
        raise ValueError(
            "min_scores must be a mapping of arm name to a numeric floor, "
            f"got {type(min_scores).__name__}")
    unknown = sorted(str(k) for k in min_scores if k not in MIN_SCORE_ARMS)
    if unknown:
        raise ValueError(
            f"unsupported min_scores key(s): {', '.join(unknown)}; supported "
            "keys are 'vector' and 'fts' (#16914)")
    floors: dict[str, float] = {}
    for arm in sorted(MIN_SCORE_ARMS):
        if arm not in min_scores:
            continue
        raw = min_scores[arm]
        if raw is None:
            continue
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            raise ValueError(
                f"min_scores[{arm!r}] must be a finite non-negative number, "
                f"got {raw!r}")
        floor = float(raw)
        if not math.isfinite(floor) or floor < 0.0:
            raise ValueError(
                f"min_scores[{arm!r}] must be a finite non-negative number, "
                f"got {raw!r}")
        floors[arm] = floor
    return floors


def apply_min_scores(
    raw_results: Mapping[str, Sequence[tuple[str, float]]],
    min_scores: Mapping[str, object] | None,
) -> tuple[dict[str, list[tuple[str, float]]], set[str]]:
    """Prune raw leg lists by per-arm floors before RRF fusion (#16914).

    Each floor prunes only its OWN arm; a candidate rejected by one arm still
    survives through any other arm. Empty arms are dropped (the degradation
    chain's non-empty-leg invariant), and the set of arms a floor emptied is
    returned so the caller can treat that as a relevance verdict rather than a
    leg failure.
    """
    floors = validate_min_scores(min_scores)
    if not floors:
        return {name: list(rows) for name, rows in raw_results.items()}, set()
    filtered: dict[str, list[tuple[str, float]]] = {}
    pruned: set[str] = set()
    for arm, rows in raw_results.items():
        floor = floors.get(arm)
        if floor is None:
            filtered[arm] = list(rows)
            continue
        kept = [(pid, score) for pid, score in rows if score >= floor]
        if kept:
            filtered[arm] = kept
        else:
            pruned.add(arm)
    return filtered, pruned


def filter_fallback_min_scores(
    hits: Sequence[dict],
    min_scores: Mapping[str, object] | None,
) -> list[dict]:
    """Apply per-arm floors to degraded-fallback hits (#16914).

    Each floor prunes only the arm whose raw score the hit carries —
    ``scores.vector`` for a dense embedder fallback, ``scores.fts`` for the
    sparse lexical fallback — the same per-arm rule :func:`apply_min_scores`
    applies to the primary legs. A hit with no raw score on a floored arm is
    left untouched, mirroring the primary path where an arm's floor prunes only
    that arm's own rows.
    """
    floors = validate_min_scores(min_scores)
    if not floors:
        return list(hits)
    kept: list[dict] = []
    for hit in hits:
        scores = hit.get("scores") or {}
        if all(
            raw is None or float(raw) >= floor
            for arm, floor in floors.items()
            for raw in [scores.get(arm)]
        ):
            kept.append(hit)
    return kept


# ── #3276: honest EP measurement state ──────────────────────────────────
# ``has_ep`` means "a NON-BASELINE α is persisted for this claim" — R3's
# predicate, on the STORED columns. Three things that is NOT:
#   * not "a persisted prior exists" — a #2199 declared baseline DOES persist
#     `ep_alpha` (Beta(3,1), prior mean 0.75) and must NOT set this, which is
#     the whole distinction #3276 exists to draw;
#   * ⛔ not "EP has MEASURED this claim" — a direct
#     `update_point(posterior_alpha=…)` stamps it with NO EP pass anywhere, and
#     the legacy `ep_alpha` arm is written by a prior stamp; the flag must not
#     overclaim a measurement;
#   * not the claim's STATE — read :attr:`ep_state` for that (R2).
# The two came apart when #2199 began stamping a kind-derived
# baseline (ep_alpha/ep_beta, baseline_set=true, baseline_source=
# 'system-default') on decide parts at CREATE: every never-measured decision
# then read has_ep=True at the prior mean (0.75), so the #2206 relevance gate
# could not tell "we decided this" from "nobody measured this".
#
# A claim carries a persisted α when EP flushed one (`posterior_alpha` — which
# a direct `update_point(posterior_alpha=…)` ALSO writes, so this is not
# evidence of an EP pass), or when it carries a persisted ep_alpha that is NOT a
# #2199 baseline (legacy EP-prior back-compat).
# PRIOR-ONLY (has_ep=False, baseline=True): a declared baseline whose RESOLVED
# state is ``baseline`` — its value is the declared prior mean when no mirror
# leads R1, and the MIRROR's value when one does; explicitly NOT a measured
# confidence. Neither `baseline` nor `has_ep` is a
# STATE: the same two flags are also False for a mirror-only claim and for a
# terminal claim, and a declared baseline can be False on both while the state
# is `absent`. Read :attr:`ep_state`; the contract is the three rules below,
# NOT a list of shapes (every list of shapes this comment has ever carried was
# later falsified by a shape beside the one it named).
#
# ── THE CONTRACT: three rules ────────────────────────────────────────────────
# R1 VALUE (``confidence_mean`` / :func:`belief_value`) — the `n.confidence`
#    MIRROR when it is a readable probability; else α/(α+β) when BOTH operands
#    are readable, non-negative and sum to > 0; else ``None``. The mirror LEADS,
#    so every shape with a READABLE mirror has a value (`16.0`, `-1.0`, `"abc"`
#    and `true` are NOT readable — see :func:`belief_mirror`).
# R2 STATE (:attr:`ep_state` / :func:`ep_state`) — ``absent`` if and only if R1
#    answers ``None``; otherwise ``measured`` when :func:`ep_measured_cypher` is
#    true, else ``baseline``. ⛔ The predicate, spelled out because a paraphrase
#    of it has been wrong more than once: `posterior_alpha IS NOT NULL OR
#    (ep_alpha IS NOT NULL AND NOT baseline_set)` — `baseline_set` gates the
#    `ep_alpha` ARM only, so a claim with BOTH a declared baseline and a
#    persisted `posterior_alpha` is ``measured``. THEN the #2490 fold,
#    :func:`ep_state_resolve` — see below, it is applied AFTER the persisted
#    columns are read.
# R3 FLAGS — ``has_ep``/``measured`` = :func:`ep_measured_cypher` on the stored
#    columns, forced False for a terminal claim (#2490). ``baseline`` (the
#    :class:`EpBreakdown` FIELD, not :func:`ep_baseline_cypher`) =
#    ``baseline_set`` AND NOT measured AND NOT terminal AND the RESOLVED state
#    is ``baseline``. That formula IS the contract — read it, and do not
#    paraphrase it into a claim about one cause: it folds in the α predicate
#    (`NOT measured`), the #2490 gate (`NOT terminal`) and R1's presence rule
#    (the resolved state), so the flag is False beside ``absent``, False for a
#    declared baseline made degenerate (0/0), and False for a declared baseline
#    that is terminal or whose stored α makes the state ``measured``.
#
# ⛔ The #2490 FOLD is a step, not a column: a ``measured`` state on a claim the
# caller did not measure (terminal) becomes ``baseline``, because the decayed
# posterior IS a stored value; ``absent`` and ``baseline`` pass through
# unchanged — a BORN-terminal claim (created terminal, never had a belief) stays
# ``absent``, and a terminalising WRITE stamps the decayed 0.5/1.0/1.0 so that
# row is ``baseline`` with 0.5.
#
# Worked examples of the corner shapes, derived from R1–R3 (NOT additional
# rules). `has_ep`/`baseline` are the two :class:`EpBreakdown` flags — computed
# by :func:`annotate_ep_batch`, so the store-level tests are what pin those two
# columns, while the unit-level table test pins predicate/state/mean.
# ``tests/test_11702_absent_belief_state.py`` pins every row; if this table and
# that file ever disagree, the file is right:
#
#   shape (stored columns / caller)     has_ep  baseline  ep_state   mean
#   nothing persisted                   False   False     absent     None
#   mirror only (0.95)                  False   False     baseline   0.95
#   β column only                       False   False     absent     None
#   β column only + mirror 0.95         False   False     baseline   0.95
#   half pair (α=0.5)                   True    False     absent     None
#   half pair + mirror 0.95             True    False     measured   0.95
#   (0, 0) stored pair                  True    False     absent     None
#   (0, 0) stored pair + mirror 0.95    True    False     measured   0.95
#   negative pair (-1, 3)               True    False     absent     None
#   unreadable α ("abc")                True    False     absent     None
#   unreadable α ("abc") + mirror 0.95  True    False     measured   0.95
#   declared baseline (2, 1)            False   True      baseline   0.6667
#   declared baseline (2, 1) + mirror   False   True      baseline   0.95
#   declared 0/0 (degenerate)           False   False     absent     None
#   declared 0/0 + mirror 0.95          False   True      baseline   0.95
#   terminal, decayed to (1,1) + 0.5    False   False     baseline   0.5
#   born-terminal, never had a belief   False   False     absent     None
#   measured pair (α=3, β=1)            True    False     measured   0.75

def ep_measured_cypher(alias: str) -> str:
    """Cypher boolean: a NON-BASELINE α is persisted on the :Point at ``alias``
    (#3276) — R3's predicate, read off the STORED columns.

    ⛔ NOT an EP receipt, and not "did EP measure this?": `posterior_alpha` is
    also written by a direct `update_point`, and the legacy `ep_alpha` arm is
    written by a prior stamp.
    """
    return (f"({alias}.posterior_alpha IS NOT NULL "
            f"OR ({alias}.ep_alpha IS NOT NULL "
            f"AND NOT coalesce({alias}.baseline_set, false)))")


def ep_baseline_cypher(alias: str) -> str:
    """Cypher boolean: ``alias`` carries a #2199 baseline prior (#3276)."""
    return f"coalesce({alias}.baseline_set, false)"


def ep_prior_only_cypher(alias: str) -> str:
    """Cypher boolean: ``alias`` is PRIOR-ONLY — the ``'baseline'`` state of
    :func:`ep_measurement_state` (#3415).

    The third predicate of the three-state vocabulary: a declared #2199
    baseline with NO EP measurement. NOT the same as "unmeasured" — an
    unmeasured claim carries no persisted prior at all. With NO readable
    ``n.confidence`` mirror it reads ``absent`` with a `None` confidence_mean
    (since #11702 — not a neutral 0.5); with one it reads ``baseline`` at the
    mirror's value, which is why the mirror-only row is ``unmeasured``
    internally and ``baseline`` in the read STATE vocabulary. This helper
    answers false for that row either way, since ``baseline_set`` is unset and
    it never reads the mirror. A prior-only claim's confidence_mean IS the
    declared PRIOR mean — or the mirror's value when the claim also carries a
    readable ``n.confidence``, because R1 leads (stated above
    `ep_measured_cypher`). The predicate above is about the STORED columns; it
    never promises which number wins.

    Kept textually in step with the Python twin: for every combination of
    (posterior_alpha, ep_alpha, baseline_set) this helper is true iff
    ``ep_measurement_state(...) == 'baseline'`` — including the rows where
    ``baseline_set`` is true and ``ep_alpha`` is NULL (the twin calls those
    prior-only too, since ``baseline_set`` alone disqualifies "measured").
    """
    return (f"({alias}.posterior_alpha IS NULL "
            f"AND coalesce({alias}.baseline_set, false))")


def ep_measurement_state(*, posterior_alpha, ep_alpha,
                         baseline_set: bool) -> str:
    """Python twin of :func:`ep_measured_cypher` / :func:`ep_prior_only_cypher`:
    'measured' | 'baseline' | 'unmeasured' (#3276).

    Pure measurement predicate — it does NOT know about the #2490 terminal
    override, which each read surface applies on top (a terminal claim is
    forced to has_ep=False/measured=False/baseline=False regardless of the
    persisted columns)."""
    if posterior_alpha is not None or (ep_alpha is not None and not baseline_set):
        return "measured"
    return "baseline" if baseline_set else "unmeasured"


# ── #11702: ABSENT belief state has a NAME, and NO value ────────────────────
# `ep_measurement_state` answers the internal predicate question — *is an α
# column persisted?* (NOT "did EP measure this?": a direct
# `update_point(posterior_alpha=…)` returns 'measured' with no EP pass
# anywhere, so it is a storage shape, not an EP receipt).
# A read/rank surface needs a different, blunter answer: *is there a READABLE
# belief here at all?* — because for a claim that has none there is no number
# to report, and inventing one is the defect #11702 names. The two questions
# diverge on a persisted α that yields no mean (a half pair, a 0/0 pair): that
# row is 'measured' as a PREDICATE and `absent` as a STATE.
# The recorded rule is
# `docs/architecture/SEARCH-ARCHITECTURE.md` §6.3: **absent state is `null`
# with `ep_state: "absent"`, never 0.5 — a value the ranker refuses to order
# on.**
#
# The state vocabulary and the internal predicate answer DIFFERENT questions,
# so they are NOT inter-translatable: a legacy `n.confidence` mirror alone is
# `unmeasured` internally yet `baseline` here (value 0.95), and an α-ONLY half
# pair is `measured` internally yet `absent` here (no mean) — the β-only half
# pair is `unmeasured` internally and `absent` here, because the predicate reads
# a non-baseline α. The
# two spellings meet in exactly one place — :func:`ep_state` — which is why they
# cannot drift into two vocabularies; it is not because they name the same
# state.
EP_STATE_MEASURED = "measured"
EP_STATE_BASELINE = "baseline"
EP_STATE_ABSENT = "absent"


#: FalkorDB's `toFloat` REFUSES a stored Boolean ("Type mismatch: expected
#: String, Integer, Float, or Null but was Boolean", measured) and takes the
#: whole QUERY down with it, so a single `update_point(confidence=True)` — which
#: the API accepts — would break every belief read on the batch. `CASE` is
#: evaluated EAGERLY in FalkorDB (measured: `CASE WHEN toString(x) IN ['true',
#: 'false'] THEN null ELSE toFloat(x) END` still raises on a bool), so the
#: guard has to sit INSIDE the coercion's argument: the inner `CASE` maps a
#: Boolean to null and everything else to itself, and `toFloat(null)` is null.
#: The `toString` test is the only type discriminator available (a numeric
#: comparison against a Boolean is NULL, and against a numeric STRING also
#: NULL, so comparison cannot tell them apart — but `toFloat` works on the
#: string and raises on the bool).
#:
#: ⛔ `toFloat` and `toString` are the RAISING spellings, and a stored LIST is
#: the second type they refuse ("Type mismatch: expected String, Integer,
#: Float, or Null but was List", measured). A pre-guard node carrying
#: `[0.7]` therefore took the presence predicate down — and because every
#: belief expression in this module goes through THIS template, one such row
#: blanked a whole batch: measured at `be229efdb7df`, a healthy `(3, 1)` claim
#: beside it read `absent` on `StateRanker` (`StateRanker signal fetch failed
#: (point): Type mismatch: …`), which is the batch-scope conflation #11702
#: removes. The `*OrNull` twins answer NULL for every type these two refuse
#: (measured: `toFloatOrNull(<List>)` → null, `toStringOrNull(<List>)` → null)
#: and are identical for every type they accept, so the coercion is TOTAL.
NUMERIC_OPERAND_CYPHER_TEMPLATE = (
    "toFloatOrNull(CASE WHEN toStringOrNull({operand}) IN ['true', 'false'] "
    "THEN null ELSE {operand} END)")

#: The decimal grammar BOTH twins accept for a STRING operand. Python's
#: ``float()`` and FalkorDB's ``toFloat`` do not parse the same language, and the
#: differences are not cosmetic:
#:
#: * ``float("0.7 ")`` is 0.7 and ``toFloat("0.7 ")`` is null — a trailing space
#:   (a value copied out of a form or CSV) was a measured 0.7 in the `ep` block
#:   and `absent` in every ranker beside it;
#: * ``toFloat("Infinity")`` is ``inf`` while `numeric_operand` answers ``None``
#:   for it (the finiteness guard) — that spelling put a fabricated
#:   maximum-certainty 1.0 on `graph_ranking` for a claim with no readable
#:   belief, and `0.0` from `recall_ranking`, beside `absent` in the `ep` block:
#:   three answers.
#:
#: So the string spelling is pinned to a DECIMAL literal or a HEX float, the
#: intersection of the two GRAMMARS (`_FLOAT_LITERAL` / `_HEX_FLOAT_LITERAL`,
#: the latter read by ``float.fromhex`` — the parser the store's own
#: ``toFloat("0x1p4") == 16.0`` shares) — and, in `numeric_operand`, of the two
#: RANGES, which apply to BOTH spellings alike. A hex literal is therefore a
#: number to both twins; a stored belief MIRROR may still refuse one, but for
#: the other reason (`belief_mirror`'s probability band, not the grammar).
#: `toFloat` parses a string into a **float32** (measured 4.20.6:
#: `toFloat("0.7")` is `0.699999988079071`) and answers null outside the normal
#: float32 range, so magnitude is part of the same pin: `"1e308"` and `"1e39"`
#: are null there, and `"1e-40"` is null there too. A string outside either is
#: ABSENT on both twins.
#: Measured `toFloat` grammar: leading whitespace is skipped, trailing is not
#: (`" 0.7"` parses, `"0.7 "` does not). Hex floats (`"0x1p4"` → 16.0) and the
#: `Infinity`/`nan` spellings parse there too; the hex float is READ by both
#: twins (`_HEX_FLOAT_LITERAL` + `float.fromhex`, under the same float32 window
#: as a decimal), the second is nulled by the finiteness guard in
#: `numeric_operand_cypher`.
#: The float32 NORMAL range a STRING operand must land in to be readable in
#: Cypher: `toFloat`/`toFloatOrNull` parse a string as a float32 and answer null
#: rather than a number when the correctly-rounded result would not be a normal
#: float32 — that is what `strtof` does, and `ERANGE` is what makes it null.
#: Measured on 4.20.6, both twins side by side:
#:
#: * over range → null: `"3.4028236e38"`, `"1e39"`, `"1e308"`, `"1e309"`,
#:   `"1e400"`;
#: * in range → value: `"3.4028235e38"` (max), and `"3.40282355e38"`, which
#:   ROUNDS DOWN to max — hence `struct` packing in `_string_operand` rather
#:   than a plain double comparison, which would call that literal absent here
#:   and readable there;
#: * under range → null: `"1e-38"`, `"1e-40"`, `"1e-320"`, `"1.4e-45"`, and a
#:   SUBNORMAL's 16-digit `repr()` (`"1.401298464324817e-45"`) — the edge is the
#:   LITERAL's exactness, not the magnitude: that same value written out to all
#:   149 digits READS, because then the text names 2**-149 exactly. See
#:   `_string_operand` and `_F32_UNDERFLOW_READ_FLOOR`;
#: * in range → value: `"1.1754944e-38"` (min normal), `"1.2e-38"`, `"1e-37"`,
#:   and — measured — `"1.175494316e-38"`, which is BELOW min-normal and still
#:   reads; the read band ends a quarter of a subnormal ULP below min-normal.
_FLOAT32_MIN_NORMAL = 1.1754943508222875e-38
_FLOAT32_MAX = 3.4028234663852886e38
#: The float32 OVERFLOW rounding boundary: the exact midpoint between
#: ``_FLOAT32_MAX`` and ``2**128``. `strtof` reads a literal STRICTLY below it
#: (rounding DOWN to max) and answers null at or above it (the rounding goes to
#: ``2**128``, which is not a float32). Measured on FalkorDB 4.20.6:
#: ``'0x1.ffffffp127'`` IS this midpoint and is null, ``'0x1.fffffefffffffp127'``
#: is one float32 ULP below and reads as max, and the DECIMAL
#: ``'3.4028235677973366e38'`` reads even though its nearest DOUBLE is exactly on
#: the midpoint — which is why this edge cannot be decided from the double.
_FLOAT32_OVERFLOW_MIDPOINT = 2 ** 128 - 2 ** 103
#: The cheap CEILING that keeps the exact-literal parse bounded. A literal whose
#: DOUBLE is above ``2**128`` cannot be below the overflow midpoint (a double ULP
#: at this magnitude is ~2**75, far smaller than the distance to the boundary), so
#: the parse is skipped there and the answer is `None` — the same answer, without
#: building `10**exp`. Without this guard the parse is reachable with an UNBOUNDED
#: exponent: `numeric_operand("1e10000000")` — a stored string operand, which is
#: exactly the population this coercion exists for — took 7.5 s (measured) and
#: `"1e100000000"` grew superlinearly, while the store answers `null` for both and
#: the pre-overflow-branch code answered `None` in microseconds. This is the
#: DECIMAL cheap bound; the hex path has its own inside
#: `_exact_literal_fraction`, and it bounds the value's MAGNITUDE rather than the
#: exponent as written (#11897 — `4 * significant + exponent - 4 * fraction`, the
#: cost of the reconstruction, so a cancelling spelling is not refused).
_FLOAT32_OVERFLOW_CEILING = 2.0 ** 128
#: The LOWEST literal magnitude the store still READS although it is not a
#: float32: one quarter of a subnormal ULP (2**-149) below min-normal. The read
#: band is everything from here upward — at or above this value an inexact
#: literal rounds UP to min-normal, so it is not a subnormal after rounding and
#: `strtof` does not set ERANGE. Below it the rounded result IS subnormal and an
#: inexact literal answers null. Pinned by measurement, not derived — see
#: `_string_operand`'s table: at exactly this offset (`0x1ffffffp-151`) the store
#: reads, and half a subnormal ULP below min-normal (`0x1fffffep-151`,
#: `0xffffffp-150`) it answers null.
_F32_UNDERFLOW_READ_FLOOR = _FLOAT32_MIN_NORMAL - 2.0 ** -151
#: A literal whose MANTISSA is all zeros — the only kind that reads as a zero
#: NUMBER. `"1e-400"` is not one: `float()` makes it zero because it underflowed,
#: and `toFloat` answers null for it.
#: A HEX float, the other spelling the store parses (`toFloat("0x1p4")` is 16.0,
#: measured) and the one `float.fromhex` shares with it — including the `0x`
#: prefix, which is what keeps `"abc"` (a valid hex DIGIT string, 2748.0 to
#: `fromhex`) out: the store answers null for it, so Python must too. Trailing
#: whitespace is refused by both (`"0x1p4 "` is null there).
_HEX_FLOAT_LITERAL = re.compile(
    r"\s*[+-]?0[xX][0-9a-fA-F]*(?:\.[0-9a-fA-F]*)?(?:[pP][+-]?[0-9]+)?\Z",
    re.ASCII)
#: A hex literal whose MANTISSA is all zeros — the only kind that reads as a zero
#: number (`"0x1p-9999"` underflows to zero in Python and is null to the store).
_ZERO_HEX_LITERAL = re.compile(
    r"\s*[+-]?0[xX]0*(?:\.[0]*)?(?:[pP][+-]?[0-9]+)?\Z", re.ASCII)
_ZERO_LITERAL = re.compile(r"\s*[+-]?0*(?:\.0*)?(?:[eE][+-]?[0-9]+)?\Z",
                           re.ASCII)
#: `re.ASCII` is load-bearing on both patterns: without it `\s` matches Unicode
#: spaces that `float()` skips and `strtof` does not — `"\u00a00.7"` (a value
#: pasted out of a spreadsheet) was 0.7 in Python and null to the store, the same
#: twin split this grammar exists to prevent — and `[0-9]`/`\d` stay Latin,
#: which is what the store parses.
_FLOAT_LITERAL = re.compile(r"\s*[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)"
                            r"(?:[eE][+-]?[0-9]+)?\Z", re.ASCII)


def numeric_operand_cypher(operand: str) -> str:
    """Cypher: the TOTAL numeric coercion for one RAW column expression.

    #11702 cycle 16. `ep_has_belief_cypher` compared the raw coalesced operand
    to `0` while `belief_mean_cypher` coerced with `toFloat`, so a
    NUMERIC-STRING operand made the presence conjunction NULL and the claim read
    `absent` in Cypher, `measured` in Python, in the same query that computed a
    mean of 0.7 and a variance of 0.105. One claim, two states, the vocabulary
    contradicting itself. (The shape PRE-DATES the cycle-20 write guard, which
    refuses a string belief at `_sanitize_props` — it arrives now only from rows
    written before that guard, or by raw Cypher. It is still the population this
    coercion exists for.)

    Non-numeric text (`"abc"`), a stored Boolean, a stored LIST, `null` and the
    empty string all answer NULL, which the presence rule turns into ABSENT —
    matching :func:`numeric_operand`, the Python twin.
    """
    coerced = NUMERIC_OPERAND_CYPHER_TEMPLATE.format(operand=operand)
    # …and it must be FINITE. `toFloat` accepts spellings Python does not —
    # measured: `toFloat("Infinity")` is `inf`, which made a claim with no
    # readable belief read `mean 1.0` (maximum certainty) on `graph_ranking`
    # and `0.0` on `recall_ranking` beside `absent` in the `ep` block. There is
    # no `isfinite` in FalkorDB, so the finite range is spelled as two
    # comparisons; a NaN makes both NULL, so it falls to the ELSE too.
    # The bound is the DOUBLE MAX (`sys.float_info.max`), not `1e308`: a stored
    # `1.7e308` is a perfectly finite double and `_beta_mean` has an
    # overflow-free identity for exactly that pair — bounding at `1e308` nulled
    # it and re-broke `test_every_ranker_reads_an_overflowing_pair_the_same_way`.
    return (f"CASE WHEN {coerced} <= 1.7976931348623157e308 "
            f"AND {coerced} >= -1.7976931348623157e308 "
            f"THEN {coerced} ELSE null END")


def _float32(val: float):
    """The float32 a STRING operand becomes in the store, or None.

    `strtof` — what `toFloat`/`toFloatOrNull` use on a string — rounds to a
    float32, so THIS is the value the store serves for a string property, and it
    is the value every band/compare on such a property must be decided on.
    Returns None when the rounding overflows (past float32's rounding boundary)
    or is not finite.
    """
    try:
        rounded = struct.unpack("<f", struct.pack("<f", val))[0]
    except (OverflowError, ValueError):
        return None
    return rounded if math.isfinite(rounded) else None


def _f32_neighbour(value: float, step: int) -> float:
    """The float32 one ULP above (``step=+1``) or below (``-1``) ``value``.

    #11702 cycle 30: the UNSIGNED bit pattern is monotonic in the VALUE only for
    non-negative floats. For a negative one it runs the other way — more
    negative means a LARGER unsigned pattern — so `bits + step` moved toward
    zero: asked for the neighbour of ``-1.0`` on the ``-1`` side it answered
    ``-0.99999994``, i.e. a value on the opposite side of the input. In
    :func:`_f32_from_literal` that made the midpoint test compare the double
    against a distance that was not the distance to the real neighbour, so a
    NEGATIVE string operand sitting exactly on a float32 midpoint fell through
    to the plain double rounding `_f32_from_literal` exists to remove (the
    store's `strtof` reads the literal, not the double) — the negative mirror of
    the presence split that function was written for. Zero is its own case: the
    neighbour of `+0.0` is not an unsigned step past a pattern that carries a
    sign bit.
    """
    if value == 0.0:
        smallest = struct.unpack("<f", struct.pack("<I", 1))[0]
        return smallest if step > 0 else -smallest
    bits = struct.unpack("<I", struct.pack("<f", value))[0]
    if bits & 0x80000000:                  # negative: the pattern DECREASES up
        return struct.unpack("<f", struct.pack("<I", bits - step))[0]
    return struct.unpack("<f", struct.pack("<I", bits + step))[0]


#: The PARTS of a hex-float literal, for EXACT reconstruction as a `Fraction`.
#: `_HEX_FLOAT_LITERAL` decides whether the store reads the spelling; this one
#: only decomposes a literal that is already admitted, so it cannot widen the
#: grammar.
_HEX_LITERAL_PARTS = re.compile(
    r"[ \t]*(?P<sign>[+-]?)0[xX](?P<int>[0-9a-fA-F]*)"
    r"(?:\.(?P<frac>[0-9a-fA-F]*))?(?:[pP](?P<exp>[+-]?[0-9]+))?\Z",
    re.ASCII)

#: How far a hex literal's reconstructed VALUE may run, in binary MAGNITUDE BITS,
#: before exact reconstruction is skipped. It is NOT a cap on the exponent as
#: written (#11897): a long mantissa cancels a large `p` exponent, so
#: `"...p-4249"` can name a float32 subnormal and `"...p-4204"` can name MAX.
#: The midpoint branch needs a FINITE float32 target, so a literal this large is
#: nowhere near it; the bound exists so a malformed literal cannot ask for
#: `Fraction(2) ** 10**9`.
#:
#: ⛔ #11897: the bound it REPLACED measured the exponent as WRITTEN, so a
#: literal whose mantissa cancelled that exponent —
#: `"0x" + format((2**24+1) * 2**4076, "x") + "p-4100"`, exactly 1 + 2⁻²⁴, which
#: the store serves as `1.0` — was refused for having `|exponent| > 4096`, and
#: the three call sites answered that `None` with ABSENT.
_EXACT_FRACTION_MAX_EXP = 4096


def _exact_literal_fraction(raw: str):
    """The literal's EXACT value as a `Fraction`, or None (#11702).

    `Fraction(Decimal("1.0000000596046448"))` reads a DECIMAL literal exactly,
    which is what the midpoint rule needs — and it does so for a literal of ANY
    length: `Fraction("<4301 digits>")` raises `ValueError` because CPython caps
    int↔str conversion (`sys.get_int_max_str_digits`), while `Decimal` parses the
    digits and `as_integer_ratio` never converts them back to a string. That
    limit is reachable from a stored operand (a `repr()` padded with trailing
    fractional zeros keeps its value and its spelling), and the old fallback then
    DISCARDED the literal and answered from the double — the rounding this
    function exists to remove, in both directions (measured: the 1 + 2⁻²⁴
    midpoint spelled with 4,400 trailing zeros served `1.0`, maximum certainty,
    beside the store's `absent`).

    Hex literals are reconstructed through `int(digits, 16)`, which is EXEMPT
    from that cap (it applies to non-power-of-two bases only), and bounded by
    `_EXACT_FRACTION_MAX_EXP` — on the value's MAGNITUDE, which is what bounds
    the cost, not on the exponent as written (#11897: a 4,000-bit mantissa
    cancels a `p-4100` back to 1 + 2⁻²⁴, and bounding the spelling refused a
    value the store serves).
    ⛔ The `p` EXPONENT is DECIMAL and is NOT exempt from that cap: an exponent
    zero-padded to 4,300+ characters — the same cheap padding any stored operand
    can carry — raised `ValueError` inside `int(...)`, and
    `annotate_ep_batch`'s blanket handler turned that single row into `{}` for
    the WHOLE batch, so every claim in the response read `absent`, measured ones
    included. Its leading zeros are therefore stripped before the conversion
    (which cannot change the exponent's value), and the conversion itself is
    guarded so that a token still past the cap after stripping answers `None`
    rather than raising. The two guards are independent on purpose: the strip and
    the guard make the CONVERSION safe, the magnitude bound makes the
    RECONSTRUCTION cheap, and #11897 and #11702 each needed one.
    ⛔ Do NOT replace the guard with a DIGIT-LENGTH short-circuit
    (``len(exp_digits) > len(str(_EXACT_FRACTION_MAX_EXP))``): a length bound is
    grammar-shaped, not value-shaped, so it refuses a literal by the SPELLING of
    its exponent even when the value's magnitude is inside the bound — a
    five-digit exponent cancelled by a long mantissa.
    ``"0x0." + "0"*1476 + "1p10000"`` is such a literal: its magnitude_bits is
    exactly 4096, the bound itself (the value is ``2**4092``), and the length form
    answered `None`. ⛔ It is a HELPER-contract witness only, never a store
    witness: `2**4092` overflows a double, so `numeric_operand` answers `None` and
    no measured-vs-absent split turns on it. The store-visible witness for
    bounding MAGNITUDE is #11897's cancelling spelling, pinned in
    `test_a_cancelling_hex_exponent_reads_at_both_band_edges`.

    `Fraction` cannot read a HEX float at all — it raises `ValueError` — so a hex
    literal used to fall through to the DOUBLE's rounding, which is the SAME
    double rounding this module removes one layer up. `float.fromhex` keeps 53
    bits, so a hex literal whose exact value has more rounds ONTO the float32
    midpoint and the tie-break then followed the wrong side: measured,
    `"0x1.0000010000000001p0"` is 1 + 2⁻²⁴ + 2⁻⁶⁴, the store serves
    `1.000000119…` (outside the [0, 1] band ⇒ ABSENT) while Python read `1.0`
    (present at MAXIMUM certainty) — a presence split at the band edge, from a
    shape stored data can hold.
    """
    text = raw.strip()
    match = _HEX_LITERAL_PARTS.match(text)
    if match is None:
        # ⛔ Canonicalise BEFORE the exact parse. Trailing fractional zeros do not
        # change the value, but they DO change what `Decimal(...)
        # .as_integer_ratio()` materialises — `10**n` for n fractional digits —
        # so a padded spelling of an in-band literal was a per-request stall:
        # measured, a 1 MB padded float32 midpoint cost 11.4 s here and 44.6 s for
        # one `annotate_ep_batch` call (whose coercion runs several times per
        # node), while the STORE answers it in microseconds. Padding with zeros
        # is the cheapest way for a stored operand to reach any length, so this
        # is the reachable shape of the digit-count axis.
        #
        # ⚠ RESIDUAL (deliberate, filed rather than guessed at): a literal with
        # that many SIGNIFICANT digits costs QUADRATIC time — measured on this
        # helper, significant digits only: 10,024 → 0.001 s, 30,024 → 0.011 s,
        # 100,024 → 0.115 s, 300,024 → 1.011 s, 1,000,024 → 11.1 s. (The first
        # guess here said "proportional to its length"; that under-sizes the
        # docstring's own 10 MB example by ~100×, because `10**n` is built by
        # repeated multiply.) Bounding it needs a policy (what a literal that
        # long MEANS), and the store also spends time proportional to its input,
        # so this is not a fail-open hole — it is the same cost the input itself
        # carries.
        exp_at = max(text.find("e"), text.find("E"))
        mantissa, exponent = (text, "") if exp_at < 0 else (
            text[:exp_at], text[exp_at:])
        whole, dot, frac = mantissa.partition(".")
        written_frac = frac
        if dot:
            frac = frac.rstrip("0")
            mantissa = whole + ("." + frac if frac else "")
        if dot and written_frac and not written_frac.strip("0") \
                and whole in ("", "+", "-"):
            # `.0`, `+.00`, `-.0e5`, `.000E-7`: stripping the zeros empties the
            # integer part, so the canonicalisation above would hand `Decimal`
            # the string `""`/`"+"`, which RAISES — returning None where the
            # literal's exact value is 0. The test reads ``whole`` (the parsed
            # integer part), not ``mantissa`` (the rebuilt string): `"++.0"`
            # partitions to ``whole="++"``, whose ``strip("+-")`` is empty too,
            # so a mantissa-based test answered 0 for a spelling that is not a
            # number at all — `Decimal("++")` raises, so the contract says None.
            # Not reachable through
            # `numeric_operand` (which short-circuits `val == 0.0` before the
            # string path), but this helper's contract is "the literal's EXACT
            # value, or None", and 0 is a value.
            return Fraction(0)
        text = mantissa + exponent
        try:
            return Fraction(Decimal(text))
        except (ValueError, ZeroDivisionError, ArithmeticError):
            return None
    digits = (match.group("int") or "") + (match.group("frac") or "")
    if not digits:
        return None
    frac_digits = len(match.group("frac") or "")
    significant = digits.lstrip("0")
    if not significant:                     # "0x000…" — zero, whatever the exponent
        return Fraction(0)
    # ⛔ Strip the exponent's leading zeros BEFORE converting. The mantissa is
    # hex and exempt from CPython's int↔str cap; the exponent is DECIMAL and is
    # not, so a zero-padded one (4,300+ characters — the same padding that is
    # cheap for a stored operand everywhere else) raised inside `int()` and the
    # caller's blanket handler turned it into "no EP on any claim in the batch".
    exp_text = match.group("exp") or "0"
    exp_digits = exp_text.lstrip("+-").lstrip("0") or "0"
    try:
        exponent = int(("-" if exp_text.startswith("-") else "") + exp_digits)
    except ValueError:              # still past the int↔str cap after stripping
        return None
    # The value is `int(digits, 16) * 2 ** (exponent - 4 * frac_digits)`, so the
    # cost of reconstructing it is set by its MAGNITUDE in bits — and that is
    # `4 * significant + exponent - 4 * frac_digits`, not `abs(exponent)`. A
    # 4,000-bit mantissa with `p-4100` is a value near 1 and costs nothing to
    # build; a short mantissa with `p-999999999` is the shape this guard exists
    # for (`Fraction(2) ** 10**9`), and its magnitude is what trips it. (#11897)
    magnitude_bits = 4 * len(significant) + exponent - 4 * frac_digits
    if not -_EXACT_FRACTION_MAX_EXP <= magnitude_bits <= _EXACT_FRACTION_MAX_EXP:
        return None
    value = Fraction(int(digits, 16), 16 ** frac_digits)
    if exponent >= 0:
        value *= Fraction(2 ** exponent)
    else:
        value /= Fraction(2 ** -exponent)
    return -value if match.group("sign") == "-" else value


def _f32_from_literal(raw: str, val: float):
    """Correctly-rounded literal → float32, the way `strtof` rounds (#11702).

    ⛔ **This is not the same as rounding the DOUBLE.** `float(raw)` is a
    correctly-rounded literal → *float64*, and rounding THAT to float32 is a
    DOUBLE rounding: at a literal that lands exactly on a float32 midpoint the
    two disagree, and they disagree in opposite directions
    (`"1.0000000596046448"` is 1 + 2⁻²⁴ exactly; `strtof` rounds it UP to
    1.00000012 while round-half-to-even on the double sends it DOWN to 1.0). At
    the band edge that flipped PRESENCE: the store said "outside [0, 1], absent"
    while Python said "present at 1.0", so one claim reported `1.0 / baseline`
    on the `ep` block and `absent` on every ranker — measured, with the claim
    clearing a 1.0 belief floor.

    So the double is used as the fast path, and ONLY when it sits exactly on a
    float32 midpoint is the direction decided from the literal itself, with
    `Fraction` arithmetic (exact, no second rounding). **Hex literals are
    covered by the same rule** — `_exact_literal_fraction` reconstructs them
    too, because this applies to every spelling the store parses and a hex
    literal carries more precision than the double that `float.fromhex` keeps.
    """
    rounded = _float32(val)
    if rounded is None or abs(rounded) >= _FLOAT32_MAX:
        # The OVERFLOW edge, the mirror of the underflow one, and decided from
        # the LITERAL for the same reason: `struct.pack('<f', val)` rounds the
        # DOUBLE, and `float(raw)` is already a rounding of the text. At this
        # boundary the two disagree — measured on 4.20.6,
        # `'3.4028235677973366e38'` is strictly BELOW the overflow midpoint as a
        # literal (`strtof` rounds it down, the store SERVES max) while its
        # nearest double IS the midpoint (`struct` raises OverflowError), so
        # Python answered `absent` for a value every Cypher surface measured.
        # ⛔ The exact parse is NOT free, and it must not be reachable with an
        # unbounded exponent: measured, the unguarded form spent 7.5 s building
        # `10**10**7` for `"1e10000000"` and grew superlinearly from there — on
        # the very inputs the store answers `null` for in one instruction. The
        # double's own magnitude is the cheap, EXACT bound (see
        # `_FLOAT32_OVERFLOW_CEILING`): above it no literal can be below the
        # midpoint, so the answer is `None` without parsing anything.
        if not math.isfinite(val) or abs(val) > _FLOAT32_OVERFLOW_CEILING:
            return None
        exact = _exact_literal_fraction(raw)
        if exact is None:                   # pragma: no cover — no known live shape
            # ⛔ #11897: this branch used to be called unreachable on a claim the
            # store DISPROVED. A long mantissa cancels a large `p` exponent, so a
            # hex literal with `abs(exponent) > _EXACT_FRACTION_MAX_EXP` can still
            # name a value in THIS band — measured on 4.20.6, float32 MAX spelled
            # `"0x" + format(2**128 - 2**104, "x")` shifted by 4204 bits and
            # closed with `p-4204` (`len > 1000`) served `toFloat` = MAX while
            # this arm answered ABSENT. (The 1 + 2⁻²⁴ literal that headlines
            # #11897 takes the MIDPOINT arm BELOW, not this one: it is in band, so
            # it never reaches the `>= _FLOAT32_MAX` test that guards this branch
            # — citing it here would send a reader to a witness that does not
            # enter the arm.) The bound now measures the value's MAGNITUDE, so
            # both reconstruct; the MAX spelling is pinned in
            # `test_a_cancelling_hex_exponent_reads_at_both_band_edges`. Kept as a
            # fail-safe: `rounded` is the double's rounding, which is what the
            # literal is consulted to avoid.
            return None
        if abs(exact) < _FLOAT32_OVERFLOW_MIDPOINT:
            return -_FLOAT32_MAX if exact < 0 else _FLOAT32_MAX
        return None
    if rounded == val:
        return rounded
    step = 1 if val > rounded else -1
    neighbour = _f32_neighbour(rounded, step)
    if abs(val - rounded) != abs(neighbour - val):
        return rounded                      # not a midpoint: already correct
    exact = _exact_literal_fraction(raw)
    if exact is None:                       # pragma: no cover — see #11897 above
        # Same fail-safe, same correction: a refusal here must not be caused by the
        # exponent as WRITTEN — the bound in `_exact_literal_fraction` measures the
        # value's magnitude, because the two are not the same thing.
        return None
    # Halfway exactly → the LITERAL decides, and the SIDE is not a detail: the
    # two candidates are `rounded` and its neighbour on the side `val` lies, and
    # `_float32`'s tie-break can put `rounded` on EITHER one. A literal that is
    # exactly the midpoint is a genuine tie and `rounded` already carries
    # round-half-to-even; one the DOUBLE rounded ONTO the midpoint from above
    # (`0x1.0000030000000001p0` = midpoint + 2⁻⁶⁴) is above it and the store
    # rounds UP — the candidate that happens to be `rounded` there.
    low, high = (rounded, neighbour) if rounded < neighbour else (
        neighbour, rounded)
    midpoint = (Fraction(low) + Fraction(high)) / 2
    if exact == midpoint:
        return rounded
    return high if exact > midpoint else low


def _string_operand(raw: str, val: float):
    """The float `toFloat` serves for a string operand, or None (#11702).

    ``val`` is Python's DOUBLE for the literal; the VALUE RETURNED is the
    float32 the store serves, so the twins agree on the value as well as on
    presence (`"0.6"` → 0.6000000238418579 on both).

    The overflow edge is decided by the LITERAL, for the same reason the
    underflow edge is: `strtof` rounds the TEXT, not the double. A literal just
    above float32 max but strictly below the overflow midpoint lands on max and
    READS (`"3.40282355e38"`, measured) — and `"3.4028235677973366e38"` does
    too, even though its nearest DOUBLE sits exactly ON that midpoint and
    `struct.pack('<f', …)` refuses it, which is why `_f32_from_literal` parses
    the literal there instead of reading `_float32(val)`. A plain
    `abs(val) <= _FLOAT32_MAX` would call the band absent only here. A literal
    at or above the midpoint overflows to `2**128` and is null. The underflow
    edge is decided by the EXACT magnitude for the mirror reason: a literal
    just below min-normal rounds UP to it and yet is null there
    (`"1.1754943e-38"`, measured).

    ⛔ **The underflow edge is about INEXACTNESS OF THE LITERAL — not about
    subnormal-ness, and not about the double** — which only becomes visible once
    hex literals are read (`numeric_operand`'s hex branch calls this function
    too). A SUBNORMAL result the literal names EXACTLY is not an error to
    `strtof` and READS; one the literal cannot represent is ERANGE and answers
    null. "Cannot represent" is a question about the TEXT: a subnormal's
    ``repr()`` is EXACT as a double and INEXACT as text, so testing
    ``rounded != val`` (the double) served every decimal spelling of every
    subnormal — the same split, mirrored. Measured on FalkorDB 4.20.6, both
    twins for each row:

    ================================  ====================  ============
    literal                           exact to the TEXT?    ``toFloat``
    ================================  ====================  ============
    ``'0x1p-149'``                    yes (min subnormal)   reads
    ``'0x1p-127'``                    yes (subnormal)       reads
    ``'0x1.fffffcp-127'``             yes (max subnormal)   reads
    ``'0x1.8p-149'``                  no                    null
    ``'0x1.fffffep-127'``             no (the midpoint)     null
    ``'0x1.0000000000000001p-127'``    no (below the double) null
    ``'5.877471754111438e-39'``       no (a ``repr()``)     null
    ``'1.401298464324817e-45'``       no (a ``repr()``)     null
    ``'1e-38'`` / ``'1.1754943e-38'``  no                    null
    ================================  ====================  ============

    ⛔ **The store's read window does not end at min-normal: it ends a quarter
    of a subnormal ULP BELOW it** (`_F32_UNDERFLOW_READ_FLOOR`). `strtof` does not
    treat every value below min-normal as an underflow: an inexact literal in this
    band still rounds UP to min-normal, is not subnormal after rounding, and
    READS. Swept on the live store at a quarter-ULP resolution and again at
    2**-163, both spellings agreeing: at ``min_normal - 2**-151``
    (``'0x1ffffffp-151'``) it reads, and half a subnormal ULP below min-normal
    (``'0x1fffffep-151'``) it answers null. Without the band the rule would
    refuse a spelling the store serves — the SAME split pointing the other way,
    which is why both edges are pinned in the twin-grammar table rather than only
    the nulls.

    Refusing every subnormal (the rule before this) split the twins across the
    whole exact-subnormal window — 23 exponents wide — on a value the store
    serves: the `ep` block answered `absent` while every ranker answered
    `measured` with the number, and that number moved the ORDER.

    ⛔ **The MIDPOINT edge is decided from the literal, for hex as well as
    decimal** (`_f32_from_literal` → `_exact_literal_fraction`). It has to be:
    `float.fromhex` keeps only 53 bits, so a hex literal with more precision than
    that lands ON a float32 midpoint after the double rounding and the tie-break
    then followed the wrong side — measured, `"0x1.0000010000000001p0"` read
    `1.0` here while the store served `1.000000119…`, i.e. present at maximum
    certainty beside the store's ABSENT.
    """
    rounded = _f32_from_literal(raw, val)
    if rounded is None:
        return None
    if abs(rounded) > _FLOAT32_MAX:     # belt and braces; pack guarantees it
        return None
    # The underflow decision needs the literal, so the (comparatively costly)
    # exact parse is confined to the zone where it can matter. The guard SKIPS
    # doubles at or above twice min-normal — no literal that large can have an
    # exact value below the floor — and does not skip anything smaller: a
    # literal far below min-normal still needs the parse, because that is the
    # only way to tell an EXACT subnormal (`'0x1p-149'`) from a `repr()` of one.
    if val != 0.0 and abs(val) < _FLOAT32_MIN_NORMAL * 2:
        exact = _exact_literal_fraction(raw)
        if exact is None:                       # pragma: no cover — see #11897 above
            # A spelling the exact parse cannot reconstruct. Refused, not
            # answered from the double: `abs(val) < _FLOAT32_MIN_NORMAL` would
            # refuse the whole read band this function exists to serve (the
            # mirrored split), and `rounded` would serve one the store may null.
            # ⛔ NOT "an exponent whose double is 0/inf" — that justification was
            # false (#11897), and it WAS a live branch: a float32 subnormal named
            # exactly by a cancelling spelling (`0x1` + 1025 zeros + `p-4249`, i.e.
            # 2⁻¹⁴⁹) has `|exponent| > _EXACT_FRACTION_MAX_EXP` and a double in
            # this band, so it answered ABSENT here while every Cypher surface
            # served `1.4e-45`. It is a fail-safe NOW because the bound measures
            # the value's MAGNITUDE — the reachable shape is pinned in
            # `test_a_cancelling_hex_exponent_reads_at_both_band_edges`, not
            # assumed unreachable here.
            return None
        if (abs(exact) < _F32_UNDERFLOW_READ_FLOOR
                and Fraction(rounded) != exact):
            # INEXACT below the store's read floor (`strtof` sets ERANGE, so the
            # engine nulls it) — not every subnormal: one the literal names
            # exactly READS, and one within a quarter ULP of min-normal still
            # rounds up to it. See the table in this function's docstring;
            # refusing all of them was a 23-exponent twin split on hex operands.
            return None
    return rounded


def numeric_operand(raw):
    """Python twin of :func:`numeric_operand_cypher`: float, or None.

    `bool` is deliberately NOT a number here, although `float(True) == 1.0`.
    Cycle 12 accepted it for symmetry with `annotate_ep_batch`'s arithmetic;
    cycle 16 measured that NO Cypher surface can follow — `toFloat` raises on a
    Boolean and every comparison against one is NULL — so the symmetry it bought
    was one-sided, and a stored `confidence=True` answered `measured / 1.0` in
    Python beside `absent` in Cypher. A Boolean belief is a writer defect, not a
    certainty, and it is now ABSENT on both twins.

    NaN/inf are also None: `json.dumps` emits them as bare tokens, and neither
    is a belief (see `belief_value`).

    ⛔ **A string operand must also land where the store can READ it** — and the
    store parses a string with ``strtof``, i.e. into a **float32**, setting
    ``ERANGE`` (and answering ``null``) for anything outside float32's NORMAL
    range. Measured against the live engine:

    ==================  ==================  ====================
    literal             ``toFloat``        floats the store
    ==================  ==================  ====================
    ``'0.6'``           ``0.60000002384``   reads (as float32)
    ``'1e38'``          ``9.9999996803e37`` reads
    ``'1e-38'``         ``null``            refuses (subnormal)
    ``'1e-320'``        ``null``            refuses (underflow)
    ``'1e308'``         ``null``            refuses (overflow)
    ``'1e400'``         ``null``            refuses (overflow)
    ==================  ==================  ====================

    So the branch used to answer a NUMBER (**``inf``** for ``'1e400'``, ``0.0``
    for ``'1e-400'``) for a literal the engine calls ABSENT — and ``inf`` then
    propagated into ``EpBreakdown.confidence_mean``, which ``asdict`` +
    ``json.dumps(allow_nan=False)`` (Starlette's ``JSONResponse``) turns into a
    500 on the agent-facing surfaces. The window is the one `_string_operand`
    applies, and inside it the value returned is the **float32 the store serves**
    (`"0.6"` → ``0.6000000238418579``), not Python's double for the literal:
    a string property is served as a float32, so the twins must agree on the
    VALUE as well as on presence, or every band and midpoint compare downstream
    is decided on a number the store never held. (The double is an INPUT to that
    rounding, not its result — ``_f32_from_literal`` uses it as the fast path and
    lets the literal itself settle a midpoint tie.)
    """
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, str):
        # The pinned decimal grammar — see `_FLOAT_LITERAL`. Anything FalkorDB
        # parses and this twin does not (`Infinity`/`nan`, a trailing space
        # Python tolerates and Cypher does not) is exactly the twin split this
        # coercion exists to prevent, so the STRICTER of the two languages wins.
        # A HEX float is NOT in that set — the branch below reads it, because
        # the store does.
        if not _FLOAT_LITERAL.match(raw):
            # ⛔ A HEX float is a spelling the STORE reads (`toFloat("0x1p4")` is
            # 16.0, measured). Refusing it here did not make the shape
            # unreachable — it made PYTHON blind to it, so presence (decided in
            # Cypher) and value/state (decided in Python) split: a legacy
            # `posterior_alpha="0x1p4"` pair read `absent` in the `ep` block and
            # `measured / 0.94` in the rankers and in `analyze`, which then
            # RANKED it first in `most_uncertain`. `float.fromhex` is the same
            # parser the store uses for the same spelling, so the twins read it
            # identically.
            if not _HEX_FLOAT_LITERAL.match(raw):
                return None
            try:
                hexval = float.fromhex(raw.strip())
            except (ValueError, SyntaxError, OverflowError):
                return None
            if hexval == 0.0 and not _ZERO_HEX_LITERAL.match(raw):
                # Underflowed to zero (`"0x1p-9999"`): the store answers null.
                return None
            return _string_operand(raw, hexval)
        val = float(raw)
        if val == 0.0:
            # An exact-zero literal (`"0"`, `"0e400"`, `"-0.0"`) reads as a
            # number; one that underflowed the DOUBLE to zero does not —
            # `"1e-350"`/`"1e-400"` are null to `toFloat`, and answering 0.0 for
            # them is maximum disbelief for a claim with no readable belief.
            # `float()` cannot tell the two apart (both are zero) and
            # `_string_operand` cannot either (it receives the float), so the
            # literal's own MANTISSA decides.
            return val if _ZERO_LITERAL.match(raw) else None
        return _string_operand(raw, val)
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    return val if math.isfinite(val) else None


#: The band a SERVED belief lives in. A probability, by definition — and every
#: consumer already assumes it: `ranking.py`'s graph_boost is documented as a
#: `[0, 1]` combination, `analyze` compares against thresholds in `[0, 1]`, and
#: the manifest row promises "the value is `null` if and only if the state is
#: `absent`". The band is applied to the value the STORE serves — for a STRING
#: property that is its float32 rounding (`belief_mirror` rounds with `_float32`
#: before comparing), so the two twins cannot split at the band edge either
#: (`"1.00000001"` rounds to exactly 1.0 and reads on both; `"1.00000006"` is past
#: the midpoint and is absent on both). Nothing enforced it before, so a STRING
#: mirror the Cypher coercion reads and Python's grammar refuses — `"0x1p4"` is 16.0 to `toFloat` and unreadable
#: to `_FLOAT_LITERAL` — was a belief on the Cypher surfaces and absent on the
#: Python ones: measured, one legacy `n.confidence="0x1p4"` row read
#: `graph_ranking confidence 16.0 / baseline` with `graph_boost 8.0` and ranked
#: FIRST, above a genuinely measured 0.9 (0.6146), while `annotate`, `why`, the
#: StateRanker and the GapsRanker all said `absent`. A value outside the band is
#: not a weaker belief, it is not a belief — so the band is part of the coercion,
#: on both twins, rather than a threshold each consumer re-applies.
BELIEF_VALUE_MIN = 0.0
BELIEF_VALUE_MAX = 1.0


def belief_mirror(raw):
    """A SERVED belief mirror (``n.confidence``) — a number in [0, 1], or None.

    The Python twin of :func:`belief_mirror_cypher`. Use it wherever the
    ``n.confidence`` mirror is read as a BELIEF; use :func:`numeric_operand` for
    the α/β OPERANDS, which are pseudo-counts and legitimately larger than 1.
    """
    val = numeric_operand(raw)
    if val is None:
        return None
    if isinstance(raw, str):
        # ⛔ A string property is served as a FLOAT32 (see `_float32`), so the band
        # must be applied to the value the store actually holds — otherwise the
        # twins split at the band edge: `"1.00000001"` rounds to exactly 1.0 in
        # the store (inside the band, max certainty) while the exact double is
        # outside it, so Cypher said present and Python said absent — a shape
        # measured ranking a claim above a genuinely measured 0.9. Returning the
        # ROUNDED value also closes the in-range precision divergence for a
        # mirror (`"0.6"` → 0.6000000238, exactly what the store serves).
        val = _float32(val)
        if val is None:
            return None
    if not (BELIEF_VALUE_MIN <= val <= BELIEF_VALUE_MAX):
        return None
    return val


def belief_mirror_cypher(operand: str) -> str:
    """Cypher twin of :func:`belief_mirror` — :func:`numeric_operand_cypher`,
    nulled outside [0, 1].

    One expression, so the value read and the presence predicate cannot disagree
    about what "a stored belief" means (they did: the value came from Python's
    coercion and the state from Cypher's, giving one row `confidence: null` BESIDE
    `ep_state: "baseline"`).
    """
    coerced = numeric_operand_cypher(operand)
    return (f"CASE WHEN {coerced} IS NOT NULL AND {coerced} >= {BELIEF_VALUE_MIN} "
            f"AND {coerced} <= {BELIEF_VALUE_MAX} THEN {coerced} ELSE null END")


def ep_has_belief_cypher(alias: str) -> str:
    """Cypher boolean: a PERSISTED belief exists for ``alias`` (#11702).

    The presence predicate, NOT the measurement predicate: it is true for an
    EP-measured posterior, for a declared #2199 baseline prior, and for a
    legacy EP-flush mirror (``n.confidence``) — every form in which a number
    is genuinely stored. It is false only when there is nothing to report,
    which is the one case where a read must return ``null`` rather than a
    value. Textually in step with the Python twin :func:`ep_state`.

    ⛔ **A stored pair with ``α + β <= 0`` is NOT a belief**, and this is the
    whole reason the predicate is a sum rather than an ``IS NOT NULL``. A
    Beta(0, 0) is not a distribution — it carries no information — and
    ``ep.py::_write_node`` writes exactly that pair verbatim (a decayed or
    never-seeded posterior). Tested as "columns present", it was a belief with
    NO computable mean, which gave four surfaces four answers for one claim: a
    fabricated 0.5 in the ``ep`` block, ``None`` in ``recall_ranking``,
    ``absent`` in ``gaps_ranking``, and **``nan``** in ``graph_ranking`` (the
    Cypher ``α/(α+β)`` division with no guard, serialised onto the wire as a
    bare ``NaN`` token). {"Absent" if no columns are set, but a stored zero
    pair is absent too} — nothing is known either way, and every surface now
    says so through this ONE predicate.

    **A HALF pair is no belief ON ITS OWN**: the operand term of the predicate
    requires both coalesced values, so a half pair with no mirror answers
    ``absent`` — but a readable mirror beside it IS a belief, whose value is
    the mirror's (see the mirror term, the other disjunct).
    A row carrying only `posterior_beta = 3.0` (no α, no prior, no mirror) has
    no mean; read as present it invented one from the `coalesce(…, 1.0)`
    default — `1/4 = 0.25`, a number nothing measured. The same rule, stated as:
    the OPERAND term is true only when the expression that computes the mean
    has both operands (the mirror term is the other disjunct, and it alone is
    enough).
    """
    # #11702 cycle 16: COERCED, not compared raw. A stored numeric STRING
    # ("0.7") is non-null but not comparable to `0` (the comparison is NULL, the
    # conjunction is NULL, the state read `absent`) while the value formula's
    # `toFloat` computed 0.7 — so one query said `absent` and `0.7` about the
    # same claim. `numeric_operand_cypher` is the total coercion both sides now
    # share: it answers NULL for `"abc"`, for a stored Boolean (which `toFloat`
    # would RAISE on) and for `null`, which makes them ABSENT here and in
    # :func:`numeric_operand`.
    a = numeric_operand_cypher(
        f"coalesce({alias}.posterior_alpha, {alias}.ep_alpha)")
    b = numeric_operand_cypher(
        f"coalesce({alias}.posterior_beta, {alias}.ep_beta)")
    # ⛔ BANDED (cycle 24): the mirror is a served probability, so a stored value
    # outside [0, 1] is not a belief here — otherwise a legacy `"0x1p4"` mirror,
    # which only Cyber's coercion can read, was present in Cypher and absent in
    # Python, and the state disagreed with the value on the same row.
    mirror = belief_mirror_cypher(f"{alias}.confidence")
    return (f"({mirror} IS NOT NULL OR ({a} IS NOT NULL AND {b} IS NOT NULL "
            # #11702 cycle 11: NON-NEGATIVE as well as non-empty. Beta operands
            # are counts; a negative one (reachable through the unvalidated
            # `tortoise_set_point_baseline` / `update_point` arguments) passes
            # a bare `α+β > 0` and yields a "mean" of -0.5 and a "variance" of
            # -0.25, i.e. an out-of-range belief every threshold consumer reads
            # as a real, maximally-certain number.
            f"AND {a} >= 0 AND {b} >= 0 AND ({a} + {b}) > 0))")


def ep_state_cypher(alias: str) -> str:
    """Cypher string: the #11702 state NAME — 'measured' | 'baseline' | 'absent'.

    Read it beside the belief value so a consumer can tell the three apart:
    a *measured* 0.5 (symmetric evidence, a real coin flip) and an *absent*
    belief are both 0.5 on the old coalesce and must never be again.

    ⚠️ The ``measured`` ARM is ``ep_has_belief_cypher AND ep_measured_cypher``,
    so the PREDICATE (a NON-BASELINE α is persisted — R3's formula, since
    `baseline_set` gates the `ep_alpha` arm) is necessary but not sufficient:
    an α that yields no mean (an α with no β, a 0/0 pair, a negative or
    unreadable operand) WITH NO ``n.confidence`` MIRROR passes the predicate and
    takes the ``absent`` arm, because there is no mean to read. With a mirror
    that row is ``measured`` — ``ep_has_belief_cypher`` is true through its
    mirror arm. Do not read this docstring as "a persisted α answers measured";
    run the two arms.

    ⛔ A HALF pair has TWO halves and they are not symmetric here: a β-only row
    (no α, no prior) FAILS the predicate, so it is ``absent`` with no mirror and
    ``baseline`` at the mirror's value with one — never ``measured``. Both rows
    are in the table above :func:`ep_measured_cypher`; R2 decides, not the word
    "half".

    A **terminal** claim that WENT THROUGH a terminalising write (#2490) carries
    the decayed ``0.5 / 1.0 / 1.0`` that ``live.VACUITY_BELIEF`` stamps: that is
    a persisted VALUE (so the state is never ``absent`` for that row) but nothing
    measured it in that form, so a caller reporting measurement must fold
    ``terminal`` in and land on ``baseline``. ⛔ A BORN-terminal claim (created
    with a terminal status, no belief ever written) has no decayed posterior at
    all — it stays ``absent``; the fold in :func:`ep_state_resolve` cannot
    invent one, which is why it maps ``measured`` → ``baseline`` and leaves
    ``absent`` alone. See :func:`ep_state_resolve`, which is the ONE place that
    fold happens, and the callers in :func:`annotate_ep_batch` / ``ranking.py``
    that use it.
    """
    # #11702 cycle 15: the absent arm is `coalesce(<predicate>, false) = false`,
    # NOT `NOT <predicate>`. An UNKNOWN predicate is NULL, `NOT NULL` is NULL,
    # and a NULL CASE arm falls through to the NEXT arm — so a stored
    # non-numeric operand (which makes `α >= 0` NULL in FalkorDB, reachable
    # through `update_point(posterior_alpha="abc")`) was reported as the
    # STRONGEST state, `measured`, while the Python twin raised and
    # `belief_value` answered `None`. Three answers for one claim, on the
    # least-known input. `coalesce(…, false)` makes an unknown operand read
    # ABSENT, which is what the totality decision of cycle 11 says.
    return (f"CASE WHEN coalesce({ep_has_belief_cypher(alias)}, false) = false "
            f"THEN '{EP_STATE_ABSENT}' "
            f"WHEN coalesce({ep_measured_cypher(alias)}, false) "
            f"THEN '{EP_STATE_MEASURED}' "
            f"ELSE '{EP_STATE_BASELINE}' END")


def ep_state(*, posterior_alpha, ep_alpha, confidence=None,
             posterior_beta=None, ep_beta=None,
             baseline_set: bool = False) -> str:
    """Python twin of :func:`ep_state_cypher` — 'measured' | 'baseline' | 'absent'.

    THE SAME THREE RULES as the Cypher twin, and they are RULES, not a list of
    shapes (the list is in the module note above :func:`ep_measured_cypher`, as
    worked examples only — every hand-written list of shapes here has been
    falsified by a shape beside the one it named):

    * **R1** decides whether there is a VALUE at all — the ``n.confidence``
      mirror when readable, else ``α/(α+β)`` when both operands are readable,
      non-negative and sum to > 0, else ``None``.
    * **R2** (this function) is ``absent`` if and only if R1 answers ``None``;
      otherwise ``measured`` when :func:`ep_measured_cypher` is true, else
      ``baseline``. So "absent" is NOT "nothing is stored" — a stored pair that
      yields no mean is absent — and a claim whose only belief is the mirror is
      never absent, because the mirror leads R1.
    * **R3** is the flags, and neither is this function's output.

    ``measured`` is NOT proof of an EP pass: a plain
    ``update_point(posterior_alpha=…)`` sets the predicate too.

    That if-and-only-if is what makes the mirror-only row ``baseline`` rather
    than ``absent``, including beside a half pair whose `baseline_set`
    disqualifies the measured arm (observed at 0.9 on that exact shape).

    A stored ``α + β <= 0`` pair is ``absent``: Beta(0, 0) is not a
    distribution, so the pair carries no belief. Same rule as
    :func:`ep_has_belief_cypher`, which spells it in Cypher — the two must not
    drift, or a surface reads a state the `ep` block denies for one claim.
    Pass the β columns too: presence is decided on BOTH operands (``present``
    below), the same rule :func:`ep_has_belief_cypher` spells in Cypher — so an
    α-only call answers ``absent`` here rather than ``present``, and a ``(0, 0)``
    pair is ``absent`` on both sides instead of ``present`` on one.
    """
    # α and β are each coalesced INDEPENDENTLY, posterior first, then the ep_*
    # prior — the same precedence `ep_has_belief_cypher` spells in Cypher (both
    # twins mix the same way, so they cannot disagree). ⚠️ Stated exactly: a
    # HALF posterior plus a complete prior therefore MIXES the pairs
    # (`posterior_alpha=0.5`, `ep_beta=3.0` → 0.5/3.5). That is the shipped
    # behaviour, not an oversight — a pair-strict rule would change the belief
    # of every half-posterior claim and would have to change the Cypher
    # predicate with it, so it is a separate decision, not a comment fix.
    # #11702 cycle 15: TOTAL on a non-numeric operand. `float("abc")` raised
    # TypeError out of `ep_state`, which discarded the WHOLE `annotate_ep_batch`
    # (and `why`'s block, and the GraphRanker signal fetch) for any graph that
    # stored a string in α — while `belief_value` (cycle 11) and the Cypher twin
    # (now `coalesce(…, false)`) both answer absent. A value the store cannot
    # hold as a number is absent, which is the one decision all three must share.
    _num = numeric_operand

    alpha = _num(posterior_alpha if posterior_alpha is not None else ep_alpha)
    beta = _num(posterior_beta if posterior_beta is not None else ep_beta)
    # #11702 cycle 11: non-NEGATIVE as well as non-empty — see
    # `ep_has_belief_cypher` (the twins must agree on every shape, negative
    # operands included). A Beta operand is a count; a negative one is not a
    # belief, and reading it as one produced a mean of 1.5 and a variance of
    # -0.25 on every surface.
    present = (alpha is not None and beta is not None
               and alpha >= 0 and beta >= 0
               and (alpha + beta) > 0)
    # #11702 cycle 16: the gate uses the COERCED mirror, exactly as the Cypher
    # predicate does. Testing the RAW value (`confidence is None`) made a stored
    # `"abc"` / `True` mirror — non-null, unreadable — skip this return and land
    # in `ep_measurement_state`'s baseline arm, so one claim read `absent` in
    # Cypher and `baseline` in Python, with `confidence_mean: 0.5` beside it
    # (the Beta(1,1) default, i.e. the fabricated belief this issue removes).
    # `baseline_set` is a FLAG; it does not turn an unreadable value into a
    # prior. Cypher's baseline arm sits BEHIND the presence predicate for the
    # same reason.
    if belief_mirror(confidence) is None and not present:
        return EP_STATE_ABSENT
    return (EP_STATE_MEASURED
            if ep_measurement_state(posterior_alpha=posterior_alpha,
                                    ep_alpha=ep_alpha,
                                    baseline_set=baseline_set) == "measured"
            else EP_STATE_BASELINE)


def belief_value(*, confidence=None, posterior_alpha=None,
                 posterior_beta=None, ep_alpha=None, ep_beta=None,
                 round_to: int | None = None):
    """The belief VALUE for a set of raw columns — ``None`` when there is none.

    THE Python twin of the value expression the Cypher surfaces build, so a
    surface holding a plain property dict (``navigation.confidenceMin``,
    ``sdk.approve``) does not re-decide precedence or presence for itself. That
    re-decision is the defect class this issue exists for: it produced a
    HALF pair read as a belief (``1/4`` from the ``coalesce(…, 1.0)`` default),
    a mirror-only read that called a measured claim absent, and a mirror-only
    write that a rebuild could not reproduce.

    Precedence is #2206's: the ``n.confidence`` mirror is the SERVED belief and
    leads (it is what every ranker prefers), with the pair mean as the fallback
    for a node whose flush never reached it. Presence is
    :func:`ep_state`'s rule — mirror, or BOTH coalesced operands with
    ``α >= 0`` and ``β >= 0`` and ``α + β > 0`` — so a zero-total, half or
    negative pair answers ``None``.

    TOTAL: a value the store cannot hold as a number (a legacy string
    property, a NaN) is treated as ABSENT rather than raised on. This reader
    serves every read surface, including the ones that must still render a
    point whose stored properties are garbage — a raise here would discard the
    whole decoration and be indistinguishable from "no belief", which is
    exactly what the ``None`` return says honestly.
    """
    # #11702 cycle 16: `numeric_operand` (bool is NOT a number — see its
    # docstring for the measurement that retired cycle 12's opposite reading).
    _num = numeric_operand

    conf = belief_mirror(confidence)
    if conf is not None:
        value = conf
    else:
        alpha = _num(posterior_alpha if posterior_alpha is not None
                     else ep_alpha)
        beta = _num(posterior_beta if posterior_beta is not None else ep_beta)
        if alpha is None or beta is None:
            return None
        if alpha < 0 or beta < 0 or (alpha + beta) <= 0:
            return None
        # #11702 cycle 13: THROUGH `_beta_mean`, not a bare division. A pair
        # whose sum overflows (`update_point(posterior_alpha=1e308,
        # posterior_beta=1e308)`) computed `1e308/inf == 0.0` here — "maximally
        # disbelieved" for a perfectly symmetric claim — while `_beta_mean`
        # (behind the `ep` block) answered 0.5 for the same node: the
        # vocabulary disagreeing with itself, on the two halves of ONE
        # response. `_beta_mean` owns the guard; this reader must not re-spell
        # the arithmetic.
        value = _beta_mean(alpha, beta)
    return round(value, round_to) if round_to is not None else value


def ep_state_resolve(state: str, *, measured: bool) -> str:
    """Fold the #2490 terminal gate into a presence-derived state name.

    The ONE place this fold happens, so every surface that reports a state
    reports the SAME one for the same claim. ``measured`` is the caller's
    #2490-gated field (``has_ep`` after the terminal check), while ``state``
    comes from the raw persisted columns.

    * ``absent`` stays ``absent`` — nothing that yields a mean either way. In
      particular a BORN-terminal claim (created terminal, never had a belief)
      has no decayed posterior, so it remains ``absent``; this fold must never
      turn "no belief" into a number-bearing state.
    * ``measured`` **downgrades to ``baseline``** when the claim is terminal or
      otherwise not measured: a decayed posterior is a stored value, not a
      measurement, and reporting it as ``measured`` would name a measurement EP
      did not make (a terminalising write, or a plain ``update_point`` after it,
      wrote the value that is there — not an EP pass).
    * ``baseline`` stays ``baseline``.

    Not folded: a live claim whose stored posterior *is* the measurement —
    ``measured`` is then true and the state survives unchanged.
    """
    if state == EP_STATE_MEASURED and not measured:
        return EP_STATE_BASELINE
    return state


@dataclass
class EpEvidence:
    impl_count: int = 0
    nand_count: int = 0
    total: int = 0


@dataclass
class EpBreakdown:
    # THE point confidence (issue #2206 contract) — R1's value, stated above
    # `ep_measured_cypher`: the readable `n.confidence` MIRROR when there is one
    # (it LEADS), else the belief mean α/(α+β) of the PERSISTED posterior when
    # EP has run on the claim (posterior_alpha/beta), else the persisted prior
    # mean (ep_alpha/beta).
    # For a claim with NO readable `n.confidence` mirror it matches the number
    # TortoiseEP.compute_confidence / sdk.get_confidence return for the same
    # point WHENEVER one is persisted — THOSE TWO READ α/β ONLY, so a readable
    # mirror is the first stated divergence (they answer the pair mean where
    # this field answers the mirror's value). ⛔ Scope of that second reader: the
    # EP read under an explicit `require_calibration=False`. Under its own
    # default the gate raises `CalibrationError` for a LIVE non-operator Point
    # whose kind is ABSENT (no `pointKind` at all, gated like a statement) or
    # `''`/`statement`/`observation`/`hypothesis`, and that has no prior the run
    # can APPLY — i.e. NOT `baseline_set` with BOTH `ep_α` and `ep_β`. It never
    # reads `posterior_*` or `n.confidence`, so a claim that already CARRIES a
    # belief still raises there; a draft, a terminal, or a `goal`/`plan`/`vision`
    # claim raises nothing and the arithmetic below runs under the default too.
    # So that raise is the calibration gate, not this arithmetic.
    # The second divergence is the pairs R1 REFUSES: those two read each operand
    # on its OWN `1.0` default (`coalesce(posterior_α, ep_α, 1.0)` and the β
    # twin), then answer `α / (α + β)` — with a `total <= 0` guard that answers
    # 0.5 instead of dividing. ⛔ So the outcome is a property of the stored
    # COLUMNS, not of the defect class: a missing β answers α/(α+1), a missing α
    # answers 1/(1+β), and a negative or non-finite pair can come back negative,
    # above 1, 0.0, 0.5 or nan. Compute it, do not predict it. That arithmetic
    # raises only on an operand Python cannot coerce at all.
    # A pair whose SUM OVERFLOWS is not one of those: R1 ACCEPTS it and answers
    # the overflow-free identity, so (1.7e308, 1e307) serves 0.9444 here while
    # there the total becomes `inf` and the division answers 0.0 — a divergence
    # in VALUE, not in presence. ⛔ Do not assume the two readers agree on a
    # shape because they agree on the pairs R1 accepts. A claim with NO operands
    # at all also answers 0.5 there — via those `1.0` defaults, `1.0/(1.0+1.0)`,
    # NOT via the guard; that is the divergence recorded in the #11702 decision
    # comment (issuecomment-6781252637) — it is the one place a claim with NO
    # operands at all still answers 0.5, and it is outside this field's contract
    # rather than a second vocabulary for it.
    # Historically this
    # field was the structural edge-ratio impl/(impl+nand); it is NOT that
    # quantity anymore — a claim EP converged at 0.88 with no incoming IMPL
    # edges reads 0.88 here, and the old quantity's 0.0 was reserved for a
    # genuinely impossible store — a real 0.0 HERE is a claim whose belief IS
    # 0.0.
    #
    # #11702: ``None`` when R1 finds NOTHING READABLE — see the three rules above
    # `ep_measured_cypher`. Stated as the rule, not as a list of shapes: no
    # readable `n.confidence` mirror AND no α/β pair this process can read as a
    # belief (both operands present, numeric, non-negative, summing to > 0).
    # This is the third state of the #2206 contract, which used to be reported as
    # the neutral Beta(1,1) mean 0.5 and was therefore indistinguishable from a
    # computed coin flip at every threshold and every order. ⛔ It is NOT
    # "``None`` iff nothing is persisted": a half pair IS persisted and reads
    # ``None``. Read :attr:`ep_state` beside it — the two agree at this block
    # (``annotate_ep_batch`` sets ``None`` exactly on the ``absent`` state); a
    # row-level surface may still withhold a value it HOLDS (#2598 drafts), so
    # ``ep_state`` stays the authority on presence.
    confidence_mean: float | None = None
    #: #11702 — the STATE NAME for :attr:`confidence_mean`: exactly the tokens
    #: R2 produces (``absent`` iff the value is ``None``; else ``measured`` when
    #: :func:`ep_measured_cypher` is true — `posterior_alpha IS NOT NULL OR
    #: (ep_alpha IS NOT NULL AND NOT baseline_set)`, so `baseline_set` gates the
    #: `ep_alpha` ARM only; else ``baseline``), after the #2490 fold. The
    #: three rules are stated once above
    #: :func:`ep_measured_cypher`; the token meanings in one line each:
    #: ``measured`` = a readable belief this claim MEASURED (not proof of an EP
    #: pass — a direct `update_point` writes one too) / ``baseline`` = a readable
    #: belief EP did not measure (a declared baseline's prior, a mirror-supplied
    #: belief, or a terminal claim's decayed posterior) / ``absent`` = no readable
    #: belief, so the value is ``None``. Derives from :func:`ep_state`, the single
    #: mapping of the #11702 vocabulary; ``has_ep``/``measured`` keep their
    #: narrower #2490 / #3276 meanings and are NOT this field's source.
    ep_state: str = EP_STATE_ABSENT
    evidence: EpEvidence | None = None
    # Structural ratio nand/(impl+nand) — a DIFFERENT quantity from
    # confidence_mean (issue #2206): it answers "how much of the incoming
    # evidence is contradiction" (edge-ratio family, alongside
    # evidence.impl_count/total), never a belief. A claim with 1 IMPL + 1 NAND
    # that EP converged tightly still reads contention 0.5.
    contention: float = 0.0
    # True EP posterior variance v = αβ/((α+β)²(α+β+1)) from the persisted
    # posterior_alpha/ep_alpha — the epistemically correct "is this claim
    # destabilized" signal (same formula as TortoiseEP.get_contested_claims).
    # ``None`` when suppressed under an active caller-visibility filter for a
    # claim with >= 1 hidden incident edge (#16596).
    variance: float | None = 0.0
    # variance > CONTESTED_VARIANCE_THRESHOLD → the claim's posterior is
    # contested: competing evidence is actively destabilizing it. Surface this
    # as a first-class flag so agents treat the claim as disputed, not merely
    # high/low probability.
    contested: bool = False
    # #3276: whether an α column is PERSISTED for this point — True iff a
    # NON-BASELINE α is stored (a posterior α, or a non-baseline legacy ep_alpha
    # prior). ⛔ Not an EP receipt, so NOT "a real EP flush persisted it": a
    # direct `update_point(posterior_alpha=…)` sets it
    # with no EP pass anywhere (see the #11702 note further down). A
    # #2199 baseline prior alone does NOT set it: a never-measured decision
    # with the kind-derived system-default baseline reads has_ep=False here
    # (it used to read True at the 0.75 prior mean — the #3276 leak).
    # False = not measured — and that is NOT a statement about the value: the
    # mean beside it is decided by R1 alone (the mirror leads), so `has_ep` False
    # appears beside ``None``, beside a mirror's value, and beside a declared
    # prior mean. Read ``ep_state`` (R2) for the state, and this flag only for
    # "is an alpha column persisted". What the pre-#11702 code answered instead
    # is #11702, and it was never one number: the neutral Beta(1,1) 0.5 where both
    # operands were MISSING, a `coalesce(…, 1.0)`-supplied 0.3333 for a half pair,
    # and — for an unreadable operand — a raise that the batch's blanket handler
    # turned into an EMPTY breakdown for every id in the batch.
    # Neither flag is a signal of contestation.
    # #2490 has_ep overload: TERMINAL claims (terminal vocab status OR the
    # legacy outdated=true flag) are also gated to False — their posterior
    # decays to vacuity at the terminalizing write, so a terminal claim's
    # has_ep does NOT mean "EP ran" but "not serving a dead posterior to
    # include-terminal surfaces". Consumers (topic disputed-pair gate,
    # volunteer, mcp) must not read terminal=unmeasured.
    #
    # ⛔ `has_ep`/`measured` answer "is an alpha COLUMN persisted" (the predicate
    # `ep_measured_cypher`: `posterior_alpha IS NOT NULL OR (ep_alpha IS NOT NULL
    # AND NOT baseline_set)`), while `ep_state`/`confidence_mean` answer "is a
    # belief READABLE" (R1/R2). R3 is the whole reason these are different
    # questions: the flags are a predicate over the STORED columns plus a
    # terminal gate — never a state. The worked-examples table above
    # `ep_measured_cypher` lists the shapes where they disagree; do NOT restate
    # that list here, because a hand-written shape list in this docstring has
    # been falsified four times by a shape beside the one it named.
    #
    # It is also NOT the same claim as "EP wrote it": a plain
    # `update_point(posterior_alpha=…)` satisfies the predicate with no EP pass
    # anywhere, so this flag is not an EP receipt.
    #
    # A consumer deciding whether a stored posterior can be reasoned from reads
    # `measured`; one deciding whether to show/number a belief reads
    # `ep_state`/`confidence_mean`. Do not infer either from the other:
    # `measured=True` does NOT imply a non-null mean, and it does NOT prove EP
    # ran — so a caller that needs an EP measurement still has to ask for one
    # rather than reading this flag as its receipt.
    has_ep: bool = False
    # #3276 aliases of the same measurement state — R3's flags, NOT a state
    # table (read `ep_state` for the state):
    #   measured=True   → an α column is persisted (has_ep True). Promises
    #                     NEITHER a readable belief NOR an EP pass.
    #   baseline=True   → the RESOLVED state is `baseline` with `baseline_set`: a
    #                     prior-only claim, carrying the declared prior mean —
    #                     UNLESS a readable mirror leads R1, in which case the
    #                     mean is the mirror's while this flag stays True.
    #   both False      → NOT a state, and NOT "no α column": the same pair is
    #                     False for a claim with no α at all, for a terminal
    #                     claim whose α the #2490 gate ignores, and for a declared
    #                     baseline made degenerate. Read `ep_state`, the only
    #                     authority here, and the table above `ep_measured_cypher`
    #                     for the worked examples.
    # A TERMINAL claim (#2490 gate) clears BOTH flags even when it was measured
    # pre-terminalisation: the per-row terminal flag owns that state, and the
    # #2490 fold decides the state NAME.
    measured: bool = False
    baseline: bool = False
    ep_dirty: bool = False
    stale_unresolved: bool = False

    def __post_init__(self):
        if self.evidence is None:
            self.evidence = EpEvidence()


# ── Provenance enrichment flag (objectives 5/9, owner decision #3837) ───────
# The default read path carries SOURCE + WHEN LEARNED + CONFIDENCE; confidence
# already rides ``ep``. Source (``extractedFrom``) and capture time
# (``createdAt``) are additive and OFF by default: the search point fetch reads
# those columns only when this flag is set, so a default call is byte-identical
# (the #3986 freeze carve-out — a default-off response field is not a surface
# change).
#
# ⛔ AND IT IS RECORDED — the recording surface DOES exist, and this note used
# to assert the opposite ("``config/surface-manifest.yml`` has no
# ``response_fields`` key and ``tools/surface_manifest.py`` derives none");
# both clauses were FALSE, and ``CONTRIBUTING.md``"s "And it must still be
# recorded … an unrecorded field has no approval behind it" is the rule they
# were invoked to escape. The block exists (``response_fields:`` in the
# manifest), ``tools/surface_manifest.py`` carries it across a re-cut
# (``_carried_response_fields``), validates it (non-empty, every entry anchored
# to a row) and renders it into ``docs/product/mcp-sdk-surface.md``. This
# carve-out's two fields ride it as the ``provenance.source`` /
# ``provenance.captured_at`` rows — so the carve-out is RECORDED, not merely
# asserted here. (The four default-ON #8658 keys below have their own rows.)
SEARCH_PROVENANCE_FLAG_ENV = "TORTOISE_SEARCH_PROVENANCE"


def search_provenance_enabled() -> bool:
    """Resolve the additive search-provenance flag. Default OFF.

    Delegates to the single declared env-truthiness contract (#4097):
    :func:`tortoise.env_truthy.is_truthy` — unset, blank, and garbage all read
    OFF. A second copy of the vocabulary here is exactly the drift #4097 exists
    to prevent (and is build-red in ``tests/test_env_truthy.py``).

    ⛔ KNOWN LIMITATION — the flag is a NO-OP on the degraded fallback path AND
    on every non-Point entity type.
    The two fallback tiers (``fallback_snapshot.search_snapshot`` and
    ``fallback_tfidf``) build their ``SearchResult``s and return from
    ``TortoiseSDK`` BEFORE the flag-gated point fetch runs, so they carry
    neither ``source_ref`` nor ``captured_at`` and ``to_dict`` emits no
    ``provenance`` block however the flag is set. This is a boundary, not an
    oversight: the snapshot keeps a deliberately LEAN projection
    (``fallback_snapshot._SNAPSHOT_QUERY`` — id/content/pointKind/status/
    outdated/search_keys/has_answer, no ``source_ref``/``captured_at``) and
    adding those to it is a separate, policy-governed change to the corpus it
    caches. A degraded run therefore gets no provenance enrichment.
    ⚠️ #11682 adds ONE key to that corpus — the verbatim ``quote``, because it
    is index text the lexical mirror must carry (its absence was the defect).
    It is **corpus-only**: ``fallback_snapshot.search_snapshot`` never sets
    ``quote`` on its ``SearchResult``s, so the SURFACE this paragraph describes
    is unchanged and a degraded hit still carries none of #8658's four columns.
    Retention is bounded by the same caps that already hold ``content``
    (``MAX_CORPUS_POINTS`` × ``MAX_SNAPSHOT_ENTRIES``). The enrichment is
    also POINT-ONLY: the flag-gated fetch and the two columns it reads
    (``n.extractedFrom`` / ``n.createdAt``) sit inside the project search's
    ``if entity_type == "point":`` branch, while ``SearchResult`` is constructed
    for every entity type — so a normal (non-degraded) ``document`` / ``event``
    / ``subject`` search carries no ``source_ref``/``captured_at`` either, and
    ``to_dict`` emits no ``provenance`` block. The flag enriches the
    non-degraded POINT query path only.

    #5581 extends this same block with the Point-level §4.6 currency verdict
    and its sourced disclosure (``currency`` / ``fyi``), so every clause above
    applies to them unchanged: the two fallback tiers carry neither, and the
    ``if entity_type == "point":`` branch is where the extra batch read of the
    Point's ``extractedFrom`` LINKS runs. That read is ONE query for the whole
    hit batch, taken ONLY under the flag, so an unflagged call pays nothing and
    its rows stay byte-identical.
    """
    return is_truthy(os.environ.get(SEARCH_PROVENANCE_FLAG_ENV))


#: #5581: the disclosure's reason tag — the ONE spelling (``SearchResult``
#: emits it; ``tools/source_currency.sourced_fyi`` builds it). Named so a
#: consumer can branch on WHY a fact was disclosed rather than sniffing the
#: payload's shape, and defined HERE because the read path may not import from
#: ``tools/`` (that tree is not in the wheel).
FYI_REASON_SOURCE_DRIFT = "source-version-drift"


def version_operand(value: object) -> str:
    """A version operand, or ``""`` when the value is not a recorded version.

    BLANK-IS-ABSENT, **STRIP-TESTED** — not truthiness. ``"   "`` is truthy, so a
    whitespace-only ``sourceVersion`` (reachable: ``create_source(url, kind,
    contentHash="   ")`` anchors the edge with it — ``_anchor_on_create`` nulls
    only the empty string) would otherwise be compared as a real version: equal
    to itself it reads ``current``, i.e. a FALSE FRESH on a source that recorded
    nothing, and unequal it reads ``stale`` with a bogus re-inference target.
    That is the same rule the write side already states — *"a blank hash is not a
    version"* (`tests/test_source_version_extractedfrom_5038.py`) — applied to
    the READ.

    Non-strings are absent too: a version is a content hash, so a number or a
    node object is a shape the caller got wrong, and silently stringifying it
    would invent an operand. :func:`currency_status` stays an exact comparison of
    two prepared operands; this is the ONE place a raw graph value becomes one.
    """
    return value.strip() if isinstance(value, str) else ""


def currency_status(remembered: str, current: str) -> str:
    """#5199 — the currency of a ``sourceVersion`` note, as a **READ**.

    ``current``  the note names the version the source holds NOW
    ``stale``    it names a DIFFERENT version — the thing built from it may be
                 out of date
    ``unknown``  nothing was noted, or the source has no version. This is the
                 HONEST answer and is deliberately NOT a synonym for ``current``:
                 an absent note must never read as fresh, because "no recorded
                 version" silently rendering as "up to date" is the precise
                 false-current the note exists to expose.

    A pure function of two strings, never a stored status field: the #5199
    ruling keeps currency a read, so a source edit needs no backfill and no two
    readers can disagree about the same **pair** (a later source edit moves the
    pair, so the same link can legitimately read differently across time). The
    comparison is exact string
    equality — the versions are content hashes, so there is no ordering to get
    wrong and no "newer" to infer.

    ⚠ IT COMPARES **ONE LINK'S** PAIR. A Point's own currency is an AGGREGATE
    across its links (ONTOLOGY §4.6: stale if ANY link is behind, current only
    when EVERY link is), so a Point-level verdict is NOT derivable from a single
    pair — a caller that collapses several links into one call here can report
    ``current`` for a Point another link makes stale. Aggregate per §4.6 at the
    call site; never assume this helper speaks for the Point.
    """
    if not remembered or not current:
        return "unknown"
    return "current" if remembered == current else "stale"


def aggregate_currency(links: Iterable[tuple[str, str]]) -> str:
    """#5581 — the §4.6 **Point-level** verdict, over the Point's OWN links.

    ``links`` is one ``(remembered, current)`` pair per ``extractedFrom`` edge —
    the recorded ``r.sourceVersion`` and the Source's current ``contentHash``.
    This is the aggregate the per-link :func:`currency_status` explicitly does
    NOT make (see its ⚠ note): ONTOLOGY §4.6 — *"the Point is **stale if any**
    of those links is behind its source's current version, and **current only
    when every** link is"*.

    Three states, and the precedence is the whole point:

    * ``stale`` — **ANY** link is behind. A verifiable change is proof the
      Point's recorded read no longer matches its source, and one such link is
      enough; a sibling link cannot rehabilitate it. ``stale`` therefore
      OUTRANKS ``unknown``: the links are independent, so an unfilled pair on
      one edge says nothing about a pair that is filled and differs on another.
    * ``current`` — **EVERY** link is current **and there is at least one**.
    * ``unknown`` — no link is stale and not every link is current, i.e. some
      pair was unfillable (an absent note, or a Source with no version). This
      is the HONEST answer, never a synonym for ``current`` — the same rule
      :func:`currency_status` applies to one pair, lifted to the set.

    ⛔ **ZERO LINKS IS ``unknown``, NOT ``current``.** Read literally, "current
    only when every link is" is VACUOUSLY true of an empty link set, so a Point
    with no ``extractedFrom`` link at all — the ordinary orphan write — would
    read ``current``. That is precisely the false-current §4.6 exists to
    prevent (it would report a Point with no recorded read as verified-fresh),
    so the rule is refuted by the section's own intent and refused here. The
    aggregate answers *"is the recorded read still current?"*; with no recorded
    read there is nothing to answer and the verdict is ``unknown``.

    A pure function of the pairs: currency stays a READ (§4.6 *"a read, never a
    stored flag"*), so no backfill is needed and two readers cannot disagree
    about the same set of pairs. The caller owns the GRAPH read that produces
    the pairs — see ``tools/source_currency.py`` for the shared derivation used
    by in-repo read paths.
    """
    pairs = list(links)
    # ⛔ Anti-vacuity FIRST — see the docstring. Not reachable from the set
    # comprehension below, which would answer `current` for an empty set.
    if not pairs:
        return "unknown"
    # ⚠ NOT normalised here: `aggregate_currency` is a pure function of PAIRS, and
    # its contract (pinned by `test_aggregate_borrows_the_one_pair_verdict`) is
    # that it delegates to `currency_status`, whose comparison is EXACT. The
    # blank-is-absent rule belongs one layer out, where a raw graph value becomes
    # an operand — `version_operand` in the readers.
    verdicts = {currency_status(remembered or "", current or "")
                for remembered, current in pairs}
    if "stale" in verdicts:
        return "stale"
    if verdicts == {"current"}:
        return "current"
    return "unknown"


def read_currency_links(graph, point_ids: Iterable[str], *,
                        snapshots: dict[str, tuple] | None = None) -> dict[str, list[dict]]:
    """#5581 — the ``(remembered, current)`` pair behind every ``extractedFrom``
    link of every requested Point, as one query.

    Returns ``{point_id: [link, ...]}`` where a link is
    ``{"source", "recorded", "current", "currency"}``. A Point with no link is
    ABSENT from the dict (``.get(pid, [])`` at the call site) — never present
    with an empty list, so "this Point has no versioned provenance" and "this
    Point was not in the batch" cannot be confused by a caller that checks
    membership.

    ONE row per EDGE, not one per Point: §4.6 aggregates over the links, and the
    disclosure the ruling requires must name *which* source moved (*"older fact
    from source X"*), which a collapsed single verdict cannot carry.

    The two operands, and why each is read where it is:

    * ``sourceVersion`` comes from the **EDGE** — the authoritative per-link
      scalar (#5256). The Point's ``sourceVersionTransit`` node prop is the
      replay transit, not a read.
    * ``contentHash`` comes from the **Source node** — the version the source
      holds NOW. It is the comparison's moving side by construction: a source
      edit is exactly what makes a previously-current link read ``stale``.

    Either operand absent (a bare edge, or a Source whose hash is ``''`` — a
    minted stub, a connector, the capture path before materialization) leaves
    the pair unfillable and its verdict ``unknown``, never ``current``: a
    missing operand cannot verify anything.

    Rows are sorted by ``(source, recorded)`` so two reads of an unchanged graph
    agree. The sort is deterministic but NOT total — two edges to one Source
    whose notes agree are engine-ordered — and nothing downstream may depend on
    row POSITION: select a link by its source identity, never by index.
    """
    ids = list(point_ids)
    if not ids:
        return {}
    rows = graph.query(
        "MATCH (n:Point)-[ef:extractedFrom]->(s:Source) "
        "WHERE n.id IN $ids "
        + _decoration_return("n.id, s.url, ef.sourceVersion, s.contentHash", snapshots),
        params={"ids": ids},
    ).result_set
    out: dict[str, list[dict]] = {}
    for pid, url, remembered, current in _decoration_rows(rows, snapshots):
        recorded = version_operand(remembered)
        now = version_operand(current)
        out.setdefault(pid, []).append({
            "source": url or "",
            "recorded": recorded,
            "current": now,
            "currency": currency_status(recorded, now),
        })
    for links in out.values():
        links.sort(key=lambda lk: (lk["source"], lk["recorded"]))
    return out


def read_reference_currency_links(
        graph, entity_ids: Iterable[str]) -> dict[str, list[dict] | None]:
    """#5199 — the same pair, read for an **ENTITY** (`:Object` / `:Event`).

    ``read_currency_links`` answers for a **Point**, over its ``extractedFrom``
    links. A derived ``:Object`` / ``:Event`` has no such link: it reaches its
    source through ``(Source)-[:references]->(entity)`` (§3.4), which is the
    link that carries the ``sourceVersion`` note for the DERIVATION classes
    (owner ruling 2026-09-25, option A — ``Event``/``Document`` annotate, an
    identity/mention ``Object`` link carries no ``sourceVersion``). Without this
    read the question *"are the entities we reason about still about the content
    we hold?"* is unanswerable for every class except ``:Point``, which is the
    gap #5199 names.

    Returns ``{entity_id: [link, ...]}`` — the same row shape as
    :func:`read_currency_links` (``source``, ``recorded``, ``current``,
    ``currency``) — keyed by the id the CALLER used. THREE states, and they are
    deliberately distinguishable:

    * ``[link, ...]`` — the covered node's links, in ``(source, recorded)``
      order;
    * ABSENT — no inbound ``references`` link, or not in the batch. The caller's
      verdict is :func:`aggregate_currency`'s anti-vacuity ``unknown``;
    * ``None`` — the address named MORE THAN ONE node, so it is REFUSED rather
      than answered (see the identity paragraph below). Absence must never be
      read as "nothing references this entity" when the truth is "this read
      declined to pick a node", so the refusal keeps its key.

    ⛔ AN ``Object`` READS ``unknown``, AND THAT IS THE ANSWER, NOT A BUG. Its
    link carries no ``sourceVersion`` by the same ruling, so the pair is
    unfillable and :func:`currency_status` returns ``unknown`` — deliberately
    never ``current``. Do not "fix" this by stamping an anchor onto an identity
    link: that reverses the ruling and is pinned against in
    ``tests/test_source_version_references_5199.py``.

    Identity: a row is attributed to the COORDINATES THE CALLER USED, never to
    a derived value. Three coordinates are legal because the provenance writers
    mint three node shapes, and each is addressed differently:

    * a ``:Source`` (D10: a document IS a source) is addressed by ``url``
      (``projection/edges.py``'s ``key_clause = "{url:$eid}" if entity_label ==
      "Source"``). ``_upsert_document`` happens to also write
      ``s.id=coalesce(s.id, $id)``, but ``_mint_source_stub`` writes NO ``id``
      and a Source's ``id`` is not guaranteed to equal its ``url`` — so a read
      that matched ``id`` alone would report ``unknown``, with no links, for
      every stub-minted document provenance while the note sits on the edge;
    * a legacy raw-Cypher ``:Event`` carries only ``eventId``;
    * ``id`` is the ordinary coordinate for an ``:Event`` / ``:Object``.

    ⛔ ONE ADDRESS, ONE REFERENCED NODE — OR NO ANSWER. A single address can
    name more than one node (``entity_identity.py`` names this fold as the
    historic wrong answer: *MATCH returning several rows … folds two identities
    into one value*). Rather than union several nodes' links under one verdict —
    which can accuse the wrong entity and can downgrade a current node on a
    stranger's link — an address that resolves to more than one node keeps its
    key with a ``None`` value: the read REFUSED it (see the three states above),
    and :func:`aggregate_currency` is never asked.

    ⚠️ THE REFUSAL COUNTS *REFERENCED* NODES — the honest limit of an
    edge-anchored read, stated rather than implied. The query walks
    ``references`` edges, so a node with no inbound link is invisible to the
    check: an address naming one LINKED and one UNLINKED node is answered for
    the linked one. Making the refusal TOTAL needs a node-anchored pre-read
    (``MATCH (n) WHERE n.id IN $ids OR …``), which is a label-less scan of the
    graph and therefore a cost decision, not a free addition. Until then:
    uniqueness is ``entity_identity._require_unique_id``'s job, and an address
    that names a linked node plus an unlinked twin reads as the linked node's
    verdict.

    This function owns the graph read itself (one query, as
    :func:`read_currency_links` does), the pair extraction and the ordering. The
    §4.6 **aggregate** is what it leaves to its caller — that is
    :func:`aggregate_currency`'s job, and passing it the pairs is the call site's.
    """
    ids = list(entity_ids)
    if not ids:
        return {}
    wanted = set(ids)
    rows = graph.query(
        "MATCH (s:Source)-[ref:references]->(n) "
        "WHERE n.id IN $ids OR n.eventId IN $ids OR n.url IN $ids "
        "RETURN id(n), n.id, n.eventId, n.url, s.url, "
        "ref.sourceVersion, s.contentHash",
        params={"ids": ids},
    ).result_set
    out: dict[str, list[dict] | None] = {}
    idents: dict[str, set] = {}
    for node_uid, nid, neid, nurl, url, remembered, current in rows:
        recorded = version_operand(remembered)
        now = version_operand(current)
        row = {
            "source": url or "",
            "recorded": recorded,
            "current": now,
            "currency": currency_status(recorded, now),
        }
        # The NODE's identity — used only to detect an address that names more
        # than one node, never to key a row. It is the engine's own node id
        # (`id(n)`, stable within this query snapshot, which is all that is
        # needed), NOT a fingerprint of the node's VALUES: two distinct nodes
        # can carry the same coordinates (`id:'x'` twice is exactly the raw
        # duplicate corruption `entity_identity._require_unique_id` refuses
        # first), and a value fingerprint would call them one node — the very
        # fold this check exists to catch. A derived property key would do the
        # same, which is why the row returns no derived identity at all.
        ident = node_uid
        # Attribute to EVERY coordinate the caller actually asked for. An empty
        # string is not a coordinate, so a `id: ''` node is reached through its
        # `eventId`/`url` rather than skipped. The coordinates are DEDUPED: the
        # ordinary production shape carries ``id`` and ``eventId`` with the SAME
        # value, and appending once per coordinate would double that row.
        for key in dict.fromkeys((nid, neid, nurl)):
            if key and key in wanted:
                out.setdefault(key, []).append(dict(row))
                # `ident` goes in AS the engine returned it. Coercing it through
                # `or ""` would turn node id 0 into the empty string and fold it
                # with any other falsey id — an accidental VALUE fingerprint,
                # which is exactly what this set must never be.
                idents.setdefault(key, set()).add(ident)
    # ONE ADDRESS, ONE NODE — OR NO ANSWER (see the docstring). An address that
    # named more than one node keeps its KEY with a ``None`` value: a verdict
    # assembled from a node the caller may not have addressed is not an answer,
    # but silently dropping the key would make a REFUSAL indistinguishable from
    # "no inbound reference" — and a caller that cannot tell those apart could
    # read absence as "nothing references this entity".
    for key in [k for k, seen in idents.items() if len(seen) > 1]:
        out[key] = None
    for links in out.values():
        if links is not None:  # a refused address keeps its `None` (see above)
            links.sort(key=lambda lk: (lk["source"], lk["recorded"]))
    return out


@dataclass
class SearchResult:
    id: str
    content: str
    point_kind: str
    scores: SearchScores | None = None
    match_source: Literal["fts", "vector", "structural", "rrf", "tfidf",
                         "session"] = "rrf"
    ep: EpBreakdown | None = None
    relationships: list[dict] = field(default_factory=list)  # SDK compat (sdk.py passes it; non-point = empty)
    # #6971: the fail-loud counterpart to an all-empty ``relationships`` list.
    # The bounded decoration seeds every requested point with ``[]`` and fills
    # it afterwards; when the decoration query RAISES, the caller used to get
    # that seeded dict back verbatim — so "this point has no IMPL/NAND edges"
    # and "the edges could not be read" were the same wire shape. Set by the
    # search path when ``RelationshipDecoration.decoration_error`` is non-empty
    # (the unavailability is a property of the BATCH, so every hit carries it).
    # Empty ⇒ absent from the wire (additive, byte-identical default).
    relationships_unavailable: str = ""
    # #125 capture metadata (document entity_type) — optional, empty for non-docs
    topics: list = field(default_factory=list)
    summary: str = ""
    session_id: str = ""
    event_id: str = ""
    source_path: str = ""  # #167: file path for agent to open/search
    # #1353 promoted epistemic state (D8) — first-class, absent when unknown:
    status: str = ""  # live / superseded / deprecated / retracted / draft
    # #2294: the legacy flag-based dead marker. ``invalidate_point`` sets
    # ``outdated=true`` and leaves ``status`` untouched, so a status-only
    # terminal test cannot see it — the reader must combine the two through
    # ``live.is_terminal_status`` (#2901: ONE declaration, imported by every
    # reader that must skip non-current Points). Additive in ``to_dict``
    # (emitted only when true), so live hits stay byte-identical.
    outdated: bool = False
    # #14796: the POSITION axis — the durable `isClosed` marker and the
    # `pipelineSlot` the row sits in, carried from the SAME state map the two
    # keys above come from (`fetch_point_epistemic_state` projects them; see
    # `sdk._tortoise_fts_query`'s construction). ⛔ Emitted whenever the producing
    # query's DECORATION reached the row — always for an ordinary POINT hit
    # (`isClosed` defaulting to `False`), so a live point hit gains
    # `isClosed: false` on the wire; `None ⇒ absent` is the un-decorated /
    # failed read, not the common one. ⛔ NOT every FTS hit: the decoration is
    # POINT-ONLY (`(n:Point)`; a non-point type empties the state map), while
    # the FTS leg also serves `:Object`/`:Subject` — those carry neither key, so
    # "the ordinary hit" means the ordinary POINT hit. The round-8
    # `byte-identical` claim was vacuous; the BEHAVIOUR stands (a stored `0`/`false` emits `False`, never vanishing).
    # ⛔ Without these two fields the markers stopped at the state-map boundary:
    # the ask lane's D8 gate asked `live.is_terminal_status` for an axis no hit
    # dict carried, so it answered from the word alone on EVERY production hit —
    # a conversion that could not fire (measured at 5fc92e3, review round 8).
    is_closed: bool | None = None
    pipeline_slot: str | None = None
    # #14721 (R3): `superseded_at` (the OLD row's `validTo` — when it stopped
    # being current) and `source` (the successor's `sessionId` — which document
    # the correction came from) are additive, PRESENT-ONLY keys on this block;
    # `fetch_point_epistemic_state` is the single producer that fills them.
    superseded_by: dict | str | None = None  # {id, content_snippet, created_at, superseded_at?, source?} | successor NAME (non-Point entity) | None
    supersedes: list[dict] = field(default_factory=list)  # [{id, content_snippet, created_at}]
    # E6 (#1538) D5/D7: promoted validity-window fields — additive, emitted
    # only when present (undated points ⇒ empty string, no marker). Written
    # by supersede_point/invalidate_point (D2).
    valid_from: str = ""
    valid_to: str = ""
    expired_at: str = ""
    # #2350 (E-prec): the additive per-end precision layer + the 3-state end
    # (``open`` | ``known`` | ``unknown``). Empty means the precision was not
    # declared (legacy window — ``valid_from``/``valid_to`` read as day
    # precision, the pre-#2350 default); ``end_state`` is emitted whenever the
    # point carries ANY window information, so an ended-unknown window is
    # distinguishable from a still-true one on the wire.
    valid_from_precision: str = ""
    valid_to_precision: str = ""
    end_state: str = ""
    # #9201: each END's PRESENCE, separate from its precision. A present-but-
    # unorderable bound (``validFrom=""``/``"TBD"``) resolves to precision
    # ``None`` — it names no instant — but the point still carries that bound,
    # and the block must still report ``null`` so this surface agrees with
    # ``assembly``/``get_historical_knowledge`` (both of which always carry the
    # null). The presence datum is what a truthiness gate cannot infer once the
    # precision stops standing in for it. Never emitted themselves.
    valid_from_present: bool = False
    valid_to_present: bool = False
    subject: dict | None = None  # {id, name, kind} | None — ≤1 hop, fail-closed (D10)
    # #4889: the fail-loud counterpart to an absent ``subject``. Emitted only
    # when the whole batch resolved no subject AND the graph has no
    # ``aboutSubject`` producer at all — so it says "this field cannot be
    # populated here", never "these points happen to have none". Empty ⇒
    # absent from the wire (additive, byte-identical default).
    subject_unavailable: str = ""
    # A5 (#2070): stored evidence mark (``has_answer`` — written by the
    # eval ingest / fixture seeding; the product extractor does not write it
    # yet, so production hits are False). Carried so the ask lane's
    # ``apply_evidence_boost`` stored-mark fallback has material. Additive
    # in to_dict (emitted only when True — the wire shape stays clean for
    # the 99% unmarked majority).
    has_answer: bool = False
    # Provenance enrichment (objectives 5/9; owner decision #3837 — the default
    # path carries source + when learned + confidence; confidence already rides
    # ``ep``). ADDITIVE and OFF by default: the point fetch reads these columns
    # ONLY when ``search_provenance_enabled()``, and ``to_dict`` emits the
    # ``provenance`` block only when a value is present, so a default call is
    # byte-identical to pre-change output.
    source_ref: Any = None  # Point.extractedFrom — the Source/document link
    captured_at: str = ""   # Point.createdAt — when the fact entered memory
    # #5581 (the #5038 read-path half): the Point's OWN §4.6 currency verdict —
    # the AGGREGATE over its ``extractedFrom`` links, never one link's pair —
    # and the links that make it ``stale``, whose sources are what the ruling
    # requires the row to DISCLOSE ("older fact from source X"). Both ride
    # INSIDE the provenance block and only under the same flag that fetched
    # them, so an unflagged call stays byte-identical; empty ⇒ absent.
    currency: str = ""  # current | stale | unknown
    outdated_sources: list = field(default_factory=list)  # the behind links
    # #13103 — the FAULT-IN label. Non-empty iff this hit's content came from the
    # RECORD because the node was not resident in the graph (the residency window
    # demoted it). Value: ``residency.RESIDENCY_FAULTED_IN``.
    #
    # ⛔ PRESENT-ONLY, so a resident hit's wire shape is byte-identical — the same
    # additive rule every other marker on this class follows. ⛔ It is not a
    # ``degraded`` and not an absence: the answer is COMPLETE (the record is the
    # source of truth, `STORAGE-ARCHITECTURE.md` §2.0) and this key says where it
    # came from, so a consumer that sees the same node faulted in twice can weigh
    # it as IOPS rather than as an outage.
    residency: str = ""
    # #8658: the Point's VERBATIM PROVENANCE — the anchor Slice A's
    # ``retrieval.package_evidence_pool`` (#2683) collapses a distilled point's
    # own source chunk/turn onto (``quote`` + ``source_turn_id``) and the
    # address #2684 surfaces (``span_start``/``span_end``). The eval lane's
    # ingest supplies all four (``tools/longmem_eval/ingest.py::
    # point_props_for_hits``); the PRODUCT point fetch read none of them, so
    # ``_is_own_source`` returned False on its first line (empty quote) and
    # both provenance legs were INERT on real graphs.
    #
    # ADDITIVE and PRESENT-ONLY in ``to_dict``: each key is emitted only when
    # the Point actually carries the datum, so an unprovenanced hit — every row
    # written before E3/E4, and every row whose writer never had a verbatim
    # source — stays byte-identical to pre-change output. A default that
    # emitted four empty fields would make every legacy hit look provenanced to
    # the package's own truthiness gates.
    #
    # ⚠️ This is a DEFAULT-ON additive response field, and that IS a departure
    # from the #3986 carve-out recorded on ``search_provenance_enabled`` above
    # ("a default-off response field is not a surface change") — the shape that
    # does not gate as an addition is by definition the one that is OFF by
    # default and leaves the response unchanged when off
    # (``CONTRIBUTING.md``). ⛔ So the response shape DOES change here, and that
    # is stated plainly rather than argued away: what is NOT novel is the
    # INFORMATION — the four values are the point's OWN stored verbatim anchor,
    # already on the node, already emitted to any caller of the eval lane, and
    # already named by ``package_evidence_pool``'s docstring as the key it
    # collapses on — but a default-on key is still a response addition, so it
    # is RECORDED as one. A default-off gate was rejected because it would keep
    # the read path's own documented contract inert by default, which is the
    # defect #8658 exists to remove. ⛔ It IS recorded, in the one place that
    # records response fields: four `response_fields` rows on `tortoise_search`
    # in ``config/surface-manifest.yml``, rendered into the "Recorded response
    # fields" table in ``docs/product/mcp-sdk-surface.md``.
    # (An earlier draft of this comment claimed no such surface existed — it
    # does: the block, its `check` validation, and its `render` are all in
    # ``tools/surface_manifest.py``, and ``CONTRIBUTING.md``"s "it must still be
    # recorded" applies to exactly this shape. The `outdated` row is the
    # non-flag-gated precedent.)
    quote: str = ""
    source_turn_id: Any = None
    span_start: Any = None
    span_end: Any = None

    def to_dict(self) -> dict:
        """Convert to JSON-safe dict for API responses."""
        d = {
            "id": self.id,
            "content": self.content,
            "point_kind": self.point_kind,
            "match_source": self.match_source,
            "relationships": self.relationships,
            "topics": self.topics,
            "summary": self.summary,
            "sessionId": self.session_id,
            "eventId": self.event_id,
            "sourcePath": self.source_path,
            # Backward-compat aliases (Phase 0 migration from old search() API).
            # IMPORTANT: "similarity" was cosine (0-1) in Phase 0; now it's the
            # RRF fusion score (rank-based, typically 0.01-0.05). Clients that
            # threshold on similarity must recalibrate. (#23)
            "similarity": self.scores.rrf if self.scores else 0.0,
            "snippet": self.content[:200] if len(self.content) > 200 else self.content,
        }
        if self.scores:
            d["scores"] = asdict(self.scores)
        if self.ep and self.ep.evidence is not None:
            ep_dict = asdict(self.ep)
            if self.ep.variance is None:
                ep_dict.pop("variance", None)
            d["ep"] = ep_dict
        # #1353 promoted state — additive keys, emitted only when known (#1353 D8)
        if self.status:
            d["status"] = self.status
        # #2294: the flag half of the terminal vocabulary, emitted only when
        # set (the same additive D8 rule as ``status`` above). Without it the
        # ``invalidate_point`` terminal state is INVISIBLE to consumers that
        # only see the wire — e.g. the ask lane's decoration gate, which must
        # never render a terminal hit as current.
        if self.outdated:
            d["outdated"] = True
        # #13103 — the fault-in label, PRESENT-ONLY (a resident hit is byte-identical).
        # Two facts, each in its governed home: ``residency`` is the marker's field
        # (``residency.RESIDENCY_FAULTED_IN``) and ``servedFrom`` is the store that
        # answered, in the vocabulary the record door already emits
        # (``record_serve.ServedAnswer.as_wire``). ``fallbackReason`` names WHY the
        # fast tier could not answer, from the tuple ``record_serve`` governs and
        # COUNTS, so the rate is measurable rather than asserted.
        if self.residency:
            from .record_serve import FALLBACK_NOT_RESIDENT
            from .residency import RESIDENCY_FIELD

            d[RESIDENCY_FIELD] = self.residency
            d["servedFrom"] = "record"
            d["fallbackReason"] = FALLBACK_NOT_RESIDENT
        # #14796: the POSITION axis, same rule (emitted whenever the producing
        # query's decoration reached the row, so an ordinary point hit carries
        # `isClosed: false`; only an un-decorated read is unchanged).
        # `is_closed` is normalised with `bool()` — the read every other consumer
        # of the marker makes (`live.is_position_ended`: a truthy non-boolean
        # legacy value is an ending) — while the slot rides as stored, because
        # the shared predicate compares the SLOT's value, not its truthiness.
        if self.is_closed is not None:
            d["isClosed"] = bool(self.is_closed)
        if self.pipeline_slot is not None:
            d["pipelineSlot"] = self.pipeline_slot
        if self.superseded_by:
            d["superseded_by"] = self.superseded_by
        if self.supersedes:
            d["supersedes"] = self.supersedes
        # E6 (#1538) D7: window fields — additive keys, emitted only when
        # present (#1353 D8 rule).
        # #9741 review P3-2: PRESENT, not truthy. ``if self.valid_from:``
        # dropped a stored ``0`` — a legal epoch instant (``create_point(
        # validFrom=0)``; the write boundary orders it) — so the wire said "no
        # window" while ``valid_from_precision: "day"`` rode the same hit. The
        # renderer's own fix could not reach this: the value was gone before it
        # arrived. ``""`` keeps its ABSENT spelling on purpose — it is what the
        # write path stores for "no bound", and putting it on the wire would
        # mint an asserted end that the eval lane's ``is_stale_entry`` reads as
        # ENDED (#9202's END_UNKNOWN, the C6 regression the annotation contract
        # in ``tools/longmem_eval/retrieve.py`` records).
        for _field in ("valid_from", "valid_to", "expired_at"):
            _bound = getattr(self, _field)
            if _bound or (_bound is not None and _bound != ""):
                d[_field] = _bound
        # #2350 (E-prec): the precision block, emitted only when the point
        # carries window information at all — undated points stay byte-
        # identical (no keys), a dated point states its end state so a
        # still-true window (``open``) is never confused with one whose end is
        # un-datable (``unknown``). ``valid_from_precision`` is INCLUDED in the
        # gate: a falsey-but-present start (``""``) is a real bound for the
        # ONE read-projection home, so the resolved value must reach the
        # wire — gating on a truthy ``valid_from`` alone silently dropped the
        # block on that surface only (the cross-surface drift of #2350).
        #
        # #9201: the presence halves. A present-but-unorderable bound resolves
        # to precision ``None`` (it names no instant), so the precision can no
        # longer stand in for presence: the key is emitted with ``None``, which
        # is what ``assembly`` / ``get_historical_knowledge`` report for it.
        # An ABSENT bound (the open-end shape) still emits no key at all.
        if (self.valid_from_present or self.valid_from or self.valid_to
                or self.valid_to_present
                or self.valid_to_precision or self.valid_from_precision):
            if self.valid_from_precision or self.valid_from_present:
                d["valid_from_precision"] = self.valid_from_precision or None
            if self.valid_to_precision or self.valid_to_present:
                d["valid_to_precision"] = self.valid_to_precision or None
            if self.end_state:
                d["end_state"] = self.end_state
        if self.subject:
            d["subject"] = self.subject
        # #4889: loud counterpart to the absent ``subject`` key above — only
        # set when the Subject layer's producer is missing entirely.
        if self.subject_unavailable:
            d["subject_unavailable"] = self.subject_unavailable
        # #6971: the same contract for ``relationships`` — emitted only when
        # the bounded decoration query actually raised, so the seed-and-fill
        # all-empty shape can never again read as "genuinely no edges".
        if self.relationships_unavailable:
            d["relationships_unavailable"] = self.relationships_unavailable
        # A5 (#2070): additive evidence mark — emitted ONLY when known
        # (unmarked hits stay byte-identical on the wire).
        if self.has_answer:
            d["has_answer"] = True
        # Provenance (#3837 owner decision: source + when learned). Additive —
        # emitted only when a value is present, so an unflagged call and an
        # unflagged empty-provenance hit both stay byte-identical.
        if self.source_ref or self.captured_at or self.currency:
            prov: dict[str, Any] = {}
            if self.source_ref:
                prov["source"] = self.source_ref
            if self.captured_at:
                prov["captured_at"] = self.captured_at
            # #5581: the §4.6 verdict, and — only when it is ``stale`` — the
            # SOURCED FYI the owner's ruling requires. Emitted only when the
            # flag fetched it (``currency`` is ``""`` otherwise), so the block's
            # pre-#5581 shape is unchanged for every unflagged caller.
            if self.currency:
                prov["currency"] = self.currency
            if self.currency == "stale" and self.outdated_sources:
                prov["fyi"] = {"reason": FYI_REASON_SOURCE_DRIFT,
                               "sources": self.outdated_sources}
            d["provenance"] = prov
        # #8658: verbatim provenance — additive keys, each emitted ONLY when the
        # Point carries it (present-only, so unprovenanced hits stay
        # byte-identical). ``span_start == 0`` is a REAL address and must
        # survive, so the gate is presence (``is not None``), never truthiness;
        # ``source_turn_id`` arrives as ``int|None`` and the graph drops a null
        # prop (#2949), so an absent link arrives as None or "".
        if self.quote:
            d["quote"] = self.quote
        if self.source_turn_id is not None and self.source_turn_id != "":
            d["source_turn_id"] = self.source_turn_id
        if self.span_start is not None:
            d["span_start"] = self.span_start
        if self.span_end is not None:
            d["span_end"] = self.span_end
        return d


# ── Query classification ────────────────────────────────────────────────────

def classify_query(
    query: str | None,
    kind: str | None,
) -> dict[str, bool]:
    """Determine which retrieval strategies to activate.

    - No text query → structural only (kind-filtered)
    - Text query present → all available strategies (FTS + vector + structural)
    """
    if not query or not query.strip():
        return {"fts": False, "vector": False, "structural": True}
    return {"fts": True, "vector": True, "structural": True}


# ── FalkorDB query runners ──────────────────────────────────────────────────

#: R3 (#1542) D4 leg-trace entry shape (the R2 #1541 shared contract):
#: {"leg", "ran", "degraded", "reason", "count"}. ``reason`` is never null
#: when ``degraded`` is true (shape rule). #4999 adds one OPTIONAL key —
#: ``mechanism`` — present only on an entry whose leg records WHICH path it
#: took. #4199 adds a second OPTIONAL key — ``scope``
#: (:data:`VECTOR_SCOPE_KEY`, value :data:`VECTOR_SCOPE_EMPTY`) — present
#: only on a vector entry whose ``scope_kinds`` predicate selected NO nodes.
#: Legs that do not pass any optional key are byte-identical to the shared
#: shape. #8488 adds a third OPTIONAL key — ``declined``
#: (:data:`LEXICAL_DECLINED_KEY`) — present on a lexical-arm entry that stood
#: down, in THREE shapes: the BM25 arm that RAN and declined to rank on a corpus
#: window (:data:`DEFAULT_BM25_CORPUS_CAP`, ``ran=True``); the record READ that
#: ran and was refused or failed (``ran=True, reason="record_text_declined"``);
#: and — #15546 — the record leg a residency declaration STOOD DOWN before it ran
#: (``ran=False, reason="residency-serve"``). ⛔ The three are told apart by
#: ``reason``, never by ``declined`` alone: a baseline that counts "declines"
#: must key on the reason it means. #13911 adds a fourth OPTIONAL key —
#: ``shortfall`` (:data:`VECTOR_SHORTFALL_KEY`) — on a VECTOR entry where the leg
#: MEASURED that it returned fewer rows than the caller asked for while the engine
#: had proved more sit behind the window it gave up on. Absent on every entry that
#: did not measure one — including a window the engine could not fill, which IS
#: the cohort (see that constant for the full rule).
def _trace_entry(leg: str, *, ran: bool, degraded: bool,
                 reason: str | None, count: int,
                 mechanism: str | None = None,
                 declined: bool = False,
                 provenance: str | None = None,
                 residency: str | None = None,
                 residency_source: str | None = None,
                 residency_declaration_read: str | None = None,
                 shortfall: dict | None = None,
                 error_type: str | None = None,
                 detail: str | None = None) -> dict:
    entry = {"leg": leg, "ran": ran, "degraded": degraded,
             "reason": reason, "count": count}
    if mechanism is not None:
        entry[VECTOR_MECHANISM_KEY] = mechanism
    if shortfall is not None:
        # #13911 (M1 §4): a MEASURED shortfall — the dense leg returned fewer
        # rows than the caller asked for while the engine proved there were
        # more behind the window it gave up on. Additive on purpose; see
        # :data:`VECTOR_SHORTFALL_KEY` for why it is not `degraded`.
        entry[VECTOR_SHORTFALL_KEY] = shortfall
    if declined:
        entry[LEXICAL_DECLINED_KEY] = True
    if provenance is not None:
        # #2518: which pass produced this entry, for a leg asked twice in one
        # read (see LEG_PROVENANCE_KEY).
        entry[LEG_PROVENANCE_KEY] = provenance
    if residency is not None:
        # #15546: the residency ROUTER's own verdict (`residency_router.REASONS`),
        # present on any entry a ROUTED record leg produced — whether it was
        # ASKED (`residency-miss` / `cache-unreachable` / `insufficiency`) or stood
        # DOWN (`resident` / `unassessed`, where the entry's own `reason` is
        # `residency-<route>` and `ran=False`). Without it a measurement sees "the
        # record answered" and cannot tell WHICH event routed it there; the events
        # have different repairs (§17.3).
        entry["residency"] = residency
    if residency_source is not None:
        # WHICH DECLARATION produced that reason: a `:Meta` node
        # (`meta:residency`) or this leg's own arming (`arming:<flag>`). The
        # reason alone cannot separate "the cache was declared partial" from "the
        # leg was armed", and the second reads ~100 % miss on an armed deployment
        # by construction.
        entry["residencySource"] = residency_source
    if residency_declaration_read is not None:
        # WHAT THE MARKER HELD, which `residencySource` cannot report once a
        # declaration falls through to this leg's arming. ⛔ The two sentinels are
        # DIFFERENT: `absent:no-meta-node` (read, held nothing — write a `:Meta`
        # node) vs `unread:TORTOISE_RESIDENCY` (never read — arm the flag), so the
        # trace must not fold them into `None` (`record_lexical._marker_read`).
        # ⚠️ The key is ABSENT in TWO states, and absence is not a value: no router
        # was asked at all — `sdk._record_lexical_searcher` with no graph handle
        # (`route is None`), and a caller that supplies `pg_text` directly without
        # `residency_reason` (a tool, or a test) — nothing was decided, so there is
        # nothing to report. The vocabulary above is complete only where a
        # decision exists.
        entry["residencyDeclaration"] = residency_declaration_read
    if error_type is not None:
        entry["error_type"] = error_type
    if detail is not None:
        entry["detail"] = detail
    return entry


#: #4028 — leg-trace reason recorded when the vector leg RAN but the
#: relevance floor removed every hit. Distinct from `empty_results` (the
#: graph simply had no near neighbour): this says "there were hits and none
#: of them was relevant", which the search surface must NOT mistake for a
#: leg failure and answer from the TF-IDF fallback.
BELOW_RELEVANCE_FLOOR = "below_relevance_floor"

#: #8430 review F2 — leg-trace reason recorded when the dense SCAN ran, found
#: no row, and the rows it would have scored were ALL DROPPED by the read seam
#: because none could be read at the query vector's own width.
#:
#: It exists because ``empty_results`` + ``degraded=False`` is a FALSE PASS in
#: this state: ``embedded > 0`` counted the stored vectors, so the leg claimed
#: "there are embeddings, just no near neighbour" over a candidate set the seam
#: had emptied — and ``_vector_leg_healthy`` counts exactly that as a healthy
#: arm, so ``require_hybrid_read`` certified a hybrid read over a dense leg that
#: was entirely dead. Before the #8430 seam the same store raised, and the leg
#: recorded ``query_failed`` + ``degraded=True``: this reason keeps that
#: DIAGNOSIS while removing the raise.
#:
#: ⛔ Reached by an encoder change with no re-embed (#1349's class) on a store
#: whose Points were all written caller-supplied (PR #3018's verbatim ``List``),
#: which is a supported shape — see the seam's own value-preserving test. The
#: common "no near neighbour" empty read is NOT this: one readable row is
#: enough for ``empty_results`` to be the honest verdict.
UNREADABLE_EMBEDDINGS = "unreadable_embeddings"

#: #5412 — leg-trace reason recorded when the caller supplied NO query vector
#: at all. The dense leg was never asked a question, so it neither ran nor
#: failed (``ran=False``, ``degraded=False``). Its own term is required:
#: without an entry the declaration could only infer ``leg_absent`` (a leg
#: blamed for not existing) or ``leg_trace_unavailable``, and
#: ``require_hybrid_read``'s refusal named that wrong cause. It must never
#: read as a healthy run — a keyword-only read is not a hybrid read (#2952).
NO_QUERY_VECTOR = "no_query_vector"

#: #16684 — leg-trace reason recorded when the interactive query embed did not
#: finish within its bounded wait budget (``embed_seam.QUERY_EMBED_BUDGET_S``,
#: capped by remaining read budget). The dense leg declined rather than blowing
#: the transport wait bound; it is never a silent keyword-only fallback (#13108).
QUERY_EMBED_BUDGET_EXCEEDED = "query_embed_budget_exceeded"


# ── #4999: the vector leg's MECHANISM (index vs scan) ───────────────────────
# Both the HNSW-index path and the brute-force full scan recorded an
# IDENTICAL leg-trace entry (``ran=True, degraded=False, reason="ok"``), so a
# caller could not tell a 4.97 ms indexed query from a 16.96 ms full scan of
# 7,859 Object vectors without reading this source. ``degraded`` deliberately
# does NOT carry the signal: per #2952 it means "the vector leg contributed no
# semantic results", and a brute-force scan DOES return semantic rows —
# flipping it would make :func:`require_hybrid_read` refuse a valid semantic
# read (see the #2952 tests). The path is reported additively instead.
#:
#: Trace-entry key carrying the mechanism (written by :func:`_trace_entry`,
#: read by callers); the value is one of the constants below, and the
#: key is absent when no path was taken (e.g. ``breaker_open``).
#:
#: ⛔ PER-LEG (#8488): the key's value set depends on WHICH leg carries it —
#: ``vector`` → the constants below (FOUR of them since #11642 added
#: :data:`MECHANISM_PGVECTOR`); ``fts`` → ``"bm25"``
#: (:data:`LEXICAL_MECHANISM_BM25`) when the lexical slot was scored
#: in-process by Okapi BM25, absent otherwise. A consumer must therefore
#: read the value together with ``entry["leg"]``; ``mechanism in
#: (MECHANISM_INDEX, MECHANISM_SCAN, MECHANISM_SCAN_FALLBACK,
#: MECHANISM_PGVECTOR)`` remains the right test for "a vector entry took a
#: known path" and is NOT a test for "the entry is a vector entry".
VECTOR_MECHANISM_KEY = "mechanism"
#: Index-accelerated ``CALL db.idx.vector.queryNodes`` produced the rows.
MECHANISM_INDEX = "index"
#: Brute-force scan and NO index was attempted (embedded mode — the design).
MECHANISM_SCAN = "scan"
#: Brute-force scan AFTER an index attempt failed (docker mode): the silent
#: fallback #4999 is about, now reportable on the trace rather than only in a
#: log line.
MECHANISM_SCAN_FALLBACK = "scan_fallback"
#: The ANN leg answered from the Postgres RECORD (#11642 / #4051 V1) —
#: ``public.<label>.embedding_vec`` over an HNSW index, reached through
#: :mod:`tortoise.record_vector`. It is a FOURTH value rather than a reuse of
#: :data:`MECHANISM_INDEX` on purpose: the graph's index and the record's index
#: are different stores with different failure modes, and a measurement that
#: cannot tell which one answered cannot price the move or detect a store
#: silently reverting to the other. ``MECHANISM_INDEX`` still means "the
#: in-graph ``CALL db.idx.vector.queryNodes`` answered" — which, after the
#: in-graph index is dropped, is a store that has not been migrated.
MECHANISM_PGVECTOR = "pgvector"

#: #13911 (M1 §4) — trace-entry key carrying a MEASURED shortfall of the graph
#: dense leg: the caller asked for `k`, the engine PROVED there were more rows
#: behind the window, and the widening loop was abandoned before it recovered
#: them. Value shape::
#:
#:     {"asked": <k>, "returned": <rows>, "window": <engine-yielded or None>,
#:      "cause": "widen_failed" | "widen_empty" | "predicate_ate_all"}
#:
#: `window` is the row count the engine yielded BEFORE the `#689` predicate for the
#: answer in hand; it is `None` only for `predicate_ate_all`, where no survivor
#: carries the column (the zero-row branch above learns the cohort is populated
#: from its own probe, not from a row).
#:
#: ⛔ WHY A KEY AND NOT `degraded` (the contradiction test, `#4999`): `degraded`
#: is RECORDED as "the vector leg contributed NO semantic results", and a brute-
#: force scan that returns rows must not set it — `_vector_leg_healthy` counts a
#: `degraded` entry as unhealthy, so `require_hybrid_read` would refuse a read that
#: DID fuse semantic rows, and `classify_leg_trace` would report `degraded` for a
#: read that answered. A short answer is a PARTIAL contribution, not an absent
#: one, so it rides the additive seam `#4999` itself introduced (`mechanism`,
#: `#4199`'s `scope`, `#8488`'s `declined`, `#2518`'s `provenance`): declared on
#: the leg trace, with `degraded` and the four read-status terms untouched. A
#: consumer reads it TOGETHER WITH `entry["leg"]` (`#8488`'s rule).
#:
#: ⛔ ABSENT IS NOT "NO SHORTFALL": the key is written ONLY where the leg MEASURED
#: that rows sit behind the window it gave up on. A window the engine could not
#: fill (`_window < fetch`) is the WHOLE COHORT and that short list IS the answer,
#: so it carries no key; an unreadable window (`_window is None`) proves nothing
#: and carries no key either (`None` is not `0`, the same rule `_window_size` obeys).
#:
#: ⛔ ONE NAMED EXCEPTION, and it is a WEAKER claim than the two above: the
#: zero-survivor branch (`cause="predicate_ate_all"`, the `#8429` review-F2 path)
#: never reads a window at all, so it declares with `window: None` — and there
#: `None` means UNMEASURED, never "the engine filled it". Its only evidence is the
#: leg's pre-existing UNFILTERED k=1 probe: the label's index holds at least one
#: node, and this read's predicate excluded every row the window returned. It does
#: NOT prove that rows sit behind the window (a three-row all-terminal cohort read
#: at `k=10` produces the identical payload), so a consumer must not read
#: `predicate_ate_all` as "more rows exist" — only as "the index answered for this
#: label and nothing it returned survived the predicate". Pinned by
#: `test_an_all_terminal_cohort_declares_the_unmeasured_window`.
VECTOR_SHORTFALL_KEY = "shortfall"

#: The dense leg's DEFAULT budget, in ms — ONE home for the number, because two
#: callers now have to agree on it (#11691). :func:`run_vector_query`'s
#: ``timeout_ms`` is this by default, :func:`degradation_chain` falls back to it,
#: and the RECORD leg's statement timeout is bound by it at construction
#: (``sdk._record_vector_searcher(timeout_ms=…)`` → ``record_vector.searcher``).
#: They are not independent: the record leg used to inherit
#: ``record_serve.RECORD_STATEMENT_TIMEOUT_MS`` (15 s) while the graph branches
#: got this, and the fused read used to JOIN its workers on the way out (#10893
#: removed that join for the legs it abandons), so a leg on a different budget
#: was a leg the cap could not bound — and is still a leg whose own store work
#: outlives the read, holding a door slot the read has stopped waiting for.
VECTOR_LEG_BUDGET_MS = 500
RECORD_TEXT_LEG_BUDGET_MS = 1500
RECORD_TEXT_LEG_BUDGET_ENV = "TORTOISE_RECORD_TEXT_LEG_BUDGET_MS"


def record_text_leg_budget_ms() -> int:
    """Read the current record lexical budget within the supported bounds."""
    try:
        from .record_serve import RECORD_STATEMENT_TIMEOUT_MS
    except ImportError:
        RECORD_STATEMENT_TIMEOUT_MS = 15_000

    try:
        budget = int(os.environ.get(RECORD_TEXT_LEG_BUDGET_ENV, ""))
    except ValueError:
        budget = RECORD_TEXT_LEG_BUDGET_MS
    if budget <= 0:
        budget = RECORD_TEXT_LEG_BUDGET_MS
    return min(RECORD_STATEMENT_TIMEOUT_MS, max(VECTOR_LEG_BUDGET_MS, budget))



def remaining_read_ms(started_at: float, read_budget_ms: int) -> int:
    """What is LEFT of a read's budget, measured from the leg that spent it.

    This is the reserve the record leg's division exists to create (#11691), and
    it is computed rather than assumed: the arithmetic that keeps the graph
    fallback inside the read has to be the SAME clock the collector uses, so this
    subtracts the time already spent — measured from just before the record leg
    was called, which includes the door's pool borrow, the connect and the
    ``set_config`` round trips that the statement timer itself starts after.

    The floor is ``1``, not ``0``, for the reason :func:`record_vector.
    record_statement_ms` floors its quotient: FalkorDB/Postgres drivers read a
    ``timeout`` of ``0`` as NO TIMEOUT AT ALL, so an exhausted read that computed
    ``0`` here would hand the graph branch an UNBOUNDED query — the exact trap
    this change exists to close, in the other leg.

    ⚠️ It never WIDENS the budget: a ``started_at`` in the future would make the
    elapsed time negative, and the ``min`` clamps that back to the read's own
    budget — a tightening only, like the door's ceiling.
    """
    elapsed_ms = int((time.monotonic() - started_at) * 1000.0)
    return max(1, min(int(read_budget_ms), int(read_budget_ms) - elapsed_ms))


# ── #2518: which PASS produced a leg entry ─────────────────────────────────
# A leg can now be asked MORE THAN ONCE in one read: the entity/fact-augmented
# key expansion's dense half runs the vector leg a second time with a composed
# query (#2518 indicator 2). The two entries were shape-identical — same
# ``leg``, ``ran``, ``degraded``, ``reason`` and even the same ``mechanism``
# (``scan``/``index`` from the same branch) — so NOTHING in the trace could say
# which one was the expansion, and a measurement could not attest that the arm
# engaged at all.
#
# Position and entry count are deliberately not accepted as provenance: a
# multi-arm read legitimately emits several ``vector`` entries into the same
# list (``recall_state(object_centric=True)``), which is the reason the
# ``VECTOR_SCOPE_KEY`` neutral rules exist. So the rule is the #8488 one for
# ``VECTOR_MECHANISM_KEY``, applied to a second per-entry fact: a consumer reads
# this value TOGETHER WITH ``entry["leg"]``.
LEG_PROVENANCE_KEY = "provenance"
#: The entry is the #2518 dense half of the entity/fact-augmented key expansion.
#: Absent on every other entry — including the shipped dense leg, whose
#: provenance is simply "the read asked for it".
PROVENANCE_ENTITY_KEY_EXPANSION = "entity_key_expansion"

#: ⛔ THERE IS NO PER-QUERY CAP ON THE RECORD'S SHARE ANY MORE, because there is
#: no tail to cap (#15597). `#15546` introduced `FAULT_IN_TAIL_MAX_ROWS` to bound
#: how much of a SATURATED graph answer the record could displace when the two
#: lists were rank-fused. Since `#15597` the record answers FIRST and the graph is
#: the fallback, so the two lists are never merged: a query gets the record's page
#: (already ``LIMIT limit`` at the statement) or, when the record could not
#: answer, the graph's. Keeping a cap over a list that is never built would be an
#: inert knob — the property it protected is now structural.

#: ⛔ NO RRF CONSTANT IS NAMED FOR THE SATURATED ARM (#15546 review). The union is
#: ``rrf_fusion`` consumed for its ORDER only — each row keeps its own scorer's
#: score — and the two lists are DISJOINT, so every candidate enters exactly one
#: list and its fused value is ``1/(k+rank+1)``. That is strictly decreasing in
#: ``rank`` for ANY ``k >= 0``, and the equal-rank case (resident rank i, record
#: rank i) is an exact tie whatever ``k`` is, resolved resident-first by the
#: caller's own tie-break. So ``k`` cannot move a single position: a named
#: constant here advertised a tuning surface that does not exist, and it could
#: disagree with the caller's ``fusion_k`` without changing a row. The default is
#: therefore left where it belongs — in ``rrf_fusion`` — and not restated here.


# ── #4199: the dense leg's material for the READ's own scope ────────────────
# The vector leg's health used to be judged against the WHOLE entity label:
# the zero-row guard counted every embedded Point, and a row-returning run was
# recorded ``ok`` — so a corpus that is embedded only OUTSIDE the requested
# kind (the measured production state: captured turn Points un-embedded,
# extracted Points embedded) was reported ``hybrid`` while the dense leg
# contributed NOTHING to the read's own material. The projection below is the
# entity_type → kind property mapping the read's KIND filter uses (mirrors
# ``sdk.recall_state``'s ``kind_field``); a scope-aware count over it is what
# lets :func:`run_vector_query` declare ``no_embeddings`` for a hollow scope.
_KIND_FIELD_BY_ENTITY = {
    "point": "pointKind",
    "operator": "op_type",
    "source": "sourceKind",
    "document": "documentKind",
    "object": "objectKind",
    "event": "eventKind",
    "subject": "subjectKind",
}

#: #4199 — trace-entry key recording that the arm measured an EMPTY scope
#: (its ``scope_kinds`` predicate selected NO nodes). The value is
#: :data:`VECTOR_SCOPE_EMPTY`. Written only by the measurement path: a FAILURE
#: record is never neutral, so the key is absent there (see the ``failure``
#: argument of :func:`run_vector_query`). Do not infer a non-empty scope from
#: the key's ABSENCE — absence is not evidence that the scope was non-empty.
VECTOR_SCOPE_KEY = "scope"
#: The arm's ``scope_kinds`` selected no nodes. An empty scope is a category
#: error for ``no_embeddings`` (#2952's deliberate rule — see
#: :func:`test_empty_scope_is_not_declared_un_embedded`), so such an entry
#: neither proves the read hybrid nor declares it degraded: it is NEUTRAL in
#: the aggregation. It exists so one arm measuring a DIFFERENT (empty) scope
#: cannot launder another arm's genuine degradation — the ``object_centric``
#: Point+Object laundering #4199's review found.
VECTOR_SCOPE_EMPTY = "empty"


# ── (C) #2952: declared degraded reads ──────────────────────────────────────
# The leg trace records WHAT each leg did; a consumer that would otherwise
# label the result "hybrid" needs an explicit DECLARATION that the vector
# (semantic) leg did not contribute. ``declared_degraded_read`` derives that
# marker from the trace; ``require_hybrid_read`` turns it into a fail-loud
# refusal for real-lane measurement (#2985 / PR #3005 posture). Both are
# additive and opt-in: default callers (leg_trace=None) see byte-identical
# behavior and never pay for either.

#: (C) #2952 — marker key identifying a declared vector-leg-unavailable read.
VECTOR_LEG_UNAVAILABLE = "vector_leg_unavailable"


def _vector_leg_healthy(entries: list[dict]) -> bool:
    """True when at least one IN-SCOPE vector entry did run, undegraded (#2952).

    #4199: an entry whose arm measured an EMPTY scope
    (:data:`VECTOR_SCOPE_EMPTY`) is not evidence the read was served — it is
    skipped. ``recall_state(object_centric=True)`` submits one vector arm per
    entity, and an arm whose kind scope holds no nodes scans the whole label
    and can return out-of-scope rows recorded ``ok``; that healthy entry must
    not launder another arm's genuine degradation.
    """
    return any(
        e.get("leg") == "vector" and e.get("ran") and not e.get("degraded")
        and e.get(VECTOR_SCOPE_KEY) != VECTOR_SCOPE_EMPTY
        for e in entries)


def _all_vector_arms_measured_empty_scope(entries: list[dict]) -> bool:
    """True when EVERY vector entry measured an EMPTY scope (#4199 review P1).

    A FAILURE record is deliberately NOT counted as an empty-scope
    measurement: it carries no :data:`VECTOR_SCOPE_KEY` and keeps its own
    ``reason``, so an empty scope cannot neutralise a failed leg (the
    ``failure`` argument of :func:`run_vector_query`'s ``_record``). A trace
    whose every arm failed therefore returns ``False`` and still fails
    closed.

    ``#2952``'s empty-scope rule is shared by C1 and C2. What counts as an
    empty scope, and the failure carve-out above, are stated once in
    :func:`run_vector_query`.
    """
    vecs = [e for e in entries if e.get("leg") == "vector"]
    return bool(vecs) and all(
        e.get(VECTOR_SCOPE_KEY) == VECTOR_SCOPE_EMPTY for e in vecs)


def _degraded_read_marker(reason: str, entries: list[dict]) -> dict:
    """The single marker shape (one construction site, #2952).

    ``vector_leg_unavailable`` / ``missing_legs`` are derived from the
    trace: a results-bearing TF-IDF fallback is a keyword-only read even
    when a healthy-but-empty vector entry is present, so the marker must not
    claim the embedder was unavailable (review P2 fix).
    """
    available = not _vector_leg_healthy(entries)
    return {
        "degraded_read": True,
        "hybrid": False,
        VECTOR_LEG_UNAVAILABLE: available,
        "missing_legs": ["vector"] if available else [],
        "reason": reason,
        "leg_trace": entries,
    }


def _results_bearing_fallback(entries: list[dict]) -> dict | None:
    """The TF-IDF fallback entry when it actually produced the rows (#2952).

    ``tortoise_fts_query`` runs the fallback only when EVERY primary leg
    returned zero rows, so a fallback entry with ``count > 0`` proves the
    returned rows are keyword-only — the read is NOT hybrid even if a
    vector entry recorded a healthy-but-empty run. ``count == 0``
    (``no_fallback_applicable``) returns no rows and is not disqualifying.
    """
    for e in entries:
        if e.get("leg") == "fallback" and (e.get("count") or 0) > 0:
            return e
    return None


#: #12382 — trace entries that DISCLOSE a read-side lever's decision and name no
#: retrieval leg. They are audit, not legs: they contribute no candidate row and
#: name no leg, so they can neither EARN :func:`declared_degraded_read`'s
#: structural-only escape nor DEFEAT it. (The excluded entry may have asked the
#: store for the pool's TEXT when it ran — that is still not a LEG: the escape is
#: settled by the legs the read asked, and a ``ran=True`` rerank entry can only
#: co-occur with a query, i.e. with a text leg, so the escape cannot fire on such
#: a trace either way.) An unknown vocabulary stays out of this set on purpose,
#: so a malformed or future leg still fails closed.
_NON_LEG_TRACE_ENTRIES = frozenset({"rerank"})


def declared_degraded_read(leg_trace: list[dict] | None) -> dict | None:
    """(C1) #2952 — explicit single-leg (vector-unavailable) declaration.

    Returns the marker dict when the trace shows a TEXT read whose vector
    leg did not run (``ran=False``) or ran degraded (``degraded=True`` — e.g.
    ``no_embedder``, ``encode_failed``, ``breaker_open``, ``query_failed``,
    ``index_missing``, ``no_embeddings``, ``timeout``, ``load_in_flight`` — a
    load that was still RUNNING when the read declined to wait for it, #13528),
    else ``None``.
    A leg the read never asked — ``no_query_vector``, recorded
    ``ran=False``/``degraded=False`` (#5412) — is also declared: it
    contributed no semantic rows, and the ``reason`` names that instead of
    the misleading ``leg_absent``.

    Shape: ``{"degraded_read": True, "hybrid": False,
    "vector_leg_unavailable": <bool — False for a keyword-only fallback whose
    vector entry ran healthy-but-empty>, "missing_legs": <["vector"] | []>,
    "reason": <leg-trace reason | "leg_absent" | "leg_trace_unavailable" |
    "tfidf_fallback">, "leg_trace": [...]}``.

    ``leg_trace=None`` returns ``None`` — an absent trace is not a
    declaration (a caller that wants the fail-closed treatment calls
    :func:`require_hybrid_read`, which refuses on it). A structural-only
    trace (no text leg — no fts/vector/fallback entry; e.g. a ``query=None``
    full scan) is a single-leg read BY DESIGN and also returns ``None``; an
    EMPTY trace, by contrast, reports nothing and is declared
    ``leg_trace_unavailable`` (fail closed). A fallback-only (TF-IDF) trace
    reports a text leg whose vector leg is absent → ``leg_absent``.

    An entry that DISCLOSES a read-side lever and asks no leg
    (:data:`_NON_LEG_TRACE_ENTRIES` — today only ``rerank``) is audit, not
    evidence about the read's legs: it neither earns the structural-only
    escape nor defeats it (#12382). Unknown vocabulary is NOT in that set, so
    a malformed or future leg still fails closed.

    #4199 empty-scope aggregation: ``recall_state(object_centric=True)``
    submits one vector arm per entity, and an arm whose ``scope_kinds``
    selected NO nodes (:data:`VECTOR_SCOPE_EMPTY`) is NEUTRAL — it neither
    proves the read hybrid nor declares it degraded. An arm that measured a
    different, empty scope therefore cannot launder another arm's genuine
    degradation.
    """
    if leg_trace is None:
        return None
    entries = [e for e in leg_trace if isinstance(e, dict)]
    # Positive structural evidence only: a trace whose ONLY leg is the
    # structural kind-scan is a single-leg read BY DESIGN (query=None full
    # scan). An unknown/malformed leg vocabulary does NOT earn this escape
    # hatch — it falls through and is declared (C1/C2 consistency, review P2).
    # ⛔ AN AUDIT-ONLY ENTRY IS NOT A LEG AND MUST NOT DEFEAT THE HATCH (#12382).
    # ``rerank`` is the fused-rerank lever's DISCLOSURE (``ran=False`` + a
    # reason when it declined); it names no retrieval leg and asks the store for
    # nothing. Without this filter, arming an unrelated opt-in lever on a
    # ``query=None`` full scan added a non-structural entry and the hatch
    # stopped firing — measured: the same correct 3-row read declared
    # ``degraded_read: True, vector_leg_unavailable: True, reason: "leg_absent"``
    # with the gate armed, blaming an embedder the read never consulted. The
    # rule the hatch exists for is unchanged: a trace that asks a text leg
    # still cannot escape, and an unknown leg vocabulary still fails closed
    # (filtering removes only the entries named here).
    legs = [e for e in entries if e.get("leg") not in _NON_LEG_TRACE_ENTRIES]
    if legs and all(e.get("leg") == "structural" for e in legs):
        return None
    # A results-bearing TF-IDF fallback is definitive proof the rows are
    # keyword-only — checked BEFORE the healthy-vector early return (a
    # healthy-but-empty vector entry must not launder a fallback read).
    if _results_bearing_fallback(entries) is not None:
        return _degraded_read_marker("tfidf_fallback", entries)
    vecs_all = [e for e in entries if e.get("leg") == "vector"]
    # #4199: an arm that measured an EMPTY scope is NEUTRAL — it neither
    # proves the read hybrid nor declares it degraded. Drop it before the
    # aggregation so it cannot launder (or be blamed for) another arm's
    # coverage: ``recall_state(object_centric=True)`` submits a Point arm and
    # an Object arm, and the Object arm's kind scope is often empty while its
    # unscoped scan still returns rows.
    vecs = [e for e in vecs_all
            if e.get(VECTOR_SCOPE_KEY) != VECTOR_SCOPE_EMPTY]
    # ``recall_state(object_centric=True)`` appends one entry per query
    # (Point + Object), so a single healthy IN-SCOPE vector entry proves the
    # leg ran. NOTE: stricter than the #3005 battery submission gate (ran AND
    # NOT degraded) — a degraded vector leg contributes no semantic results.
    if _vector_leg_healthy(entries):
        return None
    if _all_vector_arms_measured_empty_scope(entries):
        # EVERY vector arm measured an EMPTY scope: the read's scope holds no
        # nodes at all, so the dense leg is not to blame (#2952's empty-scope
        # rule — ``no_embeddings`` would be a category error there).
        return None
    vec = vecs[0] if vecs else None
    if vec is not None:
        reason = vec.get("reason") or "leg_absent"
    elif entries:
        # a text leg exists (fts/fallback) but no vector entry was recorded
        reason = "leg_absent"
    else:
        reason = "leg_trace_unavailable"
    return _degraded_read_marker(reason, entries)


#: ── #13674: the POSITIVE half of #2952's declaration vocabulary ─────────────
#: #2952 answered "a keyword-only read must never be PRESENTED as hybrid". This
#: is its mirror, and it is what the fix's last indicator measures: with the
#: embedder loaded, a query must DECLARE the leg it actually used. Without it a
#: healthy read is silent and "hybrid" is an inference from absence — exactly
#: the shape #2952 forbids in the other direction.
RETRIEVAL_HYBRID = "hybrid"
RETRIEVAL_KEYWORD_ONLY = "keyword_only"
#: No text leg was asked at all (a ``query=None`` full scan / a structural-only
#: trace). NOT a degrade and NOT hybrid — there is no dense leg for this read to
#: have used.
RETRIEVAL_NOT_APPLICABLE = "not_applicable"
#: No trace was supplied, so the read declares nothing. Distinct from
#: ``not_applicable`` on purpose: "nobody asked" is not "nothing was asked for".
RETRIEVAL_UNDECLARED = "undeclared"


def declared_retrieval_kind(leg_trace: list[dict] | None) -> str:
    """What legs a read ACTUALLY used — the non-raising mirror of #2952.

    ``require_hybrid_read`` answers the same question but REFUSES (raises) on
    anything short of a healthy in-scope vector leg, which is right for a
    capability gate and wrong for a caller that must still serve the rows it
    got. This returns the same verdict as a WORD, so a product read can declare
    its leg without changing what it returns:

    * ``hybrid`` — at least one IN-SCOPE vector entry ran and was not degraded
      (:func:`_vector_leg_healthy`), or every vector arm measured an empty scope
      (#2952's empty-scope rule).
    * ``keyword_only`` — a text leg was asked and the vector leg did not
      contribute (declared degraded, or absent from the trace).
    * ``not_applicable`` — no text leg was asked (structural-only / query=None).
    * ``undeclared`` — no trace, so there is nothing to declare.

    The predicates are the SAME ones ``require_hybrid_read`` uses, called in the
    same order, so the two cannot disagree about a given trace — a second
    hand-written classifier is how #4199's laundering would come back through a
    new door.
    """
    if leg_trace is None:
        return RETRIEVAL_UNDECLARED
    entries = [e for e in leg_trace if isinstance(e, dict)]
    legs = [e for e in entries if e.get("leg") not in _NON_LEG_TRACE_ENTRIES]
    # Structural-only is single-leg BY DESIGN (the same escape hatch both other
    # predicates honour): there is no dense leg this read could have used.
    if legs and all(e.get("leg") == "structural" for e in legs):
        return RETRIEVAL_NOT_APPLICABLE
    if declared_degraded_read(entries) is not None:
        return RETRIEVAL_KEYWORD_ONLY
    if _vector_leg_healthy(entries):
        return RETRIEVAL_HYBRID
    if _all_vector_arms_measured_empty_scope(entries):
        return RETRIEVAL_HYBRID
    # A trace with no vector entry at all cannot declare a dense leg.
    return RETRIEVAL_KEYWORD_ONLY


def require_hybrid_read(leg_trace: list[dict] | None,
                        *, lane: str | None = None) -> dict:
    """(C2) #2952 — fail-loud gate: refuse to label a single-leg read hybrid.

    Capability for real-lane measurement (aligns with the #2985 / PR #3005
    fail-loud pattern): returns ``{"hybrid": True, "vector_leg_unavailable":
    False}`` only when at least one NOT-degraded, IN-SCOPE vector entry RAN
    (:func:`_vector_leg_healthy` skips an arm that measured an EMPTY scope),
    or when EVERY vector arm measured an empty scope (#2952's empty-scope
    rule; ``declared_degraded_read`` is consulted first, so a marker it does
    return refuses here too). It raises
    :class:`~tortoise.exceptions.HybridReadUnavailableError` otherwise —
    including for ``leg_trace=None`` / empty / structural-only traces (a
    surface that cannot positively prove the vector leg fails closed).

    This proves the VECTOR (semantic) leg specifically — the #2952 failure
    class: at least one IN-SCOPE vector entry RAN and was NOT degraded (a
    ``degraded=True`` vector leg contributed no semantic results, so the
    read is keyword-only). This is deliberately STRICTER than the #3005
    battery capability gate, which asks only whether the vector strategy was
    SUBMITTED (``ran`` regardless of ``degraded``); a battery lane that
    records a score should delegate to this predicate so the capability it
    reports cannot be looser than this one. It is not a both-legs health check
    (the fts leg's own degrade is surfaced separately in the trace).

    Opt-in only: nothing in the product calls this by default, so healthy-
    path ranking and default result bytes are unchanged.
    """
    from .exceptions import HybridReadUnavailableError
    if leg_trace is None:
        marker = _degraded_read_marker("leg_trace_unavailable", [])
    else:
        entries = [e for e in leg_trace if isinstance(e, dict)]
        declared = declared_degraded_read(leg_trace)
        if declared is not None:
            marker = declared
        elif _vector_leg_healthy(entries):
            return {"hybrid": True, VECTOR_LEG_UNAVAILABLE: False}
        elif _all_vector_arms_measured_empty_scope(entries):
            # #4199 review P1: on THIS trace every vector arm measured an
            # EMPTY scope, and C1 declared nothing (``declared`` is None
            # here, or its marker would have been raised above) — applying
            # the same rule keeps the two gates aligned on this trace: a read
            # whose dense leg RAN over a scope with no nodes is not a refusal.
            return {"hybrid": True, VECTOR_LEG_UNAVAILABLE: False}
        else:
            # Positive proof required: an absent marker on a non-hybrid trace
            # (e.g. structural-only) must NOT pass as hybrid.
            marker = _degraded_read_marker("leg_absent", entries)
    raise HybridReadUnavailableError(marker, lane=lane)


def _id_expr(alias: str, entity_type: str, id_field: str) -> str:
    """Canonical Cypher identity projection for retrieval legs (#15947).

    `:Event` nodes may carry `eventId`, `id`, or both (`write_question` vs
    session indexer). Returning `coalesce(alias.eventId, alias.id)` ensures
    `id`-only decision Events are never returned as NULL while preserving
    `eventId` as the primary key whenever present.
    """
    if entity_type == "event":
        return f"coalesce({alias}.eventId, {alias}.id)"
    if entity_type in ("source", "document") and id_field == "id":
        # IDs from the record are strings. A graph-only stub has no ID
        # property, so use its graph node number in a disjoint key space.
        # Offset zero so even the first node has a truthy key. These local
        # keys never leave the search or enter the record or read ledger.
        return f"coalesce({alias}.id, -1 - id({alias}))"
    return f"{alias}.{id_field}"


# ── #10121: the tie-break every ranking leg shares ─────────────────
def recency_tie_clause(alias: str, id_field: str, *, entity_type: str | None = None) -> str:
    """The secondary sort every ranking leg appends after its own primary key.

    Three keys, three jobs: the leg's score orders, **recency** breaks the tie
    toward the most recently written row, and the id makes the order TOTAL
    (#3019's requirement — a rank-based fusion downstream cannot tolerate an
    unstable tie: it would pick a different pool every call).

    ⚠️ "Total" is NOT the same claim as "recency decides", and nowhere is the
    difference easier to lose than here. Where a stamp is CARRIED the recency
    key is real and the order is total. Where it is NOT, the key is the
    constant `''`, the engine silently defers to the next key (FalkorDB:
    "for equal values, it will go to the next property in the ORDER BY
    clause"), and the leg is ordered by `coalesce(<id_field>, '') DESC` —
    total, but recency-free. Which population you are in is a **per-WRITER**
    fact, not a per-label one (read off the writers, round-10 review):

    * `:Point` — carries both: `createdAt`/`updatedAt` are seeded by
      `create_point`'s `_create_map`, and a revision bumps `updatedAt`.
    * `:Object` / `:Subject` — `createdAt` stamped ON CREATE by
      `_upsert_object` / `_upsert_subject` (`coalesce($ca, $now)`).
    * `:Event` — **the exception, and the one to get right**: stamping is a
      per-DOOR fact, and ONLY the RECORD door stamps.
      `TortoiseSDK._apply_and_journal` (pre-built records — the provenance /
      indexer writes) synthesizes `createdAt` under
      `type in _JOURNALED_ENTITY_EVENT_TYPES` before the fold, and
      `_EVENT_HANDLED` omits the key on purpose so `_persist_extra_props`
      carries it onto the node (#2788,
      `tests/test_event_state_carrier_2788.py`);
      `tests/test_github_indexer.py::test_7951_indexer_journals_createdAt_for_events`
      pins the RECORD, and the node half was measured in round 10.
      `_create_entity` (the public `create_event` /
      `create_entity(type='event')`) does NOT: its only `createdAt` synthesis
      is gated on the Object/Subject REGISTRATION probes and is "provably
      Object/Event-inert" in its own words, so a `create_event` node carries
      NEITHER stamp (measured). `EventAPI.add_event` builds its payload
      without `createdAt` as well, and the session-indexer / connector writers
      set `startedAt` only. On the PRIMARY public Event door, therefore, the
      recency key is the constant `''` and the order falls to
      `eventId DESC` — which for `session_<id>` ids is not a clock.
    * `:Source` — `ingestedAt` is what these writers always stamp; a document
      `:Source` carries `createdAt` only when its producer emits one (an
      allowed extra prop, `_SOURCE_HANDLED`), and the structural stub
      (`projection/edges.py`) carries `ingestedAt` alone.
    * `:Object` stubs (hosted) — neither stamp AND no id: the original #3019
      residual. `coalesce(id, '')` is a constant there too, so the order
      inside that population is still engine row order; what the guard changes
      is that those rows move from the HEAD of the window to its TAIL, so they
      stop displacing addressable rows.

    ⛔ Widening the key to the stamp the undated families DO carry
    (`startedAt` for session/connector Events, `ingestedAt` for `:Source`)
    would change the DECIDED expression on #10121 and is therefore NOT part of
    this change — it is a reopen on that issue. Nothing here claims more than
    the table above.

    ``coalesce(..., '')`` is load-bearing, not defensive. The engine sorts NULL
    as the LARGEST value, so a bare ``updatedAt DESC`` puts every UNDATED row at
    the HEAD of the window — measured: an id-less ``:Object`` outranks every
    dated one, and the leg's ``LIMIT`` then spends the whole pool on rows the
    caller discards. ``''`` is the smallest string, so an undated row sorts as
    OLDEST — which is what "no timestamp" means — and a dated match keeps its
    slot.

    **Why recency, and not the id direction** (#10121's measured defect): the
    graph-side lexical scorer returns ONE score for a whole corpus of look-alike
    documents (2.0 across 131 documents, both engines), so the tie IS the
    ranking. #3019's ``id ASC`` resolved it oldest-first, and because ``id`` is
    minted from a millisecond timestamp (``ids.ulid()`` -> ``<ts-hex>-<uuid>``)
    the row created LAST took the last pool slot and was truncated out of the
    leg entirely — past the pool depth it carried no score at all, so no fusion
    weight, reranker or MMR could recover it. ``updatedAt`` before
    ``createdAt``: a tie should surface the LATEST REVISION (a dedup hit or
    ``update_point`` bumps ``updatedAt``; a fresh row stamps both), so one
    expression serves every family that carries EITHER stamp — and only those
    (see the per-writer table above). Live operators
    carry NEITHER property (``projection/__init__.py``: "probe: None"), so they
    fall through to the id key — which for minted ids is creation order.

    The id key is ``DESC`` on EVERY label. It is only the determinism key, so
    its direction carries no meaning; branching it per label is precisely how
    the first attempt at this fix got the id-less ``:Object`` case wrong.
    """
    # ``coalesce(<id>, '')`` on the id key, for the same reason the recency key
    # has one: the engine sorts NULL as the LARGEST value, so a BARE
    # ``<id> DESC`` puts every ID-LESS row at the HEAD of the window — and
    # ``:Object`` stubs are minted id-less (``MERGE (o:Object {name:$name})``),
    # so those head slots are spent on rows the resolver then discards
    # (``assembly.py``: ``if oid``). Measured on BOTH engines: bare
    # ``ORDER BY n.id DESC`` → ``[None, None, 'obj-aaa']``; with the coalesce →
    # ``['obj-aaa', None, None]``. This is also what makes the cypher half and
    # the Python half (:func:`recency_tie_key`) agree — both send an absent
    # identity to the TAIL.
    id_col = (
        f"coalesce({alias}.eventId, {alias}.id, '')"
        if entity_type == "event"
        else f"coalesce({alias}.{id_field}, '')"
    )
    return (
        f"{recency_key_expr(alias)} DESC, "
        f"{id_col} DESC"
    )


def recency_tie_key(recency: object, ident: object) -> tuple[str, str]:
    """The PYTHON-side twin of :func:`recency_tie_clause`'s secondary keys.

    Two legs sort in Python rather than in cypher — this one's vector index
    branch and ``bm25.bm25_rank`` — and #10121's review found them re-expressing
    the rule by hand (a three-pass sort here, a tuple key there), i.e. the same
    drift seam the cypher helper was created to close. Both use THIS, sorted
    DESCENDING.

    ⚠️ Scope, stated with its DIRECTION rather than as "not our problem": the
    comparison is STRING-based, as the cypher clause's is. A non-string stamp (a
    numeric epoch) sorts as the NEWEST here: ``str(20261201)`` is
    ``'20261201'`` and the discriminating character is the fifth one — ``'1'``
    against every ISO stamp's ``'-'`` — so it wins under ``DESC``. What the
    ENGINE does with a numeric stamp is type-precedence-dependent and is NOT
    asserted here (no measurement in this repo); the two sides are therefore
    known to agree for every string stamp and unverified for a numeric one. No writer emits one today (the
    writer test pins the stamps of ``create_point``; a props passthrough could
    still carry one), and making that impossible is its own change, not a silent
    guess made here.

    ``None`` is normalised to ``''`` on both components: ``''`` sorts as the
    OLDEST stamp and as the LAST identity, which is what the clause means by an
    undated or id-less row — and it makes the tuple comparable, which the raw
    values are not (``sorted([None, None])`` raises, and an id-less ``:Object``
    is a live population — that TypeError was swallowed by the index branch's
    ``except Exception`` and silently demoted every such read to a full scan).
    """
    return (
        "" if recency is None else str(recency),
        "" if ident is None else str(ident),
    )


def recency_key_expr(alias: str) -> str:
    """The recency EXPRESSION alone — the one a projection must RETURN.

    Split out of :func:`recency_tie_clause` because #10121's review found the
    window and the ranking disagreeing: the ORDER BY used the CASE below while
    the BM25 arm's corpus read and both vector index signatures projected a
    plain ``coalesce``, so a row stamped ``updatedAt: ''`` was admitted as the
    NEWEST by the window and then sorted as OLDEST — or dropped — by the
    ranking. One expression now decides both for every string stamp. (A
    non-string stamp is out of scope and stays that way: no writer emits one,
    and mixing engine type precedence with ``str()`` would need its own
    decision — see :func:`recency_tie_key`.)

    The CASE (not a plain ``coalesce``) is load-bearing: ``coalesce`` stops at
    the first NON-NULL, so ``updatedAt: ''`` would SUPPRESS a valid
    ``createdAt``. Measured on both engines, the CASE falls through and orders
    ``['2026-09-01', '2026-01-01', '']``. (``nullif`` is not registered on
    FalkorDB 4.20.6, hence the explicit comparison.)
    """
    return (
        f"CASE WHEN coalesce({alias}.updatedAt, '') = '' "
        f"THEN coalesce({alias}.createdAt, '') ELSE {alias}.updatedAt END"
    )


_FTS_KIND_FIELDS = {
    "point": "pointKind",
    "event": "eventKind",
    "subject": "subjectKind",
    "object": "objectKind",
    "document": "documentKind",
    "source": "sourceKind",
    "operator": "op_type",
}


def run_fts_query(
    graph, query: str, entity_type: str = "point", limit: int = 20,
    timeout_ms: int = 500, excluded_statuses: tuple | None = None,
    leg_trace: list[dict] | None = None,
    keep_numeric: bool = False,
    expansion_terms: list[str] | None = None,
    #: ⛔ `Callable[..., …]`, not the pre-#15597 four-positional shape: since
    #: `#15597` the record leg ALSO receives the caller's tokeniser policy as
    #: keyword-only arguments (`keep_numeric` / `expansion_terms`), and a caller
    #: implementing the old shape would raise `TypeError`, which the primary read
    #: catches into a `record_text_declined` trace entry — a false reason plus a
    #: silent fallback, on a store whose graph index may be retired.
    pg_text: Callable[..., list[tuple[str, float]]] | None = None,
    kinds: Sequence[str] | None = None,
    kind_concept_ids: Sequence[str] | None = None,
    physical_sources: bool = False,
) -> list[tuple[str, float]]:
    """Run full-text search via FalkorDB FTS index.

    Falls back gracefully if index doesn't exist or query fails.
    entity_type: 'point' (default), 'event', 'subject', 'document', 'object',
    'source', or 'operator'. Document FTS searches the _searchText index
    (#125) — the field the write path fills PER DOOR: a source writer passes
    `sdk._source_search_text` (the `title` when it has one, else the captured
    topic lexicon, else the `summary`), while the document fold concatenates
    title + summary + topics (`projection.entities._build_search_text`).
    Returns n.url for source and document (the :Source canonical key, #448 — a
    document IS a :Source), n.eventId for event, n.id for all other entity
    types.

    R3 (#1542) D4: ``leg_trace`` — when provided, appends a per-leg entry
    at EVERY exit branch (the FTS leg is recorded AT THE SOURCE, never
    reconstructed from the results dict — an absent strategy is
    indistinguishable from one that ran-and-returned-empty). The index-
    missing catch is promoted to ``reason="index_missing"`` so surface 11's
    owned negative ("fts skipped (no index)" vs "fts ran, no results") is
    truthful from R3 forward. Default None = no trace (byte-identical).

    ``pg_text`` (#13103, #15597) — the RECORD SERVED lexical searcher. Since
    #15597 it is the leg's PRIMARY surface and the graph is the fallback: the
    # text index lives in Postgres, so the leg that can answer over every row in
    # the tenant — resident or demoted by a residency window — runs first, and
    # the graph's `db.idx.fulltext` leg answers only when the record could not
    # (unarmed, unreachable, or returning nothing). When the record DOES answer,
    # the graph is not consulted at all.

    On the pre-#15597 shape (a graph answering first) the record was the FAULT-IN
    TAIL: a `db.idx.fulltext` index covers the nodes the GRAPH holds, so a node
    the residency window demoted was unfindable and the index "cannot mint an id
    for a node it does not index" (``SEARCH-ARCHITECTURE.md`` §9.1). ⛔ THE TAIL
    IS GONE, not merely idle: with the record answering first, every path that
    reached it had already asked the record, and re-asking the statement the
    primary read had just issued (or just failed on) cannot return anything new.
    Keeping a dead union body alongside a docstring that promised it fired was the
    #15597 review P2; the empty-answer fall-through below is what keeps a
    projection lag from becoming an invisible miss.

    ⛔ ONE ANSWER, NOT AN INTERLEAVING. The two sides are scored by DIFFERENT
    scorers (the graph's fulltext scorer vs Postgres ``ts_rank_cd``), so a score
    merge would compare two scales and silently re-rank the record's own answer.
    Each leg answers alone, and the caller's RRF consumes rank, not raw score.

    ``None`` (the default) is the pre-#13103 branch, byte-identical.
    ⛔ It is resolved by the CALLER on the request's own thread —
    ``record_tenant_effective`` reads a ContextVar and a worker thread does not
    inherit ContextVars, so resolving it here would find no tenant on every
    request and leave the leg silently off (the ``#11642`` round-2 P1).

    R2 (#1541) D1: the ``queryNodes`` path runs ``build_or_query`` — the
    shared OR-union tokenizer (tortoise.sparse) replaces the strict-AND raw
    passthrough so a point differing from the question by ONE token is no
    longer zeroed (RediSearch AND requires every whitespace term present).
    The operator path (label CONTAINS) is structural and unchanged; full-
    scan mode (query=None) never reaches this function. Single-token and
    stopword-only queries return the raw string — byte-identical to the
    pre-R2 behavior for inputs without RediSearch-special characters
    (escaped via escape_redisearch_literal, issue #1791). ⚠️ That is no longer
    a claim about every shape: an identifier-shaped or `_`-carrying query can
    emit MORE terms than its plain tokens (#8933, #12360 — see the call-site
    note below), so the raw-literal branch describes a query whose only
    surviving term is itself, not literally "a query with one token".

    Note: the connection-level `timeout` is passed straight to the FalkorDB
    driver (Graph.query(timeout=...)) so a slow query is killed server-side,
    not merely observed. The post-hoc check below remains as a safety net
    for drivers that ignore the timeout. (#249) The per-strategy circuit
    breaker additionally short-circuits after consecutive slow/failed
    queries so a wedged DB stops eating caller latency.
    """
    # #5404: entity_type is caller-controlled, and this leg interpolates its
    # capitalized form into a Cypher LABEL — the label is query STRUCTURE.
    # Guard at the ENTRY, not at the label: the breaker short-circuit below
    # returns [] before any label exists, so a guard placed there would let an
    # invalid type through silently whenever the breaker is open.
    validate_entity_type(entity_type)

    def _record(*, ran: bool, degraded: bool, reason: str | None,
                count: int) -> None:
        # #4489: the ledger note is UNCONDITIONAL (unarmed → no-op), placed
        # ahead of the opt-in trace so a default product read still records the
        # leg. Mutation: moving it inside the ``leg_trace`` gate → the read
        # funnel's leg count stays 0.
        _retrieval_metering.note_leg("fts", ran=ran, degraded=degraded)
        if leg_trace is not None:
            leg_trace.append(_trace_entry("fts", ran=ran, degraded=degraded,
                                          reason=reason, count=count))

    if entity_type == "operator":
        # Operators are Points with is_operator=true — match label via CONTAINS
        if not _breaker_allow("fts"):
            logger.warning("FTS circuit breaker OPEN — skipping FTS strategy")
            _record(ran=False, degraded=True, reason="breaker_open", count=0)
            return []
        try:
            start = time.monotonic()
            cypher = (
                "MATCH (n:Point) "
                "WHERE n.is_operator = true"
                + ("" if excluded_statuses == ()
                   else f" AND {_exclude_status_clause('n', excluded_statuses or TERMINAL_EXCLUDED_STATUSES)}")
                + "  AND toLower(n.label) CONTAINS toLower($query) "
                "RETURN n.id, 1.0 AS score "
                # #3019: every row scores a constant 1.0, so this leg is ONE giant
                # tie and DB row order would otherwise decide each operator's RRF
                # rank. The secondary key makes the order a function of the data.
                # #10121: the shared recency tie — the newest operator first.
                f"ORDER BY score DESC, {recency_tie_clause('n', 'id')} "
                "LIMIT $limit"
            )
            rows = graph.query(
                cypher, params={"query": query, "limit": limit}, timeout=timeout_ms
            ).result_set
            elapsed = (time.monotonic() - start) * 1000
            if elapsed > timeout_ms:
                # #561: post-hoc latency warning only — a driver that ignored
                # the timeout returned rows; keep them (real hangs are killed
                # server-side by the driver-level timeout, surfacing as an
                # exception → breaker failure below). #15905: name the cap and
                # the narrowing action.
                logger.warning("%s", format_cap_error(
                    "timeout_ms", timeout_ms, observed=f"{elapsed:.0f}ms",
                    hint="narrow the query/kind/scope or raise timeout_ms"))
            _breaker_record("fts", True)
            _record(ran=True, degraded=False, reason="ok", count=len(rows))
            return [(row[0], float(row[1])) for row in rows]
        except Exception as e:
            logger.warning("Operator FTS query failed: %s",
                           scrub_error_for_log(e, query))
            _breaker_record("fts", False)
            _record(ran=True, degraded=True, reason="query_failed", count=0)
            return []
    # #15597 — THE RECORD IS THE PRIMARY LEXICAL SURFACE, and the graph's
    # `db.idx.fulltext` index is the fallback. The inversion is the change the
    # owner's decision makes: the index moves to Postgres, so the leg that can
    # answer over EVERY row in the tenant (resident or not) goes FIRST, and the
    # graph answers only when the record could not.
    #
    # ⛔ WHAT THIS DOES NOT DO. It does not rescale the record's score to the
    # graph's (a second ranking authority would be worse than a different scale),
    # it does not weaken any status/kind predicate — `record_lexical` applies the
    # same `#689` and D10 cages in SQL — and it never turns a retrieval
    # accelerator into a 500: an unarmed, unreachable or declining record falls
    # through to the graph branch below with the remaining read budget.
    # ⚠️ READ THAT WITH THE PLACEMENT (#15597 review round 3): on an ARMED store
    # `graph_text_index` has RETIRED the graph's fulltext indexes, so this
    # fall-through is a PROJECTION-LAG path, not a safety net. A record outage
    # there is a text OUTAGE on all five labels (the graph branch answers
    # `index_missing` → [], at INFO), not a slower answer — and a residency
    # `serve` route is not honoured while the index is gone (`sdk.
    # _record_lexical_searcher`), because the route's premise is that very index.
    #
    # ⚠️ An EMPTY record answer also falls through. The graph is a derived cache
    # and can hold a node the record has not been projected yet; returning the
    # empty union would turn a projection lag into an invisible miss.
    #
    # ⚠️ The ONE observable difference in the response: the leg's raw score is
    # `ts_rank_cd` (0..~1) where the graph leg returned RediSearch TF-IDF (0..~20).
    # RRF discards leg scores, so a fused read is unaffected; the single-leg arm
    # compares a caller's `threshold` against it, and a floor above 0 was already
    # inert against the graph's scale. Declared, not hidden.
    from .graph_text_index import enabled as graph_fts_enabled

    _reserve_graph = pg_text is not None and graph_fts_enabled()
    _started = time.monotonic() if pg_text is not None else 0.0

    def _drain_pg_text_trace() -> None:
        """#14000: move record-leg fallback entries into the caller's trace."""
        sink = getattr(pg_text, "status_trace", None)
        if not isinstance(sink, list):
            return
        consumed = getattr(pg_text, "_trace_consumed", 0)
        new = sink[consumed:]
        with contextlib.suppress(Exception):
            pg_text._trace_consumed = len(sink)  # type: ignore[attr-defined]
        if new and leg_trace is not None and leg_trace is not sink:
            leg_trace.extend(new)

    def _record_primary() -> list[tuple[str, float]] | None:
        """The RECORD's lexical page, or ``None`` when it could not answer.

        ``[]`` is a REAL answer ("the record matched nothing") and is returned
        as such; ``None`` is "could not ask", and the caller must not confuse
        the two (`#5090` Q2).
        """
        if pg_text is None or not query:
            return None
        #: The ROUTER's reason, carried on the searcher the door built (#15546).
        #: Absent when no route was asked (a caller supplying ``pg_text``
        #: directly, e.g. a tool), which is why every use below is a getattr.
        #: ⛔ `#15597` inverted the ORDER, not this contract: the trace must still
        #: say WHY the record was asked, because ``residency-miss`` and
        #: ``cache-unreachable`` have different repairs.
        _why = getattr(pg_text, "residency_reason", None)
        _why_from = getattr(pg_text, "residency_source", None)
        _why_read = getattr(pg_text, "residency_declaration_read", None)
        verifying = False
        wait_ms = timeout_ms
        _record_started = time.monotonic()
        record_share = timeout_ms
        if _reserve_graph:
            record_share = (timeout_ms * 4 // 5 if timeout_ms >= 1000
                            else timeout_ms * 2 // 3)

        def _read_record():
            from .record_lexical import record_read_deadline

            token = record_read_deadline.set(_started + record_share / 1000.0)
            try:
                return pg_text(entity_type, query, int(limit), excluded_statuses,
                               keep_numeric=keep_numeric, expansion_terms=expansion_terms)
            finally:
                record_read_deadline.reset(token)

        try:
            if _reserve_graph:
                # #15546: statement_timeout cannot bound connection setup or
                # the whole transaction. Reserve part of the shared deadline
                # for graph FTS. Only the tenant-bound read may outlive this
                # wait. The worker never writes to the trace or uses the graph.
                pending: dict = {}
                with _leg_executor(1, pending) as pool:
                    future = pool.submit(contextvars.copy_context().run, _read_record)
                    pending[future] = "record_text"
                    wait_ms = remaining_read_ms(_started, record_share)
                    rows = future.result(timeout=wait_ms / 1000)
            else:
                rows = _read_record()
            # A completed record read can nominate rows whose kind has
            # since changed in the graph. Check those on the calling
            # thread, never in the record worker that may outlive us.
            verify = getattr(pg_text, "verify_residents", None)
            if rows and verify is not None:
                verifying = True
                rows = verify(rows, remaining_read_ms(_started, timeout_ms))
            _drain_pg_text_trace()
        except Exception as e:  # noqa: BLE001, RUF100 — the graph may still answer
            _drain_pg_text_trace()
            err_type = type(e).__name__
            raw_detail = scrub_error_for_log(e, query).removeprefix(f"{err_type}: ").strip()
            if not raw_detail:
                raw_detail = (f"timed out after {wait_ms}ms" if isinstance(e, TimeoutError)
                              else "no exception message")
            logger.warning(
                "record lexical leg did not answer: error_type=%s elapsed_ms=%d "
                "wait_ms=%d timeout_ms=%d detail=%s — falling back to the graph",
                err_type, int((time.monotonic() - _record_started) * 1000),
                wait_ms, timeout_ms, raw_detail,
            )
            if leg_trace is not None:
                leg_trace.append(_trace_entry(
                    # A failed resident check leaves actual matches unresolved,
                    # even with residency reporting off and a healthy fallback.
                    "fts", ran=True, degraded=verifying,
                    reason="record_text_declined", count=0,
                    declined=True, provenance="record_lexical", residency=_why,
                    residency_source=_why_from,
                    residency_declaration_read=_why_read,
                    error_type=err_type, detail=raw_detail))
            return None
        if leg_trace is not None:
            leg_trace.append(_trace_entry(
                "fts", ran=True, degraded=False,
                reason=("record_text" if rows else "empty_results"),
                count=len(rows), declined=not rows,
                provenance="record_lexical", residency=_why,
                residency_source=_why_from,
                residency_declaration_read=_why_read))
        return rows

    _primary = _record_primary()
    if _primary:
        _record(ran=True, degraded=False, reason="ok", count=len(_primary))
        return _primary
    if _reserve_graph:
        timeout_ms = remaining_read_ms(_started, timeout_ms)

    if not _breaker_allow("fts"):
        logger.warning("FTS circuit breaker OPEN — skipping FTS strategy")
        _record(ran=False, degraded=True, reason="breaker_open", count=0)
        return []
    # D10 (ONTOLOGY v3.15 §4.4): a document is a :Source, so the FTS leg reads
    # the Source label (`_searchText`) — there is no :Document index. The
    # caller-facing entity_type stays "document".
    # point→Point, event→Event, subject→Subject
    # NOTE: this leg keeps its own derivation rather than entity_label() —
    # migrating all three legs onto that mapping is #5407's scope.
    label = "Source" if entity_type == "document" else entity_type.capitalize()
    # #448: three-way id_field — source→url (canonical key, #149),
    # event→eventId, else→id. D10: a document Source resolves by url too.
    #
    # #3019 KNOWN RESIDUAL — NARROWED by #10121, and closed exactly this far.
    # `object` has the same NULL-key shape: a :Object is merged by its `name`,
    # and the live write path mints it id-less (`MERGE (o:Object {name:$name})`,
    # hosted_api), so the `else` below resolves `id` and every :Object row sorts
    # on a NULL identity there. #10121 APPLIED that coalesce KEY — #3019's own
    # named remedy, not the field rename it ruled out — because
    # `recency_tie_clause` emits `coalesce(<alias>.<id_field>, '') DESC` at
    # every site, so those rows no longer take the HEAD of the window from a
    # NULL-as-largest sort; they land at its TAIL (pinned by
    # `test_10121_recency_tie.py::test_an_id_less_row_does_not_lead_a_tie_group
    # _without_timestamps`). What REMAINS residual is the order INSIDE that
    # population: `coalesce(id, '')` is a constant for all-id-less rows, so
    # their relative order is still engine row order. Evidence on #3019.
    if entity_type in ("source", "document"):
        id_field = "id" if physical_sources else "url"
    elif entity_type == "event":
        id_field = "eventId"
    else:
        id_field = "id"
    # R2 (#1541) D1: OR-union tolerance for the text path — all labels
    # share the tokenizer (single-token/degenerate inputs pass the raw
    # string through backslash-escaped). A1/A4 (#2070): ``keep_numeric``
    # (the ask-lane numeric-token policy) and ``expansion_terms`` (additive
    # pseudo-relevance-feedback aliases) thread into ``build_or_query`` —
    # both default off, so neither of THEM moves a query's bytes.
    #
    # #8933: that is no longer a claim about the WHOLE call. The identifier
    # mechanism is a separate, ON-by-default input to ``build_or_query`` that
    # takes no argument here, so an identifier-SHAPED query does change bytes
    # (``ERR-4032`` -> ``err|err4032|"err 4032"``). That is the owner's ruling
    # on #8933, which reopened the #2070 byte-identity control for exactly that
    # shape; the bisect switch is ``TORTOISE_IDENTIFIER_TOKENS`` (``.env.example``),
    # pinned by ``tests/test_identifier_tokens_8933.py``.
    #
    # #12360: and there is a SECOND no-argument, ON-by-default input, so the
    # surviving byte-identity claim is narrower than "every other query": a
    # query carrying NO ``_`` AT ALL is byte-identical. A query WITH a `_` run
    # MAY gain that run's composite — ``web_search`` ->
    # ``search|web|web_search``, recall@3 0.7133 -> 0.9633 measured on both
    # product doors — and where it fires it is ADDITIVE only (nothing that
    # matched before stops matching). ⛔ Not "any `_` query changes": where the
    # composite IS the literal (``a_b``, ``x__y``, ``a_``) the bytes are
    # unchanged, and an alnum-free (``___``) or over-bound run gains nothing
    # (both declared lossy in ``sparse.underscore_run_terms``). An edge run does
    # fire (``'foo_ bar'`` -> ``'foo|bar|foo_'``). Its switch is
    # ``TORTOISE_UNDERSCORE_TERMS``, pinned by
    # ``tests/test_12360_underscore_or_terms.py`` and evidenced in
    # ``docs/research/2026-11-13-12360-underscore-or-terms/``.
    # (#10203 review round 11: this comment said "the search lane's query
    # bytes are unchanged" directly above the call the change moved — the two
    # more stale claims of that family, left in prose by the round-10 F3 fix.
    # #12360's review round 1: the same block then said "every other query stays
    # byte-identical", false for the `_` shape the moment that shape moved — an
    # enumeration that stops at the mechanism it was written for is how this
    # paragraph goes stale a third time.)
    from .sparse import build_or_query
    fts_query = build_or_query(
        query, keep_numeric=keep_numeric,
        expansion_terms=expansion_terms)
    # #689/#1391: terminal-status Points must not leak into FTS results
    # (skipped when the caller opts in via include_terminal — audit/history).
    # D10 (#5026): the :Source label holds BOTH the document node
    # (documentKind non-NULL) and the corpus/provenance Source (documentKind
    # NULL), and the fulltext index is on Source._searchText for EVERY Source.
    # Without a discriminator, entity_type="document" retrieves non-document
    # Sources (and entity_type="source" retrieves documents) and they occupy
    # pool slots before LIMIT. The predicate lands in the post-YIELD WHERE —
    # i.e. at the retrieval layer, ahead of ORDER BY/LIMIT — on the SAME axis
    # as quota.py's `documents` meter (documentKind IS NOT NULL) and
    # sdk.list_sources() (now the private `_list_sources`, retired into
    # `list_knowledge(kind='source')`) (documentKind IS NULL). All three legs mean one
    # thing: document ⟺ documentKind non-NULL, source ⟺ documentKind NULL.
    where_clauses: list[str] = []
    if label in _STATUS_FILTERED_LABELS:
        # #3301: the OBJECT family shares this leg's exclusion — before it,
        # a retracted/superseded/deprecated/archived Object was SEARCH-VISIBLE
        # while recall_state hid it. #1423 adds the SUBJECT family (same
        # doctrine: a superseded team/role/person is a dead entity, so it is
        # not current state). The family rule (vocabulary + whether the
        # Point ``outdated`` flag applies) lives in ``_status_vocab_for``.
        _vocab, _flag = _status_vocab_for(label)
        if excluded_statuses != ():
            _status_clause = _exclude_status_clause(
                "node", excluded_statuses or _vocab, include_outdated_flag=_flag,
            )
            if _status_clause:
                where_clauses.append(f"({_status_clause})")
    elif entity_type == "document":
        where_clauses.append("node.documentKind IS NOT NULL")
    elif entity_type == "source":
        where_clauses.append("node.documentKind IS NULL")

    _publishable_labels: list[str] | None = None
    if entity_type == "point":
        from .projection.entities import PUBLISHABLE_PAYLOAD_LABELS
        _publishable_labels = sorted(PUBLISHABLE_PAYLOAD_LABELS)
        where_clauses.append(
            "ALL(lbl IN labels(node) WHERE lbl IN $publishable_labels)")

    params: dict[str, Any] = {"query": fts_query, "limit": limit}
    if _publishable_labels is not None:
        params["publishable_labels"] = _publishable_labels
    kind_field = _FTS_KIND_FIELDS.get(entity_type)
    kcid_field = "genreConceptId" if entity_type == "document" else "kindConceptId"
    kind_list = [k for k in (kinds or ()) if k]
    concept_list = [c for c in (kind_concept_ids or ()) if c]
    kind_clauses: list[str] = []
    if kind_field and kind_list:
        kind_clauses.append(f"node.{kind_field} IN $kinds")
        params["kinds"] = kind_list
    if concept_list:
        kind_clauses.append(f"node.{kcid_field} IN $kind_concept_ids")
        params["kind_concept_ids"] = concept_list
    if kind_clauses:
        where_clauses.append(f"({' OR '.join(kind_clauses)})")
    status_filter = f"WHERE {' AND '.join(where_clauses)} " if where_clauses else ""
    try:
        start = time.monotonic()
        cypher = (
            f"CALL db.idx.fulltext.queryNodes('{label}', $query) "
            "YIELD node, score "
            + status_filter +
            f"RETURN {_id_expr('node', entity_type, id_field)}, score "
            # #3019: rank alone does not order a tie, and RRF is rank-based — see
            # the operator path above. #10121: shared recency tie (the newest
            # match keeps its slot instead of being truncated oldest-last).
            f"ORDER BY score DESC, {recency_tie_clause('node', id_field, entity_type=entity_type)} "
            "LIMIT $limit"
        )
        rows = graph.query(
            cypher, params=params, timeout=timeout_ms
        ).result_set
        # Post-hoc timeout check (see docstring for rationale) — #561: log
        # latency, return the results (the driver-level timeout is the real
        # hang-killer; results received = normal completion for the breaker).
        # #15905: the message names the cap and the narrowing action.
        elapsed = (time.monotonic() - start) * 1000
        if elapsed > timeout_ms:
            logger.warning("%s", format_cap_error(
                "timeout_ms", timeout_ms, observed=f"{elapsed:.0f}ms",
                hint="narrow the query/kind/scope or raise timeout_ms"))
        _breaker_record("fts", True)
        # R3 (#1542) D4: a clean zero-hit run is ``empty_results`` (the leg
        # RAN and found nothing) — distinct from ``index_missing`` below.
        _record(ran=True, degraded=False,
                reason=("ok" if rows else "empty_results"), count=len(rows))
        return [(row[0], float(row[1])) for row in rows]
    except Exception as e:
        msg = str(e).lower()
        if "index" in msg or "not found" in msg or "does not exist" in msg:
            # Benign — expected in embedded FalkorDBLite (no FTS index) and for
            # labels without an index. Degrades quietly; does NOT count toward
            # tripping the breaker (a healthy deployment with one index-less
            # label must not disable FTS for all labels). (#249 review P1-1)
            logger.info("FTS index not available — skipping FTS strategy")
            _breaker_record("fts", True)
            # R3 (#1542) D4: the promoted index-missing trace (surface 11's
            # owned negative — "fts skipped (no index)" is recorded, never
            # silently conflated with "fts ran, no results").
            _record(ran=True, degraded=True, reason="index_missing", count=0)
        else:
            logger.warning("FTS query failed: %s",
                           scrub_error_for_log(e, query))
            _breaker_record("fts", False)
            _record(ran=True, degraded=True, reason="query_failed", count=0)
        return []


#: #8488 — how many nodes the in-process BM25 leg will read to build its
#: corpus. BM25 is a CORPUS statistic (idf needs document frequency, ``b``
#: needs the average document length), so unlike the other legs it cannot be
#: answered by an indexed top-k: it has to see the candidate population.
#:
#: The cap is a memory/latency bound, not a ranking parameter, and it is
#: LOUD **and DECLINED**: the leg asks for one row more than the cap, so it can
#: tell "exactly cap" (a complete ranking) from "more than cap" (a window) —
#: and on a WINDOW it returns NO rows at all, recording ``declined=True``
#: (NOT ``degraded`` — see below). The
#: shipped graph-side leg answers over the whole label (it is index-backed), so
#: replacing its rows with a ranking over only ``cap`` of the label's rows
#: would make the read a WINDOW masquerading as a complete ranking — silently,
#: on a store the operator never measured. Declining keeps the shipped rows
#: (the same fail-safe the empty arm gets) and leaves the signal in the trace.
#: Raise the cap before enabling the arm on a store that large.
#:
#: #10121 fixed the half that made this decline look like a ranking verdict:
#: the window used to be the first ``cap`` ids in id order — OLDEST-first on
#: this tree's ULID ids, blind to the newest documents, which are the likeliest
#: lexical answer. It is now the shared recency order
#: (:func:`recency_tie_clause`), so the rows that survive the cap are the
#: NEWEST ones. The decline itself stands, and for a narrower reason than
#: before: a window is still not the whole-label answer the shipped leg gave,
#: so the arm still declines rather than silently answering over a subset. The
#: cap's remaining job is purely a memory/latency bound.
#:
#: ⛔ What the decline must NOT cost the read (#8488 follow-up). The decline
#: used to record ``degraded=True`` so that a measurement could not read a
#: truncated corpus as a clean BM25 result. That carrier was wrong, because
#: ``degraded`` is NOT a leg-local flag: ``read_status.classify_leg_trace``
#: reports the whole READ as ``degraded`` when any entry carries it, and
#: ``ask_lane`` sets ``retrieval_degraded`` the same way. So on a store at the
#: cap, enabling the arm relabelled EVERY successful read "the memory layer is
#: IMPAIRED" — the recorded term for a store that could not be reached or a
#: retrieval leg that did not run, NOT a leg-local "this scorer returned
#: nothing" — while nothing here was impaired: the shipped lexical leg had in
#: fact answered over the WHOLE label and every row was returned. The
#: arm is an alternative SCORER for a SAME leg slot, not a leg, so its
#: declining cannot mean "a retrieval leg did not run". (The decline's own entry
#: adds no impairment; it says nothing about the OTHER legs, which report
#: themselves — a vector leg that failed is degraded on its own entry.)
#:
#: The measurement's need — "a truncated corpus must not read as a clean BM25
#: measurement" — is what :data:`LEXICAL_DECLINED_KEY` makes ANSWERABLE, and
#: it is not yet answered by any consumer in this tree: the entry records
#: ``ran=True, declined=True, degraded=False, count=0`` with NO ``mechanism``
#: key (BM25 produced no rows, so it may not claim to have), so a baseline can
#: count declines exactly instead of inferring them from a blanket
#: degradation — but no in-tree fold counts it yet, and the TWO folds that
#: read the old carrier now record a declining arm as a RUN, not an impairment,
#: deliberately:
#:
#: * ``retrieval_preflight.merge_leg_trace`` — the shared interpreter both
#:   ``arms/a4_tortoise`` and ``parity/mabench_tortoise`` record through — folds
#:   only ``degraded``, so the run record's (and the parity cell's)
#:   ``retrieval_degraded`` no longer fires on a decline, and a decline is
#:   therefore NOT distinguishable there from the arm being OFF.
#: * ``retrieval_metering`` tallies the decline as a leg run, not a degraded one.
#:
#: That is the correct polarity for both (neither claims an impairment, which is
#: what this whole note is about), but it does mean the decline's measurement
#: signal is carried ONLY by the trace entry: a measurement that wants it must
#: read :data:`LEXICAL_DECLINED_KEY` off the trace — which is exactly what
#: #8486's baseline has to do, and why the key exists. Whoever wires it must not
#: route it back through ``degraded``; the parity lane already persists the raw
#: entries (``capability_gate.leg_trace``), so the signal survives in that
#: artifact even while the boolean does not carry it.
#:
#: ⛔ Cost, stated and NOT measured. Unlike ``run_vector_query``'s embedded
#: brute force — which scores inside the engine and returns ``limit`` rows —
#: this leg pulls up to ``cap`` rows *including* ``content`` and
#: ``search_keys`` into Python and tokenises all of them on the caller's
#: thread, OUTSIDE ``degradation_chain``'s ``as_completed`` deadline (only the
#: driver-side query timeout bounds it). That is why the arm is gated off, is
#: embedded-lane-only, and why its latency must be measured (#8486) before it
#: is enabled anywhere.
DEFAULT_BM25_CORPUS_CAP = 20000

#: #8488 — trace-entry key marking a lexical ARM that stood down. THREE shapes
#: share it (#15546 review), and ``reason`` is what separates them:
#:
#: * the in-process BM25 arm that RAN and declined to rank (``ran=True``): the
#:   corpus it could read was a window (:data:`DEFAULT_BM25_CORPUS_CAP`), so it
#:   returned nothing and left the shipped leg's whole-label rows in place;
#: * the record READ that RAN and was refused or failed
#:   (``ran=True, reason="record_text_declined"``);
#: * the record leg a COMPLETE residency declaration STOOD DOWN before it ran
#:   (``ran=False, reason="residency-serve"``, #15546) — the entry exists so an
#:   armed-and-declined-away leg is not indistinguishable from a never-armed one.
#:
#: PER-LEG: written only on an ``fts`` entry; no other leg passes it.
#:
#: Why it exists instead of ``degraded``: ``degraded`` is aggregated into the
#: READ's recorded status (``read_status.classify_leg_trace``) and into
#: ``ask_lane``'s ``retrieval_degraded``, so carrying a leg-local decline there
#: reported a complete read as an impaired one. ``mechanism`` cannot carry it
#: either — that key answers "which path produced these rows", and here there
#: are no rows, which is why a declined entry writes no ``mechanism`` at all.
LEXICAL_DECLINED_KEY = "declined"

#: #8488 — the value of the leg trace's ``mechanism`` key when the lexical leg
#: was scored IN-PROCESS by Okapi BM25 (``run_bm25_query``) rather than by the
#: graph's fulltext engine (``run_fts_query``). Written under the ``fts`` leg
#: name — the trace vocabulary has three leg slots and the lexical one is that
#: name; ``mechanism`` is the additive key #4999 introduced for exactly this
#: question (which path produced these rows).
LEXICAL_MECHANISM_BM25 = "bm25"


def clamp_lexical_fusion_weight(weights: dict[str, float] | None) -> dict[str, float]:
    """Apply the #8488 lexical bound to a resolved fusion-weight map.

    It IS a no-op for the recorded production default: with
    ``{"vector": 10.0}`` (``#4210``) and the fts leg taking
    ``rrf_fusion``'s implicit 1.0, the lexical weight is already at the bound
    and the map comes back with the same numbers.

    It is NOT a no-op for an operator who has explicitly tuned the lexical leg
    ABOVE that bound — ``TORTOISE_FUSION_WEIGHTS='{"fts": 2.0}'`` becomes 1.0.
    That is deliberate, and it is the one behaviour this clamp changes: an
    unbounded lexical weight lets the lexical leg decide a fused order by
    itself, which is the #7704 defect class, and the reason #1657 weighted the
    legs in the first place. The cap is therefore enforced on every source of
    the number — the env knob, a kwarg caller, a future default — rather than
    trusted per source. The bound and its justification live in
    ``tortoise/bm25.py`` (ONE home for the constant); this is only where the
    read path applies it.
    """
    from .bm25 import DEFAULT_LEXICAL_WEIGHT, resolve_lexical_weight

    out = dict(weights or {})
    out["fts"] = resolve_lexical_weight(
        out.get("fts", DEFAULT_LEXICAL_WEIGHT),
        out.get("vector", 1.0),
    )
    return out


#: Entity families this leg CAN serve (#8488) — and the ONLY ones it may
#: attempt. Its corpus text is ``point_index_text`` (the ``Point`` family) or
#: ``index_text(coalesce(content, _searchText), search_keys)``, i.e. fields
#: that actually exist on the label:
#:
#: * ``point``    → ``content`` ∪ ``search_keys`` ∪ ``quote`` — the ``Point``
#:   fulltext index's declared fields, byte-for-byte (one declaration:
#:   ``sparse.POINT_INDEX_TEXT_FIELDS``, #11682);
#: * ``document`` / ``source`` → ``_searchText`` (a ``:Source`` stores no raw
#:   bytes, D10 — the text lives on ``_searchText``, the field its own FTS
#:   index is declared on).
#:
#: The three refused families are refused for the SAME reason — the leg could
#: not score them, so attempting them would be a full-label scan that returns
#: nothing while the trace claimed it "ran and found nothing":
#:
#: * ``object``  — merged by ``name`` and minted id-less (the #3019 note
#:   above), so an id-keyed corpus read returns nothing;
#: * ``operator`` — carries no ``content``; its own FTS leg matches on
#:   ``label CONTAINS``, a different axis entirely;
#: * ``event`` / ``subject`` — their declared FTS fields are ``subject``/
#:   ``name`` and ``name`` respectively, and NEITHER ``content`` nor
#:   ``_searchText`` is written on those labels by the canonical writers
#:   (``_EVENT_HANDLED`` / ``_SUBJECT_HANDLED`` in ``projection/entities.py``),
#:   so every row would tokenise to ``[]``. Serving them would mean a
#:   per-family text projection, which breaks this leg's parity claim ("the
#:   SAME index text the FTS index builds") and has no measured demand — the
#:   reopen, if one is ever needed, should add that projection WITH its
#:   parity test rather than resurrect this arm.
#:
#: Refused rather than silently scanned for nothing: the refusal is the early
#: return in :func:`run_bm25_query`, so this tuple is the ONE place that
#: decides which families the leg serves.
BM25_ENTITY_TYPES = ("point", "document", "source")


def _source_url_window(ranked, urls, limit):
    """Return all physical votes for the first distinct URLs and the set of those URLs."""
    selected = set()
    kept = []
    for row in ranked:
        url = urls[row[0]]
        if url in selected or limit is None or len(selected) < limit:
            selected.add(url)
            kept.append(row)
    return kept, selected


def run_bm25_query(
    graph, query: str, entity_type: str = "point", limit: int = 20,
    timeout_ms: int = 500, excluded_statuses: tuple | None = None,
    leg_trace: list[dict] | None = None, keep_numeric: bool = False,
    corpus_cap: int = DEFAULT_BM25_CORPUS_CAP, meter: bool = True,
    physical_sources: bool = False,
    *,
    source_window_out: set[str] | None = None,
    source_kinds: Sequence[str] | None = None,
    source_kind_concept_ids: Sequence[str] | None = None,
) -> list[tuple[str, float]]:
    """The in-process Okapi BM25 lexical leg (#8488).

    The sibling of :func:`run_fts_query`, scored by
    :func:`tortoise.bm25.bm25_rank` instead of the server's fulltext scorer. It
    exists because the graph-side scorer prices neither rarity nor length (see
    ``tortoise/bm25.py``'s module docstring for the measurements): a document
    holding the RARE term of a query earns exactly what each document holding
    only a ubiquitous one earns, and a 30x repetition scores the same as a
    single occurrence.

    For physical Source and Document hits, ``limit`` counts URLs. The
    optional ``source_window_out`` captures the URLs selected at ranking
    time so a later graph change cannot erase evidence of saturation.

    The indexed text is the SAME fields each served label's own FTS index is
    declared on (``tortoise.sparse``; see ``BM25_ENTITY_TYPES`` for the
    per-family mapping), so the lexical stacks cannot disagree about what a
    document says: for a Point that is ``sparse.POINT_INDEX_TEXT_FIELDS``
    (``content`` ∪ ``search_keys`` ∪ the verbatim ``quote``, #11682), read
    through ``point_index_text`` so the field list has one home. That claim is
    only true because the CORPUS is tokenised with
    the WRITE side of the #8933 identifier asymmetry (``bm25_scores`` /
    ``bm25_tokens(..., space_separated_identifiers=False)``): the write path
    stores ``err4032`` for ``ERR-4032`` and NOTHING for the prose "sprint
    2024", so a read-side corpus would put a token in this leg's bag that the
    graph lane's index does not hold. A family outside ``BM25_ENTITY_TYPES`` is
    REFUSED at entry rather than scanned for nothing — see that constant.

    Returns ``[(id, score)]`` ranked descending, ties broken by id (#3019: RRF
    is rank-based, so an unstable tie would make the fused order a function of
    dict order). Empty list on every failure — the leg DEGRADES, never fails a
    read (the ``run_*_query`` contract).

    R3 (#1542) D4: ``leg_trace`` — an entry is appended at EVERY exit branch.
    R3's reason vocabulary only uses terms the read path already declares
    (``ok`` / ``empty_results`` / ``query_failed`` / ``breaker_open``); a query
    whose tokens all get dropped by the caller's numeric policy is
    ``empty_results`` (the leg ran, nothing matched), never a new term the
    declaration layer does not know.

    WHO RAN, and what the ``mechanism`` key therefore means. Three exit
    branches return ``[]`` and they do NOT claim the same thing:

    * REFUSED family (``BM25_ENTITY_TYPES``) — ``ran=False``, so NO
      ``mechanism`` key is written: nothing was read, and the leg cannot
      search that family at all. A consumer counting ``mechanism == "bm25"``
      must not count it (that is ``_record``'s own contract).
    * corpus WIDER than ``corpus_cap`` — ``ran=True``, ``declined=True``,
      ``degraded=False``, ``count=0``: the leg DID read, and it declined to
      return a windowed ranking (see ``DEFAULT_BM25_CORPUS_CAP``), so the
      shipped whole-label rows survive. It writes NO ``mechanism`` key for the
      same reason the refusal does not: BM25 produced no rows for this read,
      so a baseline counting ``mechanism == "bm25"`` must not count it — it
      counts :data:`LEXICAL_DECLINED_KEY` instead. It is NOT ``degraded``:
      that flag is aggregated into the READ's recorded status, and this decline
      impairs nothing (the shipped lexical leg answered over the whole label).
      Marking it degraded relabelled healthy reads as impaired memory.
    * a query that matched nothing — ``ran=True``, ``degraded=False``,
      ``empty_results``, ``count=0``.

    ``degraded`` is recorded only where the leg's OWN result is incomplete
    AND the read is impaired by it (a failed read, an open breaker), never on
    a clean empty result and never on a decline.

    ``keep_numeric`` is threaded, never decided: it governs BARE NUMERIC tokens
    (with the default, a bare ``4032`` contributes nothing) and this leg does
    not decide it. The #8933 identifier control is a SEPARATE, LANDED decision
    — the owner reopened the byte-identity control for identifier-shaped input,
    so under the shipped defaults ``ERR-4032`` contributes ``err`` AND the
    composite ``err4032``, on the identifier switch in ``tortoise/sparse.py``
    rather than on this flag. A caller may still ask for the numeric half;
    nothing here changes either default.

    ``meter=False`` suppresses the retrieval-tally note while keeping the trace
    entry. The read path uses it when it runs this leg ALONGSIDE the shipped
    lexical leg (which has already counted the lexical slot once): one slot,
    one tally, two distinguishable trace entries.
    """
    # #5404: same entry guard as the other legs — entity_type is interpolated
    # into a Cypher LABEL below, which is query STRUCTURE.
    validate_entity_type(entity_type)

    def _record(*, ran: bool, degraded: bool, reason: str | None,
                count: int, declined: bool = False) -> None:
        # The leg NAME stays "fts": the leg trace's vocabulary has three slots
        # and the lexical one is that name (``read_status``, the metering fold
        # and the eval lane all key on it). WHICH scorer produced the rows is
        # carried by the trace's already-declared ``mechanism`` key — the same
        # additive seam #4999 introduced for index-vs-scan, so a measurement
        # can tell a BM25-scored lexical leg from a server-scored one without
        # a fourth leg name anywhere in the tree. The key is written ONLY when
        # the leg ran AND did not decline (a declined arm produced no rows, so it
        # may not claim the path that produced them): ``_trace_entry``'s contract
        # leaves it absent on a ``breaker_open`` skip, on the refusal branch, and
        # on the corpus-cap decline, and a consumer counting ``mechanism ==
        # "bm25"`` must count neither a skip nor a decline as a BM25-scored read.
        if meter:
            _retrieval_metering.note_leg("fts", ran=ran, degraded=degraded)
        if leg_trace is not None:
            leg_trace.append(_trace_entry(
                "fts", ran=ran, degraded=degraded, reason=reason, count=count,
                mechanism=(LEXICAL_MECHANISM_BM25
                           if (ran and not declined) else None),
                declined=declined))

    if not _breaker_allow("bm25"):
        logger.warning("BM25 circuit breaker OPEN — skipping BM25 strategy")
        _record(ran=False, degraded=True, reason="breaker_open", count=0)
        return []
    if not query or not query.strip():
        _record(ran=True, degraded=False, reason="empty_results", count=0)
        return []
    if entity_type not in BM25_ENTITY_TYPES:
        # See BM25_ENTITY_TYPES: an id-less :Object, a content-less :Operator
        # and the two families whose text lives on fields this leg does not
        # read (:Event/:Subject) would each scan the whole label and score
        # nothing — refused here rather than reported as a clean "ran, found
        # nothing" (there is no second, per-family implementation of "how
        # operators/events are served"; this early return IS the refusal).
        #
        # ``ran=False``: nothing was read, so NO ``mechanism`` key may be
        # written. #8486's baseline counts ``mechanism == "bm25"``, and a
        # refusal tallied as a run would inflate it with reads that never
        # happened (the shape ``_record`` itself calls out).
        _record(ran=False, degraded=False, reason="empty_results", count=0)
        return []

    from .bm25 import bm25_rank
    from .sparse import index_text, point_index_text

    # Label via the ONE declaration (#4997) rather than a per-leg derivation
    # (#5407 has not migrated run_fts_query off its own); a document IS a
    # :Source (D10, ONTOLOGY v3.15 §4.4).
    label = entity_label(entity_type)

    # #11682: the corpus join is PER FAMILY. ``quote`` is a POINT field — the
    # Point FTS index declares it, no other label's does — so a
    # ``:Source``/``:Document`` row must not contribute one to the BM25 text
    # (#11706 review P2-5): that would index text no lexical surface on that
    # label can see, i.e. the exact index/mirror asymmetry this declaration
    # exists to kill, one field over. The row SHAPE stays one shape (the column
    # is selected for every family and is NULL where the label has none); only
    # the JOIN reads ``row[3]`` for Points.
    if label == "Point":
        def _corpus_text(row) -> str:
            return point_index_text({
                "content": row[1], "search_keys": row[2], "quote": row[3],
                # #15708: the FORCED-MERGE alias mirror — the fourth field of
                # `sparse.POINT_INDEX_TEXT_FIELDS`, so this leg scores exactly
                # the text the label's own FTS index declares and the wording a
                # user merged away stays retrievable on every lexical stack.
                "_aliasText": row[5],
            })
    else:
        def _corpus_text(row) -> str:
            # The family's PRE-#11682 text, unchanged by #11682: the
            # coalesced content/_searchText arm ∪ ``search_keys``.
            # ⚠️ That is WIDER than the `:Source` label's declared FTS set
            # (``("Source", ["_searchText"])``) and the extra fields are NOT
            # inert, so this is a named pre-existing residual rather than
            # parity claimed by omission (#11706 review):
            #   * ``search_keys`` is caller-reachable on a ``:Source``: a
            #     document IS a :Source (D10) and ``_upsert_document`` passes NO
            #     ``allow_keys`` on purpose (``test_create_document_persists_
            #     arbitrary_props``, #228), so ``create_document(...,
            #     search_keys="…")`` persists it and THIS arm would score text
            #     the label's own FTS index cannot see. (``_upsert_source``'s
            #     closed ``_SOURCE_EXTRA_PROPS`` does exclude it — that door
            #     only.)
            #   * ``content`` is retired on the document route
            #     (``_DOC_RETIRED_KEYS``), so it is the ``_searchText`` slot in
            #     practice rather than a second extra field.
            # Narrowing either one is a behaviour change (a recall loss for such
            # documents), which is why #11682 did not: it adds ``quote`` for
            # Points and leaves this arm byte-identical.
            return index_text(row[1], row[2])

    physical_sources = physical_sources and entity_type in ("source", "document")
    id_field = "url" if not physical_sources and entity_type in ("source", "document") else "id"
    key_expr = _id_expr("n", entity_type, id_field) if physical_sources else f"n.{id_field}"
    where = [f"{key_expr} IS NOT NULL"]
    if physical_sources:
        where.append("n.url IS NOT NULL AND n.url <> ''")
    if label in _STATUS_FILTERED_LABELS:
        _vocab, _flag = _status_vocab_for(label)
        if excluded_statuses != ():
            where.append(_exclude_status_clause(
                "n", excluded_statuses or _vocab,
                include_outdated_flag=_flag))
    elif entity_type == "document":
        where.append("n.documentKind IS NOT NULL")
    elif entity_type == "source":
        where.append("n.documentKind IS NULL")
    params: dict[str, Any] = {"cap": int(corpus_cap) + 1}
    if entity_type in ("source", "document") and (source_kinds or source_kind_concept_ids):
        # A rejected sibling must affect neither BM25 statistics nor the URL window.
        kind_field = _FTS_KIND_FIELDS[entity_type]
        kcid_field = "genreConceptId" if entity_type == "document" else "kindConceptId"
        where.append(f"(n.{kind_field} IN $kinds OR n.{kcid_field} IN $kind_concept_ids)")
        params["kinds"] = list(source_kinds or ())
        params["kind_concept_ids"] = list(source_kind_concept_ids or ())
    if label == "Point":
        # #16965 / #3998: only the Point family is graded — a hybrid
        # (:Point:Source / :Point:CustomPrivate) must not match or occupy a
        # BM25 corpus/cap slot. Source/document stay untouched.
        from .projection.entities import PUBLISHABLE_PAYLOAD_LABELS
        where.append("ALL(lbl IN labels(n) WHERE lbl IN $publishable_labels)")
        params["publishable_labels"] = sorted(PUBLISHABLE_PAYLOAD_LABELS)

    try:
        start = time.monotonic()
        # #10121: the ORDER BY is the SHARED recency tie — newest first, id last
        # as the determinism key. This read used to be `n.<id> ASC`, which is
        # OLDEST-first on ULID ids, so the `cap` window dropped the NEWEST
        # documents first (the #10121 defect at its cap variant). What the cap
        # contract in DEFAULT_BM25_CORPUS_CAP requires is DETERMINISM, not that
        # direction; ``coalesce`` lets a node family whose text lives on
        # ``_searchText`` (the multi-field FTS index's field) be scored rather
        # than skipped. One row over the cap is requested on purpose — see
        # ``truncated`` below.
        # #11682: ``quote`` rides the corpus read on the Point family — the
        # field the verbatim source text lives in. It is selected for EVERY
        # entity type the leg serves (one Cypher, one row shape): on the
        # document/source family the column is NULL, which is not an error —
        # and ``_corpus_text`` above joins it for the Point family ONLY. The
        # other families keep their pre-#11682 text; that residual is named on
        # the branch itself (see the ⚠️ beside ``index_text(row[1], row[2])``).
        url_column = ", n.url" if physical_sources else ""
        cypher = (
            f"MATCH (n:{label}) WHERE {' AND '.join(where)} "
            f"RETURN {key_expr}, coalesce(n.content, n._searchText, ''), "
            "n.search_keys, coalesce(n.quote, ''), "
            f"{recency_key_expr('n')}, "
            # #15708: appended after recency so that column stays at a
            # fixed index for every family the leg serves, and only the Point
            # family's `_corpus_text` reads this one (NULL elsewhere, which
            # `index_text` skips).
            f"coalesce(n._aliasText, ''){url_column} "
            f"ORDER BY {recency_tie_clause('n', id_field)} LIMIT $cap"
        )
        rows = graph.query(
            cypher, params=params, timeout=timeout_ms
        ).result_set
        elapsed = (time.monotonic() - start) * 1000
        if elapsed > timeout_ms:
            logger.warning("%s", format_cap_error(
                "timeout_ms", timeout_ms, observed=f"{elapsed:.0f}ms",
                hint="narrow the kind/query scope or raise timeout_ms"))
        # ONE row past the cap, so the leg can tell "exactly cap" (the whole
        # corpus fits — a complete ranking) from "more than cap" (a window).
        # Without the extra row the two are indistinguishable and a store whose
        # size happens to equal the cap loses its lexical leg for no reason.
        truncated = len(rows) > int(corpus_cap)
        if truncated:
            # DECLINE, do not return a window. The shipped graph-side leg
            # answered over the whole label; a ranking over only ``cap`` of its
            # rows is not the same answer and is
            # often a weaker one — so the caller keeps the shipped rows, the
            # same fail-safe an empty arm gets. ``declined`` records WHY the
            # slot was left alone; ``count=0`` because nothing was returned.
            #
            # NOT ``degraded``: that flag propagates to the READ's recorded
            # status (``read_status.classify_leg_trace``) and to
            # ``ask_lane``'s ``retrieval_degraded``, and this decline impairs
            # nothing — the shipped lexical leg answered over the whole label and
            # the rows are returned. The decline is a property of THIS ARM, not
            # an impairment of the memory layer (see ``DEFAULT_BM25_CORPUS_CAP``).
            logger.warning(
                "%s", format_cap_error(
                    "corpus_cap", corpus_cap,
                    hint="declined (a window is not the whole-label ranking); "
                         "narrow the kind/query scope or raise "
                         "DEFAULT_BM25_CORPUS_CAP"))
            _breaker_record("bm25", True)
            _record(ran=True, degraded=False, reason="empty_results",
                    count=0, declined=True)
            return []
        docs = [(row[0], _corpus_text(row)) for row in rows if row[0]]
        # #10121: the arm's own tie must follow the SAME recency-then-id rule as
        # every other leg. It sorts its whole corpus itself, so fixing only the
        # corpus-read ORDER BY would leave the newest match truncated at this
        # sort (measured before this fix: the just-created point absent from
        # ``run_bm25_query(limit=5)`` on a 21-row tie, rank 20 of 21).
        recency = {
            row[0]: ("" if len(row) <= 4 or row[4] is None else str(row[4]))
            for row in rows if row[0]
        }
        # The bounded corpus can contain multiple owners of one URL. Rank
        # all of them before spending the caller's URL budget.
        ranked = bm25_rank(
            query, docs, limit=None if physical_sources else limit,
            keep_numeric=keep_numeric, recency=recency)
        if physical_sources:
            ranked, window = _source_url_window(ranked, {row[0]: row[6] for row in rows}, limit)
            if source_window_out is not None:
                source_window_out.update(window)
        _breaker_record("bm25", True)
        _record(ran=True, degraded=False,
                reason=("ok" if ranked else "empty_results"),
                count=len(ranked))
        return ranked
    except Exception as e:
        logger.warning("BM25 query failed: %s", e)
        _breaker_record("bm25", False)
        _record(ran=True, degraded=True, reason="query_failed", count=0)
        return []


class _NeverRaised(Exception):
    """A never-matching `except` target for import-failure resilience (#13610)."""


def _record_answer_marker() -> type:
    """`record_vector.RecordAnswer`, resolved LAZILY (#13610).

    The class that says *the record's dense answer is the WHOLE answer, empty
    included*. Lazy for the same reason as :func:`_record_without_fallback` —
    `record_vector` imports THIS module — and `_NeverRaised` is a safe stand-in:
    nothing can be an instance of it, so an unimportable `record_vector` reads as
    "no contracted answer was handed to me", which is the pre-contract behaviour
    (an empty leg falls through to the graph) and cannot be reached here anyway,
    because no searcher could have been built without that import.
    """
    try:
        from .record_vector import RecordAnswer

        return RecordAnswer
    except Exception:  # noqa: BLE001, RUF100 — see the docstring
        return _NeverRaised


def _record_without_fallback() -> type[BaseException]:
    """`record_vector.RecordVectorWithoutFallback`, resolved LAZILY (#13610).

    ⛔ LAZY, and the failure is SWALLOWED, because `record_vector` imports THIS
    module (the status vocabulary, the budget arithmetic) and a module-scope import
    the other way would close the cycle. The swallow cannot hide a real state:
    nothing can raise this class unless `record_vector` imported successfully in
    the caller that BUILT the searcher, so an unimportable `record_vector` means
    `pg_vector` was never supplied and this `except` clause is never reached.
    """
    try:
        from .record_vector import RecordVectorWithoutFallback

        return RecordVectorWithoutFallback
    except Exception:  # noqa: BLE001, RUF100 — see the docstring
        return _NeverRaised


def run_vector_query(
    graph, query_vec: list[float], limit: int = 20,
    timeout_ms: int = VECTOR_LEG_BUDGET_MS,
    is_embedded: bool = True, entity_type: str = "point",
    vector_index_api: str | None = None, excluded_statuses: tuple | None = None,
    leg_trace: list[dict] | None = None,
    min_similarity: float | None = None,
    scope_kinds: tuple[str, ...] | None = None,
    meter: bool = True,
    provenance: str | None = None,
    pg_vector: Callable[[str, Sequence[float], int, tuple | None],
                        list[tuple[str, float, Any]] | None] | None = None,
    vector_indexed_labels: frozenset[str] | set[str] | None = None,
    physical_sources: bool = False,
) -> list[tuple[str, float]]:
    """Run vector similarity search via FalkorDB vector index.

    ``query_vec``'s required width is the STORE's, never a literal. The index
    path needs a vector matching the width the index was created with — the
    one ``FalkorProjection.required_embedding_dim`` declares (#4280) — while
    the brute-force branch below (the embedded lane, an old FalkorDB, or any
    lane whose index query fails) is DIMENSION-AGNOSTIC: it is
    ``vec.euclideanDistance`` over ``vecf32``-wrapped values with no width
    literal anywhere. An index-less store therefore reads back whatever width
    its own encoder produced, and that is DELIBERATE — pinning the
    brute-force lane to 384 re-introduces the #4280 regression (an
    index-less store silently loses usable vectors) rather than fixing
    anything. ``required_embedding_dim`` is the ONE home of the width rule;
    do not mint a second one here.

    R3 (#1542) D4: ``leg_trace`` — when provided, appends a per-leg entry
    at every exit branch. The empty-embedding case is an EXPLICIT zero-row
    guard on the success path (an all-no-embedding graph returns [] WITHOUT
    raising — the exception-only catch never fires for the real empty case):
    {0-row result set with zero embedded points → ``no_embeddings``},
    {0-row result set with embedded points present → ``empty_results``},
    {the caller supplied NO query vector → ``no_query_vector``, with
    ``ran=False``/``degraded=False`` — the leg was never asked (#5412)},
    {an embedding the distance expression cannot read — a non-numeric ``List``,
    or a ``List`` whose width the query vector cannot pair with — is NOT a
    failure: ``vector_write.stored_embedding_vector_expr`` drops that ROW and the
    leg answers from the others (#8316 normalised the shape, #8430 closes the
    unreadable-value half). A DRIVER exception still → ``query_failed``}.
    Default None = no trace.
    ⚠️ #8430's DECLARED RESIDUAL: a wrong-width ``Vectorf32`` row still aborts
    the ``MATCH`` (→ ``query_failed``, ``[]``): ``size()`` raises on a
    ``Vectorf32`` on both engines, so it cannot be width-checked in place — see
    the seam. No writer here lands a width other than the store's.

    In Docker/server mode (is_embedded=False), uses the HNSW vector index
    via CALL db.idx.vector.queryNodes — with both known argument orders
    (#1359): signature A (label, attr, vec, k) for the RediSearch-style
    repo-pinned docker image, signature B (label, attr, k, vecf32(vec))
    for Cypher-native engines (falkordblite 0.10.0's bundled module).
    Falls back to brute-force vec.euclideanDistance if the index is
    unavailable (embedded mode, old FalkorDB, or index creation failed).

    #4999: because both paths return rows, the leg-trace entry carries a
    ``mechanism`` key naming the path taken — ``"index"`` | ``"scan"`` |
    ``"scan_fallback"`` (:data:`MECHANISM_INDEX` / :data:`MECHANISM_SCAN` /
    :data:`MECHANISM_SCAN_FALLBACK`, key :data:`VECTOR_MECHANISM_KEY`). A
    caller can therefore tell an index-accelerated query from a full table
    scan without reading this source, and can alert on ``scan_fallback``
    (an index was expected and was not used). ``degraded`` is intentionally
    left untouched: a scan still returns SEMANTIC rows, and #2952 defines
    ``degraded`` as "contributed no semantic results".

    vector_index_api: 'procedure' | 'cypher' | None — the API that
    succeeded at index-creation time, recorded on the projection as
    FalkorProjection._vector_index_api (#1359). When 'cypher', the
    signature-B form is attempted FIRST (an engine that created the index
    via `CREATE VECTOR INDEX` rejects signature A — skipping it saves a
    failed round trip per query). 'procedure' or None keeps the historical
    behavior: signature A first, retry B on signature failure. Brute-force
    remains the fallback in all cases.

    entity_type: 'point' (default), 'event', 'subject', 'document', 'object',
    'source', or 'operator'. The vector index is queried against the label
    matching the entity_type (Event/Subject/Document/Object/...), and results
    return the entity's id field: url for source and document (the :Source
    canonical key, #448), eventId for event, id for all other entity types.
    Operators are Points with is_operator=true — they query the Point label.
    (#172)

    scope_kinds (#4199): the KIND values the READ's own post-retrieval kind
    filter selects (``sdk.recall_state``'s ``expanded_kinds``). When given
    and a ``leg_trace`` is being recorded, the leg's material is judged
    against THAT scope rather than the whole label: a scope that HAS nodes
    but NONE of them embedded means this read's dense leg can contribute
    nothing: the record is degraded, with whatever reason the read's own path
    assigns it (the #2952 vocabulary — no term is minted). The zero-row
    guard's count is likewise taken over the scope, so
    a corpus whose only embeddings are out of scope no longer reports
    ``empty_results`` ("there are embeddings, just no near neighbour").
    Retrieval itself is UNCHANGED: the rows the unscoped query returns are
    still returned (the read's kind filter owns dropping them), and a scope
    with no embedded nodes is still searched. Default None = pre-#4199
    behavior, byte-identical. A scope that selects NO nodes is recorded
    NEUTRAL on the trace entry (:data:`VECTOR_SCOPE_KEY` →
    :data:`VECTOR_SCOPE_EMPTY`): its ``ok``/degraded record stands, but
    :func:`declared_degraded_read` skips it so it can neither prove the read
    hybrid nor declare it degraded (the empty-scope rule). ONE EXCEPTION:
    a FAILURE (:func:`_record` called with ``failure=True`` -
    ``index_missing``, a raised ``no_embeddings``, ``query_failed``) is
    never tagged neutral and keeps its own reason, because an empty scope
    must not launder a failed leg into "no declaration at all" (#4199
    review P2).

    ``meter=False`` suppresses the retrieval-tally note while keeping the leg
    trace, for a caller that runs this leg a SECOND time in the same dense slot
    (C2's ``#2518`` indicator-2 expansion pass uses it). The read then reports
    one vector leg — the same composition ``run_bm25_query``'s ``meter`` exists
    for (``#8488``).

    vector_indexed_labels (#13108) — the labels the STORE has already been
    MEASURED to carry a VECTOR index for
    (``FalkorProjection._vector_indexed_labels_for_reads``, filled by
    ``_record_vector_index_inventory``: the declared served set intersected with
    the engine's own catalogue). When this is supplied and the read's label is
    NOT in it, the two ``queryNodes`` attempts below are skipped and the read
    goes straight to the brute-force scan.

    ⛔ **SUPPLY THE BEHAVIOURAL HALF, NOT THE REPORTED PAIR.** The supplier must
    hand over ``_vector_indexed_labels_for_reads``, never
    ``_vector_indexed_labels``. The reporting half deliberately collapses "the
    catalogue was returned but nothing in it parsed" into an EMPTY set (#11087's
    pinned semantic, and the right one for a message); acting on that same value
    would read an engine catalogue reshape as "this store indexes nothing" and
    demote every dense read — ``:Point`` included, the label the product ships
    indexed — to a full scan, with only an INFO pair as the signal. The
    behavioural half is ``None`` in that lane, so the read attempts as before.
    The two sets are equal in every other lane.

    ⛔ WHY. On an unindexed label both attempts can only be REFUSED, and this
    engine does not even say so distinctly — ``Invalid arguments for
    procedure 'db.idx.vector.queryNodes'`` is what it answers for a missing index
    AND for a wrong argument order (measured on
    ``falkordb/falkordb-server:v4.20.6`` — the pin ``tools/test_lane.py`` launches
    — with ``tools/dense_leg_probe_13108.py``). Paying them costs real time on
    every such read: measured **34.78 ms p50 for an ``:Object`` dense read, of
    which 20.17 ms is the two refused round trips** — 58.0 % of the leg spent
    producing a known error (``fix-1000-paired-at-rest.json``: the 20.17 is
    ``index_attempt[0].elapsed_ms`` measured AROUND the pair — its attempts sum to 20.15, so quote 20.17 and never 10.18 + 9.97 — against that same artifact's
    ``arms["object[nohint]@c1"].latency_ms.p50``). The scan that follows is
    UNCHANGED, and
    the read is still recorded :data:`MECHANISM_SCAN_FALLBACK` — `#4999`'s "an
    index was expected and was not used" — so the alert surface and the
    `#4997` unindexed-label notice keep their meaning. This is NOT the index
    decision (``STORAGE-ARCHITECTURE.md`` §14.3 V3): it creates no index and
    does not make a scan cheaper, it stops paying twice for the same absence.

    Default ``None`` = attempt as before, so every existing caller is
    byte-identical and a store that could not measure its catalogue (the
    inventory's ``None`` lane) keeps the historic behaviour rather than a guess.

    pg_vector (#11642 / #4051 V1) is the ANN leg from the POSTGRES RECORD:
    a callable
    ``(entity_type, query_vec, limit, excluded_statuses) -> rows | None``,
    normally :func:`tortoise.record_vector.searcher`'s product — the SAME
    four-slot contract recorded there, and the arity this function's own
    annotation and call site use. It is tried FIRST and records
    :data:`MECHANISM_PGVECTOR` when it answers. ``None`` from the
    callable means this label has **no record table serving it at all**, so the
    call falls through to the graph branches below, which is that label's real
    path and always was. ⛔ Since `#13422` that is NOT `object`/`subject`: both are
    in ``record_vector.LABEL_SERVED`` and answer from the record when the leg is
    armed, with `#689`'s terminal cage applied from the record's own fold. A label
    that IS served but DECLINEs this particular read (the folded arm's bind bound
    or its row/event prefetch budget) raises
    ``record_vector.RecordVectorDeclined`` instead, deliberately — so the
    fallback is NAMED (`#4999`) and the graph branch is handed only the REMAINDER
    of the read rather than the whole budget again (`#11691`). Any EXCEPTION takes
    the same graph fallback and is recorded as ``scan_fallback``, because the
    payload is still IN the graph — the move took the INDEX, not the property.
    Default ``None`` = the graph branches
    only, byte-identical to the pre-#11642 behaviour, so a box with no record
    armed is unchanged and every existing caller is unchanged.

    ⛔ THE RECORD LEG'S DEADLINE IS BOUND WHEN IT IS CONSTRUCTED, NOT HERE
    (#11691) — ``searcher(..., timeout_ms=…)`` captures ``timeout_ms`` at
    construction and the returned callable stays FOUR-argument, deliberately:
    one shape for both legs is what makes the single ordering pass
    ranking-identical between them. So the budget reaches the record's
    ``statement_timeout`` as ``min(RECORD_STATEMENT_TIMEOUT_MS, quotient)``, where
    the quotient is ``record_vector.record_statement_ms`` — the read divided by
    the ARM's per-round statement count plus one (two statements for a
    column-filtered label, four per round for a folded one, so a third or a
    fifth of the read per statement) — and this collector takes
    only futures that are already done when its deadline expires. That leaves the
    graph branch a reserve to answer from after a cancellation, so a record query
    slower than the read is cancelled INSIDE the read, the graph answers, and the
    trace records the NAMED fallback rather than ``reason="timeout"`` with the
    rows discarded. Callers that construct the searcher must therefore pass the
    SAME budget they pass here (``sdk._record_vector_searcher`` does).

    ⛔ AND THE RESERVE IS HANDED OVER, NOT MERELY LEFT ON THE CLOCK (#11691
    review P2). When this call falls through to the graph branches because the
    record leg raised, answered with fewer rows than the filter selects, or
    returned nothing, those branches are queried with
    :func:`remaining_read_ms` — what is left of ``timeout_ms`` measured from THIS
    leg's start — instead of the whole budget. Giving them the whole budget is
    how a leg cancelled at 166 ms of a 500 ms read could then spend another
    500 ms and end at ~666 ms, past the collector's deadline: the rows are
    discarded and the trace records ``reason="timeout"``, which is the outcome
    the division exists to prevent. With the remainder handed over, the fallback
    is bounded by the read rather than by itself. A caller that supplies NO
    ``pg_vector`` (no record armed) is untouched — it gets ``timeout_ms`` whole,
    exactly as before.

    Note: the connection-level `timeout` is passed straight to the FalkorDB
    driver (Graph.query(timeout=...)) so a slow query is killed server-side.
    The post-hoc check remains as a safety net for drivers that ignore the
    timeout, and the per-strategy circuit breaker short-circuits after
    consecutive slow/failed queries. (#249)
    """
    # #5404: entity_type is caller-controlled, and this leg interpolates its
    # capitalized form into a Cypher LABEL — the label is query STRUCTURE.
    # Guard at the ENTRY: the empty-query_vec return and the breaker
    # short-circuit below both precede the label derivation, so a guard placed
    # at the label would be skipped by either.
    validate_entity_type(entity_type)

    #: #4199 — the read's OWN scope carries no dense material. Resolved once
    #: below (before the query) and applied to every HEALTHY outcome record.
    _scope_hollow = False
    #: #4199 — the scope probe selected NO nodes. Such an entry is NEUTRAL in
    #: the declaration (neither healthy nor degraded): an arm measuring a
    #: different, empty scope must not launder another arm's degradation.
    _scope_empty = False
    _scope_embedded: int | None = None

    def _record(*, ran: bool, degraded: bool, reason: str | None,
                count: int, mechanism: str | None = None,
                failure: bool = False,
                shortfall: dict | None = None) -> None:
        # #4489: noted with the RAW ran/degraded the leg reports, BEFORE the
        # opt-in trace's ``_scope_hollow`` re-labelling below — the ledger is a
        # fact about the leg execution, not a derived declaration.
        #
        # ``meter=False`` suppresses the tally while keeping the trace entry:
        # the read path uses it when it runs this leg a SECOND time in the same
        # dense slot (C2's #2518 indicator-2 expansion pass). One slot, one
        # tally — the same composition ``run_bm25_query``'s ``meter`` exists for
        # (#8488). Without it a read would report two vector legs for one dense
        # slot, and any measurement folding ``legs["vector"]`` per read would
        # double overnight. The two entries are only DISTINGUISHABLE because the
        # caller labels the second one with ``provenance=`` (see
        # :data:`LEG_PROVENANCE_KEY`): ``meter`` alone suppresses the tally, it
        # says nothing about which pass an entry came from.
        if meter:
            _retrieval_metering.note_leg("vector", ran=ran, degraded=degraded)
        if leg_trace is None:
            return
        if _scope_hollow and ran and not degraded:
            # #4199: the leg ran, but the READ's scope holds no dense
            # material — this record must not present the read as hybrid.
            # ⛔ AND A SHORTFALL CANNOT SURVIVE THAT VERDICT (`#13911`): the
            # entry below reports `no_embeddings`/count 0, so a payload
            # claiming "8 of 10 returned" would contradict the row it rides on.
            # The scope is the defect here, not the window.
            shortfall = None
            if reason == BELOW_RELEVANCE_FLOOR:
                # #4028 keeps its own reason: the search surface reads it to
                # distinguish "no relevant neighbour" from a leg FAILURE and
                # must not answer from the TF-IDF fallback. Flip only the
                # verdict — the read is still declared degraded.
                degraded = True
            else:
                degraded, reason, count = True, "no_embeddings", 0
        entry = _trace_entry("vector", ran=ran, degraded=degraded,
                             reason=reason, count=count,
                             mechanism=mechanism, provenance=provenance,
                             shortfall=shortfall)
        if _scope_empty and not failure:
            # #4199: mark the entry NEUTRAL — the empty-scope rule keeps its
            # ``ok``/degraded record, but the declaration skips it (see
            # :func:`declared_degraded_read`).
            # #4199 review P2: a FAILURE is never neutral. An empty scope
            # cannot launder ``query_failed`` / ``index_missing`` into "no
            # scope, nothing to say" — that is the same laundering the
            # empty-scope rule exists to stop, keyed on scope instead of arm.
            entry[VECTOR_SCOPE_KEY] = VECTOR_SCOPE_EMPTY
        leg_trace.append(entry)

    if not query_vec:
        # #5412: this is an EXIT BRANCH, so it records one. Nothing ran and
        # nothing failed — the caller asked the dense leg nothing — and the
        # entry says exactly that (``ran=False``/``degraded=False``) instead of
        # leaving a gap the declaration had to read as ``leg_absent``.
        _record(ran=False, degraded=False, reason=NO_QUERY_VECTOR, count=0)
        return []
    # #4028 — the retrieval relevance floor. Expressed in COSINE terms
    # (embeddings.VECTOR_RELEVANCE_FLOOR); each return branch below converts
    # it into that branch's own score unit. A nearest neighbour below the
    # floor is not evidence of relevance (short generic strings sit near the
    # embedding centroid and score ~0.5 against anything), so it is dropped
    # rather than fused at rank-1 weight. Default None = no floor, i.e.
    # byte-identical to pre-#4028 for every caller that does not pass one.
    _floor_distance: float | None = None
    if min_similarity is not None:
        # L2-normalized embeddings: cos = 1 - d^2/2  =>  d = sqrt(2(1-cos)).
        _floor_distance = (2.0 * (1.0 - min_similarity)) ** 0.5
    if not _breaker_allow("vector"):
        logger.warning("Vector circuit breaker OPEN — skipping vector strategy")
        _record(ran=False, degraded=True, reason="breaker_open", count=0)
        return []

    # Operators are Points with is_operator=true — match the Point label
    # (consistent with run_fts_query / run_structural_query). (#172)
    # D10 (ONTOLOGY v3.15 §4.4): a document is a :Source — the vector leg
    # reads the Source label, never a Document label. The caller-facing
    # entity_type stays "document".
    # #4997: the entity_type -> label mapping is ONE declaration
    # (tortoise/security.py::ENTITY_TYPE_LABELS, read via entity_label)
    # rather than a derivation repeated per query leg. Behaviour is
    # unchanged: entity_label reproduces the expression it replaces for
    # every valid entity_type, for an unknown str ("<Capitalized>") and for
    # a non-str (AttributeError), so this is a provenance change, not a
    # semantic one. #5407 migrates the FTS/structural legs onto it.
    label = entity_label(entity_type)
    # #448: three-way id_field — source→url (canonical key, #149),
    # event→eventId, else→id. D10: a document Source resolves by url too.
    if entity_type in ("source", "document"):
        id_field = "id" if physical_sources else "url"
    elif entity_type == "event":
        id_field = "eventId"
    else:
        id_field = "id"

    # ── #4199: measure the READ's own dense scope ────────────────────────
    # One count over the kind predicate the read's kind filter applies, run
    # ONLY when a trace is being recorded (a default caller sees no extra
    # query and byte-identical behavior). ``total`` and ``embedded`` are read
    # together so a scope with NO nodes is not mistaken for an un-embedded
    # one. The probe applies the SAME kind + per-label status predicate the
    # retrieval legs apply (``_status_vocab_for``), so the material it counts
    # is exactly the material the leg may return — #5287: without the status
    # half, a terminal-but-embedded in-scope Object was counted by the probe
    # and then excluded by the leg. An UNMEASURABLE scope fails CLOSED: a read
    # path that cannot prove its dense material must not report itself healthy
    # (retrieval is unaffected either way — this only decides the declaration).
    if leg_trace is not None and scope_kinds:
        try:
            _scope_field = _KIND_FIELD_BY_ENTITY.get(entity_type, "pointKind")
            _scope_where = [f"n.{_scope_field} IN $scope_kinds"]
            # #5287: use the SAME per-label status predicate the retrieval
            # legs use (:1213 index, :1375 scan) — a terminal Object is
            # excluded by them, so the probe must exclude it too or an
            # in-scope-but-terminal embedding is counted as material the leg
            # then refuses to return (``hybrid`` declared over a keyword-only
            # read — the #4199 class via the status axis). ``_status_vocab_for``
            # is the ONE family→vocabulary dispatcher; calling it here (never
            # re-stating the mapping) is what keeps probe and leg from drifting.
            if label in _STATUS_FILTERED_LABELS and excluded_statuses != ():
                _vocab, _flag = _status_vocab_for(label)
                _scope_where.append(_exclude_status_clause(
                    "n", excluded_statuses or _vocab,
                    include_outdated_flag=_flag))
            if entity_type == "operator":
                _scope_where.append("n.is_operator = true")
            _scope_params: dict[str, Any] = {"scope_kinds": list(scope_kinds)}
            if entity_type == "point":
                from .projection.entities import PUBLISHABLE_PAYLOAD_LABELS
                _scope_where.append(
                    "ALL(lbl IN labels(n) WHERE lbl IN $publishable_labels)")
                _scope_params["publishable_labels"] = sorted(
                    PUBLISHABLE_PAYLOAD_LABELS)
            _scope_rows = graph.query(
                f"MATCH (n:{label}) WHERE {' AND '.join(_scope_where)} "
                "RETURN count(*), count(n.embedding)",
                params=_scope_params,
                timeout=timeout_ms,
            ).result_set
            if _scope_rows:
                _scope_total = int(_scope_rows[0][0] or 0)
                _scope_embedded = int(_scope_rows[0][1] or 0)
                _scope_hollow = _scope_total > 0 and _scope_embedded == 0
                _scope_empty = _scope_total == 0
            else:
                # #5287: an aggregate ``RETURN count(*), count(...)`` always
                # yields one row, so an EMPTY result set is a probe that
                # answered nothing — not a measured scope. Treat it exactly
                # like the raised-probe path below: UNMEASURABLE, fail CLOSED.
                # Pre-fix it fell through to the unscoped whole-label count
                # (line ~1427) and could record ``empty_results``/healthy,
                # contradicting the comment above.
                _scope_hollow = True
        except Exception as e:  # noqa: BLE001, RUF100 — fail CLOSED
            logger.debug("dense scope probe failed (%s) — declaring the "
                         "scope un-embedded", e)
            _scope_hollow = True

    # #4999: did THIS call EXPECT an index it could not use? TWO lanes set it —
    # the attempt below, and #13108's measured-absent skip — so docker mode does
    # NOT always attempt one, it always EXPECTS one. Embedded mode never does
    # either (the scan is the design, not a fallback). That distinction is what
    # makes ``scan`` and ``scan_fallback`` tellable apart, and ``scan_fallback``
    # is the right answer for a skip: the index was expected and was not used.
    index_attempted = False

    # #11691 review P2: the GRAPH branches below are handed what is LEFT of the
    # read, not the whole budget, once a record leg has spent part of it. It
    # starts at `timeout_ms` (no record leg has run yet), so the graph-only
    # caller keeps `timeout_ms` byte-identically — the pre-#11642 behaviour every
    # existing caller (and every test that pins the timeout it was given) relies
    # on — and is narrowed ONLY on a record fall-through.
    _graph_timeout_ms: int = timeout_ms
    _leg_started_at = time.monotonic()

    # ── #11642 / #4051 V1: the ANN leg, from the POSTGRES RECORD ──────────
    # This is what the two `CALL db.idx.vector.queryNodes` sites below became.
    # It runs FIRST and only when a searcher was supplied — i.e. when a record
    # DSN resolves AND a record tenant is installed on this request
    # (`record_vector.searcher`), because the record's RLS policies read the
    # tenant GUC and an unscoped read is ZERO ROWS rather than an error. When
    # no searcher is supplied the two graph branches below run byte-identically
    # to what shipped before this change — they are the documented fallback, and
    # they are CORRECT rather than degraded, because the payload is still in the
    # graph (writes stay there; the INDEX is what moved).
    #
    # Three outcomes from the searcher, and each takes a different branch:
    #   * None  -> NO record table serves this label, so the graph is its real
    #             path. Fall THROUGH, silently. ⛔ Since `#13422` that is no
    #             longer `object`/`subject` — both are in
    #             `record_vector.LABEL_SERVED` and answer `pgvector` once the
    #             dense leg is armed, with `#689`'s terminal cage applied from the
    #             record's own fold. A label that IS served but declines THIS read
    #             (the folded arm's bind bound) takes the `raise` arm below
    #             instead, so the fallback is named. The graph answers while the
    #             label's coverage is unverified — which is the state of every
    #             deployment that has not backfilled, and is the DEFAULT state since
    #             `#13610` even though the arm itself now defaults ON — so the graph
    #             leg is what ships until `record_vector.coverage` proves the record.
    #   * rows  -> record `pgvector` and return through the SAME ordering pass
    #             the graph branches use, so the ranking cannot drift between
    #             the two by construction (`#6214`/`#10121`).
    #   * raise -> `scan_fallback` + the graph branches, exactly as a graph
    #             index failure does. `RecordVectorError` is the "record did not
    #             answer" case; `VectorShortfall` is the one where it DID answer
    #             with fewer rows than the filter selects, and reporting that as
    #             a healthy short list is the `#5090` Q2 defect — so it is
    #             recorded as a failure and the graph leg (which can see the
    #             whole label) is allowed to answer instead.
    if pg_vector is not None:
        # ⛔ THE POST-CONTRACT LEG STAMPS ITS ANSWER (#13610). A sealed answer —
        # `record_vector.RecordAnswer` — is the record's COMPLETE cohort for this
        # label, because its coverage has been verified: the mirror has stopped, so
        # the graph's population is frozen at the contract and is NOT a fallback.
        # Both cases exist side by side below: an UNSEALED empty list keeps the
        # pre-contract behaviour (ask the graph — the record is a fold with no
        # backfill), a SEALED one is returned, empty or not.
        _sealed = _record_answer_marker()
        try:
            pg_rows = pg_vector(entity_type, query_vec, limit,
                                excluded_statuses)
        except _record_without_fallback() as e:  # #13610: NO graph branch
            # ⛔ POST-CONTRACT, THE GRAPH IS NOT A FALLBACK (#13610). The record's
            # coverage has been VERIFIED for this label (it holds a vector for
            # every vector-bearing node the graph has), and the graph write has
            # stopped, so the graph's dense population has been FROZEN since the
            # contract while the record's has kept growing. Answering from it now
            # would return a SMALLER cohort and present it as the answer — the
            # `#5090` Q2 defect, on the branch that carries production traffic,
            # and with `mechanism=scan_fallback` as the only trace of it.
            #
            # So the leg reports that it could not look: `degraded=True` with the
            # documented `query_failed` reason, no rows. The read is then declared
            # degraded (`declared_degraded_read`) and the keyword/structural legs
            # still answer — which is the honest outcome and the one an operator
            # can alert on. `#4999` is satisfied the other way round: there is no
            # fallback to announce, and the trace says the leg failed.
            logger.info(
                "record dense leg for %s is the label's ONLY source and did not "
                "answer (%s) — reporting the failed leg rather than a smaller "
                "graph cohort", entity_type, scrub_error_for_log(e))
            # ⛔ `failure=True` AND the mechanism, for the same reason every other
            # failure record in this function carries them (`#13610` review F2).
            # The closure's empty-scope rule is `_scope_empty and not failure`:
            # without the flag, a SCOPED read whose scope probe measured nothing
            # stamps this entry NEUTRAL (`VECTOR_SCOPE_EMPTY`), `declared_degraded_read`
            # skips neutral entries, and the leg that could not look is laundered
            # into "no scope, nothing to say" — the exact laundering the rule's own
            # comment forbids. `mechanism` is what the sealed-empty arm beside it
            # passes: a post-contract failure reports the record leg, not nothing.
            _record(ran=True, degraded=True, reason="query_failed", count=0,
                    mechanism=MECHANISM_PGVECTOR, failure=True)
            return []
        except Exception as e:  # noqa: BLE001, RUF100 — every failure takes the fallback
            index_attempted = True
            # The record leg spent part of the read and did not answer: the
            # graph branch that answers in its place is bounded by the
            # REMAINDER, never by the whole budget again.
            _graph_timeout_ms = remaining_read_ms(_leg_started_at, timeout_ms)
            logger.info(
                "record dense leg did not answer (%s) — falling back to "
                "the graph", scrub_error_for_log(e))
        else:
            if isinstance(pg_rows, _sealed):
                # ⛔ AN EMPTY ANSWER FROM THE LABEL'S ONLY SOURCE IS THE ANSWER
                # (#13610, Indicator (2) of the issue). The contract retired the
                # graph WRITE, so the graph's dense cohort stopped growing at the
                # moment coverage verified — answering from it now would replace
                # the record's authoritative "nothing matches" with a SMALLER
                # cohort labelled `scan_fallback`. Recorded as the HEALTHY
                # `empty_results` it is (`degraded=False`), with `pgvector` as the
                # mechanism: no fallback ran.
                if not pg_rows:
                    _record(ran=True, degraded=False, reason="empty_results",
                            count=0, mechanism=MECHANISM_PGVECTOR)
                    return []
            elif pg_rows is not None and not pg_rows:
                # ⛔ AN EMPTY RECORD ANSWER IS NOT A COMPLETE ONE (#11642
                # review P1). The record is a journal FOLD with no backfill, so
                # a live tenant's record legitimately holds ZERO rows while the
                # graph holds the whole payload (measured and recorded:
                # `docs/00_index.md`'s #11469 row — *"the tenant's Postgres
                # record holds 0 rows, so the graph is the ONLY copy"*). Taking
                # `[]` as the answer would leave EVERY dense read for such a
                # tenant reporting "no results, healthy" while the payload sits
                # in the graph — and it would never reach the zero-row guard
                # below that distinguishes `no_embeddings` from `empty_results`.
                # So zero falls THROUGH to the graph, and the fallback is NAMED:
                # `index_attempted` makes the graph leg record `scan_fallback`,
                # which is exactly what happened — an ANN was asked and did not
                # answer (`#4999`: a fallback must report the fallback).
                index_attempted = True
                _graph_timeout_ms = remaining_read_ms(_leg_started_at, timeout_ms)
                logger.info(
                    "the record's dense leg returned no rows for %s in scope — "
                    "consulting the graph (the record is a fold without a "
                    "backfill, so an empty record is not an empty corpus)",
                    entity_type)
            if pg_rows:
                annotated_pg: list[tuple[float | None, tuple[str, str], object]] = []
                for row in pg_rows:
                    try:
                        distance = float(row[1])
                    except (IndexError, TypeError, ValueError):
                        distance = None
                    recency = row[2] if len(row) > 2 else None
                    annotated_pg.append(
                        (distance, recency_tie_key(recency, row[0]), row[0]))
                # The SAME two stable passes, in the SAME order, as the graph
                # index branch: (recency/id DESC) first, then (distance ASC).
                annotated_pg.sort(key=lambda item: item[1], reverse=True)
                annotated_pg.sort(key=lambda item: (
                    item[0] if item[0] is not None else float("inf")))
                out = [
                    (pid, 0.0 if dist is None else max(0.0, min(1.0, 1.0 - dist)))
                    for dist, _key, pid in annotated_pg
                ]
                _breaker_record("vector", True)
                if min_similarity is not None and out:
                    kept = [(pid, s) for pid, s in out if s >= min_similarity]
                    if not kept:
                        _record(ran=True, degraded=False,
                                reason=BELOW_RELEVANCE_FLOOR, count=0,
                                mechanism=MECHANISM_PGVECTOR)
                        return []
                    out = kept
                _record(ran=True, degraded=False, reason="ok", count=len(out),
                        mechanism=MECHANISM_PGVECTOR)
                return out

    # ── #13108: do not pay for an index the store has already measured absent ──
    # ⛔ The caller supplies `FalkorProjection._vector_indexed_labels_for_reads`
    # — the BEHAVIOURAL half, never the reported pair above it. The reported pair
    # collapses "the catalogue came back but nothing in it parsed" into an empty
    # set (#11087's pinned message semantic), so acting on that value would read
    # an engine catalogue reshape as "this store indexes nothing" and demote
    # every dense read to a scan. The behavioural half is None in exactly that
    # lane. Both are equal in every other lane.
    # ⚠️ RESIDUAL, disclosed rather than compared away (#13121 round 14): the
    # inventory is filled ONLY by `_record_vector_index_inventory`, reached from
    # `_ensure_vector_index_api` / `_create_vector_index_api` (projection/__init__.py:21668, :21724) that `_ensure_indexes` (`:20949`) drives on every projection construction; the only in-process re-measure is
    # the destructive `rebuild_from_record`. So a long-lived projection (an SDK
    # session, the MCP server) that outlives an OUT-OF-BAND
    # `CREATE VECTOR INDEX` — precisely the remedy the `#4997` notice
    # recommends — keeps scanning ``scan_fallback`` until its next setup, where
    # before #13108 the NEXT CALL picked the index up. Results stay correct and
    # the direction is fail-safe (a stale skip costs the scan that the refused
    # round trip preceded anyway), but a stale line here is a stale DECISION, not
    # merely the stale `#4997` MESSAGE an operator can read around.
    # None means NOT MEASURED (the inventory's fail-open lane): attempt as before
    # rather than assume absence, because a wrong skip would demote every read of
    # an indexed label to a scan.
    _vec_publishable_labels: list[str] | None = None
    _index_known_absent = (vector_indexed_labels is not None
                           and label not in vector_indexed_labels)
    if not is_embedded and _index_known_absent:
        # #4999: this is still scan_FALLBACK, not `scan` — an index was expected
        # for this label and was not used. Only the two doomed round trips go.
        index_attempted = True
        logger.debug(
            "#13108: %s carries no vector index on this store — skipping the "
            "queryNodes attempt and scanning (recorded scan_fallback)", label)

    # Docker/server mode → try index-accelerated vector search (#7777)
    if not is_embedded and not _index_known_absent:
        index_attempted = True
        # #689: retracted Points must not leak into vector results.
        # D10 (#5026): the Source label holds both the document node
        # (documentKind non-NULL) and the corpus/provenance Source
        # (documentKind NULL); the predicate lands post-YIELD, ahead of the
        # outer LIMIT, so a document query never fuses a non-document Source
        # (and vice versa). Same axis on all three legs.
        if label in _STATUS_FILTERED_LABELS:
            _vocab, _flag = _status_vocab_for(label)
            vec_status_filter = ("" if excluded_statuses == ()
                                 else f"WHERE {_exclude_status_clause('node', excluded_statuses or _vocab, include_outdated_flag=_flag)} ")
        elif entity_type == "document":
            vec_status_filter = "WHERE node.documentKind IS NOT NULL "
        elif entity_type == "source":
            vec_status_filter = "WHERE node.documentKind IS NULL "
        else:
            vec_status_filter = ""
        if entity_type == "point":
            from .projection.entities import PUBLISHABLE_PAYLOAD_LABELS
            _vec_publishable_labels = sorted(PUBLISHABLE_PAYLOAD_LABELS)
            _pt_where = (
                "ALL(lbl IN labels(node) WHERE lbl IN $publishable_labels)")
            if vec_status_filter:
                vec_status_filter += f"AND {_pt_where} "
            else:
                vec_status_filter = f"WHERE {_pt_where} "
        try:
            start = time.monotonic()

            def _sig_cypher(sig: str) -> str:
                # ⛔ `$limit` HERE IS THE WINDOW, NOT THE CALLER'S `k` (`#13911`).
                # The engine picks its candidate WINDOW from this bind, and the
                # read's own status / `documentKind` predicate lands AFTER that
                # choice (see `vec_status_filter` above) — so a window sized `k`
                # loses one answer for every excluded row inside it, and nothing
                # over-fetched or asserted the shortfall. Measured on a real
                # FalkorDB v4.20.6 (54-row index cohort, cosine HNSW, two terminal rows
                # near the query): `k=10` answered **8** rows and recorded
                # `mechanism=index, reason=ok`, while the brute-force scan for the
                # same query answered 10.
                #
                # ⛔ AND THE ROW COUNT ALONE CANNOT SAY WHY THE ANSWER IS SHORT —
                # "the predicate ate two" and "the cohort holds eight" are the
                # same number. So the window is measured IN THE SAME STATEMENT:
                # `collect`/`UNWIND` carries `size()` of what the engine yielded
                # BEFORE the predicate as `_window` on every survivor. A full
                # window (`_window == $limit`) proves there are rows behind it and
                # the leg re-queries WIDER; a short one IS the cohort, and the
                # short answer is then the true answer. One statement per window,
                # exact, and no separate probe.
                # (Measured on v4.20.6: `k=10` → a 10-row window with **8** survivors — the
                # pre-fix answer; `k=200` → a 54-row window, i.e. the whole cohort, with 52.)
                if sig == "B":
                    # Docs form: k first, vecf32-wrapped query — verified on
                    # falkordblite 0.10.0's bundled module ("Invalid arguments
                    # for procedure" on A, works on B).
                    head = (
                        f"CALL db.idx.vector.queryNodes('{label}', 'embedding', $limit, vecf32($query_vec)) "
                        "YIELD node, score "
                        "WITH node, score "
                        "WITH collect(node) AS _nodes, collect(score) AS _scores "
                        "WITH _nodes, _scores, size(_nodes) AS _window "
                        "UNWIND range(0, _window - 1) AS _i "
                        "WITH _nodes[_i] AS node, _scores[_i] AS score, _window "
                    )
                    tail = (
                        f"RETURN {_id_expr('node', entity_type, id_field)}, score, "
                        f"{recency_key_expr('node')} AS recency, _window "
                    )
                    return head + vec_status_filter + tail + "LIMIT $limit"
                # Signature A (RediSearch-style): repo-pinned docker image
                # falkordb/falkordb-server:v4.16.7.
                #
                # #6214: A yields NO score column, and the pre-#6214 code
                # substituted the row POSITION for one — so ANY re-sort was
                # unsafe for it (it would have reversed the ranking, not
                # merely made it deterministic). Obtain the distance from the
                # yielded node instead, so BOTH signatures hand the ONE
                # ordering pass below a comparable value: a cosine distance,
                # the same quantity signature B's engine score carries. If
                # the engine lacks vec.cosineDistance the query raises and the
                # outer handler degrades to the brute-force scan as before.
                head = (
                    f"CALL db.idx.vector.queryNodes('{label}', 'embedding', $query_vec, $limit) "
                    "YIELD node "
                    "WITH node "
                    "WITH collect(node) AS _nodes "
                    "WITH _nodes, size(_nodes) AS _window "
                    "UNWIND range(0, _window - 1) AS _i "
                    "WITH _nodes[_i] AS node, _window "
                )
                tail = (
                    f"RETURN {_id_expr('node', entity_type, id_field)}, "
                    "vec.cosineDistance(node.embedding, vecf32($query_vec)) AS score, "
                    f"{recency_key_expr('node')} AS recency, _window "
                )
                return head + vec_status_filter + tail + "LIMIT $limit"

            def _query_nodes(sig: str, fetch: int, *, timeout: int | None):
                _qp: dict[str, Any] = {"query_vec": query_vec, "limit": fetch}
                if _vec_publishable_labels is not None:
                    _qp["publishable_labels"] = _vec_publishable_labels
                return graph.query(
                    _sig_cypher(sig),
                    params=_qp,
                    timeout=timeout,
                ).result_set

            def _window_size(rows: list) -> int | None:
                """What the engine yielded BEFORE this read's predicate (`_window`).

                ⛔ ``None`` IS NOT ``0`` (#13911/#13610's rule): a store whose row
                shape carries no `_window` column — an older engine, a driver that
                pared the projection, a test double — cannot prove there is another
                row behind the window, and a read that widened on a guess would pay
                round trips it cannot justify. So an unreadable window answers
                None and the leg keeps the answer it has, which is exactly the
                pre-#13911 behaviour rather than a wrong one.
                """
                for row in rows:
                    try:
                        return int(row[3])
                    except (IndexError, TypeError, ValueError):
                        continue
                return None

            def _query_window(fetch: int, *, timeout: int | None):
                """One window, with the #1359 signature retry around it."""
                try:
                    return _query_nodes(preferred, fetch, timeout=timeout)
                except Exception as e:
                    if not _signature_failure(str(e).lower()):
                        raise  # non-signature failure → brute-force below
                    return _query_nodes(fallback, fetch, timeout=timeout)

            def _signature_failure(msg: str) -> bool:
                return (
                    "invalid arguments" in msg
                    or "not registered" in msg
                    or "type mismatch" in msg
                    or "unknown procedure" in msg
                )

            def _index_yields_any_node() -> bool:
                """Did the ENGINE yield anything, before this read's own predicate?

                Asked only on the zero-row path (one k=1 index query, no status /
                `documentKind` clause), because a zero-row POST-filter answer is
                indistinguishable from an empty cohort without it (#8429 review
                F2). Both signatures are tried in the caller's preferred order,
                for the same reason `_sig_cypher` has two: the engine that
                created the index accepts exactly one.

                UNMEASURABLE ANSWERS `False` — i.e. fall through to the scan. A
                redundant scan is the cheap failure; a node the index cannot hold
                staying silently unreachable is the expensive one, and this
                function exists because it stayed silent.
                """
                # #16965: the probe asks whether the index holds a node THIS
                # read could publish, so for :Point it carries the same label
                # grading as the leg — a cohort of withheld hybrids must not
                # read as `predicate_ate_all`/`ok`.
                _probe_filter = ""
                _probe_params: dict[str, Any] = {
                    "query_vec": query_vec, "limit": 1}
                if _vec_publishable_labels is not None:
                    _probe_filter = (
                        "WITH node WHERE ALL(lbl IN labels(node) "
                        "WHERE lbl IN $publishable_labels) ")
                    _probe_params["publishable_labels"] = _vec_publishable_labels
                probes = {
                    "A": (f"CALL db.idx.vector.queryNodes('{label}', "
                          "'embedding', $query_vec, $limit) YIELD node "
                          f"{_probe_filter}"
                          f"RETURN {_id_expr('node', entity_type, id_field)} LIMIT 1"),
                    "B": (f"CALL db.idx.vector.queryNodes('{label}', "
                          "'embedding', $limit, vecf32($query_vec)) YIELD node "
                          f"{_probe_filter}"
                          f"RETURN {_id_expr('node', entity_type, id_field)} LIMIT 1"),
                }
                # ⛔ BOUNDED BY WHAT IS LEFT OF THE READ (#11691 / round-2 review):
                # this probe runs AFTER the index attempt, so a full `timeout_ms`
                # here lets a zero-row answer spend the leg's whole budget and
                # then another one — and the collector discards rows past its
                # own deadline, so the recovery this path exists for is lost
                # exactly when the index is slow. Same idiom as the fall-through
                # scan below.
                for sig in (preferred, fallback):
                    try:
                        return bool(graph.query(
                            probes[sig],
                            params=_probe_params,
                            timeout=remaining_read_ms(_leg_started_at,
                                                      timeout_ms),
                        ).result_set)
                    except Exception:  # noqa: BLE001, RUF100 — wrong signature, or no index
                        continue
                return False

            # #1359: `queryNodes` argument order varies by engine version.
            # The projection records which API succeeded at index-creation
            # time (FalkorProjection._vector_index_api, threaded in by the
            # caller): 'cypher' engines go straight to signature B, skipping
            # the guaranteed-failing sig-A attempt (one failed round trip
            # saved per query); 'procedure' engines and unrecorded (None)
            # keep sig A first. A signature failure on the preferred form
            # retries the other; anything else falls through to brute-force.
            preferred = "B" if vector_index_api == "cypher" else "A"
            fallback = "A" if preferred == "B" else "B"
            rows = _query_window(limit, timeout=_graph_timeout_ms)
            # ⛔ WIDEN ONLY WHEN THE ENGINE PROVES THERE IS MORE BEHIND THE
            # WINDOW (`_window == fetch`), never on a guess (`#13911`).
            # `queryNodes` selects its window rows BEFORE the read's own status /
            # `documentKind` predicate lands, so every excluded row INSIDE the
            # window shrinks the post-filter answer below `k` — measured on
            # FalkorDB v4.20.6: `k=10` over a 54-row index cohort with two terminal rows
            # near the query answered **8**, recorded `mechanism=index, reason=ok`,
            # while the brute-force scan for the SAME query answered 10 (it filters
            # ahead of its own LIMIT). Two rows a caller asked for, gone, reported
            # as healthy — the `#5090` Q2 class, on the leg the vector move keeps
            # as its fallback.
            #
            # `_window < fetch` means the engine could not fill the window: that
            # short answer IS the cohort (every live neighbour, already), so the
            # loop stops and the caller's short list is the true one. Widening
            # repeats the SAME statement with a larger `$limit`, so each wider
            # window's survivors include the narrower one's — monotone, and it
            # terminates at the cohort in at most `log2(cohort / limit)` steps.
            # Total cost is geometric in the window and is paid only on a label
            # this predicate actually filters — `vec_status_filter` empty ⇒ ONE
            # window, no widening, the same rows the pre-#13911 statement returned
            # (its text has grown the `_window` columns; its CHOICE has not).
            # ⛔ `rows` IS PART OF THE CONDITION because the ZERO-row filtered
            # answer is `#8429` review F2's recorded verdict (populated cohort,
            # predicate excluded it → `ok`/0, NO scan); this change does not reopen
            # it, and `_index_yields_any_node` below still owns that decision.
            # ⛔ Each widened attempt is handed what is LEFT of the read, never a
            # fresh budget — the same `#11691`/`#13290` rule the fall-through scan
            # below obeys, or a widening loop could outlive the read whose rows the
            # collector then discards as `timeout`.
            _shortfall_cause: str | None = None
            _shortfall_window: int | None = None
            if vec_status_filter:
                _fetch = limit
                while rows and len(rows) < limit:
                    _window = _window_size(rows)
                    if _window is None or _window < _fetch:
                        # ⛔ NO SHORTFALL IS DECLARED HERE (`#13911` M1 §4).
                        # `_window < _fetch` means the engine could not fill the
                        # window, so these survivors ARE the whole live cohort and
                        # the short list is the TRUE answer — declaring it would
                        # send an operator to fix a filter that is not eating
                        # anything. `_window is None` proves LESS still (an
                        # unreadable projection is not `0`, the rule
                        # `_window_size` obeys): the leg keeps its answer and
                        # claims nothing.
                        break
                    _widen_from = _fetch
                    _fetch *= 2
                    try:
                        wider = _query_window(
                            _fetch, timeout=remaining_read_ms(_leg_started_at,
                                                              timeout_ms))
                    except Exception as e:  # noqa: BLE001, RUF100
                        # ⛔ A WIDENED ATTEMPT THAT FAILS MUST NOT DESTROY THE
                        # ANSWER ALREADY IN HAND (review round 1, blocking).
                        # `remaining_read_ms` floors at 1 ms, so an attempt
                        # issued near the deadline WILL raise — and unguarded
                        # that exception unwound into the branch's own
                        # `except Exception`, discarding a window the engine
                        # had already proved (`_window == _fetch`, survivors
                        # in hand) and falling through to a FULL LABEL SCAN
                        # that was never in the pre-#13911 plan for this
                        # read. Widening is an IMPROVEMENT on a short
                        # answer; failing to improve it leaves the answer, so
                        # the leg keeps the window it has and records the
                        # shortfall it actually measured (the same
                        # `mechanism=index, reason=ok, count<k` the caller got
                        # before this change, now only when the budget ran
                        # out rather than on every filtered label).
                        logger.debug(
                            "vector index widening to %d failed (%s) — keeping "
                            "the %d rows already proved", _fetch, e, len(rows))
                        _shortfall_cause, _shortfall_window = "widen_failed", _widen_from
                        break
                    # ⛔ AND AN EMPTY WIDER ANSWER IS THE SAME CASE AS A RAISING
                    # ONE (verification round 3): the only difference between
                    # the attempts is the `$limit` bind, and survivors are
                    # monotone in the window — a wider window CANNOT answer
                    # fewer rows than a narrower one, so an empty one is an
                    # engine anomaly, never evidence that the proved 8 are
                    # wrong. Unguarded, `rows = []` handed the read to the
                    # zero-row path and returned NOTHING where the window in
                    # hand held answers (measured: 8 in hand → 0 returned, 4
                    # calls including the label scan).
                    if not wider:
                        logger.debug(
                            "vector index widening to %d answered NOTHING while "
                            "the %d-row window held rows — keeping that window",
                            _fetch, len(rows))
                        _shortfall_cause, _shortfall_window = "widen_empty", _widen_from
                        break
                    rows = wider
            elapsed = (time.monotonic() - start) * 1000
            if elapsed > timeout_ms:
                # #561: latency warning only — keep the rows. #15905: name the
                # cap and the narrowing action.
                logger.warning("%s", format_cap_error(
                    "timeout_ms", timeout_ms, observed=f"{elapsed:.0f}ms",
                    hint="narrow the query/kind/scope or raise timeout_ms"))
            _breaker_record("vector", True)
            # ⏔ #8429 — A ZERO-ROW INDEX ANSWER IS NOT A VERDICT ABOUT THE LABEL.
            # The HNSW index holds ``Vectorf32`` values ONLY, so a node whose
            # embedding is stored VERBATIM as a plain ``List`` (PR #3018's
            # recorded decision) is not in the index COHORT at all: it is
            # silently absent from ``queryNodes``, and an index branch that
            # returned ``[]`` used to record ``ok`` with count 0 and exit —
            # indistinguishable from "no near neighbour". Measured (#8429): a
            # store whose indexed neighbour set is emptied by such a node
            # returns 0 rows, so the node is unreachable by the dense leg for
            # as long as the index exists.
            # Zero rows therefore FALLS THROUGH to the brute-force scan below,
            # which reads BOTH shapes through the shared seam — the same verdict
            # #11642 already applies to an empty RECORD answer ("a fold with no
            # backfill is not an empty corpus"). ``index_attempted`` is already
            # True, so the scan records ``scan_fallback``: an index was expected
            # and did not answer.
            # ⚠️ DECLARED RESIDUAL: this recovers the cohort only when the index
            # returns NOTHING. A store whose index DOES return rows still hides a
            # verbatim node that would have out-ranked a member of the returned
            # window, and no sort here can recover what ``queryNodes`` never
            # yielded. Closing that half is #8429's option (b) — widen the index
            # cohort at the WRITE boundary — which reverses PR #3018 and
            # belongs to the #5046/#5048 reopen, never a quiet re-route. Pinned
            # by ``tests/test_verbatim_index_cohort_8429.py``.
            #
            # ⛔ AN EMPTY *POST-FILTER* ROW SET IS NOT AN EMPTY COHORT (review F2).
            # The status/`documentKind` predicate rides INSIDE the index query
            # (`_sig_cypher` puts it between `YIELD` and `RETURN`, so `LIMIT`
            # counts POST-filter rows and the exclusion is server-side on purpose).
            # A populated, working index whose `$limit` rows are ALL excluded
            # therefore also returns zero rows — and falling through on that would
            # (a) report `scan_fallback` ("the index did not answer") for an index
            # that DID answer, to the `#4999`/`#4997` surfaces that read it, and
            # (b) pay a FULL LABEL SCAN on every such read — the exact cost
            # `#13108` removed, on the regime where it was measured (p99 634 ms
            # against a 500 ms budget). So the zero-row path ASKS THE ENGINE
            # whether it yielded anything before the predicate, and only a
            # genuinely empty cohort falls through. One k=1 index query, on this
            # path only.
            if not rows and vec_status_filter and _index_yields_any_node():
                logger.debug(
                    "vector index yielded rows for %s that the label's own "
                    "predicate excluded — the cohort is POPULATED, so this is "
                    "not the #8429 gap (no scan)", label)
                # ⛔ ...AND THE ZERO ANSWER IS DECLARED (`#13911` M1 §4) — with the
                # WEAKEST claim in the vocabulary, because that is what the probe
                # above actually measured. It is an UNFILTERED k=1 query: it proves
                # the label's index holds at least one node AND that this read's
                # predicate excluded every row the window returned. It does NOT
                # prove that rows sit BEHIND the window — a three-row all-terminal
                # cohort read at `k=10` yields the identical payload — so
                # `window: None` here means UNMEASURED (`VECTOR_SHORTFALL_KEY`'s
                # named exception), never "the engine filled it".
                # — WHAT IS NOT CHANGED: the #8429 review-F2 verdict this branch
                # implements (populated cohort, predicate excluded it → `ok`/0, NO
                # scan). No scan is paid, no round trip is added, `degraded` stays
                # False and the rows stay `[]`; only the DECLARATION is added, so an
                # operator can tell "the index answered for this label and the
                # predicate excluded all of it" from "the index yielded nothing"
                # (the `#8429` gap, which pays the scan). It CANNOT tell an empty
                # window from an empty corpus — that would take a second, WIDER
                # unfiltered probe, and this path deliberately does not pay one.
                # — WHAT IS DELIBERATELY LEFT ALONE: WIDENING on this path (which
                # would recover the `k` rather than merely declare the gap) is a
                # reopen of that recorded verdict — a cost decision about extra
                # index round trips on a regime measured at p99 634 ms — so it is
                # named here as the candidate follow-up and NOT taken.
                _record(ran=True, degraded=False, reason="ok", count=0,
                        mechanism=MECHANISM_INDEX,
                        shortfall={"asked": limit, "returned": 0,
                                   "window": None,
                                   "cause": "predicate_ate_all"})
                return []
            if not rows:
                # ⛔ ...AND THE SCAN GETS WHAT IS LEFT OF THE READ, not a second
                # full budget (#11691's rule, which the record leg already
                # obeys): an index attempt that spent most of `timeout_ms` must
                # not hand the recovery a fresh one, or the collector's deadline
                # discards the recovered rows and the trace records `timeout` —
                # the fix's recovery lost precisely when the index is slow.
                _graph_timeout_ms = remaining_read_ms(_leg_started_at, timeout_ms)
                logger.info(
                    "vector index returned no rows for %s — the index cohort "
                    "holds Vectorf32 values only, so scanning for the shapes it "
                    "cannot hold (recorded scan_fallback)", label)
            else:
                # #6214: EQUAL-DISTANCE ROWS MUST COME BACK IN ONE ORDER. This
                # index leg feeds rank-based RRF fusion, so a tie-order flip
                # changes the fused ranking. Both signatures now RETURN a cosine
                # DISTANCE — B yields the engine's own score, A computes
                # vec.cosineDistance over the yielded node (the pre-#6214 A
                # substituted the row POSITION for a score, so ANY re-sort would
                # have reversed its ranking) — and the engine's tie order is
                # replaced here, ONCE, by (distance ASC, then the shared
                # recency/id key DESC — #3019, #10121). There is deliberately no
                # second ordering predicate (no per-signature Cypher ORDER BY):
                # one Python sort, over the one shape both signatures now produce,
                # so the two cannot drift apart.
                #
                # ⛔ RESIDUAL (`#10121` review): this replaces the tie order **of
                # the rows the engine chose**, not the CHOICE. `queryNodes` picks
                # its `$limit` rows by distance with an arbitrary order WITHIN a
                # distance tie, and the sort below can only reorder what it was
                # handed — so on an INDEXED store whose tie group is larger than
                # the caller's `limit`, a member of that group (in principle the
                # NEWEST) can sit outside the window and no sort here can recover
                # it. That is NOT the `#10121` defect: it needs an exact distance
                # tie across more than `limit` rows on an indexed store, where
                # `#10121` is the lexical scorer's constant score across the whole
                # corpus. ⚠️ `#13911`'s widening below does NOT close it: the loop
                # widens on the POST-FILTER survivor count, so it stops as soon as
                # the caller's `k` is filled — the arbitrary choice WITHIN a tie
                # group that already fills `k` is untouched. A remedy belongs here
                # as its own change — an ordered scan or a tie-aware fetch — with a
                # docker-lane pin that ties MORE rows than the caller's `limit`;
                # `tests/test_search_engine_gaps.py::TestRunVectorQuery`'s `#6214`
                # case ties THREE rows at `limit=10` and cannot see it.
                #
                # #5583: the engine's value is a DISTANCE (lower is better), NOT a
                # similarity. `db.idx.vector.queryNodes` returns `1 - cosine` for a
                # `similarityFunction: 'cosine'` index: a PERFECT match comes back
                # as 0.0 and an orthogonal one as 1.0. Passing that through as a
                # similarity inverted this leg exactly — the WORST row scored
                # highest, and every `min_similarity` floor discarded the rows it
                # exists to keep. Measured on the docker lane (falkordb-server,
                # module ver 42004): a query identical to the stored vector scored
                # 0.0, an orthogonal one scored 1.0.
                #
                # The conversion mirrors this function's own scan fallback below
                # (`1.0 / (1.0 + distance)`): both derive a similarity from a
                # distance, so they agree on polarity. Cosine distance lies in
                # [0, 2], so `1 - d` lies in [-1, 1] and the [0, 1] clamp still
                # maps a perfect match to 1.0.
                # #10121: the equal-distance tie is the SAME recency-then-id rule the
                # other legs use. Before this, the index branch sorted
                # ``(distance, id ASC)`` while the scan branch used the recency tie,
                # so on an indexed store the dense and sparse legs handed DIFFERENT
                # twins rank 0 — and RRF is rank-based, so the fused order depended
                # on whether an HNSW index happened to exist. The recency column
                # rides the cypher RETURN above; a row shape without it (an older
                # signature, a degraded path) falls back to ``''``, which sorts as
                # OLDEST exactly as the shared clause does.
                annotated: list[tuple[float | None, tuple[str, str], object]] = []
                for row in rows:
                    try:
                        distance = float(row[1])
                    except (IndexError, TypeError, ValueError):
                        distance = None
                    recency = row[2] if len(row) > 2 else None
                    annotated.append((distance, recency_tie_key(recency, row[0]),
                                      row[0]))
                # (distance ASC, then the SHARED recency/id key DESCENDING). An
                # unreadable distance carries no evidence of similarity — rank it
                # LAST; `inf` is the sort key, not the reported score. Two stable
                # passes: the secondary key first, then the primary one.
                annotated.sort(key=lambda item: item[1], reverse=True)
                annotated.sort(key=lambda item: (
                    item[0] if item[0] is not None else float("inf")))
                out = [
                    (pid, 0.0 if dist is None else max(0.0, min(1.0, 1.0 - dist)))
                    for dist, _key, pid in annotated
                ]
                if min_similarity is not None and out:
                    # Score is a true cosine similarity now, for BOTH signatures —
                    # filter directly. Only claim the FLOOR when there was
                    # something to filter: a zero-row index result is
                    # `empty_results`, not a relevance verdict (claiming the floor
                    # there would suppress the caller's legitimate degraded
                    # fallback, #4028 review P1).
                    kept = [(pid, s) for pid, s in out if s >= min_similarity]
                    if not kept:
                        _record(ran=True, degraded=False,
                                reason=BELOW_RELEVANCE_FLOOR, count=0,
                                mechanism=MECHANISM_INDEX)
                        return []
                    out = kept
                # ⛔ TRUNCATE TO THE CALLER'S `k`, AFTER the ordering pass and
                # after the floor (`#13911`). The window was widened past `k` so
                # the predicate could not eat answers; the caller still asked for
                # at most `limit` rows, and it is the NEAREST ones that survive
                # because the sort above is by distance. Truncating before the
                # floor would drop floored rows' neighbours that the caller
                # legitimately asked for; `out` is already ≤ `limit` whenever no
                # widening happened, so the pre-#13911 answers are unchanged.
                if len(out) > limit:
                    out = out[:limit]
                # ⛔ DECLARE THE SHORTFALL WE MEASURED (`#13911` M1 §4: "the
                # shortfall must be DECLARED, not only counted"). Reached only
                # when the widening loop was ABANDONED while the engine had
                # proved there were more rows (`_shortfall_cause`), and only
                # when the answer is still short of the caller's `k` — so a
                # `min_similarity` floor that trimmed a FULL window is not
                # reported as a corpus shortfall (that is a relevance verdict,
                # `BELOW_RELEVANCE_FLOOR`'s axis). `returned` is the FINAL count
                # the caller receives, after the floor and the truncation, and
                # `window` is what the engine yielded BEFORE the `#689`
                # predicate for the answer in hand — the number that makes "8 of
                # 10 because the filter ate two" tellable from "8 of 10 because
                # the cohort holds eight" (which carries no key at all).
                # ⛔ `_shortfall_cause` is set ONLY on the abandonment branches,
                # which keep a window that is still short of `k`, so the second
                # conjunct is belt-and-braces rather than the guard that excludes a
                # floor-trimmed full window (that case carries no cause at all) —
                # pinned by `test_a_floor_trimmed_full_window_is_a_relevance_verdict…`.
                _measured_shortfall = None
                if _shortfall_cause is not None and len(out) < limit:
                    _measured_shortfall = {
                        "asked": limit,
                        "returned": len(out),
                        "window": _shortfall_window,
                        "cause": _shortfall_cause,
                    }
                _record(ran=True, degraded=False, reason="ok", count=len(out),
                        mechanism=MECHANISM_INDEX,
                        shortfall=_measured_shortfall)
                return out
        except Exception as e:
            msg = str(e).lower()
            if "index" in msg or "not found" in msg or "does not exist" in msg:
                logger.info("Vector index not available — falling back to brute-force")
            else:
                # #1359: log the fallback at debug (not warning) when the
                # index-accelerated path merely isn't supported — brute-force
                # is the documented degradation, not an error.
                logger.debug("Vector index query failed, falling back to brute-force: %s", e)
            # Fall through to brute-force below — the OUTCOME is recorded by
            # whichever path finishes (success or the brute-force except), so
            # one logical query counts at most once. (#249 review P1-2)

    # Brute-force (embedded mode or index query failed)
    # #4999: `scan_fallback` ONLY when an index attempt actually failed on
    # this call — an embedded scan is the design and reports plain `scan`.
    scan_mechanism = (MECHANISM_SCAN_FALLBACK if index_attempted
                      else MECHANISM_SCAN)
    try:
        start = time.monotonic()
        # #244: vec.euclideanDistance rejects plain-list query params
        # ("expected Null or Vectorf32 but was List") in embedded FalkorDBLite
        # and whenever the HNSW index is unavailable — wrap the param in
        # vecf32() so vector search actually runs. Stored embeddings must be
        # readable too (one unreadable node poisons the whole MATCH) — the
        # STORED side is normalised by the shared read seam rather than assumed
        # to be typed, because a caller-supplied embedding is stored VERBATIM
        # as a plain `List` by a recorded decision (PR #3018) — see
        # `stored_embedding_vector_expr` (#8316).
        # #8430: the query vector's OWN WIDTH is passed to the seam, so a stored
        # row whose width cannot pair with it is DROPPED rather than raised —
        # one wrong-width node used to abort the whole `MATCH` and cost every
        # other node its dense leg (`query_failed`, `[]`). The seam also drops a
        # non-numeric `List`. Both are read-boundary decisions: the stored value
        # is untouched, so PR #3018's verbatim decision stands.
        # ⚠️ DECLARED RESIDUAL: a wrong-width TYPED (`Vectorf32`) row still
        # aborts the `MATCH` — `size()` raises on a `Vectorf32` on both engines
        # (measured, see the seam), so it cannot be width-checked in place. No
        # writer here lands a width other than the store's; reaching it needs a
        # raw `vecf32(...)` write or an encoder change with no re-embed.
        # #689: retracted Points must not leak into vector results.
        # D10 (#5026): discriminate the document Source from the
        # corpus/provenance Source in the MATCH's WHERE — the brute-force
        # retrieval layer, ahead of the ORDER BY/LIMIT. Same axis as the FTS
        # and structural legs (documentKind IS NOT NULL ⟺ document).
        if label in _STATUS_FILTERED_LABELS:
            _vocab, _flag = _status_vocab_for(label)
            bf_status_clause = ("" if excluded_statuses == ()
                                else f" AND {_exclude_status_clause('n', excluded_statuses or _vocab, include_outdated_flag=_flag)}")
        elif entity_type == "document":
            bf_status_clause = " AND n.documentKind IS NOT NULL"
        elif entity_type == "source":
            bf_status_clause = " AND n.documentKind IS NULL"
        else:
            bf_status_clause = ""
        if entity_type == "point":
            from .projection.entities import PUBLISHABLE_PAYLOAD_LABELS
            _vec_publishable_labels = sorted(PUBLISHABLE_PAYLOAD_LABELS)
            bf_status_clause += (
                " AND ALL(lbl IN labels(n) WHERE lbl IN $publishable_labels)")
        _bf_params: dict[str, Any] = {"query_vec": query_vec, "limit": limit}
        if _vec_publishable_labels is not None:
            _bf_params["publishable_labels"] = _vec_publishable_labels
        _cnt_clause = (" AND ALL(lbl IN labels(n) WHERE lbl IN "
                       "$publishable_labels)"
                       if _vec_publishable_labels is not None else "")
        _cnt_params: dict[str, Any] = (
            {"publishable_labels": _vec_publishable_labels}
            if _vec_publishable_labels is not None else {})
        cypher = (
            f"MATCH (n:{label}) "
            "WHERE n.embedding IS NOT NULL" + bf_status_clause +
            " WITH vecf32($query_vec) AS _qv, n "
            f"WITH n, vec.euclideanDistance({stored_embedding_vector_expr('n', query_dim=len(query_vec))}, _qv) AS distance "
            "WHERE distance IS NOT NULL "
            f"RETURN {_id_expr('n', entity_type, id_field)}, 1.0 / (1.0 + distance) AS score "
            # #3019: a distance tie (equal values, or repeated rows) must not fall
            # through to DB row order. #10121: shared recency tie.
            f"ORDER BY score DESC, {recency_tie_clause('n', id_field, entity_type=entity_type)} "
            "LIMIT $limit"
        )
        rows = graph.query(
            cypher, params=_bf_params,
            timeout=_graph_timeout_ms
        ).result_set
        elapsed = (time.monotonic() - start) * 1000
        if elapsed > _graph_timeout_ms:
            # #561: latency warning only — return the results. #15905: name the
            # cap and the narrowing action.
            logger.warning("%s", format_cap_error(
                "timeout_ms", _graph_timeout_ms, observed=f"{elapsed:.0f}ms",
                hint="narrow the query/kind/scope or raise timeout_ms"))
        _breaker_record("vector", True)
        if rows:
            out = [(row[0], float(row[1])) for row in rows]
            if _floor_distance is not None:
                # Brute-force score is 1/(1+euclidean distance); invert it
                # exactly to the distance so the cosine floor compares on the
                # same quantity the index scored.
                out = [(pid, s) for pid, s in out
                       if s > 0 and (1.0 / s - 1.0) <= _floor_distance]
                if not out:
                    _record(ran=True, degraded=False,
                            reason=BELOW_RELEVANCE_FLOOR, count=0,
                            mechanism=scan_mechanism)
                    return out
            _record(ran=True, degraded=False, reason="ok", count=len(out),
                    mechanism=scan_mechanism)
            return out
        # R3 (#1542) D4: the explicit zero-row guard — an all-no-embedding
        # graph returns [] WITHOUT raising (the except catch below never
        # fires for the real empty case). Cheap count(p.embedding) guard
        # distinguishes no_embeddings (zero embedded points) from
        # empty_results (embedded points present, no matches).
        # #4199: when the read's SCOPE was measured above, that count IS the
        # guard — a corpus embedded only outside the requested kind must not
        # report empty_results ("there are embeddings, no near neighbour").
        if _scope_embedded is not None:
            embedded = _scope_embedded
        else:
            try:
                cnt_rows = graph.query(
                    f"MATCH (n:{label}) WHERE n.embedding IS NOT NULL{_cnt_clause} "
                    "RETURN count(*)", params=_cnt_params,
                    timeout=_graph_timeout_ms).result_set
                embedded = cnt_rows[0][0] if cnt_rows else 0
            except Exception:  # noqa: BLE001, RUF100
                embedded = 0
        # #8430 review F2: ``embedded > 0`` alone does NOT make
        # ``empty_results`` a verdict. The #8430 seam DROPS a stored value it
        # cannot read at THIS query's width, so a store whose every embedded row
        # is such a value returns zero rows for a reason that is not "no near
        # neighbour" — and recording ``empty_results`` + ``degraded=False`` there
        # is the "silent `ok`" this same change's #8429 half closes one branch
        # over (docs/architecture/STORAGE-ARCHITECTURE.md §14.3 V4).
        #
        # So when there ARE embedded rows, ask once whether ANY of them is
        # readable at this width. One row is enough for ``empty_results`` to be
        # honest; NONE means the leg answered nothing and must say so.
        #
        # Population: the WHOLE LABEL, deliberately — and the residual that
        # deliberate choice leaves is NAMED here rather than argued away
        # (#13290 attestation finding; recorded on #8430, not filed as a peer).
        # ⛔ THE ARGUMENT HOLDS IN ONE DIRECTION ONLY. "No readable row on the
        # LABEL" does prove "no readable CANDIDATE" — the stronger statement, so
        # the verdict is never recorded on a weaker measurement than it asserts.
        # The converse does NOT hold when `_scope_embedded` measured a scope
        # NARROWER than the label: `embedded` is then the SCOPED count
        # (:4482-4483) while this probe is label-wide, so a readable row OUTSIDE
        # the scope leaves `empty_results`/degraded=False standing over a
        # candidate set the width test emptied — a candidate-set false
        # `empty_results`, reachable in the state this very reason names (a
        # partial re-embed / encoder-width change leaves old-width rows inside
        # the scope and new-width rows outside it).
        # Scoping the probe HERE would close it and REVERSE a pinned decision:
        # `tests/test_embedding_boundary_8419_8430.py:`
        # `test_a_readable_row_keeps_an_empty_result_a_healthy_verdict` records
        # that the excluded-but-readable row IS proof the store is readable, so
        # `empty_results` is its honest verdict. The residual therefore stands,
        # is recorded with the reviewer's two-direction reproduction on #8430,
        # and must not disappear by consensus. An UNMEASURABLE probe (raise, or
        # an engine that cannot answer `RETURN 1 LIMIT 1`) leaves the existing
        # reason in place: a redundant `empty_results` is the cheap failure.
        unreadable = False
        if embedded > 0:
            try:
                probe_rows = graph.query(
                    f"MATCH (n:{label}) WHERE n.embedding IS NOT NULL{_cnt_clause} "
                    f"AND {stored_embedding_vector_expr('n', query_dim=len(query_vec))} "
                    "IS NOT NULL RETURN 1 LIMIT 1",
                    params=_cnt_params,
                    timeout=_graph_timeout_ms).result_set
                # An EMPTY result set is the positive proof that no row is
                # readable at this width — the one state this reason names.
                unreadable = not probe_rows
            except Exception as e:  # noqa: BLE001, RUF100
                logger.debug(
                    "readable-embedding probe failed (%s) — keeping the "
                    "count-based reason", e)
        if unreadable:
            logger.info(
                "No Point embedding on %s is readable at this query's width "
                "(%d embedded) — recording %s", label, embedded,
                UNREADABLE_EMBEDDINGS)
            _record(ran=True, degraded=True, reason=UNREADABLE_EMBEDDINGS,
                    count=0, mechanism=scan_mechanism)
            return []
        _record(ran=True, degraded=(embedded == 0),
                reason=("no_embeddings" if embedded == 0 else "empty_results"),
                count=0, mechanism=scan_mechanism)
        return []
    except Exception as e:
        msg = str(e).lower()
        if "index" in msg or "not found" in msg or "does not exist" in msg:
            logger.info("Vector index not available — skipping vector strategy")
            _breaker_record("vector", True)
            _record(ran=True, degraded=True, reason="index_missing", count=0,
                    mechanism=scan_mechanism, failure=True)
        elif "embedding" in msg and "null" in msg:
            logger.info("No Points with embeddings — skipping vector strategy")
            _breaker_record("vector", True)
            _record(ran=True, degraded=True, reason="no_embeddings", count=0,
                    mechanism=scan_mechanism, failure=True)
        else:
            logger.warning("Vector query failed: %s", e)
            _breaker_record("vector", False)
            _record(ran=True, degraded=True, reason="query_failed", count=0,
                    mechanism=scan_mechanism, failure=True)
        return []


def run_structural_query(
    graph, kind: str | None,
    entity_type: str = "point", limit: int = 20, timeout_ms: int = 500,
    excluded_statuses: tuple | None = None,
    leg_trace: list[dict] | None = None,
    context: str | None = None,
    kinds: Sequence[str] | None = None,
    kind_concept_ids: Sequence[str] | None = None,
    physical_sources: bool = False,
) -> list[tuple[str, float]]:
    """Run structural/kind query via range indexes.

    entity_type: 'point' (filters on pointKind), 'event' (eventKind),
                 'subject' (subjectKind), 'operator' (op_type, Point nodes with is_operator=true),
                 'source' (sourceKind), 'document' (documentKind), 'object' (objectKind).
    Returns matching entities with a score of 1.0 (exact match) or 0.5 (partial match).

    R3 (#1542) D4: ``leg_trace`` — when provided, appends a per-leg entry
    at every exit branch (ok / empty_results / index_missing / query_failed /
    breaker_open). Default None = no trace.

    #249: the driver-level timeout is passed through so a wedged DB cannot
    hang the structural strategy (the third leg of the degradation chain);
    the per-strategy breaker short-circuits after consecutive failures.
    """
    # #5404: entity_type is caller-controlled, and this leg interpolates its
    # capitalized form into a Cypher LABEL — the label is query STRUCTURE.
    # Guard at the ENTRY so the rejection does not depend on which branch runs.
    validate_entity_type(entity_type)

    def _record(*, ran: bool, degraded: bool, reason: str | None,
                count: int) -> None:
        # #4489: unconditional ledger note (see the fts leg's comment).
        _retrieval_metering.note_leg("structural", ran=ran,
                                     degraded=degraded)
        if leg_trace is not None:
            leg_trace.append(_trace_entry("structural", ran=ran,
                                          degraded=degraded,
                                          reason=reason, count=count))

    if entity_type == "operator":
        # Operators are Points with is_operator=true, kind=op_type
        label_str = "Point"
        kind_field = "op_type"
    elif entity_type == "source":
        label_str = "Source"
        kind_field = "sourceKind"
    elif entity_type == "document":
        # D10 (ONTOLOGY v3.15 §4.4): a document is a :Source. The structural
        # leg reads the Source label with the documentKind genre filter.
        label_str = "Source"
        kind_field = "documentKind"
    elif entity_type == "object":
        label_str = "Object"
        kind_field = "objectKind"
    else:
        label_str = entity_type.capitalize()
        kind_field = {"point": "pointKind", "event": "eventKind", "subject": "subjectKind"}[entity_type]
    if entity_type in ("source", "document"):
        # #149: a :Source's canonical key is url, not id. #3019: `document`
        # belongs in this branch for the same D10 reason the label block above
        # gives — a document IS a :Source (`_searchText` is indexed on the
        # Source label), so the ordering key is the :Source key. This leg was
        # the inconsistent one: the FTS leg's id_field block and the vector
        # leg's already map document->url.
        #
        # The id state on that path, read from the code rather than assumed:
        # `_mint_source_stub` (projection/edges.py — the stub every provenance
        # link mints) sets url/sourceKind/contentHash/ingestedAt and never sets
        # `id`; `_upsert_source` sets `s.id` only in its ON CREATE clause; and a
        # document write that adopts the stub REPAIRS the id (`_upsert_document`
        # runs `SET s.id=coalesce(s.id, $id)`, as does the hosted session
        # commit). So `id` is NULL for the window between minting and adoption,
        # and ordering on it there resolves NOTHING: the tie fell back to DB row
        # order — the defect this PR exists to close — and every returned pid
        # was None. url is the key that is correct in BOTH states.
        #
        # `object` is a NARROWED residual (#10121): its canonical key is `name`
        # and the live write path mints it id-less, so the `else` below resolves
        # `id` and those rows carry no identity — but the ORDER BY now routes
        # every key through `recency_tie_clause`, whose `coalesce(..., '')`
        # sends the id-less rows to the TAIL of the window instead of its head
        # (a bare DESC sorted the NULL as the LARGEST value). Their order INSIDE
        # that tail is still engine row order. See the same note where the key is
        # first resolved (the FTS leg's id_field block).
        id_field = "id" if physical_sources else "url"
    elif entity_type == "event":
        id_field = "eventId"
    else:
        id_field = "id"
    if not _breaker_allow("structural"):
        logger.warning("Structural circuit breaker OPEN — skipping structural strategy")
        _record(ran=False, degraded=True, reason="breaker_open", count=0)
        return []
    try:
        conditions = []
        params = {}
        if entity_type == "operator":
            conditions.append("n.is_operator = true")
        if kinds or kind_concept_ids:
            kcid_field = "genreConceptId" if entity_type == "document" else "kindConceptId"
            kind_clauses: list[str] = []
            if kinds:
                kind_list = list(kinds)
                if len(kind_list) == 1:
                    kind_clauses.append(f"n.{kind_field} = $kind")
                    params["kind"] = kind_list[0]
                else:
                    kind_clauses.append(f"n.{kind_field} IN $kinds")
                    params["kinds"] = kind_list
            if kind_concept_ids:
                kind_clauses.append(f"n.{kcid_field} IN $kcids")
                params["kcids"] = list(kind_concept_ids)
            conditions.append("(" + " OR ".join(kind_clauses) + ")" if len(kind_clauses) > 1 else kind_clauses[0])
        elif kind:
            conditions.append(f"n.{kind_field} = $kind")
            params["kind"] = kind

        if not conditions:
            # No filters — caller should use full-scan path instead. Normal
            # completion: record success so a HALF_OPEN probe never latches.
            _breaker_record("structural", True)
            _record(ran=True, degraded=False, reason="empty_results", count=0)
            return []

        # D10 (#5026): entity_type="source" is the PROVENANCE Source — the
        # same partition as sdk.list_sources() (now the private `_list_sources`,
        # retired into `list_knowledge(kind='source')`) (documentKind IS NULL). A D10
        # document node is a :Source too, so sourceKind alone does not
        # separate them; the discriminator must be part of the retrieval
        # WHERE. Placed AFTER the no-filters gate (exactly like the status
        # clause below) so a kind-less structural call keeps main's
        # early-return — this clause must never be the sole condition that
        # fires a full-label scan. The document arm needs no equivalent: its
        # kind_field IS documentKind, so `n.documentKind = $kind` already
        # implies non-NULL. All three legs now mean one thing.
        if entity_type == "source":
            conditions.append("n.documentKind IS NULL")
        if entity_type == "point":
            from .projection.entities import PUBLISHABLE_PAYLOAD_LABELS
            conditions.append(
                "ALL(lbl IN labels(n) WHERE lbl IN $publishable_labels)")
            params["publishable_labels"] = sorted(PUBLISHABLE_PAYLOAD_LABELS)
        # #1391: terminal-status exclusion (after the no-filters gate so a
        # kind-less broad scan keeps main's early-return behavior — the
        # status clause must not become the sole condition that fires the
        # scan). include_terminal opts out for audit/history queries.
        if excluded_statuses != () and label_str in _STATUS_FILTERED_LABELS:
            _vocab, _flag = _status_vocab_for(label_str)
            conditions.append(_exclude_status_clause(
                "n", excluded_statuses or _vocab,
                include_outdated_flag=_flag))
        where_clause = " AND ".join(conditions)
        cypher = (
            f"MATCH (n:{label_str}) "
            f"WHERE {where_clause} "
            f"RETURN {_id_expr('n', entity_type, id_field)} "
            # #3019: this leg scores every row a CONSTANT (1.0 / 0.5, below), so
            # with no secondary key the WHOLE leg is an unordered tie and the
            # caller's rank — hence the fused top-k — is DB row order.
            # #10121: shared recency tie — on a constant-scored leg the tie does
            # all the work, so "newest first" IS the whole ranking wherever the
            # rows carry a stamp. Not every family does (see
            # recency_tie_clause's per-writer table): a session/connector
            # `:Event` carries none and its `eventId` is not a clock, so there
            # the whole ranking is that id direction.
            f"ORDER BY {recency_tie_clause('n', id_field, entity_type=entity_type)} "
            f"LIMIT $limit"
        )
        params["limit"] = limit
        rows = graph.query(cypher, params=params, timeout=timeout_ms).result_set

        # Score: 1.0 if kind matched, 0.5 for no-kind broad scan
        results = []
        for row in rows:
            pid = row[0]
            match_score = 1.0 if kind else 0.5
            results.append((pid, match_score))
        _breaker_record("structural", True)
        _record(ran=True, degraded=False,
                reason=("ok" if results else "empty_results"), count=len(results))
        return results
    except Exception as e:
        msg = str(e).lower()
        if "index" in msg or "not found" in msg or "does not exist" in msg:
            logger.info("Structural index not available — skipping structural strategy")
            _breaker_record("structural", True)
            _record(ran=True, degraded=True, reason="index_missing", count=0)
        else:
            logger.warning("Structural query failed: %s", e)
            _breaker_record("structural", False)
            _record(ran=True, degraded=True, reason="query_failed", count=0)
        return []


def expand_structural_hops(
    graph, seed_ids: list[str],
    *,
    max_hops: int = 2,
    limit: int = 40,
    excluded_statuses: tuple | None = None,
    timeout_ms: int = 500,
) -> list[tuple[str, float]]:
    """Expand seed point ids over IMPL/NAND edges (1-2 hops) — the
    graph-as-recall-amplifier pass (R4; graphiti episode-mentions pattern).

    A text hit (FTS/vector) seeds traversal of its epistemic neighborhood:
    hop-1 neighbors score 1.0, hop-2 neighbors 0.5 (the partial-match score
    convention from run_structural_query). The eval materializes IMPL/NAND
    edges operator-mediated (seed-[:IMPL]->op{is_operator:true}-[:IMPL]->peer,
    so seed→op→peer is exactly 2 hops); legacy direct Point→Point edges are
    1 hop. The variable-length pattern covers both.

    Shares the "structural" circuit breaker with run_structural_query (same
    leg). Terminal-status peers are excluded by default (#1391 posture);
    pass excluded_statuses=() to include them. Operators are never returned
    (the traversal reaches them but the WHERE clause excludes them).
    """
    if not seed_ids:
        return []
    if not _breaker_allow("structural"):
        logger.warning("Structural circuit breaker OPEN — skipping hop expansion")
        return []
    try:
        start = time.monotonic()
        cypher = (
            "MATCH (seed:Point) WHERE seed.id IN $seeds "
            # #6976: load-bearing `WITH seed` — without it FalkorDB 6.0.0 drops
            # the id predicate at the re-binding MATCH below (foreign rows).
            "WITH seed "
            f"MATCH path = (seed)-[:IMPL|NAND*1..{max_hops}]-(n:Point) "
            "WHERE n.id <> seed.id AND n.is_operator <> true"
            + ("" if excluded_statuses == ()
               else f" AND {_exclude_status_clause('n', excluded_statuses or TERMINAL_EXCLUDED_STATUSES)}")
            + " WITH n, min(length(path)) AS hops "
            "RETURN n.id AS id, hops "
            # #3019: `hops ASC` alone leaves equal-hop candidates in engine row
            # order, so with more candidates than `limit` both MEMBERSHIP and
            # rank are DB-order dependent. #10121: hops stays primary (a real
            # ranking signal), recency breaks the equal-hop tie.
            f"ORDER BY hops ASC, {recency_tie_clause('n', 'id')} "
            "LIMIT $limit"
        )
        rows = graph.query(
            cypher, params={"seeds": list(seed_ids), "limit": limit},
            timeout=timeout_ms,
        ).result_set
        elapsed = (time.monotonic() - start) * 1000
        if elapsed > timeout_ms:
            # same post-hoc latency warning posture as run_fts_query (#249).
            # #15905: name the cap and the narrowing action.
            logger.warning("%s", format_cap_error(
                "timeout_ms", timeout_ms, observed=f"{elapsed:.0f}ms",
                hint="narrow the seed set or raise timeout_ms"))
        results = [(row[0], 1.0 if int(row[1]) == 1 else 0.5) for row in rows]
        _breaker_record("structural", True)
        return results
    except Exception as e:
        msg = str(e).lower()
        if "index" in msg or "not found" in msg or "does not exist" in msg:
            logger.info("Structural hop expansion not available — skipping structural expansion")
            _breaker_record("structural", True)
        else:
            logger.warning("Structural hop expansion failed: %s", e)
            _breaker_record("structural", False)
        return []


# ── RRF fusion ───────────────────────────────────────────────────────────────

def rrf_fusion(
    ranked_lists: list[list[tuple[str, float]]],
    k: int = 60,
    *,
    strategy_names: list[str] | None = None,
    weights: dict[str, float] | None = None,
    recency_weights: dict[str, float] | None = None,
    recency_boost: float = 0.0,
) -> dict[str, float]:
    """Reciprocal Rank Fusion — combine multiple ranked lists.

    Formula: RRF(d) = Σ w_i / (k + rank_i(d))

    Args:
        ranked_lists: List of strategies, each is [(id, score), ...] ranked desc
        k: RRF constant (default 60 from Cormack et al. 2009)
        strategy_names (#1657): the per-list strategy label (fts/vector/
            structural/tfidf) — required to apply ``weights``; optional.
        weights (#1657): per-strategy multiplier w_i for the fusion term
            (weighted RRF — the fix for the measured fusion dilution where
            equal-weight RRF costs ~2 nDCG pts when a strong vector leg is
            diluted by weak FTS/structural legs). Optional; default None =
            equal weights (byte-identical to pre-#1657). When weights is
            None the arithmetic is untouched for all pre-#1657 callers.
        recency_weights (R5 #1544): {id: factor ∈ [0,1]} — rank-based
            recency percentile from ``_recency_factors`` (newest → 1.0,
            oldest → 0.0, undated → 0.0). Optional; default None = off.
        recency_boost (R5 #1544): multiplier strength. Final score per doc:
            RRF(d) × (1 + recency_boost × weight(d)). Default 0.0 = off.
            When weights are None or boost is 0.0 the arithmetic is
            untouched → byte-identical output for all pre-R5 callers.

    Returns:
        {id: combined_rrf_score} sorted by score descending
    """
    scores: dict[str, float] = {}
    for i, ranked in enumerate(ranked_lists):
        # #1657 weighted RRF: w_i scales the list's fusion contribution.
        # Default 1.0 keeps pre-#1657 callers byte-identical. When
        # strategy_names is provided, the weight is looked up by label
        # (weights defaults to None → all 1.0).
        w = 1.0
        if strategy_names is not None and weights:
            # PRECONDITION: `strategy_names` must be at least as long as
            # `ranked_lists` (both call sites build it alongside them). The
            # lookup below indexes `strategy_names[i]`, so a SHORTER list raises
            # IndexError here — a dead `... else i` fallback used to sit on the
            # warning line below, implying a tolerance that never existed
            # (#3019 review). Deliberately left failing loudly rather than
            # defaulting to 1.0: a misaligned list would silently misweight a leg.
            w = weights.get(strategy_names[i], 1.0)
            # #3019 part 2: a NaN weight makes every fused score from that leg
            # NaN, and tuple comparison against NaN is False in BOTH directions,
            # so the ``(-score, id)`` key below silently degrades to insertion
            # order for those candidates — losing the determinism #2952
            # established. An INFINITE weight does not damage the ORDER
            # (``inf == inf`` is True) but it does destroy the SCORE signal: one
            # leg's infinite scores swamp every other leg. The guard below is
            # therefore ``not isfinite``, deliberately collapsing BOTH NaN and
            # ±inf to 1.0 — and it warns, rather than substituting silently. A
            # candidate carried only by
            # another leg keeps a finite score, so the SCORE damage is per-leg —
            # but the ORDER damage is global: NaN compares False in BOTH
            # directions against everything, so the comparator is inconsistent
            # and the resulting order is arbitrary, not merely the NaN rows.
            # ``json.loads`` accepts bare ``NaN``/``Infinity``, so
            # TORTOISE_FUSION_WEIGHTS can carry one, and a kwarg caller can pass
            # one. Guarded at the ROOT so every entry point is covered, not just
            # the env parse.
            if not math.isfinite(w):
                # #3019: `json.loads` accepts bare NaN/Infinity, and a NaN
                # weight makes every score from that leg NaN — the
                # `(-score, id)` tie-break then compares False both ways and
                # degrades to insertion order. Warn rather than substitute
                # silently: the recorded default is not equal weighting
                # (PRODUCTION DEFAULT, tortoise/sdk.py).
                logger.warning(
                    "non-finite RRF weight for %r (%r) — using 1.0",
                    strategy_names[i], w,
                )
                w = 1.0
        for rank, (pid, _score) in enumerate(ranked):
            rrf_score = w / (k + rank + 1)
            scores[pid] = scores.get(pid, 0.0) + rrf_score
    # #7704 (MEASURED MECHANISM — a description, not a contract; read THE
    # RULING at the end of this note before changing anything above): the rank
    # consumed above is POSITIONAL, so a leg's own tie order becomes a fusion
    # RELEVANCE difference between documents whose evidence is identical. Two
    # rows tied on every leg —
    #
    #     rrf_fusion([[("b", 1.0), ("a", 1.0)], [("b", 1.0), ("a", 1.0)]],
    #                strategy_names=["fts", "vector"], weights={"vector": 1.5})
    #     -> {'b': 0.04098360655737705, 'a': 0.04032258064516129}
    #
    # — land 1.61% apart, ordered by whatever broke the leg's tie. In the search
    # legs that is the shared recency-then-id key the legs interpolate
    # (``recency_tie_clause`` / ``recency_key_expr`` / ``recency_tie_key`` —
    # #10121; the id half was #3019's whole rule): recency first, so a tie
    # surfaces the latest revision, then the leg's own id field —
    # ``url`` for source/document, ``eventId`` for events, and for points the
    # node id — a ULID on the create paths (chronological) but
    # ``pt_<sha256>`` on the extraction/commit paths
    # (``commit_schema.point_content_id``), so the ID half's order is
    # chronological for one population and content-hash for the other, and the
    # two id spaces sort as blocks ('p' after the digits). That id half is
    # arbitrary-but-stable by design — it is the total order that makes the key
    # deterministic, never a relevance proxy; the RECENCY half is the one that
    # carries meaning, and it is why a tie is no longer "whichever id sorts
    # first". The FUSED score's own tie at the end of this function remains
    # ``(-score, id)`` — fusion consumes leg POSITIONS, so it has no recency
    # signal of its own (#10121 scopes itself to the legs). The single-leg path
    # does not fuse (``sdk.py``'s
    # ``len(raw_results) == 1`` shortcut), so the same two rows keep the SAME
    # score there: the two paths disagree about identical evidence.
    #
    # This is the mechanism behind #7704's product symptom, but the symptom is
    # NOT a property of the mechanism. The fused gap above only becomes a
    # FINAL-score gap after ``GraphRanker`` min-max normalizes the PAGE, so
    # whether the W4-b contested boost (``W4_CONTESTED_BOOST`` — 0.0175 of
    # final score at ``graph_boost_weight`` 0.35) clears it is a function of the
    # caller's ``limit``. Name the FIXTURE, because the answers differ: it does
    # NOT clear on the 4-row E2E-1 twin fixture's pages (relevance gap 0.0189 >
    # 0.0175), while on the recorded 404-point sweep it clears from ``limit``
    # >= 40, where the contested twin ranks ABOVE its twin (delta -0.0041 —
    # ``tortoise/ranking.py``). The full page-scoped accounting is the
    # ``W4_CONTESTED_BOOST`` rationale in ``tortoise/ranking.py`` — do not
    # re-derive it here, and do not read a single page's outcome as the
    # mechanism's promise.
    #
    # ⛔ THE RULING (owner, 2026-10-25 — comment 6402104535 on #7704): the twin
    # case is a DUPLICATION defect, not a ranking one, and "Options A / B / C / D
    # are CLOSED as answers to this issue — none is authorised here … tie-averaged
    # ranks are not required once duplicate entries do not exist", with the armed
    # pin "must not be used to justify tie-averaging (option D)". So do NOT
    # implement tie-averaged ranks (RANK.AVG) on the strength of this note: that
    # IS option D, and it silently re-weights a production leg that carries no
    # score signal — ``structural`` scores every row a CONSTANT (1.0 / 0.5, above),
    # so on any hybrid text query its whole list becomes one tie group. The
    # fusion FORM is #4210's own open ruling; the measured defect closes with
    # dedup identity + provenance accumulation (#9998, #9437, #9879), not here.
    #
    # If you conclude tie-averaging is the right answer, the route is a REOPEN in
    # #7704's own home — evidence in front of the owner, argued — never a quiet
    # adoption. The recorded option set is the rationale on
    # ``W4_CONTESTED_BOOST`` in ``tortoise/ranking.py``: read it there, not as a
    # re-list here, because two of its members decide OTHER questions and are NOT
    # #7704 choices — replacing rank-based fusion with score-based fusion is
    # #4210's ruling, and tie-breaking on the contested signal reverses #3019's id
    # tie-break, which ``temporal_leg`` consumes positionally (#2976).
    #
    # The equal-evidence invariant itself is pinned by
    # ``tests/test_rrf_tie_rank_7704.py`` (``xfail(strict=True)``, ARMED: a
    # FUSION-side remedy XPASSes and reds the suite — option D first, which is
    # the point. Dedup never reaches that pin, which calls ``rrf_fusion``
    # directly on two DISTINCT ids with equal scores, so the marker comes off
    # deliberately: in the change that lands dedup, where the pin is replaced by
    # one asserting the intended state); the measured magnitudes live on #7704.
    # R5 (#1544): optional recency multiplier — a multiplier, NOT an additive
    # constant: the RRF score range is ~0.01–0.05 (the SearchScores rrf
    # docstring), so an additive offset would swamp fusion entirely.
    if recency_weights and recency_boost > 0:
        for pid in scores:
            w = recency_weights.get(pid, 0.0)
            if w > 0:
                scores[pid] = scores[pid] * (1.0 + recency_boost * w)
    # #2952: deterministic TOTAL order over ties. RRF is rank-based, so its
    # scores tie constantly on real corpora (a doc at the same rank in different
    # legs) — and a leg's OWN ranking, which RRF then consumes, is arbitrary
    # whenever that leg's rows tie on the leg's own score. A stable sort alone
    # keeps tie order at the mercy of the order the caller passed
    # ``ranked_lists`` in
    # — which in the SDK is ``as_completed`` (thread COMPLETION) order, i.e.
    # wall-clock/timing dependent. ``(-score, id)`` makes the fused order a pure
    # function of the leg CONTENTS, so the same (graph, query, params) always
    # truncates to the same top-k.
    # Graph-local stub keys are integers. Preserve string ID ordering
    # and keep mixed-key ties comparable without changing any scores.
    return dict(sorted(scores.items(), key=lambda x: (-x[1], isinstance(x[0], int), x[0])))


# ── Degradation chain ────────────────────────────────────────────────────────

@contextlib.contextmanager
def _leg_executor(max_workers: int, futures: dict,
                  abandonment: dict[str, _LegAbandonment] | None = None):
    """A retrieval-leg executor that does NOT join a worker this call already
    declined to wait for (#10893).

    ⛔ THE DEFECT THIS EXISTS FOR. The collector abandons a leg at the read's
    deadline and calls ``cancel()`` — but ``cancel()`` cannot stop a thread that
    has already started. The plain ``with ThreadPoolExecutor(...)`` then runs
    ``__exit__`` → ``shutdown(wait=True)``, which JOINS that worker: the caller
    waits out the very tail it just declined, and the rows it waited for are
    discarded. Measured on the hosted graph: legs of 1.37–1.56 s against a
    500 ms read, so the caller paid ~3× its own budget and got no retrieval for
    it. :func:`degradation_chain`'s own docstring already promised this could
    not happen ("a still-running worker is never joined past the deadline").

    ⛔ WHAT THIS DOES *NOT* CHANGE. The cap still bounds the WAIT
    (``as_completed(timeout=…)``), and collection is still #6851's: a leg that
    finished by the post-deadline rescan is COLLECTED and recorded ``ok``; only
    a leg still running then is marked ``timeout`` and dropped. One thing
    changes — a dropped leg is not then WAITED FOR.

    ``wait`` is computed from the futures themselves, never from a flag the
    collector could forget to set: when every future is done the join is free
    and the normal path is unchanged; ``shutdown(wait=False)`` happens exactly
    when a worker is still running, which is exactly the case this call has
    abandoned.

    ⛔ WHAT AN ABANDONED WORKER ACTUALLY DOES — stated honestly, because the
    obvious safety argument here is FALSE. It is NOT true that the graph handle
    outlives every request: the hosted search route builds a FRESH SDK per call
    (``hosted_api.py``, ``_data_sdk_offloaded(org, attach_projection=True)``)
    and closes it in a ``finally`` (``sdk.close()`` → ``self._proj.close()``),
    so an abandoned worker's remaining round trip can be cut short by the
    caller's own teardown.

    That is INERT, and deliberately so:

    * the rows such a worker produces are DISCARDED EITHER WAY — this whole
      path exists because the read declined them, so a query that is
      interrupted, or that fails with "I/O operation on closed file", cannot
      reach the caller's result;
    * its outcome is RETRIEVED by the done-callback below, which is what makes
      an abandoned leg OBSERVABLE: it reports at debug instead of vanishing.
      ⚠️ That is all it does — on CPython ≥3.12 ``concurrent.futures.Future``
      has no ``__del__`` and the stdlib has no "never retrieved" path (that one
      is *asyncio*'s), and ``Future.exception()`` clears no traceback, so this
      callback is DEFENSIVE rather than load-bearing. Stated plainly so nobody
      reads it as a correctness fix, and pinned so it cannot rot;
    * the resource it can hold is a pool slot / a little server work until its
      round trip ends — the same posture the graph offload seam already takes
      for a bound miss (``hosted_api.py:12425``: *"a bound miss ABANDONED the
      worker, which keeps holding its pool slot"*).

    ⚠️ DECLARED RESIDUAL: these are non-daemon ``ThreadPoolExecutor`` threads,
    and ``concurrent.futures`` joins them at interpreter exit. Pre-change the
    request thread had already waited them out, so a SIGTERM found none; now a
    graceful shutdown can wait out **one straggler per worker still running at the
    deadline**. The outer pool is ``max_workers=3`` and all three
    legs (fts, vector, structural) are submitted together and can all be
    outstanding when ``as_completed`` raises. With graph fallback enabled the FTS
    leg can also leave a single record read outstanding (#15546). ``hosted_api.py`` records this
    class for the offload pools (*"ThreadPoolExecutor workers can delay
    interpreter exit by up to ~85 s"*).

    ⚠️ SECOND DECLARED RESIDUAL: an abandoned leg's remaining store reads still
    run, and the ``graph_ops`` metering counter is a mutable object shared by
    reference (``graph_ops.bind_metering_context``), so a straggler's increments
    can land AFTER ``degradation_chain`` returns — a graph-op total captured
    around the read is therefore not exactly reproducible. Pre-change the join
    happened to make it deterministic; that determinism was a side effect of
    paying the latency, not a guarantee.
    """
    import concurrent.futures

    executor = concurrent.futures.ThreadPoolExecutor(max_workers=max_workers)
    try:
        yield executor
    finally:
        # A started future cannot be cancelled (cancel() is a no-op once the
        # worker is running), so `done()` is the honest test of "a worker is
        # still going". An empty or complete set takes the ordinary join.
        wait = all(f.done() for f in futures)
        if not wait:
            # #15148: mark the leg tokens abandoned BEFORE returning, so any
            # teardown-induced failure the worker raises after the read moved
            # on cannot move the process-global breaker.
            for token in (abandonment or {}).values():
                token.abandon()
            # Nobody will read these futures again. Attach a consumer to the
            # ones still RUNNING — a done future needs none (and would invoke
            # the callback inline right here) — so a straggler that outlives
            # the caller's handle is reported rather than silently dropped.
            for future in futures:
                if not future.done():
                    future.add_done_callback(_discard_abandoned_leg_outcome)
        executor.shutdown(wait=wait)


def _seal_uncollected(futures: dict, results: dict, timed_out: set,
                      abandonment: dict[str, _LegAbandonment] | None = None) -> None:
    """Collect what finished, seal what did not — the ONE post-deadline rescan
    (#6851, #8450) used by BOTH failure arms of :func:`degradation_chain`.

    A done future is COLLECTED and its rows kept; a still-running one is added
    to ``timed_out`` and cancelled (``cancel()`` cannot stop a started worker,
    and #10893's ``_leg_executor`` declines to join it). One home, because the
    ``as_completed`` deadline arm and the collector-failure arm must not drift:
    #8450's rule is that a leg is never silently ABSENT from the trace, and a
    leg this function does not seal disappears from it.
    """
    for f in list(futures):
        strategy_name = futures[f]
        if strategy_name in results:
            continue
        if f.done():
            try:
                strategy_results = f.result(timeout=0)
                if strategy_results:
                    results[strategy_name] = strategy_results
            except Exception as e:  # a leg's failure is not the read's
                logger.warning("Strategy execution failed: %s — degraded", e)
        else:
            timed_out.add(strategy_name)
            token = (abandonment or {}).get(strategy_name)
            if token is not None:
                token.abandon()
            f.cancel()


def _discard_abandoned_leg_outcome(future) -> None:
    """Retrieve an abandoned leg's outcome so it is REPORTED (#10893).

    Non-blocking by construction: the callback only runs once the worker has
    already finished. ⚠️ Defensive, not load-bearing — on CPython ≥3.12 a
    ``concurrent.futures`` future has no ``__del__`` and cannot log an
    unretrieved exception, so deleting this would change no *behaviour*, only
    the debug line. It is kept (and pinned) because an abandoned leg is
    otherwise invisible.
    """
    if future.cancelled():
        return
    exc = future.exception()
    if exc is not None:
        logger.debug("abandoned retrieval leg ended after the read moved on: %s", exc)


def degradation_chain(
    graph,
    query: str | None,
    kind: str | None,
    query_vec: list[float] | None,
    strategies: dict[str, bool],
    entity_type: str = "point",
    limit: int = 20,
    is_embedded: bool = True,
    expanded_kinds=None,  # forwarded to structural only when explicitly non-None (#15784)
    kind_concept_ids: Sequence[str] | None = None,
    elevated_timeout_ms: int | None = None,
    vector_index_api: str | None = None,
    excluded_statuses: tuple | None = None,
    leg_trace: list[dict] | None = None,
    keep_numeric: bool = False,
    min_vector_similarity: float | None = None,
    floored_legs: set[str] | None = None,
    scope_kinds: tuple[str, ...] | None = None,
    pg_vector: Callable[[str, Sequence[float], int, tuple | None],
                        list[tuple[str, float, Any]] | None] | None = None,
    vector_indexed_labels: frozenset[str] | set[str] | None = None,
    #: ⛔ `Callable[..., …]` for the reason given at `run_fts_query`'s hint: the
    #: record text searcher takes the caller's tokeniser policy as keyword-only
    #: arguments since `#15597`.
    pg_text: Callable[..., list[tuple[str, float]]] | None = None,
    physical_sources: bool = False,
) -> dict[str, list[tuple[str, float]]]:
    """Run retrieval strategies in parallel with per-strategy degradation.

    Each strategy wraps in try/except → on failure, skip and log.
    Supports partial failure: one strategy down, others continue.
    Strategies run in parallel via ThreadPoolExecutor (P0 fix: #7780).

    is_embedded: True for embedded/redislite mode (brute-force vector),
                 False for Docker/server mode (HNSW index-accelerated).
    entity_type: 'point' (default), 'event', 'subject', 'document', 'object',
                 'source', or 'operator' — forwarded to each retrieval
                 strategy to query the correct entity label/id field. (#172)

    elevated_timeout_ms: benchmark override (issue #316); the one production
        caller is volunteer.run_volunteer_pipeline's remote parallel legs
        (#17402). Default None = the pre-registered 500ms collective cap
        (as_completed(timeout=0.5)). When set (e.g. 5000ms), it is threaded into
        all THREE spots — the per-runner driver timeout, the structural runner
        timeout, and the as_completed deadline — so a benchmark can measure true
        completion without the cap truncating the tail. Default-off: callers
        that do not pass it see byte-identical behavior.

    vector_index_api: 'procedure' | 'cypher' | None — recorded on the
        projection at index-creation time (FalkorProjection._vector_index_api,
        #1359); forwarded to run_vector_query so Cypher-native engines skip
        the failing signature-A attempt.

    pg_vector (#11642): the Postgres ANN searcher, forwarded to
        :func:`run_vector_query`. ⛔ It is resolved by the CALLER, on the
        request's own thread, and passed in — never resolved inside the worker.
        Every leg here runs on a ``ThreadPoolExecutor`` worker, and a new
        thread does NOT inherit the tenant ContextVar
        (``record_writer.record_tenant``), so resolving the scope in the worker
        would find no tenant and silently take the graph branch on every
        request. The same reason the two ``bind_*_context`` wrappers above
        exist. Default None = the graph branches only.

    pg_text (#13103): the record-served LEXICAL searcher, forwarded to
        :func:`run_fts_query` as that leg's FAULT-IN TAIL. Same threading rule as
        ``pg_vector`` above and for the same reason — resolved by the CALLER on
        the request's own thread. Default None = the graph branch only, i.e. a
        windowed node is unfindable by search (which is what #13103 exists to
        stop).

    Returns:
        {strategy_name: [(id, score), ...]} — only strategies that succeeded

    R3 (#1542) D4: ``leg_trace`` — when provided, per-strategy entries are
    merged into it in FIXED order (fts, vector, structural). Runner threads
    record into their own PRIVATE list (a cancelled-but-running worker can
    never append to the shared trace after the merge); the merge reads only
    ``future.done()`` futures via ``result(timeout=0)`` so it is
    non-blocking — a still-running worker is never joined past the deadline
    (#10893: the executor is :func:`_leg_executor`, which declines that join);
    on ``TimeoutError`` it is discarded and self-recorded as
    ``reason="timeout", ran=True, degraded=True`` (never absent). Default
    None = no trace (byte-identical behavior).

    #6851 — what the cap does NOT promise. ``elevated_timeout_ms`` (default
    500ms) bounds the WAIT, never the COLLECTION, so it is not a hard edge on
    what a call returns: a leg that finished AFTER the deadline can still be
    returned. Two measured windows admit one. (a) ``as_completed``'s own wait
    wakes on a future's completion as well as on the deadline, so it can
    overshoot the cap and then yield that future as if it had arrived on time.
    The overshoot is SCHEDULING noise, not a budget: measured over a 30-run
    sample against the 500ms cap, the ``TimeoutError`` raise landed a median
    ~100ms late, with a worst case of ~270ms (0.501s–0.772s). That is why
    #6842's 100ms stub margin was never enough — a 100ms margin sits at the
    median of the overshoot it has to outrun, and the red was this window, not
    a logic error. (b) The post-deadline rescan collects every
    future that is ``done()`` by the time it runs. Only a worker STILL running
    at that rescan is discarded, and only that one is recorded as ``timeout``.
    A leg discarded this way is not a relevance verdict (see ``floored_legs``).
    Pinned by ``tests/bench/test_degradation_chain.py::
    test_post_deadline_rescan_collects_a_late_leg``.

    min_vector_similarity (#4028): optional COSINE relevance floor for the
        vector leg, forwarded to :func:`run_vector_query`. A nearest
        neighbour below it carries no relevance signal and is dropped rather
        than fused at rank-1 weight. Default None = no floor (byte-identical
        for every pre-#4028 caller).
    floored_legs (#4028): optional set that receives the name of any leg
        which RAN but was emptied by ``min_vector_similarity`` — lets the
        caller distinguish "no relevant neighbour" from "leg failed" (the
        distinction the search surface needs to avoid answering from the
        TF-IDF fallback). Default None = not reported.
    scope_kinds (#4199): optional KIND values the read's own post-retrieval
        kind filter selects — forwarded verbatim to
        :func:`run_vector_query`, which then judges the dense leg's material
        against that scope instead of the whole entity label.
        Default None = pre-#4199 behavior.

    vector_indexed_labels (#13108): optional set of labels the store has been
        MEASURED to carry a VECTOR index for. Forwarded verbatim to
        :func:`run_vector_query`, which skips the doomed index attempt for a
        label that is absent from it. Default None = pre-#13108 behaviour
        (attempt as before), merged into the submit kwargs only when supplied.
    """
    # #5404: this is the public orchestration entry point, and the collection
    # loop below swallows every strategy exception by design (a failed leg
    # must DEGRADE, not crash the read). An unvalidated entity_type would
    # therefore be swallowed into an empty result — the fail-open symptom this
    # issue closes — so the guard belongs here, ahead of the workers.
    validate_entity_type(entity_type)

    import concurrent.futures

    results: dict[str, list[tuple[str, float]]] = {}
    futures: dict[concurrent.futures.Future, str] = {}
    trace_active = (leg_trace is not None
                    or min_vector_similarity is not None
                    or floored_legs is not None)
    #: per-strategy private lists (workers record here, never into the
    #: caller's shared trace — the data-race guard, review P1).
    private: dict[str, list[dict]] = {}
    if trace_active:
        for _name in ("fts", "vector", "structural"):
            private[_name] = []
    #: #15148: one abandonment token per submitted leg. Set when the collector
    #: declines the leg; _breaker_record ignores an abandoned leg's outcome.
    abandonment: dict[str, _LegAbandonment] = {}

    def _abandonable(name: str, runner):
        token = _LegAbandonment(graph)
        abandonment[name] = token
        return _bind_leg_abandonment(token, runner)

    with _leg_executor(3, futures, abandonment) as executor:
        # Submit all enabled strategies in parallel
        runner_timeout = int(elevated_timeout_ms or VECTOR_LEG_BUDGET_MS)
        # Operator label search returns from the graph-only branch of
        # run_fts_query before a supplied record reader can ever run.
        if entity_type == "operator":
            pg_text = None
        fts_timeout = runner_timeout
        if pg_text is not None and strategies.get("fts") and query and elevated_timeout_ms is None:
            fts_timeout = record_text_leg_budget_ms()
        # Keep the record verdict even without a public trace. Otherwise
        # a stalled graph fallback would look like a stalled record RPC.
        if pg_text is not None and not trace_active:
            private["fts"] = []

        def _runner_kwargs(name: str) -> dict:
            kwargs = {"leg_trace": private[name]} if name in private else {}
            # Public standalone legs retain their URL keys. The SDK fuses
            # physical Source IDs so a score can never cross sibling nodes.
            if physical_sources:
                kwargs["physical_sources"] = True
            return kwargs

        # #1391: the caller's exclusion applies uniformly (best-match AND
        # full-scan). Full-scan completeness callers (the #1353 supersede-
        # structure surface) opt in via excluded_statuses=() (include_terminal).
        # #4489: the retrieval tally lives in a ContextVar too, and a NEW thread
        # does not inherit ContextVars (CPython) — so each leg is wrapped with
        # the retrieval binder AS WELL as the graph-ops one, or the leg half of
        # the retrieval figure would be permanently, silently zero. Both binders
        # are identity when their context is unarmed.
        fts_future = None
        started_at = time.monotonic()
        if strategies.get("fts") and query:
            _fts_kwargs = _runner_kwargs("fts")
            if expanded_kinds is not None and entity_type == "event":
                _fts_kwargs["kinds"] = tuple(expanded_kinds)
            if kind_concept_ids is not None and entity_type == "event":
                _fts_kwargs["kind_concept_ids"] = tuple(kind_concept_ids)
            if pg_text is not None:
                # #13103: merged ONLY when supplied — same pinned-contract posture
                # as the dense leg's ``pg_vector`` above, so a default caller's
                # submit kwargs stay byte-identical. The CALLABLE is passed, not
                # resolved: the tenant scope was captured on the request thread by
                # ``record_lexical.searcher()``, and this worker cannot read it.
                _fts_kwargs["pg_text"] = pg_text
            fts_future = executor.submit(
                bind_metering_context(_retrieval_metering.bind_worker_context(
                    _abandonable("fts", run_fts_query))), graph, query,
                entity_type=entity_type, limit=limit,
                timeout_ms=fts_timeout, excluded_statuses=excluded_statuses,
                keep_numeric=keep_numeric,
                **_fts_kwargs,
            )
            futures[fts_future] = "fts"

        if strategies.get("vector") and query_vec:
            # #4028: merge the floor kwarg ONLY when one is supplied — the
            # pinned contract is that a default caller sees byte-identical
            # submit kwargs (tests/bench/test_degradation_chain.py's doubles
            # do not accept the new kwarg).
            _vec_kwargs = _runner_kwargs("vector")
            if min_vector_similarity is not None:
                _vec_kwargs["min_similarity"] = min_vector_similarity
            if scope_kinds is not None:
                # #4199: merged ONLY when supplied — same pinned-contract
                # posture as ``min_similarity`` above (a default caller sees
                # byte-identical submit kwargs).
                _vec_kwargs["scope_kinds"] = scope_kinds
            if pg_vector is not None:
                # #11642: merged ONLY when supplied, and the CALLABLE itself is
                # passed (not resolved here): the tenant scope was captured on
                # the request thread by `record_vector.searcher()`, and this
                # thread cannot read it (ContextVars do not cross threads).
                _vec_kwargs["pg_vector"] = pg_vector
            if vector_indexed_labels is not None:
                # #13108: merged ONLY when supplied — same pinned-contract
                # posture as `min_similarity`/`scope_kinds` above, so a default
                # caller's submit kwargs stay byte-identical.
                _vec_kwargs["vector_indexed_labels"] = vector_indexed_labels
            futures[executor.submit(
                bind_metering_context(_retrieval_metering.bind_worker_context(
                    _abandonable("vector", run_vector_query))), graph, query_vec,
                limit=limit, is_embedded=is_embedded,
                entity_type=entity_type, timeout_ms=runner_timeout,
                vector_index_api=vector_index_api, excluded_statuses=excluded_statuses,
                **_vec_kwargs,
            )] = "vector"

        if strategies.get("structural"):
            _struct_kwargs = _runner_kwargs("structural")
            if expanded_kinds is not None:
                _struct_kwargs["kinds"] = tuple(expanded_kinds)
            if kind_concept_ids is not None:
                _struct_kwargs["kind_concept_ids"] = tuple(kind_concept_ids)
            futures[executor.submit(
                bind_metering_context(_retrieval_metering.bind_worker_context(
                    _abandonable("structural", run_structural_query))), graph, kind,
                entity_type=entity_type, limit=limit,
                timeout_ms=runner_timeout, excluded_statuses=excluded_statuses,
                **_struct_kwargs,
            )] = "structural"

        timed_out: set[str] = set()

        def _collect(future) -> None:
            # #8450: a raising worker must never discard another leg's rows.
            name = futures[future]
            try:
                rows = future.result()
            except Exception as e:
                logger.warning(
                    "%s strategy raised — degraded, other legs continue: %s", name, e)
                return
            if rows:
                results[name] = rows
            else:
                logger.info("%s strategy returned no results — degraded", name)

        def _seal_at_cap(group, cap_ms: int) -> None:
            # #6851: rescan once at this group's deadline. Only workers still
            # running at the rescan lose their rows and breaker outcomes.
            _seal_uncollected(group, results, timed_out, abandonment)
            if timed_out.intersection(group.values()):
                logger.warning(
                    "%s (collected %d/%d, cancelling remaining)",
                    format_cap_error(
                        "timeout_ms", cap_ms,
                        hint="narrow the query/kind/scope, lower limit, or raise "
                             "the read budget"),
                    len(results), len(futures),
                )

        # Only the record leg may spend the extra time. Seal the shorter
        # legs before waiting again so none can re-enter the result set.
        split = fts_timeout > runner_timeout and fts_future is not None and len(futures) > 1
        deadline_ms = runner_timeout if split else max(runner_timeout, fts_timeout)
        deadline = deadline_ms / 1000.0
        try:
            for future in concurrent.futures.as_completed(futures, timeout=deadline):
                _collect(future)
                if future is fts_future:
                    fts_future = None
        except concurrent.futures.TimeoutError:
            if split:
                _seal_at_cap({f: n for f, n in futures.items() if n != "fts"}, runner_timeout)
            else:
                _seal_at_cap(futures, deadline_ms)
                fts_future = None
        except Exception as e:
            # #10893: collector failure must also account for unfinished legs.
            logger.warning("Strategy execution failed: %s — degraded", e)
            _seal_uncollected(futures, results, timed_out, abandonment)
            fts_future = None

        if fts_future is not None:
            if fts_future.done():
                _collect(fts_future)
            else:
                remaining = {fts_future: "fts"}
                rem_s = max(0.0, fts_timeout / 1000.0 - (time.monotonic() - started_at))
                try:
                    for future in concurrent.futures.as_completed(remaining, timeout=rem_s):
                        _collect(future)
                except concurrent.futures.TimeoutError:
                    _seal_at_cap(remaining, fts_timeout)
                except Exception as e:
                    logger.warning("FTS collection failed (timeout_ms=%d): %s — degraded",
                                   fts_timeout, e)
                    _seal_uncollected(remaining, results, timed_out, abandonment)

        record_entries = []
        if "fts" in timed_out and pg_text is not None:
            record_entries = [e for e in list(private["fts"])
                              if e.get("provenance") == "record_lexical"]
            if not record_entries:
                logger.warning(
                    "record lexical leg exceeded collector deadline: timeout_ms=%d",
                    fts_timeout)

        # R3 (#1542) D4: merge the private lists in FIXED order (fts, vector,
        # structural) — as_completed yields in COMPLETION order, so the merge
        # must not follow it. Timed-out strategies get their self-recorded
        # timeout entry here (fixed order too); a cancelled-but-running
        # worker's late append to its PRIVATE list cannot land in the trace.
        if trace_active and leg_trace is not None:
            for strategy_name in ("fts", "vector", "structural"):
                if strategy_name in timed_out:
                    if strategy_name == "fts" and pg_text is not None:
                        if record_entries:
                            leg_trace.extend(record_entries)
                        else:
                            leg_trace.append(_trace_entry(
                                "fts", ran=True, degraded=True, reason="record_text_declined",
                                count=0, declined=True, provenance="record_lexical",
                                residency=getattr(pg_text, "residency_reason", None),
                                residency_source=getattr(pg_text, "residency_source", None),
                                residency_declaration_read=getattr(pg_text, "residency_declaration_read", None),
                                error_type="TimeoutError", detail=f"collector deadline after {fts_timeout}ms"))
                    leg_trace.append(_trace_entry(
                        strategy_name, ran=True, degraded=True,
                        reason="timeout", count=0))
                    continue
                entries = private.get(strategy_name)
                if entries:
                    leg_trace.extend(entries)

    # #4028: report which legs RAN but were emptied by the relevance floor.
    # The search surface uses this to avoid treating a floor-emptied vector
    # leg as a leg FAILURE and answering from the TF-IDF fallback (which
    # returns hits for any query — the very leak being fixed). Read from the
    # per-strategy PRIVATE traces, never the caller's shared list.
    #
    # ⛔ #10893: A LEG STILL RUNNING HERE WAS NEVER OBSERVED, so its private
    # trace is not a verdict. That is why ``unseen_legs`` was briefly a guard
    # and is now GONE: both failure arms seal every not-done future into
    # ``timed_out`` (:func:`_seal_uncollected`), so ``unseen_legs`` was always a
    # SUBSET of ``timed_out`` and could never change this loop — an inert guard
    # whose comment claimed it caught something.
    #
    # What THIS skip does (pre-existing, unchanged): a leg that appended
    # ``BELOW_RELEVANCE_FLOOR`` privately and was then DISCARDED must not be
    # reported floored — a discarded leg is not a verdict.
    #
    # What it does NOT do, contrary to an earlier draft of this comment: it does
    # not keep the search surface off the #4028 TF-IDF fallback. A sealed leg is
    # ABSENT from ``floored_legs`` exactly as an unsealed one is, and the search
    # surface fires the fallback on absence (``sdk``: ``if "vector" in
    # _floored_legs`` → answer; otherwise fallback). Telling "unknown" from "not
    # floored" would need a third channel this function does not have.
    #
    # The seal's actual value is #8450's TRACE entry: a sealed leg is recorded
    # ``reason="timeout"``, which is not one of ``_ANSWERED_REASONS``, so
    # ``truncation.lost_leg_owners`` counts it LOST and the read is not published
    # as ``exact``. Absence could never prove that ("Key ABSENCE cannot prove
    # that", ``truncation.py``), which is the harm the seal closes.
    if floored_legs is not None:
        for strategy_name in ("fts", "vector", "structural"):
            if strategy_name in timed_out:
                # A leg the collector discarded as TIMED OUT is not a floor
                # verdict, however its worker finished later (#4028 review P2).
                continue
            if any(e.get("leg") == strategy_name
                   and e.get("reason") == BELOW_RELEVANCE_FLOOR
                   for e in private.get(strategy_name, [])):
                floored_legs.add(strategy_name)

    # #2952: return the legs in FIXED strategy order (fts, vector, structural).
    # ``results`` above is populated inside ``as_completed`` — i.e. in thread
    # COMPLETION order — so the same leg contents could reach the fusion (and
    # every other consumer of this mapping) in a different order run to run.
    # Downstream RRF then inherited that order as its tie-break. Fixed order
    # makes the returned mapping a pure function of the leg contents (the trace
    # merge above already uses this order for the same reason).
    return {
        name: results[name]
        for name in ("fts", "vector", "structural")
        if name in results
    }


# ── EP annotation ────────────────────────────────────────────────────────────

# Variance threshold above which a claim's posterior is considered contested
# (legacy fallback when n.ep_conflict is absent). Must match TortoiseEP.get_contested_claims.
CONTESTED_VARIANCE_THRESHOLD = 0.04
# Opposing-evidence conflict threshold (ONTOLOGY v3.47 P16): when n.ep_conflict
# is present from Tilted-Beta EP, contested iff ep_conflict >= 0.5.
CONTESTED_CONFLICT_THRESHOLD = 0.5

# Driver-level timeout for decoration queries (ms). The decoration runs OUTSIDE
# the per-strategy circuit breakers (those guard degradation_chain); a server-side
# kill per query bounds a hung FalkorDB's impact on search latency (#1353 review).
_DECORATION_TIMEOUT_MS = 200


#: A value that is a CALENDAR DATE with NO time-of-day component, optionally
#: followed by a timezone offset — the shape ``_created_sort_key`` must ANCHOR
#: rather than let ``fromisoformat`` resolve in the reader's zone (#3982).
#:
#: The offset belongs INSIDE the anchored pattern. The pattern must match the
#: WHOLE string (``\Z``, not ``$``), because an unanchored date alternative is
#: free to match only its own extent: against ``"2026-W24-05:00"`` the
#: week-with-day alternative matches ``"2026-W24-0"``, which would leave
#: ``"5:00"`` — not an offset — and the value would go unanchored. ``\Z`` and
#: not ``$``: ``$`` also matches immediately BEFORE a trailing newline, so
#: ``"2026-06-10\n"`` would be accepted as a date-only value and anchored,
#: laundering a malformed stored value into a valid instant where it used to
#: fall through to the unparseable bucket.
#:
#: Reachability: the caller's gate is ``s[0].isdigit() and len(s) >= 10 and
#: ("-" in s or "T" in s or "/" in s)``, so every DASHED date of 10+
#: characters arrives (bare or with any offset, either sign), a COMPACT form
#: arrives when it bears a negative offset or a ``T``, a bare compact date
#: never arrives, and the ingest producer's ``2023/05/20 (Sat) 02:21`` arrives
#: by its ``/`` (#11646 — before that it bucketed LAST as unparseable, which is
#: why ``validity._names_an_instant`` read the producer's dates as naming no
#: instant).
#:
#: ⛔ THE PRODUCER'S SHAPE NAMES A ZONE-LESS INSTANT, SO ITS KEY IS
#: HOST-DEPENDENT — and that is a recorded residual, not a bug to paper over
#: here. #3982 deliberately leaves a zone-less date-TIME NAIVE (it defers to
#: ``datetime.timestamp()``), so the float this arm returns resolves in the
#: reader's zone. Measured on one stored pair:
#:
#:     TZ=UTC                 k('2023/05/20 (Sat) 02:21') -> (0, 1684549260.0)
#:     TZ=America/Los_Angeles k(…same…)                      -> (0, 1684574460.0)
#:     TZ=Asia/Kolkata        k(…same…)                      -> (0, 1684529460.0)
#:
#: which makes consumers of this key answer DIFFERENTLY per host. The key
#: itself is host-dependent for the value above, and the guards order with it,
#: so which hosts disagree is decided by where the pair's separation falls
#: against their two OFFSETS — for a MIXED pair (one bound zone-less, one
#: stated) the end closed is the ACCEPTING host's offset (``O_low < S <= O_high``
#: for a producer-as-START, ``O_low <= S < O_high`` for a producer-as-END; the
#: full rule is ``commit_schema.validate_validity_window``'s). The distance alone
#: decides nothing: refusal is ``reader_offset < (naive - other)`` when the naive
#: value is the START (the sign INVERTS for an END). When BOTH bounds are naive
#: ONE host reads both, so the reader's offset CANCELS and every host agrees —
#: except where the pair straddles an OFFSET TRANSITION on that host (a DST
#: change OR a permanent standard-offset change) that leaves ONE bound in a
#: nonexistent hour AND reads the OTHER at the POST-transition offset (a
#: WALL-INVERTED pair whose END is in the gap, or a non-inverted pair whose START
#: is in it and whose END is after it). A gap bound is read at the PRE-transition
#: offset, so a non-inverted END pair and a WALL-INVERTED START pair read BOTH at
#: that same offset and cannot move. Given different offsets the verdict moves per
#: ORIENTATION, because only the non-existent bound is shifted: as the END, a
#: WALL-INVERTED pair flips at ``separation <= shift`` (the shift un-inverts it
#: into a well-formed window of length ``shift - separation``, zero-length exactly
#: at equality; at 60 min, 20/30/60 min flip, 61 does not), while a NON-inverted END
#: pair never flips — BOTH bounds land on the SAME pre-transition offset, so the
#: gap host reads the same separation-long window as any other host. As the START
#: with the other bound AFTER the transition the flip needs ``separation <
#: shift``, since at exactly the shift the GAP host reads a zero-length window
#: while a transition-free host reads a shift-long one and both accept (measured:
#: 20 and 59 min flip, 60 min agrees); a WALL-INVERTED START pair never flips,
#: for the same offset reason.
#: The US spring-forward pair is REFUSED at UTC and ACCEPTED at
#: ``America/Los_Angeles``, and ``Asia/Pyongyang``'s PERMANENT +08:30 → +09:00
#: change does the same with no DST at all. Separately, two hosts 1h apart
#: disagree about a pair 13h30 apart, while a pair 20h apart answers the same on
#: every host. That affects not only ``sdk.supersede_point``'s inversion guard
#: (inverted on UTC and ``America/Los_Angeles``, not inverted on
#: ``Asia/Kolkata``), but also ``commit_schema.validate_validity_window`` (the
#: write door reached by ``create_point`` / ``update_point`` /
#: ``invalidate_point`` / ``retract_point`` / ``mining._temporal_wire``) and
#: audit check 8 (``inverted_validity_window``), which order with this same
#: measure. Before #11646 those values bucketed ``(1, text)``, so the guards were
#: skipped — i.e. this exposure is NEW, and it is the #3982 divergence reaching
#: WRITE and AUDIT paths.
#: Reversing #3982 is a recorded decision and is NOT the fix; giving the
#: producer's shape its own deterministic anchor instead is the SEPARATE
#: decision recorded on #11646 (deterministic without touching #3982's dashed
#: date-TIME reading, at the cost of a slash-vs-dashed asymmetry), and is not a
#: reopen. Until either is decided the guards' host dependence is recorded here
#: and on that issue rather than silently relied on.
#:
#: ``YYYY-DDD`` (ordinal) is absent deliberately: the stdlib cannot parse it
#: (``date.fromisoformat("2026-161")`` raises), so such values are unparseable
#: either way and an alternative for them would be dead.
_DATE_ONLY_RE = re.compile(
    r"^(?P<date>"
    r"\d{4}-W\d{2}-\d"       # ISO week date, dashed, with day
    r"|\d{4}-W\d{2}"         # ISO week date, dashed, week only
    r"|\d{4}W\d{2}\d"        # ISO week date, compact, with day
    r"|\d{4}W\d{2}"          # ISO week date, compact, week only
    r"|\d{4}-\d{2}-\d{2}"    # calendar date
    r"|\d{8}"                # calendar date, compact
    r")"
    r"(?P<off>[+-][0-9]{2}(?::?[0-9]{2})?(?::?[0-9]{2})?)?"
    r"\Z"
)


def _created_sort_key(value):
    """Sortable key for createdAt values — safe across mixed formats.

    The codebase writes ISO-8601 strings (projection), the ingest producer's
    ``2023/05/20 (Sat) 02:21``, AND numeric epoch (RedisGraph `timestamp()` in
    seeded corpora) — a graph can hold all three. Comparing them directly
    raises TypeError in py3. ISO-shaped strings are parsed to epoch so
    mixed-format graphs compare by REAL instant (not format); unparseable
    values bucket last, deterministically.

    #11646: the producer's shape is parsed by ``tortoise.calendar_date`` (ONE
    grammar, never a fourth local copy). An epoch spelled as a STRING stays in
    the unparseable bucket — that is the #9202 ruling, not an oversight: the
    bucket is what makes a present-but-un-orderable window end ``END_UNKNOWN``.

    Numeric epochs are accepted only inside validity's authored epoch-seconds
    span (#10478): ``nan``/``inf`` and out-of-span numbers bucket as
    ``(1, str(value))`` so they cannot order as absurd far-future instants or
    return an unorderable ``(0, nan)``.
    """
    if isinstance(value, (int, float)):
        if _numeric_bound_names_an_instant(value):
            return (0, float(value))
        return (1, str(value))
    s = str(value or "")
    # #11735: a stated-but-impossible offset (``+00:99``, ``+00:00:60``) is
    # refused BEFORE the stdlib parse, which would otherwise NORMALISE the
    # out-of-range field into a real offset and fabricate an instant.
    if s and _offset_is_impossible(s):
        return (1, s)
    if s and s[0].isdigit() and len(s) >= 10 and (
            "-" in s or "T" in s or "/" in s):
        if "/" in s:
            instant = _calendar_datetime(s)
            if instant is not None:
                # ⛔ INSIDE the guard: ``.timestamp()`` raises ValueError for a
                # naive instant outside the platform's range — ``0001/01/01``,
                # and on a +05:30 host even ``9999/12/31 23:59`` — and this
                # measure is reached UNGUARDED from ``_recency_factors``,
                # ``support.sort``, ``validity._names_an_instant`` and
                # ``read_caller_end`` (which would then emit a raw ValueError
                # instead of its #9202 refusal, host-dependently). The dashed
                # path below was safe only by accident: it sits inside the try.
                # Unrepresentable → the unparseable bucket, as documented.
                try:
                    return (0, instant.timestamp())
                except (ValueError, OverflowError, OSError):
                    pass
        try:
            from datetime import date, datetime
            iso = s.replace("Z", "+00:00")
            # #3982: a DATE-ONLY value carries no offset, and
            # ``datetime.fromisoformat`` returns a NAIVE datetime whose
            # ``.timestamp()`` reads it in the READER'S LOCAL ZONE — so the
            # instant a stored fact occupies, and therefore whether a query
            # finds it, depended on the machine doing the asking. Anchoring is
            # not a preference; it is settled normatively. ECMA-262 §21.4.3.2
            # (the ECMAScript standard, ``Date.parse``): "When the UTC offset
            # representation is absent, date-only forms are interpreted as a
            # UTC time and date-time forms are interpreted as a local time."
            # So a date-only value is pinned to UTC midnight below, while a
            # date-TIME with no offset keeps the LOCAL reading the same clause
            # prescribes. W3C XML Schema 1.1 corroborates from the other side:
            # a zone-less value is not one moment (a calendar day spans up to
            # 52 hours), so it must be anchored, not resolved against the
            # reader.
            #
            # Scope: this aligns DATE-ONLY with the repo's #153 rule ("no zone
            # given means UTC") and deliberately does NOT extend it to a
            # zone-less date-TIME, which stays local. The two therefore DISAGREE
            # for the same nominal string: this primitive reads
            # "2024-01-01T00:00:00" locally, while
            # ``source_credibility._parse_timestamp`` reads it as UTC (pinned by
            # tests/test_event_provenance.py::test_recency_timezone_naive_ingested_at).
            # That divergence is OPEN, recorded here so it is visible at the
            # primitive rather than rediscovered from a surprising ordering.
            #
            # An offset suffix needs an explicit time component. Python 3.11+
            # accepts ANY character as the date/time separator, so
            # ``fromisoformat("2026-06-10+05:00")`` reads the offset's digits
            # as a TIME-OF-DAY and returns ``2026-06-10 05:00:00`` with
            # ``tzinfo=None`` — never applying the offset. A date-only value is
            # therefore normalised to an explicit midnight (the stated offset
            # if it has one, UTC if not) before parsing.
            if _m := _DATE_ONLY_RE.match(iso):
                # Rebuild through ``date`` so every alternative (dashed,
                # compact, week) is anchored the same way: a stated offset
                # wins, a bare date means UTC midnight. Going through ``date``
                # rather than string surgery is what lets a WEEK date be
                # handled at all — a time cannot simply be appended to it.
                iso = (
                    date.fromisoformat(_m.group("date")).isoformat()
                    + "T00:00:00"
                    + (_m.group("off") or "+00:00")
                )
            return (0, datetime.fromisoformat(iso).timestamp())
        except ValueError:
            pass
    return (1, s)


def _recency_factors(entries: list[tuple[str, Any]]) -> dict[str, float]:
    """Rank-based recency factor per id, newest→1.0, oldest→0.0.

    R5 (#1544): the date-weight primitive fed into ``rrf_fusion``'s
    ``recency_weights``. Reuses ``_created_sort_key`` (ISO + epoch
    mixed-format safe, #1353). Undated/unparseable ids get 0.0 (no boost).
    Ties on the same date sort by id for determinism and share the highest
    factor in their rank group.

    Rank-based (not age-based) so it is format-agnostic and immune to
    out-of-range ages; with <2 dated entries there is no spread and every
    factor stays 0.0 (nothing to weight).
    """
    dated = [(pid, k) for pid, d in entries
             if (k := _created_sort_key(d))[0] == 0]  # parseable dates only
    factors: dict[str, float] = {pid: 0.0 for pid, _ in entries}
    if len(dated) < 2:
        return factors
    # Descending date order: index 0 = newest → highest factor (1.0),
    # last = oldest → 0.0 (the rank-based percentile, newest-first). Docs
    # on the SAME date form a rank group and SHARE the group's highest
    # factor (deterministic tie-break — same date ⇒ same recency).
    ordered = sorted(dated, key=lambda t: (t[1], isinstance(t[0], int), t[0]), reverse=True)
    n = len(ordered)
    i = 0
    while i < n:
        j = i
        while j + 1 < n and ordered[j + 1][1] == ordered[i][1]:
            j += 1
        factor = (n - 1 - i) / (n - 1)
        for pid, _k in ordered[i:j + 1]:
            factors[pid] = factor
        i = j + 1
    return factors


def ep_pair_stored_cypher(alias: str) -> str:
    """Cypher twin of :func:`ep_pair_stored` (#11702).

    Both coalesced operands present — the condition under which a VARIANCE is
    a posterior statistic rather than an artifact of the `coalesce(…, 1.0)`
    defaults. Used wherever a read must decide the WIDTH inside Cypher (an
    ordering or a class-selection predicate) so the query and the Python
    assembly cannot disagree about which claims carry a width."""
    return (f"(coalesce({alias}.posterior_alpha, {alias}.ep_alpha) "
            f"IS NOT NULL AND coalesce({alias}.posterior_beta, "
            f"{alias}.ep_beta) IS NOT NULL)")


def ep_pair_stored(*, posterior_alpha=None, posterior_beta=None,
                   ep_alpha=None, ep_beta=None) -> bool:
    """True when BOTH operands of the α/β PAIR are persisted (#11702).

    The companion of :func:`ep_has_belief_cypher` for the WIDTH of the
    posterior rather than its MEAN. Every read coalesces the operands to `1.0`
    so a variance can be computed at all, and that default fabricates a width
    when the pair is not stored: a HALF pair (β only, or α only) and a
    never-measured claim both came out at the Beta(1,1) MAXIMUM `1/12`, so a
    block that said ``confidence_mean: null, ep_state: "absent"`` said
    ``variance: 0.083, contested: true`` in the next field — "there is no
    belief here, and it is maximally uncertain", which is the same
    two-answers-for-one-claim defect this issue removes one level up. The
    volunteer then surfaced "read the counterargument" for a claim with zero
    counterarguments.

    A stored ``(0, 0)`` pair IS stored by this rule but is ABSENT by the
    presence rule, and ``_beta_variance``'s own ``s <= 0`` guard answers `0.0`
    — so both rules agree that nothing is claimed.

    ONE definition, imported by `why`, `annotate_ep_batch` and all three
    rankers: a second spelling of "the pair is stored" is how the surfaces
    drifted apart in the first place."""
    return ((posterior_alpha is not None or ep_alpha is not None)
            and (posterior_beta is not None or ep_beta is not None))


#: The sum range in which `αβ/((α+β)²(α+β+1))` is representable as a double.
#: Above it the CUBE overflows to `inf`, and FalkorDB then evaluates the query's
#: own formula as `NaN` — while `_beta_variance` (which guards the denominator)
#: answers `0.0`. Measured (cycle 15): a `(1e200, 1e200)` claim rendered
#: `var: nan` and sorted FIRST on `analyze.most_uncertain`, ahead of a genuine
#: Beta(1,1) `1/12`, and with two such rows the whole list came back de-sorted,
#: because FalkorDB's comparator is not total over NaN.
#:
#: The FLOOR is set by the NUMERATOR, not the denominator (cycle 16): the
#: denominator `s²(s+1)` only stops being representable near `s ≈ 1.5e-162`,
#: but `αβ` underflows for equal operands at `s ≈ 3e-154`, and once it does the
#: formula answers `0.0` for a pair whose true variance is the Beta MAXIMUM
#: `0.25` — "fabricated certainty", the failure class this issue removes.
#: Cycle 15 shipped `1e-100`, ~54 orders too tight, so a stored
#: `(1e-150, 1e-150)` pair — true variance 0.25, computable — was published as
#: `variance: 0.0, contested: false` and excluded from every uncertainty scan
#: (measured). The boundary is `αβ` NORMAL, i.e. `αβ ≥ 2.2e-308`, and with
#: `αβ ≤ s²/4` the equal-operand pair reaches it at `s = 2·√2.2e-308 ≈ 3e-154`:
#: the floor sits just BELOW that, so every pair whose width a double can carry
#: at full precision is admitted, and a shape it refuses has an untrustworthy
#: numerator (measured: `(1e-166, 1e-166)` computes `2.5e-333`, which is 0.0 in
#: a double). The ceiling `1e102` keeps `s² · (s+1) ≤ 1e306`, inside the
#: `1.8e308` range.
VARIANCE_SUM_MIN = 1e-154
VARIANCE_SUM_MAX = 1e102


def beta_variance_sum_bound(threshold: float) -> float:
    """#14192 — the largest ``α+β`` a pair can have and still exceed ``threshold``.

    THE ARITHMETIC. With ``s = α+β`` and ``α, β ≥ 0``, ``αβ ≤ s²/4``, so

        variance = (αβ/s²)/(s+1) ≤ (1/4)/(s+1)

    — the maximum is attained at ``α = β = s/2``. Therefore

        variance > threshold  ⟹  1/(4(s+1)) > threshold  ⟹  s < 1/(4·threshold) − 1

    at ``threshold = CONTESTED_VARIANCE_THRESHOLD = 0.04`` that is ``s < 5.25``.

    ⛔ WHAT THIS IS FOR, AND WHY IT IS SAFE. It is a NECESSARY condition, never
    a sufficient one: it can only reject a pair whose variance is provably not
    above the threshold, so adding it in front of ``beta_variance_cypher(…) >
    $contested_threshold`` cannot change a result set — it only spares the
    division, the ~11.7k-char coercion ``CASE`` that division carries (the name
    the ``⛔ ONE EMISSION, NOT TWO`` note beside the crit read gives it) and
    ``_beta_variance``'s band, on the rows that were always going to be rejected.
    ⛔ BUT THE GUARD IS NOT FREE, AND IT DOES NOT SPARE ALL OF THE COERCION. Its
    operands are the SAME ``numeric_operand_cypher`` expressions the division
    uses, so coercion is evaluated INSIDE the guard too, on every candidate row
    that REACHES it — not on every candidate row: the guard is the third ``AND``ed
    conjunct inside the contested ``OR`` arm, so a row failing the presence checks
    ahead of it, or matched by the NAND/terminal alternatives, never evaluates it.
    Measured on the emitted predicate: **8** coercion ``CASE WHEN`` before
    ``$contested_sum_bound`` against **73** between it and
    ``$contested_threshold`` (72 coercion + the division's own selector) — a
    rejected row pays 8 coercion ``CASE``s to skip 72. That 8 is the guard's own
    price, and
    it is stated here because an earlier cut of this paragraph called the guard a
    pure saving without saying so. ⛔ A CAVEAT ON THE SAVING, NOT A DENIAL OF IT:
    an earlier cut of this very PR replaced the true clause "spares … the
    coercion ``CASE``" with "NOT the coercion ``CASE``", which the same
    measurement refutes: the guard spares **72 of the predicate's 80 coercion
    ``CASE WHEN``** (the 8 above + the 72 below), i.e. 90% of the coercion and
    72 of the 73 ``CASE WHEN`` it spares. ⛔ The share is stated as the fraction
    of the COERCION spared (72 of 80), never as the fraction of the spared slice
    that is coercion (72 of 73 — 98.6%, a different number); net of the 8 it pays,
    a rejected row still skips 64 coercion ``CASE``s.
    ⛔ NO MILLISECOND FIGURE AND NO ROW COUNT IS
    QUOTED HERE. The shipped artifacts measure the WHOLE function and its
    isolated A/B (``docs/evidence/14192-read-wave/``), never this query alone,
    and the rule that directory now carries is per-figure, not global: a figure
    that is not a cell of one of its JSONs says at the point it appears where it
    came from. An earlier cut of this docstring said "~160 ms to ~58 ms
    with the row set BYTE-IDENTICAL (79 rows both ways)"; neither number nor
    that row count appears in any committed artifact, so both are WITHDRAWN
    rather than restated. The property that IS pinned is the one that makes the
    result set immovable: the guard can only REJECT, never ADMIT
    (``tests/test_14192_beta_variance_sum_bound.py``), and the closest admitted
    pair to the bound survives end-to-end
    (``tests/test_relationships_bounded.py::
    test_contested_peer_at_the_sum_bound_always_survives``).

    It is a bound on the SUM, not on either operand, because the formula's
    only denominator-free quantity is the sum. The Python twin is
    ``tests/test_14192_beta_variance_sum_bound.py``, which sweeps the grid and
    asserts the invariant this function's comment claims.

    ⛔ EXACT UP TO ONE ULP AT THE BOUNDARY, and that is stated rather than
    papered over. The bound is exact in real arithmetic; the query's division is
    IEEE double. A pair landing within ~2e-15 ABOVE ``s = 5.25`` with
    ``alpha ≈ beta`` is the single point where the guard could reject a row
    whose float division still rounds above the threshold. It cannot arise from
    a stored belief — ``s = 5.25`` means a fractional Beta count, and the
    operands this read sees are counts persisted as 1.0-defaulted columns — and
    the direction it would fail in is one peer's omission from a decoration,
    never a false claim. Recorded here because "provably cannot change a result
    set" would otherwise be an unqualified claim about a float computation.
    """
    if threshold <= 0.0:
        # A threshold at or below zero admits everything, so no finite bound
        # exists. Answer infinity rather than a number that would prune rows
        # the caller asked for.
        return float("inf")
    return 0.25 / threshold - 1.0


def beta_variance_gt_cypher(
    alpha_operand: str,
    beta_operand: str,
    *,
    threshold_param: str = "$contested_threshold",
    bound_param: str = "$contested_sum_bound",
) -> str:
    """#14192 — Cypher: `width > threshold`, PRUNED by the sum bound. ONE owner.

    Emits both halves from this one function so a future change to the width
    formula, its band, or its operand coercion cannot update the comparison and
    leave the pruning predicate stale — the twin-drift class #11702 paid for
    twice in this file. The bound and the comparison are generated from the
    SAME operand expressions and the SAME ``numeric_operand_cypher`` coercion,
    so they cannot disagree about what ``s`` is.

    ``bound_param`` is supplied by the caller (``beta_variance_sum_bound``), not
    baked in, because the threshold is the caller's: a caller with a different
    threshold gets a correctly-scaled guard with no edit here.

    ⛔ IT IS A NECESSARY CONDITION AND NOTHING MORE. A row it rejects was going
    to be rejected by ``width > threshold`` anyway; a row it admits still has to
    clear the division. So the result set is unchanged and only the arithmetic
    is spared. ⛔ No multiplier is claimed: the shipped artifacts measure the
    FUNCTION, not this query, so this guard's own share is not separately
    committed (``docs/evidence/14192-read-wave/``). An earlier cut said
    "measured at ~3x"; that figure is in no artifact and is WITHDRAWN.
    """
    a = numeric_operand_cypher(alpha_operand)
    b = numeric_operand_cypher(beta_operand)
    return (f"(({a} + {b}) < {bound_param} "
            f" AND {beta_variance_cypher(alpha_operand, beta_operand)} "
            f"     > {threshold_param})")


def beta_variance_cypher(alpha_operand: str, beta_operand: str) -> str:
    """Cypher twin of :func:`_beta_variance` — `0.0` where it is not computable.

    It carries EVERY guard its Python owner has, in the same order: a NEGATIVE
    operand is not a Beta count (α=3, β=-1 would otherwise answer the
    "variance" -0.25 — measured, and the width rule excludes that shape from
    the scans, so a surface that computes the width WITHOUT the rule must not
    disagree with it), and the SUM must lie inside the band where
    `s * s * (s + 1)` is representable (`_beta_variance` guards that
    denominator; `isfinite` does not exist in FalkorDB, so the band is the same
    condition written once). Every surface that RANKS on a width must use this
    — the formula inlined in a template makes the ordering depend on NaN.
    """
    a = numeric_operand_cypher(alpha_operand)
    b = numeric_operand_cypher(beta_operand)
    s_sum = f"({a} + {b})"
    # #11702 cycle 19: `{a} IS NULL` is a guard, not an afterthought. An
    # UNREADABLE operand (`update_point(posterior_alpha="abc")`, or a stored
    # Boolean) makes every comparison in this CASE NULL, and a NULL WHEN arm
    # does not match — so the query fell through to the arithmetic, which is
    # NULL too, and the expression answered NULL where its docstring and its
    # Python twin both promise `0.0`. Measured: `most_uncertain` rendered
    # `var: None`, `_format_uncertain` raised TypeError on `{None:.4f}`, and
    # `analyze()`'s blanket handler turned the whole answer into
    # "Formatting error: …".
    return (f"CASE WHEN {a} IS NULL OR {b} IS NULL "
            f"     OR {a} < 0 OR {b} < 0 "
            f"     OR {s_sum} <= 0 OR {s_sum} < {VARIANCE_SUM_MIN!r} "
            f"     OR {s_sum} > {VARIANCE_SUM_MAX!r} THEN 0.0 "
            f"     ELSE ({a} * {b}) / ({s_sum} * {s_sum} * ({s_sum} + 1)) END")


def ep_width_cypher(alias: str) -> str:
    """Cypher: this node carries a USABLE WIDTH (variance) — the composite rule.

    ``ep_pair_stored_cypher`` is only half of it, and using half of it is how a
    variance scan admitted shapes that cannot have a variance:

    * a MIRROR-only claim (a real served belief with no stored operands) —
      the ``coalesce(…, 1.0)`` defaults then produce the Beta(1,1) MAXIMUM
      ``1/12``, so the least-known claim wins a "how uncertain are we" answer;
    * a HALF pair (α only or β only) — the missing operand is INVENTED as 1.0,
      which is the fabricated width #11702 exists to remove (measured: an
      α-only claim reported ``variance 0.0889, contested True`` on
      ``ep.get_contested_claims`` while ``annotate_ep_batch`` said
      ``absent / 0.0 / contested False`` for the same node);
    * a NEGATIVE operand (β is a pseudo-count) — ``α=3, β=-1`` gives a
      negative "variance" every threshold consumer reads as certain;
    * a zero-total ``(0, 0)`` — absent by the presence rule, and ``v > t``
      would list it at ``0/0``.

    ONE definition, imported by ``ep.get_contested_claims``,
    ``sdk._review_prune`` and the ``analyze`` templates, so a variance scan and
    the ``ep`` block cannot disagree about which claims have a width.
    """
    a = numeric_operand_cypher(
        f"coalesce({alias}.posterior_alpha, {alias}.ep_alpha)")
    b = numeric_operand_cypher(
        f"coalesce({alias}.posterior_beta, {alias}.ep_beta)")
    # …and the sum must be inside the band where the formula is REPRESENTABLE
    # (`VARIANCE_SUM_MIN … VARIANCE_SUM_MAX`), not merely finite: `s * s * (s+1)`
    # overflows a double past `s ≈ 5.6e102` and `αβ` underflows below
    # `s ≈ 3e-154`, and both make the formula answer a number that is not the
    # variance (`NaN`, or `0.0` for a maximally-wide pair) while
    # `_beta_variance` answers 0.0. The earlier form of this guard bounded `s`
    # at `1e308` — ~1e154 too loose on the overflow side and with no lower bound
    # at all — so `(1e200, 1e200)` and `(1e-200, 0)` passed it and then won the
    # uncertainty ranking with `var: nan` (measured). A width that cannot be
    # COMPUTED is not a width; the admissibility rule and the formula now share
    # one band, so they cannot disagree about which claims have one.
    # #11702 cycle 19: the operands must be READABLE, not merely stored —
    # `coalesce(<operand>, 0.0)` collapsed "unreadable" into "zero", so a
    # stored `("abc", 2.0)` pair was ADMITTED by this rule while
    # `beta_variance_cypher` answered NULL for it. `most_uncertain` then put
    # that claim FIRST — ahead of a genuine Beta(1,1) 1/12 — with a NULL width,
    # which is the inversion (and the exception) cycle 15 declared fixed, one
    # level down. `IS NOT NULL` is the honest test: a shape whose operands
    # cannot be read has no width.
    return (f"({ep_pair_stored_cypher(alias)} "
            f"AND {a} IS NOT NULL AND {b} IS NOT NULL "
            f"AND {a} >= 0 AND {b} >= 0 "
            f"AND ({a} + {b}) >= {VARIANCE_SUM_MIN!r} "
            f"AND ({a} + {b}) <= {VARIANCE_SUM_MAX!r})")


def ep_variance_admissible_cypher(alias: str) -> str:
    """Cypher: may this node be LISTED by a graph-wide variance SCAN?

    The scan rule, which is NOT the same question as :func:`ep_width_cypher`'s
    ("does this node carry a stored width"). A whole-graph "where are we least
    certain" report has a deliberate #169 arm: a claim with **no persisted
    belief at all** IS the least certain thing in the graph, so it lists at the
    Beta(1,1) prior's `1/12` maximum. That is a statement about a zero
    information prior, not a fabricated posterior, and it is pinned by
    ``test_3276_has_ep_measured.py::test_unmeasured_live_claim_still_listed``.

    What must NOT list is every shape where the coalesce default FABRICATES a
    width for something that already carries a belief or a malformed pair:

    * a HALF pair (α only / β only) — the missing operand is invented as 1.0,
      so an α-only claim reported `variance 0.0889, contested True` while the
      `ep` block said `absent / 0.0 / False` for the same node (measured);
    * a MIRROR-only claim — a served belief with no operands, reported at the
      maximum `1/12` instead of "there is nothing to compute a width from";
    * a NEGATIVE operand — a negative "variance" every threshold reads as
      certain;
    * a zero-total `(0, 0)` pair — 0/0, and absent by the presence rule.

    So: admissible = the strict width, OR (neither operand stored AND no
    mirror). ONE definition, used by ``ep.get_contested_claims`` and the
    PR-prune scan.
    """
    a = numeric_operand_cypher(
        f"coalesce({alias}.posterior_alpha, {alias}.ep_alpha)")
    b = numeric_operand_cypher(
        f"coalesce({alias}.posterior_beta, {alias}.ep_beta)")
    # #11702 cycle 24: the mirror arm is the BANDED read — the same one
    # `ep_has_belief_cypher` uses. Unbanded, a legacy `confidence="0x1p4"`
    # answered `ep_has_belief_cypher=False` (not a belief) AND
    # `ep_variance_admissible=False` (there IS something to measure a width on),
    # two presence answers for one claim.
    no_operands = (f"({a} IS NULL AND {b} IS NULL AND "
                   f"{belief_mirror_cypher(f'{alias}.confidence')} IS NULL)")
    return f"({ep_width_cypher(alias)} OR {no_operands})"


def belief_mean_cypher(alpha_operand: str, beta_operand: str, *,
                       degenerate: str = "null") -> str:
    """Cypher twin of :func:`_beta_mean` for two RAW column expressions.

    Returns a ``CASE`` expression, because three things the Python owner
    guards must be guarded in the query too:

    * INTEGER division — FalkorDB's ``/`` truncates on int operands, so an
      int-stored pair (``update_point(posterior_alpha=9, posterior_beta=1)``)
      answered ``0.00`` beside an ``ep`` block of ``0.90``;
    * an OVERFLOWING sum (``1e308 + 1e308`` is ``inf``) — ``α/inf == 0.0``,
      i.e. maximum disbelief for a symmetric pair. Answered by the
      overflow-free identity ``1/(1 + β/α)``, exactly as ``_beta_mean`` does;
    * a degenerate sum (``0``, negative, ``NaN``) — the caller's
      ``degenerate`` rendering (``"null"`` where an absent belief must stay
      null, a literal where the surface must still answer something).
    """
    a = numeric_operand_cypher(alpha_operand)
    b = numeric_operand_cypher(beta_operand)
    s_sum = f"({a} + {b})"
    # The overflow arm applies ONLY when the identity is defined (`α > 0`).
    # Keying the whole branch on the sum alone made `(0, 1.7e308)` — a stored
    # pair the presence rule accepts, sum finite but > 1e308 — fall into the
    # `ELSE degenerate` arm and render `null` beside `ep_state: "measured"`,
    # while `_beta_mean` answers `0.0` for the same pair. With `α > 0` folded
    # into the condition that pair takes the ordinary division, which is what
    # the Python owner computes.
    return (f"CASE WHEN {s_sum} > 1e308 AND {a} > 0 "
            f"THEN 1.0 / (1.0 + {b} / {a}) "
            f"     WHEN {s_sum} > 0 THEN {a} / {s_sum} "
            f"     ELSE {degenerate} END")


def _beta_variance(alpha: float, beta: float) -> float:
    """Variance of the Beta(α, β) posterior: αβ/((α+β)²(α+β+1)).

    Max is 1/12 ≈ 0.0833 at α=β=1 (uninformative prior). Same formula as
    TortoiseEP.get_contested_claims.
    """
    # #11702 cycle 11: a NEGATIVE operand is not a Beta count. `α=3, β=-1`
    # passed every guard below (s = 2 > 0, denom finite) and returned a
    # negative "variance" (-0.25) that every threshold consumer read as a real,
    # maximally-certain number — reachable through the unvalidated
    # `update_point`/`set_point_baseline` arguments.
    if not (math.isfinite(alpha) and math.isfinite(beta)) \
            or alpha < 0 or beta < 0:
        return 0.0
    s = alpha + beta
    # A sum that is not finite is not a usable pair either: an overflowing sum
    # gives a denominator of inf (0.0/0.0-free but meaningless), and a NaN alpha
    # would put a NaN variance on the wire (`json.dumps` emits a bare `NaN`
    # token). Report "no variance" instead of a bogus or unwritable number.
    if not math.isfinite(s) or s <= 0:
        return 0.0
    # #11702 cycle 15: the same BAND `ep_width_cypher` / `beta_variance_cypher`
    # apply, so "the predicate admits this claim" and "the formula computes a
    # value" are one condition. Outside the band the cube underflows to `0.0`
    # or overflows to `inf`, and the query's own copy of the formula answers
    # `NaN` where this returns `0.0` — the two disagreed on `(1e200, 1e200)`
    # and `(1e-200, 0)` for exactly that reason.
    if s < VARIANCE_SUM_MIN or s > VARIANCE_SUM_MAX:
        return 0.0
    denom = s * s * (s + 1)
    # Underflow case: a subnormal pair (e.g. α=β=1e-200) makes `s*s` and
    # `α*β` both 0.0 → 0.0/0.0 raised ZeroDivisionError out of the batch
    # decoration, discarding every assembled point (the #8504 failure shape,
    # one line under the site this change repairs).
    if denom == 0.0 or not math.isfinite(denom):
        return 0.0
    return (alpha * beta) / denom


def _beta_mean(alpha: float, beta: float) -> float:
    """Mean of the Beta(α, β) belief: α/(α+β) — the issue #2206 contract
    resolution for a point's confidence.

    Same guard as TortoiseEP.compute_confidence / why._mean: degenerate
    (0,0) params fall back to the neutral Beta(1,1) mean 0.5 instead of
    ZeroDivisionError.
    """
    s = alpha + beta
    # `isfinite` as well as `> 0`: an overflowing sum (+inf) would otherwise
    # yield α/inf == 0.0 — a wrong belief (maximum disbelief) rather than the
    # value the pair actually describes.
    #
    # #11702 cycle 13: a non-finite sum is NOT "no information". For an
    # overflowing pair the true mean is still well defined (α = β = 1e308 is
    # 0.5, and 1.7e308/1e307 is 0.944), so answer it by the overflow-free
    # identity `1/(1 + β/α)` instead of the neutral 0.5 this used to return —
    # which was itself a wrong belief, just a less alarming one. Only a pair
    # that is genuinely unusable (α <= 0, β < 0 — a mean of 0 or below) falls
    # back to neutral.
    if not math.isfinite(s):
        if math.isfinite(alpha) and alpha > 0 and math.isfinite(beta) \
                and beta >= 0:
            return 1.0 / (1.0 + beta / alpha)
        return 0.5
    return alpha / s if s > 0 else 0.5


_POINT_IDENTITY = "[id(n), n.status, n.outdated, n.isClosed, n.pipelineSlot, n.claimClass]"


def _point_signal_return(columns: str, snapshots: dict[str, tuple] | None) -> str:
    """Pack a search page into one row before RESULTSET_SIZE can clip siblings."""
    if not snapshots:
        return "RETURN " + columns
    return ("RETURN count(n), collect([" + columns + ", "
            f"{_POINT_IDENTITY}, "
            "n.content, n.pointKind])")


def _selected_point_rows(rows: list, snapshots: dict[str, tuple] | None) -> list:
    if not snapshots:
        return rows
    # A missing aggregate is a failed read. An empty batch proves absence.
    ((count, batch),) = rows
    if not isinstance(batch, list) or len(batch) != count:
        raise ValueError("Incomplete Point signal lookup")
    # Include the body and lifecycle in case the physical node ID was reused.
    return [row for row in batch
            if row[0] not in snapshots or tuple(row[-3:]) == snapshots[row[0]]]


def _decoration_return(columns: str, snapshots: dict[str, tuple] | None) -> str:
    # A Point can have many edges. Return its identity and body once,
    # then unfold only the selected physical node's decorations.
    if not snapshots:
        return "RETURN " + columns
    return (f"WITH n, collect([{columns}]) AS decorations "
            + _point_signal_return("n.id, decorations", snapshots))


def _decoration_rows(rows: list, snapshots: dict[str, tuple] | None) -> list:
    if not snapshots:
        return rows
    return [row for group in _selected_point_rows(rows, snapshots) for row in group[1]]


def annotate_ep_batch(
    graph,
    point_ids: list[str],
    *,
    snapshots: dict[str, tuple] | None = None,
    visible_ids: set[str] | frozenset[str] | None = None,
) -> dict[str, EpBreakdown]:
    """Fetch EP confidence breakdown for a batch of Point IDs.

    #7927 KNOWN DIVERGENCE, deliberate: this read is ``:Point``-anchored (the
    id anchor below AND the evidence reads), while ``ep.get_contested_claims``
    and the rankers now sweep the four epistemic labels (#7813). A MEASURED
    :Subject/:Object/:Event belief is therefore reported there and reads as
    having NO EP state here. Its only search call site additionally gates on
    ``entity_type == "point"``. Widening it is a separate read surface outside
    #7927's six surfaces — do not "harmonize" it by analogy; decide first
    which surface an entity's belief belongs on.

    Single Cypher query — NOT N+1. Returns EpBreakdown per Point ID.

    Issue #2206 contract — ``EpBreakdown.confidence_mean`` is THE point's
    confidence and agrees with ``recall`` for the same point (both read the same
    `EpBreakdown`): it is the readable ``n.confidence`` MIRROR's value when
    there is one (R1 leads), else the belief mean α/(α+β) of the persisted
    posterior (posterior_alpha/beta) when EP has run on the claim, else the
    persisted prior mean (ep_alpha/beta), else ``None`` (#11702 — the third
    state of that contract, named by ``ep_state``; it used to be the neutral
    Beta(1,1) mean 0.5). ⛔ It does NOT agree with ``get_confidence`` on every
    shape, and the two divergences are stated on :class:`EpBreakdown`: that
    reader never reads the mirror, and it reads the COALESCED operands with a
    per-operand `1.0` default where R1 rejects the stored pair. It is
    NOT the structural edge-ratio impl/(impl+nand) that this field used to
    carry — that quantity lives on in ``evidence`` (impl_count/nand_count/
    total) and ``contention`` (the NAND fraction), which are legitimately
    different from a belief.

    Points with no EP data (no posterior_alpha AND no ep_alpha AND no
    ``n.confidence`` mirror) get has_ep=False + **confidence_mean=None** +
    ``ep_state='absent'`` (#11702). This read used to answer the neutral
    Beta(1,1) mean 0.5 there, which made "we have not computed this" and "a
    measured symmetric coin flip (α=β)" the same number — indistinguishable
    at every threshold and every ordering. The rule that replaced it is
    `docs/architecture/SEARCH-ARCHITECTURE.md` §6.3: absent state is ``null``
    with ``ep_state: "absent"``, never 0.5. A claim that DOES carry a
    persisted belief keeps its number: a computed posterior of 0.5 still
    reads 0.5 — the distinction is presence, not value. contention is computed
    from EDGES, not from the belief: `0.0` means `nand_count == 0` — no
    IMPL/NAND edges at all, ONLY IMPL edges (that IS a real `0/N` fraction), or
    an ID this read did not MATCH; it never means "no belief".
    variance/contested are computed from the PERSISTED posterior
    (posterior_alpha/beta, falling back to ep_alpha/beta priors) (posterior
    stability), not from edge ratios.

    #2490 has_ep overload: TERMINAL claims (status in the terminal vocab or
    the legacy outdated=true flag) are gated to has_ep=False + contested=False
    even when EP actually measured them (their posterior decays to vacuity at
    the terminalizing write). has_ep therefore no longer strictly means "EP
    ran" — for a terminal claim it means "not serving its frozen/dead
    posterior to include-terminal surfaces". Consumers (topic disputed-pair
    gate, volunteer, mcp) must not read terminal=unmeasured.
    """
    if not point_ids:
        return {}

    vis = resolve_visible_ids(visible_ids)
    if vis is not None:
        query_ids = [pid for pid in point_ids if pid in vis]
        if not query_ids:
            return {}
        vis_impl_counts, vis_nand_counts, hidden_claim_ids = (
            visible_point_evidence_counts(graph, query_ids, vis)
        )
    else:
        query_ids = point_ids
        vis_impl_counts = None
        vis_nand_counts = None
        hidden_claim_ids = set()

    try:
        cypher = (
            "MATCH (n:Point) "
            "WHERE n.id IN $ids "
            # #6871: `impl_count` is an INCOMING EVIDENCE count, and an
            # operator's typed edges are its input set — idx 0 is the
            # operator's SOURCE, idx >= 1 its targets. IMPL pairs are ALWAYS
            # source -> target (`ep.py::_update_nary_factor` takes the
            # `input_ids[0]` arm unconditionally for IMPL), so an idx=0 edge is
            # the operator's own input and never evidence pointing AT it.
            # Unguarded, a source with nothing supporting it reported
            # impl_count=1 and a diluted `contention` (nand/(impl+nand)) on the
            # wire. So the ONE edge excluded is the operator's input: idx = 0 ON
            # an operator. Everything else counts, including an operator-less
            # direct edge — `create_direct_edge` writes it with NO `idx`, so it
            # can never carry a role and is evidence by definition.
            #
            # `c.is_operator IS NULL` is NOT the same as "not an operator": the
            # canonical identity is `bool(is_operator or op_type)`
            # (graph-scripts/backfill_is_operator.py, which stamps exactly that
            # legacy class), and five sites match
            # `(is_operator = true OR op_type IS NOT NULL)`. Treating a NULL on
            # a legacy operator as operator-less fails OPEN — its idx=0 edge
            # counts again for its own source, the very symptom being fixed.
            #
            # ⛔ NAND is deliberately NOT guarded here: its pairs depend on the
            # operator's `direction` (`-` = no pairs, directed = source ->
            # targets, mutual — the `create_operator` DEFAULT — = all pairs),
            # which this count cannot express. Filed as its own root: #8460.
            "OPTIONAL MATCH (n)<-[r:IMPL]-(c:Point) "
            "WHERE NOT (coalesce(r.idx, -1) = 0 "
            "           AND (c.is_operator = true OR c.op_type IS NOT NULL)) "
            "WITH n, count(r) AS impl_count "
            "OPTIONAL MATCH (n)<-[r2:NAND]-(:Point) "
            "WITH n, impl_count, count(r2) AS nand_count "
            "WITH n, impl_count, nand_count, "
            "  CASE WHEN impl_count + nand_count > 0 "
            "    THEN toFloat(nand_count) / (impl_count + nand_count) "
            "    ELSE 0.0 "
            "  END AS contention, "
            "  coalesce(n.posterior_alpha, n.ep_alpha, 1.0) AS alpha, coalesce(n.posterior_beta, n.ep_beta, 1.0) AS beta, "
            # #3276: has_ep == a NON-BASELINE α persisted (not merely "a prior
            # exists") — and not proof of an EP pass, since a direct
            # `update_point` sets it too. baseline_set plumbs the prior-only
            # distinction to Python.
            f"  {ep_measured_cypher('n')} AS has_ep, "
            f"  {ep_baseline_cypher('n')} AS baseline_set "
        )
        columns = (
            "n.id, impl_count, nand_count, contention, alpha, beta, has_ep, "
            "n.status, coalesce(n.outdated, false), baseline_set, "
            # #11702: the RAW presence columns ride the tail (10/11/12) so the
            # state is derived from what is PERSISTED, not from the coalesced
            # 1.0 defaults above — `coalesce(n.posterior_alpha, …, 1.0)`
            # answers 0.5 for a claim that has no belief at all, which is
            # precisely the number this issue removes.
            "  n.posterior_alpha, n.ep_alpha, n.confidence, "
            # #11702 cycle 3: the β columns ride too, so the Python twin can
            # apply the SAME α+β <= 0 rule the Cypher predicate applies. Without
            # them `ep_state()` called a stored (0, 0) pair PRESENT while
            # `ep_has_belief_cypher` called it absent — the four-surface split
            # (0.5 / None / absent / nan) this class of bug kept reappearing as.
            "  n.posterior_beta, n.ep_beta, "
            # #14796: the POSITION axis rides the tail (15 = `isClosed`,
            # 16 = `pipelineSlot`) so the #2490 gate below hands
            # `is_terminal_status` every input it takes. Appended, never
            # inserted, so the documented 0..14 index map keeps its meaning
            # under the len guards that tolerate the pre-#14796 row shape.
            "  coalesce(n.isClosed, false), n.pipelineSlot, "
            # ONTOLOGY v3.47 P16: opposing-evidence conflict rides the tail
            # (index 17), appended so pre-v3.47 row shapes keep 0..16 intact.
            "  n.ep_conflict, n.ep_dirty, n.stale_unresolved "
        )
        cypher += _point_signal_return(columns, snapshots)
        rows = graph.query(cypher, params={"ids": query_ids}).result_set

        breakdowns: dict[str, EpBreakdown] = {}
        # #11702 cycle 16: ONE total coercion (`numeric_operand`), applied to the
        # MIRROR as well. Cycle 15 coerced the α/β columns only, so a LEGACY row
        # stored with a non-numeric mirror (a pre-guard `confidence="abc"`, or a
        # raw-Cypher write) still raised here — and the blanket
        # `except` below discarded the WHOLE BATCH, which reads as
        # "ep_state: absent" for every claim in the response, including measured
        # ones, and makes any belief floor (`min_confidence`) return nothing
        # (measured on `sdk.recall_state`).
        _f = numeric_operand

        for row in _selected_point_rows(rows, snapshots):
            pid, impl, nand, contention = row[0], int(row[1]), int(row[2]), float(row[3])
            if vis is not None and vis_impl_counts is not None and vis_nand_counts is not None:
                impl = vis_impl_counts.get(pid, 0)
                nand = vis_nand_counts.get(pid, 0)
                contention = float(nand) / (impl + nand) if (impl + nand) > 0 else 0.0
            alpha_num, beta_num = _f(row[4]), _f(row[5])
            alpha = alpha_num if alpha_num is not None else 1.0
            beta = beta_num if beta_num is not None else 1.0
            has_ep = row[6]
            # #2490: terminal claims never surface a frozen/decayed posterior
            # as measured EP — has_ep=False + contested=False (the columns
            # are fetched so the terminal state is read, not guessed; the len
            # guard tolerates doubles mirroring the pre-#2490 7-col shape).
            terminal = len(row) > 8 and is_terminal_status(
                row[7], bool(row[8]),
                is_closed=row[15] if len(row) > 15 else None,
                stage_slot=row[16] if len(row) > 16 else None)
            if terminal:
                has_ep = False
            # #3276: baseline_set rides the tail (index 9) so the pre-#3276
            # 7/9-col row shapes keep their index mapping under the len guard.
            baseline_set = bool(row[9]) if len(row) > 9 else False
            measured = bool(has_ep)
            # #11702: PRESENCE, derived from the RAW columns (10/11/12). A
            # test double that predates them asserts the numeric contract, so
            # its row carries a belief by construction — that fallback keeps
            # the doubles honest instead of silently marking them absent.
            if len(row) > 14:
                state = ep_state(posterior_alpha=row[10], ep_alpha=row[11],
                                 confidence=row[12], posterior_beta=row[13],
                                 ep_beta=row[14], baseline_set=baseline_set)
            else:
                state = (EP_STATE_MEASURED if measured
                         else EP_STATE_BASELINE)
            # #11702: the #2490 terminal gate applies to the STATE too, not
            # only to `measured` — a terminal claim's decayed posterior is a
            # persisted value that EP never measured in that form, so a
            # surface saying `measured` there tells a consumer an EP run
            # happened. Resolved through the shared fold so the rankers (which
            # read the same claim through a different query) cannot disagree.
            state = ep_state_resolve(state, measured=measured)
            # #11702: the VALUE follows the same precedence the rankers use
            # (`ranking._fetch_point_signals`): the `n.confidence` mirror
            # first (#2206's served belief), the α/β mean as the fallback for a
            # node the flush never reached. Keeping the two surfaces on one
            # precedence is the whole point — the same claim reporting 0.5 in
            # the `ep` block and 0.95 in the ranking was the mirror/αβ split
            # one level down. A row shape that predates the raw columns cannot
            # be absent (the state above already answered), so the α/β mean is
            # the honest answer there.
            # #11702 cycle 24: BANDED, like every other mirror read (#2206's
            # served belief is a probability). Unbanded here, a claim carrying
            # BOTH a legacy hex/out-of-range mirror and a stored α/β pair served
            # the mirror as `confidence_mean` (16.0) while `belief_value` and all
            # three rankers served the pair mean — the `ep`-block-vs-ranking
            # split this precedence exists to close, one level down.
            mirror = belief_mirror(row[12]) if len(row) > 12 else None
            if state == EP_STATE_ABSENT:
                value = None
            elif mirror is not None:
                value = round(mirror, 4)
            else:
                value = round(_beta_mean(alpha, beta), 4)
            total = impl + nand
            # #11702: the variance is only a POSTERIOR statistic when the PAIR
            # is stored (the coalesced 1.0 defaults otherwise answer the
            # maximum 1/12 — see `ep_pair_stored`). The raw β columns ride the
            # row (13/14) for exactly this.
            pair_stored = (
                ep_pair_stored(posterior_alpha=row[10], ep_alpha=row[11],
                               posterior_beta=row[13], ep_beta=row[14])
                if len(row) > 14 else True)
            # A non-numeric operand is not a computable width (cycle 15):
            # `_beta_variance` refuses a non-finite or negative input, and the
            # coerced 1.0 above would otherwise answer the Beta(1,1) maximum
            # for a claim whose "pair" is unreadable.
            variance = (_beta_variance(alpha, beta)
                        if (pair_stored and alpha_num is not None
                            and beta_num is not None) else 0.0)
            ep_conflict = _f(row[17]) if len(row) > 17 else None
            if ep_conflict is not None:
                is_contested = (
                    measured and state != EP_STATE_ABSENT
                    and ep_conflict >= CONTESTED_CONFLICT_THRESHOLD
                )
            else:
                is_contested = (
                    measured and state != EP_STATE_ABSENT
                    and pair_stored
                    and variance > CONTESTED_VARIANCE_THRESHOLD
                )
            if vis is not None and nand == 0:
                is_contested = False
            variance_out: float | None = (
                None if (vis is not None and pid in hidden_claim_ids)
                else round(variance, 6)
            )
            breakdowns[pid] = EpBreakdown(
                # #11702: `None` exactly when R1 yields no value — no READABLE
                # mirror, and no α/β pair this process can read as a belief (both
                # operands present, numeric, non-negative, summing to > 0). State
                # the RULE rather than a list of shapes: the list is what kept
                # going stale here. Never the neutral 0.5, which is what made
                # "no evidence" and "a measured coin flip" the same number.
                confidence_mean=value,
                ep_state=state,
                ep_dirty=bool(row[18]) if len(row) > 18 else False,
                stale_unresolved=bool(row[19]) if len(row) > 19 else False,
                evidence=EpEvidence(impl_count=impl, nand_count=nand, total=total),
                contention=contention,
                variance=variance_out,
                contested=is_contested,
                has_ep=measured,
                measured=measured,
                # prior-only: a declared #2199 baseline on a LIVE claim with
                # no EP measurement. A TERMINAL claim is neither measured nor
                # prior-only: a terminalising write leaves the #2490 decayed
                # posterior, and a BORN-terminal claim never had one (it reads
                # `absent` with no value), so the terminal gate above also
                # clears `baseline` — see the
                # EpBreakdown three-state note. And the flag follows the
                # RESOLVED state rather than `baseline_set` alone: a DECLARED but
                # DEGENERATE prior (`set_point_baseline(claim, 0, 0)`) reads
                # `absent` when nothing readable supplies a mean (0/0 has no mean
                # — #11702 cycle 30), and beside `absent` the flag must not claim
                # prior-only. ⛔ `baseline` does NOT promise the prior MEAN: R1
                # leads with the `n.confidence` mirror, so a declared baseline
                # that also carries one reads `baseline` with the MIRROR's value
                # (see R1/R3 above `ep_measured_cypher`).
                baseline=(baseline_set and not measured and not terminal
                          and state == EP_STATE_BASELINE),
            )

        # Fill in defaults for IDs that are not Point nodes (defaults match
        # the ABSENT contract: no belief ⇒ confidence_mean None, ep_state
        # 'absent', has_ep False — #11702; this used to report 0.5).
        for pid in query_ids:
            if pid not in breakdowns and not (snapshots and pid in snapshots):
                breakdowns[pid] = EpBreakdown(
                    confidence_mean=None,
                    ep_state=EP_STATE_ABSENT,
                    evidence=EpEvidence(impl_count=0, nand_count=0, total=0),
                    contention=0.0,
                )

        return breakdowns
    except Exception as e:
        logger.warning("EP batch annotation failed: %s", e)
        return {}


def get_relationships(
    graph,
    point_ids: list[str],
    *,
    visible_ids: set[str] | frozenset[str] | None = None,
) -> dict[str, list[dict]]:
    """Fetch the epistemic relationships of a batch of Point IDs.

    One id-anchored statement per epistemic label (NOT N+1 — the batch rides
    ``$ids``). Returns dict mapping point_id → list of relationship dicts with
    {predicate, mechanism, related_id, related_kind, related_content,
    direction, operator_id}.

    Points with no epistemic relationship get an empty list.

    Two LIMBS, and #6976 is the story of each being invisible in turn:

    * **operator-less DIRECT edges** (``sdk.create_direct_edge`` — ONTOLOGY
      v3.5 §8 calls plain IMPL/NAND connections direct edges, "NO operator
      node", and ``tortoise_list_batch`` reports them as ``direct_edge``). The
      read used to require an operator hop, so a graph written the way the
      ontology says plain connections ARE read as having no relationships at
      all — from BOTH endpoints. Leg 2 below is that half; a direct edge's own
      ``label`` becomes ``predicate`` and there is no operator to name
      (``operator_id`` is ``""``).
    * **operator-MEDIATED** relationships (the ``OperatorAdded`` shape): the
      point and its co-endpoints, reached through an operator node.

    **Every endpoint is an epistemic node, not necessarily a ``:Point``.**
    ONTOLOGY §5 / the #7813 owner ruling let a claim's endpoints carry any of
    the four labels (``:Point`` / ``:Subject`` / ``:Object`` / ``:Event``) —
    only an OPERATOR stays ``:Point`` — and the #8882 re-typing migration moves
    exactly those nodes onto their own layer. This read used to hard-code
    ``:Point`` on the anchor AND on the peer, so a hub whose edges run to
    re-typed nodes matched nothing, the seeds below were never filled, and
    ``sdk.expand_relationships`` returned the empty seed verbatim: a dense node
    read as isolated. The three predicates are therefore the sanctioned
    widening, not a loosening of WHAT is counted:

    * the ANCHOR is swept per label (``live.epistemic_label_queries``) rather
      than filtered in a WHERE, because the anchor is id-anchored and each
      label keeps its own ``(label, id)`` range index (#7853) — three of them
      do: ``:Point``/``:Subject``/``:Object`` carry an ``id`` RANGE index while
      ``:Event`` carries one on ``eventId`` only, so an Event addressed by
      ``id`` is an unindexed label scan under EITHER shape (``live.py``'s
      recorded #7853 caveat). The sweep is still the right shape; the cost of
      the ``:Event`` leg is the price of not reading that layer as isolated,
      and it is bounded by ``LIMIT``-free id-anchored use only when the batch
      is small — see R1 on #8996.
    * the PEER is widened by traversal (``live.epistemic_disjunction``) — it is
      reached from the operator, so no index applies — and its non-operator
      test admits an ABSENT ``is_operator`` (a ``:Object``/``:Event`` carries
      no such property; the ``= false`` spelling excluded every one of them).
      ``_is_claim`` is that non-operator test PLUS ``op_type IS NULL`` — the
      strict form ``sdk._operator_scope_clauses`` calls the CANONICAL
      non-operator predicate. A node carrying ``op_type`` is therefore an
      OPERATOR on both legs, and operator→operator is R4 on #8996, the same
      undecided question an operator anchor raises.
      The dedupe site diverges narrowly and deliberately:
      ``sdk._find_point_by_content`` documents a HYBRID that EXPLICITLY declares
      ``is_operator = false`` AND carries ``op_type`` (a shape nothing rejects on
      write) and keeps it a claim, because a dedupe must not drop a node it was
      asked about. An ABSENT ``is_operator`` hybrid is excluded by BOTH of those
      sites — that helper's second clause ``op_type IS NULL OR is_operator =
      false`` evaluates NULL there — so the two agree on that arm. The three
      sites therefore differ in three ways, and none of it is resolved here:
      this read admits NO hybrid, ``_find_point_by_content`` admits the
      explicit-false one, and ``_reachable_claim_count`` admits both.
    * the OPERATOR keeps its ``:Point`` label (ONTOLOGY §5 — a re-typing plan
      that moves an operator is refused) but is identified by
      ``is_operator = true OR op_type IS NOT NULL``, the #943 parity every other
      operator read uses, so an operator written without the flag is not
      invisible here alone.

    A node's own layer kind and text live under that layer's property
    (``pointKind``/``content`` for a Point, ``objectKind``/``name`` for an
    Object, …), so ``related_kind`` and ``related_content`` coalesce the four —
    otherwise the peers this widening admits come back with an empty kind and
    empty content, which is the same defect one layer down.

    Of the two limbs, the DIRECT-EDGE one is the reporter's (#6976's live repro
    is a ``direct_edge``); the non-``:Point`` endpoint limb is the latent one
    the earlier predicate-barrier fixes could not reach. The reporter's own
    ``INPUT × 209`` hub was not re-tested against their production graph — if it
    still reads empty, the candidate is a chain of single-endpoint operators
    (R4 on #8996), which is a decision about WHICH relation this read promises,
    not a further predicate.
    """
    if not point_ids:
        return {}

    vis = resolve_visible_ids(visible_ids)
    rels: dict[str, list[dict]] = {pid: [] for pid in point_ids}
    query_ids = (
        [pid for pid in point_ids if is_id_visible(pid, vis)]
        if vis is not None
        else point_ids
    )
    if not query_ids:
        return rels

    # #6976: `WITH n` is LOAD-BEARING, not style. On FalkorDB 6.x a `WHERE` on
    # `n.id IN $ids` followed by a plain MATCH that re-binds `n` (or carries a
    # relationship pattern) is planned as a WHOLE-GRAPH read — the rows come
    # back for FOREIGN points or with a NULL `n`, every one of them is dropped
    # by the `if pid in rels` guard below, and the caller reads a densely
    # connected node as isolated. Same barrier as the other id-anchored readers
    # in this tree (`tests/test_id_predicate_barrier_6976.py`, #7162).
    #
    # The operator predicate rides the SECOND WHERE (after both MATCHes) so no
    # WHERE here is followed by a MATCH that re-binds what it constrains — the
    # `WITH n` is the only barrier this shape needs (each UNION branch carries
    # its own `WITH n`, and a UNION boundary ends the scope anyway).
    #
    # #6976 has TWO limbs, and they are two legs of one statement:
    #
    #   leg 1 — OPERATOR-MEDIATED (the ``OperatorAdded`` shape): the point and
    #           its co-endpoints, reached through an operator node;
    #   leg 2 — OPERATOR-LESS DIRECT (``sdk.create_direct_edge``, ONTOLOGY v3.5
    #           §8: "plain IMPL/NAND connections are direct edges … NO operator
    #           node"). Leg 1 structurally requires an operator hop, so a graph
    #           written the way the ontology says plain connections ARE — the
    #           shape ``tortoise_list_batch`` reports as ``direct_edge`` — read
    #           as having NO relationships at all, from both endpoints.
    #
    # `_is_claim` is the STRICT "is a claim" predicate — the form
    # `sdk._operator_scope_clauses` calls CANONICAL, carried by
    # `_window_closure`'s direct-edge hop. The siblings differ, and none of it
    # is resolved here: `_reachable_claim_count` (its anchor scan AND its edged
    # scan) is lenient on BOTH arms, admitting an `op_type` node whether the
    # flag is explicitly false or ABSENT; `sdk._dedup_match_clauses` /
    # `_find_point_by_content` is lenient ONLY on the explicit-false hybrid —
    # its second clause `op_type IS NULL OR is_operator = false` evaluates NULL
    # for an ABSENT flag, so it agrees with this read on that arm (its docstring
    # says the same: the `op_type` disjunct "excludes LEGACY operators"). This
    # read takes the strict form because an operator is not a peer, and an
    # operator's own typed edge `(op)-[:IMPL]->(claim)` would otherwise be
    # reported as a relationship between claims.
    #
    # It is applied to THREE positions, and the third is a NARROWING, not a
    # refactor:
    #
    #   leg 1 `other`  — a co-endpoint of the operator must not itself be an
    #                    operator. Before this, leg 1 tested only the
    #                    `is_operator` half, so a peer carrying `op_type` with
    #                    `is_operator` absent/false — the HYBRID shape
    #                    `sdk._dedup_match_clauses` documents as real and
    #                    nothing refuses on write — was reported as a peer.
    #                    Operator→operator is a CHAIN of single-endpoint
    #                    operators, which is R4 on #8996, not a peer relation.
    #                    So this read takes the STRICT answer to "is a hybrid a
    #                    claim?" while `_find_point_by_content` takes the lenient
    #                    one for the EXPLICIT-false shape only (they agree on the
    #                    ABSENT-flag one); the divergence is deliberate (dedupe
    #                    must not drop a node it was asked about) and pinned per
    #                    leg in `tests/test_expand_relationships_6976.py`.
    #   leg 2 `other`  — the direct-edge peer half (above).
    #   leg 2 `n`      — the ANCHOR half, so what leg 2 reports really are
    #                    OPERATOR-LESS edges: otherwise, asked about an operator,
    #                    it would report that operator's own typed edge and
    #                    claim `operator_id: ''` for a relationship that has one
    #                    (the operator itself). An operator anchor is therefore
    #                    still the one shape this read does not express; it is
    #                    R4 on #8996, a decision about WHICH relation
    #                    `expand_relationships` promises.
    _is_claim = (
        "({a}.is_operator IS NULL OR {a}.is_operator = false) "
        "AND {a}.op_type IS NULL"
    )
    _related_kind = (
        "coalesce(other.pointKind, other.objectKind, other.subjectKind, "
        "         other.eventKind)"
    )
    template = (
        "MATCH (n:{label}) WHERE n.id IN $ids "
        "WITH n "
        "MATCH (n)-[r:IMPL|NAND|hasPart]-(op:Point) "
        "MATCH (op)-[r2:IMPL|NAND|hasPart]-(other) "
        "WHERE (op.is_operator = true OR op.op_type IS NOT NULL) "
        f"  AND {epistemic_disjunction('other')} "
        "  AND other.id <> n.id "
        f"  AND {_is_claim.format(a='other')} "
        "RETURN n.id, op.op_type AS mechanism, "
        "  coalesce(op.label, '') AS predicate, "
        "  op.id AS operator_id, other.id AS related_id, "
        f"  {_related_kind} AS related_kind, "
        "  coalesce(other.content, other.name) AS related_content, "
        "  r.idx AS n_idx, r2.idx AS other_idx "
        "UNION ALL "
        "MATCH (n:{label}) WHERE n.id IN $ids "
        "WITH n "
        "MATCH (n)-[d:IMPL|NAND]-(other) "
        f"WHERE {epistemic_disjunction('other')} "
        "  AND other.id <> n.id "
        f"  AND {_is_claim.format(a='other')} "
        f"  AND {_is_claim.format(a='n')} "
        "RETURN n.id, type(d) AS mechanism, "
        "  coalesce(d.label, '') AS predicate, "
        "  '' AS operator_id, other.id AS related_id, "
        f"  {_related_kind} AS related_kind, "
        "  coalesce(other.content, other.name) AS related_content, "
        "  CASE WHEN startNode(d).id = n.id THEN 0 ELSE 1 END AS n_idx, "
        "  0 AS other_idx"
    )

    try:
        rows: list = []
        # A MULTI-labelled anchor (`:Point:Object`) IS returned once per
        # matching label — `dream.py` records it ("the per-label sweep returns
        # a multi-labelled node once per matching label"). Both legs project
        # label-independent columns, so such an anchor's rows are identical and
        # `seen` collapses them: the set is load-bearing, not belt-and-braces
        # for a misbehaving mock.
        #
        # The key is TOTAL: `mechanism`/`predicate` are graph-authored free-form
        # properties (`op.op_type`, `*.label`), so a replayed-JSONL diagnostic
        # can make them lists, and an unhashable key raises straight into the
        # `except` below — emptying the WHOLE batch (#6971's failure-reads-as-
        # emptiness class, on the read path #6976 exists for). Non-scalars are
        # rendered with `repr` rather than skipped: the row still counts.
        seen: set[tuple] = set()
        for cypher in epistemic_label_queries(template):
            try:
                batch = graph.query(
                    cypher, params={"ids": query_ids}).result_set
            except Exception:
                # ONE label raising must not discard the rows the others
                # returned. The sweep exists to WIDEN the read, so it is
                # monotone: a leg that fails can only fail to add. (Labelling
                # the failure instead of swallowing it is R1 on #8996.)
                logger.warning(
                    "Relationship query failed for one epistemic label — "
                    "the other labels' rows are kept", exc_info=True)
                continue
            for row in batch:
                key = tuple(
                    v if isinstance(v, (str, int, float, type(None))) else repr(v)
                    for v in (row[0], row[1], row[2], row[3], row[4],
                              row[7] if len(row) > 7 else None,
                              row[8] if len(row) > 8 else None))
                if key in seen:
                    continue
                seen.add(key)
                rows.append(row)

        ops_with_hidden: set[str] = set()
        if vis is not None and rows:
            op_ids = sorted({str(row[3]) for row in rows if row[3]})
            if op_ids:
                try:
                    ops_with_hidden, _ = operator_visible_endpoints(
                        graph, op_ids, vis,
                    )
                except Exception:
                    ops_with_hidden = set(op_ids)

        for row in rows:
            pid = row[0]
            mechanism = row[1] or "IMPL"
            predicate = row[2]
            operator_id = row[3]
            related_id = row[4]
            if vis is not None and (
                not is_id_visible(pid, vis)
                or not is_id_visible(related_id, vis)
                or (operator_id and str(operator_id) in ops_with_hidden)
            ):
                continue
            related_kind = row[5] or ""
            related_content = row[6] or ""
            if not isinstance(related_content, str):
                # A replayed-JSONL diagnostic can leave a non-string here — the
                # same class the dedupe key above is made total for. FalkorDB
                # stores a NUMBER as a property (arrays slice fine; a map is
                # refused on write), and `42[:200]` raises TypeError. That is
                # WORSE than the key's failure, not equal to it: the key raises
                # during collection (nothing appended yet → an empty answer),
                # but this raises during PROCESSING, so the rows before it are
                # kept and every row after it is lost — for every point in the
                # batch. A silent PARTIAL read, which reads as "this peer has no
                # relationship" rather than as a failure (#6971's class, in its
                # harder shape). Render it; do not drop the row.
                related_content = str(related_content)
            n_idx = row[7] if len(row) > 7 else None
            other_idx = row[8] if len(row) > 8 else None  # noqa: F841

            # Determine direction: idx=0 = source, idx>0 = target.
            # Our point is source → relationship is outgoing.
            # Our point is target + other is source → relationship is incoming.
            if n_idx is not None and n_idx == 0:  # noqa: SIM108
                direction = "outgoing"
            else:
                direction = "incoming"

            rel_entry = {
                "predicate": predicate if predicate else "",
                "mechanism": mechanism,
                "related_id": related_id,
                "related_kind": related_kind,
                "related_content": related_content[:200] if related_content else "",
                "direction": direction,
                "operator_id": operator_id,
            }
            if pid in rels:
                rels[pid].append(rel_entry)
    except Exception:
        logger.warning("Relationship query failed", exc_info=True)

    return rels


#: #6971 — the fail-loud reason a search hit's ``relationships`` list is empty
#: because the DECORATION FAILED, not because the point is sparse.
#:
#: ``get_relationships_bounded`` seeds ``{pid: []}`` for every requested point
#: and fills it afterwards. Before #6971 the ``except Exception`` returned that
#: seed untouched, so a caller could not tell "this point has no IMPL/NAND
#: edges" from "the decoration query raised" — a silent wrong answer
#: (contradicting the point's own ``ep.evidence`` counts in the same payload),
#: with only a ``logger.warning`` below the API surface. Decoration stays
#: default-on and MUST NOT break retrieval (D1), so the failure is not raised —
#: it is LABELLED, and the label rides the wire additively.
RELATIONSHIPS_UNAVAILABLE = (
    "the bounded relationship decoration query raised, so 'relationships' is "
    "empty because the edges could not be read — NOT because this point has "
    "none. Retrieval is otherwise intact. The failure and its traceback were "
    "logged; re-read the point (or inspect the graph) to recover the "
    "decoration."
)


class RelationshipDecoration(dict):
    """``{point_id: [entry, …]}`` plus the decoration's own health (#6971).

    A plain ``dict`` to every existing consumer — equality, ``.get``,
    ``set(out)``, iteration and ``values()`` are unchanged, so the one
    production caller (the SDK search assembly) and the 25 test call sites in
    ``tests/test_relationships_bounded.py`` need no rewriting. The one addition is
    ``decoration_error``: ``""`` on success, and ``"<ExcType>: <message>"``
    when the query body raised. This is what makes ``get_relationships_bounded``
    distinguishable from an empty result without changing its return CONTRACT
    (a mapping of requested id → entries), which is why a typed mapping was
    chosen over re-raising: decoration is default-on (D1) and must never turn
    a search into a failure, and it must never leave the caller guessing.

    ``decoration_error`` is a CLASS attribute default, so a caller can read it
    unconditionally (``getattr(rels, "decoration_error", "")`` also tolerates
    a plain ``dict`` from a stand-in/monkeypatch, e.g. tests).
    """

    decoration_error: str = ""


#: #14192 / #16596 — how many members a ``_ReadWave`` can be handed.
#:
#: ``get_relationships_bounded`` submits up to SIX independent reads
#: (``corrects``, ``mitigations``, ``crit``, ``support``, ``family``, plus
#: ``op_vis`` when caller visibility is active under #16596), so the pool is
#: sized to exactly that ceiling: one worker per member, with threads created
#: lazily (unfiltered calls submit 5 and only spawn 5 workers; visibility-scoped
#: calls submit 6 without queueing ``op_vis`` behind the pool). The number is a
#: module constant rather than a constructor default so the width is a stated
#: fact a reader can check against the submit sites, and so the ceiling
#: arithmetic is written down: the MCP surface dispatches sync tool bodies on
#: anyio's default 40-token limiter, so the worst case here is 40 concurrent
#: searches × 6 = 240 wave threads (200 unfiltered), each alive only for its
#: own ``_DECORATION_TIMEOUT_MS`` (200 ms) at most.
_READ_WAVE_WIDTH = 6


class _InlineMember:
    """#14192 — a pool member's role, run on the CALLER's thread when no worker
    can be had. Minimal duck-type of ``concurrent.futures.Future`` for the one
    method ``_ReadWave.result`` uses.

    It exists so a thread-exhausted host degrades to the PRE-change behaviour
    (the read runs on the caller's thread, where every ContextVar the graph
    handle reads is already bound) instead of losing the read. Lazy on purpose:
    ``submit`` must not block on the read it just failed to schedule, and the
    consuming thread already blocks at ``result()``.
    """

    __slots__ = ("_done", "_exc", "_thunk", "_value")

    def __init__(self, thunk) -> None:
        self._thunk = thunk
        self._done = False
        self._value = None
        self._exc: BaseException | None = None

    def result(self):
        if not self._done:
            self._done = True
            try:
                self._value = self._thunk()
            except BaseException as exc:  # re-raised below, never swallowed
                self._exc = exc
        if self._exc is not None:
            raise self._exc
        return self._value


class _ReadWave:
    """#14192 — independent graph reads, dispatched together, consumed later.

    THE SHAPE. ``submit(name, thunk)`` starts the thunk on a worker
    IMMEDIATELY and returns; ``result(name)`` blocks on it. A caller submits
    every read it can already name, and only then consumes them — so N reads
    whose costs are independent cost ``max(read)`` instead of ``sum(read)``.
    That is the property this issue is about: *"Recall latency is determined by
    the slowest parallel branch rather than the sum of all branches"*
    (``docs/architecture/SCALING-ROADMAP.md`` §2.5, Hindsight).

    ⛔ NO BUDGET LIVES HERE, AND NONE MOVES. Every member keeps the per-read
    timeout it already passes to ``graph.query`` (``_DECORATION_TIMEOUT_MS``
    for the bounded-relationship reads). This class cannot extend, shorten or
    pool a deadline, so #3834's wait budget is untouched: the read buys its
    latency by SCHEDULING, never by patience, and a slow member stays bounded
    by the read that owns it.

    ⛔ EVERY MEMBER IS METERED, AND THAT IS NOT OPTIONAL. ContextVars do not
    cross a thread boundary, so a worker that simply calls ``graph.query`` runs
    with ``graph_ops._ACTIVE`` unset and the capture's counter would silently
    miss every read the wave performs. That is not hypothetical — it is the
    exact regression ``graph_ops.bind_metering_context`` documents for
    ``degradation_chain``'s legs, so ``submit`` binds it before handing the thunk
    to the pool and no future member can forget it. It is identity when nothing
    is armed, so the non-capture path is unchanged. MEASURED on a stub graph
    with the choke point's shape: six ``graph.query`` calls,
    ``counter.total == 6`` with the binder and ``== 1`` without it, pinned by
    ``tests/test_14192_beta_variance_sum_bound.py::
    test_every_wave_read_is_visible_to_the_capture_counter``. It is NOT
    ``tests/test_capture_graph_ops.py``: an earlier cut of this sentence
    pointed there, and that file contains no wave at all -- it pins the
    generic binder for one worker op (``0 -> 1``).

    ⛔ ONE BINDER, DELIBERATELY. ``_retrieval_metering.bind_worker_context`` is
    NOT bound here: that tally accounts the retrieval LEGS
    (``run_fts_query``/``run_vector_query``/``run_structural_query``) and these
    are post-fusion decoration graph ops, so binding it would attribute
    decoration to a figure whose meaning is "the retrieval arms" (#2952). An
    earlier cut of this docstring said ``submit`` binds "BOTH context wrappers
    (the same pair the legs get)" — it never did, and the paragraph below has
    said the opposite in the same breath since the review that narrowed the
    scope.

    ⛔ FAILURES SURFACE WHERE THEY USED TO. ``result()`` re-raises the worker's
    exception in the CONSUMING thread, so a caller's existing ``try/except``
    around the read still sees it and the degradation contract (#2952/#6971)
    does not move: a raise still resets the whole decoration and labels it.

    ⛔ A MEMBER THAT CANNOT BE STARTED RUNS ON THE CALLER'S THREAD.
    ``submit`` never raises: a scheduling failure (``RuntimeError: can't start
    new thread`` on a thread-exhausted host) hands the member to an
    ``_InlineMember``, so it executes where every ContextVar the graph handle
    reads is already bound — the PRE-change behaviour, restored. ⛔ It is
    deliberately NOT dropped: a dropped member is an empty read that the batch
    cannot distinguish from "this point has no relationships", so a claim with a
    disputed NAND / contested peer would render as undisputed and #6971's marker
    would not fire (the batch is labelled only when something RAISES).

    ⛔ WHICH ContextVars A WORKER INHERITS IS A STATED LIST, because this is the
    seam a future member will read: the worker gets the TWO METERING vars
    (``graph_ops._ACTIVE``/``_PHASE``) via ``bind_metering_context`` and NOTHING
    ELSE — not ``_CACHE_WRITE_AUTHORIZED`` (§17.1), not
    ``_TOLERATE_ALTERED_NUMBERS``, not the stage timeline. That is sound only
    because every member is a READ statement; a member that issued a write would
    be measured as an undeclared cache write (or refused once the handle guard is
    armed) while the caller's identical write was allowed. If a write-classified
    member is ever needed here, bind those vars too or run it inline — do not
    assume this comment covers it.

    ⛔ THE ORDER OF A MEMBER'S OWN ROWS IS UNCHANGED — each query still returns
    its own result set, so a re-schedule can reorder WORK, never ROWS, and the
    fused ranking cannot be affected by it (``rrf_fusion`` is rank-based).

    ⛔ THE WIDTH IS SIZED TO THE WAVE, AND IS A STATED NUMBER. Six members is
    the ceiling ``get_relationships_bounded`` can submit (five unfiltered plus
    ``op_vis`` when caller visibility is active, #16596), so the pool is six
    threads wide (workers spawn lazily on submit, so unfiltered calls spawn
    only five and never hold idle extras), and the executor is per call, which
    is the same shape this module's other concurrent read
    (``degradation_chain``, ``max_workers=3``) already uses. It is NON-daemon
    and per-call, so an abandoned member is bounded by its own
    ``_DECORATION_TIMEOUT_MS`` (200 ms) rather than by the process's exit join.
    """

    __slots__ = ("_futures", "_max_workers", "_pool")

    def __init__(self, max_workers: int = _READ_WAVE_WIDTH) -> None:
        self._pool = None
        self._max_workers = max_workers
        self._futures: dict[str, object] = {}

    def submit(self, name: str, thunk) -> None:
        """Start ``thunk`` now. Returns immediately; never raises.

        The metering binder is applied HERE, at the one seam, rather than at
        each wave call site — see the class docstring for why a member
        that ran unbound would be a silent measurement defect.
        """
        if self._pool is None:
            import concurrent.futures
            self._pool = concurrent.futures.ThreadPoolExecutor(
                max_workers=self._max_workers,
                thread_name_prefix="read-wave")
        # ⛔ A NEW thread does not inherit ContextVars (CPython), and the choke
        # point every graph access passes through — ``_GuardedGraph.query`` →
        # ``graph_ops.record_graph_op`` — reads ``_ACTIVE`` out of one. Submitting
        # the RAW thunk put five of this function's six reads on an unbound
        # worker, so they vanished from the capture's counter: MEASURED on a stub
        # graph, six ``graph.query`` calls and ``counter.total == 1``, with the
        # other five dropped SILENTLY (``record_graph_op`` is a no-op when
        # ``_ACTIVE`` is unset, so nothing logged the gap — the failure mode is a
        # quietly low count in a figure this repo prices from). ``degradation_chain``
        # binds its legs the same way for the same reason (its #4489 note); this is
        # the same class of defect, one wave later. ``bind_metering_context``
        # returns the thunk UNWRAPPED when no capture is active, so the common
        # non-capture path pays one ContextVar read. ⛔ The RETRIEVAL tally is
        # deliberately NOT bound here: it accounts the retrieval LEGS
        # (``run_fts_query``/``run_vector_query``/…), and these are decoration
        # graph ops, not legs — binding it would attribute post-fusion
        # decoration to a figure that means "the retrieval arms" (#2952).
        metered = bind_metering_context(thunk)
        try:
            self._futures[name] = self._pool.submit(metered)
        except Exception:  # a scheduler failure is not the read's to raise
            # ``ThreadPoolExecutor.submit`` starts a thread, and a host that
            # refuses one (thread/FD exhaustion) raises here. ⛔ THE MEMBER IS
            # NOT DROPPED — it runs INLINE on the caller's thread, which is
            # exactly what happened before this class existed and is the only
            # honest answer: these are READS the caller's own thread is
            # perfectly able to perform. Dropping it would return a
            # complete-looking decoration with the cap-exempt critical classes
            # (NAND / terminal / contested peers, D3/D4) silently missing, and
            # #6971's marker would not fire, because the batch was never
            # labelled — a disputed claim rendering as undisputed. A read that
            # RAISES inline re-raises through ``result()`` like any other, so
            # the caller's handler still resets and labels the batch.
            logger.warning(
                "read wave could not start member %r — running it inline on "
                "the caller's thread", name, exc_info=True)
            self._futures[name] = _InlineMember(thunk)

    def result(self, name: str):
        """Block on ``name`` and return its value (``[]`` if never submitted).

        An ABSENT member is an empty read, not an error: the call sites submit
        conditionally (``if op_ids:``), and a caller must not have to
        distinguish "the guard was false" from "the read answered nothing".
        """
        fut = self._futures.get(name)
        return [] if fut is None else fut.result()

    def close(self) -> None:
        """Release the pool without joining a member still in flight.

        ``wait=False`` on purpose: this runs on BOTH the success and the
        failure path, and a caller that is abandoning a read must not pay the
        latency of the reads it is abandoning — on the failure path the
        function's blanket handler is already resetting the batch, so joining
        would add up to ``_DECORATION_TIMEOUT_MS`` to a read that has already
        failed. Members that have not started are cancelled.

        ⛔ This WAS deliberately different from ``degradation_chain``, which
        used to JOIN its workers on exit through the executor's ``__exit__``.
        Since #10893 that function declines the join for exactly the futures it
        has abandoned, so both now share one rule: a caller that abandons a read
        does not pay for it. The two still differ in their failure paths: a leg
        wave's straggler is part of the answer being assembled, while these five
        reads have already been abandoned here — which is why this one also
        passes ``cancel_futures=True``.
        """
        pool = self._pool
        self._pool = None
        if pool is not None:
            pool.shutdown(wait=False, cancel_futures=True)


def get_relationships_bounded(
    graph,
    point_ids: list[str],
    per_point_cap: int = 10,
    global_budget: int = 140,
    raw_cap: int = 3000,
    per_op_cap: int = 10,
    expand_top_k: int = 14,
    *,
    snapshots: dict[str, tuple] | None = None,
    visible_ids: set[str] | frozenset[str] | None = None,
) -> dict[str, list[dict]]:
    """Bounded, state-centric relationship decoration (#1353, D1-D14).

    Replaces the unbounded 2-hop fan-out at the search-decoration call site:
    the old query re-expanded every operator's full neighborhood PER RESULT
    POINT (n_results × operator-degree → ~122K dicts dense @ limit=100).
    This decouples the hops and dedupes operators across result points:

      Q1a   point → its operator edges (bounded by point degree)
      Q1b   CORRECTS edges in/out (supersede structure, direct point→point)
      Q2b   mitigations per operator (ids also exclude mitigation points from Q2)
      Q2    endpoints per operator (deduped), NAND-first, raw-capped
      Q2f   per-operator family counts (family_size)

    Class-aware cap: NAND edges, contested peers, superseded/retracted peers,
    mitigated_by and CORRECTS are ALWAYS kept — exempt from the per-point cap
    AND the global budget. The per-point cap (default 10) and global budget
    (default 140) govern the deduped IMPL support-mass only; exhaustion
    degrades tail results to structure counts (no peer lists).

    Peer EP state is derived IN-QUERY from coalesced posterior/ep alpha+beta
    (annotate_ep_batch parity — never NULL α/β, never a second annotation
    pass over thousands of peers). confidence = posterior mean α/(α+β);
    variance = _beta_variance; contested = has_ep AND variance > threshold.

    Entries keep the legacy keys (predicate, mechanism, operator_id,
    related_id, related_kind, direction) and add role, peer, family_size,
    op_created_at. related_content is intentionally ABSENT in the list view
    (D5 — full content via expand_relationships, D14).

    Contested coverage: contested peers are computed EXACTLY in Q2-crit — the
    in-Cypher variance on the coalesced persisted α/β (same formula as
    `_beta_variance`/TortoiseEP), so contested is cap-exempt with no sampling.
    NAND, terminal-status, mitigated and CORRECTS classes are always complete.

    get_relationships() keeps the D12 intent below — it is UNBOUNDED (no
    per-point cap, no global budget, no `expand_top_k`), because
    topic_summarization needs full NAND completeness for disputed-pair
    detection. #6976 widened its SELECTION (epistemic-label endpoints and
    operator-less direct edges, see its own docstring) without bounding it — so
    the D12 property holds, and now over more of the graph than it did: a direct
    `NAND` edge is a disputed pair whatever writes it.

    Returns a ``RelationshipDecoration`` mapping (requested id → entries).
    #6971: when the query body raises, the mapping is RESET to the all-empty
    seed — so a consumer that ignores the extra attribute stays safe, and the
    marker's claim ("'relationships' is empty because the edges could not be
    read") is TRUE for every requested point — but ``.decoration_error`` is
    non-empty and the caller MUST NOT present the emptiness as "no
    relationships". The search assembly labels the batch through
    ``SearchResult.relationships_unavailable``.
    """
    if not point_ids:
        return RelationshipDecoration()

    rels: RelationshipDecoration = RelationshipDecoration(
        {pid: [] for pid in point_ids})

    vis = resolve_visible_ids(visible_ids)
    if vis is not None:
        query_ids = [pid for pid in point_ids if is_id_visible(pid, vis)]
        if not query_ids:
            return rels
    else:
        query_ids = point_ids
    #: #14192 / #16596 — the wave up to SIX independent reads below are
    #: submitted to (CORRECTS, mitigations, Q2-crit, Q2-support, Q2-family, plus
    #: op_vis when caller visibility is active; Q1a is NOT a member — it is the
    #: read the wave waits on). They are all anchored on
    #: ``point_ids``/``op_ids``; only the operator reads DEPEND on Q1a, so the
    #: wave is opened once Q1a has answered and everything that can then be
    #: named is submitted. The read's dominant POST-FUSION cost was the
    #: relationships member this wave carries: measured, it was 143.0 ms p50 of
    #: a 162.3 ms read -- 88 % of it
    #: (`verdict.member_delta.post_relationships` / `verdict.baseline_total.p50` in
    #: ``docs/evidence/14192-read-wave/ab-full-read.json``) -- and 3 of the
    #: members walk the same operator fan-out independently.
    #: ⛔ No figure here may come from anywhere but that artifact: an earlier cut
    #: of this comment said "159 ms of a 231 ms search", and neither number is a
    #: cell of either JSON, for the same reason ``beta_variance_sum_bound`` above
    #: withdraws its own. THE ARTIFACT IS THE AUTHORITY.
    _wave = _ReadWave()

    try:
        # Q1a: operator edges per point (bounded by point degree).
        # Retracted operators excluded (operator terminal state — their edges
        # are not live epistemic structure).
        rows = graph.query(
            "MATCH (n:Point) WHERE n.id IN $ids "
            "WITH n "
            "MATCH (n)-[r:IMPL|NAND|hasPart]-(op:Point {is_operator:true}) "
            f"WHERE {_exclude_status_clause('op')} "
            "WITH n, type(r) AS et, r.idx AS n_idx, op.id AS op_id, "
            "  op.op_type AS mechanism, coalesce(op.label, '') AS predicate, "
            "  op.createdAt AS op_created "
            + _decoration_return("n.id, et, n_idx, op_id, mechanism, predicate, op_created", snapshots),
            params={"ids": query_ids},
            timeout=_DECORATION_TIMEOUT_MS,
        ).result_set
        point_ops: dict[str, list[tuple]] = {pid: [] for pid in query_ids}
        op_ids: set[str] = set()
        for row in _decoration_rows(rows, snapshots):
            pid = row[0]
            point_ops[pid].append((row[1], row[2], row[3], row[4] or "IMPL", row[5], row[6]))
            op_ids.add(row[3])

        # Q1b/CORRECTS: the direct point→point supersede links. ⛔ SUBMITTED to
        # the wave below (its rows are only read in the assembly), so the
        # chained-OPTIONAL-MATCH cartesian — deduped by id in Python below — is
        # paid for in parallel with the operator reads instead of before them.
        corrects_out: dict[str, list[tuple]] = {pid: [] for pid in query_ids}
        corrects_in: dict[str, list[tuple]] = {pid: [] for pid in query_ids}
        _wave.submit("corrects", lambda: graph.query(
            "MATCH (n:Point) WHERE n.id IN $ids "
            "OPTIONAL MATCH (n)-[r:CORRECTS]->(old:Point) "
            "OPTIONAL MATCH (new:Point)-[r2:CORRECTS]->(n) "
            + _decoration_return("n.id, old.id, old.status, old.createdAt, "
                                 "new.id, new.status, new.createdAt", snapshots),
            params={"ids": query_ids},
            timeout=_DECORATION_TIMEOUT_MS,
        ).result_set)

        # Q2b/Q2-crit/Q2-family/Q2-support (plus op_vis under caller visibility)
        # are INDEPENDENT of one another (all keyed on ``op_ids``/``expand_ops``),
        # so they are SUBMITTED here and CONSUMED below: five unfiltered (six
        # with visibility active), ONE wave, ``max(read)`` instead of
        # ``sum(read)``. The read this wave shortens is the one whose
        # relationships member measured 143.0 -> 101.2 ms p50 of a
        # 162.3 -> 118.8 ms whole read (``verdict.member_delta.post_relationships``
        # and ``verdict.baseline_total``/``verdict.after_total`` in
        # ``docs/evidence/14192-read-wave/ab-full-read.json``), and three of the
        # members walk the same operator fan-out independently. ⚠️ Both
        # artifacts were measured at ``5c9cfe5407``, and TWO later commits
        # (``6ec51de9ec``'s ``_InlineMember`` inline fallback, then
        # ``7d276aa07a``'s de-duplicated predicate) changed the code they price
        # without re-running them — so the
        # 101.2 / 118.8 after cells price code THIS head no longer runs. The
        # artifact is the authority for what was measured, NOT for what this
        # head's numbers are; re-measure before quoting the after arm.
        #
        # ⛔ Q1a is deliberately NOT in this wave: its rows are what ``op_ids``
        # IS, so the three operator reads cannot be named before it answers.
        # That is a data dependency, not an ordering choice.
        #
        # Q2b: mitigations per operator — ids are excluded from endpoint
        # expansion in Cypher (direction-agnostic: legacy inbound mitigated_by
        # graphs are covered by the NOT pattern).
        if op_ids:
            _wave.submit("mitigations", lambda: graph.query(
                "MATCH (op:Point {is_operator:true}) WHERE op.id IN $op_ids "
                "WITH op "
                "MATCH (op)-[:mitigated_by]->(m:Point) "
                "RETURN op.id, m.id, m.status, m.createdAt, m.content",
                params={"op_ids": list(op_ids)},
                timeout=_DECORATION_TIMEOUT_MS,
            ).result_set)

        # Q2-crit: critical-class endpoints — NAND edges, terminal-status peers,
        # AND contested peers (in-Cypher variance on the coalesced α/β — exact,
        # no per-op sampling). COMPLETE, bounded only by raw_cap (safety valve):
        # these classes must never be dropped by the per-point/global/per-op
        # caps (D3/D4). Low volume in practice.
        op_crit: dict[str, dict[str, tuple]] = {}
        if op_ids:
            _wave.submit("crit", lambda: graph.query(
                "MATCH (op:Point {is_operator:true}) WHERE op.id IN $op_ids "
                "WITH op "
                "MATCH (op)-[r2:IMPL|NAND|hasPart]-(other:Point) "
                "WHERE (other.is_operator = false OR other.is_operator IS NULL) "
                "  AND NOT (op)-[:mitigated_by]->(other) "
                "  AND (type(r2) = 'NAND' "
                f"       OR {_terminal_expression('other.status')} "
                # #11702: the SELECTION must agree with the flag the assembly
                # computes. The in-query variance runs on the coalesced 1.0
                # defaults, so a HALF pair (the public write path can produce
                # one) read 0.3333 / variance 0.0889 > threshold and entered
                # the CRITICAL class — which is exempt from the per-point and
                # global caps — for a claim no surface calls measured. The
                # pair-stored test and the presence rule come from the one
                # owner (`ep_has_belief_cypher` / `ep_pair_stored`).
                f"       OR ({ep_measured_cypher('other')} "
                f"           AND {ep_pair_stored_cypher('other')} "
                # #14192: ONE owner emits both halves — the NECESSARY sum
                # bound and the width comparison it prunes
                # (`beta_variance_gt_cypher`). Writing the guard inline here
                # would put a second spelling of "which alpha/beta pairs can be
                # contested" beside the formula it guards, which is the #11702
                # twin-drift class this file has already paid for twice.
                # ⛔ ONE EMISSION, NOT TWO. `beta_variance_gt_cypher` already emits
                # BOTH halves — the necessary sum bound AND the width comparison,
                # from the same operands and the same `numeric_operand_cypher`
                # coercion — so a second `beta_variance_cypher(…) >
                # $contested_threshold` beside it is not a belt-and-braces
                # duplicate: it is the ~11.7k-char coercion CASE evaluated TWICE
                # per row on the one query this issue exists to make cheap (measured
                # before this line was removed: 26,463 chars, `$contested_threshold`
                # twice, both ANDed inside the contested arm; after: 14,732 chars,
                # once). `beta_variance_cypher` still carries the #11702 cycle-17
                # contract — the coercion, the sign guard and the representable
                # band, so FalkorDB cannot raise on `string * string` and take the
                # whole query down — it is simply reached through its owner now.
                f"           AND {beta_variance_gt_cypher('coalesce(other.posterior_alpha, other.ep_alpha, 1.0)', 'coalesce(other.posterior_beta, other.ep_beta, 1.0)')})) "
                "RETURN op.id, type(r2) AS et, r2.idx AS other_idx, other.id, "
                "  other.pointKind, other.status, "
                "  coalesce(other.posterior_alpha, other.ep_alpha, 1.0), "
                "  coalesce(other.posterior_beta, other.ep_beta, 1.0), "
                # #2490: the aligned has_ep boolean — measured AND NOT terminal
                # (a decayed terminal's (1,1) posterior is column-
                # indistinguishable from a measured (1,1), so the status/flag
                # gate lives INSIDE the projection). #3276: "measured" is
                # ep_measured_cypher — a #2199 baseline prior is NOT measurement.
                f"  ({ep_measured_cypher('other')} AND {_alive_flag('other.status')}), "
                "  other.createdAt, coalesce(other.outdated, false), "
                # #11702: the RAW belief columns (11..14) + the mirror (15), so
                # the assembly reads the VALUE and the WIDTH through the one
                # owner instead of re-deriving presence from the coalesced
                # defaults (a half pair read 0.3333 with variance 0.0889 here
                # while every other surface answered None + absent).
                "  other.posterior_alpha, other.ep_alpha, "
                "  other.posterior_beta, other.ep_beta, other.confidence, "
                # #14796: the POSITION axis (16 = `isClosed`,
                # 17 = `pipelineSlot`), appended. The Cypher has_ep gate in
                # THIS query (`_alive_flag`, via `_terminal_expression`) already
                # reads both axes; the Python fold below did not, so the two
                # halves of one row disagreed about whether a peer was ended.
                "  coalesce(other.isClosed, false), other.pipelineSlot "
                "LIMIT $raw_cap",
                params={"op_ids": list(op_ids), "raw_cap": raw_cap,
                        "contested_threshold": CONTESTED_VARIANCE_THRESHOLD,
                        # ⛔ NOT ``VARIANCE_SUM_MAX`` (the 1e102 representability
                        # ceiling). This is the PRUNE bound on alpha+beta.
                        "contested_sum_bound": beta_variance_sum_bound(
                            CONTESTED_VARIANCE_THRESHOLD)},
                timeout=_DECORATION_TIMEOUT_MS,
            ).result_set)

        # The operators of the TOP-K result points are the ones that get
        # support endpoint expansion. The global budget (140 ≈ 14 × 10)
        # makes tail points' peer lists redundant — they degrade to structure
        # counts (D3), so their operators are not expanded (this is what keeps
        # limit=100 affordable).
        expand_ops: set[str] = set()
        for pid in query_ids[:expand_top_k]:
            for (_et, _idx, op_id, _mech, _pred, _created) in point_ops.get(pid, []):
                expand_ops.add(op_id)

        # Q2-support: per-op-capped support endpoints (CALL subquery = per-op
        # LIMIT, no global sort) for the expanded operators. Contested peers
        # are already covered EXACTLY by Q2-crit — this fetch is pure filler.
        op_support: dict[str, dict[str, tuple]] = {}
        if expand_ops:
            _wave.submit("support", lambda: graph.query(
                "MATCH (op:Point {is_operator:true}) WHERE op.id IN $op_ids "
                "CALL { WITH op MATCH (op)-[r2:IMPL|hasPart]-(other:Point) "
                "WHERE (other.is_operator = false OR other.is_operator IS NULL) "
                "  AND NOT (op)-[:mitigated_by]->(other) "
                "RETURN r2, other LIMIT $per_op } "
                "RETURN op.id, type(r2) AS et, r2.idx AS other_idx, other.id, "
                "  other.pointKind, other.status, "
                "  coalesce(other.posterior_alpha, other.ep_alpha, 1.0), "
                "  coalesce(other.posterior_beta, other.ep_beta, 1.0), "
                # #2490: aligned has_ep gate (see op_crit) — support peers are
                # also terminal-gated so a terminal peer's decayed posterior
                # never reads as measured EP in the assembly. #3276: measured
                # excludes the #2199 baseline prior (see ep_measured_cypher).
                f"  ({ep_measured_cypher('other')} AND {_alive_flag('other.status')}), "
                "  other.createdAt, coalesce(other.outdated, false), "
                # #11702: raw belief columns + mirror (see op_crit).
                "  other.posterior_alpha, other.ep_alpha, "
                "  other.posterior_beta, other.ep_beta, other.confidence, "
                # #14796: the position axis (see op_crit).
                "  coalesce(other.isClosed, false), other.pipelineSlot",
                params={"op_ids": list(expand_ops), "per_op": per_op_cap},
                timeout=_DECORATION_TIMEOUT_MS,
            ).result_set)

        # Q2f: family sizes per (op, edge-type) for ALL result operators.
        # Plain aggregate WITHOUT the mitigation-exclusion pattern (the NOT
        # pattern cost ~50ms here) — family is approximate disclosure and
        # mitigations are rare (their count inflates family by exactly the
        # separately-listed mitigations, documented). Covers tail points'
        # private operators so the D3 structure-count degradation is real.
        if op_ids:
            _wave.submit("family", lambda: graph.query(
                "MATCH (op:Point {is_operator:true}) WHERE op.id IN $op_ids "
                "WITH op "
                "MATCH (op)-[r2:IMPL|NAND|hasPart]-(other:Point) "
                "WHERE (other.is_operator = false OR other.is_operator IS NULL) "
                "RETURN op.id, type(r2) AS et, count(other)",
                params={"op_ids": list(op_ids)},
                timeout=_DECORATION_TIMEOUT_MS,
            ).result_set)
            if vis is not None:
                _wave.submit(
                    "op_vis",
                    lambda: operator_visible_endpoints(graph, list(op_ids), vis),
                )

        # ── #14192 / #16596: the wave RESOLVES here — one pass over the wave
        # reads (five unfiltered, plus op_vis when visibility is active) that
        # have been running concurrently since they were submitted. Each block
        # fills its OWN map from its OWN result set and reads no other, so the
        # order below cannot change a result; it is the original source order,
        # which keeps this diff a relocation rather than a rewrite.
        #
        # ⛔ A member that RAISES still lands in this function's ``except``
        # (``result()`` re-raises on the consuming thread), so the whole-batch
        # RESET + ``decoration_error`` labelling (#6971) is unchanged.
        for row in _decoration_rows(_wave.result("corrects"), snapshots):
            pid = row[0]
            old_id, old_status, old_created = row[1], row[2], row[3]
            new_id, new_status, new_created = row[4], row[5], row[6]
            if (
                old_id
                and (vis is None or is_id_visible(old_id, vis))
                and old_id not in {o[0] for o in corrects_out[pid]}
            ):
                corrects_out[pid].append((old_id, old_status, old_created))
            if (
                new_id
                and (vis is None or is_id_visible(new_id, vis))
                and new_id not in {n[0] for n in corrects_in[pid]}
            ):
                corrects_in[pid].append((new_id, new_status, new_created))

        ops_with_hidden: set[str] = set()
        vis_op_family: dict[tuple[str, str], int] = {}
        if vis is not None and op_ids:
            ops_with_hidden, vis_op_family = _wave.result("op_vis")

        op_mitigations: dict[str, list[dict]] = {}
        for row in _wave.result("mitigations"):
            op_id = row[0]
            if vis is not None and (
                op_id in ops_with_hidden or not is_id_visible(row[1], vis)
            ):
                continue
            op_mitigations.setdefault(op_id, []).append({
                "id": row[1], "status": row[2] or "",
                "created_at": row[3], "snippet": (row[4] or "")[:120],
            })

        for row in _wave.result("crit"):
            # #11702 cycle 16: TOTAL coercion on the coalesced operands —
            # a stored non-numeric α raised here and the whole operator
            # decoration for the response was dropped.
            a_num, b_num = numeric_operand(row[6]), numeric_operand(row[7])
            op_crit.setdefault(row[0], {})[row[3]] = (
                row[1], row[2], row[4] or "", row[5] or "",
                a_num or 0.0, b_num or 0.0, bool(row[8]), row[9],
                bool(row[10]),
                # #11702: raw α/β + mirror (11..15) for the shared readers.
                (row[11], row[12], row[13], row[14], row[15])
                if len(row) > 15 else None,
                # #14796: the POSITION axis, under its own len guard so a
                # pre-#14796 row double still answers from the word axis.
                (row[16], row[17]) if len(row) > 17 else None,
            )

        for row in _wave.result("support"):
            # #11702 cycle 16: TOTAL coercion, same as the Q2-crit twin
            # above — a stored non-numeric operand on a SUPPORT peer raised
            # here and the blanket `except` dropped the relationship
            # decoration for the whole response.
            a_num, b_num = numeric_operand(row[6]), numeric_operand(row[7])
            op_support.setdefault(row[0], {})[row[3]] = (
                row[1], row[2], row[4] or "", row[5] or "",
                a_num or 0.0, b_num or 0.0, bool(row[8]), row[9],
                bool(row[10]),
                (row[11], row[12], row[13], row[14], row[15])
                if len(row) > 15 else None,
                # #14796: the POSITION axis, under its own len guard so a
                # pre-#14796 row double still answers from the word axis.
                (row[16], row[17]) if len(row) > 17 else None,
            )

        op_family: dict[tuple[str, str], int] = {}
        for row in _wave.result("family"):
            op_family[(row[0], row[1])] = int(row[2])

        # Unified endpoint store: critical classes first, then support filler
        # (same tuple shape — dict-merge dedupes).
        op_endpoints: dict[str, dict[str, tuple]] = {}
        for op_id in op_ids:
            merged: dict[str, tuple] = {}
            for src in (op_crit, op_support):
                merged.update(src.get(op_id, {}))
            op_endpoints[op_id] = merged

        # Under an active visibility scope (#16596), compute visible NAND counts
        # and hidden-incident-edge membership for all surviving visible peers
        # before assembly so peer `contested` / `variance` (and critical vs
        # support classification) match `annotate_ep_batch`.
        peer_nand_counts: dict[str, int] = {}
        peer_hidden_ids: set[str] = set()
        if vis is not None:
            vis_peer_ids: list[str] = []
            seen_vis_peers: set[str] = set()
            for pid in query_ids:
                for (_et, _idx, op_id, _mech, _pred, _created) in point_ops.get(pid, []):
                    if op_id in ops_with_hidden:
                        continue
                    for other_id in op_endpoints.get(op_id, {}):
                        if (
                            other_id != pid
                            and other_id not in seen_vis_peers
                            and is_id_visible(other_id, vis)
                        ):
                            seen_vis_peers.add(other_id)
                            vis_peer_ids.append(other_id)
            if vis_peer_ids:
                _, peer_nand_counts, peer_hidden_ids = visible_point_evidence_counts(
                    graph, vis_peer_ids, vis,
                )

        # ── Assembly: class-aware, epistemically-prioritized ────────────────
        # Priority (D4): NAND > contested > superseded/retracted >
        # mitigated_by/CORRECTS > recency > deduped IMPL support-mass.
        global_support_used = 0
        for pid in query_ids:
            criticals: list[dict] = []
            support: list[dict] = []

            for (et, n_idx, op_id, mechanism, predicate, op_created) in point_ops.get(pid, []):  # noqa: B007
                if vis is not None and op_id in ops_with_hidden:
                    continue
                for other_id, ep in op_endpoints.get(op_id, {}).items():
                    if other_id == pid:
                        continue  # self-peer exclusion
                    if vis is not None and not is_id_visible(other_id, vis):
                        continue
                    (et2, _other_idx, kind, status, alpha, beta, has_ep,
                     created, outdated, raw, pos) = ep
                    # #14796: the position axis of THIS peer, from the same
                    # row. `.get`-free because the tuple always carries the
                    # slot (None on a pre-#14796 row double).
                    is_closed, stage_slot = pos if pos is not None \
                        else (None, None)
                    # #11702: ONE owner for presence, one for the width. The
                    # coalesced α/β above are only the ARITHMETIC inputs; the
                    # raw columns decide whether a belief and a width EXIST.
                    # Without this block a HALF pair (α only — writable through
                    # `sdk.update_point`) read `confidence: 0.3333, variance:
                    # 0.0889, contested: true` here while `annotate_ep_batch`,
                    # `why` and all three rankers answered `None` + `"absent"`
                    # for the same claim; and because `contested` promotes a
                    # peer into the CRITICAL class (cap- and budget-exempt),
                    # the fabricated flag displaced real support peers.
                    if raw is not None:
                        rpa, rea, rpb, reb, rmirror = raw
                        pair_stored = ep_pair_stored(
                            posterior_alpha=rpa, ep_alpha=rea,
                            posterior_beta=rpb, ep_beta=reb)
                        # ⛔ `baseline_set` is deliberately NOT passed. Neither
                        # peer query selects the column, and passing
                        # `baseline_set=bool(has_ep)` (the obvious-looking
                        # shortcut, which this did until #11702 review cycle
                        # 12) INVERTS it: `has_ep` is `ep_measured_cypher`'s
                        # "a non-baseline α is persisted", which is the opposite
                        # of the derived `baseline` FLAG (that flag requires NOT
                        # measured) — not of `baseline_set`, which a measured
                        # claim can carry too. Measured on the legacy-EP-prior shape
                        # (`ep_alpha`/`ep_beta` set, no posterior, no mirror —
                        # what ep.py's evidence pre-write leaves on a
                        # non-baseline claim it clears): `annotate_ep_batch`,
                        # `why` and all three rankers said `measured` while
                        # this block said `baseline`, breaking the
                        # one-vocabulary invariant on the block `sdk.search`
                        # attaches to every point result. Leaving it False is
                        # not a guess: `ep_state_resolve(measured=has_ep)` is
                        # the ONE fold that reconciles the two, and it lands on
                        # the same token either way — a #2199 baseline has
                        # `has_ep=False`, so its `measured` reads as `baseline`
                        # there, while the legacy prior has `has_ep=True` and
                        # keeps `measured`. Pinned by
                        # `test_relationship_peer_block_agrees_on_ep_state_for_
                        # every_stored_shape`.
                        state = ep_state_resolve(
                            ep_state(posterior_alpha=rpa, ep_alpha=rea,
                                     confidence=rmirror, posterior_beta=rpb,
                                     ep_beta=reb),
                            measured=has_ep)
                        value = belief_value(confidence=rmirror,
                                             posterior_alpha=rpa, ep_alpha=rea,
                                             posterior_beta=rpb, ep_beta=reb)
                    else:  # pragma: no cover — pre-#11702 row double
                        pair_stored = True
                        state = (EP_STATE_MEASURED if has_ep
                                 else EP_STATE_BASELINE)
                        value = (round(_beta_mean(alpha, beta), 4)
                                 if has_ep else None)
                    variance = (_beta_variance(alpha, beta)
                                if pair_stored else 0.0)
                    contested = (has_ep and state != EP_STATE_ABSENT
                                 and pair_stored
                                 and variance > CONTESTED_VARIANCE_THRESHOLD)
                    if vis is not None and peer_nand_counts.get(other_id, 0) == 0:
                        contested = False
                    # #2490: terminal peers (full live.py vocab OR the legacy
                    # outdated=true flag — a flag-outdated live-status peer is
                    # in no status-set member, only the fetched column
                    # expresses it) stay a critical class and never read as
                    # measured/contested EP.
                    terminal = is_terminal_status(
                        status, outdated, is_closed=is_closed,
                        stage_slot=stage_slot)
                    role = "source" if (n_idx is not None and n_idx == 0) else "target"
                    direction = "outgoing" if role == "source" else "incoming"
                    peer_dict: dict[str, Any] = {
                        "id": other_id,
                        "kind": kind,
                        "status": status,
                        # Unmeasured (no persisted EP) peers carry None —
                        # never a fabricated Beta(1,1) posterior (0.5/0.0833
                        # would be internally contradictory: variance above
                        # the contested threshold but contested=false).
                        #
                        # #8504: a MEASURED peer whose persisted pair is
                        # (0.0, 0.0) has no posterior mean either, and the
                        # raw division here raised ZeroDivisionError
                        # mid-assembly — discarding every point assembled
                        # before it (#330's guard, missed at this site).
                        # `_beta_mean` carries that guard. #11702: this
                        # 0.5 is NOT a neutral-absence constant (that one
                        # is deleted) and it is NOT a value any sibling
                        # still reports — the rankers and `why` answer
                        # `None` + `ep_state: "absent"` for this pair,
                        # because a stored (0,0) is ABSENT under the
                        # presence rule (`α+β > 0` fails). This read is
                        # reached only when `has_ep` is true on a shape
                        # whose α+β is non-positive, so the fallback is
                        # the arithmetic mean of a degenerate pair inside a
                        # block that also reports `variance: 0.0` — never
                        # a fabricated Beta(1,1) posterior.
                        # It is not the fabricated posterior above: for this
                        # pair `_beta_variance`'s own s <= 0 guard yields
                        # variance 0.0, so contested stays False and nothing
                        # above the threshold is claimed.
                        # #11702 cycle 27: rounded to 6 dp, matching the
                        # RANKERS and this payload's own `variance` key two
                        # lines down. It was a raw double, so the same claim
                        # read `0.3333333333333333` here and `0.333333` on a
                        # ranker — two numbers for one belief.
                        # ⚠️ It does NOT make every cross-surface compare
                        # exact: `annotate_ep_batch` rounds its
                        # `confidence_mean` to 4 dp, so peer-vs-`ep`-block is
                        # `0.333333` vs `0.3333` by design. Compare at the
                        # COARSER precision, or compare peer-to-ranker.
                        "confidence": (None if value is None
                                       else round(value, 6)),
                        "contested": contested,
                        # #11702: the state NAME rides beside the value on
                        # every other surface (`ep` block, rankers); this
                        # peer block was the one place it did not, so a
                        # consumer could not tell a `None` value from an
                        # absent belief and a degenerate pair.
                        "ep_state": state,
                        "created_at": created,
                    }
                    # `None` when nothing is claimed at all — the same
                    # `None` a mitigation / CORRECTS peer emits, so the
                    # value can never be read as a Beta(1,1) width. Under an
                    # active visibility scope, omit global-edge-derived
                    # `variance` whenever the peer has hidden incident edges
                    # (#16596 closed-form variance inversion guard).
                    if vis is None or other_id not in peer_hidden_ids:
                        peer_dict["variance"] = (
                            round(variance, 6)
                            if pair_stored and state != EP_STATE_ABSENT
                            else None
                        )
                    entry = {
                        "predicate": predicate if predicate else "",
                        "mechanism": mechanism,
                        "operator_id": op_id,
                        "related_id": other_id,
                        "related_kind": kind,
                        "direction": direction,
                        "role": role,
                        "peer": peer_dict,
                        "family_size": (
                            vis_op_family.get((op_id, et2), 0)
                            if vis is not None
                            else op_family.get((op_id, et2), 0)
                        ),
                        "op_created_at": op_created,
                    }
                    if et2 == "NAND" or contested or terminal:
                        criticals.append(entry)
                    else:
                        support.append(entry)

                for m in op_mitigations.get(op_id, []):
                    criticals.append({
                        "predicate": "",
                        "mechanism": "mitigated_by",
                        "operator_id": op_id,
                        "related_id": m["id"],
                        "related_kind": "mitigation",
                        "direction": "incoming",
                        "role": "target",
                        "peer": {
                            "id": m["id"], "kind": "mitigation",
                            "status": m["status"], "confidence": None,
                            "variance": None, "contested": False,
                            "created_at": m["created_at"],
                        },
                        "family_size": 0,
                        "op_created_at": op_created,
                    })

            # CORRECTS entries (direct edges — no operator_id/family_size).
            for (old_id, old_status, old_created) in corrects_out.get(pid, []):
                criticals.append({
                    "predicate": "", "mechanism": "CORRECTS", "operator_id": "",
                    "related_id": old_id, "related_kind": "point",
                    "direction": "outgoing", "role": "source",
                    "peer": {"id": old_id, "kind": "point", "status": old_status or "",
                              "confidence": None, "variance": None,
                              "contested": False, "created_at": old_created},
                    "family_size": 0, "op_created_at": None,
                })
            for (new_id, new_status, new_created) in corrects_in.get(pid, []):
                criticals.append({
                    "predicate": "", "mechanism": "CORRECTS", "operator_id": "",
                    "related_id": new_id, "related_kind": "point",
                    "direction": "incoming", "role": "target",
                    "peer": {"id": new_id, "kind": "point", "status": new_status or "",
                              "confidence": None, "variance": None,
                              "contested": False, "created_at": new_created},
                    "family_size": 0, "op_created_at": None,
                })

            # Support-mass: recency-ordered (mixed-format safe), deduped, capped
            # by BOTH budgets. Criticals are exempt from the per-point cap —
            # they do NOT consume per-point room (D3: caps govern support only).
            support.sort(key=lambda e: _created_sort_key(e["peer"].get("created_at")), reverse=True)
            seen: set[tuple] = set()
            deduped: list[dict] = []
            for e in support:
                key = (e["operator_id"], e["mechanism"], e["related_id"])
                if key not in seen:
                    seen.add(key)
                    deduped.append(e)
            support = deduped

            entries = list(criticals)
            per_point_room = per_point_cap  # criticals are exempt — D3
            global_room = max(0, global_budget - global_support_used)
            keep = min(per_point_room, global_room, len(support))
            entries.extend(support[:keep])
            global_support_used += keep

            # Tail degradation (beyond expand_top_k, or all support capped away):
            # no peer entries shown → disclose family counts per mechanism so the
            # agent still knows the structural weight (D3). Points WITH peer
            # entries disclose their full family via per-entry family_size.
            if not any("peer" in e for e in entries) and point_ops.get(pid):
                # family per mechanism across this point's operators
                mech_family = Counter()
                for (et, _idx, op_id, mechanism, _pred, _created) in point_ops.get(pid, []):
                    if vis is not None and op_id in ops_with_hidden:
                        continue
                    fam_count = (
                        vis_op_family.get((op_id, et), 0)
                        if vis is not None
                        else op_family.get((op_id, et), 0)
                    )
                    mech_family[mechanism] += fam_count
                crit_mech = Counter(e["mechanism"] for e in criticals)
                for mech, fam in mech_family.items():
                    leftover = fam - crit_mech.get(mech, 0)
                    if leftover > 0:
                        entries.append({"predicate": "", "mechanism": mech, "count": leftover})

            rels[pid] = entries
    except Exception as exc:
        # #6971: before this the seed (which the fill loop below mutates in
        # place, ``rels[pid] = entries``) was returned as if it were a real
        # (empty) decoration. Record WHY on the result so the caller can label
        # the batch instead of asserting "no relationships". Decoration
        # failure must not break retrieval (D1), so the exception is still
        # absorbed — it is just no longer indistinguishable from a genuinely
        # sparse point.
        #
        # The fill loop assigns point-by-point INSIDE this ``try``, so an
        # exception raised while assembling one point leaves every point
        # BEFORE it filled. Returning that partial mapping would make the
        # relayed marker assert "'relationships' is empty because the edges
        # could not be read" on hits that carry real entries — the payload
        # contradicting itself. Reset to the all-empty seed the marker's
        # wording (and D15) describes: "the read failed" replaces the whole
        # batch, it never leaves a half-decorated one.
        rels = RelationshipDecoration({pid: [] for pid in point_ids})
        rels.decoration_error = f"{type(exc).__name__}: {exc}"
        logger.warning("Bounded relationship query failed", exc_info=True)
    finally:
        # #14192: release the wave on BOTH paths. Non-blocking, and a member
        # that has not started is cancelled — this runs on the FAILURE path
        # too, where the read is abandoning work on purpose and must not pay
        # for the reads it is abandoning (``_ReadWave.close``).
        _wave.close()

    return rels


#: #4889 — the fail-loud reason for a structurally-empty ``SearchResult.subject``.
#:
#: ⛔ THE TEXT MOVED to ``subject_binding`` (#13103) because TWO guards could
#: not both hold inside ONE file, and neither is edited to resolve it: the
#: marker must NAME the object-side predicate so an operator can act on it
#: (``tests/test_subject_layer_read_surfaces_4889.py`` asserts the tokens),
#: while ``docs/architecture/STORAGE-ARCHITECTURE.md`` §13's headline sentence
#: put THIS module at ZERO occurrences of that word — it was the whole evidence
#: for the `#7948` ruling ("the default FTS/vector/RRF retrieval lane does NOT
#: read it"), enforced by ``tests/test_9399_search_path_claim_scope.py``'s
#: re-run arm, which was DELETED with `#15474` (it graded the documents' prose),
#: and the `#7948` census that graded §13's rows was DELETED by `#14948` /
#: `#15732`. ⛔ Nothing reds a spelling here now; the token assertion above is the
#: only guard left, and it grades the marker's TEXT, not where it lives — it
#: would pass just as well with the definition back in THIS file. The marker
#: sits beside the producer it describes because that is where `#13103` put it;
#: the message still says what it must, and the re-export above keeps every
#: importer working unchanged.


#: The ``aboutSubject`` shapes ``fetch_point_epistemic_state`` actually reads:
#: a Point's own edge, or its source Event's edge (the ≤1-hop fallback). The
#: availability probe must be scoped to these — an ``Object``-sourced
#: ``aboutSubject`` edge (the GitHub connector writes
#: ``(o:Object)-[:aboutSubject]->(s:Subject)``) can never resolve the advertised
#: Point field, so an unscoped count would report "available" on a graph where
#: every Point hit still carries no subject.
#:
#: Written as a UNION ALL of two label-anchored counts, NOT the single
#: ``MATCH (n) … WHERE n:Point OR n:Event`` form: FalkorDB does not push a
#: disjunctive label test into the scan, so that form compiles to an ``All Node
#: Scan`` over the whole graph (~5.9 ms at 9k nodes) while this one is
#: Subject-anchored (~0.5 ms). Each leg aggregates without a grouping key, so
#: each yields exactly one integer row (0 when it matches nothing) and the probe
#: SUMS them.
_SUBJECT_SOURCE_SCOPED_PROBE = (
    "MATCH (n:Point)-[r:aboutSubject]->(:Subject) RETURN count(r) AS c "
    "UNION ALL "
    "MATCH (m:Event)-[r2:aboutSubject]->(:Subject) RETURN count(r2) AS c")


def subject_binding_available(graph) -> bool:
    """True when this graph can carry ``aboutSubject`` edges at all (#4889).

    Counts the Point- and Event-sourced ``aboutSubject`` edges
    ``fetch_point_epistemic_state`` reads, so an Object-sourced edge (the
    GitHub connector's shape) cannot make the marker lie (see
    ``_SUBJECT_SOURCE_SCOPED_PROBE``). The query is label-anchored and BOUNDED
    (``_DECORATION_TIMEOUT_MS``, the same bound the state fetch uses) — an
    unbounded full-graph scan on the hot search path is the defect this probe
    must not reintroduce.

    **Fail-OPEN**: a probe error, an empty result, or a non-integer row
    returns True. A broken probe must never invent an unavailability claim, so
    the failure direction that withholds the marker is the safe one.
    """
    try:
        rows = graph.query(_SUBJECT_SOURCE_SCOPED_PROBE,
                           timeout=_DECORATION_TIMEOUT_MS).result_set
        if not rows:
            # Each UNION ALL leg aggregates without a grouping key, so the
            # probe always yields rows; an empty result is anomalous and must
            # not be read as "no edges".
            logger.warning(
                "aboutSubject availability probe returned no rows — assuming "
                "available")
            return True
        total = 0
        for row in rows:
            if not row or row[0] is None:
                logger.warning(
                    "aboutSubject availability probe returned an anomalous "
                    "row (%r) — assuming available", row)
                return True
            total += int(row[0])
        return total > 0
    except Exception:  # fail-open, see docstring
        logger.warning(
            "aboutSubject availability probe failed — assuming available",
            exc_info=True)
        return True


_MAX_FALKOR_GID: int = (1 << 63) - 1


def _unpack_pinned_snapshot_rows(
    packed_rows: list,
    snapshots: dict[str, tuple],
) -> list:
    ((cnt, batch),) = packed_rows
    if not isinstance(batch, list) or len(batch) != cnt:
        raise ValueError("Incomplete Point signal lookup")
    unpacked: list = []
    for nid, decorations in batch:
        if not isinstance(decorations, list):
            raise ValueError("Incomplete Point signal lookup")
        for dec in decorations:
            if nid not in snapshots or tuple(dec[-3:]) == snapshots[nid]:
                unpacked.append(dec[:-3])
    return unpacked


def fetch_point_epistemic_state(
    graph,
    point_ids: list[str],
    *,
    snapshots: dict[str, tuple] | None = None,
    visible_ids: set[str] | frozenset[str] | None = None,
    outcome: dict | None = None,
    node_pins: dict[str, tuple] | None = None,
) -> dict[str, dict]:
    """Fetch promoted epistemic state for a batch of Points (#1353 D8/D10).

    Returns {pid: {status, outdated, isClosed, pipelineSlot, superseded_by,
    supersedes, subject, ...windows/precision...}} where:
      isClosed / pipelineSlot
                     — #14796: the POSITION axis of the currency rule,
                       carried because a record ended on it keeps a LIVE
                       status (`time_aware.is_stale_entry` and the ask
                       lane's D8 gate both decide currency from this map)
      status         — n.status (live/superseded/deprecated/retracted/draft)
      superseded_by  — {id, content_snippet, created_at, superseded_at?, source?}
                       of the newest superseding claim (incoming CORRECTS) or
                       None. ``superseded_at`` is the OLD row's ``validTo`` —
                       the bound ``supersede_point`` closes, i.e. the instant
                       this row stopped being current (#14721 R3); ``source``
                       is the successor's ``sessionId`` — the document the
                       correction came from. BOTH ARE PRESENT-ONLY: an undated
                       window or an unsourced successor emits no key, so the
                       legacy ``{id, content_snippet, created_at}`` shape is
                       byte-identical where the information is absent. On a
                       row corrected more than once, ``superseded_at`` is the
                       FIRST time it stopped being valid while ``created_at``
                       is the NEWEST successor's creation — each field is
                       what its name says, not a pair.
      supersedes     — [{id, content_snippet, created_at}] of replaced claims
                       (outgoing CORRECTS)
      subject        — {id, name, kind} from the point's OWN aboutSubject edge, or
                       (fallback) its source-event's aboutSubject edge — ≤1 hop only.
                       #1417: the event hop is resolved via the point's eventId
                       PROPERTY (the provenance surface), never via an aboutEvent
                       edge (that edge is content-aboutness, ONTOLOGY §3.4).
                       NEVER derived through operator chains (fail-closed, D10):
                       absent = honestly unknown, never wrong-via-chain.

    Chained OPTIONAL MATCHes can cartesian — deduped in Python. Rows are small
    (per-point CORRECTS/subject counts are low-volume).

    ``outcome`` is a caller-owned optional sink for the read's execution fact.
    When supplied it receives ``executed`` (the graph query completed and its
    answer is authoritative — possibly an empty map) and ``failed`` (the query
    raised, so the answer is NOT authoritative). An empty map alone cannot tell
    "no applicable rows" apart from "the read failed", which is why this
    distinction is explicit rather than inferred.

    ``node_pins`` maps a point id to ``((label, prop), gid[, lookup])``; pinned
    ids are read through their indexed anchor + exact gid while unpinned ids
    keep the id-anchored read, so both sets are merged in one call.
    """
    if outcome is not None:
        outcome["executed"] = False
        outcome["failed"] = False
    if not point_ids:
        return {}

    vis = resolve_visible_ids(visible_ids)
    if vis is not None:
        point_ids = [pid for pid in point_ids if is_id_visible(pid, vis)]
        if not point_ids:
            return {}

    out: dict[str, dict] = {}
    try:
        _PIN_ARMS = frozenset({
            ("Point", "id"),
            ("Point", "url"),
            ("Point", "eventId"),
            ("Object", "id"),
            ("Object", "url"),
            ("Object", "eventId"),
            ("Subject", "id"),
            ("Subject", "url"),
            ("Subject", "eventId"),
            ("Event", "id"),
            ("Event", "eventId"),
            ("Event", "url"),
            ("Source", "id"),
            ("Source", "url"),
        })
        pinned_by_arm: dict[tuple[str, str], list[dict[str, object]]] = {}
        unpinned_ids: list[str] = []
        if node_pins:
            for pid in dict.fromkeys(point_ids):
                if pid not in node_pins:
                    unpinned_ids.append(pid)
                    continue
                pin = node_pins[pid]
                if (
                    isinstance(pin, tuple)
                    and len(pin) in (2, 3)
                    and isinstance(pin[0], tuple)
                    and len(pin[0]) == 2
                    and isinstance(pin[0][0], str)
                    and isinstance(pin[0][1], str)
                    and pin[0] in _PIN_ARMS
                    and isinstance(pin[1], int)
                    and not isinstance(pin[1], bool)
                    and 0 <= pin[1] <= _MAX_FALKOR_GID
                ):
                    lookup = pid if len(pin) == 2 else pin[2]
                    if isinstance(lookup, str) and lookup:
                        pinned_by_arm.setdefault(pin[0], []).append(
                            {"pid": pid, "lookup": lookup, "gid": pin[1]}
                        )
                # Explicitly supplied invalid pins stay excluded so they cannot
                # fall back to unpinned lookup on a colliding Point.
        else:
            unpinned_ids = list(point_ids)

        if pinned_by_arm and vis is not None:
            filtered_pinned: dict[tuple[str, str], list[dict[str, object]]] = {}
            for (label, prop), pairs in pinned_by_arm.items():
                crows = graph.ro_query(
                    "UNWIND $pairs AS pair "
                    f"MATCH (n:{label} {{{prop}: pair.lookup}}) "
                    "WHERE id(n) = pair.gid AND n:Point "
                    "  AND coalesce(n.is_operator, false) = false AND n.op_type IS NULL "
                    "  AND NOT n:Concept AND NOT n:ConceptScheme AND NOT n:Tag AND NOT n:GraphEvent "
                    "  AND (pair.pid = pair.lookup OR CASE "
                    "    WHEN coalesce(n.id, '') <> '' THEN n.id "
                    "    WHEN coalesce(n.eventId, '') <> '' THEN n.eventId "
                    "    ELSE n.url END = pair.pid) "
                    "RETURN pair.pid, CASE WHEN coalesce(n.id, '') <> '' THEN n.id "
                    "  WHEN coalesce(n.eventId, '') <> '' THEN n.eventId "
                    "  ELSE n.url END AS canon_id",
                    params={"pairs": pairs},
                    timeout=_DECORATION_TIMEOUT_MS,
                ).result_set
                admitted_pids = {
                    str(r[0])
                    for r in crows
                    if r and r[0] and is_id_visible(
                        str(r[1]) if len(r) > 1 and r[1] else str(r[0]), vis
                    )
                }
                kept = [p for p in pairs if str(p["pid"]) in admitted_pids]
                if kept:
                    filtered_pinned[(label, prop)] = kept
            pinned_by_arm = filtered_pinned

        all_rows: list = []
        if pinned_by_arm:
            pinned_columns = (
                "nid, n.status, "
                "  n.validFrom, n.validTo, n.expiredAt, "
                "  CASE WHEN coalesce(old.id, '') <> '' THEN old.id "
                "       WHEN coalesce(old.eventId, '') <> '' THEN old.eventId "
                "       ELSE old.url END, old.content, old.createdAt, "
                "  CASE WHEN coalesce(new.id, '') <> '' THEN new.id "
                "       WHEN coalesce(new.eventId, '') <> '' THEN new.eventId "
                "       ELSE new.url END, new.status, new.content, new.createdAt, "
                "  s.id, s.name, s.subjectKind, "
                "  es.id, es.name, es.subjectKind, "
                "  coalesce(n.outdated, false), "
                "  s.status, es.status, "
                "  n.validFromPrecision, n.validToPrecision, "
                "  coalesce(new.sessionId, new.session_id), "
                "  coalesce(n.isClosed, false), n.pipelineSlot"
            )
            for (label, prop), pairs in pinned_by_arm.items():
                pinned_match = (
                    "UNWIND $pairs AS pair "
                    f"MATCH (n:{label} {{{prop}: pair.lookup}}) "
                    "WHERE id(n) = pair.gid AND n:Point "
                    "  AND coalesce(n.is_operator, false) = false AND n.op_type IS NULL "
                    "  AND NOT n:Concept AND NOT n:ConceptScheme AND NOT n:Tag AND NOT n:GraphEvent "
                    "  AND (pair.pid = pair.lookup OR CASE "
                    "    WHEN coalesce(n.id, '') <> '' THEN n.id "
                    "    WHEN coalesce(n.eventId, '') <> '' THEN n.eventId "
                    "    ELSE n.url END = pair.pid) "
                    "WITH pair.pid AS nid, n "
                    "OPTIONAL MATCH (n)-[:aboutSubject]->(s:Subject) "
                    "OPTIONAL MATCH (ev:Event) WHERE ev.eventId = n.eventId "
                    "OPTIONAL MATCH (ev)-[:aboutSubject]->(es:Subject) "
                    "OPTIONAL MATCH (n)-[r:CORRECTS]->(old:Point) "
                    "  WHERE coalesce(old.is_operator, false) = false AND old.op_type IS NULL "
                    "    AND NOT old:GraphEvent "
                    "OPTIONAL MATCH (new:Point)-[r2:CORRECTS]->(n) "
                    "  WHERE coalesce(new.is_operator, false) = false AND new.op_type IS NULL "
                    "    AND NOT new:GraphEvent "
                )
                if not snapshots:
                    all_rows.extend(
                        graph.ro_query(
                            pinned_match + "RETURN " + pinned_columns,
                            params={"pairs": pairs},
                            timeout=_DECORATION_TIMEOUT_MS,
                        ).result_set
                    )
                else:
                    snap_columns = (
                        f"{pinned_columns}, {_POINT_IDENTITY}, n.content, n.pointKind"
                    )
                    pinned_packed = (
                        pinned_match
                        + f"WITH nid, n, collect([{snap_columns}]) AS decorations "
                        "RETURN count(nid) AS cnt, collect([nid, decorations]) AS batch"
                    )
                    packed_rows = graph.ro_query(
                        pinned_packed,
                        params={"pairs": pairs},
                        timeout=_DECORATION_TIMEOUT_MS,
                    ).result_set
                    all_rows.extend(_unpack_pinned_snapshot_rows(packed_rows, snapshots))

        if unpinned_ids:
            match = (
                "MATCH (n:Point) WHERE n.id IN $ids "
                "  AND coalesce(n.is_operator, false) = false AND n.op_type IS NULL "
                "  AND NOT n:Concept AND NOT n:ConceptScheme AND NOT n:Tag AND NOT n:GraphEvent "
                "OPTIONAL MATCH (n)-[:aboutSubject]->(s:Subject) "
                # #1417: provenance hop via the point's eventId property (the
                # provenance surface) — NOT an aboutEvent edge, which is reserved
                # for content-aboutness (ONTOLOGY §3.4). Legacy aboutEvent-only
                # points (no eventId property) no longer resolve — the fallback
                # now requires the eventId property (review P2).
                "OPTIONAL MATCH (ev:Event) WHERE ev.eventId = n.eventId "
                "OPTIONAL MATCH (ev)-[:aboutSubject]->(es:Subject) "
                "OPTIONAL MATCH (n)-[r:CORRECTS]->(old:Point) "
                "  WHERE coalesce(old.is_operator, false) = false AND old.op_type IS NULL "
                "    AND NOT old:GraphEvent "
                "OPTIONAL MATCH (new:Point)-[r2:CORRECTS]->(n) "
                "  WHERE coalesce(new.is_operator, false) = false AND new.op_type IS NULL "
                "    AND NOT new:GraphEvent "
            )
            columns = (
                "n.id, n.status, "
                "  n.validFrom, n.validTo, n.expiredAt, "
                "  CASE WHEN coalesce(old.id, '') <> '' THEN old.id "
                "       WHEN coalesce(old.eventId, '') <> '' THEN old.eventId "
                "       ELSE old.url END, old.content, old.createdAt, "
                "  CASE WHEN coalesce(new.id, '') <> '' THEN new.id "
                "       WHEN coalesce(new.eventId, '') <> '' THEN new.eventId "
                "       ELSE new.url END, new.status, new.content, new.createdAt, "
                "  s.id, s.name, s.subjectKind, "
                "  es.id, es.name, es.subjectKind, "
                # #2294: the legacy flag half of the terminal vocabulary, appended
                # LAST so the 0-17 index mapping above is untouched. The reader
                # that EXCLUDES on it (``_terminal_excluded``) and the reader that
                # must MARK it (the ask lane's D8 gate / ``to_dict``) now read the
                # same fact.
                "  coalesce(n.outdated, false), "
                # #1423: the Subject's own lifecycle status, appended AFTER #2294's
                # index-18 flag so neither addition shifts the other's mapping.
                "  s.status, es.status, "
                # #2350 (E-prec): the per-end precision declaration, appended
                # LAST so every index above is untouched. Read into the additive
                # precision block by ``window_read_fields`` below.
                "  n.validFromPrecision, n.validToPrecision, "
                # #14721: the SUCCESSOR's provenance, appended at index 23 so every
                # index above is untouched (the #2294 / #1423 / #2350 rule this query
                # already follows). The label contract is "what superseded it,
                # WHEN, and FROM WHICH SOURCE"; `superseded_by.id` /
                # `content_snippet` already answered the first, and the row's own
                # window the second — but nothing readable named the source that
                # established the correction. Read BOTH provenance spellings, the
                # rule `ended._SUCCESSOR_PROPS` states for the successor carrier:
                # the camel `sessionId` is what capture writes and the snake
                # `session_id` is the spelling `create_point(session_id=…)` writes,
                # so a read that looked at one would report no source for a record
                # whose other spelling names it.
                "  coalesce(new.sessionId, new.session_id), "
                # #14796: the POSITION axis, appended AFTER #14721's column for the
                # same reason every addition above was — every index already in use
                # is untouched, so this pair takes 24/25 and its reader below reads
                # THOSE. The reader that decides CURRENCY from this map
                # (`time_aware.is_stale_entry`, via `prefer_latest_ids`) reads both
                # axes; without the columns it could only read the word, so a claim
                # ended by `isClosed` / a `terminal` slot kept its page slot as
                # current.
                # MERGE NOTE (#14801): both sides appended their column "LAST" and
                # both would have taken index 23 (this PR's own pair at 23/24). Both
                # intents are kept — the column `main` already landed against keeps
                # 23, so its consumer above needs no change, and this PR's pair,
                # being the newer addition, takes 24/25 with its reader moved to
                # match. This ordering is WRITTEN here, not inherited from either
                # side.
                "  coalesce(n.isClosed, false), n.pipelineSlot"
            )
            rows = graph.ro_query(
                match + _decoration_return(columns, snapshots),
                params={"ids": unpinned_ids},
                timeout=_DECORATION_TIMEOUT_MS,
            ).result_set
            all_rows.extend(_decoration_rows(rows, snapshots))

        for row in all_rows:
            pid = row[0]
            st = out.setdefault(pid, {
                "status": row[1] or "",
                "outdated": bool(row[18]) if len(row) > 18 else False,
                # #14796: the position markers, at the indices the merged
                # RETURN list gives them (24/25, after #14721's index-23 column).
                "isClosed": bool(row[24]) if len(row) > 24 else False,
                "pipelineSlot": row[25] if len(row) > 25 else None,
                "superseded_by": None,
                "supersedes": [],
                "subject": None,
            })
            # E6 (#1538) D5/D7: promoted window fields — additive, absent
            # when undated (open window ⇒ no marker, byte-identical
            # rendering). Written by supersede_point/invalidate_point (D2).
            # #9741 review P3-2: ``row[k] or None`` erased a PRESENT FALSY bound
            # into ABSENCE — ``valid_from = 0`` is a legal epoch instant (the
            # write boundary orders it; ``tests/test_validity_windows.py`` pins
            # it as "a real start"), and it left here as ``None`` while
            # ``valid_from_present`` said True and ``valid_from_precision`` said
            # ``"day"``. Every renderer downstream then said "no window" beside
            # that precision. ``""`` is NOT in that class: it is the write
            # path's own spelling of "no bound" (``retrieval._bound_present``
            # reads a blank string as absent), so it keeps normalising to
            # ``None``. Absence and the blank spelling collapse; a NUMBER — at
            # any value — survives.
            st.setdefault("valid_from", None if row[2] in (None, "") else row[2])
            st.setdefault("valid_to", None if row[3] in (None, "") else row[3])
            st.setdefault("expired_at", None if row[4] in (None, "") else row[4])
            # #2350 (E-prec): the additive precision block, resolved by the ONE
            # read-projection home so search/recall annotation cannot drift
            # from ``get_historical_knowledge``/``assembly``. The bounds are
            # passed RAW: ``window_read_fields``' presence gate is
            # ``is not None``, so a falsey-but-present bound — ``""``, ``0`` —
            # is a REAL bound and its key is still emitted. Since #9201 a bound
            # that cannot be ordered reports ``None`` on BOTH ends — and since
            # #9244 that holds for a caller-DECLARED token too: a declaration
            # ANNOTATES a bound, it cannot summon one, so a ``year`` declared on
            # ``"TBD"`` reads ``None`` rather than resurrecting a start the
            # #6140 ruling reads as never recorded (the write boundary still
            # STORES the pair; refusing it there is the owner's contract call
            # #9244 leaves open). That is how this surface stops disagreeing
            # with the #6140 start gate in ``sdk._covers`` (an unorderable start
            # is an OPEN start there): neither derives a precision from a value
            # it cannot order.
            # Pre-normalizing with
            # ``or None`` here made the same stored window read ``day`` in
            # assembly / ``get_historical_knowledge`` and ``None`` here — the
            # exact cross-surface drift this module exists to prevent.
            _wf = window_read_fields(
                row[2], row[3],
                row[21] if len(row) > 21 else None,
                row[22] if len(row) > 22 else None,
            )
            st.setdefault("valid_from_precision", _wf["valid_from_precision"])
            st.setdefault("valid_to_precision", _wf["valid_to_precision"])
            st.setdefault("end_state", _wf["end_state"])
            # #9201: each end's presence, carried separately from its
            # precision. A present-but-unorderable bound resolves to precision
            # ``None``, so the resolved precision can no longer double as "this
            # point has that bound" — the surface's emit gate would then drop
            # the key here only (the #2350 review-P2 drift, now on both ends).
            # The raw column is the presence datum; the promoted WINDOW field
            # collapses only ABSENCE and the blank "no bound" spelling to
            # ``None`` (a stored NUMBER is kept at any value — ``0`` is the
            # epoch instant, #9741 review P3-2), so presence and value can
            # differ for a bound that is blank here.
            st.setdefault("valid_from_present", row[2] is not None)
            st.setdefault("valid_to_present", row[3] is not None)
            old_id, old_content, old_created = row[5], row[6], row[7]
            new_id, new_status, new_content, new_created = row[8], row[9], row[10], row[11]
            if (
                old_id
                and (vis is None or is_id_visible(old_id, vis))
                and old_id not in {s["id"] for s in st["supersedes"]}
            ):
                st["supersedes"].append({
                    "id": old_id,
                    "content_snippet": (old_content or "")[:120],
                    "created_at": old_created,
                })
            if new_id and (vis is None or is_id_visible(new_id, vis)):
                cand = {
                    "id": new_id,
                    "content_snippet": (new_content or "")[:120],
                    "created_at": new_created,
                }
                # #14721: WHEN it was superseded and FROM WHICH SOURCE, on the
                # label itself rather than left for the caller to derive from
                # two distant fields. `validTo` is the bound `supersede_point`
                # CLOSES (E6 #1538 D2/D5), so it IS the supersession instant for
                # this row; the successor's `sessionId` is the document the
                # correction came from. PRESENT-ONLY, per the additive rule:
                # an undated window or an unsourced successor emits no key, so
                # a legacy decoration stays byte-identical.
                if row[3] not in (None, ""):
                    cand["superseded_at"] = row[3]
                if len(row) > 23 and row[23]:
                    cand["source"] = row[23]
                # A retracted correcting point is NOT superseding authority.
                if new_status == "retracted":
                    pass
                elif st["superseded_by"] is None or _created_sort_key(new_created) > _created_sort_key(
                        st["superseded_by"].get("created_at")):
                    st["superseded_by"] = cand
            # Subject: own aboutSubject wins; event's is the ≤1-hop fallback.
            # #1423: the Subject's own `status` rides the decoration so a
            # consumer can see that the subject has since been superseded
            # WITHOUT the point's provenance disappearing — the ONTOLOGY
            # §4.2/§12 doctrine is `superseded, never deleted`, and a point
            # about a reorganized team remains a true record of that turn.
            # Additive: the key is present on every row, so existing consumers
            # reading id/name/kind are unaffected.
            #
            # The VALUE is `status_as_reported`, not `or ""` (#9974 R1 review
            # P2, third site): a status-less Subject is the ORDINARY shape since
            # R1 (the fold seeds `status=$st`), and absent has always READ live
            # — so rendering `""` here would report a live team as having no
            # lifecycle state, and a consumer comparing `== "live"` would start
            # seeing a None-shaped deformation. Both arms are `:Subject`-anchored
            # by construction, so the `:Event` carve-out cannot apply.
            #
            # The POINT's own `status` in the payload above keeps `or ""`: the
            # Point fold still writes `coalesce($st, n.status, 'live')`, so
            # that row was never absent and this change does not reach it.
            s_id, s_name, s_kind = row[12], row[13], row[14]
            es_id, es_name, es_kind = row[15], row[16], row[17]
            # #9974 R1 review: the short-row fallback is ABSENT (None), not
            # `""` — `status_as_reported("")` reports `""` (a stored empty
            # value) while `status_as_reported(None)` reports `live`, and these
            # arms are `:Subject`-anchored, so a short row must not read as
            # "this team has no lifecycle state".
            s_status = row[19] if len(row) > 19 else None
            es_status = row[20] if len(row) > 20 else None
            if (
                st["subject"] is None
                and s_id
                and (vis is None or is_id_visible(s_id, vis))
            ):
                st["subject"] = {"id": s_id, "name": s_name or "",
                                 "kind": s_kind or "",
                                 "status": status_as_reported(s_status)}
            elif (
                st["subject"] is None
                and es_id
                and (vis is None or is_id_visible(es_id, vis))
            ):
                st["subject"] = {"id": es_id, "name": es_name or "",
                                 "kind": es_kind or "",
                                 "status": status_as_reported(es_status)}
        if outcome is not None:
            outcome["executed"] = True
            outcome["failed"] = False
    except Exception:
        if outcome is not None:
            outcome["executed"] = False
            outcome["failed"] = True
        logger.warning("Epistemic-state fetch failed", exc_info=True)

    return out


# ── TF-IDF fallback (in-memory, from embeddings.py) ─────────────────────────

# ── Relationship / Traversal filters (#7846) ──────────────────────────────────

def filter_by_relationship(
    graph,
    point_ids: list[str],
    predicate: str,
    target_id: str,
    entity_type: str = "point",
    id_field: str = "id",
) -> list[str]:
    """Post-filter: keep only points connected to target_id via operator with label=predicate.

    Operators are middle entities — Product→(op:contains)→Feature = 2 graph hops.
    Traversal: point <-[IMPL]-(op {label:predicate})-[IMPL]-> target.
    Returns filtered list of point IDs (subset of input).
    """
    if not point_ids or not predicate or not target_id:
        return []
    # Relationship filters only make sense for Point-backed entities — the chain
    # always traverses operator edges, which only connect Points. Bail early
    # with a warning instead of silently returning empty for unsupported types.
    if entity_type not in ("point", "operator"):
        logger.warning("Relationship filters not supported for entity_type=%s", entity_type)
        return []
    try:
        # Operators are Points with is_operator=true — no Operator label exists (#148).
        # Map both point and operator to the Point label, mirroring
        # run_fts_query / run_structural_query label logic.
        label = "Point"
        is_operator_clause = " AND n.is_operator = true" if entity_type == "operator" else ""
        cypher = (
            # #6976: the id predicate is DROPPED by FalkorDB 6.0.0 when a later
            # plain MATCH re-binds `n` as a pattern endpoint — the query then
            # returns OTHER points' rows, a silent filter BYPASS rather than an
            # empty read (measured: 5 rows, 4 with foreign ids). The `WITH n`
            # below is LOAD-BEARING: it keeps the predicate bound. Do not remove.
            f"MATCH (n:{label}) WHERE n.{id_field} IN $ids{is_operator_clause} "
            f"WITH n "
            f"MATCH (n)<-[r1:hasPart|IMPL|NAND]-(op:Point {{is_operator:true, label:$pred}})"
            f"-[r2:hasPart|IMPL|NAND]->(t:{label} {{{id_field}: $tid}}) "
            f"RETURN DISTINCT n.{id_field}"
        )
        rows = graph.query(
            cypher,
            params={"ids": point_ids, "pred": predicate, "tid": target_id},
        ).result_set
        return [row[0] for row in rows]
    except Exception:
        logger.warning("Relationship filter failed — returning empty", exc_info=True)
        return []


def filter_by_traversal_predicate(
    graph,
    point_ids: list[str],
    predicate: str,
    entity_type: str = "point",
    id_field: str = "id",
) -> list[str]:
    """Post-filter: keep only points that participate in ANY operator with label=predicate.

    Points are matched if they are either the source or target of an operator
    carrying the given predicate label. Returns filtered list of point IDs.
    """
    if not point_ids or not predicate:
        return []
    # Traversal predicate filters only make sense for Point-backed entities —
    # the chain always traverses operator edges, which only connect Points.
    # Bail early with a warning instead of silently returning empty for
    # unsupported types.
    if entity_type not in ("point", "operator"):
        logger.warning(
            "Traversal predicate filters not supported for entity_type=%s", entity_type
        )
        return []
    try:
        # Operators are Points with is_operator=true — no Operator label exists (#148).
        # Map both point and operator to the Point label, mirroring
        # run_fts_query / run_structural_query label logic.
        label = "Point"
        is_operator_clause = " AND n.is_operator = true" if entity_type == "operator" else ""
        cypher = (
            # #6976: load-bearing `WITH n` — without it FalkorDB 6.0.0 drops the id
            # predicate at the re-binding MATCH below and the function returns
            # FOREIGN rows (measured: 170 rows, 169 foreign).
            f"MATCH (n:{label}) WHERE n.{id_field} IN $ids{is_operator_clause} "
            f"WITH n "
            f"MATCH (n)<-[r:hasPart|IMPL|NAND]-(op:Point {{is_operator:true, label:$pred}}) "
            f"RETURN DISTINCT n.{id_field}"
        )
        rows = graph.query(
            cypher,
            params={"ids": point_ids, "pred": predicate},
        ).result_set
        return [row[0] for row in rows]
    except Exception:
        logger.warning("Traversal predicate filter failed — returning empty", exc_info=True)
        return []


def fallback_tfidf(query: str, points: list[dict], limit: int = 10,
                   *, force_sparse: bool = False) -> list[dict]:
    """Last-resort TF-IDF fallback when all FalkorDB strategies fail.

    points should be dicts with at least 'id', 'content', 'pointKind'.

    R2 (#1541) D4: the indexed text is ``sparse.point_index_text``
    — content ∪ search_keys (∪ quote, #11682) — the embedded-stack counterpart
    of the real backend's multi-field Point FTS index (surface-11 normalization
    is a shared code path via tortoise.sparse, not a magic parity layer). Points
    dicts from ``self.query`` carry ``search_keys`` when present (additive;
    absent → byte-identical to the pre-R2 path). The returned payload keeps
    the REAL content (the alias text is index-only, never surfaced).

    #11682: the join reads ``POINT_INDEX_TEXT_FIELDS``, so a Point dict that
    carries ``quote`` contributes it too — the SAME field set the real
    backend's FTS index is declared on. A dict without ``quote`` is unchanged
    (absent contributes nothing), so every pre-#11682 caller stays
    byte-identical.

    #2678: ``force_sparse=True`` forwards to ``search_points`` so the caller
    gets the DETERMINISTIC token-overlap scorer and the ``match_source="tfidf"``
    label is true even when an embedder is cached. The default (``False``) is
    the production contract and is UNCHANGED — ``search_points`` resolves the
    embedder and the #5275 armed refusal is raised while it does.

    #5275: under ``TORTOISE_EMBEDDING_MODEL_REQUIRED=1`` this function
    PROPAGATES :class:`~tortoise.exceptions.EmbedderUnavailableError` instead
    of logging it into ``[]`` — an empty result is a read result too, and the
    quietest possible outcome is indistinguishable from "nothing matched".
    With the flag unset the historical degrade is unchanged.
    """
    from .exceptions import EmbedderUnavailableError
    try:
        from tortoise.embeddings import search_points

        from .sparse import point_index_text
        meta = {p["id"]: p for p in points if p.get("id")}
        # R2: alias text is index-only — restore the real content on the
        # results (search_points echoes the dicts it was handed).
        real_content = {p["id"]: p.get("content", "") for p in points if p.get("id")}
        indexed = [
            {**p, "content": point_index_text(p)}
            for p in points
        ]
        results = search_points(query, indexed, threshold=0.0, limit=limit,
                                force_sparse=force_sparse)
        # #16914/#15555: zero-score TF-IDF rows are not matches and must not
        # pad the result page; prune them before the caller's limit.
        results = [
            r for r in results
            if float(r.get("similarity") or 0.0) > 0.0
        ][:limit]
        for r in results:
            r["content"] = real_content.get(r["id"], r["content"])
        # #16914: expose the raw score on the arm that produced it — dense
        # embedder cosine on ``vector``, sparse lexical TF-IDF on ``fts``.
        # Rows without an arm mark (legacy/mocked dicts) are the sparse leg.
        return [
            SearchResult(
                id=r["id"],
                content=r["content"],
                point_kind=meta.get(r["id"], {}).get("pointKind", ""),
                scores=SearchScores(
                    fts=(r["similarity"]
                         if r.get("score_arm", "fts") == "fts" else None),
                    vector=(r["similarity"]
                            if r.get("score_arm") == "vector" else None),
                    structural=None, rrf=r["similarity"]),
                match_source="tfidf",
                ep=None,
                # A5 (#2070): the ask-lane evidence-boost mark rides the
                # embedded fallback hits too (``self.query`` nodes carry
                # ``has_answer``; absent = False).
                has_answer=bool(meta.get(r["id"], {}).get("has_answer")),
                # ⛔ No ``source_ref``/``captured_at`` here — this tier is a
                # no-op for TORTOISE_SEARCH_PROVENANCE; see the KNOWN
                # LIMITATION note on ``search_provenance_enabled`` above.
            ).to_dict()
            for r in results
        ]
    except EmbedderUnavailableError:
        # #5275: this tier's rows ARE a read result, so a REQUIRED process
        # must not be handed the quietest possible outcome — an empty list.
        # ``search_points`` resolves the embedder without a handler, so under
        # ``TORTOISE_EMBEDDING_MODEL_REQUIRED=1`` the named refusal lands here;
        # re-raise it ahead of the generic handler instead of logging it into
        # ``[]`` (which is indistinguishable from "nothing matched").
        raise
    except Exception as e:
        logger.error("TF-IDF fallback failed: %s", e)
        return []


_FTS_DENSE_LABELS: dict[str, str] = {
    "point": "Point",
    "object": "Object",
    "event": "Event",
}


def score_fts_only_dense_similarity(
    graph: Any,
    entity_type: str,
    ids: list[str] | tuple[str, ...],
    query_vec: list[float] | tuple[float, ...],
    *,
    timeout_ms: int | None = None,
) -> dict[str, float]:
    """Compute exact dense cosine similarity for embedded FTS-only survivors (#17346).

    When hybrid search runs both FTS and vector legs, embedded candidates whose
    cosine similarity falls below vector top-K arrive as FTS-only hits with
    ``scores.vector = None``. Scoring those few survivors (<= limit) against the
    already-encoded query vector restores monotonic dense corroboration while
    leaving truly un-embedded nodes (``n.embedding IS NULL``) absent (``None``).
    """
    label = _FTS_DENSE_LABELS.get(entity_type)
    if label is None or not ids or not query_vec:
        return {}
    if entity_type == "event":
        where_id = "(n.eventId IN $ids OR (n.eventId IS NULL AND n.id IN $ids))"
        id_ret = "coalesce(n.eventId, n.id)"
    else:
        where_id = "n.id IN $ids"
        id_ret = "n.id"
    try:
        qvec = [float(x) for x in query_vec]
    except (TypeError, ValueError):
        return {}
    if not qvec:
        return {}
    from .vector_write import stored_embedding_vector_expr

    vec_expr = stored_embedding_vector_expr("n", query_dim=len(qvec))
    cypher = (
        f"MATCH (n:{label}) WHERE {where_id} AND n.embedding IS NOT NULL "
        f"WITH {id_ret} AS eid, {vec_expr} AS emb "
        "WHERE emb IS NOT NULL "
        "WITH eid, vec.cosineDistance(emb, vecf32($qvec)) AS dist "
        "WHERE dist IS NOT NULL "
        "RETURN eid, dist"
    )
    q_kwargs: dict[str, Any] = {"params": {"ids": list(ids), "qvec": qvec}}
    if timeout_ms is not None:
        q_kwargs["timeout"] = timeout_ms
    try:
        rows = graph.query(cypher, **q_kwargs).result_set
    except Exception:
        logger.debug(
            "score_fts_only_dense_similarity skipped (%s)",
            entity_type,
            exc_info=True,
        )
        return {}
    out: dict[str, float] = {}
    for row in rows or ():
        if not row or row[0] is None or row[1] is None:
            continue
        try:
            dist = float(row[1])
        except (TypeError, ValueError):
            continue
        if math.isnan(dist) or math.isinf(dist):
            continue
        # FalkorDB vec.cosineDistance returns 1 - cosine in [0, 2] (#5583).
        sim = max(0.0, min(1.0, 1.0 - dist))
        eid = str(row[0])
        prev = out.get(eid)
        if prev is None or sim > prev:
            out[eid] = sim
    return out
