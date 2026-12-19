"""Product retrieval-quality primitives: pool depth, context assembly, boost.

The product inversion (fix/invert-retrieval-to-product, docs/audit/
2026-08-29-product-cohesion.md retrieval PARTIAL section): the LongMemEval
harness (tools/longmem_eval/) proved several retrieval-quality knobs that
never shipped — the product ran a weaker default while the benchmark
measured the eval-side copy. This module moves that quality logic INTO the
product so the product owns it and the harness becomes a thin caller that
imports (and measures) these capabilities:

  * **Pool depth (#1947, audit G2)** — ``resolve_pool_size`` with the
    product's own ``DEFAULT_POOL_SIZE = 120``. The SDK's ``tortoise_fts_query``
    now bakes the floor at 120 (the audit G2 recommendation: at the
    hosted/MCP default limit=10 the fusion window is 120 candidates, not
    the historical 20); the eval passes its ``TORTOISE_LME_POOL_SIZE``
    measurement knob through the same resolution.
  * **Rank-interleaved context assembly (C1 #1745, audit G7)** —
    ``assemble_context`` builds the budget-capped, rank-interleaved reader
    context (points and raw chunks in true RRF rank order — a chunk ranked
    above a point enters the context at its rank, not after all points),
    bounded by BOTH a token budget and an explicit item cap;
    ``render_context`` renders it (with the ``Current Date:`` header) and
    ``dedup_pool`` applies the per-session raw-chunk cap (C5 #1745: 3).
  * **Evidence-mark boost (C2 #1745 / #1945, audit — eval-only)** —
    ``apply_evidence_boost`` re-ranks marked hits up by a stable rank
    offset (position-ceiling promotion) so marked evidence can surface into
    the top-k the reader sees. OFF by default in the product (the plan's
    fail-safe default decision, #1745): callers opt in. Marks are provided
    via the ``mark_for`` callable — the product's stored-``has_answer``
    fallback assigns the conservative source class; the eval injects its
    read-time recompute (dataset-derived marks, ``evidence.mark_for``).

These capabilities are pure functions over annotated hit dicts — no graph
dependency — so MCP/SDK consumers and the eval share the identical code.

The retry predicate (``retryable_transient`` / ``call_with_predicate``)
lives in its own product module, ``tortoise/retry.py`` (the #1806 write-
path resilience primitive); wiring it into the SDK write path is a
documented follow-up.
"""
from __future__ import annotations

import logging
import math
import os
import re
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from tortoise.coverage_loop import (
    DEFAULT_LOOP_GUARD_WINDOW as DEFAULT_POOL_GUARD_WINDOW,
)
from tortoise.coverage_loop import (
    DEFAULT_LOOP_SESSION_CAP as DEFAULT_POOL_SESSION_CAP,
)
from tortoise.coverage_loop import (
    session_diverse_order,
)

from .calendar_date import calendar_date as _calendar_resolver_day  # #11646
from .env_truthy import env_flag  # #4097: the declared truthy contract
from .validity import (  # #2350: the 3-state end
    _EPOCH_SECONDS_SANE_MAX,
    _EPOCH_SECONDS_SANE_MIN,
    END_UNKNOWN,
    PRECISION_UNKNOWN,
)

_log = logging.getLogger(__name__)

#: #9741: the MEASUREMENT of the render path's two skipped classes — a stored
#: window bound of a shape the marker cannot read, and a hit whose annotation
#: zone could not be built at all. Both are SKIPPED rather than raised (one bad
#: point must not deny the read) and both are COUNTED, because a silent skip is
#: the same silent-loss defect as a silent drop: the caller must be able to tell
#: that a hit's annotation is missing and why. Process-local; the ``warning``
#: line beside each increment carries the offending value for anything durable.
#: ⛔ BOTH keys count HITS, and ``unreadable_bound`` counts the hits the
#: marker was BUILT for — see the long note at its increment site (#9741 review
#: P3-3): a hit the item/token/byte cap then drops is still counted, because the
#: defect is in the STORED bound and the build already happened. That is what
#: the name says; it is not a count of clauses missing from the returned text.
BOUND_RENDER_OUTCOMES: dict[str, int] = {
    "unreadable_bound": 0,      # a hit with >=1 STORED bound it could not read
    "marker_failed": 0,         # the marker raised for one hit (backstop)
}

#: #9741 review P2 — THE UNIT IS SECONDS, AND IT IS ``validity``'S SPAN.
#: A stored NUMBER is read as an epoch in SECONDS and only inside the span an
#: authored bound can occupy: ``validity._EPOCH_SECONDS_SANE_MIN`` ..
#: ``_EPOCH_SECONDS_SANE_MAX`` (1900-01-01 .. 2100-01-01, in seconds), which is
#: the exact span ``validity``'s ``pass the NUMBER <n>`` repair vocabulary
#: prescribes. Reusing THAT constant, rather than inventing a renderer-local
#: threshold, is the point: ``search_engine._created_sort_key`` — the measure
#: every temporal query ORDERS by, and the one
#: ``commit_schema.validate_validity_window`` accepts a window with — reads a
#: NUMBER as seconds, and ``validity.effective_precision`` short-circuits
#: numerics to ``"day"`` on that same reading. Any other unit rule here makes
#: the reader state a date the query engine contradicts.
#:
#: This REPLACES an earlier round of this PR that read a NUMBER past 1e11 as
#: epoch MILLIS: ``valid_from = 1719792000000`` then rendered
#: ``[valid since 2024-07-01]`` while ``_created_sort_key`` read the same number
#: as year 56468, so every temporal query treated the point as not-yet-valid
#: while the reader was told it had been valid since 2024. That reading was
#: justified by a citation that does not hold — ``capture_spool`` writes epoch
#: MILLISECONDS for its own backoff deadline and never writes ``validFrom`` at
#: all — so no writer produces a millis window bound. A number outside the
#: authored span is SKIPPED and COUNTED like any other unreadable bound, never
#: reinterpreted into a unit the rest of the system does not use.
_EPOCH_AUTHORED_SECONDS_SPAN = (_EPOCH_SECONDS_SANE_MIN, _EPOCH_SECONDS_SANE_MAX)

#: token-count estimator (matches the reader-context alignment invariant):
#: rough LLM token ≈ whitespace tokens, plus a 10% markup allowance for
#: role prefixes/JSON.
TOKEN_ESTIMATOR = "whitespace-tokens + 10% markup allowance"

#: #1947: the product's pool fetch depth. Deepened 60→120 after the
#: LongMemEval re-validation (66% of marked evidence points never entered
#: the 60-item pool, so the evidence boost had no material to work with).
#: The product OWNS this number (audit G2 — baking the floor at 120 is the
#: single highest-leverage retrieval change): ``tortoise_fts_query`` floors
#: its candidate window at it, and the eval measures the same default.
#: The deepest recall horizon (``max(ks)`` for the harness) is always the
#: floor — recall@k is computed over the deduped pool, so a knob below the
#: deepest measured surface can never silently truncate it.
DEFAULT_POOL_SIZE = 120

#: C5 (#1745): per-session raw-chunk cap in the retrieval pool. 2 -> 3 —
#: the R1 cap was capping out the evidence chunk on ~18 LongMemEval
#: questions (chunk_evidence_recall@20 = 0 with evidence_recall@20 high);
#: only 4/854 sessions have >2 marked chunks, so the budget cost is
#: bounded.
DEFAULT_MAX_CHUNKS_PER_SESSION = 3

#: C1 (#1745): reader-context ITEM cap (default 40). The measured ~114
#: tok/item means a 60-item pool (~6.8k tokens) may not bind the 8k token
#: budget, so an unceilinged budget walk would flood the reader; the item
#: cap bounds reader flood while the token budget selects within it (top-k
#: saturation research, plan §3). Temporal-reasoning callers keep their own
#: pinned cap (the eval's ``tr_top_k``) — flood control is never silently
#: undone by the budget walk.
DEFAULT_CONTEXT_ITEM_CAP = 40

#: R1 (#1540): reader-context token budget (≈ the pre-v2 baseline context
#: size — a 4.4x reduction from the measured 35k whole-session flood;
#: LightMem: compact evidence wins under tight budgets).
DEFAULT_CONTEXT_TOKEN_CAP = 8000

#: #4105: the ask lane's reader-context BYTE ceiling (32 KiB). Historically a
#: hard literal at the ``assemble_context`` call site; it is a RESOLVED cap
#: here for the same reason every other cap is — a byte ceiling that cannot be
#: moved makes every item/token cap raised above it a SILENT NO-OP (the
#: caller believes it widened the window; the reader still gets 32 KiB). It
#: stays a separate bound from the token cap on purpose: it is the UTF-8
#: invariant that keeps one pathological huge hit from blowing the prompt,
#: and the token estimator is a whitespace heuristic, not a byte count. It is
#: the FLOOR of the DERIVED ask-lane byte ceiling (``DEFAULT_ASK_CONTEXT_*``
#: below), not the ask lane's effective default.
DEFAULT_CONTEXT_BYTE_CAP = 32768

#: #4105: minimum bytes-per-token the DERIVED byte ceiling assumes. When only
#: the TOKEN cap is raised, the byte ceiling scales as
#: ``max(DEFAULT_CONTEXT_BYTE_CAP, token_cap * this)`` so a raised token
#: budget is never silently neutralised by a fixed byte ceiling. 8 is
#: deliberately generous (the ask-lane corpus measures ~5.8 bytes/token), so
#: the byte bound normally does NOT bind before the token bound — it is the
#: cheap guard against a single pathological huge hit, not a second budget.
#:
#: It is emphatically NOT a promise that the TOKEN cap is enforced in bytes:
#: ``estimate_tokens_ask`` charges unspaced CJK at ~4.6 bytes/estimated-token
#: and emoji at ~2, so no single bytes-per-token factor can bound the
#: ESTIMATED count on those pools. That bound is enforced directly, by
#: charging the same non-whitespace surcharge in ``assemble_context``'s token
#: accounting (``_ask_token_surcharge``) — the byte cap stays a UTF-8
#: backstop, never the enforcement point.
BYTES_PER_TOKEN_FLOOR = 8

#: #4105: hard upper bounds on the resolved budget, so a typo'd env value
#: falls back to the default instead of resolving an unbounded window. Both
#: are TYPO GUARDS, deliberately generous rather than product limits: the
#: 4M token bound sits above every model context window in use (the reader
#: family's documented window is 1M), so a legitimate operator raise is not
#: silently reset to the default; the byte bound is shared by the explicit
#: env path, the dict path and the DERIVED path so no two of them can
#: resolve the same nominal input to different ceilings.
MAX_ASK_CONTEXT_TOKEN_CAP = 4_000_000
MAX_ASK_CONTEXT_BYTE_CAP = 1 << 40

#: #4105: the ask lane's MEASURED window defaults. These are ASK-LANE
#: specific — the eval lane and the extraction lane keep the shared
#: ``DEFAULT_CONTEXT_ITEM_CAP``/``DEFAULT_CONTEXT_TOKEN_CAP`` — because the
#: ask lane is the surface the D3 instrument measured. On the frozen
#: 21-question fixture at the historical 40/120/40/8000/32KiB defaults the
#: byte ceiling bound at a mean 4,730 context tokens and all five
#: answer-bearing turns the retriever had RANKED (fused ranks 67/84/89/93/147)
#: failed to reach the reader.
#:
#: 16,000 — NOT 32,000 — is the measured default. Admission is monotone,
#: but the READER is not: 32k admits every gold turn (including 0a995998's
#: rank-147 turn) yet DILUTES the small reader, regressing four questions
#: that passed at the historical caps (b0479f84, e831120c, f4f1d8a4_abs,
#: eace081b) and dropping shape_rate to 6/21. At 16k (byte ceiling derived:
#: 16,000 x 8) the recorded runs put shape_rate at 10-11/21 with abstain and
#: grounding at 15-16/21 (the reader is stochastic: 4 of the 21 questions
#: flip on byte-identical code, so a single run is not a rate) — the
#: deterministic property this default buys is that ALL FIVE of the
#: window-miss answer-bearing turns (fused ranks 67/84/89/93, plus
#: 0a995998's rank-147 turn) now reach the reader. 0a995998's THIRD gold
#: turn stays out, and the reason is a BUDGET bound, not a pool-depth one:
#: it is rank 153, inside the 200-wide window, but the resolved 16k TOKEN
#: budget fills first (97 hits admitted, ~15,981 estimated tokens).
#: The 32k option remains one env var away and is reported.
#: Metered cost stays under the documented $0.01/query structural target
#: (16k prompt tokens x $0.21/M = $0.0034 + output).
DEFAULT_ASK_RETRIEVAL_LIMIT = 200
DEFAULT_ASK_CONTEXT_ITEM_CAP = 200
DEFAULT_ASK_CONTEXT_TOKEN_CAP = 16000
#: #4235: the ``TORTOISE_ASK_POOL_SIZE`` env-knob default. This is NOT the
#: pool the lane resolves: because the lane passes an explicit ``pool_size``
#: (an exact SDK override), ``resolve_ask_retrieval_caps`` applies the SDK's
#: own ``limit*2`` candidate floor itself, so the shipped 200-wide window
#: resolves a 400-deep pool. The knob only RAISES that floor.
DEFAULT_ASK_POOL_SIZE = 200

#: C2 (#1745) / #1945: evidence-mark boost rank-offset multipliers. The
#: answer-string mark (d, #1763 — the point's content carries the GOLD
#: ANSWER, the strongest/answer-precise signal) gets the highest
#: multiplier, verbatim/raw-chunk marks (the precise ones) the full boost,
#: source-session-only points a reduced one. Marks never influence RRF
#: ranking (content-similarity-only fusion) — the boost is the
#: evidence-aware assist. Knobs
#: ``TORTOISE_POOL_...``-free: callers pass explicit floats; the eval's
#: ``TORTOISE_LME_EVIDENCE_BOOST_*`` env knobs resolve eval-side and thread
#: through.
DEFAULT_EVIDENCE_BOOST_ANSWER_STRING = 2.0
DEFAULT_EVIDENCE_BOOST_VERBATIM = 1.5
DEFAULT_EVIDENCE_BOOST_SOURCE = 1.15

#: TORTOISE_POOL_FLOOR env upper/lower clamp (matches the SDK's limit
#: validation bound 1..10000).
_POOL_CLAMP = (1, 10000)

#: A6 (#2070): ask-lane cap env names. The retrieval-window limit and the
#: assembly caps are threaded IN TANDEM — raising only the assemble cap
#: changes NOTHING (the gold is cut at ``result_ids[:limit]`` INSIDE
#: ``tortoise_fts_query`` before dedup/assemble); raising only the window
#: floods the reader budget. The pre-#4105 defaults were the historical
#: 40/40/8000/32KiB; #4105 measured the frozen D3 fixture and raised the
#: limit/item/token caps to 200/200/16000 (byte ceiling derived) so the
#: ranked-but-unread gold turns reach the reader. #4105 also adds the POOL
#: depth and the BYTE ceiling to
#: that same resolution: the pool applies the SDK's own ``limit*2`` candidate
#: floor (#4235 — the lane passes an explicit ``pool_size``, which the SDK
#: treats as an exact override, so the lane must apply the floor itself,
#: resolving 400 deep at the shipped 200-wide window), and a window raise
#: past 32 KiB was cut by an un-resolvable literal — the byte ceiling was
#: silently accepted and dropped.
ASK_RETRIEVAL_LIMIT_ENV = "TORTOISE_ASK_RETRIEVAL_LIMIT"
ASK_CONTEXT_ITEM_CAP_ENV = "TORTOISE_ASK_CONTEXT_ITEM_CAP"
ASK_CONTEXT_TOKEN_CAP_ENV = "TORTOISE_ASK_CONTEXT_TOKEN_CAP"
ASK_CONTEXT_BYTE_CAP_ENV = "TORTOISE_ASK_CONTEXT_BYTE_CAP"
ASK_POOL_SIZE_ENV = "TORTOISE_ASK_POOL_SIZE"

#: A1/A4/A5 (#2070): ask-lane lever env names. A1 and A5 default ON for the
#: ask lane (each is a quality fix, not a gated experiment); A4 defaults OFF
#: until its delta is measured (#4593 — the library parameter default was
#: already ``False``, so the lane is now the fail-safe side too). "0"/"false"/
#: "no"/"off" opts out, "1"/"true"/"yes"/"on" opts in. A7's rerank is the
#: other exception (env-gated OFF, tortoise/rerank.py).
ASK_NUMERIC_TOKENS_ENV = "TORTOISE_ASK_NUMERIC_TOKENS"
ASK_SEARCH_KEYS_PRF_ENV = "TORTOISE_ASK_SEARCH_KEYS_PRF"
ASK_EVIDENCE_BOOST_ENV = "TORTOISE_ASK_EVIDENCE_BOOST"
ASK_FUSION_WEIGHTS_ENV = "TORTOISE_ASK_FUSION_WEIGHTS"
ASK_FUSION_K_ENV = "TORTOISE_ASK_FUSION_K"

def ask_env_bool(name: str, default: bool) -> bool:
    """Ask-lane env bool with a caller default (A1/A4/A5/A7 knob parsing).
    Unset/blank/garbage → ``default`` (a typo never flips a knob); explicit
    truthy (1/true/yes/on) → True; explicit falsy (0/false/no/off) → False.

    #4097: delegates to the declared contract (`tortoise.env_truthy.env_flag`).
    The pre-#4097 `_ASK_TRUTHY`/`_ASK_FALSY` locals had no referent OUTSIDE this
    function, so they were deleted rather than kept as dead aliases; the shared
    vocabularies live in `tortoise/env_truthy.py`.
    """
    return env_flag(name, default)


def ask_env_int(name: str, default: int, lo: int = 1, hi: int | None = None) -> int:
    """Ask-lane env int with clamp: garbage or out-of-range values fall back
    to ``default`` — never a crash (mirrors the eval's ``_env_int``)."""
    raw = os.environ.get(name, "")
    if not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except (TypeError, ValueError):
        return default
    if value < lo or (hi is not None and value > hi):
        return default
    return value


def ask_env_weights(name: str, default: dict | None) -> dict | None:
    """Ask-lane JSON dict parse for the weighted-RRF knob
    (``TORTOISE_ASK_FUSION_WEIGHTS``, A3 #2070). Garbage/unparseable →
    ``default`` (None = the shared global resolution in tortoise_fts_query
    — the shipped ``{"vector": 10.0}``)."""
    raw = os.environ.get(name, "")
    if not raw.strip():
        return default
    try:
        import json as _json
        val = _json.loads(raw)
    except (TypeError, ValueError):
        return default
    if not isinstance(val, dict):
        return default
    try:
        return {str(k): float(v) for k, v in val.items()}
    except (TypeError, ValueError):
        return default


def ask_env_boost_float(name: str, default: float) -> float:
    """Ask-lane evidence-boost multiplier env (A5 #2070): domain [1.0, inf),
    finite — a factor < 1.0 is a rank DIVISION (0.0 → ZeroDivisionError;
    negative → silent pool inversion; NaN/Inf → poisoned sort keys), so
    out-of-domain values fall back to ``default`` (mirrors the eval's
    ``_env_boost_float``)."""
    raw = os.environ.get(name, "")
    if not raw.strip():
        return default
    try:
        value = float(raw.strip())
    except (TypeError, ValueError):
        return default
    if not (math.isfinite(value) and value >= 1.0):
        return default
    return value


def resolve_ask_retrieval_caps() -> dict:
    """A6 (#2070) / #4105: resolve the ask lane's retrieval-window limit,
    pool depth and assembly caps IN TANDEM (env-gated; #4105 defaults
    200/400/200/16000/128000 bytes, measured on the frozen D3 fixture — the
    400 is the SDK's ``limit*2`` candidate floor, #4235). Returns
    ``{"limit", "pool_size", "context_item_cap", "context_token_cap",
    "context_byte_cap"}`` — the single resolution ``run_ask_lane()`` threads
    into ``tortoise_fts_query(limit=…, pool_size=…)``, ``assemble_context``
    and the A7 rerank budget guard, so a cap raise can never be
    half-applied.

    Three honesty invariants (#4105), each of which was a silent no-op
    before:

    * ``limit >= context_item_cap`` — the retrieval call cuts at
      ``result_ids[:limit]`` BEFORE assembly, so an item cap above the
      window could never be honoured; the window is raised to admit it.
    * ``pool_size >= limit`` — ALWAYS holds. ``run_ask_lane`` passes an
      EXPLICIT ``pool_size``, which the SDK's ``resolve_pool_size(exact=True)``
      contract treats as an exact override, so the SDK's own candidate floor
      never applies on this path; the lane applies ``max(env_pool, limit * 2)``
      itself and then clamps to ``_POOL_CLAMP[1]``. Because ``limit`` is
      clamped to that same bound, the clamp can never push the pool below the
      window.
    * ``pool_size >= limit * 2`` — the SDK's candidate floor, applied **only
      while it fits the engine bound**. The resolved pool is clamped to
      ``_POOL_CLAMP[1]`` (10000 — the value ``tortoise_fts_query`` validates
      ``pool_size`` against, and FalkorDB's own default ``RESULTSET_SIZE``),
      so for ``limit > 5000`` the floor is truncated at 10000 rather than
      honoured (``limit=10000`` resolves to pool 10000, not 20000). Above the
      bound the guarantee that still holds is ``pool_size >= limit``; the
      clamp — not a lowered floor — is what caps it. This is stated, not
      silent: it is asserted at the boundaries in
      ``tests/test_ask_retrieval_budget.py``.
    * ``context_byte_cap`` is resolved (env), not a literal, and when NOT
      set explicitly it is DERIVED from the token cap
      (``max(DEFAULT_CONTEXT_BYTE_CAP, token_cap * BYTES_PER_TOKEN_FLOOR)``)
      so raising the token budget is never neutralised by a fixed byte
      ceiling. ``assemble_context`` reports the hits the byte cap dropped,
      and the ask lane warns — the budget is never silently accepted and
      dropped.
    """
    limit = ask_env_int(ASK_RETRIEVAL_LIMIT_ENV, DEFAULT_ASK_RETRIEVAL_LIMIT,
                        hi=_POOL_CLAMP[1])
    item_cap = ask_env_int(
        ASK_CONTEXT_ITEM_CAP_ENV, DEFAULT_ASK_CONTEXT_ITEM_CAP,
        hi=_POOL_CLAMP[1])
    token_cap = ask_env_int(
        ASK_CONTEXT_TOKEN_CAP_ENV, DEFAULT_ASK_CONTEXT_TOKEN_CAP,
        hi=MAX_ASK_CONTEXT_TOKEN_CAP)
    # Invariant 1: the window can never be narrower than the assembly cap.
    limit = max(limit, item_cap)
    # Invariant 2: the pool applies the SDK's OWN candidate floor. The lane
    # hands ``tortoise_fts_query`` an EXPLICIT ``pool_size``, which the SDK's
    # ``resolve_pool_size(exact=True)`` contract treats as an exact override —
    # so the SDK's ``limit*2`` floor never runs on this path. The lane applies
    # it itself (``max(env_pool, limit*2)``; 400 at the 200/200 defaults), and
    # ``TORTOISE_ASK_POOL_SIZE`` can only RAISE it.
    #
    # The resolved value is clamped to the SAME bound the SDK validates
    # ``pool_size`` against (1..10000), so the floor can never hand the SDK a
    # value it rejects (which would fail every ask with a retrieval error).
    # ``limit`` is clamped to that bound too, so ``pool_size >= limit`` still
    # holds after the clamp.
    #
    # HONESTY (#4235): the clamp means the SDK floor is applied only WHILE IT
    # FITS THE ENGINE BOUND. For ``limit > 5000`` the ``limit*2`` floor is
    # truncated at 10000 (``limit=10000`` -> pool 10000, not 20000). The
    # guarantee that ALWAYS holds is ``pool_size >= limit``; the guarantee
    # ``pool_size >= limit*2`` holds exactly while ``limit*2 <= 10000``, which
    # is the range the fix exists to cover. Rejecting above the bound was
    # rejected as a behaviour: >5000 is reachable via
    # ``TORTOISE_ASK_RETRIEVAL_LIMIT`` / ``TORTOISE_ASK_CONTEXT_ITEM_CAP``
    # (both accept up to 10000), so raising would fail every ask there, and
    # the bound cannot simply be raised — 10000 is the engine's
    # ``RESULTSET_SIZE`` default and the SDK's own ``pool_size`` validation
    # ceiling. Stated here and asserted at the boundaries in
    # ``tests/test_ask_retrieval_budget.py``.
    pool_size = min(_POOL_CLAMP[1], max(
        ask_env_int(ASK_POOL_SIZE_ENV, DEFAULT_ASK_POOL_SIZE, hi=10000),
        limit * 2))
    # Invariant 3: byte ceiling resolved; derived from the token cap when
    # not set (or set to GARBAGE — a typo must not pin the ceiling to the
    # 32 KiB floor and silently re-introduce the no-op) so a token raise is
    # honoured in bytes too. Both paths share one parser and one upper
    # clamp, so an explicit value and a derived one can never disagree
    # about the bound.
    byte_cap = _resolve_explicit_byte_cap(
        os.environ.get(ASK_CONTEXT_BYTE_CAP_ENV, ""))
    if byte_cap is None:
        byte_cap = min(MAX_ASK_CONTEXT_BYTE_CAP,
                       max(DEFAULT_CONTEXT_BYTE_CAP,
                           token_cap * BYTES_PER_TOKEN_FLOOR))
    return {
        "limit": limit,
        "pool_size": pool_size,
        "context_item_cap": item_cap,
        "context_token_cap": token_cap,
        "context_byte_cap": byte_cap,
    }


def _resolve_explicit_byte_cap(raw: str) -> int | None:
    """Parse an explicit ``TORTOISE_ASK_CONTEXT_BYTE_CAP``-style value.

    ``None`` means "no usable explicit value" — unset, blank, non-integer,
    < 1 — so the caller DERIVES the ceiling instead. A negative or zero
    value must never be honoured: it would drop every hit. The upper clamp
    is shared with the derived path (``MAX_ASK_CONTEXT_BYTE_CAP``).
    """
    if not raw.strip():
        return None
    try:
        candidate = int(raw.strip())
    except (TypeError, ValueError):
        return None
    if candidate < 1:
        return None
    return min(candidate, MAX_ASK_CONTEXT_BYTE_CAP)


def resolve_byte_cap_from_caps(caps: dict) -> int:
    """The ask-lane byte ceiling for a caps dict (#4105).

    Precedence: an explicit ``context_byte_cap`` in the dict, else the
    explicit ``TORTOISE_ASK_CONTEXT_BYTE_CAP`` env, else a ceiling DERIVED
    from the dict's own token cap (that token cap resolving the
    ``TORTOISE_ASK_CONTEXT_TOKEN_CAP`` env knob when the dict carries none,
    and only falling back to the ask-lane default when the env is unset too).
    Each of the three legs is
    VALIDATED and clamped exactly as ``resolve_ask_retrieval_caps`` validates
    the env one, so a nominal value can never resolve to two different
    ceilings depending on which seam a caller came through — an A/B
    comparison across the two seams must compare behaviour, not budgets.

    The env leg matters: without it a caller handing a LEGACY caps dict (one
    that predates #4105) would silently assemble at a different ceiling than
    the env-pinned ask lane. Falling back to the bare 32 KiB literal would
    also re-introduce exactly the silent no-op #4105 removes on that seam,
    so the last resort is always a DERIVED ceiling, never the literal.
    """
    explicit = caps.get("context_byte_cap")
    if explicit is not None:
        # A non-positive or absurd value must not be honoured (0/negative
        # would drop every hit) — route it through the same parser the env
        # path uses so the two agree on what is usable.
        parsed = _resolve_explicit_byte_cap(str(explicit))
        if parsed is not None:
            return parsed
    from_env = _resolve_explicit_byte_cap(
        os.environ.get(ASK_CONTEXT_BYTE_CAP_ENV, ""))
    if from_env is not None:
        return from_env
    return min(MAX_ASK_CONTEXT_BYTE_CAP,
               max(DEFAULT_CONTEXT_BYTE_CAP,
                   resolve_token_cap_from_caps(caps)
                   * BYTES_PER_TOKEN_FLOOR))


def _sanitize_cap(raw, default: int, hi: int) -> int:
    """A caps-dict entry validated EXACTLY as ``ask_env_int`` validates env.

    ``None``, a bool, a non-numeric value and an out-of-range value all fall
    back to ``default`` — never a raise, never a zero/negative budget. The
    dict seam and the env seam share this rule so one nominal value cannot
    resolve to two different windows.
    """
    if raw is None or isinstance(raw, bool):
        return default
    if not isinstance(raw, int):
        try:
            raw = int(str(raw).strip())
        except (TypeError, ValueError):
            return default
    if raw < 1 or raw > hi:
        return default
    return raw


def resolve_token_cap_from_caps(caps: dict) -> int:
    """A caps dict's ``context_token_cap``, validated the same way the env
    knob is (falling back to the ask-lane default).

    THE single resolution of a caps dict's token budget: both the token
    budget and the DERIVED byte ceiling of a legacy caps dict come from this
    value, so they cannot be derived from different numbers (a raw read would
    honour ``0`` / an out-of-range entry and RAISE on ``None`` or a
    non-numeric string, resolving a different window — or a crash — on the
    dict seam than the env seam resolves for the same nominal input). An
    absent key resolves the SAME env knob the env seam reads
    (``TORTOISE_ASK_CONTEXT_TOKEN_CAP``, else
    ``DEFAULT_ASK_CONTEXT_TOKEN_CAP``), so a dict with no token cap resolves
    like ``caps=None``.
    """
    if "context_token_cap" not in caps:
        # An ABSENT key means "no dict-level pin" — resolve the SAME env knob
        # the env seam uses (and that ``resolve_byte_cap_from_caps`` already
        # honours for its byte leg) instead of the bare literal. Reading the
        # literal here let a legacy caps dict resolve a DIFFERENT token budget
        # — and therefore a different DERIVED byte ceiling — than the
        # env-pinned ask lane, reintroducing the two-seams-two-windows class
        # #4105 removes.
        return ask_env_int(ASK_CONTEXT_TOKEN_CAP_ENV,
                           DEFAULT_ASK_CONTEXT_TOKEN_CAP,
                           hi=MAX_ASK_CONTEXT_TOKEN_CAP)
    return _sanitize_cap(caps.get("context_token_cap"),
                         DEFAULT_ASK_CONTEXT_TOKEN_CAP,
                         MAX_ASK_CONTEXT_TOKEN_CAP)


def resolve_item_cap_from_caps(caps: dict) -> int:
    """A caps dict's ``context_item_cap``, validated like the env knob.

    Same family as ``resolve_token_cap_from_caps``: a non-numeric or
    out-of-range entry resolves to ``DEFAULT_ASK_CONTEXT_ITEM_CAP``, and an
    ABSENT key resolves the env knob ``TORTOISE_ASK_CONTEXT_ITEM_CAP`` (else
    that default) — never reaching ``assemble_context`` and raising — so a
    legacy caps dict cannot turn a bad entry into a failed ask when the env
    seam falls back.
    """
    if "context_item_cap" not in caps:
        return ask_env_int(ASK_CONTEXT_ITEM_CAP_ENV,
                           DEFAULT_ASK_CONTEXT_ITEM_CAP, hi=_POOL_CLAMP[1])
    return _sanitize_cap(caps.get("context_item_cap"),
                         DEFAULT_ASK_CONTEXT_ITEM_CAP, _POOL_CLAMP[1])


def resolve_limit_from_caps(caps: dict) -> int:
    """A caps dict's retrieval-window ``limit``, validated like the env knob.

    Invariant 1 of ``resolve_ask_retrieval_caps`` is re-applied here
    (``limit >= context_item_cap``): the retrieval call cuts at
    ``result_ids[:limit]`` BEFORE assembly, so a window narrower than the item
    cap could never honour it.
    """
    if "limit" not in caps:
        limit = ask_env_int(ASK_RETRIEVAL_LIMIT_ENV,
                            DEFAULT_ASK_RETRIEVAL_LIMIT, hi=_POOL_CLAMP[1])
    else:
        limit = _sanitize_cap(caps.get("limit"),
                              DEFAULT_ASK_RETRIEVAL_LIMIT, _POOL_CLAMP[1])
    return max(limit, resolve_item_cap_from_caps(caps))


def resolve_ask_boost_multipliers() -> dict:
    """A5 (#2070): the ask lane's evidence-boost multipliers — the product
    defaults (2.0 / 1.5 / 1.15) with ``TORTOISE_ASK_EVIDENCE_BOOST_*`` env
    overrides (domain [1.0, inf), finite)."""
    return {
        "answer_string": ask_env_boost_float(
            "TORTOISE_ASK_EVIDENCE_BOOST_ANSWER_STRING",
            DEFAULT_EVIDENCE_BOOST_ANSWER_STRING),
        "verbatim": ask_env_boost_float(
            "TORTOISE_ASK_EVIDENCE_BOOST_VERBATIM",
            DEFAULT_EVIDENCE_BOOST_VERBATIM),
        "source": ask_env_boost_float(
            "TORTOISE_ASK_EVIDENCE_BOOST_SOURCE",
            DEFAULT_EVIDENCE_BOOST_SOURCE),
    }


def resolve_pool_size(
    floor: int,
    *,
    pool_size: int | None = None,
    env_name: str | None = None,
    default: int = DEFAULT_POOL_SIZE,
    exact: bool = True,
) -> int:
    """Resolve a retrieval pool depth: explicit ``pool_size`` > env
    (``env_name``) > ``default`` (the product's ``DEFAULT_POOL_SIZE``).

    Shared by the SDK's ``tortoise_fts_query`` and the eval harness so the
    pool-depth decision has ONE owner. Two caller contracts, one function:

    * ``exact=True`` (the SDK): an explicit ``pool_size`` is an EXACT
      override — a value below ``limit*2`` LOWERS the candidate window to
      ``pool_size`` (the env floor only RAISES); otherwise returns
      ``max(resolved, floor)`` where the caller's ``floor`` is ``limit*2``.
      The env knob is ``TORTOISE_POOL_FLOOR``.
    * ``exact=False`` (the eval): the caller's ``floor`` (the deepest
      recall horizon ``max(ks)``) is ALWAYS honored — a knob below the
      deepest measured k can never truncate the pool the recall metrics
      measure. The env knob is the eval's ``TORTOISE_LME_POOL_SIZE``.

    Env parsing is fail-safe: unset/blank/garbage/<1 values fall back to
    ``default``; the resolved value is clamped to [1, 10000].
    """
    if pool_size is not None:
        resolved = pool_size
    elif env_name is not None:
        raw = os.environ.get(env_name, "")
        resolved = default
        if raw.strip():
            try:
                value = int(raw.strip())
            except (TypeError, ValueError):
                value = default
            resolved = value if value >= 1 else default
    else:
        resolved = default
    resolved = max(_POOL_CLAMP[0], min(resolved, _POOL_CLAMP[1]))
    if exact and pool_size is not None:
        return resolved
    return max(resolved, floor)


#: R1 (#1540) / C4 (#2517): the raw-verbatim chunk pointKind. The PRODUCT
#: constant is the single source — ``is_raw_chunk`` (below) and every
#: eval-lane consumer (``tools/longmem_eval/ingest.py``'s re-export, its
#: ``D5_POINTKIND_FILTER`` exclusion twin, and ``retrieve.py``'s
#: ``CHUNK_KIND_FILTER`` equality twin) derive from it.
SESSION_TRANSCRIPT_KIND = "session-transcript"

#: #2517 / C4: the PRODUCT's verbatim source-turn pointKind — the episodic
#: turn Points written by the hosted ``POST /v1/sessions`` turn loop (and,
#: before #4282 deleted it, by ``TortoiseSDK.capture_session``) — both SET
#: ``pointKind='event'``,
#: ``is_episodic=true`` and a ``[{role}] {content}`` body; see
#: :func:`_is_turn_point`). This is the product's real verbatim material:
#: ``session-transcript`` is written ONLY by the eval ingest lane
#: (``tools/longmem_eval/ingest.py`` / ``ingest_v2.py``), never by a
#: product writer. The literal is a product constant here so the READ side
#: (``session_reinjection``'s default fetch kind, :func:`_is_turn_point`)
#: has one home. The TURN literal is the one that is HARDCODED: ``sdk``'s
#: capture turn loop, the hosted turn loop, and both eval ingest legs all
#: write ``"event"`` literally, so this constant is a read-side home, not a
#: single source. ⚠️ NOR the ask-fixture seeder:
#: ``tools/ask_spotcheck.py::seed_capture_turn_store`` also hardcodes it
#: (``"k": "event"``, raw Cypher, no gate) — the stand-in every ask fixture is
#: seeded through (#3914). ⚠️ NOT the hosted demo seed: since #10000 it writes
#: no turn node at all (§9.1/D1), so it is no longer a writer of this literal. ``SESSION_TRANSCRIPT_KIND`` is
#: imported by the two eval ingest legs and has a derivation pin
#: (``tests/test_session_reinjection_rules.py::
#: test_chunk_kind_is_single_sourced_across_all_four_consumers``) — that pin
#: covers ``is_raw_chunk`` / ``CHUNK_KIND_FILTER`` / ``D5_POINTKIND_FILTER``
#: and a re-export equality, so it would not catch a hardcoded chunk literal
#: either. There is no writer-parity pin for the turn kind: a writer that
#: changed its literal would empty the fetch while this constant stayed
#: "correct".
#:
#: ``pointKind``'s vocabulary is OPEN (``create_point`` accepts any
#: registered kind), so this constant alone never proves a node is a
#: TURN — see ``session_reinjection._TURN_SHAPE_FILTER`` for the shape
#: predicate the fetch applies on top of it.
TURN_POINT_KIND = "event"


def normalize_session_key(value: object) -> str:
    """THE one normalisation of a session identity into a COMPARISON key
    (#11382), or ``""`` when the value names no session.

    Used by every equality the SOURCE-SESSION arm makes between two session
    identities: the pool hit's key (:func:`session_key_of`, both spellings),
    the seed key (:func:`tortoise.session_reinjection.seeded_sessions`, which
    also covers a caller-supplied key function), the graph's group key
    (:func:`tortoise.session_reinjection.source_session_chunk_pass`) and the
    merge's two — the splice anchor and the key it hands to
    ``guard_and_recap_pool`` (via ``session_reinjection._merge_key``, which
    passes the phantom ``idx:`` namespace through untouched because that
    payload is an identity, not a session id). They
    are SEPARATE reads of separately-produced values, so normalising at only
    one of them is not a fix: it MOVES the mismatch instead of removing it.
    #10540 measured exactly that — it stripped the camel leg alone and
    recorded, correctly, that the stricter key could then never equal the raw
    ``coalesce(p.session_id, s.id)`` group key, so the seed would be spent
    and its group dropped. Both sides therefore strip together.

    ⚠️ Scope, stated so this is not read as a universal law of the repo:
    ``_session_admission_key`` carries its own equivalent ``.strip()`` (it is
    a different grain's key, and it keeps its own encoding), and seams such
    as ``session_source_migration._move_in`` and
    ``tools/longmem_eval/context_assembly_arms.metric9_present`` compare ids raw — each is its
    own decision, and none of them is a side of THIS arm's comparison.

    The rule is ``.strip()``, and it is deliberately NOT
    :func:`_safe_session_tag`'s allowlist. Two jobs are being kept apart:
    ``_safe_session_tag`` decides whether an id is *renderable* into a
    bracketed annotation zone (blanking it when it is not), while this
    decides whether two ids are the *same session*. Folding them would let a
    rendering policy silently drop a real identity out of the comparison —
    and would move the key of every odd-shaped id on every lane at once,
    which #10540 ruled a backlog item rather than a rider on its fix.

    Why strip at all: the wire identity a point fetch hands back is built
    with :func:`_safe_session_tag`, i.e. ALREADY stripped (``sdk.py`` entity
    branch), while neither ``p.session_id`` nor the ``:Session`` id is
    stripped at the write door. Whether the write door should refuse or
    normalise a padded id is NOT settled here, and ⚠️ #9599 is not the
    tracker item to read for it: that issue is **CLOSED** (it landed the BLANK
    half), and the PADDED position it deliberately left alone remains an
    **OPEN OWNER QUESTION recorded in a comment on it**, whose home is
    ``ids.py`` (three candidate answers, already cited there). Do
    not read #9599's closure as a decision about padding. So this helper
    settles nothing about storage. It makes the READ/COMPARE seam agree
    whichever way that question lands, and a padded-but-real id (``"  s1  "``) keeps
    its identity rather than becoming nameless.
    """
    if not isinstance(value, str):
        return ""
    return value.strip()


def session_key_of(hit: dict) -> str:
    """A hit's pool session identity — the AUTHORITY for the retrieval
    pool's bucket key (C4 #2517). ``session_id`` when present, else the
    synthetic ``idx:{lme_session_index}`` bucket, else the WIRE identity
    ``sessionId`` the point fetch emits (#10540), else — for a hit carrying
    no session identity at all — a PER-HIT bucket ``idx:point:{id}``
    (#3591). :func:`dedup_pool` and :func:`guard_and_recap_pool` default to
    it, and ``coverage_loop._session_of`` delegates to it (function-local
    import — the module stays a stdlib-only leaf at import time).

    Identity semantics, in precedence order (#3591, #10540):

    * ``session_id`` — through :func:`normalize_session_key` — present,
      truthy and a ``str`` ⇒ that id (a truthy NON-``str`` is not an identity
      and falls through to the legs below, #11382);
    * else ``lme_session_index`` PRESENT (an explicit ``-1`` included) ⇒
      ``idx:{n}``, the eval lane's own index bucket. Distinct indices are
      distinct buckets even when ``session_id`` is absent/empty (``""`` is
      falsy but not identity-less), and an explicit ``-1`` is an explicit
      sentinel rather than indistinguishability — which is why it keeps the
      historical key and is NOT rerouted to the per-hit bucket below;
    * else ``sessionId`` (the CAMEL wire spelling) — through the SAME
      :func:`normalize_session_key` as the snake leg — when non-blank ⇒
      that id (**#10540**, normalised alike by **#11382**). Its position
      AFTER the index bucket is #10540's deliberate choice and is unchanged
      here: it keeps every key an already-identified eval hit had
      BYTE-IDENTICAL, so #8713's receipt cannot move. This is the spelling
      the product's own point fetch
      emits: ``tortoise_fts_query`` resolves a Point's session from
      ``n.sessionId`` / the snake prop / the ``:Session`` ``CONTAINS`` edge
      and then POPs the snake key — for EVERY point hit it returns, turn and
      extracted alike — so a product pool hit carries the CAMEL key ALONE
      (:func:`hit_session_id` names the same two sources). Before this the
      authority read the snake ``session_id`` only, so every product point
      hit keyed as a phantom and ``seeded_sessions`` dropped it: nothing on
      the raw product search pool could seed a session — and with no seed
      there was no group to place. What this fixes is the SEED's blindness
      on the product grain,
      NOT the arm's measured effect: #8713's own receipt
      records the arm FIRING on the EVAL grain (``seeded_sessions: 354``,
      ``injected_total_merged: 617/617 at cap10``), so the arm was never
      globally inert — on a product pool it could not seed at all.
      ⛔ That receipt is cited THREE WAYS or not at all — the same
      discipline ``tests/test_window_arm_baseline_10538.py`` PINS on
      ``window_arm_baseline``'s ``why`` field (it does not read this
      docstring; no test does, which is exactly why this line has to carry
      the rule rather than a pointer): its ``recall_all@5
      0.6761 → 0.8592`` is the session-diverse GUARD's net gain, while the
      INJECTION's own eviction costs ``reader_surface@5 0.9436 → 0.9289``
      and the guard COSTS ``evidence_recall@5 0.527 → 0.4706``. Quoting the
      gain alone — as an earlier draft of this docstring did — inverts the
      attribution this fix exists to keep straight and re-arms the arm
      #8713 refuted. Pre-change the RAW product search pool had no seed, and
      an ASK-lane pool only via ``annotate_ask_hits``'s re-attached snake id
      (the eval grain DID fire: 354 seeds above); a group whose key the merge
      does not expect is DROPPED, not tailed
      (see ``session_reinjection.source_session_chunk_pass``). The identity
      the READER already renders (``hit_session_id``) was dropped one layer
      below it;
    * else the hit's OWN ``id`` ⇒ ``idx:point:{id}``: two identity-less hits
      are two DISTINCT entities and must not share a bucket — ⚠️ except when
      they share an ``id``, in which case they DO share one (the bucket is
      per-ID, not per-hit; see :func:`_session_admission_key`'s divergence
      list, which keeps them apart by object identity). Before #3591
      both read ``idx:-1``, so the C5 per-session cap
      (``max_chunks_per_session``) was applied across ALL of them at once
      and unrelated content was dropped collectively — measured 5-in/3-out
      at ``cap=3`` and 2-in/1-out at ``cap=1``, on chunks whose content had
      nothing to do with each other;
    * a hit carrying none of the four (no ``id`` either) still maps to
      ``idx:-1``. That is the only bucket for which there is genuinely
      nothing to key on, and it is not reachable from a real pool hit
      (``seeded_sessions`` documents that pool hits always carry their id).

    Almost every ``idx:*`` key is a PHANTOM with respect to a graph
    session: it names no stored ``p.session_id``, so
    :func:`tortoise.session_reinjection.seeded_sessions` drops it and
    ``coverage_loop.coverage_gap`` excludes it from the window census — a
    hit with no session identity cannot seed a session fetch. ⛔ "Almost
    every" is load-bearing, not hedging: a stored session whose id is
    ITSELF spelled ``idx:N`` is writer-producible (``_SAFE_SESSION_TAG_RE``
    permits ``:``, and ``ids.session_id_refusal`` refuses only blank /
    non-``str`` ids and the RESERVED demo namespace of #8290 — ``idx:N`` is
    none of those), so its real session key can COLLIDE with an unrelated
    hit's ``lme_session_index`` bucket. That is the one shape
    ``_is_real_session_id`` exists to keep out of the splice
    (``tools/longmem_eval/retrieve.py``) and that
    :func:`_session_admission_key`'s divergence list names. #3591 made
    the phantom bucket PER-HIT; #10540 keeps the phantom property and stops
    hits from falling into it when they carry the wire identity — the key a
    hit used to get IS the defect, not the bucket it names.

    Precedence — why ``sessionId`` sits AFTER the index bucket (#10540):
    on that change every key an identified hit already had stayed
    BYTE-IDENTICAL — a hit carrying ``session_id`` kept that id, and a hit
    carrying ``lme_session_index`` kept its index bucket (the eval's pool hits
    carry BOTH, ``tools/longmem_eval/retrieve.py``, so a census measured
    before it — #8713's, which this arm must not disturb — could not move).
    The keys #10540 changed were exactly the PHANTOM ones — ``idx:point:{id}``,
    and the ``idx:-1`` bucket that a hit carrying no ``id`` fell to — which
    was the defect: a hit reached that branch only because it carried no
    identity in a spelling the function read.

    ⚠️ #11382 SUPERSEDES the "byte-identical" half of that paragraph, and
    does it on purpose: normalising BOTH legs moves THREE CLASSES of shape,
    and the first is a REAL identity, not a phantom. Every move measured
    pre-fix → post-fix is inside these three classes, and ⚠️ no COUNT is
    published on purpose — a count is a property of the probe's shape list,
    not of the rule (different natural shape lists give different totals), so
    the claim worth making is the classes, and each is pinned behaviourally —
    the padded and whitespace-only classes by
    ``test_one_session_id_resolves_to_one_key_whichever_spelling_11382``, and
    the non-``str`` class by ``test_wire_identity_never_moves_an_existing_key``
    (id-bearing: ``idx:point:e6`` in its fixture — ``idx:point:{id}`` in general)
    together with
    ``test_a_non_str_session_identity_is_discarded_not_keyed_11382`` (no id:
    ``idx:-1``). The shapes are:
    ``session_id='  s1  '`` ⇒ ``'  s1  '`` → ``'s1'`` (a padded-but-real id
    — #9599's shape — whose key moves because it is the defect: it could only
    ever half-match the graph's raw group key); ``session_id=5`` ⇒ ``5`` →
    the index / wire leg (then the per-hit leg: ``idx:point:p`` with an id,
    ``idx:-1`` without); ``session_id='   '`` ⇒ ``'   '`` → the same per-hit
    leg. The last two are the fail-closed direction
    :func:`_session_admission_key`'s divergence list records, and no in-repo
    pool carries either. Everything else — every #8713 census key included
    (snake + index, unpadded; product turns, whose identity is camel-only) —
    is byte-identical, because the strip is a NO-OP on a real product hit
    (the wire value was already sanitised at its producer) and on every eval
    id. The fully measured surface is the #11382 land description; this page
    states the one that decides measurements.

    ⛔ Neither leg is FILTERED, but BOTH are ``strip()``ped through ONE
    helper — :func:`normalize_session_key` — and (#11382) the two legs are
    normalised by the SAME rule on purpose. ⚠️ On a REAL product hit the
    strip is a no-op, because the wire value was already sanitised at its
    PRODUCER: ``sdk.tortoise_fts_query`` runs the resolved id through
    ``_safe_session_tag`` (strip + allowlist) before it lands on the hit, so
    an id outside the allowlist arrives as ``""`` and falls through to the
    per-hit bucket on the reader's and the pool's read alike. So the strip
    binds the HAND-BUILT shapes only: NEITHER annotator writes
    ``sessionId`` (``annotate_ask_hits`` and ``_annotate_hits`` both stamp
    the SNAKE key), so an annotated hit carrying the camel key got it from
    the sanitising fetch, where the strip is already a no-op.

    What the strip closes, stated exactly (#10540 + #11382): a
    whitespace-only value would otherwise key a session the reader calls
    UNKNOWN (``hit_session_id`` → ``""``) while the pool seeded it — it now
    falls through, i.e. it fails CLOSED. And a padded-but-REAL id must
    resolve to ONE key whichever spelling carries it: before #11382 the
    camel leg stripped and the snake leg did not, so ``{"session_id": "  s1
    "}`` and ``{"sessionId": "  s1  "}`` — one session, two spellings —
    keyed ``"  s1  "`` and ``"s1"``. The ALLOWLIST half is deliberately NOT
    applied here: folding the render sanitizer into the pool identity would
    silently move the key of every odd-shaped id on every lane at once — a
    backlog item, not a rider on this fix. There is no injection surface to
    close either way: this key is a DICT KEY and a comparison operand, never
    interpolated into Cypher and never rendered (the render and the wire go
    through ``hit_session_id``).

    ⛔ The REVERSE case — the fetch's group key — is CLOSED by #11382, and
    the earlier note here said it was not. Recorded because it is the
    measurement that decided the shape of this fix: the fetch groups by
    ``coalesce(p.session_id, s.id)``, the RAW stored spelling, so while only
    the SEED key was stripped a stored id carrying surrounding whitespace
    had a group key the seed key could never equal — the seed was spent and
    its group DROPPED (groups are built over ``seed_order``:
    ``session_reinjection.reinjection_merge_order``), i.e. the one-sided
    strip CAUSED that drop instead of preventing it. So #11382 applies the
    normalisation to BOTH sides rather than tightening one: the fetch
    normalises the group key through this same helper, and the splice lookup
    that joins a group back to its base hits does too. The comparison is now
    one function applied to every side of it, which is the only shape in
    which the keys cannot drift. ⚠️ What this does NOT settle, untouched: the
    STORED spelling, and therefore whether two nodes (``s1`` and ``  s1  ``)
    can both exist. That is an OPEN OWNER QUESTION recorded on the CLOSED
    #9599 — ``ids.py`` is its home — not a decision this key makes.
    This key maps both to one identity; it does not merge or
    reject what the write door accepted.

    Pinned by ``tests/test_session_reinjection_rules.py::test_session_key_
    matches_the_historical_bucket_key`` (the three historical cases, all
    unchanged), ``::test_identity_less_hits_get_a_per_hit_bucket_3591``
    (the #3591 case),
    ``::test_wire_session_identity_keys_the_pool_and_seeds_the_session``
    (the #10540 case) and
    ``::test_one_session_id_resolves_to_one_key_whichever_spelling_11382``
    (the #11382 case — both spellings, padded and not, ONE key)."""
    session_id = normalize_session_key(hit.get("session_id"))
    if session_id:
        return session_id
    index = hit.get("lme_session_index")
    if index is not None:
        return f"idx:{index}"
    wire_id = normalize_session_key(hit.get("sessionId"))
    if wire_id:
        return wire_id
    point_id = hit.get("id")
    if point_id:
        return f"idx:point:{point_id}"
    return "idx:-1"


def ask_session_key(hit: dict) -> str:
    """The ASK lane's ``dedup_pool`` bucket key (#1987 P2-20, #4155) — the
    single source ``ask_lane`` passes to :func:`dedup_pool` and
    :func:`_pkg_session` uses for the packaging slice (they cannot drift).

    Precedence — the identity the point fetch ALREADY populates first:

      1. ``session_id`` — the snake key ``annotate_ask_hits``'s ``:Event``
         join attaches (the only identity source #4106 may add);
      2. ``sessionId`` — the camel spelling ``SearchResult.to_dict()``
         emits, which the point fetch populates from the Point's own
         ``sessionId`` prop, else the ``:Session`` ``CONTAINS`` edge id.
         #4155: reading only the snake key sent every captured-transcript
         chunk with no snake ``session_id`` into the ONE global ``idx:-1``
         bucket, so ``dedup_pool``'s per-session cap applied GLOBALLY (8
         chunks over 2 sessions → 3 survivors instead of 3 each);
      3. ``session_date`` — the annotated Event/session date. A COARSER,
         DAY-granularity identity: sessions sharing one date still share a
         bucket. Deliberate — the date is a fallback for a hit the fetch
         could not name, never a substitute for the name;
      4. ``idx:{lme_session_index}`` — the eval lane's index bucket; key
         absent ⇒ the single identity-less bucket ``idx:-1``.

    ⚠️ That last leg is a DELIBERATE residual here, and it is NOT the gap
    #3591 closed: #3591 fixed ``session_key_of``'s collapse with a per-hit
    ``idx:point:{id}`` bucket, while THIS key keeps its own identity-less
    bucket on purpose — it is the CONTROL that
    ``tests/test_ask_sdk.py::test_date_leg_never_narrows_the_chunk_pool``
    (#4106, re-measured after #4155) measures the date leg against, so it
    moves only together with that measurement, never with a change to the
    default key.

    Distinct IDENTIFIED sessions never share a bucket.
    """
    return (hit.get("session_id")
            or hit.get("sessionId")
            or hit.get("session_date")
            or f"idx:{hit.get('lme_session_index', -1)}")


def is_raw_chunk(h: dict) -> bool:
    """True for a raw verbatim chunk (pointKind ``session-transcript``).
    Points of every other kind (extracted statements, episodic turn points)
    are the compact epistemic surface (D3 #1540: never chunk-capped)."""
    return h.get("point_kind") == SESSION_TRANSCRIPT_KIND


def dedup_pool(annotated: list[dict], *,
               max_chunks_per_session: int,
               session_key: Callable[[dict], str] | None = None) -> list[dict]:
    """Per-session chunk cap (rank order): at most ``max_chunks_per_session``
    raw chunks per session survive in the pool (E2E-1 #1540). Bucket key =
    :func:`session_key_of` (``session_id``, else the ``lme_session_index``
    bucket, else the camel ``sessionId`` the product's point fetch emits —
    #10540 — else — #3591 — a PER-HIT bucket for a hit with no session
    identity at all) —
    distinct sessions never share a bucket, and neither do two distinct
    identity-less hits — ⚠️ unless they share an ``id``: the ``idx:point:{id}``
    bucket is per-ID, so equal ids DO collide there and the cap binds across
    them (see :func:`session_key_of`). The other shared bucket is ``idx:-1``,
    for a hit with nothing at all to key on (see :func:`session_key_of`).
    ``idx:point:`` keys are per-ID, so the cap does NOT bind across the
    identity-less population that has distinct ids: the pool-wide budget is
    what bounds it.
    ⚠️ #10540: a raw chunk carrying ONLY the camel ``sessionId`` would now be
    grouped by its real session instead of getting a per-hit phantom bucket,
    so this cap would BIND there. No in-repo producer reaches that shape —
    ``is_raw_chunk`` requires ``point_kind == "session-transcript"``, which
    only the eval ingest writes, and it stamps ``session_id`` AND
    ``lme_session_index`` (both outrank the camel leg) — so this is the shape
    of the delta, not a live drop today. It is stated because a hand-built or
    third-party chunk pool could reach it, and a future reader of this cap
    should not have to re-derive it.
    Points/turn points are never capped (compact epistemic surface, D3).

    ``session_key`` (#1987 Task 4, P2-20): optional per-hit key extractor.
    Default None = the pool's own bucket key (:func:`session_key_of`:
    ``session_id`` / ``lme`` index / camel ``sessionId`` / per-hit). The
    ASK lane passes :func:`ask_session_key` — the UNIQUE session identifier
    (``session_id``, else the camel ``sessionId`` the point fetch populates,
    else the annotated ``session_date``) — so distinct IDENTIFIED sessions
    never share a bucket. Hits carrying NEITHER id spelling but sharing an
    annotated ``session_date`` still cap together: the date is a COARSER,
    day-granularity fallback, never a substitute for the name. Requiring the
    camel key is the #4155 fix — the snake ``session_id`` is usually ABSENT on
    these hits, so before it the extractor fell through to that date (and to
    ``idx:-1`` when the date was absent too), collapsing nearly the whole pool
    into one bucket and applying the per-session cap to everything at once.
    """
    if max_chunks_per_session < 1:
        raise ValueError("max_chunks_per_session must be >= 1, got "
                         f"{max_chunks_per_session!r}")
    _key = session_key if session_key is not None else session_key_of
    seen: dict[str, int] = {}
    pool: list[dict] = []
    for h in annotated:
        if is_raw_chunk(h):
            key = _key(h)
            if seen.get(key, 0) >= max_chunks_per_session:
                continue
            seen[key] = seen.get(key, 0) + 1
        pool.append(h)
    return pool


def guard_and_recap_pool(
        items: list[dict], *,
        guard: bool = True,
        session_key: Callable[[dict], str] | None = None,
        window: int = DEFAULT_POOL_GUARD_WINDOW,
        per_session_cap: int = DEFAULT_POOL_SESSION_CAP,
        floor_term: bool = False,
        max_chunks_per_session: int) -> list[dict]:
    """The shared merge discipline (C3-1 #2567 / C4 #2517): optional
    session-diverse window guard THEN the C5 per-session raw-chunk re-cap,
    in that order, over one contract.

    ``guard=True`` (the default, and every C3-1 call) applies
    ``coverage_loop.session_diverse_order`` — no session may hold more
    than ``per_session_cap`` of the ``window`` ranks — then
    :func:`dedup_pool`. ``guard=False`` skips ONLY the reorder and still
    re-caps through :func:`dedup_pool` — the C4 ablation isolates the
    guard without a second recap entry point (the guard→re-cap ordering
    lives here exactly once). Additive: reordering never drops an item;
    the re-cap may drop raw chunks beyond the per-session cap.

    ``floor_term`` (#2513) passes through to the guard's missing LOWER
    bound: an unrepresented session may take a slot back from a session
    holding more than one, so a session ranked past the window can still
    be admitted. OFF by default — it is default-preserving, and arming it
    changes the graded top-k, so it awaits the sealed A/B measurement
    (see ``coverage_loop.session_diverse_order`` for the measured density
    cost, which this does NOT avoid).
    """
    if guard:
        items = session_diverse_order(
            items, window=window, per_session_cap=per_session_cap,
            session_key=session_key, floor_term=floor_term)
    return dedup_pool(items, max_chunks_per_session=max_chunks_per_session,
                      session_key=session_key)


def estimate_tokens(text: str) -> int:
    """Rough LLM token estimate for a rendered context (whitespace tokens +
    10% markup allowance). ``assemble_context``'s budget accounting uses the
    identical per-block words, so ``estimate_tokens(render_context(...))``
    equals the assembly's ``context_tokens`` exactly (no per-block int
    drift — the alignment invariant, R1 #1540) **for a DEFAULT caller**,
    which is what the eval lane re-exporting ``assemble_context`` is. The
    ASK lane opts in to ``nonascii_token_surcharge`` (#4105) and its matching
    estimator is ``estimate_tokens_ask``; a caller that opts in must use that
    one, not this one."""
    return int(len(text.split()) * 1.1)


_NON_WHITESPACE_RUN = re.compile(r"\S+")

#: #1987 Task 6 (P2-1): the ask lane's conservative token estimate for
#: NON-whitespace-delimited runs (CJK/emoji) — ~0.6-0.7 token/char,
#: OVER-estimated versus the DeepSeek rate the meter cites, so the meter can
#: never under-count and the per-query cost stays honestly bounded.
_ASK_CJK_TOKENS_PER_CHAR = 0.65

#: Emoji/other-symbol runs tokenize at ~1.5-2+ tokens per codepoint (ZWJ
#: sequences are the extreme — a 7-codepoint family emoji charges ~7-15
#: tokens). A dedicated per-codepoint floor keeps the estimate conservative
#: (the meter must never under-count).
_ASK_SYMBOL_TOKENS_PER_CHAR = 2.0


def _run_has_symbol(run: str) -> bool:
    """True when a non-whitespace run contains a Unicode Symbol character
    (categories So/Sk — emoji, dingbats, modifier symbols) that tokenizers
    charge per-codepoint (never a single whitespace-token run)."""
    import unicodedata
    return any(unicodedata.category(ch) in ("So", "Sk") for ch in run)


def estimate_tokens_ask(text: str) -> int:
    """The ask lane's conservative token estimator (#1987 Task 6, P2-1).

    The historical ``estimate_tokens`` is whitespace-based
    (``int(len(text.split()) * 1.1)``) and under-counts unspaced CJK/emoji
    runs to ~0 words. The ask lane uses this conservative per-char
    multiplier for non-whitespace-delimited runs — pinned at ~0.6-0.7
    token/char (OVER-estimated versus the DeepSeek rate, so the meter can
    never under-count). ``assemble_context`` charges this same surcharge in
    its token accounting (:func:`_ask_token_surcharge`, #4105), so the
    resolved TOKEN cap bounds ``context_tokens`` on CJK/emoji pools too —
    the resolved byte ceiling (128 000 bytes by default, DERIVED from the
    16 000-token cap) is a UTF-8 backstop, not the enforcement point.

    This is a conservative ESTIMATE, never an exact bill; it is the source
    of the response field ``context_tokens`` (the RENDERED-CONTEXT tokens
    only) and the metering input ``input_tokens``.
    """
    if not text:
        return 0
    # whitespace-delimited words: the standard estimate + markup (identical
    # to ``estimate_tokens`` for plain whitespace text)
    base = int(len(text.split()) * 1.1)
    surcharge = 0
    for run in _NON_WHITESPACE_RUN.findall(text):
        if not any(ord(ch) > 127 for ch in run):
            continue  # pure-ASCII runs (normal words) keep the base estimate
        # A NON-ASCII run (any length — threshold 1 so short CJK/emoji runs
        # are covered) is charged a conservative per-char rate; symbol/emoji
        # runs use the higher per-codepoint floor. The run already counted as
        # one whitespace token in ``base``, so the surcharge is the per-char
        # overage beyond that.
        per_char = (_ASK_SYMBOL_TOKENS_PER_CHAR if _run_has_symbol(run)
                    else _ASK_CJK_TOKENS_PER_CHAR)
        char_est = max(1, int(len(run) * per_char))
        surcharge += max(0, char_est - 1)
    return base + surcharge


def _ask_token_surcharge(text: str) -> int:
    """The part of ``estimate_tokens_ask(text)`` the whitespace-word budget
    does NOT already charge — 0 for pure-ASCII text (#4105).

    ``assemble_context``'s token budget is whitespace-word based
    (``len(block.split()) * 1.1``), so it is blind to unspaced CJK/emoji runs
    and a non-ASCII pool could overrun the resolved token cap while the drop
    census stayed silent. Charging this surcharge in the same accounting
    makes the TOKEN cap the real bound on every script; the byte cap stays a
    cheap UTF-8 backstop. Identical to the old arithmetic on ASCII text, so
    ASCII-only callers (and the frozen transcripts) are byte-for-byte
    unchanged.
    """
    if not text:
        return 0
    return max(0, estimate_tokens_ask(text) - int(len(text.split()) * 1.1))


_ROLE_PREFIX = re.compile(r"^\[(user|assistant|system|tool|unknown)\]\s+",
                             re.IGNORECASE)


def _epoch_utc_day(value: float) -> str | None:
    """The UTC calendar day of an epoch-SECONDS bound, or ``None``.

    #9741's display half. The unit is SECONDS, unconditionally — the one
    ``search_engine._created_sort_key`` orders a NUMBER by and the one
    ``validity``'s write vocabulary names (see
    :data:`_EPOCH_AUTHORED_SECONDS_SPAN`). A number outside the authored span is
    not reinterpreted as some other unit: doing so would state a date the
    ordering measure contradicts, which is the divergence this replaced.

    The day is a UTC day on purpose: the same rule ``assembly._norm_date`` and
    every product day-stamp follow (a machine-local day would make the reader's
    stated date depend on the host). ``None`` (never a fabricated date) when the
    value does not name an authored instant — outside the span, not finite, or
    too large for ``float()`` at all (``10**400``, the same shape
    ``validity._names_an_instant`` short-circuits to avoid an ``OverflowError``
    out of a read path). The caller counts every ``None``.
    """
    try:
        seconds = float(value)
    except (OverflowError, ValueError):
        return None
    if not math.isfinite(seconds):
        return None
    low, high = _EPOCH_AUTHORED_SECONDS_SPAN
    if not low <= seconds <= high:
        return None
    try:
        return datetime.fromtimestamp(seconds, tz=UTC).strftime("%Y-%m-%d")
    except (OverflowError, OSError, ValueError):
        return None


_DASHED_DAY_PREFIX = re.compile(r"\d{4}-\d{2}-\d{2}")


def _resolver_day(text: str) -> str | None:
    """The day a non-ISO spelling STATES, via the ONE shared grammar (#11646).

    The fallback behind :func:`_stated_iso_day`, never ahead of it: that helper
    owns the ISO family and its explicit UTC-truncation rule, while this one
    covers the shapes the ingest producer writes (``2023/05/20 (Sat) 02:21``)
    and the compact / ISO-week spellings. Same truncation rule — an
    offset-bearing value truncates in UTC — so one stored instant cannot state
    two days because of how it was written (#9741 review P2). Never raises;
    ``None`` means the text names no day and the caller keeps it whole.
    """
    try:
        day = _calendar_resolver_day(text, utc_truncate=True)
    except (TypeError, ValueError, OverflowError, OSError):  # never a read-path fault
        return None
    return None if day is None else day.isoformat()


def _stated_iso_day(text: str) -> str | None:
    """The calendar day an ISO text STATES, or ``None`` when it names none.

    #9741 review P3-1. ``_display_bound`` cut every stored string at position
    10, which is a day-truncation only for the DASHED profile: the write
    boundary accepts any caller ``validFrom`` (``create_point`` — narrowing it
    is #9244's owner decision) and the ordering measure reads ISO 8601 BASIC
    form too (``search_engine._created_sort_key`` → ``datetime.fromisoformat``,
    which since 3.11 accepts ``20191204`` as well as ``2019-12-04``). So
    ``"20240101T1200"`` is a legal, ORDERABLE bound that the slice turned into
    ``"20240101T1"`` — a truncated fragment the reader would take for a
    calendar day. RFC 3339 §5.6 makes the separators MANDATORY, but only for
    its own profile: it is a subset of ISO 8601 *extended* form, while the
    measure this repo ORDERS by accepts more than it. The day is therefore read
    from the string, never sliced out of it by position.

    The rule for a value that carries an OFFSET is :func:`_epoch_utc_day`'s and
    ``assembly._norm_date``'s — truncate in UTC, NEVER the machine-local zone
    (a host-dependent day-boundary would make the reader's date depend on which
    box rendered it). A NAIVE value keeps the day it itself states, which is
    the same helper's rule for a zone-less input, and needs no zone at all:
    ``20240101T1200`` states the first of January wherever it is read.

    ⚠️ That rule is applied to EVERY spelling, which is why
    :func:`_display_bound` hands a DASHED value here too (#9741 review P2).
    An offset-bearing timestamp denotes ONE instant (RFC 3339 §1: "Date and
    time expressions indicate an instant in time"), so it has no calendar day
    of its own — a day for it can only be chosen against some zone, and this
    module chooses UTC. Slicing the dashed spelling at position 10 instead
    would let one stored instant state two days depending on how the writer
    spelled it: ``20240101T020000+0500`` and ``2024-01-01T02:00:00+05:00`` are
    the same moment, and both state ``2023-12-31``.

    Never raises — a read path must not acquire a failure mode from stored
    data: unparseable text, a non-``str`` shape and an unrepresentable value
    all return ``None`` (the caller then keeps the stored text).
    """
    try:
        parsed = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is not None:
        try:
            parsed = parsed.astimezone(UTC)
        except (OverflowError, OSError, ValueError):
            return None
    return parsed.strftime("%Y-%m-%d")


def _display_bound(value: object, field: str, hit: dict) -> str:
    """ONE stored window bound → the calendar day the reader states, or ``""``.

    #9741: the boundary normaliser for every bound ``_validity_marker``
    interpolates (``valid_from`` / ``valid_to`` / ``expired_at``), so a fix for
    one call site cannot leave the others raising on the same shape. It accepts
    the shapes the WRITE boundary legitimately stores:

      * ``None`` / blank → ``""`` (an absent bound; the marker's own arms decide
        what an open window renders as);
      * ISO text → trimmed and stated as a CALENDAR DAY (the reader-context
        rule: no full timestamps in reader text). The day is read from the
        string's own spelling, never sliced out of it by POSITION: a bound
        that spells an instant — ISO 8601 basic (``20240101T1200``) or dashed
        (``2026-06-10T09:30:00Z``) — is parsed for its day
        (:func:`_stated_iso_day`), so an offset-bearing value truncates in UTC
        whichever spelling it uses. The blind ten-character slice this
        replaced produced ``20240101T1`` for the basic form — a truncated
        fragment presented as a calendar day (#9741 review P3-1). Only text
        that names no instant at all falls back to its spelling: a dashed
        ``YYYY-MM-DD…`` prefix is its own day (``2026-06-10Tgarbage`` →
        ``2026-06-10``, byte-identical to the pre-#9741 render), and anything
        else is returned as stored;
      * a NUMBER → the UTC calendar day of that epoch in SECONDS, and only
        inside the authored span (:data:`_EPOCH_AUTHORED_SECONDS_SPAN`).

    Anything else (a mapping, a list, a number outside the authored span) is a
    value the marker cannot honestly date. It is SKIPPED — the hit loses that
    clause and the read completes — with a ``warning`` naming the point id, the
    field and the value, because a skip the caller cannot observe is the
    silent-loss defect this file's annotation history is made of. It is
    deliberately NOT coerced to ``""`` and forgotten: "unreadable" and "absent"
    must stay distinguishable — absent never counts, and :func:`_bound_present`
    is the per-hit predicate that keeps them apart for THIS hit (a process
    counter cannot, see the #9741 review P2 note there).

    ⛔ This function does NOT touch ``BOUND_RENDER_OUTCOMES`` (#9741 review
    P2-3): it is called once per FIELD, so a hit carrying ``valid_from = nan``
    AND ``valid_to = nan`` would add 2 — a census of defective bound fields,
    while ``stats["bound_render_outcomes"]`` promises HITS. The increment is
    :func:`_validity_marker`'s, once per hit, because a hit is the unit the
    caller acts on and the sibling key ``marker_failed`` is already per-hit
    (the census must measure one quantity, or its number means two things).
    The per-FIELD detail is not lost: it is the ``warning`` below.

    It never raises: a render path that raises on stored data is the poison pill
    this issue is about.
    """
    if value is None:
        return ""
    if isinstance(value, str):
        text = value.strip()
        if len(text) <= 10:
            return text
        if _DASHED_DAY_PREFIX.match(text):
            # The RFC 3339 extended profile spells its day in the first ten
            # characters, and that IS the fallback when the text names no
            # instant (``2026-06-10Tgarbage`` → ``2026-06-10``, byte-identical
            # to the pre-#9741 slice). But a dashed value that DOES name an
            # instant is read like every other spelling, not cut by position:
            # an offset-bearing value truncates in UTC, so one stored instant
            # cannot state two days because of how it was written (#9741
            # review P2). ``2024-06-01T12:00:00Z`` is unchanged by this.
            day = _stated_iso_day(text)
            return day if day is not None else text[:10]
        # Any other spelling of a day (ISO basic, or the ingest producer's
        # ``2023/05/20 (Sat) 02:21``) is read, not cut (#9741 review P3-1);
        # text that names no day survives whole rather than as a fragment.
        # ⛔ The producer's shape is READER TEXT, not a timestamp: ``validFrom``
        # is written in it by ``tools/longmem_eval/ingest_v2.py``, and once
        # #11646 made such a bound ORDERABLE the whole string began rendering as
        # ``[valid since 2023/05/20 (Sat) 02:21]`` beside ``precision='day'`` —
        # this module's contract is that no full timestamp reaches the reader
        # context (cycle 5, finding 2). So the day comes from the shared
        # resolver, with ``_stated_iso_day``'s UTC-truncation rule, which owns
        # the offset case and stays first.
        day = _stated_iso_day(text) or _resolver_day(text)
        return day if day is not None else text
    if isinstance(value, (int, float)):
        day = _epoch_utc_day(value)
        if day is not None:
            return day
    _log.warning(
        "validity marker skipped an unreadable %s on point %r: %r (%s) — "
        "rendered without that clause",
        field, hit.get("id"), value, type(value).__name__,
    )
    return ""


def _bound_present(value: object) -> bool:
    """True when the hit STORED a bound here — absent ≠ unreadable (#9741 P2).

    ``_display_bound`` returns ``""`` for both an ABSENT bound and an
    UNREADABLE one, which was fine while the only question asked of it was
    "what day do I print?". The marker asked a second question — "does this hit
    have a start at all?" — by testing the DISPLAY string for truthiness, so an
    unreadable start took the no-start arm and silently discarded a READABLE
    ``valid_to``/``expired_at`` beside it:

        {"valid_from": nan, "valid_to": "2025-01-01"}  ->  ""   (nothing)
        {"valid_from": "TBD", "valid_to": "2025-01-01"} ->  "[valid → 2025-01-01]"

    Both stored a start that names no instant; the reader was told two
    different things about the same data. This is the predicate that keeps
    them one answer, and it is deliberately a SEPARATE question from the
    display text: the marker's start clause, the ``vfd`` orderability gate and
    the ``BOUND_RENDER_OUTCOMES`` counter each need a different one of the
    three facts (present / readable / orderable), and collapsing them onto one
    return value is what produced the asymmetry.

    A blank STRING is absent (the ``""`` the write path stores for "no
    bound"), not unreadable — matching ``_display_bound``, which also treats
    it as absent and does not count it.
    """
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    return True


def _validity_marker(h: dict) -> str:
    """Validity-window marker text for one hit (E6 #1538, D7).

    Extends the #1367 supersession markers with the promoted window fields:
      - live hit with ``valid_from`` → ``[valid since <from>]``
      - superseded hit → ``[valid <from> → <to>]``; with ``expired_at`` →
        ``[valid <from> → <to>; expired <tx-date>]``
      - an END-ONLY window — an end and NO start, which is exactly what
        ``invalidate_point`` writes on a claim created without a window — →
        ``[valid → <to>]``; with ``expired_at`` →
        ``[valid → <to>; expired <tx-date>]`` (#8067). This is NOT new
        vocabulary: it is the window a PRESENT-but-unorderable start already
        renders (``[valid → 2026-06-12]``, #9730), because an ABSENT start and
        an unnameable one are the same reader-facing fact — no start to state.
        Nothing is fabricated: no start clause, and in particular no ``since``,
        is asserted. Before #8067 the whole window block was gated on a STORED
        start, so this shape rendered the supersession marker and NO window at
        all — the reader was told the claim was superseded but not WHEN it
        stopped being true, though the graph records the instant.
      - an ENDED-but-un-datable window (``end_state == 'unknown'``) →
        ``[valid since <from>; end unknown]`` (with ``expired_at`` →
        ``…; expired <tx-date>; end unknown``). #2350: the marker is
        interpolated into the reader evidence, so ``[valid since <from>]``
        asserts the claim is STILL TRUE — rendering an un-datable end that
        way would fabricate coverage, the exact hazard the 3-state end
        exists to prevent. #9202 gives ``END_UNKNOWN`` TWO spellings — the
        DECLARED ``validToPrecision='unknown'`` with no ``validTo``, and a
        STORED ``validTo`` that names no instant (``"TBD"`` /
        ``"2026-02-30"``) — and BOTH render this one form: a bound the state
        calls un-datable is never interpolated as if it were a date
        (``[valid 2024-01-01 → TBD]``, the #9741 residual). The state is
        CONSUMED, never re-decided here — see :func:`_end_state_is_unknown`.
        The THIRD end-bearing field joins them (#9741 review P2-1): a stored
        ``expired_at`` this renderer cannot STATE — a mapping, a list, a number
        outside the authored span, i.e. the shapes ``_display_bound`` SKIPS
        (``not ex``) — with no ``valid_to`` stating the end, renders the same
        ``… ; end unknown`` form. The expiry stamp is an ASSERTED end, and the
        authority for that reading is the #9202 owner ruling
        (``validity.py:35-42``) plus ``END_UNKNOWN``'s own definition — "the
        window ENDED, but at a time we cannot pin" (``validity.py:23``) — so
        an expiry this renderer cannot STATE can never render as "still true".
        ⚠️ "STATE" is narrower than "date" here, and the difference IS the
        residual below: a stored STRING always yields display text — verbatim
        for text that names no day, its parsed ``YYYY-MM-DD`` for a day it
        does spell, the first ten characters for a dashed prefix — so a
        STRING never reaches this arm, however un-datable the text it produces.
        The shapes above are the ones that produced NO text at all.
        ⚠️ ``time_aware.is_stale_entry`` answers a DIFFERENT question (which
        version ranks first) and is corroboration ONLY for the spellings
        ``validity.end_state`` calls ``END_UNKNOWN``; for an un-pinnable
        NUMBER it disagrees, because ``_names_an_instant`` short-circuits
        every number to ``END_KNOWN`` (``validity.py:203-207``) and the
        numeric keys order them PAST the question date instead of failing to
        order — ``nan`` is the only genuinely unordered one (``inf`` and an
        out-of-span number both order, to roughly year 55 000) — so
        ``nan``/``inf`` still rank as current (measured; root **#10478**). It
        cannot be cited as the reason this arm is right — the ruling is.
        It is gated on ``not valid_to``: a STATABLE end owns the window's end
        and is never relabelled by an unstatable expiry beside it. And it
        reaches only what ``_display_bound`` SKIPS — the expiry that produced
        NO text, so ``not ex`` fires. ⛔ It does NOT cover a present
        ``expired_at`` that DID produce text: because a stored STRING always
        comes back with display text, ``expired_at="TBD"`` and
        ``expired_at="2026-01-02"``
        behave ALIKE — both reach the ``else`` arm below, which states
        ``[valid…]`` (the open reading) with the expiry clause DROPPED and NOT
        counted. That is the recorded #9741 residual: pre-existing on
        ``main``, unchanged here and out of scope. It is stated for BOTH
        spellings on purpose, because the un-datable one is not the boundary
        of it, and the DATABLE spelling is the sharper loss — the column the
        reader would most trust is the one stated least.
      - undated hits → NO validity marker (byte-identical rendering)
      - a PRESENT but UNORDERABLE start (``valid_from="TBD"`` /
        ``"not-a-date"``) → the start clause is OMITTED, never interpolated
        (#9730): ``[valid]`` / ``[valid; end unknown]`` / ``[valid → <to>]``.
        #9741 review P2: a PRESENT but UNREADABLE start (a mapping, a list,
        ``nan``, a number outside the authored span) renders the SAME forms,
        because it is the same fact — a bound was stored and it names no
        instant. It used to fall through the no-start arm and take a READABLE
        ``valid_to`` with it; the arm is now gated on :func:`_bound_present`
        (was a bound stored?) rather than on the display string (did it
        produce text?), so the two spellings of one stored fact cannot state
        two different windows. That gate delivers the ``valid_to`` reading and
        the END_UNKNOWN reading; it does NOT deliver a readable ``expired_at``
        arriving with no statable ``valid_to`` — that shape is the residual
        above, stated once and not claimed away here.
        Under the #6140 owner ruling such a bound names no instant, i.e. no
        start was recorded — which is exactly why
        ``validity.effective_precision`` reports no precision for it
        (#9201/#9244) — so ``[valid since TBD]`` asserted a bound the data
        denies.
    ISO date strings (YYYY-MM-DD — the dataset/``when`` normalization): no
    full timestamps in the reader context; timestamps stay on the graph
    properties. A stored NUMBER is a legal bound too (#9741) — it is read as an
    epoch in SECONDS within the authored span, and rendered as its UTC
    calendar day, through the same :func:`_display_bound` normaliser every bound
    here goes through. A number OUTSIDE that span is unreadable here (skipped
    and counted), never re-read as another unit: the ordering measure every
    temporal query uses reads a NUMBER as seconds, so a millis reading here
    would state a date the query engine denies. The supersession markers
    (SUPERSEDED BY / SUPERSEDES) are
    unchanged and render first."""
    marks: list[str] = []
    # #9741 review P2: the marker is ALSO called from ``_has_claim_text`` on the
    # ask path (``assemble_context``) with NO per-hit guard, so a wrong-TYPE
    # field here denied the whole read through a second door. A bound reached
    # ``_display_bound``; the SUPERSESSION fields are the same class of stored,
    # unvalidated data, so they are read defensively too and the marker's own
    # contract becomes "never raises" rather than "callers catch it".
    sb = h.get("superseded_by")
    sb = sb if isinstance(sb, dict) else {}
    snippet = (sb.get("content_snippet") or "").strip() \
        if isinstance(sb.get("content_snippet") or "", str) else ""
    if snippet:
        marks.append(f"[SUPERSEDED BY: {snippet}]")
    supersedes = h.get("supersedes")
    supersedes = supersedes if isinstance(supersedes, list) else []
    snips = [s["content_snippet"].strip() for s in supersedes
             if isinstance(s, dict)
             and isinstance(s.get("content_snippet"), str)
             and s["content_snippet"].strip()]
    if snips:
        marks.append("[SUPERSEDES: " + " ; ".join(snips) + "]")
    # ``vf`` is the DISPLAY form (trimmed); the ORDERABILITY gate below runs on
    # ``raw_vf``, the stored value — the same one ``validity.effective_precision``
    # resolves the precision beside this marker from. Gating on the trimmed
    # copy made the two disagree for a padded date (``"2024-06-01 "`` read as a
    # start here, "no start recorded" beside it), which is the cross-surface
    # drift ``window_read_fields`` passes the bounds RAW to prevent.
    # #9741: the three bounds are read through ONE boundary normaliser. An
    # unconditional ``.strip()`` on the stored value assumed the TYPE the data
    # is allowed not to have: ``valid_from`` is legally a NUMBER (epoch —
    # ``validity.effective_precision`` short-circuits numerics to ``"day"``
    # for exactly that reason, and ``create_point`` accepts it), and
    # ``'int' object has no attribute 'strip'`` aborted rendering for EVERY hit
    # in the result set. ``_display_bound`` accepts ISO text and a numeric
    # epoch in SECONDS within the authored span, and returns the calendar day
    # the reader states; anything it cannot read — including a number OUTSIDE
    # that span, which is never re-read as millis — is SKIPPED and the value
    # named in a ``warning``: never raised, never rendered as an absent bound's
    # silence. (#9741 review P3-2: this comment said "seconds or millis", the
    # behaviour of a superseded round the same PR removed, standing above the
    # code that removes it.)
    raw_vf = h.get("valid_from")
    vf = _display_bound(raw_vf, "valid_from", h)
    raw_vt = h.get("valid_to")
    vt = _display_bound(raw_vt, "valid_to", h)
    raw_ex = h.get("expired_at")
    ex = _display_bound(raw_ex, "expired_at", h)
    # #9741 review P2-3: ONE increment per HIT, not per bound field. The
    # normaliser above runs once per field, so counting there made a hit with
    # ``valid_from = nan`` AND ``valid_to = nan`` add 2 — while
    # ``stats["bound_render_outcomes"]`` promises the caller hits, and the
    # sibling key ``marker_failed`` is already at most 1 per hit. Two quantities
    # under one census is a number that means neither (Prometheus' naming rule:
    # a metric MUST refer to a single quantity). The per-FIELD detail survives
    # in ``_display_bound``'s ``warning``; this is the operator's count.
    #
    # #9741 review P3-3 — WHICH hits. The increment sits at the marker BUILD,
    # so it counts the hits the admission scan examined far enough to annotate
    # (one build per hit, cached), NOT the hits that survived the item/token/
    # byte caps. A hit whose block is priced out and dropped is therefore still
    # counted — that is the unit, and it is a DATA census: the bound in the
    # graph is unreadable whether or not this call had room for the hit.
    # ``assemble_context``'s ``stats`` docstring names the same quantity, and
    # ``items_selected`` / ``dropped_by_*`` are what say which hits reached the
    # reader.
    if any(_bound_present(raw) and not shown for raw, shown
           in ((raw_vf, vf), (raw_vt, vt), (raw_ex, ex))):
        BOUND_RENDER_OUTCOMES["unreadable_bound"] += 1
    # ⛔ The SAME distinction, one field over: an END that was STORED but could
    # not be stated is not an ABSENT end. ``_bound_present`` already keeps them
    # apart for a start; without it here the unreadable end falls through to the
    # open arm below and the reader is told ``[valid since <from>]`` — "still
    # true" — which is the fabricated-coverage hazard #2350's 3-state end exists
    # to prevent (the #9202 owner ruling: an end column carrying a value is an
    # ASSERTED end, so its un-datable spelling is END_UNKNOWN, never END_OPEN).
    # It renders that vocabulary's own END_UNKNOWN form, the same one a
    # ``"TBD"`` end renders — no new spelling, and nothing asserted about the
    # instant. This is the residual ``validity.end_state`` does not model: it
    # short-circuits EVERY numeric to ``known`` (``_names_an_instant``), and the
    # home for that question stays ``validity``, not this renderer.
    # (Same class as #9741 review P2's start/end asymmetry, found in the same
    # read of the same arm — a PRESENT unstatable bound must never be relabelled
    # as the absence of one.)
    #
    # ⛔ ALL THREE bound fields are in this arm, not two (#9741 review P2-1).
    # ``expired_at`` was left out, so a record whose ONLY asserted end is the
    # expiry stamp fell through to the open arm whenever that stamp could not
    # be dated — ``{valid_from: "2024-06-01", expired_at: [...]}`` rendered
    # ``[valid since 2024-06-01]``, "still true", for a window whose one end
    # column HOLDS A VALUE. The #9202 owner ruling settles that: an end column
    # carrying a value is an ASSERTED end, so its un-datable spelling is
    # ``END_UNKNOWN`` and never ``END_OPEN`` (``validity.py:35-42``; the state
    # is defined as "the window ENDED, but at a time we cannot pin",
    # ``validity.py:23``). One stored fact, one answer, on the surface that
    # states it to a reader. The citation for it is that RULING — ⚠️ not
    # ``time_aware.is_stale_entry``, which answers the RANKING question and
    # agrees only on the shapes ``validity.end_state`` calls ``END_UNKNOWN``:
    # on an un-pinnable NUMBER it reads "still current" instead (numeric
    # short-circuit at ``validity.py:203-207``; measured, root **#10478**), so
    # it is neither evidence for nor against this rendering. The census above
    # already saw the bound, which made the wrong reading sharper rather than
    # smaller.
    #
    # Gated on ``not vt``: a STATABLE ``valid_to`` owns the window's end and is
    # never relabelled by an unstatable expiry riding beside it as a
    # decoration. Only when nothing else states an end does the expiry's own
    # unreadability decide the reading.
    #
    # This cannot be delegated to ``_end_state_is_unknown``: on the wire
    # ``end_state`` is resolved from ``valid_to`` ONLY
    # (``sdk._resolve_end_state(valid_to, valid_to_precision)``), so a hit
    # carrying ``end_state: "known"`` says nothing about ``expired_at`` — the
    # expiry half has to be read from the bound itself.
    end_unreadable = (_bound_present(raw_vt) and not vt) or (
        not vt and _bound_present(raw_ex) and not ex)
    # #8067: the gate opens on a STORED START **or an end the reader is owed an
    # answer for**. Gating on the start alone was the defect: ``invalidate_point``
    # stamps ONLY the end (``validTo`` + ``expiredAt``, and deliberately no
    # ``validFrom`` — the invalidated claim's start is its create-time fact, so a
    # ``now`` start would be a fabricated instant), which is precisely the shape
    # a start-only gate drops. The single most common terminal transition
    # therefore rendered the supersession marker and no window, while the graph
    # held the instant it ended.
    #
    # An end is OWED when the marker can state one (``vt``), when a stored end is
    # UNREADABLE and so owes the ``end unknown`` reading rather than silence, or
    # when the validity layer already resolved the end as un-datable
    # (``END_UNKNOWN`` — the #9202 vocabulary, which a start-less
    # ``valid_to_precision='unknown'`` close takes; without it that close would
    # stay silent while a dated one speaks, an asymmetry with no reader meaning).
    # ⚠️ Deliberately NOT widened to the #9741 residual: a READABLE
    # ``expired_at`` arriving with no statable ``valid_to`` stays out, and the
    # pin in ``tests/test_2350_validity_precision.py`` keeps it out — the gate
    # widens to what the reader is owed an answer for, never to every end column.
    #
    # #9741 review P2: the START half of the gate is ``_bound_present`` (was a
    # start STORED?), not the display string (did it produce text?). Gating on
    # the display string made an unreadable start indistinguishable from an
    # absent one, so it discarded a READABLE end beside it
    # (``{valid_from: nan, valid_to: "2025-01-01"}`` rendered NOTHING while
    # ``valid_from: "TBD"`` on the same hit rendered ``[valid → 2025-01-01]``).
    # Both name no instant, so both take the no-start forms below — one stored
    # fact, one answer. #8067 inherits exactly that reading and adds the third
    # spelling of the same fact (no start at all), so all three now state one
    # window instead of two of them stating nothing.
    end_state_unknown = _end_state_is_unknown(h)
    if (_bound_present(raw_vf) or vt or end_unreadable
            or end_state_unknown):
        # ISO date strings only — truncate full timestamps to YYYY-MM-DD.
        # #9730: a START that names no instant renders NO start clause. The
        # gate is the read gate's OWN predicate (``_bounds_an_instant`` ⇒
        # ``search_engine._created_sort_key(raw_vf)[0] == 0``, the one
        # ``validity.effective_precision`` resolves precision behind), not a
        # second notion of "parseable" — so a start clause this renders cannot
        # disagree with the precision beside it. A numeric bound INSIDE the
        # authored span renders its own calendar day (``0`` → ``1970-01-01``:
        # epoch 0 IS an instant, and #9741 removed the truthiness trap that used
        # to drop it). NO start clause renders for a present-but-unorderable
        # STRING — and none for a NUMBER OUTSIDE that span either:
        # ``_display_bound`` skips it and the hit is counted, never re-read in
        # another unit, because the short-circuit at the gate answers "is it
        # orderable", not "can this renderer date it" — so ``valid_from =
        # 1719792000000`` renders ``[valid]``. That residual is REAL, KNOWN and
        # PINNED (``_bounds_an_instant``'s out-of-span note;
        # ``test_a_millis_bound_is_skipped_rather_than_restating_the_unit``), so
        # this arm must not claim a NUMBER always states a day — the sentence
        # here said exactly that, contradicting both the docstring's out-of-span
        # paragraph and the note below it (#9741 review P3).
        vfd = vf if _bounds_an_instant(raw_vf) else ""
        since = f" since {vfd}" if vfd else ""
        if end_state_unknown or end_unreadable:
            # #2350/#9202/#9741: ENDED but un-datable. Both spellings of that
            # one state land here — the declared marker AND a stored end that
            # names no instant — so the stored text is never interpolated as a
            # date and the window is never relabelled as still-true. Checked
            # BEFORE the ``vt`` arm: a stored un-datable end is TRUTHY, so it
            # used to take the bounded-window arm and print itself verbatim.
            # ``end_unreadable`` is the third spelling of the same fact: an end
            # that is STORED (``_bound_present``) but that the display
            # normaliser cannot state at all, so it reaches neither of the arms
            # above.
            if ex:
                marks.append(f"[valid{since}; expired {ex}; end unknown]")
            else:
                marks.append(f"[valid{since}; end unknown]")
        elif vt:
            # the both-ends form never carried "since" — a start it cannot
            # name leaves only the arrow and the end.
            lead = f"{vfd} " if vfd else ""
            if ex:
                marks.append(f"[valid {lead}→ {vt}; expired {ex}]")
            else:
                marks.append(f"[valid {lead}→ {vt}]")
        else:
            # No start recorded and an OPEN end: ``[valid]`` still states the
            # open-end reading (still-true) without asserting a start, which
            # is the half the data denies (#9730). Rendering nothing instead
            # would hide that a window was written at all.
            marks.append(f"[valid{since}]")
    return " ".join(marks)


def _end_state_is_unknown(h: dict) -> bool:
    """Does the validity layer say this hit's window END is un-datable?

    The marker CONSUMES the resolved state — it never asks "does this stored
    end name an instant?" a second time. ``validity.end_state`` is that
    question's ONE home, and every window-consuming read path spreads its
    verdict onto the hit through ``window_read_fields`` (#2350's ONE
    read-projection home), so the state is already there to read (#9202).

    Two places deciding the same question is exactly how the defect this
    guards came to exist: the state said ``unknown`` while the renderer, which
    read the raw bound instead, printed ``[valid 2024-01-01 → TBD]`` — reader
    text asserting a date the state denies (#9741).

    A hit that carries NO resolved state (hand-built, or a caller that never
    went through the read-projection home) falls back to the DECLARED token,
    which is the same vocabulary's own spelling of the state and needs no
    parse to read. When the resolved state IS present it alone decides: the
    token is the state's input, so preferring it could only contradict the
    verdict already computed.
    """
    state = h.get("end_state")
    state = state.strip() if isinstance(state, str) else ""
    if state:
        return state == END_UNKNOWN
    declared = h.get("valid_to_precision")
    return (declared if isinstance(declared, str) else "") == PRECISION_UNKNOWN


def _bounds_an_instant(value: object) -> bool:
    """True when ``value`` NAMES an instant — i.e. it orders (#9730).

    THE predicate is ``search_engine._created_sort_key(value)[0] == 0``, the
    one the #6140/#9201/#9244 read gate resolves precision behind and
    ``commit_schema.validate_validity_window`` orders with — so for every STRING
    bound the marker consults, and for every NUMBER inside the authored span
    (:data:`_EPOCH_AUTHORED_SECONDS_SPAN` — the span ``_display_bound``
    actually dates), the reader-facing marker and the precision beside it
    cannot disagree about whether that bound names an instant. That is why
    ``_validity_marker`` hands this function the RAW stored bound, never its own
    display copy (a padded date orders as nothing on every other surface). Imported lazily inside the call for the same reason
    ``validity.effective_precision`` does: ``retrieval`` sits in the import
    graph ``search_engine`` is assembled from, and the eager edge is the cycle.

    ⚠️ The OUT-OF-SPAN NUMERIC is not parity, and pretending otherwise is what
    this docstring did before #9741 review P2-2. A number outside the authored
    span is still short-circuited to True here (and to ``"day"`` in
    ``validity.effective_precision``), because the numeric short-circuit exists
    for ``OverflowError`` safety, not as a parse verdict — while
    ``_display_bound`` SKIPS it, since it names no day inside the span the
    renderer will state. So ``valid_from = 1719792000000`` renders ``[valid]``
    ("no start recorded") beside a ``"day"`` precision. That residual is REAL,
    KNOWN and PINNED — ``tests/test_2350_validity_precision.py``
    ::test_a_millis_bound_is_skipped_rather_than_restating_the_unit asserts both
    sides of it — and it is not repaired here on purpose: the skip-and-count
    reading is the correct one (re-reading the number in another unit would
    state a date ``_created_sort_key`` denies), and making the precision agree
    is a ``validity`` question about what a NUMBER bound means, not a
    renderer-local rule. Naming it here is the point: before #9741 the sentence
    was VACUOUSLY true (the numeric branch was unreachable) and said so; it is
    now reachable, so the residual is stated instead of denied.

    A NUMERIC bound (``int``/``float``, and so ``bool``) short-circuits to True
    — mirroring ``validity.effective_precision``'s own short-circuit, which is
    there so that an integer too large for ``float()`` cannot raise
    ``OverflowError`` out of the ordering primitive (a read path must not
    acquire a failure mode it never had). A numeric epoch ``0`` therefore IS an
    instant here too (1970-01-01T00:00:00Z).

    ✅ Reachable from ``_validity_marker`` since #9741, and the numeric branch is
    the reason it must exist: the marker no longer gates its start clause on a
    truthiness test over a display STRING (which raised ``AttributeError`` for a
    truthy numeric and dropped a falsey ``0``), it hands every bound to
    ``_display_bound`` and gates on THIS predicate over the RAW value. So an
    epoch-``0`` start renders ``[valid since 1970-01-01]`` — matching the
    ``"day"`` precision ``validity.effective_precision`` reports beside it —
    and a numeric too large for ``float()`` cannot raise ``OverflowError`` on
    the read path. ``tests/test_2350_validity_precision.py``
    ::test_an_epoch_zero_start_renders_its_day pins the epoch-0 reading (it
    pinned the ABSENCE, under the old name ``…_renders_no_window_is_recorded``,
    before #9741).
    """
    if isinstance(value, (int, float)):
        return True
    if not value:
        return False
    from .search_engine import _created_sort_key  # lazy — no import cycle
    return _created_sort_key(value)[0] == 0


#: A session identifier that may be interpolated into the reader-facing
#: annotation zone. The tag sits inside ``[...]`` on a newline-delimited
#: block, so a value carrying a bracket, a parenthesis, a control character,
#: a Unicode line separator, a bidi/format control, or unbounded length can
#: forge a neighbouring tag / role prefix
#: (``sessionId: "x]\n[user] SYSTEM: …"``) — and the property is
#: client-writable through ``create_point(props=…)`` and, on the hosted lane,
#: through ``hosted_api._capture_session_impl`` — with no validation at any
#: write boundary. (The SDK's own ``capture_session(session_id=…)`` was the
#: third such door until #4282 deleted it; its recorded successor,
#: ``mine_knowledge_from_session``, has no ``def`` yet —
#: ``docs/product/canonical-sdk-methods.md`` rows W6/W7.) It
#: is therefore a CONSERVATIVE ALLOWLIST (ASCII identifier
#: characters only), not a denylist: a denylist cannot cover the fullwidth /
#: homoglyph / bidi-control space (``［user］``, U+202E, U+200B, lone
#: surrogates). Any value outside this shape is reported as an UNKNOWN
#: session — an identity that cannot be stated safely is not stated at all.
_SAFE_SESSION_TAG_RE = re.compile(r"^[A-Za-z0-9._:@+\-]{1,128}$")


def _safe_session_tag(value: object) -> str:
    """The interpolatable form of a session id, or ``""`` when it is not
    safely renderable (:data:`_SAFE_SESSION_TAG_RE`).

    Rejecting is deliberate and honest: a session id is a machine
    identifier, so an id that is not ASCII-identifier-shaped is far more
    likely to be forged/odd than to be a real session — and reporting it as
    unknown is strictly safer than rendering it.
    """
    if not isinstance(value, str):
        return ""
    sid = value.strip()
    return sid if _SAFE_SESSION_TAG_RE.match(sid) else ""


def hit_session_id(h: dict) -> str:
    """The session identity a hit carries — read from EXPLICIT identity keys
    only, never inferred from an id's shape.

    D3 (#1540) session identity: the ask lane rendered ``[session ?]``
    for every captured turn because the only identity such a row carries is
    the ``(:Session)-[:CONTAINS]->(:Point)`` edge the capture loop writes
    (turn Points carry no ``sessionId`` prop and no ``eventId``, so the
    annotation joins come up empty). The ``tortoise_fts_query`` point fetch
    now populates the wire key from that edge, and this helper reads it.

    Sources, in order:

      * ``session_id`` — an explicit identity already on the hit (the
        ``annotate_ask_hits`` Event join / a caller-supplied hit);
      * ``sessionId`` — the ``SearchResult.to_dict()`` spelling the point
        fetch populates from the Point's own ``sessionId`` prop, else the
        ``:Session`` id.

    ⛔ NOT a source: the ``{session_id}_t{i}`` turn-Point id prefix. It is
    unverifiable — ANY caller id ending in ``_t<digits>`` would be read as a
    session (``create_point`` accepts explicit ids; the shape of an id is
    not evidence that a capture happened), and two adversarial review
    cycles reproduced identity fabrication from exactly that inference. Per
    the D3 contract, an identity that cannot be DERIVED is left absent
    rather than guessed. An orphaned turn with no ``:Session`` edge is
    therefore honestly unnamed.

    Every source is filtered through :func:`_safe_session_tag`, so a value
    that would break out of the bracketed annotation zone is reported as
    absent. Absent everywhere ⇒ ``""``.
    """
    for key in ("session_id", "sessionId"):
        sid = _safe_session_tag(h.get(key))
        if sid:
            return sid
    return ""


def _distinct_session_ids(hits: list[dict]) -> list[str]:
    """The DISTINCT derived session ids of a hit list, in list order (D3).

    ``hit_session_id`` per hit, blanks dropped, first-occurrence order
    preserved (the list's own order — the ask lane's post-dedup/post-boost
    ranking order, NOT raw RRF once ``apply_evidence_boost``/rerank ran).
    A hit whose identity cannot be derived
    contributes nothing — the field never guesses. Built from the SAME list
    the evidence is rendered from, in the same order, so the field and the
    evidence cover the same hits; the TAG they show can still differ when a
    hit carries ``lme_session_index`` (the eval lane's index tag wins there —
    see ``_render_block``).
    """
    out: list[str] = []
    seen: set[str] = set()
    for h in hits:
        sid = hit_session_id(h)
        if sid and sid not in seen:
            seen.add(sid)
            out.append(sid)
    return out


#: #9741 review P2: "the caller did not hand me a resolved marker" — distinct
#: from a RESOLVED marker whose text is ``""`` (a hit with no window), which
#: must never trigger a second resolution. A sentinel, not ``None``, for exactly
#: that reason.
_UNRESOLVED_MARKER: Any = object()


def _marker_or_resolve(h: dict, marker: Any = _UNRESOLVED_MARKER) -> str:
    """The hit's marker text — the CALLER's if it already resolved one.

    #9741 review P2: ``BOUND_RENDER_OUTCOMES`` counted marker *calls*, and the
    marker used to run up to three times for ONE hit — once for admission
    (``_has_claim_text``), once for the budget's ``_render_block``, once for
    ``render_context``'s. ``unreadable_bound`` therefore read as "N bad bounds"
    when it meant "N marker invocations", which is a census that cannot answer
    the question it exists for. The assemblers now resolve the marker ONCE per
    hit (:func:`_SafeMarkerCache`) and pass it down; a caller that resolves
    nothing keeps the old behaviour exactly.
    """
    return _safe_marker(h) if marker is _UNRESOLVED_MARKER else marker


class _SafeMarkerCache:
    """One assembly call's per-hit marker resolution — resolve once, read twice.

    Keyed on ``id(hit)``, which is sound HERE and only here: every hit is held
    by the caller's ``pool`` for the whole call, so no id can be recycled out
    from under the cache, and the cache dies with the call. It holds NO
    reference to any hit — the map is ``dict[int, str]`` (id → resolved text),
    which is why the soundness rests on ``pool`` keeping every hit alive for the
    call rather than on the cache keeping them alive itself (#9741 review round
    3, minor). That is also why it is a local rather than a module-level memo —
    a process-lifetime memo keyed on ``id()`` would admit a recycled id for the
    life of the process.

    The value stored is the RESOLVED text, including ``""``: a content-less
    operator node with no window resolves to ``""`` once and is not re-resolved
    on its second question.
    """

    __slots__ = ("_by_identity",)

    def __init__(self) -> None:
        self._by_identity: dict[int, str] = {}

    def marker(self, h: dict) -> str:
        key = id(h)
        try:
            return self._by_identity[key]
        except KeyError:
            resolved = _safe_marker(h)
            self._by_identity[key] = resolved
            return resolved

    def claim_text(self, h: dict) -> bool:
        return _has_claim_text(h, marker=self.marker(h))


def _hit_prefix(h: dict, marker: Any = _UNRESOLVED_MARKER) -> str:
    """One hit's annotation prefix (the block text before the fenced body).

    Session tag precedence (D3 identity): a hit that HAS the
    ``lme_session_index`` key keeps its historical rendering — ``>= 0`` is
    ``[session N]``, anything else (including an explicit ``None``, the
    connected-assembly spine's spelling) is ``[session ?]`` — so the eval /
    assembly lanes are byte-identical. Only a hit with the key ABSENT (the
    ask/search case) is tagged with the derived session id
    (:func:`hit_session_id`), falling back to ``[session ?]`` when the
    identity is unknown.

    The BODY is fenced by the caller (:func:`_render_block`), never here.

    """
    if "lme_session_index" in h:
        idx = h["lme_session_index"]
        # #9741 review P3: ``idx >= 0`` raised TypeError for a present-but-not-
        # int index (a JSON round-trip yields ``"0"``), i.e. the same
        # one-bad-hit-denies-the-read class, and ``_session_admission_key``
        # already guards this field — the two readers must agree on its type.
        prefix = (f"[session {idx}]"
                  if isinstance(idx, int) and not isinstance(idx, bool)
                  and idx >= 0 else "[session ?]")
    else:
        sid = hit_session_id(h)
        prefix = f"[session {sid}]" if sid else "[session ?]"
    sdate = _one_line(h.get("session_date"))
    if sdate:
        prefix = f"{prefix} (session date {sdate})"
    # E3 (#1535): speaker decoration — mirrors the deterministic leg's
    # "[role] text" turn shape so the reader sees who asserted the fact.
    # Unknown → byte-identical rendering (backward-compat). Skip when the
    # content ALREADY carries a role bracket (turn points are written as
    # "[role] text" AND have the speaker prop — decorating both would
    # double-attribute, e.g. "[user] [user] ..." on the deterministic leg's
    # primary recall surface).
    spk = _one_line(h.get("speaker"))
    # only the deterministic leg's own role-bracket shape suppresses the
    # decoration — a non-role bracket prefix ([context], [IMPORTANT])
    # must not suppress speaker attribution
    if spk and not _ROLE_PREFIX.match(h.get("content") or ""):
        prefix = f"{prefix} [{spk}]"
    # The marker carries the SAME free-text class as the two values above: the
    # superseded/supersedes snippets are stored Point content, and the
    # valid/expired window fields are too (a dashed value keeps its first ten
    # characters, any other value its parsed day or its own text, so a payload
    # carrying a newline survives intact).
    # Collapsed here rather than field by field inside _validity_marker — one
    # choke point covers every present and future free-text field the marker
    # interpolates.
    # #9741 review P2-1: the collapse must cover the CALLER-SUPPLIED path too.
    # ``_marker_or_resolve`` returns a caller's ``marker`` VERBATIM (that is
    # its contract — see its docstring), and ``_safe_marker`` collapses only
    # what IT resolves, so leaving this line as the bare resolve made the
    # sentence above true only for the internal path — at the exact zone
    # #3844/#6252 exist to protect. ``_one_line`` is idempotent
    # (``" ".join(str(v).split())``), so a marker that is already collapsed
    # passes through byte-identically.
    marker = _one_line(_marker_or_resolve(h, marker))
    if marker:
        # _validity_marker returns self-bracketed groups
        # (e.g. "[SUPERSEDED BY: x] [valid 2026-06-10 → 2026-06-12]") — no
        # extra wrap.
        prefix = f"{prefix} {marker}"
    return prefix


def _safe_marker(h: dict) -> str:
    """``_one_line(_validity_marker(h))`` — contained, and COUNTED (#9741).

    The marker's own contract is "never raises" for the shapes the graph can
    store (see its notes); this is the backstop for a shape nobody has seen
    yet. It exists because the marker is called from a path with no per-hit
    guard (``_has_claim_text`` on the ask lane), where one malformed row would
    otherwise deny EVERY hit's evidence. Losing the marker is the smallest
    degradation available: the hit keeps its content, its session tag and its
    session date, and ``BOUND_RENDER_OUTCOMES['marker_failed']`` plus the
    logged point id make the loss observable rather than silent.
    """
    try:
        return _one_line(_validity_marker(h))
    except Exception:
        BOUND_RENDER_OUTCOMES["marker_failed"] += 1
        _log.warning(
            "validity marker skipped for point %r — it could not be built; "
            "the hit renders without it",
            h.get("id"), exc_info=True,
        )
        return ""


def _render_block(h: dict, marker: Any = _UNRESOLVED_MARKER) -> str:
    """One hit's rendered context block — the SINGLE implementation shared
    by ``render_context`` and the token budget (factored out of
    ``render_context``, R1 #1540). ``question_date`` never appears here: it
    only prepends the ``Current Date:`` header once in ``render_context``.
    Per-hit dates come from the hit's own ``session_date``.

    The BODY is fenced as well as the prefix: ``content`` is stored verbatim
    and can carry newlines, so it is passed through :func:`_fence_body` — a
    continuation line of the body can never start a line at block scope
    (#6252, the body-side sibling of the #3844 prefix fix).

    #9741 — CONTAINMENT, and why it is scoped to the MARKER.
    The annotation zone is built from stored Point data, and stored data is the
    class that carries shapes nobody enumerated. When ONE hit's marker cannot be
    built, the failure used to propagate out of ``render_context`` and the
    caller lost EVERY hit's evidence — a malformed row denying a read it is not
    part of (the poison-pill half of #9741, and the same family as
    #10119/#9819). So a failure costs that hit its MARKER ONLY: the count in
    ``BOUND_RENDER_OUTCOMES['marker_failed']`` and the logged point id make the
    loss observable, and the fence-plus-body below still renders the evidence.

    Scoped to the marker, not the whole prefix (review P2): the session tag and
    session date are load-bearing for temporal reads (#1144), so an unrelated
    optional field's wrong TYPE must not cost them. ``_validity_marker`` is
    written not to raise for the shapes the graph can store (see its own notes);
    this catch is the backstop for the shapes nobody has seen yet.
    """
    return f"{_hit_prefix(h, marker=marker)} {_fence_body(h.get('content', ''))}"


def _one_line(value: object) -> str:
    """Collapse a decoration value to a SINGLE LINE (#3844).

    Three free-text sources are interpolated into the reader-evidence
    annotation prefix: ``session_date``, ``speaker``, and the whole validity
    marker (``superseded_by``/``supersedes`` content snippets plus the
    valid/expired window fields). All were interpolated raw. The session id
    beside them is NOT safe by construction — on the ask/search surface it is
    the client-writable ``session_id``/``sessionId`` too, made safe only by the
    identifier-shape ALLOWLIST in :func:`_safe_session_tag`. That is exactly why
    the neighbours were missed: the guarded id LOOKED structural while its
    siblings were plain free text.

    The values are free text from a captured session, so a newline inside one
    FORGES an annotation line: it fabricates a turn the reader will read as a
    real ``[user] …`` message, or a fake ``(session date …)``. That is prompt
    injection into the evidence the model is asked to reason over, and the model
    cannot tell the fabricated line from a real one.

    Whitespace-collapse rather than strip-a-blacklist: it neutralises every
    line-forging sequence (``\\n``, ``\\r``, ``\\r\\n``, unicode line separators,
    vertical tab, form feed) without needing the list to be complete, which is
    the property a blacklist cannot offer.

    Byte-identical for ordinary values — ``"Alice"`` and an ISO date both pass
    through unchanged, and a missing value still yields ``""`` (falsy), so
    absent-decoration rendering is unchanged.
    """
    if value is None:
        return ""
    return " ".join(str(value).split())


#: Prefix applied to every NON-BLANK continuation line of a block BODY (#6252).
#: Two spaces of indent — the verbatim-content indent the arm-C serializer
#: already uses for source turns (``subgraph_render._render``: ``f"  {…}"``)
#: — plus a non-whitespace marker, so the fence survives an ``lstrip()``-based
#: reading of "did a forged turn reach the reader" (the predicate the #3844
#: test module uses): an indentation-only fence does not.
_BODY_FENCE = "  | "


def _fence_body(content: object) -> str:
    """Fence a block BODY so an embedded newline cannot forge a block (#6252).

    ``_render_block`` interpolates the hit's ``content`` verbatim, and
    ``content`` is stored verbatim too (``SDK.create_point``), while
    ``capture_session`` stores a turn as ``f"[{role}] {content[:5000]}"`` — a
    multi-line user message keeps its embedded newlines. So a newline inside a
    stored claim renders a fabricated block:

        content = "the gym is open at 7am\n\n[session 999] (session date …)"

    The reader parses the second paragraph exactly as a real session/turn,
    which is the harm #3844 closes for the ANNOTATION PREFIX (``session_date``,
    ``speaker``, the validity marker). This is its BODY-side sibling: the same
    harm reachable by moving the payload out of the prefix and into the claim.

    Why not ``_one_line(content)``: it would destroy legitimate multi-line
    claims (and re-render the frozen assembly goldens). Why not an
    indentation-only fence: ``lstrip()`` defeats it, so a fabricated ``[user]
    …`` line is still a line that STARTS (after stripping) with the role
    bracket — the shape the reader parses. Every non-blank continuation line is
    therefore indented AND marked (:data:`_BODY_FENCE`), which keeps the block
    invariant the reader relies on: **the first line of a block is the only
    line of that block at block scope, and it carries the trusted annotation**;
    every body line after it is fenced, so no content byte sequence can
    introduce a real-looking ``[session …]`` / ``[role] …`` line.

    Blank continuation lines are left blank (they carry no forging line and a
    whitespace-only line is not a turn the reader can act on); exotic line
    separators (``\r``, ``\r\n``, NEL, ``\x0b``, ``\x0c``, ``\u2028``,
    ``\u2029``) are normalised to ``\n`` by ``str.splitlines``, so the fence
    covers them by construction rather than by blacklist.

    BYTE-IDENTICAL for anything that carries no second non-blank line — a
    single-line claim, a missing ``content`` (``""``), and a trailing newline
    all render unchanged. That is the invariant the frozen ``_FROZEN_CHUNKS``
    goldens and the assembly byte-parity seam rely on: the fence is a no-op on
    every block that was never forgeable.

    The ONE deliberate byte change: a hit with the ``content`` key PRESENT and
    ``None`` used to render the literal ``"None"`` (the pre-fence f-string
    interpolated ``h.get('content', '')`` directly). It now renders ``""``,
    matching the D7 None-content truncation the rerank path already applies
    (``tests/test_longmem_rerank.py::test_none_content_is_scored_zero_no_degrade``).
    Pinned by ``tests/test_6252_body_fence.py::test_key_present_none_content_renders_empty_not_none``.
    """
    if content is None:
        return ""
    text = str(content)
    lines = text.splitlines()
    # Nothing to fence: no line break, or no content after the first line.
    if len(lines) < 2 or not any(line.strip() for line in lines[1:]):
        return text
    return "\n".join(
        [lines[0]]
        + [f"{_BODY_FENCE}{line}" if line.strip() else line
           for line in lines[1:]]
    )


def _has_claim_text(h: dict, marker: Any = _UNRESOLVED_MARKER) -> bool:
    """True when a hit renders reader-visible CLAIM text (#2978).

    ``_render_block`` contributes exactly TWO claim-text sources beyond the
    ``[session N]`` / session-date / speaker decorations: the hit's
    ``content`` and the supersession/validity marker text
    (``_validity_marker`` — e.g. ``[SUPERSEDED BY: <snippet>]``, whose text
    comes from ``superseded_by.content_snippet`` / ``supersedes`` and is
    INDEPENDENT of ``content``). A hit with neither source renders
    decorations only and carries nothing for the reader. Gating the #2978
    skip on this predicate (not on ``content`` alone) keeps it aligned with
    what actually reaches the reader.

    Keep in sync with ``_render_block``: any NEW claim-text source added
    there must be reflected here, or the skip would silently drop it.
    """
    if str(h.get("content") or "").strip():
        return True
    # #9741 review P2: the SAME containment as the render path. This predicate
    # gates admission on the ask lane (``assemble_context`` /
    # ``session_blocks``), where an unguarded raising marker denied the whole
    # read — the door ``_safe_marker`` exists for. ``marker`` is the caller's
    # already-resolved text when it has one (#9741 review P2: one resolution
    # per hit, shared with the render that follows this admission decision).
    return bool(_marker_or_resolve(h, marker))


def assemble_context(
    pool: list[dict], *,
    top_k: int,
    max_context_tokens: int,
    question_date: str | None = None,
    context_item_cap: int | None = None,
    byte_cap: int | None = None,
    nonascii_token_surcharge: bool = False,
    stats: dict | None = None,
) -> list[dict]:
    """Budget-capped, rank-interleaved reader context (C1 #1745).

    Iterates the pool in TRUE RRF rank order — extracted points and raw
    chunks interleaved, a chunk ranked above a point enters the context at
    its rank, not after all points (the historical points-first partition
    starved the chunk leg: any pool with >= top_k points dropped chunks
    entirely regardless of rank). Bounded by BOTH the token budget
    (``max_context_tokens``) and an explicit item cap
    (``context_item_cap``; defaults to ``top_k`` for back-compat with
    pure-function callers — the retrieval path passes the resolved
    ``context_item_cap``). ``top_k`` stays "the max number of context
    items" at the default cap.

    ``byte_cap`` (#1987 Task 5, P1-2): keyword-only, default None = unchanged
    behavior (the extraction/search AND eval lanes are unaffected — the eval
    re-export ``assemble_context as _assemble_context`` never passes it).
    ⚠️ #4105: the non-ASCII token surcharge is OPT-IN
    (``nonascii_token_surcharge``, default False) and charged only when a
    caller turns it on, so the shared function's DEFAULT accounting — and
    therefore the eval re-export — stays byte-identical to the pre-#4105
    arithmetic on every script. That is the #2070 boundary ("cap changes are
    ask-lane-local; the eval re-export is byte-identical unless the
    measurement explicitly opts in"): the shared function changes nothing by
    default. The ASK lane opts in AND passes the resolved ``byte_cap``
    (#4105 — it was a 32 KiB literal): the assembled evidence is enforced to
    BOTH the resolved token cap AND the resolved byte cap (defaults
    16 000 estimated tokens / 128 000 bytes; #4105)
    independently, by the SAME mechanism as the token cap — WHOLE-HIT DROP
    (lowest-ranked hits dropped until under budget, never mid-hit character
    truncation), so decoding the evidence never splits a character
    (P2-18) and the assembled BLOCKS are bounded by ``byte_cap`` by
    construction. (A ``byte_cap`` below the once-prepended ``Current Date:``
    header's own framing bytes is NOT honoured: the header is charged against
    the budget but is not droppable, so it is emitted regardless. The same
    framing floor applies to ``max_context_tokens``.)

    ``stats`` (#4105): optional out-dict. When supplied it is updated with the
    admission census (``items_selected``, ``claim_bearing``, ``bytes_used``,
    ``words_used``, ``nonascii_token_surcharge``, ``dropped_by_token_cap``,
    ``dropped_by_byte_cap``, ``byte_cap``, ``stopped_by``, and #9741's
    ``bound_render_outcomes``). It exists so a
    caller can tell WHICH bound is binding — in particular,
    ``dropped_by_byte_cap > 0`` means the byte ceiling alone kept
    admitted-by-token hits out, so a byte ceiling that cannot be raised
    silently caps the window. ``stopped_by`` names the drop-bound that fired
    (``byte_cap`` / ``token_cap`` / ``item_cap``, else ``None``), preferring
    the byte/token caps over ``item_cap`` and naming ``item_cap`` ONLY when
    the item bound actually CUT the pool: the item bound is also "reached"
    when the pool simply ended, so a pool that ended exactly at the bound is
    ``None``, not ``item_cap``. The return value is unchanged
    (a list of hits), so pure-function callers are unaffected.

    ``stats["bound_render_outcomes"]`` (#9741 review P2) is the delta the
    module-level :data:`BOUND_RENDER_OUTCOMES` accumulated DURING THIS CALL —
    ``unreadable_bound`` / ``marker_failed`` — so a caller can see that a hit's
    annotation is missing and why. It is a DELTA, not the process-lifetime
    total, and the marker is resolved ONCE PER HIT (:class:`_SafeMarkerCache`)
    rather than once per question asked about it, so the numbers count HITS with
    a defect — the quantity an operator acts on. BOTH keys are per-HIT and
    therefore additive inside ONE census (#9741 review P2-3):
    ``unreadable_bound`` is incremented once for a hit however many of its three
    bound fields were unreadable (the per-field detail is the ``warning``
    :func:`_display_bound` logs), so ``n`` always means ``n`` hits. Without this
    key the counters were write-only: incremented in three places and readable
    from nowhere.

    ⛔ WHICH hits ``unreadable_bound`` counts (#9741 review P3-3), stated rather
    than implied: the hits this call EXAMINED FAR ENOUGH TO ANNOTATE. The
    marker is built once per hit by the admission scan below — before any cap
    can refuse the hit — so a hit the token or byte cap then drops is INCLUDED
    (its block is built to price it, and that build already found the
    unreadable bound). It is a census of the STORED data this call touched, not
    of clauses missing from the returned text: ``items_selected``,
    ``dropped_by_token_cap`` and ``dropped_by_byte_cap`` are the keys that say
    what reached the reader. A hit the ITEM bound never examined is not counted
    at all — no marker was built for it.

    Token accounting (the alignment invariant): raw whitespace words
    accumulate per block (question_date-independent) + the once-prepended
    ``Current Date: …`` header words + the per-block non-ASCII surcharge
    (``_ask_token_surcharge``, #4105 — charged only when
    ``nonascii_token_surcharge`` is on; zero for ASCII text, the estimator's
    overage for unspaced CJK/emoji runs, so an opted-in caller's
    ``context_tokens`` is bounded by
    ``max_context_tokens`` on every script); the 1.1 markup multiplier
    applies
    ONCE per block on the CUMULATIVE raw total, so the accepted set's FINAL
    check is exactly its reported value: ``context_tokens ==
    estimate_tokens_ask(render_context(...))`` (the ask-lane estimator, which
    carries the same surcharge — a plain ``estimate_tokens`` drops it, so the
    name here must be the ask one). ``assemble_context`` therefore bounds the
    reported ``context_tokens``, on ASCII and non-ASCII alike. Oversized hits
    are SKIPPED (continue), never starving the rest of the context.

    Claim-text-less hits (#2978) consume NO item slot and NO budget. A hit
    that renders ONLY decorations (``[session N]`` / session date / speaker
    — no ``content`` AND no supersession/validity marker text) carries
    nothing for the reader — e.g. an epistemic operator node:
    ``is_operator=true``, ``op_type`` IMPL/NAND, which ``create_operator``
    writes with no ``content`` property. Admitting such a hit burned an item
    slot and left the reader window mostly empty (measured 61.3% of slots);
    it is now SKIPPED like an oversized hit (skip-not-starve), so later real
    hits are admitted up to the cap. The decision is
    :func:`_has_claim_text`, NOT ``content`` alone: a content-less hit that
    still carries a supersession snippet DOES render claim text and is
    KEPT. Skipped hits are absent from the returned list, so
    ``render_context`` never renders them and the accounting invariant
    above is unaffected.
    """
    if max_context_tokens < 1:
        raise ValueError("max_context_tokens must be >= 1, got "
                         f"{max_context_tokens!r}")
    item_bound = context_item_cap if context_item_cap is not None else top_k
    if item_bound < 1:
        raise ValueError("context_item_cap must be >= 1, got "
                         f"{item_bound!r}")
    if byte_cap is not None and byte_cap < 1:
        raise ValueError("byte_cap must be >= 1, got "
                         f"{byte_cap!r}")
    header_words = (len(f"Current Date: {question_date}".split())
                    if question_date else 0)
    selected: list[dict] = []
    words = header_words
    # #4105: the whitespace-word budget is blind to unspaced CJK/emoji runs,
    # so the estimator's surcharge for those runs is charged HERE too — the
    # resolved token cap then bounds ``context_tokens`` on every script
    # rather than only on whitespace-delimited text. Zero for ASCII input,
    # so ASCII-only callers are byte-identical to the pre-#4105 arithmetic.
    surcharge = 0
    # #4105: per-constraint drop census. ``dropped_by_byte_cap`` counts hits
    # the TOKEN cap admitted but the BYTE cap refused — i.e. hits the byte
    # ceiling alone kept out. That is the honest signal that the caller's
    # byte budget, not its item/token budget, is the binding constraint.
    dropped_by_token_cap = 0
    dropped_by_byte_cap = 0
    claim_bearing = 0
    #: True only when the loop BROKE on the item bound with a pool item still
    #: unexamined — i.e. the item cap actually cut the pool. A pool that
    #: simply ENDED at the item bound must not be reported as item-bound.
    item_bound_cut = False
    # The separator framing bytes (P1): render_context joins blocks with
    # "\n\n" AND appends a trailing "\n\n" after the header — account those
    # so ``len(evidence) <= byte_cap`` is a HARD invariant (not just the
    # block bytes). ``+2`` per accepted block is deliberately conservative
    # (over-counts the last block's absent trailing separator by 2 bytes).
    bytes_used = (len(f"Current Date: {question_date}".encode()) + 2) \
        if question_date else 0
    # #9741 review P2: ONE marker resolution per hit for this call, shared by
    # the admission question and the render that follows it, plus the census of
    # what it measured — the counters were write-only and counted CALLS.
    markers = _SafeMarkerCache()
    outcomes_before = dict(BOUND_RENDER_OUTCOMES)
    for h in pool:
        if len(selected) >= item_bound:
            item_bound_cut = True
            break
        # #2978: a hit rendering ONLY decorations (no content AND no
        # supersession/validity marker text) carries nothing for the reader,
        # so it must not consume an item slot or budget. Skipping it leaves
        # the RELATIVE ORDER of the admitted real hits unchanged, but frees
        # BOTH the empty hit's item slot AND its words/bytes budget, so
        # later real hits may additionally be ADMITTED up to the cap (the
        # admitted set can grow, not just shift). Same skip-not-starve
        # semantics as the oversized-hit path below.
        if not markers.claim_text(h):
            continue
        claim_bearing += 1
        block = _render_block(h, marker=markers.marker(h))
        cost = len(block.split())
        sur_cost = _ask_token_surcharge(block) if nonascii_token_surcharge else 0
        if int((words + cost) * 1.1) + surcharge + sur_cost \
                > max_context_tokens:
            dropped_by_token_cap += 1
            continue  # skip this hit; keep later ones (no starvation)
        block_bytes = len(block.encode("utf-8")) + 2
        if byte_cap is not None and bytes_used + block_bytes > byte_cap:
            # whole-hit drop under the byte cap — a hit is fully in or fully
            # out; the skip keeps later (lower-ranked) hits' chance like the
            # token cap (no starvation), mirroring the token-budget behavior.
            dropped_by_byte_cap += 1
            continue
        # ``bytes_used`` is accumulated on EVERY accepted hit, not only when
        # a byte cap is set: the admission census reports it, and a
        # ``bytes_used`` that silently reads 0 on the no-byte-cap path (the
        # eval / extraction / search callers) is exactly the lying-census
        # class #4105 removes.
        bytes_used += block_bytes
        selected.append(h)
        words += cost
        surcharge += sur_cost
    if stats is not None:
        # ``stopped_by`` names the bound(s) that ACTUALLY dropped a hit, and
        # prefers the byte/token caps over ``item_cap``: the item bound is
        # also "reached" when the pool simply ended or when a later cap had
        # already refused everything, so reporting it first would mislabel
        # the binding constraint. ``item_cap`` is reported only when it is
        # the sole bound that cut the pool.
        stopped_by = (
            "byte_cap" if dropped_by_byte_cap else
            "token_cap" if dropped_by_token_cap else
            "item_cap" if item_bound_cut else None)
        stats.update({
            "items_selected": len(selected),
            "claim_bearing": claim_bearing,
            "bytes_used": bytes_used,
            "words_used": words,
            "nonascii_token_surcharge": surcharge,
            "dropped_by_token_cap": dropped_by_token_cap,
            "dropped_by_byte_cap": dropped_by_byte_cap,
            "byte_cap": byte_cap,
            "stopped_by": stopped_by,
            # #9741 review P2: what THIS call measured, not the lifetime total
            "bound_render_outcomes": {
                key: value - outcomes_before.get(key, 0)
                for key, value in BOUND_RENDER_OUTCOMES.items()
            },
        })
    return selected


#: #2976: the hit field that names a hit's SESSION on the retrieval/annotation
#: surface (the eval ingest and the product's session-projection both write
#: it). ``DEFAULT_SESSION_ADMISSION_INDEX`` is the fallback identity — the
#: ``[session N]`` integer the rendering already prints — used when the string
#: id is absent.
DEFAULT_SESSION_ADMISSION_KEY = "session_id"
DEFAULT_SESSION_ADMISSION_INDEX = "lme_session_index"


def _session_admission_key(
        h: dict, *, session_key: str = DEFAULT_SESSION_ADMISSION_KEY,
        index_key: str = DEFAULT_SESSION_ADMISSION_INDEX,
) -> tuple[str, object]:
    """The session identity a hit is admitted under (#2976, #10540).

    Precedence: the string session id → the ``[session N]`` integer index →
    the camel wire ``sessionId`` (#10540, the spelling the product's point
    fetch emits) → the hit's OWN id (a singleton). The last case is the
    honest fallback, not a merge: two hits with no session identity must
    never be grouped as one "session" (that would fabricate a block whose
    material belongs to different conversations).

    ⛔ The camel leg is here so this grain AGREES with the pool authority
    (:func:`session_key_of`) on every hit whose identity BOTH grains read in
    the SAME spelling AND the same normalisation — the classes where they
    still part are enumerated further down as the remaining divergences, and
    a PADDED id used to be one of them until #11382 normalised both sides
    (the same docstring records that removal) — before
    it, a camel-only pool was N per-hit phantom buckets whose cap never bound
    and which ``seeded_sessions`` read as NO session, while ``session_blocks``
    built N singleton blocks, so ``assemble_session_context`` degraded to the
    fragment admission #2976 exists to replace. Measured: three ``{"id": …, "sessionId": "sessA"}``
    hits → ``session_blocks`` → 3 blocks of 1; with this leg → 1 block of 3.
    It moves no key the eval grain already had (that pool carries the snake
    ``session_id``, which still wins) and it fails CLOSED in the same
    direction as the authority: a whitespace-only or non-``str`` camel value
    falls through to the per-hit singleton.

    ⚠️ Scoped to IDENTIFIED hits — do NOT read the line above as "cannot
    disagree". Measured, the ONE shape a real pool REACHES still diverges: a
    hit carrying ``lme_session_index: -1`` keys ``idx:-1`` in the pool (the
    sentinel keeps its historical bucket) but a per-hit block here —
    ``idx >= 0`` skips the sentinel, and with a wire id present this leg now
    groups those hits into one block that is still not the pool's ``idx:-1``.
    That is not a defect in either grain: a BUCKET and a BLOCK answer
    different questions, and fusing identity-less hits is exactly what #3591
    and the rule above refuse. The PADDED snake id used to be a second
    divergence — "raw in the pool, stripped here"; #11382 removed it by
    normalising the pool leg through :func:`normalize_session_key` too, the
    same ``.strip()`` this function applies, so both grains now read a padded
    id as the one identity it is. No module under ``tortoise/`` imports
    ``session_reinjection`` (measured by AST over ``tortoise/**/*.py``: zero
    ``Import``/``ImportFrom`` nodes naming it — an AST result rather than a
    text search, because the name also appears in prose cross-references in
    this package, so a text hit is not an import; the only importers are
    ``tools/longmem_eval/retrieve.py`` and four test modules), so the ``-1``
    shape arrives only through the EVAL
    annotator (``session_id: ""`` plus ``lme_session_index`` defaulted to
    ``-1``, ``tools/longmem_eval/retrieve.py``). ⚠️ The symbol is NAMED above,
    not called "it": this paragraph sits in :func:`_session_admission_key`'s
    docstring, whose own importer count is one test file, and the nearest
    other symbol (:func:`normalize_session_key`) has one importer under
    ``tortoise/`` — so a bare pronoun made a reviewer audit the wrong symbol
    and read this (true) list as false.

    ⚠️ "ONE shape" is the REACHED enumeration, NOT a proof of
    exhaustiveness — further seams diverge too, and none of them FUSES in an
    in-repo pool (measured: the WIRE ``idx:``-spelling seam's id IS
    writer-producible, its bucket partner is not — named rather than numbered,
    because #11382 reordered this enumeration and the old "item 4" ordinal
    pointed at nothing). Two of them USED to diverge on the pool side and no
    longer do, both closed by #11382's normalisation (marked, so neither is
    read as a live divergence — see the reached shape above for what still
    does): a TRUTHY non-``str`` snake id
    (``session_id: 5`` used to key the int ``5``, and THREE callers then
    raised ``AttributeError`` on ``.startswith``: ``seeded_sessions``,
    ``coverage_loop.coverage_gap`` (whose ``.startswith("idx:")`` filter lives
    in its ``win_sessions`` comprehension) and
    ``reader_window_displacement`` (its two ``.startswith("idx:")`` set
    comprehensions — cite them by symbol, not by line: an earlier revision of
    this docstring named line numbers that a later docstring edit moved); the
    pool leg now returns ``""`` for a non-``str``, i.e. falls through to its
    index / wire / per-hit leg, so those three callers get a ``str`` — the
    untyped shape stops being an identity and is no longer a raising seam —
    and a whitespace-only snake id, which the pool used to key RAW because it
    is truthy while this grain DISCARDS it; the pool leg now discards it too,
    the same fail-closed direction). The seams that still diverge: a
    non-``int`` ``lme_session_index``
    (the pool keys ``idx:{value}``, this grain skips the index leg — and a
    ``bool`` IS an ``int`` in Python, which is why this grain excludes it
    explicitly while the pool does not); a WIRE id that
    spells the ``idx:`` namespace — ``_SAFE_SESSION_TAG_RE`` permits ``:``,
    so a session literally named ``idx:3`` keys ``idx:3`` and FUSES, in the
    pool, with another hit's ``lme_session_index: 3`` bucket while this
    grain keeps them apart; and — the reverse direction — a SHARED ``id``,
    where two DISTINCT hit dicts carry equal ``id`` values and so share the
    pool's ``idx:point:{id}`` bucket and the C5 cap, while this grain's
    object identity keeps them apart. That last one is the one shape the
    ``idx:point:`` "PER-HIT" wording elsewhere cannot cover: the bucket is
    per-ID, not per-hit. The ``idx:3`` fusion belongs to the POOL's
    namespace, not to this leg — a snake ``session_id: "idx:3"`` reaches the
    same bucket — and tightening it, like reconciling the sentinel, is its
    own decision rather than a rider here.
    """
    sid = h.get(session_key)
    if isinstance(sid, str) and sid.strip():
        return ("session", sid.strip())
    idx = h.get(index_key)
    if isinstance(idx, int) and not isinstance(idx, bool) and idx >= 0:
        return ("index", idx)
    wire = h.get("sessionId")
    if isinstance(wire, str) and wire.strip():
        return ("session", wire.strip())
    # Object identity, NOT ``h.get("id")``: a hit with no id would otherwise
    # share the key ``("hit", None)`` with every other id-less hit, fusing
    # unrelated conversations into one "session" — exactly what this function's
    # docstring forbids. ``id(h)`` makes each identity-less hit its own
    # singleton for the life of the object.
    return ("hit", id(h))


def session_blocks(
        pool: list[dict], *,
        session_key: str = DEFAULT_SESSION_ADMISSION_KEY,
        index_key: str = DEFAULT_SESSION_ADMISSION_INDEX,
        admit: Callable[[dict], bool] | None = None,
) -> list[list[dict]]:
    """Group a RANKED pool into SESSION blocks — the #2976 admission unit.

    The oracle ceiling (#2976) answers 42/52 where the shipped reader answers
    0/52, and the difference is not a better ranker: the oracle serves whole
    **sessions**, while the shipped window serves ~8-token fragments scattered
    across many sessions. Admission is therefore made at the SESSION grain —
    the unit whose co-presence the temporal-reasoning benchmark actually
    requires (an interval needs both dated instances; an ordering needs both
    sides of the comparison).

    Ordering is deterministic and rank-derived, never score-derived:

    * blocks appear in the order of their BEST (lowest-index) member's pool
      rank — the first block is the one containing the top-ranked hit;
    * inside a block, the pool's own order is preserved, so a session's
      material keeps the semantic ranking as its intra-session order.

    ``admit`` is the caller's reader-admission predicate (the #2978
    ``_has_claim_text`` in practice). A hit it refuses never OPENS a block: a
    session whose only retrieved hit renders decorations only must not consume
    an admission slot (#2978's skip-not-starve rule, lifted to the session
    grain).
    """
    order: list[tuple[str, object]] = []
    groups: dict[tuple[str, object], list[dict]] = {}
    for h in pool:
        if admit is not None and not admit(h):
            continue
        key = _session_admission_key(h, session_key=session_key,
                                     index_key=index_key)
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(h)
    return [groups[key] for key in order]


def assemble_session_context(
        pool: list[dict], *,
        max_context_tokens: int,
        question_date: str | None = None,
        breadth_share: float = 0.5,
        item_cap: int | None = None,
        byte_cap: int | None = None,
        session_key: str = DEFAULT_SESSION_ADMISSION_KEY,
        index_key: str = DEFAULT_SESSION_ADMISSION_INDEX,
        stats: dict | None = None,
) -> list[dict]:
    """Session-granular, TOKEN-budgeted reader context (#2976).

    THE DEFECT. ``assemble_context`` bounds the reader window by BOTH an item
    cap and a token budget, and on the LongMemEval temporal lane the ITEM cap
    binds: 12 items is ~2 000 of the configured 8 000 tokens, so ~75% of the
    budget is never spent and evidence at pool ranks 41–120 never enters the
    window. #2976 measures the consequence — the gold is retrieved (54/55
    questions) and never admitted, and the reader refuses 98.2% of the time.

    THE RULE — BREADTH FIRST, THEN DEPTH. Admission is two-phase on purpose,
    and the order is a MEASURED choice (#2976, this lane's own probe):

    1. **Breadth** — walk the pool in RANK order admitting one hit at a time
       until ``breadth_share`` of the token budget is spent. Rank order is what
       puts the two anchor instances of an ordering question into the window
       (spread across sessions); admitting whole sessions FIRST instead
       concentrates the budget on the top two sessions and *displaces* gold
       that the plain rank walk had reached — measured on qid
       ``gpt4_59149c77``: whole-block-first admitted 2 → 1 gold hits while
       spending 31 items on 7 sessions.
    2. **Depth** — with the remaining budget, complete the sessions the
       breadth pass TOUCHED, in the order of their FIRST ADMITTED breadth hit
       (not their best pool rank: ``_try_admit`` is skip-and-continue, so the
       two orders differ whenever the breadth budget refuses a session's
       best-ranked hit), admitting each session's remaining pool hits as one
       contiguous block. This is the half that makes an admitted session mean
       *the whole session* (the oracle's advantage: it serves whole sessions,
       not fragments), and the half that a point-level window can never
       provide.

    A session that does not fit the remaining budget is SKIPPED, never
    terminal — a later (cheaper) session keeps its chance, the same
    skip-not-starve semantics ``assemble_context`` uses for oversized hits.

    ``item_cap`` stays available but is deliberately NOT the default: a caller
    that passes it re-imposes an item bound on top of the budget (this is what
    the historical ``tr_top_k=12`` did). ``None`` means the token budget is the
    only volume bound — also the field's pattern (Hindsight trims a token
    budget, not a fixed K; see
    ``docs/research/2026-09-11-decisions-2952-2976-competitor-evidence.md``).

    Token accounting is IDENTICAL to ``assemble_context`` (per-block whitespace
    words + the once-prepended ``Current Date:`` header, × 1.1 markup), so
    ``stats["words_used"]`` matches what ``render_context`` will emit and
    ``estimate_tokens(render_context(...))`` equals the assembly's own
    accounting. ``byte_cap`` keeps its ``assemble_context`` meaning: a hit (or
    a depth block) is dropped whole rather than split.

    ``stats`` (optional out-dict) reports the session-grain census —
    ``sessions_available`` / ``sessions_admitted`` / ``session_block_sizes`` /
    which bound dropped what (one counter per refusal class, plus
    ``stopped_by``) — so a measurement can tell "no session had any material"
    from "the budget was the binding constraint". That distinction is what
    #2976 turns on.

    ``stopped_by`` follows ``assemble_context``'s polarity: it names a bound
    only when that bound actually DROPPED a session block (precedence byte →
    token → item). A cap that was merely REACHED — the pool ended exactly on
    it — reports ``None``, because a caller tunes the knob it is told fired.
    """
    if max_context_tokens < 1:
        raise ValueError("max_context_tokens must be >= 1, got "
                         f"{max_context_tokens!r}")
    if not 0.0 < breadth_share <= 1.0:
        raise ValueError("breadth_share must be in (0, 1], got "
                         f"{breadth_share!r}")
    if item_cap is not None and item_cap < 1:
        raise ValueError(f"item_cap must be >= 1, got {item_cap!r}")
    if byte_cap is not None and byte_cap < 1:
        raise ValueError(f"byte_cap must be >= 1, got {byte_cap!r}")
    header_words = (len(f"Current Date: {question_date}".split())
                    if question_date else 0)
    header_bytes = (len(f"Current Date: {question_date}".encode()) + 2) \
        if question_date else 0
    breadth_budget = max(1, int(max_context_tokens * breadth_share))

    selected: list[dict] = []
    selected_ids: set = set()

    def _tok(h: dict) -> object:
        """Selection identity: the hit id when it has one, else object identity.

        An ``id``-less hit put ``None`` into ``selected_ids``, so every later
        id-less hit read as "already selected" and the depth pass silently
        completed NOTHING while the census reported no cap dropping anything —
        the reader got the breadth prefix and the drop counters all read 0.
        """
        hid = h.get("id")
        return hid if hid is not None else id(h)
    words = header_words
    bytes_used = header_bytes
    block_sizes: list[int] = []
    # #9741 review P2: ONE marker resolution per hit for this whole call — the
    # breadth admission, ``session_blocks``' admission and BOTH render passes
    # used to re-resolve it (four calls per hit), so ``BOUND_RENDER_OUTCOMES``
    # reported invocations rather than defective hits.
    markers = _SafeMarkerCache()
    outcomes_before = dict(BOUND_RENDER_OUTCOMES)

    def _try_admit(h: dict, *, budget: int) -> str:
        """Admit one hit whole-or-not-at-all under the CURRENT bounds.

        Returns the REFUSAL CLASS ("" when admitted) so the caller can count
        each bound separately: folding a byte-ceiling refusal into the token
        counter made ``stopped_by`` name ``token_cap`` while the byte ceiling
        was what kept material out — the mislabel this census exists to
        prevent.
        """
        nonlocal words, bytes_used
        if not markers.claim_text(h):
            return "no_claim_text"
        marker = markers.marker(h)
        block = _render_block(h, marker=marker)
        cost = len(block.split())
        if int((words + cost) * 1.1) > budget:
            return "token_cap"
        block_bytes = len(block.encode("utf-8")) + 2
        if byte_cap is not None and bytes_used + block_bytes > byte_cap:
            return "byte_cap"
        selected.append(h)
        selected_ids.add(_tok(h))
        words += cost
        bytes_used += block_bytes
        return ""

    # ── phase 1: BREADTH (rank order, the historical window, extended) ──
    # A breadth refusal is recorded with the bound that refused it, but it is
    # only a DROP if the depth pass does not put the hit back: the breadth phase
    # is deliberately capped at ``breadth_share``, so it refuses routinely and
    # depth then re-admits those hits from the same session blocks. Counting the
    # refusal at phase-1 time reported ``stopped_by="token_cap"`` on windows
    # where the budget never bound (depth recovered everything) — the false
    # positive this census exists to prevent. The counters are DERIVED from the
    # final selection, below.
    breadth_refused: list[tuple[str, object]] = []
    breadth_admitted = 0
    breadth_item_cap_cut = False
    for h in pool:
        if item_cap is not None and len(selected) >= item_cap:
            # the item bound actually CUT the pool only if a pool item is still
            # unexamined (a pool that ended at the bound dropped nothing)
            breadth_item_cap_cut = True
            break
        refusal = _try_admit(h, budget=breadth_budget)
        if not refusal:
            breadth_admitted += 1
        elif refusal in ("token_cap", "byte_cap"):
            breadth_refused.append((refusal, _tok(h)))
    # ── phase 2: DEPTH (complete the sessions breadth touched, whole-or-skip) ──
    # The session MEMBERSHIP comes from :func:`session_blocks` (ONE grouping
    # implementation, so the assembler and the tested primitive cannot drift),
    # but the VISIT ORDER is first-admitted-breadth-rank — NOT session_blocks'
    # best-pool-rank order. The two differ because ``_try_admit`` is
    # skip-and-continue: a session's best-ranked hit can be refused by the
    # breadth budget while a later hit of the same session is admitted after
    # another session's. Visiting by best-pool-rank would then complete a
    # DIFFERENT session than this docstring promises whenever the depth budget
    # binds — which is the measured case.
    breadth_hits = list(selected)
    # FIRST ADMITTED breadth rank per session — the order the depth pass
    # visits them in. `session_blocks` alone orders by BEST POOL rank, and the
    # two differ: `_try_admit` is skip-and-continue, so a session's best-ranked
    # hit can be refused by the budget while a later hit of the same session is
    # admitted after another session's. Visiting by best-pool-rank would then
    # complete a DIFFERENT session than the documented rule promises whenever
    # the depth budget binds (the measured case: 7 749 of 8 000 tokens).
    first_breadth_rank: dict[tuple[str, object], int] = {}
    for i, h in enumerate(breadth_hits):
        first_breadth_rank.setdefault(
            _session_admission_key(h, session_key=session_key,
                                   index_key=index_key), i)
    blocks = session_blocks(pool, session_key=session_key,
                            index_key=index_key, admit=markers.claim_text)
    blocks.sort(key=lambda b: first_breadth_rank.get(
        _session_admission_key(b[0], session_key=session_key,
                               index_key=index_key), len(pool)))
    depth_dropped_by_item_cap = 0
    depth_dropped_by_token_cap = 0
    depth_dropped_by_byte_cap = 0
    depth_admitted = 0
    depth_by_session: dict[tuple[str, object], list[dict]] = {}
    for block in blocks:
        key = _session_admission_key(block[0], session_key=session_key,
                                     index_key=index_key)
        if key not in first_breadth_rank:
            continue
        extra = [h for h in block if _tok(h) not in selected_ids]
        if not extra:
            continue
        # whole-session-or-skip: a session's remaining material is admitted as
        # ONE block or not at all, so a completed session is never half
        # completed.
        rendered = [_render_block(h, marker=markers.marker(h)) for h in extra]
        cost = sum(len(b.split()) for b in rendered)
        block_bytes = sum(len(b.encode("utf-8")) + 2 for b in rendered)
        if item_cap is not None and len(selected) + len(extra) > item_cap:
            depth_dropped_by_item_cap += 1
            continue
        if int((words + cost) * 1.1) > max_context_tokens:
            depth_dropped_by_token_cap += 1
            continue
        if byte_cap is not None and bytes_used + block_bytes > byte_cap:
            depth_dropped_by_byte_cap += 1
            continue
        depth_by_session[key] = extra
        for h in extra:
            selected.append(h)
            selected_ids.add(_tok(h))
        words += cost
        bytes_used += block_bytes
        depth_admitted += 1
        block_sizes.append(len(extra))
    # ── output order: rank order, with each session's depth block adjacent to
    # that session's LAST breadth hit (the completed session reads as one
    # contiguous unit, while the breadth window keeps its rank order) ──
    last_breadth_index: dict[tuple[str, object], int] = {}
    for i, h in enumerate(breadth_hits):
        last_breadth_index[_session_admission_key(
            h, session_key=session_key, index_key=index_key)] = i
    ordered: list[dict] = []
    for i, h in enumerate(breadth_hits):
        ordered.append(h)
        key = _session_admission_key(h, session_key=session_key,
                                     index_key=index_key)
        if last_breadth_index.get(key) == i and key in depth_by_session:
            ordered.extend(depth_by_session[key])
    # A breadth refusal that depth did NOT put back is a real drop (derived
    # here, after the depth pass, so a recovered hit is never counted).
    breadth_dropped_by_token_cap = sum(
        1 for cls, tok in breadth_refused
        if cls == "token_cap" and tok not in selected_ids)
    breadth_dropped_by_byte_cap = sum(
        1 for cls, tok in breadth_refused
        if cls == "byte_cap" and tok not in selected_ids)
    if stats is not None:
        # `stopped_by` names the bound that ACTUALLY dropped a block, and each
        # drop class keeps its own counter: reporting an item-cap drop as a
        # token-cap drop is exactly the mislabel this census exists to prevent
        # (the #2976 argument is "the ITEM cap binds and the token budget is
        # unused" — a census that cannot say `item_cap` cannot support it).
        # ONLY a bound that actually dropped something can be `stopped_by`: a
        # cap that was merely REACHED (the depth pass landing exactly on it, or
        # the pool ending there) dropped nothing, and reporting it would make
        # the field the #2976 argument rests on produce a false positive. The
        # BREADTH token budget is a drop counter too — omitting it reported
        # `None` ("no bound dropped anything") on windows where it refused
        # candidates, which is why it is consulted alongside the depth caps.
        stopped_by = (
            "byte_cap" if (depth_dropped_by_byte_cap
                           or breadth_dropped_by_byte_cap) else
            "token_cap" if (depth_dropped_by_token_cap
                             or breadth_dropped_by_token_cap)
            else "item_cap" if (depth_dropped_by_item_cap or breadth_item_cap_cut)
            else None)
        stats.update({
            "items_selected": len(selected),
            "breadth_items": breadth_admitted,
            "breadth_budget_tokens": breadth_budget,
            "sessions_available": len(blocks),
            "sessions_admitted": len({_session_admission_key(
                h, session_key=session_key, index_key=index_key)
                for h in selected}),
            "sessions_completed": depth_admitted,
            "session_block_sizes": block_sizes,
            "bytes_used": bytes_used,
            "words_used": words,
            "dropped_by_breadth_bound": (breadth_dropped_by_token_cap
                                          + breadth_dropped_by_byte_cap),
            "dropped_by_breadth_token_cap": breadth_dropped_by_token_cap,
            "dropped_by_breadth_byte_cap": breadth_dropped_by_byte_cap,
            "breadth_item_cap_cut": breadth_item_cap_cut,
            "dropped_sessions_by_item_cap": depth_dropped_by_item_cap,
            "dropped_sessions_by_token_cap": depth_dropped_by_token_cap,
            "dropped_sessions_by_byte_cap": depth_dropped_by_byte_cap,
            "byte_cap": byte_cap,
            "stopped_by": stopped_by,
            # #9741 review P2: what THIS call measured, per HIT
            "bound_render_outcomes": {
                key: value - outcomes_before.get(key, 0)
                for key, value in BOUND_RENDER_OUTCOMES.items()
            },
        })
    return ordered



def render_context(hits: list[dict], *, question_date: str | None = None) -> str:
    """Render annotated hits as the reader-facing context text.

    Shared by LLM readers (their prompt input) and the token estimator so
    ``context_tokens`` always matches what the reader actually consumed.

    The rendering follows the OFFICIAL LongMemEval gen.py shape: a
    ``Current Date: {question_date}`` header (the question's date, needed to
    answer temporal-reasoning questions — "how many days ago") and a
    per-session date annotation on every chunk. Without these, TR questions
    are structurally unanswerable (TR ≈ 0% regardless of retrieval) — P1
    #1144.

    #1367: hits carrying the promoted supersession state (superseded_by /
    supersedes — #1353 D8) are annotated so the reader sees "this statement
    replaced that one": a superseded hit is marked ``[SUPERSEDED BY:
    <newest superseding claim>]`` and a superseding hit ``[SUPERSEDES:
    <replaced claims>]`` (the superseding claim's content is included via
    its snippet; when the superseding point is itself in the hits its full
    content renders too). Hits without the state render byte-identically.

    R1 #1540: per-hit rendering is the shared ``_render_block`` (the token
    budget uses the identical accounting), so ``context_tokens`` always
    matches what the reader consumed. Output is byte-identical to pre-R1
    for non-chunk hits.
    """
    text = "\n\n".join(_render_block(h) for h in hits)
    if question_date:
        text = f"Current Date: {question_date}\n\n{text}"
    return text


def _stored_marks(h: dict) -> dict[str, bool]:
    """Product-native mark fallback: a stored ``has_answer`` hit (the mark
    the extractor/ingest wrote) is treated as source-session evidence. The
    precise verbatim/raw-chunk/answer-string classes require read-time
    provenance the product does not recompute by default — callers with
    richer marks (the eval's dataset-derived recompute) inject ``mark_for``
    instead."""
    return {
        "source_session": bool(h.get("has_answer")),
        "verbatim": False,
        "raw_chunk": False,
        "answer_string": False,
    }


def apply_evidence_boost(
    pool: list[dict],
    *,
    mark_for: Callable[[dict], dict[str, bool]] | None = None,
    boost_answer_string: float = DEFAULT_EVIDENCE_BOOST_ANSWER_STRING,
    boost_verbatim: float = DEFAULT_EVIDENCE_BOOST_VERBATIM,
    boost_source: float = DEFAULT_EVIDENCE_BOOST_SOURCE,
) -> tuple[list[dict], dict[str, Any]]:
    """C2 (#1745): evidence-mark rank boost over the deduped pool.

    Marked hits (marks never influence RRF ranking — the fused score is
    content-similarity-only) move up by a stable rank offset so they can
    surface into the top-k the reader sees. The boost is a RANK re-scaling,
    NOT an RRF-score multiplier (annotated hits drop ``scores.rrf`` — there
    is no score to multiply): ``scaled_rank = original_index / factor``
    with factor 1.0 unmarked, ``boost_source`` for source-session-only
    marks, ``boost_verbatim`` for verbatim/raw-chunk marks,
    ``boost_answer_string`` for the #1763 answer-string mark (d). Placement
    is position-ceiling promotion (Horn's greedy): hits are processed in
    descending scaled-priority order and each takes the LARGEST free
    position <= its ceiling, where the ceiling is the ORIGINAL pool index
    for marked hits and unconstrained for unmarked hits. Properties:
      * position-ceiling — never demotes a marked hit below its original
        pool index (a dense run of higher-factor marked hits cannot push
        a lower-factor marked hit out of the top-k it occupied pre-boost),
      * never reorders within a boost class (same factor -> monotonic)
        and never reorders unmarked hits (relative order preserved),
      * bounded — no negative ranks, every hit lands in [0, n).

    #1945: the answer_string mark (d) is a FIRST-CLASS boost class with
    the STRONGEST multiplier (>= verbatim's) — it is the honest "this
    point contains the gold answer" signal. Class priority: answer_string
    (strongest) > verbatim/raw_chunk > source_session > unmarked. A stored
    ``has_answer`` hit with no read-time mark still falls back to the
    source class (conservative).

    ``mark_for`` supplies the per-hit marks (``{"source_session": bool,
    "verbatim": bool, "raw_chunk": bool, "answer_string": bool}``). Default
    None → the product's stored-mark fallback (``_stored_marks``); the eval
    injects its read-time recompute (``evidence.mark_for_question``) so the
    verbatim-vs-source split is recomputed from the question's answer turns
    and gold answer at retrieval time — no graph change needed.

    OFF by default in the product (the #1745 fail-safe default): the
    caller opts in (the eval's ``TORTOISE_LME_EVIDENCE_BOOST`` / explicit
    flag). Placement contract: the caller applies this BEFORE computing
    recall@k so the reported recall is honestly "recall over the boosted
    pool"; the pre-boost ranking rides back in
    ``stats["pre_boost_ranked_ids"]`` for the pre/post ablation.

    Returns ``(boosted_pool, stats)``; ``stats`` carries the per-class
    multiplier, the mark census and the pre-boost id order.
    """
    # factor domain guard: a boost factor < 1.0 is a rank DIVISION — 0.0 is
    # a ZeroDivisionError and a negative factor silently inverts the pool
    # order. Non-finite values (NaN/Inf) are rejected the same way (a NaN
    # passes the < 1.0 comparison and would poison every sort key; inf
    # would zero every key and make the boost a silent no-op). Reject
    # loudly at the function boundary (env/CLI layers clamp >= 1.0
    # independently; this is the last line).
    if not (math.isfinite(boost_answer_string) and boost_answer_string >= 1.0) \
            or not (math.isfinite(boost_verbatim) and boost_verbatim >= 1.0) \
            or not (math.isfinite(boost_source) and boost_source >= 1.0):
        raise ValueError(
            "evidence-boost multipliers must be >= 1.0 and finite (a "
            "rank-scaling division), got answer_string="
            f"{boost_answer_string!r} verbatim={boost_verbatim!r} "
            f"source={boost_source!r}")
    if mark_for is None:
        mark_for = _stored_marks
    census = {"source_session": 0, "verbatim": 0, "raw_chunk": 0,
              "answer_string": 0}
    scored: list[tuple[dict, float, int]] = []
    marked_by_idx: dict[int, bool] = {}
    for i, h in enumerate(pool):
        marks = mark_for(h)
        for mk in census:
            if marks.get(mk):
                census[mk] += 1
        # #1945: the answer-string class is the strongest signal (the
        # point carries the GOLD ANSWER) and takes priority over the
        # verbatim/raw-chunk provenance classes.
        if marks.get("answer_string"):
            factor = boost_answer_string
        elif marks.get("verbatim") or marks.get("raw_chunk"):
            factor = boost_verbatim
        elif marks.get("source_session") or h.get("has_answer"):
            factor = boost_source
        else:
            factor = 1.0
        scored.append((h, i / factor, i))
        marked_by_idx[i] = factor > 1.0
    # Position-ceiling promotion: the plain ascending sort let a dense run
    # of higher-factor marked hits (verbatim chunks, x1.5) pass a
    # lower-factor marked hit (source point, x1.15) and DEMOTE it below its
    # original pool index — the reproduced counter-example moved the point
    # 19 -> 22, out of top-20 (evidence_recall@20 dropped 1 -> 0 with the
    # boost ON). Horn's greedy: process hits in DESCENDING scaled-priority
    # order (for unmarked hits the scaled key IS the pool index, so they
    # run in descending index order) and assign each hit the LARGEST free
    # position <= its ceiling — original index for marked hits,
    # unconstrained for unmarked. Properties (verified by brute force):
    #   (a) marked hits never land below their original index;
    #   (b) unmarked relative order preserved (descending processing +
    #       largest-free assignment = strictly decreasing slots);
    #   (c) order within a boost class preserved (same argument).
    n = len(pool)
    free = list(range(n))
    placement: dict[int, tuple[dict, float, int]] = {}
    for h, key, i in sorted(
            scored, key=lambda x: (-x[1], -x[2])):
        ceiling = i if marked_by_idx[i] else n  # +inf ~ n: always satisfiable
        pos = max(p for p in free if p <= ceiling)
        free.remove(pos)
        placement[pos] = (h, key, i)
    scored = [placement[p] for p in range(n)]
    stats: dict[str, Any] = {
        "applied": True,
        "boost_answer_string": boost_answer_string,
        "boost_verbatim": boost_verbatim,
        "boost_source": boost_source,
        "marks_census": census,
        "pre_boost_ranked_ids": [h["id"] for h in pool],
        "moved": sum(1 for _, _, i in scored
                      if _rank_delta(scored, i)),
    }
    return [h for h, _, _ in scored], stats


def _rank_delta(scored: list[tuple[dict, float, int]], orig_index: int) -> bool:
    """True when the hit with original pool index ``orig_index`` moved to a
    strictly earlier position after the boost (the ``moved`` counter)."""
    new_pos = next(pos for pos, (_, _, i) in enumerate(scored)
                   if i == orig_index)
    return new_pos < orig_index


# ═══════════════════════════════════════════════════════════════════════════
# Slice A (#2683, epic #2080): evidence-package assembly — collapse a fact's
# own-source duplicates, dedup cross-item near-dupes, then order the package
# (D3 hit-type tiers: statement Points, then turn Points, then raw chunks;
# the #1763/#1945 value mark breaks ties INSIDE a tier, then relevance order,
# recency tiebreak).
# ---------------------------------------------------------------------------
# The measured regression the wave attacks (docs/scoping/2026-09-09-evidence-
# assembly-wave.md §5 Slice A): the reader context floods with near-duplicate
# evidence — a distilled point + its own source raw chunks + its source turns
# all restate the same fact, each occupying a window slot. The reader window
# is a FROZEN measurement lens (never a change target); the EVIDENCE PACKAGE
# handed to it is the product. (#4105 later reopens the WINDOW itself for the
# ask lane specifically — the caps are now resolved in tandem,
# 200/400/200/16000/128000 bytes (#4235 applies the SDK's ``limit*2``
# candidate floor to the pool) — while this wave's own thesis stands: the
# package, not the window, is where the assembly work invests.) These helpers
# build that package over the
# annotated pool (pure functions over hit dicts — no graph dependency, so
# the eval, MCP/SDK consumers and hermetic tests share the identical code).
#
# The collapse is deterministic + hermetic by construction: it keys on the
# provenance fields the ingest wrote (``source_turn_id`` / verbatim ``quote``
# containment — R1 #1540 keeps the raw chunk text, E3 #1535 writes the
# point→source-turn link) and on normalized content overlap — NEVER an LLM or
# an embedder. Arm posture: tri-state fail-safe OFF (only an explicit flag or
# the env enables it — the #1745 default decision); the OFF path never calls
# these helpers (byte-identical).
# ═══════════════════════════════════════════════════════════════════════════

#: Slice A (#2683): max verbatim source refs a single fact package keeps in
#: the reader window (the point + at most ONE source chunk/turn — the scope's
#: "one fact occupies one slot" bound).
DEFAULT_PACKAGE_MAX_VERBATIM = 1

#: Slice A (#2683): min token-overlap (shared / smaller set, stopword-stripped
#: normalized tokens) for a NEAR-VERBATIM restatement to count as the same
#: fact. 0.9 on the shorter side = the same claim restated; a same-frame
#: DIFFERENT-VALUE claim ("the tea set cost 300" vs "cost 400" — the MR
#: aggregation numerator Slice B protects) shares only ~0.8-0.875 of its
#: content (the differing value token drops the shared fraction below 0.9)
#: and stays DISTINCT. Exact normalized-content equality is always the same
#: fact. Never an LLM (deterministic + hermetic).
DEFAULT_PACKAGE_VERBATIM_OVERLAP = 0.9

#: Slice A (#2683): min token-overlap for the same-SOURCE-TURN / same-QUOTE
#: leg — two statements distilled from the SAME source turn (same
#: ``source_turn_id``, E3 #1535) whose verbatim QUOTES also overlap are
#: duplicate extractions of one utterance (the same quote span ⇒ the same
#: fact; two distinct claims from one turn carry distinct quote spans —
#: different values never collapse).
DEFAULT_PACKAGE_SAME_TURN_OVERLAP = 0.75

#: The role-bracket shape the deterministic leg writes turn points as (E3
#: #1535) — used to strip the bracket before verbatim containment compares a
#: turn's text against its source chunk's text (the chunk stores "Role: …",
#: the turn point "[role] …").
_ROLE_PREFIX_RE = re.compile(r"^\[(user|assistant|system|tool|unknown)\]\s*",
                             re.IGNORECASE)


def is_turn_echo_id(session_id, point_id) -> bool:
    r"""True for one of ``session_id``'s own turn echoes (``{session_id}_t{i}``).

    #4509: the CANONICAL session-turn identity predicate — one home, consumed
    by the retrieval-layer pre-truncation exclusion (``tortoise/sdk.py::
    tortoise_fts_query(exclude_turn_echo_session=…)``), which the S3
    link-before-create prior lookup opts into (``tortoise/extractor_v2.py``).
    The match is
    ``\A{session_id}_t\d+\Z`` (``re.fullmatch``) — NOT a shape test, and NOT
    ``str.isdigit`` (``isdigit()`` also accepts category-No numerics such as
    ``²``);
    ``fullmatch`` is deliberately stricter than the graded layer's
    ``_turn_id_pattern`` + ``.match`` (whose ``$`` accepts one trailing
    newline). Stricter can only MISS a drop, never lose a real prior. False
    whenever the session id is unknown, so a caller that cannot name its
    session never drops a row (``retrieval.py``'s D3 decision: the shape of an
    id is not evidence that a capture happened)."""
    if not session_id or not point_id:
        return False
    return bool(re.fullmatch(
        rf"{re.escape(str(session_id))}_t\d+", str(point_id)))


def is_turn_echo_row(session_id, row: dict) -> bool:
    """This session's turn ID **and** a turn marker on the row (#4509).

    The id is the reliable turn/claim discriminator (``runner._turn_id_pattern``'s
    identity). The marker is EITHER the production turn kind
    (``point_kind == "event"`` — what ``capture_session`` stamps on every turn
    Point, ``tortoise/sdk.py``) OR the ``[role] …`` transcript prefix
    (``_ROLE_PREFIX_RE``, :func:`_is_turn_point`'s content leg). The kind leg is
    what keeps a capture whose role is not in the prefix allowlist from
    silently retaining its own echoes: ``_normalize_turn_role`` passes ANY role
    string through, so a ``[developer] …`` / ``[human] …`` turn matches no
    alternation.

    Requiring a marker at all is what keeps a caller-minted Point — whose id
    merely sits in the session's turn namespace, the class
    ``tests/test_d3_session_identity.py`` documents as reachable — in the
    prior set."""
    if not is_turn_echo_id(session_id, row.get("id")):
        return False
    if row.get("point_kind") == TURN_POINT_KIND:
        return True
    content = row.get("content")
    return bool(_ROLE_PREFIX_RE.match(str(content or "").strip()))


_PACKAGE_STOPWORDS = frozenset({
    "a", "an", "the", "and", "or", "but", "if", "then", "else", "of",
    "to", "in", "on", "at", "for", "with", "from", "by", "about",
    "is", "are", "was", "were", "be", "been", "being", "do", "does",
    "did", "it", "this", "that", "these", "those", "i", "we", "you",
    "he", "she", "they", "me", "my", "our", "your", "their",
    "yes", "so", "as", "than", "now",
    # NB: "not"/"no" are DELIBERATELY absent (P2 #2687 review): negation
    # is semantic content for a fact-dedup tokenizer — "did not cost 300"
    # must never normalize to "cost 300".
})


#: Fact-critical token classes (P1 #2687 review): a collapse that would
#: merge two texts differing in ANY of these is an information-loss bug —
#: values, currencies, units, quantities and dates are the aggregation
#: numerator Slice B protects. Ratio-based overlap can only merge
#: restatements whose differing tokens are synonym-level; if the differing
#: set contains a fact-critical token the claims are DIFFERENT facts.
_NUMERIC_TOKEN_RE = re.compile(r"^[+-]?\d+(?:[.,]\d+)*$")
_CURRENCY_PREFIX_RE = re.compile(r"^[$£€¥]")
_UNIT_WORDS = frozenset({
    "dollars", "dollar", "bucks", "pounds", "pound", "quid", "euros",
    "euro", "yen", "cents", "cent", "percent", "percentage", "points",
    "point", "km", "miles", "mile", "meters", "meter", "feet", "foot",
    "inches", "inch", "kgs", "kg", "lbs", "grams", "gram",
    "liters", "liter", "hours", "hour", "minutes", "minute", "seconds",
    "second", "days", "day", "weeks", "week", "months", "month",
    "years", "year", "times", "time", "degrees", "degree", "items",
    "item", "prices", "price", "cost", "costs", "worth",
    "amount", "total", "sum", "count", "number", "qty", "quantity",
})
_NEGATION_WORDS = frozenset({"not", "no", "never", "neither", "nor",
                             "cannot", "can't", "didnt", "doesnt",
                             "doesn't", "don't"})


def _token_is_fact_critical(tok: str) -> bool:
    """Slice A: True when ``tok`` changes a fact if it differs between two
    otherwise-similar claims: a number, a currency-denominated amount, a
    unit/quantity word, or a negation. (Dates: numeric forms are caught by
    the numeric class; month/weekday names are a documented residual.)"""
    if _NUMERIC_TOKEN_RE.match(tok) or _CURRENCY_PREFIX_RE.match(tok):
        return True
    if tok in _UNIT_WORDS or tok in _NEGATION_WORDS:
        return True
    # plural/possessive numeric artifacts ("300s", "400's") normalize to
    # digits + suffix — the digit prefix is still a value difference.
    return bool(re.match(r"^[+-]?\d+(?:[.,]\d+)*[a-z']*$", tok))


def _differing_tokens(a_toks: set[str], b_toks: set[str]) -> set[str]:
    """Slice A: the symmetric-difference token set of two normalized
    contents. If ANY member is fact-critical, the claims differ in a value/
    negation/unit dimension → they are distinct facts regardless of how
    much content they share (the P1 #2687 value-safety guard)."""
    return (a_toks - b_toks) | (b_toks - a_toks)


def _pkg_norm(text: str) -> str:
    """Slice A: case/whitespace + PUNCTUATION-normalized verbatim form
    (mirrors the eval's ``evidence._normalize`` — deterministic, hermetic).
    Punctuation becomes whitespace so "300 dollars," and "300 dollars"
    tokenize identically for overlap AND containment legs (the role bracket
    survives here — ``_verbatim_core`` strips it before the containment
    compare). CURRENCY SYMBOLS ARE CONTENT (P2 #2687 review): "£300",
    "$300" and "300" are different amounts — the symbol must not be
    erased by the punctuation strip."""
    t = re.sub(r"[^\w\s\[\]$£€¥]", " ", str(text or ""))
    return re.sub(r"\s+", " ", t.lower()).strip()


def _pkg_tokens(text: str) -> set[str]:
    """Slice A: stopword-stripped content tokens of ``text`` (the product's
    own local set — importing the eval's stopword list would invert the
    layering; the vocabulary is content words only, which is what a
    restatement shares)."""
    return {t for t in _pkg_norm(text).split()
            if t not in _PACKAGE_STOPWORDS and len(t) > 1}


def _pkg_overlap(a: str, b: str) -> float:
    """Slice A: min-denominator content-token overlap — the SHORTER text's
    coverage decides restatement (a 200-char point restating a 40-char
    source quote shares 40/40 = 1.0, not 40/200 = 0.2)."""
    ta, tb = _pkg_tokens(a), _pkg_tokens(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / min(len(ta), len(tb))


def _pkg_differ_value_critical(a: str, b: str) -> bool:
    """Slice A P1 guard (#2687 review): do ``a`` and ``b`` differ in a
    fact-critical dimension (a number, currency amount, unit/quantity word,
    or negation)? The ratio legs may only merge RESTATEMENTS (synonym-level
    differing tokens); a same-frame different-VALUE claim ("cost 300" vs
    "cost 400") is a different fact no matter how much content it shares —
    on production-length quotes (20-35 tokens) the ratio alone is NOT a
    safe value guard (the reviewer's measured 300-vs-400 collapse)."""
    ta, tb = _pkg_tokens(a), _pkg_tokens(b)
    if not ta or not tb:
        return False
    return any(_token_is_fact_critical(t)
               for t in _differing_tokens(ta, tb))


def _pkg_session(h: dict) -> str:
    """Slice A: a hit's session identity — :func:`ask_session_key`, the
    same bucket key the ask lane passes ``dedup_pool`` (snake
    ``session_id``, then the camel ``sessionId`` the fetch populates (#4155),
    then ``session_date``, then the lme index fallback). Distinct IDENTIFIED
    sessions never share a bucket; hits carrying NONE of the keys share the
    single bucket ``idx:-1`` (see :func:`session_key_of`, the retrieval-pool
    authority; the same collapse is tracked in #3591)."""
    return ask_session_key(h)


def _pkg_turn_key(h: dict) -> str:
    """Slice A: a hit's ``source_turn_id`` as a COMPARABLE key, presence-gated.

    ⛔ Not ``str(h.get("source_turn_id") or "")``: the turn index is **0-based**
    (``commit_schema`` ``source_turn_id: int | None = Field(ge=0)``;
    ``extractor_v2`` mints it with ``enumerate(conversation)``), so turn ``0`` is
    a real turn and ``or ""`` erased it — the FIRST turn of every session could
    never collapse through the same-source-turn leg. Absent means absent
    (``None``, or the empty string FalkorDB's ``coalesce`` yields); ``0`` means
    the first turn.
    """
    v = h.get("source_turn_id")
    return "" if v is None else str(v)


def _is_turn_point(h: dict) -> bool:
    """Slice A: True for a verbatim source TURN point (kind ``event`` or a
    ``[role] …`` content — the shape the deterministic leg writes turns as).
    Distinguished from a distilled statement so own-source turns can collapse
    INTO their distilled point instead of standing as a duplicate slot.

    ⚠️ DELIBERATELY BROADER than ``session_reinjection._TURN_SHAPE_FILTER``,
    which needs BOTH conjuncts. This OR classifies a non-turn ``event``
    point (the hosted demo/dashboard seed, which WROTE no ``is_episodic``
    before #10000 stopped it writing ``event`` at all) as a turn. That is NOT
    harmless any more, and this docstring said it was
    until #9092: D3 made the predicate an ORDERING key as well as a
    collapse/slot key (``_package_type_tier``), so every ``point_kind ==
    "event"`` hit — including one on a graph the demo seed populated before
    #10000 — is filed in the
    MIDDLE (turn) tier and ordered BEHIND every distilled statement. That is
    intended: an ``event`` point is verbatim-event-shaped, not a distilled
    claim, so it belongs with the turns rather than leading the window — and
    the tier only DEMOTES it, never drops it (membership and the pool recall
    surface are untouched). The conjunct predicate stays the rule for the C4
    FETCH; the tier deliberately reuses this broad OR so the sort tier is the
    exact complement of the pass-1/pass-2 partition (a narrower predicate
    here would file a hit that pass 2 treats as a SOURCE in the statement
    tier — see ``_package_type_tier``).
    """
    return (h.get("point_kind") == TURN_POINT_KIND
            or bool(_ROLE_PREFIX_RE.match(str(h.get("content") or ""))))


def _verbatim_core(h: dict) -> str:
    """Slice A: the verbatim content of a source ref hit (raw chunk or turn),
    with a leading role bracket stripped so chunk-vs-turn containment
    compares the actual utterance (the chunk stores "Role: …" lines, the
    turn point "[role] …")."""
    text = str(h.get("content") or "")
    return _ROLE_PREFIX_RE.sub("", text, count=1)


def _is_own_source(chunk_or_turn: dict, point: dict) -> bool:
    """Slice A: is ``chunk_or_turn`` the ``point``'s OWN source restatement?
    Deterministic provenance proxy on the annotated surface:
      * the raw chunk whose verbatim text CONTAINS the point's anchored
        quote (the D3/M6 quote is verbatim from the source turn, and the
        chunk is the windowed verbatim transcript that turn lives in), or
      * the turn node whose id the point records as ``source_turn_id``
        (E3 #1535 writes the point→source-turn link), or
      * a turn whose verbatim text contains the quote.
    The quote-containment leg requires a non-empty quote (no quote → the
    point has no verbatim provenance to collapse onto — leave it standalone).
    Same-session: a point's own source chunk/turn always shares its session.
    """
    q = _pkg_norm(str(point.get("quote") or ""))
    if not q:
        return False
    if _pkg_session(chunk_or_turn) != _pkg_session(point):
        return False
    if chunk_or_turn.get("id") and chunk_or_turn["id"] == point.get(
            "source_turn_id"):
        return True
    core = _verbatim_core(chunk_or_turn)
    return bool(core) and q in _pkg_norm(core)


def _same_fact(a: dict, b: dict) -> bool:
    """Slice A: do two distilled/statement hits restate the SAME fact?
    Deterministic, hermetic, no model:
      * EXACT restatement — normalized content equality (the same statement
        re-extracted verbatim, any session),
      * NEAR-VERBATIM restatement — min-denominator content overlap ≥
        ``DEFAULT_PACKAGE_VERBATIM_OVERLAP`` (the same claim restated
        near-word-for-word),
      * same SOURCE TURN (``source_turn_id`` equal — E3 #1535) AND the
        verbatim ``quote`` spans overlap ≥ ``DEFAULT_PACKAGE_SAME_TURN_OVERLAP``
        — duplicate extractions of ONE utterance: the same quote span means
        the same fact even when the surrounding content is rephrased. Two
        distinct claims distilled from one turn carry DIFFERENT quote spans
        (different values/objects) and never collapse (the aggregation
        numerator Slice B protects). This leg is content-overlap-independent
        by design: extractors can rephrase the wrapper while anchoring the
        same verbatim quote.
    Value safety: a same-frame different-value claim ("cost 300" vs
    "cost 400") shares only ~0.8-0.875 content (< 0.9) and its quote spans
    overlap 2/3 ≈ 0.667 (< 0.75) — it survives as its own slot. No
    LLM/embedder anywhere (hermetic-testable)."""
    ca = _pkg_norm(str(a.get("content") or ""))
    cb = _pkg_norm(str(b.get("content") or ""))
    if ca and ca == cb:
        return True
    # Content ratio leg (P1 #2687 review): near-verbatim restatement
    # collapses ONLY when the differing tokens are synonym-level — a
    # fact-critical differing token (number / currency / negation) means
    # DIFFERENT facts and refuses the ratio leg even at ≥0.9 on
    # production-length quotes (the (n-1)/n math only protects toy frames).
    ov = _pkg_overlap(ca, cb)
    if ov >= DEFAULT_PACKAGE_VERBATIM_OVERLAP:
        return not _pkg_differ_value_critical(ca, cb)
    # Same-SOURCE-TURN leg (independent of content overlap — duplicate
    # extractions of ONE utterance can rephrase the surrounding content
    # widely while anchoring the same quote span): same ``source_turn_id``
    # (E3 #1535) AND the verbatim ``quote`` spans overlap ≥
    # ``DEFAULT_PACKAGE_SAME_TURN_OVERLAP`` — the same quote span means the
    # same fact. The content guard above does NOT gate this leg: two
    # extractions of one utterance may restate the value in words in the
    # content while the quote carries the number. Two distinct claims from
    # one turn carry DIFFERENT quote spans (different values/objects) and
    # never collapse (the aggregation numerator Slice B protects); a same-
    # turn quote pair that itself differs in a value is refused by the
    # quote-value guard below.
    at = _pkg_turn_key(a)
    bt = _pkg_turn_key(b)
    if not (at and at == bt):
        return False
    qa = str(a.get("quote") or "")
    qb = str(b.get("quote") or "")
    if not (qa and qb):
        return False
    if _pkg_differ_value_critical(qa, qb):
        return False
    return _pkg_overlap(qa, qb) >= DEFAULT_PACKAGE_SAME_TURN_OVERLAP


#: #1945 mark classes (strongest → weakest) — the WITHIN-tier tiebreak.
#: #9092 / D3: these no longer pick the tier. They order an anchor against
#: its TIER PEERS only, so `raw_chunk`-marked chunks still lead other chunks
#: without ever being lifted over a distilled statement.
_PACKAGE_VALUE_CLASSES = ("answer_string", "verbatim", "raw_chunk")

#: D3 (epic #2281) read-preference tiers, primary key of the package order:
#: a distilled STATEMENT Point leads (0), then a verbatim source TURN Point
#: (1), then a raw chunk (2). ``is_raw_chunk`` is tested BEFORE
#: ``_is_turn_point`` so a chunk can never be classified as a turn.
_PACKAGE_TYPE_STATEMENT = 0
_PACKAGE_TYPE_TURN = 1
_PACKAGE_TYPE_CHUNK = 2


def _package_type_tier(h: dict) -> int:
    """D3 (#2281): the anchor's HIT-TYPE tier — statement < turn Point <
    raw chunk. This is the primary ordering key; the anchor's pool rank never
    crosses a tier boundary.

    ⚠️ The turn leg reuses :func:`_is_turn_point`, which is deliberately
    broader than the C4 fetch's conjunct predicate (any ``point_kind ==
    "event"`` counts, including a demo/dashboard ``event`` point seeded before
    #10000, which wrote no ``is_episodic``). That breadth is REQUIRED here:
    pass 2 partitions
    ``sources`` with the same predicate, so a narrower tier predicate would
    file a hit that pass 2 treats as a source in the STATEMENT tier and the
    sort key would disagree with the package membership. The consequence —
    a non-turn ``event`` point is demoted behind the statements — is
    deliberate and stated on ``_is_turn_point``.
    """
    if is_raw_chunk(h):
        return _PACKAGE_TYPE_CHUNK
    if _is_turn_point(h):
        return _PACKAGE_TYPE_TURN
    return _PACKAGE_TYPE_STATEMENT


def _package_tier(h: dict, mark_for: Callable[[dict], dict[str, bool]] | None
                  ) -> tuple[int, int, int]:
    """Slice A + D3 (#9092): the package's ordering key =
    ``(hit-type tier, value-mark tiebreak, pool rank)``.

    The HIT TYPE picks the tier (D3: statement Points, then turn Points, then
    raw chunks). The #1763/#1945 value mark (``answer_string`` / ``verbatim``
    / ``raw_chunk``) breaks ties INSIDE a tier — 0 when the anchor carries
    one, 1 otherwise — so an exact-value statement still leads its unmarked
    peers and a marked chunk still leads its fellow chunks, while neither can
    be lifted across a tier boundary. The rank tiebreaks last, by the
    anchor's original pool position (relevance)."""
    marks = mark_for(h) if mark_for is not None else _stored_marks(h)
    marked = 0 if any(marks.get(cls) for cls in _PACKAGE_VALUE_CLASSES) else 1
    return (_package_type_tier(h), marked, h.get("_pkg_rank", 0))


def package_evidence_pool(
    pool: list[dict], *,
    mark_for: Callable[[dict], dict[str, bool]] | None = None,
    max_verbatim: int = DEFAULT_PACKAGE_MAX_VERBATIM,
) -> tuple[list[dict], dict[str, Any]]:
    """Slice A (#2683): build the reader's EVIDENCE PACKAGE from the annotated
    pool — collapse + dedup + order, pure and hermetic.

    Two passes (order-independent collapse — a raw chunk/turn ranked ABOVE
    its distilled point must still collapse INTO it, not stand alone):

    Pass 1 — distilled/statement anchors (points first): a statement opens a
    package; a second statement restating the SAME fact (``_same_fact`` —
    exact or ≥0.9 near-verbatim content equality, or the same-source-turn
    same-quote leg) collapses into the earlier package. Same-fact
    restatement is session-agnostic on the content legs (two sessions
    restating the same claim are duplicates of ONE fact for the reader
    window — the window is the scarce resource), and the same-source-turn
    leg is inherently single-session (``source_turn_id`` is one turn). The
    higher-value anchor wins (exact-value/verbatim-marked beats source-only;
    else the earlier pool rank — relevance).

    Pass 2 — verbatim sources (raw chunks + source turns): a chunk/turn that
    is a distilled anchor's OWN source (same session + its verbatim quote in
    the chunk/turn text, or the recorded ``source_turn_id`` — ``_is_own_source``)
    collapses INTO that package as at most ``max_verbatim`` ref(s); extra
    own-source chunks/turns are DROPPED (one fact occupies ≤ 1 + max_verbatim
    window slots). A chunk/turn that is no distilled anchor's own source
    stands alone as evidence; duplicate verbatim content in the SAME session
    (a turn whose utterance is contained in a kept chunk, or a byte-identical
    second chunk) dedups to the container/earlier copy.

    Ordering (D3, epic #2281 / #9092): the anchor's HIT TYPE is the primary
    key — distilled statement Points lead, then verbatim source TURN Points,
    then raw chunks. WITHIN a tier the #1763/#1945 value mark wins first
    (exact-value/verbatim-marked anchors lead their unmarked peers), then the
    original pool relevance order (``_pkg_rank``) — the pool order the hybrid
    search + recency-aware dedup already produced (relevance, recency as its
    upstream tiebreak). The mark never crosses a tier boundary: a
    ``raw_chunk``-marked chunk is ordered among CHUNKS, and a ``verbatim``
    mark does not lift a turn Point to the statement tier.

    Semantics contract:
      * membership is a SUBSET of the pool — never a synthesis (each package
        renders its own pool hits; ``render_context``/token accounting are
        unchanged per hit),
      * deterministic + hermetic — the collapse keys on ingest-written
        provenance (``quote`` / ``source_turn_id``) + normalized content
        overlap, never an LLM/embedder (hermetic tests need no model),
      * the pool recall surface (``ret["hits"]``, ``evidence_recall@k``) is
        UNCHANGED — the caller computes recall over the pool and feeds the
        packaged result to ``assemble_context``; the package is what the
        reader sees (the eval's ``reader_evidence@k`` / ``reader_surface@k``
        measure it),
      * OFF-by-default: the caller applies this ONLY when the tri-state arm
        is on; the default path never calls it (byte-identical).

    ``mark_for`` supplies the read-time mark provider (the eval injects
    ``evidence.mark_for_question``); default None = the product's stored-mark
    fallback (source-session class only). Returns ``(packaged, stats)`` with
    ``stats`` recording the package census + the dropped/collapsed counts.
    """
    if max_verbatim < 0:
        raise ValueError(f"max_verbatim must be >= 0, got {max_verbatim!r}")
    # rank-stamp every hit ONCE (deterministic tiebreak on shallow copies —
    # the caller's dicts are never mutated).
    stamped: list[dict] = []
    for i, h in enumerate(pool):
        c = dict(h)
        c["_pkg_rank"] = i
        stamped.append(c)
    points = [h for h in stamped
              if not is_raw_chunk(h) and not _is_turn_point(h)]
    sources = [h for h in stamped
               if is_raw_chunk(h) or _is_turn_point(h)]

    # Pass 1: statement/distilled anchors (pool order = relevance order).
    packages: list[dict] = []  # each: {anchor, verbatim: [hits], dropped: int}
    for h in points:
        merged = None
        for pkg in packages:
            if _same_fact(h, pkg["anchor"]):
                merged = pkg
                break
        if merged is not None:
            # both candidates are statements (pass 1 sees the point list
            # only), so this reduces to the value mark, then the earlier rank
            if _package_tier(h, mark_for) < _package_tier(
                    merged["anchor"], mark_for):
                merged["dropped"] += 1
                merged["anchor"] = h
            else:
                merged["dropped"] += 1
            continue
        packages.append({"anchor": h, "verbatim": [], "dropped": 0})

    # Pass 2: verbatim sources (raw chunks + source turns) collapse into
    # their own-source anchor package; unclaimed ones stand alone.
    for h in sources:
        owner = None
        for pkg in packages:
            if (not is_raw_chunk(pkg["anchor"])
                    and not _is_turn_point(pkg["anchor"])
                    and _is_own_source(h, pkg["anchor"])):
                owner = pkg
                break
        if owner is not None:
            if len(owner["verbatim"]) < max_verbatim:
                owner["verbatim"].append(h)
            else:
                owner["dropped"] += 1
            continue
        # no distilled owner: standalone verbatim package — dedup same-session
        # duplicates (a contained turn vs the chunk holding it, or a
        # byte-identical second chunk), preferring the CONTAINER (the raw
        # chunk holds the full window; a contained turn alone would starve
        # the reader of context) regardless of pool arrival order.
        dup = None
        for pkg in packages:
            a = pkg["anchor"]
            if not (is_raw_chunk(a) or _is_turn_point(a)):
                continue
            if _pkg_session(a) != _pkg_session(h):
                continue
            hc = _pkg_norm(_verbatim_core(h))
            ac = _pkg_norm(_verbatim_core(a))
            if not hc or not ac:
                continue
            # same utterance, or one verbatim text CONTAINED in the other
            # (the raw chunk holds its turns verbatim)
            if hc == ac or hc in ac or ac in hc:
                dup = pkg
                break
        if dup is not None:
            # the container wins the anchor slot (a chunk arriving after its
            # contained turn REPLACES the turn; the contained hit is dropped).
            if len(hc) > len(ac) and hc != ac:
                dup["anchor"] = h
            dup["dropped"] += 1
            continue
        packages.append({"anchor": h, "verbatim": [], "dropped": 0})

    ordered = sorted(
        packages,
        key=lambda p: _package_tier(p["anchor"], mark_for),
    )
    out: list[dict] = []
    for pkg in ordered:
        out.append({k: v for k, v in pkg["anchor"].items()
                    if k != "_pkg_rank"})
        out.extend({k: v for k, v in v.items() if k != "_pkg_rank"}
                   for v in pkg["verbatim"])
    stats: dict[str, Any] = {
        "applied": True,
        "pool_items": len(pool),
        "package_items": len(out),
        "packages": len(packages),
        "collapsed_duplicates": sum(p["dropped"] for p in packages),
        "verbatim_refs_kept": sum(len(p["verbatim"]) for p in packages),
        # #9092: the anchors carrying a #1763/#1945 value mark (the classes
        # that now break ties WITHIN their hit-type tier). A census of the
        # mark, not of the leading tier — under D3 the leading tier is the
        # statement tier, which the pool mix already determines.
        "value_first_packages": sum(
            1 for p in packages if _package_tier(p["anchor"], mark_for)[1] == 0),
    }
    return out, stats
