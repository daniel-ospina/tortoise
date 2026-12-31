"""Graph-informed ranking for Tortoise search results (#25).

Search results are ranked by text similarity alone (RRF fusion of FTS /
vector / structural). This module adds Tortoise's structural differentiator —
graph topology — as a composable ranking signal:

    final_score = α · normalize(similarity) + β · graph_boost + γ · recency_decay

* graph_boost for Points uses the persisted EP confidence (``n.confidence``,
  written by ``compute_confidence``) and operator connectivity (incident
  IMPL/NAND edge count).
* graph_boost for Events/Sessions uses aboutObject edge count (Objects
  referenced = reusable knowledge) plus the mean EP confidence of Points the
  session produced, per docs/scoping-7769-graph-informed-ranking.md.
* recency_decay is exponential with a configurable half-life (default 30 days).

Design notes (from the scoping doc):
- GraphRanker is a standalone module, unit-testable without a live graph
  (``projection=None`` → only signals embedded in the result dicts are used).
- Weights are configurable at construction; defaults α=0.5, β=0.35, γ=0.15.
- Missing signals degrade to neutral, never to a penalty — uncalibrated
  Points get a graph boost of 0.0 and missing timestamps get neutral recency.
- aboutObject / PRODUCES edges may be absent on older graphs; the queries
  are OPTIONAL MATCH so the boost degrades to 0.4·confidence gracefully.
"""
from __future__ import annotations  # noqa: I001

import logging
import math
import re
from collections.abc import Iterable
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from datetime import datetime, timezone

from .decision_lifecycle import names_a_decision
from .source_credibility import (
    aggregate_prior,
    decay_factor as _source_decay_factor,
    resolve_tier as _resolve_source_tier,
)

from .search_engine import (  # noqa: E402, RUF100
    _beta_mean,
    belief_mirror,
    belief_mirror_cypher,
    _beta_variance,
    _exclude_status_clause,
    _point_signal_return,
    _selected_point_rows,
    CONTESTED_VARIANCE_THRESHOLD,
    EP_STATE_ABSENT,  # #11702: the absent belief state has a NAME and no value
    EP_STATE_BASELINE,
    EP_STATE_MEASURED,
    belief_mean_cypher,  # #11702: the ONE Cypher belief-mean expression
    belief_value,  # #11702: the ONE Python belief VALUE reader
    ep_has_belief_cypher,  # #11702: presence-to-persisted-belief predicate
    ep_measured_cypher,  # #3276: has_ep == a non-baseline α persisted AND NOT #2490-terminal
    ep_pair_stored,  # #11702: a variance needs BOTH α/β operands stored
    ep_state_cypher,  # #11702: the present-state NAME on the wire
    ep_state_resolve,  # #11702: the ONE #2490 terminal fold for the state name
    numeric_operand,  # #11702: the ONE total numeric coercion (bool != number)
    )
from .ep_visibility import (
    claims_with_hidden_incident_edges,
    claims_with_visible_nands,
    ep_visibility_scope,
    is_id_visible,
    resolve_visible_ids,
    visible_operator_ep_degrees,
    visible_outgoing_load_counts,
    visible_point_evidence_counts,
    visible_state_ep_degrees,
)
from .live import (  # #2490: terminal rows are never contested; #2598: the draft predicate
    EPISTEMIC_LABELS,
    epistemic_disjunction,  # #7927: traversal-position widening
    epistemic_identity,  # #7927: the two-key identity, declared ONCE in live.py
    epistemic_labels_of,  # #7927: present-label resolution (resolved ONCE per rerank)
    epistemic_sweep,  # #7927: id-anchored present-label sweep
    is_draft_status,
    is_terminal_status,
    status_as_reported,  # #9974 R1: absent renders live on the subgraph surface
)


logger = logging.getLogger(__name__)


#: #2598 — the ``confidence_source`` value for a DRAFT whose belief EP has not
#: measured. A draft is EP-INERT (``live._live_only`` excludes it from EVERY
#: factor-extraction call site), so no posterior is computed for it and there is
#: no measurement to report. ``"neutral"`` (the #898 fallback for an uncalibrated
#: LIVE claim) is the wrong word here: it asserts a measurement verdict about a
#: row that is not in the belief network at all, and it let a draft's fabricated
#: Beta(1,1) mean of 0.5 read as graded belief — and OUTRANK a genuinely measured
#: live claim whose posterior is below 0.5 (#2598's repro).
UNCOMPUTED_CONFIDENCE_SOURCE = "uncomputed"

#: #11702 — the ``confidence_source`` value for a row that DOES persist a belief
#: (``ep_state`` is ``baseline``/``measured``) whose stored spelling this
#: process cannot read. Reporting ``"absent"`` there would deny the state beside
#: it (`"measured"`), and ``"posterior"``/``"neutral"`` would claim a
#: measurement that was never read; this token says the one true thing: the row
#: has a belief we could not decode.
#: NO STORED SHAPE THIS REPO HAS MEASURED REACHES IT — and the qualifier is
#: load-bearing, because the unconditional version of this sentence was wrong
#: THREE TIMES. The class is "a spelling the store reads and this process does
#: not", and it was declared closed at cycle 26 for one shape:
#:
#: * the OPERAND spelling (``posterior_alpha = "0x1p4"``), which FalkorDB's
#:   ``toFloatOrNull`` reads as ``16.0`` while the pinned Python grammar refused
#:   it — ``numeric_operand`` now reads it with ``float.fromhex``;
#: * cycle 27 then found an exact float32 SUBNORMAL (``0x1p-127``) refused by a
#:   decimal-shaped underflow rule — fixed, and pinned from both sides;
#: * cycle 28 found the MIDPOINT fallback: ``float.fromhex`` keeps 53 bits, so a
#:   hex literal with more precision lands on a float32 midpoint and the
#:   tie-break followed the double — ``n.confidence = "0x1.0000010000000001p0"``
#:   read ``present at 1.0`` here and ABSENT in the store.
#: * #11897 (found while attesting #11803) found the exponent BOUND: a 4,000-bit
#:   mantissa CANCELS a ``p-4100``, so
#:   ``"0x" + format((2**24+1) * 2**4076, "x") + "p-4100"`` is exactly 1 + 2⁻²⁴ —
#:   in band, served by the store — while the bound refused it for having
#:   ``|exponent| > 4096``. The predicate measured the SPELLING; it now measures
#:   the value's MAGNITUDE, which is what bounds the cost anyway.
#:
#: Each fix is a MEASUREMENT over the spellings pinned in
#: ``tests/test_11702_absent_belief_state.py``, not a proof; the MIRROR spelling
#: (``n.confidence = "0x1p4"``) never reached the token at all — a served belief
#: is a probability, so the band rejects ``16.0`` on BOTH twins and that row is
#: ``absent``, which is what ``_confidence_of`` reports for it.
#: The token is kept because it is a WIRE VALUE (published in
#: ``config/surface-manifest.yml`` and ``docs/product/mcp-sdk-surface.md``) and
#: because a future stored shape this process cannot decode must be able to say
#: so instead of denying the state beside it — that is a defensive arm, not a
#: claim about today's data. Widening the grammar instead of naming the null is
#: the rule (see ``tortoise.search_engine._HEX_FLOAT_LITERAL``).
UNREADABLE_CONFIDENCE_SOURCE = "unreadable"


def _w4_flag_on() -> bool:
    """Resolve the W4 enrichment flag for the ranking boost (same env seam
    as why.py's w4_enrichment_enabled — imported lazily to avoid a hard
    ranking→why dependency at import time)."""
    try:
        from .why import w4_enrichment_enabled

        return w4_enrichment_enabled()
    except Exception:  # pragma: no cover — defensive
        return False


# #10137: whether the belief layer INFORMED the order a query returned.
#
# The read path ships each hit's ``ep`` block (``confidence_mean``, ``has_ep``,
# ``measured``, ``baseline``) on EVERY ordering, but only ``order_by="graph"``
# and ``order_by="confidence"`` ever READ the posterior. On the default
# (``order_by="relevance"``) path the order is RRF-only, so a hit presenting
# ``confidence_mean: 0.91`` says nothing about why it ranked where it did —
# and a consumer (or a benchmark report) reading those numbers as evidence
# that belief propagation participated is reading a layer that was never
# consulted. These labels make that distinction machine-readable, which is the
# only honest way to ship a belief block beside an order it did not produce.
BELIEF_ORDER_CONSULTED = "consulted"
BELIEF_ORDER_NOT_CONSULTED = "not_consulted"


def annotate_belief_order(rows: list[dict], *, consulted: bool | None,
                          answered: frozenset | None = None) -> list[dict]:
    """Label each hit's ``ep`` block with whether the ORDER read the belief.

    Additive and in-place (the read path builds these dicts per call): only a
    row that already carries an ``ep`` block is labelled, so a surface that
    ships no belief ships no claim about one. Idempotent. ``consulted=None``
    means the caller cannot observe the ranker's read — it makes NO claim and
    the key is left absent, which is the honest answer, not ``False``.
    """
    value = BELIEF_ORDER_CONSULTED if consulted else BELIEF_ORDER_NOT_CONSULTED
    for row in rows:
        ep = row.get("ep")
        if not isinstance(ep, dict):
            continue
        # The LAST re-order owns the claim: a label set by an earlier stage (the
        # belief-blind pool that `recall_state` re-ranks) is REMOVED before this
        # stage decides, so no predecessor can leak a verdict and "no claim" is
        # represented by an ABSENT key on every path, not by an inherited one.
        ep.pop("informed_order", None)
        if consulted is None:
            continue
        if consulted and answered is not None and row.get("id") not in answered:
            # The read answered for other rows but not this one: its own score
            # came from a neutral default, so it makes NO claim.
            continue
        ep["informed_order"] = value
    return rows


def belief_read_for(ranker, rows: list[dict]) -> tuple[bool | None, frozenset]:
    """Did `ranker`'s order for `rows` actually READ the belief layer?

    Answers ``(verdict, answered_ids)``, and the distinctions are the point
    (#10137 review rounds 3-4):

      * ``None``  — the ranker is not one whose read we can observe (a
        duck-typed or caller-supplied object), or no rerank has run yet: make
        NO claim.
      * ``False`` — the read failed, was never attempted, OR succeeded but
        answered none of the rows on this page (an empty page intersection
        collapses to ``(False, ∅)``, which is why an all-neutral page reads
        ``not_consulted``), so every score came from a neutral fallback.
        ``StateRanker``'s embedded branch sets ``signals_read`` unconditionally
        (it reads the rows, not a graph) and relies on exactly that collapse.
      * ``True``  — the read answered, and ``answered_ids`` names WHICH rows it
        answered for. The verdict is NOT spread over the whole page: a row
        whose own id the read did not answer was scored from a default, and
        ``annotate_belief_order`` leaves that row without a claim. A page-level
        "some row was answered" bit would stamp ``consulted`` on a belief-free
        row — the very ambiguity this field removes.
    """
    if not isinstance(ranker, (GraphRanker, StateRanker)):
        return None, frozenset()
    read = getattr(ranker, "signals_read", None)
    if read is None:
        # never attempted — the honest third state, not "consulted=False"
        return None, frozenset()
    if read is False:
        return False, frozenset()
    answered = frozenset(getattr(ranker, "signals_answered", frozenset()))
    page = frozenset(r.get("id") for r in rows if r.get("id") in answered)
    return (True, page) if page else (False, frozenset())


# Default signal weights — must sum to 1.0.
DEFAULT_SIMILARITY_WEIGHT = 0.5
DEFAULT_GRAPH_BOOST_WEIGHT = 0.35
DEFAULT_RECENCY_WEIGHT = 0.15
DEFAULT_HALF_LIFE_DAYS = 30.0

# W4-b (issue #2102): the bounded contested-relevance boost, in graph-boost
# space (weighted by graph_boost_weight in the final score).  Small by
# design — it tips relevance-matched contested claims ABOVE their
# uncontested twins (E2E-1) while the twins' FUSED relevance difference stays
# BELOW the boost's final-score contribution
# (W4_CONTESTED_BOOST × graph_boost_weight = 0.0175); it does not reorder the
# tail.  Strictly > 0 so a boost never lowers a score.
#
# THAT CONDITION IS NOT GUARANTEED ON A FUSED READ (#7704).  Content-identical
# twins tie on EVERY leg, and each leg's own tie-break hands ONE of them rank 0,
# so the twins' fused relevance differs by exactly one rank.  (#3019 chose
# ``node.<id> ASC`` — oldest-first — which made it the LOWER-ULID twin; since
# #10121 the key is RECENCY first (``search_engine.recency_key_expr``): a CASE
# that takes ``updatedAt``, else ``createdAt``, else ``''``, then
# ``coalesce(<id>, '') DESC``.  The CASE is not tidiable to a plain ``coalesce``
# — that stops at the first NON-NULL, so ``updatedAt: ''`` would suppress a
# valid ``createdAt`` (#10121's review) — and with it the ranked twin is the
# HIGHER-ULID one.  Which twin it is does not change this derivation:
# the gap is a ONE-rank difference either way, and both twins are content-
# identical.)  RRF is
# rank-based (``1/(k + rank + 1)``), so the post-fusion min-max normalization
# converts that ONE-rank difference into a relevance gap that grows as the
# pool shrinks — measured on the shipped hybrid path, as the RELEVANCE gap the
# boost must clear (so the comparison with the 0.0175 boost effect is
# like-for-like): 0.0189 of final score on the 4-row E2E-1 fixture (just above
# the 0.0175 boost, so the contested twin ranks BELOW its twin), 0.5 on a
# 3-row pool (there the twins occupy both ends of the normalization span; the
# final-score residual once the shipped boost is applied is 0.5 - 0.0175 =
# 0.4825, which is the delta a reader sees in the payload).  The guarantee
# therefore holds
# on a SINGLE-LEG read (where both twins score identically and the boost is
# the sole differentiator), and on a fused read only while the fused relevance
# delta stays under the boost effect.  Sizing the boost stays a TUNING value (the
# ruling: "the boost magnitude stays a tuning value, not the fix").  The ORDERING
# option set — changing the fusion tie semantics (option D), restating the promise
# (option B) — is NOT open here: #7704 OWNER RULING (2026-10-25, comment
# 6402104535) closes options A / B / C / D as answers to this issue — "tie-averaged
# ranks are not required once duplicate entries do not exist" — and the fusion
# FORM remains #4210's own open ruling.  What closes the measured defect is dedup
# identity + provenance accumulation, not a fusion change.
#
# AND THE RANKER'S POOL IS THE PAGE, NOT THE CORPUS (#7704, re-measured
# 2026-10-15).  ``tortoise_fts_query`` truncates the fused candidate list to
# ``limit`` (``result_ids[:limit]``, before ``rerank`` normalizes it), so the
# fused relevance delta the boost must clear is a function of the caller's
# ``limit`` — the promise's truth is a property of the READ SHAPE.  Same
# graph, same query, 404 points, dense leg live: the contested twin ranks
# BELOW its twin at limit=4 (delta 0.0157) and at the shipped default limit=10
# (delta 0.0013), and ABOVE it at limit>=40 (delta -0.0041), the gap shrinking
# as the page grows.  On the fixture with 40 filler rows (a 44-point graph) it
# ranks below at every limit 2..40 (+0.0056 at limit=40).  The exact page delta is
# a property of the page's own similarity span, so filler composition moves it (a
# 404-point variant with different filler rows measures a SMALLER requirement at
# limit=10, small enough that the contested twin is already first there); the
# MECHANISM is what is stable, not any one fixture's number.
#
# WHAT A LARGER BOOST WOULD AND WOULD NOT BUY (#7704, corrected 2026-10-18).
# The required increment is BOUNDED, not unbounded: ``_min_max_normalize`` maps
# a page into [0, 1], so every term of the level condition between the twins
#
#   cb_req = (similarity_weight * d_sim + graph_boost_weight * d_gb
#             + recency_weight * d_rec) / graph_boost_weight    (d = calm - hot)
#
# is bounded by its own weight, and ``cb_req`` SATURATES at
# ``(similarity_weight + graph_boost_weight * |d_gb| + recency_weight)
# / graph_boost_weight`` — 2.857 in the worst case, where the twins' baseline
# ``graph_boost`` differs maximally (each row's is in [0, 1]).  The 1.857 the
# page-bound band pins is that saturation at ``d_gb == 0`` — the ceiling is
# monotone in ``|d_gb|``, so a NEGATIVE ``d_gb`` gives a LARGER one, not that
# one — and 1.4286 is the equal-recency case with ``d_gb == 0``: the case the
# measured pages here exhibit, because the E2E-1 twins share a baseline
# ``graph_boost`` (identical operator connectivity).  That premise is what
# makes the flat 1.4286 figures below legitimate, so the test pins it by name
# rather than assuming it.
# A wider CONFIDENCE gap moves ``d_gb``, and the requirement moves WITH it.  On
# the 2-row page (``d_sim`` = 1, equal recency) the formula above is
# ``cb_req = 1.4286 + d_gb``, so ``d_gb`` >= 0 puts the requirement at or above
# 1.4286 — NOT 1.857, which it only passes once ``d_gb`` >= 0.4286 (a 0.857
# confidence gap at equal connectivity).  Measured end-to-end: a maximal gap,
# calm 1.0 / contested 0.0, gives ``d_gb`` = 0.5 and puts the 2-row requirement
# at 1.4286 + 0.5 = 1.9286.  Nor is the sign guaranteed: the contested twin is
# the one carrying the counter-claim edge, i.e. the one with the HIGHER
# connectivity, which pushes ``d_gb`` the other way — the fixture has to mint a
# parity NAND onto the calm twin to zero it, and without that calm falls to
# degree 0, ``d_gb`` = -0.25, and the 2-row requirement drops to 1.1786.  So
# 1.857 is the CEILING at ``d_gb == 0`` and 1.4286 is the requirement at that
# parity; 1.857 is never a floor (at ``d_gb == 0`` the requirement is 1.4286,
# and it passes 1.857 only once ``d_gb`` >= 0.4286), while 1.4286 is one only
# while ``d_gb`` >= 0 — ``1.4286 + d_gb`` exceeds it for every positive
# ``d_gb`` — and only 2.857 bounds every page.  The conclusion below is
# unaffected: a larger ``d_gb`` only moves the requirement UP, never down.
# A 2-row page is the worst PAGE because a page cannot hold fewer than the two
# rows being ordered: it is a maximum, not the first term of a series.  Measured
# on the bare 4-row E2E-1 fixture (dense leg live, re-measured 2026-10-18 at the
# pre-#16866 ``{"vector": 1.5}`` fusion weight; under #16866's ``{"vector": 10.0}``
# default the mechanism is unchanged while the hash-seeded filler shifts the
# fixture's limit=3/limit=10 numbers):
# required total ``cb`` 1.4286 on a 2-row page (built from the fused rows — the
# SDK's own ``limit=2`` read does not hold both twins), still 1.4286 at
# ``limit=3`` (the twins occupy both ends of the span, so a third row buys
# nothing), and 0.0540 at ``limit>=4`` on that 4-row fixture (where every page
# size at or above 4 is its whole page) — the shipped default 10 included.  The
# requirement FALLS as the page grows and the largest value it ever takes is
# the 2-row one.
#   * A modest raise therefore DOES repair the shipped default read: on that
#     fixture the limit=10 ordering flips at ``cb`` >= 0.05415 — on the 1e-4
#     grid the shipped boost uses that is ``cb`` >= 0.0542 (0.0541 still ties).
#     The requirement itself is 0.0540153, so the flip sits TWO ``graph_boost``
#     grid steps above it, not one: ``graph_boost`` is rounded to 4 dp BEFORE it
#     is weighted (``round(min(1.0, graph_boost + cb), 4)``), so the requirement
#     lands on cell 0.7540, the next cell 0.7541 still ties once ``final_score``
#     is rounded again, and the flip starts at cell 0.7542.  Remedy (2) is a real
#     magnitude choice with a page-dependent, partial effect — not an
#     impossibility.  Measured: ``cb`` = 0.06 (> 0.0542) ranks the contested twin
#     FIRST on the shipped default page, where the shipped 0.05 leaves it
#     second.  Clearing #2102's own E2E-1 pre-assertion
#     (relevance delta <= 0.05 in similarity space) takes
#     ``cb > 0.5 * 0.05 / 0.35`` = 0.0714.
#   * What no ``cb`` inside the invariant can buy is the SMALL pages: the clamp
#     ``min(1.0, graph_boost + cb)`` grants at most ``1.0 - graph_boost`` of
#     headroom (0.3 on that fixture, where both twins' baseline graph_boost is
#     0.7) against the 1.4286 requirement.  Measured: cb=2.0 still ranks the
#     contested twin second on a 2-row page (final 0.5000 vs 0.8950, its graph
#     term pinned at the 1.0 clamp) — the CLAMP binding, not an unbounded
#     requirement.  Covering every page with one value therefore needs the
#     documented [0, 1] graph_boost invariant raised, which is a
#     retrieval-semantics decision and not a tuning value.
#
# Every listed remedy was PUT to the owner and the answer is recorded: the
# #7704 ruling (2026-10-25, comment 6402104535) CLOSES options A / B / C / D as
# answers to that issue, so none of them is a pending decision here.
# (1) boost inside fusion = score-based fusion, which is #4210's own open
# ruling and not a #7704 choice; (2) raise the boost = a magnitude tuning value,
# whose only product-shaped part is raising the documented [0, 1] graph_boost
# invariant (above) — that needs its own decision, not this issue's; (3) tie on
# the contested signal = reverses #3019's id tie-break, which ``temporal_leg.py``
# consumes positionally (#2976); (4) restate the promise = CLOSED for #7704, and
# the ruling does not re-specify the #2102 E2E-1 indicator's wording at all —
# "No hard rule is to be written in its place, and none is to be enforced as an
# absolute ordering guarantee". What actually closes the measured defect is dedup
# identity + provenance accumulation (#9998, #9437, #9879) — a WRITE-PATH change
# that cannot reach the pin below, so deleting it is a deliberate follow-up that
# change must carry, tracked on #7704.  The page-scoped accounting above is
# pinned by
# ``tests/test_ranking_w4b.py::test_integration_boost_requirement_is_bounded_by_the_page``.
W4_CONTESTED_BOOST = 0.05
# Significant-token floor: query/counter-claim overlap needs tokens ≥ this
# many alphanumerics (1-3 char function words and subword noise never count;
# a >=4-char generic word DOES count — the floor is lexical, not
# stopword-filtered, a documented tradeoff for zero-vocabulary zero-cost
# relevance).
W4_RELEVANCE_TOKEN_MIN_LEN = 4


def _significant_tokens(text: str) -> set[str]:
    """Casefolded alphanumeric tokens ≥ W4_RELEVANCE_TOKEN_MIN_LEN."""
    return {
        tok for tok in re.findall(r"[a-z0-9]+", (text or "").casefold())
        if len(tok) >= W4_RELEVANCE_TOKEN_MIN_LEN
    }


def _query_touches_conflict(query: str, counter_claims: list[str]) -> bool:
    """Relevance signal (issue #2102 indicator 2): the query shares >= 2
    significant tokens (>= W4_RELEVANCE_TOKEN_MIN_LEN alnum) with the
    NAND-side counter-claim of the contested edge.  Purely lexical — no
    embedding call, no per-result query.  The >= 2 threshold keeps generic
    single-token overlap ("data", "study", "claim") from firing the gate;
    a counter-claim is conflict-RELEVANT only when the query and the
    contradiction share real vocabulary."""
    if not query or not counter_claims:
        return False
    query_tokens = _significant_tokens(query)
    if not query_tokens:
        return False
    for cc in counter_claims:
        overlap = query_tokens & _significant_tokens(cc)
        if len(overlap) >= 2:
            return True
    return False


def _claim_rank(claim: dict) -> tuple:
    """Dedupe rank for two rows describing the SAME counter-claim (#11702).

    Higher wins; an ABSENT mean is the lowest, never a `TypeError`. Written as
    a total tuple because the previous `(mean, content)` comparison raised on a
    `None`/float pair and the raise was swallowed by the read's outer handler,
    silently dropping the boost for every point in the read."""
    mean = claim["mean"]
    return (mean is not None, mean or 0.0, claim["content"])


def _contested_claim_key(claim: dict) -> tuple:
    """The ONE ordering for contested-counter-claim candidates (#11702).

    ``mean is None`` is the FIRST element, so an ungraded counter-claim sorts
    after EVERY measured one — it is a tier, not a value. The old key compared
    a coalesce-default 0.5 numerically, so an unmeasured conflict could
    outrank a measured 0.4 and win the ``W4_MAX_CONFLICTS`` relevance budget.

    ``claim_id`` is NOT unique (see ``live.EPISTEMIC_ID_KEYS``), so the
    internal node id is the tiebreak — without it the budgeted subset, and
    therefore the boost, was decided by Cypher row order (measured: the same
    three-claim tie group boosted forward and did not boost reversed).
    ``str()`` on the claim id too: a mixed-type pair (an int id beside a
    string one) makes a raw comparison raise inside the caller's handler,
    which would return ``{}`` for the whole read — measured on a graph with
    both."""
    mean = claim["mean"]
    return (mean is None,
            0 if (mean or 0.0) >= 0.6 else 1,
            str(claim["claim_id"]), claim["nid"])


def resolve_contested_relevance(
    projection,
    contested_ids: list[str],
    query: str,
    *,
    visible_ids: set[str] | frozenset[str] | None = None,
) -> dict[str, float]:
    """ONE batch read (S8 N+1 guard): contested id → whether the query is
    conflict-relevant.  Returns {pid: W4_CONTESTED_BOOST} for contested
    points whose NAND-side counter-claim shares >= 2 significant tokens
    with the query.  Never per-result queries; never raises (defensive).

    The counter-claim resolution mirrors why.py's canonical conflict
    shape: a NANDer ``c`` NANDs INTO the point — either a direct
    operator-less statement or a NAND operator whose counterargument is its
    INPUT source at idx 0 (the NAND edge into the target sits at idx > 0).
    Mirroring why.py also means: terminal-status counter-claims are
    excluded (``_exclude_status_clause('c')``), each contested point's
    claims are severity-ranked (high-severity first — a NANDer whose
    persisted EP mean >= 0.6 is a strong dispute) then id-ordered, and
    budget-capped at why.py's W4_MAX_CONFLICTS — the SAME subset the
    canonical why-layer would surface (a boost never fires on a conflict
    the why-layer wouldn't show, and never misses one it would).

    #7927 KNOWN DIVERGENCE, now CLOSED (#11928): this read admits all four
    epistemic labels (§7813) and ``why._CONFLICTS_CYPHER`` does too, so the
    subset agreement above holds for every label, not only ``:Point``. It was
    recorded here as a live divergence while the why layer was still
    ``:Point``-only — a non-Point conflict could fire the boost without the
    why-layer rendering it. #11928 widened the why layer's anchor and its
    traversal positions together, with the same identity (``coalesce(id,
    eventId)``, compared on the internal id) and the same text chain this read
    uses, so the two surfaces cannot drift on how a counter-claim is named.
    ⚠️ The WHY layer's SUPERSESSION read is still ``:Point``-only (#11824's
    read gate) — that residual lives in ``why.py``'s block note, not here.

    The whole read + row-processing is fail-open — ranking must never break
    from enrichment (non-str raw-graph content is coerced, never raised)."""
    if not contested_ids or not query:
        return {}
    vis = resolve_visible_ids(visible_ids)
    if vis is not None:
        contested_ids = [pid for pid in contested_ids if pid in vis]
        if not contested_ids:
            return {}
    try:
        try:  # single source of truth: the why-layer UI budget
            from .why import W4_MAX_CONFLICTS as _claim_budget
        except Exception:  # pragma: no cover — defensive
            _claim_budget = 2
        rows = epistemic_sweep(
            projection.g,
            "MATCH (n:{label}) WHERE n.id IN $ids "
            "AND (n.is_operator = false OR n.is_operator IS NULL) "
            "AND n.op_type IS NULL "
            # #6976: load-bearing `WITH n` — without it FalkorDB 6.0.0 drops the
            # id predicate at the re-binding MATCH below (foreign rows).
            "WITH n "
            "MATCH (c)-[r:NAND]->(n) "
            "OPTIONAL MATCH (src)-[ri:INPUT]->(c) "
            # #7927: ``src`` is a TRAVERSAL position reached from ``c`` — a
            # NAND operator's idx-0 counter-argument may itself be a
            # :Subject/:Object/:Event belief.
            f"  WHERE {epistemic_disjunction('src')} "
            "WITH n, c, r, src, ri "
            # #7927: identity is ``coalesce(id, eventId)``, NOT a bare ``id``.
            # A legacy / out-of-tree ``:Event`` may be keyed on ``eventId``
            # only, and then ``c.id <> n.id`` evaluates NULL and DROPS the row
            # (and a bare ``coalesce(src.id, c.id)`` returns NULL, so the
            # caller's ``if not pid or not claim_id: continue`` drops it again)
            # — the W4 boost would silently never fire for a keyless-Event
            # counter-claim. The same identity ``ep.get_contested_claims`` and
            # the audit wiring checks use; all three widened in this change, so
            # they must not disagree on how a node is addressed.
            # The CONTESTED-vs-NANDer comparison uses the INTERNAL node id,
            # which is unique. The coalesced identity is NOT: ``id`` is a
            # tested-colliding property (``_event_guarded_merge``'s suffix
            # branch leaves ``id`` at the candidate while ``eventId`` takes the
            # suffix, so two distinct Events both coalesce to the candidate),
            # and a value collision silently DROPS a genuine counter-claim —
            # measured: a real non-self NAND returned ``{}``.
            f"WHERE id(c) <> id(n) "
            # The SELF-REFERENCE guard: skip the comparison only when ``src``
            # has NO identity at all (an unkeyed optional match). Written with
            # ``OR`` across the two keys it is dead for every ordinary source —
            # a :Point/:Subject/:Object carries ``id`` and no ``eventId``, so
            # ``src.eventId IS NULL`` was TRUE and the row was admitted, letting
            # a self-referential NAND (``create_operator('NAND', p, [p])`` is
            # accepted) boost the contested point by its OWN text — measured:
            # ``{'self-x': 0.05}`` where the pre-widening guard returned ``{}``.
            # Self-reference guard: ``src`` is an OPTIONAL match, so it is
            # skipped only when it matched nothing. Compared on the internal
            # id for the same reason as above — the earlier two-key form was
            # both dead (``OR`` across the keys) and collision-blind.
            f"AND (id(src) IS NULL OR id(src) <> id(n)) AND ("
            "  (c.is_operator = true AND r.idx > 0 AND ri.idx = 0) OR "
            "  ((c.is_operator = false OR c.is_operator IS NULL) "
            "   AND c.op_type IS NULL)) "
            # #7927: ``c`` is the NANDer — the counter-claim is epistemic too.
            f"AND {epistemic_disjunction('c')} "
            "AND " + _exclude_status_clause("c") + " "
            f"RETURN {epistemic_identity('n')}, "
            f"  coalesce({epistemic_identity('src')}, "
            f"           {epistemic_identity('c')}), "
            # The INTERNAL id of whichever node supplied the claim, for the
            # per-node dedupe below. The coalesced identity above is a DISPLAY
            # value and is NOT unique (see ``live.EPISTEMIC_ID_KEYS``) — keying
            # a dict on it overwrote a distinct counter-claim that happened to
            # collide, so its text never reached the conflict test and the
            # boost silently did not fire (#7927 review).
            "  coalesce(id(src), id(c)), "
            # #7927: the counter-claim TEXT must come from the node that
            # actually carries it. A :Subject/:Object stores ``name``/``title``
            # (never ``content``), so the old chain fell through to
            # ``c.label`` — the NANDer's own type token — and the relevance
            # test could never match: the boost silently never fired for
            # exactly the labels this widening added.
            "  coalesce(src.content, src.name, src.title, c.label, "
            "           c.content, c.name, c.title, ''), "
            # #11702: the counter-claim's RAW belief columns (the direct
            # node's, then the NAND operator's) — NOT `coalesce(…, 1.0)`. The
            # 1.0 default supplied a missing operand, so an ABSENT counter-claim
            # scored the neutral 0.5, took the MEDIUM tier, and competed for
            # this budget by id: measured, it displaced a measured-0.4
            # counter-claim and the boost then fired on its text — while
            # `why._assemble_conflicts` (the same tiering, on the same claim)
            # had already put it last. Two rankers disagreeing about one claim
            # is the defect; this reads it through the shared reader.
            "  src.confidence, src.posterior_alpha, src.posterior_beta, "
            "  src.ep_alpha, src.ep_beta, "
            "  c.confidence, c.posterior_alpha, c.posterior_beta, "
            "  c.ep_alpha, c.ep_beta",
            {"ids": contested_ids},
        )
        # Severity-then-id selection mirrors why.py's _assemble_conflicts:
        # a NANDer with persisted EP mean >= 0.6 is a high-severity dispute
        # and ranks above medium ones; an ABSENT belief is its own LAST tier;
        # ids break the tie deterministically (Cypher row order never decides
        # the budgeted subset).
        pending: dict[str, dict[int, dict]] = {}
        for row in rows:
            if len(row) >= 14:
                (pid, claim_id, claim_nid, content,
                 sc, spa, spb, sea, seb, cc, cpa, cpb, cea, ceb) = row[:14]
            else:
                # Pre-#11702 DOUBLE shape (6 cols, coalesced a/b and nothing
                # else). A fixture that predates the raw columns asserts the
                # numeric contract, so its pair is present by construction —
                # it simply cannot express an absent counter-claim.
                pid, claim_id, claim_nid, content, spa, spb = row[:6]
                sc = sea = seb = cc = cpa = cpb = cea = ceb = None
            if not pid or not claim_id:
                continue
            if vis is not None and not is_id_visible(claim_id, vis):
                continue
            mean = belief_value(confidence=sc, posterior_alpha=spa,
                                posterior_beta=spb, ep_alpha=sea, ep_beta=seb)
            if mean is None:
                # The NANDer's own belief, when the direct node carries none.
                mean = belief_value(confidence=cc, posterior_alpha=cpa,
                                    posterior_beta=cpb, ep_alpha=cea,
                                    ep_beta=ceb)
            # Keyed on the INTERNAL node id, so two distinct counter-claims that
            # coalesce to one identity do not overwrite each other.
            # COMMUTATIVE and TOTAL, not last-wins. Two rows can share one
            # ``claim_nid`` with different ``mean``/``content`` (when ``src``
            # stores no EP the alpha/beta chain falls through to the NANDer's),
            # AND with different ``claim_id`` (``claim_nid`` is then ``id(src)``
            # while ``claim_id`` falls through to the NANDer's). ``claim_id`` is
            # the sort key's second component, so a first-seen tie there decided
            # the budgeted subset — measured: 12 of 24 row orders boosted, 12
            # did not.
            #
            # The tie-break is the SMALLER ``str(claim_id)``, deliberately: the
            # larger one sorts the node AFTER unrelated claims and can push it
            # out of the budget, so a node's own alternative claim ids must not
            # be able to demote it. ``str()`` on both sides because the id is a
            # raw property value and a mixed-type comparison (``12345`` vs
            # ``"12345"``) raises inside the outer handler, which would silently
            # return ``{}`` for the whole read.
            slot = pending.setdefault(pid, {})
            candidate = {
                "content": str(content or ""),
                "mean": mean,
                "claim_id": claim_id,
                "nid": claim_nid,
            }
            previous = slot.get(claim_nid)
            if previous is None:
                slot[claim_nid] = candidate
            else:
                # TOTAL rank tuple: a raw `(mean, content)` comparison raises
                # `TypeError` the moment ONE side is absent and the other is
                # measured — and that raise lands in the outer handler below,
                # which returns `{}` for the WHOLE read (every point's boost,
                # not just this one). Pre-#11702 it was unreachable because the
                # mean was always a float; #11702 made it nullable.
                cand_rank = _claim_rank(candidate)
                prev_rank = _claim_rank(previous)
                if cand_rank > prev_rank or (
                        cand_rank == prev_rank
                        and str(candidate["claim_id"])
                        < str(previous["claim_id"])):
                    slot[claim_nid] = candidate
        boosts: dict[str, float] = {}
        for pid, claims in pending.items():
            chosen = sorted(
                claims.values(),
                # ``claim_id`` is NOT unique (see live.EPISTEMIC_ID_KEYS), so
                # the internal id is the tiebreak — without it the budgeted
                # subset, and therefore the boost, was decided by Cypher row
                # order (measured: the same three-claim tie group boosted
                # forward and did not boost reversed).
                # ``str()`` on the claim id as well: a mixed-type pair (an int
                # id beside a string one) makes a raw comparison raise inside
                # the handler below, which would return ``{}`` for the whole
                # read — measured on a graph with both.
                key=_contested_claim_key)
            texts = [c["content"] for c in chosen[:_claim_budget]]
            if _query_touches_conflict(query, texts):
                boosts[pid] = W4_CONTESTED_BOOST
        return boosts
    except Exception as e:  # pragma: no cover — defensive
        logger.warning("contested-relevance read failed: %s", e)
        return {}


def recency_decay(age_days: float, half_life_days: float = DEFAULT_HALF_LIFE_DAYS) -> float:
    """Exponential recency decay: e^(-λ·age) with λ = ln(2) / half_life.

    age_days <= 0 → 1.0 (fresh). Missing/unknown age should be passed as 0.0
    by callers that want a neutral (no demotion) recency signal.
    """
    if age_days <= 0:
        return 1.0
    lam = math.log(2) / half_life_days
    return math.exp(-lam * age_days)


def _min_max_normalize(values: list[float], lo: float = 0.0, hi: float = 1.0) -> list[float]:
    """Min-max normalize a list into [lo, hi]. All-equal → midpoint."""
    if not values:
        return []
    vmin, vmax = min(values), max(values)
    span = vmax - vmin
    if span <= 1e-12:
        return [(lo + hi) / 2.0] * len(values)
    return [lo + (v - vmin) / span * (hi - lo) for v in values]


def _parse_iso(value) -> datetime | None:
    """Parse an ISO-8601 string/datetime to an aware UTC datetime, else None."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)  # noqa: UP017
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)  # noqa: UP017
    except (ValueError, TypeError):
        return None


# ── Per-label signal dispatch (#12184) ────────────────────────────────
#
# `GraphRanker._fetch_signals` used to be a TWO-branch dispatch:
#
#     if entity_type == "event": return self._fetch_event_signals(ids)
#     return self._fetch_point_signals(ids)      # ← everything else
#
# so `rerank(..., entity_type="object")` — and "subject", "source",
# "document" — silently fetched POINT signals for entity ids. No error, no
# warning: the caller got a list that looked ranked and was scored against
# the wrong rows. The defect is not that the numbers were loud, it is that
# they were plausible — a point's signal is its OWN persisted belief and its
# OPERATOR edges, and an entity has neither, so the read answers
# `confidence: None`, `degree: 0` for every entity row and the "graph"
# contribution collapses to a constant. A constant graph term is not a
# neutral default: it is a graph claim ("the graph does not distinguish
# these") made by a read that never looked at the right edges.
#
# The dispatch below is therefore EXPLICIT for every label in
# `security.VALID_ENTITY_TYPES`, and REFUSES any label it has no signal set
# for — never a fallback.
#
# The entity signal set, decided here and recorded in
# `docs/architecture/SEARCH-ARCHITECTURE.md` §6.4:
#
#   * ``confidence`` — the MEAN persisted belief of the claims that point AT
#     the entity (inbound ``about*`` edges, plus ``extractedFrom`` for a
#     Source). An entity has no belief of its own; what the graph knows about
#     it is what its claims say. ``None`` when none of them carries a belief
#     (#11702's ABSENT state — never a fabricated 0.5), and that term then
#     does not participate.
#   * ``degree`` — the INBOUND claim count: how much the graph actually
#     refers to this entity. This is the structural signal the point read
#     cannot produce: a Point's degree is its operator connectivity, an
#     entity's is its USE.
#   * ``identity`` — computed in ``rerank`` from the row against the query,
#     not here: exact equality under ``entity_resolver.normalize_entity_name``
#     is the identity ladder's own verdict, and for an entity row the name IS
#     the row's whole surface (a Point carries ``content`` instead). See
#     ``_identity_match``. ⚠️ The surface READ is the row's ``content``, not a
#     ``name`` key: the ranker sees ``SearchResult.to_dict()``, which has no
#     ``name``. What fills ``content`` is the ENTITY FETCH, per label —
#     ``n.name`` for ``:Object``/``:Subject``, ``n.title`` for
#     ``source``/``document`` — so the term is exact on the name-shaped rows
#     and NARROW on the title-shaped ones: a query equal to a Source's own
#     TITLE IS an identity hit, and that row then sorts ahead of every scored
#     row. It is never INERT there. The FTS leg's ``_searchText`` is not the
#     compared surface and has no bearing on this verdict — whatever that field
#     holds per door (a source writer's title / topic lexicon / summary, the
#     document fold's title+summary+topics) decides RECALL; this term decides
#     identity.
#   * ``created`` — the row's timestamp, for the existing recency term.
#
# ``operator`` routes to the POINT fetch on purpose and is not a fallback: an
# operator IS a ``:Point`` (``validate_entity_type`` maps it to ``:Point``,
# ontology §4.3), so point signals are the CORRECT signals for it.

# The order-key step for ``_superseded_below_successor``'s linked list (#15076).
# Large enough that a bisection between two adjacent tags can absorb ~64 inserts
# into the same slot before the gap closes; Python ints are unbounded, so the
# label universe is too — that is what makes an O(1) placement possible.
_TAG_SPACE = 1 << 64


def _superseded_below_successor(ann: list[dict], *,
                                page_limit: int | None = None) -> list[dict]:
    """Keep a REPLACED claim below the claim that replaced it (#14721).

    THE DEFECT THIS CLOSES. A score is a statement about *relevance*, and a
    claim's relevance does not fall when a later document refutes it — so a
    superseded claim could outrank its own successor, and did. MEASURED on the
    #14592 corpus (``docs/evidence/14721-superseded-ranking``): for the corpus's
    contradiction question ("Did ColdPath fail its cold-chain audit, and what
    did we do about it?"), the SUPERSEDED claim "ColdPath Logistics holds a
    validated cold-chain certificate" came back at **rank 1** on FTS similarity
    alone (5.0 against every current row's ≤ 3.0), and the refutation that
    replaced it was **not in the top 8**. A reader asking what is true now was
    told the refuted thing.

    WHY A PAIRWISE CONSTRAINT AND NOT A GLOBAL "ended sorts last" TIER. A tier
    was built first and MEASURED: it does fix the order, and it also pushes every
    ended row to the bottom — on this corpus the superseded claim fell out of a
    ``limit=20`` page entirely. That trades one silent omission for another, and
    it breaks the read the history question is FOR ("what did we originally
    decide, and what superseded it?"), where the replaced claim is the thing the
    caller asked for. The issue's requirement is precisely the pairwise one —
    *a superseded claim must not outrank the claim that superseded it* — so that
    is the constraint applied, and nothing else moves: every row keeps the
    position the score gave it relative to every row that is not its successor.

    WHAT DECIDES "SUPERSEDED". Nothing new, and nothing this module invents: the
    row's own ``superseded_by`` carrier, in EITHER of the two shapes the product
    writes. A Point's is ``{id, content_snippet, created_at, superseded_at?,
    source?}`` — ``search_engine.fetch_point_epistemic_state`` builds it from the
    Point's incoming ``CORRECTS`` edge, the same edge ``supersede_point`` writes.
    An ``:Object``/``:Subject`` row's is the successor's **NAME, stored
    verbatim** (ONTOLOGY §4.2/§4.3 via ``sdk._supersede_entity``: the ARGUMENT is
    an id, the STORED value is the name), and it is resolved against THIS page by
    the NAME arm of the carrier read below. A row with no successor, or whose successor
    is not in this result set, is untouched (there is nothing for it to
    outrank). Retracted-correcting points are already excluded as superseding
    authority at that source, so this does not re-decide it.

    ⛔ THE INVARIANT IS "BELOW", NOT "IMMEDIATELY BELOW". A row is inserted
    directly after its successor at the moment it moves, but a LATER move can
    land rows in between — in the corpus evidence the replaced decision sits at
    rank 7 below its successor at rank 3. That is the contract: order, not
    adjacency. Do not read "immediately" into it and do not add a pass that
    forces pairs together.

    ⛔ IT CAN INVERT THE #11702 BELIEF TIER, DELIBERATELY. The score sort places
    an absent-belief row below every belief-carrying one; this constraint runs
    afterwards, so a superseded row that HAS a belief can end up below its
    successor that has none. That is the point — R1 is about epistemic currency
    (which claim is current), and a replaced claim must not lead with its belief
    while doing so. The trade is stated here rather than hidden, because the
    alternative (refusing to cross the belief tier) would leave the defect open
    for exactly the claims that carry the most evidence.

    CHAINS ARE RESOLVED BY DEPTH, IN ONE WALK. ``A <- B <- C <- D`` (A replaced
    by B, …) must resolve to ``D, C, B, A``. Each row's DEPTH is its number of
    links to a terminal successor (``D``=0, ``C``=1, ``B``=2, ``A``=3), and the
    rows are placed shallowest-first, so a row is placed only after its own
    successor has reached its final position. That is one placement per row, and
    a placement is ``O(1)`` — see the COST paragraph below — so there is no pass
    budget to get wrong: the first version counted PASSES (``n`` of them, one move each) and
    was measured wrong at four links (a ``k``-link chain needs moves in
    decreasing depth order, not ``k`` passes — it came out ``B, A, D, C``,
    leaving B above C), and the second bounded MOVES at ``n·(n-1)`` with an
    ``O(n²)`` re-index per pass, i.e. ``O(n³)`` in moves and ``O(n⁴)``
    overall — REVIEW-MEASURED at 10.2 s for a 160-row pool holding a cyclic
    pair and 146 s at 320, against the 10 s wait bound #3834 pins. Depth
    placement makes both the cost and the termination obvious.

    A CYCLE in the data (X replaced by Y and Y by X — only raw/imported data
    can write one: ``supersede_point`` refuses a terminal endpoint, #2498) has
    NO valid order, so cycle members keep their positions and are not moved
    (``_successor_depths`` reports them and the placement pass skips them
    entirely, so this holds for cycles of any length and not just for a 2-cycle
    whose two placements happen to cancel); a row that merely feeds the cycle is
    still placed below it. That is stated rather than left to a budget running
    out: an expensive pass that in the end changes nothing is the shape that
    made this quadratic-to-the-fourth.

    ``page_limit`` — the caller's page size, when it knows it. A replacement
    that will NOT be served must not drag the replaced row out of the page
    behind it, which would hide BOTH; on this corpus that is the difference
    between a ``limit=8`` history read returning the labelled stale claim and
    returning nothing. So a pair whose successor falls at or beyond the page
    edge is left alone. ``None`` (the default) means "no page is being cut".

    COST — ``O(n)`` on chains and scattered pairs, ``O(n²/64)`` on fan-in
    (#15076). A placement used to re-derive the id list and scan it positionally
    (three ``list.index`` calls per row, ``O(n²)`` overall): at the widest
    REACHABLE page — ``_recall_state`` reads ``max(limit * 3, 30)`` with
    ``limit <= 10000`` (``sdk.py``), i.e. 30 000 rows — a single chain spent
    **160.96 s** against #3834's 10 s wait bound. The placement now walks a
    doubly linked list over the row indices and compares integer ORDER TAGS, so
    the same 30 000-row chain is **0.29 s** through ``StateRanker.rerank`` (and
    0.27 s scattered / 1.04 s fan-in at that width — measured by
    ``docs/evidence/15076-placement-cost/measure.py``, which re-runs every claim
    in this paragraph). The tags are spaced ``SPACE = 2**64``
    apart; a bisection between two of them closes a gap after ~64 inserts into
    the same slot, and that path re-spaces the whole list (``_relabel_tags``),
    which is why the fan-in shape (many rows naming ONE successor) is
    ``O(n²/64)`` and not ``O(n)``: measured at 30 000 rows, **~1.0 s whether the
    common successor sits mid-page or last**, still ~10× inside the
    bound. The cost is pinned (``tests/test_14721_superseded_never_outranks.py``)
    at that width, not at the 300 rows the previous pin stopped at, where the
    quadratic term is invisible.

    ⛔ THE PAGE EDGE IS A ROW, NOT A POSITION. The shipped guard is ``index >=
    page_limit`` against a CONSTANT, so the boundary moves when a row is
    inserted at it; tracking a sentinel position instead of the edge ROW
    produced 7 order mismatches in 30 000 random pages (all with ``page_limit``
    set). ``edge`` therefore holds the index of the row currently at position
    ``ceil(page_limit) - 1`` — ``page_limit - 1`` for an integer, and the last
    SERVED position for a real (``2.5`` -> 2) — and steps with each placement — and it is ``None`` when no
    page is cut and ``-2`` when nothing is served, so the guard cannot alias
    ``tag[-1]``.

    ⛔ WHICH DOORS THIS REACHES — AN INVENTORY, NOT A GUARANTEE. A call site is
    only meaningful where the row CARRIES ``superseded_by`` **as this function
    reads it** — a dict with an ``id``, or, since ``#15184``, a NAME string this
    function resolves against the served page — so both halves are listed.

    Servants where the constraint RUNS and the carrier is there:
      * ``StateRanker.rerank`` (the pool pass, with ``page_limit``);
      * ``_recall_state``'s served page (``sdk.py``);
      * ``_tortoise_fts_query``'s served page — every non-degraded arm
        (``order_by`` ``relevance`` / ``confidence`` / ``graph``) AND the two
        degraded tiers (``search_snapshot`` and ``fallback_tfidf``, whose rows
        gain the carrier inside ``_decorate_fallback_hits``) — added by
        ``#14853``, the ``#14721`` remainder. That is the door ``#14721``'s
        defect was REPORTED on; measured before it was wired
        (``docs/evidence/14721-search-door``, ``out/before.json``): the complete
        view returned the superseded doc-01 claim at rank 1 above the doc-05
        refutation at rank 3, on the corpus's own question;
      * ``_recall_gaps``'s served page (``sdk.py``) — LIVE on BOTH arms: the
        ``query=`` (topic scope) arm's pool comes from ``_tortoise_fts_query``'s
        rows and carries the carrier already; the ``kind=`` (population-scan)
        arm's rows are five-key dicts and read the carrier for the SERVED page
        (one bounded batch read, ``#14853``) so the constraint is no longer
        inert there. The carrier STAYS on that arm's rows — the ``query=`` arm
        already serves it, so this is the same ``SearchResult`` shape;
      * ``_suggest_entry_points``'s served page (``sdk.py``) — both arms, added
        by ``#14853``: the substring arm's density score AND the fallback arm's
        confidence sort both re-lead a replaced claim, so the call runs after
        every re-sorter (including ``graph_ranker.rerank``). That surface's row
        contract is ``{id, name, kind, confidence}``, so the carrier is read for
        the ORDER and removed again before the rows are returned (the pop is
        ``sdk.py:45930-45931``, after the call at ``45929``);
      * ``_tortoise_fts_query``'s ``entity_type="subject"`` page (``sdk.py``) —
        the SUBJECT branch of the entity fetch reads ``n.status,
        n.supersededBy`` and writes the same two keys the object arm does
        (``sdk.py:49827-49853``), so its carrier is the successor's NAME and the
        NAME arm below resolves it. Added by ``#15217``; before it, a replaced
        Subject was served with no status and no successor. Both families are
        page-scoped, so their names cannot collide; two same-named Subjects
        collapse to a count of 2 and fail closed.
    So the invariant holds for ``recall(mode="state")`` and for
    ``recall(mode="gaps")``/``search_knowledge(mode="hybrid")``/
    ``search_knowledge(mode="entry_points")`` **on the arms named above**.

    ⛔ WHAT IS STILL OUT OF REACH, WITH THE REASON — so the next lane does not
    "close" one by adding a call that does nothing, and does not read this list
    as exhaustive without checking the carrier. (Two former residents are CLOSED:
    the ``:Subject`` arm, which has its own bullet above, and the ``:Object``
    NAME carrier — those rows ride the ``_tortoise_fts_query`` served-page bullet.)
      * ``search_knowledge(mode="full_text")`` and ``mode="tag"`` — ``properties(p)``
        rows projected to the wire shape (the vector family removed, #15429), no
        carrier dict at all.
      * the ``ended_scope`` and ``_commitment_scope`` served pages INSIDE
        ``_tortoise_fts_query`` (``sdk.py:47985`` and ``sdk.py:48096``, the
        ``#13557`` routing DECISIONS being ``sdk.py:47507-47529`` /
        ``sdk.py:47530-47573``; ``sdk.py:47574`` is the ended-scope REFUSAL gate,
        not a served page) — not reached by any call site, and inert on
        today's data for the ``kind=`` reason, but they are the two pages of the
        SAME function this inventory would otherwise read as complete. The ended
        page's carrier is ``ended.py:267-269``'s ``successorId`` /
        ``allSuccessorIds`` / ``successorName`` (not a ``superseded_by`` dict),
        and the commitments page carries none (``commitments.py``). It is not
        only vocabulary that keeps them inert: the ended page orders
        ``ORDER BY <ended_at coalesce> DESC`` (``ended.py:205``), and under DESC
        the LARGER key is served FIRST — so a chain an importer wrote with the
        replaced record ending AFTER its successor (the successor's ``ended_at``
        the earlier one) serves the replaced row above the successor. (The
        opposite case — replaced ended BEFORE its successor — is already served
        in the right order. Getting the direction right matters: it is the same
        inversion as reading the interval as the fix.) Live only for such a
        chain, and it needs the carrier, not a call.
    The above stay tracked on ``#14853``. Stated here rather than left to be
    re-derived: the failure this list prevents is a lane reading "the search
    door is covered" and not checking which ARM of it.
    """
    n = len(ann)
    if n < 2:
        return ann
    # An id-to-index map is only usable when it is INJECTIVE. Every row with no
    # ``id``/``node_id`` collapses onto ``""``, and two rows can share an id; in
    # either case a positional move would take a DIFFERENT row than the one
    # just inspected — duplicating one and silently dropping another (measured:
    # three rows in, one of two id-less rows lost and the other doubled). Such
    # rows are therefore not addressable and the constraint does not apply.
    ids = [_row_id(r) for r in ann]
    counts: dict[str, int] = {}
    for rid in ids:
        counts[rid] = counts.get(rid, 0) + 1
    where = {rid: i for i, rid in enumerate(ids)
             if rid and counts[rid] == 1}
    # NAME carriers (#14853): an :Object row's
    # ``superseded_by`` is the successor's NAME stored verbatim (§4.2/§4.3), so
    # the dict arm above finds no ``id`` and the row used to be skipped — measured
    # on the object door, replaced Object at index 0 above its successor. Resolve
    # the name against THIS page only, and ONLY when exactly one candidate row
    # carries it.
    #
    # ⛔ THE COUNT IS OVER EVERY CANDIDATE ROW, THE MAP ONLY OVER ADDRESSABLE
    # ONES. ``where`` drops id-less and duplicate-id rows, and counting over the
    # map would let a name shared by one addressable row and one UNaddressable
    # row read as unique — the wrong-row move this rule exists to prevent, on
    # exactly the raw/imported graph that mints id-less ``:Object`` stubs (the
    # ``MERGE (o:Object {name:$name})`` shape a LEGACY/RAW/HOSTED write leaves
    # behind — a hand-import, or a pre-#3590 capture write; the LIVE writer merges
    # on ``id``, ``projection/entities.py``, and ``entity_identity`` carries the
    # "legacy/hosted-stub" vocabulary for exactly these rows). So a
    # name with two candidates never resolves, however many are addressable.
    #
    # ⛔ FAMILY-SCOPED BY THE KEY, on both sides, because ``_recall_state`` serves
    # ONE page merging Points and Objects (``sdk.py``'s ``merged = points +
    # objects``). ``content`` on that page is a Point's PROSE as well as an
    # Object's NAME, so a name-only map could resolve a name to an unrelated Point
    # whose text happens to be that name — measured in the verifier's probe. And
    # the key is (FAMILY, name), not just name: ``_supersede_entity`` refuses a
    # CROSS-FAMILY successor (``sdk.py``: the successor must be a node of the SAME
    # family), so an :Object's recorded name can never name a :Subject — admitting
    # both labels into ONE namespace would move a replaced Object below a Subject
    # on any page that serves both. Rows that carry no ``entity_type`` (the
    # entity-scoped ``_tortoise_fts_query`` page) form their own namespace, which
    # is right: that page is single-family by construction.
    #
    # ⛔ NO SEPARATE ALLOWLIST GUARD — and the SPELLING is what matters, so both
    # were measured instead of reasoned about (2026-12-04):
    #   * `if family is not None and family not in (object, subject): continue`
    #     is REDUNDANT: 42/42 green with it added (``test_14853_search_door.py``'s
    #     collected size at this head; 41/41 before its own blank-only test),
    #     because the key already gives every family its own namespace;
    #   * `if family not in (object, subject): continue` (no `None` exemption)
    #     DISABLES THE ARM ON THE DOOR IT EXISTS FOR: 5 red, the object-door
    #     invariant first — the entity-scoped `_tortoise_fts_query` page never
    #     stamps `entity_type` (`SearchResult.to_dict` emits no such key), so
    #     every row there would be skipped.
    # Neither form is present. The reason the point family is safe is NOT the key
    # alone — a string carrier ON a point row would resolve within the point
    # namespace, against prose. It is that no read path WRITES a string carrier on
    # a point row (``fetch_point_epistemic_state`` and ``_decorate_fallback_hits``
    # write dicts; the string comes only from the object entity fetch), plus the
    # key, which stops an :Object's name from resolving to a Point at all.
    #
    # ⛔ BOTH SIDES ARE STRIPPED, because the WRITE door strips and the PAGE does
    # not. ``_supersede_entity`` stores ``str(n).strip()`` of the successor's name
    # (``sdk.py``), while the entity fetch serves ``content = n.name`` verbatim
    # (``sdk.py``) and ``_create_object`` accepts a padded name unnormalised. A
    # verbatim comparison therefore made the arm a silent no-op for a padded
    # successor — measured: replaced Object still at index 0 — which is the
    # "wired but inert" shape this whole change exists to remove. Two rows whose
    # names differ only in padding collapse onto ONE key, so they read as
    # ambiguous and the arm fails closed. ⛔ NOT corroborated by the audit reader:
    # ``audit.py:870`` matches the carrier VERBATIM —
    # ``OPTIONAL MATCH (carrier:Object) WHERE carrier.name = sup.supersededBy``,
    # with no ``trim``/``toLower`` anywhere in that query (the one ``toLower`` in
    # the file, ``audit.py:2646``, is an unrelated keyword ``CONTAINS``) — so a
    # padded successor is a separate residual THERE, and this arm's strip is a
    # divergence from it, not an echo of it.
    #
    # ⛔ A BLANK-ONLY NAME IS NOT A NAME, on either side. Stripping makes `"   "`
    # into the empty key, and an unguarded version let a whitespace-only CARRIER
    # resolve to a whitespace-only-NAMED row (measured: `blank` moved above
    # `stale`). ⛔ BOTH HALVES ARE PRODUCT-REACHABLE, and the difference was
    # measured rather than assumed:
    #   * a blank-NAMED row is creatable — ``_create_object("   ")`` is ACCEPTED
    #     and lands a real ``:Object``, because that door does no name validation;
    #   * a blank CARRIER is writable too, through the BORN-SUPERSEDED CREATE
    #     door: ``_refuse_bare_lifecycle_carrier`` returns as soon as the status
    #     IS ``superseded`` (``sdk.py:6359``) and never looks at the carrier. ⛔
    #     SCOPED TO THE STATUS-CARRIER AXIS: the CREATE door DOES have a
    #     successor-naming check on the ``goalState`` axis — ``_create_entity``
    #     calls ``_sanitize_props`` (``sdk.py:54508``), which refuses through
    #     ``_refuse_inconsistent_goal_ending`` (``sdk.py:9546``) →
    #     ``_goal_successor_named`` (``sdk.py:6893``), pinned on the CREATE door by
    #     ``tests/test_13035_goal_ending_consistency.py:1477``. What has no check
    #     there is the ``status``-carrier, which ``sdk.py:54520-54522`` states
    #     outright ("a born-superseded create that names the status stays
    #     writable"), and ``sdk.py:6528-6531`` records the consequence
    #     ("``create_object``/``create_subject`` have NO second check … so those
    #     rows were born ``superseded`` naming nobody"). The naming check on the
    #     UPDATE door is ``_assert_supersession_names_a_successor``
    #     (``sdk.py:55314``, called from one site, ``sdk.py:56726``), and
    #     ``_supersede_entity`` (``sdk.py:26058``, refusing at
    #     ``sdk.py:26241-26251``) refuses an empty stripped name on ITS door — but
    #     neither is the create door. So this guard closes a LIVE wrong-row move
    #     that a STATUS-ONLY blank carrier and a blank-named ``:Object`` can reach
    #     together, not a raw/imported shape alone.
    #
    # ⛔ THE TWO GUARDS ARE A PAIR, and that is stated because it was MEASURED:
    # removing EITHER side alone leaves 70/70 green across
    # ``test_14853_search_door.py`` (42) and
    # ``test_14721_superseded_never_outranks.py`` (28) — the 42/42 above is the
    # first file alone — because an EMPTY-KEY match
    # needs BOTH a blank CARRIER (``succ.strip()``) AND a blank-NAMED candidate
    # (``name.strip()``) — each guard alone still blocks the match, so neither is
    # independently load-bearing — while removing BOTH reds
    # ``test_a_BLANK_ONLY_carrier_or_name_is_inert`` and nothing else. They are kept
    # together because each one alone would silently reopen the hole if the other
    # side's rule ever changes — the same belt-and-braces the addressability check
    # uses. ⛔ AN EMPTY KEY IS NOT "ANYTHING PADDED": a padded-but-non-blank name
    # strips to its CONTENT and still resolves (measured: `superseded_by="  the new
    # claim  "` beside a row whose `content` is `"the new claim"` DOES move —
    # `['succ', 'stale']` — so padding is not inert). The empty key is the one key
    # every WHITESPACE-ONLY name collapses onto, and it is the only inert one.
    #
    # ⛔ WHY A REDUNDANT PAIR IS KEPT WHEN THE FAMILY ALLOWLIST WAS DELETED
    # (asked, so stated): the allowlist changed no OUTPUT on any page a read path
    # can BUILD — the key scopes a match to one family AND nothing writes a string
    # carrier on a point row (the reason at the top of this block, which is why the
    # key alone would not have been enough) — so no REACHABLE page reached it. That
    # is a statement about REACHABILITY on this head, not a rule about guards: the
    # self-naming guard ~30 lines below is kept while being red-proof over 30 000
    # random pages, because there it protects against a FUTURE placement body rather
    # than describing a present one. The distinguishing question is "does its
    # removal change any OUTPUT, now or under a plausible next body?", not "can a
    # test red it".
    # This pair DOES move output: remove both and the wrong-row move returns, which
    # is a measured red. Each half here blocks a real match too — it is only the
    # COMBINATION that is over-determined.
    name_hits: dict[tuple[str | None, str], int] = {}
    by_name: dict[tuple[str | None, str], int] = {}
    for i, row in enumerate(ann):
        name = row.get("content")
        if not (isinstance(name, str) and name.strip()):
            continue
        key = (row.get("entity_type"), name.strip())
        name_hits[key] = name_hits.get(key, 0) + 1
        if ids[i] in where:
            by_name[key] = i
    succ_of: list[str | None] = []
    for row, rid in zip(ann, ids, strict=True):
        succ = row.get("superseded_by")
        succ_id = str(succ.get("id")) if isinstance(succ, dict) and succ.get("id") else None
        if succ_id is None and isinstance(succ, str) and succ.strip():
            key = (row.get("entity_type"), succ.strip())
            if name_hits.get(key) == 1 and key in by_name:
                succ_id = ids[by_name[key]]
        # #16672 (Wave 2C.2): Band 2 (likely_superseded) leads with the
        # corroborated challenger while Band 1 (unverified_challenge) leaves the
        # established predecessor primary.
        if succ_id is None:
            prob_sup = row.get("supersession")
            if isinstance(prob_sup, dict) and prob_sup.get("band") == "likely_superseded":
                cand = prob_sup.get("new_id")
                if isinstance(cand, str) and cand:
                    succ_id = cand
        # Nothing this pass can hold the row below: no successor, a successor
        # that is not in this result set, an unaddressable row, or a row that
        # names ITSELF. The self-naming guard is load-bearing AGAINST THE BODY IT
        # WAS WRITTEN FOR: without it the move below pops the row and then looks
        # for the very id it removed, and the resulting exception propagates out
        # of ``rerank`` into ``_recall_state`` — the WHOLE state read fails, not
        # one row (``StopIteration`` from the previous shape's ``next(...)``;
        # ``ValueError`` from this one's ``list.index`` — both reproduced).
        # ⛔ MEASURED REDUNDANT ON THE CURRENT BODY, and kept deliberately: with
        # the depth walk's 1-cycle absorption (``_successor_depths``) the guard
        # can be deleted and every test stays green over 30 000 random pages, so
        # it is not the guard the suite can red — it is the guard that keeps the
        # failure from RETURNING with the next placement body.
        if (succ_id is None or succ_id == rid
                or rid not in where or succ_id not in where):
            succ_of.append(None)
            continue
        succ_of.append(succ_id)
    depths, in_cycle = _successor_depths(succ_of, where)
    by_depth: dict[int, list[int]] = {}
    for k, d in enumerate(depths):
        if succ_of[k] is not None and k not in in_cycle:
            by_depth.setdefault(d, []).append(k)
    if not by_depth:
        return ann
    # The placement structure (#15076): a doubly linked list over the SAME
    # indices as ``ann`` (so no row is ever copied or re-derived), a strictly
    # increasing integer tag per node as its order key, and ``edge`` = the node
    # at position ``ceil(page_limit) - 1`` — which for an integer ``page_limit``
    # is ``page_limit - 1``, and for a real is the last SERVED position (``2.5``
    # -> 2, see the ceiling note below), never ``page_limit - 1`` itself.
    # Nothing below compares positions; the two
    # order guards compare tags, which is what makes a placement O(1).
    nxt = [*range(1, n), -1]
    prv = [-1, *range(n - 1)]
    head = 0
    tag = [i * _TAG_SPACE for i in range(n)]
    # ⛔ The ORDER of these arms is load-bearing, and it is the SHIPPED guard's
    # order (``page_limit >= n`` / ``page_limit <= 0`` / ``page_limit - 1``):
    # both bounds are compared NATIVELY, before anything is converted to a float.
    # ``page_limit`` may be
    #   * an ``int`` of ANY magnitude — ``10**400`` has no float value, and
    #     ``math.isinf()``, ``math.isfinite()`` AND ``float()`` convert via
    #     ``PyFloat_AsDouble``, so any of them raises ``OverflowError`` before
    #     the bounds are reached, where the PRE-#15113 body's native
    #     ``page_limit >= n`` answered (measured at ``0e99134287d``, #15107's
    #     placement; ``origin/main`` after #15113 carries that ``OverflowError``,
    #     and fixing it forward is what this branch does). That is how the
    #     ``±inf`` fix RE-OPENED its own regression one value class over.
    #     ⛔ ``math.ceil()`` is NOT in that family and must not be blamed for it:
    #     it delegates to ``int.__ceil__`` and returns ``10**400`` unchanged
    #     (measured). Putting a ``float()`` guard in front of ``ceil`` "for
    #     safety" is exactly what reintroduces the bug — what matters is
    #     ORDERING (bounds first), not which normaliser is used.
    #     Pinned by ``test_a_page_limit_beyond_float_range_is_served_like_the_shipped_guard``;
    #   * a FLOAT, from an IN-PROCESS caller — not the MCP door: ``tortoise_recall``
    #     annotates ``limit: int | None`` and ``FunctionTool.from_function``
    #     validates with pydantic, which coerces ``2.0`` to ``2`` and REFUSES
    #     ``2.5`` (``int_from_float``). ``_recall_state`` annotates ``limit: int``
    #     and its doors (``_whole_limit``, ``sdk.py``) refuse a non-integral float,
    #     so ``2.5`` arrives only from a DIRECT ``StateRanker.rerank`` call.
    #     The shipped guard compared a POSITION against the limit, so for ``2.5``
    #     the last SERVED position is 2 — not 1 (truncation) and not the row at
    #     2.5 (an index);
    #   * ``±inf``, which the shipped guard ANSWERED (``inf > n - 1`` serves the
    #     whole page, ``-inf <= 0`` serves none) and which both bounds answer
    #     natively here, without a float conversion at all.
    # ⛔ ``edge`` is INITIALISED into ``[0, n - 2]`` and never ``n - 1`` — that is
    # what this arithmetic buys. It does NOT make ``n - 1`` unreachable during the
    # walk: the pop-step (``edge = nxt[edge]``) produces it from ``n - 2`` on every
    # page whose last row moves, and what keeps ``-1`` out of the two tag guards is
    # the in-loop correction block below (``if prv[edge] == s … elif tag[s] <
    # tag[edge]: edge = prv[edge]``), NOT this initialisation. Measured with a line
    # tracer over this file's suite: ``edge == n - 1`` is read on the BODY lines and
    # ZERO times on the guard lines, and ``edge == -1`` never occurs. Deleting the
    # correction block reds the random-pages differential; clamping the ADVANCE
    # instead changes nothing. So the two mechanisms are both load-bearing and
    # neither is "structural" on its own.
    #
    # The whole page being served is ``None``, NOT position ``n - 1``: initialising
    # ``edge`` at ``n - 1`` is what let the pop-step advance it to ``-1``.
    # ``page_limit > n - 1`` is exactly "the last row is served", so that arm
    # subsumes ``page_limit >= n`` for every type.
    # ``nan`` is NOT ordered against either bound. On the pre-#15113 body (#15107's
    # placement, measured at ``0e99134287d``) it fell through both arms and was
    # used as an index (``TypeError`` from ``tag[nan]``); ``origin/main`` after #15113 and
    # this branch both raise ``ValueError`` from ``math.ceil(nan)`` — so it is
    # refused either way. ⚠️ That is a DEVIATION from the pre-#15076 shipped body
    # (this repo's test reference), whose SINGLE ``there >= page_limit`` guard
    # falls through for ``nan`` and therefore serves the whole page — an accident
    # of an unordered comparison, not an answer. Deliberately not reproduced, and
    # pinned as a refusal by
    # ``test_an_unordered_page_limit_is_refused_rather_than_served``.
    if page_limit is None:
        edge = None          # no page is being cut: the guard never fires
    elif page_limit > n - 1:
        edge = None          # the last row is served: no page is being cut
    elif page_limit <= 0:
        edge = -2            # nothing served: the guard always fires
    else:
        # 0 < page_limit <= n - 1, so ``ceil(page_limit)`` is in ``[1, n - 1]``
        # and the INITIAL ``edge`` is in ``[0, n - 2]``. Safe to ``ceil`` here:
        # the value is already bounded, so no conversion can overflow.
        edge = math.ceil(page_limit) - 1
    for depth in sorted(by_depth):
        for k in by_depth[depth]:
            s = where[succ_of[k]]
            if tag[k] > tag[s]:
                continue                     # already correctly ranked
            if edge is not None:
                if edge == -2:
                    continue                 # nothing is served: see above
                if tag[s] > tag[edge]:
                    continue                 # the successor is not served
            # Pop the row UNCONDITIONALLY: only the EDGE ADVANCE is gated. Six of
            # the seven call sites pass no ``page_limit``, so gating the unlink
            # would leave the row in place AND insert a second copy of it.
            p, q = prv[k], nxt[k]
            if edge is not None and edge != -2 and tag[k] <= tag[edge]:
                edge = nxt[edge]
            if p != -1:
                nxt[p] = q
            else:
                head = q
            if q != -1:
                prv[q] = p
            # Insert immediately after the successor. ``nx`` is the row the
            # moved row lands in front OF; ``-1`` means the successor is the
            # list TAIL, which is why the tail branch below cannot read tag[-1].
            if edge is not None and edge != -2:
                if prv[edge] == s:
                    edge = k                 # the move lands exactly at the edge
                elif tag[s] < tag[edge]:
                    edge = prv[edge]         # the move lands strictly before it
            nx = nxt[s]
            new = _tag_between(tag, s, nx)
            if new is None:
                # The gap between s and nx closed. Re-space the whole list and
                # derive ONCE more: after a relabel every gap is a full SPACE,
                # so a second exhaustion would mean the invariant broke.
                _relabel_tags(tag, head, nxt)
                nx = nxt[s]
                new = _tag_between(tag, s, nx)
                if new is None:  # pragma: no cover - defensive
                    raise RuntimeError("tag gap exhausted after relabel")
            tag[k] = new
            prv[k] = s
            nxt[k] = nx
            nxt[s] = k
            if nx != -1:
                prv[nx] = k
    order = []
    i = head
    while i != -1:
        order.append(ann[i])
        i = nxt[i]
    return order


def _tag_between(tag: list[int], s: int, nx: int) -> int | None:
    """An order tag for a node inserted between ``s`` and ``nx`` (#15076).

    ``nx`` is ``-1`` when ``s`` is the list TAIL — a sentinel, NOT an index:
    reading ``tag[-1]`` there silently returns the LAST node's tag and duplicates
    an order key, which no order assertion can see (the duplicate only bites a
    later ``tag[k] > tag[s]`` comparison). So the tail returns ``tag[s] +
    SPACE``.

    Returns ``None`` when the midpoint equals ``tag[s]``, i.e. the gap is
    exhausted: the CALLER owns the response (it holds ``head``/``nxt``), calling
    :func:`_relabel_tags` and retrying once. Keeping that response out of this
    helper is what makes the relabel observable — its own effect is order-silent.
    """
    if nx == -1:
        return tag[s] + _TAG_SPACE
    mid = (tag[s] + tag[nx]) // 2
    if mid == tag[s]:
        return None
    return mid


def _relabel_tags(tag: list[int], head: int, nxt: list[int]) -> None:
    """Re-space every order tag to ``i * SPACE`` in list order (#15076).

    Called only when :func:`_tag_between` reports an exhausted gap — after ~64
    consecutive inserts into one slot. ``O(n)``, and amortised to ``O(n/64)``
    placements per call, which is the fan-in cost shape.
    """
    i = head
    t = 0
    while i != -1:
        tag[i] = t
        t += _TAG_SPACE
        i = nxt[i]


def _successor_depths(succ_of: list[str | None],
                      where: dict[str, int]) -> tuple[list[int], set[int]]:
    """Links from each row to a terminal successor — one walk per chain.

    ``A <- B <- C`` gives ``{C: 0, B: 1, A: 2}``. The walk is iterative and each
    row is visited once, so the whole thing is ``O(n)``; the placement pass in
    :func:`_superseded_below_successor` then needs one move per row, never
    ``n·(n-1)`` moves.

    Returns ``(depth, in_cycle)``. A row in a CYCLE is named in the second
    element and is NEVER placed: no order satisfies every edge of a cycle, so
    moving its members one at a time cannot converge on one — it just relocates
    rows the data says are unordered (and a 2-cycle's two placements cancel,
    which hides exactly that). A row that merely feeds the cycle is not in the
    set and still gets the chain depth that leads into it, so it is still held
    below the row it names.
    """
    n = len(succ_of)
    depth = [0] * n
    resolved = [False] * n
    in_cycle: set[int] = set()
    for start in range(n):
        if resolved[start]:
            continue
        path: list[int] = []
        on_path: dict[int, int] = {}
        i = start
        base = 0
        while True:
            if resolved[i]:
                base = depth[i]
                break
            seen_at = on_path.get(i)
            if seen_at is not None:
                members = path[seen_at:]
                in_cycle |= set(members)     # the cycle itself: unresolvable
                for j in members:
                    resolved[j] = True       # depth stays 0 ⇒ never moved
                path = path[:seen_at]
                base = 0
                break
            sid = succ_of[i]
            if sid is None:
                # A TERMINAL successor: depth 0 (it is never moved itself) and
                # NOT part of the chain being counted below it.
                depth[i] = 0
                resolved[i] = True
                base = 0
                break
            on_path[i] = len(path)
            path.append(i)
            i = where[sid]
        for j in reversed(path):
            base += 1
            depth[j] = base
            resolved[j] = True
    return depth, in_cycle


def _row_id(row: dict) -> str:
    """A result row's id under either spelling the read paths use."""
    return str(row.get("id") or row.get("node_id") or "")


class UnsupportedEntitySignals(ValueError):
    """No graph signal set exists for this ``entity_type`` — refuse, never guess.

    Raised by :meth:`GraphRanker._fetch_signals` / :meth:`StateRanker.rerank`
    for a label the module has no signal fetch for. Before #12184 such a
    label silently received POINT signals; a caller that asked for a ranking
    it could not have got back a plausible one instead. A ``ValueError``
    subclass so existing `except ValueError` callers keep their behaviour.
    """


#: entity_type → (graph label, identity property, extra INBOUND edge predicates
#: beyond ``ABOUT_EDGE_TYPES``). ``document`` is a ``:Source`` (D10, ONTOLOGY
#: §4.4) and a Source resolves by ``url``, not ``id`` (#149) — the same
#: three-way id field ``search_engine``'s legs use. ``source``/``document`` add
#: ``extractedFrom`` because that is the edge a claim carries to the document it
#: was read from (§3.3): the claims ABOUT a source are the claims extracted
#: FROM it.
ENTITY_SIGNAL_SPECS: dict[str, tuple[str, str, tuple[str, ...]]] = {
    "object": ("Object", "id", ()),
    "subject": ("Subject", "id", ()),
    "source": ("Source", "url", ("extractedFrom",)),
    "document": ("Source", "url", ("extractedFrom",)),
}


#: entity_type → the fetch that answers for it. Every member of
#: ``VALID_ENTITY_TYPES`` is present; a label outside this map is REFUSED.
#: ``operator`` → point is a routing declaration, not a fallback (§4.3).
SIGNAL_FAMILY_BY_ENTITY_TYPE: dict[str, str] = {
    "point": "point",
    "operator": "point",
    "event": "event",
    **{et: "entity" for et in ENTITY_SIGNAL_SPECS},
}


def signal_family_for(entity_type: str) -> str:
    """The signal FAMILY a label is ranked with — or a loud refusal.

    ONE home for the question "which signals does this row type get?" so
    ``GraphRanker`` and ``StateRanker`` cannot drift apart again (#12184
    audit point 4: both dispatched internally and both silently fell back to
    point signals).
    """
    family = SIGNAL_FAMILY_BY_ENTITY_TYPE.get(entity_type)
    if family is None:
        raise UnsupportedEntitySignals(
            f"no graph signal set for entity_type {entity_type!r}: refusing to "
            f"rank it rather than scoring it with another row type's signals. "
            f"Known labels: {sorted(SIGNAL_FAMILY_BY_ENTITY_TYPE)}")
    return family


def _entity_row_name(result: dict) -> str:
    """The entity surface a result row carries.

    ``name`` is the entity's natural key (``:Object``/``:Subject``); the
    search rows that reach a ranker carry it as ``content`` (the read's
    unified key) or as ``name`` on a to-dict'ed entity. A Point carries
    ``content`` and no identity property at all — which is why the identity
    term below is only computed for entity-shaped rows.
    """
    for key in ("name", "content"):
        val = result.get(key)
        if isinstance(val, str) and val.strip():
            return val
    return ""


def _identity_match(result: dict, query: str | None) -> bool:
    """Is this row the entity the query names — under the identity ladder's fold?

    ``entity_resolver.normalize_entity_name`` is the ONE stored-name fold
    (#12047, tightened in #17487: NFKC → casefold → drop a leading article →
    benign separators to space, identity-bearing punctuation kept), i.e. the fold
    an exact identity match uses. Using it here means
    the ranker's "these are the same name" agrees with the matcher's, instead
    of introducing a second fold that would drift.

    Deliberately BOOLEAN, not a fuzzy score: this term says "the query IS
    this entity's name", which is a categorical identity verdict, not a
    similarity to be tuned. Fuzzy name similarity is the match ladder's
    question, and #11901 records a second similarity constant as a REFUSED
    row.
    """
    if not query or not query.strip():
        return False
    name = _entity_row_name(result)
    if not name:
        return False
    try:
        from .entity_resolver import normalize_entity_name
        return normalize_entity_name(name) == normalize_entity_name(query)
    except Exception as exc:  # pragma: no cover — defensive: a fold failure is not an identity
        # #16917: never quote the user's query in a log line — class + length only.
        logger.warning("identity fold failed (%s, query_len=%d)",
                       type(exc).__name__, len(query))
        return False


#: #16668 Wave 2B.1 — Derived Structural Groundedness constants.
#: Strictly orthogonal to EP truth confidence (docs/ONTOLOGY.md §2/§5, #7860 D12):
#: zero persisted salience column on `:Object`, zero `ep_alpha`/`ep_beta` writes.
#: Stages map derived groundedness onto the 3 graduated surfacing tiers ratified
#: in #16668 (2026-12-17 Owner Decision — D2a Option A).
GROUNDING_STAGE_STAGING = "staging"
GROUNDING_STAGE_EMERGING = "emerging"
GROUNDING_STAGE_ESTABLISHED = "established"
GROUNDING_STAGES: tuple[str, ...] = (
    GROUNDING_STAGE_STAGING,
    GROUNDING_STAGE_EMERGING,
    GROUNDING_STAGE_ESTABLISHED,
)

# Source pseudo-count weights for untiered operational sources (tiered T0-T4
# sources flow through `source_credibility.aggregate_prior` directly).
_GROUNDING_UNTIERED_SOURCE_PC = 1.0   # matches T3 baseline evidence
_GROUNDING_SESSION_SOURCE_PC = 0.25   # ephemeral chat/agentSession transcript
_GROUNDING_SOURCE_HALF_SAT = 2.0
_GROUNDING_DIVERSITY_HALF_SAT = 2.5
_GROUNDING_SOURCE_WEIGHT = 0.60
_GROUNDING_DIVERSITY_WEIGHT = 0.40
_GROUNDING_RECENCY_HALF_LIFE_DAYS = 180.0
_GROUNDING_RECENCY_FLOOR = 0.50
_GROUNDING_EMERGING_THRESHOLD = 0.25
_GROUNDING_ESTABLISHED_THRESHOLD = 0.42

# SKOS / taxonomy / provenance edge types excluded from cross-spine neighbor
# diversity so ontology scaffolding never inflates structural groundedness.
_GROUNDING_EXCLUDED_RELS: tuple[str, ...] = (
    "HAS_KIND",
    "HAS_GENRE",
    "BROADER",
    "RELATED",
    "EXACT_MATCH",
    "TAGGED",
    "extractedFrom",
    "references",
)
_GROUNDING_EXCLUDED_RELS_CYPHER = ", ".join(
    f"'{rel}'" for rel in _GROUNDING_EXCLUDED_RELS
)


def _is_goal_kind(value: object) -> bool:
    """True when an entity kind/type denotes a Goal node."""
    if not isinstance(value, str):
        return False
    norm = value.strip().lower()
    return norm in ("goal", "core:goal") or norm.endswith(":goal")


def _source_canonical_key(src: dict, fallback_idx: int) -> str:
    """Canonical deduplication key for a source row (S0a identity)."""
    for key in ("canonical_url", "canonicalUrl", "url", "id"):
        val = src.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return f"__anon_source_{fallback_idx}"


def compute_structural_grounding(
    *,
    sources: Iterable[dict] = (),
    decision_links: int = 0,
    goal_links: int = 0,
    distinct_neighbor_kinds: int = 0,
    last_active_at: str | None = None,
    now: datetime | None = None,
) -> dict[str, object]:
    """Compute query/consolidation-time derived Structural Groundedness (#16668).

    Pure function (zero graph I/O, zero persisted salience column, strictly
    orthogonal to EP truth confidence per docs/ONTOLOGY.md §2/§5 `#7860` D12).

    Combines three factors into a bounded ``score`` in ``[0.0, 1.0]`` and a
    3-stage surfacing tier (``"staging"`` | ``"emerging"`` | ``"established"``):
      1. **Corroborated source diversity**: distinct `:Source` nodes deduplicated
         by canonical identity (S0a), weighted by ``source_credibility.py`` tiers
         (T0–T4 via ``aggregate_prior``) with ``log2(N+1)`` anti-Sybil
         diminishing returns — 10 mentions in 1 chat transcript count as 1
         session source, never graduating to ``"established"``.
      2. **Cross-spine relation diversity**: log-damped links to Decisions,
         Goals, and distinct non-SKOS neighbor entity kinds (hub-damped so raw
         edge degree alone cannot dominate).
      3. **Gentle recency**: bounded ``[0.5, 1.0]`` recency multiplier (180-day
         half-life) so active concepts stay fresh while perennial Spine entities
         never collapse from age alone.

    Returns a plain-language breakdown dict consumed by ranking, Wave 3A's
    Inspector (*"How well-established"*), and Wave 2C.2's supersession
    resistance.
    """
    ref_now = now or datetime.now(timezone.utc)  # noqa: UP017

    # 1. Deduplicate sources by canonical identity (anti-Sybil: N mentions from
    #    the same source collapse to 1 distinct source).
    dedup_sources: dict[str, dict] = {}
    for idx, raw in enumerate(sources or ()):
        if not isinstance(raw, dict):
            continue
        key = _source_canonical_key(raw, idx)
        if key not in dedup_sources:
            dedup_sources[key] = raw

    tiered_groups: list[tuple[str, str | None, str | None, float]] = []
    untiered_dates: list[datetime] = []
    untiered_count = 0
    session_dates: list[datetime] = []
    session_count = 0
    activity_dates: list[datetime] = []

    if last_active_at:
        dt = _parse_iso(last_active_at)
        if dt is not None:
            activity_dates.append(dt)

    for src in dedup_sources.values():
        cred_tier = src.get("credibility_tier") or src.get("credibilityTier")
        src_kind = src.get("source_kind") or src.get("sourceKind")
        src_date = src.get("source_date") or src.get("sourceDate")
        ingested = (
            src.get("ingested_at")
            or src.get("ingestedAt")
            or src.get("created_at")
            or src.get("createdAt")
        )
        for ts_raw in (src_date, ingested):
            dt = _parse_iso(ts_raw)
            if dt is not None:
                activity_dates.append(dt)

        if src_kind == "agentSession":
            session_count += 1
            dt = _parse_iso(src_date) or _parse_iso(ingested)
            if dt is not None:
                session_dates.append(dt)
        else:
            tier = _resolve_source_tier(cred_tier, src_kind)
            if tier is not None:
                tiered_groups.append((tier, src_date, ingested, 1.0))
            else:
                untiered_count += 1
                dt = _parse_iso(src_date) or _parse_iso(ingested)
                if dt is not None:
                    untiered_dates.append(dt)

    tiered_pc = 0.0
    if tiered_groups:
        alpha, _beta = aggregate_prior(tiered_groups, now=ref_now)
        tiered_pc = max(0.0, alpha - 1.0)

    untiered_pc = 0.0
    if untiered_count > 0:
        latest_u = max(untiered_dates).isoformat() if untiered_dates else None
        decay_u = _source_decay_factor(latest_u, None, now=ref_now)
        untiered_pc = (
            math.log2(untiered_count + 1.0)
            * decay_u
            * _GROUNDING_UNTIERED_SOURCE_PC
        )

    session_pc = 0.0
    if session_count > 0:
        latest_s = max(session_dates).isoformat() if session_dates else None
        decay_s = _source_decay_factor(latest_s, None, now=ref_now)
        session_pc = (
            math.log2(session_count + 1.0)
            * decay_s
            * _GROUNDING_SESSION_SOURCE_PC
        )

    source_pc = tiered_pc + untiered_pc + session_pc
    source_score = (
        source_pc / (source_pc + _GROUNDING_SOURCE_HALF_SAT)
        if source_pc > 0.0
        else 0.0
    )

    # 2. Cross-spine relation diversity (hub-damped via log2).
    d_links = max(0, int(decision_links or 0))
    g_links = max(0, int(goal_links or 0))
    n_kinds = max(0, int(distinct_neighbor_kinds or 0))
    spine_units = (
        1.5 * math.log2(1.0 + d_links)
        + 1.2 * math.log2(1.0 + g_links)
        + 0.5 * math.log2(1.0 + n_kinds)
    )
    diversity_score = (
        spine_units / (spine_units + _GROUNDING_DIVERSITY_HALF_SAT)
        if spine_units > 0.0
        else 0.0
    )

    # 3. Gentle recency multiplier in [0.5, 1.0] (missing timestamps → 1.0).
    if activity_dates:
        latest_activity = max(activity_dates)
        age_days = max(0.0, (ref_now - latest_activity).total_seconds() / 86400.0)
        raw_recency = recency_decay(age_days, _GROUNDING_RECENCY_HALF_LIFE_DAYS)
        recency_factor = (
            _GROUNDING_RECENCY_FLOOR
            + (1.0 - _GROUNDING_RECENCY_FLOOR) * raw_recency
        )
    else:
        recency_factor = 1.0

    raw_score = (
        _GROUNDING_SOURCE_WEIGHT * source_score
        + _GROUNDING_DIVERSITY_WEIGHT * diversity_score
    )
    score = round(min(1.0, max(0.0, raw_score * recency_factor)), 4)

    distinct_sources = len(dedup_sources)
    corroborated = distinct_sources >= 2 or d_links >= 1 or g_links >= 1
    if score >= _GROUNDING_ESTABLISHED_THRESHOLD and corroborated:
        stage = GROUNDING_STAGE_ESTABLISHED
    elif score >= _GROUNDING_EMERGING_THRESHOLD:
        stage = GROUNDING_STAGE_EMERGING
    else:
        stage = GROUNDING_STAGE_STAGING

    return {
        "score": score,
        "stage": stage,
        "distinct_sources": distinct_sources,
        "decision_links": d_links,
        "goal_links": g_links,
        "distinct_neighbor_kinds": n_kinds,
        "source_score": round(source_score, 4),
        "diversity_score": round(diversity_score, 4),
        "recency_factor": round(recency_factor, 4),
    }


def _fetch_entity_grounding_inputs(
    projection,
    ids: list[str],
    *,
    label: str,
    key_expr: str,
    source_aliases: dict[str | int, str] | None,
    entity_pids: dict[str, list[str]],
    entity_visible: dict[str, bool],
    vis: frozenset[str] | None,
) -> dict[str, dict]:
    """Batch-fetch corroborated sources and cross-spine neighbors for entities.

    Respects active visibility scope ``vis`` strictly: hidden sources, hidden
    claims, and hidden neighbors are excluded before grounding is computed.
    """
    per_entity: dict[str, dict] = {
        eid: {
            "sources": [],
            "decision_ids": set(),
            "goal_ids": set(),
            "neighbor_kinds": set(),
            "last_active_at": None,
        }
        for eid in ids
    }

    def _source_visible(sid, surl) -> bool:
        if vis is None:
            return True
        if source_aliases is not None:
            # A visible claim can reference several sources. Reuse only
            # aliases whose physical ownership the SDK already verified.
            return is_id_visible(sid, vis) or (
                source_aliases.get(sid) == surl and is_id_visible(surl, vis))
        return (
            (isinstance(surl, str) and bool(surl) and is_id_visible(surl, vis))
            or (isinstance(sid, str) and bool(sid) and is_id_visible(sid, vis))
        )

    def _record_source(eid: str, row) -> None:
        if eid not in per_entity or not entity_visible.get(eid, True):
            return
        sid, surl, canonical_url, cred_tier, src_kind, src_date, ingested_at, created_at = row
        if not _source_visible(sid, surl):
            return
        per_entity[eid]["sources"].append({
            "id": sid,
            "url": surl,
            "canonicalUrl": canonical_url,
            "credibilityTier": cred_tier,
            "sourceKind": src_kind,
            "sourceDate": src_date,
            "ingestedAt": ingested_at,
            "createdAt": created_at,
        })

    def _bump_latest(eid: str, ts_val) -> None:
        if not ts_val or eid not in per_entity:
            return
        dt = _parse_iso(ts_val)
        if dt is None:
            return
        cur = per_entity[eid]["last_active_at"]
        cur_dt = _parse_iso(cur) if cur else None
        if cur_dt is None or dt > cur_dt:
            per_entity[eid]["last_active_at"] = dt.isoformat()

    # 1. Claim-mediated sources: (visible claim p)-[:extractedFrom]->(s:Source)
    all_pids = sorted({
        pid
        for eid, pids in entity_pids.items()
        if entity_visible.get(eid, True)
        for pid in pids
        if pid
    })
    if all_pids:
        pid_to_eids: dict[str, list[str]] = {}
        for eid, pids in entity_pids.items():
            if not entity_visible.get(eid, True):
                continue
            for pid in pids:
                if pid:
                    pid_to_eids.setdefault(pid, []).append(eid)
        source_key = "s.id"
        if source_aliases is not None:
            from .search_engine import _id_expr

            source_key = _id_expr("s", "source", "id")
        src_claim_rows = epistemic_sweep(
            projection.g,
            "MATCH (p:{label}) WHERE p.id IN $pids "
            "WITH p "
            "MATCH (p)-[:extractedFrom]->(s:Source) "
            f"RETURN p.id, {source_key}, s.url, s.canonicalUrl, s.credibilityTier, "
            "s.sourceKind, s.sourceDate, s.ingestedAt, s.createdAt",
            {"pids": all_pids},
        )
        for row in src_claim_rows:
            pid = row[0]
            for eid in pid_to_eids.get(pid, ()):
                _record_source(eid, row[1:9])

    # 2. Direct entity sources: (n)-[:extractedFrom]->(s:Source) and
    #    (s:Source)-[:references]->(n).
    if label != "Source":
        for direct_cypher in (
            "MATCH (n:" + label + ") WHERE " + key_expr + " IN $ids "
            "WITH n "
            "MATCH (n)-[:extractedFrom]->(s:Source) "
            "RETURN " + key_expr + ", s.id, s.url, s.canonicalUrl, "
            "s.credibilityTier, s.sourceKind, s.sourceDate, s.ingestedAt, s.createdAt",
            "MATCH (n:" + label + ") WHERE " + key_expr + " IN $ids "
            "WITH n "
            "MATCH (s:Source)-[:references]->(n) "
            "RETURN " + key_expr + ", s.id, s.url, s.canonicalUrl, "
            "s.credibilityTier, s.sourceKind, s.sourceDate, s.ingestedAt, s.createdAt",
        ):
            for row in projection.g.query(direct_cypher, params={"ids": ids}).result_set:
                _record_source(row[0], row[1:9])

    # 3. Cross-spine non-SKOS neighbors (Decisions, Goals, distinct entity kinds).
    nb_cypher = (
        "MATCH (n:" + label + ") WHERE " + key_expr + " IN $ids "
        "WITH n "
        "MATCH (n)-[r]-(nb) "
        f"WHERE NOT type(r) IN [{_GROUNDING_EXCLUDED_RELS_CYPHER}] "
        "  AND NOT nb:Concept AND NOT nb:ConceptScheme AND NOT nb:Tag "
        "  AND NOT nb:GraphEvent AND NOT nb:Source "
        "  AND (NOT nb:Point OR nb.pointType IN ['goal', 'core:goal'] "
        "       OR nb.kind IN ['goal', 'core:goal']) "
        "RETURN " + key_expr + ", coalesce(nb.id, nb.eventId), labels(nb), "
        "nb.eventKind, nb.objectKind, nb.objectType, nb.kind, nb.subjectType, "
        "nb.pointType, coalesce(nb.updatedAt, nb.startedAt, nb.createdAt)"
    )
    for row in projection.g.query(nb_cypher, params={"ids": ids}).result_set:
        eid = row[0]
        if eid not in per_entity or not entity_visible.get(eid, True):
            continue
        nb_id = row[1]
        if vis is not None and not (isinstance(nb_id, str) and nb_id and is_id_visible(nb_id, vis)):
            continue
        nb_labels = set(row[2] or ())
        nb_event_kind = row[3]
        nb_obj_kind = row[4] or row[5] or row[6]
        nb_subj_kind = row[7] or row[6]
        nb_pt_kind = row[8] or row[6]
        _bump_latest(eid, row[9])

        entry = per_entity[eid]
        if "Event" in nb_labels:
            if names_a_decision(nb_event_kind):
                if nb_id:
                    entry["decision_ids"].add(nb_id)
                entry["neighbor_kinds"].add("event:decision")
            else:
                ev_tag = str(nb_event_kind).strip().lower() if nb_event_kind else "event"
                entry["neighbor_kinds"].add(f"event:{ev_tag}")
        elif "Object" in nb_labels:
            if _is_goal_kind(nb_obj_kind):
                if nb_id:
                    entry["goal_ids"].add(nb_id)
                entry["neighbor_kinds"].add("object:goal")
            else:
                obj_tag = str(nb_obj_kind).strip().lower() if nb_obj_kind else "object"
                entry["neighbor_kinds"].add(f"object:{obj_tag}")
        elif "Subject" in nb_labels:
            subj_tag = str(nb_subj_kind).strip().lower() if nb_subj_kind else "subject"
            entry["neighbor_kinds"].add(f"subject:{subj_tag}")
        elif "Point" in nb_labels and _is_goal_kind(nb_pt_kind):
            if nb_id:
                entry["goal_ids"].add(nb_id)
            entry["neighbor_kinds"].add("point:goal")

    return per_entity


def fetch_entity_signals(projection, ids: list[str], *, entity_type: str,
                         point_signals,
                         visible_ids: set[str] | frozenset[str] | None = None,
                         now: datetime | None = None,
                         ) -> dict[str, dict]:
    """Batch-fetch the ENTITY signal set for ``ids`` (#12184).

    Shared by ``GraphRanker`` and ``StateRanker`` so the two rankers can never
    disagree on what an Object/Subject/Source is measured by. ``point_signals``
    is the caller's own ``_fetch_point_signals`` (the two classes keep their
    own point reads — ``StateRanker``'s also counts degree centrality), and it
    is called ONCE for the union of the entities' inbound claims.

    The output keeps the point signal shape (plus ``is_entity``) so every
    consumer in ``rerank`` keeps reading one dict shape for every family.
    """
    if not ids:
        return {}
    vis = resolve_visible_ids(visible_ids)
    label, id_prop, extra_preds = ENTITY_SIGNAL_SPECS[entity_type]
    # SDK batches carry physical IDs and only the URL aliases verified by
    # the search. Use the same key for claims, dates and grounding reads.
    binding = _signal_binding(projection, ids)
    aliases = binding.source_aliases if binding is not None else None
    if label == "Source" and aliases is not None:
        id_prop = "id"
        # Pass plain scalars to the graph driver.
        ids = [int(key) if isinstance(key, int) else str(key) for key in ids]
        # A forwarding worker may have no caller context, or a narrower
        # one. Neither the worker nor an explicit filter can widen the
        # visibility of the batch that supplied these physical keys.
        scope = binding.source_visible_ids
        if scope is not None:
            vis = scope if vis is None else scope & vis
    key_expr = "n." + id_prop
    if label == "Source" and aliases is not None and any(isinstance(key, int) for key in ids):
        from .search_engine import _id_expr

        key_expr = _id_expr("n", entity_type, "id")
    preds = "|".join(tuple(extra_preds) + tuple(ABOUT_EDGE_TYPES))
    if vis is None:
        cypher = (
            "MATCH (n:" + label + ") WHERE " + key_expr + " IN $ids "
            # The traversal position may hold ANY epistemic label (#7927): the
            # claims about an Object/Subject can be Points, and a Source's claims
            # are extractedFrom Points. ``p.id IS NOT NULL`` is #8538's rule — a
            # belief with no id cannot be re-anchored into the id-keyed point read
            # below, so counting it toward degree would report a measured entity
            # with a phantom degree.
            "OPTIONAL MATCH (p)-[a:" + preds + "]->(n) "
            f"  WHERE {epistemic_disjunction('p')} AND p.id IS NOT NULL "
            "WITH n, count(a) AS claim_degree, collect(DISTINCT p.id) AS pids "
            "RETURN " + key_expr + ", claim_degree, pids, n.createdAt"
        )
    else:
        # #16596 P2: under an active caller-visibility scope, count ONLY
        # caller-visible inbound `about*` / `extra_preds` edges and average
        # belief strictly across those visible claims so hidden claims cannot
        # inflate claim_degree, confidence, ep_state, or entity ranking score.
        _src_id_col = ", n.id" if label == "Source" and id_prop == "url" else ""
        cypher = (
            "MATCH (n:" + label + ") WHERE " + key_expr + " IN $ids "
            "WITH n "
            "OPTIONAL MATCH (p)-[a:" + preds + "]->(n) "
            f"  WHERE {epistemic_disjunction('p')} AND p.id IS NOT NULL "
            "WITH n, collect(p.id) AS edge_pids "
            "RETURN " + key_expr + ", edge_pids, n.createdAt" + _src_id_col
        )
    raw_rows = projection.g.query(cypher, params={"ids": ids}).result_set
    if label == "Source" and id_prop == "url":
        # Legacy callers have only URLs. An ambiguous URL has no signal
        # owner, even when one of the siblings is visible.
        from collections import Counter

        counts = Counter(row[0] for row in raw_rows)
        raw_rows = [row for row in raw_rows if counts[row[0]] == 1]
    entity_visible_map: dict[str, bool] = {}
    if vis is None:
        rows = raw_rows
        for row in rows:
            entity_visible_map[row[0]] = True
    else:
        rows = []
        for raw_row in raw_rows:
            eid = raw_row[0]
            edge_pids = raw_row[1] or ()
            created = raw_row[2] if len(raw_row) > 2 else None
            alt_id = raw_row[3] if len(raw_row) > 3 else None
            if label == "Source" and aliases is not None:
                alt_id = aliases.get(eid)
            entity_visible = is_id_visible(eid, vis) or (
                alt_id is not None and is_id_visible(alt_id, vis)
            )
            entity_visible_map[eid] = entity_visible
            if not entity_visible:
                vis_edge_pids: list[str] = []
            else:
                vis_edge_pids = [
                    p for p in edge_pids if p and is_id_visible(p, vis)
                ]
            rows.append([
                eid,
                len(vis_edge_pids),
                list(dict.fromkeys(vis_edge_pids)),
                created,
            ])
    all_pids = sorted({pid for row in rows for pid in (row[2] or ()) if pid})
    with ep_visibility_scope(vis) if aliases is not None else nullcontext():
        point_sigs = point_signals(all_pids) if all_pids else {}
    entity_pids_map = {row[0]: list(row[2] or ()) for row in rows}
    fetched_ids = [row[0] for row in rows]
    grounding_inputs = (
        _fetch_entity_grounding_inputs(
            projection,
            fetched_ids,
            label=label,
            key_expr=key_expr,
            source_aliases=aliases if label == "Source" else None,
            entity_pids=entity_pids_map,
            entity_visible=entity_visible_map,
            vis=vis,
        )
        if fetched_ids
        else {}
    )
    out: dict[str, dict] = {}
    for row in rows:
        eid, claim_degree, pids = row[0], int(row[1]), row[2] or ()
        confs = [point_sigs[p]["confidence"] for p in pids
                 if p in point_sigs and point_sigs[p].get("confidence") is not None]
        measured = [p for p in pids
                    if p in point_sigs and point_sigs[p].get("confidence") is not None]
        created = row[3] if len(row) > 3 else None
        g_in = grounding_inputs.get(eid) or {}
        last_active = g_in.get("last_active_at") or created
        structural_grounding = compute_structural_grounding(
            sources=g_in.get("sources") or (),
            decision_links=len(g_in.get("decision_ids") or ()),
            goal_links=len(g_in.get("goal_ids") or ()),
            distinct_neighbor_kinds=len(g_in.get("neighbor_kinds") or ()),
            last_active_at=last_active,
            now=now,
        )
        out[eid] = {
            "confidence": (round(sum(confs) / len(confs), 6)
                           if confs else None),
            # #11702's three states, one level up: a mean over declared priors
            # is a PRIOR; at least one EP-measured claim makes it a
            # MEASUREMENT; no claim belief at all is ABSENT.
            "ep_state": (EP_STATE_ABSENT if not confs
                         else EP_STATE_MEASURED
                         if any(point_sigs[p].get("has_ep") for p in measured)
                         else EP_STATE_BASELINE),
            "has_ep": len(confs) > 0,
            "has_prior": any(point_sigs[p].get("has_prior") for p in pids
                             if p in point_sigs),
            "degree": claim_degree,
            "created": created,
            "variance": 0.0,
            "contested": False,
            "status": "",
            "draft": False,
            #: Which family produced this dict. ``rerank`` reads it to label
            #: the breakdown; ``graph_boost`` reads it to pick the entity
            #: formula instead of silently reusing the point one.
            "is_entity": True,
            #: #16668 Wave 2B.1 — query-time derived Structural Groundedness
            #: (strictly orthogonal to EP truth confidence; zero persisted col).
            "structural_grounding": structural_grounding,
        }
    return out


# A ranker can copy the rows into an ordinary list and forward a subset
# to a worker without the caller's context. Carry the binding on each
# internal key, preserving its equality and hash for score lookups.
class _PhysicalSourceId(str):
    pass


class _SourceStubId(int):
    pass


class _SignalBinding:
    def __init__(self, projection, ids, snapshots, *, source_aliases=None):
        self.projection_id = id(projection)
        self.source_aliases = source_aliases
        self.source_visible_ids = resolve_visible_ids() if source_aliases is not None else None
        self.ids = frozenset(ids)
        self.rebound = ids if isinstance(ids, _SignalBatch) else None
        self.snapshots = (None if snapshots is None else
                          {pid: snapshots[pid] for pid in self.ids if pid in snapshots})

    def source_key(self, key):
        tagged = _SourceStubId(key) if isinstance(key, int) else _PhysicalSourceId(key)
        tagged.binding = self
        return tagged

    def __deepcopy__(self, memo):
        # All copies must expire together when the SDK call ends.
        return self


_point_signal_context: ContextVar[_SignalBinding | None] = ContextVar(
    "point_signal_context", default=None)


class _SignalBatch(list):
    def __init__(self, values, binding):
        super().__init__(values)
        self.binding = binding


def _signal_binding(projection, ids):
    # Forwarding rankers can copy the batch in this context. A worker can
    # instead receive the original batch with an unrelated inherited context.
    binding = _point_signal_context.get()
    if ids and isinstance(ids[0], (_PhysicalSourceId, _SourceStubId)):
        binding = ids[0].binding
        if (binding.projection_id != id(projection)
                or any(getattr(key, "binding", None) is not binding for key in ids)):
            raise ValueError("Source signals require one search batch and projection")
    elif isinstance(ids, _SignalBatch) and (binding is None or binding.rebound is not ids):
        binding = ids.binding
    if binding is None or binding.projection_id != id(projection):
        return None
    # Source adapters can forward a shorter page. Point snapshots still
    # require the exact batch for which the SDK fetched them.
    if binding.source_aliases is not None:
        return binding if binding.ids.issuperset(ids) else None
    return binding if binding.ids == frozenset(ids) else None


@contextmanager
def _point_signal_scope(projection, ids, snapshots, *, source_aliases=None):
    binding = _SignalBinding(projection, ids, snapshots, source_aliases=source_aliases)
    token = _point_signal_context.set(binding)
    try:
        yield binding
    finally:
        binding.snapshots = None
        if binding.source_aliases is not None:
            binding.source_aliases = {}  # expire grants, retain physical-key semantics
            binding.source_visible_ids = frozenset()
        binding.rebound = None
        _point_signal_context.reset(token)


class GraphRanker:
    """Re-rank search results using graph topology signals.

    Composable into any ranking surface (``tortoise_fts_query`` with
    ``order_by="graph"``, ``suggest_entry_points``, future surfaces). Each
    signal is independently configurable; all weights are constructor args.

    ``projection`` may be None for pure unit testing — graph signals are then
    read from the result dicts themselves (keys ``graph_confidence``,
    ``graph_degree``, ``graph_about_objects``, ``createdAt``/``startedAt``).
    """

    def __init__(
        self,
        projection=None, *,
        similarity_weight: float = DEFAULT_SIMILARITY_WEIGHT,
        graph_boost_weight: float = DEFAULT_GRAPH_BOOST_WEIGHT,
        recency_weight: float = DEFAULT_RECENCY_WEIGHT,
        recency_half_life_days: float = DEFAULT_HALF_LIFE_DAYS,
        use_degree: bool = True,
        now=None,
    ):
        total = similarity_weight + graph_boost_weight + recency_weight
        if abs(total - 1.0) > 1e-6:
            raise ValueError(
                f"weights must sum to 1.0, got {total:.4f} "
                f"({similarity_weight} + {graph_boost_weight} + {recency_weight})"
            )
        self.projection = projection
        self.similarity_weight = similarity_weight
        self.graph_boost_weight = graph_boost_weight
        self.recency_weight = recency_weight
        self.recency_half_life_days = recency_half_life_days
        # #1348: use_degree=False isolates the CONFIDENCE contribution (ablation
        # arm — degree term neutralized so the graph_boost is confidence-only).
        # ⚠️ It applies to EVERY signal family, entity rows included (#12184
        # review N3): each family's degree term is a degree, so an arm that
        # skipped the gate for one family would stop isolating belief there.
        self.use_degree = use_degree
        # #10137: set by every `rerank` call — whether the graph signal read
        # actually ANSWERED (see `_fetch_signals`). Read by the caller to label
        # the order honestly; ``None`` until a rerank has run, which
        # `belief_read_for` reports as "no claim".
        self.signals_read: bool | None = None
        self.signals_answered: frozenset = frozenset()
        # #12184: whether the ENTITY read found any graph structure to order
        # on. `signals_read` says the read ANSWERED; this says the answer
        # DISTINGUISHED the rows. They are different facts, and conflating them
        # is what made a constant graph term read as a graph verdict. `None`
        # for point/event families (not applicable), `False` when every entity
        # row answered `degree: 0` and `confidence: null` — the order is then
        # the legs' relevance alone, and the caller can say so instead of
        # presenting it as graph-informed.
        self.signals_informative: bool | None = None
        # #2952: recency decay is INTENTIONAL product behaviour (γ·e^(-λ·age),
        # 30-day half-life), so the fix is not to delete it but to make the
        # reference time it measures against EXPLICIT and injectable. A caller
        # replaying a fixed store (eval lane, reproducibility audit) passes a
        # pinned ``now`` and gets a ranking that is byte-identical across a
        # wall-clock jump; the default stays the live UTC clock (unchanged
        # behaviour for every existing caller).
        self._now = now if now is not None else (
            lambda: datetime.now(timezone.utc))  # noqa: UP017

    # ── Public API ────────────────────────────────────────────────────────

    def rerank(
        self,
        results: list[dict],
        *,
        entity_type: str = "point",
        query: str | None = None,
        visible_ids: set[str] | frozenset[str] | None = None,
    ) -> list[dict]:
        """Re-rank results, each annotated with a ``graph_ranking`` breakdown.

        Each result dict needs at least ``id`` and a similarity-like field
        (``scores.rrf``, else ``similarity``, else ``confidence``). Returns the
        list sorted by final_score descending; input dicts are NOT mutated —
        annotated copies are returned.

        W4-b (issue #2102): ``query`` is OPTIONAL.  When a query is present
        AND the W4 flag is on, contested points whose conflict is
        query-relevant receive a bounded graph-boost increment
        (``w4_contested_boost``) — flag-off or no-query runs are
        byte-identical to the pre-W4-b ranking (R11 golden-ordering
        regression)."""
        self.signals_read = False
        self.signals_answered = frozenset()
        self.signals_informative = None
        if not results:
            return results

        ids = [r.get("id") for r in results if r.get("id")]
        if isinstance(results, _SignalBatch):
            ids = _SignalBatch(ids, results.binding)
        # #10137 review P1: `signals_read` is the READ's outcome, not the
        # ranker's configuration. `_fetch_signals` swallows a failed read and
        # answers None; deriving "belief was consulted" from
        # `projection is not None` would then stamp `consulted` on an order
        # produced from the neutral fallbacks (every confidence 0.5, every
        # graph_boost 0.0) — a false claim minted by the very field that exists
        # to prevent false claims.
        vis = resolve_visible_ids(visible_ids)
        read_attempted = self.projection is not None
        _vis_ctx = ep_visibility_scope(vis) if visible_ids is not None else nullcontext()
        with _vis_ctx:
            raw_signals = self._fetch_signals(ids, entity_type) if read_attempted else {}
        self.signals_read = bool(raw_signals)
        signals = raw_signals or {}
        self.signals_answered = frozenset(
            pid for pid, sig in signals.items() if sig.get("has_prior"))
        if (entity_type in ENTITY_SIGNAL_SPECS
                and read_attempted and raw_signals is not None):
            # #12184: an entity read that answered all-`(0, None)` measured
            # NOTHING that could order the rows. Say so rather than letting a
            # constant graph term pass as a graph judgement (the shape the
            # issue exists about, one level up): the breakdown still reports
            # `graph_boost`, and `signals_informative` is the field that
            # distinguishes "the graph ranked these" from "the graph had
            # nothing and relevance did the work".
            #
            # ⚠️ The gate is the REQUEST (with a projection to read), not the
            # row count (#12184 review, recorded-then-closed): gating on
            # `and signals` left the field `None` — "not applicable" — when
            # the read answered ZERO rows, which is the strongest possible
            # "nothing distinguishes these rows" and whose order IS
            # relevance-only. Reachable whenever a pool row's key is not the
            # node's own (a Source keyed by `url` that the graph does not
            # hold, a stale id). `None` keeps its own meaning: no entity
            # signal set to be informative about (a non-entity label) or no
            # projection to read at all.
            #
            # ⛔ And `None` from the FETCH is a THIRD case that must not be
            # folded into the zero-row verdict: `_fetch_signals` answers
            # `None` when the read RAISED. Stamping `False` there reports
            # "answered NO rows" about a query that never completed — a claim
            # about the graph minted from an infrastructure failure, and one
            # that CONTRADICTS `signals_read` (also `False`, i.e. "did not
            # answer"). That is the #10137 false-claim class on the sibling
            # field, and it is the distinction Elasticsearch/OpenSearch draw
            # between an empty `hits` array and `timed_out: true`.
            self.signals_informative = bool(signals) and any(
                (sig.get("degree") or 0) > 0
                or sig.get("confidence") is not None
                or ((sig.get("structural_grounding") or {}).get("score", 0.0) > 0.0)
                for sig in signals.values())
            if not self.signals_informative and not signals:
                logger.info(
                    "entity signal read answered NO rows for %d %r row(s) — "
                    "the order is relevance-only (signals_informative=False)",
                    len(ids), entity_type)
            elif not self.signals_informative:
                # INFO, not WARNING (round-2 review N2): this is the steady
                # state of ANY claim-less entity corpus — e.g. the committed
                # eval graph, or a freshly-created Object store — so on a
                # product path a WARNING would fire once per request. The
                # finding is real and it is reported by the field; the log
                # level is for the operator, not for the alarm.
                logger.info(
                    "entity signal read answered with no structure for %d %r "
                    "row(s) — the order is relevance-only (signals_informative"
                    "=False)", len(signals), entity_type)
        if vis is not None and signals:
            if self.projection is not None:
                _sig_ids = list(signals.keys())
                _hidden = claims_with_hidden_incident_edges(
                    self.projection.g, _sig_ids, vis,
                )
                _vis_nands = claims_with_visible_nands(
                    self.projection.g, _sig_ids, vis,
                )
                _point_sig_ids = [
                    _pid for _pid, _sig in signals.items()
                    if not _sig.get("is_entity") and not _sig.get("is_event")
                ]
                _vis_degrees = (
                    visible_operator_ep_degrees(
                        self.projection.g, _point_sig_ids, vis,
                    )
                    if _point_sig_ids
                    else {}
                )
                for _pid, _sig in signals.items():
                    if _pid not in _vis_nands:
                        _sig["contested"] = False
                    if _pid in _hidden:
                        _sig.pop("variance", None)
                    if not _sig.get("is_entity") and not _sig.get("is_event"):
                        _sig["degree"] = _vis_degrees.get(_pid, 0)
            else:
                for _sig in signals.values():
                    _sig["contested"] = False
                    _sig.pop("variance", None)
                    if not _sig.get("is_event"):
                        _sig["degree"] = 0
        contested_boosts: dict[str, float] = {}
        if query and self.projection is not None and _w4_flag_on():
            _contested_cands = [pid for pid, sig in signals.items() if sig.get("contested")]
            contested_boosts = (
                resolve_contested_relevance(
                    self.projection, _contested_cands, query, visible_ids=vis,
                )
                if vis is not None
                else resolve_contested_relevance(
                    self.projection, _contested_cands, query,
                )
            )

        similarities = []
        for r in results:
            sim = _similarity_of(r)
            similarities.append(sim)

        norm_sims = _min_max_normalize(similarities)
        # #12184: for an ENTITY row the query NAMES an identity, so exact
        # normalised-name equality (the identity ladder's own fold) is an
        # explicit ORDER DIMENSION — the same shape #2598 used for a draft
        # (``(is_draft, ..., -final_score)``): a categorical fact sorts ahead
        # of every score, because no number can be more true than "this row IS
        # the entity the query names".
        #
        # ⛔ NOT a term folded into ``final``, and the reason is measured: the
        # similarity entering it is MIN-MAX normalised, so the top lexical row
        # is always 1.0 and any "floor at 1.0" for an exact name can only TIE
        # with it (the first version of this change did exactly that and left
        # the fixture in the wrong order). A dimension cannot be absorbed that
        # way. It is also not a fourth weighted term: there is no constant to
        # tune for a boolean, and adding one would silently rebalance the three
        # weights the constructor validates to sum to 1.0.
        #
        # ⛔ NOT computed for points/events: a claim has no identity property
        # (its surface is ``content``), so the same comparison there would rank
        # a claim by the length of its text.
        identity_hits: list[bool] = []
        if signal_family_for(entity_type) == "entity":
            identity_hits = [_identity_match(r, query) for r in results]
        annotated: list[dict] = []
        for idx, (r, norm_sim) in enumerate(zip(results, norm_sims)):  # noqa: B905
            sig = signals.get(r.get("id"), {})
            graph_boost = self.graph_boost(r, sig)
            cb = contested_boosts.get(r.get("id"), 0.0)
            if cb:
                # W4-b: bounded relevance-gated contested boost, folded into
                # the graph term (flag-off/irrelevant ⇒ 0 ⇒ unchanged).  The
                # clamp keeps the documented [0, 1] graph_boost invariant even
                # when a maxed structural boost meets the W4-b increment.
                graph_boost = round(min(1.0, graph_boost + cb), 4)
            recency = self.recency_boost(r, sig)
            identity_hit = identity_hits[idx] if identity_hits else False
            final = (
                self.similarity_weight * norm_sim
                + self.graph_boost_weight * graph_boost
                + self.recency_weight * recency
            )
            copy = dict(r)
            copy["graph_ranking"] = {
                "similarity": round(norm_sim, 4),
                "graph_boost": round(graph_boost, 4),
                "recency_boost": round(recency, 4),
                "final_score": round(final, 4),
            }
            if identity_hits:
                # #12184: report the verdict, so an order built on identity is
                # visible instead of looking like a relevance the leg produced.
                copy["graph_ranking"]["identity_match"] = identity_hit
            if entity_type in ENTITY_SIGNAL_SPECS:
                copy["graph_ranking"]["signal_family"] = "entity"
            if sig:
                # #11702 — the ranker REPORTS the belief it ordered on, and
                # names its state. `confidence: null` + `ep_state: "absent"`
                # is the one shape that says "no belief exists"; a NUMBER here
                # is a belief that was read. Emitted only when the signal read
                # ANSWERED for this id (a read that never ran makes no claim
                # about the row — the #2294 additive rule). Without this the
                # order was built from a belief the caller could not see, which
                # is how an absent claim and a measured coin flip became the
                # same row.
                copy["graph_ranking"]["confidence"] = sig.get("confidence")
                copy["graph_ranking"]["ep_state"] = sig.get("ep_state")
                copy["graph_ranking"]["belief_informed_order"] = (
                    sig.get("confidence") is not None)
                if sig.get("structural_grounding") is not None:
                    copy["graph_ranking"]["structural_grounding"] = (
                        sig["structural_grounding"])
            if cb:
                copy["graph_ranking"]["w4_contested_boost"] = round(cb, 4)
            sig = signals.get(r.get("id"), {})
            if "variance" in sig:
                copy["graph_ranking"]["variance"] = round(sig["variance"], 6)
                copy["graph_ranking"]["contested"] = sig.get("contested", False)
            annotated.append(copy)

        if identity_hits:
            # Explicit dimension, then the score — the #2598 shape. `sorted` is
            # stable, so equal (identity, score) rows keep the leg's order.
            annotated.sort(
                key=lambda r: (r["graph_ranking"]["identity_match"],
                               r["graph_ranking"]["final_score"]),
                reverse=True)
        else:
            annotated.sort(
                key=lambda r: r["graph_ranking"]["final_score"], reverse=True)
        return annotated

    # ── Signal computation ────────────────────────────────────────────────

    def graph_boost(self, result: dict, signals: dict) -> float:
        """Graph-informed boost in [0, 1] for one result.

        Points: 0.5·persisted EP confidence + 0.5·operator connectivity
        (normalized incident IMPL/NAND edge count).
        Events/Sessions: 0.6·aboutObject count (Objects referenced) +
        0.4·mean EP confidence of produced Points.
        Entities (Object/Subject/Source/Document, ``signals["is_entity"]``):
        0.5·MEAN BELIEF OF THE INBOUND CLAIMS + 0.5·normalized INBOUND CLAIM
        COUNT — the entity's own belief does not exist and its operator edges
        are not what refers to it, so the point inputs this arm used to be fed
        (#12184) measured nothing. The ``use_degree`` ablation (#1348)
        neutralizes the degree term here exactly as it does for points.

        #11702 — an ABSENT belief contributes NO term. When the read answered
        ``confidence: None`` (nothing that yields a mean — nothing persisted, a
        half pair, a 0/0 pair, a negative operand, an unreadable operand — and
        no readable mirror supplying one) the belief term is dropped
        and the remaining term keeps ITS OWN weight, rather than a fabricated
        0.5 standing in for it. Substituting 0.5 was not neutral: it gave a
        never-measured claim exactly the boost of a measured coin flip, so the
        two were indistinguishable in the order.

        ⚠️ The remaining term must keep its WEIGHT, not take the whole boost.
        Returning the unweighted term (``inst_norm``, ``connectivity``) makes
        absence score HIGHER than a measured 0.5 — 0.75 vs 0.65 for an Event
        with 3 about-Objects — which reads "nothing measured this" as stronger
        evidence than "measured, symmetric". That is the same defect pointed
        the other way. So the absent arm returns ``0.6·inst_norm`` /
        ``0.5·connectivity``: absence is neither buried nor
        promoted above a real measurement.

        Contestation is deliberately NOT used as a blanket ranking penalty:
        a contested claim is a claim the agent should KNOW is contested, not
        one that is silently ranked lower.  W4-b (issue #2102) adds the
        narrow scored exception — a bounded boost when the CONFLICT is
        relevant to the query (see ``rerank(query=...)``), flag-gated and
        byte-identical when off.  Ranking stays about relevance and graph
        structure; epistemic honesty is surfaced always, scored only on
        conflict-relevant queries under the W4 flag.
        """
        if signals:
            # #11702: None is the ABSENT state — there is no belief to weight.
            confidence = signals.get("confidence")
            degree = signals.get("degree", 0)
            about_objects = signals.get("about_objects", 0)
            if signals.get("is_entity"):
                # #12184: ENTITY rows. `degree` is the INBOUND CLAIM count
                # ("how much the graph refers to this entity"), never the point
                # read's operator connectivity, and `confidence` is the MEAN
                # belief of those claims, never the row's own (an entity has
                # none). The numeric shape matches the point arm deliberately —
                # the two families are on the same [0,1] scale so a caller can
                # mix them — but every input differs, which is the whole point
                # of the dispatch: the pre-#12184 read fed point inputs here.
                #
                # The ABSENT arm keeps its WEIGHT, not the whole boost (the
                # #11702 rule): a never-measured entity must not outrank a
                # measured-symmetric one.
                #
                # ⚠️ #12184 review: the #1348 ablation reaches THIS arm too.
                # `use_degree=False` is the confidence-only arm, and an entity
                # row scored `connectivity` unconditionally, so the ablation no
                # longer isolated belief for the rows this change added. The
                # degree term is neutralized here exactly as it is for points
                # (same weight, same 0.0-on-absent fallback) — an entity's
                # degree is its INBOUND CLAIM count, which is still a degree.
                connectivity = 1.0 - 1.0 / (1.0 + (degree or 0))
                grounding = signals.get("structural_grounding")
                if isinstance(grounding, dict):
                    grounding_score = float(grounding.get("score", 0.0))
                    # #16668 Wave 2B.1: cap bare-claim fallback at 0.01 and take
                    # max(grounding_score, bare) so adding provenance of any tier
                    # (T0..T4) or age is provably monotonically non-decreasing,
                    # unsourced Sybil claims cannot beat an established entity,
                    # and hiding restricted evidence (#16596) never inflates score.
                    bare = min(0.01, 0.01 * connectivity)
                    structural_term = max(grounding_score, bare)
                else:
                    structural_term = connectivity
                if not self.use_degree:
                    if confidence is None:
                        return 0.0
                    return round(confidence, 4)
                if confidence is None:
                    return round(0.5 * structural_term, 4)
                return round(0.5 * confidence + 0.5 * structural_term, 4)
            if about_objects > 0 or signals.get("is_event"):
                # Events/Sessions: 0.6·aboutObject count (Objects referenced).
                inst_norm = 1.0 - 1.0 / (1.0 + about_objects)
                if confidence is None:
                    # Absent: drop the belief TERM, keep the term's weight.
                    return round(0.6 * inst_norm, 4)
                return round(0.6 * inst_norm + 0.4 * confidence, 4)
            if self.use_degree:
                # Points: 0.5·persisted EP confidence + 0.5·operator
                # connectivity (normalized incident IMPL/NAND edge count).
                connectivity = 1.0 - 1.0 / (1.0 + (degree or 0))
                if confidence is None:
                    # Absent: drop the belief TERM, keep the term's weight.
                    return round(0.5 * connectivity, 4)
                return round(0.5 * confidence + 0.5 * connectivity, 4)
            # #1348 ablation: degree neutralized — boost is confidence-only
            # (use_degree=False, the confidence-only ablation arm). With no
            # belief there is nothing left to weight: 0.0, the same value this
            # arm gives an unanswered read.
            if confidence is None:
                return 0.0
            return round(confidence, 4)
        # No graph data — degrade to neutral 0.0 (never a penalty).
        return 0.0

    def recency_boost(self, result: dict, signals: dict) -> float:
        """Exponential recency decay from createdAt/startedAt; missing → 1.0.

        The reference time is ``self._now`` (#2952) — the live UTC clock by
        default, or the caller's pinned anchor for a reproducible replay.
        """
        ts = signals.get("created") or result.get("createdAt") or result.get("startedAt")
        dt = _parse_iso(ts)
        if dt is None:
            return 1.0  # unknown age — neutral, no demotion
        age_days = max(0.0, (self._now() - dt).total_seconds() / 86400.0)
        return round(recency_decay(age_days, self.recency_half_life_days), 4)

    # ── Graph queries ─────────────────────────────────────────────────────

    def _fetch_signals(self, ids: list[str], entity_type: str) -> dict[str, dict] | None:
        """Batch-fetch graph signals for the given ids. Returns {id: {…}}.

        Returns ``None`` (never ``{}``) when the read FAILED — the caller must
        be able to tell "the read answered, and it answered empty" from
        "the read did not answer", because #10137's ``ep.informed_order``
        label is derived from exactly that difference. An empty batch (no ids)
        is a successful read of nothing and still answers ``{}``.
        """
        if not ids:
            return {}
        # #12184: the label → family resolution is the SHARED one
        # (`signal_family_for`), and it REFUSES a label it has no signals for
        # BEFORE the try below — a refusal is not a failed read, so it must not
        # be swallowed into `None` (which the caller reads as "the read did not
        # answer" and ranks with the neutral defaults: exactly the silent
        # fallback this dispatch replaces).
        family = signal_family_for(entity_type)
        try:
            if family == "event":
                return self._fetch_event_signals(ids)
            if family == "entity":
                return self._fetch_entity_signals(ids, entity_type)
            return self._fetch_point_signals(ids)
        except Exception as e:  # pragma: no cover — defensive
            logger.warning("GraphRanker signal fetch failed: %s", e)
            return None

    def _fetch_entity_signals(self, ids: list[str], entity_type: str) -> dict[str, dict]:
        """Entity-shaped signals (Object/Subject/Source) — see the module note."""
        return fetch_entity_signals(
            self.projection, ids, entity_type=entity_type,
            point_signals=self._fetch_point_signals,
            now=self._now())

    def _fetch_point_signals(self, ids: list[str]) -> dict[str, dict]:
        binding = _signal_binding(self.projection, ids)
        snapshots = binding.snapshots if binding is not None else None
        if snapshots is not None:
            # A late refill cannot inform a record-only result.
            ids = [pid for pid in ids if pid in snapshots]
            if not ids:
                return {}
        # Post-#2206/#2286 parity: a point's confidence is the belief MEAN
        # α/(α+β) of the coalesced posterior→prior columns
        # (coalesce(n.posterior_alpha, n.ep_alpha) / ... — the same
        # canonical read annotate_ep_batch / get_confidence / why /
        # StateRanker use). n.confidence (the EP-flush mirror of that mean)
        # is preferred when present — it is byte-identical for flushed
        # claims and preserves pre-#852 legacy graphs that carry only the
        # mirror — but when it is ABSENT the read must fall through to the
        # canonical coalesce mean, NOT to the neutral 0.5. #2262
        # mass-produced the exposing class: every decide part is born with a
        # persisted ep_alpha/ep_beta prior (system default → 0.75) and NO
        # n.confidence until the first EP flush — the pre-fix coalesce fell
        # to 0.5 and ranked a 0.75-prior claim as unmeasured while every
        # other surface read 0.75.
        cypher = (
            "MATCH (n:{label}) WHERE n.id IN $ids "
            # #7927: label-swept — a :Subject/:Object/:Event belief carries the
            # same persisted EP prior and degree as a Point (the OPERATOR side
            # stays :Point: every operator is a Point, `create_operator`).
            "OPTIONAL MATCH (n)-[r:IMPL|NAND]-(:Point {is_operator: true}) "
            "WITH n, count(r) AS degree "
            "WITH n, "
            # #11702: ABSENT is `null`, never a coalesced number. When nothing
            # is persisted there is no belief to report and none to order on;
            # the old trailing `0.5` fallback (and the α/β `coalesce(…, 1.0)`
            # defaults beneath it, which answered 1.0/2.0 = 0.5 for the same
            # row) made "no evidence" and "a measured symmetric coin flip"
            # the SAME ordering input. See SEARCH-ARCHITECTURE.md §6.3.
            f"  CASE WHEN {ep_has_belief_cypher('n')} THEN "
            # #11702 keeps the #10137 precedence: the `n.confidence` mirror is
            # the SERVED belief (#2206's contract) and the α/β columns are the
            # evidence behind it, so the mirror leads and α/β is the fallback
            # for a node the flush never reached. The staleness that made the
            # mirror unsafe (a write moving α/β and leaving it behind) is fixed
            # AT THE WRITE, on all THREE writers — `sdk.set_point_baseline`
            # refreshes it, the EP evidence pre-write clears it alongside the
            # posterior, and `sdk.update_point` CLEARS it when it moves
            # `posterior_alpha`/`posterior_beta` (the third writer, closed at
            # #11702 review cycle 12 — before that it stored a new pair beside
            # the old flush value) — rather than by demoting the served value
            # here.
            # #11702 cycle 3: the division carries its OWN zero guard. The
            # presence predicate now excludes a stored (0, 0) pair, but
            # `coalesce(…, 1.0)` substitutes NULL only — a persisted 0.0 is
            # passed through — so without this the value was `0.0/0.0` = NaN,
            # which json.dumps writes as a bare `NaN` token onto the wire and
            # which no `sort()` orders consistently. Belt and braces: the two
            # guards must not be able to drift apart again.
            #
            # `toFloat` on BOTH operands is the SECOND guard, and it was
            # missing HERE while `analyze`/`annotate_ep_batch`/`belief_value`
            # all carried it: FalkorDB `/` is INTEGER division on int operands
            # (`RETURN 9/10` → `0`), so a pair stored as ints —
            # `update_point(posterior_alpha=9, posterior_beta=1)`,
            # `set_point_baseline(2, 1)`, the legacy `tier_map` — answered
            # `0.0` on this ranker where the `ep` block answered `0.90`.
            # Measured: the same claim, one read 0.9 and one 0.0.
            # #11702 cycle 13: the MEAN comes from `belief_mean_cypher`, the
            # Cypher twin of `_beta_mean`, instead of this expression's own
            # division. The two had already drifted: an OVERFLOWING pair
            # (`update_point(posterior_alpha=1e308, posterior_beta=1e308)`)
            # answered `1e308/inf == 0.0` here — maximum disbelief for a
            # perfectly symmetric claim — while the `ep` block answered 0.5 for
            # the same node, and `1e308` is not a value this ranker can order.
            # #11702 cycle 18: the MIRROR is coerced, like every other reader.
            # GraphRanker was the one belief read that passed it through raw:
            # a stored Boolean mirror (`update_point(confidence=True)`) was
            # read as `float(True) == 1.0` — the convention cycles 12→16 retired
            # everywhere else — so a claim at 0.7 ranked FIRST at 1.0, and a
            # non-numeric mirror raised out of `float(raw_conf)` below, whose
            # caller returns None and drops the signal map for the WHOLE batch
            # (every result then loses confidence/variance/contested).
            "    coalesce(" + belief_mirror_cypher("n.confidence") + ", "
            "      " + belief_mean_cypher(
                "coalesce(n.posterior_alpha, n.ep_alpha)",
                "coalesce(n.posterior_beta, n.ep_beta)") + ") "
            "  ELSE null END AS conf, degree, n.createdAt AS created, "
            "  coalesce(n.posterior_alpha, n.ep_alpha) AS alpha, coalesce(n.posterior_beta, n.ep_beta) AS beta, "
            # #2490: aligned with StateRanker/GapsRanker — has_ep rides the
            # status/outdated columns for the Python-side terminal gate.
            # #3276: has_ep == a non-baseline α persisted, less the #2490 terminal gate — a #2199
            # baseline prior alone is prior-only, NOT measured.
            f"  {ep_measured_cypher('n')} AS has_ep, "
            # #10137 review rounds 6-12: a row is a MEASUREMENT when the node
            # carries a persisted belief — the α/β columns OR the
            # `n.confidence` flush-mirror. #11702 makes that the ONE shared
            # presence predicate (`ep_has_belief_cypher`), which StateRanker
            # and GapsRanker now read too; the old inline copy plus its
            # "StateRanker's is α/β only" note described a divergence that no
            # longer exists, and a second copy of the predicate is how the two
            # rankers would drift apart again. `has_ep` remains #3276's
            # narrower "a non-baseline α persisted", less the #2490 gate (not "EP ran");
            # a #2199 prior is
            # prior-only but IS a belief value the score multiplies in.
            f"  {ep_has_belief_cypher('n')} AS has_prior "
        )
        columns = (
            "n.id, conf, degree, created, alpha, beta, has_ep, "
            "n.status, coalesce(n.outdated, false), has_prior, "
            # #11702: the RAW pair rides the TAIL (10..13) so the VARIANCE is
            # only a posterior statistic when the pair is stored — the 1.0
            # defaults above otherwise answer the Beta(1,1) maximum 1/12 for a
            # claim with no belief (see `ep_pair_stored`).
            "  n.posterior_alpha, n.ep_alpha, n.posterior_beta, n.ep_beta, "
            # #14796: the POSITION axis rides the TAIL after the pair
            # (14 = `isClosed`, 15 = `pipelineSlot`) so the #2490 gate below can
            # hand `is_terminal_status` every input it takes. A record ended
            # ONLY on that axis — `isClosed` true, `status` still `live`, no
            # `outdated` — otherwise kept its stored posterior classified as
            # MEASURED EP on this ranker. Appended, never inserted: the
            # 10..13 pair indices `ep_pair_stored` reads keep their meaning
            # under the len guards.
            "  coalesce(n.isClosed, false), n.pipelineSlot"
        )
        cypher += _point_signal_return(columns, snapshots)
        rows = epistemic_sweep(
            self.projection.g, cypher, {"ids": ids}, labels=("Point",) if snapshots else None)
        out = {}
        for row in _selected_point_rows(rows, snapshots):
            pid = row[0]
            # #11702: `ep_pair_stored` decides whether that width is a
            # statistic at all — a half pair or a never-measured claim is
            # `absent`, and an absent claim cannot be WIDE.
            pair_stored = (ep_pair_stored(posterior_alpha=row[10],
                                          ep_alpha=row[11],
                                          posterior_beta=row[12],
                                          ep_beta=row[13])
                           if len(row) > 13 else True)
            # #11702 cycle 16: total coercion (a stored non-numeric operand
            # raised here and the guard dropped the whole signal map).
            a_num, b_num = numeric_operand(row[4]), numeric_operand(row[5])
            variance = (_beta_variance(a_num or 0.0, b_num or 0.0)
                        if pair_stored and a_num is not None
                        and b_num is not None else 0.0)
            measured_raw = bool(row[6])
            # Test doubles mirror the pre-round-6 row shape; falling back to
            # has_ep keeps them honest without inventing a prior.
            has_prior = bool(row[9]) if len(row) > 9 else measured_raw
            # #11702: the state is PRESENCE-shaped and is read BEFORE the
            # #2490 terminal gate below, because a terminal claim's posterior
            # is still persisted — it is a value, just not a servable one.
            state = (EP_STATE_ABSENT if not has_prior
                     else EP_STATE_MEASURED if measured_raw
                     else EP_STATE_BASELINE)
            has_ep = measured_raw
            # #2490: terminal rows (ended on EITHER axis — the terminal vocab,
            # the legacy outdated flag, or #14796's position axis) never surface
            # as measured/contested EP. The len guard tolerates test doubles
            # mirroring the pre-#2490 row shape (the live query always returns
            # the status/outdated columns) and, for the position columns at
            # 14/15, the pre-#14796 shape.
            if len(row) > 8 and is_terminal_status(
                    row[7], bool(row[8]),
                    is_closed=row[14] if len(row) > 14 else None,
                    stage_slot=row[15] if len(row) > 15 else None):
                has_ep = False
            # #11702: fold the #2490 gate into the STATE, through the shared
            # resolver — a terminal claim's decayed (1,1) posterior is a stored
            # value EP never measured in that form, so `measured` here would
            # tell a consumer an EP run happened.
            state = ep_state_resolve(state, measured=has_ep)
            # #11702: `null` is the ABSENT state, carried through as None —
            # never coerced to a number here (a `float(None)` here, or a 0.5
            # default, is the defect this issue removes).
            # #11702 cycle 18: TOTAL, through the shared coercion — see the
            # query above. A Boolean or non-numeric mirror is NOT a certainty,
            # and must not take the batch down.
            raw_conf = belief_mirror(row[1])
            out[pid] = {
                "confidence": raw_conf,
                "ep_state": state,
                "degree": int(row[2]),
                "created": row[3],
                "variance": variance,
                # Uncalibrated (no persisted α/β) is NOT contested — and nether
                # is an ABSENT one (#11702): "no belief" beside "maximally
                # uncertain" is the contradiction this issue removes.
                "contested": (has_ep and state != EP_STATE_ABSENT
                              and pair_stored
                              and variance > CONTESTED_VARIANCE_THRESHOLD),
                "is_event": False,
                "has_prior": has_prior,
            }
        ambient_vis = resolve_visible_ids()
        if ambient_vis is not None and out:
            _vis_degrees = visible_operator_ep_degrees(
                self.projection.g, list(out.keys()), ambient_vis,
            )
            for pid in out:
                out[pid]["degree"] = _vis_degrees.get(pid, 0)
        return out

    def _fetch_event_signals(self, ids: list[str]) -> dict[str, dict]:
        vis = resolve_visible_ids()
        if vis is not None:
            cypher = (
                "MATCH (e:Event) WHERE e.eventId IN $ids "
                "WITH e "
                "OPTIONAL MATCH (e)-[:aboutObject]->(o:Object) "
                "WITH e, collect(o.id) AS oids "
                "OPTIONAL MATCH (e)-[:PRODUCES]->(p:Point) "
                "RETURN e.eventId, oids, p.id, "
                + belief_mirror_cypher("p.confidence") + ", e.startedAt"
            )
        else:
            cypher = (
                "MATCH (e:Event) WHERE e.eventId IN $ids "
                "OPTIONAL MATCH (e)-[:aboutObject]->(o:Object) "
                "WITH e, count(o) AS about_objects "
                "OPTIONAL MATCH (e)-[:PRODUCES]->(p:Point) "
                # #11702 cycle 24: the average is over BANDED mirrors, so a legacy
                # out-of-band value cannot enter it (and a hex-string mirror, which
                # `avg` cannot sum, no longer takes the batch read down).
                "WITH e, about_objects, avg("
                + belief_mirror_cypher("p.confidence") + ") AS avg_conf "
                # #11702: no trailing `coalesce(avg_conf, 0.5)` — an Event whose
                # produced Points persisted no confidence has no belief either.
                "RETURN e.eventId, avg_conf AS conf, "
                "       about_objects, e.startedAt AS created"
            )
        rows = self.projection.g.query(cypher, params={"ids": ids}).result_set
        if vis is not None:
            by_evt: dict[str, tuple[list[str], list[float], object]] = {}
            for row in rows:
                eid = row[0]
                if not eid:
                    continue
                if eid not in by_evt:
                    oids = list(row[1] or ()) if is_id_visible(eid, vis) else []
                    vis_oids = [oid for oid in oids if oid and is_id_visible(oid, vis)]
                    by_evt[eid] = (vis_oids, [], row[4] if len(row) > 4 else None)
                pid, p_conf = row[2], row[3]
                if (
                    pid
                    and p_conf is not None
                    and is_id_visible(eid, vis)
                    and is_id_visible(pid, vis)
                ):
                    by_evt[eid][1].append(float(p_conf))
            out = {}
            for eid, (vis_oids, confs, created) in by_evt.items():
                raw_conf = (sum(confs) / len(confs)) if confs else None
                out[eid] = {
                    "confidence": float(raw_conf) if raw_conf is not None else None,
                    "ep_state": (EP_STATE_ABSENT if raw_conf is None
                                 else EP_STATE_BASELINE),
                    "about_objects": len(vis_oids),
                    "created": created,
                    "is_event": True,
                }
            return out
        out = {}
        for row in rows:
            eid = row[0]
            raw_conf = row[1]
            out[eid] = {
                "confidence": float(raw_conf) if raw_conf is not None else None,
                # #11702: THREE states, not two. The Event's number is
                # `avg(p.confidence)` — the legacy flush-mirror column only —
                # so a non-null mean is a PERSISTED PRIOR, never a measurement:
                # labelling it `measured` claimed a measurement nobody made
                # (and would keep claiming one AFTER EP ran on its Points, since
                # an Event still has no posterior columns to read) and split the
                # meaning of the state name against every other read, where a
                # mirror is `baseline`.
                # An Event has no posterior columns of its own to consult, so
                # `measured` is not reachable here until it does.
                "ep_state": (EP_STATE_ABSENT if raw_conf is None
                             else EP_STATE_BASELINE),
                "about_objects": int(row[2]),
                "created": row[3],
                "is_event": True,
            }
        return out


# ── StateRanker (recall UC1, #898 Wave A) ──────────────────────────────
# UC1 "state" recall ranks relevance ⊗ epistemic confidence with a
# MULTIPLICATIVE gate (option (b), confirmed in the #898 design-decision
# comment):
#
#     base   = relevance_norm^a × confidence^b
#     score  = base × (1 + w_c × centrality_norm)
#
# * relevance_norm = min-max normalized RRF fused score (within the result
#   set) — the fusion already happened upstream (search_engine.rrf_fusion).
# * confidence = the EP posterior MEAN α/(α+β) from the persisted
#   posterior_alpha/beta (falling back to ep_alpha/beta) — the same belief
#   signal the order_by="confidence" path reads (GraphRanker prefers the
#   n.confidence flush-mirror when present and falls back to the identical
#   coalesce-column mean otherwise, so StateRanker and GraphRanker can never
#   disagree on a point's belief).
#   A point with NO persisted belief in any form carries `confidence: null`
#   and `ep_state: "absent"` (#11702): the confidence term does not
#   participate (`base` uses the multiplicative identity) and the row sorts
#   after every row that HAS a belief. This replaced the documented neutral
#   0.5, which made "no evidence" order exactly as a measured symmetric coin
#   flip. "Absence of measurement is NOT evidence against" still holds — the
#   belief term does not penalise the row — but it is no longer a NUMBER.
#   SEARCH-ARCHITECTURE.md §6.3 is the decision.
#   NOTE: EpBreakdown.confidence_mean is deliberately NOT used — post-#2206
#   it carries the SAME belief mean (α/(α+β) over the same coalesce read,
#   rounded 4dp), so reading the coalesced columns directly is a
#   single-source-read optimization (n.confidence is only the EP-flush
#   mirror of that mean — absent until a flush — not an independent
#   source), not a semantics split. contention/evidence on the breakdown
#   remain the structural edge-ratio family — never beliefs.
# * centrality_norm = min-max normalized degree centrality (incident
#   IMPL/NAND + about* edge count, within the result set). w_c ≈ 0.10 is
#   deliberately WEAK and subordinate to confidence: with w_c=0.10 the whole
#   centrality boost moves a score by at most +10%, so a confidence gap of
#   >9% always dominates — a high-centrality low-confidence claim can never
#   outrank a higher-confidence one.
#
# Contestation stays an ORTHOGONAL FLAG (never a demoter) — same philosophy
# as GraphRanker: a contradicted claim with significant support is surfaced
# (contested:true + counter-evidence attached by the caller), not buried.

# Default exponents/weights for the multiplicative gate. Tunable per call
# via the StateRanker constructor (a/b/w_c) and recall_state() kwargs.
DEFAULT_RELEVANCE_EXP = 1.0
DEFAULT_CONFIDENCE_EXP = 1.0
DEFAULT_CENTRALITY_WEIGHT = 0.10
# #11702: `NEUTRAL_CONFIDENCE` is GONE from this module on purpose. It was
# the Beta(1,1) prior mean substituted wherever a claim had no persisted
# belief, and that substitution is the defect this issue removes: a
# never-measured claim ordered EXACTLY like a measured symmetric coin flip.
# Absence is now `None` + `ep_state: "absent"` (see
# `search_engine.EP_STATE_*`). Re-introducing the constant, or any other
# `0.5` default for a missing belief, re-opens #11702.
# About-edge family counted as degree centrality (mirrors supersede_point's
# structural_rels about* set; extractedFrom/wasDerivedFrom are provenance,
# not topical connectedness).
ABOUT_EDGE_TYPES = (
    "aboutSubject", "aboutObject", "aboutAction",
    "aboutEvent", "aboutPoint", "aboutDocument",
)


class StateRanker:
    """UC1 "state" recall ranking — multiplicative confidence gate (#898).

    score = relevance_norm^a × confidence^b × (1 + w_c × centrality_norm)

    Low confidence HARD-SUPPRESSES regardless of relevance (that is the
    point of the multiplicative gate): a claim with confidence 0 scores 0
    no matter how relevant it is. High relevance alone cannot rescue a
    low-confidence claim, because the two multiply rather than add.

    ``projection`` may be None for pure unit testing — graph signals are
    then read from the result dicts themselves (keys ``state_confidence``,
    ``state_degree``, ``state_contested``, ``state_variance``,
    ``state_has_ep``). This mirrors GraphRanker's embedded-signal contract.

    Mixed entity lists are supported: each result dict may carry an
    ``entity_type`` key ("point"/"object") that routes its signal fetch;
    objects get confidence from the mean EP posterior of the Points about
    them (via about* edges). The rerank() ``entity_type`` argument remains
    the default for items without the key.
    """

    def __init__(
        self,
        projection=None, *,
        relevance_exp: float = DEFAULT_RELEVANCE_EXP,
        confidence_exp: float = DEFAULT_CONFIDENCE_EXP,
        centrality_weight: float = DEFAULT_CENTRALITY_WEIGHT,
    ):
        if relevance_exp <= 0:
            raise ValueError(f"relevance_exp must be > 0, got {relevance_exp}")
        if confidence_exp <= 0:
            raise ValueError(f"confidence_exp must be > 0, got {confidence_exp}")
        if not 0.0 <= centrality_weight <= 1.0:
            raise ValueError(
                f"centrality_weight must be 0-1, got {centrality_weight}")
        self.projection = projection
        # #10137: same observation surface as GraphRanker, so an un-reranked
        # instance ABSTAINS (see `belief_read_for`) instead of claiming.
        self.signals_read: bool | None = None
        self.signals_answered: frozenset = frozenset()
        self.relevance_exp = relevance_exp
        self.confidence_exp = confidence_exp
        self.centrality_weight = centrality_weight

    # ── Public API ────────────────────────────────────────────────────

    def rerank(
        self,
        results: list[dict],
        *,
        entity_type: str = "point",
        query: str | None = None,
        page_limit: int | None = None,
        visible_ids: set[str] | frozenset[str] | None = None,
    ) -> list[dict]:
        """Re-rank results with the multiplicative gate.

        Each result needs at least ``id`` and a relevance-like field
        (``scores.rrf``, else ``similarity``, else ``confidence`` — same
        extraction as GraphRanker). Returns the list sorted by final score
        descending; input dicts are NOT mutated — annotated copies are
        returned with a ``recall_ranking`` breakdown:

        ``{relevance_norm, confidence, confidence_source, centrality_norm,
          base_score, final_score, degree, variance, contested, ep_state,
          belief_informed_order}`` plus, on a DRAFT row only, ``draft: True``
        (see #2598 below).

        #11702 — ABSENT BELIEF. A row with NO persisted belief carries
        ``confidence: None`` and ``ep_state: "absent"``, and the confidence
        term does not participate: ``base`` uses the multiplicative identity
        and the row sorts AFTER every row that has a belief
        (``belief_informed_order: false``). Its ``base_score``/``final_score``
        are therefore its NON-belief factors and are not comparable with a
        belief-informed row's. See `_confidence_of` and the sort in `rerank`.

        #2598 — DRAFT HONESTY. A draft is EP-inert (``live._live_only``), so no
        belief is computed for it. Three consequences, all keyed off the row's
        own ``status`` (or the batch-read signal, which reads the same column):

        1. ``confidence`` is ``None`` and ``confidence_source`` is
           ``"uncomputed"`` when EP has not measured the claim — a draft is
           never displayed with the fabricated neutral 0.5 (#2598: "drafts are
           EP-inert — don't fake measurement"). A draft that DOES carry a
           persisted posterior (demoted after a real EP run) keeps its measured
           number: the number is real, only the row's staging is the news.
        2. the explicit ``draft`` key is emitted (only when true, so live hits
           stay byte-identical), so a consumer can badge without knowing the
           status vocabulary.
        3. drafts sort AFTER every live row. Ordering is
           ``(is_draft, belief_informed_order, -final_score)`` — an EXPLICIT
           status tiebreaker (plus, since #11702, the absent-belief tier;
           neither is a side effect of the numbers).
           ⛔ #14721 adds ONE constraint applied AFTER that sort — a replaced
           claim is moved below the claim that replaced it
           (:func:`_superseded_below_successor`) — which can land a
           belief-carrying row below an absent-belief successor. That inversion
           of the #11702 tier is deliberate and stated at that function; the
           score keys above are unchanged. Pre-#2598 the question
           was answered by whichever fabricated 0.5 happened to win: a draft's
           neutral 0.5 and a contested live claim's measured 0.5 are the SAME
           number, and at equal relevance a draft OUTRANKED a measured live
           claim at 0.29 (#2598 repro). Neither is an acceptable basis for the
           order.

        Live rows: calibrated rows are unaffected (no ``draft`` key, the same
        numeric ``confidence``, the same score, the same relative order). A
        LIVE row with NO persisted belief is the case #11702 changes — it moves
        to ``confidence: null`` + ``ep_state: "absent"`` and sorts after every
        belief-carrying row, where it used to carry a fabricated neutral 0.5.

        W4-b (issue #2102): ``query`` is OPTIONAL.  When a query is present
        AND the W4 flag is on, contested POINTS whose conflict is
        query-relevant receive a bounded multiplicative boost
        (``w4_contested_boost``) — flag-off or no-query runs are
        byte-identical to the pre-W4-b ranking (R11 golden-ordering
        regression)."""
        self.signals_read = False
        self.signals_answered: frozenset = frozenset()
        if not results:
            return results

        # Per-item entity routing (mixed point/object lists from recall_state).
        by_entity: dict[str, list[dict]] = {}
        for r in results:
            et = r.get("entity_type", entity_type)
            by_entity.setdefault(et, []).append(r)
        ids_by_entity = {et: [r.get("id") for r in rs if r.get("id")] for et, rs in by_entity.items()}
        signals: dict[str, dict] = {}
        # #10137: the same read-outcome bookkeeping as GraphRanker, because
        # recall_state re-orders this pool by `confidence ** b` and must be able
        # to say whether that order read the belief or a neutral default.
        self.signals_read = False
        self.signals_answered: frozenset = frozenset()
        vis = resolve_visible_ids(visible_ids)
        if self.projection is not None:
            _vis_ctx = ep_visibility_scope(vis) if visible_ids is not None else nullcontext()
            with _vis_ctx:
                for et, ids in ids_by_entity.items():
                    # #12184: the SAME label → family resolution GraphRanker uses
                    # (`signal_family_for`), and the same refusal for a label with
                    # no signal set. Before this, only `object` was routed and
                    # every other label — `subject` included — silently got POINT
                    # signals, which is the defect this issue is about, one class
                    # over (audit point 4 on #12184).
                    family = signal_family_for(et)
                    if family == "event":
                        # StateRanker's pool is Points + entities (recall_state);
                        # it has NO event signal set, and inventing one here would
                        # be a second, unpinned definition. Refuse loudly instead
                        # of scoring an Event with point signals.
                        raise UnsupportedEntitySignals(
                            "StateRanker has no event signal set: it ranks Points "
                            "and entity rows (recall_state's pool). Refusing to "
                            "score an Event with another row type's signals.")
                    try:
                        if family == "entity":
                            signals.update(self._fetch_entity_signals(ids, et))
                        else:
                            signals.update(self._fetch_point_signals(ids))
                    except UnsupportedEntitySignals:
                        raise
                    except Exception as e:  # pragma: no cover — defensive
                        logger.warning("StateRanker signal fetch failed (%s): %s", et, e)
            self.signals_read = bool(signals)
            self.signals_answered = frozenset(
                pid for pid, sig in signals.items() if sig.get("has_prior"))
        else:
            signals = self._embedded_signals(results)
            # #10137 review round 4: the embedded `state_confidence` IS the
            # belief the score multiplies in, so a row that carried one was
            # READ — answering for the ids that actually supplied a number
            # keeps a pool row (which carries none) at `not_consulted`.
            self.signals_read = True
            self.signals_answered = frozenset(
                pid for pid, sig in signals.items() if "confidence" in sig)
        # W4-b contested-relevance resolution (ONE batch read, S8): only
        # POINT results can be contested (objects aggregate means); the
        # embedded (projection=None) unit path has no graph to resolve
        # counter-claims, so the boost is inert there.
        if vis is not None and signals:
            if self.projection is not None:
                _sig_ids = list(signals.keys())
                _hidden = claims_with_hidden_incident_edges(
                    self.projection.g, _sig_ids, vis,
                )
                _vis_nands = claims_with_visible_nands(
                    self.projection.g, _sig_ids, vis,
                )
                _point_sig_ids = [
                    _pid for _pid, _sig in signals.items()
                    if not _sig.get("is_entity")
                ]
                _vis_degrees = (
                    visible_state_ep_degrees(
                        self.projection.g, _point_sig_ids, vis,
                    )
                    if _point_sig_ids
                    else {}
                )
                for _pid, _sig in signals.items():
                    if _pid not in _vis_nands:
                        _sig["contested"] = False
                    if _pid in _hidden:
                        _sig.pop("variance", None)
                    if not _sig.get("is_entity"):
                        _sig["degree"] = _vis_degrees.get(_pid, 0)
            else:
                for _sig in signals.values():
                    _sig["contested"] = False
                    _sig.pop("variance", None)
                    _sig["degree"] = 0
        contested_boosts: dict[str, float] = {}
        if query and self.projection is not None and _w4_flag_on():
            _contested_cands = [pid for pid, sig in signals.items() if sig.get("contested")]
            contested_boosts = (
                resolve_contested_relevance(
                    self.projection, _contested_cands, query, visible_ids=vis,
                )
                if vis is not None
                else resolve_contested_relevance(
                    self.projection, _contested_cands, query,
                )
            )

        # 1. relevance_norm: min-max within the result set.
        relevances = [_similarity_of(r) for r in results]
        norm_rel = _min_max_normalize(relevances)

        # 2. confidence + centrality per result (graph signal or embedded).
        ann: list[dict] = []
        for r, norm_r in zip(results, norm_rel):  # noqa: B905
            sig = signals.get(r.get("id"), {})
            confidence, source = self._confidence_of(r, sig)
            # #2598: the row's STAGED state, read from the batch signal when the
            # graph was queried and from the row itself otherwise (the embedded
            # unit path, or an id the signal query did not return). Both read
            # the same ``n.status`` column, so the two cannot disagree on a
            # graph-backed read.
            draft = sig.get("draft")
            if draft is None:
                draft = is_draft_status(r.get("status"))
            draft = bool(draft)
            # #2598: EP has not measured this claim → there is no belief to
            # report, even when the read answered a NUMBER (an EP-inert row's
            # embedded prior is not a measurement).
            # #11702 EXTENDS the null to every row with no PERSISTED belief — a
            # live uncalibrated claim used to keep a documented neutral
            # 0.5 ("absence of measurement is NOT evidence against"), which is
            # precisely the fabricated number this issue removes: it made "we
            # have not computed this" order EXACTLY as "a measured symmetric
            # coin flip (α=β)". The old concern is kept — absence is still not
            # scored as LOW evidence; the confidence term simply does not
            # participate (`base` below), and the row says so.
            uncomputed = draft and not self._has_ep(r, sig)
            shown = None if (uncomputed or confidence is None) else round(confidence, 6)
            degree = int(sig.get("degree", 0))
            # #11702: the state NAME comes from the signal read when it answered
            # (one query, one mapping), and only falls back to the local
            # derivation for the embedded path. Re-deriving it from `source`
            # here is how the same claim ended up `measured` in the `ep` block
            # and `baseline` in the ranking.
            #
            # ⛔ Unconditionally — including when the VALUE is None. The state
            # and the value are ONE read: the signal derives `has_prior` from
            # the shared presence predicate and `confidence` from the same
            # rule, so a None value today implies the absent state (a stored
            # α + β == 0 pair is ABSENT there, not present-with-no-mean — the
            # earlier predicate called it present and this row answered
            # `confidence: null` beside `ep_state: "measured"`). Re-deriving
            # the state from the value would be a SECOND presence rule, which
            # is the defect class #11702 removes even on the days the two
            # happen to agree; `confidence_source` is answered by the same
            # `_confidence_of` and must not deny the state beside it (the
            # reviewed head emitted `"absent"` beside `"measured"`).
            # `test_confidence_source_never_contradicts_the_ep_state_beside_it`
            # pins the agreement for all eleven stored shapes — and no stored
            # shape this repo has MEASURED produces the null beside a non-absent
            # state (cycles 26–28 and #11897 each closed one: the hex OPERAND
            # spelling, the exact SUBnormal, the hex MIDPOINT rounding, and the
            # hex EXPONENT BOUND), so the arm below is DEFENSIVE. "Measured" is
            # the whole claim — the unconditional version of it was falsified
            # THREE times — so a future undecodable spelling reports
            # `"unreadable"` instead of denying a belief the row is known to have.
            ep_state = sig.get("ep_state")
            if ep_state is None:
                ep_state = (EP_STATE_ABSENT if confidence is None
                            else EP_STATE_MEASURED if source == "posterior"
                            else EP_STATE_BASELINE)
            # #11702: an absent belief contributes NO factor — never a
            # substituted 0.5. `1.0` is the multiplicative IDENTITY, so this
            # term leaves the row's other factors untouched; it is NOT a claim
            # that the row is certain. The refusal is in the ORDER: the sort
            # below places every absent row after every row with a belief
            # (`_absent_tier`), because in a multiplicative gate `conf**exp`
            # ranges over (0, 1] and the identity is therefore that axis's
            # MAXIMUM — an absent row left to compete on it would outrank a
            # measured 0.9 (0.5 vs 0.45), i.e. "nothing measured this" would
            # read as the strongest evidence on the page. That inversion is
            # exactly what §6.3 forbids: the ranker refuses to ORDER ON the
            # absent belief, so the belief axis does not decide its position.
            base = (norm_r ** self.relevance_exp) * (
                confidence ** self.confidence_exp
                if confidence is not None else 1.0)
            copy = dict(r)
            # ``object``-valued: #2598 makes ``confidence`` ``float | None``
            # (null == "no belief computed"), so the literal's value types no
            # longer have a single numeric kind.
            ranking: dict[str, object] = {
                "relevance_norm": round(norm_r, 6),
                "confidence": shown,
                "confidence_source": (
                    UNCOMPUTED_CONFIDENCE_SOURCE if uncomputed else source),
                # #11702: the state NAME, so the ORDER can be joined to the
                # ``ep`` block (which reports the same three states).
                "ep_state": ep_state,
                # #11702: whether the belief participated in the ORDER. False
                # = the row's position came from relevance/centrality alone
                # (``base_score`` is reported unmodified and is NOT comparable
                # across this flag — see the sort tier).
                "belief_informed_order": confidence is not None,
                "degree": degree,
                "centrality_norm": 0.0,  # filled after the min-max pass
                "base_score": round(base, 6),
                "final_score": round(base, 6),  # updated with centrality below
            }
            if draft:
                # Additive, emitted only when true (the #1353 D8 / #2294 rule):
                # every live hit stays byte-identical.
                ranking["draft"] = True
            if sig.get("structural_grounding") is not None:
                ranking["structural_grounding"] = sig["structural_grounding"]
            copy["recall_ranking"] = ranking
            if "variance" in sig:
                copy["recall_ranking"]["variance"] = round(sig["variance"], 6)
                copy["recall_ranking"]["contested"] = sig.get("contested", False)
            ann.append(copy)

        # 3. centrality_norm: min-max degree within the result set, then the
        #    weak multiplicative boost. All-equal degree (e.g. every result
        #    isolated) → norm 0.0: no differentiation → no boost (unlike
        #    _min_max_normalize's midpoint, which would uniformly inflate).
        degrees = [a["recall_ranking"]["degree"] for a in ann]
        if degrees and (max(degrees) - min(degrees) > 1e-12):
            norm_deg = _min_max_normalize(degrees)
        else:
            norm_deg = [0.0] * len(degrees)
        for a, nd in zip(ann, norm_deg):  # noqa: B905
            grounding = a["recall_ranking"].get("structural_grounding")
            if isinstance(grounding, dict):
                grounding_score = float(grounding.get("score", 0.0))
                bare = min(0.01, 0.01 * nd)
                eff_centrality = max(grounding_score, bare)
            else:
                eff_centrality = nd
            a["recall_ranking"]["centrality_norm"] = round(eff_centrality, 6)
            base = a["recall_ranking"]["base_score"]
            cb = contested_boosts.get(a.get("id"), 0.0)
            if cb:
                # W4-b: bounded relevance-gated contested boost as a weak
                # multiplicative factor (flag-off/irrelevant ⇒ absent ⇒ the
                # pre-W4-b final score is untouched).
                a["recall_ranking"]["w4_contested_boost"] = round(cb, 4)
            a["recall_ranking"]["final_score"] = round(
                base * (1.0 + self.centrality_weight * eff_centrality) * (1.0 + cb), 6)

        ann.sort(key=lambda r: (
            1 if r["recall_ranking"].get("draft") else 0,
            # #11702: absent beliefs do not decide the order. Every row with
            # a belief sorts above every row without one (the tier below), and
            # within each tier the existing score order is untouched. The
            # tier is the whole point: `base_score` for an absent row is the
            # product of its NON-belief factors, so it is not comparable with a
            # measured row's and must never be ranked against one.
            0 if r["recall_ranking"].get("belief_informed_order") else 1,
            -r["recall_ranking"]["final_score"],
        ))
        # #14721: the score sort above does not know that a claim has been
        # REPLACED, so nothing kept a superseded claim below the claim that
        # superseded it. MEASURED on the #14592 corpus
        # (docs/evidence/14721-superseded-ranking): for the very question that
        # refutes it, the superseded "ColdPath Logistics holds a validated
        # cold-chain certificate" landed at rank 1 on FTS similarity alone
        # (5.0 vs every current row) while its successor was not in the top 8.
        # `_superseded_below_successor` applies that one constraint.
        ann = _superseded_below_successor(ann, page_limit=page_limit)
        return ann

    # ── Signal computation ────────────────────────────────────────────

    def _has_ep(self, result: dict, signals: dict) -> bool:
        """Whether a NON-BASELINE α is persisted for this claim (#3276), less the
        #2490 terminal gate — a terminalised claim reads False with its α intact.

        The graph signal (``has_ep``) wins when the batch read returned the id;
        the embedded ``state_has_ep`` is the projection=None unit-path fallback.
        Extracted so :meth:`_confidence_of` and #2598's uncomputed-draft gate
        cannot drift on the same question.
        """
        has_ep = signals.get("has_ep")
        if has_ep is None:
            has_ep = bool(result.get("state_has_ep", False))
        return bool(has_ep)

    def _confidence_of(self, result: dict, signals: dict) -> tuple[float | None, str]:
        """Confidence (posterior mean) + source label for one result.

        #11702: ``(None, EP_STATE_ABSENT)`` when NO belief is persisted — the
        ranker refuses to order on a number it does not have, instead of the
        neutral 0.5 (Beta(1,1) prior mean) this used to return. "absence of
        measurement is NOT low support" is kept where it belongs: the
        absent term does not participate at all (see ``base`` in :meth:`rerank`),
        so an unmeasured claim is neither buried nor given a fabricated
        confidence. Source is ``"posterior"`` when ``has_ep`` is true — a
        non-baseline α persisted, less the #2490 terminal gate — and
        ``"neutral"`` when a PERSISTED prior
        (not a measurement) answered — those two are real values.

        ⛔ The token follows the FLAG, not the column the number was read from.
        The value prefers the ``n.confidence`` mirror — a Python branch in
        :meth:`_fetch_point_signals`, the mirror read first, the pair after; the
        coalesce that spelled this in Cypher is GraphRanker's — so a row with a
        pair AND a mirror is served the MIRROR's value
        under the ``"posterior"`` token. Read the token as "a persisting
        measurement-class belief exists for this row", never as "this number IS
        the posterior mean". A non-absent state with no
        readable value answers ``(None, UNREADABLE_CONFIDENCE_SOURCE)``
        instead, so the null is named rather than denied; no stored shape this
        repo has MEASURED produces it (cycles 26–28 and #11897 taught both
        coercions the same spellings — hex OPERAND, exact subnormal, hex
        midpoint, and the exponent BOUND whose cancelling mantissa was in band),
        so that arm is DEFENSIVE. There are therefore two nulls —
        ``absent`` (nothing YIELDS a mean: nothing persisted, a half pair, a
        0/0 pair, a negative operand, or an unreadable operand — and no
        readable mirror supplying one) and ``unreadable`` (a belief exists) —
        and they are not the same fact.
        """
        if "confidence" in signals:
            raw = signals["confidence"]
            # The STATE is the authority, and it answers the source: a `None`
            # VALUE is collapsed to the absent SOURCE only when the state is
            # absent. Collapsing on the value alone is a second presence rule
            # — and it is wrong for any shape where the store and this
            # process disagree about readability (four did, each found by a
            # measurement after the previous one was declared closed — cycles
            # 26–28: an OPERAND written as `"0x1p4"`, which `toFloatOrNull`
            # read as 16.0 and the pinned Python grammar refused; an exact
            # float32 subnormal, refused by a decimal-shaped underflow rule; and
            # a hex literal past a float32 midpoint that the 53-bit double
            # rounded onto the midpoint; then #11897: an OPERAND whose `p`
            # exponent the exact parse refused for its SPELLING while its
            # mantissa cancelled it back into band, so the store served it and
            # this process called it absent; a hex-float MIRROR never was this
            # shape, since the served-belief band rejects it on BOTH twins):
            # the row then said `confidence_source: "absent"` beside
            # `ep_state: "baseline"`, i.e. two keys of one response
            # disagreeing about whether a belief exists.
            state = signals.get("ep_state")
            if state == EP_STATE_ABSENT:
                return None, EP_STATE_ABSENT
            if raw is None:
                # No state to match (an embedded-style signal that carries no
                # `ep_state`): `absent` is the conservative answer and the
                # caller's fallback derives the same state from this null.
                return None, (EP_STATE_ABSENT if state is None
                              else UNREADABLE_CONFIDENCE_SOURCE)
            conf = float(raw)
            return conf, ("posterior" if self._has_ep(result, signals) else "neutral")
        # Embedded fallback (projection=None unit tests).
        embedded = result.get("state_confidence")
        if isinstance(embedded, (int, float)):
            return float(embedded), result.get("state_confidence_source", "posterior")
        # No readable belief for this row — whether the batch read ANSWERED and
        # carried no number, or never ran at all: the row has no value to order
        # on and nothing is claimed for it, so both cases are `absent`. (#11702:
        # this used to be two identical returns behind an `if signals:` that
        # distinguished nothing — a distinction the code does not make, and one
        # a later lane could have "restored" into a presence rule.)
        return None, EP_STATE_ABSENT

    def _fetch_point_signals(self, ids: list[str]) -> dict[str, dict]:
        """Batch-fetch state signals for Points: posterior mean, degree
        centrality (incident IMPL/NAND + about*), variance, contested."""
        if not ids:
            return {}
        cypher = (
            "MATCH (n:{label}) WHERE n.id IN $ids "
            "OPTIONAL MATCH (n)-[r:IMPL|NAND]-() "
            "WITH n, count(r) AS ep_degree "
            "OPTIONAL MATCH (n)-[a:aboutSubject|aboutObject|aboutAction|"
            "aboutEvent|aboutPoint|aboutDocument]->() "
            "WITH n, ep_degree, count(a) AS about_degree "
            "RETURN n.id, "
            "  coalesce(n.posterior_alpha, n.ep_alpha) AS alpha, "
            "  coalesce(n.posterior_beta, n.ep_beta) AS beta, "
            f"  {ep_measured_cypher('n')} AS has_ep, "
            "  ep_degree + about_degree AS degree, "
            "  n.status, coalesce(n.outdated, false), "
            # #10137 review rounds 6/8, SUPERSEDED by #11702: this read now
            # consults the `n.confidence` flush-mirror for PRESENCE AND VALUE,
            # exactly as GraphRanker does. The old note deferred that on the
            # grounds that it "would change recall ORDERING — a ranking change,
            # not this PR"; #11702 IS that PR, and leaving the two rankers on
            # different presence predicates is the divergence this issue is
            # about (a mirror-only node — a pre-#852 legacy graph — must not
            # read as ABSENT just because its α/β columns are missing).
            f"  {ep_has_belief_cypher('n')} AS has_prior, "
            # #11702: the mirror rides the tail (index 8), the RAW α columns
            # after it (9 = posterior_alpha, 10 = ep_alpha) so the VALUE can follow the ONE
            # precedence every surface uses — the `n.confidence` MIRROR first
            # (the #2206 served belief), α/β as the fallback for a node the
            # flush never reached. Preferring α/β (the earlier text here) made
            # a mirror-only node report a different value on this one surface
            # than annotate, `why` and the other two rankers.
            "  n.confidence, n.posterior_alpha, n.ep_alpha, "
            # #11702: the raw β columns too, so `ep_pair_stored` can tell a
            # stored pair from the coalesced 1.0 default (see GraphRanker).
            "  n.posterior_beta, n.ep_beta, "
            # #14796: the POSITION axis (13 = `isClosed`, 14 = `pipelineSlot`),
            # appended after the 8..12 belief tail so every index
            # `ep_pair_stored`/`has_prior` read keeps its meaning. See
            # GraphRanker._fetch_point_signals for why the gate needs it.
            "  coalesce(n.isClosed, false), n.pipelineSlot"
        )
        rows = epistemic_sweep(
            self.projection.g, cypher, {"ids": ids})
        out = {}
        for row in rows:
            pid, alpha, beta, has_ep, degree = (
                row[0], numeric_operand(row[1]),
                numeric_operand(row[2]), bool(row[3]), int(row[4]))
            measured_raw = has_ep
            # #2490: terminal rows never surface as measured/contested EP (len
            # guard — see GraphRanker). #2598: the len guard also covers the
            # test fakes' 5-tuple row shape, so an absent status column reads
            # as "not a draft" rather than raising. #14796: the position
            # columns (13/14) are read under the same guard, so a pre-#14796
            # row shape answers from the word axis rather than raising.
            status = row[5] if len(row) > 5 else ""
            if len(row) > 6 and is_terminal_status(
                    row[5], bool(row[6]),
                    is_closed=row[13] if len(row) > 13 else None,
                    stage_slot=row[14] if len(row) > 14 else None):
                has_ep = False
            # #11702: a width needs BOTH operands stored — see
            # `ep_pair_stored`, the one rule `why` and `annotate_ep_batch`
            # share.
            pair_stored = (ep_pair_stored(posterior_alpha=row[9],
                                          ep_alpha=row[10],
                                          posterior_beta=row[11],
                                          ep_beta=row[12])
                           if len(row) > 12 else True)
            # #11702 cycle 20: an UNREADABLE operand has no width either —
            # `_beta_variance(None, …)` would raise. `alpha`/`beta` are no
            # longer substituted with 0.0 (which published maximum disbelief at
            # state `measured`); unreadable stays None, and None is ABSENT.
            variance = (_beta_variance(alpha, beta)
                        if (pair_stored and alpha is not None
                            and beta is not None) else 0.0)
            has_prior = bool(row[7]) if len(row) > 7 else measured_raw
            # #11702: no persisted belief ⇒ `confidence: None`, named by
            # `ep_state`. Never the neutral 0.5, which ordered a never-measured
            # claim exactly like a measured symmetric coin flip.
            if not has_prior:
                conf: float | None = None
                state = EP_STATE_ABSENT
            else:
                mirror = row[8] if len(row) > 8 else None
                # #11702: the `n.confidence` mirror FIRST, then the α/β mean.
                # The mirror is the SERVED belief (#2206's contract) and the
                # α/β columns are the evidence behind it, so this is the same
                # precedence every other surface uses. What made the mirror
                # unsafe was that THREE write paths changed α/β and left it
                # behind — fixed at the WRITE (`sdk.set_point_baseline`
                # refreshes it; the EP evidence pre-write clears it with the
                # posterior; `sdk.update_point` clears it when it moves
                # `posterior_alpha`/`posterior_beta`, the third writer closed at
                # review cycle 12), not by demoting the served value here.
                # #11702 cycle 16: coerced TOTALly — a stored non-numeric
                # mirror (`update_point(confidence="abc")`) raised here and the
                # caller's guard dropped the whole signal map, so every row in
                # the response came back without a `recall_ranking` key at all
                # (which `sdk` subscripts unguarded). A non-numeric mirror is
                # not a belief: fall through to the operands, exactly as the
                # `annotate_ep_batch` twin does.
                conf = belief_mirror(mirror)
                if conf is not None:
                    pass
                elif (alpha is not None and beta is not None
                      and (alpha + beta) > 0):
                    # #11702 cycle 14: THROUGH `_beta_mean`, not a bare
                    # division. An overflowing pair
                    # (`update_point(posterior_alpha=1e308,
                    # posterior_beta=1e308)`) answered `1e308/inf == 0.0` here
                    # — maximum disbelief, on the value these two rankers
                    # ORDER on (`base = rel × conf**exp`) — while the `ep`
                    # block and the GraphRanker answered 0.5 for the same
                    # node. Measured: one claim, two belief answers, both
                    # labelled `measured`. The three other read surfaces were
                    # converted in cycle 13; these two carried their own
                    # division and were missed.
                    conf = round(_beta_mean(alpha, beta), 6)
                else:
                    # DEFENSIVE, not `unreachable` in the sense this arm used
                    # to claim. It was reachable by FOUR shapes, each closed
                    # after a measurement: an OPERAND written as a hex-float
                    # spelling (`posterior_alpha: "0x1p4"` → 16.0, which the
                    # presence predicate read while `numeric_operand`'s pinned
                    # grammar refused it); an exact float32 SUBNORMAL
                    # (`0x1p-127`, refused by a decimal-shaped underflow rule);
                    # a hex literal past a float32 MIDPOINT
                    # (`n.confidence = "0x1.0000010000000001p0"`, where the
                    # 53-bit double landed on the midpoint and the band then
                    # admitted 1.0); and — #11897 — an OPERAND whose `p`
                    # EXPONENT the exact parse refused for its SPELLING while
                    # its mantissa cancelled it back into band, so the Cypher
                    # predicate read it and Python called it absent. The first
                    # three are pinned in
                    # `test_the_twins_parse_the_same_string_language` (whose
                    # literals never exceed `|p|` 151, so it cannot witness this
                    # bound); the fourth is EXPECTED TO READ at the two `#11897`
                    # read-shape tests in `tests/test_11702_absent_belief_state.py`
                    # (`test_a_hex_exponent_past_the_bound_its_mantissa_cancels_is_still_read`,
                    # `test_a_cancelling_hex_exponent_reads_at_both_band_edges`) —
                    # the file's other `#11897` pins refuse a past-4096 exponent on
                    # purpose, so "the only place one appears" would be false. (A
                    # hex-float MIRROR at 16.0 is not one of them: the
                    # served-belief band rejects it on both twins.) If a fifth
                    # does land here, the state stays true and
                    # `confidence_source: "unreadable"` names the missing
                    # value (`_confidence_of` derives it from the state, never
                    # from this `None`), instead of denying a belief the row
                    # is known to have. Pre-#11702's `IS NOT NULL` predicate
                    # also reached it with a stored 0.0/0.0 pair.
                    conf = None
                state = (EP_STATE_MEASURED if measured_raw
                         else EP_STATE_BASELINE)
            # #11702: the #2490 terminal gate reaches the STATE too (shared
            # resolver) — same rule, same answer, as every other surface.
            state = ep_state_resolve(state, measured=has_ep)
            out[pid] = {
                "confidence": conf,
                "ep_state": state,
                "has_ep": has_ep,
                "has_prior": has_prior,
                "degree": degree,
                "variance": variance,
                # #2598: the staged state rides the SAME batch read EP already
                # needs — no extra query on the recall path.
                "status": status or "",
                "draft": is_draft_status(status),
                # Uncalibrated (no persisted α/β) is NOT contested —
                # unmeasured, and an ABSENT belief has no width to be wide
                # (#11702).
                "contested": (has_ep and state != EP_STATE_ABSENT
                              and pair_stored
                              and variance > CONTESTED_VARIANCE_THRESHOLD),
            }
        ambient_vis = resolve_visible_ids()
        if ambient_vis is not None and out:
            _vis_degrees = visible_state_ep_degrees(
                self.projection.g, list(out.keys()), ambient_vis,
            )
            for pid in out:
                out[pid]["degree"] = _vis_degrees.get(pid, 0)
        return out

    def _fetch_object_signals(self, ids: list[str]) -> dict[str, dict]:
        """Batch-fetch ENTITY signals for Objects (#12184).

        Confidence = the MEAN EP posterior of the claims about them (inbound
        ``about*`` edges); degree = the inbound claim count. An Object with no
        about-claim carrying a belief reports ``confidence: None`` +
        ``ep_state: "absent"`` (#11702) — the old neutral 0.5 was the same
        fabrication one level up.

        ⛔ The BODY now lives in the shared :func:`fetch_entity_signals`, used by
        ``GraphRanker`` too. Keeping two copies is how the two rankers would
        disagree about what an entity is measured by, and #12184 is precisely
        the class where one ranker had the capability and the other silently
        substituted a different row type's signals.
        """
        return self._fetch_entity_signals(ids, "object")

    def _fetch_entity_signals(self, ids: list[str], entity_type: str) -> dict[str, dict]:
        """Entity-shaped signals for any label in :data:`ENTITY_SIGNAL_SPECS`."""
        if self.projection is None:  # pragma: no cover — embedded path never asks
            return {}
        return fetch_entity_signals(
            self.projection, ids, entity_type=entity_type,
            point_signals=self._fetch_point_signals)

    def _embedded_signals(self, results: list[dict]) -> dict[str, dict]:
        """Read state signals embedded in result dicts (projection=None).

        Keys: state_confidence, state_has_ep, state_degree, state_variance,
        state_contested. Absent keys degrade to neutral, never a penalty.
        """
        out = {}
        for r in results:
            rid = r.get("id")
            if not rid:
                continue
            sig = {}
            if isinstance(r.get("state_confidence"), (int, float)):
                sig["confidence"] = float(r["state_confidence"])
            # #11702: `state_confidence` present-but-None is an EXPLICIT absent
            # report, not a missing signal — carry the None through so
            # `_confidence_of` cannot fall back to a fabricated number.
            elif "state_confidence" in r and r["state_confidence"] is None:
                sig["confidence"] = None
            sig["has_ep"] = bool(r.get("state_has_ep", False))
            sig["degree"] = int(r.get("state_degree", 0))
            if isinstance(r.get("state_variance"), (int, float)):
                sig["variance"] = float(r["state_variance"])
                sig["contested"] = bool(r.get("state_contested", False))
            # #2598: the staged state, read from the row's own status column
            # (this path exists precisely because there is no graph to query).
            sig["status"] = r.get("status") or ""
            sig["draft"] = is_draft_status(sig["status"])
            out[rid] = sig
        return out


# ── GapsRanker (recall UC2, #898 Wave B) ──────────────────────────────
# UC2 "gaps" recall surfaces the weak links of a reasoning cycle: claims that
# are LOAD-BEARING (the graph leans on them — they provide confidence to
# others via IMPL, or actively attack via a strong NAND) but are themselves
# POORLY SUPPORTED (few incoming IMPL, no Source, low confidence). This is a
# graph-STRUCTURE query (epistemic load vs epistemic support), not semantic
# similarity:
#
#     load    = outgoing IMPL + outgoing NAND edge count
#     support = incoming IMPL + extractedFrom→Source edge count
#     score   = load / (1 + support)          # "load high AND support low"
#
# Reification rule (ontology v3.5 §8): operator-less IMPL/NAND edges may
# exist, so load/support read IMPL/NAND edges WHETHER operator-mediated or
# direct:
#   * operator-mediated: the operator Point carries IMPL/NAND edges to its
#     inputs with ``idx`` (0 = source, >=1 = target) — an edge with idx=0
#     INTO n means n is the operator's source (n implies/attacks the
#     targets → load); an IMPL edge with idx>=1 INTO n means n is a target
#     (n is supported → support).
#   * direct (reification): a bare (s)-[:IMPL]->(n) edge from a non-operator
#     Point or an Event is incoming support; (n)-[:IMPL|NAND]->(t) to a
#     non-operator Point is outgoing load.
# Incoming NAND is NOT support (it is contradiction/contention) — surfaced
# separately as ``incoming_nand`` + ``contested``, never scored as support.
#
# Confidence (EP posterior mean, same read as StateRanker) is surfaced in the
# breakdown as a diagnostic — the rank itself stays structural. The
# min_load / max_support thresholds that define a "gap" are enforced by the
# caller (recall_gaps), mirroring recall_state's min_confidence floor.
#
# #2598 — DRAFT HONESTY applies to this ranker too, and for the same reason.
# ``recall_gaps`` does NOT exclude drafts (a draft is CURRENT, not terminal —
# see ``live.py``), so ``tortoise_recall mode=gaps`` can return one. It is
# EP-inert, so no belief was computed for it, and the diagnostic must say so:
# badged ``draft: True``, ``confidence: null`` +
# ``confidence_source: "uncomputed"`` instead of the neutral 0.5, and sorted
# after every live gap by an explicit status tiebreaker. ``mode=gaps`` has its
# OWN ranker (this one), which is why the StateRanker fix did not reach it.
#
# ``projection`` may be None for pure unit testing — graph signals are then
# read from the result dicts themselves (keys ``gaps_outgoing_impl``,
# ``gaps_outgoing_nand``, ``gaps_incoming_impl``, ``gaps_incoming_nand``,
# ``gaps_source_count``, ``gaps_confidence``, ``gaps_has_ep``,
# ``gaps_variance``, ``gaps_contested``) plus the row's own unprefixed
# ``status`` column (#2598 — the staged state). Absent keys degrade to
# zero/neutral — never a penalty.

# Default gap thresholds (enforced by recall_gaps, not the ranker).
DEFAULT_GAPS_MIN_LOAD = 1       # load-bearing: ≥1 outgoing IMPL/NAND edge
DEFAULT_GAPS_MAX_SUPPORT = 2    # "few incoming IMPL, no Source" boundary


class GapsRanker:
    """UC2 "gaps" recall ranking — epistemic load vs epistemic support (#898).

    score = load / (1 + support)

    High load AND low support → high score (a gap worth investigating).
    Zero load → score 0.0 (an isolated claim is NOT a gap — nothing leans
    on it). High support collapses the score (a claim the graph already
    supports is not under-supported).

    ``projection`` may be None for pure unit testing — graph signals are
    then read from the result dicts themselves (keys ``gaps_*``, see class
    docstring).
    """

    def __init__(self, projection=None):
        self.projection = projection

    # ── Public API ────────────────────────────────────────────────────

    def rerank(
        self,
        results: list[dict],
        *,
        visible_ids: set[str] | frozenset[str] | None = None,
    ) -> list[dict]:
        """Score claim results with the load/support formula.

        Each result needs at least ``id``. Returns the list sorted by score
        descending; input dicts are NOT mutated — annotated copies are
        returned with a ``gaps_ranking`` breakdown:

        ``{outgoing_impl, outgoing_nand, load, incoming_impl, incoming_nand,
          source_count, support, confidence, confidence_source, score}``
        plus, on a DRAFT row only, ``draft: True`` (#2598 — see the module note
        above the class). ``confidence`` is ``float | None``: null means "no
        belief was computed for this staged row".

        Caller visibility (#16596 F4): when *visible_ids* (or an ambient
        ``ep_visibility_scope``) is active, ``contested`` / ``variance`` /
        ``incoming_impl`` / ``incoming_nand`` are computed from caller-visible
        incident edges only.
        """
        if not results:
            return results

        vis = resolve_visible_ids(visible_ids)
        signals = {}
        _labels = None
        if self.projection is not None:
            ids = [r.get("id") for r in results if r.get("id")]
            try:
                # #7927: resolve the PRESENT labels ONCE for the whole rerank.
                # The three signal reads below are anchored on the SAME id set,
                # so resolving inside each one paid the resolution three times
                # — measured: 6 round-trips for a Point-only rerank where the
                # pre-widening path took 3, three of them the byte-identical
                # ``MATCH (n:Point) WHERE n.id IN $ids RETURN n.id``. That is
                # the exact cost ``epistemic_labels_of`` exists to avoid, so it
                # is paid once here and threaded down. Fail-open: a resolution
                # error leaves ``None`` and each read re-resolves as before.
                try:
                    _labels = epistemic_labels_of(self.projection.g, ids)
                except Exception as e:  # pragma: no cover — defensive
                    logger.warning("GapsRanker label resolution failed: %s", e)
                    _labels = None
                # Per-signal dicts carry per-id sub-dicts — merge the FIELDS
                # (dict.update would REPLACE the whole value for an id,
                # dropping earlier signals).
                for part in (
                    self._fetch_load_signals(ids, labels=_labels),
                    self._fetch_support_signals(
                        ids, labels=_labels, visible_ids=vis,
                    ),
                    self._fetch_confidence_signals(ids, labels=_labels),
                ):
                    for pid, fields in part.items():
                        signals.setdefault(pid, {}).update(fields)
            except Exception as e:  # pragma: no cover — defensive
                logger.warning("GapsRanker signal fetch failed: %s", e)
        else:
            signals = self._embedded_signals(results)

        _vis_impl_counts: dict[str, int] | None = None
        _vis_nand_counts: dict[str, int] | None = None
        _vis_out_impl_counts: dict[str, int] | None = None
        _vis_out_nand_counts: dict[str, int] | None = None
        if vis is not None:
            if self.projection is not None and signals:
                _sig_ids = list(signals.keys())
                _ev_labels = tuple(_labels) if _labels else EPISTEMIC_LABELS
                _vis_impl_counts, _vis_nand_counts, _hidden = (
                    visible_point_evidence_counts(
                        self.projection.g, _sig_ids, vis, labels=_ev_labels,
                    )
                )
                _vis_out_impl_counts, _vis_out_nand_counts = (
                    visible_outgoing_load_counts(
                        self.projection.g, _sig_ids, vis, labels=_ev_labels,
                    )
                )
                _hidden |= {
                    pid for pid in _sig_ids if not is_id_visible(pid, vis)
                }
                _vis_nands = claims_with_visible_nands(
                    self.projection.g, _sig_ids, vis, labels=_ev_labels,
                )
                for _pid, _sig in signals.items():
                    if _pid not in _vis_nands:
                        _sig["contested"] = False
                    if _pid in _hidden:
                        _sig.pop("variance", None)
            else:
                # No graph to verify visible edges: fail closed.
                for _sig in signals.values():
                    _sig["contested"] = False
                    _sig.pop("variance", None)

        ann: list[dict] = []
        for r in results:
            sig = signals.get(r.get("id"), {})
            outgoing_impl = int(sig.get("outgoing_impl", 0))
            outgoing_nand = int(sig.get("outgoing_nand", 0))
            incoming_impl = int(sig.get("incoming_impl", 0))
            incoming_nand = int(sig.get("incoming_nand", 0))
            source_count = int(sig.get("source_count", 0))
            if vis is not None:
                if not is_id_visible(r.get("id"), vis):
                    incoming_impl = 0
                    incoming_nand = 0
                    outgoing_impl = 0
                    outgoing_nand = 0
                    source_count = 0
                else:
                    if (_vis_impl_counts is not None
                            and _vis_nand_counts is not None):
                        incoming_impl = int(
                            _vis_impl_counts.get(r.get("id"), 0)
                        )
                        incoming_nand = int(
                            _vis_nand_counts.get(r.get("id"), 0)
                        )
                    else:
                        incoming_impl = 0
                        incoming_nand = 0
                    if (_vis_out_impl_counts is not None
                            and _vis_out_nand_counts is not None):
                        outgoing_impl = int(
                            _vis_out_impl_counts.get(r.get("id"), 0)
                        )
                        outgoing_nand = int(
                            _vis_out_nand_counts.get(r.get("id"), 0)
                        )
                    else:
                        outgoing_impl = 0
                        outgoing_nand = 0
                    if self.projection is None:
                        source_count = 0
            load = outgoing_impl + outgoing_nand
            support = incoming_impl + source_count
            score = load / (1.0 + support)
            confidence, conf_source = self._confidence_of(r, sig)
            # #2598: the row's STAGED state, read from the batch signal when the
            # graph was queried and from the row itself otherwise — the same two
            # reads (and the same ``n.status`` column) StateRanker uses, so the
            # two rankers cannot disagree on what a draft is.
            draft = sig.get("draft")
            if draft is None:
                draft = is_draft_status(r.get("status"))
            draft = bool(draft)
            # #2598: EP has not measured a draft (it is EP-inert at every
            # factor-extraction call site), so there is no belief to report —
            # never the fabricated neutral 0.5, even when the read answered a
            # number. #11702 EXTENDS that to every row with no PERSISTED
            # belief; the STRUCTURAL score below is what makes a gap, so the
            # confidence term never influenced the order here — it only
            # reported one, and it reported a fabricated 0.5. A draft that
            # DOES carry a persisted posterior keeps its measured number —
            # there the number is real and only the staging is the news.
            uncomputed = draft and not self._has_ep(r, sig)
            shown = None if (uncomputed or confidence is None) else round(confidence, 6)
            copy = dict(r)
            ranking: dict[str, object] = {
                "outgoing_impl": outgoing_impl,
                "outgoing_nand": outgoing_nand,
                "load": load,
                "incoming_impl": incoming_impl,
                "incoming_nand": incoming_nand,
                "source_count": source_count,
                "support": support,
                "confidence": shown,
                "confidence_source": (
                    UNCOMPUTED_CONFIDENCE_SOURCE if uncomputed else conf_source),
                # #11702: the state NAME (see StateRanker's recall_ranking).
                # Taken from the SIGNAL when the graph was queried — the same
                # field StateRanker reads — and NOT re-derived from the value:
                # the signal decides presence itself, so a None value implies
                # the absent state EXCEPT for the unreadable-spelling arm (the
                # shapes cycles 26–28 and #11897 closed: the hex OPERAND
                # spelling, the exact subnormal, the hex midpoint, the exponent
                # bound; the token stays as a
                # defensive label), where the state is true and
                # `confidence_source: "unreadable"` explains the null.
                # Deriving the state here
                # instead would be a second presence rule — the defect class
                # this issue removes — and two rankers inventing a state the
                # read denies is how one claim came to report `absent` and
                # `measured` at once. The value fallback survives only for the
                # embedded (no-graph) path, which carries no signal to read.
                "ep_state": (
                    sig.get("ep_state")
                    or (EP_STATE_ABSENT if confidence is None
                        else EP_STATE_MEASURED if conf_source == "posterior"
                        else EP_STATE_BASELINE)),
                "score": round(score, 6),
            }
            if draft:
                # Additive, emitted only when true (the #1353 D8 / #2294 rule):
                # every live gap stays byte-identical.
                ranking["draft"] = True
            copy["gaps_ranking"] = ranking
            if "variance" in sig:
                copy["gaps_ranking"]["variance"] = round(sig["variance"], 6)
                copy["gaps_ranking"]["contested"] = sig.get("contested", False)
            ann.append(copy)

        # #2598: drafts sort AFTER every live gap. Ordering is an EXPLICIT
        # status tiebreaker — ``(is_draft, -score)`` — not a score side effect:
        # the structural score says nothing about staging, so a draft's score
        # (however high) is not an acceptable basis for placing it first. The
        # same contract StateRanker states for recall_state.
        ann.sort(key=lambda r: (
            1 if r["gaps_ranking"].get("draft") else 0,
            -r["gaps_ranking"]["score"],
        ))
        return ann

    # ── Signal computation ────────────────────────────────────────────

    def _has_ep(self, result: dict, signals: dict) -> bool:
        """Whether a NON-BASELINE α is persisted for this claim (#3276), less the
        #2490 terminal gate — a terminalised claim reads False with its α intact.

        The graph signal (``has_ep``) wins when the batch read returned the id;
        the embedded ``gaps_has_ep`` is the projection=None unit-path fallback.
        Extracted so :meth:`_confidence_of` and #2598's uncomputed-draft gate
        cannot drift on the same question — the same seam StateRanker carries.
        """
        has_ep = signals.get("has_ep")
        if has_ep is None:
            has_ep = bool(result.get("gaps_has_ep", False))
        return bool(has_ep)

    def _confidence_of(self, result: dict, signals: dict) -> tuple[float | None, str]:
        """Confidence (posterior mean) + source label for one result.

        #11702: ``(None, EP_STATE_ABSENT)`` when no belief is persisted — the
        same convention as StateRanker, so the three rankers cannot disagree
        about what "absent" is. (This method used to report the neutral 0.5,
        which made a never-measured gap carry a fabricated confidence.) A gap
        that has a belief whose stored spelling this process cannot decode
        reports ``(None, UNREADABLE_CONFIDENCE_SOURCE)`` instead — never
        ``absent`` beside a non-absent state (the arm is DEFENSIVE: cycles 26–28
        and #11897 closed the shapes that reached it — the hex OPERAND, the exact
        subnormal, the hex midpoint, and the exponent BOUND; see
        :data:`UNREADABLE_CONFIDENCE_SOURCE`). For a
        DRAFT the caller replaces both with null/``"uncomputed"`` (#2598) —
        this method reports the read, the staging gate lives in
        :meth:`rerank`."""
        if "confidence" in signals:
            raw = signals["confidence"]
            # The STATE answers the source (see StateRanker's `_confidence_of`):
            # a `None` value is the absent source only when the state is
            # absent. A non-absent state with no readable value answers
            # `"unreadable"`, never `"absent"` beside
            # `ep_state: "baseline"` — the arm is DEFENSIVE, because cycles
            # 26–28 and #11897 closed the shapes that used to reach it (the
            # hex-float OPERAND, the exact subnormal, the hex midpoint, the
            # exponent bound).
            state = signals.get("ep_state")
            if state == EP_STATE_ABSENT:
                return None, EP_STATE_ABSENT
            if raw is None:
                return None, (EP_STATE_ABSENT if state is None
                              else UNREADABLE_CONFIDENCE_SOURCE)
            conf = float(raw)
            return conf, ("posterior" if self._has_ep(result, signals) else "neutral")
        embedded = result.get("gaps_confidence")
        if isinstance(embedded, (int, float)):
            return float(embedded), result.get("gaps_confidence_source", "posterior")
        return None, EP_STATE_ABSENT

    def _fetch_load_signals(self, ids: list[str], *,
                            labels: list[str] | None = None) -> dict[str, dict]:
        """Outgoing epistemic load: IMPL/NAND edges where the claim is the
        SOURCE — operator-mediated (idx=0) or direct to a non-operator Point.
        Operator and direct edges are counted in SEPARATE columns (chained
        OPTIONAL MATCHes cross-product; a single per-row CASE over both
        patterns would drop one of two same-type edges — P0 fix).

        ``labels`` is the caller's already-resolved present-label set —
        ``GapsRanker.rerank`` resolves once and threads it through its three
        reads, so the resolution is not paid per read."""
        if not ids:
            return {}
        rows = epistemic_sweep(
            self.projection.g,
            "MATCH (n:{label}) WHERE n.id IN $ids "
            "OPTIONAL MATCH (op:Point {is_operator:true})-[r1:IMPL|NAND]->(n) "
            "  WHERE coalesce(r1.idx, 1) = 0 "
            "OPTIONAL MATCH (n)-[r2:IMPL|NAND]->(m) "
            # #7927: ``m`` is a TRAVERSAL position — a :Subject/:Object/:Event
            # carries no ``is_operator``, so admit UNSET as well as false.
            "  WHERE (m.is_operator IS NULL OR m.is_operator = false) "
            # The CANONICAL non-operator predicate: a legacy ``op_type``-only
            # operator (#2205/#943) has no ``is_operator``, so the UNSET
            # admission alone would count an operator's own edge as a direct
            # load — the pre-#7927 ``m.is_operator = false`` excluded it.
            "    AND m.op_type IS NULL "
            f"    AND {epistemic_disjunction('m')} "
            "RETURN n.id, "
            "  count(DISTINCT CASE WHEN type(r1) = 'IMPL' THEN r1 END) AS op_load_impl, "
            "  count(DISTINCT CASE WHEN type(r1) = 'NAND' THEN r1 END) AS op_load_nand, "
            "  count(DISTINCT CASE WHEN type(r2) = 'IMPL' THEN r2 END) AS direct_load_impl, "
            "  count(DISTINCT CASE WHEN type(r2) = 'NAND' THEN r2 END) AS direct_load_nand",
            {"ids": ids},
            labels=labels,
        )
        out = {
            row[0]: {
                "outgoing_impl": int(row[1]) + int(row[3]),
                "outgoing_nand": int(row[2]) + int(row[4]),
            }
            for row in rows
        }
        ambient_vis = resolve_visible_ids()
        if ambient_vis is not None and out:
            _out_kw = {"labels": tuple(labels)} if labels else {}
            _vis_out_impl, _vis_out_nand = visible_outgoing_load_counts(
                self.projection.g, list(out.keys()), ambient_vis, **_out_kw,
            )
            for pid in out:
                out[pid]["outgoing_impl"] = _vis_out_impl.get(pid, 0)
                out[pid]["outgoing_nand"] = _vis_out_nand.get(pid, 0)
        return out

    def _fetch_support_signals(
        self,
        ids: list[str],
        *,
        labels: list[str] | None = None,
        visible_ids: set[str] | frozenset[str] | None = None,
    ) -> dict[str, dict]:
        """Incoming epistemic support: IMPL edges where the claim is a TARGET
        (operator-mediated idx>=1, or direct from a non-operator Point/Event),
        plus extractedFrom→Source count. Incoming NAND is counted separately
        (contention — never support).

        ``labels`` is the caller's already-resolved present-label set — see
        ``_fetch_load_signals``.

        Caller visibility (#16596): when *visible_ids* (or an ambient
        ``ep_visibility_scope``) is active, ``extractedFrom->(:Source)`` edges
        are counted ONLY for caller-visible ``:Source`` nodes
        (``src.id IN $_ep_vis_ids OR src.url IN $_ep_vis_ids``) so hidden
        sources cannot inflate ``source_count``, ``support``, or ``score``."""
        if not ids:
            return {}
        vis = resolve_visible_ids(visible_ids)
        if vis is not None and len(vis) == 0:
            return {
                pid: {
                    "incoming_impl": 0,
                    "source_count": 0,
                    "incoming_nand": 0,
                }
                for pid in ids
            }
        if vis is None:
            src_vis_clause = ""
            params: dict = {"ids": ids}
        else:
            src_vis_clause = (
                "  WHERE (src.id IN $_ep_vis_ids OR src.url IN $_ep_vis_ids) "
            )
            params = {"ids": ids, "_ep_vis_ids": sorted(vis)}
        rows = epistemic_sweep(
            self.projection.g,
            "MATCH (n:{label}) WHERE n.id IN $ids "
            "OPTIONAL MATCH (op:Point {is_operator:true, op_type:'IMPL'})-[r3:IMPL]->(n) "
            "  WHERE coalesce(r3.idx, 0) >= 1 "
            "OPTIONAL MATCH (s)-[r4:IMPL]->(n) "
            # #7927: ``s`` is a TRAVERSAL position — admit the four labels and
            # treat an UNSET ``is_operator`` (:Subject/:Object/:Event) as a
            # non-operator claim, exactly as the old ``(s:Event)`` arm did.
            f"  WHERE (s.is_operator IS NULL OR s.is_operator = false) "
            "    AND s.op_type IS NULL "  # canonical: a legacy op_type-only operator is an operator
            f"    AND {epistemic_disjunction('s')} "
            "OPTIONAL MATCH (n)-[r5:extractedFrom]->(src:Source) "
            f"{src_vis_clause}"
            "OPTIONAL MATCH (opn:Point {is_operator:true, op_type:'NAND'})-[r6:NAND]->(n) "
            "  WHERE coalesce(r6.idx, 1) >= 1 "
            "OPTIONAL MATCH (s2)-[r7:NAND]->(n) "
            f"  WHERE (s2.is_operator IS NULL OR s2.is_operator = false) "
            "    AND s2.op_type IS NULL "  # canonical: a legacy op_type-only operator is an operator
            f"    AND {epistemic_disjunction('s2')} "
            "RETURN n.id, "
            "  count(DISTINCT r3) AS op_support, "
            "  count(DISTINCT r4) AS direct_support, "
            "  count(DISTINCT r5) AS source_count, "
            "  count(DISTINCT r6) AS op_nand, "
            "  count(DISTINCT r7) AS direct_nand",
            params,
            labels=labels,
        )
        out = {
            row[0]: {
                "incoming_impl": int(row[1]) + int(row[2]),
                "source_count": int(row[3]),
                # Operator-mediated AND direct (reification) NAND into the
                # claim — both are contention, surfaced never scored.
                "incoming_nand": int(row[4]) + int(row[5]),
            }
            for row in rows
        }
        if vis is not None:
            for pid, sig in out.items():
                if not is_id_visible(pid, vis):
                    sig["incoming_impl"] = 0
                    sig["source_count"] = 0
                    sig["incoming_nand"] = 0
        return out

    def _fetch_confidence_signals(self, ids: list[str], *,
                                  labels: list[str] | None = None) -> dict[str, dict]:
        """EP posterior mean + contested — same read as StateRanker.

        ``labels`` is the caller's already-resolved present-label set — see
        ``_fetch_load_signals``."""
        if not ids:
            return {}
        rows = epistemic_sweep(
            self.projection.g,
            "MATCH (n:{label}) WHERE n.id IN $ids "
            "RETURN n.id, "
            "  coalesce(n.posterior_alpha, n.ep_alpha) AS alpha, "
            "  coalesce(n.posterior_beta, n.ep_beta) AS beta, "
            f"  {ep_measured_cypher('n')} AS has_ep, "
            "  n.status, coalesce(n.outdated, false), "
            # #11702: PRESENCE + the EP-flush mirror, exactly as StateRanker /
            # GraphRanker read them (index 6), so all three rankers agree on
            # what "absent" means and on the value when one exists.
            f"  {ep_has_belief_cypher('n')} AS has_prior, "
            # #11702: mirror + RAW posterior columns (7/8/9), so the VALUE can
            # follow the same precedence GraphRanker and StateRanker use.
            "  n.confidence, n.posterior_alpha, n.ep_alpha, "
            # #11702: the raw β columns (10/11) — see `ep_pair_stored`.
            "  n.posterior_beta, n.ep_beta, "
            # #14796: the POSITION axis (12 = `isClosed`, 13 = `pipelineSlot`),
            # appended after the 8..11 belief tail. See
            # GraphRanker._fetch_point_signals for why the gate needs it.
            "  coalesce(n.isClosed, false), n.pipelineSlot",
            {"ids": ids},
            labels=labels,
        )
        out = {}
        for row in rows:
            pid, alpha, beta, has_ep = (
                row[0], numeric_operand(row[1]),
                numeric_operand(row[2]), bool(row[3]))
            measured_raw = has_ep
            # #2490: terminal rows never surface as measured/contested EP (len
            # guard — see GraphRanker). #2598: the len guard also covers the test
            # fakes' 4-tuple row shape, so an absent status column reads as "not a
            # draft" rather than raising. #14796: the position columns (12/13)
            # are read under the same guard — an ended-on-position record stops
            # being reported as measured EP on this ranker too.
            status = row[4] if len(row) > 4 else ""
            if len(row) > 5 and is_terminal_status(
                    row[4], bool(row[5]),
                    is_closed=row[12] if len(row) > 12 else None,
                    stage_slot=row[13] if len(row) > 13 else None):
                has_ep = False
            # #11702: a width needs BOTH operands stored (see StateRanker).
            pair_stored = (ep_pair_stored(posterior_alpha=row[8],
                                          ep_alpha=row[9],
                                          posterior_beta=row[10],
                                          ep_beta=row[11])
                           if len(row) > 11 else True)
            # #11702 cycle 20: an UNREADABLE operand has no width either —
            # `_beta_variance(None, …)` would raise. `alpha`/`beta` are no
            # longer substituted with 0.0 (which published maximum disbelief at
            # state `measured`); unreadable stays None, and None is ABSENT.
            variance = (_beta_variance(alpha, beta)
                        if (pair_stored and alpha is not None
                            and beta is not None) else 0.0)
            has_prior = bool(row[6]) if len(row) > 6 else measured_raw
            # #11702: no persisted belief ⇒ None + the state name, never 0.5.
            if not has_prior:
                conf: float | None = None
                state = EP_STATE_ABSENT
            else:
                mirror = row[7] if len(row) > 7 else None
                # #11702: mirror FIRST — see StateRanker's read; the staleness
                # is fixed at the write paths.
                # #11702 cycle 16: coerced TOTALly — a stored non-numeric
                # mirror (`update_point(confidence="abc")`) raised here and the
                # caller's guard dropped the whole signal map, so every row in
                # the response came back without a `recall_ranking` key at all
                # (which `sdk` subscripts unguarded). A non-numeric mirror is
                # not a belief: fall through to the operands, exactly as the
                # `annotate_ep_batch` twin does.
                conf = belief_mirror(mirror)
                if conf is not None:
                    pass
                elif (alpha is not None and beta is not None
                      and (alpha + beta) > 0):
                    # #11702 cycle 14: THROUGH `_beta_mean`, not a bare
                    # division. An overflowing pair
                    # (`update_point(posterior_alpha=1e308,
                    # posterior_beta=1e308)`) answered `1e308/inf == 0.0` here
                    # — maximum disbelief, on the value these two rankers
                    # ORDER on (`base = rel × conf**exp`) — while the `ep`
                    # block and the GraphRanker answered 0.5 for the same
                    # node. Measured: one claim, two belief answers, both
                    # labelled `measured`. The three other read surfaces were
                    # converted in cycle 13; these two carried their own
                    # division and were missed.
                    conf = round(_beta_mean(alpha, beta), 6)
                else:
                    # DEFENSIVE (see StateRanker's arm): the shapes that used to
                    # reach it were spellings the Cypher presence predicate read
                    # while the Python grammar could not — closed in cycles
                    # 26–28 and #11897, where the two coercions were taught the
                    # same spelling, the same subnormal edge, the same midpoint
                    # rule and (the bound) to measure the value's MAGNITUDE
                    # rather than the exponent as written. If a shape lands
                    # here, the value is null, the state stays true, and the
                    # source says `"unreadable"`.
                    conf = None
                state = (EP_STATE_MEASURED if measured_raw
                         else EP_STATE_BASELINE)
            # #11702: the #2490 terminal gate reaches the STATE too (shared
            # resolver) — same rule, same answer, as every other surface.
            state = ep_state_resolve(state, measured=has_ep)
            out[pid] = {
                "confidence": conf,
                "ep_state": state,
                "has_prior": has_prior,
                "has_ep": has_ep,
                "variance": variance,
                # #2598: the staged state rides the SAME batch read EP already
                # needs — no extra query on the recall path.
                "status": status or "",
                "draft": is_draft_status(status),
                # #11702: absent ⇒ no width, therefore not contested.
                "contested": (has_ep and state != EP_STATE_ABSENT
                              and pair_stored
                              and variance > CONTESTED_VARIANCE_THRESHOLD),
            }
        return out

    def _embedded_signals(self, results: list[dict]) -> dict[str, dict]:
        """Read gaps signals embedded in result dicts (projection=None).

        Keys: gaps_* load/support/confidence signals plus the row's own
        ``status`` (and the ``draft`` predicate derived from it, #2598 — this
        path exists precisely because there is no graph to query). Absent keys
        degrade to zero/neutral, never a penalty.
        """
        out = {}
        for r in results:
            rid = r.get("id")
            if not rid:
                continue
            sig = {}
            for key in ("outgoing_impl", "outgoing_nand", "incoming_impl",
                        "incoming_nand", "source_count"):
                if isinstance(r.get(f"gaps_{key}"), (int, float)):
                    sig[key] = int(r[f"gaps_{key}"])
            if isinstance(r.get("gaps_confidence"), (int, float)):
                sig["confidence"] = float(r["gaps_confidence"])
            # #11702: explicit-absent (see StateRanker's embedded read).
            elif "gaps_confidence" in r and r["gaps_confidence"] is None:
                sig["confidence"] = None
            sig["has_ep"] = bool(r.get("gaps_has_ep", False))
            if isinstance(r.get("gaps_variance"), (int, float)):
                sig["variance"] = float(r["gaps_variance"])
                sig["contested"] = bool(r.get("gaps_contested", False))
            # #2598: the staged state, read from the row's own status column
            # (this path exists precisely because there is no graph to query).
            sig["status"] = r.get("status") or ""
            sig["draft"] = is_draft_status(sig["status"])
            out[rid] = sig
        return out


# ── SubgraphExpander (recall UC3, #898 Wave B) ─────────────────────────
# UC3 "subgraph" recall returns the COMPLETE connected subgraph for a
# seed/topic — completeness-optimized (high recall, precision secondary).
# Used before connecting a new document to the graph: the agent needs the
# deep picture first, not a precision-ranked slice.
#
# Operation: resolve seed(s) → BFS-expand along ALL relationship types up to
# ``depth`` hops → return the collected nodes PLUS the edges between them.
#
#   * ``completeness="full"`` (default): every relationship type is an edge
#     of the subgraph (about*, extractedFrom, hasPart, mitigated_by, ...).
#   * ``completeness="core"``: epistemic core only — IMPL|NAND edges.
#   * Session/Tag nodes are bookkeeping containers, not knowledge — excluded
#     from expansion; their CONTAINS/TAGGED edges never appear.
#
# Bounded, not exhaustive-until-crash: ``max_nodes`` caps the node count
# (default 500) and ``depth`` is capped at 5. `truncated` in stats reports
# whether the cap was hit.

# Node labels that participate in the knowledge subgraph.
# D10 (ONTOLOGY v3.15 §4.4): :Document is retired — a document is a :Source,
# so the Source label already covers it.
SUBNODE_LABELS = (
    "Point", "Object", "Subject", "Event", "Source",
)
_SUBNODE_LABEL_WHERE = " OR ".join(f"m:{lab}" for lab in SUBNODE_LABELS)


class SubgraphExpander:
    """Complete connected-subgraph expansion for a seed (#898 UC3)."""

    def __init__(self, projection):
        self.projection = projection

    # ── Public API ────────────────────────────────────────────────────

    def expand(self, seeds: list[str], *,
               depth: int = 2,
               completeness: str = "full",
               max_nodes: int = 500) -> dict:
        """Expand from seed node ids to the connected subgraph.

        Returns ``{nodes, edges, stats}``:
        - nodes: [{id, type, content, kind, is_operator, status, confidence}]
        - edges: [{source, type, target}] — BOTH endpoints in the node set;
          deduplicated per (source, type, target) pair (parallel same-type
          edges between the same two nodes are collapsed in the edge list
          — the epistemic count is available via GapsRanker/StateRanker).
        - stats: {node_count, edge_count, depth, seed_count, truncated} —
          depth = hops actually expanded (<= requested depth; 0 when the
          seed resolved to nothing), seed_count = seeds that resolved to
          graph nodes.
        """
        if depth < 1 or depth > 5:
            raise ValueError(f"depth must be 1-5, got {depth}")
        if completeness not in ("core", "full"):
            raise ValueError(
                f"completeness must be 'core' or 'full', got {completeness!r}")
        if max_nodes < 10 or max_nodes > 5000:
            raise ValueError(f"max_nodes must be 10-5000, got {max_nodes}")
        if not seeds:
            return {"nodes": [], "edges": [],
                    "stats": {"node_count": 0, "edge_count": 0, "depth": 0,
                               "seed_count": 0, "truncated": False}}

        rel_pattern = ":IMPL|NAND" if completeness == "core" else ""
        # Seeds are part of the subgraph — never dropped from the node set.
        nodes: dict[str, dict] = {sid: {"id": sid} for sid in seeds if sid}
        edges: dict[tuple[str, str, str], dict] = {}
        frontier: list[str] = [s for s in seeds if s]
        truncated = False
        reached = 0  # hops actually expanded (a 1-node graph reaches 1)

        for _hop in range(depth):
            if not frontier:
                break
            reached += 1
            next_frontier: list[str] = []
            # Batch-fetch neighbors (both directions) + node payloads.
            neighbor_ids = self._neighbors(frontier, rel_pattern, edges)
            for nid in neighbor_ids:
                if nid in nodes:
                    continue
                if len(nodes) >= max_nodes:
                    truncated = True
                    break
                nodes[nid] = {"id": nid}
                next_frontier.append(nid)
            if truncated:
                break
            frontier = next_frontier

        # Node payloads (single batch query for display + metadata).
        self._enrich(nodes)
        # Drop seeds that did not resolve to a graph node (dangling id).
        resolved_seeds = [sid for sid in seeds if sid in nodes]
        for nid in [nid for nid, n in nodes.items() if "type" not in n]:
            del nodes[nid]
        resolved_seeds = [sid for sid in resolved_seeds if sid in nodes]
        # Keep only edges whose endpoints are both in the final node set
        # (a capped expansion may have dangling edges to excluded nodes).
        node_ids = set(nodes)
        kept = [
            e for e in edges.values()
            if e["source"] in node_ids and e["target"] in node_ids
        ]
        kept.sort(key=lambda e: (e["source"], e["type"], e["target"]))
        return {
            "nodes": list(nodes.values()),
            "edges": kept,
            "stats": {
                "node_count": len(nodes),
                "edge_count": len(kept),
                "depth": reached,
                "seed_count": len(resolved_seeds),
                "truncated": truncated,
            },
        }

    # ── Expansion internals ───────────────────────────────────────────

    def _neighbors(self, frontier: list[str], rel_pattern: str,
                   edges: dict[tuple[str, str, str], dict]) -> list[str]:
        """One BFS hop: all neighbors of the frontier via (optionally
        restricted) relationship types, recording edges as we go.

        ``rel_pattern`` is the edge-type pattern inside [ ] — empty string
        for all types, ":IMPL|NAND" for the epistemic core."""
        edge_decl = f"[r{rel_pattern}]"
        ids: list[str] = []
        # out: edges FROM frontier nodes (n)-[r]->(m) → record n→m, neighbor m.
        rows = self.projection.g.query(
            f"MATCH (n) WHERE n.id IN $frontier "
            "WITH n "
            f"MATCH (n)-{edge_decl}->(m) "
            f"WHERE {_SUBNODE_LABEL_WHERE} RETURN n.id, type(r), m.id",
            params={"frontier": frontier},
        ).result_set
        for src_id, rel, tgt_id in rows:
            edges.setdefault((src_id, rel, tgt_id),
                             {"source": src_id, "type": rel, "target": tgt_id})
            ids.append(tgt_id)
        # in: edges INTO frontier nodes (m)-[r]->(n) → record m→n, neighbor m.
        rows = self.projection.g.query(
            f"MATCH (n) WHERE n.id IN $frontier "
            "WITH n "
            f"MATCH (m)-{edge_decl}->(n) "
            f"WHERE {_SUBNODE_LABEL_WHERE} RETURN m.id, type(r), n.id",
            params={"frontier": frontier},
        ).result_set
        for src_id, rel, tgt_id in rows:
            edges.setdefault((src_id, rel, tgt_id),
                             {"source": src_id, "type": rel, "target": tgt_id})
            ids.append(src_id)
        return ids

    def _enrich(self, nodes: dict[str, dict]) -> None:
        """Fill node metadata (type label, display content, kind, status,
        confidence) in one batch query."""
        if not nodes:
            return
        rows = self.projection.g.query(
            "MATCH (n) WHERE n.id IN $ids "
            "RETURN n.id, labels(n)[0] AS label, "
            "  coalesce(n.content, n.name, n.title, n.url, '') AS display, "
            "  coalesce(n.pointKind, n.objectKind, n.subjectKind, "
            "           n.eventKind, n.documentKind, n.sourceKind, '') AS kind, "
            "  coalesce(n.is_operator, false) AS is_operator, "
            # Raw, NOT coalesced: `status_as_reported` below needs the
            # ABSENT/stored distinction (#9974 R1 — `coalesce(n.status, '')`
            # collapses an absent status into a STORED empty one).
            "  n.status AS status, "
            "  coalesce(n.outdated, false) AS outdated, "
            f"  {ep_measured_cypher('n')} AS measured, "
            # #11702: this display read coalesced to 0.5 too — the SECOND path
            # §6.3 names. A Point with no persisted belief now renders
            # ``confidence: null`` beside ``ep_state: "absent"``, so a reader
            # can tell it from a measured symmetric coin flip (which really is
            # 0.5). Non-Points keep the existing null: their belief is not this
            # surface's to report.
            "  CASE WHEN labels(n)[0] = 'Point' THEN "
            f"    CASE WHEN {ep_has_belief_cypher('n')} THEN "
            # #11702 cycle 17: NO local presence test here. This arm used to
            # spell its own (`coalesce(alpha,0.0) + coalesce(beta,0.0) > 0`),
            # and on a NUMERIC-STRING pair FalkorDB CONCATENATES the sum
            # (`'0.7' + '0.3'` is `'0.70.3'`), which compares to 0 as NULL — so
            # the arm was never taken and `recall_subgraph` served
            # `confidence: null` beside `ep_state: "measured"` for a claim
            # every other surface reports at 0.7. The coerced mirror plus the
            # shared mean needs no second rule: `belief_mean_cypher` returns
            # null itself when the sum is degenerate, and
            # `ep_has_belief_cypher` above has already decided presence.
            "      coalesce(" + belief_mirror_cypher("n.confidence") + ", "
            "  " + belief_mean_cypher(
                "coalesce(n.posterior_alpha, n.ep_alpha)",
                "coalesce(n.posterior_beta, n.ep_beta)") + ") "
            "    ELSE null END "
            "  ELSE null END AS confidence, "
            f"  CASE WHEN labels(n)[0] = 'Point' THEN {ep_state_cypher('n')} "
            "  ELSE null END AS ep_state, "
            # #14796: the POSITION axis (10 = `isClosed`, 11 = `pipelineSlot`),
            # appended so the #2490 fold below can hand `is_terminal_status`
            # every input it takes — this was the FIFTH read surface still
            # answering from the lifecycle word alone.
            "  coalesce(n.isClosed, false), n.pipelineSlot",
            params={"ids": list(nodes)},
        ).result_set
        for (nid, label, display, kind, is_op, status, outdated,
             measured_raw, confidence, state, is_closed,
             pipeline_slot) in rows:
            node = nodes.get(nid)
            if node is None:
                continue
            node["type"] = (label or "").lower()
            node["content"] = display or ""
            if kind:
                node["kind"] = kind
            if is_op:
                node["is_operator"] = True
            # #9974 R1: this is the FIFTH read surface — `SUBNODE_LABELS`
            # includes Object/Subject, whose birth status is now derived-or-
            # absent, so an absent status must render LIVE (the shared
            # declaration, with the `:Event`/`:Source` carve-out keeping `""`)
            # rather than dropping the key. `if status:` used to drop it, so a
            # status-less Object appeared with no `status` where it carried
            # `"live"` before.
            reported = status_as_reported(status, label=label)
            if reported:
                node["status"] = reported
            if state:
                # #11702: the state NAME travels with the value, so
                # ``confidence: null`` is self-describing rather than a
                # missing key a reader has to interpret. The #2490 terminal
                # fold is applied HERE because `ep_state_cypher` cannot see
                # terminal-ness — without it a superseded claim (whose
                # posterior is the decayed 0.5/1.0/1.0 that `live.VACUITY_BELIEF`
                # stamps on every terminalising write) reported `measured` on
                # this surface while the `ep` block, graph_ranking,
                # recall_ranking and gaps_ranking all said `baseline` for the
                # same claim. Same resolver, same answer, everywhere.
                node["ep_state"] = ep_state_resolve(
                    state,
                    measured=bool(measured_raw) and not is_terminal_status(
                        status or "", bool(outdated),
                        # #14796: the position axis, from the same row — an
                        # `isClosed` record (or one parked in a `terminal`
                        # slot) is not a measurement either.
                        is_closed=is_closed,
                        stage_slot=pipeline_slot))
                node["confidence"] = (None if confidence is None
                                      else round(float(confidence), 6))


def _similarity_of(result: dict) -> float:
    """Extract the similarity signal from a result dict.

    Preference: scores.rrf (hybrid engine) → similarity (legacy alias) →
    confidence (suggest_entry_points shape). Defaults to 0.0 when absent.
    """
    scores = result.get("scores")
    if isinstance(scores, dict):
        rrf = scores.get("rrf")
        if isinstance(rrf, (int, float)):
            return float(rrf)
    for key in ("similarity", "confidence"):
        val = result.get(key)
        if isinstance(val, (int, float)):
            return float(val)
    return 0.0
