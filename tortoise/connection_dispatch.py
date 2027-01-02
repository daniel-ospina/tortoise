"""Type-dispatched connection search (``#14910`` stage 3) — each connection type
gets its OWN search, because the search that finds a parent is not the search
that finds an alternative.

**The measured defect this stage fixes.** ``#14691`` T6 / ``#14911``'s layered
eval measured three failures on the write path, and none of them is a retrieval
quality problem:

* **membership collapsed to ``related``** — one undifferentiated edge vocabulary,
  so *"X belongs to Y"*, *"X is a member of Y"* and *"X mentions Y"* all landed as
  the same word;
* **team → role absent** — a declared relation the path never asked about;
* **NAND never found** — a contradiction stated in plain text was never an edge,
  because nothing generated *competing answers to one question* as a candidate
  set. The eval's own numbers: NAND recall under a similarity baseline at
  τ = 0.80 catches **nothing** (``#14911`` §"What the mechanism does do");
* **hasPart found only same-sentence; cross-sentence/paragraph stored the arrow
  BACKWARDS** (``salience decay → Tortoise``) — orientation-agnostic recall 1.000,
  directional recall 0.000. "Found reversed" is a different defect from "missing"
  and it is what a dispatch that ignores the DECLARATION produces.

**The five searches, and what each one is allowed to offer.**

======================  =====================================================
type                    candidate search / constraint / decision
======================  =====================================================
``part_of``             structural + **document-context** parent identification;
                        only CONTAINER kinds the pack declares
                        (:func:`containment_declarations`); closed choice over
                        candidates + ``none``
``declared``            kind-constrained candidates (only entities whose kind is
                        a declared range of a predicate whose domain is the
                        subject's kind); **domain/range from the declaration**;
                        closed choice over the **declared predicates** + ``none``
``mitigation``          **edge-level** search over operators — the operator's own
                        endpoints are the candidate; ``mitigated_by`` + a
                        **strength** chosen from a declared band
``impl``                same-subject + similarity, same topic; entailment check
``nand``                **question-scoped**: same subject, competing answers;
                        NLI triage over :data:`TRIAGE_LABELS`
                        (contradiction, replacement, entailment, neutral)
======================  =====================================================

**Three properties are load-bearing and each one is a recorded decision:**

1. **⛔ No free-text predicate, ever.** Every predicate this module can emit is a
   key of :func:`relation_guards.declared_relation_pairs` — the packs' own
   declared vocabulary — and it must additionally be *admissible for the two
   endpoint kinds* per that declaration. The emitted spelling is the DECLARED
   one (:func:`relation_guards.canonical_predicate`), never the model's. This is
   the correction of the ``related`` collapse: a closed choice over a declared
   set **cannot** answer a word the packs do not declare.
2. **⛔ NAND is never a cosine threshold.** It is a decision over a
   **question-scoped** candidate set, and the two DETERMINISTIC guards decide only
   what is decidable without language understanding: (a) **exact ordered identity**
   — the two statements are the same statement once case, whitespace and
   punctuation are folded and every meaning-bearing symbol is kept IN PLACE, in
   the same ORDER (:func:`_ordered_identity`), which is
   an entailment and costs no call; and (b) **the arithmetic leg** — a declared
   incompatibility that makes both impossible together
   (:mod:`constraint_incompatibility`, ``#14924``). Everything else — including two
   assertions that merely DIFFER, however strongly one side is worded — is
   inconclusive and goes to the unified four-way question (:data:`TRIAGE_LABELS`),
   then to ``held`` (:func:`triage_pairs`, :func:`_triage_one`). ⛔ There is NO
   negation-cue arm in this path: :func:`_localised_refutation` is reached only
   from the public :func:`stated_opposition` door, never from triage — a token
   comparison cannot tell *"a different statement"* from *"a competing one"*, and the
   measured cost of pretending otherwise was 27 of 30 legitimate real-captured
   contradictions lost (#14911 audit). The cosine number is computed
   and REPORTED beside every pair (:data:`BASELINE_COSINE_TAU`) so the eval's
   ``T-nand`` tier can compare the two mechanisms; it is never an input to the
   verdict.
3. **⛔ Decisions stay Events; ``option``/``criterion``/``evidence`` stay not
   kinds.** Nothing here mints a kind. The NAND scope is derived from the points
   and entities the capture already produced, and the output rides the EXISTING
   write vocabulary — a relation row (``src``/``dst``/``predicate``/
   ``semantics``) or an operator row (``src``/``dst``/``op_type``), the same
   shapes S5 emits (``#10999``) and ``relation_write.plan_relation_edges``
   consumes. No second write path is created, so nothing here can reach the graph
   by a door the guards do not already grade.

**The decision ladder is ``#14398``'s, and for the FOUR-WAY NLI question the
stage-1 rung it reuses is the ``#15834`` one — not ``classify_tail``.** The two
deterministic guards settle only the PROVABLE minority — a restatement (exact ordered
identity) and an incompatibility the numbers prove (the arithmetic leg); everything else
is ambiguous and asks a **closed ``choice``** through the existing seam
(:func:`batch_normalise.closed_choice`): the four-way question runs
``s2_decision_seam.dispatch_decider`` → ``nli_choose`` (1-shot, NLI relation criteria),
while the non-NLI shapes (``part_of``, ``declared``, ``impl``) still reach
``s2_decision_seam.classify_tail``. ⛔ Asking ``classify_tail`` the four-way question is
the wrong-question defect this seam exists to close: it measured 0/11 replacements and
32/55 false alarms (``#15834``). Every graph-mutating label (``contradiction`` /
``replacement``) is Stage-2-confirmed or held before it writes (``#14198``); no
self-consistent answer escalates to the caller's ``escalate`` callable (the
LLM rung); still nothing → the decision is ``held`` and REPORTED, never guessed.
Every decision carries ``band`` and ``rung`` so "which decisions need the LLM"
is a record, not an opinion (``#14911``'s per-decision reliability row).

⛔ **Contradiction checks this module is written against** (``#14910``):
``dream.py`` stays EP recompute (nothing here consolidates); no MCP/SDK surface
grows (the module is pure planning, called from the private extractor); the
record stays the truth (§2.0) — this module only *proposes* edges for the
existing writer to plan, drop and receipt; and nothing here writes to a graph.
"""
from __future__ import annotations

import json
import logging
import math
import re
import unicodedata
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from .relation_guards import (
    REVERSED_PAIR,
    _declared_endpoint_locals,
    _skos_broader_ancestors,
    canonical_predicate,
    declared_relation_pairs,
    relation_pair_verdict,
)

logger = logging.getLogger(__name__)

__all__ = [
    "BASELINE_COSINE_TAU",
    "CONTAINER_FIRST",
    "CONTAINMENT_DIRECTION",
    "CONTAINMENT_POSSESSIVE_CUES",
    "DECISION_TYPES",
    "FAMILY_DECLARED",
    "FAMILY_IMPL",
    "FAMILY_MITIGATION",
    "FAMILY_NAND",
    "FAMILY_PART_OF",
    "MAX_STORE_PARENTS",
    "NEGATION_CUES",
    "NLI_CONTRADICTION",
    "NLI_ENTAILMENT",
    "NLI_LABELS",
    "NLI_NEUTRAL",
    "NONE",
    "NON_REFUTING_COLLOCATIONS",
    "PART_FIRST",
    "REFUTATION_CUES",
    "STRENGTH_BANDS",
    "TRIAGE_LABELS",
    "admissible_predicates",
    "batch_entities",
    "containment_declarations",
    "containment_proposal_grounding",
    "dispatch_connections",
    "part_of_candidates",
    "stated_opposition",
    "triage_pairs",
]

# ── the declared vocabulary ────────────────────────────────────────────────

#: The five decision types. Each is a separate search AND a separate row in the
#: per-type confidence report (:func:`dispatch_connections`' ``stats["bands"]``),
#: because "which decisions need the LLM" (``#14911``) is a per-TYPE question —
#: a single accuracy number over all five answers none.
FAMILY_PART_OF = "part_of"
FAMILY_DECLARED = "declared"
FAMILY_MITIGATION = "mitigation"
FAMILY_IMPL = "impl"
FAMILY_NAND = "nand"
DECISION_TYPES: tuple[str, ...] = (
    FAMILY_PART_OF, FAMILY_DECLARED, FAMILY_MITIGATION, FAMILY_IMPL, FAMILY_NAND,
)

#: The closed choice's escape. A choice set is ALWAYS ``[… candidates …] +
#: [NONE]``: a model that can only return an offered member still needs a legal
#: way to say "none of these", and without it the lowest-ranked candidate wins
#: by default — which is how an edge gets invented by arithmetic.
NONE = "none"

#: Which END of a declared containment row is the container. Read off
#: ``docs/ONTOLOGY.md`` §2 (``hasPart`` is composition, container first) and the
#: packs' own ``relations[]`` rows; a predicate absent from this map is NOT a
#: containment predicate as far as this module is concerned, so a pack that
#: invents one contributes no containment candidate rather than a guessed one.
CONTAINER_FIRST = "container_first"
PART_FIRST = "part_first"
CONTAINMENT_DIRECTION: dict[str, str] = {
    "hasPart": CONTAINER_FIRST,        # ONTOLOGY §2 — composition
    "contains": CONTAINER_FIRST,       # product-strategy: product contains feature
    "decomposesInto": CONTAINER_FIRST,  # dev: epic decomposesInto issue
    "partOfSprint": CONTAINER_FIRST,   # pm: sprint → card
    "partOf": PART_FIRST,              # venture: program partOf investment
}

#: NLI's three VERDICT labels — the standard ones the research names, spelled as data.
#:
#: ⛔ **THIS IS NO LONGER THE SET THE MODEL IS OFFERED.** Since `#14198` the triage asks
#: ONE four-way question and that set is :data:`TRIAGE_LABELS`, which spells the state
#: change ``replacement`` (the label the 2-stage judge was validated on) rather than the
#: seam's own ``supersedes``. These three stay exported because they are the VOCABULARY
#: of a verdict — a caller reads them off a record — and :data:`NLI_ENTAILMENT` /
#: :data:`NLI_NEUTRAL` are answers the seam still returns. Nothing here may be offered
#: to a model again without re-measuring, which is why the offered set is a separate,
#: named constant rather than this tuple plus one.
NLI_ENTAILMENT = "entailment"
NLI_CONTRADICTION = "contradiction"
NLI_NEUTRAL = "neutral"
NLI_LABELS: tuple[str, ...] = (NLI_ENTAILMENT, NLI_CONTRADICTION, NLI_NEUTRAL)

#: The verdict the ARITHMETIC leg returns — a contradiction, but one the numbers
#: decided rather than a model, and one that must NAME the constraint that makes it
#: true (#14924): *"a correct constraint-derived incompatibility must record WHICH
#: constraint"*. ⛔ It is deliberately NOT a member of :data:`TRIAGE_LABELS`: that tuple
#: is the closed set the seam OFFERS a model, and adding a fourth option there would
#: change what every rung may answer. This is a verdict the module can produce, never
#: an answer it asks for.
NLI_CONSTRAINT = "incompatible_under_constraint"

#: The verdicts that may WRITE a NAND — one predicate, one place (#14924 row 5:
#: "abstention must not write"). ``held`` is absent by construction: an inconclusive
#: check writes nothing.
#: ⛔ **THIS IS THE GATE FOR THE VERDICTS THIS MODULE WRITES, AND THE EXTRACTION
#: WRITER IS NOW HELD TO IT BY THE CROSS-ARM VETO** (#14978 review round 7, finding 4;
#: `#14983`). `dispatch_connections` skips the extraction arm's ``FAMILY_NAND``
#: decisions, which is true of THAT loop and says nothing about the rest of the tree:
#: `tortoise/extractor_v2.py` writes `op_type == "NAND"` operators of its own, and
#: `tortoise/relation_write.py` carries them as a `_DIRECT_MECHANISM`. `#14928`'s
#: audit records **four** operators on pairs the triage HELD, every one
#: `source: graph_only` — a held pair must never be written by a model-declared verb.
#: :func:`veto_held_operators` is that veto, and `extractor_v2` calls it on the batch's
#: own operator rows before they are emitted (see its warnings for each refusal).
#: ⚠️ The residual is `relation_write`'s DIRECT-edge space, which builds its rows from
#: stated relations rather than from operator rows and so is not covered here.
NAND_WRITING_VERDICTS: frozenset[str] = frozenset({NLI_CONTRADICTION, NLI_CONSTRAINT})

#: A STATE CHANGE, not a contradiction (#14924). "The office is in Lisbon" then "we
#: moved to Porto" does not make the first false — it stops being the CURRENT value.
#: The write for this verdict is a SUPERSESSION (CORRECTS), never a NAND: the owner
#: ruling on the issue is *"logic contradicts, state supersedes"*, and a NAND here
#: would drag the older claim's belief down as if it had been wrong.
NLI_SUPERSEDE = "supersedes"

#: The COSINE BASELINE's threshold — reported, never decisive.
#:
#: ``#14911``'s ``T-nand`` tier exists to compare the two mechanisms, and the
#: research is unambiguous that similarity cannot separate *"X is"* from *"X is
#: not"*. This constant is the τ the baseline is scored at (the value the eval
#: pre-registered); :func:`triage_pairs` computes the baseline number per pair
#: and reports ``baseline_would_flag`` beside its own verdict, so "NLI beat
#: cosine" is a measurement on the same pairs rather than a claim.
#: ⛔ It is NEVER read by the verdict path — see :func:`_triage_one`.
BASELINE_COSINE_TAU = 0.80

#: Words that are NOT part of a claim's ANSWER — discourse connectives that
#: introduce or link an assertion without being its content. Removed from every
#: answer before two assertions are compared, so *"churn because onboarding is
#: slow"* and *"the reason churn happens is slow onboarding"* are ONE answer said
#: two ways (a restatement, which is NOT a contradiction) instead of two
#: different answers.
#:
#: ⛔ Declared, and deliberately tiny. A wide "ignore these" list is how an
#: answer comparison stops being able to see a real disagreement.
ANSWER_FILLER: frozenset[str] = frozenset({
    "because", "reason", "reasons", "so", "therefore", "thus", "hence",
    "since", "that", "which", "caused", "causes", "due",
    # ⛔ ``substance`` is a HEDGE QUALIFIER, not content (#15645 class (ii)): *"unchanged
    # **in substance**"* says HOW unchanged the value is, not what the value is. A hedge
    # is not part of the answer ANYWHERE, which is what makes it this set's business.
    # ⛔ The band's half of that used to be pinned by ``test_a_HEDGE_is_not_part_of_the_answer``,
    # which this change DELETED with the arm it tested: left as a citation it would assert
    # coverage nothing provides. What still reads this set is ``stated_opposition``'s
    # localisation (the write door), and the model now owns the hedge judgement.
    "substance",
})

#: The cues a WEAKENING argument must show — the mitigation search's own set.
#: Kept apart from :data:`REFUTATION_CUES` because they answer different
#: questions: a refutation says *"that is false"* (a NAND), a weakening says
#: *"that is less solid than it sounds"* (a mitigation). ``#14911``'s
#: ``T-mitigation`` text states it as *"weaker than the sentence suggests"*, and
#: the mixed overlap is deliberate — ``only`` / ``excludes`` / ``partial`` are the
#: same evidence-narrowing vocabulary.
WEAKENING_CUES: frozenset[str] = frozenset({
    "weaker", "weakens", "weakened", "weakening", "weak", "less", "caveat",
    "questionable", "partial", "incomplete", "excludes", "excluded",
    "exclusion", "only", "narrow", "narrows", "overstates", "overstated",
    "omits", "omitted", "misleading", "doubt", "roughly", "approximately",
    "solid", "covers",
})

#: The refutation cues a LEXICAL contradiction must show. Declared, closed, and
#: deliberately narrow — this is a cue list, not a semantics: the model rung owns
#: everything the cues miss, and a pair the cues cannot decide is escalated or
#: HELD rather than guessed. ⛔ The CONTRADICTION arm does not read this set: it
#: reads :data:`NEGATION_CUES` below, which removes the two adverbs that hedge
#: manner rather than negate. ``#14911``'s ``T-nand`` text states its reversal with
#: *"was wrong … should not ship"*, and ``#14691``'s corpus restates with *"no
#: longer"* / *"instead"*.
REFUTATION_CUES: frozenset[str] = frozenset({
    "not", "no", "never", "cannot", "cant", "instead", "rather", "wrong",
    "incorrect", "rejected", "reject", "abandoned", "abandon", "refute",
    "refutes", "refuted", "conflict", "conflicts", "contradicts", "supersede",
    "superseded", "supersedes", "nor", "fail", "fails", "failed",
})

#: ⛔ `already` was in the set above and was REMOVED (review finding, verified): it
#: is a TEMPORAL adverb, not a refutation, and at the time the deterministic NAND
#: arm's only other condition was "the two answers differ" — true of almost any two
#: differently-worded sentences. Measured: *"The retry policy already excludes
#: 4xx responses"* vs *"…retries 5xx up to three times"* produced a NAND, and a
#: NAND moves EP. A pair the cues cannot decide is the model rung's, by design.
#: ⛔ That `differ` condition is ITSELF gone (see :func:`_localised_refutation`):
#: the arm now requires the remainders to be EQUAL apart from a one-sided cue, so
#: no cue word can fire it on its own. Read this note as the history of the cue
#: list, not as a description of the rule.
#:
#: ⛔ The CONTRADICTION arm may not use every cue above: ``instead`` and ``rather``
#: are excluded (:data:`NEGATION_CUES`) because they hedge MANNER or state a
#: PREFERENCE, so dropping the hedge leaves one answer with a cue and the arm
#: writes a NAND between two CONSISTENT statements — the ``already`` class again,
#: measured rather than argued (``#14912`` review): *"The latency budget is
#: rather tight"* / *"The latency budget is tight"* and *"We should instead ship
#: the fix on Monday"* / *"We should ship the fix on Monday"* each produced an
#: operator. A cue list is a declaration, not a semantics: an adverb whose removal
#: does not reverse the claim does not belong in a NEGATION test.
#:
#: ⛔ ``no longer`` is NOT a plain ``no``: the two tokens ARE the cue, so a cue
#: consumes its declared partner (:data:`CUE_PARTNERS`) before the answers are
#: compared — otherwise *"the battery is no longer replaceable"* leaves ``longer``
#: behind and the pair reads as two different statements.
#:
#: ⛔ KNOWN REGISTER LIMIT, recorded rather than discovered: a tag question
#: (*"…, is it not?"*) inserts a negation token without negating anything and DOES
#: localise, so it is a false positive this arm admits by construction (measured:
#: one NAND on *"the battery is replaceable"* / *"the battery is replaceable, is
#: it not?"*). Accepted rather than papered over: a register-sensitive matcher is a
#: model's job, the pair is ≥ τ so the baseline flags it too, and the alternative —
#: a cue-position grammar — is a second syntax beside the declared set.
NEGATION_CUES: frozenset[str] = REFUTATION_CUES - {"instead", "rather"}

#: The tokens a cue CONSUMES as part of itself — keyed ``cue -> tokens that follow
#: it``. ``no longer`` is a genuine reversal (``#14691``'s restatement shape) and
#: the cue is the PAIR: *"the battery is no longer replaceable"* must reduce to
#: *"…is replaceable"* once the cue is removed, or the localisation test cannot
#: see it as one answer negated.
CUE_PARTNERS: dict[str, frozenset[str]] = {"no": frozenset({"longer"})}

#: Collocations in which a refutation-cue token is present but does NOT refute.
#: Same discipline and the same measured class as the ``already`` removal above:
#: the word is there, but it does not scope over a disputed proposition, so it
#: must not license a NAND. Read by :func:`_refutation_cues_in`, keyed
#: ``cue -> the token that follows it``.
#:
#: * ``rather than`` — a DISJUNCTION, i.e. a preference, not a refutation.
#:   Measured on ``#14911``'s own ``T-easy`` corpus text: *"renewal conversations
#:   start with the graph **rather than** with a search box"* shares no claim
#:   with the tier's other assertions, yet the bare cue flipped the pair to
#:   ``contradiction`` (cosine 0.48, band ``scope``) and minted a NAND — which
#:   moves EP. The corpus declares **two** contradictions; the run reported 50.
#: * ``not only`` — ADDITIVE ("not only on a keyword search" *adds* a case; it
#:   refutes nothing). Reproduced the same way.
#:
#: ⛔ Deliberately NOT listed: ``no longer`` — it is a genuine reversal and its two
#: tokens are consumed as ONE cue (:data:`CUE_PARTNERS`) instead.
NON_REFUTING_COLLOCATIONS: dict[str, frozenset[str]] = {
    "rather": frozenset({"than"}),
    "not": frozenset({"only"}),
}

STRENGTH_BANDS: dict[str, float] = {
    "inference": 0.5,
    "evidence": 0.3,
    "doubt": 0.1,
}

#: The token classes that make a token a WEAKENING CUE (which strength band a
#: mitigation lands in). Declared sets, same discipline as :data:`REFUTATION_CUES`.
INFERENCE_CUES: frozenset[str] = frozenset({
    "because", "causes", "cause", "implies", "means", "therefore", "thus",
    "so", "since", "causal", "causation", "connection", "link",
    "weaker", "weakens", "undercut", "undercuts", "infers", "inference",
})
EVIDENCE_CUES: frozenset[str] = frozenset({
    "sample", "quarter", "cohort", "excludes", "excluded", "covers", "only",
    "partial", "subset", "period", "window", "range", "measure", "measured",
    "data", "figure", "figures", "source", "survey", "estimate",
})

#: Bounds. A dispatch that offers an unbounded candidate set is not a closed
#: choice, and a batch that pairs every point with every other point is the
#: quadratic the load policy exists to prevent (``docs/ops/load-policy.md``).
MAX_CHOICE_CANDIDATES = 5
MAX_PAIRS_PER_FAMILY = 24

#: ``#15628``: the bounded NEW-TO-PRIOR candidate set. A new assertion can share
#: a resolved entity with hundreds of retrieved prior rows, and the question-scoped
#: NLI triage must not be handed an unbounded cross-product. These two caps bound
#: RECOVERY (which priors are offered to the triage), never the VERDICT: ranking by
#: lexical overlap plus shared entities only chooses the candidate set (the Zep
#: §2.2 / FEVER retrieval-vs-verification split), and ``_triage_one``'s guards and
#: the model rung still decide every pair. Within-batch scopes are emitted first,
#: and ``triage_pairs``' global ``MAX_PAIRS_PER_FAMILY`` cap still bounds the whole
#: family, so cross-capture candidates can neither crowd out a within-batch pair nor
#: exceed the existing triage/confirmation budget.
MAX_PRIOR_CANDIDATES_PER_ASSERTION = 5
MAX_CROSS_CAPTURE_PAIRS = 12

#: ``#15701``: how many ALREADY-STORED containers one part may be offered when the
#: document names no parent of its own. A cross-document parent is a graph read, so
#: the candidate set must stay small (the research puts the useful band at 5–15) or
#: the closed choice becomes a needle-in-a-haystack question and the capture pays a
#: model call to answer it badly. ⛔ It caps the RANKED candidate list a decision
#: record carries — NOT what the model is offered (that is
#: :data:`MAX_CHOICE_CANDIDATES`) and not what is read: the layer read orders by NAME,
#: so reading only this many rows would hand the choice the alphabetically-first
#: containers. The read scans a wider bounded page
#: (``extractor_v2._STORE_PARENT_SCAN``) and this module ranks it.
MAX_STORE_PARENTS = 12

#: ``#16069``: there is **no flat per-capture call ceiling** (``#4010`` forbids
#: capture caps). Escalation and Stage-2 confirmation are batched multi-pair
#: verification (5–15 pairs per structured call, ``llm_choice.BATCH_VERIFY_MIN`` /
#: ``BATCH_VERIFY_MAX``), governed by the plan-backed ``DocumentBudget`` token
#: allowance (``#16034``) and per-call HTTP timeouts. A budget/timeout stop marks
#: each held verdict ``budget_exhausted: True`` so it never reads as a model decline.

#: Function words excluded from every token comparison here — the same class
#: ``#14691`` T5 had to exclude before ``the wholesale push`` stopped clearing a
#: 0.60 overlap band on ``the`` alone. Declared so the comparison is auditable.
_STOPWORDS: frozenset[str] = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "been", "but", "by", "can",
    "did", "do", "does", "for", "from", "had", "has", "have", "how", "if",
    "in", "into", "is", "it", "its", "of", "on", "or", "our", "that", "the",
    "their", "them", "then", "there", "these", "they", "this", "to", "was",
    "we", "were", "what", "when", "which", "who", "will", "with", "would",
    "you", "your", "i", "my", "me", "us", "same", "both", "also", "very",
})

_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9'\-]*")

#: Group separators inside a number are REMOVED before tokenisation so ``2,000``
#: and ``2000`` yield the same token, and a grouped number is not split into two
#: tokens (#15656). A comma is a separator only when 3 digits follow it.
_THOUSANDS_GROUP_RE = re.compile(r"(?<=\d),(?=\d{3}(?!\d))")

#: Multi-letter dotted abbreviations (``e.g.``, ``i.e.``, ``U.S.``) contribute no
#: tokens: with one-character tokens retained (#15656), their stray letters would
#: otherwise enter the raw sequence and read as words between a subject and its
#: cue. One longest-match, boundary-aware pattern is shared by token
#: normalisation and sentence splitting: punctuated forms first (``U.S.``,
#: ``U.S.A.``), then unpunctuated forms with a final letter (``U.S``,
#: ``U.S.A``), each with an optional possessive. A single-character value
#: followed by a sentence period (``Option A.``) is NOT an initialism and
#: stays a token.
_INITIALISM_PATTERN = (
    r"\b(?:[A-Za-z]\.){2,}(?:['\u2019\u2018\u02bc][sS])?(?![A-Za-z0-9])"
    r"|\b(?:[A-Za-z]\.)+[A-Za-z](?:['\u2019\u2018\u02bc][sS])?\b"
)
_DOTTED_INITIALISM_RE = re.compile(_INITIALISM_PATTERN)


def _normalise_token_text(text: str) -> str:
    """Shared normalisation for token views (never for split boundaries)."""
    s = _THOUSANDS_GROUP_RE.sub("", text)
    return _DOTTED_INITIALISM_RE.sub(" ", s)

#: Contracted forms expanded at TOKENISATION — before ANY cue reader sees the tokens
#: (#15645 class (vi), the reported harm). *"…hasn't changed in substance but now covers
#: enterprise"* superseded: ``hasn't`` is ONE token, so neither cue class saw it, and a
#: marker elsewhere in the sentence decided the pair on its own.
#:
#: ⛔ The home for this is TOKENISATION, not a cue list. A cue list would need one entry
#: per contraction spelling (and per cue class), and every reader that compares tokens
#: would still see the contraction — so the fix is to hand every reader the SAME
#: uncontracted words. Measured: with the expansion in place ``hasn't changed`` is
#: ``has · not · changed``, so a cue reader sees the negation the writer spelled with a
#: contraction.
#:
#: ⛔ The mapping is DECLARED and the general ``n't`` rule is the fallback, so the
#: irregular stems are named rather than derived. The rule covers the regular forms
#: (``hasn't``→``has not``, ``didn't``, ``isn't``, ``aren't``, ``wasn't``, ``weren't``,
#: ``couldn't``, ``shouldn't``, ``wouldn't``, ``doesn't``, ``don't``, ``haven't``,
#: ``hadn't``, ``mustn't``, ``needn't``); these four cannot be derived from the suffix.
#: ⚠️ LIMIT, stated rather than growable: only ``n't`` is expanded. ``'s``/``'re``/
#: ``'ll``/``'ve``/``'d`` are left alone, because they contract a verb this module does
#: not compare and expanding them would invent tokens the sentence never said.
CONTRACTIONS: dict[str, tuple[str, ...]] = {
    "won't": ("will", "not"),
    "can't": ("can", "not"),
    "shan't": ("shall", "not"),
    "ain't": ("is", "not"),
}

#: Typographic apostrophes folded to ``'`` before tokenising, so a capture that used
#: ``hasn’t`` is the SAME token as ``hasn't`` instead of ``hasn`` + a lost ``t``.
_APOSTROPHES = str.maketrans({"\u2019": "'", "\u2018": "'", "\u02bc": "'"})
_APOSTROPHE_RE = re.compile("[" + "".join(chr(k) for k in _APOSTROPHES) + "]")
_CUE_SPLIT_RE = re.compile(r"[-'\u2019\u2018\u02bc]")
_SINGLE_NEWLINE_RE = re.compile(r"(?<!\n)\n(?!\n)")


# ── the declared declarations, read in one place ───────────────────────────


@dataclass(frozen=True)
class ContainmentDeclaration:
    """One declared CONTAINMENT row: which kind contains which, and how the edge
    is spelled.

    ``written_as`` is the fact that fixes the reversed-arrow defect: a
    declaration states the orientation the EDGE has, and ``partOf``
    (``venture:program partOf venture:investment``) writes the PART first while
    ``contains`` writes the CONTAINER first. A dispatch that emitted
    ``part → container`` for both would store a correct relation backwards, which
    is what ``#14911`` measured on the cross-sentence tier.
    """
    container_kind: str
    part_kind: str
    predicate: str
    written_as: str
    source: str


def containment_declarations(
    declared: Mapping[str, Sequence[tuple[str, str]]] | None = None,
    *,
    registry: object = None,
    hierarchy: Sequence[Any] | None = None,
) -> list[ContainmentDeclaration]:
    """Every CONTAINMENT row the loaded packs declare — and nothing else.

    Two declared homes are read, in this order, and both are the packs' own:

    1. ``declared_relation_pairs()`` rows whose predicate is in
       :data:`CONTAINMENT_DIRECTION` (``contains``, ``hasPart``, ``partOf`` …);
    2. ``pack_hierarchy.declared_hierarchy()`` — the ``ontology.hierarchies[]``
       entries (``Product → Feature``, ``Theme → Epic``), which are the same
       declaration spelled a second way and therefore contribute the SAME
       ``(container, part)`` pair rather than a rival one.

    ``declared=None`` reads the process-wide default registry. A pack that
    declares no containment contributes none: this returns ``[]`` rather than a
    plausible-looking default, because a default here would be a free-text
    predicate with extra steps.
    """
    if declared is None:
        declared = (declared_relation_pairs(registry) if registry is not None
                    else declared_relation_pairs())
    rows: list[ContainmentDeclaration] = []
    seen: set[tuple[str, str]] = set()

    def add(container: str, part: str, predicate: str, written_as: str,
            source: str) -> None:
        # ⛔ ONE containment spelling per declared KIND PAIR. Several shipped
        # packs declare the same composition twice — `product-strategy` has a
        # `relations[]` row (`contains`) AND an `hierarchies[]` entry
        # (`Product → Feature`, type `hasPart`) for one `product ⊃ feature` pair.
        # Both are the same declaration, so offering both would give ONE parent
        # two candidates, tie the document-context ranking, and send a
        # single-parent case to a closed choice that can only answer `none` —
        # measured: the cross-sentence tier held with two identical parents.
        # The first declared spelling wins (relations rows are read first), and
        # the choice among spellings is a DECLARATION's business, not a
        # dispatch's.
        key = (_kind_key(container), _kind_key(part))
        if not all(key) or key in seen:
            return
        seen.add(key)
        rows.append(ContainmentDeclaration(
            container_kind=container.strip(), part_kind=part.strip(),
            predicate=predicate.strip(), written_as=written_as,
            source=source))

    if declared is not None:
        for predicate, pairs in declared.items():
            direction = CONTAINMENT_DIRECTION.get(predicate)
            if direction is None:
                continue
            for first, second in pairs:
                if direction == CONTAINER_FIRST:
                    add(first, second, predicate, CONTAINER_FIRST,
                        f"relations:{predicate}")
                else:
                    add(second, first, predicate, PART_FIRST,
                        f"relations:{predicate}")
    if hierarchy is None:
        try:
            from .pack_hierarchy import declared_hierarchy

            hierarchy = declared_hierarchy(registry)
        except Exception as exc:  # noqa: BLE001, RUF100 — a dispatch must not raise
            # ⛔ A LEG THAT VANISHES MUST SAY SO (#14978 review round 5, finding 3). This was
            # `logger.debug`, so the `part_of` hierarchy leg could contribute ZERO
            # candidates with nothing in the log at the default level — the same silence
            # removed from two sibling legs in this PR. Direction is fail-safe (fewer
            # containment links), which is why it is a warning rather than a raise.
            logger.warning(
                "connection_dispatch: hierarchy declarations unreadable (%s: %s) — the "
                "part_of containment candidates are NOT being generated for this dispatch",
                type(exc).__name__, exc)
            hierarchy = ()
    for h in hierarchy:
        # The hierarchy's `from_kind -> to_kind` agrees with its declared
        # predicate's written order (a `partOf` row is part -> container), so the
        # container PART slots come from the direction, never assumed from_kind
        # = container: a `partOf` hierarchy row would otherwise store the pair
        # backwards. Same rule for both the dispatch and `relation_write`'s
        # orientation leg (which reads `written_as`).
        declared_predicate = h.predicate or "hasPart"
        direction = CONTAINMENT_DIRECTION.get(declared_predicate, CONTAINER_FIRST)
        if direction == PART_FIRST:
            add(h.to_kind, h.from_kind, declared_predicate, direction,
                f"hierarchy:{h.pack}:{h.path}")
        else:
            add(h.from_kind, h.to_kind, declared_predicate, direction,
                f"hierarchy:{h.pack}:{h.path}")
    return rows


def _kind_key(kind: object) -> str:
    return str(kind or "").strip().casefold()


def _kind_matches(left: object, right: object) -> bool:
    """Are two kind spellings the same kind?

    Both sides are compared as FULL spellings first; failing that, a bare
    spelling matches a ``ns:kind`` declaration's LOCAL half (``feature`` ≡
    ``product-strategy:feature``), which is the same fold
    ``relation_guards._kind_equivalent`` makes — re-stated here because that
    helper is private and importing it would couple this module to its internals.
    """
    a, b = _kind_key(left), _kind_key(right)
    if not a or not b:
        return False
    if a == b:
        return True
    return a.rpartition(":")[2] == b.rpartition(":")[2]


def _pair_matches(container: str, part: str,
                  decl: ContainmentDeclaration) -> bool:
    return (_kind_matches(container, decl.container_kind)
            and _kind_matches(part, decl.part_kind))


#: Same-kind containment pairs whose members are peers by default. A product
#: bundle (`product hasPart product`, declared `many_to_many`) is the only one:
#: any two products may be unrelated peers, so a bare co-mention or a stored
#: peer is not evidence of containment. Other same-kind hierarchies
#: (`dev:epic`, `core:WorkItem`, ...) keep cross-sentence and stored-parent
#: resolution.
_PEER_DEFAULT_CONTAINMENT_PAIRS: frozenset[tuple[str, str]] = frozenset({
    ("product-strategy:product", "product-strategy:product"),
})


def _is_peer_default_pair(container_kind: object, part_kind: object) -> bool:
    return any(
        _kind_matches(container_kind, container)
        and _kind_matches(part_kind, part)
        for container, part in _PEER_DEFAULT_CONTAINMENT_PAIRS)


def admissible_predicates(
    from_kind: object,
    to_kind: object,
    declared: Mapping[str, Sequence[tuple[str, str]]] | None = None,
) -> list[dict]:
    """Every DECLARED predicate that may connect these two kinds — with the
    orientation the declaration requires.

    This is the domain/range constraint, and it is the whole of stage 3's
    "wrong-kind candidates are never offered": the returned list IS the closed
    choice set for a pair of endpoints, so a predicate the packs do not declare
    for this ``(from, to)`` cannot be emitted no matter what a model says.

    Each row is ``{predicate, orientation}`` where ``orientation`` is
    ``"forward"`` (written as asked) or ``"reversed"`` (the declaration states the
    pair for the opposite orientation, so the edge must be written ``to →
    from`` — the caller swaps the endpoints rather than writing a correct
    relation backwards). Reads ``relation_pair_verdict``, the repo's ONE
    declaration verdict, so this module cannot drift from the write path's own
    reading of the same declarations.
    """
    if declared is None:
        declared = declared_relation_pairs()
    if declared is None:
        return []
    in_scope = _declared_endpoint_locals(declared)
    from_anc = (
        _skos_broader_ancestors(from_kind.strip())
        if isinstance(from_kind, str) and from_kind.strip()
        else frozenset()
    )
    to_anc = (
        _skos_broader_ancestors(to_kind.strip())
        if isinstance(to_kind, str) and to_kind.strip()
        else frozenset()
    )
    out: list[dict] = []
    for predicate in declared:
        # Stage 3 works from pairs, which omit the registry's extractable flag.
        if predicate == "tests":
            continue
        verdict = relation_pair_verdict(
            predicate, from_kind, to_kind, declared=declared,
            inherit_skos_broader=True,
            _in_scope=in_scope,
            _from_ancestors=from_anc,
            _to_ancestors=to_anc,
            _build_payload=False)
        if verdict.accepted:
            spelling = canonical_predicate(verdict.predicate, declared) \
                or verdict.predicate
            out.append({"predicate": spelling, "orientation": "forward"})
        elif verdict.outcome == REVERSED_PAIR:
            spelling = canonical_predicate(verdict.predicate, declared) \
                or verdict.predicate
            out.append({"predicate": spelling, "orientation": "reversed"})
    return out


# ── batch reading ──────────────────────────────────────────────────────────


def _fold(name: object) -> str:
    return " ".join(str(name or "").strip().casefold().split())


def _iter_names(value: object) -> tuple:
    """The name list in a row's ``about_entities``, tolerating the SCALAR mistype.

    ``#11333``'s class: a model emitting ``"about_entities": 5`` (or a bare string
    where a list was asked for) is a shape error the capture CENSUSES rather than
    dies on. Iterating the value directly raised ``TypeError: 'int' object is not
    iterable`` out of this module — measured — which took the whole dispatch. A
    scalar is read as a one-element list; a string is ONE name (splitting it would
    invent names); anything else yields nothing, because a mapping is not a list
    of names and guessing would invent an endpoint.
    """
    if isinstance(value, str):
        return (value,)
    if isinstance(value, (list, tuple, set, frozenset)):
        return tuple(value)
    return ()


def _expand_contraction(token: str) -> tuple[str, ...]:
    """:data:`CONTRACTIONS`' expansion of ONE token — declared first, ``n't`` second.

    A contraction that is not declared and does not end in ``n't`` is returned as it
    arrived: this is a normalisation step, never a stemmer.
    """
    declared = CONTRACTIONS.get(token)
    if declared:
        return declared
    if token.endswith("n't") and len(token) > 3:
        return (token[:-3], "not")
    return (token,)


def _tokenise(text: object) -> list[str]:
    """THE token producer — every token view in this module comes through here.

    ⛔ One producer, on purpose (#15645): the contraction expansion above is only worth
    having if it reaches EVERY cue consumer, and a second tokeniser is how a fix lands
    in one reader and silently not in the other (the ``#14910`` integrate-not-append
    defect). :func:`_content_tokens` filters this for answers and comparisons;
    :func:`_raw_token_seq` keeps it whole for the declared cue sets and for the
    clause reads below.
    """
    s = _normalise_token_text(str(text or ""))
    if not s.isascii() and _APOSTROPHE_RE.search(s):
        s = s.translate(_APOSTROPHES)
    s = s.casefold()
    out: list[str] = []
    for token in _TOKEN_RE.findall(s):
        out.extend(_expand_contraction(token))
    return out


#: CASE-PRESERVING token pattern — the same character class as :data:`_TOKEN_RE`
#: with case intact. Used ONLY by the cross-document mention test, where the case is
#: the evidence that the word is a PROPER NOUN and therefore a name rather than the
#: ordinary noun it spells (`#15701` review): a lowercased fold made a one-word
#: container name match any use of that word in prose.
_CASED_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9'\-]*")


def _cased_tokens(text: object) -> list[str]:
    """Punctuation-dropping, function-word-keeping, CASE-KEEPING tokens."""
    s = _normalise_token_text(str(text or ""))
    if not s.isascii() and _APOSTROPHE_RE.search(s):
        s = s.translate(_APOSTROPHES)
    return _CASED_TOKEN_RE.findall(s)


def _sentence_tokens(text: object) -> list[list[str]]:
    """The text's tokens, ONE LIST PER SENTENCE — the unit a capital proves anything in.

    ⛔ A capital proves a proper noun only WITHIN a sentence: "…last quarter. Platform
    teams shipped it" opens a sentence, so that capital is the SENTENCE's, not the
    name's. Splitting only on the ITEM boundary left every later sentence's first word
    reading as a name (`#15701` review round 4, measured: one prepended sentence
    re-opened the false write). The same split stops two words either side of a full
    stop from forming a contiguous run ("We benchmarked Acme. Corp shipped …").
    """
    out: list[list[str]] = []
    for chunk, _delim in _split_sentences(
            text, initialism_boundaries=True,
            final_abbreviation_boundaries=True):
        tokens = _cased_tokens(chunk)
        if tokens:
            out.append(tokens)
    return out


def _mentions_name(tokens: Sequence[str],
                   name_tokens: Sequence[str]) -> bool:
    """Does ONE item's token list NAME this entity? — the cross-document mention test.

    A contiguous, CASE-EXACT run. ⛔ A **one-token** name additionally has to occur
    somewhere other than the item's first token: "Platform teams shipped it" opens
    with a capital because a SENTENCE does, and treating that as a proper noun is how
    a stored `Platform` acquired a `supports` edge it was never mentioned in
    (`#15701` review round 3, measured). A multi-word capitalised run is strong
    evidence on its own — two capitalised words in a row are not a sentence artefact —
    so it may appear anywhere. Fail-closed throughout: a missed mention offers no
    candidate, which writes nothing.
    """
    span = len(name_tokens)
    if not span or len(tokens) < span:
        return False
    wanted = list(name_tokens)
    for start in range(len(tokens) - span + 1):
        if list(tokens[start:start + span]) != wanted:
            continue
        if span > 1 or start > 0:
            return True
    return False


def _content_tokens(text: object) -> list[str]:
    return [t for t in _tokenise(text) if t not in _STOPWORDS]


def _content_set(text: object) -> frozenset[str]:
    return frozenset(_content_tokens(text))


def _raw_tokens(text: object) -> frozenset[str]:
    """Every token, stopwords INCLUDED — the view a declared cue set is matched on.

    ``_content_set`` strips function words, which is right for an answer/overlap
    comparison and wrong for a cue list that deliberately contains two of them
    (``both``, ``same``). Keeping both views explicit is what stops a cue from
    being declared and dead at the same time.
    """
    return frozenset(_raw_token_seq(text))


def _raw_token_seq(text: object) -> list[str]:
    """:func:`_raw_tokens`' SEQUENCE — the same view, adjacency preserved.

    A multi-word cue is ONE cue, and a set cannot see that two tokens are adjacent.
    ⛔ It is also why the cue read is not fed a row's ``token_seq``: that view is
    :func:`_content_tokens`, which drops function words.
    """
    return _tokenise(text)


#: The batch sections :func:`dispatch_connections` reads. They are materialised ONCE, at
#: the entry point — see :func:`_materialised_sections`. ⛔ `edus` is NOT here: this
#: function never walks it, so materialising it would claim a read it does not do (the
#: stamper owns that section, #15999). ⛔ `relations` IS here: :func:`_existing_edges`
#: walks it from BOTH dispatch arms (`_dispatch_part_of` and `_dispatch_declared`), so a
#: one-shot was drained by the first and the second saw nothing — measured, the same edge
#: set gave `{('a','b','related')}` on the first read and `set()` on the second, and
#: `emitted` is what stops an edge the narrative already stated being re-proposed.
_BATCH_SECTIONS = ("points", "events", "relations")


def _materialised_sections(embed_list: Mapping) -> Mapping:
    """The batch with every one-shot section turned into a list, ONCE.

    ⛔ A GENERATOR HANDED TO :func:`dispatch_connections` WAS CONSUMED BY THE FIRST READER
    (#16005 review, measured). The four connection families and the NAND stage each walk
    ``points``/``events`` through :func:`_batch_items` — and so does the batch's own
    ``_multi_source`` derivation — so a one-shot iterable came back EMPTY for every reader
    after the first: the same four rows that yielded six NAND verdicts as a list yielded
    ``nand: []`` with NO warning as a generator. That is a clean-looking receipt over a
    batch nobody examined — the silent-loss class `#15999` fixed for ``edus`` inside the
    stamper, here at the dispatcher's own door.

    The caller's mapping is never mutated: a shallow copy is made only when there is
    something to materialise.

    ⛔ "EVERY ONE-SHOT" MEANS EVERY SECTION IN :data:`_BATCH_SECTIONS`, and that tuple is
    the claim: it lists the sections THIS function reads more than once (`points`,
    `events`, and `relations` through :func:`_existing_edges`). A section read once needs
    no entry, and listing one would claim a read that does not happen.

    ⛔ THE TEST IS "NOT ALREADY MATERIALISED", NOT "IS AN Iterator" (#16005 review, second
    round). An object whose ``__iter__`` returns one already-started iterator has no
    ``__next__`` of its own, so an `isinstance(value, Iterator)` check left it unmaterialised
    and the caller got the very receipt this function exists to prevent: measured, the same
    three rows gave 3 NAND verdicts as a list, a generator and a ``map``, and **0** for a
    ``__iter__``-only one-shot, with no warning. Skipping the containers whose iteration is
    REPEATABLE (a ``Sequence``, a ``Mapping``, text) and materialising everything else covers
    generators, ``map``/``filter`` and that custom shape in one rule — the same
    unconditional ``list(...)`` the stamper in ``extractor_v2`` already applies to its own
    sections.
    """
    copied: dict | None = None
    for section in _BATCH_SECTIONS:
        value = embed_list.get(section)
        if isinstance(value, (Sequence, Mapping, str, bytes)) or value is None:
            continue
        if copied is None:
            copied = dict(embed_list)
        try:
            copied[section] = list(value)
        except Exception as exc:  # noqa: BLE001, RUF100 — re-raised with the section named
            #: ⛔ THE SECTION NAME IS THE ONE THING A READER NEEDS (#16005 review). The
            #: guard at the call site can only report "the batch's sections could not be
            #: read" — which is indistinguishable between `points`, `events` and
            #: `relations`, the three sections a malformed capture can differ in.
            raise RuntimeError(f"section {section!r}: {type(exc).__name__}: {exc}") from exc
    return embed_list if copied is None else copied


def _batch_items(embed_list: Mapping) -> list[tuple[int, Mapping]]:
    """The batch's document items in ONE index space — points first, then events.

    ⛔ The index MUST be batch-global. A bare ``enumerate`` per section restarts at
    ``0`` for ``events``, so an item index of ``0`` meant "point 0" AND "event 0",
    and every reader that intersects two entities' ``items`` then reads a
    point/event COLLISION as shared document context. Three consumers read that
    intersection as evidence — ``part_of_candidates``' ``shared_items`` (the band
    ranking), its reuse arm (``band_reuse`` binds, it does not choose) and
    ``_dispatch_declared``'s "both named in one batch item" candidate gate — so a
    collision fabricates a parent the document never identified, a "stated as
    shared" it never stated, and a relation between entities never stated
    together (finding 1 of the code review; #14910).

    ``events`` starts at ``len(points)`` — the numbering
    :func:`_reuse_item_text` already assumed, and the one :func:`_item_at`
    resolves back to an item, so there is exactly one convention in this module.
    """
    rows: list[tuple[int, Mapping]] = []
    base = 0
    for section in ("points", "events"):
        items = [item for item in (embed_list.get(section) or ())
                 if isinstance(item, Mapping)]
        rows.extend((base + i, item) for i, item in enumerate(items))
        base += len(items)
    return rows


def _build_unicode_punct_tables() -> tuple[re.Pattern[str], re.Pattern[str], re.Pattern[str], str]:
    q_chars = ["?"]
    c_chars = [":"]
    d_chars = [".", "!", "?", ";"]
    for cp in range(0x0080, 0x20000):
        ch = chr(cp)
        if unicodedata.category(ch)[0] not in ("P", "S"):
            continue
        name = unicodedata.name(ch, "")
        is_q = (
            ("QUESTION" in name and "MARK" in name)
            or "INTERROBANG" in name
            or ch in "\u2047\u2048\u2049"
        )
        is_c = ch in "\u2236\u0589\u02f8\ua789" or (
            "COLON" in name and "SEMICOLON" not in name and "COLON SIGN" not in name
        )
        is_d = "INVERTED" not in name and (
            is_q
            or ch in "\u3002\uff0e\uff61\ufe52\u06d4\u061b\u0964\u0965\u1362\u104b\u0f0d\u203d\u0589"
            or "FULL STOP" in name
            or "EXCLAMATION MARK" in name
            or "SEMICOLON" in name
        )
        if is_q:
            q_chars.append(ch)
        if is_c:
            c_chars.append(ch)
        if is_d:
            d_chars.append(ch)
    q_re = re.compile("[" + "".join(re.escape(ch) for ch in q_chars) + "]")
    c_re = re.compile("[" + "".join(re.escape(ch) for ch in c_chars) + "]")
    d_re = re.compile("([" + "".join(re.escape(ch) for ch in d_chars) + "]+|\n+)")
    strip_chars = " \"'" + "".join(dict.fromkeys(d_chars + c_chars))
    return q_re, c_re, d_re, strip_chars


_QUESTION_MARK_RE, _COLON_LIKE_RE, _SENT_SPLIT_RE, _SENT_STRIP_CHARS = (
    _build_unicode_punct_tables()
)


def _has_question_mark(text: str) -> bool:
    return bool(_QUESTION_MARK_RE.search(text))


def _has_colon_like(text: str) -> bool:
    return bool(_COLON_LIKE_RE.search(text))


def _split_on_colons(text: str) -> list[str]:
    return _COLON_LIKE_RE.split(text)


def _strip_sent_punct(text: str) -> str:
    return text.strip(_SENT_STRIP_CHARS)


def _normalize_sentence_key(text: object) -> str:
    """Canonical comparison key for exact sentence-level source grounding."""
    return _strip_sent_punct(" ".join(_normalize_width_and_fold(text).split()))


def _build_source_sentence_index(
    source_turns: Sequence[str],
    *,
    _prepared_turns: Sequence[_PreparedTurn] | None = None,
) -> frozenset[str]:
    """Precompute exact normalized turn and sentence keys once per dispatch call.

    Single newlines collapse to spaces so a line-wrapped prefix such as
    ``"We refute that\\nHarbor ships Quickstart."`` never exposes the wrapped
    tail as a standalone grounded sentence (#14910).
    """
    if _prepared_turns is not None:
        return (
            frozenset().union(*(pt.sentence_keys for pt in _prepared_turns))
            if _prepared_turns
            else frozenset()
        )
    keys: set[str] = set()
    for raw_turn in source_turns:
        turn = str(raw_turn or "").strip()
        if not turn:
            continue
        collapsed = _SINGLE_NEWLINE_RE.sub(" ", turn)
        full_key = _normalize_sentence_key(collapsed)
        if full_key:
            keys.add(full_key)
        for chunk, delim in _split_sentences(
                collapsed, initialism_boundaries=True):
            chunk_key = _normalize_sentence_key(chunk)
            if chunk_key:
                keys.add(chunk_key + ("?" if _has_question_mark(delim) else ""))
    return frozenset(keys)


def _positive_item_text(
    item: Mapping,
    source_turns: Sequence[str] | None = None,
    *,
    source_sentences: frozenset[str] | None = None,
) -> str:
    """Verbatim positive evidence text for deterministic fast-path bands.

    Prefers ``quote`` when recorded. When ``source_turns`` (or precomputed
    ``source_sentences``) is supplied, a positive text counts for deterministic
    binding only when the full text — or every constituent sentence — matches a
    source turn/sentence verbatim modulo width/NFC/case/whitespace (#14910).
    """
    quote = str(item.get("quote") or "").strip()
    text = quote if quote else str(item.get("content") or "").strip()
    if not text:
        return ""
    collapsed = _SINGLE_NEWLINE_RE.sub(" ", text)
    if source_sentences is not None or source_turns is not None:
        sent_index = (
            source_sentences
            if source_sentences is not None
            else _build_source_sentence_index(source_turns or ())
        )
        full_key = _normalize_sentence_key(collapsed)
        if full_key and full_key in sent_index:
            return collapsed
        sent_keys = [
            key + ("?" if _has_question_mark(delim) else "")
            for chunk, delim in _split_sentences(
                collapsed, initialism_boundaries=True)
            if (key := _normalize_sentence_key(chunk))
        ]
        if not sent_keys or not all(k in sent_index for k in sent_keys):
            return ""
    return collapsed


def _reuse_item_text(embed_list: Mapping, reuse_items: set[int]) -> str:
    """The batch's reuse-stating text, in :func:`_batch_items`' own index space."""
    return " ".join(
        _positive_item_text(item)
        for index, item in _batch_items(embed_list)
        if index in reuse_items
    )


def cosine(a: frozenset[str], b: frozenset[str]) -> float:
    """Token cosine in ``[0, 1]`` — the BASELINE measure, never our verdict.

    ⚠️ Token cosine, not dense embedding cosine: the dense leg is what the eval
    reports as UNMEASURED on a box without ``sentence-transformers``
    (``#14911``), and token cosine is the HARDER baseline to beat (it already
    separates paraphrases well), so beating it is the stronger claim.
    """
    if not a or not b:
        return 0.0
    shared = len(a & b)
    return shared / math.sqrt(len(a) * len(b))


def batch_entities(embed_list: Mapping) -> list[dict]:
    """The batch's entities as ``{name, fold, kind, items}``.

    ``items`` is the list of indices of the batch's points/events that mention
    the entity — the *document context* the parent identification reads. It is
    NOT a weight: nothing here ranks by popularity. The indices are
    :func:`_batch_items`' BATCH-GLOBAL space (points first, then events), so an
    index never means a point and an event at the same time.
    """
    rows: list[dict] = []
    index: dict[str, dict] = {}
    for entity in embed_list.get("entities") or ():
        if not isinstance(entity, Mapping):
            continue
        name = str(entity.get("name") or "").strip()
        if not name:
            continue
        fold = _fold(name)
        rec = index.get(fold)
        if rec is None:
            rec = {"name": name, "fold": fold,
                   "kind": str(entity.get("kind") or "").strip(), "items": []}
            index[fold] = rec
            rows.append(rec)
        elif not rec["kind"] and entity.get("kind"):
            # One name, one kind: Layer-1 identity is ``(name, kind)``
            # (``#11235``). A second row of the same name adds no identity.
            rec["kind"] = str(entity.get("kind")).strip()
    mentioning: dict[str, set[int]] = {}
    for item_index, item in _batch_items(embed_list):
        for raw in _iter_names(item.get("about_entities")):
            fold = _fold(raw)
            if fold in index:
                mentioning.setdefault(fold, set()).add(item_index)
    for fold, items in mentioning.items():
        index[fold]["items"] = sorted(items)
    return rows


#: The ``source`` tag a candidate carries when it is NOT an entity of this batch.
#: Every band arm refuses to bind one of these deterministically — see
#: :func:`_dispatch_part_of`'s threat note: a sole stored container is exactly the
#: shape a deterministic auto-bind would turn into a false composition edge on an
#: unrelated capture.
SOURCE_STORE = "store"


def normalise_store_entities(
    stored: Mapping[str, Mapping] | Sequence[Mapping] | None,
) -> list[dict]:
    """The ALREADY-STORED parent candidates, normalised to the batch-entity shape.

    ``#15701`` — the cross-document gap. ``part_of_candidates`` searches this
    capture's own batch, so a parent minted by an EARLIER document is invisible to
    it no matter how well stage 1 resolved it: ``T-cross-document`` measured
    ``relation_recall 0.000`` with ``reuse_ok 1.000``, i.e. the parent id existed and
    nothing asked for it.

    Accepts either a mapping keyed by folded name or the sequence a caller already
    has, and returns rows in :func:`batch_entities`' shape plus ``id`` / ``summary`` /
    ``source``. A row without a graph ``id`` is DROPPED: a store endpoint the write
    leg cannot resolve is an edge to nothing, and the dispatch's job is to propose
    edges that can be written. Never raises — a mistyped row is skipped, because a
    parent-list read failing must not lose the capture.
    """
    if not stored:
        return []
    # ⛔ A SCALAR MISTYPE IS NOT AN EXCEPTION (`#11333`'s class). Iterating a value
    # the caller mistyped raised `TypeError` out of `dispatch_connections`, whose
    # contract is "never raises: a dispatch failure must not lose a capture" — the
    # same arm `_iter_names` exists to keep. A value that is not a row container
    # contributes no candidate.
    rows: list[dict] = []
    seen: set[str] = set()
    if isinstance(stored, Mapping):
        values = stored.values()
    elif isinstance(stored, (list, tuple, set, frozenset)):
        values = stored
    else:
        return []
    for raw in values:
        if not isinstance(raw, Mapping):
            continue
        name = str(raw.get("name") or "").strip()
        store_id = str(raw.get("id") or "").strip()
        kind = str(raw.get("kind") or "").strip()
        fold = _fold(name)
        if not (name and store_id and kind) or fold in seen:
            continue
        seen.add(fold)
        rows.append({
            "name": name, "fold": fold, "kind": kind,
            # A stored entity has no item in THIS document; `items` stays empty so
            # every shared-item read (the band's ranking, the reuse arm) is
            # structurally unable to treat it as document context.
            "items": [],
            "id": store_id,
            "summary": str(raw.get("summary") or "").strip()[:160],
            "source": SOURCE_STORE,
        })
    rows.sort(key=lambda r: str(r["name"]).casefold())
    return rows


def _operator_rows(embed_list: Mapping) -> list[dict]:
    return [dict(o) for o in (embed_list.get("operators") or ())
            if isinstance(o, Mapping) and o.get("op_type")]


def _existing_edges(embed_list: Mapping) -> set[tuple[str, str, str]]:
    """``(src, dst, predicate)`` already stated by the capture — the dispatch
    never re-proposes an edge the narrative already stated."""
    out: set[tuple[str, str, str]] = set()
    for rel in embed_list.get("relations") or ():
        if isinstance(rel, Mapping):
            out.add((_fold(rel.get("src")), _fold(rel.get("dst")),
                     str(rel.get("predicate") or "")))
    return out


# ── the closed choice, reused from stage 1's ladder ────────────────────────


def _slot_exception_meta(exc: BaseException) -> dict:
    """Per-verdict budget/timeout marker for a slot that raised (#16069)."""
    try:
        from .llm_choice import _is_budget_stop_exception

        if _is_budget_stop_exception(exc):
            return {"budget_exhausted": True}
    except Exception:  # noqa: BLE001, RUF100 — optional dependency in tests
        pass
    return {}


def _ask(
    item_id: str,
    text: str,
    offered: Sequence[str],
    *,
    decider: Callable[..., Any] | None,
    escalate: Callable[[str, str, Sequence[str]], str | None] | None,
    confirm: Callable[[str, str, Sequence[str], str], str | None] | None = None,
    escalate_text: str | None = None,
) -> tuple[str | None, str, dict]:
    """One closed decision, in ``#14398``'s order — ``(answer, rung, stats)``.

    ``escalate_text`` lets a caller hand the escalate rung a different rendering
    of the same item than the decider gets — the IMPL leg budgets its pair for
    the seam's ``ITEM_MAX`` while the escalate chat model has no such cap.

    The rungs, and the reason the order is this one:

    1. **``band``** — the deterministic caller already knows the answer (it is
       handed to this function only when it does NOT: see each dispatch below),
       so the band is decided outside and this function is only reached in the
       ambiguous band;
    2. **``jev``** — the closed-choice ``decider`` rung through
       :func:`batch_normalise.closed_choice` (3 rounds / 2-of-3 by default;
       1 round for Stage-1 NLI when ``decider.nli_single_round`` is set,
       ``#15834``). ⛔ The candidate-name choices (``part_of`` and ``declared``)
       append :data:`NONE`, so "none of these" is always answerable there.
       ⛔ The unified FOUR-WAY question does NOT — :func:`_triage_one` passes
       :data:`TRIAGE_LABELS`, four labels, no escape — because ``neutral`` IS
       its "nothing" answer (it writes nothing). Do not "fix" that by appending
       ``NONE`` to :data:`TRIAGE_LABELS`: it changes what every rung may answer
       to the question the 2-stage judge was validated on.

       ⛔ **STAGE-2 CONFIRM-ON-WRITE: WHICH RUNG THIS FUNCTION ENFORCES, AND WHO
       OWNS THE OTHER (`#14198` / `#15834`).** The invariant holds on every rung in
       production, but this function is the enforcement point for only ONE of them.
       The scope is written down here so the next reader does not assume the other
       (a claim wider than the mechanism is how a fail-open survives a review):

       * **``decider`` — enforced HERE.** When the question is the 4-way NLI triage
         and an unconfirmed ``decider`` (``not getattr(decider,
         "confirms_on_write", False)`` — including Jev's
         :func:`~tortoise.s2_decision_seam.dispatch_decider` and
         :func:`~tortoise.s2_decision_seam.classify_decider`) proposes a
         graph-mutating label (``contradiction`` / ``replacement``), this rung
         NEVER writes it unconfirmed:

         - if a Stage-2 confirm callable is wired (explicit ``confirm=`` or
           ``escalate.confirm_write`` from :func:`llm_choice.as_escalate`), the
           proposal routes through Stage-2 reasoned confirmation (including
           ``#15835``'s ``NEWER:`` direction gate);
         - if NO confirm callable is wired, or Stage 2 returns ``None`` / off-vocab
           / raises / exhausts the capture ceiling, the decision FAILS CLOSED to
           ``(None, "held", stats)`` without falling through to an unconfirmed write.

       * **``escalate`` — enforced in the SLOT, deliberately not here.** The
         caller's LLM rung runs Stage 1 AND Stage 2 inside :func:`llm_choice.ask`,
         so the answer it returns is already confirmed;
         :func:`llm_choice.as_escalate` — which is how production builds this slot
         (inline in ``extractor_v2.extract_session_v2``, the
         ``as_escalate(stats=_s3_escalate_stats)`` construction) — advertises that
         with ``confirms_on_write=True``. Re-confirming it here would spend a second
         model call re-deciding a decision the slot already took, and would break
         the slot's own contract. ⛔ The corollary is a CALLER CONTRACT, and it is
         ENFORCED for the one case that can be detected: a slot that explicitly
         DECLARES ``confirms_on_write is False``
         (:func:`llm_choice.as_escalate` with ``confirm_on_write=False``) is held on a
         mutating answer rather than trusted. A callable carrying NO marker is
         trusted, because a hand-rolled rung cannot be asked to declare something it
         has never heard of — build the slot with ``as_escalate`` and it does.
         ⛔ THE POLARITY DIFFERENCE FROM THE ``decider`` ARM IS DELIBERATE AND
         TRACKED: ``decider`` treats an absent marker as UNCONFIRMED, this arm
         treats it as TRUSTED, so a bare-callable ``escalate`` that answers a
         mutating label writes it unconfirmed. Production cannot reach it (the only
         arming site builds ``as_escalate``, which always declares), and the
         contract flip would move ~49 test call sites — so the hardening is
         ``#16103``, not a silent inversion here.

       Non-mutating answers (``neutral`` / ``entailment``), self-confirming
       deciders (``llm_choice.as_decider(confirm_on_write=True)``), and non-NLI
       questions (``part_of``, ``declared``, ``impl``) pay zero Stage-2 calls;
    3. **``escalated``** — the caller's LLM rung (when ``decider`` is absent or
       declined to answer);
    4. **``held``** — nothing answered, or a proposed write could not be
       confirmed. Reported, never guessed.

    A single candidate is never asked about here: a one-element choice is not a
    choice, and the seam 400s on an empty criteria map (``classify_tail``'s own
    guard), so asking it would be a call whose only possible answer we already
    have.
    """
    if len(offered) < 2:
        return None, "unasked", {}
    from .batch_normalise import closed_choice
    from .llm_choice import NLI_MUTATING_LABELS, _canonical_label, is_nli_question

    is_nli = is_nli_question(offered, item_id)
    if decider is not None:
        if is_nli and getattr(decider, "nli_single_round", False):
            answer, stats = closed_choice(
                item_id, text, offered, decider, rounds=1, agree=1)
        else:
            answer, stats = closed_choice(
                item_id, text, offered, decider)
        if isinstance(stats, dict) and stats.get("error"):
            stats = {**stats, "error": str(stats["error"]).split(":", 1)[0].strip()}
        if answer is not None:
            _item_shape = str(item_id).split(":", 1)[0]
            _needs_confirm = (
                (is_nli and _canonical_label(answer) in NLI_MUTATING_LABELS)
                or (not is_nli
                    and _item_shape in ("part_of", "declared")
                    and _fold(answer) != NONE)
            )
            if _needs_confirm and not getattr(decider, "confirms_on_write", False):
                confirm_fn = (
                    confirm if confirm is not None
                    else getattr(escalate, "confirm_write", None)
                )
                if confirm_fn is None:
                    # ⛔ NAME THE REAL CAUSE. `as_escalate(confirm_on_write=False)`
                    # also leaves `confirm_write` None, but a model IS wired — the
                    # SLOT declined to confirm. Reporting "no Stage-2 confirm model
                    # was wired" there sends an operator to wire one that already
                    # exists; it is the sibling of the escalate-arm defect fixed
                    # alongside this one.
                    if getattr(escalate, "confirms_on_write", None) is False:
                        return None, "held", {
                            **stats,
                            "escalate_declined_confirm": True,
                            "proposed_unconfirmed": answer,
                        }
                    if getattr(decider, "confirms_on_write", None) is False:
                        return None, "held", {
                            **stats,
                            "decider_declined_confirm": True,
                            "proposed_unconfirmed": answer,
                        }
                    if is_nli:
                        return None, "held", {
                            **stats,
                            "unconfirmed_write_held": True,
                            "proposed_unconfirmed": answer,
                        }
                    return answer, "jev", stats
                meta: dict = {}
                try:
                    confirm_one = getattr(confirm_fn, "confirm_one", None)
                    if callable(confirm_one):
                        confirmed, meta = confirm_one(
                            item_id, text, offered, answer)
                    else:
                        confirmed = confirm_fn(item_id, text, offered, answer)
                except Exception as exc:  # noqa: BLE001, RUF100 — never block a capture
                    return None, "held", {
                        **stats,
                        **_slot_exception_meta(exc),
                        "stage2_confirmed": False,
                        "stage1_proposed": answer,
                        "confirm_held": True,
                        "confirm_error": type(exc).__name__,
                    }
                meta = meta if isinstance(meta, Mapping) else {}
                if confirmed in offered:
                    return confirmed, "jev", {
                        **stats, **meta,
                        "stage2_confirmed": True,
                        "stage1_proposed": answer,
                        "stage2_overridden": confirmed != answer,
                    }
                return None, "held", {
                    **stats, **meta,
                    "stage2_confirmed": False,
                    "stage1_proposed": answer,
                    "confirm_held": True,
                }
            return answer, "jev", stats
    else:
        stats = {}
    if escalate is not None:
        meta_e: dict = {}
        try:
            _ask_one = getattr(escalate, "ask_one", None)
            _escalate_text = text if escalate_text is None else escalate_text
            if callable(_ask_one):
                answer, meta_e = _ask_one(item_id, _escalate_text, offered)
            else:
                answer = escalate(item_id, _escalate_text, offered)
        except Exception as exc:  # noqa: BLE001, RUF100 — never block a capture
            stats = {**stats, "escalation_error": type(exc).__name__,
                     **_slot_exception_meta(exc)}
            answer = None
            meta_e = {}
        if isinstance(meta_e, Mapping) and meta_e:
            stats = {**stats, **meta_e}
        if answer in offered:
            # ⛔ A slot that EXPLICITLY declares it does not confirm
            # (`as_escalate(confirm_on_write=False)`) is held, not trusted (#15834).
            # TRI-STATE on purpose: only a literal `False` holds. A callable with no
            # marker at all is the documented caller contract (see the rung docstring)
            # and a `True` slot already ran Stage 2 inside `ask` — holding either here
            # would either break a hand-rolled rung or double-confirm a real one.
            _esc_shape = str(item_id).split(":", 1)[0]
            _esc_mutating = (
                (is_nli and _canonical_label(answer) in NLI_MUTATING_LABELS)
                or (not is_nli
                    and _esc_shape in ("part_of", "declared")
                    and _fold(answer) != NONE)
            )
            if _esc_mutating and getattr(escalate, "confirms_on_write", None) is False:
                # ⛔ DISTINCT KEYS from the decider hold above. Reusing
                # `unconfirmed_write_held` made the receipt render "the decider proposed
                # X ... no Stage-2 confirm model was wired" — two false statements on
                # this path (there is no decider, and the cause is the slot's own
                # declaration, not a missing model), which sends an operator to wire a
                # model that is already wired. A held verdict must name its real cause.
                return None, "held", {
                    **stats,
                    "escalate_unconfirmed_held": True,
                    "proposed_unconfirmed_escalate": answer,
                }
            return answer, "escalated", stats
    return None, "held", stats


def _store_confirm_result(
    results: list,
    idx: int,
    base_stats: Mapping | None,
    proposed: str,
    confirmed: str | None,
    meta: Mapping | None,
    offered: Sequence[str],
    rung: str = "jev",
) -> None:
    """Record one Stage-2 outcome, preserving ``_ask``'s fail-closed keys."""
    meta_d = dict(meta) if isinstance(meta, Mapping) else {}
    stats_d = {**(base_stats or {}), **meta_d}
    if confirmed in offered:
        results[idx] = (confirmed, rung, {
            **stats_d,
            "stage2_confirmed": True,
            "stage1_proposed": proposed,
            "stage2_overridden": confirmed != proposed,
        })
    elif meta_d.get("confirm_error"):
        results[idx] = (None, "held", {
            **stats_d,
            "stage2_confirmed": False,
            "stage1_proposed": proposed,
            "confirm_held": True,
            "confirm_error": meta_d["confirm_error"],
        })
    else:
        results[idx] = (None, "held", {
            **stats_d,
            "stage2_confirmed": False,
            "stage1_proposed": proposed,
            "confirm_held": True,
        })


def _store_escalate_result(
    results: list,
    idx: int,
    question: Mapping,
    base_stats: Mapping | None,
    answer: str | None,
    meta: Mapping | None,
    escalate: Callable[..., Any] | None,
) -> None:
    from .llm_choice import NLI_MUTATING_LABELS, _canonical_label, is_nli_choice

    offered = list(question.get("offered") or ())
    meta_d = dict(meta) if isinstance(meta, Mapping) else {}
    stats_d = {**(base_stats or {}), **meta_d}
    is_nli = is_nli_choice(offered)
    if answer in offered:
        if (is_nli
                and _canonical_label(answer) in NLI_MUTATING_LABELS
                and getattr(escalate, "confirms_on_write", None) is False):
            results[idx] = (None, "held", {
                **stats_d,
                "escalate_unconfirmed_held": True,
                "proposed_unconfirmed_escalate": answer,
            })
            return
        results[idx] = (answer, "escalated", stats_d)
        return
    results[idx] = (None, "held", stats_d)


def _ask_many(
    questions: Sequence[Mapping],
    *,
    decider: Callable[..., Any] | None,
    escalate: Callable[[str, str, Sequence[str]], str | None] | None,
    confirm: Callable[[str, str, Sequence[str], str], str | None] | None,
) -> list[tuple[str | None, str, dict]]:
    """The ladder over a BATCH of NLI questions (#16069).

    Batch-capable slots (``llm_choice.as_escalate`` / ``as_confirm``) verify 5–15
    pairs per structured call; every other callable keeps the deterministic
    single-pair path. Returns ``[(answer, rung, stats)]`` aligned to ``questions``.
    """
    from .batch_normalise import closed_choice
    from .llm_choice import (
        BATCH_VERIFY_MIN,
        NLI_MUTATING_LABELS,
        _canonical_label,
        is_nli_choice,
    )

    n = len(questions)
    results: list[tuple[str | None, str, dict] | None] = [None] * n
    pending_escalate: list[tuple[int, Mapping, dict]] = []
    pending_confirm: list[tuple[int, Mapping, str, dict, Any]] = []
    budget_stopped = False

    for idx, q in enumerate(questions):
        offered = list(q.get("offered") or ())
        item_id = str(q.get("item_id") or "")
        text = str(q.get("text") or "")
        is_nli = is_nli_choice(offered)
        # ``#17491`` — a Stage-1 gate may have PROPOSED a mutating label. It
        # skips the Stage-1 LLM ask: AD-2 routes a cheap proposal straight to
        # batched Stage-2 confirmation (or holds it when no confirm slot exists).
        staged = q.get("staged_proposal")
        if staged is not None:
            staged_meta = q.get("staged_proposal_meta")
            base = {"stage1": staged_meta} if isinstance(staged_meta, Mapping) else {}
            # A staged proposal is a graph-MUTATING write only; it must never
            # short-circuit Stage-2 confirmation. Anything else falls through to
            # the ordinary batched triage path.
            if (not is_nli or staged not in offered
                    or _canonical_label(staged) not in NLI_MUTATING_LABELS):
                pending_escalate.append((idx, q, base))
                continue
            confirm_fn = (
                confirm if confirm is not None
                else getattr(escalate, "confirm_write", None))
            if confirm_fn is None:
                if getattr(escalate, "confirms_on_write", None) is False:
                    results[idx] = (None, "held", {
                        **base,
                        "escalate_declined_confirm": True,
                        "proposed_unconfirmed": staged,
                    })
                else:
                    results[idx] = (None, "held", {
                        **base,
                        "unconfirmed_write_held": True,
                        "proposed_unconfirmed": staged,
                    })
            else:
                pending_confirm.append((idx, q, staged, base, confirm_fn))
            continue
        if decider is not None:
            try:
                if is_nli and getattr(decider, "nli_single_round", False):
                    answer, stats = closed_choice(
                        item_id, text, offered, decider, rounds=1, agree=1)
                else:
                    answer, stats = closed_choice(
                        item_id, text, offered, decider)
            except Exception as exc:  # noqa: BLE001, RUF100 — never block a capture
                answer, stats = None, {
                    "error": type(exc).__name__,
                    **_slot_exception_meta(exc),
                }
            if isinstance(stats, dict) and stats.get("error"):
                stats = {**stats,
                         "error": str(stats["error"]).split(":", 1)[0].strip()}
            if answer is not None:
                if (is_nli
                        and _canonical_label(answer) in NLI_MUTATING_LABELS
                        and not getattr(decider, "confirms_on_write", False)):
                    confirm_fn = (
                        confirm if confirm is not None
                        else getattr(escalate, "confirm_write", None))
                    if confirm_fn is None:
                        if getattr(escalate, "confirms_on_write", None) is False:
                            results[idx] = (None, "held", {
                                **stats,
                                "escalate_declined_confirm": True,
                                "proposed_unconfirmed": answer,
                            })
                        else:
                            results[idx] = (None, "held", {
                                **stats,
                                "unconfirmed_write_held": True,
                                "proposed_unconfirmed": answer,
                            })
                    else:
                        pending_confirm.append((idx, q, answer, stats, confirm_fn))
                else:
                    results[idx] = (answer, "jev", stats)
            else:
                pending_escalate.append((idx, q, stats))
        else:
            pending_escalate.append((idx, q, {}))

    def _single_confirm(idx: int, q: Mapping, proposed: str,
                        base_stats: Mapping, fn: Any) -> None:
        offered = list(q.get("offered") or ())
        meta: dict = {}
        try:
            one = getattr(fn, "confirm_one", None)
            if callable(one):
                confirmed, meta = one(str(q.get("item_id") or ""),
                                      str(q.get("text") or ""),
                                      offered, proposed)
            else:
                confirmed = fn(str(q.get("item_id") or ""),
                               str(q.get("text") or ""), offered, proposed)
        except Exception as exc:  # noqa: BLE001, RUF100 — never block a capture
            meta = {"confirm_error": type(exc).__name__,
                    **_slot_exception_meta(exc)}
            confirmed = None
        _store_confirm_result(
            results, idx, base_stats, proposed, confirmed, meta, offered,
            rung=("stage2" if isinstance(base_stats, Mapping)
                  and base_stats.get("stage1") is not None else "jev"))

    if pending_confirm:
        fn = pending_confirm[0][4]
        batch_fn = getattr(fn, "confirm_batch", None)
        same_fn = all(item[4] is fn for item in pending_confirm)
        if (callable(batch_fn) and same_fn
                and len(pending_confirm) >= BATCH_VERIFY_MIN):
            items = [(str(q.get("item_id") or ""), str(q.get("text") or ""),
                      list(q.get("offered") or ()), proposed)
                     for _idx, q, proposed, _stats, _fn in pending_confirm]
            try:
                batch_res = batch_fn(items)
            except Exception:  # noqa: BLE001, RUF100 — fall back deterministically
                batch_res = None
            if isinstance(batch_res, Mapping):
                for idx, q, proposed, base_stats, _fn in pending_confirm:
                    offered = list(q.get("offered") or ())
                    got = batch_res.get(str(q.get("item_id") or ""))
                    if isinstance(got, (tuple, list)) and len(got) == 2:
                        confirmed, meta = got
                    else:
                        confirmed, meta = got, {}
                    _store_confirm_result(
                        results, idx, base_stats, proposed, confirmed, meta,
                        offered,
                        rung=("stage2" if isinstance(base_stats, Mapping)
                              and base_stats.get("stage1") is not None
                              else "jev"))
                    if results[idx][2].get("budget_exhausted"):
                        budget_stopped = True
            else:
                for idx, q, proposed, base_stats, _fn in pending_confirm:
                    if budget_stopped:
                        results[idx] = (None, "held", {
                            **(base_stats or {}),
                            "budget_exhausted": True,
                            "stage2_confirmed": False,
                            "stage1_proposed": proposed,
                            "confirm_held": True,
                        })
                        continue
                    _single_confirm(idx, q, proposed, base_stats, _fn)
                    if results[idx][2].get("budget_exhausted"):
                        budget_stopped = True
        else:
            for idx, q, proposed, base_stats, _fn in pending_confirm:
                if budget_stopped:
                    results[idx] = (None, "held", {
                        **(base_stats or {}),
                        "budget_exhausted": True,
                        "stage2_confirmed": False,
                        "stage1_proposed": proposed,
                        "confirm_held": True,
                    })
                    continue
                _single_confirm(idx, q, proposed, base_stats, _fn)
                if results[idx][2].get("budget_exhausted"):
                    budget_stopped = True

    def _single_escalate(idx: int, q: Mapping, base_stats: Mapping) -> None:
        offered = list(q.get("offered") or ())
        item_id = str(q.get("item_id") or "")
        text = str(q.get("text") or "")
        meta: dict = {}
        try:
            one = getattr(escalate, "ask_one", None)
            if callable(one):
                answer, meta = one(item_id, text, offered)
            else:
                answer = escalate(item_id, text, offered)
        except Exception as exc:  # noqa: BLE001, RUF100 — never block a capture
            results[idx] = (None, "held", {
                **(base_stats or {}),
                "escalation_error": type(exc).__name__,
                **_slot_exception_meta(exc),
            })
            return
        _store_escalate_result(results, idx, q, base_stats, answer, meta,
                               escalate)

    if pending_escalate:
        if escalate is None:
            for idx, _q, base_stats in pending_escalate:
                results[idx] = (None, "held", dict(base_stats or {}))
        elif budget_stopped:
            for idx, _q, base_stats in pending_escalate:
                results[idx] = (None, "held", {
                    **(base_stats or {}), "budget_exhausted": True})
        else:
            batch_fn = getattr(escalate, "ask_batch", None)
            if (callable(batch_fn) and len(pending_escalate) >= BATCH_VERIFY_MIN):
                items = [(str(q.get("item_id") or ""), str(q.get("text") or ""),
                          list(q.get("offered") or ()))
                         for _idx, q, _stats in pending_escalate]
                try:
                    batch_res = batch_fn(items)
                except Exception:  # noqa: BLE001, RUF100 — fall back deterministically
                    batch_res = None
                if isinstance(batch_res, Mapping):
                    for idx, q, base_stats in pending_escalate:
                        got = batch_res.get(str(q.get("item_id") or ""))
                        if isinstance(got, (tuple, list)) and len(got) == 2:
                            answer, meta = got
                        else:
                            answer, meta = got, {}
                        _store_escalate_result(results, idx, q, base_stats,
                                               answer, meta, escalate)
                else:
                    for idx, q, base_stats in pending_escalate:
                        if budget_stopped:
                            results[idx] = (None, "held", {
                                **(base_stats or {}),
                                "budget_exhausted": True})
                            continue
                        _single_escalate(idx, q, base_stats)
                        if results[idx][2].get("budget_exhausted"):
                            budget_stopped = True
            else:
                for idx, q, base_stats in pending_escalate:
                    if budget_stopped:
                        results[idx] = (None, "held", {
                            **(base_stats or {}), "budget_exhausted": True})
                        continue
                    _single_escalate(idx, q, base_stats)
                    if results[idx][2].get("budget_exhausted"):
                        budget_stopped = True

    return [r if r is not None else (None, "held", {}) for r in results]


# ── 1. part_of / hasPart — structural + document-context parent identification ─


@dataclass
class Connection:
    """One proposed connection, in the EXISTING write vocabulary."""
    family: str
    src: str
    dst: str
    predicate: str
    band: str
    rung: str
    evidence: str
    candidates: list[dict] = field(default_factory=list)
    choice: dict = field(default_factory=dict)
    semantics: str | None = None
    extra: dict = field(default_factory=dict)

    def as_relation(self) -> dict:
        row = {"src": self.src, "dst": self.dst, "predicate": self.predicate}
        if self.semantics:
            row["semantics"] = self.semantics
        return row

    def as_record(self) -> dict:
        return {
            "family": self.family, "src": self.src, "dst": self.dst,
            "predicate": self.predicate, "band": self.band, "rung": self.rung,
            "evidence": self.evidence, "candidates": self.candidates,
            "choice": self.choice, **self.extra,
        }


def part_of_candidates(
    part: Mapping,
    entities: Sequence[Mapping],
    declarations: Sequence[ContainmentDeclaration],
    *,
    store_entities: Sequence[Mapping] | None = None,
    claim_tokens: frozenset[str] | None = None,
) -> list[dict]:
    """Every declared CONTAINER this part may belong to — the closed choice set.

    Two constraints, both declared, and both are why this is not a similarity
    search:

    * the pair must be a **declared containment row** for exactly these two
      kinds (:func:`containment_declarations`) — a ``feature`` may be contained
      by a ``product`` because ``product-strategy`` says so, and by nothing else;
    * the container must be a **different entity in the same batch**, i.e. the
      same document. The batch boundary is the document
      (``batch_normalise.BATCH_BOUNDARY``), so the parent a sentence's context
      identifies is one the document actually names.

    ``#15701`` adds ONE more population, and it is deliberately second-class:
    ``store_entities`` — containers that already exist in the graph from an EARLIER
    document. They are offered **only when the batch itself names no container of
    the declared kind** (in-batch precedence: a document that names its own parent
    has answered the question, and offering the store's parents beside it is how a
    homonym cross-links two products). They rank by lexical overlap with the part's
    own claims, capped at :data:`MAX_STORE_PARENTS`, and they are tagged
    ``source="store"`` with their ``store_id`` — every band arm refuses to bind one
    of these deterministically, so a stored parent is only ever accepted by an
    ANSWERED closed choice (``none`` is always offered).

    Each candidate carries ``shared_items`` (how many of the batch's points/events
    mention BOTH ends) — the document-context evidence the band reads. A
    candidate with no shared item is still OFFERED (cross-sentence and
    cross-paragraph cases name the parent in an earlier section), it simply
    ranks below one that shares an item — except a peer-default same-kind
    pair (a product bundle), which requires a shared item.
    """
    out: list[dict] = []
    part_items = set(part.get("items") or ())
    seen_parents: set[str] = set()
    for decl in declarations:
        if not _pair_matches(decl.container_kind, part.get("kind"), decl):
            continue
        peer_default = _is_peer_default_pair(decl.container_kind, decl.part_kind)
        for other in entities:
            if other is part or not other.get("kind"):
                continue
            if not _kind_matches(other.get("kind"), decl.container_kind):
                continue
            fold = _fold(other.get("name"))
            if fold == _fold(part.get("name")) or fold in seen_parents:
                continue
            shared = len(part_items & set(other.get("items") or ()))
            # Peer-default same-kind pairs (product bundles) require a stated
            # co-mention; other same-kind hierarchies still resolve across sentences.
            if peer_default and shared == 0:
                continue
            seen_parents.add(fold)
            out.append({
                "name": other.get("name"),
                "kind": other.get("kind"),
                "container_kind": decl.container_kind,
                "part_kind": decl.part_kind,
                "predicate": decl.predicate,
                "written_as": decl.written_as,
                "declared_by": decl.source,
                "shared_items": shared,
            })
    # ── #15701: the CROSS-DOCUMENT population, offered only when this document
    # names no container of the part's kind. ⛔ `out` non-empty means the batch
    # answered its own question; the store must not compete with it.
    if not out:
        # ⛔ RETURNED AS RANKED, never re-sorted by the document-context key below:
        # a stored candidate has no item in this batch, so `shared_items` is 0 for
        # every one of them and that sort would collapse to the NAME — silently
        # replacing the lexical-relevance order (how the closed choice's 5-candidate
        # window picks which parents the model even sees) with alphabetical order.
        return _store_container_candidates(part, declarations, store_entities,
                                           claim_tokens=claim_tokens)
    # Deterministic order: document context FIRST (shared items desc), then the
    # name, so two runs over one batch produce the same candidate list and the
    # closed choice is reproducible (the producer's half of idempotence).
    out.sort(key=lambda c: (-int(c["shared_items"]), str(c["name"]).casefold()))
    return out


def _store_container_candidates(
    part: Mapping,
    declarations: Sequence[ContainmentDeclaration],
    stored: Sequence[Mapping] | None,
    *,
    claim_tokens: frozenset[str] | None = None,
) -> list[dict]:
    """Already-stored containers this part's declarations admit — the cross-document set.

    The ranking is lexical overlap between the part's own claims (``claim_tokens``,
    read from the batch items that mention it) and the stored container's name +
    summary, with the name breaking ties. ⛔ That is a RANKING over a set the
    declarations already constrained — never a threshold that admits a kind the
    packs do not declare, and never a verdict: the closed choice still decides.
    """
    if not stored:
        return []
    part_fold = _fold(part.get("name"))
    probe = frozenset(claim_tokens or ()) or _content_set(part.get("name"))
    out: list[dict] = []
    for decl in declarations:
        if not _pair_matches(decl.container_kind, part.get("kind"), decl):
            continue
        # Peer-default same-kind pairs (product bundles) are peers by default,
        # so a standalone entity never pulls unrelated stored products as parents.
        if _is_peer_default_pair(decl.container_kind, decl.part_kind):
            continue
        for other in stored:
            if not isinstance(other, Mapping) or not other.get("kind"):
                continue
            if not other.get("id"):
                continue
            if not _kind_matches(other.get("kind"), decl.container_kind):
                continue
            if _fold(other.get("name")) == part_fold:
                continue
            out.append({
                "name": other.get("name"),
                "kind": other.get("kind"),
                "container_kind": decl.container_kind,
                "part_kind": decl.part_kind,
                "predicate": decl.predicate,
                "written_as": decl.written_as,
                "declared_by": decl.source,
                "shared_items": 0,
                "source": SOURCE_STORE,
                "store_id": str(other.get("id") or ""),
                "summary": str(other.get("summary") or "")[:120],
            })
    # One row per stored container: a part kind declared by two packs against the
    # same container kind must not offer the same parent twice.
    deduped: dict[str, dict] = {}
    for row in out:
        deduped.setdefault(_fold(row["name"]), row)
    ranked = sorted(deduped.values(), key=lambda c: (
        -len(probe & (_content_set(c["name"]) | _content_set(c.get("summary")))),
        str(c["name"]).casefold()))
    return ranked[:MAX_STORE_PARENTS]


def _part_claim_tokens(embed_list: Mapping, part: Mapping) -> frozenset[str]:
    """The part's OWN claims — the text of the batch items that mention it.

    ``#15701``: this is what a stored container is ranked against. ⛔ It is read from
    the items, never from the entity name, so a feature whose name says nothing about
    its parent can still be matched on what the document actually asserts.
    """
    items = set(part.get("items") or ())
    if not items:
        return frozenset()
    text = " ".join(str(item.get("content") or "")
                    for index, item in _batch_items(embed_list)
                    if index in items)
    return _content_set(text)



_MAX_CHOICE_PASSAGE_CHARS = 2048

#: Tiny closed stop-word set for the deterministic fast-path ONLY: any sentence
#: containing one of these tokens abstains to the 2-stage semantic model rather
#: than attempting brittle clause parsing.
_FAST_STOP_WORDS: frozenset[str] = frozenset({
    "not", "no", "never", "cannot", "without", "neither", "nor",
    "if", "unless", "only", "may", "might", "could", "would", "should",
    "maybe", "perhaps", "probably", "usually", "actually",
    "except", "unlike", "instead", "rather",
    "separate", "separately", "optional",
    "error", "wrong", "false", "untrue", "incorrect", "unrelated",
    "denied", "refuted", "refute", "refutes", "withdrawn", "retracted",
    "deny", "denies", "dispute", "disputes", "disputed",
    "reject", "rejects", "rejected", "retract",
    "withdrew", "withdraw", "withdraws",
    "exclusive", "exclusively", "solely", "zero",
    "forbid", "forbids", "forbidden", "prohibit", "prohibits", "prohibited",
    "restrict", "restricts", "restricted",
    "formerly", "former", "left", "planned", "roadmap",
    "add-on", "addon", "extra", "exclude", "excludes", "excluded", "excluding",
    "lacks", "lack", "missing", "removed", "deprecated", "discontinued",
    "unavailable", "unsupported", "absent", "canceled", "cancelled",
    "disabled", "deleted", "dropped", "retired", "mistake",
    "rumor", "allegedly",
})

_STRICT_CONTAINMENT_VERBS: frozenset[str] = frozenset({
    "contains", "contain", "includes", "include",
    "comprises", "comprise", "haspart", "partofsprint",
    "bundles", "bundle", "embeds", "embed",
})

_CROSS_KIND_DELIVERY_CUES: frozenset[str] = frozenset({
    "ships", "ship", "delivers", "deliver",
    "provides", "provide", "offers", "offer",
})

_FAST_VERB_CUES: frozenset[str] = _STRICT_CONTAINMENT_VERBS | _CROSS_KIND_DELIVERY_CUES

_FAST_PREP_SINGLE: frozenset[str] = frozenset({"inside", "within", "partof"})

_FAST_PREP_PAIR: frozenset[tuple[str, str]] = frozenset({
    ("contained", "in"),
    ("included", "in"),
    ("part", "of"),
    ("belongs", "to"),
    ("belong", "to"),
    ("member", "of"),
    ("submodule", "of"),
    ("consists", "of"),
    ("consist", "of"),
    ("composed", "of"),
    ("decomposes", "into"),
    ("decompose", "into"),
})

_GENERIC_PART_NOUNS: frozenset[str] = frozenset({
    "feature", "features", "module", "modules",
    "capability", "capabilities", "component", "components",
    "interface", "interfaces", "product", "products",
    "service", "services", "tool", "tools",
})

_INVERTED_PREP_PREFIX_MODS: frozenset[str] = frozenset({
    "the", "a", "an", "our", "their", "its",
    "new", "newest", "core", "key", "main", "primary",
})

_NP_END_FOLLOWERS: frozenset[str] = _GENERIC_PART_NOUNS

_FRAMED_QUOTE_RE = re.compile(
    r'(?:^|[\s(\[])["\'\u201c\u2018]|["\'\u201d\u2019](?:$|[\s.,;:!?)])'
)


def _has_framed_quote(text: str) -> bool:
    """True when ``text`` frames quoted speech/claims (e.g. ``"X includes Y" was an error``)."""
    return bool(_FRAMED_QUOTE_RE.search(text))


def _contiguous_entity_spans(
    tokens: Sequence[str],
    entity_name: object,
) -> list[tuple[int, int]]:
    """Return ``(start, end)`` token slices where ``entity_name`` appears contiguously."""
    raw_seq = [t.replace("\u2019", "'") for t in _raw_token_seq(entity_name)]
    if not raw_seq:
        return []
    seqs = [raw_seq]
    if len(raw_seq) > 1 and raw_seq[0] == "the":
        seqs.append(raw_seq[1:])
    norm_toks = [t.replace("\u2019", "'") for t in tokens]
    spans: list[tuple[int, int]] = []
    for seq in seqs:
        n = len(seq)
        for i in range(len(norm_toks) - n + 1):
            if norm_toks[i:i + n] == seq:
                spans.append((i, i + n))
        if spans:
            break
    return spans


_PLAIN_ENTITY_NAME_RE = re.compile(r"^[a-z0-9\s'-]+$")
_LOSSLESS_TEXT_RE = re.compile(r"^[a-z0-9\s'-]+$")
_INITIALISM_FULL_RE = re.compile(_INITIALISM_PATTERN, re.IGNORECASE)


def _chunk_contains_entity_surface(chunk: str, entity_name: object) -> bool:
    norm_name = _norm_anchor_key(entity_name)
    norm_chunk = _norm_ws_fold(chunk)
    if not norm_name or not norm_chunk:
        return False
    if _contains_anchor_precomputed(norm_chunk, norm_name):
        return True
    if norm_name.startswith("the ") and len(norm_name) > 4:
        return _contains_anchor_precomputed(norm_chunk, norm_name[4:])
    return False


def _validated_entity_spans(
    chunk: str,
    tokens: Sequence[str],
    entity_name: object,
) -> list[tuple[int, int]]:
    """Return ``(start, end)`` spans whose normalized text surface matches ``entity_name``."""
    spans = _contiguous_entity_spans(tokens, entity_name)
    if not spans:
        return []
    norm_name = _norm_anchor_key(entity_name)
    norm_chunk = _norm_ws_fold(chunk)
    if not norm_name or not norm_chunk:
        return []
    if not _chunk_contains_entity_surface(chunk, entity_name):
        return []
    if (
        _PLAIN_ENTITY_NAME_RE.fullmatch(norm_name)
        and _LOSSLESS_TEXT_RE.fullmatch(norm_chunk.rstrip(".;)!]"))
    ):
        return spans
    scan_chunk = (
        norm_chunk
        if _INITIALISM_FULL_RE.fullmatch(norm_name)
        else _INITIALISM_FULL_RE.sub(lambda m: " " * len(m.group(0)), norm_chunk)
    )
    tok_pos: list[tuple[int, int] | None] = []
    cursor = 0
    chunk_len = len(scan_chunk)
    for tok in tokens:
        tlen = len(tok)
        found: tuple[int, int] | None = None
        if tlen:
            search_from = cursor
            while True:
                pos = scan_chunk.find(tok, search_from)
                if pos < 0:
                    break
                end = pos + tlen
                prev_ok = pos == 0 or not scan_chunk[pos - 1].isalnum()
                next_ok = end == chunk_len or not scan_chunk[end].isalnum()
                if prev_ok and next_ok:
                    found = (pos, end)
                    cursor = end
                    break
                search_from = pos + 1
        tok_pos.append(found)
    name_targets = [norm_name]
    if norm_name.startswith("the ") and len(norm_name) > 4:
        name_targets.append(norm_name[4:])
    out: list[tuple[int, int]] = []
    for s, e in spans:
        if s >= len(tok_pos) or e - 1 >= len(tok_pos):
            continue
        p_start = tok_pos[s]
        p_end = tok_pos[e - 1]
        if p_start is None or p_end is None:
            continue
        c0, c1 = p_start[0], p_end[1]
        while c0 > 0:
            ch = norm_chunk[c0 - 1]
            if ch.isspace() or ch in ",;:!?([{\"'“‘—–":
                break
            if ch == "." and not (
                c0 - 1 == 0
                or norm_chunk[c0 - 2].isspace()
                or norm_chunk[c0 - 2] in "([{\"'“‘"
            ):
                break
            c0 -= 1
        while c1 < len(norm_chunk):
            ch = norm_chunk[c1]
            if ch.isspace() or ch in ".,;:!?)]}\"'”’—–":
                break
            c1 += 1
        surface = norm_chunk[c0:c1]
        if surface in name_targets or (
            norm_name.endswith(".")
            and c1 < len(norm_chunk)
            and norm_chunk[c1] == "."
            and norm_chunk[c0:c1 + 1] == norm_name
        ):
            out.append((s, e))
    return out


def _has_unaccounted_non_ascii_words(chunk: str, allowed_names: Sequence[object]) -> bool:
    """True when ``chunk`` has non-ASCII letters/digits outside ``allowed_names``."""
    if chunk.isascii():
        return False
    norm = _norm_ws_fold(chunk)
    keys = sorted(
        {k for n in allowed_names if n and (k := _norm_anchor_key(n)) and not k.isascii()},
        key=len, reverse=True,
    )
    if keys:
        chars = list(norm)
        for key in keys:
            klen, pos = len(key), norm.find(key)
            while pos >= 0:
                end = pos + klen
                if _anchor_boundary(norm, pos, end):
                    chars[pos:end] = [" "] * klen
                pos = norm.find(key, pos + 1)
        norm = "".join(chars)
    return any(not ch.isascii() and unicodedata.category(ch)[0] in ("L", "N") for ch in norm)


_CONDITIONAL_OPENERS: tuple[str, ...] = ("only if", "only on", "only when", "only for", "unless", "except")
_DISCOURSE_ADVERBS: tuple[str, ...] = ("however", "actually", "wait", "nevermind", "never mind", "scratch that", "disregard")
_CONTINUATION_OPENERS: tuple[str, ...] = _CONDITIONAL_OPENERS + _DISCOURSE_ADVERBS
_BARE_ANAPHOR_OPENERS: tuple[str, ...] = ("it", "it's", "its", "that", "that's", "this is", "they", "they're", "no, it", "no, that", "no, it's", "no, that's", "is it", "does it", "was it", "not", "no longer", "does not", "do not")
_BARE_FRAGMENT_PHRASES: frozenset[str] = frozenset({"usually", "maybe", "perhaps", "probably", "possibly", "sometimes", "rarely", "nope", "really", "nevermind", "never mind", "not really", "not anymore", "no longer", "not true", "not included", "not supported", "not available", "only if upgraded", "if purchased separately", "if you upgrade"})
_CORRECTION_ANAPHOR_WORDS: frozenset[str] = frozenset({"that", "it", "this", "no", "never", "not", "scratch", "disregard", "withdrawn", "retracted"})
_MULTICLAUSE_COORD_RE = re.compile(r",\s*(?:and|but|while|whereas|although|though)\b", re.IGNORECASE)


def _starts_with_opener(text: str, openers: tuple[str, ...]) -> bool:
    return any(
        text.startswith(op) and (len(text) == len(op) or not text[len(op)].isalnum())
        for op in openers
    )


def _sentence_is_contested(chunk: str, delim: str) -> bool:
    """True when one sentence carries a quote, question, price, retraction, or stop word."""
    if _has_framed_quote(chunk) or _has_question_mark(delim) or _has_question_mark(chunk) or "$" in chunk:
        return True
    clow = _normalize_width_and_fold(chunk).replace("\u2019", "'").strip()
    if _starts_with_opener(clow, _CONTINUATION_OPENERS) or clow.strip(" .!?") in _BARE_FRAGMENT_PHRASES:
        return True
    stoks = _raw_token_seq(chunk)
    return any(t in _FAST_STOP_WORDS and not (t == "roadmap" and len(stoks) == 1) for t in stoks)


def _text_is_contested(text: str) -> bool:
    return any(_sentence_is_contested(sc, sd) for sc, sd in _split_sentences(text) if sc.strip())


_FOLLOWUP_SIGNAL_WORDS: frozenset[str] = _FAST_VERB_CUES | _FAST_PREP_SINGLE | _GENERIC_PART_NOUNS | (_FAST_STOP_WORDS - {"not", "no", "never", "cannot", "without", "neither", "nor"}) | frozenset({"included", "contained", "part", "member", "true", "right", "correct", "available", "supported", "longer", "mistake", "apply"})
_FOLLOWUP_NEGATIONS: frozenset[str] = frozenset({"not", "no", "never", "cannot", "without", "neither", "nor"})
_FOLLOWUP_ALLOWED_TOKENS: frozenset[str] = _FOLLOWUP_SIGNAL_WORDS | _FOLLOWUP_NEGATIONS | frozenset(op for op in _BARE_ANAPHOR_OPENERS if " " not in op) | frozenset({"correction", "update", "note", "scratch", "disregard", "nevermind", "case", "default", "plan", "only"})


def _base_verb_stem(tok: str) -> str:
    if not tok.isalpha():
        return tok
    if tok.endswith(("shes", "ches", "xes", "zes", "sses")) and len(tok) >= 5:
        return tok[:-2]
    if tok.endswith("ies") and len(tok) >= 5:
        return tok[:-3] + "y"
    if tok.endswith("s") and not tok.endswith(("ss", "us", "is", "as", "os", "oes")) and len(tok) >= 4:
        return tok[:-1]
    return tok


def _cue_prefix_match(tok: str, cue: str) -> bool:
    if tok == cue:
        return True
    if not (tok.isalpha() and cue.isalpha()):
        return False
    if len(cue) == 3 and (
        tok in (cue + "d", cue + "ed", cue + "s", cue + "ing")
        or (cue.endswith("e") and tok == cue[:-1] + "ing")
    ):
        return True
    n = min(len(tok), len(cue), 6)
    return n >= 4 and tok[:n] == cue[:n]


_UNICODE_WORD_RE = re.compile(r"[^\W_]+(?:['-][^\W_]+)*", re.UNICODE)
_FOLLOWUP_PREPS: frozenset[str] = frozenset({"to", "for", "from", "with", "by", "at", "on", "in", "of", "into"})
_QUALIFYING_PREPS: frozenset[str] = frozenset({"for", "to", "in", "on", "under", "at", "during", "after", "before", "outside", "except"})
_OPT_QUAL_DETS: frozenset[str] = frozenset({"the", "a", "an", "this", "that", "these", "those", "my", "our", "your", "its", "their"})
_OPT_QUAL_LEAD: frozenset[str] = _OPT_QUAL_DETS | frozenset({"either", "neither", "both", "all"})
_NON_ADV_LY: frozenset[str] = frozenset({"apply", "comply", "imply", "multiply", "rely", "reply", "supply", "assembly", "family", "anomaly", "ally", "rally", "tally", "bully", "belly", "jelly", "folly"})
_QUAL_PRE_MODS: frozenset[str] = _OPT_QUAL_LEAD | frozenset({"also", "even", "only", "just", "too", "still", "likewise", "indeed", "including", "most", "very", "almost", "quite"})
_NP_COORDINATORS: frozenset[str] = frozenset({"and", "or", "nor", "plus"})
_COORD_PUNCT_TRANS = str.maketrans({",": " and ", "&": " and ", "+": " and ", "/": " or "})


def _is_ly_adverb(tok: str) -> bool:
    return len(tok) >= 5 and tok.endswith("ly") and tok not in _NON_ADV_LY


_QUAL_COORD_MODS: frozenset[str] = _QUAL_PRE_MODS | frozenset({"not", "no", "never", "longer", "yet", "so", "far"})


def _step_coord(before: Sequence[str], k: int) -> int:
    if before[k] in _NP_COORDINATORS:
        return k - 1
    if k >= 2 and before[k - 2 : k + 1] == ["as", "well", "as"]:
        return k - 3
    if k >= 1 and tuple(before[k - 1 : k + 1]) in (("let", "alone"), ("much", "less")):
        return k - 2
    return -2


_PRED_VERB_STEMS: frozenset[str] = frozenset({"replace", "handle", "ignore", "supersede", "invoke", "replicate", "emulate", "simulate"})
_ACTIVE_PRED_VERB_STEMS: frozenset[str] = _PRED_VERB_STEMS | frozenset({"manage", "process", "monitor", "automate"})


def _is_pred_verb(tok: str, *, allow_base: bool, allow_ed: bool, only_ing: bool) -> bool:
    if tok.endswith("ing"):
        return tok[:-3] in _ACTIVE_PRED_VERB_STEMS or tok[:-3] + "e" in _ACTIVE_PRED_VERB_STEMS
    if only_ing:
        return False
    if tok.endswith("s") and (stem := _base_verb_stem(tok)) != tok and stem in _ACTIVE_PRED_VERB_STEMS:
        return True
    if allow_base and tok in _ACTIVE_PRED_VERB_STEMS:
        return True
    return allow_ed and tok.endswith("ed") and (tok[:-2] in _PRED_VERB_STEMS or tok[:-1] in _PRED_VERB_STEMS)


def _is_structural_verb(tok: str, *, allow_base: bool, allow_ed: bool, only_ing: bool) -> bool:
    if only_ing or tok.endswith("ing"):
        return False
    if tok.endswith("s") and not tok.endswith(("ss", "us", "is", "ous", "ics")):
        return True
    return (allow_ed and tok.endswith("ed")) or (allow_base and not tok.endswith("ed"))


def _has_intervening_predicate(
    raw_clause: str, before: Sequence[str], prep_idx: int, last_coord_end: int, *,
    target_is_sibling_part: bool = False, sibling_norms: frozenset[str] = frozenset(), non_sibling_norms: frozenset[str] = frozenset(),
    in_ent: set[int] | frozenset[int] = frozenset(), cap_words: frozenset[str] | None = None, scan_from: int = 0, km_cache: dict[int, bool] | None = None, pre_flags: tuple[bool, bool, bool] | None = None,
) -> bool:
    """True when an intervening coordinated conjunct carries an unrecognized predicate (R18-2)."""
    if pre_flags is not None:
        pre_stop, has_pre_sig, allow_ed = pre_flags
    else:
        pre = set(before[:prep_idx])
        pre_stop, has_pre_sig, allow_ed = bool(pre & _PRE_STOP_WORDS), bool(pre & _FOLLOWUP_SIGNAL_WORDS), bool(pre & {"was", "were"})
    if pre_stop:
        return False
    incr = scan_from > prep_idx + 1
    segs, cur, i, cur_start = [], [], (scan_from if incr else prep_idx + 1), (scan_from if incr else prep_idx + 1)
    while i < last_coord_end:
        if i not in in_ent and before[i] in _NP_COORDINATORS:
            step = 1
        elif i + 2 < last_coord_end and list(before[i : i + 3]) == ["as", "well", "as"] and not ({i, i + 1, i + 2} & in_ent):
            step = 3
        elif i + 1 < last_coord_end and tuple(before[i : i + 2]) in (("let", "alone"), ("much", "less")) and not ({i, i + 1} & in_ent):
            step = 2
        else:
            cur.append(before[i])
            i += 1
            continue
        segs.append((cur_start, cur))
        cur, i, cur_start = [], i + step, i + step
    segs.append((cur_start, cur))
    kind_mismatch = False
    if target_is_sibling_part and km_cache is not None and prep_idx in km_cache:
        kind_mismatch = km_cache[prep_idx]
    elif target_is_sibling_part and not incr:
        seg0_norm = " ".join(segs[0][1])
        kind_mismatch = any(_contains_anchor(seg0_norm, on) for on in non_sibling_norms) and not any(_contains_anchor(seg0_norm, sn) for sn in sibling_norms)
        if km_cache is not None:
            km_cache[prep_idx] = kind_mismatch
    check_segs = segs if incr else segs[1:]
    if not check_segs:
        return False
    if cap_words is None:
        cap_words = frozenset(w.casefold() for w in _UNICODE_WORD_RE.findall(raw_clause) if any(c.isupper() for c in w))
    allow_base = bool(before) and before[0] == "they"
    for seg_start, seg in check_segs:
        p = had_det = had_mod = 0
        while p < len(seg) and (seg[p] in _QUAL_COORD_MODS or _is_ly_adverb(seg[p])):
            had_det = had_det or seg[p] in _OPT_QUAL_DETS
            had_mod = had_mod or seg[p] in {"no", "longer", "never", "not", "still", "already", "always"} or _is_ly_adverb(seg[p])
            p += 1
        rest = seg[p:]
        if had_det or len(rest) < 2 or rest[0] in cap_words or (seg_start + p) in in_ent:
            continue
        only_ing = "not" in seg[:p]
        has_obj = rest[1] in _OPT_QUAL_DETS or rest[1] in cap_words
        if not has_obj and not (not cap_words and not has_pre_sig and not only_ing and had_mod):
            continue
        if _is_pred_verb(rest[0], allow_base=allow_base, allow_ed=allow_ed, only_ing=only_ing) or (
            kind_mismatch and _is_structural_verb(
                rest[0], allow_base=(allow_base and (p == 0 or had_mod)), allow_ed=allow_ed, only_ing=only_ing
            )
        ):
            return True
    return False


def _followup_words_allowed(
    text: str, allowed: frozenset[str], extra_cues: Sequence[str] | frozenset[str] = (), *,
    allow_digits: bool = False, require_allowed: bool = True, exact_cues: bool = True,
    reject_proper_nouns: bool = False, allow_initial_cap: bool = True,
) -> bool:
    """True only when every non-stopword Unicode word in ``text`` is allowed."""
    s = str(text or "")
    if not s.isascii():
        s = unicodedata.normalize("NFC", s.translate(_WIDTH_TRANSLATE_TABLE) if _WIDTH_CHAR_RE.search(s) else s)
    raw_words = _UNICODE_WORD_RE.findall(_THOUSANDS_GROUP_RE.sub("", s.translate(_APOSTROPHES)))
    if not raw_words:
        return False
    saw_allowed = saw_prep = cue_span_started = cue_span_closed = False
    seen_cue_stems: set[str] = set()
    for w_idx, raw_orig in enumerate(raw_words):
        raw_w, has_upper = raw_orig.casefold(), any(ch.isupper() for ch in raw_orig)
        for tok in _expand_contraction(raw_w):
            saw_prep = saw_prep or tok in _FOLLOWUP_PREPS
            if reject_proper_nouns and has_upper and (w_idx > 0 or not allow_initial_cap) and raw_orig != "I" and not (tok in _FOLLOWUP_NEGATIONS and raw_orig.isupper() and not saw_prep):
                return False
            if tok in _STOPWORDS or (allow_digits and tok.isdigit()):
                cue_span_closed = cue_span_closed or cue_span_started
                continue
            in_allowed = tok in allowed
            cue_ok = tok in extra_cues if exact_cues else any(_cue_prefix_match(tok, c) for c in extra_cues)
            if not (in_allowed or cue_ok):
                return False
            if reject_proper_nouns and not in_allowed:
                stem = _base_verb_stem(tok)
                if saw_prep or cue_span_closed or stem in seen_cue_stems or any(stem in p or p in stem for p in seen_cue_stems):
                    return False
                seen_cue_stems.add(stem)
                cue_span_started = True
            elif cue_span_started:
                cue_span_closed = True
            saw_allowed = True
    return saw_allowed or not require_allowed


def _followup_has_signal(
    text: str, extra_cues: Sequence[str] | frozenset[str] = (), *,
    exact_cues: bool = True, reject_proper_nouns: bool = False,
) -> bool:
    toks = _raw_token_seq(text)
    if not toks:
        return False
    cue_hit = any(t in _FOLLOWUP_SIGNAL_WORDS or (t in extra_cues if exact_cues else any(_cue_prefix_match(t, c) for c in extra_cues)) for t in toks)
    if not (cue_hit or any(t in _FOLLOWUP_NEGATIONS for t in toks)):
        return False
    return _followup_words_allowed(text, _FOLLOWUP_ALLOWED_TOKENS, extra_cues, require_allowed=False, exact_cues=exact_cues, reject_proper_nouns=reject_proper_nouns)


_FOLLOWUP_OBLIGATION_CUES: frozenset[str] = frozenset({"pay", "pays", "paid", "paying", "buy", "buys", "bought", "buying", "purchase", "purchases", "purchased", "purchasing", "subscribe", "subscribes", "subscribed", "subscription", "subscriptions", "upgrade", "upgrades", "upgraded", "upgrading", "fee", "fees", "cost", "costs", "charge", "charges", "charged", "license", "licenses", "licensed", "add-on", "addon", "extra", "separately", "require", "requires", "required", "must"})
_ELLIPTICAL_FOLLOWUP_STARTS: frozenset[str] = frozenset({"requires", "require", "required", "costs", "cost", "charges", "charge", "charged", "needs", "need", "sold", "billed", "priced", "must"})
_DEPENDENCY_MODIFIERS: frozenset[str] = frozenset({"extra", "additional", "separately", "separate", "add-on", "addon", "upgrade", "upgrades", "upgraded", "upgrading"})
_FOLLOWUP_FINANCIAL_ALLOWED: frozenset[str] = _FOLLOWUP_ALLOWED_TOKENS | _FOLLOWUP_OBLIGATION_CUES | _DEPENDENCY_MODIFIERS | frozenset({"customer", "customers", "user", "users", "team", "teams", "client", "clients", "tier", "tiers", "account", "accounts", "seat", "seats"})
_PRE_STOP_WORDS: frozenset[str] = _FOLLOWUP_NEGATIONS | _FAST_STOP_WORDS | _FOLLOWUP_OBLIGATION_CUES | _DEPENDENCY_MODIFIERS


_SPEAKER_CONTRACTION = re.compile(r"\b(i|we)'(m|re|ve)\b")
_SPEAKER_CONTRACTION_WORDS = {"m": "am", "re": "are", "ve": "have"}
_ZERO_COUNT = re.compile(
    r"^(?:i|we) (?:(?:have|had)(?: (?:got|had))?|got) (?:0|zero) (?!downtime\b)[a-z]"
)
_SPEAKER_REMOVAL_VERBS: frozenset[str] = frozenset({
    "removed", "dropped", "withdrew", "withdrawn", "retracted",
})
_SPEAKER_INCLUSION_VERBS: frozenset[str] = frozenset({
    "include", "included", "including", "offer", "offered", "offering",
    "provide", "provided", "providing", "support", "supported", "supporting",
    "cover", "covered", "covering",
})
_SPEAKER_CORRECTION_VERBS: frozenset[str] = _SPEAKER_REMOVAL_VERBS | _SPEAKER_INCLUSION_VERBS
_SPEAKER_AUXILIARIES: frozenset[str] = frozenset({
    "am", "are", "is", "was", "were",
    "have", "had", "do", "does", "did", "ever", "actually", "already",
    "still", "been", "yet", "really", "both", "all", "very", "dead", "so",
    "totally", "clearly", "quite", "completely", "absolutely", "definitely",
})
_DEMONSTRATIVE_SUBJECTS: frozenset[str] = frozenset({"that", "this", "those", "these"})
_RETRACTION_PREDICATES: frozenset[str] = frozenset(
    {"withdrawn", "retracted", "wrong", "incorrect", "false"}
)

# A concrete object named as the subject of a withdrawal is a separate subject;
# every other noun is read as a reference to the prior claim itself (hold).
_SEPARATE_SUBJECT_NOUNS: frozenset[str] = frozenset({
    "invoice", "contract", "order", "ticket", "booking", "shipment",
    "delivery", "payment", "refund", "purchase", "quote", "account",
    "asset", "building", "server", "device", "vehicle", "job", "task",
    "request", "document",
})


def _expand_speaker_contractions(text: str) -> str:
    return _SPEAKER_CONTRACTION.sub(
        lambda m: f"{m[1]} {_SPEAKER_CONTRACTION_WORDS[m[2]]}", text
    )


def _names_concrete_object(words: Sequence[str]) -> bool:
    for word in words:
        if not word.isalpha():
            continue
        key = word[:-1] if word.endswith("s") and len(word) > 3 else word
        if word in _SEPARATE_SUBJECT_NOUNS or key in _SEPARATE_SUBJECT_NOUNS:
            return True
    return False


def _wrongness_holds(toks: Sequence[str]) -> bool:
    for idx, tok in enumerate(toks):
        if tok not in {"wrong", "incorrect", "mistaken"}:
            continue
        tail = toks[idx + 1:]
        # "wrong about the invoice" names a separate object; anything else holds.
        return not (tail and tail[0] in (_FOLLOWUP_PREPS | {"about"})
                    and _names_concrete_object(tail[1:]))
    return False


def _speaker_retraction_holds(tokens: Sequence[str]) -> bool:
    """True when a first-person sentence retracts the prior claim itself."""
    if not tokens or tokens[0] not in {"i", "we"}:
        return False
    toks = list(tokens[1:])
    # Strip auxiliaries and negations in any order: perfect aspect, "never did",
    # "did not actually", "no longer".
    negated = False
    while toks:
        head = toks[0]
        if head in _SPEAKER_AUXILIARIES:
            toks = toks[1:]
        elif head in {"not", "never"}:
            negated = True
            toks = toks[1:]
        elif head == "no" and len(toks) > 1 and toks[1] == "longer":
            negated = True
            toks = toks[2:]
        else:
            break
    if toks and toks[0] in {"wrong", "incorrect", "mistaken"}:
        # "not wrong" agrees with the claim; it is not a retraction.
        return not negated and _wrongness_holds(toks)
    if not toks or toks[0] not in _SPEAKER_CORRECTION_VERBS:
        return False
    if toks[0] in _SPEAKER_INCLUSION_VERBS and not negated:
        return False
    if len(toks) < 2 or toks[1] not in {"that", "this", "it"}:
        return False
    # "removed that invoice" names a separate object; anything else holds.
    return not _names_concrete_object(toks[2:3])


def _retraction_subject(tokens: Sequence[str]) -> tuple[str, list[str]] | None:
    if len(tokens) < 4 or tokens[0] not in _DEMONSTRATIVE_SUBJECTS:
        return None
    noun = tokens[1]
    for i in range(2, len(tokens) - 1):
        if tokens[i] not in {"is", "was", "are", "were"}:
            continue
        if tokens[i + 1] not in _RETRACTION_PREDICATES:
            continue
        middle = tokens[2:i]
        if middle and middle[0] not in (_FOLLOWUP_PREPS | {"about"}):
            return None
        return noun, list(tokens[i + 2:])
    return None


def _separate_subject(noun: str, scope: Sequence[str]) -> bool:
    """Distinguish 'that invoice was withdrawn' from 'that claim was wrong'."""
    # A reference to the claim itself needs an explicit, separate subject.
    if noun in {"claim", "claims", "statement", "statements", "assertion", "assertions"}:
        if (len(scope) != 3 or scope[0] not in (_FOLLOWUP_PREPS | {"about"})
                or scope[1] not in _OPT_QUAL_DETS):
            return False
        noun = scope[2]
    elif scope:
        return False
    key = noun[:-1] if noun.endswith("s") and len(noun) > 3 else noun
    return noun.isalpha() and (noun in _SEPARATE_SUBJECT_NOUNS or key in _SEPARATE_SUBJECT_NOUNS)


def _is_followup_continuation(
    turn: str, other_entities: Sequence[str],
    extra_cues: Sequence[str] | frozenset[str] = (), *, for_disclosure: bool = True,
    sibling_part_names: frozenset[str] = frozenset(),
) -> bool:
    """True ONLY when an unanchored follow-up turn structurally depends on the prior turn.
    ``for_disclosure=True`` requires every sentence; ``False`` (abstention only) needs the opener."""
    raw = str(turn or "").strip()
    if not raw or (for_disclosure and any(n and _contains_anchor(raw, n) for n in other_entities)):
        return False
    low = _normalize_width_and_fold(raw).replace("\u2019", "'").strip()
    has_digit, non_empty_sents = any(ch.isdigit() for ch in low), [(sc, sd) for sc, sd in _split_sentences(raw) if sc.strip()]
    if not non_empty_sents:
        return False

    def _strip_leading_adverb(raw_s: str, low_s: str) -> tuple[str, str, bool]:
        for adv in _DISCOURSE_ADVERBS:
            if _starts_with_opener(low_s, (adv,)):
                after_low = low_s[len(adv):].lstrip(" ,;:-—–")
                if not _strip_sent_punct(after_low):
                    return "", "", True
                return (raw_s, low_s, False) if _normalize_width_and_fold(raw_s[:len(adv)]) != adv else (raw_s[len(adv):].lstrip(" ,;:-—–"), after_low, False)
        return raw_s, low_s, False

    def _has_conditional_remainder(raw_s: str, low_s: str) -> tuple[bool, str, str]:
        for op in _CONDITIONAL_OPENERS:
            if _starts_with_opener(low_s, (op,)):
                after_low = low_s[len(op):].lstrip(" ,;:-—–")
                if not _strip_sent_punct(after_low):
                    return False, "", ""
                return True, (raw_s[len(op):].lstrip(" ,;:-—–") if _normalize_width_and_fold(raw_s[:len(op)]) == op else after_low), after_low
        return False, "", ""

    def _other_entities_are_qualifying_only(raw_clause: str) -> bool:
        other_hits = [n for n in other_entities if n and _contains_anchor(raw_clause, n)]
        if not other_hits:
            return True
        norm_clause = _norm_ws_fold(raw_clause)
        sibling_folds = {_fold(sn) for sn in sibling_part_names} if sibling_part_names else set()
        sibling_norms = frozenset(k for sn in sibling_part_names if (k := _norm_anchor_key(sn))) if sibling_part_names else frozenset()
        non_sibling_norms = frozenset(k for n in other_entities if n and _fold(n) not in sibling_folds and (k := _norm_anchor_key(n))) if sibling_part_names else frozenset()
        spans: list[tuple[int, int, str]] = []
        for name in other_hits:
            if not (key := _norm_anchor_key(name)):
                continue
            matched_any, pos = False, norm_clause.find(key)
            while pos >= 0:
                if _anchor_boundary(norm_clause, pos, pos + len(key)):
                    matched_any = True
                    spans.append((pos, pos + len(key), name))
                pos = norm_clause.find(key, pos + 1)
            if not matched_any:
                return False
        if not spans:
            return True
        spans.sort(key=lambda x: (x[0], -x[1]))
        merged: list[tuple[int, int, bool]] = []
        for p, e, n in spans:
            sib = _fold(n) in sibling_folds
            if merged and p < merged[-1][1]:
                ms, me, msib = merged[-1]
                if e > me or (p == ms and e == me):
                    merged[-1] = (ms, max(me, e), msib or sib)
            else:
                merged.append((p, e, sib))
        before, in_ent, prep_state = [], set(), [0, -1, [], False, False, False]
        prev_off, cap_words, checked_prep, km_cache = 0, None, -1, {}
        prev_prep = prev_coord = prev_sib_coord = -1
        for pos, end, is_sib in merged:
            before.extend(_raw_token_seq(norm_clause[prev_off:pos].translate(_COORD_PUNCT_TRANS)))
            k = len(before) - 1
            while k >= 0 and k not in in_ent and (before[k] in _QUAL_COORD_MODS or _is_ly_adverb(before[k])):
                k -= 1
            if k < 0:
                return False
            last_coord_idx = -1
            if k not in in_ent and before[k] in _QUALIFYING_PREPS:
                if not all(t in _QUAL_PRE_MODS or _is_ly_adverb(t) for t in before[k + 1 :]):
                    return False
                prev_prep = prev_coord = prev_sib_coord = -1
            else:
                last_coord_idx, k = k, _step_coord(before, k)
                if k < -1 or any(t in in_ent for t in range(k + 1, last_coord_idx + 1)):
                    return False
                while k >= 0 and (k in in_ent or before[k] not in _QUALIFYING_PREPS):
                    if k == prev_coord:
                        k = prev_prep
                        break
                    if k not in in_ent:
                        nk = _step_coord(before, k)
                        if nk >= -1 and not any(t in in_ent for t in range(nk + 1, k + 1)):
                            k = nk
                            continue
                        if before[k] in _PP_BOUNDARY_STOPS or before[k] in extra_cues:
                            break
                    k -= 1
                if k < 0 or k in in_ent or before[k] not in _QUALIFYING_PREPS:
                    return False
            if k != checked_prep and _prep_embedded_in_sibling_object(before, k, extra_cues, prep_state):
                return False
            checked_prep = k
            if last_coord_idx >= 0:
                if cap_words is None:
                    cap_words = frozenset(w.casefold() for w in _UNICODE_WORD_RE.findall(raw_clause) if any(c.isupper() for c in w))
                base = (prev_sib_coord if is_sib else prev_coord) if k == prev_prep else -1
                scan_from = base + 1 if base >= 0 else 0
                if scan_from <= last_coord_idx and _has_intervening_predicate(raw_clause, before, k, last_coord_idx, target_is_sibling_part=is_sib, sibling_norms=sibling_norms, non_sibling_norms=non_sibling_norms, in_ent=in_ent, cap_words=cap_words, scan_from=scan_from, km_cache=km_cache, pre_flags=(prep_state[3], prep_state[4], prep_state[5])):
                    return False
                prev_sib_coord = last_coord_idx if is_sib else (-1 if k != prev_prep else prev_sib_coord)
                prev_prep, prev_coord = k, last_coord_idx
            tok_s, prev_off = len(before), end
            before.extend(_raw_token_seq(norm_clause[pos:end].translate(_COORD_PUNCT_TRANS)))
            in_ent.update(range(tok_s, len(before)))
        return True

    def _is_bare_anaphor_retraction(rem_raw: str, rem_low: str, stoks: Sequence[str], oblig_hits: set[str], pos_ok: bool) -> bool:
        if not (pos_ok and _starts_with_opener(rem_low, _BARE_ANAPHOR_OPENERS)):
            return False
        has_cue, has_neg, has_non_neg_stop = any(t in _FOLLOWUP_SIGNAL_WORDS or any(_cue_prefix_match(t, c) for c in extra_cues) for t in stoks), any(t in _FOLLOWUP_NEGATIONS for t in stoks), any(t in (_FAST_STOP_WORDS - _FOLLOWUP_NEGATIONS) for t in stoks)
        has_dep_oblig = (bool(set(stoks) & _DEPENDENCY_MODIFIERS) or "$" in rem_raw) and (bool(oblig_hits) or any(t in _ELLIPTICAL_FOLLOWUP_STARTS for t in stoks))
        return (_followup_has_signal(rem_raw, extra_cues, exact_cues=False) or (has_neg and has_cue) or has_non_neg_stop or has_dep_oblig) and _other_entities_are_qualifying_only(rem_raw)

    def _parse_recognized_colon(chunk: str, clow: str, m_col: re.Match[str], *, exact_cues: bool) -> tuple[str, str, list[str]] | None:
        if clow[:m_col.start()].strip() not in {"correction", "update", "note"}:
            return None
        if not (body := clow[m_col.end():].strip()) or _has_colon_like(body):
            return None
        if not (words := _UNICODE_WORD_RE.findall(body.translate(_APOSTROPHES))) or words[0] not in _CORRECTION_ANAPHOR_WORDS:
            return None
        body_toks = _raw_token_seq(body)
        if not ("$" in body or any(t in _FOLLOWUP_SIGNAL_WORDS or t in _FOLLOWUP_NEGATIONS or t in _FOLLOWUP_OBLIGATION_CUES or (t in extra_cues if exact_cues else any(_cue_prefix_match(t, c) for c in extra_cues)) for t in body_toks)):
            return None
        m_col_raw = _COLON_LIKE_RE.search(chunk)
        return (chunk[m_col_raw.end():].strip() if m_col_raw is not None else body), body, body_toks

    def _starts_with_structural_abstain(rem_raw: str, rem_low: str, stoks: Sequence[str], oblig_hits: set[str], pos_ok: bool) -> bool:
        rem_s = rem_raw.strip()
        return (pos_ok and _has_conditional_remainder(rem_raw, rem_low)[0]) or (bool(rem_s) and rem_s[0].isalpha() and bool(oblig_hits) and bool(stoks) and stoks[0] in _ELLIPTICAL_FOLLOWUP_STARTS) or _is_bare_anaphor_retraction(rem_raw, rem_low, stoks, oblig_hits, pos_ok)

    def _sent_abstains(s_idx: int, chunk: str, delim: str) -> bool:
        clow = _normalize_width_and_fold(chunk).translate(_APOSTROPHES).strip()
        if not clow:
            return False
        sent_has_digit, pos_ok = any(ch.isdigit() for ch in clow), s_idx == 0 or not has_digit
        m_col = _COLON_LIKE_RE.search(clow)
        # A speaker can retract a statement without naming either endpoint.
        # This only vetoes the fast path. Disclosure still needs its own evidence.
        header = clow[:m_col.start()].strip() if m_col else ""
        labeled = header in {"correction", "update", "note"}
        body = clow[m_col.end():].strip() if m_col and labeled else clow
        if body.startswith(("that ", "this ", "those ", "these ")):
            subject = _retraction_subject(_raw_token_seq(body))
            if subject is not None:
                return not _separate_subject(*subject)
        speaker_body = _strip_leading_adverb(body, body)[0]
        if speaker_body.startswith(("i ", "we ")) or _SPEAKER_CONTRACTION.match(speaker_body):
            speaker = _expand_speaker_contractions(speaker_body)
            if (_speaker_retraction_holds(_raw_token_seq(speaker))
                    or _ZERO_COUNT.match(_norm_ws_fold(speaker))):
                return True
        if m_col is not None:
            if labeled:
                parsed = _parse_recognized_colon(chunk, clow, m_col, exact_cues=False)
                return parsed is not None and _other_entities_are_qualifying_only(parsed[0])
            m_col_raw = _COLON_LIKE_RE.search(chunk)
            pre_raw = chunk[:m_col_raw.start()].strip() if m_col_raw is not None else chunk[:m_col.start()].strip()
            pre_raw, pre_low, is_bare = _strip_leading_adverb(pre_raw, header)
            if is_bare:
                return False
            pre_stoks = _raw_token_seq(pre_raw)
            return _starts_with_structural_abstain(pre_raw, pre_low, pre_stoks, {t for t in pre_stoks if t in _FOLLOWUP_OBLIGATION_CUES}, pos_ok)
        rem_raw, rem_low, is_bare = _strip_leading_adverb(chunk.strip(), clow)
        if is_bare:
            return pos_ok and not any(name and _contains_anchor(chunk, name) for name in other_entities)
        stoks, chunk_s = _raw_token_seq(rem_raw), rem_raw.strip()
        oblig_hits = {t for t in stoks if t in _FOLLOWUP_OBLIGATION_CUES}
        if _starts_with_structural_abstain(rem_raw, rem_low, stoks, oblig_hits, pos_ok):
            return True
        tail_match = (_strip_sent_punct(rem_low) in _BARE_FRAGMENT_PHRASES and pos_ok) or (pos_ok and not sent_has_digit and not _has_question_mark(delim) and 1 <= len(stoks) <= 2 and _sentence_is_contested(rem_raw, delim)) or (bool(chunk_s) and chunk_s[0].isalpha() and bool(oblig_hits) and bool((mod_hits := set(stoks) & _DEPENDENCY_MODIFIERS) and (oblig_hits - mod_hits)) and _followup_words_allowed(rem_raw, _FOLLOWUP_FINANCIAL_ALLOWED, (), allow_digits=True, exact_cues=False))
        return tail_match and not any(name and _contains_anchor(chunk, name) for name in other_entities)

    def _sent_disclosable(s_idx: int, chunk: str, delim: str) -> bool:
        clow = _normalize_width_and_fold(chunk).replace("\u2019", "'").strip()
        if not clow:
            return False
        sent_has_digit, pos_ok = any(ch.isdigit() for ch in clow), s_idx == 0 or not has_digit
        m_col = _COLON_LIKE_RE.search(clow)
        if m_col is not None:
            parsed = _parse_recognized_colon(chunk, clow, m_col, exact_cues=True)
            if parsed is None:
                return False
            body_raw, body, body_toks = parsed
            return _followup_has_signal(body_raw, extra_cues, exact_cues=True, reject_proper_nouns=True) or (
                ("$" in body or any(t in _FOLLOWUP_OBLIGATION_CUES for t in body_toks))
                and _followup_words_allowed(body_raw, _FOLLOWUP_FINANCIAL_ALLOWED, (), allow_digits=True, exact_cues=True, reject_proper_nouns=True)
            )
        rem_raw, rem_low, is_bare = _strip_leading_adverb(chunk.strip(), clow)
        if is_bare:
            return pos_ok
        if pos_ok:
            is_cond, cond_rem_raw, _cond_rem_low = _has_conditional_remainder(rem_raw, rem_low)
            if is_cond:
                return _followup_words_allowed(cond_rem_raw, _FOLLOWUP_FINANCIAL_ALLOWED, (), allow_digits=True, exact_cues=True, reject_proper_nouns=True, allow_initial_cap=False)
        stoks, chunk_s = _raw_token_seq(rem_raw), rem_raw.strip()
        oblig_hits = {t for t in stoks if t in _FOLLOWUP_OBLIGATION_CUES}
        if chunk_s and chunk_s[0].isalpha() and oblig_hits and stoks and stoks[0] in _ELLIPTICAL_FOLLOWUP_STARTS:
            return _followup_words_allowed(rem_raw, _FOLLOWUP_FINANCIAL_ALLOWED, (), allow_digits=True, exact_cues=True, reject_proper_nouns=True)
        if _starts_with_opener(rem_low, _BARE_ANAPHOR_OPENERS) and pos_ok and _followup_has_signal(rem_raw, extra_cues, exact_cues=True, reject_proper_nouns=True):
            return True
        if _strip_sent_punct(rem_low) in _BARE_FRAGMENT_PHRASES and pos_ok:
            return True
        if pos_ok and not sent_has_digit and not _has_question_mark(delim) and _sentence_is_contested(rem_raw, delim) and 1 <= len(stoks) <= 2:
            return _followup_words_allowed(rem_raw, _FOLLOWUP_ALLOWED_TOKENS, extra_cues, exact_cues=True, reject_proper_nouns=True)
        if not chunk_s or not chunk_s[0].isalpha() or not oblig_hits:
            return False
        if not _followup_words_allowed(rem_raw, _FOLLOWUP_FINANCIAL_ALLOWED, (), allow_digits=True, exact_cues=True, reject_proper_nouns=True):
            return False
        mod_hits = set(stoks) & _DEPENDENCY_MODIFIERS
        return bool(mod_hits and (oblig_hits - mod_hits))

    if for_disclosure:
        return all(_sent_disclosable(i, sc, sd) for i, (sc, sd) in enumerate(non_empty_sents))
    return any(_sent_abstains(i, sc, sd) for i, (sc, sd) in enumerate(non_empty_sents))


_WS_RE = re.compile(r"\s+")
_WIDTH_TRANSLATE_TABLE: dict[int, str] = {
    _cp: "".join(chr(int(_part, 16)) for _part in _decomp.split()[1:])
    for _cp in range(0x0080, 0x10000)
    if (_decomp := unicodedata.decomposition(chr(_cp))).startswith(("<wide> ", "<narrow> "))
}
_WIDTH_CHAR_RE = re.compile(r"[\u3000\uff01-\uffee]")
_SLOW_SENT_KEY_RE = re.compile(
    r"[\n\u00df\u0149\u017f\u037e\u1e97\u1e9e\ufb01-\ufb06\u3000\uff01-\uffee]"
)
_EMPTY_INT_SET: frozenset[int] = frozenset()


def _normalize_width_and_fold(text: object) -> str:
    """Map only ``<wide>``/``<narrow>`` forms, compose NFC, and casefold.

    Unlike NFKC, this normalizes full-width ASCII (``ＡＩ`` -> ``ai``) and
    half-width kana (``ｶﾞ`` -> ``ガ``) without collapsing symbols such as
    circled letters (``ⒶⒾ``) or superscripts (``²``).
    """
    s = str(text or "")
    if s.isascii():
        return s.casefold()
    if _WIDTH_CHAR_RE.search(s):
        s = s.translate(_WIDTH_TRANSLATE_TABLE)
    return unicodedata.normalize("NFC", s).casefold()


def _norm_ws_fold(text: object) -> str:
    """Width-normalize, NFC-compose, casefold, and collapse whitespace runs."""
    return _WS_RE.sub(" ", _normalize_width_and_fold(text))


def _norm_anchor_key(anchor: object) -> str:
    """Canonical anchor key for substring matching inside ``_norm_ws_fold`` text."""
    return _norm_ws_fold(anchor).strip()


@dataclass(frozen=True, slots=True)
class _PreparedTurn:
    raw_turn: str
    turn: str
    norm_turn: str
    raw_norm_turn: str
    encoded_len: int
    sentence_keys: frozenset[str]
    sentences: tuple[tuple[str, str, str, frozenset[str]], ...]
    is_contested: bool
    has_turn_anaphora: bool


def _prepare_source_turns(
    source_turns: Sequence[str] | None,
    *,
    protected_names: Sequence[str] = (),
) -> list[_PreparedTurn]:
    """Pre-normalize and pre-parse non-blank source turns once per dispatch."""
    if not source_turns:
        return []
    prepared: list[_PreparedTurn] = []
    turn_anaphora = CONTAINMENT_ANAPHORA | {"that", "this"}
    sent_cache: dict[tuple[str, str], tuple[str, frozenset[str], bool, bool, str]] = {}
    for raw in source_turns:
        raw_turn = str(raw or "")
        turn = raw_turn.strip()
        if not turn:
            continue
        collapsed = _SINGLE_NEWLINE_RE.sub(" ", turn) if "\n" in turn else turn
        norm_raw = _normalize_width_and_fold(turn)
        norm_turn = _WS_RE.sub(" ", norm_raw)
        raw_norm_turn = norm_turn if raw_turn == turn else _norm_ws_fold(raw_turn)
        encoded_len = len(json.dumps(raw_turn, ensure_ascii=False))
        keys: set[str] = set()
        full_key = _normalize_sentence_key(collapsed)
        if full_key:
            keys.add(full_key)
        sents: list[tuple[str, str, str, frozenset[str]]] = []
        contested = False
        has_anaph = False
        for chunk, delim in _split_sentences(
            collapsed, initialism_boundaries=True, protected_names=protected_names
        ):
            if not chunk.strip():
                continue
            cache_key = (chunk, delim)
            cached_sent = sent_cache.get(cache_key)
            if cached_sent is None:
                ck = _normalize_sentence_key(chunk)
                ck_full = (ck + ("?" if _has_question_mark(delim) else "")) if ck else ""
                stoks = frozenset(_raw_token_seq(chunk))
                s_anaph = bool(stoks & turn_anaphora)
                s_contested = _sentence_is_contested(chunk, delim)
                sc_norm = _norm_ws_fold(chunk)
                cached_sent = (ck_full, stoks, s_contested, s_anaph, sc_norm)
                sent_cache[cache_key] = cached_sent
            ck_full, stoks, s_contested, s_anaph, sc_norm = cached_sent
            if ck_full:
                keys.add(ck_full)
            if s_anaph:
                has_anaph = True
            if s_contested:
                contested = True
            sents.append((chunk, delim, sc_norm, stoks))
        prepared.append(_PreparedTurn(
            raw_turn, turn, norm_turn, raw_norm_turn, encoded_len,
            frozenset(keys), tuple(sents), contested, has_anaph,
        ))
    return prepared


def _turns_matching_anchor(
    norm_anchor: str,
    prepared_turns: Sequence[_PreparedTurn],
    anchor_turn_cache: dict[str, frozenset[int]],
) -> frozenset[int]:
    if not norm_anchor or not _has_word_char(norm_anchor):
        return _EMPTY_INT_SET
    cached = anchor_turn_cache.get(norm_anchor)
    if cached is not None:
        return cached
    hits = frozenset(
        i for i, pt in enumerate(prepared_turns)
        if _contains_anchor_precomputed(pt.norm_turn, norm_anchor)
    )
    anchor_turn_cache[norm_anchor] = hits
    return hits


def _turns_fit_budget(turns: Sequence[str]) -> bool:
    if not turns:
        return False
    total = 0
    prev: str | None = None
    for raw_turn in turns:
        t = str(raw_turn or "")
        if not t.strip() or t == prev:
            continue
        prev = t
        total += len(json.dumps(t, ensure_ascii=False)) + (1 if total else 0)
        if total > _MAX_CHOICE_PASSAGE_CHARS:
            return False
    return total > 0


_DOWNTIME_QUALIFIER = re.compile(
    r" (has|with) (?:0|zero) downtime"
    r"(?:,? (?:even )?as (?:(?:the|a|an) )?(?:\w+ )?(?:spikes|rises|grows|increases))?\.?$"
)


def _only_downtime_detail(turn: str, original: str, part: object) -> bool:
    """A performance metric can qualify the same assertion without replacing it."""
    text = _norm_ws_fold(turn).strip()
    match = _DOWNTIME_QUALIFIER.search(text)
    if not match:
        return False
    subject = text[:match.start()].strip().removesuffix(",").strip()
    if match[1] == "has":
        return subject == _norm_anchor_key(part)
    return subject == _norm_ws_fold(original).strip().removesuffix(".")


def _relevant_turns_for(
    source_turns: Sequence[str] | None,
    anchors: Sequence[str],
    other_entities: Sequence[str],
    *,
    cand_names: Sequence[str] = (),
    extra_cues: Sequence[str] | frozenset[str] = (),
    prepared_turns: Sequence[_PreparedTurn] | None = None,
    anchor_turn_cache: dict[str, frozenset[int]] | None = None,
) -> tuple[list[str], list[str]]:
    """Return ``(relevant_turns, extra_continuation_turns)`` for an anchored choice."""
    if source_turns is None and prepared_turns is None:
        return [], []
    pturns = (
        list(prepared_turns)
        if prepared_turns is not None
        else _prepare_source_turns(source_turns)
    )
    valid_anchors = [str(a).strip() for a in anchors if str(a or "").strip()]
    if not pturns or not valid_anchors:
        return [], []
    cache = anchor_turn_cache if anchor_turn_cache is not None else {}
    anchored_set: set[int] = set()
    seen_anchor_keys: set[str] = set()
    for anchor in valid_anchors:
        ak = _norm_anchor_key(anchor)
        if not ak or ak in seen_anchor_keys:
            continue
        seen_anchor_keys.add(ak)
        anchored_set |= _turns_matching_anchor(ak, pturns, cache)
    if cand_names:
        cand_norms = [na for cn in cand_names if (na := _norm_anchor_key(cn)) and _has_word_char(na)]
        other_norms = [na for on in other_entities if (na := _norm_anchor_key(on)) and _has_word_char(na)]
        turn_anaphora = CONTAINMENT_ANAPHORA | {"that", "this"}
        cand_hit_idxs: set[int] = set()
        for cn in cand_norms:
            cand_hit_idxs |= _turns_matching_anchor(cn, pturns, cache)
        for i in sorted(cand_hit_idxs - anchored_set):
            pt = pturns[i]
            if not pt.has_turn_anaphora:
                continue
            if any(_contains_anchor_precomputed(pt.norm_turn, on) for on in other_norms):
                continue
            if any(
                (stoks & turn_anaphora)
                and any(_contains_anchor_precomputed(sc_norm, cn) for cn in cand_norms)
                for _sc, _sd, sc_norm, stoks in pt.sentences
            ):
                anchored_set.add(i)
    anchored_idx = sorted(anchored_set)
    selected_idx = set(anchored_idx)
    extra_idx: set[int] = set()
    followup_cache: dict[str, bool] = {}
    for i in anchored_idx:
        j = i + 1
        while j < len(pturns) and j not in selected_idx:
            raw_t = pturns[j].raw_turn
            is_fu = followup_cache.get(raw_t)
            if is_fu is None:
                is_fu = _is_followup_continuation(raw_t, other_entities, extra_cues)
                followup_cache[raw_t] = is_fu
            if is_fu:
                selected_idx.add(j)
                extra_idx.add(j)
                j += 1
            else:
                break
    ordered = sorted(selected_idx)
    relevant: list[str] = []
    for i in ordered:
        turn = pturns[i].raw_turn
        if not relevant or relevant[-1] != turn:
            relevant.append(turn)
    extra = [pturns[i].raw_turn for i in sorted(extra_idx)]
    return relevant, extra


def _quote_anchor_disclosable(
    quote_text: str, endpoint_names: Sequence[str], other_names: Sequence[str],
    prepared_turns: Sequence[_PreparedTurn] | None, anchor_turn_cache: dict[str, frozenset[int]],
    extra_cues: Sequence[str] | frozenset[str] = (), *, turn_disclosable_cache: dict[str, bool] | None = None,
) -> bool:
    """True when ``quote_text`` may safely anchor into ``source_turns``.

    Endpoint-bearing quotes always anchor directly. Unanchored quotes may
    anchor only when every matching source turn is endpoint-bearing or safely
    disclosable as a follow-up continuation; otherwise the quote remains in
    ``required_quotes`` only and cannot promote a private sibling turn.
    """
    if any(ep and _contains_anchor(quote_text, ep) for ep in endpoint_names):
        return True
    if prepared_turns is None:
        return True
    matched_idxs = _turns_matching_anchor(
        _norm_anchor_key(quote_text), prepared_turns, anchor_turn_cache
    )
    if not matched_idxs:
        return False
    checked_turns: set[str] = set()
    for m_idx in matched_idxs:
        raw_turn = prepared_turns[m_idx].raw_turn
        if raw_turn in checked_turns:
            continue
        checked_turns.add(raw_turn)
        if any(ep and _contains_anchor(raw_turn, ep) for ep in endpoint_names):
            continue
        ok = turn_disclosable_cache.get(raw_turn) if turn_disclosable_cache is not None else None
        if ok is None:
            ok = _is_followup_continuation(raw_turn, other_names, extra_cues, for_disclosure=True)
            if turn_disclosable_cache is not None:
                turn_disclosable_cache[raw_turn] = ok
        if not ok:
            return False
    return True


_ACTIVE_TRANS_VERBS: frozenset[str] = _FAST_VERB_CUES | frozenset({"exclude", "excludes", "excluding", "lack", "lacks", "lacking", "omit", "omits", "omitting", "drop", "drops", "dropping", "remove", "removes", "removing", "missing", "without", "grant", "grants", "granting", "support", "supports", "supporting", "including", "offering", "providing", "bundling", "containing", "delivering", "shipping"})
_CLAUSE_PRED_STOPS: frozenset[str] = frozenset({"is", "are", "was", "were", "be", "been", "do", "does", "did", "will", "would", "can", "could", "should", "may", "might", "must", "included", "contained", "bundled", "offered", "provided", "delivered", "embedded", "shipped", "excluded", "omitted", "dropped", "removed", "used", "applied", "available", "supported", "retired", "deprecated", "disabled", "discontinued", "canceled", "cancelled", "retracted", "withdrawn", "but", "if", "when", "unless", "while", "because", "since"})
_OBJ_ADVERBS: frozenset[str] = frozenset({"anymore", "only", "still", "yet", "now", "here", "there", "ever", "also", "even", "just", "today", "tomorrow", "tonight", "yesterday", "later", "earlier", "either", "instead", "otherwise", "too", "again", "often", "very", "most", "soon", "already", "always", "never"})
_ADV_BIGRAMS: frozenset[tuple[str, str]] = frozenset({("by", "default"), ("any", "longer"), ("no", "longer"), ("any", "more"), ("no", "more"), ("at", "all"), ("right", "now"), ("right", "away"), ("as", "standard"), ("so", "far")})
_DEMON_PRONOUN_FOLLOWERS: frozenset[str] = _QUALIFYING_PREPS | _FOLLOWUP_PREPS | frozenset({"without", "until", "since", "while", "when", "unless", "if", "as", "this", "that", "these", "those"})
_TIME_DETS: frozenset[str] = frozenset({"this", "that", "these", "those", "next", "last", "every", "each", "all"})
_TIME_MODS: frozenset[str] = frozenset({"fiscal", "calendar", "coming", "upcoming", "past", "current", "previous", "prior", "following"})
_WEEKDAYS: frozenset[str] = frozenset({"monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"})
_DAYPARTS: frozenset[str] = frozenset({"morning", "mornings", "afternoon", "afternoons", "evening", "evenings", "night", "nights", "noon", "midnight"})
_TIME_UNITS: frozenset[str] = _WEEKDAYS | _DAYPARTS | frozenset({"day", "days", "week", "weeks", "month", "months", "quarter", "quarters", "year", "years", "time", "weekday", "weekdays", "weekend", "weekends", "spring", "summer", "fall", "autumn", "winter", "q1", "q2", "q3", "q4", "january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november", "december", "jan", "feb", "mar", "apr", "jun", "jul", "aug", "sep", "sept", "oct", "nov", "dec"})
_PP_BOUNDARY_STOPS: frozenset[str] = _CLAUSE_PRED_STOPS | (_ACTIVE_TRANS_VERBS - {"including"}) | frozenset({"apply", "applies", "comply", "imply", "multiply", "rely", "reply", "supply", "has", "have", "had", "belong", "belongs", "requires", "require", "required", "costs", "cost", "charges", "charge", "charged", "pays", "pay", "paid", "buys", "buy", "bought", "needs", "need", "sold", "billed", "priced", "uses", "use", "works", "work", "runs", "run", "i", "we", "he", "she", "it", "they", "who", "which", "what", "where", "how", "there", "then", "from", "with", "by", "into", "unlike", "instead", "rather", "though", "although", "whereas", "cannot", "as"})


def _consume_adverbs(seq: Sequence[str], idx: int, end: int | None = None) -> int:
    n = len(seq) if end is None else end
    while idx < n:
        if seq[idx] in _OBJ_ADVERBS or _is_ly_adverb(seq[idx]):
            idx += 1
        elif idx + 1 < n and (seq[idx], seq[idx + 1]) in _ADV_BIGRAMS:
            idx += 2
        elif idx + 1 < n and seq[idx] in _TIME_DETS:
            t = idx + 1 + (1 if idx + 2 < n and seq[idx + 1] in _TIME_MODS else 0)
            if t < n and seq[t] in _TIME_UNITS:
                idx = t + (2 if seq[t] in _WEEKDAYS and t + 1 < n and seq[t + 1] in _DAYPARTS else 1)
            else:
                break
        elif idx + 2 < n and seq[idx] == "any" and seq[idx + 1] in {"time", "day"} and seq[idx + 2] in {"soon", "now"}:
            idx += 3
        else:
            break
    return idx


def _prep_embedded_in_sibling_object(before: Sequence[str], k: int, extra_cues: Sequence[str] | frozenset[str] = (), state: list[Any] | None = None) -> bool:
    """True when qualifying prep ``before[k]`` belongs to an explicit sibling object (R14–R16)."""
    if before[k] == "to" and k > 0 and (before[k - 1] in {"belong", "belongs"} or before[k - 1] in extra_cues or any(_cue_prefix_match(before[k - 1], c) for c in extra_cues)):
        return True
    state = state if state is not None else [0, -1, [], False, False, False]
    p_scan, last_oblig_dep, verbs, pre_stop, pre_sig, pre_ed = state
    while p_scan < k:
        tok = before[p_scan]
        pre_stop, pre_sig, pre_ed = pre_stop or tok in _PRE_STOP_WORDS, pre_sig or tok in _FOLLOWUP_SIGNAL_WORDS, pre_ed or tok in {"was", "were"}
        if tok in _FOLLOWUP_OBLIGATION_CUES or tok in _DEPENDENCY_MODIFIERS:
            last_oblig_dep = p_scan
        if tok in _CLAUSE_PRED_STOPS:
            verbs.clear()
        else:
            is_v = (not (tok.endswith("ing") and p_scan > 0 and before[p_scan - 1] in _NP_COORDINATORS)) and (tok in _ACTIVE_TRANS_VERBS or (not tok.endswith(("ed", "en")) and (tok in extra_cues or any(_cue_prefix_match(tok, c) for c in extra_cues))))
            if is_v or tok in {"has", "have", "had"}:
                verbs.append((p_scan, is_v, -1))
        p_scan += 1
    state[0], state[1], state[3], state[4], state[5] = p_scan, last_oblig_dep, pre_stop, pre_sig, pre_ed
    keep: list[tuple[int, bool, int]] = []
    for idx in range(len(verbs) - 1, -1, -1):
        j, is_base_v, cached_m = verbs[idx]
        if not is_base_v and last_oblig_dep > j:
            continue
        if cached_m == -2:
            verbs[idx + 1 :] = keep[::-1]
            return False
        m = cached_m if cached_m >= 0 else _consume_adverbs(before, j + 1, k)
        if m >= k:
            keep.append((j, is_base_v, -1))
            continue
        if before[m] in _NP_COORDINATORS:
            continue
        if before[m] in {"it", "them"} or (before[m] in {"this", "that", "these", "those"} and (tail := _consume_adverbs(before, m + 1, k)) < k and (before[tail] in _DEMON_PRONOUN_FOLLOWERS or (tail + 1 < k and before[tail] == "out" and before[tail + 1] == "of"))):
            verbs[0 if is_base_v else idx :] = keep[::-1] if is_base_v else [(j, False, -2), *keep[::-1]]
            return False
        if before[m] in {"this", "that", "these", "those"} and tail >= k:
            verbs[0 if is_base_v else idx :] = [(j, is_base_v, m), *keep[::-1]]
            return False
        return True
    verbs[:] = keep[::-1]
    return False
_TRANSPARENT_BLOCK_TOKENS: frozenset[str] = _FAST_VERB_CUES | frozenset({"has", "have"}) | _FAST_STOP_WORDS | _FOLLOWUP_OBLIGATION_CUES | _FOLLOWUP_SIGNAL_WORDS | _FOLLOWUP_NEGATIONS


def _resets_followup_attribution(
    raw_text: str, norm_text: str, entity_norms: Sequence[str],
    extra_cues: Sequence[str] | frozenset[str] = (),
) -> bool:
    s = raw_text.strip()
    if not s:
        return False
    if (_has_colon_like(s) or "$" in s or _has_question_mark(s)
            or _has_framed_quote(s) or any(ch.isdigit() for ch in s)):
        return True
    if any(_contains_anchor_precomputed(norm_text, en) for en in entity_norms):
        return True
    return any(t in _TRANSPARENT_BLOCK_TOKENS or t in extra_cues for t in _raw_token_seq(s))


def _has_unincluded_followup_turn(
    relevant_turns: Sequence[str], prepared_turns: Sequence[_PreparedTurn] | None,
    prepared_idxs_by_raw: Mapping[str, Sequence[int]], other_names: Sequence[str],
    extra_cues: Sequence[str] | frozenset[str] = (), *, all_entity_norms: Sequence[str] | None = None,
    sibling_part_names: frozenset[str] = frozenset(),
) -> bool:
    """True when a follow-up turn follows a relevant turn before a competing assertion/subject."""
    if prepared_turns is None or not relevant_turns:
        return False
    relevant_set, n_turns = set(relevant_turns), len(prepared_turns)
    entity_norms = (
        all_entity_norms if all_entity_norms is not None
        else [k for n in other_names if (k := _norm_anchor_key(n)) and _has_word_char(k)]
    )
    visited_idxs: set[int] = set()
    checked_fu: dict[str, bool] = {}
    checked_reset: dict[str, bool] = {}
    for rt in relevant_set:
        for k_pt in prepared_idxs_by_raw.get(rt, ()):
            nxt_idx = k_pt + 1
            while nxt_idx < n_turns and nxt_idx not in visited_idxs:
                visited_idxs.add(nxt_idx)
                nxt_pt = prepared_turns[nxt_idx]
                nxt_turn = nxt_pt.raw_turn
                if nxt_turn in relevant_set:
                    break
                if checked_fu.setdefault(
                    nxt_turn, _is_followup_continuation(nxt_turn, other_names, extra_cues, for_disclosure=False, sibling_part_names=sibling_part_names)
                ):
                    return True
                if checked_reset.setdefault(
                    nxt_turn, _resets_followup_attribution(nxt_turn, nxt_pt.norm_turn, entity_norms, extra_cues)
                ):
                    break
                nxt_idx += 1
    return False


def _scan_attributed_followups(
    item_texts: Mapping[int, Mapping], pair_idxs: Sequence[int] | set[int],
    entity_norms: Sequence[str], extra_cues: Sequence[str] | frozenset[str],
    fu_abstain: Callable[[str], bool], *,
    fu_disclose: Callable[[str], bool] | None = None, include_tagged: bool = True,
    evidence_idxs: set[int] | frozenset[int] = frozenset(),
) -> tuple[set[int], bool]:
    disclosable: set[int] = set()
    undisclosable = False
    visited_j: set[int] = set()
    reset_cache: dict[str, bool] = {}
    for base_idx in sorted(pair_idxs):
        j = base_idx + 1
        while j in item_texts and j not in visited_j:
            visited_j.add(j)
            if j in pair_idxs or j in evidence_idxs:
                break
            nxt_it = item_texts[j]
            nxt_fields = [str(v).strip() for v in (nxt_it.get("content"), nxt_it.get("quote")) if str(v or "").strip()]
            if not nxt_fields:
                j += 1
                continue
            if not nxt_it.get("about_entities"):
                if fu_disclose is not None and all(fu_disclose(v) for v in nxt_fields):
                    disclosable.add(j)
                    j += 1
                    continue
                if any(fu_abstain(v) for v in nxt_fields):
                    undisclosable = True
                    break
            else:
                if include_tagged and any(fu_abstain(v) for v in nxt_fields):
                    undisclosable = True
                break
            if any(reset_cache.setdefault(v, _resets_followup_attribution(v, _norm_ws_fold(v), entity_norms, extra_cues)) for v in nxt_fields):
                break
            j += 1
    return disclosable, undisclosable


def _script_family(ch: str) -> str:
    """Broad script family for non-whitespace anchor boundary checks."""
    if not ch:
        return "other"
    cat = unicodedata.category(ch)
    if cat[0] == "M":
        return "mark"
    if cat[0] not in ("L", "N") and ch != "_":
        return "other"
    if ch == "_" or cat == "Nd":
        return "latin_num"
    name = unicodedata.name(ch, "")
    for prefix, family in (
        ("LATIN", "latin_num"),
        ("HANGUL", "hangul"),
        ("HIRAGANA", "hiragana"),
        ("KATAKANA", "katakana"),
        ("CJK", "han"),
    ):
        if name.startswith(prefix):
            return family
    return "other_word"


#: Script families that do not delimit words with spaces (CJK and Hangul),
#: so same-script adjacency is part of the surrounding word, not a boundary.
_NO_DELIM_FAMILIES: frozenset[str] = frozenset({
    "han", "hangul", "hiragana", "katakana",
})


def _anchor_boundary(text: str, start: int, end: int) -> bool:
    """True when ``text[start:end]`` sits on word or script boundaries.

    Same-script adjacency only means "inside a word" for space-delimited
    scripts: Han/Hangul/Kana have no word spaces, so a CJK anchor followed by
    its particle is still a boundary.
    """
    if start > 0:
        lf = _script_family(text[start - 1])
        ff = _script_family(text[start])
        if lf == "mark" or ff == "mark":
            return False
        if lf != "other" and lf == ff and lf not in _NO_DELIM_FAMILIES:
            return False
    if end < len(text):
        rf = _script_family(text[end])
        ef = _script_family(text[end - 1])
        if rf == "mark" or ef == "mark":
            return False
        if rf != "other" and rf == ef and rf not in _NO_DELIM_FAMILIES:
            return False
    return True


def _has_word_char(text: str) -> bool:
    return any(unicodedata.category(ch)[0] in ("L", "N") for ch in text)


def _contains_anchor_precomputed(norm_text: str, norm_anchor: str) -> bool:
    """Match a pre-normalized, word-bearing ``norm_anchor`` inside ``norm_text``."""
    if not norm_anchor or len(norm_anchor) > len(norm_text):
        return False
    if norm_anchor == norm_text:
        return True
    start = 0
    while True:
        pos = norm_text.find(norm_anchor, start)
        if pos < 0:
            return False
        end = pos + len(norm_anchor)
        if _anchor_boundary(norm_text, pos, end):
            return True
        start = pos + 1


def _contains_anchor_norm(norm_text: str, anchor: object) -> bool:
    """Match ``anchor`` inside already-normalized ``norm_text``."""
    norm_anchor = _norm_anchor_key(anchor)
    if not norm_anchor or not _has_word_char(norm_anchor):
        return False
    return _contains_anchor_precomputed(norm_text, norm_anchor)


def _contains_anchor(text: object, anchor: object) -> bool:
    """Match ``anchor`` inside ``text`` across width, NFC, and script boundaries."""
    return _contains_anchor_norm(_norm_ws_fold(text), anchor)


_LINE_BREAK_RE = re.compile(r"[\r\n\x0b\x0c\x1c-\x1e\x85\u2028\u2029]")


def _passage_disclosable_for_other_entities(
    selected_texts: Sequence[str],
    other_norms: Sequence[str],
    endpoint_groups: Sequence[Sequence[str]],
    *,
    prepared_by_raw: Mapping[str, _PreparedTurn] | None = None,
) -> bool:
    """Allow Stage-3 prompt disclosure only on the exact strings serialized into the prompt."""
    if not other_norms or not selected_texts:
        return True
    lookup = prepared_by_raw or {}
    has_other = False
    for raw in selected_texts:
        pt = lookup.get(raw)
        sn = pt.norm_turn if pt is not None else _norm_ws_fold(raw)
        if any(_contains_anchor_precomputed(sn, on) for on in other_norms):
            has_other = True
            break
    if not has_other:
        return True
    if len(selected_texts) != 1:
        return False
    sole = selected_texts[0]
    if _LINE_BREAK_RE.search(sole.strip()):
        return False
    pt_only = lookup.get(sole)
    if pt_only is not None:
        if pt_only.is_contested or len(pt_only.sentences) != 1:
            return False
        sn = pt_only.norm_turn
    else:
        sents = [(sc, sd) for sc, sd in _split_sentences(sole) if sc.strip()]
        if len(sents) != 1 or _sentence_is_contested(sents[0][0], sents[0][1]):
            return False
        sn = _norm_ws_fold(sole)
    for group in endpoint_groups:
        group_norms = [
            na for name in group
            if (na := _norm_anchor_key(name)) and _has_word_char(na)
        ]
        if not group_norms:
            continue
        if not any(_contains_anchor_precomputed(sn, gn) for gn in group_norms):
            return False
    return True


def _choice_passage(
    embed_list: Mapping,
    focus_items: set[int],
    source_turns: Sequence[str] | None,
    *,
    anchors: Sequence[str],
    required_quotes: Sequence[str] = (),
    selected_turns: Sequence[str] | None = None,
    other_norms: Sequence[str] = (),
    endpoint_groups: Sequence[Sequence[str]] = (),
    prepared_by_raw: Mapping[str, _PreparedTurn] | None = None,
    _prepared_raw_turns: Sequence[tuple[str, str]] | None = None,
    _precomputed_norms: Mapping[str, str] | None = None,
) -> str | None:
    """Original, bounded source passage for a grounded closed choice (#14910).

    Returns JSON-serialized source text (preserving original bytes and order)
    when evidence exists and fits within :data:`_MAX_CHOICE_PASSAGE_CHARS`, or
    ``None`` when anchors are empty/punctuation-only, no matching source exists,
    any required quote is missing from the matching source turns, or the
    complete matching passage would exceed the budget.
    """
    valid_norm_anchors: list[str] = []
    seen_anchors: set[str] = set()
    for raw in anchors:
        text = str(raw or "").strip()
        norm = _precomputed_norms.get(text) if _precomputed_norms is not None else None
        if norm is None:
            norm = _norm_ws_fold(text)
        if not norm or not _has_word_char(norm) or norm in seen_anchors:
            continue
        seen_anchors.add(norm)
        valid_norm_anchors.append(norm.strip())
    if not valid_norm_anchors:
        return None
    exact_norm_anchors = set(valid_norm_anchors)
    selected: list[str] = []
    encoded_selected: list[str] = []
    selected_norms: list[str] = []
    running_len = 0
    if source_turns is not None or _prepared_raw_turns is not None:
        if selected_turns is not None:
            for raw_turn in selected_turns:
                turn = str(raw_turn or "")
                if not turn.strip() or (selected and selected[-1] == turn):
                    continue
                encoded = json.dumps(turn, ensure_ascii=False)
                running_len += len(encoded) + (1 if selected else 0)
                if running_len > _MAX_CHOICE_PASSAGE_CHARS:
                    return None
                norm_turn = _precomputed_norms.get(turn) if _precomputed_norms is not None else None
                if norm_turn is None:
                    norm_turn = _norm_ws_fold(turn)
                selected.append(turn)
                encoded_selected.append(encoded)
                selected_norms.append(norm_turn)
        else:
            turn_iter: Iterable[tuple[str, str | None]] = (
                _prepared_raw_turns
                if _prepared_raw_turns is not None
                else ((str(raw_turn or ""), None) for raw_turn in (source_turns or ()))
            )
            for turn, pre_norm in turn_iter:
                if not turn.strip() or (selected and selected[-1] == turn):
                    continue
                norm_turn = pre_norm if pre_norm is not None else _norm_ws_fold(turn)
                if (
                    norm_turn in exact_norm_anchors
                    or any(_contains_anchor_precomputed(norm_turn, na)
                           for na in valid_norm_anchors)
                ):
                    encoded = json.dumps(turn, ensure_ascii=False)
                    running_len += len(encoded) + (1 if selected else 0)
                    if running_len > _MAX_CHOICE_PASSAGE_CHARS:
                        return None
                    selected.append(turn)
                    encoded_selected.append(encoded)
                    selected_norms.append(norm_turn)
        for raw_quote in required_quotes:
            quote = str(raw_quote or "").strip()
            if not quote:
                continue
            norm_q = _precomputed_norms.get(quote) if _precomputed_norms is not None else None
            if norm_q is None:
                norm_q = _norm_ws_fold(quote)
            if not norm_q or not _has_word_char(norm_q):
                return None
            if not any(_contains_anchor_precomputed(nt, norm_q)
                       for nt in selected_norms):
                return None
        if not encoded_selected:
            return None
        if other_norms and not _passage_disclosable_for_other_entities(
            selected, other_norms, endpoint_groups,
            prepared_by_raw=prepared_by_raw,
        ):
            return None
        return "\n".join(encoded_selected)
    else:
        for index, item in _batch_items(embed_list):
            if index not in focus_items:
                continue
            for field_name in ("content", "quote"):
                text = str(item.get(field_name) or "")
                if text.strip() and (not selected or selected[-1] != text):
                    encoded = json.dumps(text, ensure_ascii=False)
                    running_len += len(encoded) + (1 if selected else 0)
                    if running_len > _MAX_CHOICE_PASSAGE_CHARS:
                        return None
                    selected.append(text)
                    encoded_selected.append(encoded)
    if not encoded_selected:
        return None
    if other_norms and not _passage_disclosable_for_other_entities(
        selected, other_norms, endpoint_groups,
        prepared_by_raw=prepared_by_raw,
    ):
        return None
    return "\n".join(encoded_selected)


_SENT_PROTECT_RE = re.compile(
    r"(?<=\d)\.(?=\d)"
    r"|\b(?:Dr|Mr|Mrs|Ms|St|vs)\."
    r"|\b[ei]\.g\."
    r"|\b[ei]\.e\."
    r"|(?P<final>\b(?:Inc|Ltd|Co|Corp|etc)\.)"
    r"|(?P<initialism>" + _INITIALISM_PATTERN + r")",
    re.IGNORECASE,
)
#: An uppercase sentence opener after an initialism/abbreviation's trailing
#: period: closing quotes/brackets, an optional comma/dash separator, then an
#: opening quote/bracket and a capital. NBSP counts as whitespace.
_INITIALISM_OPENER_RE = re.compile(
    r"[ \t\u00a0,]*[\"'\u201c\u201d\u2018\u2019)\]]*[ \t\u00a0,\u2014\u2013]*"
    r"[\"'\u201c\u2018\(\[]?[A-Z]")


def _replace_protected_dot(match: re.Match[str]) -> str:
    return match.group(0).replace(".", "\u2024")


def _replace_protected_dot_with_boundaries(match: re.Match[str]) -> str:
    """Protect dots except a trailing initialism period before an uppercase opener."""
    text = match.group(0)
    if (match.group("initialism") and text.endswith(".")
            and _INITIALISM_OPENER_RE.match(match.string[match.end():])):
        return text[:-1].replace(".", "\u2024") + "."
    return text.replace(".", "\u2024")


def _replace_protected_dot_with_all_boundaries(match: re.Match[str]) -> str:
    """Like :func:`_replace_protected_dot_with_boundaries` but also splits
    sentence-final abbreviations (``Inc.``, ``Ltd.``, ``Co.``, ``Corp.``, ``etc.``)."""
    text = match.group(0)
    if ((match.group("initialism") or match.group("final"))
            and text.endswith(".")
            and _INITIALISM_OPENER_RE.match(match.string[match.end():])):
        return text[:-1].replace(".", "\u2024") + "."
    return text.replace(".", "\u2024")


def _protect_entity_dots(text: str, protected_names: Sequence[str]) -> str:
    if not protected_names or "." not in text:
        return text
    ordered = sorted(
        {str(n).strip() for n in protected_names if n and "." in str(n).strip()},
        key=len,
        reverse=True,
    )
    if not ordered:
        return text
    pat = re.compile("|".join(re.escape(n) for n in ordered), re.IGNORECASE)

    def _repl(m: re.Match[str]) -> str:
        s, e = m.start(), m.end()
        tok = m.group(0)
        if not _anchor_boundary(text, s, e):
            return tok
        if tok.startswith(".") and s > 0 and text[s - 1].isalnum():
            return tok
        if tok.endswith(".") and e < len(text) and text[e].isalnum():
            return tok
        return tok.replace(".", "\u2024")

    return pat.sub(_repl, text)


def _split_sentences(
    text: object, *, initialism_boundaries: bool = False,
    final_abbreviation_boundaries: bool = False,
    protected_names: Sequence[str] = (),
) -> list[tuple[str, str]]:
    """Split text into ``(chunk, delimiter)`` pairs preserving decimals/abbreviations.

    By default every dot inside a dotted initialism is protected, so a modifier
    phrase (``The U.S. Treasury``) stays in one sentence. Callers that need
    sentence-start evidence or source sentence keys pass
    ``initialism_boundaries=True``, which treats an initialism's trailing period
    before an uppercase opener as a candidate boundary. Mention evidence also
    passes ``final_abbreviation_boundaries=True`` for ``Inc.``/``Ltd.``/``Co.``/
    ``Corp.``/``etc.``; containment keeps those protected so a leading guard is
    not split away from its cue.
    """
    _text = str(text or "")
    if "." in _text:
        if protected_names:
            _text = _protect_entity_dots(_text, protected_names)
        if initialism_boundaries and final_abbreviation_boundaries:
            replace = _replace_protected_dot_with_all_boundaries
        elif initialism_boundaries:
            replace = _replace_protected_dot_with_boundaries
        else:
            replace = _replace_protected_dot
        _text = _SENT_PROTECT_RE.sub(replace, _text)
    pieces = _SENT_SPLIT_RE.split(_text)
    return [
        (pieces[i].replace("\u2024", "."),
         pieces[i + 1] if i + 1 < len(pieces) else "")
        for i in range(0, len(pieces), 2)
    ]



def _containment_orientation(predicate: object) -> str | None:
    """Orientation for a containment predicate, including #14936 aliases."""
    folded = str(predicate or "").casefold()
    if folded == "memberof":
        return PART_FIRST
    if folded == "hasmember":
        return CONTAINER_FIRST
    return CONTAINMENT_DIRECTION.get(str(predicate or ""))



def _source_sentence_keys(
    source_turns: Sequence[str],
    *,
    protected_names: Sequence[str] = (),
) -> frozenset[str]:
    """Exact normalized turn and sentence keys for grounding fast-path evidence."""
    keys: set[str] = set()
    for raw_turn in source_turns:
        turn = str(raw_turn or "").strip()
        if not turn:
            continue
        collapsed = re.sub(r"(?<!\n)\n(?!\n)", " ", turn)
        full_key = _normalize_sentence_key(collapsed)
        if full_key:
            keys.add(full_key)
        for chunk, delim in _split_sentences(
            collapsed, initialism_boundaries=True, protected_names=protected_names
        ):
            chunk_key = _normalize_sentence_key(chunk)
            if chunk_key:
                keys.add(chunk_key + ("?" if _has_question_mark(delim) else ""))
    return frozenset(keys)


def _verified_item_text(
    item: Mapping,
    source_turns: Sequence[str] | None,
    *,
    sent_keys: frozenset[str] | None = None,
    protected_names: Sequence[str] = (),
) -> str:
    """Return ``quote`` (preferred) or ``content`` when exact-sentence grounded."""
    quote = str(item.get("quote") or "").strip()
    text = quote if quote else str(item.get("content") or "").strip()
    if not text:
        return ""
    collapsed = _SINGLE_NEWLINE_RE.sub(" ", text) if "\n" in text else text
    if source_turns is not None or sent_keys is not None:
        keys = (
            sent_keys
            if sent_keys is not None
            else _source_sentence_keys(source_turns or (), protected_names=protected_names)
        )
        full_key = _normalize_sentence_key(collapsed)
        if full_key and full_key in keys:
            return collapsed
        chunks = [
            k + ("?" if _has_question_mark(delim) else "")
            for chunk, delim in _split_sentences(
                collapsed, initialism_boundaries=True, protected_names=protected_names
            )
            if (k := _normalize_sentence_key(chunk))
        ]
        if not chunks or not all(k in keys for k in chunks):
            return ""
    return collapsed


def _part_span_ends_np(
    chunk: str,
    tokens: Sequence[str],
    part_end: int,
    part_name: object,
    other_entity_names: Sequence[str] = (),
) -> bool:
    """True when ``part_name`` terminates its noun phrase (blocks ``SSO migration guides``)."""
    if part_end == len(tokens):
        norm_name = _norm_anchor_key(part_name)
        norm_chunk = _norm_ws_fold(chunk).strip()
        if norm_name and norm_chunk:
            candidates_norm = [norm_name]
            if norm_name.startswith("the ") and len(norm_name) > 4:
                candidates_norm.append(norm_name[4:])
            for cand_norm in candidates_norm:
                pos = norm_chunk.rfind(cand_norm)
                while pos >= 0:
                    end = pos + len(cand_norm)
                    if _anchor_boundary(norm_chunk, pos, end):
                        tail = norm_chunk[end:].strip()
                        return (not tail) or all(ch in ".;)!]" or ch.isspace() for ch in tail)
                    pos = norm_chunk.rfind(cand_norm, 0, pos)
            if not norm_name[-1].isalnum():
                return False
        raw_seq = _raw_token_seq(part_name)
        if not raw_seq:
            return False
        m_last = re.search(
            re.escape(raw_seq[-1]) + r"([^\w]*)$",
            chunk,
            flags=re.IGNORECASE,
        )
        if m_last is None:
            return True
        tail = m_last.group(1).strip()
        return (not tail) or all(ch in ".;)!]" or ch.isspace() for ch in tail)
    if part_end < len(tokens):
        if part_end + 1 == len(tokens) and tokens[part_end] in _NP_END_FOLLOWERS:
            m_last = re.search(
                re.escape(tokens[-1]) + r"([^\w]*)$", chunk, flags=re.IGNORECASE
            )
            return m_last is not None and all(
                ch in ".;)!]" or ch.isspace() for ch in m_last.group(1).strip()
            )
        if tokens[part_end] == "and" and other_entity_names:
            rest = list(tokens[part_end + 1:])
            if any(
                (rs := _raw_token_seq(on)) and rest == rs
                for on in other_entity_names
            ):
                return True
        if tokens[part_end] == "as":
            tail = tokens[part_end:]
            tail_ok = (
                (len(tail) == 2 and tail[1] in _GENERIC_PART_NOUNS)
                or (
                    len(tail) == 3
                    and tail[1] in {"a", "an", "the"}
                    and tail[2] in _GENERIC_PART_NOUNS
                )
                or (
                    len(tail) == 5
                    and tail[:3] == ["as", "part", "of"]
                    and tail[3] in {"its", "the", "our", "their"}
                    and tail[4] in (_GENERIC_PART_NOUNS | {"offering"})
                )
            )
            if tail_ok:
                m_last = re.search(
                    re.escape(tokens[-1]) + r"([^\w]*)$", chunk, flags=re.IGNORECASE
                )
                return m_last is not None and all(
                    ch in ".;)!]" or ch.isspace() for ch in m_last.group(1).strip()
                )
        return False
    return False


def _span_matches_verb_subject(
    tokens: Sequence[str],
    c_start: int,
    c_end: int,
    verb_pos: int,
    other_entity_names: Sequence[str] = (),
) -> bool:
    """Container sits directly before ``verb_pos`` (optional version digits or ``also``)."""
    if not all(t in {"the", "a", "an", "our", "their"} for t in tokens[:c_start]):
        return False
    between = tokens[c_end:verb_pos]
    if not between or (len(between) == 1 and between[0] == "also"):
        return True
    if 1 <= len(between) <= 3 and all(t.isdigit() for t in between):
        for other_name in other_entity_names:
            for os_i, oe_i in _contiguous_entity_spans(tokens, other_name):
                if os_i < verb_pos and oe_i > c_end:
                    return False
        return True
    return False


def _span_matches_verb_object(tokens: Sequence[str], verb_pos: int, p_start: int) -> bool:
    """Part sits directly after ``verb_pos`` (or after ``[a|an|the] <generic> called``)."""
    idx = verb_pos + 1
    while idx < p_start and tokens[idx] in {"the", "a", "an", "its", "our", "their", "one"}:
        idx += 1
    rem = p_start - idx
    if rem <= 0:
        return True
    if rem == 2 and tokens[idx] in _GENERIC_PART_NOUNS and tokens[idx + 1] == "called":
        return True
    return (
        2 <= rem <= 3
        and tokens[p_start - 1] == "and"
        and all(
            tokens[k] not in _FAST_STOP_WORDS
            and tokens[k] not in _FAST_VERB_CUES
            and tokens[k] not in CONTAINMENT_POSSESSIVE_CUES
            and tokens[k] not in {"to", "of", "for", "about", "from", "with", "by", "in", "on"}
            for k in range(idx, p_start - 1)
        )
    )


def _filter_non_subspans(
    tokens: Sequence[str],
    spans: Sequence[tuple[int, int]],
    other_entity_names: Sequence[str],
) -> list[tuple[int, int]]:
    """Drop spans strictly contained in a longer registered entity's span (O(n))."""
    if not spans or not other_entity_names:
        return list(spans)
    n = len(tokens)
    max_end_exact = [-1] * (n + 1)
    found_any = False
    for other_name in other_entity_names:
        for os_i, oe_i in _contiguous_entity_spans(tokens, other_name):
            if oe_i > max_end_exact[os_i]:
                max_end_exact[os_i] = oe_i
                found_any = True
    if not found_any:
        return list(spans)
    max_before = [-1] * (n + 1)
    run_max = -1
    for k in range(n + 1):
        max_before[k] = run_max
        if max_end_exact[k] > run_max:
            run_max = max_end_exact[k]
    return [
        (s, e)
        for s, e in spans
        if max_end_exact[s] <= e and max_before[s] < e
    ]


def _reachable_span_starts(
    tokens: Sequence[str],
    end_by_start: Mapping[int, int],
    skip_words: frozenset[str],
) -> list[int | None]:
    """For each index ``k``, return a span start ``s >= k`` reachable across ``skip_words`` (O(n))."""
    n = len(tokens)
    out: list[int | None] = [None] * (n + 1)
    for k in range(n - 1, -1, -1):
        if tokens[k] in skip_words and out[k + 1] is not None:
            out[k] = out[k + 1]
        elif k in end_by_start:
            out[k] = k
    return out


def _states_containment(embed_list: Mapping, part: Mapping,
                        part_name: object,
                        container_name: object, *,
                        require_named_container: bool = False,
                        source_turns: Sequence[str] | None = None,
                        same_kind: bool = False,
                        source_sent_keys: frozenset[str] | None = None,
                        **_ignored: Any) -> str | None:
    """Lean, precision-first direct containment cue detector.

    Matches ONLY unambiguous, unquoted, non-question, non-stop-word sentences
    stating direct containment in the requested direction (container contains part).
    Anything more nuanced returns ``None`` so the 2-stage semantic model decides.
    """
    if not _raw_token_seq(part_name) or not _raw_token_seq(container_name):
        return None
    verb_cues = (
        _STRICT_CONTAINMENT_VERBS
        if same_kind
        else (_STRICT_CONTAINMENT_VERBS | _CROSS_KIND_DELIVERY_CUES)
    )
    part_items = set(part.get("items") or ())
    part_fold = _fold(part_name)
    container_fold = _fold(container_name)
    other_entity_names = [
        str(e.get("name"))
        for e in (embed_list.get("entities") or ())
        if isinstance(e, Mapping)
        and e.get("name")
        and _fold(e.get("name")) not in {part_fold, container_fold}
    ]
    dotted_names = tuple(
        str(e.get("name"))
        for e in (embed_list.get("entities") or ())
        if isinstance(e, Mapping) and e.get("name") and "." in str(e.get("name"))
    )
    for item_index, item in _batch_items(embed_list):
        text = _verified_item_text(
            item, source_turns, sent_keys=source_sent_keys, protected_names=dotted_names
        )
        if not text:
            continue
        own_item = item_index in part_items
        sentences = _split_sentences(
            text, initialism_boundaries=True, protected_names=dotted_names
        )
        # Multi-sentence items mentioning both endpoints more than once may
        # contradict themselves internally ("Basic includes SSO. Basic prohibits SSO.");
        # abstain from the fast path so the 2-stage semantic model reads both.
        both_mention_sents = 0
        for s_chunk, _s_delim in sentences:
            s_toks = _raw_token_seq(s_chunk)
            if (s_toks
                    and _validated_entity_spans(s_chunk, s_toks, part_name)
                    and _validated_entity_spans(s_chunk, s_toks, container_name)):
                both_mention_sents += 1
        if both_mention_sents >= 2:
            continue
        non_empty_sents = [(sc, sd) for sc, sd in sentences if sc.strip()]
        invalid_after = [False] * len(non_empty_sents)
        seen_invalid = False
        for s_i in range(len(non_empty_sents) - 1, -1, -1):
            invalid_after[s_i] = seen_invalid
            lc, ld = non_empty_sents[s_i]
            if (
                _sentence_is_contested(lc, ld)
                or not (_contains_anchor(lc, part_name) or _contains_anchor(lc, container_name))
                or any(t in CONTAINMENT_ANAPHORA for t in _raw_token_seq(lc))
            ):
                seen_invalid = True
        for s_idx, (chunk, delim) in enumerate(non_empty_sents):
            # A following sentence invalidates the cue when it is contested,
            # mentions neither endpoint (e.g. "Sort of."), or carries an anaphor.
            if invalid_after[s_idx]:
                continue
            if (
                _has_question_mark(delim)
                or _has_question_mark(chunk)
                or "$" in chunk
                or _has_colon_like(chunk)
                or _has_framed_quote(chunk)
                or _MULTICLAUSE_COORD_RE.search(chunk)
            ):
                continue
            tokens = _raw_token_seq(chunk)
            if (
                not tokens
                or any(t in _FAST_STOP_WORDS for t in tokens)
                or _has_unaccounted_non_ascii_words(chunk, (part_name, container_name))
            ):
                continue
            p_spans = _validated_entity_spans(chunk, tokens, part_name)
            p_spans = _filter_non_subspans(
                tokens, p_spans, [*other_entity_names, str(container_name or "")]
            )
            if not p_spans:
                continue
            c_spans = _validated_entity_spans(chunk, tokens, container_name)
            c_spans = _filter_non_subspans(
                tokens, c_spans, [*other_entity_names, str(part_name or "")]
            )
            n_toks = len(tokens)
            lead_det_end = 0
            while lead_det_end < n_toks and tokens[lead_det_end] in {"the", "a", "an", "our", "their"}:
                lead_det_end += 1
            lead_c_spans = [(cs, ce) for cs, ce in c_spans if cs <= lead_det_end]
            lead_p_spans = [(ps, pe) for ps, pe in p_spans if ps <= lead_det_end]
            c_end_by_start = {cs: ce for cs, ce in c_spans}
            p_end_by_start = {ps: pe for ps, pe in p_spans}
            art_words = frozenset({"the", "a", "an"})
            obj_det_words = frozenset({"the", "a", "an", "its", "our", "their", "one"})
            copula_words = frozenset({"is", "are", "was", "were", "the", "a", "an"})
            c_start_after_art = _reachable_span_starts(tokens, c_end_by_start, art_words)
            p_start_after_obj_det = _reachable_span_starts(tokens, p_end_by_start, obj_det_words)
            p_start_after_copula = _reachable_span_starts(tokens, p_end_by_start, copula_words)
            next_non_art = [n_toks] * (n_toks + 1)
            next_non_obj_det = [n_toks] * (n_toks + 1)
            for idx_t in range(n_toks - 1, -1, -1):
                tok_t = tokens[idx_t]
                next_non_art[idx_t] = next_non_art[idx_t + 1] if tok_t in art_words else idx_t
                next_non_obj_det[idx_t] = (
                    next_non_obj_det[idx_t + 1] if tok_t in obj_det_words else idx_t
                )
            lead_c_aux_end = 0
            if lead_c_spans:
                lead_c_aux_end = lead_c_spans[0][1]
                while lead_c_aux_end < n_toks and tokens[lead_c_aux_end] in {"is", "are", "was", "were", "also"}:
                    lead_c_aux_end += 1
            direct_part_ok_end = 0
            if lead_p_spans:
                direct_part_ok_end = lead_p_spans[0][1]
                while direct_part_ok_end < n_toks and tokens[direct_part_ok_end] in {
                    "is", "are", "was", "were", "also", "a", "an", "the",
                    "core", "key", "submodule", "part", "member",
                }:
                    direct_part_ok_end += 1
            inv_prefix_limit = 0
            inv_allowed = _INVERTED_PREP_PREFIX_MODS | _GENERIC_PART_NOUNS
            while inv_prefix_limit < n_toks and tokens[inv_prefix_limit] in inv_allowed:
                inv_prefix_limit += 1
            # 1. Direct verb or possessive: "<container> <verb|has|have> <part>"
            for c_start, c_end in lead_c_spans:
                for v in range(c_end, min(n_toks, c_end + 4)):
                    tok = tokens[v]
                    if tok not in verb_cues and tok not in CONTAINMENT_POSSESSIVE_CUES:
                        continue
                    if not _span_matches_verb_subject(
                        tokens, c_start, c_end, v, other_entity_names
                    ):
                        continue
                    obj_start = next_non_obj_det[v + 1]
                    cand_set = set(range(obj_start, min(n_toks, obj_start + 4)))
                    if (reach_p := p_start_after_obj_det[v + 1]) is not None:
                        cand_set.add(reach_p)
                    for p_start in sorted(cand_set):
                        p_end = p_end_by_start.get(p_start)
                        if p_end is None:
                            continue
                        if not _span_matches_verb_object(tokens, v, p_start):
                            continue
                        if tok in CONTAINMENT_POSSESSIVE_CUES:
                            if "," in chunk:
                                continue
                            tail = tokens[p_end:]
                            if tail and tail[0] == "as":
                                ok_as = (
                                    (len(tail) == 2 and tail[1] in _GENERIC_PART_NOUNS)
                                    or (len(tail) == 3 and tail[1] in {"a", "an", "the"}
                                        and tail[2] in _GENERIC_PART_NOUNS)
                                )
                                if not ok_as:
                                    continue
                            elif not _part_span_ends_np(chunk, tokens, p_end, part_name, other_entity_names):
                                continue
                        elif not _part_span_ends_np(chunk, tokens, p_end, part_name, other_entity_names):
                            continue
                        return tok
            # 2. Prepositional form: "<part> ... <prep> ... <container>"
            #    (or "<prep> it" in the part's own item when container need not be named).
            for i, tok in enumerate(tokens):
                cue: str | None = None
                cue_end = i + 1
                if tok in _FAST_PREP_SINGLE:
                    cue = tok
                elif i + 1 < n_toks and (tok, tokens[i + 1]) in _FAST_PREP_PAIR:
                    cue = f"{tok} {tokens[i + 1]}"
                    cue_end = i + 2
                if cue is None:
                    continue
                if cue in ("consists of", "consist of", "composed of",
                           "decomposes into", "decompose into"):
                    # "<container> consists of / decomposes into <part>"
                    if lead_c_spans:
                        cs, ce = lead_c_spans[0]
                        subj_ok = (
                            (ce <= i <= ce + 3
                             and _span_matches_verb_subject(tokens, cs, ce, i, other_entity_names))
                            or (cue == "composed of" and ce < i <= lead_c_aux_end)
                        )
                        if subj_ok:
                            obj_start = next_non_obj_det[cue_end]
                            cand_set = set(range(obj_start, min(n_toks, obj_start + 4)))
                            if (reach_p := p_start_after_obj_det[cue_end]) is not None:
                                cand_set.add(reach_p)
                            for p_start in sorted(cand_set):
                                p_end = p_end_by_start.get(p_start)
                                if p_end is None:
                                    continue
                                if (_span_matches_verb_object(tokens, cue_end - 1, p_start)
                                        and _part_span_ends_np(chunk, tokens, p_end, part_name, other_entity_names)):
                                    return cue
                    continue
                if cue_end >= n_toks:
                    continue
                dpb = bool(lead_p_spans) and lead_p_spans[0][1] <= i <= direct_part_ok_end
                inv_ok = (i == 0) or (i <= inv_prefix_limit and tokens[i - 1] in _GENERIC_PART_NOUNS)
                if not dpb and not inv_ok:
                    continue
                c_start = c_start_after_art[cue_end]
                c_end = c_end_by_start[c_start] if c_start is not None else None
                if c_end is not None:
                    if dpb:
                        if c_end == n_toks:
                            return cue
                    elif inv_ok:
                        p_start = p_start_after_copula[c_end]
                        p_end = p_end_by_start[p_start] if p_start is not None else None
                        if p_end is not None and (
                            p_end == n_toks
                            or (
                                len(tokens[p_end:]) >= 2
                                and tokens[p_end] in {"is", "are"}
                                and (
                                    tokens[p_end + 1:] in (["included"], ["contained"])
                                    or (
                                        len(tokens[p_end + 1:]) == 2
                                        and tokens[p_end + 1] == "also"
                                        and tokens[p_end + 2] in {"included", "contained"}
                                    )
                                )
                            )
                        ):
                            return cue
                elif own_item and not require_named_container:
                    after_idx = next_non_art[cue_end]
                    if after_idx < n_toks and tokens[after_idx] in CONTAINMENT_ANAPHORA:
                        ana_end = after_idx + 1
                        if dpb:
                            if ana_end == n_toks:
                                return cue
                        elif inv_ok:
                            p_start = p_start_after_copula[ana_end]
                            p_end = p_end_by_start[p_start] if p_start is not None else None
                            if p_end == n_toks:
                                return cue
    return None

def _canonical_containment_semantics(value: str | None) -> str | None:
    """`semantics` as `_assemble_relations` will actually carry it.

    The closed Layer-2 vocabulary drops an out-of-vocabulary token while keeping
    the relation (so `hasPart` + `semantics: banana` is a containment relation
    whose semantics key vanished) and canonicalises retired spellings. An
    unreadable vocabulary keeps the bounded string (matching the extractor's
    fail-open import arm).
    """
    if not isinstance(value, str):
        return None
    sem = value.strip()
    if not sem:
        return None
    try:
        from .pack_registry import SEMANTICS_TRANSITION, SEMANTICS_VALUES
    except Exception:  # noqa: BLE001, RUF100 — unreadable vocabulary keeps the string
        return sem
    transitions = {
        str(k).strip().casefold(): str(v).strip()
        for k, v in (SEMANTICS_TRANSITION or {}).items()}
    retired = ((SEMANTICS_TRANSITION or {}).get(sem)
               or transitions.get(sem.casefold()))
    if retired is not None:
        sem = str(retired).strip()
    if not SEMANTICS_VALUES:
        return sem
    folded = {str(v).strip().casefold(): str(v).strip()
              for v in SEMANTICS_VALUES}
    return folded.get(sem.casefold())


def _forward_declared_hierarchy(src_kind: str, dst_kind: str):
    """The declared STRUCTURAL hierarchy row for this FORWARD kind pair, or None.

    Exact spelling and forward only — ``plan_hierarchy_edges`` matches
    ``edge.from_kind == from_kind and edge.to_kind == to_kind`` with exact
    string equality.
    """
    if not (src_kind and dst_kind):
        return None
    try:
        from .pack_hierarchy import HIERARCHY_STRUCTURAL, declared_hierarchy

        rows = declared_hierarchy()
    except Exception:  # noqa: BLE001, RUF100 — unreadable hierarchy gates nothing
        return None
    for h in rows:
        if h.write_path != HIERARCHY_STRUCTURAL:
            continue
        if src_kind == h.from_kind and dst_kind == h.to_kind:
            return h
    return None


def _matches_declared_hierarchy(src_kind: str, dst_kind: str) -> bool:
    """Do these endpoint kinds match a declared STRUCTURAL hierarchy row?

    ``relation_write.plan_relation_edges``' hierarchy arm calls
    ``plan_hierarchy_edges`` on the endpoint KINDS in the STATED order and
    re-predicates ANY stated verb on a declared pair to the hierarchy's
    structural predicate (e.g. ``dependsOn`` over
    ``product-strategy:product -> ...:feature`` lands ``hasPart``). A proposal
    over such a pair is therefore containment-class for the evidence gate even
    when its stated predicate is not — otherwise a one-word predicate change
    bypasses the gate and writes an ungrounded ``hasPart`` edge.

    ⛔ FORWARD ONLY AND **EXACT SPELLING**: ``plan_hierarchy_edges`` matches
    ``edge.from_kind == from_kind and edge.to_kind == to_kind`` with exact
    string equality (no casefold, no bare↔namespaced tolerance), so a reversed
    pair (``feature -> product``) OR a differently-spelled kind
    (``product`` instead of ``product-strategy:product``) is never re-predicated
    by that arm. This check therefore uses the SAME exact equality — unlike
    ``relation_write._containment_kind_eq``, which the containment-orientation
    arm uses because it tolerates bare↔namespaced there. Treating a reversed
    pair as containment-class made the gate refuse a stated non-containment
    relation the write path would have kept; a reversed
    containment PREDICATE is still covered by the predicate arm.

    Fail-open on an unreadable hierarchy (the same direction as an unreadable
    declaration read): no extra pair is claimed containment-class.
    """
    return _forward_declared_hierarchy(src_kind, dst_kind) is not None


def containment_proposal_grounding(
    embed_list: Mapping,
    *,
    src: str,
    dst: str,
    predicate: str,
    src_kind: str = "",
    dst_kind: str = "",
    semantics: str | None = None,
    declarations: Sequence[ContainmentDeclaration] | None = None,
) -> dict:
    """Do the supporting items STATE this model-proposed containment?

    The model's ``relations[]`` carry no evidence field — orientation alone is
    a type join, so a compatible pair of kinds is not a containment fact. This
    helper reuses the anchored, directional :func:`_states_containment` check
    on the supporting source items for a CONTAINMENT-class proposal only:

    * membership aliases are normalised exactly as ``_assemble_relations``
      does (``memberOf``/``hasMember`` -> effective ``hasPart``);
    * applicability is decided by the PREDICATE — or by a declared containment
      HIERARCHY kind pair, because the write path's hierarchy arm re-predicates
      ANY verb on those kinds to the structural predicate (so a non-containment
      verb there still lands a ``hasPart`` edge). A non-``hasPart`` semantics
      gloss on a containment predicate does not exempt it (the structural
      writer still lands that edge), and only the alias semantics the write
      path routes away from containment are exempt — ``uses`` -> ``access``,
      and the ``#15642`` ``hasPart`` + ``semantics: access`` meaning;
      ``memberOf``/``hasMember`` normalise to ``hasPart`` and are judged;
    * container/part orientation mirrors the writer's legs in order: the
      declared-pair orientation, ``memberOf``/``hasMember`` aliases, and the
      containment-declaration leg ONLY when the writer runs it (blank or
      ``hasPart`` semantics), then the FORWARD declared hierarchy row's
      structural predicate, falling back to the stated predicate's direction.
      A non-``hasPart`` semantics gloss skips the containment leg, so a
      reversed ``hasPart`` proposal is judged in its stated direction (the
      edge the writer lands) — ONE direction is checked, never both.

    Returns ``{applicable, grounded, container, part, container_kind,
    part_kind, declared_predicate, cue, reason}``. ``applicable=False`` when
    this is not a containment-class relation (the caller passes it through).
    """
    pred = str(predicate or "").strip()
    sem = semantics if isinstance(semantics, str) else ""
    pred_fold = pred.casefold()
    sem_fold = sem.strip().casefold()
    eff_pred = pred
    eff_sem = sem.strip() if sem.strip() else None
    member_of = pred_fold == "memberof" or sem_fold == "memberof"
    uses_alias = pred_fold == "uses" or sem_fold == "uses"
    membership_alias = (member_of or pred_fold == "hasmember"
                        or sem_fold == "hasmember")
    # Mirror `_assemble_relations`: `uses` normalises first and membership
    # overrides it because the membership arm runs on the ORIGINAL folds too
    # (`predicate=memberOf, semantics=uses` -> hasPart).
    if uses_alias:
        eff_pred = "access"
        eff_sem = "access"
    if membership_alias:
        eff_pred = "hasPart"
        eff_sem = "hasPart"
    if not uses_alias and not membership_alias:
        eff_sem = _canonical_containment_semantics(eff_sem)

    src_name = str(src or "").strip()
    dst_name = str(dst or "").strip()
    s_kind = str(src_kind or "").strip()
    d_kind = str(dst_kind or "").strip()
    decls = (list(declarations) if declarations is not None
             else containment_declarations())
    decl_preds = {
        str(d.predicate or "").strip().casefold() for d in decls}
    containment_preds = {
        p.casefold() for p in CONTAINMENT_DIRECTION} | decl_preds
    # Applicability is decided by the PREDICATE — or by a declared containment
    # HIERARCHY kind pair, which the write path's hierarchy arm re-predicates
    # to the structural predicate regardless of the stated verb. `_assemble_
    # relations` keeps a containment predicate under a non-`hasPart` semantics
    # gloss and the structural writer still lands that edge, so a gloss must
    # not exempt an ungrounded proposal. The one exemption is the `#15642`
    # `access` meaning (`hasPart` + `semantics: access`), which the owner
    # ruling defines as an access relation, not containment.
    access_meaning = (
        eff_pred.casefold() == "haspart"
        and eff_sem is not None
        and eff_sem.strip().casefold() == "access"
    )
    containment_class = (
        eff_pred.casefold() in containment_preds
        or _matches_declared_hierarchy(s_kind, d_kind))
    if not (containment_class and not access_meaning):
        return {
            "applicable": False, "grounded": False,
            "container": "", "part": "",
            "container_kind": "", "part_kind": "",
            "declared_predicate": "", "cue": None,
            "reason": (
                f"not a containment-class relation (predicate={pred!r}, "
                f"semantics={eff_sem!r}) — no containment evidence gate"),
        }
    # Mirror the writer's orientation legs, in the writer's own order, on the
    # STATED endpoints. The gate must judge the container/part the writer will
    # actually land: `_containment_orientation` runs only for blank/`hasPart`
    # semantics, the hierarchy arm runs only on the post-orientation FORWARD
    # pair, and otherwise the stated predicate's direction stands.
    if member_of:
        # `_assemble_relations` and `plan_relation_edges` both reverse
        # `memberOf` (member -> group) onto `hasPart` (group -> member)
        # unconditionally, before their other orientation legs.
        src_name, dst_name = dst_name, src_name
        s_kind, d_kind = d_kind, s_kind
    try:
        from .relation_write import (
            _containment_orientation,
            _declared_orientation,
            _managed_by_orientation,
            _participates_in_orientation,
            _subject_or_unresolved_ownership_abstain,
        )
    except Exception:  # noqa: BLE001, RUF100 — a gate read must not raise
        _containment_orientation = None
        _declared_orientation = None
        _managed_by_orientation = None
        _participates_in_orientation = None
        _subject_or_unresolved_ownership_abstain = None
    declared_pairs = declared_relation_pairs()
    abstain_ownership = (
        _subject_or_unresolved_ownership_abstain(eff_pred, s_kind, d_kind)
        if _subject_or_unresolved_ownership_abstain is not None else False
    )
    orientation_reversed = False
    if (not abstain_ownership and declared_pairs is not None
            and _declared_orientation is not None
            and _declared_orientation(
                eff_pred, s_kind, d_kind, declared_pairs,
                semantics=eff_sem) is not None):
        src_name, dst_name = dst_name, src_name
        s_kind, d_kind = d_kind, s_kind
        orientation_reversed = True
    if not orientation_reversed:
        managed = (
            None if abstain_ownership or _managed_by_orientation is None
            else _managed_by_orientation(
                eff_pred, s_kind, d_kind,
                allow_owned=(declared_pairs is not None))
        )
        if managed is not None:
            src_name, dst_name = dst_name, src_name
            s_kind, d_kind = d_kind, s_kind
            orientation_reversed = True
        else:
            participates = (
                None if _participates_in_orientation is None
                else _participates_in_orientation(eff_pred, s_kind, d_kind)
            )
            if participates is not None:
                src_name, dst_name = dst_name, src_name
                s_kind, d_kind = d_kind, s_kind
                orientation_reversed = True
            elif (declared_pairs is not None and decls
                  and _containment_orientation is not None
                  and (eff_sem is None
                       or eff_sem.strip().casefold() == "haspart")):
                canon_containment_pred = next(
                    (k for k in CONTAINMENT_DIRECTION
                     if k.casefold() == eff_pred.casefold()), eff_pred)
                containment = _containment_orientation(
                    canon_containment_pred, s_kind, d_kind, decls)
                if containment is not None:
                    c_orient, eff_pred_after = containment
                    eff_pred = eff_pred_after
                    if c_orient is not None:
                        src_name, dst_name = dst_name, src_name
                        s_kind, d_kind = d_kind, s_kind
                        orientation_reversed = True
    hierarchy_row = _forward_declared_hierarchy(s_kind, d_kind)
    decl: ContainmentDeclaration | None = None
    if hierarchy_row is not None:
        direction = CONTAINMENT_DIRECTION.get(
            str(getattr(hierarchy_row, "predicate", "") or "").strip(),
            CONTAINER_FIRST)
        declared_predicate = (
            str(getattr(hierarchy_row, "predicate", "") or "").strip()
            or "hasPart")
    else:
        direction = next(
            (v for k, v in CONTAINMENT_DIRECTION.items()
             if k.casefold() == eff_pred.casefold()), None)
        if direction is None:
            decl = next(
                (d for d in decls
                 if str(d.predicate or "").strip().casefold()
                 == eff_pred.casefold()), None)
            direction = (decl.written_as if decl is not None
                         else CONTAINER_FIRST)
        declared_predicate = (decl.predicate if decl is not None else eff_pred)
    if direction == PART_FIRST:
        container, part = dst_name, src_name
        container_kind, part_kind = d_kind, s_kind
    else:
        container, part = src_name, dst_name
        container_kind, part_kind = s_kind, d_kind

    part_tokens = _content_set(part)
    part_fold = _fold(part)
    part_items: list[int] = []
    for item_index, item in _batch_items(embed_list):
        names = {_fold(raw)
                 for raw in _iter_names(item.get("about_entities"))}
        content_tokens = _content_set(item.get("content"))
        if ((part_fold and part_fold in names)
                or (part_tokens and part_tokens <= content_tokens)):
            part_items.append(item_index)
    part_record = {"name": part, "items": sorted(part_items)}
    cue = _states_containment(
        embed_list, part_record, part, container,
        require_named_container=True,
        same_kind=_kind_matches(container_kind, part_kind))
    if cue is not None:
        container_fold = _fold(container)
        entities_list = embed_list.get("entities") or ()
        other_names = [
            str(e.get("name"))
            for e in entities_list
            if isinstance(e, Mapping)
            and e.get("name")
            and _fold(e.get("name")) not in {part_fold, container_fold}
        ]
        same_kind = _kind_matches(container_kind, part_kind)
        sibling_part_names = frozenset() if same_kind else frozenset(
            str(e.get("name")) for e in entities_list
            if isinstance(e, Mapping) and e.get("name")
            and _fold(e.get("name")) not in {part_fold, container_fold}
            and _kind_matches(e.get("kind"), part_kind)
        )
        dotted_names = tuple(
            str(e.get("name"))
            for e in entities_list
            if isinstance(e, Mapping) and e.get("name") and "." in str(e.get("name"))
        )
        for _idx, item in _batch_items(embed_list):
            for field_name in ("content", "quote"):
                val = str(item.get(field_name) or "").strip()
                if not (val and _contains_anchor(val, container) and _contains_anchor(val, part)):
                    continue
                for sc, sd in _split_sentences(
                    val, initialism_boundaries=True, protected_names=dotted_names
                ):
                    sent = (sc + sd).strip()
                    if not (sent and _contains_anchor(sent, container) and _contains_anchor(sent, part)):
                        continue
                    if _states_containment(
                        {"entities": entities_list, "points": [{"content": sent}], "events": []},
                        {"name": container, "items": [0]},
                        container,
                        part,
                        require_named_container=True,
                        same_kind=same_kind,
                    ) is not None:
                        cue = None
                        break
                if cue is None:
                    break
            if cue is None:
                break
        if cue is not None:
            for _idx, item in _batch_items(embed_list):
                for field_name in ("content", "quote"):
                    val = str(item.get(field_name) or "").strip()
                    if val and (_contains_anchor(val, part) or _contains_anchor(val, container)) and _text_is_contested(val):
                        cue = None
                        break
                if cue is None:
                    break
        if cue is not None:
            g_items = {idx: it for idx, it in _batch_items(embed_list)}
            g_norms = [k for e in entities_list if isinstance(e, Mapping) and e.get("name") and (k := _norm_anchor_key(e["name"])) and _has_word_char(k)]
            g_pair_idxs = {
                idx for idx, it in g_items.items()
                if (b := f"{it.get('content') or ''} {it.get('quote') or ''}")
                and _contains_anchor(b, container) and _contains_anchor(b, part)
            }
            _, has_fu = _scan_attributed_followups(
                g_items, g_pair_idxs, g_norms, (),
                lambda v: _is_followup_continuation(v, other_names, for_disclosure=False, sibling_part_names=sibling_part_names),
                include_tagged=True,
            )
            if has_fu:
                cue = None
    grounded = cue is not None
    reason = (
        f"anchored containment cue {cue!r} states {container} ⊃ {part} in "
        "the supporting text" if grounded else
        f"no anchored containment evidence for {container} ⊃ {part} in the "
        "supporting text (a pair of compatible kinds is not containment "
        "evidence)")
    return {
        "applicable": True,
        "grounded": grounded,
        "container": container,
        "part": part,
        "container_kind": container_kind,
        "part_kind": part_kind,
        "declared_predicate": declared_predicate,
        "cue": cue,
        "reason": reason,
    }


def _dispatch_part_of(
    embed_list: Mapping,
    entities: Sequence[Mapping],
    declarations: Sequence[ContainmentDeclaration],
    *,
    decider: Callable[..., Any] | None,
    escalate: Callable[[str, str, Sequence[str]], str | None] | None,
    stats: dict,
    store_entities: Sequence[Mapping] | None = None,
    source_turns: Sequence[str] | None = None,
    confirm: Callable[..., Any] | None = None,
    _prepared_turns: Sequence[_PreparedTurn] | None = None,
    _source_sent_keys: frozenset[str] | None = None,
    _anchor_turn_cache: dict[str, frozenset[int]] | None = None,
) -> list[Connection]:
    """The ``part_of`` search: for every part-candidate entity, identify its
    parent from DOCUMENT CONTEXT and bind it — or hold it.

    The band, in order, and each arm is a declared rule:

    * **0 candidates** → nothing to connect (not a failure; the pack declares no
      container for this kind, or the document names none).
    * **1 candidate** → ``band`` binds it ONLY when the batch carries
      document-context evidence (at least one shared item, or a containment
      statement in the part's own text). A single candidate that merely
      co-occurs in the document asserts no containment (measured `#14910`
      2026-12-14: "Harbor and Quickstart were both mentioned" wrote an
      unsupported ``Harbor contains Quickstart``), so it goes to the closed
      choice over ``[candidate, none]`` and is ``held`` when no rung answers.
    * **>1 candidate, one strictly leads on document context** (more shared items
      than every other) → ``band`` binds the leader. "Strictly leads" is
      required: a tie means the document does not distinguish them.
    * **>1 candidate, tied** → the closed choice over names + :data:`NONE`. This
      is the ``login``-under-two-products shape: the document names two
      containers and only the text decides which one this mention is under.

    **``#15701`` — the CROSS-DOCUMENT arm, and why it has NO band.** When this
    document names no declared container but the graph ALREADY holds declared
    containers of the part's kind (``store_entities``), those are offered as the
    candidate set and the ladder is asked — ⛔ **never bound deterministically, not
    even when there is exactly one**. Two reasons, both measured shapes rather than
    caution: (a) one stored product on a capture about an unrelated feature is how a
    competitor's feature acquires a false composition edge, and (b) the closed choice
    can answer :data:`NONE`, which a band cannot. So the store arm is ALWAYS a closed
    choice over ``[…stored parents…] + NONE``, and with no rung armed it is ``held``
    (writes nothing). A part the document has ALREADY scoped — an existing containment
    edge names it — skips the stored population entirely: the document answered the
    question, and a second parent would be an over-merge.
    """
    by_name = {_fold(e.get("name")): e for e in entities}
    item_texts = {index: item for index, item in _batch_items(embed_list)}
    all_entity_names = [str(e.get("name") or "") for e in entities if e.get("name")]
    all_entity_norms = [k for n in all_entity_names if (k := _norm_anchor_key(n)) and _has_word_char(k)]
    dotted_entity_names = tuple(n for n in all_entity_names if "." in n)
    prepared_turns: Sequence[_PreparedTurn] | None = (
        _prepared_turns
        if _prepared_turns is not None
        else (
            _prepare_source_turns(source_turns, protected_names=dotted_entity_names)
            if source_turns is not None
            else None
        )
    )
    source_sent_keys: frozenset[str] | None = (
        _source_sent_keys
        if _source_sent_keys is not None
        else (
            frozenset().union(*(pt.sentence_keys for pt in prepared_turns))
            if source_turns is not None and prepared_turns is not None else None
        )
    )
    anchor_turn_cache: dict[str, frozenset[int]] = (
        _anchor_turn_cache if _anchor_turn_cache is not None else {}
    )
    prepared_by_raw: dict[str, _PreparedTurn] = {
        pt.raw_turn: pt for pt in (prepared_turns or ())
    }
    prepared_idxs_by_raw: dict[str, list[int]] = {}
    for _k_pt, _pt_cand in enumerate(prepared_turns or ()):
        prepared_idxs_by_raw.setdefault(_pt_cand.raw_turn, []).append(_k_pt)
    precomputed_norms: dict[str, str] = {
        pt.raw_turn: pt.norm_turn for pt in (prepared_turns or ())
    }
    reuse_items = {
        index for index, item in item_texts.items()
        if set(_raw_tokens(_verified_item_text(
            item, source_turns, sent_keys=source_sent_keys, protected_names=dotted_entity_names
        )))
        & REUSE_CUES
    }
    out: list[Connection] = []
    emitted = _existing_edges(embed_list)
    preexisting_containment: set[tuple[str, str]] = {
        (edge[0], edge[1])
        if _containment_orientation(edge[2]) == CONTAINER_FIRST
        else (edge[1], edge[0])
        for edge in emitted
        if _containment_orientation(edge[2]) is not None
    }

    def _item_contested_for(idx: int, other_names: Sequence[str] = ()) -> bool:
        item = item_texts.get(idx)
        if not item:
            return False
        for field_name in ("content", "quote"):
            val = str(item.get(field_name) or "")
            if not val:
                continue
            if not item.get("about_entities") and _is_followup_continuation(
                val, other_names, for_disclosure=False
            ):
                return True
            if _text_is_contested(val):
                return True
        return False

    def _disjoint_reuse_containers(
        cross_cands: Sequence[Mapping],
        part_name: object,
        shared_set: set[int],
    ) -> list[Mapping]:
        if len(cross_cands) < 2 or not (shared_set & reuse_items):
            return []
        active_verbs = frozenset({
            "use", "uses", "used", "share", "shares",
            "include", "includes", "contain", "contains",
            "comprise", "comprises", "consume", "consumes",
        })
        passive_verbs = frozenset({
            "shared", "reused", "used", "consumed", "included", "contained",
        })
        passive_aux = frozenset({"is", "are", "was", "were"})
        subj_fillers = frozenset({"both", "all", "and", "each", "the", "our", "their"})
        obj_fillers = frozenset({"the", "same", "common", "shared"})
        matched_folds: set[str] = set()
        for idx in sorted(shared_set & reuse_items):
            item_obj = item_texts.get(idx)
            if item_obj is None:
                continue
            text_val = _verified_item_text(
                item_obj, source_turns, sent_keys=source_sent_keys, protected_names=dotted_entity_names
            )
            if not text_val or _has_framed_quote(text_val) or _has_question_mark(text_val):
                continue
            item_sents = [
                (sc, sd, _raw_token_seq(sc))
                for sc, sd in _split_sentences(text_val, protected_names=dotted_entity_names)
                if sc.strip()
            ]
            item_matched: set[str] = set()
            for chunk, delim, stoks in item_sents:
                if (
                    _has_question_mark(delim)
                    or _has_question_mark(chunk)
                    or _has_framed_quote(chunk)
                    or _MULTICLAUSE_COORD_RE.search(chunk)
                ):
                    continue
                if not stoks or any(t in _FAST_STOP_WORDS for t in stoks):
                    continue
                p_spans = _validated_entity_spans(chunk, stoks, part_name)
                if not p_spans:
                    continue
                cand_rows = [
                    (_fold(c["name"]), spans)
                    for c in cross_cands
                    if (spans := _validated_entity_spans(chunk, stoks, c["name"]))
                ]
                cand_folds = {cf for cf, _ in cand_rows}
                if _has_unaccounted_non_ascii_words(
                    chunk,
                    (
                        part_name,
                        *(c["name"] for c in cross_cands if _fold(c["name"]) in cand_folds),
                    ),
                ):
                    continue

                def _keep_disjoint(
                    rows: list[tuple[str, list[tuple[int, int]]]],
                ) -> list[tuple[str, list[tuple[int, int]]]]:
                    all_s = [s for _, sp in rows for s in sp]
                    non_sub = [
                        (cf, [s for s in sp if not any(
                            o[0] <= s[0] and s[1] <= o[1] and o != s for o in all_s
                        )])
                        for cf, sp in rows
                    ]
                    non_sub = [(cf, sp) for cf, sp in non_sub if sp]
                    return [
                        (cf, kept)
                        for cf, sp in non_sub
                        if (kept := [s for s in sp if not any(
                            oc != cf and s[0] < o[1] and o[0] < s[1]
                            for oc, osp in non_sub for o in osp
                        )])
                    ]

                for p_start, p_end in p_spans:
                    tail = stoks[p_end:]
                    active_tail_ok = (
                        not tail
                        or (len(tail) == 1 and tail[0] in _GENERIC_PART_NOUNS)
                        or (
                            len(tail) in (2, 3, 4)
                            and tail[0] == "as"
                            and tail[-1] in _GENERIC_PART_NOUNS
                            and all(
                                t in {"a", "an", "the", "standard", "core",
                                      "built-in", "shared", "common"}
                                for t in tail[1:-1]
                            )
                        )
                    )
                    if active_tail_ok:
                        # Active: "Both Alpha and Beta use the same audit-log module."
                        for v in range(p_start):
                            if stoks[v] not in active_verbs:
                                continue
                            before = _keep_disjoint([
                                (cf, bs) for cf, sp in cand_rows
                                if (bs := [s for s in sp if s[1] <= v])
                            ])
                            if len(before) < 2:
                                continue
                            covered = {i for _, bs in before for a, b in bs for i in range(a, b)}
                            if (all(stoks[i] in subj_fillers for i in range(v) if i not in covered)
                                    and all(t in obj_fillers for t in stoks[v + 1:p_start])):
                                item_matched.update(cf for cf, _ in before)
                    # Passive: "SSO is shared by both Alpha and Beta."
                    if not all(t in {"the", "a", "an"} for t in stoks[:p_start]):
                        continue
                    for v in range(p_end, len(stoks)):
                        if stoks[v] not in passive_verbs:
                            continue
                        if not (any(t in passive_aux for t in stoks[p_end:v])
                                and all(t in passive_aux for t in stoks[p_end:v])):
                            continue
                        after = _keep_disjoint([
                            (cf, aspan) for cf, sp in cand_rows
                            if (aspan := [s for s in sp if s[0] > v])
                        ])
                        if len(after) < 2:
                            continue
                        first_c = min(a for _, sp in after for a, _ in sp)
                        last_c = max(b for _, sp in after for _, b in sp)
                        if stoks[last_c:]:
                            continue
                        covered = {i for _, sp in after for a, b in sp for i in range(a, b)}
                        preps = stoks[v + 1:first_c]
                        if (any(t in {"by", "in", "within", "across"} for t in preps)
                                and all(t in {"by", "in", "within", "across", "both", "all", "the"}
                                        for t in preps)
                                and all(stoks[i] in subj_fillers
                                        for i in range(first_c, last_c) if i not in covered)):
                            item_matched.update(cf for cf, _ in after)
            if item_matched:
                cand_name_by_fold = {_fold(c["name"]): c["name"] for c in cross_cands}
                if any(
                    sum(
                        1
                        for sc_m, _sd, st in item_sents
                        if (st
                            and _validated_entity_spans(sc_m, st, part_name)
                            and _validated_entity_spans(sc_m, st, cand_name_by_fold[cf]))
                    ) >= 2
                    for cf in item_matched
                ):
                    continue
                matched_folds.update(item_matched)
        return [c for c in cross_cands if _fold(c["name"]) in matched_folds][:MAX_CHOICE_CANDIDATES]

    for part in entities:
        if not part.get("kind"):
            continue
        part_fold = _fold(part.get("name"))
        already_scoped = any(
            _containment_orientation(edge[2]) is not None
            and part_fold == (
                edge[0] if _containment_orientation(edge[2]) == PART_FIRST
                else edge[1]
            )
            for edge in emitted)
        claim_tokens = _part_claim_tokens(embed_list, part)
        candidates = part_of_candidates(
            part, entities, declarations,
            store_entities=() if already_scoped else store_entities,
            claim_tokens=claim_tokens)
        if not candidates:
            stats["no_candidate"] += 1
            continue
        store_backed = any(c.get("source") == SOURCE_STORE for c in candidates)
        shared_items = set(part.get("items") or ())
        reuse = bool(shared_items & reuse_items)
        single_candidate = len(candidates) == 1
        top = candidates[0]
        top_same_kind = _kind_matches(top.get("container_kind"), top.get("part_kind"))

        def _build_part_passage(
            offered_cands: Sequence[Mapping],
            _shared: set[int] = shared_items,
            _part_name: object = part.get("name"),
            _part: Mapping = part,
        ) -> tuple[str | None, bool, bool, bool]:
            cand_folds = {_fold(c.get("name")) for c in offered_cands}
            other_names = [
                n for n in all_entity_names
                if _fold(n) != _fold(_part_name) and _fold(n) not in cand_folds
            ]
            evidence_items = set(_shared)
            for c in offered_cands:
                ent = by_name.get(_fold(c.get("name")))
                if ent:
                    evidence_items |= set(ent.get("items") or ())
            # Include any batch item mentioning the part or a candidate by name
            # so corrections/exclusions never drop out of the chooser passage.
            cand_names_list = [str(c.get("name") or "") for c in offered_cands if c.get("name")]
            part_kind = _part.get("kind")
            sibling_part_names = (
                frozenset(
                    str(e.get("name")) for e in entities
                    if e.get("name") and _fold(e.get("name")) != _fold(_part_name)
                    and _fold(e.get("name")) not in cand_folds and _kind_matches(e.get("kind"), part_kind)
                )
                if part_kind and not any(_kind_matches(c.get("container_kind"), part_kind) for c in offered_cands)
                else frozenset()
            )
            part_norm_dc = _norm_anchor_key(_part_name)
            cand_norms_ev = [
                na for cn in cand_names_list
                if (na := _norm_anchor_key(cn)) and _has_word_char(na)
            ]
            downward_children: list[tuple[Mapping, str, str]] = []
            seen_child_folds: set[str] = set()
            for other_ent in entities:
                if other_ent is _part or not other_ent.get("kind"):
                    continue
                cf = _fold(other_ent.get("name"))
                if not cf or cf == _fold(_part_name) or cf in cand_folds or cf in seen_child_folds:
                    continue
                cn_norm = _norm_anchor_key(other_ent.get("name"))
                if not cn_norm or not _has_word_char(cn_norm):
                    continue
                if any(_pair_matches(part_kind, other_ent.get("kind"), decl) for decl in declarations):
                    seen_child_folds.add(cf)
                    downward_children.append((other_ent, cn_norm, str(other_ent.get("name"))))

            def _is_downward_child_only_text(text: str) -> bool:
                raw = str(text or "").strip()
                if (not raw or len(raw) > _MAX_CHOICE_PASSAGE_CHARS
                        or not downward_children or not part_norm_dc
                        or _LINE_BREAK_RE.search(raw)):
                    return False
                pt_dc = prepared_by_raw.get(raw)
                if pt_dc is not None:
                    if pt_dc.is_contested or len(pt_dc.sentences) != 1:
                        return False
                    norm = pt_dc.norm_turn
                else:
                    sents = [
                        (sc, sd)
                        for sc, sd in _split_sentences(raw, initialism_boundaries=True)
                        if sc.strip()
                    ]
                    if len(sents) != 1 or _sentence_is_contested(sents[0][0], sents[0][1]):
                        return False
                    norm = _norm_ws_fold(raw)
                if (not _contains_anchor_precomputed(norm, part_norm_dc)
                        or any(_contains_anchor_precomputed(norm, cn) for cn in cand_norms_ev)):
                    return False
                single_embed = {
                    "entities": embed_list.get("entities") or (),
                    "points": [{"content": raw}],
                    "events": [],
                }
                return any(
                    _contains_anchor_precomputed(norm, cn_norm)
                    and _states_containment(
                        single_embed, {"items": set()}, child_name, _part_name,
                        same_kind=_kind_matches(part_kind, child_ent.get("kind")),
                    ) is not None
                    for child_ent, cn_norm, child_name in downward_children
                )

            undisclosable_followup = False
            fu_item_cache: dict[tuple[str, bool], bool] = {}

            def _cached_fu(val: str, for_disc: bool) -> bool:
                ck = (val, for_disc)
                res = fu_item_cache.get(ck)
                if res is None:
                    res = _is_followup_continuation(val, other_names, for_disclosure=for_disc, sibling_part_names=sibling_part_names)
                    fu_item_cache[ck] = res
                return res

            for idx, it in item_texts.items():
                if idx in evidence_items:
                    continue
                blob = f"{it.get('content') or ''} {it.get('quote') or ''}"
                if _contains_anchor(blob, _part_name) or any(_contains_anchor(blob, cn) for cn in cand_names_list):
                    evidence_items.add(idx)
            pair_idxs = set(_shared) | {
                idx for idx in evidence_items
                if idx in item_texts and _contains_anchor(
                    f"{item_texts[idx].get('content') or ''} {item_texts[idx].get('quote') or ''}", _part_name
                )
            }
            fu_disc_idxs, fu_undisc = _scan_attributed_followups(
                item_texts, pair_idxs, all_entity_norms, (),
                lambda v: _cached_fu(v, False),
                fu_disclose=lambda v: _cached_fu(v, True),
                include_tagged=(source_turns is None),
                evidence_idxs=evidence_items,
            )
            evidence_items |= fu_disc_idxs
            if fu_undisc:
                undisclosable_followup = True
            downward_only_items = {
                idx for idx in evidence_items
                if idx in item_texts
                and len(str(item_texts[idx].get("content") or "")) <= _MAX_CHOICE_PASSAGE_CHARS
                and not _item_contested_for(idx, other_names)
                and _is_downward_child_only_text(str(item_texts[idx].get("content") or ""))
            }
            if downward_only_items and len(downward_only_items) < len(evidence_items):
                evidence_items -= downward_only_items
            part_items_ev = {
                idx for idx in evidence_items
                if idx in item_texts and (
                    idx in _shared
                    or _contains_anchor(
                        f"{item_texts[idx].get('content') or ''} {item_texts[idx].get('quote') or ''}",
                        _part_name,
                    )
                )
            }
            choice_anchors = [str(_part_name or "")]
            endpoint_names = [str(_part_name or ""), *cand_names_list]
            required_quotes: list[str] = []
            seen_quote_anchors: set[str] = set()
            turn_disclosable_cache: dict[str, bool] = {}
            for idx in sorted(evidence_items):
                it = item_texts.get(idx)
                if not it:
                    continue
                q_text = str(it.get("quote") or "").strip()
                if q_text:
                    q_key = _norm_anchor_key(q_text)
                    if q_key in seen_quote_anchors:
                        continue
                    if idx in part_items_ev or _item_contested_for(idx, other_names):
                        if q_key:
                            seen_quote_anchors.add(q_key)
                        if _quote_anchor_disclosable(
                            q_text,
                            endpoint_names,
                            other_names,
                            prepared_turns,
                            anchor_turn_cache,
                            turn_disclosable_cache=turn_disclosable_cache,
                        ):
                            choice_anchors.append(q_text)
                        required_quotes.append(q_text)
                else:
                    c_text = str(it.get("content") or "").strip()
                    if not c_text:
                        continue
                    c_key = _norm_anchor_key(c_text)
                    if c_key in seen_quote_anchors:
                        continue
                    if _item_contested_for(idx, other_names):
                        if c_key:
                            seen_quote_anchors.add(c_key)
                        if _quote_anchor_disclosable(
                            c_text,
                            endpoint_names,
                            other_names,
                            prepared_turns,
                            anchor_turn_cache,
                            turn_disclosable_cache=turn_disclosable_cache,
                        ):
                            choice_anchors.append(c_text)
                        required_quotes.append(c_text)
            cand_turn_names = [
                str(c.get("name") or "")
                for c in offered_cands
                if c.get("name")
                and (len(offered_cands) == 1 or int(c.get("shared_items") or 0) > 0)
            ]
            relevant_turns, extra_turns = _relevant_turns_for(
                source_turns, choice_anchors, other_names,
                cand_names=cand_turn_names,
                prepared_turns=prepared_turns,
                anchor_turn_cache=anchor_turn_cache)
            if not extra_turns and downward_children:
                filtered_turns = [
                    t for t in relevant_turns
                    if len(t) > _MAX_CHOICE_PASSAGE_CHARS
                    or not _is_downward_child_only_text(t)
                ]
                if filtered_turns:
                    relevant_turns = filtered_turns
            for t in extra_turns:
                required_quotes.append(t)
            if not undisclosable_followup and _has_unincluded_followup_turn(
                relevant_turns, prepared_turns, prepared_idxs_by_raw, other_names,
                all_entity_norms=all_entity_norms, sibling_part_names=sibling_part_names,
            ):
                undisclosable_followup = True
            if undisclosable_followup or (
                source_turns is not None and not _turns_fit_budget(relevant_turns)
            ):
                passage = None
            else:
                _other_norms = [
                    na for on in other_names
                    if (na := _norm_anchor_key(on)) and _has_word_char(na)
                ]
                passage = _choice_passage(
                    embed_list, evidence_items, source_turns,
                    anchors=choice_anchors, required_quotes=required_quotes,
                    selected_turns=relevant_turns,
                    other_norms=_other_norms,
                    endpoint_groups=([str(_part_name or "")], cand_names_list),
                    prepared_by_raw=prepared_by_raw,
                    _precomputed_norms=precomputed_norms)
            # Any contested sentence touching the part OR a candidate with an
            # anaphor ("Basic excludes it.") disables the deterministic fast-path.
            def _item_has_part_or_anaphor_contest(idx: int) -> bool:
                it = item_texts.get(idx)
                if not it:
                    return False
                for field_name in ("content", "quote"):
                    val = str(it.get(field_name) or "")
                    if not val:
                        continue
                    if not it.get("about_entities") and _is_followup_continuation(
                        val, other_names, for_disclosure=False
                    ):
                        return True
                    for sc_idx, (sc, sd) in enumerate(_split_sentences(val)):
                        if not sc.strip():
                            continue
                        sc_low = _normalize_width_and_fold(sc).replace("\u2019", "'").strip()
                        if (_starts_with_opener(sc_low, _CONTINUATION_OPENERS)
                                or sc_low.strip(" .!?") in _BARE_FRAGMENT_PHRASES):
                            return True
                        stoks = _raw_token_seq(sc)
                        is_contested = (
                            _has_framed_quote(sc)
                            or _has_question_mark(sd)
                            or _has_question_mark(sc)
                            or any(
                                t in _FAST_STOP_WORDS and not (t == "roadmap" and len(stoks) == 1)
                                for t in stoks
                            )
                        )
                        if not is_contested:
                            continue
                        if (idx in part_items_ev
                                or (sc_idx == 0 and _is_followup_continuation(
                                    sc, other_names, for_disclosure=False
                                ))
                                or (any(t in CONTAINMENT_ANAPHORA for t in stoks)
                                    and (len(stoks) <= 6
                                         or any(_contains_anchor(sc, cn)
                                                for cn in cand_names_list)))):
                            return True
                return False

            contested = any(_item_has_part_or_anaphor_contest(idx) for idx in evidence_items)
            # Keep the complete passage for privacy, quote and budget checks.
            if len(relevant_turns) > 1 and not extra_turns and len(offered_cands) == 1:
                first = relevant_turns[0]
                if all(_only_downtime_detail(t, first, _part_name) for t in relevant_turns[1:]):
                    relevant_turns = [first]
            source_turn_contested = undisclosable_followup
            if source_turns is not None and len(relevant_turns) == 1 and not source_turn_contested:
                pt_single = prepared_by_raw.get(relevant_turns[0])
                if pt_single is not None:
                    part_norm = _norm_anchor_key(_part_name)
                    cand_norms = [
                        na for cn in cand_names_list
                        if (na := _norm_anchor_key(cn)) and _has_word_char(na)
                    ]
                    source_turn_contested = pt_single.is_contested or (
                        bool(part_norm and cand_norms)
                        and sum(
                            1
                            for _sc, _sd, sc_norm, _st in pt_single.sentences
                            if (_contains_anchor_precomputed(sc_norm, part_norm)
                                and any(_contains_anchor_precomputed(sc_norm, cn)
                                        for cn in cand_norms))
                        ) >= 2
                    )
                else:
                    source_turn_contested = _text_is_contested(relevant_turns[0])
            pair_items_ev = {
                idx for idx in part_items_ev
                if any(
                    _contains_anchor(
                        f"{item_texts[idx].get('content') or ''} {item_texts[idx].get('quote') or ''}",
                        cn,
                    )
                    for cn in cand_names_list
                )
            }
            multi_turn = (
                (source_turns is not None and len(relevant_turns) > 1)
                or (source_turns is None and len(pair_items_ev) > 1)
                or bool(extra_turns)
                or contested
                or source_turn_contested
            )
            single_turn_ok = (source_turns is None or len(relevant_turns) <= 1) and not extra_turns
            lead_cand = cand_names_list[0] if cand_names_list else ""
            possessive_contested = (not single_turn_ok) or source_turn_contested
            if not possessive_contested:
                for idx in evidence_items:
                    it = item_texts.get(idx)
                    if not it:
                        continue
                    blob = f"{it.get('content') or ''} {it.get('quote') or ''}"
                    if (idx not in part_items_ev
                            and not (lead_cand and _contains_anchor(blob, lead_cand))
                            and not (not it.get("about_entities")
                                     and any(
                                         v and _is_followup_continuation(
                                             str(v), other_names, for_disclosure=False
                                         )
                                         for v in (it.get("content"), it.get("quote"))
                                     ))):
                        continue
                    for field_name in ("content", "quote"):
                        val = str(it.get(field_name) or "")
                        if not val:
                            continue
                        if not it.get("about_entities") and _is_followup_continuation(
                            val, other_names, for_disclosure=False
                        ):
                            possessive_contested = True
                            break
                        non_empty = [
                            (sc, sd) for sc, sd in _split_sentences(val) if sc.strip()
                        ]
                        for sc, sd in non_empty:
                            sc_low = _normalize_width_and_fold(sc).replace("\u2019", "'").strip()
                            if (_has_question_mark(sd)
                                    or _has_question_mark(sc)
                                    or _has_framed_quote(sc)
                                    or _starts_with_opener(sc_low, _CONTINUATION_OPENERS)
                                    or _strip_sent_punct(sc_low) in _BARE_FRAGMENT_PHRASES):
                                possessive_contested = True
                                break
                            for sub in _split_on_colons(sc):
                                if (any(t in _FAST_STOP_WORDS for t in _raw_token_seq(sub))
                                        and (_contains_anchor(sub, _part_name)
                                             or (lead_cand and _contains_anchor(sub, lead_cand)))):
                                    possessive_contested = True
                                    break
                            if possessive_contested:
                                break
                        if possessive_contested:
                            break
                        if ((len(non_empty) > 1 or idx not in _shared)
                                and _item_has_part_or_anaphor_contest(idx)):
                            possessive_contested = True
                            break
                    if possessive_contested:
                        break
            return passage, multi_turn, single_turn_ok, possessive_contested

        def _emit_chosen(
            chosen_list: Sequence[Mapping],
            band_name: str,
            rung_name: str,
            choice_meta: dict,
            cue_used: str | None = None,
            *,
            _part_name: str = str(part["name"]),
            _reuse: bool = reuse,
            _candidates: Sequence[Mapping] = candidates,
        ) -> None:
            for cand in chosen_list:
                container = str(cand["name"])
                part_name = _part_name
                store_id = str(cand.get("store_id") or "")
                if by_name.get(_fold(container)) is None and not store_id:
                    continue
                if cand["written_as"] == PART_FIRST:
                    src, dst = part_name, container
                else:
                    src, dst = container, part_name
                identity = (_fold(src), _fold(dst), str(cand["predicate"]))
                if identity in emitted:
                    continue
                emitted.add(identity)
                extra = {"container": container, "written_as": cand["written_as"]}
                if store_id:
                    extra |= {"source": SOURCE_STORE, "store_id": store_id}
                    stats.setdefault("store_parents_used", []).append(
                        {"name": container, "id": store_id})
                    scope_note = ("cross-document: the parent already exists in the "
                                  f"graph ({store_id}) and this document names no "
                                  "container; ")
                elif cue_used:
                    scope_note = (f"document context: {cand['shared_items']} shared "
                                  f"item(s); containment cue {cue_used!r}; ")
                else:
                    scope_note = (f"document context: {cand['shared_items']} shared "
                                  "item(s); ")
                out.append(Connection(
                    family=FAMILY_PART_OF, src=src, dst=dst,
                    predicate=str(cand["predicate"]), band=band_name, rung=rung_name,
                    evidence=(
                        f"declared containment {cand['declared_by']}: "
                        f"{cand['container_kind']} ⊃ {cand['part_kind']}; "
                        + scope_note
                        + ("stated as shared between containers"
                           if _reuse and not store_id else "")),
                    candidates=_candidates[:MAX_CHOICE_CANDIDATES],
                    choice=choice_meta, extra=extra))

        if store_backed:
            offered_cands = candidates[:MAX_CHOICE_CANDIDATES]
            offered = [str(c["name"]) for c in offered_cands] + [NONE]
            if any(_fold(name) == _fold(NONE) for name in offered[:-1]):
                stats["held"] += 1
                stats["store_parents_held"] = int(stats.get("store_parents_held") or 0) + 1
                out.append(Connection(
                    family=FAMILY_PART_OF, src=str(part["name"]), dst="",
                    predicate="", band="held", rung="held",
                    evidence="conflicting choice label: a candidate name matches `none`",
                    candidates=offered_cands))
                continue
            passage, _, _, _ = _build_part_passage(offered_cands)
            if passage is None:
                stats["held"] += 1
                stats["store_parents_held"] = int(stats.get("store_parents_held") or 0) + 1
                out.append(Connection(
                    family=FAMILY_PART_OF, src=str(part["name"]), dst="",
                    predicate="", band="held", rung="held",
                    evidence=(
                        "cross-document parent: no complete source passage fits "
                        "within the choice budget — nothing is bound"),
                    candidates=offered_cands))
                continue
            answer, rung, choice = _ask(
                f"part_of:{part['name']}",
                f"Element (potential part): {part['name']} ({part['kind']}) "
                "was stated by this document, which names no containing parent.\n"
                f"Source passage:\n{passage}\n"
                "Candidate EXISTING parent(s) already in the graph: "
                + ", ".join(
                    f"{c['name']} ({c['kind']})"
                    + (f" — {c['summary']}" if c.get("summary") else "")
                    for c in offered_cands)
                + ". Which parent contains or includes this element, or none?",
                offered, decider=decider, escalate=escalate, confirm=confirm)
            if answer is None or answer == NONE:
                stats["held"] += 1
                stats["store_parents_held"] = int(stats.get("store_parents_held") or 0) + 1
                out.append(Connection(
                    family=FAMILY_PART_OF, src=str(part["name"]), dst="",
                    predicate="", band="held", rung=rung,
                    evidence=(
                        "cross-document parent: the document names no container "
                        "and the stored-parent choice returned "
                        f"{'none' if answer == NONE else 'no answer'} — nothing "
                        "is bound (a stored parent is never auto-bound)"),
                    candidates=offered_cands, choice=choice))
                continue
            picked = next((c for c in offered_cands if str(c["name"]) == answer), None)
            if picked is None:
                stats["held"] += 1
                continue
            _emit_chosen([picked], "choice", rung, choice)
            continue

        # In-batch candidates: check reserved `none` BEFORE any deterministic fast path.
        choice_cands = candidates[:MAX_CHOICE_CANDIDATES]
        if any(_fold(str(c["name"])) == _fold(NONE) for c in choice_cands):
            stats["held"] += 1
            out.append(Connection(
                family=FAMILY_PART_OF, src=str(part["name"]), dst="",
                predicate="", band="held", rung="held",
                evidence="conflicting choice label: a candidate name matches `none`",
                candidates=choice_cands))
            continue
        passage, multi_turn, single_turn_ok, possessive_contested = _build_part_passage(
            choice_cands)
        cross_cands = [
            c for c in candidates
            if not _kind_matches(c.get("container_kind"), c.get("part_kind"))
        ]
        # Possessive-scoped entity names (e.g. "Alpha's login" under "Alpha",
        # when verbatim-grounded in an item and not multi-turn) explicitly carry
        # their container scope in the entity name itself.
        possessive_scoped_lead = (
            not top_same_kind
            and (single_candidate or int(top["shared_items"]) > int(candidates[1]["shared_items"]))
            and _fold(part.get("name")).startswith(_fold(top.get("name")) + "'s ")
            and any(
                _contains_anchor(
                    _verified_item_text(
                        item_texts[i],
                        source_turns,
                        sent_keys=source_sent_keys,
                        protected_names=dotted_entity_names,
                    ),
                    part.get("name"),
                )
                for i in shared_items if i in item_texts
            )
            and single_turn_ok
            and not possessive_contested
        )
        if possessive_scoped_lead:
            if source_turns is not None and passage is None:
                stats["held"] += 1
                out.append(Connection(
                    family=FAMILY_PART_OF, src=str(part["name"]), dst="",
                    predicate="", band="held", rung="held",
                    evidence=(
                        "no complete source passage fits within the choice "
                        "budget — nothing is bound"),
                    candidates=choice_cands))
                continue
            _emit_chosen([top], "band", "band", {})
            continue
        if not multi_turn:
            reused_cands = _disjoint_reuse_containers(
                cross_cands, part.get("name"), shared_items)
            if reused_cands and any(
                _states_containment(
                    embed_list, part, c.get("name"), part.get("name"),
                    source_turns=source_turns,
                    same_kind=_kind_matches(c.get("container_kind"), c.get("part_kind")),
                    source_sent_keys=source_sent_keys,
                ) is not None
                for c in reused_cands
            ):
                reused_cands = []
            if len(reused_cands) >= 2:
                if source_turns is not None and passage is None:
                    stats["held"] += 1
                    out.append(Connection(
                        family=FAMILY_PART_OF, src=str(part["name"]), dst="",
                        predicate="", band="held", rung="held",
                        evidence=(
                            "no complete source passage fits within the choice "
                            "budget — nothing is bound"),
                        candidates=choice_cands))
                    continue
                _emit_chosen(reused_cands, "band_reuse", "band", {})
                continue
            fwd_cue = _states_containment(
                embed_list, part, part.get("name"), top.get("name"),
                source_turns=source_turns, same_kind=top_same_kind,
                source_sent_keys=source_sent_keys)
            rev_cue = _states_containment(
                embed_list, part, top.get("name"), part.get("name"),
                source_turns=source_turns, same_kind=top_same_kind,
                source_sent_keys=source_sent_keys)
            strictly_leads = (
                not single_candidate
                and not top_same_kind
                and int(top["shared_items"]) > int(candidates[1]["shared_items"])
                and fwd_cue is not None
                and rev_cue is None
            )
            if (single_candidate and fwd_cue is not None and rev_cue is None) or strictly_leads:
                if source_turns is not None and passage is None:
                    stats["held"] += 1
                    out.append(Connection(
                        family=FAMILY_PART_OF, src=str(part["name"]), dst="",
                        predicate="", band="held", rung="held",
                        evidence=(
                            "no complete source passage fits within the choice "
                            "budget — nothing is bound"),
                        candidates=choice_cands))
                    continue
                _emit_chosen([top], "band", "band", {}, cue_used=fwd_cue)
                continue
            if not single_candidate and top_same_kind:
                fwd_matches: list[tuple[Mapping, str, str | None]] = []
                for cand in choice_cands:
                    sk = _kind_matches(cand.get("container_kind"), cand.get("part_kind"))
                    fc = _states_containment(
                        embed_list, part, part.get("name"), cand.get("name"),
                        source_turns=source_turns, same_kind=sk,
                        source_sent_keys=source_sent_keys)
                    if fc is not None:
                        rc = _states_containment(
                            embed_list, part, cand.get("name"), part.get("name"),
                            source_turns=source_turns, same_kind=sk,
                            source_sent_keys=source_sent_keys)
                        fwd_matches.append((cand, fc, rc))
                if len(fwd_matches) == 1 and fwd_matches[0][2] is None:
                    sole, sole_cue, _ = fwd_matches[0]
                    if source_turns is not None and passage is None:
                        stats["held"] += 1
                        out.append(Connection(
                            family=FAMILY_PART_OF, src=str(part["name"]), dst="",
                            predicate="", band="held", rung="held",
                            evidence=(
                                "no complete source passage fits within the choice "
                                "budget — nothing is bound"),
                            candidates=choice_cands))
                        continue
                    _emit_chosen([sole], "band", "band", {}, cue_used=sole_cue)
                    continue

        # Closed-choice path: filter out uncontested inverse same-kind candidates only
        # when a single clean turn states the reverse direction without contesting it.
        if not multi_turn:
            filtered_cands = [
                c for c in choice_cands
                if not (
                    _kind_matches(c.get("container_kind"), c.get("part_kind"))
                    and _states_containment(
                        embed_list, part, c.get("name"), part.get("name"),
                        source_turns=source_turns, same_kind=True,
                        source_sent_keys=source_sent_keys) is not None
                    and _states_containment(
                        embed_list, part, part.get("name"), c.get("name"),
                        source_turns=source_turns, same_kind=True,
                        source_sent_keys=source_sent_keys) is None
                )
            ]
        else:
            filtered_cands = list(choice_cands)
        if not filtered_cands:
            stats["held"] += 1
            out.append(Connection(
                family=FAMILY_PART_OF, src=str(part["name"]), dst="",
                predicate="", band="held", rung="held",
                evidence=(
                    "all same-kind candidates contradict stated containment "
                    "direction — held"),
                candidates=choice_cands))
            continue
        if any(_fold(str(c["name"])) == _fold(NONE) for c in filtered_cands):
            stats["held"] += 1
            out.append(Connection(
                family=FAMILY_PART_OF, src=str(part["name"]), dst="",
                predicate="", band="held", rung="held",
                evidence="conflicting choice label: a candidate name matches `none`",
                candidates=filtered_cands))
            continue
        if passage is None:
            stats["held"] += 1
            out.append(Connection(
                family=FAMILY_PART_OF, src=str(part["name"]), dst="",
                predicate="", band="held", rung="held",
                evidence=(
                    "no complete source passage fits within the choice "
                    "budget — nothing is bound"),
                candidates=filtered_cands))
            continue

        # Multi-parent shared parts (e.g. CB-26): when >= 2 candidates share
        # distinct item sets with the part, ask each eligible candidate independently
        # against the FULL shared passage so both true parents and zero-shared ones can bind.
        shared_cands = [c for c in filtered_cands if int(c["shared_items"]) > 0]
        shared_sets = [
            frozenset(shared_items & set((by_name.get(_fold(c.get("name"))) or {}).get("items") or ()))
            for c in shared_cands
        ]
        if len(shared_cands) >= 2 and len(set(shared_sets)) >= 2:
            for cand in filtered_cands:
                ans, rung, ch = _ask(
                    f"part_of:{part['name']}",
                    f"Element (potential part): {part['name']} ({part['kind']})\n"
                    f"Source passage:\n{passage}\n"
                    f"Candidate parent that might contain or include this element: "
                    f"{cand['name']} ({cand['kind']})",
                    [str(cand["name"]), NONE],
                    decider=decider, escalate=escalate, confirm=confirm)
                if ans == str(cand["name"]):
                    _emit_chosen([cand], "choice", rung, ch)
                else:
                    stats["held"] += 1
                    out.append(Connection(
                        family=FAMILY_PART_OF, src=str(part["name"]), dst="",
                        predicate="", band="held", rung=rung,
                        evidence=(
                            "the closed choice returned none"
                            if ans == NONE else
                            "ambiguous parent: the closed choice returned no answer"),
                        candidates=[cand], choice=ch))
            continue

        offered = [str(c["name"]) for c in filtered_cands] + [NONE]
        answer, rung, choice = _ask(
            f"part_of:{part['name']}",
            f"Element (potential part): {part['name']} ({part['kind']})\n"
            f"Source passage:\n{passage}\n"
            "Candidate parent(s) that might contain or include this element: "
            + ", ".join(f"{c['name']} ({c['kind']})" for c in filtered_cands),
            offered, decider=decider, escalate=escalate, confirm=confirm)
        if answer is None or answer == NONE:
            stats["held"] += 1
            if answer is None and single_candidate:
                why = ("no document-context evidence: the document mentions this "
                       "part beside its one declared container candidate but "
                       "states no anchored containment")
            elif answer is None:
                why = ("ambiguous parent: the document names more than one "
                       "declared container and none leads on context")
            else:
                why = "the closed choice returned none"
            out.append(Connection(
                family=FAMILY_PART_OF, src=str(part["name"]), dst="",
                predicate="", band="held", rung=rung,
                evidence=why, candidates=choice_cands, choice=choice))
            continue
        picked = next((c for c in filtered_cands if str(c["name"]) == answer), None)
        if picked is None:
            stats["held"] += 1
            continue
        _emit_chosen([picked], "choice", rung, choice)

    # Mereology anti-cycle guard: hold both edges on mutual 2-cycles proposed in
    # the same batch; skip edges whose inverse already exists in the input batch.
    proposed_pairs: set[tuple[str, str]] = set()
    for conn in out:
        if conn.band == "held" or conn.predicate not in CONTAINMENT_DIRECTION:
            continue
        if CONTAINMENT_DIRECTION[conn.predicate] == CONTAINER_FIRST:
            proposed_pairs.add((_fold(conn.src), _fold(conn.dst)))
        else:
            proposed_pairs.add((_fold(conn.dst), _fold(conn.src)))
    final_out: list[Connection] = []
    for conn in out:
        if conn.band == "held" or conn.predicate not in CONTAINMENT_DIRECTION:
            final_out.append(conn)
            continue
        if CONTAINMENT_DIRECTION[conn.predicate] == CONTAINER_FIRST:
            pair = (_fold(conn.src), _fold(conn.dst))
        else:
            pair = (_fold(conn.dst), _fold(conn.src))
        inverse = (pair[1], pair[0])
        if inverse in proposed_pairs:
            stats["held"] += 1
            final_out.append(Connection(
                family=FAMILY_PART_OF, src=str(conn.src), dst="",
                predicate="", band="held", rung="held",
                evidence=(
                    "anti-cycle guard: mutual containment proposed for both "
                    f"directions ({conn.src} <-> {conn.dst}) — held"),
                candidates=conn.candidates, choice=conn.choice))
        elif inverse in preexisting_containment:
            stats["held"] += 1
            final_out.append(Connection(
                family=FAMILY_PART_OF, src=str(conn.src), dst="",
                predicate="", band="held", rung="held",
                evidence=(
                    "inverse containment already exists in the input batch — "
                    f"not proposed ({conn.dst} <-> {conn.src})"),
                candidates=conn.candidates, choice=conn.choice))
        else:
            final_out.append(conn)
    return final_out


#: The words a document uses to state that a part serves MORE THAN ONE
#: container. Closed set: ``#14911``'s ``T-portfolio-reuse`` text says *"Both
#: Alpha and Beta use the same audit-log module … consumed by both"*.
REUSE_CUES: frozenset[str] = frozenset({
    "both", "same", "shared", "share", "shares", "common", "reuse", "reused",
    "consumed", "once",
})

CONTAINMENT_CUES: frozenset[str] = frozenset({
    "inside", "within", "contained",
})

CONTAINMENT_CUES_ANCHORED: frozenset[str] = frozenset({
    "includes", "include", "included", "comprise", "comprises", "comprised",
    "consists", "consisting", "composed", "comprising", "belongs", "belong",
    "contains", "contain", "haspart", "partof", "part",
})

CONTAINMENT_POSSESSIVE_CUES: frozenset[str] = frozenset({"has", "have"})

CONTAINMENT_ANAPHORA: frozenset[str] = frozenset({"it", "itself", "its"})


def _offered_predicate_cue_tokens(offered: Sequence[str]) -> frozenset[str]:
    """Exact normalized tokens (plus validated base-verb forms) for offered predicates."""
    tokens: set[str] = set()
    for pred_name in offered:
        split_text = re.sub(
            r"[\s_-]+", " ", re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", pred_name)
        )
        compact_text = re.sub(r"[\s_-]+", "", pred_name)
        for tok in (
            *_raw_token_seq(_normalize_width_and_fold(split_text)),
            *_raw_token_seq(_normalize_width_and_fold(compact_text)),
        ):
            if tok in _STOPWORDS:
                continue
            tokens.add(tok)
            stem = _base_verb_stem(tok)
            if stem != tok and len(stem) >= 3 and stem not in _STOPWORDS:
                tokens.add(stem)
    return frozenset(tokens)


def _dispatch_declared(
    embed_list: Mapping,
    entities: Sequence[Mapping],
    declared: Mapping[str, Sequence[tuple[str, str]]] | None,
    *,
    decider: Callable[..., Any] | None,
    escalate: Callable[[str, str, Sequence[str]], str | None] | None,
    stats: dict,
    store_entities: Sequence[Mapping] | None = None,
    source_turns: Sequence[str] | None = None,
    confirm: Callable[..., Any] | None = None,
    _prepared_turns: Sequence[_PreparedTurn] | None = None,
    _source_sent_keys: frozenset[str] | None = None,
    _anchor_turn_cache: dict[str, frozenset[int]] | None = None,
) -> list[Connection]:
    """The generic declared-relation search (``memberOf``, ``performs``,
    ``owns``, ``dependsOn``, ``addresses`` …).

    **Candidate generation.** A pair is a candidate only when

    * both endpoints are entities of THIS batch,
    * **some declared predicate admits exactly these two kinds** — the
      domain/range constraint, so a wrong-kind pair is never offered, and
    * the two mentions share at least one batch item (the document states them
      together), which is the kind-constrained *retrieval* leg: the batch's own
      context is the index, so no store read is needed to propose the pair.

    **Decision.** The closed choice is the pair's own admissible predicate set
    plus :data:`NONE`. Its SIZE decides the rung:

    * exactly one admissible predicate → ``band``: the declaration leaves no
      choice, so asking is theatre and the answer cannot differ;
    * several → closed choice; none answered → ``held`` (reported, no edge).

    **``#15701`` — the cross-document partner.** A pair may also be
    ``(batch entity, ALREADY-STORED entity)``, and only when BOTH the declarations
    admit those two kinds AND **this document names the stored entity** (its name
    occurs in the batch's own text). ⛔ That mention test is what keeps this from
    being a store search: a relation is only proposed where the document itself
    refers to the counterpart, so ``T-cross-document``'s feature (whose document never
    names the product) cannot acquire a declared edge it never stated. A
    store-backed pair is **NEVER** band-bound, not even with one admissible
    predicate — the choice is always asked, ``none`` is always offered, and an
    unanswered one is ``held``. The band arm exists for pairs the DOCUMENT stated
    together; a stored partner's edge is a model's call, or nothing.

    The emitted predicate is always the DECLARED spelling
    (:func:`relation_guards.canonical_predicate`).
    """
    if declared is None:
        declared = declared_relation_pairs() or {}
    emitted = _existing_edges(embed_list)
    batch_folds = {_fold(e.get("name")) for e in entities}
    # The document's own words, one token list PER SENTENCE — the mention test a stored
    # partner must pass, on BOTH sides in ONE token space (`_cased_tokens`).
    #
    # ⛔ THREE PROPERTIES, each earned by a measured miss (`#15701` review):
    #  * PUNCTUATION is dropped on both sides — `_fold` keeps it, so a `_fold`-ed
    #    name could never match tokenised text and `Acme, Inc.` was a silent no-op;
    #  * FUNCTION WORDS are kept — a stopword-filtered name is not the same token
    #    space as the text, so `Ministry of Finance` matched before the punctuation
    #    fix and stopped after it, trading one silent-no-op class for another;
    #  * CASE IS KEPT, and a ONE-WORD name needs the capital to come from somewhere
    #    other than the start of the item — a lowercased fold matched the ordinary
    #    word ("the platform team"), and even a case-preserving one matched
    #    "Platform teams shipped …", whose capital is the SENTENCE's, not the name's.
    # ⛔ PER ITEM, never one joined string: joining the batch's items put a space
    # between two documents' words and manufactured a contiguous run no item stated
    # (`"…benchmarked Acme."` + `"Corp shipped…"` matched `Acme Corp`).
    # ⛔ PER SENTENCE, not per item: a capital is proper-noun evidence only where it
    # is not the opening of a sentence. See `_sentence_tokens`.
    sentence_tokens = [
        tokens
        for _index, item in _batch_items(embed_list)
        for tokens in _sentence_tokens(item.get("content"))
    ]

    pairs: list[tuple[Mapping, Mapping, bool]] = []
    seen: set[frozenset[str]] = set()
    partners: list[tuple[Mapping, bool]] = [
        (b, False) for b in entities]
    for stored in store_entities or ():
        if not isinstance(stored, Mapping):
            continue
        fold = _fold(stored.get("name"))
        name_tokens = _cased_tokens(stored.get("name"))
        # ⛔ The document must NAME it, case included, and it must not be one of this
        # batch's own entities (in-batch precedence). Either condition alone would let
        # a stored homonym — or the ORDINARY WORD a one-word name happens to be —
        # stand in for the entity the document actually wrote.
        if (not fold or not name_tokens or fold in batch_folds
                or not any(_mentions_name(tokens, name_tokens)
                           for tokens in sentence_tokens)):
            continue
        partners.append((stored, True))
    adm_cache: dict[tuple[str | None, str | None], list[dict]] = {}

    def _admissible_cached(k1: object, k2: object) -> list[dict]:
        key = (k1 if isinstance(k1, str) else None, k2 if isinstance(k2, str) else None)
        cached = adm_cache.get(key)
        if cached is None:
            cached = admissible_predicates(k1, k2, declared)
            adm_cache[key] = cached
        return cached

    for a in entities:
        for b, from_store in partners:
            if a is b:
                continue
            ka = _fold(a.get("name"))
            kb = _fold(b.get("name"))
            # ONE decision per unordered pair: `admissible_predicates` already
            # reports the reverse orientation, so iterating both orders would ask
            # the same question twice and count one ambiguity as two.
            pair_fold = frozenset((ka, kb))
            if not ka or not kb or pair_fold in seen:
                continue
            if not from_store and not (
                    set(a.get("items") or ()) & set(b.get("items") or ())):
                continue
            admitted = _admissible_cached(a.get("kind"), b.get("kind"))
            if not admitted:
                continue
            seen.add(pair_fold)
            pairs.append((a, b, from_store))
    pairs.sort(key=lambda p: (str(p[0].get("name")).casefold(),
                              str(p[1].get("name")).casefold()))
    if len(pairs) > MAX_PAIRS_PER_FAMILY:
        pairs = pairs[:MAX_PAIRS_PER_FAMILY]
        stats["truncated"] += 1
    out: list[Connection] = []
    item_texts = {index: item for index, item in _batch_items(embed_list)}
    all_entity_names = [str(e.get("name") or "") for e in entities if e.get("name")]
    all_entity_norms = [k for n in all_entity_names if (k := _norm_anchor_key(n)) and _has_word_char(k)]
    dotted_entity_names = tuple(n for n in all_entity_names if "." in n)
    prepared_turns: Sequence[_PreparedTurn] | None = (
        _prepared_turns
        if _prepared_turns is not None
        else (
            _prepare_source_turns(source_turns, protected_names=dotted_entity_names)
            if source_turns is not None
            else None
        )
    )
    source_sent_keys: frozenset[str] | None = (
        _source_sent_keys
        if _source_sent_keys is not None
        else (
            frozenset().union(*(pt.sentence_keys for pt in prepared_turns))
            if source_turns is not None and prepared_turns is not None else None
        )
    )
    anchor_turn_cache: dict[str, frozenset[int]] = (
        _anchor_turn_cache if _anchor_turn_cache is not None else {}
    )
    prepared_by_raw: dict[str, _PreparedTurn] = {
        pt.raw_turn: pt for pt in (prepared_turns or ())
    }
    prepared_idxs_by_raw: dict[str, list[int]] = {}
    for _k_pt, _pt_cand in enumerate(prepared_turns or ()):
        prepared_idxs_by_raw.setdefault(_pt_cand.raw_turn, []).append(_k_pt)
    precomputed_norms: dict[str, str] = {
        pt.raw_turn: pt.norm_turn for pt in (prepared_turns or ())
    }

    def _item_contested_decl(
        idx: int,
        other_names: Sequence[str] = (),
        extra_cues: Sequence[str] | frozenset[str] = (),
    ) -> bool:
        item = item_texts.get(idx)
        if not item:
            return False
        for field_name in ("content", "quote"):
            val = str(item.get(field_name) or "")
            if not val:
                continue
            if not item.get("about_entities") and _is_followup_continuation(
                val, other_names, extra_cues, for_disclosure=False
            ):
                return True
            if _text_is_contested(val):
                return True
        return False

    def _states_declared_directly(src_name: str, dst_name: str, pred_name: str, shared: set[int]) -> bool:
        split_pred = _raw_token_seq(_normalize_width_and_fold(
            re.sub(r"[\s_-]+", " ", re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", pred_name))
        ))
        compact_pred = _raw_token_seq(_normalize_width_and_fold(re.sub(r"[\s_-]+", "", pred_name)))
        variants = [v for v in (split_pred, compact_pred) if v]
        if not variants:
            return False
        for idx in sorted(shared):
            item_obj = item_texts.get(idx)
            if item_obj is None:
                continue
            val = _verified_item_text(
                item_obj, source_turns, sent_keys=source_sent_keys, protected_names=dotted_entity_names
            )
            if not val or _has_framed_quote(val) or _has_question_mark(val):
                continue
            non_empty_sents = [
                (sc, sd)
                for sc, sd in _split_sentences(val, protected_names=dotted_entity_names)
                if sc.strip()
            ]
            turn_anaphora = CONTAINMENT_ANAPHORA | {"that", "this"}
            invalid_after = [False] * len(non_empty_sents)
            seen_invalid = False
            for s_i in range(len(non_empty_sents) - 1, -1, -1):
                invalid_after[s_i] = seen_invalid
                lc, ld = non_empty_sents[s_i]
                if (
                    _sentence_is_contested(lc, ld)
                    or not (_contains_anchor(lc, src_name) or _contains_anchor(lc, dst_name))
                    or bool(set(_raw_token_seq(lc)) & turn_anaphora)
                ):
                    seen_invalid = True
            for s_idx, (chunk, delim) in enumerate(non_empty_sents):
                if invalid_after[s_idx]:
                    continue
                if (
                    _has_question_mark(delim)
                    or _has_question_mark(chunk)
                    or "$" in chunk
                    or _has_colon_like(chunk)
                    or _has_framed_quote(chunk)
                ):
                    continue
                toks = _raw_token_seq(chunk)
                if (
                    not toks
                    or any(t in _FAST_STOP_WORDS for t in toks)
                    or _has_unaccounted_non_ascii_words(chunk, (src_name, dst_name))
                ):
                    continue
                s_spans = _validated_entity_spans(chunk, toks, src_name)
                d_spans = _validated_entity_spans(chunk, toks, dst_name)
                if not (s_spans and d_spans):
                    continue
                n_toks = len(toks)
                lead_det = 0
                while lead_det < n_toks and toks[lead_det] in {"the", "a", "an", "our"}:
                    lead_det += 1
                tail_d = [(ds, de) for ds, de in d_spans if de == n_toks]
                if not tail_d:
                    continue
                d_start = tail_d[0][0]
                det_before_d = d_start
                while det_before_d > 0 and toks[det_before_d - 1] in {"the", "a", "an", "its", "our", "their"}:
                    det_before_d -= 1
                lead_s = [(ss, se) for ss, se in s_spans if ss <= lead_det]
                if not lead_s:
                    continue
                for pv in variants:
                    pv_len = len(pv)
                    for _ss, se in lead_s:
                        p0 = se
                        p1 = p0 + pv_len
                        if det_before_d <= p1 <= d_start and toks[p0:p1] == pv:
                            return True
        return False

    for a, b, from_store in pairs:
        admitted = _admissible_cached(a.get("kind"), b.get("kind"))
        if not admitted:
            continue
        src, dst = str(a["name"]), str(b["name"])
        admitted = [r for r in admitted
                    if r["predicate"] not in CONTAINMENT_DIRECTION]
        if not admitted:
            continue
        forward = [r for r in admitted if r["orientation"] == "forward"]
        reversed_rows = [r for r in admitted if r["orientation"] == "reversed"]
        rows = forward or reversed_rows
        if not rows:
            continue
        if not forward:
            src, dst = dst, src
        offered = sorted({str(r["predicate"]) for r in rows})
        pair_cue_tokens = _offered_predicate_cue_tokens(offered)
        pair_key = (_fold(src), _fold(dst))
        if any(_fold(name) == _fold(NONE) for name in offered):
            stats["held"] += 1
            if from_store:
                stats["store_partners_held"] = int(stats.get("store_partners_held") or 0) + 1
            out.append(Connection(
                family=FAMILY_DECLARED, src=src, dst=dst, predicate="",
                band="held", rung="held",
                evidence="conflicting choice label: an offered predicate matches `none`",
                extra={"declared": offered}))
            continue
        a_items = set(a.get("items") or ())
        b_items = set() if from_store else set(b.get("items") or ())
        both_items = a_items & b_items
        evidence_items = a_items if from_store else (a_items | b_items)
        other_names = [
            n for n in all_entity_names
            if _fold(n) != _fold(src) and _fold(n) != _fold(dst)
        ]
        undisclosable_followup = False
        fu_item_cache: dict[tuple[str, bool], bool] = {}

        def _cached_fu_decl(
            val: str,
            for_disc: bool,
            _other: Sequence[str] = other_names,
            _cues: frozenset[str] = pair_cue_tokens,
            _cache: dict[tuple[str, bool], bool] = fu_item_cache,
        ) -> bool:
            ck = (val, for_disc)
            res = _cache.get(ck)
            if res is None:
                res = _is_followup_continuation(val, _other, _cues, for_disclosure=for_disc)
                _cache[ck] = res
            return res

        for idx, it in item_texts.items():
            if idx in evidence_items:
                continue
            blob = f"{it.get('content') or ''} {it.get('quote') or ''}"
            if _contains_anchor(blob, src) or _contains_anchor(blob, dst):
                evidence_items.add(idx)
        pair_idxs = set(both_items) if both_items else set(evidence_items)
        fu_disc_idxs, fu_undisc = _scan_attributed_followups(
            item_texts, pair_idxs, all_entity_norms, pair_cue_tokens,
            lambda v: _cached_fu_decl(v, False),
            fu_disclose=lambda v: _cached_fu_decl(v, True),
            include_tagged=(source_turns is None),
            evidence_idxs=evidence_items,
        )
        evidence_items |= fu_disc_idxs
        if fu_undisc:
            undisclosable_followup = True
        decl_anchors = [src, dst]
        decl_endpoint_names = [src, dst]
        decl_required_quotes: list[str] = []
        seen_quote_anchors: set[str] = set()
        turn_disclosable_cache: dict[str, bool] = {}
        for idx in sorted(evidence_items):
            it = item_texts.get(idx)
            if not it:
                continue
            q_text = str(it.get("quote") or "").strip()
            if q_text:
                q_key = _norm_anchor_key(q_text)
                if q_key in seen_quote_anchors:
                    continue
                if q_key:
                    seen_quote_anchors.add(q_key)
                if _quote_anchor_disclosable(
                    q_text,
                    decl_endpoint_names,
                    other_names,
                    prepared_turns,
                    anchor_turn_cache,
                    pair_cue_tokens,
                    turn_disclosable_cache=turn_disclosable_cache,
                ):
                    decl_anchors.append(q_text)
                decl_required_quotes.append(q_text)
            else:
                c_text = str(it.get("content") or "").strip()
                if not c_text:
                    continue
                c_key = _norm_anchor_key(c_text)
                if c_key in seen_quote_anchors:
                    continue
                if _item_contested_decl(idx, other_names, pair_cue_tokens):
                    if c_key:
                        seen_quote_anchors.add(c_key)
                    if _quote_anchor_disclosable(
                        c_text,
                        decl_endpoint_names,
                        other_names,
                        prepared_turns,
                        anchor_turn_cache,
                        pair_cue_tokens,
                        turn_disclosable_cache=turn_disclosable_cache,
                    ):
                        decl_anchors.append(c_text)
                    decl_required_quotes.append(c_text)
        relevant_turns, extra_turns = _relevant_turns_for(
            source_turns, decl_anchors, other_names,
            extra_cues=pair_cue_tokens,
            prepared_turns=prepared_turns,
            anchor_turn_cache=anchor_turn_cache)
        for t in extra_turns:
            decl_required_quotes.append(t)
        if not undisclosable_followup and _has_unincluded_followup_turn(
            relevant_turns, prepared_turns, prepared_idxs_by_raw, other_names,
            pair_cue_tokens, all_entity_norms=all_entity_norms,
        ):
            undisclosable_followup = True
        source_turn_contested = undisclosable_followup
        followup_over_budget = undisclosable_followup
        if source_turns is not None and len(relevant_turns) == 1 and not source_turn_contested:
            pt_decl = prepared_by_raw.get(relevant_turns[0])
            source_turn_contested = (
                pt_decl.is_contested if pt_decl is not None
                else _text_is_contested(relevant_turns[0])
            )
        multi_or_contested = (
            (source_turns is not None and len(relevant_turns) > 1)
            or bool(extra_turns)
            or any(_item_contested_decl(idx, other_names, pair_cue_tokens) for idx in evidence_items)
            or source_turn_contested
        )
        declared_single_ok = (
            len(offered) == 1
            and not from_store
            and not multi_or_contested
            and _states_declared_directly(src, dst, offered[0], both_items)
        )
        passage: str | None = None
        if followup_over_budget or (source_turns is not None and not _turns_fit_budget(relevant_turns)):
            passage = None
            declared_single_ok = False
        elif declared_single_ok and source_turns is not None:
            _decl_other_norms = [
                na for on in other_names
                if (na := _norm_anchor_key(on)) and _has_word_char(na)
            ]
            passage = _choice_passage(
                embed_list, evidence_items, source_turns,
                anchors=decl_anchors,
                required_quotes=decl_required_quotes,
                selected_turns=relevant_turns,
                other_norms=_decl_other_norms,
                endpoint_groups=([src], [dst]),
                prepared_by_raw=prepared_by_raw,
                _precomputed_norms=precomputed_norms)
            if passage is None:
                declared_single_ok = False
        if declared_single_ok:
            predicate, band, rung, choice = offered[0], "band", "band", {}
        else:
            # ⛔ `#15701`: a stored partner's edge is a MODEL's call or nothing. The
            # band arm exists for pairs the document stated TOGETHER (both endpoints
            # in this batch); it must not reach a pair whose other end is a graph
            # node the document merely mentioned.
            if passage is None and not (
                followup_over_budget or (source_turns is not None and not _turns_fit_budget(relevant_turns))
            ):
                _decl_other_norms = [
                    na for on in other_names
                    if (na := _norm_anchor_key(on)) and _has_word_char(na)
                ]
                passage = _choice_passage(
                    embed_list, evidence_items, source_turns,
                    anchors=decl_anchors,
                    required_quotes=decl_required_quotes,
                    selected_turns=relevant_turns,
                    other_norms=_decl_other_norms,
                    endpoint_groups=([src], [dst]),
                    prepared_by_raw=prepared_by_raw,
                    _precomputed_norms=precomputed_norms)
            if passage is None:
                stats["held"] += 1
                if from_store:
                    stats["store_partners_held"] = (
                        int(stats.get("store_partners_held") or 0) + 1)
                out.append(Connection(
                    family=FAMILY_DECLARED, src=src, dst=dst, predicate="",
                    band="held", rung="held",
                    evidence=(
                        "no complete source passage fits within the choice "
                        "budget — nothing is bound"),
                    extra={"declared": offered}))
                continue
            src_kind = a.get("kind") if forward else b.get("kind")
            dst_kind = b.get("kind") if forward else a.get("kind")
            answer, rung, choice = _ask(
                f"declared:{src}->{dst}",
                (f"{src} ({src_kind}) -> {dst} ({dst_kind}) are stated together.\n"
                 f"Source passage:\n{passage}\n"
                 f"Which declared relation holds from {src} to {dst}?" if not from_store else
                 f"{src} ({src_kind}) and existing {dst} ({dst_kind}) are mentioned.\n"
                 f"Source passage:\n{passage}\n"
                 f"Does a declared relation hold from {src} to {dst}?"),
                [*offered, NONE], decider=decider, escalate=escalate, confirm=confirm)
            if answer is None or answer == NONE:
                stats["held"] += 1
                if from_store:
                    stats["store_partners_held"] = (
                        int(stats.get("store_partners_held") or 0) + 1)
                out.append(Connection(
                    family=FAMILY_DECLARED, src=src, dst=dst, predicate="",
                    band="held", rung=rung,
                    evidence=("the declarations offer "
                              f"{', '.join(offered)} and the choice returned "
                              f"{'none' if answer == NONE else 'no answer'}"),
                    choice=choice,
                    extra={"declared": offered}))
                continue
            predicate, band = answer, "choice"
        identity = (pair_key[0], pair_key[1], predicate)
        if identity in emitted:
            continue
        emitted.add(identity)
        extra: dict = {"declared": offered}
        if from_store:
            extra |= {"source": SOURCE_STORE, "store_id": str(b.get("id") or "")}
            stats.setdefault("store_partners_used", []).append(
                {"name": str(b.get("name")), "id": str(b.get("id") or "")})
        out.append(Connection(
            family=FAMILY_DECLARED, src=src, dst=dst, predicate=predicate,
            band=band, rung=rung,
            evidence=(f"declared for {a.get('kind')} -> {b.get('kind')}: "
                      f"{', '.join(offered)}; "
                      + (f"the document names the existing {b.get('name')} "
                         f"({b.get('id')})" if from_store
                         else "both named in one batch item")),
            choice=choice, extra=extra))
    return out



# ── 3. mitigation — edge-level search over operators ───────────────────────


def _dispatch_mitigation(
    embed_list: Mapping,
    entities: Sequence[Mapping],
    *,
    decider: Callable[..., Any] | None,
    escalate: Callable[[str, str, Sequence[str]], str | None] | None,
    stats: dict,
) -> list[Connection]:
    """``mitigated_by`` — an argument that weakens an EXISTING inference must
    land on the **operator**, never float as a new point.

    **Candidate search is edge-level, not entity-level.** The candidates are the
    capture's own operators (``IMPL``/``NAND``/``coherence`` rows), and each one's
    identity is its ENDPOINT PAIR — so ``A supports B`` is a thing an argument can
    attack, while a point is not. This is the ``undercutting`` shape the research
    names: attack the inference, not the claim.

    **A candidate is offered only when the attacking text names the operator's
    topic** — at least one endpoint of the operator, or the subject the operator's
    endpoints share. A weakening argument that names neither end is not evidence
    about that operator.

    **Strength is a declared BAND, not a score** (:data:`STRENGTH_BANDS`): what
    the argument ATTACKS sets the value — the inference (``0.5``), its evidence
    (``0.3``), or neither (``0.1``). ⛔ It is never a model output: the model may
    choose WHICH operator is attacked (a closed choice), never how much a
    weakening weighs.

    **The operator is emitted as the existing ``MITIGATES`` row** that
    ``commit_ops`` already consumes (``{src, dst, op_type: "MITIGATES",
    target_edge: {src, dst, op_type}, strength}``) — the mitigation Point and its
    ``mitigated_by`` edge are the writer's, so ONTOLOGY §3.9's hard rule ("a
    ``mitigated_by`` edge can ONLY be written by ``mitigate_operator``") is
    respected by construction.
    """
    operators = _operator_rows(embed_list)
    if not operators:
        return []
    attacks: list[tuple[int, str, frozenset[str]]] = []
    for i, item in enumerate(embed_list.get("points") or ()):
        if not isinstance(item, Mapping):
            continue
        content = str(item.get("content") or "")
        tokens = _content_set(content)
        if not tokens & (REFUTATION_CUES | WEAKENING_CUES):
            continue
        attacks.append((i, content, tokens))
    if not attacks:
        return []
    out: list[Connection] = []
    eligible = 0
    for op_index, op in enumerate(operators):
        src = str(op.get("src") or "")
        dst = str(op.get("dst") or "")
        op_type = str(op.get("op_type") or "")
        if op_type == "MITIGATES" or not src or not dst:
            continue
        eligible += 1
        if eligible > MAX_PAIRS_PER_FAMILY:
            break
        topic: frozenset[str] = frozenset()
        for end in (src, dst):
            topic |= _content_set(end)
        for item_index, content, tokens in attacks:
            if not (tokens & topic):
                continue
            # ⛔ Compare in the OPERATOR'S ref space (point CONTENT), not to an
            # entity NAME: an operator endpoint is a point content/id and the
            # extractor forbids an entity name there, so the old comparison was
            # between two disjoint spaces and could only fire on an illegal
            # capture. An attack that IS one of the bridge's ends is the bridge's
            # own premise, not a mitigation of it.
            if _fold(content) in {_fold(src), _fold(dst)}:
                continue
            strength_band = _strength_band(tokens, content)
            out.append(Connection(
                family=FAMILY_MITIGATION,
                # ⛔ BOTH ends are POINT CONTENT refs, which is the S5
                # ``MITIGATES`` convention (`extractor_v2`'s prompt: *"src = the
                # action point's exact content, dst = the risk point's exact
                # content"*) and what ``remap_operator_endpoint_refs`` remaps.
                # An INDEX here would be an unremappable ref the writer resolves
                # to nothing — the mitigation would be dropped with a warning
                # while the record claimed it was found.
                src=str(_item_subject(embed_list, item_index) or ""),
                dst=str(op.get("dst") or ""), predicate="MITIGATES",
                band="band", rung="band",
                evidence=(f"attacks the operator {src!r} -> {dst!r} "
                          f"({op_type}): names {sorted(tokens & topic)}; "
                          f"strength band {strength_band}"),
                extra={
                    "op_type": "MITIGATES",
                    "target_edge": {"src": src, "dst": dst, "op_type": op_type},
                    "strength": STRENGTH_BANDS[strength_band],
                    "strength_band": strength_band,
                    "mitigation_content": content,
                    "operator_index": op_index,
                }))
            break
    return out


def _item_subject(embed_list: Mapping, item_index: int) -> str:
    """The attacking item's own statement — the mitigation Point's content.

    Read from the item, never synthesised: the writer creates a Point from it, and
    a paraphrase invented here would be a claim the source did not make.
    """
    item = _item_at(embed_list, item_index)
    return str(item.get("content") or "")


def _item_at(embed_list: Mapping, item_index: int) -> Mapping:
    """The item an index names, in :func:`_batch_items`' batch-global space.

    ⛔ Resolved through the SAME helper the indices are produced by, not a
    second convention: an index minted as points-then-events but read as
    points-only would silently answer "" for every event.
    """
    for index, item in _batch_items(embed_list):
        if index == item_index:
            return item
    return {}


def _strength_band(tokens: frozenset[str], content: str) -> str:
    """Which declared strength band this weakening argument lands in.

    ``inference`` when the text attacks the CONNECTION (the causal word, or an
    explicit statement that the claim is weaker than it sounds); ``evidence`` when
    it narrows what the inference rests on (sample, timeframe, cohort);
    ``doubt`` otherwise.

    ⛔ Ordered by SPECIFICITY, not by strength: the EVIDENCE class wins when both
    match, because naming what the inference rests on ("covers only the first
    quarter", "excludes the migrated cohort") is a statement about THIS
    argument's target, while ``so`` / ``because`` are discourse connectives that
    appear in almost any conclusion sentence — a rule that let a connective
    outrank the evidence class would price every evidence-narrowing argument as
    an inference attack. Both classes still beat ``doubt``, which is what an
    argument that names neither gets.
    """
    if tokens & EVIDENCE_CUES:
        return "evidence"
    if tokens & INFERENCE_CUES:
        return "inference"
    return "doubt"


# ── 4. IMPL — same subject, similarity, entailment check ───────────────────


def _dispatch_impl(
    embed_list: Mapping,
    entities: Sequence[Mapping],
    *,
    decider: Callable[..., Any] | None,
    escalate: Callable[[str, str, Sequence[str]], str | None] | None,
    stats: dict,
) -> list[Connection]:
    """``IMPL`` — a claim that SUPPORTS another, same subject, same topic.

    **Candidate generation** is same-subject + similarity: two points that share
    their subject entity and whose content overlaps (``>= IMPL_MIN_SIMILARITY``)
    are candidates for a support edge. **The decision is an ENTAILMENT check**,
    not a similarity threshold — a similarity number says the two sentences are
    about the same thing, never that one entails the other, which is why the
    choice is offered at all.

    The rungs: a candidate pair whose content is a RESTATEMENT (one side's
    content tokens are a subset of the other's) is ``band`` — nothing new is
    claimed, so nothing is supported; it is skipped rather than held, because the
    correct edge count is zero and it is a known-correct zero. Anything else is a
    closed choice over ``("supports", none)`` and, unanswered, ``held``.

    ⛔ No edge is emitted without an answered choice: an IMPL edge the model did
    not confirm would move EP on a claim nobody made.
    """
    points = [p for p in (embed_list.get("points") or ())
              if isinstance(p, Mapping) and str(p.get("content") or "").strip()]
    if len(points) < 2:
        return []
    out: list[Connection] = []
    pairs = 0
    for i, a in enumerate(points):
        for j, b in enumerate(points):
            if j <= i:
                continue
            if pairs >= MAX_PAIRS_PER_FAMILY:
                break
            ta, tb = _content_set(a.get("content")), _content_set(b.get("content"))
            if not ta or not tb:
                continue
            shared_subject = {_fold(n) for n in (a.get("about_entities") or ())} \
                & {_fold(n) for n in (b.get("about_entities") or ())}
            sim = cosine(ta, tb)
            if sim < IMPL_MIN_SIMILARITY or not shared_subject:
                continue
            if ta <= tb or tb <= ta:
                stats["restatement"] += 1
                continue
            pairs += 1
            offered = ["supports", NONE]
            pair_text, pair_truncated = _impl_pair_text(
                a.get("content"), b.get("content"))
            impl_extra: dict = {"similarity": round(sim, 3)}
            answer, rung, choice = _ask(
                # ⛔ The id must identify the QUESTION: `b` is `points[j]`, not
                # `points[i+1]` (the inner loop skips), so the old
                # `f"impl:{i}->{i+1}"` named (0,1) for both (0,1) and (0,2) and a
                # decider answering by id answered both.
                f"impl:{i}->{j}", pair_text,
                offered, decider=decider, escalate=escalate,
                escalate_text=_impl_pair_full(
                    a.get("content"), b.get("content")))
            # Disclose truncation only when the seam actually read the cut pair:
            # the escalate rung is handed the unbudgeted pair, so a verdict from
            # it (or a held decision where no decider ran) was never cut.
            trunc_note = ""
            if pair_truncated and decider is not None and rung != "escalated":
                impl_extra["truncated"] = True
                stats["impl_pairs_truncated"] = (
                    int(stats.get("impl_pairs_truncated") or 0) + 1)
                trunc_note = "; pair truncated to fit the choice budget"
            if answer != "supports":
                stats["held"] += 1
                out.append(Connection(
                    family=FAMILY_IMPL, src=str(a.get("content")),
                    dst=str(b.get("content")), predicate="IMPL", band="held",
                    rung=rung,
                    evidence=("the entailment check returned "
                              f"{answer or 'no answer'} (similarity "
                              f"{sim:.2f}){trunc_note}"),
                    choice=choice, extra=impl_extra))
                continue
            out.append(Connection(
                family=FAMILY_IMPL, src=str(a.get("content")),
                dst=str(b.get("content")), predicate="IMPL", band="choice",
                rung=rung,
                evidence=(f"entailment confirmed by the {rung} rung; same "
                          f"subject {sorted(shared_subject)}; similarity "
                          f"{sim:.2f}{trunc_note}"),
                choice=choice, extra={**impl_extra, "op_type": "IMPL"}))
    return out


#: The similarity below which two points are not even candidates for an
#: entailment check — a floor, not a verdict: above it the CHOICE decides, and
#: below it the two sentences are not about the same statement at all.
IMPL_MIN_SIMILARITY = 0.30


# ── 5. NAND — question-scoped, NLI triage, cosine baseline reported ────────


def _assertion_rows(embed_list: Mapping) -> list[dict]:
    """The batch's assertions in ONE shape, with the entity set each references.

    Factored out of :func:`question_scope` so the candidate generators cannot drift:
    every generator must see the same content, the same tokens and the same ORDERED
    view (:func:`_refutation_cues_in` needs adjacency, which a set cannot see).
    Rows without content, without tokens or without an entity are dropped here, once.
    """
    rows: list[dict] = []
    for section in ("points", "events"):
        for i, item in enumerate(embed_list.get(section) or ()):
            if not isinstance(item, Mapping):
                continue
            content = str(item.get("content") or "").strip()
            if not content:
                continue
            names = frozenset(
                _fold(n) for n in _iter_names(item.get("about_entities"))
                if _fold(n))
            if not names:
                continue
            tokens = _content_set(content)
            if not tokens:
                continue
            rows.append({
                "index": i, "section": section, "content": content,
                "tokens": tokens, "names": names,
                # ⛔ the SOURCE this assertion came from (`doc_id` / `source_id` /
                # `source_ref`) — the standing a replacement must have. Graded by
                # `_same_source`; an unstated side is not treated as sameness. Read
                # through ONE reader so a `None` / boolean / whitespace-only spelling
                # is UNSTATED here rather than becoming the string `"None"` — which
                # would make a single-source capture look cross-source.
                "source_ref": _clean_source_ref(item),
                "token_seq": tuple(_content_tokens(content))})
    return rows


#: The three keys an assertion may state its source with, in precedence order. ⛔ ONE
#: spelling per module, ASSERTED equal to `extractor_v2._PROVENANCE_KEYS` in
#: `tests/test_14198_hybrid_seam.py`: the strip that removes a model's keys and the reader
#: that grades them must never grow apart — a fourth spelling read-but-not-stripped is the
#: exact hole `#16005` closed (#16005 review).
_PROVENANCE_KEYS = ("doc_id", "source_id", "source_ref")


def _clean_source_ref(item: Mapping[str, Any]) -> str | None:
    """An assertion's source identity, or ``None`` when it states none (#15892).

    ⛔ THE CONSUMER'S READER, so *unstated* has one meaning. ``None`` / a boolean /
    a whitespace-only string is not an identity: `str(True)` is ``"True"`` and
    `str(None)` is ``"None"``, either of which would reach `_same_source` as a
    STATED source and make two sides of one capture look like two documents. `""`
    and `None` collapse to the same answer here because both mean "this row says
    nothing" — the arm `_same_source` documents as an assumption.

    The keys are the same three `extractor_v2._PROVENANCE_KEYS` names, in the same
    precedence order: the capture stamps a turn's identity onto every item it emits,
    and the reader that grades it must not prefer a different key than the writer did.
    """
    for key in _PROVENANCE_KEYS:
        value = item.get(key)
        if value is None or isinstance(value, bool):
            continue
        text = str(value).strip()
        if text:
            return text
    return None


def _party_source_identities(row: object) -> set[str]:
    """The PARTY identities a row states — the SAME reader ``extractor_v2`` uses.

    ``#15628``: a cross-capture replacement is graded against the prior row's
    provenance by ``execute_embed``'s ``_same_origin_source``, which normalizes
    source spellings as parties: session stamps (``session:<id>`` / ``session.md``)
    establish neither sameness nor difference, a document-mode capture stamp
    ``session:doc:<hash>`` names the document ``doc:<hash>``, opaque ``src_…`` ids
    are not stateable by a capture, and ``source_identities`` aliases compare as
    one party. ``_same_source`` and ``_provenance_line`` must use the same party
    view or the dispatch gate can refuse a same-origin replacement the write gate
    would allow (and vice versa).
    """
    raw: list[str] = []
    if isinstance(row, str):
        raw = [row]
    elif isinstance(row, Mapping):
        for key in _PROVENANCE_KEYS:
            cleaned = _clean_source_ref({"source_ref": row.get(key)})
            if cleaned:
                raw.append(cleaned)
        ids = row.get("source_identities")
        if isinstance(ids, (list, tuple, set, frozenset)):
            raw.extend(str(i) for i in ids if i)
    out: set[str] = set()
    for value in raw:
        text = str(value).strip()
        if not text:
            continue
        low = text.casefold()
        if low.startswith("src_"):
            continue
        if low.startswith("session:doc:"):
            out.add("doc:" + low.removeprefix("session:doc:"))
            continue
        if low == "session.md" or low.startswith("session:"):
            continue
        out.add(text)
    return out


def _kind_by_name(entities: Sequence[Mapping]) -> dict[str, str]:
    """Every entity's declared KIND, keyed by its folded name.

    The datum a pack's `on:` gates on lives on `entities[*]["kind"]`, not on the
    `about_entities` NAMES an assertion carries — so every row builder needs it.
    """
    kind_by_name: dict[str, str] = {}
    for entity in entities or ():
        if not isinstance(entity, Mapping):
            continue
        name = _fold(entity.get("name"))
        kind = str(entity.get("kind") or "").strip()
        if name and kind:
            kind_by_name[name] = kind
    return kind_by_name


def _rows_with_kinds(embed_list: Mapping,
                     entities: Sequence[Mapping]) -> list[dict]:
    """The batch's assertion rows, each carrying the kinds its entities declare.

    ⛔ ONE BUILDER, BECAUSE TWO OF THEM SILENTLY DISAGREED (#14978 review round 9,
    finding 3). `nand_candidates` attached `kinds` to ITS rows; `question_scope` built
    its own rows from `_assertion_rows` with no `kinds` at all. `nand_candidates`
    inserts `question_scope`'s scopes (generator 2) BEFORE its any-shared-entity
    scopes (generator 3), and the dedupe keeps the FIRST copy of a content pair — so
    when two assertions shared an identical entity set, the kinds-less generator-2
    copy won and the declared rule's `on` gate could never match.

    Measured at `cfe05183`: a licence declared `on: licence` with
    `capacityByUnit: {seat: person}` returned `kinds=[[], []]` and verdict `None`
    for *"The acme licence is 20 seats."* beside *"Twenty-five people need access."*
    — both statements about the same entity, so the declaration loaded, validated and
    NEVER FIRED. That is the exact failure `declared_constraints`'s own docstring
    forbids, on the most common pair shape there is.
    """
    rows = _assertion_rows(embed_list)
    kind_by_name = _kind_by_name(entities)
    if kind_by_name:
        for row in rows:
            row["kinds"] = frozenset(
                kind_by_name[n] for n in row["names"] if n in kind_by_name)
    return rows


def _scopes_from_groups(groups: Mapping[Any, Sequence[dict]],
                        *, generator: str) -> list[dict]:
    """Turn grouped assertions into the scope shape :func:`triage_pairs` consumes.

    ``answer`` is each side's content MINUS the group's shared vocabulary — the same
    construction :func:`question_scope` uses, so the deterministic band reads a
    broader generator's group exactly as it reads an exact-entity-set scope. The
    ``subject`` is the group KEY, which for a broad generator is one entity rather
    than a full set: that is the point of the generator, and it is recorded so a
    reader can tell which generator produced the pair.
    """
    scopes: list[dict] = []
    for key, assertions in groups.items():
        members = list(assertions)
        if len(members) < 2:
            continue
        common = frozenset.intersection(*(a["tokens"] for a in members))
        key_tokens: frozenset[str] = frozenset()
        for part in (key if isinstance(key, (tuple, list, set, frozenset)) else (key,)):
            key_tokens |= _content_set(str(part))
        subject_vocab = key_tokens | common
        # Copy on the way out: the caller's rows are shared with other groups (an
        # assertion appears under every entity it references) and a broad generator
        # must not rewrite another group's ``answer``.
        built: list[dict] = []
        for a in members:
            row = dict(a)
            row["answer"] = frozenset(row["tokens"] - subject_vocab - ANSWER_FILLER)
            # ⛔ `names` is KEPT (#14978 review round 3, finding 1). It used to be
            # popped here, so a broad generator's assertions carried no entity set at
            # all and the only thing left to gate a declared constraint on was the
            # group KEY — which for generator 1 is the synthetic `constraint:<unit>`
            # and for generator 3 is a single entity picked alphabetically. With
            # `_triage_one` gating on that label, a TRUE declared rule was silently
            # suppressed (`held`, 0 NAND rows) for 100 % of generator-1 pairs. The
            # pair's own shared `names` is the evidence; the key is only a grouping.
            built.append(row)
        built.sort(key=lambda a: (a["section"], a["index"]))
        scopes.append({
            "subject": sorted(str(p) for p in
                              (key if isinstance(key, (tuple, list, set, frozenset)) else (key,))),
            "generator": generator,
            "assertions": built,
        })
    scopes.sort(key=lambda s: (s.get("generator") or "", s["subject"]))
    return scopes


def _prior_assertion_rows(
    priors: Sequence[Mapping] | Mapping[str, Sequence[Mapping]] | None,
    entities: Sequence[Mapping],
) -> tuple[list[dict], dict]:
    """Normalise retrieved PRIOR rows into assertion rows WITHOUT creating them.

    ``#15628``: the write-time gap is that ``dispatch_connections`` only ever saw
    the current creation batch (``complete_list``), so a contradiction against an
    already-stored claim never became a candidate pair. The S3 union
    (``search["points"]`` / ``search["events"]``) already holds those rows; this
    turns them into the SAME assertion shape :func:`_assertion_rows` builds, carrying
    a ``prior_id`` and a distinct ``prior_*`` section so a pair can never be mistyped
    as two rows of this capture.

    ⛔ A prior row WITHOUT a resolved id is skipped: an unresolved row cannot be
    wired to a graph node, and carrying it would ask the triage to decide a conflict
    that has nowhere to land. The skip is counted in ``report`` and named in the
    dispatch warnings rather than silently dropped. Prior rows are read-only here —
    nothing is appended to the creation batch.
    """
    rows: list[dict] = []
    report = {
        "prior_rows": 0,
        "prior_rows_unresolved": 0,
        "prior_rows_unattached": 0,
        "prior_assertions": 0,
    }
    if priors is None:
        return rows, report
    if isinstance(priors, Mapping) and not (
            "points" in priors or "events" in priors) and (
            "content" in priors or "id" in priors):
        # A single prior row passed directly rather than a section mapping.
        source_rows = [("points", priors)]
    elif isinstance(priors, Mapping):
        source_rows: list[tuple[str, object]] = []
        for section in ("points", "events"):
            section_rows = priors.get(section) or ()
            if isinstance(section_rows, Sequence) and not isinstance(
                    section_rows, (str, bytes)):
                source_rows.extend((section, row) for row in section_rows)
            elif section_rows:
                # A scalar/generator is not a sequence of prior rows; it is still a
                # prior input we could not read, so count it as unresolved rather
                # than claiming the prior set was empty.
                report["prior_rows"] += 1
                report["prior_rows_unresolved"] += 1
    elif isinstance(priors, Sequence) and not isinstance(priors, (str, bytes)):
        source_rows = [("points", row) for row in priors]
    else:
        source_rows = [("points", priors)]
    kind_by_name = _kind_by_name(entities)
    seen_ids: set[str] = set()
    for i, (section, item) in enumerate(source_rows):
        report["prior_rows"] += 1
        if not isinstance(item, Mapping):
            report["prior_rows_unresolved"] += 1
            continue
        prior_id = str(item.get("id") or "").strip()
        if not prior_id:
            report["prior_rows_unresolved"] += 1
            continue
        if section != "points" or prior_id.startswith("ev_"):
            # The cross-capture conflict/supersession write lane is POINT-only
            # (`payload.conflicts` accepts `pt_` ids), so an event prior can never
            # be materialized as a conflict endpoint. Skip it instead of spending
            # the bounded candidate slots on a pair the writer must drop.
            continue
        if prior_id in seen_ids:
            continue
        content = str(item.get("content") or "").strip()
        if not content:
            continue
        names: set[str] = set()
        for key in ("about_entities", "about_subject_entities"):
            for raw in _iter_names(item.get(key)):
                folded = _fold(raw)
                if folded:
                    names.add(folded)
        if not names:
            # A prior row from an un-enriched search result carries no attachment
            # names. It is still a live candidate when the NEW assertion's resolved
            # entity name appears in its content (the same entity-gate proxy
            # `extractor_v2._entity_gate` uses), so keep it and let
            # `_cross_capture_scopes` pair it on that entity mention.
            report["prior_rows_unattached"] += 1
        tokens = _content_set(content)
        if not tokens:
            continue
        seen_ids.add(prior_id)
        _src = _clean_source_ref(item)
        if not _src:
            _ids = item.get("source_identities")
            if isinstance(_ids, (list, tuple, set, frozenset)):
                _src = next(
                    (str(s).strip() for s in _ids
                     if str(s or "").strip()), None)
        row = {
            "index": i,
            "section": f"prior_{section}",
            "content": content,
            "tokens": tokens,
            "names": frozenset(names),
            "source_ref": _src,
            "token_seq": tuple(_content_tokens(content)),
            "prior_id": prior_id,
            "prior": True,
        }
        _src_ids = item.get("source_identities")
        if isinstance(_src_ids, (list, tuple, set, frozenset)):
            _src_ids = [str(x) for x in _src_ids if str(x or "").strip()]
            if _src_ids:
                row["source_identities"] = _src_ids
        if kind_by_name:
            kinds = frozenset(
                kind_by_name[n] for n in row["names"] if n in kind_by_name)
            if kinds:
                row["kinds"] = kinds
        rows.append(row)
    report["prior_assertions"] = len(rows)
    return rows, report


def _cross_capture_scopes(
    new_rows: Sequence[dict],
    prior_rows: Sequence[dict],
    *,
    seen: set[frozenset[str]],
    report: dict,
) -> list[dict]:
    """Bounded NEW-TO-PRIOR pair scopes for the NLI triage (``#15628``).

    Candidate generation is anchored on a SHARED RESOLVED ENTITY (never on a lexical
    distance threshold — ``#14924``/``#15452``): a pair is offered only when the new
    assertion and the prior assertion both name at least one of the same resolved
    entities. Lexical overlap is used ONLY to rank which priors are offered when a
    common entity has many compatible facts; it never decides a conflict. Each new
    assertion is paired with at most
    :data:`MAX_PRIOR_CANDIDATES_PER_ASSERTION` priors, the rounds are interleaved
    across new assertions, and the total is capped at
    :data:`MAX_CROSS_CAPTURE_PAIRS` — all inside the existing triage/confirmation
    budget.

    Pair order is ``[prior, new]``: the prior is A (the older statement) and the new
    assertion is B, matching the seam's ``replacement`` direction (B replaces A).
    Prior rows are never added to the creation batch.
    """
    if not new_rows or not prior_rows:
        report["cross_capture_matches"] = 0
        report["cross_capture_candidates"] = 0
        report["cross_capture_pairs"] = 0
        return []
    # Only point claims have a cross-capture conflict write path today; an event
    # cannot be an endpoint of ``payload.conflicts`` (pt_ ids only), so offering it
    # would spend triage budget on a pair the writer must drop.
    eligible_new = [r for r in new_rows if r.get("section") == "points"]
    by_name: dict[str, list[dict]] = {}
    unattached: list[dict] = []
    for prior in prior_rows:
        if not prior["names"]:
            unattached.append(prior)
            continue
        for name in sorted(prior["names"]):
            by_name.setdefault(name, []).append(prior)
    matches: list[tuple[dict, list[tuple[dict, frozenset[str]]]]] = []
    for new_row in eligible_new:
        candidates: dict[str, dict] = {}
        shared_by_prior: dict[str, frozenset[str]] = {}
        for name in sorted(new_row["names"]):
            for prior in by_name.get(name, ()):
                candidates.setdefault(prior["prior_id"], prior)
                shared_by_prior[prior["prior_id"]] = (
                    shared_by_prior.get(prior["prior_id"], frozenset()) | {name})
        for prior in unattached:
            # Un-enriched prior: anchor on the new assertion's resolved entity name
            # appearing in the prior's content tokens — never on mere similarity.
            prior_folded = _fold(prior["content"])
            mentioned = frozenset(
                name for name in new_row["names"]
                if _content_set(name) and (
                    _content_set(name) <= prior["tokens"]
                    or _fold(name) in prior_folded))
            if mentioned:
                candidates.setdefault(prior["prior_id"], prior)
                shared_by_prior[prior["prior_id"]] = mentioned
        scored: list[tuple[tuple[float, float, str], dict, frozenset[str]]] = []
        for prior in candidates.values():
            shared = shared_by_prior.get(prior["prior_id"]) or frozenset()
            if not shared:
                continue
            overlap = cosine(new_row["tokens"], prior["tokens"])
            scored.append((
                (-float(len(shared)), -float(overlap), prior["prior_id"]),
                prior, frozenset(shared)))
        scored.sort(key=lambda item: item[0])
        top = [(prior, shared) for _key, prior, shared in scored[
            :MAX_PRIOR_CANDIDATES_PER_ASSERTION]]
        if top:
            matches.append((new_row, top))
    report["cross_capture_matches"] = sum(
        len(priors) for _new, priors in matches)
    scopes: list[dict] = []
    used = 0
    for rank in range(MAX_PRIOR_CANDIDATES_PER_ASSERTION):
        if used >= MAX_CROSS_CAPTURE_PAIRS:
            break
        progressed = False
        for new_row, priors in matches:
            if used >= MAX_CROSS_CAPTURE_PAIRS:
                break
            if rank >= len(priors):
                continue
            progressed = True
            prior, shared = priors[rank]
            if str(prior["content"]) == str(new_row["content"]):
                # Duplicate ingestion is not a pair (#14978 review F4): a repeated
                # statement is not a contradiction, and it must not spend budget.
                continue
            pair_key = frozenset((str(new_row["content"]), str(prior["content"])))
            if pair_key in seen:
                continue
            seen.add(pair_key)
            common = new_row["tokens"] & prior["tokens"]
            subject_vocab = frozenset().union(*(
                _content_set(n) for n in shared)) | common
            prior_side = dict(prior)
            if shared - prior_side["names"]:
                # An un-enriched prior anchored via an entity mention in its content:
                # attach the matched resolved entity name for the triage record.
                prior_side["names"] = frozenset(prior_side["names"] | shared)
            prior_side["answer"] = frozenset(
                prior["tokens"] - subject_vocab - ANSWER_FILLER)
            new_side = dict(new_row)
            new_side["answer"] = frozenset(
                new_row["tokens"] - subject_vocab - ANSWER_FILLER)
            scopes.append({
                "subject": sorted(shared),
                "generator": "cross_capture_prior",
                "cross_capture": True,
                "prior_id": prior_side["prior_id"],
                # [prior, new]: A is the older statement, B the new assertion, so the
                # seam's replacement direction (B replaces A) reads the right way.
                "assertions": [prior_side, new_side],
            })
            used += 1
        if not progressed:
            break
    report["cross_capture_pairs"] = len(scopes)
    report["cross_capture_candidates"] = len(scopes)
    return scopes


def _constraint_units(content: str, declared_units: set[str],
                      quantities: Callable[[str], Sequence[Any]] | None = None) -> set[str]:
    """The declared units this row's quantities carry, for the candidate generator.

    ⛔ THE UNIT IS THE ANCHOR HERE, DELIBERATELY (#14978 review F1 vs NEW-2). The
    generator groups CANDIDATES, and recalling too little is the failure this module
    exists to avoid; whether the arithmetic may then FIRE is `_sum_term`'s decision,
    which requires a stated pool OR a declaration naming the pair's own kind. An
    earlier cut of this function narrowed the grouping to `pct:<pool>` and lost a
    pair whose declaration named its kind — measured red on
    `test_a_true_declared_rule_fires_through_the_candidate_generators`.
    """
    if quantities is None:
        return set()
    found: set[str] = set()
    for quantity in quantities(content):
        base = quantity.unit.split(":", 1)[0]
        if base in declared_units:
            found.add(base)
    return found


def nand_candidates(embed_list: Mapping,
                    entities: Sequence[Mapping],
                    *, constraints: Sequence[Any] | None = None,
                    priors: Sequence[Mapping] | Mapping[str, Sequence[Mapping]] | None = None,
                    report: dict | None = None) -> list[dict]:
    """Every pair of assertions that could be INCOMPATIBLE — recall-first (#14924).

    ⛔ **No vocabulary gate.** The owner ruling is explicit: *"any candidate filter
    that requires shared vocabulary structurally cannot find class 2 or 3"*, and the
    product's value is the pair that was never textually connected — two facts from
    different sources that only conflict because they are about the same thing. So the
    generators below are anchored on an IDENTITY the graph already resolved, never on
    a shared word:

    1. ``shared_constraint`` — assertions carrying a quantity in a declared
       constraint's unit. Narrow, and first, because a declared business rule is the
       strongest evidence a pair is comparable at all.
    2. ``shared_question`` — today's exact-entity-set scope (:func:`question_scope`),
       kept verbatim: it is free and it is the shape a stated argument has.
    3. ``shared_entity`` — any two assertions referencing at least ONE common entity,
       with no requirement that the entity SETS match. This is the generator that
       reaches dissimilar wording, and the one the shipped exact-set rule cannot.
    4. ``cross_capture_prior`` — a bounded NEW-TO-PRIOR set (``#15628``) drawn from
       the retrieved prior union (``priors``), anchored on a shared resolved entity.
       Prior rows stay out of the creation batch; each carries its resolved
       ``prior_id``. It is emitted AFTER generators 1-3 so within-batch pairs always
       reach triage first and the existing global pair budget is never exceeded.

    Pairs are deduped on the unordered CONTENT pair, so a pair found by two
    generators is asked once. Order matters: :func:`triage_pairs` bounds its work
    globally, so the strongest generator's pairs are reached first and a truncation
    falls on the weakest — and the truncation is REPORTED (``pairs_truncated``),
    never silent.
    """
    rows = _rows_with_kinds(embed_list, entities)
    prior_rows, _prior_report = _prior_assertion_rows(priors, entities)
    if report is not None:
        report.update(_prior_report)
    if not rows or (len(rows) < 2 and not prior_rows):
        if report is not None:
            report.setdefault("cross_capture_matches", 0)
            report.setdefault("cross_capture_candidates", 0)
            report.setdefault("cross_capture_pairs", 0)
        return []
    scopes: list[dict] = []

    # ── generator 1: a declared constraint's unit ──────────────────────────
    try:
        from .constraint_incompatibility import extract_quantities as _quantities
    except ImportError as _exc:  # pragma: no cover — a broken install, not a data case
        # ⛔ A LEG THAT VANISHES MUST SAY SO — THE SAME DEFECT ONE FUNCTION OVER
        # (#14978 review round 4, finding 3). This arm caught `Exception` and left
        # `_quantities` None with NO log, NO stat and NO record, so generator 1 would
        # emit ZERO scopes and the receipt would report a clean run over a candidate
        # source that never ran. Narrowed to `ImportError` so a real defect in the
        # module surfaces, and the failure is now named in the log rather than inferred.
        _quantities = None  # type: ignore[assignment]
        logger.warning(
            "nand candidates: generator 1 (%s) is UNAVAILABLE — extract_quantities "
            "could not be imported (%s: %s); declared-constraint candidates are not "
            "being generated for this batch",
            "shared_constraint", type(_exc).__name__, _exc)
    if _quantities is not None:
        # ⛔ `sumBound`, the kind `declared_constraints.CONSTRAINT_KINDS` actually
        # declares (#14924 review F2). This filtered `sum_le`, a spelling that exists
        # nowhere in the closed vocabulary — `_specs_from_rows` drops any row whose
        # kind is not in it, so `units` was ALWAYS empty and this generator never
        # emitted a scope. The PR body counted three generators; two were live.
        # ⛔ AND `capacity` IS A COMPUTED KIND TOO (#14978 review round 18, finding 2).
        # It was missed here, so a pack declaring a licence ceiling contributed NO
        # units at all, and a row whose quantities are all in the demand unit never
        # reached this generator.
        #
        # ⛔ BUT THE DEMAND UNIT IS NOT ALIASED ONTO THE CAPACITY UNIT (#14978 review
        # round 19, finding 2 — a fix that was WRONG and is reverted here). Round 18 did
        # alias it, on the reasoning that a capacity's two sides are in different units
        # so grouping by the unit could never pair them. It could pair them — and it
        # paired EVERYTHING ELSE TOO, because the alias unions every row carrying a
        # quantity in the demand unit into the capacity's group with no shared-entity
        # requirement left: measured, *"The vendor licence is 20 seats."* beside *"We
        # interviewed forty people last quarter."* paired, and the arithmetic FIRED —
        # `incompatible_under_constraint`, `writes_nand: True`, a NAND between two
        # statements that do not conflict. That is the audit's class (a) fabrication,
        # strictly worse than the recall gap it was meant to close, and the
        # counterfactual pins the attribution: with `constraints=[]` the same rows
        # produce no candidate at all.
        #
        # So the capacity/demand pairing stays where it is CORRECT — generators 2 and 3,
        # which pair only rows that share a RESOLVED ENTITY (the licence and its demand
        # are two statements about one thing) — and the remaining recall gap is measured
        # and recorded rather than bought with a fabrication: a capacity and a demand
        # stated about two DIFFERENT entities are not paired by this generator.
        units: set[str] = set()
        for constraint in (constraints or ()):
            kind = str(getattr(constraint, "kind", ""))
            unit = getattr(constraint, "unit", None)
            if not unit:
                continue
            # `sumBound` and `capacity` are the two kinds this module computes;
            # `exclusive`/`singleOwner` carry no unit and no arithmetic, so they add
            # nothing here by construction.
            if kind in ("sumBound", "capacity"):
                units.add(str(unit))
        groups: dict[str, list[dict]] = {}
        for row in rows:
            for unit in sorted(_constraint_units(row["content"], units, _quantities)):
                groups.setdefault(f"constraint:{unit}", []).append(row)
        scopes.extend(_scopes_from_groups(groups, generator="shared_constraint"))

    # ── generator 2: today's exact-entity-set scope ────────────────────────
    for scope in question_scope(embed_list, entities):
        scope = dict(scope)
        scope["generator"] = "shared_question"
        scopes.append(scope)

    # ── generator 3: any shared entity at all ──────────────────────────────
    by_entity: dict[str, list[dict]] = {}
    for row in rows:
        for name in sorted(row["names"]):
            by_entity.setdefault(name, []).append(row)
    # A group of one cannot produce a pair; drop it before the dedupe below so the
    # entity index does not look like a candidate source when it produced nothing.
    entity_groups = {name: members for name, members in by_entity.items()
                     if len(members) > 1}
    scopes.extend(_scopes_from_groups(entity_groups, generator="shared_entity"))

    # ── dedupe on the unordered CONTENT pair ───────────────────────────────
    seen: set[frozenset[str]] = set()
    kept: list[dict] = []
    for scope in scopes:
        assertions = list(scope.get("assertions") or ())
        fresh: list[dict] = []
        for i, a in enumerate(assertions):
            for b in assertions[i + 1:]:
                if a["section"] == b["section"] and a["index"] == b["index"]:
                    continue
                # ⛔ TWO ROWS CARRYING ONE SENTENCE ARE NOT A PAIR (#14978 review F4).
                # Duplicate ingestion is exactly how that shape arrives, and the
                # arithmetic leg read it as two shares (`60% + 60% = 120%`) and wrote
                # a node NAND-ed with itself. `check_pair` refuses it too, at the
                # authority; skipping it here keeps it out of the truncation budget
                # as well, so a duplicate cannot crowd out a real candidate.
                if str(a.get("content")) == str(b.get("content")):
                    continue
                key = frozenset((str(a.get("content")), str(b.get("content"))))
                if key in seen:
                    continue
                seen.add(key)
                for side in (a, b):
                    if side not in fresh:
                        fresh.append(side)
        if len(fresh) > 1:
            scope = dict(scope)
            scope["assertions"] = sorted(fresh, key=lambda a: (a["section"], a["index"]))
            kept.append(scope)
    # ── generator 4: bounded NEW-TO-PRIOR cross-capture candidates (#15628) ──
    # Appended AFTER every within-batch scope so the global triage budget is spent
    # on this capture's own pairs first; the existing MAX_PAIRS_PER_FAMILY cap in
    # ``triage_pairs`` still bounds the whole family (no new call budget).
    kept.extend(_cross_capture_scopes(
        rows, prior_rows, seen=seen, report=_prior_report))
    if report is not None:
        for _key in ("cross_capture_matches", "cross_capture_candidates",
                     "cross_capture_pairs"):
            report[_key] = _prior_report.get(_key, 0)
    # ⛔ The pack's own answer to "one value or many", resolved once per scope from the
    # entities' KINDS. Asked of a model per pair, the same question is a guess; declared
    # per relation, it is a business rule — and a wrong "many" silences a real
    # disagreement while a wrong "one" fabricates one.
    #
    # ⚠️ TWO ways this hint was inert before it worked, both pinned by
    # `test_the_declared_cardinality_reaches_the_scopes_this_function_returns`:
    #   1. it wrote onto `scopes` while the function returns the dedupe loop's COPIES
    #      (`kept`) — so the answer was discarded one line later;
    #   2. `_kinds` was keyed by the RAW entity name while a scope's `subject` is
    #      FOLDED, so a name like "Payments Goal" never matched its own kind and the
    #      reader answered `None` for every realistic batch.
    # ⛔ COVERAGE, stated rather than implied: `cardinality_for_entities` resolves only
    # when the scope's kinds contain BOTH ends of some declaration AND those ends are
    # two DIFFERENT kinds. So the exact-entity-set generator can resolve it, the
    # synthetic `shared_constraint` label never can, and a single-entity
    # `shared_entity` scope can only if a declaration's ends are the same kind — which
    # is refused, because a self-relation says how two instances relate, not whether
    # one instance's slot is single-valued.
    try:
        from .declared_relations import (
            cardinality_for_entities as _cardinality_for_entities,
        )
        from .declared_relations import declared_relations as _declared_relations

        _decls = _declared_relations()
        # ⛔ FOLDED, because every scope's `subject` is: `_assertion_rows` folds the
        # names it stores, so a raw-name key can only ever match a name that is already
        # its own fold ("epic", "goal") — and production batches carry the extractor's
        # original spelling ("Payments Goal").
        _kinds = {_fold(str(row.get("name"))): str(row.get("kind") or "")
                  for row in (entities or ())
                  if isinstance(row, Mapping) and row.get("name")}
    except Exception as _exc:
        # ⛔ `None` (unreadable) and `[]` (declares none) are the reader's own
        # distinction, and collapsing them here with no signal made a broken catalog
        # look like a deployment that simply declares nothing (#14978 review round 4,
        # finding 6). The direction is fail-safe — it can only STOP a downgrade — but a
        # receipt that says nothing about a leg that did not load is the same silence
        # this PR exists to remove, so it is logged.
        logger.warning(
            "nand candidates: the packs' declared relation cardinality could not be "
            "read (%s: %s) — no cardinality hint is recorded for this batch",
            type(_exc).__name__, _exc)
        _decls, _kinds = None, {}
    # ⛔ THE READER RETURNS `None` WITHOUT RAISING, so the `except` above is NOT the
    # only way to lose the leg (#14978 review round 13, finding 5).
    # `declared_relations.declared_relations()` swallows its own failure and returns
    # `None`, which reaches the `if _decls is not None:` below as a plain value and
    # simply drops the hint — measured with a monkeypatched registry: `None`, no
    # cardinality key, NO log line and no warning entry, while the comment just above
    # promises it "is logged". Keeping `None` != `[]` is right; saying nothing about
    # it is the silence this PR exists to remove, so it is said here.
    if _decls is None and _kinds:
        logger.warning(
            "nand candidates: the packs' declared relation catalog is unreadable — "
            "no cardinality hint is recorded for this batch")
    if _decls is not None:
        for _scope in kept:
            # ⛔ ONE CAPTURE IS ONE SOURCE **BY DEFAULT**, AND THE BATCH SAYS WHEN THAT IS
            # NOT TRUE — `#15892`/`#16005`. `extractor_v2`'s `extract_session_v2` stamps
            # every item through `stamp_batch_source_identity` (the turn or document the
            # point resolved to, else `session:<id>` / `session.md` for a single-session
            # capture) BEFORE this batch is handed over, and the batch carries
            # `_multi_source` when a turn OR an item names a second source — so a default
            # capture really is one source, while a batch that names two is not told it is
            # one by this function. An earlier version of this comment said the
            # OUTPUT_CONTRACT shape states no `doc_id` / `source_id` / `source_ref` — true
            # of the batch as it was WRITTEN, and exactly the defect that left the
            # production write path on the `#15808` measurement's unlabelled shape. The
            # `source_ref: "session.md"` stamps on the WRITE payload entries are a
            # SEPARATE, later and still-true mechanism (the Layer-1 document link); a
            # caller that reaches this function directly with an unlabelled batch still
            # takes the both-unstated arm, and `tests/test_14198_hybrid_seam.py` pins that
            # contract.
            # ⛔ The guard is real for a caller that SUPPLIES a source: `_same_source`
            # grades the two SIDES, refusing a replacement when they differ and refusing
            # one stated on only ONE side — that is what keeps "two different sources
            # disagreeing is a conflict, never a replacement" true for a multi-document
            # batch, rather than only for a single-document capture. ⚠️ The corollary is
            # still named rather than hidden: a caller that labels NONE of its items is
            # indistinguishable from a single capture and still replaces across documents.
            # The capture no longer is one (`#15892`); a hand-built batch can be.
            # ⛔ `same_author: True` HERE MEANS "NOT ESTABLISHED AS DIFFERENT", not "the
            # same author" (`#16005` review): neither this module nor the stamper measures
            # authorship, and only `is False` is ever read (in `_same_source` and
            # `_provenance_line`), so the default states the absence of a finding rather
            # than a fact — a scope whose two sides came from two documents reaches this
            # line too.
            _scope.setdefault("same_author", True)
            _scope["cardinality"] = _cardinality_for_entities(
                _scope.get("subject") or (), _kinds, _decls)
            # kept for the per-PAIR fallback: a `shared_entity` scope is keyed on ONE
            # entity, so the other end of a declared relation lives only on the sides.
            _scope["_entity_kinds"] = _kinds
    return kept


def question_scope(embed_list: Mapping,
                   entities: Sequence[Mapping]) -> list[dict]:
    """Group the batch's assertions into QUESTION SCOPES.

    A scope is *one question the batch answers more than once*: the assertions
    that share a subject entity set and state a value for it. That is the
    candidate set a contradiction can be found in — *"the battery is
    replaceable"* and *"the battery is not replaceable"* answer the same
    question, while *"the battery is replaceable"* and *"blue is the palette"*
    answer different ones and their dissimilarity means nothing.

    ``subject`` is the assertion's ``about_entities`` SET — the scope key is EXACT
    SET EQUALITY, deliberately: two assertions must be about the same stated
    entities before their answers are comparable, and a shared-subset rule would
    put *"X has feature F"* and *"X has feature G"* in one scope and let a
    difference in F/G read as disagreement.

    ⛔ **The cost of that rule, named rather than discovered:** a document that
    mentions the subject with EXTRA entities on one side (`{palette}` vs
    `{palette, dashboard}`) puts the two assertions in different scopes, so a
    contradiction between them is not found here. Widening the key is the eval's
    to price (``#14911``'s ``T-nand`` tier is the instrument), and this sentence
    is where the gap is recorded rather than left to a reader's inference.

    ``answer`` is each assertion's content tokens MINUS the scope's vocabulary
    (its subject tokens and the connectives in :data:`ANSWER_FILLER`) — i.e. what
    each side says ABOUT the subject, which is what two sides can disagree about.

    Returns ``[{subject, assertions: [{index, section, content, tokens, names,
    source_ref, token_seq, answer, kinds}]}]`` with only scopes holding at least TWO
    assertions (a one-assertion scope cannot contradict anything). Sorted, so the plan is
    reproducible.

    ⛔ ``kinds`` BELONGS ON THAT LIST AND IS CONDITIONAL. :func:`_rows_with_kinds` attaches
    it only when the batch's entities DECLARE a kind, so a row for an entity with
    ``kind: ""`` carries no ``kinds`` key at all (measured at this head: the two shapes
    differ by exactly that field). It is load-bearing — :func:`_triage_one` reads
    ``a.get("kinds") or frozenset()`` / ``b.get("kinds") or frozenset()`` as the DECLARED-CONSTRAINT gate's input — and the
    measured consequence of a ``kinds``-less row is recorded in
    :func:`_rows_with_kinds`'s own docstring (`connection_dispatch.py:1427-1429`): the declaration loaded, validated and NEVER
    FIRED. So a caller that builds rows to this description must carry the field, exactly
    as the paragraph below requires of ``names`` and ``token_seq``.

    ⛔ ``names`` AND ``token_seq`` ARE PART OF THE SHAPE, not extras (#14978 review
    round 4, finding 2). An earlier spelling of this line listed four keys and omitted
    both; a caller that built scopes to that description handed
    :func:`_triage_one` no ``names``, so the declared-constraint gate fell back to
    ``scope["subject"]`` — the label suppression review round 3 removed. ``token_seq``
    is what :func:`_refutation_cues_in` reads, because whether a cue is a refutation
    depends on the token AFTER it and a set cannot see adjacency.
    """
    by_subject: dict[frozenset[str], list[dict]] = {}
    # ⛔ THE SHARED ROW BUILDER, not a second copy of it (#14924 review F12). This
    # function used to re-implement `_assertion_rows`' loop verbatim while the
    # helper's docstring claimed they could not drift — the drift the factoring
    # existed to prevent was already present, in the two copies of the filter that
    # decides which assertions exist.
    for row in _rows_with_kinds(embed_list, entities):
        by_subject.setdefault(row["names"], []).append(row)
    scopes: list[dict] = []
    for names, assertions in by_subject.items():
        if len(assertions) < 2:
            continue
        # The scope's own vocabulary is what ALL sides share — the subject and the
        # predicate. What is left per side is its ANSWER.
        common = frozenset.intersection(*(a["tokens"] for a in assertions))
        subject_vocab = frozenset().union(*(
            _content_set(n) for n in names)) | common
        for a in assertions:
            a["answer"] = frozenset(a["tokens"] - subject_vocab - ANSWER_FILLER)
        assertions.sort(key=lambda a: (a["section"], a["index"]))
        scopes.append({"subject": sorted(names), "assertions": assertions})
    scopes.sort(key=lambda s: s["subject"])
    return scopes


def _names_more_than_one_source(rows: Iterable[object]) -> bool:
    """Whether these rows state MORE THAN ONE distinct source identity.

    ⛔ THE BATCH FACT ``_same_source``'s both-unstated arm needs (#16005 review). Absence
    of an identity on one row means *unstated*; absence on BOTH rows does not mean *same
    source* when the batch demonstrably carries two — it means neither side could be
    anchored, which is exactly the case a replacement must not be permitted to decide
    (``#14924``: two sources disagreeing is a conflict, never a replacement).

    ⛔ READ THROUGH :func:`_clean_source_ref`, never ``row.get("source_ref")``: that helper
    is the consumer's ONE reader over ``doc_id`` / ``source_id`` / ``source_ref``, and a
    batch that spells its sources with ``doc_id`` was read as SINGLE-source by the narrow
    form — the both-unstated pair was then allowed to replace, the fail-open this whole
    rule exists to close, one key spelling away (#16005 review, measured).
    """
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        src = _clean_source_ref(row)
        if not src:
            continue
        seen.add(src)
        if len(seen) > 1:
            return True
    return False


def triage_pairs(
    scopes: Sequence[Mapping],
    *,
    decider: Callable[..., Any] | None = None,
    escalate: Callable[[str, str, Sequence[str]], str | None] | None = None,
    constraints: Sequence[Any] | None = None,
    confirm: Callable[[str, str, Sequence[str], str], str | None] | None = None,
    multi_source: bool | None = None,
    stage1: Any | None = None,
) -> tuple[list[dict], dict]:
    """NLI triage over each question scope's pairs — ``(verdicts, stats)``.

    **⛔ NAND is never a cosine threshold.** For each pair of assertions answering
    the same question, the verdict comes from :func:`_triage_one`'s five guards, in
    this order (the numbering is the code's own ``Guard N`` comments):

    1. **``identity``** — the two statements are the SAME statement once case,
       whitespace and punctuation are folded, in the same order: an entailment, and
       no model call.
    2. **``constraint``** — the deterministic arithmetic leg, which names the
       declaration that makes both impossible together (:mod:`constraint_incompatibility`,
       ``#14924``).
    3. **``held`` with no model** — nothing answered, because nothing was asked: the
       pair is reported, never guessed.
    4. **``jev`` / ``escalated``** — the unified four-way seam: ONE question, four
       labels, whichever rung answers it. Both the ``jev`` rung
       (:func:`~tortoise.s2_decision_seam.dispatch_decider` → ``nli_choose``, 1-shot
       Stage-1 with relation criteria) and the ``escalated`` rung
       (:func:`llm_choice.ask`) enforce ``#14198``'s Stage-2 reasoned confirmation
       (including ``#15835``'s ``NEWER:`` direction gate) on every graph-mutating
       label (``contradiction`` / ``replacement``); an unconfirmed proposal from
       ``decider`` with no confirm callable wired fails closed to ``held`` (``#15834``).
       ⛔ SCOPED: the ``escalated`` half holds *when the slot is built by*
       :func:`llm_choice.as_escalate`, which is how production builds it. A
       hand-rolled bare callable is the documented caller contract and is trusted —
       see ``_ask``'s rung docstring and ``#16103``. Do not read this paragraph as
       unconditional coverage for an arbitrary callable.
       A seam that answers nothing lands back in ``held`` — an inconclusive pair is
       NOT a clean negative and says so (``verdict: "held"``), and with no model
       supplied EVERY ambiguous pair lands here.
    5. **The provenance downgrade** — a ``replacement`` across two different sources
       comes back as ``contradiction``, enforced here in code whatever the seam said
       (``provenance_downgraded`` on the verdict records it).

    ``multi_source`` is the BATCH fact guard 5's unstated arm needs: when it is ``True``,
    two sides that each state NO source are not read as one source — an unanchorable or
    AMBIGUOUS item is unstated by construction (``extractor_v2.stamp_batch_source_identity``
    refuses to guess), and letting that absence mean *sameness* is the hole this PR's own
    review measured: the ambiguous pair stamped ``[None, None]`` and a cross-document
    ``supersede_pairs`` entry still landed. ``None`` derives the fact from the scopes.

    ``confirm`` is an EXPLICIT Stage-2 confirm callable (``#15834``), for a caller that
    has a chat model but no ``escalate`` slot to read ``.confirm_write`` from. When it
    is ``None`` the seam falls back to ``escalate.confirm_write``; when neither is
    available, an unconfirmed ``decider`` proposal fails closed to ``held`` rather than
    writing unconfirmed.

    Every verdict carries the **cosine baseline** measured on the same pair
    (``cosine``, ``baseline_would_flag`` at :data:`BASELINE_COSINE_TAU`) so the
    eval's ``T-nand`` tier compares the two mechanisms on identical inputs. The
    baseline's number is read by NOTHING in the verdict path — that is the whole
    point of keeping it.
    """
    #: ⛔ ONE MATERIALISATION, BEFORE THE FIRST READER (#16005 review, measured). The
    #: ``multi_source`` derivation below walks EVERY scope and then the triage loop walks
    #: them AGAIN, so a one-shot ``scopes`` was drained by the derivation and the loop
    #: graded an empty sequence: measured, the same scope gave **1** verdict as a list and
    #: **0** — with ``pairs: 0``, ``pairs_truncated: 0`` and NO warning, i.e. a clean
    #: receipt over pairs nobody examined. That is this PR's own silent-loss class one
    #: function away from where it was fixed, so it is fixed the same way
    #: (:func:`_materialised_sections` does it for the batch's sections; this does it for
    #: the scopes, and ``triage_pairs`` is in ``__all__``, so a caller can reach it).
    if not isinstance(scopes, Sequence):
        scopes = list(scopes)
    #: ⛔ AND EACH SCOPE'S `assertions` (#16005 review, measured). The `multi_source`
    #: derivation below reads every scope's assertions and the triage loop reads them
    #: AGAIN, so a one-shot `assertions` was drained by the derivation and the loop graded
    #: nothing: measured on three rows — 3 pairs as a list, 0 as a generator, with
    #: `pairs_truncated: 0` and NO warning. Same silent-loss class as `scopes`, one level
    #: down, in the same public function.
    scopes = [
        scope if isinstance(scope.get("assertions"), Sequence)
        else {**scope, "assertions": list(scope.get("assertions") or ())}
        for scope in scopes
    ]
    if multi_source is None:
        multi_source = _names_more_than_one_source(
            a for scope in scopes for a in (scope.get("assertions") or ()))
    stats: dict = {"pairs": 0, "identity": 0, "constraint": 0, "jev": 0,
                   "escalated": 0, "held": 0, "contradiction": 0,
                   "baseline_flags": 0, "baseline_misses": 0,
                   "pairs_truncated": 0, "cost_usd": 0.0,
                   "stage1_auto_pass": 0, "stage1_proposed": 0,
                   "stage1_escalated": 0, "stage2": 0}
    order: list[dict | None] = []
    deferred: list[tuple[int, Mapping, Mapping, Mapping, list]] = []
    # Content pairs already asked, across EVERY scope (#14978 review NEW-1).
    asked: set[frozenset[str]] = set()
    # Pairs counted as REACHED per scope, so `pairs_truncated` stays the true
    # unexamined count even though a duplicate pair is no longer counted twice.
    for scope in scopes:
        if multi_source:
            #: One construction, on the scope, so BOTH readers (`_provenance_line`'s hint
            #: and `_same_source`'s gate) see the same fact and cannot drift apart.
            scope = {**scope, "multi_source": True}
        assertions = list(scope.get("assertions") or ())
        # ⛔ THE TRUE UNEXAMINED COUNT (#14924 review F8). The counter used to add
        # `len(assertions) - i - 1` at EVERY remaining outer index and break only the
        # INNER loop, so it re-counted pairs already examined and re-counted across
        # each subsequent `i` — measured 45 reported against 42 truly skipped at
        # n=12, and 780 against 756 at n=40. A cap whose report is wrong is the same
        # class as a cap that is not reported: `pairs_truncated` is the number the
        # PR leans on for honesty, so it is computed from the pairs NOT reached.
        total_pairs = len(assertions) * (len(assertions) - 1) // 2
        reached = 0
        capped = False
        for i, a in enumerate(assertions):
            if capped:
                break
            for b in assertions[i + 1:]:
                if stats["pairs"] >= MAX_PAIRS_PER_FAMILY:
                    capped = True
                    break
                reached += 1
                if a["section"] == b["section"] and a["index"] == b["index"]:
                    continue
                # ⛔ DEDUPE ON THE PAIR, not on the scope's assertion list (#14978
                # review NEW-1). `nand_candidates` removes already-seen ASSERTIONS
                # from a scope, but this loop re-enumerates every pair among the ones
                # kept — so a pair the earlier scope already asked came back as soon
                # as a later scope kept both members for other pairs' sake. Measured
                # on a plain 3-point batch with no constraints and no model: two NAND
                # operator ROWS for one distinct pair, and `stats.pairs` 4 for 3.
                # `main` could not do this (question_scope partitions by exact entity
                # set), so it is a regression this PR introduced.
                pair_key = frozenset((str(a["content"]), str(b["content"])))
                if pair_key in asked:
                    continue
                asked.add(pair_key)
                stats["pairs"] += 1
                collected: list = []
                rec = _triage_one(
                    scope, a, b, decider=decider, escalate=escalate,
                    stats=stats, constraints=constraints, confirm=confirm,
                    defer_to=collected, stage1=stage1)
                if rec is None:
                    deferred.append((len(order), scope, a, b, collected))
                    order.append(None)
                else:
                    order.append(rec)
        # Pairs this scope NEVER REACHED — counted once, from the total. `capped`
        # covers every scope after the one that hit the cap too, because the guard
        # above sets it on the first pair it sees.
        stats["pairs_truncated"] += total_pairs - reached
    if deferred:
        questions = [item[4][0] for item in deferred]
        if stage1 is not None:
            gate_inputs = [q.get("stage1_input") for q in questions]
            try:
                decisions, stage1_stats = stage1.decide_many(gate_inputs)
            except Exception as exc:  # noqa: BLE001, RUF100 — never block a capture
                from .stage1_nli_gate import Stage1Decision
                decisions = [
                    Stage1Decision(
                        route="escalate", backend="deterministic",
                        degraded=True,
                        degraded_reason=(f"Stage-1 gate failed "
                                         f"({type(exc).__name__}: {exc}) — held "
                                         "to batched Stage-2"))
                    for _ in questions
                ]
                stage1_stats = {
                    "enabled": True, "degraded": True,
                    "degraded_reason": (f"Stage-1 gate failed "
                                        f"({type(exc).__name__}: {exc})"),
                    "pairs": len(questions), "auto_pass": 0, "propose": 0,
                    "escalate": len(questions), "calls": 0, "cost_usd": 0.0,
                }
            if not isinstance(stage1_stats, Mapping):
                stage1_stats = {}
            if not isinstance(decisions, Sequence) or len(decisions) != len(questions):
                from .stage1_nli_gate import Stage1Decision
                decisions = [
                    Stage1Decision(route="escalate", backend="deterministic",
                                   degraded=True,
                                   degraded_reason="Stage-1 gate returned a "
                                                   "misaligned decision list")
                    for _ in questions
                ]
                stage1_stats = {**stage1_stats,
                                "degraded": True, "auto_pass": 0,
                                "propose": 0, "escalate": len(questions)}
            stats["stage1"] = dict(stage1_stats)
            stats["cost_usd"] += float(stage1_stats.get("cost_usd") or 0.0)
            remaining_deferred: list = []
            remaining_questions: list = []
            from .llm_choice import NLI_MUTATING_LABELS, _canonical_label

            for entry, q, dec in zip(deferred, questions, decisions, strict=True):
                pos, d_scope, d_a, d_b, _collected = entry
                route = str(getattr(dec, "route", "escalate") or "escalate")
                label = getattr(dec, "label", None)
                canonical = _canonical_label(label)
                mutating = canonical in NLI_MUTATING_LABELS
                non_write = canonical in ("neutral", "entailment")
                # The seam enforces the AD-2 invariant even for a hand-rolled
                # gate: auto-pass is NON-WRITE only, and a mutating label may
                # never write without Stage-2 confirmation.
                if route == "auto_pass" and label and non_write:
                    as_record = getattr(dec, "as_record", None)
                    choice_stats = {
                        "stage1": (as_record() if callable(as_record) else {}),
                        "calls": 0, "cost_usd": 0.0,
                    }
                    order[pos] = _triage_one(
                        d_scope, d_a, d_b, decider=decider, escalate=escalate,
                        stats=stats, constraints=constraints, confirm=confirm,
                        precomputed=(str(label), "stage1", choice_stats),
                        stage1=stage1)
                elif route in ("auto_pass", "propose") and label and mutating:
                    stats["stage1_proposed"] += 1
                    q["staged_proposal"] = label
                    as_record = getattr(dec, "as_record", None)
                    q["staged_proposal_meta"] = (
                        as_record() if callable(as_record) else {})
                    remaining_deferred.append(entry)
                    remaining_questions.append(q)
                else:
                    stats["stage1_escalated"] += 1
                    as_record = getattr(dec, "as_record", None)
                    if callable(as_record):
                        q["stage1_escalated"] = as_record()
                    remaining_deferred.append(entry)
                    remaining_questions.append(q)
            deferred = remaining_deferred
            questions = remaining_questions
        if deferred:
            answers = _ask_many(
                questions, decider=decider, escalate=escalate, confirm=confirm)
            for (pos, d_scope, d_a, d_b, _collected), answer in zip(
                    deferred, answers, strict=True):
                order[pos] = _triage_one(
                    d_scope, d_a, d_b, decider=decider, escalate=escalate,
                    stats=stats, constraints=constraints, confirm=confirm,
                    precomputed=answer, stage1=stage1)
    verdicts = [r for r in order if r is not None]
    return verdicts, stats


def _same_source(a: Mapping, b: Mapping, scope: Mapping) -> bool:
    """Whether the two assertions come from the SAME source — the standing a replacement
    needs.

    ⛔ Two sources disagreeing is a CONFLICT, never a replacement (owner ruling on
    #14924). The two SIDES are graded, not the batch: distinct sources refuse the
    replacement, and a source stated on only ONE side refuses it too (unstated is not
    sameness).

    ⛔ The BOTH-UNSTATED arm MATCHES, and that is an ASSUMPTION, not a measurement: a
    batch whose items carry no `doc_id` / `source_id` / `source_ref` is *taken* to be one
    capture, because nothing on the row says otherwise. It is what lets a single-capture
    replacement land at all, and it is the arm a caller that bypasses the capture's
    stamping still takes — `extractor_v2.stamp_batch_source_identity` puts an identity on
    every item `extract_session_v2` hands over (`#15892`), so the SHIPPED path grades real
    sides here rather than this assumption. The corollary is named rather than hidden: a
    caller that labels NONE of its items is indistinguishable from a single capture and
    still replaces across documents — the capture no longer is one, a hand-built batch can
    be, and `tests/test_14198_hybrid_seam.py` pins that direct-caller contract.

    ⛔ **THE ASSUMPTION IS NOT TAKEN WHEN THE BATCH CONTRADICTS IT** (``multi_source``,
    #16005 review). A batch that states two or more sources is a MULTI-source batch even
    when THIS pair's two sides state none — and a side is unstated for exactly two
    reasons: its quote could not be anchored, or it was AMBIGUOUS (it matched more than
    one source, so the stamper refused to pin it). Reading that absence as sameness let
    the very cross-document replacement this guard exists to refuse land: measured on the
    two-document batch whose turns share one sentence, the pair stamped `[None, None]` and
    `supersede_pairs` still held one entry. So in a multi-source batch the both-unstated
    arm returns ``False`` — the fail-safe direction, since a NAND for two same-source
    statements over-records a conflict while a CORRECTS edge across two parties is a write
    the ruling forbids outright.

    ⛔ **WHAT THE REFUSAL IS RECORDED AS, AND WHY IT IS NOT ``held``.** Every refusal here
    becomes a CONTRADICTION rather than an abstention — for a stated side against an
    UNSTATED one, and for BOTH sides unstated in a batch that names more than one source.
    A NAND records that the two statements cannot stand as an update of one another, while
    ``held`` records NOTHING and additionally vetoes the extraction arm's own declared
    NANDs on the pair — the silent-drop direction `#14910` measured. The receipt names
    WHICH case it was, so "different sources" is never claimed for a pair that states none.
    """
    if scope.get("same_author") is False:
        return False
    if scope.get("cross_capture"):
        # #15628: a cross-capture pair's prior side is an already-stored row whose
        # provenance the write leg grades with party identities (session stamps are
        # not parties, `session:doc:<hash>` matches `doc:<hash>`, and
        # `source_identities` aliases compare as one party). Use the SAME view here
        # so the dispatch gate cannot refuse a same-origin replacement the writer
        # would allow; within-batch grading is unchanged.
        party_a = _party_source_identities(a)
        party_b = _party_source_identities(b)
        if party_a or party_b:
            return bool(party_a and party_b and (party_a & party_b))
        return not scope.get("multi_source")
    #: ⛔ THE CONSUMER'S OWN THREE-KEY READER, not `row.get("source_ref")` (#16005
    #: review). `_names_more_than_one_source` above was fixed to read `doc_id` /
    #: `source_id` / `source_ref`; leaving the two SIDES on the narrow read meant a batch
    #: that spells its identities `doc_id` graded SINGLE-source here and its one-sided
    #: pair was allowed to replace — `#14924`'s "missing attribution → conflict" failing
    #: open, one spelling away from the fix made one function over.
    src_a, src_b = _clean_source_ref(a), _clean_source_ref(b)
    if src_a or src_b:
        # ⛔ FAIL-SAFE: a source stated on ONE side only is not proof of sameness. A
        # multi-document caller that labels SOME items would otherwise still cross
        # documents — the risky direction — so an unstated side now refuses the
        # replacement rather than assuming it.
        return bool(src_a and src_b and str(src_a) == str(src_b))
    return not scope.get("multi_source")


def _refutation_cues_in(tokens: Sequence[str]) -> frozenset[str]:
    """The refutation tokens in ``tokens`` as ACTUAL refutations, consumed as cues.

    Two declarations decide this, and both are read together because the answer
    comparison needs BOTH properties to hold:

    * a cue inside a :data:`NON_REFUTING_COLLOCATIONS` construction is DROPPED —
      present but not scoping over a disputed proposition (``rather than``,
      ``not only``);
    * a cue that DECLARES a partner (:data:`CUE_PARTNERS`) takes that partner
      with it (``no longer``), so the pair's answers reduce to the same remainder
      sequence.

    Order matters for both, so this reads the token SEQUENCE — a set cannot see
    adjacency. The member set is :data:`NEGATION_CUES` (the narrower one the
    contradiction arm is allowed to use), not the full :data:`REFUTATION_CUES`.
    """
    seq = list(tokens)
    found: set[str] = set()
    for i, token in enumerate(seq):
        if token not in NEGATION_CUES:
            continue
        following = seq[i + 1] if i + 1 < len(seq) else None
        if following is not None and following in NON_REFUTING_COLLOCATIONS.get(
                token, frozenset()):
            continue
        found.add(token)
        found |= {p for p in CUE_PARTNERS.get(token, frozenset())
                  if p in tokens}
    return frozenset(found)


def _localised_refutation(answer_a: Sequence[str],
                          answer_b: Sequence[str],
                          cue_a: frozenset[str],
                          cue_b: frozenset[str]) -> tuple[bool, frozenset[str]]:
    """Whether two answers are ONE answer with a refutation, and the cue(s) that say so.

    ⛔ This is the ONLY thing a token sequence can decide about contradiction, and
    the rule is narrow on purpose: remove each side's NEGATION cues
    (:data:`NEGATION_CUES` — the declared refutation set minus the manner/preference
    adverbs) and the REMAINDERS must be EQUAL, with the cue on
    exactly ONE side (a cue on both sides is one statement spelled two ways —
    *"not cheap"* / *"fails to be cheap"* — a restatement, not a rebuttal).
    *"The battery is replaceable"* vs *"The battery is not replaceable"* leaves
    ``('battery', 'replaceable')`` on both sides ⇒ ``contradiction``.

    ⛔ **THE REMAINDERS ARE ORDERED, NOT TOKEN BAGS** (#17918). Comparing unordered
    token sets made the argument roles invisible: *"Alice does supervise Bob"* and
    *"Bob does not supervise Alice"* reduce to the same set ``{alice, supervise,
    bob}`` and fired a NAND even though the two statements say opposite directions
    and can BOTH hold. The lexical-overlap heuristic is exactly what HANS (McCoy et
    al., ACL 2019, `P19-1334`) shows breaks once word order carries the argument
    structure, so the comparison keeps the token ORDER and only the declared cues
    are removed from each side. A differently-ordered remainder is refused,
    leaving the pair to the semantic rung rather than announcing a false NAND.

    ⛔ Why the earlier rule — *"the answers differ AND a cue is present"* — could
    not stand, measured rather than argued: ``answer`` is a token BAG, so *differ*
    is true of almost any two different sentences, and every firing pair in the
    replay was two DIFFERENT statements whose answers did not meet the
    localisation test at all. Replayed over ``#14911``'s corpus at the planner
    level that was **5 firings, 3 of them in tiers that declare no
    contradiction** (2-assertion scopes, where ``answer_overlap`` is empty by
    construction and therefore NOT the diagnostic), and a full eval run took
    ``stats.nand_contradictions`` from **0 to 50** across 10 of 13 tiers where the
    corpus declares two (``#14912`` review, 2026-12-01). That
    is a token-overlap rule doing the NLI triage's job — the thing ``#14910``
    forbids — and a NAND operator moves EP, so a false one costs more than a
    missing one.

    A pair this returns ``False`` for is NOT a clean negative: it is
    inconclusive, and :func:`triage_pairs` sends it to ``jev``/``escalated`` and
    then to ``held``, which is REPORTED.

    Returns ``(fired, cue_tokens)``. ``cue_a``/``cue_b`` come from
    :func:`_refutation_cues_in`, so a non-refuting collocation has already been
    dropped and a multi-token cue already carries its partner.
    """
    if bool(cue_a) == bool(cue_b):
        return False, frozenset()
    cues = cue_a | cue_b
    remainder_a = tuple(t for t in answer_a if t not in cues)
    remainder_b = tuple(t for t in answer_b if t not in cues)
    # ⛔ ORDER IS MEANING (#17918): a swapped subject/object leaves the same tokens
    # in a different order and must not localise. Empty remainders assert nothing;
    # `stated_opposition` also refuses them before this call.
    if not remainder_a or remainder_a != remainder_b:
        return False, frozenset()
    return True, cues


def stated_opposition(text_a: object, text_b: object, *,
                      _seq_cache: dict | None = None,
                      ) -> tuple[bool, frozenset[str]]:
    """Whether TWO STATEMENTS assert incompatibility — the ONE decider, in public.

    Returns ``(fired, cues)``. ``fired`` is true only when the two statements are
    one statement with a refutation on exactly one side: each side's negation cues
    are removed and the REMAINDERS MUST BE EQUAL (:func:`_localised_refutation`,
    :data:`NEGATION_CUES`) — *"the battery is replaceable"* / *"the battery is not
    replaceable"* reduces to the SAME remainder on both sides (``('battery',
    'replaceable')``) ⇒ ``True``. ⛔ The remainders are compared IN ORDER (#17918),
    so a subject/object swap under negation (*"Alice does supervise Bob"* /
    *"Bob does not supervise Alice"*) is refused rather than announced as a NAND.
    ⛔ The test is remainder EQUALITY, never emptiness; an empty remainder is refused
    outright below.

    ⛔ What this is NOT, measured twice by review (``#15452``): **not** the seam's
    `answer` comparison. :func:`question_scope` compares `tokens − subject_vocab −
    ANSWER_FILLER`, because a scope already knows the two sides share a subject; this
    takes raw STATEMENTS and has no subject vocabulary, so it is STRICTER. Measured
    divergence: *"Renewal is replaceable"* / *"The Acme renewal is not replaceable"*
    is ``contradiction`` inside a scope and ``False`` here. That is a known recall
    gap (the first of the two OPEN gaps named in
    `docs/evidence/15452-write-door-nand/README.md`; the third gap there,
    contractions, is closed) — it is not "the same rule" and must not be
    described as such.

    ⛔ WHY THIS EXISTS AS A SEAM RATHER THAN A BOOLEAN IN ONE CALLER (``#15452``).
    The write door carried its OWN, second contradiction rule — a substring test
    for a marker word (``_NEGATION_MARKERS``) with an XOR across the pair — which
    meant that any claim sharing one 4+ character token with a stored row and
    differing on the presence of "not" was announced as a ``NAND``. Measured on
    the ``#14924`` audit population (94 counted operators, both runs): **52 were
    labelled ``NAND``, 49 of them spurious**, including 9 of the 10 ``T-mitigation``
    rows and 4 of the 5 ``T-portfolio-reuse`` rows. The two rules had to be ONE rule,
    on the shipped decider, or the next contract change lands in whichever copy its
    author happened to read — the ``#14910`` integrate-not-append defect.

    ⛔ AND IT IS NOT A THRESHOLD: no score is compared anywhere below. What decides
    is whether the TEXT asserts incompatibility; token overlap is only what makes
    two statements candidates for the question at all. ⛔ ``False`` is NOT "no
    contradiction" — it is "this rule cannot decide", which is why the write door
    files such a pair as a shared-term candidate instead of a relation.

    The inputs are the raw STATEMENTS, not pre-tokenised sets, because whether a
    token is a cue depends on the token after it (:data:`NON_REFUTING_COLLOCATIONS`,
    :data:`CUE_PARTNERS`) and a set cannot see adjacency.

    ``_seq_cache`` is a per-CALL memo of ``text -> (token sequence, cue set)``, and
    it is private on purpose (``#15452`` review, measured): a caller that asks this
    about ONE written text and up to 400 stored rows was re-tokenising the written
    text once per row — measured per write over the 94-row audit population at its
    own row lengths, 1.26 ms uncached vs 0.51 ms cached. Pass a dict, own its
    lifetime, and it cannot grow across writes. ⛔ It is a cache, never a second
    decider: the key is the exact text **as the decision sees it** (``str(text or
    "")``), so two different non-str inputs can never share an entry.
    """
    def decide(text: object) -> tuple[list[str], frozenset[str]]:
        """``(token sequence, cue set)`` for one statement — cached per call."""
        if _seq_cache is None:
            seq = _content_tokens(text)
            return seq, _refutation_cues_in(seq)
        # ⛔ THE KEY MUST BE THE STRING THE DECISION SEES (#15452 review 3, measured):
        # keying a non-str input on `""` put EVERY non-str text on ONE entry, so the
        # second call reused the first text's tokens — measured, a two-sided non-str
        # pair flipped `(True, {'not'})` to `(False, frozenset())` and a single-sided
        # one flipped the other way. `_content_tokens` stringifies with `str(text or
        # "")`, so the key does too and the docstring's "exact text" is then true.
        key = text if isinstance(text, str) else str(text or "")
        cached = _seq_cache.get(key)
        if cached is None:
            seq = _content_tokens(text)
            cached = _seq_cache[key] = (seq, _refutation_cues_in(seq))
        return cached

    seq_a, cue_a = decide(text_a)
    seq_b, cue_b = decide(text_b)
    # ⛔ A REMAINDER OF NOTHING ASSERTS NOTHING. With both sides reducing to cues
    # alone (empty text, or `"not"`), no NAND may be announced between two
    # statements that say nothing. `_localised_refutation` refuses an empty
    # remainder itself (#17918); this is the public door's own pre-filter, kept
    # because the seam's callers cannot reach the shape (a scope needs two
    # content-bearing assertions) while this function takes caller/graph text.
    if not ((frozenset(seq_a) | frozenset(seq_b)) - cue_a - cue_b):
        return False, frozenset()
    fired, cues = _localised_refutation(seq_a, seq_b, cue_a, cue_b)
    return fired, cues


#: The FOUR labels the unified seam offers a model. ⛔ ``replacement`` — not the
#: seam's own :data:`NLI_SUPERSEDE` spelling (``supersedes``) — is what the two-stage
#: judge was validated on (four cycles, three independent repeats, 238 pairs,
#: ``deepseek-flash``): zero-shot semantics follow the word, and ``supersede`` as a
#: noun-phrase label was measurably weaker than the everyday one. The mapping between
#: the prompt's vocabulary and the record's is ONE line, below.
#:
#: ⛔ **THE SET IS ALSO THE TWO-STAGE TRIGGER.** ``tortoise.llm_choice`` runs its
#: confirm-on-write pass only for a 4-label NLI question, so ``impl``'s
#: ``["supports", none]``, ``part_of``'s entity names and every two-label unit test stub
#: keep the single-call behaviour they were written against.
TRIAGE_LABELS: tuple[str, ...] = ("contradiction", "replacement", "entailment", "neutral")

#: ``replacement``'s record-side name — the labels that may MINT A WRITE.
_PROMPT_SUPERSEDE = "replacement"

#: The provenance sentence BOTH cross-source arms carry (:func:`_provenance_line`).
#: ⛔ ONE constant, because the failing shape was two shipped prompts answering the same
#: class differently: this hint said *"if incompatible, choose contradiction"* for EVERY
#: cross-source pair, while `llm_choice._SYSTEM_NLI_CONFIRM_REASONED` rule 2 says a
#: report against an unattributed world fact is `neutral` — and 17 of the eval's 25
#: `author: different` cases are `want: nothing` (`report-004/005/011/012/014/018/019/
#: 022-027/029/030`, `polarity-001`, `serendipity-004` — counted from `cases.json`, not
#: carried from an earlier cut). An unconditional contradiction order therefore steered the model
#: into the exact class the `#14924` ruling's boundary excludes (`evals/claim-relations/
#: README.md`, *"it does not reach hedges, reports of what someone said … those stay
#: nothing"*). What is stated is the RULING, split into the class it names and the class
#: it excludes; the hard invariant (never a replacement across sources) is enforced in
#: code by Guard 5, so nothing here is load-bearing on its own.
_CROSS_SOURCE_PROVENANCE = (
    "DIFFERENT authors/sources: never replacement — one party cannot update another "
    "party's claim. Two IMPERSONAL standing records disagreeing on one factual slot is "
    "`contradiction`; a person's report, or a record set against an unattributed world "
    "fact, is `neutral`."
)

#: ⛔ ONE SIDE STATED, ONE SIDE NOT — a THIRD provenance fact, and it is not
#: "different sources" (#16005 review, measured). The pair carries a source on one row and
#: NOTHING on the other, so the honest statement is that sameness cannot be SHOWN — and the
#: receipt already said exactly that (:func:`_triage_one`'s one-sided arm) while the hint the
#: model reads said "DIFFERENT authors/sources: never replacement", which is a fact the row
#: does not carry. The two arms are the same refusal, so the hint and the receipt must name
#: the same case.
_ONE_SIDED_PROVENANCE = (
    "One side states no source, so sameness cannot be shown between them — a replacement "
    "needs a standing source on BOTH sides, and an unstated side is not the same source. "
    "Two IMPERSONAL standing records disagreeing on one factual slot is `contradiction`; "
    "a person's report, or a record set against an unattributed statement, is `neutral`."
)


#: The MINUS SIGNS outside the ``Pd`` category (#15808 gate review, measured). Unicode has
#: no property for "is a minus", and widening to every name-matching glyph pulls in
#: ``∖``/``⊖``/``❖`` (measured: 50 chars, most of them not minus signs at all), so the
#: non-``Pd`` members are listed here and the arbitrary mathematical ones are deliberately
#: excluded. ⛔ The ``Pd`` category itself is DERIVED (:func:`_is_dash`), never enumerated: a
#: seven-glyph literal had already outlived NINE review rounds, because a glyph nobody tests
#: cannot fail — ``－`` (U+FF0D) and ``﹣`` (U+FE63) were absent while their siblings
#: ``％``/``﹪``/``＋``/``﹢`` were added one round at a time, so ``－5`` folded onto ``5``.
_EXTRA_MINUS_SIGNS = frozenset("\u2212\u207b\u208b\u02d7\u2796")

#: The general categories that are prose punctuation, and therefore fold to a SEPARATOR.
#: ``Pd`` is NOT here: a dash is a SIGN, not a joiner, and :func:`_is_dash` owns it. ``Pc``
#: is not here either — its one common member is ``_``, which :func:`_is_word_char` keeps.
#: ⛔ ``Po`` is NOT here, and that closedness is the whole point (#15866): ``Po`` holds
#: ``%``, ``‰``, ``°``, ``§``, ``✓``-adjacent noise and the Arabic magnitude signs — glyphs
#: that CARRY MEANING — so the ``Po`` members that really are separators are ENUMERATED in
#: :data:`_PROSE_PUNCT_CHARS` and every other ``Po`` glyph stays CONTENT.
_PROSE_PUNCT_CATEGORIES = frozenset({"Pd", "Ps", "Pe", "Pi", "Pf"})

#: The glyphs that fold to a SEPARATOR without being prose punctuation by category.
#: ⛔ CLOSED on purpose, and the direction of the error is why it is safe: a glyph that is NOT
#: listed stays in the folded string as its own token, so two statements differing in it stay
#: DISTINCT and the pair reaches the rung. A glyph wrongly LISTED would erase a difference —
#: the silent-agreement direction — so this holds only glyphs that are punctuation in every
#: script that uses them. ⚠️ Named residue: ``\u2024`` (ONE DOT LEADER) is deliberately
#: omitted even though ``\u2025``/``\u2026`` are listed, because a single dot leader is a
#: decimal spelling in some layouts and erasing it would merge ``1`` and ``15``.
_PROSE_PUNCT_CHARS = frozenset(
    ".,;:!?\x27\""
    "\u00a1\u00bf\u00b7"              # ¡ ¿ ·
    "\u037e\u0387"                    # ; (NFC -> ;) · (NFC -> ·)
    "\u2022\u2023\u2025\u2026\u2027"  # • ‣ ‥ … ‧  (intentionally omits U+2024 ONE DOT LEADER)
    "\u3001\u3002\u30fb"              # 、 。 ・
    "\u060c\u061b\u061f\u06d4"        # ، ؛ ؟ ۔
    "\ufe10\ufe11\ufe12\ufe13\ufe14\ufe15\ufe16\ufe19"
    "\ufe50\ufe51\ufe52\ufe54\ufe55\ufe56\ufe57"
    "\uff01\uff02\uff07\uff0c\uff0e\uff1a\uff1b\uff1f"
    "\uff61\uff64\uff65"
)

#: The EXCLAMATION family — the ONE glyph whose fold depends on its NEIGHBOUR. ``!`` before an
#: ``Sm`` glyph is half of ``!=``/``!<``/``!>``, an INEQUALITY whose entire meaning is the
#: pair, so it is preserved as its own token there; everywhere else it folds to a separator
#: (*"the build is done!"* is the same statement as *"the build is done"*).
_EXCLAM_CHARS = frozenset("!\uff01\ufe57\ufe15")

#: The NUMERIC CORE — the digits and the separators INSIDE a number, and NOTHING else.
#: ⛔ MINIMAL on purpose, and that minimality is the fix (#15866). The previous cut stashed a
#: WHOLE VALUE — modifier, currency, sign, percent, unit — as one opaque token, which made the
#: token's POSITION invisible: a stash is a bag, so ``✓ task A`` and ``task A ✓`` folded equal
#: and so did ``$−5`` and ``−$5``. Only the characters that must not become separators are
#: stashed (``60.5`` must not fold to ``605``); every glyph AROUND the core keeps its own
#: position and is emitted as its own token by :func:`_ordered_identity`.
#: The integer part is OPTIONAL before the point (``.5`` is a number; rendering it as ``5``
#: made ``5 units`` and ``.5 units`` the same statement, measured), a decimal comma and the
#: fullwidth/CJK/small forms are points (``1．5``, ``1﹐5``, ``1﹒5``), and a trailing ATTACHED
#: minus is the accounting negative (``1,200-``) — ``(?!\d)`` keeps ``5-10`` two numbers.
_NUMERIC_CORE = re.compile(
    r"(?:\d+(?:[.,\uff0e\uff0c\ufe52\ufe50]\d+)*|[.,\uff0e\uff0c\ufe52\ufe50]\d+)"
    r"(?:-(?!\d))?"
)


def _is_dash(ch: str) -> bool:
    """Is ``ch`` a MINUS SIGN? The whole ``Pd`` category plus the non-``Pd`` minus glyphs."""
    return ch in _EXTRA_MINUS_SIGNS or unicodedata.category(ch) == "Pd"


def _is_prose_punct(ch: str) -> bool:
    """Is ``ch`` PROSE PUNCTUATION — the only class that folds to a SEPARATOR?

    ⛔ ``Po`` is content UNLESS the glyph is named in :data:`_PROSE_PUNCT_CHARS`: the
    category is far wider than punctuation, and treating it as punctuation is exactly how
    ``%``/``‰``/``°``/``✓`` were folded away into a silent claim of agreement.
    """
    return ch in _PROSE_PUNCT_CHARS or unicodedata.category(ch) in _PROSE_PUNCT_CATEGORIES


def _is_word_char(ch: str) -> bool:
    """Is ``ch`` part of a word? ``_`` counts — it is a ``Pc``, and not prose punctuation."""
    return ch == "_" or ch.isalnum()


def _ordered_identity(text: object) -> str:
    """A statement folded to the form two IDENTICAL statements share.

    ⛔ **ORDERED, and that is load-bearing.** The arm this replaces compared the two
    ``answer`` SETS (``answer_a == answer_b``), and a token set has no order — so
    *"vendor A is cheaper than vendor B"* and *"vendor B is cheaper than vendor A"*
    were ONE answer and the pair was recorded ``neutral`` without ever reaching a model
    (``conflict-003``). An opposite comparison is the clearest contradiction there is,
    and set equality was silently discarding it.

    What survives is what is genuinely the same statement said twice: case, whitespace
    and PUNCTUATION folded, the word order kept. Two statements that differ in ANY word —
    or in any MEANING-BEARING SYMBOL, and its position — reach the seam, which is where
    "different" is distinguished from "competing".

    ⛔ **PUNCTUATION FOLDS TO A SEPARATOR, NEVER TO NOTHING** (#15808 gate review, measured).
    Deleting it merges the characters AROUND it, so two statements that state DIFFERENT
    NUMBERS folded to ONE string — ``60.5%`` → ``605``, ``1.5`` → ``15``, ``-5`` → ``5``,
    ``v1.5`` → ``v15`` — and because this guard runs BEFORE the arithmetic leg, the pair was
    recorded ``entailment`` (a positive claim of agreement) instead of the provable
    incompatibility ``constraint_incompatibility.check_pair`` had already detected:
    ``"Fund A takes 60.5% of the 2027 budget."`` / ``"…605%…"`` → ``verdict="entailment",
    band="identity"``. A decimal, a percentage or a sign is ordinary product data, and this
    is the one guard whose wrong answer is silent agreement.

    ⛔ **ONE IN-PLACE FOLD, NOT A FOLD PLUS A POSITIONLESS SIDE-CHANNEL** (#15866). The
    previous cut answered the symbol axis with a SECOND read —
    ``_content_symbols(a) == _content_symbols(b)``, a tuple in order — bolted onto the fold
    as an extra condition. Two reads of one statement is two chances to disagree, and the
    symbol read was blind to everything the numeric stash had already absorbed: the stash
    made a whole VALUE one opaque token, so a sign or a currency glyph riding inside it had
    no position to keep. Hence ``✓ task A`` == ``task A ✓`` and ``$−5`` == ``−$5`` on the
    measured head, and the ONLY thing that kept them distinct was a side-channel whose
    own loss mode was silent. There is one reading here now — the fold — so a glyph is
    either separated (punctuation), absorbed (a dash as a sign, an attached minus), or kept
    as its own positioned token (everything else), and nothing is read twice.

    ⛔ **A DASH IS A SIGN BY CONTEXT, RESOLVED IN ONE BACKWARD PASS** (#15866). ``-5`` is
    negative and ``5 —`` is a value followed by punctuation: the same glyph, opposite
    meanings, decided by whether an OPERAND is reachable to its RIGHT. The pass walks the
    marked string right to left carrying ``reach`` (an operand is reachable across spaces
    and non-prose symbols) and ``reach_ps`` (an operand is reachable only THROUGH an opening
    bracket, which is what makes the attached ``-(5)``/``-($5)``/``-(-5)`` a sign while the
    spaced ``- (5)`` is not). One pass, so the fold stays linear in the statement's length
    rather than rescanning per dash.
    """
    kept: list[str] = []

    def _stash(match: re.Match[str]) -> str:
        kept.append(match.group(0))
        return f"\x00{len(kept) - 1}\x01"

    # ⛔ 1. NORMALISE FIRST, so NFC-equivalent spellings (``é``/``e\u0301``, ``;``/``;``,
    # ``·``/``·``) are the same text before anything is classified — a fold that classifies
    # first and normalises second compares two different classifications of one statement.
    normalized = unicodedata.normalize("NFC", str(text or "")).lower()
    # ⛔ 2. ONE CLASSIFICATION PASS. A dash glyph becomes ``-`` (so the sign pass sees one
    # spelling of it); whitespace, ``Cf`` (soft hyphen, ZWSP, ZWNJ) and ``Cc`` become a
    # SPACE, never nothing. ⛔ ``Cc`` IS LOAD-BEARING FOR THE SENTINELS BELOW: ``\x00`` and
    # ``\x01`` are this function's own stash markers, and a content string can contain them
    # (an OCR pass emits them), so neutralising them here is what makes a marker unforgeable.
    cleaned = "".join(
        "-" if _is_dash(ch)
        else " " if (ch.isspace() or unicodedata.category(ch) in ("Cf", "Cc"))
        else ch
        for ch in normalized
    )
    marked = _NUMERIC_CORE.sub(_stash, cleaned)
    n = len(marked)

    # ⛔ 3. ONE BACKWARD PASS: which dashes are SIGNS. A numeric core is an OPERAND, so the
    # sentinel for one is what turns ``reach`` on; an opening bracket carries that reach one
    # step further LEFT without requiring a space, which is the attached-vs-spaced rule.
    dash_is_sign: set[int] = set()
    reach = False
    reach_ps = False
    i = n - 1
    while i >= 0:
        ch = marked[i]
        if ch == "\x01":
            i = marked.rfind("\x00", 0, i)
            reach, reach_ps = True, False
        elif ch == "-":
            is_sign = reach or reach_ps
            if is_sign:
                dash_is_sign.add(i)
            reach, reach_ps = is_sign, False
        elif ch == " ":
            # A space does not break an already-reached operand (``- 5`` keeps its sign)
            # but it DOES break the bracket bridge (``- (5)`` drops its dash).
            reach_ps = False
        elif unicodedata.category(ch) == "Ps":
            reach_ps = reach or reach_ps
            reach = False
        elif _is_word_char(ch) or _is_prose_punct(ch):
            reach, reach_ps = False, False
        else:
            # A non-prose SYMBOL is content but not an operand: it keeps ``reach`` and
            # breaks the bracket bridge, exactly like a space.
            reach_ps = False
        i -= 1

    # ⛔ 4. ONE FORWARD PASS, emitting tokens. Everything here is a POSITIONED token or a
    # separator; nothing is dropped, and nothing is a bag.
    out: list[str] = []
    i = 0
    while i < n:
        ch = marked[i]
        if ch == "\x00":
            end = marked.index("\x01", i + 1)
            out.append(f" {kept[int(marked[i + 1:end])]} ")
            i = end + 1
            continue
        if _is_word_char(ch):
            out.append(ch)
        elif ch == " ":
            out.append(" ")
        elif ch == "-":
            out.append(" - " if i in dash_is_sign else " ")
        elif ch in _EXCLAM_CHARS:
            out.append(f" {ch} " if i + 1 < n
                       and unicodedata.category(marked[i + 1]) == "Sm" else " ")
        elif _is_prose_punct(ch):
            out.append(" ")
        else:
            out.append(f" {ch} ")
        i += 1
    return " ".join("".join(out).split())


def _one_line(value: Any) -> str:
    """Collapse ALL whitespace in one statement to single spaces.

    ⛔ The NLI pair is joined with a newline and the seam splits it back on that
    anchor, so a statement whose own text contains a line starting ``B: `` makes
    the delimiter ambiguous — the split then lands INSIDE a statement and the
    judge is asked about a wrong boundary. Flattening each side at the join
    leaves exactly one ``\nB: `` in the text. Both sides are flattened for the
    judge anyway, so nothing is lost. The IMPL join (:func:`_impl_pair_full`)
    flattens the same way, ahead of the seam's own flatten of the whole pair.
    """
    return " ".join(str(value or "").split())


def _impl_pair_full(a_value: Any, b_value: Any) -> str:
    """Flatten both statements into the single ``A: …\nB: …`` pair, unbudgeted.

    This is what the escalate rung reads: its chat model has no seam cap, so
    budgeting here would shrink what the judge sees on that rung (#16099 review).
    """
    return f"A: {_one_line(a_value)}\nB: {_one_line(b_value)}"


def _impl_pair_text(a_value: Any, b_value: Any) -> tuple[str, bool]:
    """The IMPL pair budgeted to the seam's ``ITEM_MAX``.

    ``classify_tail`` flattens each item at ``ITEM_MAX`` and truncates from the
    right, so a long Statement A dropped Statement B entirely and the judge was
    asked whether A entailed a B it never saw. Split the budget before
    truncating: reserve a fair half for each side and lend any unused slack from
    the shorter statement to the longer one, mirroring the NLI leg's budget
    (:func:`s2_decision_seam._nli_text`). Returns ``(text, truncated)``;
    ``text`` is at most ``ITEM_MAX``, so the seam cannot drop a side again.
    """
    from .s2_decision_seam import ITEM_MAX

    a_flat = _one_line(a_value)
    b_flat = _one_line(b_value)
    prefix_a, prefix_b = "A: ", "\nB: "
    full = f"{prefix_a}{a_flat}{prefix_b}{b_flat}"
    if len(full) <= ITEM_MAX:
        return full, False
    avail = max(0, ITEM_MAX - len(prefix_a) - len(prefix_b))
    half = avail // 2
    if len(a_flat) <= half:
        cap_a = len(a_flat)
        cap_b = avail - cap_a
    elif len(b_flat) <= avail - half:
        cap_b = len(b_flat)
        cap_a = avail - cap_b
    else:
        cap_a = half
        cap_b = avail - cap_a
    return (
        f"{prefix_a}{a_flat[:cap_a].rstrip()}"
        f"{prefix_b}{b_flat[:cap_b].rstrip()}",
        True,
    )


def _provenance_line(a: Mapping, b: Mapping, scope: Mapping) -> str:
    """The provenance sentence the seam's user message carries — the model's ONE hint.

    ⛔ The rule it states is a decision, not a preference (#14924 owner ruling): two
    different sources disagreeing is a CONFLICT, never a replacement — one party cannot
    update another party's claim. It is stated to the model because a one-token answer
    has no room to work it out, and it is ENFORCED in code below (:func:`_triage_one`'s
    Guard 5): a prompt is a hint, a hard invariant is a gate.

    ⛔ Each cross-source shape is RETURNED FROM ONE CONSTANT (:data:`_CROSS_SOURCE_PROVENANCE`
    for two STATED-and-different sides, :data:`_ONE_SIDED_PROVENANCE` when only one side
    states a source) so the hint and the receipt cannot drift apart, and so each SCOPE is
    argued once, next to the ruling's boundary — the defect this closes is an instruction that
    told the model to write a conflict on the report class the ruling excludes (see the
    constants' docstrings).

    The FIVE sentences are named apart because four are measurements (SAME, two STATED and
    different, ONE side stated, and NEITHER stated in a batch that names more than one —
    the last being the batch fact :func:`_names_more_than_one_source` reads) and one is an
    assumption (:func:`_same_source`'s both-unstated arm in a batch that names only ONE
    source). A caller whose items carry no source identity is not told "same source" — it
    is told that nothing distinguishes the sides, unless the batch itself names more than
    one, in which case the unstated side is told that absence is not sameness.
    """
    if scope.get("same_author") is False:
        return _CROSS_SOURCE_PROVENANCE
    if scope.get("cross_capture"):
        # #15628: same party view as the cross-capture gate above.
        party_a = _party_source_identities(a)
        party_b = _party_source_identities(b)
        if party_a and party_b:
            if party_a & party_b:
                return "SAME standing source/conversation."
            return _CROSS_SOURCE_PROVENANCE
        if party_a or party_b:
            return _ONE_SIDED_PROVENANCE
        if scope.get("multi_source"):
            # Mirror `_same_source`: in a multi-source batch two party-unstated sides
            # are refused, so the hint must not say "same source" from a raw session
            # stamp equality ahead of the batch fact.
            return ("Neither side states a source, and this batch names more than one — "
                    "an unstated side is not the same source, so a replacement is not "
                    "available between them.")
        raw_a, raw_b = _clean_source_ref(a), _clean_source_ref(b)
        if raw_a and raw_b and str(raw_a) == str(raw_b):
            return "SAME standing source/conversation."
        return ("No source identity distinguishes the two sides (treat them as one "
                "conversation).")
    #: ⛔ THE SAME THREE-KEY READER THE GATE USES (:func:`_clean_source_ref`), so the hint
    #: and the gate cannot disagree about whether a side states a source (#16005 review).
    src_a, src_b = _clean_source_ref(a), _clean_source_ref(b)
    if src_a and src_b:
        if str(src_a) == str(src_b):
            return "SAME standing source/conversation."
        return _CROSS_SOURCE_PROVENANCE
    if src_a or src_b:
        # ⛔ ONE SIDE UNSTATED: the row does NOT carry "different sources", so telling the
        # model it does would state a fact the pair does not have — the same defect the
        # receipt was fixed for (`#16005` review, measured: stamps `['docA', None]` were
        # told "DIFFERENT authors/sources" while the receipt said "ONE side states no
        # source"). `_same_source` refuses here for the SAME reason: sameness cannot be
        # shown, which is a different claim from difference.
        return _ONE_SIDED_PROVENANCE
    if scope.get("multi_source"):
        # ⛔ NEITHER SIDE STATED A SOURCE IN A BATCH THAT NAMES MORE THAN ONE — which is
        # what an AMBIGUOUS or unanchorable item looks like (`#16005` review). Telling the
        # model "one conversation" here would state the opposite of what the code then
        # enforces (:func:`_same_source` refuses the replacement), so the hint says what
        # the gate does and the model is not invited into a replacement it cannot have.
        #: ⛔ THE HINT NAMES THE FACT AND THE REFUSAL, AND IN THIS ARM IT DOES NOT NAME THE
        #: LABEL THIS PAIR WILL BE RECORDED AS (#16005 review). `contradiction` is a
        #: NAND-WRITING verdict (:data:`NAND_WRITING_VERDICTS`),
        #: so naming it invites a model that would answer `neutral` into writing a NAND
        #: between two statements nobody asserted to be in conflict — the fabrication
        #: direction, and it adds no protection: an answer of `replacement` reaches the
        #: same refusal. Which label the gate records is the gate's decision, not the
        #: model's prompt.
        return ("Neither side states a source, and this batch names more than one — an "
                "unstated side is not the same source, so a replacement is not available "
                "between them.")
    return ("No source identity distinguishes the two sides (treat them as one "
            "conversation).")


def _build_stage1_input(item_id: str, question_text: str, a: Mapping,
                         b: Mapping, scope: Mapping, *, cosine: float,
                         provenance: str):
    """One candidate pair's evidence for the Stage-1 NLI gate (#17491)."""
    from .stage1_nli_gate import Stage1Input

    names_a = a.get("names") or frozenset()
    names_b = b.get("names") or frozenset()
    try:
        same_source = _same_source(a, b, scope)
    except Exception:  # noqa: BLE001, RUF100 — never block a capture on a routing hint
        same_source = None
    return Stage1Input(
        item_id=item_id,
        text=question_text,
        offered=tuple(TRIAGE_LABELS),
        a_text=str(a.get("content") or ""),
        b_text=str(b.get("content") or ""),
        a_tokens=frozenset(a.get("tokens") or ()),
        b_tokens=frozenset(b.get("tokens") or ()),
        a_answer=frozenset(a.get("answer") or ()),
        b_answer=frozenset(b.get("answer") or ()),
        cosine=float(cosine or 0.0),
        same_source=same_source,
        same_author=scope.get("same_author"),
        provenance=provenance,
        shared_names=tuple(sorted(str(n) for n in (names_a & names_b))),
    )


def _triage_one(
    scope: Mapping, a: Mapping, b: Mapping, *,
    decider: Callable[..., Any] | None,
    escalate: Callable[[str, str, Sequence[str]], str | None] | None,
    stats: dict,
    constraints: Sequence[Any] | None = None,
    confirm: Callable[[str, str, Sequence[str], str], str | None] | None = None,
    defer_to: list | None = None,
    precomputed: tuple[str | None, str, dict] | None = None,
    stage1: Any | None = None,
) -> dict | None:
    """One pair's verdict + the cosine baseline it is reported against.

    ⛔ **FIVE GUARDS, IN THIS ORDER, AND NOTHING ELSE DECIDES** — the lean seam that
    replaces ``#15646``'s attribution parser (*"a report is not a claim"*) and
    ``#15645``'s clause-scoped continuity reader. Both were built to answer one
    question — *"what is each statement ABOUT, and does one replace the other?"* — with
    handwritten syntax, and the audit on ``#14911`` measured what that bought: **27 of 30
    legitimate contradictions (90 %) never reached a model**, because ``believed`` is in
    the retired ``REPORT_PREDICATES`` set, so *"X was believed to be Y"* was typed as
    reported speech, answered ``neutral``, and recorded nothing. A rule set that has to
    enumerate English loses to the model that reads it, and every spelling it misses is a
    silent miss in the DROP direction.

    The numbers below are the SAME numbers the code's own ``Guard N`` comments use, so a
    reader can map this list onto the source without guessing (``#15808`` review cycle 8:
    this list said "FOUR" and numbered the seam 3 and the provenance gate 4, while the
    code labels five arms and calls the seam ``Guard 4`` — every reference off by one).

    1. **Guard 1 — exact ordered identity** (:func:`_ordered_identity`) — the same
       statement twice is an entailment and costs no call. ⛔ Ordered, so an opposite
       comparison is not swallowed (:func:`_ordered_identity` has the measurement).
    2. **Guard 2 — the deterministic arithmetic leg** —
       :func:`constraint_incompatibility.check_pair` runs BEFORE ANY MODEL and is
       untouched (#14924): when the numbers make two claims impossible together there is
       nothing left to judge, and a lexical read cannot see it anyway (*"60 % of the
       budget"* / *"70 % of the budget"* share almost every word).
    3. **Guard 3 — no model, no guess** — with neither a ``decider`` nor an ``escalate``
       callable the pair is HELD and nothing is written.
    4. **Guard 4 — the unified 4-way seam** when a model is supplied — one question, four
       labels, with provenance stated. Both the ``jev`` rung
       (:func:`~tortoise.s2_decision_seam.dispatch_decider` → ``nli_choose``) and the
       caller's ``escalate`` model (:func:`llm_choice.ask`) enforce ``#14198``'s Stage-2
       reasoned confirmation (and ``#15835``'s ``NEWER:`` direction gate) on every
       proposed graph-mutating label; an unconfirmed ``decider`` with no confirm callable
       fails closed to ``held`` (``#15834``). ⛔ SCOPED to the ``escalated`` half: it
       holds *when the slot is built by* :func:`llm_choice.as_escalate` (how production
       builds it); a hand-rolled bare callable is the documented caller contract and is
       trusted — see ``_ask``'s rung docstring and ``#16103``.
    5. **Guard 5 — the provenance invariant, in code** — a ``replacement`` across two
       different sources is DOWNGRADED to ``contradiction``. Different sources never
       replace each other (#14924): the prompt is told, and the gate enforces it anyway.

    ⛔ **NO LEGACY REGEX ARM INTERCEPTS A PAIR BEFORE THE MODEL.** That is the defect this
    replaces: ``_attribution_decides``, the state leg and the continuity refusal each
    answered before ``_ask`` was ever reached, so the model saw only the pairs the
    handwritten rules had already given up on. The TWO deterministic reads that stay are
    exact ordered identity (a restatement is decidable without understanding) and the
    arithmetic leg — arithmetic is not a language question.

    ⛔ **WITH NO MODEL, AN AMBIGUOUS PAIR IS HELD** — nothing is written, and the record
    says so. A bag of tokens cannot tell *"a different statement"* from *"a competing
    one"*, and the measured cost of pretending otherwise was 50 fabricated NANDs across
    10 tiers that declare none (``#14912`` review). Fail-closed in the write direction is
    the only safe default for a mechanism whose whole product is a claim about belief.
    """
    answer_a = frozenset(a.get("answer") or ())
    answer_b = frozenset(b.get("answer") or ())
    base = cosine(frozenset(a.get("tokens") or ()),
                  frozenset(b.get("tokens") or ()))
    # ⛔ `record |= {...}`, never `record.update(...)`: `record` is a plain dict,
    # but `tools/sdk_privatise.py` counts every `.update` / `.query` /
    # `.delete` attribute write on a receiver it cannot type, and the count is a
    # RATCHET — a rise reds the required `surface-guard` leg.
    record = {
        "subject": list(scope.get("subject") or ()),
        "a": a.get("content"), "b": b.get("content"),
        "answers_differ": answer_a != answer_b,
        "answer_overlap": sorted(answer_a & answer_b),
        "cosine": round(base, 4),
        "baseline_tau": BASELINE_COSINE_TAU,
        "baseline_would_flag": base >= BASELINE_COSINE_TAU,
        "verdict": None, "label": None, "band": "choice", "rung": "unasked",
        "cardinality": scope.get("cardinality"),
        "evidence": "",
    }
    if scope.get("cross_capture"):
        # #15628: a NEW-TO-PRIOR pair, whose older side is an already-stored claim.
        # The resolved prior id rides the record so the operator/supersession writers
        # can wire it without guessing from content.
        record["cross_capture"] = True
        record["prior_id"] = str(scope.get("prior_id") or "")
    if record.get("cardinality") is None:
        # The pack-declared arity of the RELATED EDGE, recorded as a measured signal a
        # reader and the eval can grade. ⛔ It never decides: an edge's arity is not a
        # slot's arity (#14978 review round 4, finding 2 — measured: a genuine Q3-vs-Q4
        # delivery conflict became `neutral` on the wrong reading and the conflict was
        # recorded NOWHERE). The import is defensive because this is additive and must
        # never be able to lose a capture.
        try:
            from .declared_relations import (
                cardinality_for_entities,
                declared_relations,
            )

            _pair_names = frozenset(a.get("names") or ()) | frozenset(b.get("names") or ())
            if _pair_names:
                record["cardinality"] = cardinality_for_entities(
                    _pair_names, (scope.get("_entity_kinds") or {}),
                    declared_relations())
        except Exception:
            pass

    # ── Guard 1: exact ordered identity — the same statement, said twice ──────
    # ⛔ A SYMBOL IS CONTENT, NOT PUNCTUATION, AND ONE READ DECIDES BOTH (#15866).
    # The defect this closes was a fold plus a POSITIONLESS side-channel: the fold turned
    # every `[^\w\s]` glyph into a SEPARATOR, so a meaning-bearing symbol — `✓`/`✗`,
    # `✅`/`❌`, `↑`/`↓`, `priced in $` vs `priced in €` — folded away and two opposite
    # statements became the SAME string:
    #   "The build is ✓." / "The build is ✗."  -> verdict="entailment", band="identity",
    #                                             rung="identity", model_calls=0
    # That is this guard's one silent answer. The first answer to it was a second read
    # (`_content_symbols(a) == _content_symbols(b)`), and a second read of one statement is
    # a second chance to disagree: it was blind to whatever the numeric stash had absorbed,
    # so `✓ task A` == `task A ✓` and `$-5` == `-$5` still held. `_ordered_identity` now
    # emits every glyph as a POSITIONED token (punctuation separated, a sign absorbed, a
    # symbol kept in place), so `==` on the one fold decides the whole axis and a glyph
    # cannot be read two ways.
    # ⛔ The direction of a wrong answer here is still a REFUSAL, never an agreement: a
    # glyph that does not fold identically keeps the pair apart, the pair falls through to
    # Guard 2 and then the seam, and a wrong answer costs a call rather than a false
    # entailment.
    if _ordered_identity(a.get("content")) == _ordered_identity(b.get("content")):
        record |= {
            "verdict": NLI_ENTAILMENT, "label": NLI_ENTAILMENT,
            "band": "identity", "rung": "identity",
            "evidence": ("the two statements are the same statement once case, "
                         "whitespace and punctuation are folded, in the same ORDER, "
                         "with the same meaning-bearing symbols IN THE SAME POSITIONS"
                         " — an entailment, not a contradiction"),
        }
        stats["identity"] = stats.get("identity", 0) + 1
        if record["baseline_would_flag"]:
            stats["baseline_flags"] += 1
        return record

    # ── Guard 2: the arithmetic leg, BEFORE ANY MODEL (#14924) ───────────────
    # ⛔ The initializer is LOAD-BEARING: the only other assignment is inside
    # `if check_pair is not None`, so without it a box where
    # `tortoise.constraint_incompatibility` cannot be imported raises
    # UnboundLocalError at the check below instead of recording
    # `arithmetic_leg_unavailable` — at the product seam that takes the whole NAND
    # stage down with it (#15630 review 2, P1).
    constraint_verdict = None
    try:
        from .constraint_incompatibility import check_pair
    except ImportError:
        # ⛔ A LEG THAT VANISHES MUST SAY SO (#14978 review round 3, finding 4): a
        # swallowed import used to report every pair `held`, indistinguishable from
        # "the leg ran and could not decide". Narrowed to `ImportError` so a genuine
        # defect in the module surfaces, and the record carries a grep-able field.
        check_pair = None  # type: ignore[assignment]
        stats["arithmetic_leg_unavailable"] = (
            stats.get("arithmetic_leg_unavailable", 0) + 1)
        record |= {"arithmetic_leg_unavailable": True}
        logger.warning(
            "pair %s:%s-%s:%s was decided WITHOUT the arithmetic leg: "
            "tortoise.constraint_incompatibility could not be imported",
            a.get("section"), a.get("index"), b.get("section"), b.get("index"))
    if check_pair is not None:
        # ⛔ `subjects` is THE PAIR'S OWN EVIDENCE — shared entity NAMES plus the KINDS
        # either side declares — never the enclosing scope's `subject` label: two of
        # three generators mint a label that is not an entity, and a pair is asked
        # exactly once (NEW-1), so gating on that label suppressed TRUE declared rules.
        names_a = a.get("names") or frozenset()
        names_b = b.get("names") or frozenset()
        # ⛔ `kinds_a` / `kinds_b`, NOT one union (#14978 review round 5 finding 1, and
        # the round-21 P0): `on` names the kind whose instances are the TERMS, so a
        # `sumBound` needs BOTH sides to be instances while a `capacity` must read the
        # kind of the side that STATES THE CAPACITY. A union satisfied either rule from
        # either side — measured: "60 % allocation" + "71 % growth" summed to 131 pct,
        # and an auditorium's 200 seats fired a licence's capacity rule.
        kinds_a = a.get("kinds") or frozenset()
        kinds_b = b.get("kinds") or frozenset()
        shared_names = set(names_a & names_b)
        constraint_verdict = check_pair(
            str(a.get("content") or ""), str(b.get("content") or ""),
            constraints=constraints or (),
            subjects=shared_names or scope.get("subject") or (),
            kinds_a=set(kinds_a), kinds_b=set(kinds_b))
    if constraint_verdict is not None:
        record |= {
            "verdict": NLI_CONSTRAINT, "label": NLI_CONSTRAINT,
            "band": "constraint", "rung": "constraint",
            "constraint": constraint_verdict.as_record(),
            "evidence": (f"the declared constraint "
                         f"{constraint_verdict.constraint_id!r} makes both "
                         f"impossible together: {constraint_verdict.expression} "
                         f"— computed, not judged"),
        }
        stats["constraint"] += 1
        stats["contradiction"] += 1
        if record["baseline_would_flag"]:
            stats["baseline_flags"] += 1
        else:
            stats["baseline_misses"] += 1
        return record

    # ── Guard 3: no model → HELD, and never a guessed verdict ────────────────
    if decider is None and escalate is None and stage1 is None:
        record |= {
            "verdict": "held", "label": None, "band": "held", "rung": "held",
            "evidence": ("no model was supplied and neither deterministic guard "
                         "decided — the pair is HELD and nothing is written: a bag "
                         "of tokens cannot tell a different statement from a "
                         "competing one"),
        }
        stats["held"] += 1
        if record["baseline_would_flag"]:
            stats["baseline_flags"] += 1
        return record

    # ── Guard 4: the unified 4-way seam ───────────────────────────────────────
    # Section-qualified id: indices restart per section, so a points pair and an
    # events pair both read `nli:0-1` and ONE answer was applied to both questions.
    provenance = _provenance_line(a, b, scope)
    # ⛔ ONE LINE PER STATEMENT, so the A/B delimiter is UNAMBIGUOUS BY CONSTRUCTION.
    # The pair is joined with "\n" while `content` arrives only `.strip()`ped, so a
    # statement whose own text carries a line starting "B: " makes the delimiter
    # ambiguous — whichever anchor `_nli_text` picks then splits INSIDE a statement
    # (`find` inside A, `rfind` inside B), and the Stage-1 judge is fed a wrong A/B
    # boundary. Both sides are flattened for the judge anyway, so collapsing here
    # leaves exactly ONE "\nB: " in the pair. MEASURED (`#15834` review): with this
    # guard 154 betas survive the fixture below, without it 61. ⛔ It looks redundant
    # beside `_nli_text`'s own `" ".join(...)` — it is not, because that flattening
    # runs AFTER the split.
    item_id = (f"nli:{a.get('section')}:{a.get('index')}-"
               f"{b.get('section')}:{b.get('index')}")
    question_text = (
        f"A: {_one_line(a.get('content'))}\nB: {_one_line(b.get('content'))}\n\n"
        f"Provenance: {provenance}")
    if defer_to is not None:
        deferred_entry = {
            "item_id": item_id,
            "text": question_text,
            "offered": list(TRIAGE_LABELS),
            "provenance": provenance,
        }
        if stage1 is not None:
            deferred_entry["stage1_input"] = _build_stage1_input(
                item_id, question_text, a, b, scope,
                cosine=base, provenance=provenance)
        defer_to.append(deferred_entry)
        return None
    if precomputed is not None:
        answer, rung, choice = precomputed
    else:
        answer, rung, choice = _ask(
            f"nli:{a.get('section')}:{a.get('index')}-"
            f"{b.get('section')}:{b.get('index')}",
            question_text, list(TRIAGE_LABELS),
            decider=decider, escalate=escalate, confirm=confirm)
    record["choice"] = choice
    record["rung"] = rung
    if isinstance(choice.get("stage1"), Mapping):
        record["stage1"] = dict(choice["stage1"])
    _stage1_proposed = (
        isinstance(choice.get("stage1"), Mapping)
        and choice["stage1"].get("route") == "propose")
    _proposer = "the Stage-1 gate" if _stage1_proposed else "the decider"
    if answer is None:
        if choice.get("budget_exhausted"):
            held_evidence = (
                "the budget/timeout cap held this verdict before a usable label "
                "returned (budget_exhausted) — held rather than writing "
                "unconfirmed (#16069)"
            )
            record["budget_exhausted"] = True
        elif choice.get("unconfirmed_write_held"):
            held_evidence = (
                f"{_proposer} proposed {choice.get('proposed_unconfirmed')!r}, "
                "which mutates the graph, and no Stage-2 confirm model was wired "
                "— held rather than writing unconfirmed (#14198/#15834)"
            )
        elif choice.get("escalate_unconfirmed_held"):
            held_evidence = (
                "the escalate slot proposed "
                f"{choice.get('proposed_unconfirmed_escalate')!r}, which mutates "
                "the graph, and the slot DECLARED it does not confirm writes "
                "(``confirms_on_write=False``) — held rather than writing "
                "unconfirmed (#14198/#15834)"
            )
        elif choice.get("escalate_declined_confirm"):
            held_evidence = (
                f"{_proposer} proposed {choice.get('proposed_unconfirmed')!r}, "
                "which mutates the graph, and the wired escalate slot DECLARED it "
                "does not confirm writes (``confirms_on_write=False``) — held "
                "rather than writing unconfirmed (#14198/#15834)"
            )
        elif choice.get("confirm_held"):
            held_evidence = (
                f"{_proposer} proposed {choice.get('stage1_proposed')!r}, and "
                "Stage-2 confirmation returned no usable label — held rather "
                "than writing unconfirmed (#14198/#15834)"
            )
        elif choice.get("error") and not choice.get("budget_exhausted"):
            held_evidence = (
                f"the model rung failed ({choice.get('error')}) and returned no "
                "usable label — held rather than guessed"
            )
        else:
            held_evidence = (
                "the deterministic guards did not decide and the triage "
                "returned no label — reported as unresolved, never as a "
                "clean negative"
            )
        record |= {
            "verdict": "held", "label": None, "band": "held",
            "evidence": held_evidence,
        }
        stats["held"] += 1
    else:
        verdict = NLI_SUPERSEDE if answer == _PROMPT_SUPERSEDE else str(answer)
        if rung == "stage1":
            _s1 = choice.get("stage1") if isinstance(choice.get("stage1"), Mapping) else {}
            evidence = (
                f"Stage-1 NLI gate auto-passed {answer} "
                f"(backend={_s1.get('backend')}, "
                f"confidence={_s1.get('confidence')}) — no LLM call")
        elif choice.get("stage2_confirmed"):
            if choice.get("stage2_overridden"):
                evidence = (
                    f"triage answered {answer} at the {rung} rung "
                    f"(Stage-2 corrected from {choice.get('stage1_proposed')})"
                )
            else:
                evidence = f"triage answered {answer} at the {rung} rung (Stage-2 confirmed)"
        else:
            evidence = f"triage answered {answer} at the {rung} rung"
        if verdict == NLI_SUPERSEDE and _same_source(a, b, scope) is False:
            # ⛔ GUARD 5, THE HARD INVARIANT (#14924 owner ruling). The provenance
            # sentence above TELLS the model; this ENFORCES it. A prompt is a hint and
            # a one-token answer cannot be audited for following one — so a
            # `replacement` across two different sources keeps the CONFLICT it proved
            # and loses only the supersession it was never entitled to. Two parties
            # disagreeing is exactly what a NAND records; one party cannot update
            # another's claim, which is what a CORRECTS edge would assert.
            record["provenance_downgraded"] = True
            verdict = NLI_CONTRADICTION
            #: ⛔ THE RECEIPT READS THE SAME THREE KEYS THE GATE AND THE HINT DO
            #: (:func:`_clean_source_ref`), or a `doc_id`-spelled pair is refused by the
            #: gate and then described as "neither side states a source" when one side
            #: plainly does (#16005 review, measured).
            _a_src, _b_src = _clean_source_ref(a), _clean_source_ref(b)
            if scope.get("cross_capture") and scope.get("same_author") is not False:
                # #15628: the cross-capture gate reads party identities, so the receipt
                # must name the SAME fact the gate refused on (not raw session stamps).
                party_a = _party_source_identities(a)
                party_b = _party_source_identities(b)
                if not party_a and not party_b:
                    evidence = (
                        f"triage answered {answer} at the {rung} rung, but NEITHER side "
                        "states a source in a batch that names more than one — provenance "
                        "is undetermined, so the replacement is refused and recorded as a "
                        "contradiction rather than guessed")
                elif not party_a or not party_b:
                    evidence = (
                        f"triage answered {answer} at the {rung} rung, but ONE side states "
                        "no source, so sameness cannot be shown and the replacement is "
                        "refused — recorded as a contradiction instead")
                else:
                    evidence = (
                        f"triage answered {answer} at the {rung} rung, but the two "
                        "sides are DIFFERENT sources and different sources never "
                        "replace each other — recorded as a contradiction instead")
            elif not _a_src and not _b_src:
                # ⛔ THE RECEIPT MUST NOT CLAIM A FACT THIS PAIR DOES NOT CARRY. Both
                # sides are unstated, so "different sources" is not known — and neither
                # is "one side states no source" (there is no stated side at all). What
                # supplied the refusal is the SCOPE: `same_author is False` states the
                # difference there, otherwise the batch is multi-source. (#16005 review)
                if scope.get("same_author") is False:
                    evidence = (
                        f"triage answered {answer} at the {rung} rung, but the two sides "
                        "are DIFFERENT authors/sources, so the replacement is refused — "
                        "recorded as a contradiction instead")
                else:
                    evidence = (
                        f"triage answered {answer} at the {rung} rung, but NEITHER side "
                        "states a source in a batch that names more than one — provenance "
                        "is undetermined, so the replacement is refused and recorded as a "
                        "contradiction rather than guessed")
            elif not _a_src or not _b_src:
                #: ONE side unstated: sameness cannot be SHOWN, which is not the same
                #: claim as "different sources" (#16005 review).
                evidence = (
                    f"triage answered {answer} at the {rung} rung, but ONE side states "
                    "no source, so sameness cannot be shown and the replacement is "
                    "refused — recorded as a contradiction instead")
            else:
                #: BOTH sides stated and `_same_source` refused — but a stated EQUALITY
                #: with `same_author is False` reaches here too (that arm refuses before
                #: it compares sources), and calling those "DIFFERENT sources" would
                #: misname the difference the scope actually states (#16005 review).
                _a_src, _b_src = _clean_source_ref(a), _clean_source_ref(b)
                if str(_a_src) == str(_b_src):
                    evidence = (
                        f"triage answered {answer} at the {rung} rung, but the two sides "
                        "share a standing source and are DIFFERENT authors/sources, so "
                        "the replacement is refused — recorded as a contradiction "
                        "instead")
                else:
                    evidence = (
                        f"triage answered {answer} at the {rung} rung, but the two "
                        "sides are DIFFERENT sources and different sources never "
                        "replace each other — recorded as a contradiction instead")
        record |= {"verdict": verdict, "label": verdict,
                   "band": "stage1" if rung == "stage1" else "choice",
                   "evidence": evidence}
        if rung == "stage1":
            stats["stage1_auto_pass"] = stats.get("stage1_auto_pass", 0) + 1
        elif rung == "stage2":
            stats["stage2"] = stats.get("stage2", 0) + 1
            if choice.get("stage2_confirmed"):
                stats["stage2_confirmed"] = (stats.get("stage2_confirmed", 0)
                                              + 1)
        else:
            stats[rung if rung in ("jev", "escalated") else "jev"] += 1
        if verdict == NLI_SUPERSEDE:
            stats["supersede"] = stats.get("supersede", 0) + 1
    if choice.get("cost_usd"):
        stats["cost_usd"] += float(choice["cost_usd"])
    if record["verdict"] == NLI_CONTRADICTION:
        stats["contradiction"] += 1
    if record["baseline_would_flag"]:
        stats["baseline_flags"] += 1
    elif record["verdict"] == NLI_CONTRADICTION:
        stats["baseline_misses"] += 1
    return record



# ── the dispatch over a batch ──────────────────────────────────────────────


def writes_nand(verdict: Mapping) -> bool:
    """Whether a triage verdict may become a NAND — the ONE gate (#14924).

    Two verdicts may write: a stated contradiction, and an incompatibility the
    numbers proved. ⛔ A constraint verdict with no named constraint is REFUSED here
    even though the leg cannot currently produce one: the audit's class (d) is
    defined as *"valid when the constraint set makes both unsatisfiable; must record
    WHICH constraint"*, so an unnamed one is not class (d) and must not be written as
    if it were.
    """
    got = str(verdict.get("verdict") or "")
    if got not in NAND_WRITING_VERDICTS:
        return False
    if got == NLI_CONSTRAINT:
        constraint = verdict.get("constraint") or {}
        return bool(isinstance(constraint, Mapping) and constraint.get("constraint"))
    return True


def held_pairs(verdicts: Sequence[Mapping]) -> frozenset[frozenset[str]]:
    """The unordered content pairs the triage SAW and did not accept.

    This is the input to the CROSS-ARM VETO, and it now has a live product caller:
    `extractor_v2` feeds it to :func:`veto_held_operators` over the batch's own operator
    rows (`#14983`; `#14978` review round 7, finding 4). `#14928` measured four
    operators on pairs the triage had HELD — every one `source: graph_only` with
    `dispatch_verdicts: ["held"]` — because `dispatch_connections`' gate covers only the
    verdicts THAT loop writes.

    ⚠️ The user of this set must not read it as "the pair is compatible": it contains
    every pair the triage did not ACCEPT, which includes ambiguous/held decisions the
    numbers could not settle. Abstention does not write, and it does not license a
    model-declared write either (#14924 row 5).
    """
    out: set[frozenset[str]] = set()
    for verdict in verdicts:
        if writes_nand(verdict):
            continue
        a, b = verdict.get("a"), verdict.get("b")
        if a and b:
            out.add(frozenset((str(a), str(b))))
    return frozenset(out)


def _endpoint_content(ref: object, contents: Mapping[str, str]) -> str | None:
    """The assertion TEXT an operator endpoint stands for, or ``None``.

    An endpoint is either the sentence itself (the dispatch's own NAND rows carry the
    verdict's content) or an id the batch minted, which ``contents`` resolves. An
    endpoint that resolves to neither is returned unchanged rather than dropped: an
    unmatched endpoint is NOT proof of anything, and the caller keeps the row.
    """
    key = str(ref or "").strip()
    if not key:
        return None
    mapped = contents.get(key)
    return str(mapped).strip() if mapped is not None else key


def veto_held_operators(
    operators: Sequence[Mapping],
    held: Iterable[frozenset[str]],
    contents: Mapping[str, str] | None = None,
) -> tuple[list[Mapping], list[Mapping]]:
    """Split ``(kept, refused)``: drop a declared ``NAND`` on a pair the triage declined.

    ⛔ **The one write gate is only one gate if EVERY arm consults it** (`#14983`).
    `writes_nand` decides for the verdicts `dispatch_connections` writes; the
    extraction arm writes `op_type == "NAND"` rows of its own, and a `held` pair must
    not become an edge because a model declared the verb. The convergent practice is
    the same everywhere this is solved: a hard-conflict check vetoes a candidate on
    *the record of an earlier explicit decision*, regardless of what a model now says.

    The filter is deliberately narrow, and it is pure (no I/O, no warnings):

    - only ``op_type == "NAND"`` rows are considered — an ``IMPL`` on the same pair is
      a different claim and is left alone;
    - a row is refused only when BOTH endpoints resolve to a content pair the triage
      actually saw (``held``), so an unmatched endpoint is KEPT — this veto refuses
      what it can prove, never what it suspects;
    - matching is on the FOLDED content (``_fold``: casefold + whitespace), because the
      same sentence reaches the triage and the writer through different code paths.

    ``contents`` maps a batch id to its content (``extractor_v2`` builds it from the
    batch's own points/events); an endpoint absent from it is read as its own content.
    """
    rows = list(operators or ())
    declined: set[frozenset[str]] = set()
    for pair in held or ():
        items = [_fold(item) for item in pair]
        if items:
            declined.add(frozenset(items))
    if not declined:
        return rows, []
    lookup = contents or {}
    kept: list[Mapping] = []
    refused: list[Mapping] = []
    for op in rows:
        if (not isinstance(op, Mapping)
                or str(op.get("op_type") or "").strip().upper() != "NAND"):
            kept.append(op)
            continue
        a = _endpoint_content(op.get("src"), lookup)
        b = _endpoint_content(op.get("dst"), lookup)
        if a is None or b is None:
            kept.append(op)
            continue
        if frozenset((_fold(a), _fold(b))) in declined:
            refused.append(op)
        else:
            kept.append(op)
    return kept, refused


def _observe_budget(budget: dict, result: Any) -> int | None:
    meta: Any = None
    model_calls: int | None = None
    if isinstance(result, tuple) and len(result) == 2:
        meta = result[1]
    if isinstance(meta, Mapping):
        if meta.get("budget_exhausted"):
            budget["exhausted"] = True
        if isinstance(meta.get("model_calls"), int):
            model_calls = int(meta["model_calls"])
    if isinstance(result, Mapping):
        attr_calls = getattr(result, "model_calls", None)
        if isinstance(attr_calls, int):
            model_calls = attr_calls
        for entry in result.values():
            if (isinstance(entry, (tuple, list)) and len(entry) == 2
                    and isinstance(entry[1], Mapping)
                    and entry[1].get("budget_exhausted")):
                budget["exhausted"] = True
    return model_calls


def _metered_invoke(fn: Any, budget: dict, *args: Any, **kwargs: Any) -> Any:
    budget["calls"] = int(budget.get("calls") or 0) + 1
    try:
        result = fn(*args, **kwargs)
    except Exception as exc:
        budget["model_calls"] = int(budget.get("model_calls") or 0) + 1
        if _slot_exception_meta(exc).get("budget_exhausted"):
            budget["exhausted"] = True
        raise
    model_calls = _observe_budget(budget, result)
    budget["model_calls"] = int(budget.get("model_calls") or 0) + (
        model_calls if isinstance(model_calls, int) and model_calls >= 0 else 1)
    return result


def _metered_confirm(
    confirm: Callable[[str, str, Sequence[str], str], str | None] | None,
    budget: dict,
) -> Callable[[str, str, Sequence[str], str], str | None] | None:
    """Count/meter a Stage-2 confirm slot WITHOUT any flat call cap (``#16069``).

    The bound is the plan-backed ``DocumentBudget`` token allowance (``#16034``)
    plus per-call HTTP timeouts; a budget/timeout stop is recorded as
    ``budget["exhausted"]`` and as per-verdict ``budget_exhausted: True``.
    """
    if confirm is None:
        return None

    def metered(item_id: str, text: str, offered: Sequence[str],
                proposed: str) -> str | None:
        return _metered_invoke(confirm, budget, item_id, text, offered, proposed)

    for attr in ("confirm_one", "confirm_batch"):
        sub = getattr(confirm, attr, None)
        if callable(sub):
            def _wrapped(*a: Any, _sub: Any = sub, **k: Any) -> Any:
                return _metered_invoke(_sub, budget, *a, **k)
            setattr(metered, attr, _wrapped)
    return metered


def _metered_escalate(
    escalate: Callable[[str, str, Sequence[str]], str | None] | None,
    budget: dict,
) -> Callable[[str, str, Sequence[str]], str | None] | None:
    """Count/meter the ``escalate`` slot across families WITHOUT a call cap (#16069).

    Preserves the slot's declared markers and its single/batch methods so wrapping
    never erases ``confirms_on_write`` or the batched multi-pair verification path.
    """
    if escalate is None:
        return None

    def metered(item_id: str, text: str, offered: Sequence[str]) -> str | None:
        return _metered_invoke(escalate, budget, item_id, text, offered)

    raw_confirm = getattr(escalate, "confirm_write", None)
    if callable(raw_confirm):
        metered.confirm_write = _metered_confirm(raw_confirm, budget)  # type: ignore[attr-defined]
    for attr in ("ask_one", "ask_batch"):
        sub = getattr(escalate, attr, None)
        if callable(sub):
            def _wrapped(*a: Any, _sub: Any = sub, **k: Any) -> Any:
                return _metered_invoke(_sub, budget, *a, **k)
            setattr(metered, attr, _wrapped)
    # ⛔ PROPAGATE THE TRI-STATE MARKER (#15834). Wrapping the slot must not silently
    # erase what it declares: `_ask` holds a mutating answer from a slot that
    # declares ``confirms_on_write is False``, and a wrapper that dropped the
    # attribute would make every bounded slot read as unmarked — i.e. trusted —
    # which is the one case the check exists to catch. Only copied when the slot
    # declares it, so a hand-rolled callable stays unmarked on purpose.
    if hasattr(escalate, "confirms_on_write"):
        metered.confirms_on_write = escalate.confirms_on_write  # type: ignore[attr-defined]
    if hasattr(escalate, "nli_single_round"):
        metered.nli_single_round = escalate.nli_single_round  # type: ignore[attr-defined]
    return metered


def _jev_totals(records: Iterable[Mapping]) -> dict:
    """The ``jev`` (closed-choice) rung's calls / rounds / charge, over all families.

    ``#15701`` — the receipt could say a decision was taken by the ``jev`` rung but
    never what that rung COST, because each decision carries its own ``choice`` stats
    and nobody summed them. One pass over the decision records (which include the
    NAND verdicts, each carrying its own ``choice``) is enough: a decision is asked
    once, so summing per-record stats cannot double-count a batched call.
    """
    totals: dict = {"calls": 0, "rounds": 0, "cost_usd": 0.0,
                    "input_tokens": 0, "output_tokens": 0,
                    "prompt_cache_hit_tokens": 0,
                    "attempted": 0, "cost_reported": False,
                    "calls_without_cost": 0,
                    "provider": None, "model": None}
    # ⛔ ONE ROUTE, OR NONE (`#15954` review). `rollup_dispatch_spend` prices every
    # token of the rung at the single `(provider, model)` it is handed, so naming the
    # first record's route over a set that failed over invoices the rest at the wrong
    # rates and reports the row COMPLETE (measured). Name a route only when the
    # records AGREE; a mixed set names neither.
    _providers: set[str] = set()
    _models: set[str] = set()
    _unnamed_provider = 0
    _unnamed_model = 0
    for record in records:
        if not isinstance(record, Mapping):
            continue
        choice = record.get("choice")
        if not isinstance(choice, Mapping):
            continue
        calls = max(0, int(choice.get("calls") or 0))
        unavail = max(0, int(choice.get("unavailable") or 0))
        failed = max(max(0, int(choice.get("failed") or 0)), unavail)
        # ⛔ A rung whose every call FAILED has `calls: 0` and `attempted: n` (or
        # `unavailable: n` from `s2_decision_seam.classify_tail`) — and dropping it
        # here reported the spend as NEVER ASKED. Taking `max(explicit, calls + failed)`
        # per record handles partial failures (`calls=1, unavailable=1` -> 2) without
        # double-counting when `attempted` already includes `unavailable` (#15953).
        attempted = max(
            max(0, int(choice.get("attempted") or 0)),
            calls + failed,
        )
        if not calls and not attempted:
            continue
        totals["attempted"] += attempted
        totals["calls"] += calls
        totals["rounds"] += max(0, int(choice.get("rounds") or 0))
        _rec_in = max(0, int(choice.get("input_tokens") or 0))
        _rec_out = max(0, int(choice.get("output_tokens") or 0))
        totals["input_tokens"] += _rec_in
        totals["output_tokens"] += _rec_out
        totals["prompt_cache_hit_tokens"] += max(
            0, int(choice.get("prompt_cache_hit_tokens") or 0))
        charge = float(choice.get("cost_usd") or 0.0)
        totals["cost_usd"] += charge
        # ⛔ Honest accounting: a call whose charge was never reported is NOT a free
        # call. Prefer the producer's exact `calls_without_cost` when non-None so
        # partial unpriced rounds are never hidden by another round's charge (#15953).
        if choice.get("cost_reported"):
            totals["cost_reported"] = True
        if choice.get("calls_without_cost") is not None:
            totals["calls_without_cost"] += max(
                0, int(choice.get("calls_without_cost") or 0))
        elif charge == 0.0 and not choice.get("cost_reported"):
            totals["calls_without_cost"] += calls
        _choice_provider = choice.get("provider")
        if _choice_provider:
            _providers.add(str(_choice_provider))
        _choice_model = choice.get("model_served") or choice.get("model")
        # `model_served` is a LIST when the pass straddled versions
        # (`s2_decision_seam._record_served`), so `str(list)` would fabricate a model
        # id — record each version, and a roll then resolves to "no single model".
        if isinstance(_choice_model, (list, tuple)):
            for _v in _choice_model:
                if _v:
                    _models.add(str(_v))
        elif _choice_model:
            _models.add(str(_choice_model))
        # ⛔ A TOKEN-BEARING RECORD THAT NAMES NO ROUTE IS A DISAGREEMENT, not an
        # absence (`#15954` review): skipping it would let its tokens be invoiced at
        # whichever route its siblings happened to name (`cost_complete: True` over
        # 100k tokens served elsewhere — measured). Only records that spent NOTHING
        # (a failed attempt) can abstain.
        if _rec_in or _rec_out:
            if not _choice_provider:
                _unnamed_provider += 1
            if not _choice_model:
                _unnamed_model += 1
    if len(_providers) == 1 and not _unnamed_provider:
        totals["provider"] = next(iter(_providers))
    if len(_models) == 1 and not _unnamed_model:
        totals["model"] = next(iter(_models))
    return totals


def dispatch_connections(
    embed_list: Mapping,
    *,
    decider: Callable[..., Any] | None = None,
    escalate: Callable[[str, str, Sequence[str]], str | None] | None = None,
    declared: Mapping[str, Sequence[tuple[str, str]]] | None = None,
    store_entities: Mapping[str, Mapping] | Sequence[Mapping] | None = None,
    confirm: Callable[[str, str, Sequence[str], str], str | None] | None = None,
    source_turns: Sequence[str] | None = None,
    stage1: Any | None = None,
    priors: Sequence[Mapping] | Mapping[str, Sequence[Mapping]] | None = None,
) -> dict:
    """Run all five type-dispatched searches over ONE batch.

    Returns::

        {
          "relations":  [ {src, dst, predicate, semantics?}, … ],   # append to
                        # the capture's relations — the EXISTING row shape
          "operators":  [ {src, dst, op_type, target_edge?, strength?}, … ],
          "decisions":  [ per-connection record: family, band, rung, evidence ],
          "nand":       [ per-pair NLI verdict + cosine baseline ],
          "supersede_pairs": [ {superseded_content, supersedes_by_content,
                        reason?}, … ],   # the STATE-CHANGE channel: a
                        # `replacement` on one standing source. ⛔ The pair
                        # is POSITIONAL — A is superseded, B is its
                        # replacement — and `extractor_v2` resolves both
                        # contents to ids in THIS capture (an unresolvable
                        # side drops the pair with a warning).
          "stats":      { per-family band counts, cost, truncations, … },
          "warnings":   [ … ],
        }

    ``store_entities`` (``#15701``) are ALREADY-STORED containers the caller resolved
    from the graph, in ``{name, id, kind, summary?}`` shape. They are offered to the
    ``part_of`` and ``declared`` searches only when the batch itself cannot answer,
    they are never bound by a band arm, and their names resolve READ-ONLY at the
    write leg — nothing here mints them (see :func:`normalise_store_entities`).

    ``priors`` (``#15628``) are the retrieved PRIOR rows (``search["points"]`` /
    ``search["events"]``, or a flat sequence of ``{id, content, about_entities, …}``).
    They are read ONLY to build a bounded new-to-prior NAND candidate set inside the
    existing triage/confirmation budget: prior rows are never added to the creation
    batch, each candidate must carry a resolved id, and within-batch scopes are
    emitted before the cross-capture ones so this capture's own pairs cannot be
    crowded out. Verdicts still come from :func:`triage_pairs`' guards and model
    rung — lexical overlap only ranks candidates, never decides a conflict
    (``#14924``/``#15452``). A cross-capture contradiction wires through the existing
    NAND operator channel with the resolved prior id; a same-source explicit
    replacement rides ``supersede_pairs`` with ``superseded_prior_id``.

    ⛔ Neither list can contain a predicate the packs do not declare: the relation
    rows come from :func:`admissible_predicates` (declared-only) and the operator
    rows are the fixed operator vocabulary (``IMPL``/``NAND``/``MITIGATES``), which
    is ONTOLOGY §2's own set and not a predicate at all.

    Never raises: a dispatch failure must not lose a capture. A failure is
    reported in ``warnings`` and the caller keeps its un-dispatched capture
    (the pre-stage-3 behaviour — a quality regression, not a correctness one).
    """
    warnings: list[str] = []
    stored = normalise_store_entities(store_entities)
    #: ``#16069``: no flat call cap (``#4010``); the metered slots count invocations
    #: and surface a DocumentBudget/timeout stop as ``budget_exhausted``. Batched
    #: multi-pair verification is attached to the slot methods and preserved here.
    escalate_budget: dict = {"calls": 0, "model_calls": 0, "exhausted": False}
    bounded_escalate = _metered_escalate(escalate, escalate_budget)
    bounded_confirm = _metered_confirm(confirm, escalate_budget)
    stats: dict = {
        "entities": 0,
        "no_candidate": 0,
        "held": 0,
        "restatement": 0,
        "truncated": 0,
        "impl_pairs_truncated": 0,
        "cost_usd": 0.0,
        "bands": {family: {"band": 0, "band_reuse": 0, "choice": 0, "held": 0,
                           "escalated": 0} for family in DECISION_TYPES},
        "nand": {},
        "store_entities": len(stored),
        #: `#15701`: WHICH stored parents were used / refused, named rather than
        #: only counted — the receipt a cross-document link is audited from.
        "store_parents_used": [],
        "store_partners_used": [],
        "cross_capture": {},
    }
    #: ⛔ BEFORE ANY READER, AND GUARDED LIKE EVERY OTHER READ HERE. A one-shot
    #: `points`/`events`/`relations` is exhausted by whichever stage touches it first, so
    #: the remaining stages see an EMPTY batch and the receipt reads clean over rows never
    #: examined (`#16005` review, measured). `edus` is deliberately NOT in
    #: :data:`_BATCH_SECTIONS` — this function never walks it (the stamper in
    #: `extractor_v2` owns it, `#15999`), so naming it would claim a read that does not
    #: happen.
    #: ⛔ AND THE CALL IS GUARDED, NOT ONLY THE ITERATION (#16005 review, measured). It sat
    #: outside every `try`, so a section whose iteration RAISED (a generator streaming from
    #: a dead driver) propagated out of a function whose own docstring promises "Never
    #: raises: a dispatch failure must not lose a capture" — the same shape `#14978` review
    #: F5 fixed for the declared-relations loader. A malformed section (`points: 42`) raised
    #: `TypeError` the same way.
    try:
        embed_list = _materialised_sections(embed_list)
    except Exception as exc:  # noqa: BLE001, RUF100 — never block a capture
        warnings.append(
            f"connection dispatch: the batch's sections could not be read "
            f"({type(exc).__name__}: {exc}) — no connection was proposed for "
            "this capture")
        return {"relations": [], "operators": [], "decisions": [], "nand": [],
                "supersede_pairs": [], "stats": stats, "warnings": warnings}
    if declared is None:
        declared = declared_relation_pairs()
    if declared is None:
        warnings.append(
            "connection dispatch: the packs' declared relations could not be "
            "read, so no connection was proposed — a dispatch must not invent "
            "the vocabulary it is constrained by")
        return {"relations": [], "operators": [], "decisions": [], "nand": [],
                "supersede_pairs": [], "stats": stats, "warnings": warnings}
    try:
        entities = batch_entities(embed_list)
    except Exception as exc:  # noqa: BLE001, RUF100 — never block a capture
        warnings.append(
            f"connection dispatch: the batch's entity rows could not be read "
            f"({type(exc).__name__}: {exc}) — no connection was proposed for "
            "this capture")
        return {"relations": [], "operators": [], "decisions": [], "nand": [],
                "supersede_pairs": [], "stats": stats, "warnings": warnings}
    stats["entities"] = len(entities)
    if not entities:
        return {"relations": [], "operators": [], "decisions": [], "nand": [],
                "supersede_pairs": [], "stats": stats, "warnings": warnings}
    per_family: dict[str, int] = {}
    decisions: list[Connection] = []

    dotted_entity_names = tuple(
        str(e.get("name"))
        for e in entities
        if isinstance(e, Mapping) and e.get("name") and "." in str(e.get("name"))
    )
    prepared_turns = _prepare_source_turns(source_turns, protected_names=dotted_entity_names)
    source_sent_keys = (
        _build_source_sentence_index(source_turns, _prepared_turns=prepared_turns)
        if source_turns is not None
        else None
    )
    anchor_turn_cache: dict[str, frozenset[int]] = {}
    for family, fn in (
        (FAMILY_PART_OF, lambda: _dispatch_part_of(
            embed_list, entities, containment_declarations(declared),
            decider=decider, escalate=bounded_escalate, stats=stats,
            store_entities=stored, source_turns=source_turns,
            confirm=bounded_confirm,
            _prepared_turns=prepared_turns,
            _source_sent_keys=source_sent_keys,
            _anchor_turn_cache=anchor_turn_cache)),
        (FAMILY_DECLARED, lambda: _dispatch_declared(
            embed_list, entities, declared, decider=decider,
            escalate=bounded_escalate, stats=stats,
            store_entities=stored, source_turns=source_turns,
            confirm=bounded_confirm,
            _prepared_turns=prepared_turns,
            _source_sent_keys=source_sent_keys,
            _anchor_turn_cache=anchor_turn_cache)),
        (FAMILY_IMPL, lambda: _dispatch_impl(
            embed_list, entities, decider=decider, escalate=bounded_escalate,
            stats=stats)),
        (FAMILY_MITIGATION, lambda: _dispatch_mitigation(
            embed_list, entities, decider=decider, escalate=bounded_escalate,
            stats=stats)),
    ):
        before_held = stats["held"]
        try:
            found = fn()
        except Exception as exc:  # noqa: BLE001, RUF100 — never block a capture
            warnings.append(
                f"connection dispatch: {family} search failed "
                f"({type(exc).__name__}: {exc}) — that family contributed no "
                "connection to this capture")
            continue
        per_family[family] = len(found)
        decisions.extend(found)
        stats["bands"][family]["held"] += stats["held"] - before_held

    # ⛔ The NAND stage is guarded like every family: it runs on the same batch
    # rows a malformed capture can mistype (`about_entities` as a scalar), and an
    # unguarded raise here discarded the four families' already-computed
    # connections — the outer handler in `extract_session_v2` then reported "no
    # type-dispatched connection was proposed" over work that had been done.
    # ── the business rules this deployment declares (#14924) ───────────────
    # ⛔ `None` is NOT "no constraints". A catalog that could not be read means the
    # arithmetic leg is missing an input it is entitled to, and the receipt says so
    # rather than reporting a clean run over a rule set nobody looked up.
    try:
        from .declared_constraints import declared_constraints as _declared_rules
    except Exception:
        _declared_rules = None  # type: ignore[assignment]
    # ⛔ THE CALL IS GUARDED, NOT ONLY THE IMPORT (#14978 review F5). It sat outside
    # every try, so a raise inside the loader propagated to the caller — and this
    # function's docstring promises the opposite ("never raises: a dispatch failure
    # must not lose a capture"). One pack typo therefore lost the dispatch for every
    # capture. A failure here is the documented `None`: the catalog could not be read.
    constraints = None
    # ⛔ ONE FAILURE IS ONE WARNING (#14978 review round 21, finding 2). The `except`
    # arm appended the SPECIFIC message and the `if constraints is None:` fallback then
    # appended the GENERIC one as well, because `constraints` was still `None` — so a
    # receipt carried two lines for one event and the second contradicted the first's
    # detail. The generic line is now the `else` of the same decision, not a second
    # reader of the same variable.
    if _declared_rules is None:
        warnings.append(
            "connection dispatch: the packs' declared business constraints could "
            "not be read — the arithmetic leg ran with the implicit share rule "
            "only, and any pack-declared sum/exclusivity rule was NOT checked")
    else:
        try:
            constraints = _declared_rules()
        except Exception as exc:  # noqa: BLE001, RUF100 — never block a capture
            warnings.append(
                "connection dispatch: the packs' declared business constraints "
                f"could not be read ({type(exc).__name__}: {exc}) — the arithmetic "
                "leg ran with the implicit share rule only, and any pack-declared "
                "sum/exclusivity rule was NOT checked")
        else:
            if constraints is None:
                warnings.append(
                    "connection dispatch: the packs' declared business constraints could "
                    "not be read — the arithmetic leg ran with the implicit share rule "
                    "only, and any pack-declared sum/exclusivity rule was NOT checked")
    _cross_report: dict = {}
    try:
        scopes = nand_candidates(
            embed_list, entities, constraints=constraints,
            priors=priors, report=_cross_report)
        _unresolved_prior = int(_cross_report.get("prior_rows_unresolved") or 0)
        if _unresolved_prior:
            warnings.append(
                "connection dispatch: "
                f"{_unresolved_prior} prior row(s) carried no resolved id — "
                "skipped as cross-capture candidates (#15628)")
        nand_verdicts, nand_stats = triage_pairs(
            scopes, decider=decider, escalate=bounded_escalate,
            constraints=constraints,
            confirm=bounded_confirm,
            stage1=stage1,
            #: THE STAMPED BATCH'S OWN EVIDENCE FIRST (`_multi_source`, written by
            #: `extractor_v2.stamp_batch_source_identity`), then the item rows: when every
            #: item is AMBIGUOUS, the turns still named several sources and no item carries
            #: one, so the rows alone cannot answer this. Derived from the WHOLE batch and
            #: not from `scopes`, because `nand_candidates` drops already-seen assertions
            #: and could lose the second source (#16005 review).
            multi_source=(bool(embed_list.get("_multi_source"))
                          or _names_more_than_one_source(
                              [*(embed_list.get("points") or ()),
                               *(embed_list.get("events") or ())])))
    except Exception as exc:  # noqa: BLE001, RUF100 — never block a capture
        warnings.append(
            f"connection dispatch: nand search failed ({type(exc).__name__}: "
            f"{exc}) — that family contributed no connection to this capture")
        nand_verdicts, nand_stats = [], {}
    stats["nand"] = nand_stats
    stats["cross_capture"] = {
        **_cross_report,
        "verdicts": sum(
            1 for _v in nand_verdicts if isinstance(_v, Mapping)
            and _v.get("cross_capture")),
        "written": sum(
            1 for _v in nand_verdicts if isinstance(_v, Mapping)
            and _v.get("cross_capture") and writes_nand(_v)),
    }
    stats["cost_usd"] += float(nand_stats.get("cost_usd") or 0.0)

    relations: list[dict] = []
    operators: list[dict] = []
    #: `#15701`: per-RUNG outcomes, one tally for the whole dispatch. ``bands`` is
    #: per FAMILY (which type needs the model); this is per RUNG (which rung answered
    #: anything) — the receipt line a reader needs to tell a band-only capture from an
    #: escalate-armed one without reconstructing it from five family rows.
    rungs: dict[str, int] = {}
    for conn in decisions:
        if conn.family == FAMILY_NAND:
            continue
        rungs[conn.rung] = rungs.get(conn.rung, 0) + 1
        if conn.band == "held" or not conn.predicate:
            stats["bands"][conn.family]["held"] += 0
            continue
        # ⛔ WHICH RUNG ANSWERED IS THE FACT, NOT ``conn.band`` (#15701). Every
        # answered `part_of`/`declared` decision carries ``band == "choice"`` no
        # matter who answered it, so counting `conn.band` put EVERY model-answered
        # connection in ``choice`` and left ``escalated`` at 0 — the receipt said
        # "the closed choice decided it" for a capture where no decider was armed
        # and the chat model answered. Measured shape: `choice: 0, escalated: 0`
        # with a non-zero `held` across a real capture's receipts (#15701's own
        # finding). The rung is now the discriminator, and `band` stays the band.
        if conn.rung == "escalated":
            stats["bands"][conn.family]["escalated"] += 1
        elif conn.rung == "jev":
            stats["bands"][conn.family]["choice"] += 1
        else:
            stats["bands"][conn.family][conn.band] = (
                stats["bands"][conn.family].get(conn.band, 0) + 1)
        if conn.family == FAMILY_IMPL:
            operators.append({"src": conn.src, "dst": conn.dst,
                              "op_type": "IMPL"})
        elif conn.family == FAMILY_MITIGATION:
            # ⛔ The ROW carries only the fields the writer's contract declares
            # (``src``/``dst``/``op_type``/``target_edge``/``strength``). The
            # band, the attacked endpoint pair and the reason's text ride the
            # DECISION record, not the write shape — an invented field here is a
            # value no consumer reads sitting in a payload other lanes audit.
            operators.append({
                "src": conn.src, "dst": conn.dst, "op_type": "MITIGATES",
                "target_edge": conn.extra.get("target_edge"),
                "strength": conn.extra.get("strength"),
            })
        else:
            relations.append(conn.as_relation())
    # NAND lands as the operator the NLI triage chose — the SAME shape S5 emits.
    supersede_pairs: list[dict] = []
    for verdict in nand_verdicts:
        if verdict.get("verdict") == NLI_SUPERSEDE:
            # ⛔ A SUPERSESSION IS NOT A NAND: it rides the `supersessions` channel
            # (CORRECTS), so the older claim keeps its own belief and stops being the
            # CURRENT value. Content, not ids — the ids do not exist until the capture
            # writes the points, and the caller resolves them there.
            _sup_pair = {
                "superseded_content": str(verdict.get("a") or ""),
                "supersedes_by_content": str(verdict.get("b") or ""),
                "reason": str(verdict.get("evidence") or "")}
            if verdict.get("cross_capture") and verdict.get("prior_id"):
                _sup_pair["superseded_prior_id"] = str(verdict["prior_id"])
            supersede_pairs.append(_sup_pair)
            stats["bands"][FAMILY_NAND]["supersede"] = (
                stats["bands"][FAMILY_NAND].get("supersede", 0) + 1)
            continue
        # ⛔ ONE gate, and it is the shared one: a verdict that may not write is
        # skipped here, so this loop and the triage cannot disagree about what `held`
        # means. ⛔ AND THE OTHER ARM IS VETOED RATHER THAN TRUSTED (#14978 review
        # round 7, finding 4; `#14983`): the extraction writer
        # (`tortoise/extractor_v2.py`) writes `op_type: "NAND"` of its own, so it
        # applies :func:`veto_held_operators` over its batch's operator rows before
        # emitting them. This loop needs no veto of its own — it only ever emits
        # verdicts `writes_nand` accepted, and `held_pairs` excludes exactly those.
        if not writes_nand(verdict):
            continue
        # ⛔ A NAND row is ``{src, dst, op_type}`` — the mechanism's own shape.
        # The triage's evidence (rung, cosine, the competing answers) rides the
        # ``nand`` record, which is where a reader looks for it; putting it on
        # the operator row would be a field no writer consumes.
        if verdict.get("cross_capture") and verdict.get("prior_id"):
            # #15628: the prior side is A (older) and the new assertion is B in the
            # scope, so orient the NAND new -> prior and wire the PRIOR BY ITS
            # RESOLVED ID (never by content, which could be ambiguous or drift).
            _row = {"src": str(verdict.get("b")),
                    "dst": str(verdict["prior_id"]),
                    "op_type": "NAND"}
        else:
            _row = {"src": str(verdict.get("a")),
                    "dst": str(verdict.get("b")),
                    "op_type": "NAND"}
        # ⛔ A constraint-derived NAND NAMES ITS CONSTRAINT, and the operator's label is
        # the only graph-visible slot for it (the audit's class (d) is defined as
        # recording WHICH constraint). ⚠️ One LOSS, stated with its cause: the write
        # path's idempotency probe keys on `(op_type, src, dst)` and is LABEL-BLIND
        # (`tortoise/commit_ops.py`), so a second, DIFFERENT constraint over the same pair
        # adds no second operator — the FIRST named constraint is the only one recorded,
        # and class (d) UNDER-REPORTS on that shape (it cannot say a second rule
        # independently proved the same incompatibility). Carrying more than one would need
        # a slot the graph does not have, which is a design change, not a comment.
        # ⛔ It is NOT a consequence of ONTOLOGY §8, and citing §8 here was an over-reach
        # (#15108 review, P3): §8 closes the MECHANISM set — one mechanism per pair — and a
        # second NAND is the SAME mechanism, so §8 never reaches how many rules stand
        # behind one attack. The door's closure refusal fires only across a DIFFERENT
        # mechanism (`sdk.py`'s `_mechanism_pair_conflicts`), and the (op_type, src, dst)
        # probe — not §8 — is what drops the second id here. (An earlier version of this
        # comment also listed an `undeclared_relation` warning per write as a second cost;
        # `is_constraint_provenance_label` removed it, so that cost is deleted.)
        _constraint = (verdict.get("constraint") or {}).get("constraint")
        if _constraint:
            _row["label"] = f"constraint:{_constraint}"[:200]
        operators.append(_row)
        # ⛔ ONE COUNT PER DECISION (`#15701`). A pair the model answered carries
        # ``band == "choice"``, but the RUNG is what the ladder's row counts — and
        # the rung fold below already sums every decided pair from the triage's own
        # tally (the written ones AND the ones it decided then held). Counting the
        # band here as well put one NAND decision on the receipt twice.
        _band = verdict.get("band") or "scope"
        if not (_band == "choice"
                and str(verdict.get("rung") or "") in (
                    "jev", "escalated", "stage2")):
            stats["bands"][FAMILY_NAND][_band] = (
                stats["bands"][FAMILY_NAND].get(_band, 0) + 1)
    for key in ("held",):
        stats["bands"][FAMILY_NAND][key] = nand_stats.get(key, 0)
    # ⛔ `#15701`: the NAND family's rung counts were accumulated by the TRIAGE into
    # `nand_stats` (`jev` / `escalated`) and never folded into the per-family row, so
    # a capture whose only model-answered decision was a contradiction still reported
    # `nand: {choice: 0, escalated: 0}`. Folded here, and added to the global rung
    # tally, so both readers agree.
    for _from, _to in (("jev", "choice"), ("escalated", "escalated"),
                       ("stage2", "stage2")):
        _n = int(nand_stats.get(_from) or 0)
        if _n:
            stats["bands"][FAMILY_NAND][_to] = (
                stats["bands"][FAMILY_NAND].get(_to, 0) + _n)
            rungs[_from] = rungs.get(_from, 0) + _n
    # ⛔ `identity` and `constraint` are RUNGS the triage owns, and `bands["nand"]`
    # counts the band the writer loop saw — so a capture whose only NAND decision
    # was an exact-identity fold read `bands.nand.identity: 1` beside `rungs: {}`.
    # Both tallies describe ONE decision set and must reconcile.
    for _det in ("identity", "constraint"):
        if nand_stats.get(_det):
            rungs[_det] = rungs.get(_det, 0) + int(nand_stats[_det])
    if nand_stats.get("stage1_auto_pass"):
        rungs["stage1"] = rungs.get("stage1", 0) + int(
            nand_stats["stage1_auto_pass"])
    if isinstance(nand_stats.get("stage1"), Mapping):
        stats["stage1"] = dict(nand_stats["stage1"])
    for _key in ("stage1_auto_pass", "stage1_proposed", "stage1_escalated",
                 "stage2", "stage2_confirmed"):
        if _key in nand_stats:
            stats[_key] = int(nand_stats.get(_key) or 0)
    if nand_stats.get("held"):
        rungs["held"] = rungs.get("held", 0) + int(nand_stats["held"])
    stats["rungs"] = rungs
    # ⛔ `#15635`: the `jev` rung's calls / rounds / charge, summed over every family
    # (accepted AND held), plus the escalation ceiling's outcome. Both used to exist
    # only inside individual decision records, so nothing downstream could price the
    # ladder — the session LLM roll-up reads these two keys.
    #
    # ⛔ THE NAND FAMILY'S CHARGE IS COUNTED ONCE. `triage_pairs` already reported it
    # in `nand_stats["cost_usd"]` (folded into `stats["cost_usd"]` above), so its
    # verdicts contribute their CALLS and ROUNDS here but NOT their charge — summing
    # both would price the contradiction family twice on one receipt. The combined
    # figure is reported beside them, labelled, rather than silently added.
    jev = _jev_totals([conn.as_record() for conn in decisions])
    _nand_jev = _jev_totals(nand_verdicts)
    # Captured BEFORE the accumulation below, when these still describe this side only.
    _own_calls = int(jev.get("calls") or 0)
    _own_tokened = bool(jev.get("input_tokens") or jev.get("output_tokens"))
    _nand_tokened = bool(_nand_jev.get("input_tokens") or _nand_jev.get("output_tokens"))
    for _key in ("calls", "rounds", "calls_without_cost", "attempted",
                 "input_tokens", "output_tokens", "prompt_cache_hit_tokens"):
        jev[_key] += _nand_jev[_key]
    if _nand_jev.get("cost_reported"):
        jev["cost_reported"] = True
    # ⛔ ONE ROUTE, OR NONE (`#15954` review). The two families may have been served
    # by different routes, and the roll-up prices every token of the merged rung at
    # the single route it is handed — so a disagreement names NEITHER (→ `unknown`,
    # the honest unpriced floor). The NAND side's route is adopted only when this side
    # contributed no calls of its own (otherwise a `None` here already means MIXED),
    # and a side that spent TOKENS without naming a route withdraws its own route from
    # the merge — its tokens would otherwise be invoiced at the other side's rates.
    for _meta in ("provider", "model"):
        _mine, _nand = jev.get(_meta), _nand_jev.get(_meta)
        if _mine and _nand and _mine != _nand:
            jev[_meta] = None
        elif not _mine and _nand and not _own_calls and not _own_tokened:
            jev[_meta] = _nand
        elif (_mine and not _nand and _nand_tokened) or (
                _nand and not _mine and _own_tokened):
            jev[_meta] = None
    jev["cost_usd_incl_nand"] = round(
        float(jev["cost_usd"]) + float(_nand_jev["cost_usd"]), 6)
    stats["jev"] = jev
    stats["cost_usd"] += float(jev["cost_usd"] or 0.0)
    _budget_exhausted = bool(escalate_budget.get("exhausted"))
    if not _budget_exhausted:
        for _rec in [c.as_record() for c in decisions] + list(nand_verdicts):
            _choice = _rec.get("choice") if isinstance(_rec, Mapping) else None
            if (_rec.get("budget_exhausted") if isinstance(_rec, Mapping) else False) or (
                    isinstance(_choice, Mapping)
                    and _choice.get("budget_exhausted")):
                _budget_exhausted = True
                break
    stats["escalate"] = {
        "ceiling": {
            "attempts": int(escalate_budget.get("model_calls") or 0),
            "slot_invocations": int(escalate_budget.get("calls") or 0),
            "cap": None,
            "enforced_by": "DocumentBudget+per-call HTTP timeout (#16069)",
            "exhausted": _budget_exhausted,
        },
    }
    stats["escalate_budget_exhausted"] = _budget_exhausted
    stats["families"] = per_family
    return {
        "relations": relations,
        "operators": operators,
        "decisions": [c.as_record() for c in decisions],
        "nand": nand_verdicts,
        "supersede_pairs": supersede_pairs,
        "stats": stats,
        "warnings": warnings,
    }
