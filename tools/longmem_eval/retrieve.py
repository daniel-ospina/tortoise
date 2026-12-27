"""Hybrid retrieval per LongMemEval question (issue #1144, axis 2).

Routes each question through the repo's production hybrid search
(``TortoiseSDK.tortoise_fts_query`` — RRF fusion of FTS + vector + structural
with the TF-IDF degradation fallback, so embedded/CI runs degrade gracefully
and Docker/HNSW runs use the full stack). The retrieved pool covers BOTH the
epistemic turn points and the raw verbatim session transcripts — the
"graph + raw sessions" hybrid the design-locked axis-2 protocol calls for.

Reported per question:
  * session-level recall@k  — fraction of ``answer_session_ids`` (evidence
    sessions) that appear among the top-k retrieved points' sessions,
  * turn-level recall@k      — fraction of evidence-MARKED points
    (``has_answer``) among the top-k; the numerator counts extracted
    points only (``pointKind <> 'session-transcript'``, D5 #1540) so raw
    chunks can never inflate turn recall against the points-only
    denominator; when the graph has no marks but the dataset has evidence
    turns, falls back to the deterministic evidence-turn ids (honest
    attribution per leg),
  * evidence recall@k        — the extractor's recall contribution: marked
    extracted points surfaced / marked extracted points total (same
    marked-set accounting as turn-level when marks exist; ``None`` when
    the graph has zero marks). N/A semantics (M6, #1526): ``None`` when
    the denominator is EMPTY — "no evidence exists" stays distinguishable
    from "evidence exists but never surfaces" (#1369),
  * chunk evidence recall@k  — the M6 raw-chunk containment view (R1
    #1540): containment-marked raw chunks surfaced / marked chunks total;
    granularity-aware by construction,
  * context tokens           — estimated LLM tokens of the budget-capped
    rank-interleaved context handed to the reader (whitespace tokens + 10%
    markup allowance; the estimator is recorded in report provenance),
  * retrieval latency ms.

R1 #1540 (epic #1509): candidates are fetched at the ``pool_size`` depth
(default 120, knob ``TORTOISE_LME_POOL_SIZE`` — #1947: deepened from R1's
``max(ks) * 3`` = 60 so marked evidence points ranked below rank 60 can
enter the pool; the deepest recall horizon ``max(ks)`` is always the
floor), the pool is deduped per-session (``max_chunks_per_session`` raw
chunks per session, rank order — E2E-1).

#1745 (epic #1509): ``_assemble_context`` builds the budget-capped,
RANK-INTERLEAVED context (C1 — replaces R1's points-first UX decision 3,
which starved raw chunks from the reader: all points preceded all chunks
regardless of RRF rank, so any pool with >= top_k points dropped the
chunk leg that retains ~2x the evidence). Pool items render in true RRF
rank order (points and chunks interleaved) bounded by the token budget
AND the ``context_item_cap`` (default 40, knob
``TORTOISE_LME_CONTEXT_ITEMS``); TR questions keep the pinned
``tr_top_k``=12 item cap (R5 flood control). Recall@k is computed over
the DEDUPED pool (``ret["hits"]`` == the pool — the retrieval contract);
since C1, the pool is an APPROXIMATE upper bound on what the reader
could actually see (the budget walk's skip-not-starve lets a lower-ranked
marked item enter the k-prefix, so ``reader_evidence@k`` can exceed it) —
``reader_evidence@k`` (C4) is the independent reader-surface measure.

C2 (#1745): the evidence-mark boost (``_apply_evidence_boost``) re-ranks
marked hits up by a stable rank offset BEFORE ``_recall_metrics`` so the
pool-based ``evidence_recall@k`` honestly measures the boosted pool;
marks are recomputed at read time (``evidence.mark_for``) so the
#1763 answer-string marks (the point carries the GOLD ANSWER — the
strongest, answer-precise class, #1945) get the highest boost, verbatim/
raw-chunk marks the full boost, and source-session-only marks a reduced
one. OFF by default in code (env ``TORTOISE_LME_EVIDENCE_BOOST``
or the explicit ``evidence_boost`` flag enables it) — the plan's default
decision: ON only for the re-validation run. #1945: the retrieval leg
additionally emits the HONEST answer-availability metric per outcome
(``answer_string_evidence_recall@k`` — mark (d), over the effective pool)
that report.py aggregates alongside the legacy evidence_recall@k.
"""
# ═════════════════════════════════════════════════════════════════════════
# ══ HARNESS PURPOSE — READ THIS FIRST ════════════════════════════════════
# tools/longmem_eval/ is a THIN MEASUREMENT LAYER over the product
# (tortoise/): the eval calls the product's OWN engine
# (TortoiseSDK.tortoise_fts_query, extractor_v2, model_adapters) and
# measures it — there is no parallel eval retrieval stack. Quality
# improvements therefore belong IN tortoise/ (that is what ships to
# customers). Eval-only quality knobs are DOCUMENTED DEBT: each carries a
# PRODUCT-PARITY NOTE at its site naming the product default (with
# file:line), why it is eval-only, and the tracking issue for shipping it.
# See docs/audit/2026-08-29-product-cohesion.md for the full audit.
# ═════════════════════════════════════════════════════════════════════════
from __future__ import annotations

import sys

# #5128: refuse a <3.12 interpreter before the imports below — a module-level
# 3.11+-only import (`from datetime import UTC`) would fail first (D9 shape).
if sys.version_info < (3, 12):  # noqa: UP036 — intentional RUNTIME guard
    raise SystemExit(
        f"tools/longmem_eval/retrieve.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]})"
    )

import logging
import math
import os
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from tortoise import search_engine
from tortoise.commit_schema import verbatim_span_hash  # #2684: span content identity
from tortoise.coverage_loop import (  # C3-1 (#2519, #2567): product loop rules
    DEFAULT_LOOP_GUARD_WINDOW as _LOOP_WINDOW,
)
from tortoise.coverage_loop import _calendar_date, facet_window_bounds
from tortoise.embeddings import EmbeddingModel
from tortoise.retrieval import (
    DEFAULT_CONTEXT_ITEM_CAP,
    DEFAULT_CONTEXT_TOKEN_CAP,
    DEFAULT_EVIDENCE_BOOST_ANSWER_STRING,
    DEFAULT_EVIDENCE_BOOST_SOURCE,
    DEFAULT_EVIDENCE_BOOST_VERBATIM,
    DEFAULT_MAX_CHUNKS_PER_SESSION,
    DEFAULT_POOL_SESSION_CAP,
    DEFAULT_POOL_SIZE,
    SESSION_TRANSCRIPT_KIND,
    _has_claim_text,  # #3594 — the seed must mirror the reader's #2978 skip
    _validity_marker,  # noqa: F401 — re-exported for the eval tests
    render_context,
    resolve_pool_size,
    session_key_of,  # #10540 — the SPLICE must key the pool the same way the SEED does
)
from tortoise.retrieval import (
    TOKEN_ESTIMATOR as _TOKEN_ESTIMATOR,  # noqa: F401
)
from tortoise.retrieval import (
    apply_evidence_boost as _apply_evidence_boost,
)
from tortoise.retrieval import (
    assemble_context as _assemble_context,
)
from tortoise.retrieval import (
    assemble_session_context as _assemble_session_context,
)
from tortoise.retrieval import (
    dedup_pool as _dedup_pool,
)
from tortoise.retrieval import (
    estimate_tokens as _estimate_tokens,
)
from tortoise.retrieval import (
    guard_and_recap_pool as _guard_and_recap_pool,
)
from tortoise.retrieval import (
    is_raw_chunk as _is_raw_chunk,
)
from tortoise.retrieval import (
    package_evidence_pool as _package_evidence_pool,
)
from tortoise.sdk import TortoiseSDK
from tortoise.session_reinjection import (  # C4 (#2517): product rules
    DEFAULT_REINJECTION_PER_SESSION,
    DEFAULT_REINJECTION_SEED_SESSIONS,
    DEFAULT_REINJECTION_SEED_WINDOW,
    DEFAULT_REINJECTION_TOTAL_ITEMS,
    _is_real_session_id,  # #10540 R11 — the splice's ANCHOR MAP needs it
)

from . import encode_cache, evidence
from .errors import fatal_census
from .ingest import EXTRACTION_POINT_KIND, event_props_for_hits, point_props_for_hits

# ── #1349 vector arm: exceptions, nDCG/P metrics, vector_search ────────────
#: The runner aborts a config run with this exit code when the graph has zero
#: embedding-bearing points (empty recall is indistinguishable from a legit
#: no-hit — never reported as a result).
MODEL_ENCODE_FAILED_EXIT = 4


class ModelEncodeFailedError(RuntimeError):
    """The graph has zero embedding-bearing points (MODEL_ENCODE_FAILED).

    Raised by :func:`vector_search` at search time — an empty recall is
    indistinguishable from a legit no-hit and must never be reported as
    such; the runner aborts that config run with a distinct exit code.
    """


class VectorBreakerOpenError(RuntimeError):
    """The vector circuit breaker is OPEN (or ``run_vector_query`` raised).

    Caught by the runner's dropped-question accounting: excluded from the
    means, count surfaced (``dropped.breaker_open``).
    """


def dcg_at_k(gains: list[float], k: int) -> float:
    """Discounted cumulative gain over ``gains[:k]`` with log2(i+2) discount."""
    return sum(g / math.log2(i + 2) for i, g in enumerate(gains[:k]))


def ndcg_at_k(ranked_ids: list[str], evidence_ids: set[str], k: int = 10) -> float:
    """Binary-gain nDCG@k over the ranked retrieved ids.

    gain = 1 for a retrieved turn that is a ``has_answer`` evidence turn else
    0; position discount log2(i+2); IDCG = the ideal ranking with all evidence
    turns first, capped at k. Zero-evidence-turn questions -> 0.0 (included in
    the mean — matches turn_recall@10's report default).
    """
    if not evidence_ids:
        return 0.0
    gains = [1.0 if pid in evidence_ids else 0.0 for pid in ranked_ids[:k]]
    idcg = dcg_at_k([1.0] * min(len(evidence_ids), k), k)
    if idcg == 0.0:
        return 0.0
    return dcg_at_k(gains, k) / idcg


def precision_at_k(ranked_ids: list[str], evidence_ids: set[str], k: int) -> float:
    """Precision@k: fraction of the top-k retrieved ids that are evidence
    turns (0.0 when there are no evidence turns)."""
    if k <= 0:
        return 0.0
    top = ranked_ids[:k]
    if not top:
        return 0.0
    return len(set(top) & evidence_ids) / k


def _count_embedded_points(proj) -> int:
    """n(embedding IS NOT NULL) over the per-question graph's Points."""
    rows = proj.g.query(
        "MATCH (n:Point) WHERE n.embedding IS NOT NULL RETURN count(n)"
    ).result_set
    if not rows:
        return 0
    try:
        return int(rows[0][0])
    except (TypeError, ValueError, IndexError):
        return 0


#: Elevated vector-search timeout (ms). The search_engine default (500ms) plus
#: the per-strategy circuit breaker trips on large haystacks and returns [] —
#: indistinguishable from recall 0. The in-repo hard tier uses 5000ms.
VECTOR_TIMEOUT_MS = 5000

# ── #1786 (R5): eval retrieval budget via the existing elevation seam ────
#: The eval's HYBRID-arm collective retrieval deadline (ms) — threaded into
#: ``tortoise_fts_query(_elevated_timeout_ms=...)`` → ``degradation_chain``
#: (per-strategy server timeout + the ``as_completed`` deadline). Derived
#: from the healthy baseline (p95 82 ms / max 128 ms) + the issue target
#: p95 ≤ 2 s minus ~500 ms collection-overhead headroom. The SDK default
#: stays 500 ms (``tests/bench/test_degradation_chain.py`` untouched). The
#: VECTOR arm is deliberately 3.3x more permissive (``VECTOR_TIMEOUT_MS``,
#: ``retrieve.py:150-153`` precedent) and is UNAFFECTED by this budget.
# ══ PRODUCT-PARITY NOTE (eval-only) ══════════════════════════════════════
# This is a QUALITY knob that lives in the eval harness and is NOT wired
# into the product (tortoise/) path.
#   Product default: 500 ms degradation cap — sdk.tortoise_fts_query
#       applies ``timeout_ms=int(_elevated_timeout_ms or 500)``
#       (tortoise/sdk.py:9771); the ``_elevated_timeout_ms`` seam is
#       PRIVATE, benchmark-only (#316).
#   Why eval-only:   #1786 (R5) lifts the eval's hybrid-arm budget to
#       1500 ms (p95 ≤ 2 s target) so deep-pool retrieval isn't truncated
#       by the product's interactive-latency cap. The product keeps
#       500 ms by design.
#   Ship-to-product: not applicable — a product budget change is a
#       latency decision, not a parity gap; no tracking issue filed.
#   Rationale:       eval-only measurement budget — the harness measures
#       the product as-is plus eval elevation, never silently.
# ═════════════════════════════════════════════════════════════════════════
EVAL_RETRIEVAL_BUDGET_MS = 1500
#: The SDK-default collective cap (sdk.py ``_elevated_timeout_ms or 500``)
#: — recorded in the report methodology when the eval does not elevate.
DEFAULT_RETRIEVAL_BUDGET_MS = 500


def _encode_query_vec(query: str) -> list[float]:
    """Encode the query via the injected model (EmbeddingModel singleton).

    ``tools.embedder_probe.inject_model`` replaces the sentence-transformers
    symbol BEFORE the first ``EmbeddingModel.get()``, so the singleton IS the
    candidate model. Routed through the disk-persisted encode cache when one
    is active (model-keyed — no cross-model contamination)."""
    model = EmbeddingModel.get()
    if model is None:
        raise ModelEncodeFailedError(
            "query encoding failed: EmbeddingModel.get() returned None "
            "(degraded to TF-IDF) — refusing to run the vector arm")
    return encode_cache.encode_query(model, query)


def vector_search(sdk: TortoiseSDK, query: str, limit: int) -> list[tuple[str, float]]:
    """Vector-only retrieval over the question's ingested graph.

    Returns raw ``(id, score)`` tuples from ``search_engine.run_vector_query``
    — the HNSW ``queryNodes`` branch in ``--db``/server mode, brute-force
    euclideanDistance in embedded mode. NEVER calls ``tortoise_fts_query``.

    Raises:
        ModelEncodeFailedError: the graph has zero embedding-bearing points
            (MODEL_ENCODE_FAILED — aborts the config run).
        VectorBreakerOpenError: the vector circuit breaker is open or
            ``run_vector_query`` raised.
    """
    proj = sdk._get_proj()
    if _count_embedded_points(proj) == 0:
        raise ModelEncodeFailedError(
            "MODEL_ENCODE_FAILED: graph has 0 embedding-bearing Points — the "
            "injected embedder degraded at ingest; aborting the vector arm "
            "(refusing to report empty recall as a result)")
    if search_engine._breaker("vector").is_open():
        raise VectorBreakerOpenError(
            "vector circuit breaker is OPEN — question dropped from the "
            "vector arm (surfaced via dropped-question accounting)")
    qvec = _encode_query_vec(query)
    breaker = search_engine._breaker("vector")
    fails_before = breaker._fails
    try:
        res = search_engine.run_vector_query(
            proj.g, qvec, limit,
            is_embedded=getattr(proj, "_is_embedded", True),
            vector_index_api=getattr(proj, "_vector_index_api", None),
            timeout_ms=VECTOR_TIMEOUT_MS,
        )
    except VectorBreakerOpenError:
        raise
    except Exception as e:
        raise VectorBreakerOpenError(
            f"run_vector_query raised for the question: {e!r}") from e
    if breaker._fails > fails_before or breaker.is_open():
        raise VectorBreakerOpenError(
            "vector query failed/breaker tripped during the call — question "
            "dropped from the vector arm (surfaced via dropped-question "
            "accounting)")
    return res


# token-count estimator: rough LLM token ≈ whitespace tokens, plus markup
# allowance for role prefixes/JSON. Documented in report provenance.
# ── retrieval-quality constants/functions — WIRED: the PRODUCT owns them ──
# The pool-depth / context / boost defaults + functions now live in
# ``tortoise/retrieval.py`` (the product inversion,
# fix/invert-retrieval-to-product, docs/audit/2026-08-29-product-cohesion.md
# retrieval PARTIAL section). The eval RE-EXPORTS them unchanged (see the
# ``tortoise.retrieval`` import at the top of this module) and passes its
# measurement knobs (TORTOISE_LME_*) through the product's resolution and
# boost functions — there is no parallel eval copy.
# ══ PRODUCT-PARITY NOTE (WIRED — shipped to product in this PR) ═════════════════════════════════════════════════════════
# The context-assembly constants (``DEFAULT_CONTEXT_ITEM_CAP``,
# ``DEFAULT_CONTEXT_TOKEN_CAP``, ``DEFAULT_MAX_CHUNKS_PER_SESSION``) and
# the pool-depth default (``DEFAULT_POOL_SIZE`` = 120) are now PRODUCT
# features in ``tortoise/retrieval.py`` (assemble_context / dedup_pool /
# resolve_pool_size) — the product inversion shipped them with
# product-appropriate defaults, and the SDK's ``tortoise_fts_query`` bakes
# the pool floor at 120 (audit G2). The eval measures the product's
# numbers: the pool resolution runs through
# ``tortoise.retrieval.resolve_pool_size`` with the eval's
# ``TORTOISE_LME_POOL_SIZE`` knob; context assembly runs through the
# product's ``assemble_context``/``render_context``.
# ═════════════════════════════════════════════════════════
#: C2 (#1745) / #1945: the evidence-mark boost MULTIPLIER KNOBS the eval
#: threads into the product's ``apply_evidence_boost`` (the product owns
#: the boost transform + its defaults; the eval's per-class env knobs
#: ``TORTOISE_LME_EVIDENCE_BOOST_ANSWER_STRING`` /
#: ``TORTOISE_LME_EVIDENCE_BOOST_VERBATIM`` /
#: ``TORTOISE_LME_EVIDENCE_BOOST_SOURCE`` resolve eval-side and pass
#: through). The answer-string class (the strongest multiplier, #1945) is
#: a first-class product boost class — OFF by default in both codebases
#: (fail-safe, #1745).
# ══ PRODUCT-PARITY NOTE (WIRED — shipped to product in this PR) ═════════════════════════════════════════════════════════
# The evidence-mark boost is now a PRODUCT method
# (``tortoise.retrieval.apply_evidence_boost`` — position-ceiling rank
# promotion, OFF by default, mark provider injectable). The eval supplies
# its dataset-derived marks (``evidence.mark_for_question`` — read-time
# recompute incl. the gold-answer answer_string class, #1763 mark (d))
# and the knob resolution; the RANK TRANSFORM is the product's. The
# boost remains default-off per the #1745 fail-safe decision.
# ═════════════════════════════════════════════════════════
#: R5 (#1544): TR top_k cap (20→12) — the transcript-flood control for
#: temporal-reasoning questions (9/18 TR losses were reader refusals under
#: ~40k-token floods despite sr@5=1.0). Knob-exposed via ``--tr-top-k``.
DEFAULT_TR_TOP_K = 12

#: #10538: the temporal leg's PLACEMENT knob — ``temporal_leg_fusion_order``
#: has always accepted ``placement`` (``"tail"`` shipped, ``"head"`` the
#: rank-0 counterfactual) but this module never forwarded it, so the
#: counterfactual ``tortoise/temporal_leg.py``'s own docstring declares
#: reproducible for the eval lane — *"`--placement head` on the replay keeps
#: the counterfactual reproducible for the eval lane, where the base is not
#: near-ceiling — that A/B belongs there, not in this default"* — was
#: UNREACHABLE on the eval lane. Measured geometry at #10538
#: (``/tmp/probe_10538_geom.py``, 2026-11-02, ``window=12``/``limit=2``):
#: ``tail`` puts the picks at fused ranks **10–11**, ``head`` at **0–1** —
#: so ``recall_all@5`` (graded on ``hits[:5]``) is structurally unreachable
#: under ``tail`` and reachable under ``head``. Which of the two ships is an
#: OPEN decision (#10538 comment 6574199000); this knob only makes the A/B
#: RUNNABLE, it does not answer it. Default is ``"tail"``, so every existing
#: number is produced by the unchanged path.
TEMPORAL_LEG_PLACEMENTS = ("tail", "head")
DEFAULT_TEMPORAL_LEG_PLACEMENT = "tail"

#: #10538: the leg's NON-EVICTION guard switch — owner ruling 2026-11-07 made
#: non-eviction a HARD CONDITION of the arm (dedupe to unique sessions, a
#: per-session cap, never crop the anchor), so the guard is ON by default and
#: this knob exists only to reproduce a PRE-RULING number byte-for-byte (the
#: committed retention receipt is measured on the unguarded splice).
#: ``TORTOISE_LME_TEMPORAL_LEG_NON_EVICTION=0`` (or ``off``/``false``/``no``)
#: turns it off; anything else — including an absent or unreadable value —
#: resolves ON, because a typo in a run's env must never silently waive a
#: ruling. The stamp lands in ``temporal_leg_stats["non_eviction"]`` and in
#: the run fingerprint, so a guarded row and an unguarded row are never
#: mixed in one checkpoint.
DEFAULT_TEMPORAL_LEG_NON_EVICTION = True

#: Values that turn the guard OFF. Deliberately an explicit allow-list rather
#: than "anything not truthy": the guard's default is ON, so a fail-open
#: parse would turn a typo into a waiver of the ruling.
_TEMPORAL_LEG_NON_EVICTION_FALSY = frozenset({"0", "off", "false", "no"})


def resolve_temporal_leg_non_eviction(explicit: bool | None = None,
                                      env: str | None = None) -> bool:
    """Resolve the #10538 non-eviction guard: explicit arg > env > ON.

    Fail-safe by construction in the direction the ruling requires: only an
    explicit falsy value turns the guard off, so an absent, empty, mistyped
    or unreadable value leaves a hard condition of the arm ENFORCED. An
    explicit ``True``/``False`` wins over the environment (the caller's own
    decision), which is the same precedence
    :func:`resolve_temporal_leg_placement` uses.
    """
    if explicit is not None:
        return bool(explicit)
    if env is None:
        return DEFAULT_TEMPORAL_LEG_NON_EVICTION
    return str(env).strip().lower() not in _TEMPORAL_LEG_NON_EVICTION_FALSY


def non_eviction_applied(trace: dict | None) -> bool:
    """Did the #10538 guard ACTUALLY run on this row? — the GUARD's own answer.

    ``temporal_leg_fusion_order``'s ``guard_trace["applied"]`` is the only
    source. Deriving it from the knobs instead ("the switch resolved ON and the
    placement is not ``head``") reports ``True`` on two shapes where the guard
    never ran, because the guard is scoped to the DATE-WINDOW arm's tail
    placement and to nothing else:

    * the ``#2976`` ANCHOR arm — measured AS-IS, deliberately unguarded, and the
      trace says so (``applied: False``, ``targeting: "anchor"``);
    * an INERT leg — no picks (or weight 0), so the guard was never reached and
      the fusion caller stamps ``applied: False`` on that path too (the key is
      always present; only its VALUE distinguishes "ran" from "not needed").

    The receipt is the ON/OFF reconstruction surface, so a field claiming
    ENFORCEMENT on a row where nothing was enforced is exactly the false PASS
    the deliberate scope declaration in ``temporal_leg_fusion_order`` exists to
    prevent — a reader would take the anchor arm's published numbers as
    guard-clean when they are unguarded by decision.

    ``on`` (the resolved switch) stays reported separately, because the two
    facts differ: the rule can be ON and not have applied to this arm.
    """
    return bool((trace or {}).get("applied"))


def resolve_temporal_leg_placement(explicit: str | None = None,
                                   env: str | None = None) -> str:
    """Resolve the temporal leg's placement: explicit arg > env > ``"tail"``.

    Fail-safe by construction: anything that is not one of
    :data:`TEMPORAL_LEG_PLACEMENTS` (case/space-insensitive) collapses to the
    SHIPPED ``"tail"`` — a typo in a run's env must never silently switch the
    shipped arm to the rank-0 counterfactual, because that would make the
    run's receipt attribute a head-placement number to the shipped path.
    """
    for candidate in (explicit, env):
        if candidate is None:
            continue
        value = str(candidate).strip().lower()
        if value in TEMPORAL_LEG_PLACEMENTS:
            return value
        if candidate is explicit:
            # An INVALID explicit value is a caller bug, not a request to
            # consult the environment: falling through would let a stale
            # exported ``TORTOISE_LME_TEMPORAL_LEG_PLACEMENT`` silently
            # decide the arm for a call that explicitly named a placement it
            # got wrong. Fail safe to the shipped default instead.
            return DEFAULT_TEMPORAL_LEG_PLACEMENT
    return DEFAULT_TEMPORAL_LEG_PLACEMENT

#: #2976: TR session-COMPLETION budget (the granularity half). An admitted
#: session must be the WHOLE session the oracle serves, not the fragments
#: retrieval happened to surface — the measured evidence is that even the arm
#: which DID admit the gold converted only 6/22 because it handed the reader
#: 624 tokens of fragments against the oracle's ~5 012 median. One session is
#: ~1 700 whitespace-tokens on this corpus, so ~5 sessions fill the 8 000-token
#: reader budget: the run seeds the ranked session head and injects up to
#: ``TOTAL`` of their remaining verbatim turn points (``SESSIONS`` seeds,
#: ``PER_SESSION`` each, discovered within the first ``WINDOW`` pool items).
#: All four are knobs — the defaults are the arm's stated configuration, never
#: a ceiling (the product constants stay the C4 re-injection defaults).
DEFAULT_TR_SESSION_COMPLETION_TOTAL = 60
DEFAULT_TR_SESSION_COMPLETION_SESSIONS = 5
DEFAULT_TR_SESSION_COMPLETION_PER_SESSION = 12
DEFAULT_TR_SESSION_COMPLETION_WINDOW = 40


# ── R5 (#1544): TR-constraint detection ─────────────────────────────────────

@dataclass(frozen=True)
class TimeConstraint:
    """A detected temporal shape in a TR question (D5).

    ``kind``: "interval" | "recency" | "ordering" | None
    ``start``: ISO date (interval) | day count (recency) | None
    ``end``: ISO date (interval) | None
    ``anchors`` (#2976): the event/entity phrases the ordering/comparison
    shape compares ("the dog bed for Max", "the training pads for Luna").
    Additive — the pre-#2976 consumers read only kind/start/end, so every
    existing shape is unchanged. An empty tuple means no comparison anchor
    was recovered; the #2976 temporal leg then promotes on session clustering
    inside the resolved date window (#10538), and stays inert when there is
    no window either — it never promotes on date-spread alone.
    """
    kind: str | None
    start: str | None = None
    end: str | None = None
    anchors: tuple[str, ...] = ()


#: recency window unit map (D5): day=1, week=7, month=30.
_UNIT_DAYS = {"day": 1, "week": 7, "month": 30}

# ── #2976: event-referenced ordering/comparison shapes ──────────────────────
# The measured defect (issue #2976): the TR class asks "which happened first,
# the X or the Y" / "how many days passed between A and B" — questions that
# reference EVENTS, not dates. The pre-#2976 detector only fired on numeric
# "N days ago" / "last N weeks" (recency) and a few literal "how many days"
# wordings, so 34/55 temporal questions were classified None and the whole
# time machinery stayed inert. These are closed-form morphologies (research:
# docs/research/2026-09-08-temporal-reasoning-decomposition-assembler.md §1
# — TEQUILA constraint rewrite / TempQuestions templates), so they are
# detectable without an LLM. The numeric recency and explicit-interval
# checks keep precedence for THEIR shapes; note the deliberate exception
# documented at the interval branch below (an explicit month/day bound that
# ALSO carries an ordering cue now classifies as interval, where pre-#2976
# the legacy ordering triggers won).
_ORDERING_RE = re.compile(
    # comparison / superlative ordering: "which/who … first|second|earlier".
    # The `[^?]{0,80}?` spans are BOUNDED and lazy: an unbounded `[^?]*`
    # in front of an alternation backtracks super-linearly on long text
    # (review-caught: 3.6 KB → 0.56 s). Real questions are far shorter
    # than 80 chars between the wh-word and the ordering cue.
    r"\b(?:which|what|who)\b[^?]{0,80}?\b(?:first|second|third|earlier"
    r"|earliest|later|latest|most recently|more recently)\b"
    # "which … A or B" with no superlative word
    r"|\bwhich\b[^?]{0,80}?\bor\b"
    # explicit order requests
    r"|\border of\b"
    r"|\bfrom (?:earliest|first) to (?:latest|last)\b"
    # duration / span shapes: "how many days passed between …",
    # "how many days before X did I …". Deliberately NOT a bare
    # "how many … did" branch: that fires on aggregative questions with no
    # temporal shape and only produces junk anchors (the duration-UNIT
    # branch below plus the relative branches cover the real shapes).
    r"|\bhow (?:many|much)\b[^?]{0,80}?\b(?:passed|elapsed|between|before"
    r"|after|since)\b"
    # "how many weeks/months/years …" (duration units — no verb cue
    # needed; the optional quantifier keeps the pre-#2976 tolerance for
    # the ungrammatical "how days")
    r"|\bhow\s+(?:many\s+|much\s+)?(?:days?|weeks?|months?|years?|hours?"
    r"|minutes?)\b"
    r"|\bhow (?:long|old)\b"
    # relative anchors
    r"|\bago\b"
    r"|\bsince\b"
    r"|\bbefore\b|\bafter\b"
    r"|\blast (?:week|month|year|weekend|night|summer|spring|fall|autumn"
    r"|winter|monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b"
    r"|\b(?:last|this|next)\s+(?:monday|tuesday|wednesday|thursday|friday"
    r"|saturday|sunday)\b"
    r"|\bmost recently\b"
    # calendar references: a month or a named holiday behind a preposition
    # ("in March and April", "on Valentine's day") — these name an
    # absolute window even without a numeric date.
    r"|\b(?:in|on|during|by|around)\s+(?:january|february|march|april|may"
    r"|june|july|august|september|october|november|december"
    r"|valentine'?s day|christmas|thanksgiving|halloween|easter"
    r"|new year'?s (?:day|eve))\b"
)

#: Anchor recovery for the co-present (ordering/comparison) class. The
#: research (§1/§2) is explicit that ordering questions need BOTH compared
#: instances in hand (RERC reader-per-side; Mem0 state_key co-retrieval), so
#: the leg needs the two phrases, not just "ordering" as a kind. The lazy
#: groups are BOUNDED (`.{3,120}?`) for the same reason `_ORDERING_RE`'s
#: spans are: an unbounded `.+?` anchored to `$` is super-linear on long
#: text (review-caught).
_ANCHOR_OR_RE = re.compile(r"[,:]\s*(.{3,120}?)\s+or\s+(.{3,120}?)\s*[?.]?$")
_ANCHOR_BETWEEN_RE = re.compile(
    r"\bbetween\s+(?:the\s+)?(.{3,120}?)\s+and\s+(?:the\s+)?"
    r"(.{3,120}?)\s*[?.]?$")
_ANCHOR_BEFORE_RE = re.compile(
    r"\bbefore\s+(?:the\s+)?(.{3,80}?)(?:\s+(?:did|when|do|does)\b|[?.]|$)")


def _extract_anchors(t: str) -> tuple[str, ...]:
    """Recover the compared event phrases from an ordering/comparison shape.

    Best-effort and deterministic (no model call):

    * ``which … first, A or B``   → (A, B)
    * ``between A and B``         → (A, B)
    * ``before X did …``          → (X,)

    Anaphoric second sides ("…and the day I received it") reduce to a
    single content token and are DROPPED — a one-token anchor is claimed by
    any candidate carrying that word (noise). A phrase whose tokens are ALL
    stopwords (deictics like "today") is dropped for the same reason.
    Returns ``()`` when nothing usable remains. With no anchors the leg is
    inert UNLESS the caller also supplies a ``date_window`` AND the visible
    slots are session-clustered (#10538) — a date-range question promotes on
    that widened gate. Anchors alone, with no window, never promote on
    date-spread alone (the #2976 no-harm property).
    """
    from tortoise.temporal_leg import content_tokens

    def _clean(s: str) -> str:
        if not content_tokens(s):
            return ""  # deictic-only phrase → no anchor signal
        return " ".join(s.strip(" .,:;'\"").split())

    m = _ANCHOR_OR_RE.search(t)
    if m:
        a, b = _clean(m.group(1)), _clean(m.group(2))
        if a and b:
            return (a, b)
    m = _ANCHOR_BETWEEN_RE.search(t)
    if m:
        a, b = _clean(m.group(1)), _clean(m.group(2))
        if a and b:
            return (a, b)
    m = _ANCHOR_BEFORE_RE.search(t)
    if m:
        a = _clean(m.group(1))
        if a:
            return (a,)
    return ()


def detect_time_constraint(text: str, *,
                           default_year: int | None = None) -> TimeConstraint:
    """Detect the temporal shape the issue names ("between…and…", "ago",
    "how many days") in a TR question's text (D5).

    | kind      | trigger                                                       | behavior |
    |-----------|---------------------------------------------------------------|----------|
    | interval  | "between <Month day> and <Month day>" (year from              | hard filter on session_date ∈ [start, end] |
    |           |  ``default_year``) or ISO "YYYY-MM-DD" bounds                | |
    | recency   | "N days/weeks/months ago", "last N …" (unit map              | hard filter on [qdate − N_days, qdate] |
    |           |  day=1/week=7/month=30)                                      | |
    | ordering  | "how many days", "how long", "when did", bare "ago" with     | no filter — the question needs the full |
    |           |  no numeric bound; #2976 adds the event-referenced shapes       | dated set to compute a span/ordering |
    |           |  "which … first, A or B", "order of", "how many days passed     | (the #2976 temporal leg consumes the |
    |           |  between A and B", "most recently", "last <weekday>"           |  ``anchors`` additively) |
    | None      | no match                                                     | no filter, no reorder (pure date weight) |

    Degradation rule: an unparseable bound (bare "ago", "how many days"
    with no number) degrades to ``ordering`` — never a hard filter that
    could starve the evidence out of the window. ``default_year`` anchors
    month-day intervals without a year (the caller passes the question's
    year; fallback 2026).
    """
    t = " ".join(text.lower().split())
    # recency bound: "N days/weeks/months ago" / "last N …" — the only
    # shapes that give a computable window without the answer.
    m = re.search(
        r"(?:\b(\d+)\s+(days?|weeks?|months?)\s+ago\b"
        r"|\blast\s+(\d+)\s+(days?|weeks?|months?)\b)", t)
    if m:
        n = int(m.group(1) or m.group(3))
        unit = (m.group(2) or m.group(4)).rstrip("s")
        return TimeConstraint("recency", start=str(n * _UNIT_DAYS[unit]))
    # interval: "between <Month day> and <Month day>" (year from
    # ``default_year``) or ISO "YYYY-MM-DD" bounds — explicit window.
    # Checked BEFORE the #2976 ordering shapes because an explicit date
    # bound is the strongest signal and the ordering regexes' relative
    # branches ("before"/"after"/"since") would otherwise swallow a
    # sentence like "Between June 1 and June 15 … after the meeting" into
    # ordering + garbage anchors. NOTE: this is a deliberate, documented
    # kind change for the overlap class (pre-#2976 the legacy ordering
    # triggers ran first, so "How many days elapsed between June 1 and
    # June 15?" was ordering and is now interval). It cannot starve the
    # reader: ``_apply_time_window`` returns [] when no dated hit falls in
    # the window and the caller then keeps the unfiltered pool
    # (``tr_window_fallback``).
    m = re.search(
        r"between\s+(\d{4}-\d{2}-\d{2})\s+and\s+(\d{4}-\d{2}-\d{2})", t)
    if m:
        return TimeConstraint("interval", start=m.group(1), end=m.group(2))
    m = re.search(
        r"between\s+("
        r"january|february|march|april|may|june|july|august|september|october"
        r"|november|december)\s+(\d{1,2})\s+and\s+("
        r"january|february|march|april|may|june|july|august|september|october"
        r"|november|december)\s+(\d{1,2})", t)
    if m:
        # Month names only (never a bare `word N`) — otherwise a non-date
        # pair like "between level 1 and level 3" would reach strptime and
        # raise (the review-caught crash path). An UNPARSEABLE but
        # month-shaped bound ("february 30") must also degrade, never
        # raise: fall through to the ordering check, whose no-filter
        # semantics are the documented degradation rule.
        try:
            def _iso(mon: str, day: str) -> str:
                d = datetime.strptime(f"{mon} {day} {default_year or 2026}",
                                      "%B %d %Y")
                return d.date().isoformat()

            _start = _iso(m.group(1), m.group(2))
            _end = _iso(m.group(3), m.group(4))
        except ValueError:
            pass
        else:
            return TimeConstraint("interval", start=_start, end=_end)
    # ordering shapes: the question needs the FULL dated set — "how many
    # days ago" with no numeric bound, "how long", "when did", bare
    # "ago" with no bound (D5: no hard filter, no false bounds). #2976
    # extends the trigger set to the event-referenced comparison/duration
    # morphologies ("which … first, A or B", "how many days passed
    # between …", "most recently", "last Saturday") and recovers the
    # compared anchor phrases for the temporal leg. Still no hard filter —
    # the leg is an additive rerank, never a window (research §2).
    if _ORDERING_RE.search(t) or re.search(r"\bwhen\s+did\b", t):
        return TimeConstraint("ordering", anchors=_extract_anchors(t))
    return TimeConstraint(None)


def temporal_aggregate_verdict(
    question: str,
    hits: list[dict],
    *,
    constraint: TimeConstraint | None = None,
) -> dict[str, Any]:
    """Deterministic temporal-aggregation resolution over the reader-reachable
    pool window (#2886 wiring).

    Pure/IO-free: classifies the question with the shipped #2886 owner
    (``tortoise.temporal_aggregation``) and resolves it through the named
    ``resolve_temporal_aggregate`` path over the hits the caller passes — at
    the eval seam, the ranked pool window that can REACH the reader
    (``pool[:effective_top_k]``): a two-sided approximation of the reader's
    admitted set (#3594), not a claim that every hit was admitted.
    COUNT/TOTAL tally the distinct events;
    the date-arithmetic shapes (interval / before-offset / duration) take the
    two anchor dates the caller already extracted (``constraint`` — the eval's
    ``detect_time_constraint`` ISO bounds for an explicit ``between`` window)
    and abstain (``reason="no_anchors"``) when those anchors are absent.

    It NEVER changes the answer: the owner abstains rather than guesses
    (non-temporal / no anchors / empty candidate set), so the reader lane keeps
    the case — a reader-model swap stays #2013-gated. The verdict rides the
    eval outcome ONLY under the OFF-by-default arm, so a gold-admitting run
    can read out how many conversion-bound cases the deterministic path
    closes.

    Returns a JSON-able verdict; ``kind=None`` / ``reason="not_temporal"``
    for a question that is not a temporal aggregation.
    """
    from tortoise.temporal_aggregation import count_distinct_events, resolve_temporal_aggregate
    # The span-bound keys the core's ``_span_bounds`` reads: carried through
    # the projection so the resolver actually receives any bounds the hits
    # carry (a hit whose bounds the projection dropped would publish a
    # zero-span sum).
    _START_KEYS = ("start_date", "started_at", "session_date", "date",
                   "created_at")
    _END_KEYS = ("end_date", "ended_at", "completed_at", "question_date")
    events = [
        {"event_id": h.get("id"), "content": h.get("content"),
         "session_date": h.get("session_date"),
         **{k: h[k] for k in (*_START_KEYS, *_END_KEYS)
            if h.get(k) is not None}}
        for h in hits
    ]

    # The two arithmetic anchors: the eval already computed the ISO bounds for
    # an explicit ``between <date> and <date>`` window (``kind == "interval"``).
    # A recency ``start`` is a DAY COUNT, not a date, so it is deliberately not
    # forwarded; every event-referenced arithmetic shape abstains until its two
    # anchors are resolved (the reported remainder).
    start = end = None
    if constraint is not None and constraint.kind == "interval":
        start, end = constraint.start, constraint.end
    res = resolve_temporal_aggregate(
        question, events=events, start=start, end=end)
    intent = res.intent
    # The resolver's OWN span measure for a TOTAL: the summed span (in days)
    # across the DISTINCT cluster representatives the TOTAL path sums. A raw
    # row count can disagree with it (a cluster's canonical representative
    # may be span-less while a later member is bounded; a reversed span is
    # rejected), so the span-honesty signal is read from the SAME core tally
    # the resolver performs rather than inferred from the rows. 0 means the
    # published ``total`` rode zero spans — and the eval lane's hits carry
    # ``session_date`` only, so on that lane it is always 0.
    span_days = 0
    if res.kind is not None and res.kind.value == "total":
        span_days = count_distinct_events(
            events, unit="days", total=True).total or 0
    return {
        "kind": res.kind.value if res.kind is not None else None,
        "unit": res.unit,
        "distinct": intent.distinct if intent is not None else None,
        "value": res.value,
        "method": res.method,
        "n_events": res.n_events,
        "reason": res.reason,
        "n_dated_events": sum(
            1 for h in hits if str(h.get("session_date") or "").strip()),
        # TOTAL-only span-honesty signal: the summed span (in days) the
        # resolver actually rode. 0 means a published ``total`` is not a
        # measured sum.
        "span_days": span_days,
        "anchors": ({"start": start, "end": end} if start and end else None),
    }


def _apply_time_window(annotated: list[dict], constraint: TimeConstraint,
                       *, question_date: str | None) -> list[dict]:
    """R5 (D5): hard time-window filter on the annotated hits' session_date.

    * interval — keep hits whose ``session_date ∈ [start, end]`` (inclusive).
    * recency — keep hits whose ``session_date ∈ [qdate − N_days, qdate]``
      (N from ``constraint.start``; a missing/unparseable ``question_date`` →
      the filter cannot compute bounds → returns [] so the caller's defensive
      fallback (``tr_window_fallback``) keeps the unfiltered pool).

    ⚠️ The recency branch has a SECOND degradation path, and it is a
    behaviour CHANGE for a hand-built constraint: a BLANK `N`
    (`constraint.start` ``None``/empty) used to be coerced to 0 by
    ``int(constraint.start or 0)``, i.e. the one-day window ``[qdate, qdate]``,
    which kept the question-day hit and dropped every earlier one. It now
    reaches :func:`facet_window_bounds`, whose recorded rule is that a missing
    day count is UNRESOLVABLE and therefore NO BOUND (coercing it to 0 built
    the NARROWEST possible window) → this seam returns [] → the caller keeps
    the unfiltered pool, exactly like every other unresolvable input. The
    PRODUCT path cannot reach it (``detect_time_constraint``'s recency regex
    always captures a digit run, so it always emits a count); only a caller that hand-builds a
    ``TimeConstraint("recency", start=None)`` sees the difference, and its
    direction is the shared rule: no day count never means "one day".

    BOTH sides resolve through the ONE calendar-date resolver the product
    loop already uses: the window comes from
    :func:`tortoise.coverage_loop.facet_window_bounds`, and each hit's
    ``session_date`` from :func:`tortoise.coverage_loop._calendar_date`. That
    is what makes the producer's real ``2023/04/10 (Mon) 17:50`` shape
    (#3011/#8710) compare correctly against ISO bounds. Comparing RAW strings
    is what made this seam INERT on the frozen dataset: an ISO bound against
    a slash-shaped date fails the upper-bound comparison (``"/"`` 0x2F >
    ``"-"`` 0x2D at index 4) and a ``strptime("%Y-%m-%d")`` on the question
    date raises, so every TR question silently fell back (#9182) and any TR
    delta attributed to the window was measuring the fallback.

    Undated hits (no session_date) never satisfy a window — the filter
    returns only in-window DATED hits. The caller falls back when this
    returns empty (never starve the reader into abstention).
    """
    if not annotated:
        return []
    if constraint.kind not in ("interval", "recency"):
        return list(annotated)  # ordering/None → no filter, no reorder
    anchor = None
    if constraint.kind == "recency":
        # Recency needs a clock. An absent question date keeps the pre-#9182
        # contract exactly: cannot compute bounds → [] → caller falls back.
        # (An unparseable one is handled by the resolver: it returns None —
        # and so does a BLANK day count, see this function's docstring.)
        if not question_date:
            return []
        anchor = question_date
    window = facet_window_bounds(constraint.kind, constraint.start,
                                 constraint.end, None, anchor=anchor)
    if window is None:
        return []
    lo, hi = window
    return [h for h in annotated
            if (session_date := _calendar_date(h.get("session_date")))
            is not None and lo <= session_date <= hi]


def _speaker_for_turns(proj, turn_ids: list[str]) -> dict[str, str]:
    """One-query speaker lookup for source-turn links (E3 D7). Returns
    {turn_node_id: speaker} for the turns that exist."""
    ids = [t for t in turn_ids if t]
    if not ids:
        return {}
    rows = proj.g.query(
        "MATCH (n:Point) WHERE n.id IN $ids "
        "RETURN n.id, coalesce(n.speaker, '')", params={"ids": ids}).result_set
    return {r[0]: r[1] for r in rows}


def _annotate_hits(hits: list[dict], props: dict, dates: list[str]) -> list[dict]:
    """Annotate raw search hits with session linkage + promoted state.

    Extracted from ``retrieve_for_question`` (#1367) so the passthrough of
    the search payload's D8 supersession fields (``superseded_by`` /
    ``supersedes`` — #1353) is unit-testable. Additive keys: a hit carries
    them when the graph has CORRECTS edges — the full retrieval path
    (Docker/HNSW) via SearchResult, and the embedded TF-IDF fallback via the
    call-site decoration (E5 #1537, fetch_point_epistemic_state batch at
    tortoise_fts_query). Without CORRECTS state they stay None/[] and
    ``render_context`` renders byte-identically to today.

    E3 (#1535): the hit's ``speaker`` is derived at read time — its own
    speaker prop (turn points carry it) or, when the source-turn node was
    fetched in the same batch, that turn's speaker. Passes ``quote`` /
    ``search_keys`` / ``source_turn_id`` through for R2's future
    query-expansion consumer.
    """
    annotated: list[dict] = []
    for h in hits:
        p = props.get(h["id"], {})
        si = p.get("lme_session_index", -1)
        turn_ref = p.get("source_turn_id") or ""
        spk = (p.get("speaker") or ""
               or (props.get(turn_ref, {}).get("speaker") or ""
                   if turn_ref else ""))
        entry: dict = {
            "id": h["id"],
            "content": h["content"],
            # M7 (#1527, D2): the leg that produced this hit is never empty —
            # a missing match_source serializes to "unknown", not "" (E2E-1
            # "never null" is asserted here, at the hit level).
            "match_source": h.get("match_source") or "unknown",
            "session_id": p.get("session_id", ""),
            "lme_session_index": si,
            "session_date": dates[si] if 0 <= si < len(dates) else "",
            "has_answer": p.get("has_answer", False),
            # E3: quote/search_keys pass through (R2 consumer); source_turn_id
            # + speaker are the derivation surface the reader decoration uses.
            # #2684 (Slice B): the verbatim span pointer (#5007's
            # ``span_start``/``span_end``) rides the same surface, added below
            # only when present so a spanless hit's key set is unchanged.
            "quote": p.get("quote", ""),
            "search_keys": p.get("search_keys") or [],
            "source_turn_id": turn_ref,
            "speaker": spk,
            # R1 (#1540): pointKind lets retrieval distinguish raw chunks
            # (session-transcript) from extracted points — per-session
            # chunk dedup + the D5 evidence-denominator split key on it.
            "point_kind": p.get("point_kind", ""),
            # #1367: promoted supersession state — pass the search payload's
            # D8 fields through (superseded_by = newest incoming CORRECTS
            # claim; supersedes = outgoing CORRECTS claims). Reused, not
            # re-detected.
            "superseded_by": h.get("superseded_by"),
            "supersedes": h.get("supersedes") or [],
            # C6 (#2520): the Point status rides the annotated surface — the
            # ONLY stale clause that catches a status-only row
            # (``retract_point`` writes status='retracted' and no window and
            # no CORRECTS edge). Sourced from the search PAYLOAD (which
            # carries it), never from ``point_props_for_hits`` (which does
            # not fetch it). Additive key — the annotated key set is 21 (18
            # + the #2350 precision/end-state triple, added below), or 23 when
            # the point carries a verbatim span (#2684, added below), +1 more
            # when that span's quote is non-empty (the ``span_hash``).
            "status": h.get("status") or "",
            # E6 (#1538) D7: promoted validity-window fields — additive,
            # only when present (undated hits render no [valid …] marker).
            #
            # ⛔ The window keys are forwarded VERBATIM (``None`` when the
            # payload has no such key), never coerced with ``or ""``. ``""``
            # is NOT this surface's spelling of "absent": since #9202
            # ``validity.end_state`` reads a STORED ``""`` as an ASSERTED,
            # un-datable END (``END_UNKNOWN`` — the owner ruling of
            # 2026-10-25, ONTOLOGY §4.7), and the search payload already
            # normalises absence to ``None``/an omitted key
            # (``search_engine.fetch_point_epistemic_state`` normalises an
            # ABSENT bound to ``None`` — only absence and the blank "no bound"
            # spelling collapse, a stored number is kept at any value (#9741
            # review P3-2) — and emits ``end_state`` only for a real window).
            # Coercing here
            # minted an end nobody wrote, which ``is_stale_entry`` then reads
            # as ENDED at every ``question_date`` — every undated eval hit
            # ranked stale and the C6 ``prefer_latest_order`` arm degraded to
            # ``all-stale-never-starve`` (a silent no-op). Absence travels as
            # absence; the ``None`` key keeps the annotated key set fixed.
            "valid_from": h.get("valid_from"),
            "valid_to": h.get("valid_to"),
            "expired_at": h.get("expired_at"),
            # #2350 (E-prec): the 3-state end rides the annotated surface too,
            # or the eval lane's reader cannot render an ended-unknown window
            # as distinct from a still-true one (``_validity_marker`` reads
            # these keys). Sourced from the search payload — the same place
            # the window fields above come from. Verbatim, for the reason
            # above: a forged ``end_state`` would be consumed as GIVEN by
            # ``is_stale_entry`` (it prefers a declared state over recomputing
            # it), so an empty-string default here would be a fabricated
            # verdict, not a benign placeholder.
            "valid_from_precision": h.get("valid_from_precision"),
            "valid_to_precision": h.get("valid_to_precision"),
            "end_state": h.get("end_state"),
        }
        # #2684 (Slice B): the value-bearing verbatim SPAN — the offsets of
        # the point's own quote inside its source turn, surfaced WITH the
        # point. It is what lets ``package_evidence_pool`` and every
        # downstream consumer re-read the exact value instead of re-deriving
        # it from the distillation (the aggregation-numerator class).
        # Additive, all-or-nothing: a spanless point emits neither key.
        if p.get("span_start") is not None and p.get("span_end") is not None:
            entry["span_start"] = p["span_start"]
            entry["span_end"] = p["span_end"]
            # #2684: the span's CONTENT identity (same words, any turn) —
            # what lets the package collapse two copies of one quoted
            # sentence from different sources and lets a consumer group
            # them without re-reading the raw turn. Present-only, like the
            # offsets: derived here from the stored quote by the ONE home
            # `commit_schema.verbatim_span_hash`).
            _span_hash = verbatim_span_hash(
                p.get("quote"), p["span_start"], p["span_end"])
            if _span_hash is not None:
                entry["span_hash"] = _span_hash
        annotated.append(entry)
    return annotated


def annotate_pool_additions(hits: list[dict], props: dict, dates: list[str],
                            *, match_source: str) -> list[dict]:
    """Annotate a driver's ADDED hits on the SAME surface as the base pool
    (C3-1 #2567 / C4 #2517 shared contract, harness-local by direction: it
    needs the eval lane's annotation readers, so a product home would force
    a product→harness import).

    Delegates to :func:`_annotate_hits` (all 21 annotated keys — including
    ``session_date``, which is derived from the QUESTION's ``haystack_dates``
    and is not derivable from ``proj`` or the point props, hence the
    required ``dates`` argument) and then stamps ``match_source`` — the
    driver's own retrieval leg (C3-1 passes ``"fts"``, C4 ``"session"``),
    which ``_annotate_hits`` cannot know.
    """
    annotated = _annotate_hits(hits, props, dates)
    for h in annotated:
        h["match_source"] = match_source
    return annotated


def _tr_complete_sessions(
        sdk: TortoiseSDK, pool: list[dict], dates: list[str], *,
        seed_window: int, seed_sessions: int, total_cap: int,
        per_session_cap: int,
) -> tuple[list[dict], dict[str, Any]]:
    """#2976 granularity half: expand seeded sessions to their full turns.

    WHY: admission alone is not enough. `applied-rerank` did admit the gold on
    21/55 questions and still converted only 6/52, because it handed the
    reader 624 tokens of *fragments* while the oracle hands it ~5 000 tokens
    of whole sessions. A session that is admitted must therefore be admitted
    COMPLETE — the oracle's win is not its ranker, it is that it serves whole
    sessions.

    Mechanism (all existing product primitives, no new graph contract):
    :func:`tortoise.session_reinjection.seeded_sessions` picks the session
    head in rank order (label-free — the trigger is RANK, never a mark), and
    :func:`tortoise.session_reinjection.source_session_chunk_pass` fetches
    each seeded session's remaining verbatim TURN points (the product's own
    episodic material) in ONE bounded graph pass, capped per session and in
    total. The fetched material is annotated on the SAME surface as the base
    pool (:func:`annotate_pool_additions`) and spliced IMMEDIATELY AFTER the
    session's last base hit, so the session reads as one contiguous block.

    Unlike the C4 re-injection merge this does NOT reorder sessions: it only
    completes the ones the base ranking already put in the head, which is
    what makes "admitted session" mean "whole session". Fail-open: any
    failure returns the ORIGINAL pool and a report with ``ok=False`` (never a
    partial splice, never an exception into the measurement).

    Two report keys exist so a "charged then dropped" fetch is VISIBLE
    instead of silent (#11382): ``total`` is the fetch's own DISTINCT-item
    count, so ``total > injected`` names the case where the budget was spent
    and the group never reached the pool, and ``sessions`` is the number of
    base sessions a group was actually spliced onto. ⚠️ Read ``sessions == 0``
    ONLY together with ``total > 0``: a seed whose session is ALREADY complete
    in the pool fetches nothing, which is the healthy ``seeded == 1,
    total == 0, sessions == 0`` shape — the same numbers as a dropped group
    except that nothing was charged. The padded-id mismatch that motivated
    them is fixed at the comparison seam
    (:func:`retrieval.normalize_session_key`): this function makes no call of
    its own — it joins a group to its base hits through
    ``retrieval.session_key_of``, which inherits that normalisation, and the
    fetch's group key is normalised on the graph side. These report keys keep
    the NEXT version of the mismatch diagnosable from the report alone.
    """
    from tortoise import session_reinjection as _sr

    report: dict[str, Any] = {
        "on": True, "applied": False, "seeded": 0, "injected": 0,
        "dropped_by_cap": 0, "total_cap_hit": False, "sessions": 0,
        "ok": False, "total": 0,
    }
    if not pool:
        report["ok"] = True
        return pool, report
    try:
        seeds = _sr.seeded_sessions(
            pool, window=seed_window, limit=seed_sessions,
            admitted=_has_claim_text)
        report["seeded"] = len(seeds)
        if not seeds:
            report["ok"] = True
            return pool, report
        proj = sdk._get_proj()
        fetch = _sr.source_session_chunk_pass(
            proj, [s.point_id for s in seeds],
            pool_ids={h["id"] for h in pool},
            per_session_cap=per_session_cap, total_cap=total_cap,
        )
        report["ok"] = bool(fetch.get("ok"))
        report["total"] = int(fetch.get("total") or 0)
        report["dropped_by_cap"] = int(fetch.get("dropped_by_cap") or 0)
        report["total_cap_hit"] = bool(fetch.get("total_cap_hit"))
        added: dict[str, list[dict]] = {}
        ids = [r["id"] for rows in (fetch.get("by_session") or {}).values()
               for r in rows]
        if report["ok"] and ids:
            props = point_props_for_hits(proj, ids)
            turn_ids = [p.get("source_turn_id") for p in props.values()
                        if p.get("source_turn_id")]
            spk = _speaker_for_turns(proj, turn_ids)
            for p in props.values():
                if not p.get("speaker") and p.get("source_turn_id"):
                    p["speaker"] = spk.get(p["source_turn_id"], "")
            raw = [{"id": pid,
                    "content": (props.get(pid) or {}).get("content", "")}
                   for pid in ids]
            by_id = {h["id"]: h for h in annotate_pool_additions(
                raw, props, dates, match_source="session")}
            for sid, rows in (fetch.get("by_session") or {}).items():
                group = [by_id[r["id"]] for r in rows if r["id"] in by_id]
                if group:
                    added[sid] = group
        if not added:
            return pool, report
        # Splice each session's material right after its LAST base hit, so a
        # session block is complete and contiguous; base order is otherwise
        # untouched (a session with no fetched material keeps its hits where
        # they were).
        #
        # #10540: keyed through the POOL AUTHORITY, never the raw snake prop.
        # ``seeded_sessions`` above keys through ``retrieval.session_key_of``,
        # which resolves a product turn hit from its wire ``sessionId``; a
        # splice that read ``h.get("session_id")`` matched NOTHING on a
        # camel-only pool, so the seed fires and the splice then matches
        # nothing. No in-repo pool reaches that shape: BOTH eval annotators
        # stamp ``session_id`` AND ``lme_session_index`` on every hit, and both
        # outrank the camel leg — so this is CONSISTENCY HARDENING (a
        # hand-built or future product-shaped pool cannot silently un-fix the
        # seam), not a measurement of a live defect. On an eval pool the new
        # expression adds no key that could MATCH a fetched group id — it
        # returns the snake id where one exists, and otherwise the same
        # ``idx:`` bucket the hit already carried (``_annotate_hits`` always
        # stamps an index, so the camel leg is pre-empted; an Event hit's
        # empty ``session_id`` becomes ``idx:<n>`` instead of ``""``) — so
        # the #8713 census cannot move. ⚠️ ONE shape is exempt from that
        # argument, which is why ``last_index`` below is gated by
        # ``_is_real_session_id`` (#10540 R10/R11): a stored ``:Session``
        # whose id literally starts with ``idx:`` (``_SAFE_SESSION_TAG_RE``
        # permits ``:``, and ``ids.session_id_refusal`` refuses BLANK and
        # non-``str`` ids while refusing nothing about ``idx:3``, so such a
        # session is writer-producible) makes a REAL group key
        # that a POOL hit's ``idx:<n>`` bucket can equal, so unguarded one
        # session's chunks land inside an unrelated index-<n> hit's block and
        # ``report["sessions"]`` counts a splice the seed never admitted. The
        # fused POOL is what no in-repo lane produces (the colliding bucket
        # needs an eval-stamped ``lme_session_index``), so this is defence,
        # not a measured live defect; the guard costs the reachable path
        # nothing (a seeded session's key is never an ``idx:`` bucket).
        #
        # ⛔ The GATE lives at the build loop, in ONE place (R11). The splice
        # below needs no copy of it: ``last_index`` can only hold keys this
        # loop admitted, so ``last_index.get(sid)`` is ``None`` for every key
        # the guard rejects and ``None == i`` is False for every ``int i``.
        # A copy there is not merely redundant — it is REACHED before the
        # lookup, so it re-tests a value the loop has already accepted.
        # ⚠️ SUPERSEDED as the reason, kept so the shape is not re-added (the
        # R11 probe below measured it on the round-10 tree, before #11382):
        # that copy used to RAISE — ``retrieval.session_key_of`` returned a
        # truthy non-``str`` snake id verbatim, so ``.startswith`` met an
        # ``int`` and a completing run became the fail-open no-op. Since
        # #11382 ``session_key_of`` normalises to a ``str`` (``""`` for a
        # non-``str``, then the index / wire / per-hit leg), so the raising
        # hazard is gone — the one-place rule stands on the redundancy
        # argument above, not on this one. The probe that found it, kept
        # because it is what makes the shape non-hypothetical: on the
        # round-10 tree (guard in BOTH loops) a pool hit with ``session_id:
        # 5`` reported ``ok=False`` and completed nothing, while removing
        # only the splice copy returned ``ok=True, sessions=1,
        # injected=1``.
        last_index: dict[str, int] = {}
        for i, h in enumerate(pool):
            sid = session_key_of(h)
            if sid in added and _is_real_session_id(sid):
                last_index[sid] = i
        merged: list[dict] = []
        for i, h in enumerate(pool):
            merged.append(h)
            sid = session_key_of(h)
            if added and last_index.get(sid) == i:
                merged.extend(added.pop(sid))
        report["sessions"] = len(last_index)
        report["injected"] = len(merged) - len(pool)
        report["applied"] = bool(report["sessions"])
        return merged, report
    except Exception:  # noqa: BLE001, RUF100
        import logging as _logging
        _logging.getLogger(__name__).warning(
            "#2976 TR session completion failed — keeping the original pool "
            "(fail-open)", exc_info=True)
        report["ok"] = False
        return pool, report


def _mark_bands(ranks: list[int]) -> dict[str, int]:
    """#1947: marked-hit rank bands over the deduped pool — the
    ``pool_depth`` diagnostic's histogram. Bands are the semantically
    meaningful windows: ``top-20`` (the recall@k horizon), ``21-40`` (the
    reader-context window beyond top-20), ``41-120`` (the deepened pool's
    headroom), ``121+`` (beyond the default pool depth — only reachable
    when ``pool_size`` is raised above the default)."""
    counts = {"top-20": 0, "21-40": 0, "41-120": 0, "121+": 0}
    for r in ranks:
        if r < 20:
            counts["top-20"] += 1
        elif r < 40:
            counts["21-40"] += 1
        elif r < 120:
            counts["41-120"] += 1
        else:
            counts["121+"] += 1
    return counts



def _session_recall_at_n_gold(
    hits: list[dict], answer_sessions: set[str],
) -> float | None:
    """#2516 (C1) — the ADDITIVE cutoff variant ``recall_all@N_gold``'s
    per-question FRACTION: ``|gold ∩ ranked[:len(gold)]| / len(gold)``.

    ``recall_all@5`` is identically 0.0 for any question whose evidence set
    exceeds five pieces, at ANY ranking quality: the fifth slot is a wall, so a
    spread-evidence (multi-session) question cannot register an improvement
    under that cutoff however well retrieval does (the arithmetic is recorded on
    #10538, decision relay 2026-11-07T17:54Z, and that relay names #2516 as the
    issue that seals the variant). So the SAME ranking is ALSO measured at a
    cutoff equal to each question's own gold-session count, whose per-question
    binary projection is ``recall_all@N_gold``. The OFFICIAL ``recall_all@5`` is
    untouched and stays the official row; this is a DECLARED LABELLED VARIANT
    beside it, never mixed into the official number (R12).

    ONE implementation, called from BOTH arms (``_recall_metrics`` for the
    hybrid path and ``_vector_retrieve`` for the vector path) — the two used to
    carry the identical expression twice, so a change to one (a session-dedup,
    a stricter guard) would have silently left the other arm measuring a
    different quantity (#11598 review).

    ``None`` when the question has no gold session: the official ``all([])``
    edge is 1.0, and this module treats an empty denominator as NOT ELIGIBLE
    rather than fabricating a perfect score (module docstring).

    CEILING, stated because it is not obvious: ``hits`` is the arm's measured
    surface, so the achievable value is ``min(len(gold), len(hits))/len(gold)``.
    The vector arm fetches ``limit=max(ks)`` (20 by default) and the hybrid
    rerank/pool-only arms truncate ``pool[:top_k]`` (20) — only the plain
    no-rerank hybrid arm leaves the deduped pool untruncated. A question with
    more gold sessions than its arm's depth therefore still cannot reach 1.0 at
    its own cutoff.
    """
    if not answer_sessions:
        return None
    gold_top = hits[:len(answer_sessions)]
    gold_retrieved = {h["session_id"] for h in gold_top if h["session_id"]}
    return len(answer_sessions & gold_retrieved) / len(answer_sessions)


def _recall_metrics(
    hits: list[dict],
    *,
    ks: tuple[int, ...],
    answer_sessions: set[str],
    evidence_turn_ids: set[str],
    evidence_point_count: int,
    chunk_evidence_point_count: int,
) -> tuple[dict[str, float], dict[str, float | None],
           dict[str, float | None], dict[str, float | None],
           float | None]:
    """Recall@k over a hit list (session + turn + evidence + chunk-evidence).

    Extracted from ``retrieve_for_question`` (R6 #1545) — identical math,
    reused for the rerank pool-recall diagnostic. ``evidence_point_count`` /
    ``chunk_evidence_point_count`` are the D5 denominators (computed once,
    before the loop — no hoisting exists or is needed).

    #1948 turn-vs-evidence semantics (PINNED — reval3 finding (a)):
    ``turn_recall@k`` and ``evidence_recall@k`` are THE SAME formula whenever
    evidence points exist — both are marked (``has_answer``) non-chunk hits
    in top-k ÷ ``evidence_point_count``. The reval3 aggregate split
    (turn@20 0.722 vs evidence@20 0.299) is a denominator/population
    artifact, NOT a separate "turn vs evidence" retrieval phenomenon.
    They diverge ONLY on degraded questions where ``evidence_point_count``
    is 0 (ingest wrote no evidence points): ``evidence_recall@k`` is None
    (M6 #1526 — "no evidence exists" stays distinguishable from "never
    surfaces") while ``turn_recall@k`` falls back to the DETERMINISTIC
    answer-turn binary — did the answer TURN id (``evidence_turn_ids``)
    surface in top-k (31/33 = 1.0 on reval3's degraded population). A
    turn/evidence aggregate pair over a mixed population is therefore a
    MIXED metric; compare them only on the evidence-bearing subset.
    """
    session_recall: dict[str, float] = {}
    turn_recall: dict[str, float | None] = {}
    _evidence_recall: dict[str, float | None] = {}
    chunk_evidence_recall: dict[str, float | None] = {}

    # #2516 (C1): the labelled ``recall_all@N_gold`` cutoff variant's fraction —
    # ONE implementation (``_session_recall_at_n_gold``), shared with the vector
    # arm. See the helper for the semantics and the depth ceiling.
    session_recall_at_n_gold = _session_recall_at_n_gold(hits, answer_sessions)

    for k in ks:
        top = hits[:k]
        if answer_sessions:
            retrieved_sessions = {h["session_id"] for h in top if h["session_id"]}
            session_recall[str(k)] = (
                len(answer_sessions & retrieved_sessions) / len(answer_sessions))
        else:
            session_recall[str(k)] = 0.0
        # turn/evidence numerators exclude raw chunks (D5) — otherwise
        # marked chunks in top-k inflate turn_recall beyond 1.0 against the
        # points-only denominator.
        ev_hits = {h["id"] for h in top
                   if h["has_answer"] and not _is_raw_chunk(h)}
        if evidence_point_count:
            # v2 leg: did the extracted point CONTAINING the answer surface?
            turn_recall[str(k)] = len(ev_hits) / evidence_point_count
            _evidence_recall[str(k)] = len(ev_hits) / evidence_point_count
        else:
            # M6 (#1526) N/A-not-0.0: an empty denominator is None, never a
            # forced 0.0 — "no evidence exists" stays distinguishable from
            # "evidence exists but never surfaces" (#1369).
            _evidence_recall[str(k)] = None
            if evidence_turn_ids:
                # #1948 (pinned): the degraded-question fallback — a
                # DIFFERENT (binary) metric from the healthy-formula
                # turn/evidence above: "did the answer TURN surface in
                # top-k" (1.0 on 31/33 reval3-degraded questions), NOT
                # point-level recall. Identical to the healthy formula
                # only when evidence_point_count > 0.
                top_ids = {h["id"] for h in top}
                turn_recall[str(k)] = (
                    len(evidence_turn_ids & top_ids) / len(evidence_turn_ids))
            else:
                turn_recall[str(k)] = None
        # chunk containment view (M6): marked raw chunks surfaced / marked
        # raw chunks total — granularity-aware by construction.
        if chunk_evidence_point_count:
            chunk_hits = {h["id"] for h in top
                          if h["has_answer"] and _is_raw_chunk(h)}
            chunk_evidence_recall[str(k)] = (
                len(chunk_hits) / chunk_evidence_point_count)
        else:
            chunk_evidence_recall[str(k)] = None
    return (session_recall, turn_recall, _evidence_recall,
            chunk_evidence_recall, session_recall_at_n_gold)


def _leg_mix(hits: list[dict]) -> dict[str, int]:
    """Counter of ``match_source`` over a hit list (M7 #1527, D2).

    Legs are never re-derived — the engine's own ``match_source``
    (fts/vector/structural/rrf/tfidf) lands on annotated hits (missing →
    ``unknown``); embedded mode legitimately shows ``{"tfidf": n}``, real
    mode ``{"rrf": n}`` (+ per-leg when the engine emits it). The C4
    source-session re-injection leg (#2517) stamps ``"session"`` on the
    chunks it adds, so a co-run with rerank never conflates the two.
    """
    counts: dict[str, int] = {}
    for h in hits:
        leg = h.get("match_source") or "unknown"
        counts[leg] = counts.get(leg, 0) + 1
    return dict(sorted(counts.items()))



def hybrid_search(sdk: TortoiseSDK, query: str, limit: int,
                   *, entity_types: tuple[str, ...] = ("point",),
                   recency_fields: dict[str, str] | None = None,
                   recency_boost: float = 0.0,
                   leg_trace: list[dict] | None = None,
                   retrieval_budget_ms: int | None = None,
                   entity_key_expansion: bool = False,
                   query_date: str | None = None,
                   time_aware: bool = False) -> list[dict]:
    """Hybrid retrieval over the question's ingested graph.

    R5 (#1544) D4: ``entity_types`` selects the retrieval pool — TR
    questions pass ``("point", "event")`` so the dated events timeline
    joins the pool (E2E-4's "no point-only filter"); the default
    ``("point",)`` keeps every non-TR path byte-identical (baseline
    isolation, M8). Per entity type the hits come from
    ``tortoise_fts_query`` (RRF fusion of FTS + vector + structural with
    the TF-IDF degradation fallback); the results merge by
    ``scores.rrf`` desc (comparable across the calls — same k constant,
    same leg structure) with a deterministic id tiebreak. Event hits use
    ``eventId`` as ``id`` — the Point/Event id namespaces never collide
    (different label, different id field).

    ``recency_fields`` (R5 D2): {entity_type: Cypher property name} — the
    date source for the engine's recency re-rank (points ``createdAt``,
    events ``startedAt``). ``recency_boost`` is the multiplier strength
    (0.0 off). Both default off → byte-identical to pre-R5.

    ``leg_trace`` (R3 #1542 D4): a list the search records per-leg entries
    into (vector/fts/structural/fallback — the E2E-1 never-null leg-mix
    contract); the caller surfaces it as ``"legs"`` in the per-question
    result. Default None = no trace (byte-identical behavior).

    ``retrieval_budget_ms`` (#1786 R5): the collective retrieval deadline
    (ms) threaded into ``tortoise_fts_query(_elevated_timeout_ms=...)``
    (PRIVATE benchmark-only seam — the production SDK default stays
    500 ms). The eval passes ``EVAL_RETRIEVAL_BUDGET_MS`` (1500); None
    keeps the SDK default byte-identical.

    include_terminal=True (E5 #1537, E2E-6): superseded points co-retrieve
    so the reader sees the [SUPERSEDED BY] marker and discounts them; the
    marker (A2) is the reader's discount mechanism. Terminal exclusion
    (#1391) would hide the superseded claim entirely.

    R4 (#1543): structural leg activated — structural_kind scans the
    extracted (statement) points so run_structural_query stops returning
    []; hops=2 expands text hits over IMPL/NAND edges (graph as recall
    amplifier). structural_kind deliberately does NOT post-filter: the pool
    must keep the R1 union (turn points + raw transcripts + extracted
    points).

    #2518 (C2 #2513): ``entity_key_expansion`` (default False = off) —
    threads into ``tortoise_fts_query`` so the entity/fact-augmented key
    expansion second sparse pass arms the hybrid arm. The eval resolves the
    knob (``TORTOISE_LME_ENTITY_KEY_EXPANSION`` env / explicit flag) and
    passes the resolved bool — the product's ``tortoise_fts_query`` owns the
    mechanism (default OFF there too).
    """
    # C6 (#2520, #2513): the query-side date anchor rides the ON path only
    # (the off path passes no ANCHOR kwarg — byte-identical, and hermetic
    # `tortoise_fts_query` stubs with strict signatures stay compatible).
    # #8487: the valid-time selection is the ONE kwarg passed on BOTH paths
    # (see `_valid_time_rerank=False` in the call below) — it is an opt-OUT, an
    # internal test surface can only be kept honest by pinning it explicitly.
    _sdk_kwargs: dict = {}
    if time_aware:
        _sdk_kwargs["time_aware"] = True
        _sdk_kwargs["query_date"] = query_date
    merged: dict[str, dict] = {}
    for et in entity_types:
        for h in sdk._tortoise_fts_query(
            query, entity_type=et, limit=limit,
            structural_kind=EXTRACTION_POINT_KIND,
            structural_hops=2,
            include_terminal=True, leg_trace=leg_trace,
            recency_field=(recency_fields.get(et) if recency_fields
                           else None),
            recency_boost=recency_boost,
            # #1786 (R5): the eval's elevated hybrid-arm deadline via the
            # existing benchmark-only seam (SDK default 500 ms untouched).
            _elevated_timeout_ms=retrieval_budget_ms,
            # #2518 (C2 #2513): the entity/fact-augmented key expansion
            # sparse-leg pass (default False — byte-identical when off).
            entity_key_expansion=entity_key_expansion,
            # #8487: the SDK's rank-time valid-time selection is OFF here by
            # design. This lane is the LAST order-owner of its measured
            # surface (the C6 prefer-latest pass below runs on the FINAL
            # pool, after every other pool-mover), and its re-merge sorts by
            # RRF anyway — so the SDK-side reorder would be discarded while
            # still moving which ids survive the ``limit`` cut. Leaving it on
            # would perturb a sealed arm's page composition without any
            # measurement of the product behaviour; the arm's own prefer-latest
            # placement is unchanged.
            _valid_time_rerank=False,
            # #12297: the SAME reasoning, for the fused rerank — this lane is
            # the last order-owner of its measured surface and its numbers are
            # compared to a sealed arm, so a pre-cut reorder would move the
            # page composition unmeasured.
            _rerank_candidates=False,
            **_sdk_kwargs,
        ):
            merged[h["id"]] = h
    # deterministic union: RRF score desc, then id (no namespace collision
    # — Point ids and eventIds are distinct namespaces by construction).
    return sorted(
        merged.values(),
        key=lambda h: (-((h.get("scores") or {}).get("rrf") or 0.0),
                       h["id"]),
    )


def _vector_retrieve(sdk: TortoiseSDK, question: dict, qid: str, *,
                     ks: tuple[int, ...], top_k: int) -> dict[str, Any]:
    """#1349 vector-only arm: encode with the injected model, run
    ``search_engine.run_vector_query`` ONLY (never tortoise_fts_query).

    Returns the pinned outcome shape the gate consumes: ranked ids,
    evidence-turn matches, and nDCG@10 / P@10 / P@5 alongside the standard
    session/turn recall@k over the raw vector hits (no dedup pool, no
    rerank, no TR knobs — the metric is the raw vector ranking).
    """
    answer_sessions = set(question.get("answer_session_ids") or [])
    dates: list[str] = question.get("haystack_dates") or []
    evidence_turn_ids = {
        f"lme:{qid}:s{si}:t{ti}"
        for si, session in enumerate(question.get("haystack_sessions") or [])
        for ti, turn in enumerate(session)
        if turn.get("has_answer")
    }

    start = time.monotonic()
    raw_hits = vector_search(sdk, question["question"], limit=max(ks))
    latency_ms = (time.monotonic() - start) * 1000.0
    hits: list[dict] = [
        {"id": pid, "score": score, "match_source": "vector"}
        for pid, score in raw_hits
    ]

    props = point_props_for_hits(sdk._get_proj(), [h["id"] for h in hits])
    annotated: list[dict] = []
    for h in hits:
        p = props.get(h["id"], {})
        si = p.get("lme_session_index", -1)
        annotated.append({
            "id": h["id"],
            "content": p.get("content") or h.get("content", ""),
            "match_source": h.get("match_source", ""),
            "session_id": p.get("session_id", ""),
            "lme_session_index": si,
            "session_date": dates[si] if 0 <= si < len(dates) else "",
            "has_answer": p.get("has_answer", False),
        })

    # ── recall@k (session-level + turn-level) over the raw vector ranking ──
    session_recall: dict[str, float] = {}
    turn_recall: dict[str, float] = {}
    for k in ks:
        top = annotated[:k]
        if answer_sessions:
            retrieved_sessions = {h["session_id"] for h in top if h["session_id"]}
            session_recall[str(k)] = (
                len(answer_sessions & retrieved_sessions) / len(answer_sessions))
        else:
            session_recall[str(k)] = 0.0
        if evidence_turn_ids:
            top_ids = {h["id"] for h in top}
            turn_recall[str(k)] = len(evidence_turn_ids & top_ids) / len(evidence_turn_ids)
        else:
            turn_recall[str(k)] = 0.0

    # ── the additive gold-cutoff variant (#2516, C1) ──
    # ONE implementation (``_session_recall_at_n_gold``), shared with the
    # hybrid arm; see the helper for the semantics and the depth ceiling.
    session_recall_at_n_gold = _session_recall_at_n_gold(
        annotated, answer_sessions)

    # ── context handed to the reader (top_k) ──
    context_points = annotated[:top_k]
    question_date = question.get("question_date", "") or None
    context_text = render_context(context_points, question_date=question_date)
    context_tokens = _estimate_tokens(context_text) if context_text else 0

    ranked_ids = [h["id"] for h in annotated]
    out: dict[str, Any] = {
        "question_id": qid,
        "retriever": "vector",
        "hits": annotated,
        "session_recall@k": session_recall,
        "session_recall@n_gold": session_recall_at_n_gold,
        "turn_recall@k": turn_recall,
        "context_tokens": context_tokens,
        "context_point_count": len(context_points),
        "retrieval_latency_ms": round(latency_ms, 2),
        # #1349 gate metrics — computed alongside turn_recall@10.
        "ranked_ids": ranked_ids,
        "evidence_turn_matches": sorted(evidence_turn_ids & set(ranked_ids)),
        "ndcg@10": round(ndcg_at_k(ranked_ids, evidence_turn_ids, k=10), 6),
        "p@10": round(precision_at_k(ranked_ids, evidence_turn_ids, k=10), 6),
        "p@5": round(precision_at_k(ranked_ids, evidence_turn_ids, k=5), 6),
    }
    return out


def resolve_rerank_arm_pool_limit(
    *,
    rerank_pool: int,
    max_k: int,
    pool_size: int | None = None,
) -> int:
    """The rerank arm's FETCH depth — the pool knob floored at the baseline.

    #2992: ``--rerank`` without ``--rerank-pool`` used to replace the #1947
    baseline fetch depth (``DEFAULT_POOL_SIZE`` = 120, env
    ``TORTOISE_LME_POOL_SIZE``) with the 40-item rerank default, so turning
    the reranker on silently discarded the deepening unless the caller also
    passed ``--rerank-pool 120``. The reranker can only reorder the
    candidates it is handed, so a pool below the baseline is a strict
    candidate loss: the baseline depth is the FLOOR for this arm and the
    rerank-pool knob can only RAISE it.

    Single-sourced with ``run.py::_resolve_rerank`` so the recorded (and
    fingerprinted) ``config["pool_size"]`` is EXACTLY the depth the
    retrieve path fetches (methodology == actual == fingerprint).
    """
    baseline = resolve_pool_size(
        max_k,
        pool_size=pool_size,
        env_name="TORTOISE_LME_POOL_SIZE",
        default=DEFAULT_POOL_SIZE,
        exact=False,
    )
    return max(rerank_pool, baseline)


def _floor_arm_guard_kwargs(
        *, floor_term: bool,
        guard_per_session_cap: int | None) -> dict[str, Any]:
    """#2513 (#10629 review): the floor-term arm AS THE GUARD RECEIVES IT,
    expressed in ONE place.

    Both pool-order compositions call this — the coverage loop's additive
    merge (``_guard_and_recap_pool``) and the source-session re-injection
    MOVE (``reinjection_merge_order``, which reaches the same guard). The
    second composition is the one that gets forgotten: the seam landed
    armable from the direct composition only, so a re-injection A/B would
    have run with the lower bound silently OFF while the receipt said it was
    armed. One expression, called twice, is what makes that class of drift
    impossible rather than reviewed-for.

    ``guard_per_session_cap=None`` means "the product default" — an explicit
    value is passed through, so the value a run resolved (and stamped on the
    checkpoint fingerprint and the methodology) is EXACTLY the value the
    guard serves.
    """
    return {
        "per_session_cap": (guard_per_session_cap
                            if guard_per_session_cap is not None
                            else DEFAULT_POOL_SESSION_CAP),
        "floor_term": bool(floor_term),
    }


def retrieve_for_question(
    sdk: TortoiseSDK,
    question: dict,
    *,
    ks: tuple[int, ...] = (5, 10, 20),
    top_k: int = 20,
    # #1349: the vector arm (``retriever="vector"``) bypasses the hybrid
    # pool/rerank/TR path entirely — run_vector_query ONLY, nDCG@10 + P@10 +
    # P@5 + ranked ids + evidence-turn matches in the outcome.
    retriever: str = "hybrid",
    max_chunks_per_session: int = DEFAULT_MAX_CHUNKS_PER_SESSION,
    # #1947: pool fetch depth for the baseline hybrid arm — explicit arg
    # > env ``TORTOISE_LME_POOL_SIZE`` > default ``DEFAULT_POOL_SIZE``
    # (120, up from R1's ``max(ks) * 3`` = 60); ``max(ks)`` is always the
    # floor (recall@k is computed over the deduped pool — a knob below the
    # deepest recall horizon cannot silently truncate the measured
    # surface). Rerank arms keep their own pool resolution (R6 D4).
    pool_size: int | None = None,
    max_context_tokens: int = DEFAULT_CONTEXT_TOKEN_CAP,
    # R5 (#1544): TR knobs — temporal-reasoning questions get the events
    # union pool, the engine recency weight, the TR-constraint window
    # filter, time-ascending rendering, and the tighter ``tr_top_k`` cap
    # (20→12 — the transcript-flood control). Non-TR questions ignore all
    # of them (byte-identical path, regression-guarded).
    tr_top_k: int = DEFAULT_TR_TOP_K,
    tr_date_weight: float = 0.5,
    tr_events: bool = True,
    # #2976: the temporal retrieval leg — tri-state (True/False explicit,
    # None = env ``TORTOISE_LME_TEMPORAL_LEG``; only 1/true/yes/on enables
    # — fail-safe OFF, the #1745 default decision). An ADDITIVE rerank that
    # fuses a temporal leg (anchor co-present coverage + date/session
    # spread, ``tortoise.temporal_leg``) into the existing RRF for the
    # event-referenced ordering/comparison TR class; the semantic leg still
    # supplies the candidate membership (research §2: never pre-filter).
    # ``temporal_leg_weight`` / ``temporal_leg_limit`` override the leg's
    # fusion weight and depth (env ``TORTOISE_LME_TEMPORAL_LEG_WEIGHT`` /
    # ``TORTOISE_LME_TEMPORAL_LEG_LIMIT``).
    # ``temporal_leg_placement`` (#10538) selects ``"tail"`` (shipped,
    # structural no-harm) or ``"head"`` (the rank-0 counterfactual) via
    # :func:`resolve_temporal_leg_placement` (env
    # ``TORTOISE_LME_TEMPORAL_LEG_PLACEMENT``); the resolved value is echoed
    # in ``temporal_leg_stats`` because a head run and a tail run that are
    # not distinguishable in the receipt are not comparable numbers.
    temporal_leg: bool | None = None,
    temporal_leg_weight: float | None = None,
    temporal_leg_limit: int | None = None,
    temporal_leg_placement: str | None = None,
    # ``temporal_leg_non_eviction`` (#10538, owner ruling 2026-11-07) is the
    # arm's HARD CONDITION: the promotion may widen the set of evidence
    # sessions the reader window holds, never trade one for another. ON by
    # default; only an explicit falsy value (arg or
    # ``TORTOISE_LME_TEMPORAL_LEG_NON_EVICTION=0``) reproduces the pre-ruling
    # splice, which is what the committed retention receipt was measured on.
    # ``None`` = env, resolved through :func:`resolve_temporal_leg_non_eviction`
    # (one resolver, so the run fingerprint certifies the arm that ran).
    temporal_leg_non_eviction: bool | None = None,
    # R6 (#1545): rerank knobs — the post-fusion cross-encoder + MMR stage,
    # OFF by default (the V3 baseline path is byte-identical; no rerank keys
    # off-path, D2). ``rerank`` tri-state: True/False explicit, None = env
    # TORTOISE_LME_RERANK (fail-safe OFF). ``rerank_pool`` is honored when
    # explicitly passed even with rerank off (the pool-only isolation arm);
    # env defaults apply only while rerank is on.
    rerank: bool | None = None,
    rerank_model: str | None = None,
    rerank_pool: int | None = None,
    per_session_cap: int | None = None,
    mmr_lambda: float | None = None,
    # C1 (#1745): the reader-context ITEM cap — the run path passes the
    # resolved knob (default 40, env ``TORTOISE_LME_CONTEXT_ITEMS``); TR
    # questions IGNORE it and keep the pinned ``tr_top_k`` item cap (R5
    # flood control is never silently undone). None = env default.
    context_item_cap: int | None = None,
    # #2976: TR SESSION-LEVEL admission — tri-state (True/False explicit,
    # None = env ``TORTOISE_LME_TR_SESSION_ADMISSION``; only 1/true/yes/on
    # enables — fail-safe OFF, the #1745 default decision). When ON, TR
    # questions replace the ``tr_top_k`` ITEM cap with the TOKEN budget as
    # the binding bound and admit evidence at the SESSION grain
    # (``retrieval.assemble_session_context``): the measured defect is that
    # the 12-item cap admits ~97 tokens of ~8-token fragments — 1.2% of the
    # 8000-token budget — while the gold sits at pool ranks 41–120, so the
    # reader window is both too SMALL and too FRAGMENTED to answer.
    # ``tr_session_completion`` (below) is the granularity half: it expands
    # the declared sessions to their full verbatim material before
    # admission, so an admitted session is evidence rather than a fragment.
    tr_session_admission: bool | None = None,
    # #2976: TR session COMPLETION — tri-state (True/False explicit, None =
    # env ``TORTOISE_LME_TR_SESSION_COMPLETION``; fail-safe OFF). When ON
    # (requires ``tr_session_admission``), the seeded sessions' remaining
    # verbatim turn material is fetched in one bounded graph pass
    # (``session_reinjection.source_session_chunk_pass``) and spliced after
    # the session's own pool hits, so the session admitted by the block walk
    # is the WHOLE session the oracle serves — not the few fragments that
    # happened to be retrieved. ``tr_session_completion_total`` /
    # ``tr_session_completion_window`` / ``tr_session_completion_sessions``
    # bound it (items, seed window, seed sessions).
    tr_session_completion: bool | None = None,
    tr_session_completion_total: int | None = None,
    tr_session_completion_window: int | None = None,
    tr_session_completion_sessions: int | None = None,
    tr_session_completion_per_session: int | None = None,
    # C2 (#1745): evidence-mark boost — OFF by default in code (the plan's
    # default decision: ON only for the re-validation run via
    # ``TORTOISE_LME_EVIDENCE_BOOST`` or ``evidence_boost=True``).
    # Tri-state: True/False explicit, None = env (only 1/true/yes/on
    # enables). ``evidence_boost_answer_string`` / ``evidence_boost_verbatim``
    # / ``evidence_boost_source`` override the per-class rank-offset
    # multipliers (env fallbacks
    # ``TORTOISE_LME_EVIDENCE_BOOST_ANSWER_STRING`` /
    # ``TORTOISE_LME_EVIDENCE_BOOST_VERBATIM`` /
    # ``TORTOISE_LME_EVIDENCE_BOOST_SOURCE``).
    evidence_boost: bool | None = None,
    evidence_boost_answer_string: float | None = None,
    evidence_boost_verbatim: float | None = None,
    evidence_boost_source: float | None = None,
    # C2 (#2518, #2513): entity/fact-augmented key expansion — tri-state
    # (True/False explicit, None = env ``TORTOISE_LME_ENTITY_KEY_EXPANSION``;
    # only 1/true/yes/on enables — fail-safe OFF, the #1745 default
    # decision). Arms the product's additive second sparse pass
    # (``tortoise_fts_query(entity_key_expansion=…)``): the query's entity
    # anchors resolve through the Object-name index and their linked points'
    # E3 ``search_keys`` re-run the sparse OR leg so same-subject points
    # from ALL sessions can surface. The A/B switch for the #2513 partial-
    # evidence lever: identical questions, expansion ON vs OFF, deltas on
    # evidence_recall@k / recall_all@5 (C1 metrics).
    entity_key_expansion: bool | None = None,
    # C3-1 (#2519, #2567): the evidence-completeness loop — tri-state
    # (True/False explicit, None = env ``TORTOISE_LME_COVERAGE_LOOP``; only
    # 1/true/yes/on enables — fail-safe OFF, the #1745 default decision).
    # Arms the retrieve → check → expand → merge completeness stage over the
    # deduped pool (product rules in tortoise/coverage_loop.py): the rule-
    # based facet census fires ONLY on entity-scoped facet-incompleteness
    # (open-ended never fires), ONE targeted second sparse pass recovers the
    # missing facet (hard ≤1-extra-pass bound), and the additive merge's
    # session-diverse rank discipline keeps a same-session flood from
    # crowding the guard window. The A/B switch for #2519's all-or-nothing
    # lever (2×2 covariate with the #2518 entity-key expansion arm):
    # identical questions, loop ON vs OFF, deltas on recall_all@5.
    coverage_loop: bool | None = None,
    # C4 (#2517/#2568, #2513): source-session re-injection — tri-state
    # (True/False explicit, None = env
    # ``TORTOISE_LME_SESSION_REINJECTION``; only 1/true/yes/on enables —
    # fail-safe OFF, the #1745 default decision). When ON, a seeded
    # (rank-triggered, label-free) pool head has each session's remaining
    # verbatim material fetched in ONE batched query and spliced back after
    # that session's last base hit (additive), then the shared
    # session-diverse guard re-caps. Since #2517 the fetched material is the
    # PRODUCT's episodic TURN points (``pointKind='event'``, turn-shaped);
    # the eval's raw ``session-transcript`` chunks are the non-default
    # ``chunk_kind`` arm only. The C5 re-cap counts raw chunks alone, so at
    # the shipped turn grain the total budget is the volume guard.
    # ``session_reinjection_guard``
    # (None = True) is the guard ablation: False still re-caps through the
    # same ``retrieval.guard_and_recap_pool`` contract but skips the
    # reorder.
    session_reinjection: bool | None = None,
    session_reinjection_guard: bool | None = None,
    # C4 (#2513): the RESOLVED total injection budget (env
    # ``TORTOISE_LME_REINJECTION_TOTAL_CAP``, default the product constant
    # ``DEFAULT_REINJECTION_TOTAL_ITEMS``). The run path resolves it once,
    # before the loop, and passes it explicitly so the value that gated the
    # checkpoint fingerprint and the methodology record is EXACTLY the value
    # the fetch serves (methodology == actual == fingerprint). None = a
    # direct caller passed nothing; the env fallback below resolves it.
    session_reinjection_total_cap: int | None = None,
    # #2513 (#10629 review): the guard's LOWER bound (the floor term) and its
    # per-session UPPER cap, as the two pool-order compositions receive them.
    # ``floor_term`` is tri-state (True/False explicit, None = env
    # ``TORTOISE_LME_FLOOR_TERM``; only 1/true/yes/on enables — fail-safe OFF,
    # the #1745 default decision); OFF by default and default-preserving, so
    # arming it is the sealed A/B's decision, not this seam's. The run path
    # resolves both once and passes them explicitly, so the value that gated
    # the checkpoint fingerprint and the methodology record is exactly the
    # value the guard serves (methodology == actual == fingerprint).
    # ``guard_per_session_cap=None`` = the product default
    # (``retrieval.DEFAULT_POOL_SESSION_CAP``).
    floor_term: bool | None = None,
    guard_per_session_cap: int | None = None,
    # C5 (#2521, #2513): aggregative-intent detection + per-facet coverage
    # check — tri-state (True/False explicit, None = env
    # ``TORTOISE_LME_AGGREGATIVE_FLAG``; only 1/true/yes/on enables —
    # fail-safe OFF, the #1745 default decision). When ON, each question's
    # retrieval outcome records the hermetic detector verdict
    # (``detect_aggregative_intent``) and — for entity-scoped aggregation
    # only — the per-facet coverage verdict over the anchor spine vs the
    # deduped pool (``tortoise/aggregate.py``: ``aggregative_verdict``),
    # emitted as ``aggregative_verdict``. The A/B switch that MEASURES the
    # #2521 detector for the C3-3 coverage-signal routing (#2519): it does
    # NOT change retrieval behavior yet (the completeness loop is C3-1/
    # C3-3) — it records {detected_intent, facet_coverage, missing_facets}
    # per outcome so the routing's signal-to-flag mapping is decidable.
    aggregative_flag: bool | None = None,
    # #2886 (census frequency/count): deterministic temporal-aggregation
    # resolution arm — tri-state (True/False explicit, None = env
    # ``TORTOISE_LME_TEMPORAL_AGGREGATE_FLAG``; only 1/true/yes/on enables —
    # fail-safe OFF, the #1745 default decision). When ON, each question's
    # outcome records the #2886 owner's resolution over the reader-reachable
    # pool window (``pool[:effective_top_k]``; a two-sided approximation of
    # the reader's admitted set, #3594) via :func:`temporal_aggregate_verdict`
    # as ``temporal_aggregate_verdict`` — distinct-event tally for COUNT/TOTAL,
    # calendar difference for interval/before-offset/duration when the two
    # anchors are in hand, else an explicit abstention (``reason``). This is
    # the MEASUREMENT wiring the #2886 disposition named as its remainder
    # (mirrors #2521's ``aggregative_flag``): it does NOT change retrieval or
    # the answer — a reader-model swap stays #2013-gated — it records the
    # verdict so a gold-admitting run can split structural from conversion.
    temporal_aggregate: bool | None = None,
    # A6 (Slice A #2683, epic #2080): the evidence-package ASSEMBLY arm —
    # tri-state (True/False explicit, None = env
    # ``TORTOISE_LME_EVIDENCE_ASSEMBLY``; only 1/true/yes/on enables —
    # fail-safe OFF, the #1745 default decision). When ON, the reader-
    # context candidate list is built by ``tortoise.retrieval.package_evidence_pool``
    # (product, pure): a distilled point's OWN source raw chunks/turns
    # collapse into ONE package (point + ≤ one verbatim source ref), cross-
    # item near-dupe points restating the same fact dedupe to one slot, and
    # the package orders by D3 hit-type tier — distilled statement Points,
    # then verbatim source turn Points, then raw chunks — with the #1763/#1945
    # value mark breaking ties INSIDE a tier (#9092; it no longer picks the
    # tier, so a raw_chunk-marked chunk is ordered among chunks). The pool
    # recall surface (``ret["hits"]``, ``evidence_recall@k``) is UNCHANGED —
    # packaging only shapes what ``assemble_context`` hands the reader (the
    # measured context is ``reader_evidence@k`` / ``reader_surface@k``). The
    # A/B switch that MEASURES the Slice A package (docs/scoping/2026-09-09-
    # evidence-assembly-wave.md §9): identical questions, assembly ON vs OFF.
    # ⛔ The pre-#2978 form of that measurement ("deltas on the two C2
    # context-flooding regressions b6025781 / 4f54b7c9 recovering under the
    # arms") is VOID — #2978 (PR #3000) changed the window 3 days after the
    # slice merged, so the baseline it named cannot be produced. The
    # re-specified gate's STRUCTURAL leg is measured and recorded
    # (docs/runbook/8043-slice-a-t-gate.md; instrument
    # tools/longmem_eval/slice_a_flood_bound.py); the end-to-end ON/OFF
    # reader leg — 0 extra ingest, the arm is not in the run fingerprint —
    # is owned by the run in #8486.
    evidence_assembly: bool | None = None,
    # C6 (#2520, #2513): time-aware query expansion — tri-state (True/False
    # explicit, None = env ``TORTOISE_LME_TIME_AWARE_QE``; only
    # 1/true/yes/on enables — fail-safe OFF, the #1745 default decision).
    # Arming it (a) anchors the DENSE-leg query with the question date for a
    # PREFER-LATEST question, (b) applies a bounded recency weight for a
    # non-TR PREFER-LATEST question, and (c) reorders the FINAL pool
    # live-before-stale from the promoted supersession state. Non-TR only —
    # TR keeps its R5 #1544 stack untouched. ``time_aware_recency_weight``
    # is a TEST/measurement seam (default = the product constant); it is not
    # a harness knob.
    time_aware_qe: bool | None = None,
    time_aware_recency_weight: float | None = None,
    # #1786 (R5): the hybrid-arm collective retrieval deadline (ms) — the
    # eval passes EVAL_RETRIEVAL_BUDGET_MS (1500); None = SDK default
    # 500 ms. Threads ONLY the hybrid arm (``hybrid_search`` →
    # ``tortoise_fts_query``); the vector arm keeps VECTOR_TIMEOUT_MS.
    retrieval_budget_ms: int | None = None,
) -> dict[str, Any]:
    """Run retrieval for one question and compute recall@k + context stats.

    ``top_k`` is the design-locked context depth (default 20 — recall is
    reported at every k in ``ks``).
    #1947: candidates are fetched at the ``pool_size`` depth (default 120,
    knob ``TORTOISE_LME_POOL_SIZE`` — deepened from R1's ``max(ks)*3`` =
    60: reval3 showed 66% of marked evidence points never entered the
    60-item pool, so the C2 boost had no material; ``max(ks)`` is always
    the floor), the pool is deduped per-session (``max_chunks_per_session``
    raw chunks per session), recall@k is computed over the DEDUPED pool
    (``ret["hits"]`` == the pool — pinned contract).
    C1 (#1745): the reader's context is the budget-capped RANK-INTERLEAVED
    ``_assemble_context`` output (``context_points`` — points and chunks
    interleaved in true RRF rank order, bounded by ``max_context_tokens``
    AND ``context_item_cap`` (default 40, env
    ``TORTOISE_LME_CONTEXT_ITEMS``); TR keeps the pinned ``tr_top_k`` item
    cap). Since C1 the pool is an APPROXIMATE upper bound on what the
    reader sees (skip-not-starve can admit a lower-ranked marked item
    into the k-prefix) — ``reader_evidence@k`` (C4) is the independent
    reader-surface measure.
    C2 (#1745): ``evidence_boost`` (OFF by default in code — env
    ``TORTOISE_LME_EVIDENCE_BOOST`` or the explicit flag enables it)
    re-ranks marked hits by a stable rank offset BEFORE ``_recall_metrics``
    via read-time ``mark_for`` recompute;
    ``evidence_boost_answer_string`` / ``evidence_boost_verbatim`` /
    ``evidence_boost_source`` set the per-class multipliers (the #1763
    answer-string class — #1945 — carries the highest one). #1945: the
    outcome ALSO carries the honest answer-availability metric
    (``answer_string_evidence_recall@k`` — mark (d), over the effective
    pool) that report.py aggregates as
    ``retrieval.answer_string_evidence_recall@k``. Task 0
    (#1745): ``ranked_ids`` / ``evidence_turn_matches`` /
    ``ranked_ids_pre_boost`` are populated so the context composition is
    reconstructable.

    R5 (#1544) D4–D7 (TR questions only, ``question_type ==
    "temporal-reasoning"``): the pool is the point+event union
    (``hybrid_search`` entity_types — E2E-4's "no point-only filter"),
    recency-weighted by the engine (``recency_fields`` → ``recency_boost``
    keyed on the dataset's haystack_dates via graph createdAt/startedAt),
    TR-constraint detection drives a time-window filter BEFORE truncation
    (``tr_window_fallback`` when the filter would empty the dated pool —
    never starve the reader into abstention), and the reader context
    renders time-ascending (dated first, undated last). ``effective_top_k
    = tr_top_k if is_tr else top_k``. Recall metrics keep retrieval (RRF +
    date-weight) order — they measure retrieval, not rendering.
    """
    qid = question["question_id"]
    if retriever not in ("hybrid", "vector"):
        raise ValueError(f"retriever must be 'hybrid' or 'vector', got {retriever!r}")
    if retriever == "vector":
        return _vector_retrieve(sdk, question, qid, ks=ks, top_k=top_k)
    is_tr = question.get("question_type") == "temporal-reasoning"
    effective_top_k = tr_top_k if is_tr else top_k
    # C1 (#1745): the resolved reader-context item cap — TR questions keep
    # the pinned ``tr_top_k`` item cap (R5 flood control must never be
    # silently undone by the budget walk); non-TR uses the explicit arg or
    # the ``TORTOISE_LME_CONTEXT_ITEMS`` env default (40).
    if is_tr:
        eff_item_cap = tr_top_k
    elif context_item_cap is not None:
        eff_item_cap = context_item_cap
    else:
        from .rerank import _env_int
        eff_item_cap = _env_int("TORTOISE_LME_CONTEXT_ITEMS",
                                DEFAULT_CONTEXT_ITEM_CAP)
    answer_sessions = set(question.get("answer_session_ids") or [])
    dates: list[str] = question.get("haystack_dates") or []
    evidence_turn_ids = {
        f"lme:{qid}:s{si}:t{ti}"
        for si, session in enumerate(question.get("haystack_sessions") or [])
        for ti, turn in enumerate(session)
        if turn.get("has_answer")
    }

    # ── R6 (#1545) D3: scorer resolution precedes pool deepening — a
    # degraded (load-failure) question retrieves the SAME baseline pool as
    # the V3 run (never a 40-pool stand-in — D3/S11 pool contamination),
    # and the deep pool is only fetched when it would be honored. Call-time
    # imports keep the monkeypatch seam (tests inject a fake scorer). ──
    from .rerank import _env_float, _env_int, get_scorer, rerank_enabled, rerank_hits
    rerank_on = rerank_enabled(rerank)
    scorer, degrade_reason = (get_scorer(rerank_model) if rerank_on
                              else (None, ""))
    cap = (per_session_cap if per_session_cap is not None
           else _env_int("TORTOISE_LME_RERANK_CAP", 2))
    lam = (mmr_lambda if mmr_lambda is not None
           else _env_float("TORTOISE_LME_RERANK_LAMBDA", 0.7))
    pool_override = (rerank_pool if rerank_pool is not None
                     else _env_int("TORTOISE_LME_RERANK_POOL", 40))
    if rerank_on and scorer is not None:
        # applied arm — the deep pool gives the reranker reorderable
        # headroom (D4), and it is FLOORED at the #1947 baseline fetch depth
        # (#2992): the reranker can only reorder what it is handed, so a
        # pool below the baseline is a strict candidate loss (the 40-item
        # rerank default must never collapse the deepened pool).
        pool_limit = resolve_rerank_arm_pool_limit(
            rerank_pool=pool_override, max_k=max(ks), pool_size=pool_size)
    elif (rerank_pool is not None) and not rerank_on:
        # pool-only isolation arm (--rerank off --rerank-pool N): deeper
        # pool, baseline ordering, hits truncated to top_k (OQ5)
        pool_limit = max(rerank_pool, max(ks))
    else:
        # baseline / degraded / off — #1947: the deepened fetch depth
        # (default 120, knob TORTOISE_LME_POOL_SIZE; explicit arg wins);
        # max(ks) floor so the deepest recall horizon never measures a
        # truncated pool (recall@k is computed over the deduped pool).
        pool_limit = resolve_pool_size(
            max(ks),
            pool_size=pool_size,
            env_name="TORTOISE_LME_POOL_SIZE",
            default=DEFAULT_POOL_SIZE,
            exact=False,
        )

    # ── R3 (#1542) D4: per-leg trace (E2E-1 never-null leg-mix). The
    # retrieval records into ``legs`` at the engine (tortoise_fts_query) and
    # the result surfaces a SNAPSHOT copy (list(legs)) so late appends — a
    # cancelled worker thread past the 500ms deadline — can never mutate the
    # recorded outcome. Default-None callers are byte-identical. ──
    legs: list[dict] = []
    start = time.monotonic()
    # C2 (#2518, #2513): resolve the entity/fact-augmented key expansion
    # tri-state once, before retrieval — explicit flag wins, else the
    # ``TORTOISE_LME_ENTITY_KEY_EXPANSION`` env (fail-safe OFF: only
    # 1/true/yes/on enables — the #1745 default decision). Mirrors the
    # evidence-boost gate above; the outcome records the resolved bool so
    # the A/B arms are reconstructable (identical questions, ON vs OFF).
    if entity_key_expansion is not None:
        entity_key_expansion_on = entity_key_expansion
    else:
        from .rerank import _TRUTHY
        _eek_env = (os.environ.get("TORTOISE_LME_ENTITY_KEY_EXPANSION")
                    or "")
        entity_key_expansion_on = _eek_env.strip().lower() in _TRUTHY
    # C5 (#2521, #2513): resolve the aggregative-intent coverage-check arm
    # tri-state the same way (explicit flag > env > OFF — fail-safe: only
    # 1/true/yes/on enables). The resolved bool rides the outcome as the
    # arm marker; the verdict itself is recorded ONLY under the arm (the
    # off-path dict keeps today's exact shape, D2).
    if aggregative_flag is not None:
        aggregative_flag_on = aggregative_flag
    else:
        from .rerank import _TRUTHY as _AGG_TRUTHY
        _agg_env = (os.environ.get("TORTOISE_LME_AGGREGATIVE_FLAG")
                    or "")
        aggregative_flag_on = _agg_env.strip().lower() in _AGG_TRUTHY
    # #2886: resolve the deterministic temporal-aggregation arm tri-state the
    # same way (explicit flag > env > OFF — fail-safe: only 1/true/yes/on
    # enables). The verdict rides the outcome ONLY under the arm (D2: the
    # off-path dict keeps today's exact shape).
    if temporal_aggregate is not None:
        temporal_aggregate_on = temporal_aggregate
    else:
        from .rerank import _TRUTHY as _TA_TRUTHY
        _ta_env = (os.environ.get("TORTOISE_LME_TEMPORAL_AGGREGATE_FLAG")
                   or "")
        temporal_aggregate_on = _ta_env.strip().lower() in _TA_TRUTHY
    # A6 (Slice A #2683): resolve the evidence-package assembly tri-state the
    # same way (explicit flag > env > OFF — fail-safe: only 1/true/yes/on
    # enables). The resolved bool rides the outcome as the arm marker; the
    # package stats are recorded ONLY under the arm (off-path dict keeps
    # today's exact shape, D2).
    if evidence_assembly is not None:
        evidence_assembly_on = evidence_assembly
    else:
        from .rerank import _TRUTHY as _ASSEMBLY_TRUTHY
        _ass_env = (os.environ.get("TORTOISE_LME_EVIDENCE_ASSEMBLY")
                    or "")
        evidence_assembly_on = _ass_env.strip().lower() in _ASSEMBLY_TRUTHY
    # #2976: TR SESSION-LEVEL admission + completion (fail-safe OFF, the
    # #1745 default decision — explicit flag > env > OFF). Resolved here, once
    # per question, so the off path pays two bools and stays byte-identical.
    if tr_session_admission is not None:
        tr_session_admission_on = tr_session_admission
    else:
        from .rerank import _TRUTHY as _SA_TRUTHY
        tr_session_admission_on = (
            (os.environ.get("TORTOISE_LME_TR_SESSION_ADMISSION") or "")
            .strip().lower() in _SA_TRUTHY)
    if tr_session_completion is not None:
        tr_session_completion_on = tr_session_completion
    else:
        from .rerank import _TRUTHY as _SC_TRUTHY
        tr_session_completion_on = (
            (os.environ.get("TORTOISE_LME_TR_SESSION_COMPLETION") or "")
            .strip().lower() in _SC_TRUTHY)
    # a completion pass without session admission would reorder nothing the
    # reader sees (the item cap still binds) — refuse the incoherent pair
    # loudly rather than silently measuring a no-op arm.
    if tr_session_completion_on and not tr_session_admission_on:
        raise ValueError(
            "tr_session_completion requires tr_session_admission — completing "
            "sessions while the 12-item cap still binds measures nothing")
    # R1: pool-depth headroom — a monopolizing session's points must not
    # crowd other sessions out BEFORE dedup runs (E2E-1).
    # R5 (D4): TR questions fetch the point+event union (E2E-4's "no
    # point-only filter"); non-TR keeps the exact points-only path.
    # C2 (#2518, #2513): the entity/fact-augmented key expansion kwarg
    # rides ONLY the ON path — the OFF path passes NO new kwarg
    # (byte-identical, and hermetic hybrid_search stubs with strict
    # signatures stay compatible, matching the off-path conventions of the
    # R5/R6 retrieval knobs above).
    # C6 (#2520, #2513): resolve the time-aware arm tri-state (explicit flag
    # > env ``TORTOISE_LME_TIME_AWARE_QE`` > OFF — fail-safe: only
    # 1/true/yes/on enables, the #1745 default decision) and the freshness
    # intent ONCE. The arm is non-TR only (TR keeps the R5 stack untouched).
    if time_aware_qe is not None:
        time_aware_qe_on = time_aware_qe
    else:
        from .rerank import _TRUTHY as _TA_TRUTHY
        _ta_env = (os.environ.get("TORTOISE_LME_TIME_AWARE_QE") or "")
        time_aware_qe_on = _ta_env.strip().lower() in _TA_TRUTHY
    time_aware_intent = None
    time_aware_armed = bool(time_aware_qe_on and not is_tr)
    if time_aware_qe_on:
        from tortoise.time_aware import detect_temporal_intent
        time_aware_intent = detect_temporal_intent(question["question"])
    # C6: hoist the question date ABOVE the retrieval call. It was
    # previously bound only inside the TR branch and again for the reader
    # header; the non-TR arm needs it, so bind it once here and reuse it
    # everywhere (a single source — the TR branch and the header no longer
    # re-read it).
    question_date = question.get("question_date", "") or None

    _hybrid_kwargs: dict = {}
    if entity_key_expansion_on:
        _hybrid_kwargs["entity_key_expansion"] = True
    # C6: the anchor + recency weight ride the ON path only (blank off path
    # → the off-path output and the strict hermetic stubs are unchanged).
    _ta_recency_fields = None
    _ta_recency_boost = 0.0
    if time_aware_armed:
        _hybrid_kwargs["time_aware"] = True
        _hybrid_kwargs["query_date"] = question_date
        if (time_aware_intent is not None
                and time_aware_intent.kind == "prefer-latest"):
            from tortoise.time_aware import (
                DEFAULT_TIME_AWARE_RECENCY_WEIGHT,
            )
            _ta_recency_fields = {"point": "createdAt",
                                  "event": "startedAt"}
            _ta_recency_boost = (
                DEFAULT_TIME_AWARE_RECENCY_WEIGHT
                if time_aware_recency_weight is None
                else time_aware_recency_weight)
    hits = hybrid_search(
        sdk, question["question"],
        limit=pool_limit,
        leg_trace=legs,
        entity_types=("point", "event") if (is_tr and tr_events)
        else ("point",),
        recency_fields=(
            {"point": "createdAt", "event": "startedAt"}
            if is_tr else _ta_recency_fields),
        recency_boost=tr_date_weight if is_tr else _ta_recency_boost,
        # #1786 (R5): the eval's elevated hybrid-arm deadline (None keeps
        # the SDK-default 500 ms collective cap byte-identical).
        retrieval_budget_ms=retrieval_budget_ms,
        **_hybrid_kwargs,
    )
    latency_ms = (time.monotonic() - start) * 1000.0

    point_props = point_props_for_hits(sdk._get_proj(), [h["id"] for h in hits])
    # R5 (D8): event hits join the same annotation surface — merge the
    # event props (namespaces disjoint; lookup by h["id"] unchanged).
    event_props = event_props_for_hits(sdk._get_proj(), [h["id"] for h in hits])
    props = {**point_props, **event_props}

    # E3 (D7): resolve speaker for source-turn links whose turn node was NOT
    # itself retrieved — one batch query (the derivation surface E2E-5 builds
    # on; turn points carry their own speaker prop).
    turn_ids = [p.get("source_turn_id") for p in props.values()
                if p.get("source_turn_id")]
    speaker_by_turn = _speaker_for_turns(sdk._get_proj(), turn_ids)
    for p in props.values():
        if not p.get("speaker") and p.get("source_turn_id"):
            p["speaker"] = speaker_by_turn.get(p["source_turn_id"], "")

    # Annotate hits with session/has_answer/point_kind + promoted
    # supersession state (#1367). SearchResult carries sessionId only when
    # the engine populates it; fetch is single-query and canonical.
    # session_date comes from the dataset's haystack_dates (surfaced to the
    # reader so temporal questions are answerable — P1 #1144).
    # superseded_by/supersedes pass through from the search payload's D8
    # fields (additive — E5 #1537 decorates the embedded fallback too, so
    # markers render in embedded AND full modes).
    annotated = _annotate_hits(hits, props, dates)

    # ── R5 (D5): TR-constraint detection → time-window filter BEFORE
    # truncation (the in-window pool is what session_recall@k measures —
    # correct TR semantics). Defensive rule: when the filter would empty
    # the dated pool (no in-window hits), fall back to the unfiltered pool
    # — never starve the reader into abstention — recorded as
    # ``tr_window_fallback``. Non-TR questions skip detection entirely. ──
    tr_constraint = None
    tr_window_fallback = False
    if is_tr:
        # C6: ``question_date`` was hoisted above the retrieval call — one
        # binding for the whole function (the TR branch no longer re-reads
        # it; the non-TR time-aware arm needs the same value).
        try:
            year = int(question_date[:4]) if question_date else None
        except ValueError:
            year = None
        tr_constraint = detect_time_constraint(
            question["question"], default_year=year)
        if tr_constraint.kind in ("interval", "recency"):
            windowed = _apply_time_window(annotated, tr_constraint,
                                          question_date=question_date)
            if windowed:
                annotated = windowed
            else:
                tr_window_fallback = True  # keep the unfiltered pool

    # ── #2976: the temporal retrieval leg — an ADDITIVE rerank of the
    # event-referenced ordering/comparison TR class ("which happened first,
    # the X or the Y", "how many days passed between A and B"). The
    # diagnosis: gold evidence IS in the pool but at ranks 41–120 while the
    # reader window holds ~12–24 pure-semantic RRF items; the pre-#2976
    # machinery never fired because those questions name events, not dates.
    # The leg (``tortoise.temporal_leg``, pure/deterministic) promotes the
    # best content match for each comparison anchor AND fills the remaining
    # budget with date/session-spread evidence, then FUSES into the existing
    # RRF as one more leg (marked in the leg trace). It NEVER filters —
    # membership stays the semantic pool's (research §2, Mem0 read side:
    # additive rerank, "semantic relevance always dominates").
    #
    # WINDOW-TAIL PLACEMENT (the structural no-harm property):
    # ``temporal_leg_fusion_order`` fuses ``[head ids] + [picks]`` with
    # ``ceiling = effective_top_k − limit`` and passes that ceiling as the
    # leg's ``head`` exclusion, so a pick enters at the TAIL of the reader
    # window, is never double-counted in the leg list, and cannot displace
    # the visible head. Placement is structural, not a measured win: the
    # near-ceiling TF-IDF proxy in ``temporal_leg_replay.py`` scores the
    # rank-0 counterfactual equal-or-better, so that A/B belongs to the
    # eval lane against the real 0/52 base — see ``tortoise/temporal_leg.py``
    # for the measured table and the argument.
    #
    # The arm is env/flag-driven from this harness (``TORTOISE_LME_TEMPORAL_LEG``
    # or the explicit kwarg); ``tools/longmem_eval/run.py`` threads it via
    # the environment and stamps the resolved value into the run fingerprint
    # (``_build_fingerprint``) so a checkpoint cannot be resumed across arm
    # states. CLI-flag threading is the documented follow-up.
    #
    # Fail-safe OFF: explicit flag > env ``TORTOISE_LME_TEMPORAL_LEG`` >
    # OFF; a question with no temporal constraint, a non-TR question, or a
    # pool with no dated candidates (or no anchor-relevant candidates AND no
    # date window -- #10538's window arm promotes anchor-less pools whose
    # visible slots are session-clustered, see
    # tests/test_temporal_leg_date_window_10538.py) leaves the fused order
    # byte-identical. ──
    if temporal_leg is not None:
        temporal_leg_on = temporal_leg
    else:
        from .rerank import _TRUTHY as _TL_TRUTHY
        _tl_env = (os.environ.get("TORTOISE_LME_TEMPORAL_LEG") or "")
        temporal_leg_on = _tl_env.strip().lower() in _TL_TRUTHY
    # Resolve the weight BEFORE the gate so the telemetry field has ONE
    # meaning across both shapes: "the weight the leg runs with", with 0.0
    # meaning the arm is off (never "0.0 as a placeholder vs 1.0 as the
    # real value" depending on which branch built the dict).
    if temporal_leg_on:
        from tortoise.temporal_leg import (
            DEFAULT_TEMPORAL_LEG_WEIGHT as _TL_W_DEFAULT,
        )

        from .rerank import _env_float as _tl_env_float
        _tl_weight = (
            temporal_leg_weight if temporal_leg_weight is not None
            else _tl_env_float("TORTOISE_LME_TEMPORAL_LEG_WEIGHT",
                               _TL_W_DEFAULT))
    else:
        _tl_weight = 0.0
    temporal_leg_stats: dict[str, Any] = {
        "on": temporal_leg_on, "applied": False, "kind": None,
        "anchors": [], "picks": 0, "dated": 0, "leg": [],
        "ceiling": 0, "weight": _tl_weight,
    }
    if (temporal_leg_on and is_tr and annotated
            and tr_constraint is not None and tr_constraint.kind):
        from tortoise.temporal_leg import (
            DEFAULT_TEMPORAL_LEG_BUCKET_CAP,
            DEFAULT_TEMPORAL_LEG_LIMIT,
            effective_promotion_budget,
            temporal_leg_empty_reason,
            temporal_leg_fusion_order,
        )

        from .rerank import _env_int
        _tl_limit = (
            temporal_leg_limit if temporal_leg_limit is not None
            else _env_int("TORTOISE_LME_TEMPORAL_LEG_LIMIT",
                          DEFAULT_TEMPORAL_LEG_LIMIT))
        # report the CLAMPED budget the fused caller actually used (the
        # stats block is the ON/OFF reconstruction surface — never report a
        # knob value that was silently clamped away).
        _tl_limit = effective_promotion_budget(effective_top_k, _tl_limit)
        # #10538: a question that names a DATE RANGE instead of comparison
        # anchors targets the pool by that range. Resolve the SAME inclusive
        # ISO bounds the filter above resolved (one arithmetic, one resolver),
        # and hand them to the leg, which then promotes on session clustering
        # inside the range.
        #
        # ⚠️ HONEST NOTE (review cycle 2): because these bounds are the ones
        # ``_apply_time_window`` already filtered on, every surviving hit is
        # in-window, so this window does NOT select a subset here — the
        # clustering condition inside ``temporal_leg_order`` is the sole
        # targeting signal on the wired path. That holds for the
        # ``tr_window_fallback`` pool as well, which is why it is NOT a second
        # place the window selects: that pool is unfiltered because the filter
        # EMPTIED it (``tr_window_fallback`` is set only when
        # ``_apply_time_window`` returned ``[]``, i.e. no DATED hit was
        # in-window), and both seams resolve their bounds from the same
        # ``facet_window_bounds`` call with the same anchor — so
        # ``_in_date_window`` is false for every promotable candidate there
        # too and the arm cannot fire on it by construction (review cycle 6,
        # #10549: the earlier text claimed reachability here that does not
        # exist; pinned by
        # ``test_the_fallback_pool_cannot_fire_the_window_arm``). The window
        # carries reach only for a caller that passes a span the filter has
        # not already applied.
        # ``ordering`` has no computable bound (`facet_window_bounds` returns
        # ``None``) → ``None`` → byte-identical to the pre-#10538 leg.
        _tl_date_window = None
        if tr_constraint.kind in ("interval", "recency"):
            _tl_date_window = facet_window_bounds(
                tr_constraint.kind, tr_constraint.start, tr_constraint.end,
                None, anchor=question_date)
        # #10538: forward the placement knob so the rank-0 counterfactual the
        # module docstring parks on the eval lane is actually reachable here
        # (it needs no new code there — ``temporal_leg_fusion_order`` already
        # implements it — only this forward). Resolved fail-safe to the
        # shipped ``"tail"``, so the default path is byte-identical.
        _tl_placement = resolve_temporal_leg_placement(
            temporal_leg_placement,
            os.environ.get("TORTOISE_LME_TEMPORAL_LEG_PLACEMENT"))
        # #10538 non-eviction guard (owner ruling 2026-11-07): resolved from the
        # SAME env the fingerprint reads (one resolver, one answer), default ON.
        _tl_non_eviction = resolve_temporal_leg_non_eviction(
            temporal_leg_non_eviction,
            os.environ.get("TORTOISE_LME_TEMPORAL_LEG_NON_EVICTION"))
        _tl_guard_trace: dict[str, Any] = {}
        _tl_order, _tl_picks = temporal_leg_fusion_order(
            annotated, anchors=tr_constraint.anchors,
            window=effective_top_k, limit=_tl_limit,
            bucket_cap=DEFAULT_TEMPORAL_LEG_BUCKET_CAP,
            weight=_tl_weight, date_window=_tl_date_window,
            placement=_tl_placement, non_eviction=_tl_non_eviction,
            guard_trace=_tl_guard_trace,
            # the guard must judge the window the READER gets, i.e. the RUN's
            # raw-chunk cap — the same value the pool is deduped with a few
            # dozen lines below (``_dedup_pool(annotated, …)``). Passing this
            # module's default instead would let the guard clear a pick that
            # deletes a session from the real window (false PASS, #10538).
            max_chunks_per_session=max_chunks_per_session)
        _tl_dated = sum(1 for h in annotated if h.get("session_date"))
        temporal_leg_stats = {
            "on": True,
            "applied": bool(_tl_picks),
            "kind": tr_constraint.kind,
            "anchors": list(tr_constraint.anchors),
            "picks": len(_tl_picks),
            # #10538: the ceiling the fused caller ACTUALLY used — ``0`` on
            # the head arm, because that arm fuses the picks at leg ranks
            # 0..N by passing ``head_excl = 0`` (``tortoise/temporal_leg.py``).
            # Reporting the tail ceiling on a head row would put two
            # contradicting fields on exactly the row the ``placement`` key
            # exists to disambiguate, and would break this block's own rule
            # (report the effective value, never a knob the caller overrode).
            "ceiling": 0 if _tl_placement == "head"
                       else max(effective_top_k - _tl_limit, 0),
            "dated": _tl_dated,
            "leg": list(_tl_picks),
            "weight": _tl_weight,
            # #10538: which arm produced this row. A ``head`` run and a
            # ``tail`` run are not comparable numbers, so the receipt must
            # carry the arm (the same reason the CLAMPED budget above is
            # reported rather than the knob value).
            "placement": _tl_placement,
            # #10538 non-eviction guard (owner ruling 2026-11-07): whether the
            # rule was ENFORCED on this row, and — when it was — every pick it
            # refused, with which of the three conditions refused it. The
            # rejection list is the guard's own evidence: an empty leg whose
            # cause is the guard reads ``non_eviction_guard`` below, and this
            # block is where the ids come from.
            #
            # The two fields answer DIFFERENT questions and must not be
            # collapsed: ``non_eviction`` is the RESOLVED SWITCH (the rule's
            # state — True on the ``head`` counterfactual too, because the rule
            # is ON there as well), while ``non_eviction_applied`` is whether
            # the rule actually RAN on this row. It is read from the guard's
            # own trace, never re-derived from the knobs: the guard runs only
            # on the DATE-WINDOW arm's tail placement, so a knob-derived value
            # would claim enforcement on the unguarded ``#2976`` anchor arm and
            # on an inert leg. See :func:`non_eviction_applied`.
            "non_eviction": _tl_non_eviction,
            "non_eviction_applied": non_eviction_applied(_tl_guard_trace),
            # WHICH target selected the picks — ``"window"`` (the #10538 arm the
            # guard governs), ``"anchor"`` (the #2976 arm, unguarded by
            # decision) or ``"none"``. It is what makes ``applied: False``
            # legible: without it a scoped-out row and a row whose guard ran
            # and admitted everything look the same in the receipt.
            # ``or "none"`` keeps the DOCUMENTED three-value domain true at this
            # surface even if a future caller builds the trace itself without
            # stamping the inert value (``temporal_leg_order`` now always
            # stamps it — review cycle 4).
            "non_eviction_targeting": (_tl_guard_trace.get("targeting")
                                        or "none"),
            "non_eviction_rejected": list(
                _tl_guard_trace.get("rejected") or []),
        }
        if _tl_picks:
            _tl_by_id = {h["id"]: h for h in annotated}
            annotated = [_tl_by_id[pid] for pid in _tl_order
                         if pid in _tl_by_id]
            legs.append({"leg": "temporal", "ran": True, "degraded": False,
                         "reason": None, "count": len(_tl_picks)})
        else:
            # honest trace reason — the seven distinct empty-leg causes
            # (``no_window_candidates`` is the #10538 windowed miss)
            # (never launder a budget/anchor/weight miss as "no dates").
            legs.append({"leg": "temporal", "ran": True, "degraded": False,
                         "reason": temporal_leg_empty_reason(
                             dated=_tl_dated,
                             anchors=len(tr_constraint.anchors),
                             weight=_tl_weight,
                             budget=_tl_limit,
                             date_window=bool(_tl_date_window),
                            guard_rejected=len(
                                _tl_guard_trace.get("rejected") or [])),
                         "count": 0})

    # ── deduped pool (the retrieval contract: ret["hits"] == pool) ──
    pool = _dedup_pool(annotated, max_chunks_per_session=max_chunks_per_session)
    n_chunks_retrieved = sum(1 for h in annotated if _is_raw_chunk(h))
    n_chunks_pool = sum(1 for h in pool if _is_raw_chunk(h))
    # ── #1947: pool-depth diagnostic snapshot — captured pre-boost/pre-
    # rerank so marked-point membership reflects the FETCH depth (the C2
    # boost re-orders within the pool, never membership; rerank selection
    # truncates it). Emitted in the ``pool_depth`` outcome block. The D5
    # numerator (has_answer AND not raw chunk) matches evidence_recall@k;
    # marked chunks are the chunk-evidence view. ──
    depth_pool_size = len(pool)
    depth_marked_ranks = [
        i for i, h in enumerate(pool)
        if h["has_answer"] and not _is_raw_chunk(h)]
    depth_marked_chunk_ranks = [
        i for i, h in enumerate(pool) if h["has_answer"] and _is_raw_chunk(h)]

    # ── C3-1 (#2519, #2567): the coverage-completeness loop — retrieve →
    # check → expand → merge over the DEDUPED pool (product rules live in
    # tortoise/coverage_loop.py; this stage composes them on the annotated
    # pool where session linkage lives). CENSUS: the rule-based facet census
    # resolves the query's own entity anchors through the Object-name spine
    # (the #2518 seam) — countable entity-scoped facets only. CHECK
    # (coverage_gap): the pool is facet-incomplete when a census facet is
    # seeded in the guard window yet its session span is not fully covered
    # (partial evidence — the §7 facet-based rule: never re-rank the pool
    # that missed). Open-ended queries (no countable facet) never fire.
    # EXPAND: ONE targeted second sparse pass for the missing facet (hard
    # ≤1-extra-pass bound — the A4/C2 reserved-slot OR contract). MERGE:
    # additive union (base slots reserved) + the session-diverse rank
    # discipline — a same-session flood must never crowd the guard window.
    # Default OFF + env gate (TORTOISE_LME_COVERAGE_LOOP); TR questions keep
    # the R5 date machinery and skip the loop; any failure keeps the
    # ORIGINAL pool (fail-open, byte-identical). ──
    # #2513 (#10629 review): resolve the floor-term arm ONCE here — before the
    # first composition that spends it — and express it once, through
    # ``_floor_arm_guard_kwargs``, so the coverage-loop leg and the
    # re-injection leg can never disagree about what arm they are running.
    if floor_term is not None:
        floor_term_on = bool(floor_term)
    else:
        from .rerank import _TRUTHY
        _ft_env = (os.environ.get("TORTOISE_LME_FLOOR_TERM") or "")
        floor_term_on = _ft_env.strip().lower() in _TRUTHY
    _guard_arm = _floor_arm_guard_kwargs(
        floor_term=floor_term_on, guard_per_session_cap=guard_per_session_cap)
    if coverage_loop is not None:
        coverage_loop_on = coverage_loop
    else:
        from .rerank import _TRUTHY
        _cl_env = (os.environ.get("TORTOISE_LME_COVERAGE_LOOP") or "")
        coverage_loop_on = _cl_env.strip().lower() in _TRUTHY
    # per-outcome loop markers (§8 census — the off-arm records zeros so the
    # 2×2 with the #2518 arm stays reconstructable per question).
    loop_fired_facet: str | None = None
    loop_iterations = 0
    loop_merged_added = 0
    loop_latency_ms = 0.0
    if coverage_loop_on and not is_tr and pool:
        from tortoise import coverage_loop as _cl
        _t_loop = time.monotonic()
        try:
            # session dates for the date-range facet qualification (the R5
            # interval/recency bounds) — {dataset session id: ISO date}.
            _q_sids = question.get("haystack_session_ids") or []
            _q_dates = question.get("haystack_dates") or []
            _session_dates = {
                sid: _q_dates[i] for i, sid in enumerate(_q_sids)
                if i < len(_q_dates) and sid} or None
            _facets = _cl.facet_census(
                sdk._get_proj(), question["question"],
                session_dates=_session_dates)
            _missing_facets = _cl.coverage_gap(
                _facets, pool, window=_LOOP_WINDOW)
            if _missing_facets:
                loop_fired_facet = _missing_facets[0].key
                _exp = _cl.loop_expansion_pass(
                    sdk._get_proj(), question["question"],
                    _missing_facets,
                    limit=pool_limit, excluded_statuses=(),
                    leg_trace=legs)
                loop_iterations = int(_exp.get("iterations") or 0)
                _expanded = _exp.get("expanded_ids") or []
                _pool_ids = {h["id"] for h in pool}
                _new_ids = [pid for pid in _expanded
                            if pid not in _pool_ids]
                if _new_ids:
                    # annotate the recovery hits on the SAME surface as the
                    # base pool (props → speaker derivation → annotation).
                    _add_props = point_props_for_hits(
                        sdk._get_proj(), _new_ids)
                    _turn_ids = [
                        p.get("source_turn_id")
                        for p in _add_props.values()
                        if p.get("source_turn_id")]
                    _spk = _speaker_for_turns(sdk._get_proj(), _turn_ids)
                    for p in _add_props.values():
                        if (not p.get("speaker")
                                and p.get("source_turn_id")):
                            p["speaker"] = _spk.get(
                                p["source_turn_id"], "")
                    _raw_new = [
                        {"id": pid,
                         "content": (_add_props.get(pid) or {}).get(
                             "content", ""),
                         "match_source": "fts"}
                        for pid in _new_ids]
                    _added_hits = annotate_pool_additions(
                        _raw_new, _add_props, dates, match_source="fts")
                    # additive union in SECOND-PASS relevance order (the A4
                    # leg-merge contract at pool level): the re-query's
                    # ranked members lead — base hits it re-found keep their
                    # pass rank, newly surfaced recovery hits join at their
                    # pass rank; base hits the sparse re-query cannot see
                    # keep their base ranks appended after.
                    _merged = _cl.merge_expansion_order(
                        pool, _added_hits, _expanded)
                    # the SHARED guard → C5 re-cap contract (C4 #2517): the
                    # session-diverse window discipline then the per-session
                    # raw-chunk cap through ONE function — the ablation
                    # toggle lives inside it, never in a second entry point.
                    _merged = _guard_and_recap_pool(
                        _merged, guard=True, window=_LOOP_WINDOW,
                        **_guard_arm,
                        max_chunks_per_session=max_chunks_per_session)
                    _merged_ids = {h["id"] for h in _merged}
                    loop_merged_added = len(
                        set(_new_ids) & _merged_ids)
                    pool = _merged
        except Exception:  # noqa: BLE001, RUF100
            # fail-open: any loop failure keeps the ORIGINAL pool —
            # byte-identical to the one-shot result (the A4/C2 posture).
            import logging as _logging
            _logging.getLogger(__name__).warning(
                "C3-1 coverage loop failed for %s — keeping the original "
                "pool (fail-open)", qid, exc_info=True)
            loop_fired_facet = None
            loop_iterations = 0
            loop_merged_added = 0
        loop_latency_ms = (time.monotonic() - _t_loop) * 1000.0
    coverage_loop_stats = {
        "on": coverage_loop_on,
        # #2513: the arm the RUN resolved (one value, shared by both
        # compositions through ``_guard_arm``), recorded beside this
        # composition's ``on`` — this composition SPENDS it only when ``on``
        # is true; the value is stamped either way so a receipt reader never
        # has to guess which arm produced the pool.
        "floor_term": floor_term_on,
        "guard_per_session_cap": _guard_arm["per_session_cap"],
        "loop_iterations": loop_iterations,
        "loop_fired_facet": loop_fired_facet,
        "loop_merged_added": loop_merged_added,
        "loop_window": _LOOP_WINDOW,
        "loop_latency_ms": round(loop_latency_ms, 2),
        "tr_excluded": bool(is_tr),
    }

    # ── C4 (#2517/#2568, #2513): source-session re-injection — from the
    # SEEDED rank-window approximation of the reader-reachable pool head
    # (a RANK trigger, label-free: never a stored/read-time mark, which the
    # product does not have; the window follows the reader's ADMISSION
    # predicate but not its budget caps — see
    # session_reinjection.DEFAULT_REINJECTION_SEED_WINDOW), fetch the
    # rest of each seeded session's verbatim material — the PRODUCT's
    # episodic TURN points (pointKind 'event', shape-constrained) by
    # default, reached through the Session-[:CONTAINS]->Point edge the
    # product writes; the raw ``session-transcript`` chunk kind stays
    # addressable for the eval A/B — in ONE batched query and
    # splice them back immediately after that session's LAST base hit —
    # additive ON THE POOL, so an injected item never drops a base item
    # FROM IT. That is NOT reader-additivity (#10540): the reader consumes
    # a PREFIX of the pool, so an injected item inside that window
    # displaces one base hit, and a session whose hits sat at the window's
    # tail can lose its representation ENTIRELY — the crowding this arm's
    # outcome forbids and every pre-#10540 census key could not see. The
    # reader-window census ~215 lines below
    # (``session_reinjection.reader_window_displacement``) measures
    # exactly that. The
    # shared guard then re-caps through the same contract C3-1 uses.
    # Product rules live in tortoise/session_reinjection.py. INSERTION
    # POINT IS PINNED: after the C3-1 block, before the C2 boost — the
    # three post-stages that move pool-based metrics run in stage order
    # C3-1 guard → C4 guard → C2 boost, and run.py REFUSES a both-arms-ON
    # run at arm resolution (two owners of one pool order are refused, not
    # left order-dependent). TR questions keep the R5 date machinery and
    # skip; any failure keeps the ORIGINAL pool (fail-open, byte-
    # identical). OFF by default + env gate
    # (TORTOISE_LME_SESSION_REINJECTION). ──
    if session_reinjection is not None:
        reinjection_on = session_reinjection
    else:
        from .rerank import _TRUTHY
        _sr_env = (os.environ.get("TORTOISE_LME_SESSION_REINJECTION") or "")
        reinjection_on = _sr_env.strip().lower() in _TRUTHY
    reinjection_guard = (session_reinjection_guard
                         if session_reinjection_guard is not None else True)
    # the seed window is DERIVED from the resolved reader item cap so a
    # non-default TORTOISE_LME_CONTEXT_ITEMS cannot silently desynchronise
    # it (the product constant is the fallback), and it is spent the way the
    # reader spends item slots: `admitted=_has_claim_text` at the call below
    # makes a claim-text-less hit consume NO slot, mirroring
    # assemble_context's #2978 skip. Without that predicate the seed was the
    # raw pool prefix, so a session whose first pool appearance landed in a
    # skipped-hit gap was reader-reachable yet unseeded (#3594) — a bias on
    # exactly the signal this arm measures. Residual, and it is TWO-SIDED —
    # NOT an upper bound: the reader's token and byte caps are
    # budget-dependent and are NOT modelled here, and a cap-dropped hit
    # consumes no reader item slot but DOES consume a seed slot, so the
    # seed can also miss a session the reader admits below a cap-dropped
    # hit — the same bias #3594 removes, on the rarer cap path. Seeding
    # from assemble_context's returned list would be exact, but the seed
    # runs BEFORE the reader assembles (and the reader assembles
    # context_candidates, not pool), so it is not a local change (#3594).
    _sr_seed_window = (eff_item_cap if eff_item_cap is not None
                       else DEFAULT_REINJECTION_SEED_WINDOW)
    _sr_seed_limit = DEFAULT_REINJECTION_SEED_SESSIONS
    # The reader's item cap IS its window: ``reader_window_displacement``
    # measures crowding against the prefix the reader actually consumes, so
    # the window is the caller's resolved cap. The branch below is a
    # direct-caller fallback reading ``DEFAULT_CONTEXT_ITEM_CAP`` (40) — the
    # SAME constant ``eff_item_cap`` itself falls back to above — and NOT
    # ``assemble_context``'s own default, which is ``top_k``; and it is
    # unreachable from here, because ``eff_item_cap`` is always resolved to an
    # int above. Kept as a floor, not as a claim about the reader. It names
    # the constant the CODE reads: the seed window's constant is numerically
    # 40 today too, so a comment naming it would be true only by coincidence.
    _sr_reader_window = (eff_item_cap if eff_item_cap is not None
                         else DEFAULT_CONTEXT_ITEM_CAP)
    # …with ONE exception, and it is a narrowing, not a widening: on the
    # POOL-ONLY isolation arm (``--rerank off --rerank-pool N``) this lane
    # truncates the delivered pool to ``top_k`` BEFORE assembly
    # (``pool = pool[:top_k]`` below — the OQ5 reader invariant), while the
    # assembled item cap stays ``eff_item_cap``. A window of
    # ``eff_item_cap`` there would census items the reader never received and
    # over-report crowding — injected items AND displaced base items alike —
    # on exactly the arm a pool-depth sweep reads. ``min(cap, top_k)`` is the
    # tightest window that arm admits. What it does NOT do is make the count
    # incapable of under-counting: that holds only while
    # ``top_k <= eff_item_cap``, because then the cut and the window coincide
    # and no candidate below the window exists to be admitted. ``--top-k`` and
    # ``--context-items`` are independent flags (``run.py``), so with
    # ``top_k > eff_item_cap`` the cut sits ABOVE the window,
    # ``assemble_context`` walks past ``eff_item_cap`` whenever a skip frees a
    # slot, and a hit below the window IS delivered without being counted —
    # the same under-count as on every other arm. The skip mechanism inside
    # the prefix over-counts it on all arms. The R6 rerank arm below cannot be
    # narrowed this way: it re-SELECTS from the whole pool instead of cutting
    # a prefix. ``top_k`` (not ``effective_top_k``) is the value the
    # truncation site reads, and the census excludes TR questions anyway,
    # where the two differ.
    #
    # ⛔ THE WINDOW IS DERIVED FROM THE TRUNCATION SHAPE, NOT FROM A FLAG
    # (#10632 review P2). THREE sites below cut the delivered pool to a
    # ``top_k`` prefix — the pool-only arm, the D3(a)/S25 load-failure
    # degrade (``scorer is None``) and the D8c score-failure degrade
    # (``rerank_hits`` reports ``applied: False``) — and the last two are
    # DECIDED by the R6 stage, i.e. AFTER this line. A flag test written here
    # therefore saw the pool-only arm alone: on the two degrade arms the
    # window stayed ``eff_item_cap`` (40) while the reader received at most
    # ``top_k`` (20), so ``injected_in_window`` / ``base_displaced``
    # over-reported crowding and ``sessions_lost`` could name a session as
    # lost that the reader never had — all stamped ``measured: True``. So
    # each cutting site DECLARES its cut (``_sr_prefix_cut = len(pool)``) and
    # the census is TAKEN after the R6 stage (``_sr_census_inputs``), which
    # makes the window follow the shape the pool actually has. The
    # applied-rerank arm declares nothing: it re-selects rather than cuts, so
    # its census stays the pre-rerank positional approximation its docstring
    # already declares.
    _sr_prefix_cut: int | None = None
    _sr_census_inputs: tuple[list[dict], list[dict]] | None = None
    # per-outcome census (§2): the OFF arm records the same zeroed shape so
    # the arm delta stays reconstructable per question. That zeroed
    # ``sessions_before``/``sessions_after`` is a DESIGN, not a measurement —
    # no census is taken on this arm — so a consumer deriving a rate from it
    # (``len(sessions_lost) / sessions_before``) must guard the zero rather
    # than read it as "the reader's window held no sessions". Filling in the
    # base window's real counts here was considered and declined: the two arms
    # would then report DIFFERENT quantities under the same key, which is what
    # breaks the per-question arm delta this comment exists to record.
    #
    # ``measured`` is therefore ``False`` in this shape, and it is the ONLY key
    # that separates it from a real zero. Every path that never reaches the
    # census below keeps it: the whole OFF arm, a TR question, an ON-arm
    # question where no injected group materialised, a fetch that reported
    # not-ok, and a merge-stage failure. ``measured: True`` with zeroed counts
    # makes "the census ran and found no crowding" indistinguishable from "no
    # census was taken (or the arm did nothing)", so a consumer filtering on
    # ``measured`` — the documented way to use it — silently folds half a
    # corpus's OFF-arm questions into the crowding sample. Only the census (or
    # its own ``except``, which writes ``None`` values) reports ``True``.
    sr_seeds: list[str] = []
    sr_seeded = 0
    sr_injected_per_session: dict[str, int] = {}
    sr_injected_total = 0
    sr_injected_per_session_merged: dict[str, int] = {}
    sr_injected_merged = 0
    sr_dropped_by_cap = 0
    sr_fetch_ok = False
    sr_total_cap_hit = False
    sr_window_displacement: dict[str, object] = {
        "window": _sr_reader_window, "injected_in_window": 0,
        "base_displaced": 0, "sessions_lost": [],
        "sessions_before": 0, "sessions_after": 0, "measured": False}
    # The placeholder above carries the cap; its ``window`` is refined below
    # once the pool's shape is final (``_sr_prefix_cut``), EVEN when no
    # census is taken — an unmeasured question still reports the window it
    # would have censused.
    sr_latency_ms = 0.0
    if reinjection_on and not is_tr and pool:
        from tortoise import session_reinjection as _sr

        # MEASUREMENT-ONLY knob (#2513 total-cap sweep). At the shipped turn
        # grain the C5 re-cap does NOT bound injected turn points, so the
        # TOTAL budget is the only volume guard on the injection
        # (session_reinjection.py:~109). Whether the shipped value truncates
        # the arm is therefore only answerable by sweeping it — and the
        # product function already takes it as a parameter
        # (``source_session_chunk_pass(total_cap=…)``), so no product code
        # changes. The product constant stays the shipped DEFAULT, never a
        # ceiling; the clamp (``rerank._env_int``) falls garbage / <1 back
        # to the constant — never a crash. Precedence: the RUN-RESOLVED
        # value (below) > env > product constant.
        #
        # #2513 (delta-review P1): the run path resolves this knob ONCE,
        # before the question loop (``run._resolve_reinjection_total_cap``),
        # and passes it explicitly via ``session_reinjection_total_cap`` —
        # EXACTLY the sibling-knob contract (TORTOISE_LME_CONTEXT_ITEMS /
        # _POOL_SIZE / _RERANK_CAP are all resolved in run.py before the
        # loop and ride the checkpoint fingerprint + methodology record).
        # Re-reading the env HERE is legitimate only as the direct-caller
        # fallback: a lazily-read cap would let a cap-10 checkpoint be
        # resumed by a cap-15 run (two injection volumes blended into one
        # artifact that declares one config), because the env is not part
        # of any fingerprint.
        #
        # #2513 (delta-review P2): the explicit branch is clamped through the
        # SAME ``_clamp_int`` as the env fallback — a direct caller passing
        # 0 / -3 / '15' resolves identically to the env cases, so the claim
        # above ("the run path and a direct caller can never resolve the
        # knob differently") is true by construction, not by convention.
        from .rerank import _clamp_int, _env_int
        _sr_total_cap = (
            _clamp_int(session_reinjection_total_cap,
                       DEFAULT_REINJECTION_TOTAL_ITEMS)
            if session_reinjection_total_cap is not None
            else _env_int("TORTOISE_LME_REINJECTION_TOTAL_CAP",
                          DEFAULT_REINJECTION_TOTAL_ITEMS))
        _t_sr = time.monotonic()
        try:
            _seeds = _sr.seeded_sessions(
                pool, window=_sr_seed_window, limit=_sr_seed_limit,
                admitted=_has_claim_text)
            sr_seeds = [s.session_id for s in _seeds]
            sr_seeded = len(sr_seeds)
            if _seeds:
                _fetch = _sr.source_session_chunk_pass(
                    sdk._get_proj(), [s.point_id for s in _seeds],
                    pool_ids={h["id"] for h in pool},
                    per_session_cap=DEFAULT_REINJECTION_PER_SESSION,
                    total_cap=_sr_total_cap)
                sr_fetch_ok = bool(_fetch.get("ok"))
                sr_dropped_by_cap = int(_fetch.get("dropped_by_cap") or 0)
                sr_total_cap_hit = bool(_fetch.get("total_cap_hit"))
                # the FETCH census is recorded the moment the fetch returns:
                # a later annotate/merge failure must not read as "the graph
                # fetch is broken" (the two stages are distinguishable —
                # injected_total>0 with injected_merged==0 is a merge-stage
                # failure; injected_total==0 with fetch_ok==False is a fetch
                # failure).
                sr_injected_per_session = {
                    sid: len(_rows)
                    for sid, _rows in (_fetch.get("by_session") or {}).items()}
                sr_injected_total = sum(sr_injected_per_session.values())
                # ``dropped_by_cap``/``total_cap_hit`` are FETCH-stage facts
                # recorded with no later clearing point. Since #2517 they are
                # BOTH live at the shipped defaults: the total budget (10) is
                # below the structural fan-out (seed_sessions * per_session =
                # 15), so ``total_cap_hit`` is reachable, and
                # ``dropped_by_cap`` counts per-session AND total drops.
                _added_by_session: dict[str, list[dict]] = {}
                if sr_fetch_ok:
                    # ONE annotation pass over ALL fetched ids (the C3-1
                    # precedent) — not one props+speaker pair per seeded
                    # session, which made the cost model "1 batched query"
                    # false at up to 5 seeds.
                    _all_ids = [r["id"]
                                for _rows in (_fetch.get("by_session")
                                              or {}).values()
                                for r in _rows]
                    _by_annotated: dict[str, dict] = {}
                    if _all_ids:
                        # annotate on the SAME surface as the base pool
                        # (props → speaker derivation → annotation) and
                        # stamp the driver's OWN leg ("session"), never a
                        # borrowed "fts".
                        _props = point_props_for_hits(
                            sdk._get_proj(), _all_ids)
                        _turn_ids = [
                            p.get("source_turn_id")
                            for p in _props.values()
                            if p.get("source_turn_id")]
                        _spk = _speaker_for_turns(
                            sdk._get_proj(), _turn_ids)
                        for p in _props.values():
                            if (not p.get("speaker")
                                    and p.get("source_turn_id")):
                                p["speaker"] = _spk.get(
                                    p["source_turn_id"], "")
                        _raw = [
                            {"id": pid,
                             "content": (_props.get(pid) or {}).get(
                                 "content", "")}
                            for pid in _all_ids]
                        _hits = annotate_pool_additions(
                            _raw, _props, dates, match_source="session")
                        _by_annotated = {h["id"]: h for h in _hits}
                    for _sid, _rows in (_fetch.get("by_session")
                                        or {}).items():
                        _group = [_by_annotated[r["id"]] for r in _rows
                                  if r["id"] in _by_annotated]
                        if _group:
                            _added_by_session[_sid] = _group
                    if _added_by_session:
                        _pre_merge_pool = pool
                        _merged = _sr.reinjection_merge_order(
                            pool, _added_by_session,
                            seed_order=[s.session_id for s in _seeds],
                            guard=reinjection_guard,
                            guard_window=_LOOP_WINDOW,
                            **_guard_arm,
                            max_chunks_per_session=max_chunks_per_session)
                        _merged_ids = {h["id"] for h in _merged}
                        sr_injected_per_session_merged = {
                            sid: sum(1 for h in v if h["id"] in _merged_ids)
                            for sid, v in _added_by_session.items()}
                        sr_injected_merged = sum(
                            sr_injected_per_session_merged.values())
                        # READER-WINDOW census (#10540): ``injected_merged``
                        # counts items that reached the POOL. The reader
                        # consumes a PREFIX of it, so the crowding this arm's
                        # outcome forbids — base hits, and whole sessions,
                        # pushed past the cut by the injection — was invisible
                        # in every prior census key. Measured on 63981d152 at
                        # the shipped budgets: 10 base hits displaced and two
                        # sessions lost entirely, while ``injected_merged``
                        # read a healthy 10.
                        # The ARM DECISION comes first: a pure measurement
                        # must never decide whether the treatment is applied.
                        # ``pool = _merged`` therefore precedes the census
                        # below, which has its OWN except — a measurement
                        # failure leaves the merged pool intact and records
                        # an explicit unmeasured marker instead of the zeroed
                        # shape (a zero there would read as "no crowding"
                        # and as a merge-stage failure at once).
                        pool = _merged
                        # DEFERRED census (#10632 review P2): the window is
                        # a function of the truncation the R6 stage applies
                        # below, so the two lists are captured here (the arm
                        # decision is already made) and measured there.
                        _sr_census_inputs = (_pre_merge_pool, _merged)
        except Exception:  # noqa: BLE001, RUF100
            # fail-open: any failure (fetch OR annotate/merge stage) keeps
            # the ORIGINAL pool — byte-identical to the one-shot result. The
            # SEED census AND the FETCH census are NOT wiped: "seeded but the
            # fetch failed" must stay distinguishable from "nothing seeded"
            # (a systematically broken fetch would otherwise read as an
            # honest null), and a merge-stage failure must not impersonate a
            # graph outage. Only the MERGED counters are cleared.
            import logging as _logging
            _logging.getLogger(__name__).warning(
                "C4 source-session re-injection failed for %s — keeping "
                "the original pool (fail-open)", qid, exc_info=True)
            sr_injected_per_session_merged = {}
            sr_injected_merged = 0
            # the merge failed, so there is nothing coherent to census
            _sr_census_inputs = None
        sr_latency_ms = (time.monotonic() - _t_sr) * 1000.0
    session_reinjection_stats = {
        "on": reinjection_on,
        # #2513: the arm the RUN resolved — the same value as
        # ``coverage_loop_stats``, spent here only when ``on`` is true (see
        # the note there).
        "floor_term": floor_term_on,
        "guard_per_session_cap": _guard_arm["per_session_cap"],
        "seed_window": _sr_seed_window,
        "seed_limit": _sr_seed_limit,
        "seed_sessions": sr_seeds,
        "seeded": sr_seeded,
        "injected_per_session": sr_injected_per_session,
        "injected_total": sr_injected_total,
        "injected_per_session_merged": sr_injected_per_session_merged,
        "injected_merged": sr_injected_merged,
        "dropped_by_cap": sr_dropped_by_cap,
        "reader_window_displacement": sr_window_displacement,
        "fetch_ok": sr_fetch_ok,
        "total_cap_hit": sr_total_cap_hit,
        "guard": reinjection_guard,
        "latency_ms": round(sr_latency_ms, 2),
        "tr_excluded": bool(is_tr),
    }

    # ── C2 (#1745): evidence-mark boost — applied to the DEDUPED pool
    # BEFORE ``_recall_metrics``. Among the pool-metric movers it is the
    # LAST stage: the post-stages run in stage order
    # C3-1 guard → C4 guard → C2 boost (the pre-#2517 comment claiming C2
    # was "the only pool-metric mover" was stale once the loop landed).
    # OFF by default in code —
    # enabled only by the explicit ``evidence_boost`` flag or the
    # ``TORTOISE_LME_EVIDENCE_BOOST`` env (fail-safe OFF: only
    # 1/true/yes/on enables — the plan's default decision: ON for the
    # re-validation run). Stage order vs R6 rerank:
    # boost-before-rerank (documented, P3). TR questions boost too — the
    # window filter already ran; the boost only re-ranks within it. ──
    if evidence_boost is not None:
        boost_on = evidence_boost
    else:
        from .rerank import _TRUTHY
        boost_env = (os.environ.get("TORTOISE_LME_EVIDENCE_BOOST") or "")
        boost_on = boost_env.strip().lower() in _TRUTHY
    if boost_on:
        from .rerank import _env_boost_float
        bas = (evidence_boost_answer_string
               if evidence_boost_answer_string is not None
               else _env_boost_float("TORTOISE_LME_EVIDENCE_BOOST_ANSWER_STRING",
                                     DEFAULT_EVIDENCE_BOOST_ANSWER_STRING))
        bv = (evidence_boost_verbatim if evidence_boost_verbatim is not None
              else _env_boost_float("TORTOISE_LME_EVIDENCE_BOOST_VERBATIM",
                                    DEFAULT_EVIDENCE_BOOST_VERBATIM))
        bs = (evidence_boost_source if evidence_boost_source is not None
              else _env_boost_float("TORTOISE_LME_EVIDENCE_BOOST_SOURCE",
                                    DEFAULT_EVIDENCE_BOOST_SOURCE))
        pool, evidence_boost_stats = _apply_evidence_boost(
            pool, mark_for=evidence.mark_for_question(question),
            boost_answer_string=bas, boost_verbatim=bv, boost_source=bs)
    else:
        evidence_boost_stats = {
            "applied": False,
            "pre_boost_ranked_ids": [h["id"] for h in pool],
        }

    # ── evidence denominators (D5 split, #1540): turn/evidence recall count
    # extracted points ONLY (pointKind <> session-transcript); containment-
    # marked raw chunks contribute exclusively to chunk_evidence_recall@k
    # (removes the granularity-bias confound: with chunks in the shared
    # denominator, the per-session chunk cap would structurally cap the
    # numerator below it and the ceiling would tighten as chunk_turns
    # shrinks). ── The query shapes live in the SHARED evidence-mark census
    # helper (retrieve.py, #1785 P2-7) so the retrieval path, the pre-
    # retrieval gate, the post-retrieval census, and the per-session census
    # can never drift on the D5 pointKind filter.
    ev_rows = evidence_mark_count(sdk._get_proj(), qid)
    evidence_point_count = ev_rows[0][0] if ev_rows else 0
    ch_rows = sdk._get_proj().g.query(
        "MATCH (p:Point) WHERE p.lme_question_id = $q AND p.has_answer = true "
        f"AND {CHUNK_KIND_FILTER} "
        "RETURN count(*)", params={"q": qid}).result_set
    chunk_evidence_point_count = ch_rows[0][0] if ch_rows else 0

    # ── R3 (#1542) D3: write-time embedding coverage — the dense leg is
    # OBSERVABLE per question, never assumed. In the fresh-graph protocol
    # every Point for the question is written by this ingest, so coverage IS
    # write-time embedding coverage: 1.0 with the embedder present, 0.0
    # (recorded, never silent) without; a question with zero points yields
    # None (pinned shape, no crash). ──
    cov_rows = sdk._get_proj().g.query(
        "MATCH (p:Point) WHERE p.lme_question_id = $q "
        "RETURN count(p), count(p.embedding)",
        params={"q": qid}).result_set
    total_pts, embedded_pts = cov_rows[0] if cov_rows else (0, 0)
    embedding_coverage = (embedded_pts / total_pts) if total_pts else None

    # ── R6 (#1545): post-fusion rerank stage — the measured surface (S11).
    # Off-path byte-identical (no rerank keys, no extra queries); the
    # reader/context invariant holds on EVERY path:
    #   * non-applied (pool-only / score-failure / load-failure degrade):
    #     hits truncated to top_k (len(hits) == context_point_count ==
    #     min(len(pool), top_k));
    #   * applied: rerank_hits returns the SELECTED-ONLY reordered list, so
    #     len(hits) == selected_count <= top_k;
    #   * plain off (no rerank, no pool override): the full deduped pool
    #     UNTRUNCATED (today's behavior — the two coincide at defaults
    #     where the pool <= top_k).
    rerank_pass: dict[str, Any] = {"applied": False, "dropped": 0}
    rerank_ms = 0.0
    if rerank_on:
        t0 = time.monotonic()
        applied = False
        if scorer is None:
            # degraded: 20-pool fallback + truncation (D3(a)/S25) — never a
            # 40-pool stand-in masquerading as a rerank result
            rerank_pass["degrade_reason"] = degrade_reason
            pool = pool[:top_k]
            _sr_prefix_cut = len(pool)      # the reader's window (#10632)
        else:
            pool_recall = _recall_metrics(
                pool, ks=ks, answer_sessions=answer_sessions,
                evidence_turn_ids=evidence_turn_ids,
                evidence_point_count=evidence_point_count,
                chunk_evidence_point_count=chunk_evidence_point_count)
            selected, stats = rerank_hits(
                question["question"], pool, scorer=scorer,
                proj=sdk._get_proj(), top_k=top_k,
                per_session_cap=cap, lambda_=lam)
            applied = bool(stats.get("applied", True))
            if applied:
                rerank_pass.update(stats)
                rerank_pass["pool_size"] = len(pool)
                rerank_pass["pool_recall@k"] = {
                    "session": pool_recall[0], "turn": pool_recall[1],
                    "evidence": pool_recall[2],
                    "chunk_evidence": pool_recall[3]}
                pool = selected          # the hits ARE the reader's context
            else:
                # score-failure degrade (D8c) — same contract as load-failure
                rerank_pass["degrade_reason"] = stats.get("degrade_reason", "")
                pool = pool[:top_k]      # reader/context invariant
                _sr_prefix_cut = len(pool)  # the reader's window (#10632)
        rerank_pass["applied"] = applied
        rerank_ms = (time.monotonic() - t0) * 1000.0
    elif (rerank_pool is not None) and not rerank_on:
        pool = pool[:top_k]              # pool-only arm: reader sees top_k
        _sr_prefix_cut = len(pool)       # the reader's window (#10632)

    # ── #10540: the READER-WINDOW census, taken HERE because its window is a
    # property of the pool this function finally hands on. Every cutting site
    # above declared ``_sr_prefix_cut``; the applied-rerank arm declared
    # nothing (it re-selects from the whole pool, so no prefix describes what
    # the reader received — that positional residual is the docstring's, not
    # this window's). ``min(cap, cut)`` is what the reader can receive: the
    # assembled item cap, bounded by the prefix that survived truncation.
    # ⛔ Not a hard ceiling on the COUNT — see the ``top_k > eff_item_cap``
    # under-count the comment at ``_sr_reader_window`` records. The arm's own
    # ``latency_ms`` (above) was taken BEFORE this block, so it measures
    # SEED → MERGE and not the measurement: the census is a pure in-memory
    # pass, and it no longer rides the arm's cost now that it runs after R6.
    # ──
    _sr_window = (_sr_reader_window if _sr_prefix_cut is None
                  else min(_sr_reader_window, _sr_prefix_cut))
    sr_window_displacement["window"] = _sr_window
    if _sr_census_inputs is not None:
        from tortoise import session_reinjection as _sr

        _sr_census_base, _sr_census_merged = _sr_census_inputs
        try:
            sr_window_displacement = _sr.reader_window_displacement(
                _sr_census_base, _sr_census_merged, window=_sr_window)
        except Exception:  # noqa: BLE001, RUF100
            import logging as _logging
            sr_window_displacement = {
                "window": _sr_window,
                # None, not the POOL-scope count: every other key here is
                # window-scope, and a pool count read as a window count
                # over-reports.
                "injected_in_window": None,
                "base_displaced": None,
                "sessions_lost": None,
                "sessions_before": None,
                "sessions_after": None, "measured": False}
            _logging.getLogger(__name__).warning(
                "C4 reader-window census failed for %s — the merged pool "
                "stands; the crowding is UNMEASURED for this question", qid,
                exc_info=True)
        # the stats dict was minted with the placeholder, so the measured
        # value (or its unmeasured shape) is written back by key
        session_reinjection_stats["reader_window_displacement"] = (
            sr_window_displacement)

    # ── C6 (#2520, #2513): rank-time prefer-latest ── ─────────────────
    # Applied to the FINAL ``pool``, immediately before the metrics read it,
    # so it is the LAST order-owner of the measured surface: every earlier
    # pool-mover (C3-1 merge, C4 merge, C2 boost, R6 rerank) has already
    # run, and — with the R6 reranker applied — the reorder happens within
    # the reranker's selected set. ``prefer_latest_order`` is a stable
    # membership-preserving reorder (never-starve by construction) gated on
    # a PREFER-LATEST intent, so the off path pays one bool and the arm is
    # a pure order change. A DATE-PINNED query:
    # ("where did I live in 2024?") is deliberately NOT reordered — the
    # invert-recency guard. ``time_aware_stats`` is recorded only under the
    # arm (the off path keeps today's exact outcome shape, D2).
    time_aware_stats: dict | None = None
    if time_aware_qe_on and not is_tr:
        from tortoise.time_aware import prefer_latest_order as _prefer_latest
        pool, time_aware_stats = _prefer_latest(
            pool, intent=time_aware_intent, question_date=question_date)
        time_aware_stats = dict(time_aware_stats)
        time_aware_stats["tr_excluded"] = False
        time_aware_stats["intent"] = (
            time_aware_intent.kind if time_aware_intent else None)
    elif time_aware_qe_on and is_tr:
        # armed run, TR question: recorded for attribution, never applied
        # (TR keeps its R5 stack untouched — no regression).
        time_aware_stats = {"applied": False, "reason": "tr-excluded",
                            "live": 0, "stale": 0, "tr_excluded": True,
                            "intent": None}

    # ── recall@k over the DEDUPED pool (session + turn + evidence + chunk) ──
    # (on the applied path, ``pool`` is the rerank-selected list — recall
    # measures what the reader could actually see; ``rerank_pass["pool_recall@k"]``
    # carries the pre-MMR pool recall for the selection-loss diagnostic.
    # C2 (#1745): when the evidence boost is on, ``pool`` here is the
    # BOOSTED pool — ``evidence_recall@k`` is honestly "evidence recall
    # over the boosted pool" (stated in the methodology); the pre-boost
    # order rides in ``evidence_boost.pre_boost_ranked_ids``.)
    (session_recall, turn_recall, _evidence_recall,
     chunk_evidence_recall, session_recall_at_n_gold) = _recall_metrics(
        pool, ks=ks, answer_sessions=answer_sessions,
        evidence_turn_ids=evidence_turn_ids,
        evidence_point_count=evidence_point_count,
        chunk_evidence_point_count=chunk_evidence_point_count)

    # ── context handed to the reader (C1 #1745: budget-capped, rank-
    # interleaved; TR keeps the pinned tr_top_k item cap) ──
    # A6 (Slice A #2683): when the assembly arm is on, the reader-context
    # candidate list is the EVIDENCE PACKAGE (tortoise.retrieval.package_evidence_pool
    # — product, pure): a distilled point's own source raw chunks/turns
    # collapse into one package, cross-item near-dupe points restating the
    # same fact dedupe to one slot, and the package orders by D3 hit-type
    # tier (statement Points, then turn Points, then raw chunks — the
    # #1763/#1945 value mark breaks ties inside a tier, #9092). The POOL
    # (recall surface, ``ret["hits"]``) is
    # untouched — packaging only shapes what assemble_context admits to the
    # reader window (the measured surface is reader_evidence@k /
    # reader_surface@k below). TR questions keep the R5 time-ascending date
    # machinery and skip the arm (the same exclusion as the C3-1 loop).
    # C6: ``question_date`` was resolved ONCE above the retrieval call.
    evidence_assembly_stats: dict[str, Any] = {
        "on": evidence_assembly_on,
        "applied": False,
        "tr_excluded": bool(is_tr),
    }
    context_candidates = pool
    # #2976: the GRANULARITY half. Complete the seeded sessions to their full
    # verbatim turn material BEFORE admission, so the session the block walk
    # admits is the whole session (the oracle's win) rather than the few
    # fragments retrieval happened to surface. Runs on the FINAL pool, at the
    # same point C4 re-injection does, and never touches the recall surface
    # above (``ret["hits"]`` stays the ranked pool).
    tr_session_completion_stats: dict[str, Any] = {
        "on": tr_session_completion_on,
        "applied": False,
        "tr_excluded": not is_tr,
    }
    if tr_session_completion_on and is_tr and pool:
        from .rerank import _env_int as _sc_env_int
        _sc_total = (tr_session_completion_total
                     if tr_session_completion_total is not None
                     else _sc_env_int(
                         "TORTOISE_LME_TR_SESSION_COMPLETION_TOTAL",
                         DEFAULT_TR_SESSION_COMPLETION_TOTAL))
        _sc_window = (tr_session_completion_window
                      if tr_session_completion_window is not None
                      else _sc_env_int(
                          "TORTOISE_LME_TR_SESSION_COMPLETION_WINDOW",
                          DEFAULT_TR_SESSION_COMPLETION_WINDOW))
        _sc_sessions = (tr_session_completion_sessions
                        if tr_session_completion_sessions is not None
                        else _sc_env_int(
                            "TORTOISE_LME_TR_SESSION_COMPLETION_SESSIONS",
                            DEFAULT_TR_SESSION_COMPLETION_SESSIONS))
        _sc_per = (tr_session_completion_per_session
                   if tr_session_completion_per_session is not None
                   else _sc_env_int(
                       "TORTOISE_LME_TR_SESSION_COMPLETION_PER_SESSION",
                       DEFAULT_TR_SESSION_COMPLETION_PER_SESSION))
        # ⛔ Complete the READER-CONTEXT candidate list, NOT the pool. `pool`
        # is the pinned retrieval surface (`ret["hits"] == the deduped pool`,
        # R1 #1540) and every pool-derived metric below — ranked_ids,
        # evidence_retrieved@k, match_source_counts@k, the C5 temporal
        # aggregate verdict — is computed from it. Rebinding `pool` here made
        # all of them count material the completion pass INJECTED rather than
        # anything retrieval retrieved, and made the arm's `gold_in_pool`
        # denominator a different pool than its sibling arms.
        _completed, tr_session_completion_stats = _tr_complete_sessions(
            sdk, pool, dates,
            seed_window=_sc_window, seed_sessions=_sc_sessions,
            total_cap=_sc_total, per_session_cap=_sc_per)
        tr_session_completion_stats["tr_excluded"] = False
        tr_session_completion_stats["total_cap"] = _sc_total
        tr_session_completion_stats["seed_window"] = _sc_window
        tr_session_completion_stats["seed_sessions"] = _sc_sessions
        context_candidates = _completed
    if evidence_assembly_on and not is_tr and pool:
        # the eval injects its read-time mark provider (dataset-derived marks
        # — the same provider apply_evidence_boost uses), so the verbatim /
        # answer-string value classes drive the package ordering.
        _packaged, _pkg_stats = _package_evidence_pool(
            pool, mark_for=evidence.mark_for_question(question))
        context_candidates = _packaged
        evidence_assembly_stats = {
            "on": True,
            "applied": True,
            "tr_excluded": False,
            "pool_items": _pkg_stats["pool_items"],
            "package_items": _pkg_stats["package_items"],
            "packages": _pkg_stats["packages"],
            "collapsed_duplicates": _pkg_stats["collapsed_duplicates"],
            "verbatim_refs_kept": _pkg_stats["verbatim_refs_kept"],
            "value_first_packages": _pkg_stats["value_first_packages"],
        }
    tr_session_admission_stats: dict[str, Any] = {
        "on": tr_session_admission_on,
        "applied": False,
        "tr_excluded": not is_tr,
    }
    if tr_session_admission_on and is_tr:
        # #2976 ADMISSION half: the TOKEN budget binds and the SESSION is the
        # admission unit. The ``tr_top_k`` ITEM cap is deliberately NOT passed
        # — it is the defect (12 items ≈ 97 tokens = 1.2% of the budget).
        _sa_stats: dict[str, Any] = {}
        context_points = _assemble_session_context(
            context_candidates,
            max_context_tokens=max_context_tokens,
            question_date=question_date,
            stats=_sa_stats)
        tr_session_admission_stats = {
            "on": True, "applied": True, "tr_excluded": False,
            **_sa_stats}
    else:
        context_points = _assemble_context(
            context_candidates, top_k=effective_top_k,
            max_context_tokens=max_context_tokens,
            question_date=question_date,
            context_item_cap=eff_item_cap)
    # R5 (D6): TR context renders time-ascending — after truncation the
    # context list is stable-sorted by session_date (dated first, undated
    # last, stable within a date = retrieval order preserved). Recall
    # metrics keep retrieval order: only the READER's context list is
    # reordered. Non-TR keeps RRF order.
    if is_tr:
        context_points = sorted(
            context_points,
            key=lambda h: ((1, "") if not h.get("session_date")
                           else (0, h["session_date"])),
        )
    # The reader consumes the SAME rendered context (with the Current Date
    # header) — keep context_tokens aligned with what the reader saw.
    context_text = render_context(context_points, question_date=question_date)
    context_tokens = _estimate_tokens(context_text) if context_text else 0

    # ── C4 (#1745): reader_evidence@k — the honest reader-surface measure.
    # Fraction of evidence-marked hits actually present in
    # context_points[:k] / marked total (the SAME D5 denominator as the
    # pool-based evidence_recall@k). The pool-based evidence_recall@k is
    # NOT a strict upper bound on it: the budget walk's skip-not-starve
    # lets a lower-ranked marked item enter context_points[:k] (an
    # oversized higher-ranked hit is skipped, not dropped), so
    # reader_evidence@k is an INDEPENDENT reader-surface measure — pool
    # recall is an APPROXIMATE upper bound up to budget-skip effects. For
    # TR questions the k-prefix follows the R5 time-ascending render
    # (session_date order, stable within a date = retrieval order) — the
    # reader's READING order, not RRF rank. The C2 pre/post ablation rides
    # ``evidence_boost.pre_boost_ranked_ids``. ──
    reader_evidence: dict[str, float | None] = {}
    for k in ks:
        ctx_top = context_points[:k]
        ctx_ev = {h["id"] for h in ctx_top
                  if h["has_answer"] and not _is_raw_chunk(h)}
        reader_evidence[str(k)] = (
            len(ctx_ev) / evidence_point_count if evidence_point_count
            else None)

    # ── #1948: reader_surface@k — the honest "did the reader see the
    # evidence" measure. Fraction of evidence-bearing content (points AND
    # chunks — the D5 union of the evidence_point_count and
    # chunk_evidence_point_count denominators) present in the FULL reader
    # context (``context_points``, what ``_assemble_context`` actually
    # delivered, bounded by the context item cap) / evidence-bearing
    # content total. Distinct from the pool-based metrics: chunk@20
    # measures pool[:20], but the reader sees up to ``context_item_cap``
    # items — a marked chunk at pool rank 21+ that IS in the context
    # counts as read here while chunk_evidence_recall@20 = 0.0 (reval3:
    # 8550ddae's marked chunk at rank 31 was in context and answered
    # correctly). k-independent by construction (the context list is the
    # same for every k; the @k suffix keeps the report shape parallel);
    # N/A (None) on empty denominators (M6 #1526, mirroring
    # evidence_recall@k). ──
    # ══ PRODUCT-PARITY NOTE (eval-only) ══════════════════════════════════
    # #1948's reader_surface@k is a benchmark metric BY NATURE: it
    # measures what the eval's reader context delivered to the (eval-only)
    # reader. The product has no reader surface (see the reader.py parity
    # note), so there is nothing for this metric to measure in tortoise/ —
    # intentionally harness-only. No tracking issue (a metric is not a
    # product feature).
    # ═════════════════════════════════════════════════════════════════════
    reader_surface: dict[str, float | None] = {}
    reader_surface_denom = evidence_point_count + chunk_evidence_point_count
    ctx_evidence_ids = {h["id"] for h in context_points
                        if h["has_answer"]}
    for k in ks:
        reader_surface[str(k)] = (
            len(ctx_evidence_ids) / reader_surface_denom
            if reader_surface_denom else None)

    # ── #2516 (C1, amended): answer_evidence@k — the FACT-GRAIN bridge
    # between session recall and the answer. Binary per question: does the
    # assembled reader context's k-prefix share >= ANSWER_EVIDENCE_MIN_WORDS
    # (3) contiguous verbatim words with the question's GOLD ANSWER? The
    # session surface (session_recall@k / official recall_all@k) and the
    # marked-content surface (reader_evidence@k / reader_surface@k) can both
    # read complete while the answer-bearing unit never reached the reader
    # (the A2 gap, measured: recall_all@5 0.8592 / reader_surface@5 0.9436 on
    # the n=71 multi-session tail) — this is the leg the A-levers are gated
    # on, reported BESIDE the official number, never instead of it.
    # The k-prefix follows the SAME context list the reader receives (the
    # render is re-run on the prefix so the measured text IS the reader's
    # text). N/A (None) when the question has no gold answer (abstention /
    # `_abs`) — dropped from the mean, never counted as a miss
    # (evidence.answer_evidence_in_context semantics; the D3 instrument's
    # "answerable questions only" denominator). LEXICAL FLOOR — a
    # paraphrase/inferential answer reads as absent (a lower bound).
    # ══ PRODUCT-PARITY NOTE (eval-only) ══════════════════════════════════
    # Like #1948's reader_surface@k, this measures the eval's reader context;
    # the product has no reader surface, so it is harness-only by nature.
    # ═════════════════════════════════════════════════════════════════════
    gold_answer = str(question.get("answer") or "")
    answer_evidence: dict[str, float | None] = {}
    for k in ks:
        answer_evidence[str(k)] = evidence.answer_evidence_in_context(
            render_context(context_points[:k], question_date=question_date),
            gold_answer)

    # ── C5 (#2521, #2513): aggregative-intent + per-facet coverage verdict
    # (MEASUREMENT seam — retrieval behavior is untouched; the completeness
    # loop is C3-1/C3-3 #2519). Under the arm ONLY: run the hermetic
    # detector over the question (zero cost, no IO) and, when it is an
    # entity-scoped aggregation, resolve the query's entity anchors through
    # the Object-name spine (the #2518 surface) and check the per-facet
    # coverage of the retrieval's TOP-K window (``pool[:top_k]`` — the
    # ranked window that can reach the reader; a known facet present only
    # at a deeper pool rank is EXACTLY the measured starved-facet shape
    # #2513 targets, because the eval's structural leg admits every
    # statement point into the pool while the rank cut decides what the
    # reader sees). Emits the structured verdict {detected_intent,
    # facet_coverage, missing_facets} riding the outcome. Fail-open
    # contract (the #1745 default + the never-flag rule): the product
    # library never raises; a defensive guard here records ``None`` on any
    # unexpected failure (the arm marker still rides, so a failed check is
    # never mistaken for a clean no-signal).
    aggregative_verdict_out: dict | None = None
    if aggregative_flag_on:
        try:
            from tortoise.aggregate import aggregative_verdict
            aggregative_verdict_out = aggregative_verdict(
                query=question["question"], proj=sdk._get_proj(),
                # P2 (#2607 review): sample the window the READER actually
                # receives — TR questions keep the pinned ``tr_top_k`` cap
                # (the pool may retain more under the pool-only arm), so a
                # wider sample would over-approximate k and flip a real
                # partial into a false complete on the R5 slice.
                retrieved_points=pool[:effective_top_k])
        except Exception:
            # fail-open (never break a working retrieval lane): log and
            # record no verdict — the arm marker stays for reconstruction
            logging.getLogger(__name__).warning(
                "aggregative coverage verdict failed open for %s",
                question.get("question_id", "?"), exc_info=True)
            aggregative_verdict_out = None

    # ── #2886: deterministic temporal-aggregation resolution (MEASUREMENT
    # seam — retrieval/answer behavior is untouched). Under the arm ONLY:
    # classify the question and resolve it over the reader-reachable pool
    # window (``pool[:effective_top_k]`` — the ranked window that can reach
    # the reader; a two-sided approximation of the reader's admitted set,
    # #3594, exactly as the C5 arm above). Fail-open (the #1745 default): an
    # unexpected failure records no verdict rather than breaking a working
    # lane.
    temporal_aggregate_verdict_out: dict | None = None
    if temporal_aggregate_on:
        try:
            temporal_aggregate_verdict_out = temporal_aggregate_verdict(
                question["question"], pool[:effective_top_k],
                constraint=tr_constraint)
        except Exception:
            logging.getLogger(__name__).warning(
                "temporal aggregation verdict failed open for %s",
                question.get("question_id", "?"), exc_info=True)
            temporal_aggregate_verdict_out = None

    out = {
        "question_id": qid,
        "hits": pool,  # pinned contract: the deduped pool (R1 #1540)
        "session_recall@k": session_recall,
        # #2516 (C1): the labelled `recall_all@N_gold` cutoff variant's
        # per-question fraction (see ``_recall_metrics``); None when the
        # question has no gold session. Absent on older reports → the
        # publication layer counts it as n_missing, never as 0.0.
        "session_recall@n_gold": session_recall_at_n_gold,
        "turn_recall@k": turn_recall,
        "evidence_recall@k": _evidence_recall,
        "chunk_evidence_recall@k": chunk_evidence_recall,
        # #1945: the honest answer-availability denominator — mark (d)
        # (#1763), gold-answer string contained in the point's
        # content/quote/search_keys, computed at eval time over the
        # EFFECTIVE pool (boosted when C2 is on — the same surface the
        # legacy evidence_recall@k measures, C2 placement). The legacy
        # source-session-inflated denominator (65% of the reval3 census)
        # measures "fraction of the answer session's points surfaced"; this
        # measures "fraction of answer-bearing points surfaced". N/A
        # (None) when no answer-string-marked point exists in the pool
        # (evidence.answer_string_recall_at_k semantics — the same seam
        # report.py aggregates as ``answer_string_evidence_recall@k``,
        # absent-key -> None, never fabricated).
        "answer_string_evidence_recall@k": {
            str(k): evidence.answer_string_recall_at_k(
                pool, str(question.get("answer") or ""), k)
            for k in ks},
        # M7 (#1527, D2/D4): leg-mix over what the reader saw (context_points)
        # + per-k over the deduped pool; evidence_retrieved@k = the turn_recall
        # numerator (has_answer non-chunk hits in pool[:k]) — persisted so the
        # report can answer "which leg found what" and "how much evidence was
        # retrieved" (evidence-written/retrieved accounting). The R6 rerank
        # bucket is applied to ``match_source_counts`` just before return (D6).
        "match_source_counts": _leg_mix(context_points),
        "match_source_counts@k": {
            str(k): _leg_mix(pool[:k]) for k in ks},
        "evidence_retrieved@k": {
            str(k): sum(1 for h in pool[:k]
                        if h["has_answer"] and not _is_raw_chunk(h))
            for k in ks},
        "context_points": context_points,
        "context_tokens": context_tokens,
        "context_point_count": len(context_points),
        # C4 (#1745): the reader-surface evidence metric — fraction of
        # evidence-marked hits present in context_points[:k] / marked total
        # (the metric C1 actually moves; pool recall is an APPROXIMATE
        # upper bound — skip-not-starve can admit a lower-ranked marked
        # item into the k-prefix).
        # N/A (None) on empty denominators, mirroring evidence_recall@k.
        "reader_evidence@k": reader_evidence,
        # #1948: the reader-surface metric — evidence-bearing content
        # (points AND chunks) in the FULL reader context / evidence-
        # bearing content total. The honest "did the reader see the
        # evidence" measure (chunk@20 undercounts the rank-(20, cap]
        # window; reader_evidence@k counts points only); k-independent
        # by construction, N/A on empty denominators.
        "reader_surface@k": reader_surface,
        # #2516 (C1, amended): the fact-grain answer-evidence leg — binary
        # (1.0/0.0) per question, N/A (None) when the question carries no
        # gold answer. The bridge metric between the session surface and the
        # marked-content surface; report.py aggregates it as
        # ``retrieval.answer_evidence@k`` and per category in
        # ``retrieval.retrieval_by_category``.
        "answer_evidence@k": answer_evidence,
        # Task 0 (#1745): ranked ids + evidence-turn matches populated for
        # the hybrid arm (the pilot's context composition was
        # unreconstructable — 0/50). ``ranked_ids`` is the effective pool
        # order (post-boost when C2 is on); ``ranked_ids_pre_boost`` is the
        # raw retrieval order for the C4 pre/post ablation (identical when
        # both the boost and the R6 rerank stage are off; on the rerank
        # path it is the pre-boost but PRE-RERANK order — the ablation
        # compares rerank(boost(pool)) vs rerank(pool)).
        "ranked_ids": [h["id"] for h in pool],
        "ranked_ids_pre_boost": evidence_boost_stats.get(
            "pre_boost_ranked_ids", [h["id"] for h in pool]),
        "evidence_turn_matches": sorted(
            {h["id"] for h in pool if h["has_answer"]}
            | (evidence_turn_ids & {h["id"] for h in pool})),
        # C2 (#1745): the boost block — applied flag + per-class
        # multipliers + read-time mark census + pre-boost order. Always
        # present (applied=False on the default off path).
        "evidence_boost": evidence_boost_stats,
        # C2 (#2518, #2513): the entity/fact-augmented key expansion arm —
        # the resolved tri-state bool (explicit flag / env; fail-safe OFF).
        # Reconstructs which arm a question ran on for the shared-question
        # A/B deltas (identical questions, expansion ON vs OFF).
        "entity_key_expansion": entity_key_expansion_on,
        # C6 (#2520, #2513): the time-aware query expansion arm — the
        # resolved tri-state bool + the per-outcome reorder stats
        # (applied / reason / live / stale / tr_excluded / intent).
        # ``time_aware_stats`` is present ONLY under the arm (D2 doctrine:
        # the off-path dict keeps today's exact shape).
        "time_aware_qe": time_aware_qe_on,
        **({"time_aware_stats": time_aware_stats}
           if time_aware_qe_on else {}),
        # C3-1 (#2519, #2567): the coverage-completeness loop arm — the
        # resolved tri-state bool + the §8 per-outcome markers
        # (loop_iterations / loop_fired_facet / loop_merged_added — the
        # off-arm records zeros so the 2×2 with #2518 stays
        # reconstructable per question). Always present on the hybrid path.
        "coverage_loop": coverage_loop_on,
        "coverage_loop_stats": coverage_loop_stats,
        # C4 (#2517/#2568, #2513): the source-session re-injection arm —
        # the resolved bool + the per-outcome census (seed window/limit,
        # seeded sessions, injected/merged counts per session, dropped-by-
        # cap, fetch health, total-cap hit, the resolved guard bool, and the
        # fetch latency + injected-query count reconstruction surface).
        # Always present on the hybrid path (the OFF arm records the
        # zeroed shape).
        "session_reinjection": reinjection_on,
        "session_reinjection_stats": session_reinjection_stats,
        # #2976: the TR session-LEVEL admission arm (the TOKEN budget binds;
        # the SESSION is the admission unit) and its completion half (an
        # admitted session is completed to its whole verbatim material).
        # Always present on the hybrid path so the off arm's zeroed shape
        # keeps the A/B reconstructable per question (the #2513 convention).
        "tr_session_admission": tr_session_admission_on,
        "tr_session_admission_stats": tr_session_admission_stats,
        "tr_session_completion": tr_session_completion_on,
        "tr_session_completion_stats": tr_session_completion_stats,
        # C5 (#2521, #2513): the aggregative-intent coverage-check arm —
        # the resolved tri-state bool (explicit flag / env; fail-safe OFF),
        # always present so the A/B arms are reconstructable even when the
        # verdict below is absent (off-path, D2).
        "aggregative_flag": aggregative_flag_on,
        # A6 (Slice A #2683): the evidence-package assembly arm — resolved
        # tri-state bool + per-outcome package stats, present ONLY under the
        # arm (D2 doctrine: the off-path dict keeps today's exact shape; the
        # run-config methodology records the arm, like the other arms — P2
        # #2687 review).
        **({"evidence_assembly": evidence_assembly_on,
            "evidence_assembly_stats": evidence_assembly_stats}
           if evidence_assembly_on else {}),
        # R5 (#1544): TR-constraint surface — the detected kind (TR only)
        # and whether the window filter fell back to the unfiltered pool
        # (never starve the reader into abstention).
        "tr_constraint": tr_constraint.kind if tr_constraint else None,
        "tr_window_fallback": tr_window_fallback,
        # #2976: the temporal retrieval leg arm — the resolved tri-state bool
        # + per-outcome markers (kind / recovered anchor phrases / leg depth
        # / dated-pool size) so the A/B is reconstructable per question
        # (identical questions, leg ON vs OFF).
        "temporal_leg_stats": temporal_leg_stats,
        # R3 (#1542) D3: write-time embedding coverage (observable dense leg).
        "points_total": total_pts,
        "points_embedded": embedded_pts,
        "embedding_coverage": embedding_coverage,
        # R3 (#1542) D4: the per-leg trace (vector/fts/structural/fallback),
        # snapshotted so a late append cannot mutate the recorded outcome.
        "legs": list(legs),
        "dedup_stats": {
            "chunks_retrieved": n_chunks_retrieved,
            "chunks_capped": n_chunks_retrieved - n_chunks_pool,
            "pool_depth_requested": pool_limit,
        },
        # #1947: pool-depth diagnostic — the C2 evidence-mark boost is a
        # rank offset over the DEDUPED pool, so whether marked points can
        # enter the reader context is governed by pool DEPTH, not the
        # multiplier (reval3: 66% of marked points sat beyond the 60-item
        # pool → the boost moved 0/17 questions). Reports how many marked
        # points enter the pool at the deepened fetch depth, banded by
        # pool rank. The snapshot is pre-boost/pre-rerank by construction
        # (membership at fetch depth is the honest depth signal).
        "pool_depth": {
            "requested": pool_limit,
            "pool_size": depth_pool_size,
            "marked_points_total": evidence_point_count,
            "marked_points_in_pool": len(depth_marked_ranks),
            "marked_points_bands": _mark_bands(depth_marked_ranks),
            "marked_chunks_in_pool": len(depth_marked_chunk_ranks),
        },
        "retrieval_latency_ms": round(
            latency_ms + rerank_ms + loop_latency_ms + sr_latency_ms, 2),
    }
    # R6 (#1545) D6: the rerank pass is recorded ADDITIVELY — the leg-mix
    # ``rerank`` bucket counts selection-loss only (the ``mmr_dropped`` hits),
    # so ``sum(provenance legs) + dropped == pool_size`` holds as a partition
    # (never an overlay). ``reranked``/``mmr_promoted`` movement stays a
    # separate overlay metric (``rerank_pass``), never a leg. Off-path emits
    # no bucket (byte-identical leg-mix).
    match_source_counts = _leg_mix(context_points)
    if rerank_on and rerank_pass.get("applied"):
        match_source_counts["rerank"] = rerank_pass.get("dropped", 0)
    out["match_source_counts"] = match_source_counts
    # C5 (#2521, #2513): the aggregative verdict rides the outcome ONLY
    # under the arm (D2 — the off-path dict keeps today's exact shape; the
    # report projection reads it via o.get so pre-feature checkpoints and
    # the OFF arm render identically).
    if aggregative_flag_on:
        out["aggregative_verdict"] = aggregative_verdict_out
    # #2886: the temporal-aggregation arm marker + verdict ride the outcome
    # ONLY under the arm (D2 — the off-path dict keeps today's exact shape;
    # the report projection reads them via o.get so pre-feature checkpoints
    # and the OFF arm render identically).
    if temporal_aggregate_on:
        out["temporal_aggregate"] = True
        out["temporal_aggregate_verdict"] = temporal_aggregate_verdict_out
    # Conditional keys (D2): the off-path dict keeps today's exact shape.
    if rerank_on:
        out["rerank_pass"] = rerank_pass
        out["rerank_latency_ms"] = round(rerank_ms, 2)
    return out


# ═══════════════════════════════════════════════════════════════════════════
# #1785 graph-integrity gate — shared gate-predicate callable
# ---------------------------------------------------------------------------
# The re-validation's 5 session@20=0.0 questions were graph-integrity
# artifacts: their answer sessions' Point nodes were ABSENT from the graph at
# retrieval time (pool_size : points_total ratio 0.005–0.196 vs exactly 1.000
# healthy), NOT retrieval misses (3/5 answered correctly in the pilot with
# intact graphs). The gate below makes truncation fail-loud at run time so no
# third aggregate can silently blend degraded outcomes. Plan:
# docs/plans/2026-08-27-1785-session-recall.md (Task 1).
#
# Tier resolution (plan §4A): hard-reject is PRESENCE-driven (primary,
# exact); the ratio is a secondary sub-1.0 truncation FLAG (any sub-1.0 ratio
# is a truncated graph — healthy is exactly 1.000; there is NO clean
# separation below 1.0); ratio > 1.0 is an integrity anomaly (``census_overflow``,
# fail-closed, never silently passed). The 0.25 ratio reject constant is
# RETRACTED (e47becba 0.026 and af8d2e46 0.148 were hits).
# ═══════════════════════════════════════════════════════════════════════════

# ── closed reason vocabulary (report.py + run_protocol.py consume these) ──
GATE_REASON_GRAPH_TRUNCATED = "graph_truncated"
GATE_REASON_ANSWER_SESSION_ABSENT = "answer_session_absent"
GATE_REASON_EVIDENCE_MARK_CENSUS = "evidence_mark_census"
GATE_REASON_CENSUS_ERROR = "census_error"
GATE_REASON_DATASET_JOIN_ERROR = "dataset_join_error"
GATE_REASON_CENSUS_OVERFLOW = "census_overflow"

#: Every reason key the gate can emit (also the vocabulary the resume-scan
#: refusal predicate and the report certifier consume).
GATE_REASONS: tuple[str, ...] = (
    GATE_REASON_GRAPH_TRUNCATED,
    GATE_REASON_ANSWER_SESSION_ABSENT,
    GATE_REASON_EVIDENCE_MARK_CENSUS,
    GATE_REASON_CENSUS_ERROR,
    GATE_REASON_DATASET_JOIN_ERROR,
    GATE_REASON_CENSUS_OVERFLOW,
)

#: Fail-closed classes — a hard census class vetoes through the report's
#: attempted-set grading (plan Task 1 Step 4 reason→grade mapping).
HARD_GATE_REASONS: tuple[str, ...] = (
    GATE_REASON_CENSUS_ERROR,
    GATE_REASON_DATASET_JOIN_ERROR,
    GATE_REASON_CENSUS_OVERFLOW,
)

#: Tracked-only classes — counted in n_gated, graded normally otherwise.
TRACKED_GATE_REASONS: tuple[str, ...] = (
    GATE_REASON_GRAPH_TRUNCATED,
    GATE_REASON_ANSWER_SESSION_ABSENT,
    GATE_REASON_EVIDENCE_MARK_CENSUS,
)

#: Data-availability classes (#1900) — a gate-red that FLAGS a question
#: the DATASET cannot resolve/grade, NOT graph degradation. The flag is
#: NON-ABORTING in the watchdog arms: the gate-red / hard-census arms count
#: DEGRADATION reasons only, so a (re)validation run must never abort on
#: these (a join failure says nothing about graph health — the reval3
#: false positive flagged HEALTHY pools at session@20=1.0); genuine
#: degradation (census faults, truncation, absent answer sessions,
#: evidence-mark loss, overflow) still aborts. Data-availability gate-reds
#: ARE still counted toward the whole-run gated-coverage bound (a
#: data-availability-heavy run cannot certify), and the report grades them
#: UNCHANGED — the flag adds no error classes and does not itself flip
#: ``valid``: a join-error outcome with healthy ingest carries
#: ``error_classes={}`` / ``valid=True`` and grades CLEAN; one whose
#: ingest also faulted grades via its ingest errors (permanent/structural
#: ingest faults hard; transient-only rate-limited recoverable) — a
#: flag, not an exclusion.
DATA_AVAILABILITY_GATE_REASONS: tuple[str, ...] = (
    GATE_REASON_DATASET_JOIN_ERROR,
)


def _gate_env_int(name: str, default: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _gate_env_float(name: str, default: float) -> float:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


# ── gate-config knobs (ALL fingerprint-excluded — a knob change must never
# alter resume-eligibility of pre-change checkpoints; plan Task 2) ──
#: Read-verify retry count N (fixed constant per plan Task 1 Step 2).
GATE_RETRY_N: int = _gate_env_int("TORTOISE_LME_GATE_RETRY_N", 2)
#: Per-session node-count floor tolerance T (evidence-bearing points).
GATE_FLOOR_T: int = _gate_env_int("TORTOISE_LME_GATE_FLOOR_T", 5)
#: Per-query latency allowance Q (ms) — the watchdog latency arm keys on
#: p95 > 2× Q across the last-10 window (SUCCESSFUL reads only).
GATE_QUERY_Q_MS: int = _gate_env_int("TORTOISE_LME_GATE_QUERY_Q", 100)
#: Per-query census timeout T_census (ms) — a census query exceeding this
#: yields ``census_error``, never a hang (enforced by the proxy deadline,
#: not the driver socket timeout).
GATE_TIMEOUT_MS: int = _gate_env_int("TORTOISE_LME_GATE_TIMEOUT_MS", 500)
#: Certifier / watchdog gated-fraction bound (shared knob, plan cycle2-P2-16).
GATE_MAX_GATED: float = _gate_env_float("TORTOISE_LME_GATE_MAX_GATED", 0.25)
#: Leg-deadness arm rolling window (questions).
GATE_LEG_DEAD_WINDOW: int = _gate_env_int("TORTOISE_LME_GATE_LEG_DEAD_WINDOW", 10)
#: Live-run-marker TTL (minutes) — a marker with no heartbeat within the TTL
#: is stale and auto-cleared with a warning (plan cycle4-P1-13).
GATE_MARKER_TTL_MIN: int = _gate_env_int("TORTOISE_LME_GATE_MARKER_TTL_MIN", 30)

#: D5 evidence-mark filter fragment — SINGLE-SOURCED so the shared helper,
#: the independent second read, and the raw third-shape probe can never
#: drift (plan P2-7). Excludes session-transcript raw chunks in BOTH ingest
#: modes (a naive ``has_answer=true`` count exceeds ``evidence_points`` on
#: healthy v2 questions because v2 transcript chunks carry
#: ``has_answer = contains_evidence``).
#: C4 (#2517): the ADDRESSABLE chunk-kind seam — the chunk-count Cypher
#: below (and any future chunk census) derives from the one product
#: constant, so a unit test can assert the filter the query actually binds
#: (the query lives inside a ~700-line function and cannot be asserted
#: otherwise). ``D5_POINTKIND_FILTER`` is the ``<>`` exclusion twin.
CHUNK_KIND_FILTER = f"coalesce(p.pointKind, '') = {SESSION_TRANSCRIPT_KIND!r}"
D5_POINTKIND_FILTER = f"coalesce(p.pointKind, '') <> {SESSION_TRANSCRIPT_KIND!r}"

# ── fault-injection seam (plan P2-5) ───────────────────────────────────────
#: Test-only query wrapper around ``proj.g.query`` — unit/docker fault
#: scenarios (short-reads, timeouts, stalls) install a proxy here instead of
#: touching the real client. ``None`` = no injection (production path is
#: byte-identical). Every census query goes through :func:`_gate_query`.
_gate_fault_proxy: Callable | None = None


def install_gate_fault_proxy(proxy: Callable | None) -> None:
    """Install (or clear) the gate fault-injection proxy (test seam).

    The proxy signature is ``proxy(query_fn, cypher, params) -> result`` —
    it may call ``query_fn``, return a synthetic result_set list, raise, or
    block past T_census. ``None`` restores the production path.
    """
    global _gate_fault_proxy
    _gate_fault_proxy = proxy


def reset_gate_fault_proxy() -> None:
    install_gate_fault_proxy(None)


def _gate_query(proj: Any, cypher: str, params: dict | None = None) -> Any:
    if _gate_fault_proxy is not None:
        return _gate_fault_proxy(proj.g.query, cypher, params)
    return proj.g.query(cypher, params=params)


class _DeadlineTimedOut(RuntimeError):
    """A census query exceeded T_census inside the proxy deadline."""


class _DeadlineFaulted(RuntimeError):
    """A census query raised inside the proxy deadline thread."""


def _query_with_deadline(proj: Any, cypher: str, params: dict | None = None,
                         timeout_ms: int | None = None) -> list:
    """Run a census query bounded by its OWN deadline (T_census).

    The stateless single-shot ``proj.g.query`` driver has no timeout param
    (``socket_timeout=10`` is a backstop, not a budget mechanism) — a
    stalled server (the AOF-fsync-stall fault class) would block ~10 s per
    query. The proxy deadline converts an exceeded census query into
    ``_DeadlineTimedOut`` within the stated budget (plan cycle2-P1-7).
    """
    budget = timeout_ms if timeout_ms is not None else GATE_TIMEOUT_MS
    result: list = []
    error: BaseException | None = None
    done = threading.Event()

    def _run() -> None:
        nonlocal result, error
        try:
            rows = _gate_query(proj, cypher, params)
            result = list(rows.result_set)
        except BaseException as ex:
            error = ex
        finally:
            done.set()

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    if not done.wait(budget / 1000.0):
        raise _DeadlineTimedOut(
            f"census query exceeded T_census={budget}ms")
    if error is not None:
        raise error  # type: ignore[misc]
    return result


# ── read-verify protocol (plan Task 1 Step 2) ───────────────────────────────
@dataclass
class CensusReads:
    """Two-read consensus outcome for one census."""
    value: Any          # agreed value (None on mismatch)
    status: str         # "consensus" | "mismatch"
    reads: dict         # shape → value per read
    retries: int        # retry count consumed


def _consensus_read(proj: Any, shapes: dict[str, Callable[[], list]], *,
                    retry_n: int | None = None,
                    timeout_ms: int | None = None,
                    label: str = "census") -> CensusReads:
    """Two independent-shape reads with retry-on-mismatch (read-verify).

    Both shapes run; a disagreement (different values, or any read faulted)
    retries the pair up to ``retry_n`` times. Only a stable agreement counts
    as a value. A persistent mismatch returns status="mismatch" (caller
    maps to ``census_error`` — NEVER a verdict, never pick-a-read; plan
    P2-2). The shapes MUST be genuinely different access paths (plan
    second-model P2: a syntax-level change does not qualify — a systematic
    server-side partial read poisons same-plan reads identically).
    """
    n = retry_n if retry_n is not None else GATE_RETRY_N
    last_reads: dict = {}
    for attempt in range(n + 1):
        reads: dict = {}
        faulted = False
        for name, fn in shapes.items():
            try:
                reads[name] = fn()
            except Exception:  # noqa: BLE001, RUF100
                reads[name] = None
                faulted = True
        last_reads = reads
        values = [v for v in reads.values() if v is not None]
        if not faulted and values and len(set(map(repr, values))) == 1:
            return CensusReads(value=values[0], status="consensus",
                               reads=reads, retries=attempt)
    return CensusReads(value=None, status="mismatch",
                       reads=last_reads, retries=n)


def _probe_raw(proj: Any, cypher: str, params: dict | None = None,
               timeout_ms: int | None = None) -> list:
    """Third-shape probe — a RAW query NOT via any shared helper (plan
    Task 1 Step 2: a discriminating probe confirms before anything is
    labeled absent/lost). Every query with the stateless single-shot
    client sees CURRENT state — a fresh session by construction (plan
    P1-I); the shim-only session-fault scenarios fabricate the fault via
    the injected proxy instead."""
    return _query_with_deadline(proj, cypher, params, timeout_ms=timeout_ms)


# ── folded pool_rows census (plan P2-2: presence folds into pool_rows) ─────
#: Single Cypher returning BOTH the unfiltered namespace count (the ratio
#: numerator) AND per-session membership for the mapped answer-session
#: indices (presence + lost-mark cross-check + per-session floor). The
#: membership is an OPTIONAL MATCH so an EMPTY membership still preserves
#: the namespace count (a truncated graph with zero answer-session points
#: must not collapse ns_count to 0).
FOLDED_POOL_ROWS_CYPHER = (
    "MATCH (p:Point {lme_question_id:$q}) "
    "WITH count(p) AS ns_count "
    "OPTIONAL MATCH (m:Point {lme_question_id:$q}) "
    "WHERE m.lme_session_index IN $idxs "
    "RETURN ns_count, m.lme_session_index AS si, "
    "coalesce(m.has_answer, false) AS has "
    "ORDER BY si"
)

#: Independent ratio second shape — a genuinely different ACCESS PATH (a
#: relationship traversal vs the label+property scan of the folded query),
#: per plan P1-5/second-model P2. Counts points reachable from Session nodes
#: via CONTAINS; turn/chunk/extracted points all carry CONTAINS edges in
#: both ingest modes (entities are Object nodes, events are Event nodes,
#: operator Points carry no ``lme_question_id`` — none match the label scan).
RATIO_SECOND_SHAPE_CYPHER = (
    "MATCH (s:Session {lme_question_id:$q})-[:CONTAINS]->(p:Point) "
    "RETURN count(DISTINCT p)"
)


def classify_ratio(pool_size, expected) -> str | None:
    """Pure ratio-tier classification (no reads) — the SAME classification
    the gate's read-verified ratio tier applies (plan §4A tier resolution):

      * healthy = exactly 1.000 → ``None`` (no reason; there is NO clean
        separation below 1.0 — any sub-1.0 ratio is a truncated graph);
      * sub-1.0 → ``graph_truncated`` (truncation FLAG — the reject tier
        is presence-driven, the 0.25 ratio constant is retracted);
      * >1.0 → ``census_overflow`` (integrity anomaly — census counting
        leftovers from a prior partial run; fail-closed, never silently
        passed);
      * expected <= 0 → ``census_error`` (a zero-point completed ingest is
        itself integrity suspicion; never ZeroDivisionError).

    Shared by the gate and the historical checkpoint ratio-tier replay
    (tests/test_graph_integrity_gate.py) so the replay tests the REAL
    classification function.
    """
    if expected is None or expected <= 0:
        return GATE_REASON_CENSUS_ERROR
    if pool_size is None:
        return None  # absent pool readout — read-verify layer handles it
    if pool_size < expected:
        return GATE_REASON_GRAPH_TRUNCATED
    if pool_size > expected:
        return GATE_REASON_CENSUS_OVERFLOW
    return None


def folded_pool_rows(proj: Any, qid: str, idxs: list[int]) -> dict:
    """Run the folded pool_rows census — namespace count + per-session
    membership for the mapped answer-session indices (plan P2-2/P2-5).
    Returns ``{"ns_count": int, "members": [(si, has_answer), ...]}`` —
    computed on the UNFILTERED namespace set regardless of any
    retrieval-side filters pool_rows carries. ``idxs == []`` (abstention
    exemption) returns just the namespace count (membership trivially
    empty). Raises on query failure (caller maps to ``census_error``).
    """
    rows = _query_with_deadline(
        proj, FOLDED_POOL_ROWS_CYPHER,
        params={"q": qid, "idxs": list(idxs)})
    if not rows:
        return {"ns_count": 0, "members": []}
    ns_count = rows[0][0]
    members = [(int(r[1]), bool(r[2])) for r in rows if r[1] is not None]
    return {"ns_count": ns_count, "members": members}


def ratio_second_read(proj: Any, qid: str) -> int:
    """Independent ratio second shape — the CONTAINS traversal count."""
    rows = _query_with_deadline(
        proj, RATIO_SECOND_SHAPE_CYPHER, params={"q": qid})
    return rows[0][0] if rows else 0


# ── dataset-join resolution (plan Task 1 Step 2) ────────────────────────────
def resolve_answer_session_indices(question: dict) -> tuple[list[int], str | None]:
    """Resolve the mapped answer-session indices for a question.

    ``answer_session_ids`` (dataset source-session id strings) → positions
    within ``haystack_session_ids``. Returns ``(indices, None)`` on success
    (``[]`` for the abstention exemption — EMPTY ``answer_session_ids``),
    or ``(None, GATE_REASON_DATASET_JOIN_ERROR)`` on a fail-closed join
    failure: an answer id absent from ``haystack_session_ids``, an
    out-of-range index, or an empty ``haystack_session_ids``.
    ``answer_session_ids=None`` or a key-absent field is NOT the
    abstention path — it fails closed (plan P2-11: None/key-absent must
    not silently skip the presence check).

    A source-session id duplicated within ``haystack_session_ids`` is a
    BENIGN dataset shape (#1900: 13/500 longmemeval_s_cleaned questions
    repeat an UNRELATED transcript id — the SAME content at both
    positions; the flagged reval3 questions' answer ids were uniquely
    present, yet the old any-duplicate fail-closed check false-positived
    HEALTHY pools). Only the ANSWER ids' resolution matters: a duplicate
    unrelated to the answer is irrelevant; if an answer id itself repeats,
    it maps to ALL of its positions and the gate's presence tier is
    red-on-any across the mapped set — never a silent first-occurrence
    pick (a genuine absent id still fails closed).
    """
    answer_ids = question.get("answer_session_ids")
    if answer_ids is None:
        return None, GATE_REASON_DATASET_JOIN_ERROR
    if not isinstance(answer_ids, list) or not all(
            isinstance(a, str) for a in answer_ids):
        return None, GATE_REASON_DATASET_JOIN_ERROR
    if not answer_ids:
        return [], None  # abstention exemption (empty ids only)
    haystack = question.get("haystack_session_ids")
    if not isinstance(haystack, list) or not haystack:
        return None, GATE_REASON_DATASET_JOIN_ERROR
    # id → ALL haystack positions (multi-index mapping — the answer
    # session is present iff ANY mapped position has graph content).
    positions: dict[str, list[int]] = {}
    for i, h in enumerate(haystack):
        if not isinstance(h, str):
            return None, GATE_REASON_DATASET_JOIN_ERROR
        positions.setdefault(h, []).append(i)
    n_sessions = len(question.get("haystack_sessions") or [])
    indices: list[int] = []
    for aid in answer_ids:
        idxs = positions.get(aid)
        if not idxs:
            return None, GATE_REASON_DATASET_JOIN_ERROR
        for idx in idxs:
            if idx >= n_sessions:
                return None, GATE_REASON_DATASET_JOIN_ERROR
            indices.append(idx)
    return sorted(set(indices)), None


# ── evidence-mark census (extracted D5 shared helper, plan P1-1/P2-7) ──────
def evidence_mark_count(proj: Any, qid: str, *,
                        created_point_ids: list[str] | None = None,
                        per_session: bool = False,
                        timeout_ms: int | None = None) -> list:
    """D5 evidence-mark census — pointKind-filtered ``has_answer`` count.

    Scoped WRITE-OBSERVED to ``created_point_ids`` (the ids this run's
    ``_write_payload`` actually created — plan P1-1) when supplied, else
    namespace-wide (the ``evidence_turns``-denominator fallback for ingest
    paths without created-ids exposure). ``per_session=True`` groups by
    ``lme_session_index`` (the per-session floor + Task 3's census share
    this shape — the floor adds NO first reads, plan cycle2-P2-19).
    ``timeout_ms`` routes through the T_census deadline wrapper (gate
    callers); the retrieval path leaves it None for byte-identical
    transport (the shared requirement is the QUERY SHAPE — the single-
    sourced D5_POINTKIND_FILTER fragment — not the transport, plan P2-7).

    Returns a list of rows: ``[[count]]`` (flat) or ``[[si, count], ...]``
    (per-session).
    """
    if created_point_ids is not None:
        base = (
            "MATCH (p:Point) WHERE p.id IN $ids "
            f"AND {D5_POINTKIND_FILTER} AND p.has_answer = true"
        )
        params: dict = {"ids": list(created_point_ids)}
    else:
        base = (
            "MATCH (p:Point) WHERE p.lme_question_id = $q "
            f"AND {D5_POINTKIND_FILTER} AND p.has_answer = true"
        )
        params = {"q": qid}
    if per_session:
        # RedisGraph/FalkorDB GROUP BY is IMPLICIT (non-aggregated return
        # columns group) — an explicit ``GROUP BY si`` alias clause is a
        # syntax error.
        cypher = base + " RETURN p.lme_session_index, count(*)"
    else:
        cypher = base + " RETURN count(*)"
    if timeout_ms is not None:
        return _query_with_deadline(proj, cypher, params=params,
                                    timeout_ms=timeout_ms)
    return _gate_query(proj, cypher, params=params).result_set


# ── the shared gate-predicate callable ─────────────────────────────────────
# ══ PRODUCT-PARITY NOTE (eval-only) ══════════════════════════════════════
# This is a QUALITY knob that lives in the eval harness and is NOT wired
# into the product (tortoise/) path.
#   Product default: a MANUAL equivalent only — MCP tortoise_check_structure
#       (tortoise/mcp_server.py:793) + chain_enforcer.validate_chains
#       (warn-only residual backstop, tortoise/chain_enforcer.py:51); not
#       auto-wired into the capture path.
#   Why eval-only:   #1785's gate runs per question to keep a truncated/
#       degraded graph from certifying benchmark numbers (census read-
#       verify protocol + fail-closed reasons). Landed eval-side only
#       (commit 1864d4fd touched only tools/longmem_eval/).
#   Ship-to-product: candidate feature — auto-wiring integrity checks
#       into the product capture path is unassigned; no tracking issue
#       filed.
#   Rationale:       the harness exists to IMPROVE the product; automatic
#       graph-integrity gating is a candidate product feature, not a
#       harness invention.
# ═════════════════════════════════════════════════════════════════════════
def run_integrity_gate(
    proj: Any, question: dict, qid: str, *,
    ingest_stats: dict | None = None,
    pool_result: dict | None = None,
    retrieval_only: bool = False,
    resumed: bool = False,
    retry_n: int | None = None,
    floor_t: int | None = None,
    timeout_ms: int | None = None,
) -> dict:
    """Evaluate the graph-integrity gate for one question (plan Task 1).

    Returns ``{"reasons": [...], "ratio": float|None, "expected": int|None,
    "pool_size": int|None, "members": [(si, has_answer)], "census": {...}}``.
    ``reasons == []`` = gate green. Every census runs the read-verify
    protocol (two independent shapes + retry + third-shape probe on
    absence); a persistent fault maps to ``census_error`` (fail CLOSED —
    excluded from aggregates, never a verdict, never a crash). The gate
    FLAGS, never skips retrieval (a red question still runs
    ``retrieve_for_question`` — the run site owns that contract).

    Tier resolution:
      * ``retrieval_only=True`` → no tiers (breaker-open / vector-arm /
        full-context: no ingest-stats surface; plan P1-4).
      * extraction-error fold (plan cycle3-P1-11): ingest stats recording a
        session extraction exception → NO integrity reasons (the question
        is already invalid via ``n_ingest_errors``/``error_census`` — the
        error attribution is the true cause; NEVER ``census_overflow`` on
        the corrupted denominator, never a bare ``answer_session_absent``).
      * ratio: sub-1.0 → ``graph_truncated`` (flag); >1.0 →
        ``census_overflow`` (fail-closed anomaly); suppressed on resume
        (leftover nodes from a prior partial run are expected — presence is
        primary). expected == 0 with a completed ingest → ``census_error``
        (a zero-point completed ingest is itself integrity suspicion;
        distinct from the ``retrieval_only`` exemption by the ABSENCE of
        the flag — never ZeroDivisionError).
      * presence: red when ANY mapped answer-session index has zero points
        (multi-session red-on-any); skipped for the abstention exemption
        (EMPTY ``answer_session_ids`` only); join failure →
        ``dataset_join_error`` (fail-closed, never a ValueError, never
        silently matching nothing).
      * per-session floor: derived at gate time from the write-path
        per-session evidence-point stat (``ingest_stats["per_session_"
        "evidence_points"]`` — the ONE floor source, plan §11 decision 5);
        floor = max(1, expected − T). Red-on-any. Absent stat → tier not
        applicable. A present session with expected 0 evidence stays GREEN
        (P2-11 — marks live entirely on transcript chunks or a no-evidence
        extractor must not silently gate-red via floor max(1, 0−T) = 1).
      * evidence-mark census: write-observed count of ``has_answer`` among
        ``created_point_ids`` (loss-only red: count < expected; inflation
        from OR-in / NOOP-fold / within-run collisions is diagnostic-only,
        never red — plan P2-1); fallback to the namespace-wide
        pointKind-filtered count vs ``evidence_points`` (v2) or
        ``evidence_turns`` (legacy) when created ids are absent; the
        lost-mark cross-check (marks present among a mapped answer
        session's points regardless of creation run) red-flags a
        mark-stripped session even when both created-id counts are 0
        (plan P1-4); the client-side created-id-set anchor fires
        ``census_error`` on a shape-independent short consensus (cycle3-
        P2-31: ns_count < len(created_point_ids) is provably faulted).
    """
    reasons: list[str] = []
    stats = ingest_stats or {}
    n = retry_n if retry_n is not None else GATE_RETRY_N
    t = floor_t if floor_t is not None else GATE_FLOOR_T
    budget = timeout_ms if timeout_ms is not None else GATE_TIMEOUT_MS
    result: dict = {"reasons": reasons, "ratio": None, "expected": None,
                    "pool_size": None, "members": [],
                    "census": {"reads": 0, "read_latency_ms": 0.0}}
    if retrieval_only:
        return result

    # ── extraction-error fold (true cause first) ──
    # #11653: only the FATAL census classes fold. ``entity_identity_held`` is a
    # healthy signature (S3 held an unresolved identity rather than minting it)
    # and carries no ``errors`` entry; folding it returned ``reasons == []`` —
    # this gate's GREEN — without running a single tier, for a question with no
    # error at all. Report it, never fold on it.
    fatal = fatal_census(stats.get("error_census"))
    if stats.get("benign_census"):
        result["census"]["benign_census"] = dict(stats["benign_census"])
    if stats.get("errors") or fatal:
        result["census"]["error_fold"] = True
        return result

    # ── read-verify latency accounting (plan P1-2/P2-7) ──
    reads_done = 0
    reads_latency_ms = 0.0
    _t_reads = time.monotonic()

    def _note_reads(n: int) -> None:
        nonlocal reads_done, reads_latency_ms
        reads_done += n
        reads_latency_ms = (time.monotonic() - _t_reads) * 1000.0

    # ── expected denominator (both stats shapes) ──
    if "points" in stats:
        expected = (stats.get("turns", 0) + stats.get("chunks", 0)
                    + stats.get("points", 0))
    else:
        # legacy ingest_haystack: only turn Points + session-transcript
        # chunks exist; evidence_points is a SUBSET of turn Points (never
        # an additional node class) — adding it would double-count and
        # push every healthy legacy ratio < 1.0 (plan P1-1).
        expected = stats.get("turns", 0) + stats.get("chunks", 0)
    result["expected"] = expected
    if expected == 0:
        reasons.append(GATE_REASON_CENSUS_ERROR)
        return result

    # ── dataset-join resolution + folded pool_rows census ──
    idxs, join_error = resolve_answer_session_indices(question)
    if join_error is not None:
        reasons.append(join_error)
    try:
        pool = (pool_result if pool_result is not None
                else folded_pool_rows(proj, qid, idxs or []))
    except Exception:  # noqa: BLE001, RUF100
        reasons.append(GATE_REASON_CENSUS_ERROR)
        return result
    _note_reads(1)
    ns_count = int(pool.get("ns_count") or 0)
    members: list[tuple[int, bool]] = [
        (int(si), bool(has)) for si, has in pool.get("members") or []]
    result["pool_size"] = ns_count
    result["members"] = members
    per_session_counts: dict[int, int] = {}
    per_session_marks: dict[int, int] = {}
    for si, has in members:
        per_session_counts[si] = per_session_counts.get(si, 0) + 1
        if has:
            per_session_marks[si] = per_session_marks.get(si, 0) + 1
    #: per-session evidence stat — the ONE floor source (plan §11 decision 5)
    floor_stats = stats.get("per_session_evidence_points")

    # ── ratio tier (read-verified; suppressed on resume) ──
    if not resumed and join_error is None:
        ratio = ns_count / expected
        result["ratio"] = ratio
        # read-verify: read1 = the folded label scan (already in hand),
        # read2 = the independent CONTAINS traversal access path.
        reads = _consensus_read(
            proj, {
                "label_scan": lambda: ns_count,
                "traversal": lambda: ratio_second_read(proj, qid),
            }, retry_n=n, timeout_ms=budget, label="ratio")
        _note_reads(len(reads.reads))
        if reads.status != "consensus":
            reasons.append(GATE_REASON_CENSUS_ERROR)
        else:
            agreed = reads.value
            # shape-independent-truncation anchor (cycle3-P2-31): the
            # client-known created-id set size never passes through the
            # server cursor — a consensus namespace count SHORTER than it
            # is provably faulted (the namespace must contain the created
            # ids), fail-closed to census_error, never a phantom flag.
            created_ids = stats.get("created_point_ids")
            if (isinstance(created_ids, list)
                    and agreed < len(created_ids)):
                reasons.append(GATE_REASON_CENSUS_ERROR)
                return result
            # wrong-count disagreement (cycle2-P2-15): the third-shape
            # probe fires when the consensus count disagrees with the
            # CLIENT-KNOWN expectation (agreed != expected — a healthy
            # consensus needs no probe; base-10 budget preserved). A
            # fresh-session probe contradicting the consensus means the
            # reads were faulted — census_error, never a verdict.
            _ratio_reason = classify_ratio(agreed, expected)
            if _ratio_reason is not None:
                try:
                    probe_rows = _probe_raw(
                        proj,
                        "MATCH (p:Point {lme_question_id:$q}) RETURN count(*)",
                        params={"q": qid}, timeout_ms=budget)
                    probe_count = probe_rows[0][0] if probe_rows else 0
                except Exception:  # noqa: BLE001, RUF100
                    reasons.append(GATE_REASON_CENSUS_ERROR)
                    return result
                _note_reads(1)
                if probe_count != agreed:
                    reasons.append(GATE_REASON_CENSUS_ERROR)
                    return result
                reasons.append(_ratio_reason)

    # ── presence tier + per-session floor ──
    if join_error is None and idxs:
        pres = _presence_consensus(
            proj, qid, idxs, per_session_counts,
            retry_n=n, timeout_ms=budget)
        _note_reads(len(pres.reads))
        if pres.status != "consensus":
            reasons.append(GATE_REASON_CENSUS_ERROR)
        else:
            observed = pres.value
            confirmed_missing = [si for si in idxs
                                 if observed.get(si, 0) == 0]
            for si in confirmed_missing:
                # absence confirmation: raw third-shape probe on a fresh
                # query; a probe finding the session means the consensus
                # reads were faulted.
                try:
                    probe_rows = _probe_raw(
                        proj,
                        "MATCH (p:Point {lme_question_id:$q, "
                        "lme_session_index:$si}) RETURN count(*)",
                        params={"q": qid, "si": si}, timeout_ms=budget)
                    probe_n = probe_rows[0][0] if probe_rows else 0
                except Exception:  # noqa: BLE001, RUF100
                    reasons.append(GATE_REASON_CENSUS_ERROR)
                    break
                if probe_n > 0:
                    reasons.append(GATE_REASON_CENSUS_ERROR)
                    break
            if confirmed_missing and GATE_REASON_CENSUS_ERROR not in reasons:
                reasons.append(GATE_REASON_ANSWER_SESSION_ABSENT)
            # per-session node-count floor (write-path stat = ONE source)
            if (isinstance(floor_stats, dict) and floor_stats
                    and GATE_REASON_ANSWER_SESSION_ABSENT not in reasons
                    and GATE_REASON_CENSUS_ERROR not in reasons):
                for si in idxs:
                    exp_ev = floor_stats.get(str(si))
                    if not isinstance(exp_ev, int):
                        continue
                    if exp_ev == 0:
                        continue  # P2-11: present + zero expected → green
                    floor = max(1, exp_ev - t)
                    if per_session_counts.get(si, 0) == 0:
                        continue  # already red via presence
                    if per_session_marks.get(si, 0) < floor:
                        reasons.append(GATE_REASON_EVIDENCE_MARK_CENSUS)

    # ── evidence-mark census (write-observed; loss-only red) ──
    if join_error is None:
        created_ids = stats.get("created_point_ids")
        if isinstance(created_ids, list):
            expected_ev = stats.get("evidence_points", 0)
            ids_param = created_ids
        else:
            ids_param = None
            expected_ev = (stats.get("evidence_points", 0)
                           if "points" in stats
                           else stats.get("evidence_turns", 0))
        try:
            def _flat() -> int:
                rows = evidence_mark_count(proj, qid, created_point_ids=ids_param,
                                           timeout_ms=budget)
                return rows[0][0] if rows else 0

            def _per_session_sum() -> int:
                rows = evidence_mark_count(
                    proj, qid, created_point_ids=ids_param, per_session=True,
                    timeout_ms=budget)
                return sum(int(r[1]) for r in rows) if rows else 0

            reads = _consensus_read(
                proj, {"flat": _flat, "per_session_sum": _per_session_sum},
                retry_n=n, timeout_ms=budget, label="evidence_mark")
        except Exception:  # noqa: BLE001, RUF100
            reads = CensusReads(value=None, status="mismatch",
                                reads={}, retries=n)
        _note_reads(len(reads.reads))
        if reads.status != "consensus":
            reasons.append(GATE_REASON_CENSUS_ERROR)
        else:
            census_count = reads.value
            if census_count < expected_ev:
                reasons.append(GATE_REASON_EVIDENCE_MARK_CENSUS)
            # lost-mark cross-check (plan P1-4): a mapped answer session
            # with ≥1 point but ZERO marks while the write-path stat claims
            # evidence red-flags a mark-stripped session (H6 attribution)
            # even when both created-id counts are 0.
            if (isinstance(floor_stats, dict) and idxs
                    and GATE_REASON_ANSWER_SESSION_ABSENT not in reasons
                    and GATE_REASON_CENSUS_ERROR not in reasons):
                for si in idxs:
                    ev_stat = floor_stats.get(str(si))
                    if (isinstance(ev_stat, int) and ev_stat > 0
                            and per_session_counts.get(si, 0) > 0
                            and per_session_marks.get(si, 0) == 0):
                        reasons.append(GATE_REASON_EVIDENCE_MARK_CENSUS)
                        break
    result["census"]["reads"] = reads_done
    result["census"]["read_latency_ms"] = round(reads_latency_ms, 2)
    return result


def _presence_consensus(proj: Any, qid: str, idxs: list[int],
                        folded_counts: dict[int, int], *, retry_n: int,
                        timeout_ms: int) -> CensusReads:
    """Presence read-verify: read1 = the folded label-scan membership
    (already in hand), read2 = the independent per-index CONTAINS
    traversal count (different access path). Retry on mismatch; only a
    stable two-read agreement counts as presence data."""
    def _traversal() -> dict:
        out: dict = {}
        for si in idxs:
            rows = _query_with_deadline(
                proj,
                "MATCH (s:Session {lme_question_id:$q, "
                "lme_session_index:$si})-[:CONTAINS]->(p:Point) "
                "WHERE p.lme_session_index = $si "
                "RETURN count(p)",
                params={"q": qid, "si": si}, timeout_ms=timeout_ms)
            out[si] = rows[0][0] if rows else 0
        return out

    read1 = {si: folded_counts.get(si, 0) for si in idxs}
    n = retry_n
    for attempt in range(n + 1):
        try:
            read2 = _traversal()
        except Exception:  # noqa: BLE001, RUF100
            read2 = None
        if read2 is not None and read1 == read2:
            return CensusReads(value=read1, status="consensus",
                               reads={"label_scan": read1, "traversal": read2},
                               retries=attempt)
    return CensusReads(value=None, status="mismatch",
                       reads={"label_scan": read1},
                       retries=n)
