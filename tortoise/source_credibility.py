"""Source credibility derivation — pure functions for the discrete-tier model.

Canonical home of the validated source credibility model (issue #398, design doc
docs/ep-source-credibility-experiment.md):

  - TIER_PRIORS: credibilityTier T0-T4 → Beta(alpha, beta) priors.
  - pc_base(tier) := alpha - 1  (excess over neutral Beta(1,1) — "pseudo-count").
  - aggregate_prior: log-scale multi-source aggregation (anti-Sybil):
        pc_t = log2(N_t + 1) * decay_t * (sum_i base_pc(tier_i) * factor_i) / N_t
    where decay_t keys on the TIER's MOST-RECENT source (T0 exempt). N=1 degenerates
    to base_pc * decay (matches the pre-existing #122 recency modulation formula
    alpha' = 1 + (alpha - 1) * decay — test_event_provenance exactness preserved).
  - assessment_factor: per-source reliability modulation from agent assessments,
    k=1.0, clamped [0.1, 2.0]. Formula: 1 + k * sum_a (rep_a - 0.5) * (score_a - 0.5).
  - resolve_tier: precedence explicit credibilityTier > sourceKind tier-form > registry > None.
  - SOURCE_KIND_DEFAULTS: T0-T4 identity + explicit None for ALL legacy kinds —
    legacy type strings (github_issue, github_pr, slack_message, linear_card,
    linear_cycle, document) stay NEUTRAL until explicitly registered via
    register_source_kind_default().

Ontology alignment: reliability is DERIVED at query time (v3.1 §2/§11 — derived,
not stored; evaluations are Points with EP confidence). Decay is the §10-compliant
light recency modulation (0.95^years default, T0 exempt, never auto-deprecates);
per-field / per-sourceType decay curves are explicitly deferred (issue open question
answered: deferred — see docs/plans/2026-08-07-source-credibility.md).

This module is pure (no graph I/O) — the SDK adapter in sdk.py owns the queries.
"""
from __future__ import annotations

import logging
import math
from datetime import datetime, timezone
from typing import Iterable  # noqa: UP035

_log = logging.getLogger(__name__)

# ── Tier model (validated — experiment doc §1.1, test_ep_sources.py TIER_MAP) ──
TIER_PRIORS: dict[str, tuple[float, float]] = {
    "T0": (10.0, 1.0),   # Gold / meta-analysis      mean 0.9091, pc 9.0
    "T1": (5.0, 1.0),    # High / peer-reviewed      mean 0.8333, pc 4.0
    "T2": (3.0, 1.0),    # Medium / expert           mean 0.7500, pc 2.0
    "T3": (2.0, 1.0),    # Low / anecdotal           mean 0.6667, pc 1.0
    "T4": (1.1, 1.0),    # Unverified                mean 0.5238, pc 0.1
}
TIER_ORDER: dict[str, int] = {t: i for i, t in enumerate(["T0", "T1", "T2", "T3", "T4"])}
_TIER_FORM = frozenset(TIER_PRIORS)

# ── Author-as-source weight (#398, owner ruling 2026-10-12) ──────────────────
# An authored, unsourced assertion is ONE evidence body at the WEAKEST
# REGISTERED WEIGHT — the same whoever wrote it. The declared credibility word
# is a validated LABEL: it does not set the claim's strength and it does not
# vary the weight by author. The word is still a source (it enters the same
# aggregate as every other source), but every authored word weighs the same.
#
# ``AUTHOR_ASSERTION_WEAK_PC`` is that one weight. It equals ``pc_base("T4")``
# (the weakest rung of the existing T0-T4 ladder) — a REAL, non-zero body:
# neutral is NOT acceptable, because ``aggregate_prior`` skips non-tier kinds
# and a claim whose only evidence is an assertion would sit permanently at
# alpha=1, beta=1 (ignorance) however well reasoned (#398).
#
# An ``agentSession`` source follows the same value: weak when the session
# ORIGINATES the claim, and ZERO when it merely CARRIES a source already
# attached to the same claim (provenance, not evidence) — detected through the
# existing ``Source -> Source`` ``references`` relation (Ontology §3.4), never a
# new mechanism or relation.
AUTHOR_ASSERTION_WEAK_PC: float = 0.1  # == pc_base("T4"); pinned by test


def author_support_pc(value) -> float | None:
    """The author's declared word as a supporter pseudo-count (#398).

    ``value`` is the ladder word / T0-T4 form / numeric alias the author typed.
    It is VALIDATED here (None for a value outside the ladder, so the caller
    can fail loud) but it does NOT select a weight: every authored assertion is
    one body at ``AUTHOR_ASSERTION_WEAK_PC``, identical for a person and for an
    agent (#398 owner ruling 2026-10-12).
    """
    if canonical_tier(value) is None:
        return None
    return AUTHOR_ASSERTION_WEAK_PC


def session_support_pc(*, carries_attached_source: bool) -> float:
    """An ``agentSession`` source's supporter weight (#398 carrier ruling).

    Weak when the session ORIGINATES the claim; ZERO when it merely CARRIES an
    already-attached source — the session is then provenance, not evidence, and
    must not double-count the body of evidence it delivered (the KNOWN RESIDUAL
    recorded on ``aggregate_prior``).
    """
    return 0.0 if carries_attached_source else AUTHOR_ASSERTION_WEAK_PC


def weak_support_pc(n_bodies: int) -> float:
    """Log-scaled supporter pseudo-count for N weak evidence bodies (#398).

    A single weak body contributes exactly ``AUTHOR_ASSERTION_WEAK_PC``; N
    bodies grow as ``log2(N+1)`` — the SAME anti-Sybil law as a tier, so a flood
    of weak (agent-session / authored-assertion) bodies grows sub-linearly and
    cannot outrank real evidence the way a flat sum would. 1000 weak bodies →
    ``log2(1001) * 0.1 ≈ 0.997``, still below one T3 source (pc 1.0).
    """
    if n_bodies <= 0:
        return 0.0
    return AUTHOR_ASSERTION_WEAK_PC * math.log2(n_bodies + 1.0)

# Legacy credibility aliases → canonical tier (create_point's credibility kwarg
# vocabulary; kept for create_source backward compat, #398).
TIER_ALIASES: dict = {
    "gold": "T0", "T0": "T0", 0: "T0",
    "high": "T1", "T1": "T1", 1: "T1",
    "medium": "T2", "T2": "T2", 2: "T2",
    "low": "T3", "T3": "T3", 3: "T3",
    "unverified": "T4", "T4": "T4", 4: "T4",
}

# Plain-language credibility ladder for HUMAN-AUTHORED points (decision parts,
# direct claims) — the middle rung ``medium`` is the #2199 decide-part default
# prior (Beta(3,1), mean 0.75): "reuse the ladder, do NOT invent a new number"
# (knock-on decision 2, issue #2199). The Beta numbers live in TIER_PRIORS
# only; the words live in TIER_ALIASES only — no parallel map to drift.
CREDIBILITY_LADDER: tuple[str, ...] = (
    "gold", "high", "medium", "low", "unverified",
)


def canonical_tier(value) -> str | None:
    """Map a tier value (T0-T4 or legacy alias gold/high/.../numeric) to canonical T0-T4."""
    return TIER_ALIASES.get(value)


def credibility_prior(value) -> tuple[float, float] | None:
    """Map a point-level credibility value to its Beta(alpha, beta) prior.

    Accepts the plain-language ladder words (gold/high/medium/low/unverified),
    the canonical T0-T4 forms, or the legacy numeric aliases 0-4 — the same
    vocabulary ``canonical_tier`` accepts. Single-sourced: the words resolve
    through TIER_ALIASES and the Beta tuples come from TIER_PRIORS, so a new
    rung can never land with a stale number. Returns None for values outside
    the ladder (callers decide whether to fail loud or default).
    """
    tier = canonical_tier(value)
    if tier is None:
        return None
    return TIER_PRIORS[tier]

# ── Source-kind registry (extensible vocabulary, issue O/I/T 4) ─────────────
# T0-T4 identity + explicit None for ALL legacy/generic kinds. Legacy type
# strings stay NEUTRAL (no inheritance) until registered — never auto-map a type
# to a tier (the forbidden static sourceType→reliability map, graph c=0.447).
SOURCE_KIND_DEFAULTS: dict[str, str | None] = {
    **{tier: tier for tier in _TIER_FORM},
    "document": None,
    "github_issue": None,
    "github_pr": None,      # #388: PR events carry their own kind (was mislabeled github_issue)
    "slack_message": None,
    "linear_card": None,
    "linear_cycle": None,   # #388: cycles are not cards — own kind, still neutral
    # Meeting capture (#2726): raw first-hand `meeting_transcript` vs structured/
    # mediated `meeting_minutes` — both operational captures, so NEUTRAL (None),
    # matching `document` and the connector kinds. The tier question (#398: is a
    # raw transcript first-hand T1 evidence and minutes a mediated T2/T3?) is
    # intentionally left open — registering NEUTRAL changes no EP inheritance
    # and is reversible via register_source_kind_default once decided.
    # These — plus `agentSession` (#909 §4.3 #6) and `meeting_summary` (the
    # index/classifier's classified-meeting sourceKind) — are registered HERE,
    # the canonical registry, NOT in file_indexer's import-time block. A kind
    # registered at another module's import time is visible only after that
    # module is imported, so `extraction.sourceTypes` validation (and
    # commit_schema's vocab) disagreed with itself across processes; owning
    # every operational capture in one registry makes the set deterministic for
    # all consumers. `meeting_summary` remains the kind the file_indexer
    # classifier WRITES; registration ownership is independent of that.
    "agentSession": None,
    "meeting_summary": None,
    "meeting_transcript": None,
    "meeting_minutes": None,
}

# Assessment-factor constants (pinned in scoping resolution C / plan Task 5)
ASSESSMENT_K: float = 1.0
FACTOR_MIN: float = 0.1   # floor preserves >=10% evidence — never inverts the prior
FACTOR_MAX: float = 2.0   # ceiling preserves tier ordering + anti-Sybil


def pc_base(tier: str) -> float:
    """Excess over neutral Beta(1,1): pc := alpha - 1 (pseudo-count)."""
    alpha, _beta = TIER_PRIORS[tier]
    return alpha - 1.0


def mean_from_beta(alpha: float, beta: float) -> float:
    """Mean of Beta(alpha, beta)."""
    return alpha / (alpha + beta)


def register_source_kind_default(kind: str, tier: str | None) -> None:
    """Register (or override) the default tier hint for a source kind.

    The extension point for the extensible sourceType vocabulary. ``None``
    registers a kind as explicitly neutral (no inheritance). Invalid tier values
    raise ValueError so mis-registration fails fast at load/import time.
    """
    if tier is not None and tier not in _TIER_FORM:
        raise ValueError(
            f"Invalid tier {tier!r} — must be one of {sorted(_TIER_FORM)} or None"
        )
    SOURCE_KIND_DEFAULTS[kind] = tier


def resolve_source_tier(source_kind: str | None) -> str | None:
    """Registry lookup: default tier hint for a source kind (None = neutral)."""
    if not source_kind:
        return None
    return SOURCE_KIND_DEFAULTS.get(source_kind)


def resolve_tier(
    credibility_tier: str | None,
    source_kind: str | None = None,
    registry_defaults: dict[str, str | None] | None = None,
    *,
    concept_cache=None,
    kind_concept_id: str | None = None,
) -> str | None:
    """Resolve a source's effective tier.

    Precedence: explicit ``credibilityTier`` (must be a valid T0-T4 form) >
    ``sourceKind`` tier-form (T0-T4) > registry default > SKOS ``ConceptCache``
    ``credibilityTier`` (inherited along ``BROADER`` in ``core:sourceTypes``) >
    None (neutral). Malformed values ("T9", "t1", "T1 ") resolve to None —
    never crash.

    ⛔ ``agentSession`` is NOT resolved here, by design: an agent session is a
    SESSION source whose weight depends on whether it ORIGINATES the claim
    (weak) or merely CARRIES an attached source (zero), never on a tier
    (#398 owner ruling 2026-10-12). Its kind is registered NEUTRAL in
    ``SOURCE_KIND_DEFAULTS``, and the belief path routes it to the carrier
    rule BEFORE calling this function — so an explicit ``credibilityTier``
    cannot promote an agent's own assertion to a strong body (#6151 review
    P3-3). Callers that need a tier for a session must not use this as a
    loophole.
    """
    for candidate in (credibility_tier, source_kind):
        if candidate in _TIER_FORM:
            return candidate
    if source_kind == "agentSession":
        return None
    if source_kind:
        table = registry_defaults if registry_defaults is not None else SOURCE_KIND_DEFAULTS
        hint = table.get(source_kind)
        if hint in _TIER_FORM:
            return hint
    if concept_cache is not None and (kind_concept_id or source_kind):
        cid = kind_concept_id
        if not cid and source_kind:
            from tortoise.skos_kind_resolver import SCHEME_IDS

            scheme_id = SCHEME_IDS["core:sourceTypes"]
            hits = concept_cache.resolve_by_label(source_kind, scheme_id=scheme_id)
            if not hits and ":" not in source_kind:
                hits = concept_cache.resolve_by_label(f"core:{source_kind}", scheme_id=scheme_id)
            if hits:
                cid = hits[0].id
        if cid:
            rec = concept_cache.get_concept(cid)
            if rec is not None and rec.slug != "core:agentSession":
                from tortoise.concept_cache import BehaviorConflictError

                try:
                    eff = concept_cache.effective_behavior(cid)
                except BehaviorConflictError as exc:
                    _log.warning(
                        "source_credibility: concept %r (%s) has conflicting BROADER "
                        "behaviors (%s) — falling back to own behavior only",
                        rec.id, rec.slug, exc,
                    )
                    eff = dict(rec.behavior)
                inherited = eff.get("credibilityTier")
                if inherited in _TIER_FORM:
                    return inherited
    return None


def _parse_timestamp(value: str | None) -> datetime | None:
    """Parse an ISO8601 timestamp. None/malformed → None (no decay)."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)  # naive → UTC (#153)  # noqa: UP017
        return dt
    except (ValueError, TypeError):
        return None


def decay_factor(
    source_date: str | None,
    ingested_at: str | None,
    now: datetime | None = None,
    recency_decay: float = 0.95,
    tier: str | None = None,
) -> float:
    """Recency decay factor in [0, 1] — 1.0 = no decay.

    Keys on ``sourceDate`` (evidence age) else ``ingestedAt`` (arrival — documented
    proxy). T0 sources are exempt (factor 1.0, per ontology §10 "T0 ages
    differently than T4" + #122). Future dates clamp to 1.0; pre-epoch dates clamp
    to 1.0 (max(0, years)); malformed/missing dates → 1.0 (no decay — safe).
    """
    if tier == "T0":
        return 1.0
    ts = _parse_timestamp(source_date) or _parse_timestamp(ingested_at)
    if ts is None:
        return 1.0
    now_ts = (now or datetime.now(timezone.utc)).timestamp()  # noqa: UP017
    years = max(0.0, (now_ts - ts.timestamp()) / (365.25 * 86400.0))
    return float(recency_decay ** years)


def aggregate_prior(
    groups: Iterable[tuple[str, float, float, int]],
    *,
    recency_decay: float = 0.95,
    now: datetime | None = None,
    extra_support_pc: float = 0.0,
) -> tuple[float, float]:
    """Aggregate source evidence into a Beta prior (alpha, beta).

    ``groups``: iterable of (tier, source_date, ingested_at, count_effective) —
    one entry per DISTINCT SOURCE, where count_effective is the edge weight
    (default 1.0; a per-source assessment factor can be folded in by the caller
    as an extra multiplier — see ``assessment_factor``).

    INDEPENDENCE MODEL (stated, #5543). This function ASSUMES its ``groups`` are
    independent observations; it cannot verify that, and it is not the place the
    assumption is created — the CALLER decides what "a distinct source" means
    when it builds ``groups``. The belief path that feeds this prior
    (``TortoiseSDK._apply_source_inheritance``) therefore states its model there:
    **the S0a identity** (`:Source.canonicalUrl`, per ``source_identity.py`` —
    "the registration key is the canonicalised URL"), collapsing per point so one
    document reached through several `:Source` nodes contributes once.

    KNOWN RESIDUAL — a bound, not a claim of completeness. A session `:Source`
    (`session:<id>`) and the documents that session `references` have DIFFERENT
    S0a identities by design, so identity collapse alone cannot merge them. The
    caller now closes the case it can see: `_apply_source_inheritance`'s CARRIER
    RULE treats a session that `references` a source already attached to the
    SAME claim as PROVENANCE (zero weight) — the explicit model of "one evidence
    body" this paragraph used to say was missing (#6151). What is still NOT
    modelled is a session that delivers a source NOT attached to the same claim
    (it is then evidence, not provenance) and a delivery not expressed through
    the `references` relation. Those remain open; do not read the carrier rule
    as having settled every delivery shape.

    Pinned formula (scoping resolution B, plan Task 1):
        pc_t = log2(N_t + 1) * decay_t * (sum_{i in t} base_pc(tier_i) * factor_i) / N_t
    where ``decay_t`` keys on the TIER's MOST-RECENT source (T0 exempt), and
    ``factor_i`` is the caller-provided per-source weight (assessment factor).

    #6151 / #398 DIFFERENCE SHAPE, SUPPORT-ONLY INPUT. The return is the
    subjective-logic pair ``(1 + max(net, 0), 1 + max(-net, 0))`` where
    ``net = support - dissent``. Support is ``total_pc`` (the tier sources)
    plus ``extra_support_pc`` — a non-tier supporter such as an authored
    assertion or an originating ``agentSession`` (#398). An authored assertion
    is ONE body at ``AUTHOR_ASSERTION_WEAK_PC``, the same whoever wrote it (the
    declared word is a validated LABEL, not a strength — owner ruling
    2026-10-12). Dissent is a SOURCE-LEVEL signal (one source contradicting
    another), and **no such signal exists in the data today**: the only
    ``Source -> Source`` relation in Ontology §3.4 is ``references`` (delivery),
    so no caller supplies one and ``net == total_pc + extra_support_pc >= 0`` —
    the positive-only prior. The shape is kept so that adding a dissent signal
    later is a CALLER change, not a second aggregation function.

    ⛔ This function does NOT read a NAND edge, and an EP contradiction is
    NEVER folded in here. Doing so double-counts EP's own factor
    (``phi_nand = exp(-w*ca*cb)``) and is the rejected alternative —
    ``docs/scoping-398-source-credibility.md`` → ``## Rejected Alternatives``:
    "NAND-negative-pc in inheritance (double-counts EP factor): contradiction
    is EP's domain." Contradiction stays EP's domain.

    Properties:
      - N=1 degenerates to base_pc * decay (matches #122 formula → recency tests green)
      - monotone in source addition when added sources are not materially
        lower-weighted than the tier mean (doc S3.1/S6 = uniform-weight addition)
      - anti-Sybil: 1000 x T4 pc ~= 0.997 < 1 x T3 pc = 1.0 (quality beats quantity)
    """
    # Group by tier, tracking most-recent date for decay_t
    from collections import defaultdict
    tier_data: dict[str, list[tuple[float, float]]] = defaultdict(list)  # tier -> [(factor, pc)]
    tier_dates: dict[str, list[datetime]] = defaultdict(list)
    for tier, source_date, ingested_at, factor in groups:
        if tier not in _TIER_FORM:
            continue
        tier_data[tier].append((float(factor), pc_base(tier)))
        ts = _parse_timestamp(source_date) or _parse_timestamp(ingested_at)
        if ts is not None:
            tier_dates[tier].append(ts)

    total_pc = 0.0
    for tier, entries in tier_data.items():
        n = len(entries)
        # decay_t from the tier's MOST-RECENT source date (anti-sybil preserving;
        # adding ancient sources cannot lower a tier's decay)
        most_recent = max(tier_dates[tier]) if tier_dates[tier] else None
        if tier != "T0" and most_recent is not None:
            now_ts = (now or datetime.now(timezone.utc)).timestamp()  # noqa: UP017
            years = max(0.0, (now_ts - most_recent.timestamp()) / (365.25 * 86400.0))
            decay_t = float(recency_decay ** years)
        else:
            decay_t = 1.0
        mean_weight = sum(w for w, _pc in entries) / n
        total_pc += math.log2(n + 1.0) * decay_t * mean_weight * pc_base(tier)

    # Supporters aggregate into one positive side; the difference shape is
    # applied so a future source-level dissent input subtracts, but today the
    # SDK supplies no dissent (see the docstring) and ``net`` is the support
    # aggregate alone.
    net = total_pc + float(extra_support_pc)
    return (1.0 + max(net, 0.0), 1.0 + max(-net, 0.0))


def assessment_factor(
    assessments: Iterable[tuple[float, float]],
    *,
    k: float = ASSESSMENT_K,
) -> float:
    """Aggregate reputation-weighted assessments into a pc multiplier.

    ``assessments``: iterable of (assessor_reputation, score) — reputation is
    snapshotted at assessment write time (never live-read at aggregation).

    Formula: 1 + k * sum_a (rep_a - 0.5) * (score_a - 0.5), clamped [0.1, 2.0].
      - rep = 0.5 (zero track record) or score = 0.5 contributes 0 (neutral)
      - k = 1.0: single assessor swing is +-0.25; clamps need ~4 assessors
      - NaN / +/-inf inputs → 1.0 (defense-in-depth)
    """
    total = 0.0
    for rep, score in assessments:
        try:
            term = (float(rep) - 0.5) * (float(score) - 0.5)
        except (TypeError, ValueError):
            continue
        if math.isnan(term) or math.isinf(term):
            continue
        total += term
    factor = 1.0 + k * total
    return max(FACTOR_MIN, min(FACTOR_MAX, factor))


def derive_reliability(
    *,
    tier: str | None,
    source_date: str | None,
    ingested_at: str | None,
    recency_decay: float = 0.95,
    now: datetime | None = None,
    assessments: Iterable[tuple[float, float]] | None = None,
) -> tuple[float | None, dict]:
    """Derive a source's reliability (0-1) + component breakdown.

    Tiered: mean of the modulated prior — reliability = mean_from_beta(1 + pc_eff, 1)
    where pc_eff = pc_base(tier) * decay * factor. This is the SAME number the EP
    inheritance adapter uses as the source's base weight (consistency invariant).

    Untiered + no assessments: None (reason 'untiered').
    Untiered + assessments: reputation-weighted mean of scores (display-only —
    untiered sources never feed EP).

    Returns (reliability, components_dict). Never blends means in probability
    space for the EP-facing value.
    """
    components: dict = {
        "tier": tier,
        "decay": 1.0,
        "factor": 1.0,
        "pc_eff": 0.0,
        "assessment_count": 0,
        "assessment_weighted_mean": None,
        "reason": None,
    }
    assessments = list(assessments or [])
    if tier in _TIER_FORM:
        decay = decay_factor(source_date, ingested_at, now, recency_decay, tier=tier)
        factor = assessment_factor(assessments)
        pc = pc_base(tier) * decay * factor
        alpha, beta = 1.0 + pc, 1.0
        components.update({
            "decay": decay,
            "factor": factor,
            "pc_eff": pc,
            "assessment_count": len(assessments),
        })
        return mean_from_beta(alpha, beta), components
    # Untiered
    if assessments:
        rep_sum = sum(rep for rep, _score in assessments)
        weighted = sum(rep * score for rep, score in assessments) / rep_sum if rep_sum else 0.0
        components.update({
            "assessment_count": len(assessments),
            "assessment_weighted_mean": weighted,
            "reason": "untiered; assessment-only",
        })
        return max(0.0, min(1.0, weighted)), components
    components["reason"] = "untiered"
    return None, components
