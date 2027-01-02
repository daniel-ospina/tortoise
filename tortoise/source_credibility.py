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
  - SOURCE_KIND_DEFAULTS: T0-T4 identity + explicit None for legacy kinds —
    legacy type strings (github_issue, github_pr, slack_message, linear_card,
    linear_cycle, document) stay NEUTRAL until explicitly registered via
    register_source_kind_default(). Per owner decision AD-4 (2026-12-27,
    Tortoise 1a2b53767fc-48842326cafb) the operational meeting-capture kinds
    carry differentiated baselines: meeting_transcript T2, meeting_minutes T3,
    meeting_summary T4. `agentSession` stays NEUTRAL (its carrier/originator
    weight is handled by session_support_pc, never a tier).
  - Copy-aware evidence dependence (AD-3, INTEGRATION-ARCHITECTURE.md §6.1):
    build_evidence_clusters() groups structurally linked copies into ONE
    effective evidence cluster without inventing probabilistic copy weights;
    suspected_derivative_overlaps() discloses unproven overlap candidates
    (same speaker + narrow window + high text overlap, no structural link)
    instead of silently collapsing them.
  - source_dissent(): per-Source resolved-contradiction counters + calibration
    readiness (Brier/ECE, #12072). Dissent is a source-level INSPECTION metric
    and is never folded back into aggregate_prior() (contradiction stays EP's
    factor domain — #6151).

Ontology alignment: reliability is DERIVED at query time (v3.1 §2/§11 — derived,
not stored; evaluations are Points with EP confidence). Decay is the §10-compliant
light recency modulation (0.95^years default, T0 exempt, never auto-deprecates);
per-field / per-sourceType decay curves are explicitly deferred (issue open question
answered: deferred — see docs/plans/2026-08-07-source-credibility.md).

This module is pure (no graph I/O) — the SDK adapter in sdk.py owns the queries.

Note: Tortoise's epistemic layer and Expectation Propagation (EP) mechanism
are patent pending (patent application filed).
"""
from __future__ import annotations

import logging
import math
import os
import re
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

# ── Author-as-source weight (#16525, ONTOLOGY v3.47 §5) ──────────────────────
# Every unsourced claim, entity, decision part, and relevance modifier starts
# at neutral 50% (Beta(1,1)); an authored credibility word is validated and
# stored as a label, never inflating an unsourced prior above 50%. Real :Source
# nodes supply T0–T4 priors through TIER_PRIORS.
AUTHOR_ASSERTION_WEAK_PC: float = 0.0  # neutral unsourced default (v3.47 §5, #16525)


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
    # #18082: Notion connector kinds — registered explicitly neutral (connector
    # Source materialization never alters EP inheritance).
    "notion_page": None,
    "notion_database_entry": None,
    # #18052: Trello card mirror — neutral like the other connector kinds.
    "trello_card": None,
    # Operational meeting-capture kinds (#2726; AD-4 owner decision
    # 1a2b53767fc-48842326cafb, 2026-12-27): differentiated T0-T4 baselines for
    # messy-prose admission. Raw first-hand transcript outranks mediated
    # minutes, which outranks a downstream classifier/index summary.
    # `agentSession` STAYS NEUTRAL (its weight is session_support_pc's
    # originator/carrier rule, never a tier); `document` and the connector /
    # analytic / website kinds keep their separately recorded neutral defaults.
    "agentSession": None,
    "meeting_transcript": "T2",
    "meeting_minutes": "T3",
    "meeting_summary": "T4",
    # #16575: provider-neutral analytic-feed snapshot carrier. Machine-read
    # operational feeds inherit no credibility tier from their carrier (neutral
    # `None`); provider-specific kinds are registered dynamically via
    # `register_analytic_provider(..., source_kinds=...)`.
    "analytic_snapshot": None,
    # #16989: a public website page fetched by the onboarding seed. Neutral like
    # `document` — the page's own Source is the provenance carrier, not a tier.
    "website": None,
    # #18051: a Google Drive document ingested by the Drive connector. Neutral
    # like `document` — the file's own Source is the provenance carrier.
    "google_drive_document": None,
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
    2026-10-12). Source-level dissent IS NOW POPULATED as a per-:Source
    inspection metric by ``source_dissent()`` (resolved contradictions →
    support/dissent counters + Brier/ECE calibration readiness, #12072), but it
    is deliberately NOT supplied to ``extra_support_pc``: folding a NAND edge
    into this prior double-counts EP's own factor (``phi_nand``) — the rejected
    alternative recorded at ``docs/scoping-398-source-credibility.md``. The
    difference SHAPE remains available for a caller that has a real source-level
    signal, but no shipped caller supplies one, so ``net == total_pc +
    extra_support_pc >= 0`` today.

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

    # Supporters aggregate into one positive side. The difference shape stays
    # available for a real source-level signal, but source_dissent() is an
    # inspection metric and is never folded in here (double-counts phi_nand).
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


# ── Copy-aware evidence dependence (AD-3, §6.1) ─────────────────────────────
#
# `INTEGRATION-ARCHITECTURE.md §6.1` forbids inferring dependence from semantic
# similarity alone and forbids inventing probabilistic copy weights in EP. The
# model here is therefore DETERMINISTIC and STRUCTURAL only:
#
#   * build_evidence_clusters collapses sources linked by an EXPLICIT structural
#     provenance signal (same S0a identity, originEventId, originSourceUrl,
#     an email Message-ID preserved by a forwarded copy, exact verbatim span
#     hash, or a Source->Source wasDerivedFrom edge) into ONE effective evidence
#     cluster. Every citation remains attached and visible. Email In-Reply-To /
#     References headers and Source->Source `references` delivery edges are
#     lineage metadata, NOT copy identity on their own (§6.1 keeps independent
#     replies/documents separate).
#   * suspected_derivative_overlaps DISCLOSES unproven candidates (same speaker
#     + narrow time window + high text overlap, no structural link) with an
#     explicit badge. It never collapses or re-weights them — §6.1's "disclose
#     the uncertainty pending vet/adjudication".
#   * source_dissent derives per-Source resolved-contradiction counters and
#     calibration readiness (#12072). It is an INSPECTION metric and is never
#     passed to aggregate_prior (contradiction stays EP's factor domain, #6151).

DERIVATIVE_DISCLOSURE_BADGE: str = "possibly derivative — 1 likely origin"
DERIVATIVE_MAX_WINDOW_HOURS: float = 24.0
DERIVATIVE_MIN_OVERLAP: float = 0.8
#: Default calibration-readiness sample floor. Overridable via
#: TORTOISE_SOURCE_CALIBRATION_MIN_SAMPLES — a POLICY choice, not a
#: correctness constant (#12072), so tests pin the procedure/override, not 10.
SOURCE_CALIBRATION_MIN_SAMPLES: int = 10


def _calibration_min_samples_default() -> int:
    raw = os.environ.get("TORTOISE_SOURCE_CALIBRATION_MIN_SAMPLES", "")
    try:
        value = int(raw)
        if value >= 1:
            return value
    except (TypeError, ValueError):
        pass
    return SOURCE_CALIBRATION_MIN_SAMPLES


def _normalize_identity(value) -> str:
    """Normalize one structural identity value the way S0a normalizes a URL."""
    from tortoise.source_identity import normalize_source_url

    text = str(value or "").strip()
    if not text:
        return ""
    return normalize_source_url(text)


def _normalize_message_id(value) -> str:
    """Normalize an email Message-ID: strip whitespace and angle brackets, fold case."""
    if value is None or isinstance(value, bool):
        return ""
    return str(value).strip().strip("<>").strip().casefold()


def _email_reference_list(value) -> list[str]:
    """Coerce an email References value (list or whitespace/comma string) to ids."""
    if value is None or isinstance(value, bool):
        return []
    if isinstance(value, str):
        raw: list = value.replace(",", " ").split()
    elif isinstance(value, (list, tuple, set)):
        raw = list(value)
    else:
        raw = [value]
    out: list[str] = []
    for item in raw:
        mid = _normalize_message_id(item)
        if mid and mid not in out:
            out.append(mid)
    return out


def _text_tokens(value) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", str(value or "").casefold()))


def _text_overlap(left, right) -> float:
    """Token-set Jaccard overlap in [0, 1] (0.0 when either side is empty)."""
    a, b = _text_tokens(left), _text_tokens(right)
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def build_evidence_clusters(
    records: Iterable[dict],
    *,
    links: Iterable = (),
) -> list[dict]:
    """Group structurally linked source records into effective evidence clusters.

    Each record is a mapping with (all optional except ``url`` unless a unique
    identity is supplied by the caller):

      url, canonical_url, tier, source_date, ingested_at, factor,
      origin_event_id, origin_source_url, message_id, in_reply_to,
      email_references, span_hashes, derivation_component, speaker, text,
      source_kind

    ``links`` are explicit Source->Source structural edges expressed as
    ``(url_a, url_b)`` or ``(url_a, url_b, reason)``; both endpoints must be
    records in ``records`` to join clusters.

    Structural keys (union-find — transitive, deterministic, NO learned
    weights): same S0a identity; same ``origin_event_id``; same
    ``origin_source_url`` (and a copy's origin URL equals the origin source's
    own URL); the same email Message-ID (a forwarded copy preserving the
    original Message-ID); a shared exact verbatim span hash (#2684); a directed
    Source→Source ``wasDerivedFrom`` link (the caller resolves bridge nodes one
    hop beyond the cited set). Email ``In-Reply-To`` / ``References`` headers
    and Source→Source ``references`` delivery edges are retained as lineage
    metadata but do NOT assert copy identity by themselves: two independent
    replies to (or referencing) one root, or two documents cited by one shared
    session, are separate testimony (§6.1) — they collapse only when an
    explicit copy signal (same Message-ID, span hash, origin, or derivation
    edge) joins them. A source with no identity receives a unique per-row key
    so unknown-identity sources stay distinct.

    Each returned cluster keeps the STRONGEST member (strongest tier, highest
    factor, newest effective clock) and preserves EVERY member citation in
    ``members``. That merge is order-independent by construction.
    """
    recs = [dict(r) for r in records]
    # Deterministic order: ties resolve on url, so row ordering cannot change
    # which representative is chosen.
    order = sorted(range(len(recs)), key=lambda i: str(recs[i].get("url") or f"\x00{ i}"))
    recs = [recs[i] for i in order]
    n = len(recs)
    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    edges: list[tuple[int, int, str]] = []
    key_owner: dict[tuple, int] = {}

    def register(key: tuple, idx: int, reason: str) -> None:
        if key in key_owner:
            prev = key_owner[key]
            if prev != idx:
                union(prev, idx)
                edges.append((prev, idx, reason))
        else:
            key_owner[key] = idx

    url_to_idx: dict[str, int] = {}
    identity_to_idx: dict[str, int] = {}
    for i, rec in enumerate(recs):
        url = str(rec.get("url") or "")
        if url:
            url_to_idx[url] = i
        ident = rec.get("canonical_url") or rec.get("url")
        norm_ident = _normalize_identity(ident) if ident else ""
        if norm_ident:
            identity_to_idx.setdefault(norm_ident, i)
            register(("identity", norm_ident), i, "same_source_identity")
        else:
            # No identity at all: keep DISTINCT (there is no key to collapse on).
            register(("identity", f"\x00row:{i}"), i, "same_source_identity")

    for i, rec in enumerate(recs):
        origin_src = rec.get("origin_source_url")
        if origin_src:
            norm_origin = _normalize_identity(origin_src)
            if norm_origin:
                register(("identity", norm_origin), i, "origin_source_url")
        origin_evt = rec.get("origin_event_id")
        if origin_evt is not None and str(origin_evt).strip():
            register(("origin_event", str(origin_evt).strip()), i, "origin_event_id")
        own_mid = _normalize_message_id(rec.get("message_id"))
        if own_mid:
            register(("message_id", own_mid), i, "email_message_id")
        span_hashes = rec.get("span_hashes") or ()
        if isinstance(span_hashes, str):
            span_hashes = [span_hashes]
        for h in span_hashes:
            if h:
                register(("span_hash", str(h)), i, "verbatim_span_hash")
        derivation_component = rec.get("derivation_component")
        if derivation_component:
            register(("derivation_component", str(derivation_component)), i,
                     "shared_derivation_origin")

    for link in links:
        if isinstance(link, (tuple, list)):
            if len(link) >= 3:
                a_url, b_url, reason = str(link[0] or ""), str(link[1] or ""), str(link[2] or "")
            elif len(link) == 2:
                a_url, b_url, reason = str(link[0] or ""), str(link[1] or ""), "structural_link"
            else:
                continue
        elif isinstance(link, dict):
            a_url = str(link.get("from") or link.get("a") or "")
            b_url = str(link.get("to") or link.get("b") or "")
            reason = str(link.get("reason") or "structural_link")
        else:
            continue
        ia = url_to_idx.get(a_url)
        if ia is None:
            ia = identity_to_idx.get(_normalize_identity(a_url))
        ib = url_to_idx.get(b_url)
        if ib is None:
            ib = identity_to_idx.get(_normalize_identity(b_url))
        if ia is None or ib is None or ia == ib:
            continue
        union(ia, ib)
        edges.append((ia, ib, reason))

    groups: dict[int, list[int]] = {}
    for i in range(n):
        groups.setdefault(find(i), []).append(i)

    clusters: list[dict] = []
    for root in sorted(groups, key=lambda r: str(recs[groups[r][0]].get("url") or "")):
        idxs = groups[root]
        base = recs[idxs[0]]
        tier = base.get("tier")
        if tier not in _TIER_FORM:
            tier = None
        try:
            factor = float(base.get("factor", 1.0) if base.get("factor") is not None else 1.0)
        except (TypeError, ValueError):
            factor = 1.0
        source_date = base.get("source_date")
        ingested_at = base.get("ingested_at")
        best_clock = _parse_timestamp(source_date) or _parse_timestamp(ingested_at)
        for i in idxs[1:]:
            rec = recs[i]
            cand_tier = rec.get("tier")
            if cand_tier in _TIER_FORM and (
                tier is None or pc_base(cand_tier) > pc_base(tier)
            ):
                tier = cand_tier
            try:
                cand_factor = float(rec.get("factor", 1.0) if rec.get("factor") is not None else 1.0)
            except (TypeError, ValueError):
                cand_factor = 1.0
            if cand_factor > factor:
                factor = cand_factor
            cd, ci = rec.get("source_date"), rec.get("ingested_at")
            cand_clock = _parse_timestamp(cd) or _parse_timestamp(ci)
            if cand_clock is not None and (best_clock is None or cand_clock > best_clock):
                source_date, ingested_at, best_clock = cd, ci, cand_clock
        member_urls = sorted({
            str(recs[i].get("url") or f"row:{i}") for i in idxs
        })
        cluster_set = set(idxs)
        reasons = sorted({
            why for (a, b, why) in edges
            if why and a in cluster_set and b in cluster_set
        })
        clusters.append({
            "url": member_urls[0],
            "members": member_urls,
            "tier": tier,
            "source_date": source_date,
            "ingested_at": ingested_at,
            "factor": factor,
            "link_reasons": reasons,
            "structural": len(member_urls) > 1,
            "records": [recs[i] for i in idxs],
        })
    return clusters


def suspected_derivative_overlaps(
    records: Iterable[dict],
    *,
    clusters: Iterable[dict] | None = None,
    max_window_hours: float = DERIVATIVE_MAX_WINDOW_HOURS,
    min_overlap: float = DERIVATIVE_MIN_OVERLAP,
) -> list[dict]:
    """Disclose statistically-suspicious derivative overlaps WITHOUT collapsing.

    §6.1's conservative rule: when two DISTINCT evidence clusters share the
    same speaker, lie within a narrow time window, and have high text overlap —
    but have NO structural provenance link — the overlap is unproven. Return an
    explicit disclosure badge for each such pair instead of merging them into
    one cluster or silently counting them independent. EP weights are unchanged.

    Each disclosure:
      ``{"badge": "possibly derivative — 1 likely origin", "sources": [...],
         "speaker": ..., "overlap": <jaccard>, "window_seconds": <delta>,
         "likely_origin": <earlier source url>,
         "likely_derivative": <later source url>}``
    """
    recs = [dict(r) for r in records]
    if clusters is None:
        clusters = build_evidence_clusters(recs)
    cluster_of: dict[str, int] = {}
    for ci, cl in enumerate(clusters):
        for member in cl.get("members", ()):
            cluster_of[str(member)] = ci
    # Records without a url cannot be disclosed by citation; give them unique keys.
    for i, rec in enumerate(recs):
        key = str(rec.get("url") or f"\x00row:{i}")
        cluster_of.setdefault(key, 10_000 + i)

    window_s = max(0.0, float(max_window_hours)) * 3600.0
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for i in range(len(recs)):
        for j in range(i + 1, len(recs)):
            a, b = recs[i], recs[j]
            url_a = str(a.get("url") or f"row:{i}")
            url_b = str(b.get("url") or f"row:{j}")
            if cluster_of.get(url_a, -1) == cluster_of.get(url_b, -1):
                continue
            speaker_a = str(a.get("speaker") or "").strip().casefold()
            speaker_b = str(b.get("speaker") or "").strip().casefold()
            if not speaker_a or speaker_a != speaker_b:
                continue
            ts_a = _parse_timestamp(a.get("source_date")) or _parse_timestamp(a.get("ingested_at"))
            ts_b = _parse_timestamp(b.get("source_date")) or _parse_timestamp(b.get("ingested_at"))
            if ts_a is None or ts_b is None:
                continue
            delta_s = abs((ts_a - ts_b).total_seconds())
            if delta_s > window_s:
                continue
            text_a = a.get("text") or a.get("quote") or ""
            text_b = b.get("text") or b.get("quote") or ""
            overlap = _text_overlap(text_a, text_b)
            if overlap < float(min_overlap):
                continue
            pair = tuple(sorted((url_a, url_b)))
            if pair in seen:
                continue
            seen.add(pair)
            if ts_a <= ts_b:
                origin_url, deriv_url = url_a, url_b
            else:
                origin_url, deriv_url = url_b, url_a
            out.append({
                "badge": DERIVATIVE_DISCLOSURE_BADGE,
                "sources": list(pair),
                "speaker": speaker_a,
                "overlap": round(overlap, 4),
                "window_seconds": round(delta_s, 3),
                "likely_origin": origin_url,
                "likely_derivative": deriv_url,
            })
    out.sort(key=lambda d: (d["sources"], d["speaker"]))
    return out


def source_dissent(
    events: Iterable[dict],
    *,
    min_samples: int | None = None,
) -> dict:
    """Aggregate resolved-contradiction outcomes for one :Source (#12072).

    ``events`` each carry:
      * ``outcome``: ``"support"``/``"won"`` (the source's claim prevailed) or
        ``"dissent"``/``"lost"`` (the source's claim was superseded/outdated);
      * ``confidence``: optional predicted confidence in [0, 1] at resolution;
      * optional ``point_id`` / ``counterpart_id`` for inspection.

    Returns support/dissent counters, ``dissent_rate``, and calibration
    readiness — Brier score + binned ECE (10 equal-width bins) over the samples
    with a predicted confidence, plus `calibration_ready` when the sample count
    reaches ``min_samples`` (default: TORTOISE_SOURCE_CALIBRATION_MIN_SAMPLES
    env override, else ``SOURCE_CALIBRATION_MIN_SAMPLES``). The threshold is a
    configurable policy flag, never one pinned as a correctness constant.
    This is INSPECTION data only; it is never folded into ``aggregate_prior``.
    """
    threshold = (
        _calibration_min_samples_default() if min_samples is None
        else int(min_samples)
    )
    support = 0
    dissent = 0
    samples: list[tuple[float, int]] = []
    events_out: list[dict] = []
    for ev in events:
        outcome = str(ev.get("outcome") or "").strip().casefold()
        if outcome in ("support", "won"):
            support += 1
            y = 1
        elif outcome in ("dissent", "lost"):
            dissent += 1
            y = 0
        else:
            continue
        conf_raw = ev.get("confidence")
        conf: float | None
        try:
            conf = float(conf_raw) if conf_raw is not None else None
        except (TypeError, ValueError):
            conf = None
        if conf is not None and (math.isnan(conf) or math.isinf(conf)):
            conf = None
        if conf is not None:
            conf = max(0.0, min(1.0, conf))
            samples.append((conf, y))
        events_out.append({
            "outcome": "support" if y else "dissent",
            "confidence": conf,
            "point_id": ev.get("point_id"),
            "counterpart_id": ev.get("counterpart_id"),
        })
    resolved = support + dissent
    brier: float | None = None
    ece: float | None = None
    if samples:
        brier = sum((c - y) ** 2 for c, y in samples) / len(samples)
        bins: dict[int, list[tuple[float, int]]] = {}
        for c, y in samples:
            bucket = min(int(c * 10.0), 9)
            bins.setdefault(bucket, []).append((c, y))
        total = len(samples)
        ece = 0.0
        for rows in bins.values():
            n_b = len(rows)
            avg_conf = sum(c for c, _y in rows) / n_b
            avg_acc = sum(y for _c, y in rows) / n_b
            ece += (n_b / total) * abs(avg_acc - avg_conf)
    return {
        "support_count": support,
        "dissent_count": dissent,
        "resolved_count": resolved,
        "dissent_rate": (dissent / resolved) if resolved else None,
        "calibration": {
            "sample_count": len(samples),
            "brier_score": brier,
            "ece": ece,
        },
        "calibration_ready": len(samples) >= threshold,
        "min_calibration_samples": threshold,
        "events": events_out,
    }
