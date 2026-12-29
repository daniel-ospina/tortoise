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
   from the public :func:`stated_opposition` door, never from triage — a token set
   cannot tell *"a different statement"* from *"a competing one"*, and the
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
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from enum import Enum, auto
from functools import cache
from itertools import pairwise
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


#: Store-partner matching keeps case and every Unicode name token. A cue
#: tokenizer would discard the distinguishing digit in "Tier 1" or truncate
#: "Café" to "Caf". The same spans are used for selection and verification.
_CASED_TOKEN_RE = re.compile(r"[^\W_]+(?:['\-][^\W_]+)*", re.UNICODE)


def _fold_apostrophes(raw: str) -> str:
    """Typographic apostrophes to ASCII — a 1:1 map, so offsets survive."""
    if not raw.isascii() and _APOSTROPHE_RE.search(raw):
        return raw.translate(_APOSTROPHES)
    return raw


def _cased_token_spans(text: object) -> list[tuple[str, int, int]]:
    """The cased tokens with their source offsets.

    ⛔ Typographic apostrophes fold to ASCII first, as on every other token path here —
    otherwise `Acme’s Suite` and `Acme's Suite` are different token streams and the
    cross-document link silently never proposes (`#15701`). The fold is a 1:1
    character map, so the offsets stay source offsets.
    """
    s = _fold_apostrophes(str(text or ""))
    return [(m.group(0), m.start(), m.end()) for m in _CASED_TOKEN_RE.finditer(s)]


def _cased_tokens(text: object) -> list[str]:
    """Punctuation-dropping, function-word-keeping, CASE-KEEPING tokens."""
    s = _normalise_token_text(str(text or ""))
    if not s.isascii() and _APOSTROPHE_RE.search(s):
        s = s.translate(_APOSTROPHES)
    return _CASED_TOKEN_RE.findall(s)


def _sentence_tokens(text: object) -> list[list[str]]:
    """The text's tokens, ONE LIST PER SENTENCE — the unit a capital proves anything in."""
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
    """Does ONE item's token list NAME this entity? — the cross-document mention test."""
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


def _terminators_between(text: str, left: int, right: int) -> frozenset[str]:
    """The sentence terminators in ``text[left:right]`` (the gap between two tokens)."""
    return frozenset(ch for ch in text[left:right] if ch in _SENTENCE_TERMINATORS)


def _run_gaps_are_the_names(source: str,
                            run: Sequence[tuple[str, int, int]],
                            name: str,
                            name_toks: Sequence[tuple[str, int, int]]) -> bool:
    """A matched run may not carry a sentence terminator the NAME itself does not carry.

    ⛔ This is what stops a name being assembled across a real sentence boundary
    that `_split_sentences` keeps together for its abbreviation/initialism
    protection: "We benchmarked Acme Corp. Beta shipped …" names `Corp Beta` only if
    the gap holds a dot the name does not (`#15701`). `H.B. Fuller` keeps its own
    dots, so its run still matches; `Acme, Inc.` vs `Acme Inc` has no terminator on
    either side, so a punctuation difference outside the terminators stays allowed.
    """
    for i in range(len(run) - 1):
        got = _terminators_between(source, run[i][2], run[i + 1][1])
        if not got:
            continue
        allowed = _terminators_between(name, name_toks[i][2], name_toks[i + 1][1])
        if not got <= allowed:
            return False
    return True


def _endpoint_spans_by_tokens(
    unit: str, name: str, tokens: Sequence[tuple[str, int, int]] | None = None,
) -> list[tuple[int, int]]:
    """Case-exact stored mentions in original source coordinates, shared with confirmation.

    A sentence-initial capital alone cannot establish a one-word name. Multi-token
    names may span only the terminators present in the name itself (H.B. Fuller).
    """
    wanted = _cased_token_spans(name)
    if not wanted:
        return []
    if tokens is None:
        tokens = _cased_token_spans(unit)
    size = len(wanted)
    spans = []
    for start in range(1 if size == 1 else 0, len(tokens) - size + 1):
        if tokens[start][0] != wanted[0][0]:
            continue
        run = tokens[start:start + size]
        if any(token[0] != target[0] for token, target in zip(run, wanted, strict=True)):
            continue
        if size == 1 and _terminators_between(unit, tokens[start - 1][2], run[0][1]):
            continue
        if _run_gaps_are_the_names(unit, run, name, wanted):
            spans.append((run[0][1], run[-1][2]))
    return spans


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
#: `emitted` is what stops an edge the narrative already stated being re-proposed. ⛔
#: `entities` IS here: the shared assessment reads it from BOTH the containment proofs
#: and the declared/scoped passage, so a one-shot dropped the second edge silently
#: (measured: two edges as a list, one as a generator, no warning).
_BATCH_SECTIONS = ("entities", "points", "events", "relations")


def _materialised_sections(embed_list: Mapping) -> Mapping:
    """Materialize each repeatedly read batch section once (#16005).

    Later families, multi-source detection and NAND must see the same rows.
    A custom iterable can share an iterator without implementing __next__,
    so preserve known repeatable containers and copy everything else into
    lists. Make a shallow copy only if needed to leave the caller untouched.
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
    """Number points then events in one shared space (#14910).

    Restarting indices at zero would fabricate shared evidence in parent
    ranking, reuse and declared relations. Keep _item_at on this same layout.
    """
    rows: list[tuple[int, Mapping]] = []
    base = 0
    for section in ("points", "events"):
        items = [item for item in (embed_list.get(section) or ())
                 if isinstance(item, Mapping)]
        rows.extend((base + i, item) for i, item in enumerate(items))
        base += len(items)
    return rows


def _normalize_sentence_key(text: object) -> str:
    """Canonical comparison key for exact sentence-level source grounding."""
    return " ".join(_normalize_width_and_fold(text).split()).strip(" .!?;:\"'")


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
    return _build_source_sentence_index(
        source_turns, _prepared_turns=_prepare_source_turns(source_turns))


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
        if full_key and full_key + ("?" if _is_question_text(collapsed) else "") in sent_index:
            return collapsed
        sent_keys = [
            key + ("?" if _is_question_text(delim) else "")
            for chunk, delim in _split_sentences(collapsed, initialism_boundaries=True)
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
    """Normalize stored parents from a sequence or folded-name mapping (#15701).

    Preserve graph ID, summary and source alongside batch entity fields. Skip
    malformed rows and unresolvable endpoints without dropping the capture.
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
    """Return (answer, rung, stats) for one ambiguous closed decision (#14398).

    Preserve the offered no-write label (NONE or NLI neutral). Parent and declared
    writes, contradictions and replacements need confirmation, including NEWER
    direction checks (#14198, #15834, #15835). Unmarked deciders require an
    independent confirmer. Legacy escalation callables are trusted unless they
    explicitly disable write confirmation (#16103). Hold on missing or failed
    confirmation. IMPL can use a longer escalation rendering without confirmation.
    """
    if len(offered) < 2:
        return None, "unasked", {}
    if decider is None and escalate is None:
        return None, "held", {}
    from .batch_normalise import closed_choice
    from .llm_choice import is_nli_question, requires_confirmation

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
            if (requires_confirmation(item_id, offered, answer)
                    and not getattr(decider, "confirms_on_write", False)):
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
                    return None, "held", {
                        **stats,
                        "unconfirmed_write_held": True,
                        "proposed_unconfirmed": answer,
                    }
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
                if confirmed in offered and not meta.get("budget_exhausted"):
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
        if answer in offered and not stats.get("budget_exhausted"):
            # ⛔ A slot that EXPLICITLY declares it does not confirm
            # (`as_escalate(confirm_on_write=False)`) is held, not trusted (#15834).
            # TRI-STATE on purpose: only a literal `False` holds. A callable with no
            # marker at all is the documented caller contract (see the rung docstring)
            # and a `True` slot already ran Stage 2 inside `ask` — holding either here
            # would either break a hand-rolled rung or double-confirm a real one.
            if (requires_confirmation(item_id, offered, answer)
                    and getattr(escalate, "confirms_on_write", None) is False):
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
    if confirmed in offered and not stats_d.get("budget_exhausted"):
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
    from .llm_choice import requires_confirmation

    offered = list(question.get("offered") or ())
    meta_d = dict(meta) if isinstance(meta, Mapping) else {}
    stats_d = {**(base_stats or {}), **meta_d}
    item_id = str(question.get("item_id") or "")
    if answer in offered and not stats_d.get("budget_exhausted"):
        if (requires_confirmation(item_id, offered, answer)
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
    """The ladder over NLI and source-backed relation questions (#16069).

    Batch-capable slots (``llm_choice.as_escalate`` / ``as_confirm``) verify 5–15
    pairs per structured call; every other callable keeps the deterministic
    single-pair path. Returns ``[(answer, rung, stats)]`` aligned to ``questions``.
    """
    if not questions:
        return []
    if (decider is None and escalate is None
            and not any(q.get("staged_proposal") is not None for q in questions)):
        return [(None, "held", {}) for _ in questions]
    from .batch_normalise import closed_choice
    from .llm_choice import (
        BATCH_VERIFY_MIN,
        is_nli_question,
        requires_confirmation,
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
        is_nli = is_nli_question(offered, item_id)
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
                    or not requires_confirmation(item_id, offered, staged)):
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
                if (requires_confirmation(item_id, offered, answer)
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
    """Rank distinct parents admitted by the part's declared containment rows.

    In-document candidates rank by shared items, then name. Cross-sentence
    claims may lack a shared item, but peer-default bundles require one.
    Only a document with no eligible parent can use stored candidates
    (#15701). These rank by lexical overlap with the part's claims, carry
    their store IDs and always require a closed choice with a NONE option.
    """
    out: list[dict] = []
    part_items = set(part.get("items") or ())
    seen_parents: set[str] = set()
    for decl in declarations:
        if not _pair_matches(decl.container_kind, part.get("kind"), decl):
            continue
        peer_default = _is_peer_default_pair(
            decl.container_kind, decl.part_kind)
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
    if not out:
        # Stored parents have zero shared items. Preserve lexical rank through menu truncation.
        return _store_container_candidates(part, declarations, store_entities, claim_tokens=claim_tokens)
    out.sort(key=lambda c: (-int(c["shared_items"]), str(c["name"]).casefold()))
    return out


def _store_container_candidates(
    part: Mapping,
    declarations: Sequence[ContainmentDeclaration],
    stored: Sequence[Mapping] | None,
    *,
    claim_tokens: frozenset[str] | None = None,
) -> list[dict]:
    """Rank declaration-compatible stored parents by claim overlap with name and summary.

    Name breaks ties. Only the closed choice can select a parent.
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
_OMISSION_VERBS = frozenset({"omit", "omits", "omitted", "omitting"})

#: Tiny closed stop-word set for the deterministic fast-path ONLY: any sentence
#: containing one of these tokens abstains to the 2-stage semantic model rather
#: than attempting brittle clause parsing.
_FAST_STOP_WORDS: frozenset[str] = frozenset({
    "not", "no", "never", "cannot", "without", "neither", "nor", "if", "unless", "only", "may", "might", "could",
    "would", "should", "maybe", "perhaps", "probably", "usually", "except", "unlike", "instead", "rather",
    "separate", "separately", "optional", "error", "wrong", "false", "untrue", "incorrect", "unrelated", "denied",
    "refuted", "refute", "refutes", "withdrawn", "retracted", "deny", "denies", "dispute", "disputes", "disputed",
    "reject", "rejects", "rejected", "retract", "withdrew", "withdraw", "withdraws", "exclusive", "exclusively",
    "solely", "zero", "forbid", "forbids", "forbidden", "prohibit", "prohibits", "prohibited", "restrict",
    "restricts", "restricted", "formerly", "former", "left", "planned", "roadmap", "add-on", "addon", "exclude",
    "excludes", "excluded", "excluding", "lacks", "lack", "missing", "removed", "deprecated", "discontinued",
    "unavailable", "unsupported", "absent", "canceled", "cancelled", "disabled", "deleted", "dropped", "retired",
    "mistake", "rumor", "allegedly",
}) | _OMISSION_VERBS
_POSSESSIVE_NON_PRESENT_AUX: frozenset[str] = frozenset({"was", "were", "had", "been", "will", "shall"})
_q_chars: set[str] = set("?\uff1f\u061f\u00bf\u2047\u2048\u2049\ufe56\u203d\u2e2e\u037e\u2753\u2754\u2e18\U00011143")
for _cp in range(0x0020, 0x20000):
    _ch = chr(_cp)
    _cat = unicodedata.category(_ch)
    if _cat[0] in ("P", "S"):
        _name = unicodedata.name(_ch, "")
        if "QUESTION" in _name or "INTERROBANG" in _name:
            _q_chars.add(_ch)
_QUESTION_CHARS: frozenset[str] = frozenset(_q_chars)
_SENT_STRIP_CHARS: str = " .!;:\"'?\u3002\uff01\uff1b\uff1a\uff1f" + "".join(sorted(_QUESTION_CHARS))


def _is_question_text(text: object) -> bool:
    return not _QUESTION_CHARS.isdisjoint(str(text or ""))

_STRICT_CONTAINMENT_VERBS: frozenset[str] = frozenset({
    "contains", "contain", "includes", "include", "comprises", "comprise", "haspart", "partofsprint", "bundles",
    "bundle", "embeds", "embed",
})

_CROSS_KIND_DELIVERY_CUES = frozenset({"ships", "ship", "delivers", "deliver", "provides", "provide", "offers", "offer"})

_FAST_VERB_CUES: frozenset[str] = _STRICT_CONTAINMENT_VERBS | _CROSS_KIND_DELIVERY_CUES

_FAST_PREP_SINGLE: frozenset[str] = frozenset({"inside", "within", "partof"})

_FAST_PREP_PAIR: frozenset[tuple[str, str]] = frozenset({
    ("contained", "in"), ("included", "in"), ("part", "of"), ("belongs", "to"),
    ("belong", "to"), ("member", "of"), ("submodule", "of"), ("consists", "of"),
    ("consist", "of"), ("composed", "of"), ("decomposes", "into"), ("decompose", "into"),
})

_GENERIC_PART_NOUNS: frozenset[str] = frozenset({
    "feature", "features", "module", "modules", "capability", "capabilities", "component", "components",
    "interface", "interfaces", "product", "products", "service", "services", "tool", "tools",
})

_CLAUSE_QUALIFIER_WORDS = frozenset({
    "when", "while", "until", "whenever", "provided", "assuming", "depending", "subject",
    "although", "though", "whereas", "but"})
_ENTITLEMENT_STANDALONE_WORDS = frozenset({"paid", "upgrade", "upgrades", "separately", "addon", "add-on"})
_ENTITLEMENT_COST_VERBS: frozenset[str] = frozenset({"cost", "costs", "charge", "charges"})
_ENTITLEMENT_REQUIRE_VERBS: frozenset[str] = frozenset({"require", "requires", "required", "need", "needs"})
_ENTITLEMENT_OBJECT_NOUNS: frozenset[str] = frozenset({
    "extra", "fee", "fees", "payment", "payments", "pay", "paying", "purchase", "purchasing", "license", "licensed",
    "licenses", "licensing", "subscription", "subscriptions", "contract", "contracts", "plan", "tier",
    "entitlement", "permission", "approval",
})
_ENTITLEMENT_COST_EXTRA_OBJECTS = frozenset({
    "more", "money", "dollar", "dollars", "euro", "euros", "cent", "cents", "credit", "credits"})
_ENTITLEMENT_OBJ_BOUNDARIES: frozenset[str] = frozenset({
    "for", "to", "in", "on", "from", "by", "at", "with", "before", "after", "when", "while", "if", "unless",
    "although", "though", "whereas", "because", "and", "but", "or", "so", "that", "which", "who",
})


def _has_entitlement_restriction(toks: Sequence[str] | AbstractSet[str], raw_text: str = "") -> bool:
    seq = _raw_token_seq(raw_text) if raw_text and not isinstance(toks, Sequence) else list(toks)
    if not _ENTITLEMENT_STANDALONE_WORDS.isdisjoint(seq):
        return True
    cost_objs = _ENTITLEMENT_OBJECT_NOUNS | _ENTITLEMENT_COST_EXTRA_OBJECTS
    for idx, tok in enumerate(seq):
        if tok in _ENTITLEMENT_COST_VERBS:
            for nxt in seq[idx + 1:idx + 5]:
                if nxt in _ENTITLEMENT_OBJ_BOUNDARIES:
                    break
                if nxt in cost_objs or any(c.isdigit() for c in nxt):
                    return True
        elif tok in _ENTITLEMENT_REQUIRE_VERBS:
            for nxt in seq[idx + 1:idx + 6]:
                if nxt in _ENTITLEMENT_OBJ_BOUNDARIES:
                    break
                if nxt in _ENTITLEMENT_OBJECT_NOUNS:
                    return True
            if tok == "required":
                for prev in reversed(seq[max(0, idx - 4):idx]):
                    if prev in _PASSIVE_AUX:
                        continue
                    if prev in _ENTITLEMENT_OBJ_BOUNDARIES:
                        break
                    if prev in _ENTITLEMENT_OBJECT_NOUNS:
                        return True
    return False


_TRAILING_TENSE_OR_CUE_WORDS: frozenset[str] = (
    frozenset({
        "was", "were", "had", "did", "used", "will", "shall", "would", "could", "might", "should", "may", "included",
        "contained", "part", "member", "belongs", "belong", "has", "have",
    }) | _FAST_VERB_CUES | _CLAUSE_QUALIFIER_WORDS | _ENTITLEMENT_STANDALONE_WORDS
    | frozenset({"extra", "fee", "fees", "license", "licensed", "subscription"})
    | frozenset({"only", "restricted", "restricts", "restrict", "exclusively", "solely", "exclusive"})
)
_REL_CLAUSE_BLOCKED_FIRST: frozenset[str] = frozenset({
    "i", "we", "you", "they", "he", "she", "it", "this", "that", "there", "is", "are", "was", "were", "be",
    "been", "being", "can", "could", "may", "might", "will", "would", "should", "shall", "do", "does", "did",
    "has", "have", "had", "not", "no", "never", "applies", "apply", "exists", "exist", "counts", "count", "holds",
    "hold", "qualifies", "qualify", "depends", "depend", "requires", "require", "needs", "need", "belongs",
    "belong", "ships", "ship", "activates", "activate", "unlocks", "unlock", "becomes", "become",
}) | _FAST_STOP_WORDS
_DELIVERY_CONTAINER_NOUNS: frozenset[str] = frozenset({
    "offering", "offerings", "suite", "platform", "product", "package",
    "bundle", "core", "service", "edition", "tier", "plan", "lineup", "stack",
})
_BENIGN_GENERIC_MODIFIERS: frozenset[str] = frozenset({
    "new", "newest", "latest", "main", "core", "primary", "key",
    "first", "default", "standard", "built-in", "central", "top", "major",
})
_POSSESSIVE_ABSENCE_PREDS: frozenset[str] = frozenset({
    "gone", "dead", "lost", "cut", "sold", "frozen", "broken", "off",
    "void", "fake", "stale", "obsolete", "defunct", "over", "done", "out",
})
_EXCLUSIVITY_WORDS: frozenset[str] = frozenset({"only", "restricted", "restricts", "restrict", "exclusively", "solely"})
_NEG_EXCLUSION_VERBS: frozenset[str] = frozenset({
    "exclude", "excludes", "excluded", "forbid", "forbids", "prohibit", "prohibits", "lack", "lacks", "omit",
    "omits", "drop", "drops", "dropped", "remove", "removed",
})
_REUSE_UNSAFE_TRAILING_WORDS: frozenset[str] = (
    frozenset({"was", "were", "had", "did", "used", "will", "shall", "would", "could", "might", "should", "may"})
    | _ENTITLEMENT_STANDALONE_WORDS
    | frozenset({"extra", "fee", "fees", "license", "licensed", "subscription"})
)
_COORD_BLOCKED_TOKENS: frozenset[str] = frozenset({
    "to", "of", "for", "about", "from", "with", "by", "in", "on", "into", "over", "at", "between", "under",
    "through", "as", "has", "have"}) | _FAST_STOP_WORDS | _FAST_VERB_CUES | _CLAUSE_QUALIFIER_WORDS
CONTAINMENT_ANAPHORA: frozenset[str] = frozenset({"it", "itself", "its"})
_CAND_PART_ANAPHORA: frozenset[str] = frozenset({"it", "that", "this", "them"})
_PART_REF_ANAPHORA: frozenset[str] = CONTAINMENT_ANAPHORA | _CAND_PART_ANAPHORA
_FOLLOWUP_MODAL_HEDGES = frozenset({"may", "might", "could", "would", "should", "maybe", "perhaps", "probably", "usually"})
_FOLLOWUP_RETRACTION_WORDS: frozenset[str] = frozenset({
    "mistake", "error", "wrong", "false", "untrue", "incorrect", "denied", "refuted", "refute", "refutes",
    "withdrawn", "retracted", "deny", "denies", "disputed", "rejected", "reject", "rejects", "retract", "dispute", "disputes",
})

_FRAMED_QUOTE_RE = re.compile(r'(?:^|[\s(\[])[`"\'\u201c\u2018]|[`"\'\u201d\u2019](?:$|[\s.,;:!?)])')


def _has_quote_char(text: str) -> bool:
    for ch in text:
        if ch in {'"', "＇", "`"}:
            return True
        if not ch.isascii() and ch != "’":
            name = unicodedata.name(ch, "")
            if unicodedata.category(ch) in {"Pi", "Pf"} or "QUOTATION MARK" in name or "CORNER BRACKET" in name:
                return True
    return False


def _has_framed_quote(text: str) -> bool:
    """True when ``text`` frames quoted speech/claims (e.g. ``"X includes Y" was an error``)."""
    return bool(_FRAMED_QUOTE_RE.search(text))


def _contiguous_entity_spans(tokens: Sequence[str], entity_name: object) -> list[tuple[int, int]]:
    """Return ``(start, end)`` token slices where ``entity_name`` appears contiguously."""
    raw_seq = [t.replace("\u2019", "'") for t in _raw_token_seq(entity_name)]
    if not raw_seq:
        return []
    seqs = [raw_seq]
    if len(raw_seq) > 1 and raw_seq[0] == "the":
        seqs.append(raw_seq[1:])
    norm_toks = [t.replace("\u2019", "'") for t in tokens]
    for seq in seqs:
        n = len(seq)
        spans = [(i, i + n) for i in range(len(norm_toks) - n + 1) if norm_toks[i:i + n] == seq]
        if spans:
            return spans
    return []


_HYPHENS = "-\u2010\u2011"
_TEMPORAL_MODS = frozenset({"earlier", "previous", "last", "prior", "above", "preceding", "first"})
_RETRACTION_OPENERS = (
    "scratch that", "ignore that", "ignore this", "ignore it", "forget that", "forget this", "forget it",
    "strike that", "retract that", "cancel that", "belay that",
    "disregard that", "disregard this", "disregard it", "disregard",
)
_RETRACTION_ADVERBS = ("please", "now", "too", "entirely", "completely", "altogether", "immediately")
_TRAILING_ADVERBS = (*_RETRACTION_ADVERBS, "for now", "for the moment", "in full")
_CLAIM_END_SUFFIXES = (*_TRAILING_ADVERBS, "above")
_CLAUSE_COORDS = ("and", "but", "so")
_SPEECH_TOPIC_SUFFIXES = ("about", "regarding", "concerning", *_CLAUSE_COORDS)
_TOPIC_ON_SUFFIXES = (*_SPEECH_TOPIC_SUFFIXES, "on")
_SPEECH_REFS = ("claim", "statement", "sentence", "comment", "remark", "message")
_CLAIM_REFS = (*_SPEECH_REFS, "part", "line", "note", "point")
_OBJECT_RELATIVE = re.compile(r",?\s+(?:which|that)\s+")
_NON_RETRACT_ELLIPTICAL_OPENERS = (
    "only if", "only on", "only in", "only when", "only for", "unless", "except", "nevermind", "never mind",
)
_ELLIPTICAL_CONTINUATION_OPENERS = (*_RETRACTION_OPENERS, *_NON_RETRACT_ELLIPTICAL_OPENERS)
_DISCOURSE_OPENERS: tuple[str, ...] = ("actually", "however", "wait")
_PREFACE_BREAK = re.compile(rf"[,;；—–]|\s+[{_HYPHENS}]{{1,2}}(?:\s+|$)")
_CONTINUATION_OPENERS: tuple[str, ...] = _ELLIPTICAL_CONTINUATION_OPENERS + _DISCOURSE_OPENERS
_BARE_FRAGMENT_PHRASES: frozenset[str] = frozenset({
    "usually", "maybe", "perhaps", "probably", "possibly", "sometimes", "rarely", "no", "nope", "really", "sort of",
    "nevermind", "never mind", "not really", "not anymore", "no longer", "not true", "not included",
    "not supported", "not available", "only if upgraded", "if purchased separately", "if you upgrade",
})
_MULTICLAUSE_COORD_RE = re.compile(r",\s*(?:and|but|while|whereas|although|though)\b", re.IGNORECASE)


def _starts_with_opener(text: str, openers: tuple[str, ...]) -> bool:
    return any(
        text.startswith(op) and (len(text) == len(op)
                                 or (not text[len(op)].isalnum() and text[len(op)] not in _HYPHENS + "/_"))
        for op in openers
    )


def _ends_retraction(tail: str, words: tuple[str, ...], next_openers: tuple[str, ...],
                     follow: tuple[str, ...] = _TRAILING_ADVERBS) -> bool:
    current, allowed = tail, words
    while True:
        word = next((w for w in allowed if current.startswith(w)), None)
        if word is None:
            return False
        rem = current[len(word):]
        if not rem or rem[0] in ".,;:!?)—–(":
            return True
        if rem[0] != " ":
            return False
        nxt = rem[1:]
        if word == "above":
            next_openers = _TOPIC_ON_SUFFIXES
        if nxt[:1] in ".,;:!?)—–(" or _starts_with_opener(nxt, next_openers):
            return True
        current, allowed = nxt, follow


def _retraction_tail(body: str) -> str | None:
    """Return None for a claim retraction, otherwise preserve independent contest clauses."""
    body = " ".join(body.split()).removeprefix("please ")
    for opener in _RETRACTION_OPENERS:
        if not body.startswith(opener):
            continue
        rest = body[len(opener):]
        if not rest:
            return None
        if rest[0].isalnum() or rest[0] in _HYPHENS:
            continue
        tail = rest.strip()
        lead_openers = _CLAUSE_COORDS if opener == "disregard" else _SPEECH_TOPIC_SUFFIXES
        if (not tail or tail[0] in ".,;:!?)—–(" or _starts_with_opener(tail, lead_openers)
                or _ends_retraction(tail, _TRAILING_ADVERBS, lead_openers)):
            return None
        if opener == "disregard":
            if tail.startswith("all of "):
                tail = tail[7:].lstrip()
                if _ends_retraction(tail, ("that", "this", "it", "them"), _TOPIC_ON_SUFFIXES, _CLAIM_END_SUFFIXES):
                    return None
            if (re.match(r"(?:what|everything)\s+(?:i(?:'ve)?|we(?:'ve)?|was)\s+(?:\S+\s+)?"
                         r"(?:said|wrote|written|mentioned|stated|claimed)\b", tail)
                    or _ends_retraction(tail, ("the above", "everything above"), _TOPIC_ON_SUFFIXES)):
                return None
            while tail.partition(" ")[0] in {"my", "the", "our", "your", "its", "their", "these", "those", "all"}:
                tail = tail.partition(" ")[2].lstrip()
        elif _starts_with_opener(tail, ("to",)):
            return None
        temporal = False
        while (mod := tail.partition(" ")[0]) in _TEMPORAL_MODS | {"whole", "entire", "very"}:
            temporal = temporal or mod in _TEMPORAL_MODS
            tail = tail.partition(" ")[2].lstrip()
        # A bare noun without a reference ("disregard claim") need not refer to the prior assertion.
        if opener != "disregard" or tail != rest.strip():
            for ref in _CLAIM_REFS:
                for form in (ref, ref + "s"):
                    if _starts_with_opener(tail, (form,)):
                        suffix = tail[len(form):].lstrip()
                        topic_openers = (
                            _TOPIC_ON_SUFFIXES if temporal
                            else _SPEECH_TOPIC_SUFFIXES if ref in _SPEECH_REFS else _CLAUSE_COORDS
                        )
                        if (not suffix or suffix[0] in ".,;:!?)—–"
                                or _ends_retraction(suffix, _CLAIM_END_SUFFIXES, topic_openers)
                                or (topic_openers is not _CLAUSE_COORDS
                                    and (suffix[0] == "(" or _starts_with_opener(suffix, topic_openers)))):
                            return None
        return f"ignore {_OBJECT_RELATIVE.sub(', it ', rest.strip())}"
    return body


_NUMBER_TOKEN = re.compile(r"(?<![\w.٫])\d+(?:[.٫]\d+)?(?!\w|[.٫]\d)")
_DISMISSIVE_CONCESSIVES = frozenset({"regardless", "irrespective"})
_CONCESSIVE_SUBORDINATORS = frozenset({"although", "though", "whereas", "despite"})


def _has_zero_quantifier(text: str) -> bool:
    """Check the entire decimal token, preserving identifiers and nonzero fractions."""
    return any(
        all(unicodedata.decimal(ch, 0) == 0 for ch in match[0])
        for match in _NUMBER_TOKEN.finditer(text)
    )


_BENIGN_ZERO_MASS_METRICS = frozenset({"downtime", "latency", "overhead", "friction", "lag", "jitter", "ms"})
_BENIGN_ZERO_METRICS = _BENIGN_ZERO_MASS_METRICS | frozenset({
    "bugs", "incidents", "faults", "errors", "issues", "defects", "glitches", "failures", "crashes",
    "outages", "alerts", "warnings", "retries", "steps", "clicks", "seconds", "milliseconds", "minutes",
    "hours", "days", "bytes",
})
_ZERO_METRIC_BOUNDARIES = frozenset({
    "in", "on", "for", "of", "to", "with", "from", "by", "at", "across", "among", "under", "over", "within",
    "without", "before", "after", "and", "or", "but", "when", "while", "if", "that", "which", "via",
    "per", "since", "until", "during", "as",
})
_ATTRIBUTIVE_LEFT = frozenset({
    "in", "on", "among", "under", "within", "across", "for", "with", "of", "by", "from", "to",
    "the", "a", "an", "our", "your", "their", "its", "this", "that", "these", "those",
})
_BENIGN_ZERO_MODIFIERS = frozenset({
    "setup", "config", "configuration", "known", "open", "new", "reported", "critical", "major", "minor",
    "logged", "recorded", "production", "recent", "manual", "unplanned", "scheduled", "runtime", "build",
    "sync", "network", "startup", "install", "installation", "onboarding", "deployment",
})


def _zero_contests(text: str, stoks: Sequence[str], extra: Collection[str] = ()) -> bool:
    """Only incidental metrics unrelated to an endpoint or relation can bypass verification."""
    if "zero" not in stoks and not _has_zero_quantifier(text):
        return False
    # Only matched quantities are zeros. A token split off a version like v2.0 is not a count.
    normalized = _NUMBER_TOKEN.sub(lambda m: "zero" if _has_zero_quantifier(m[0]) else "1", text)
    stoks = _raw_token_seq(normalized)
    containment_finite = _FAST_VERB_CUES | {"belongs", "belong", "support", "supports"}
    containment_part = _CONTAINMENT_PARTICIPLES | {"available", "supported"}
    auxiliaries = _FINITE_AUXILIARIES | _PASSIVE_AUX
    coordinators = {"and", "or", "but"}
    mass_follows = _ZERO_METRIC_BOUNDARIES | _DISMISSIVE_CONCESSIVES | _CONCESSIVE_SUBORDINATORS
    # Both boundary sets use the same token offsets, including expanded contractions.
    boundaries: set[int] = set()
    hard_boundaries: set[int] = set()
    offset = 0
    phrases = re.split(r"([,;.)!?:(—–])", _normalise_token_text(normalized))
    for phrase, punctuation in zip(phrases[:-1:2], phrases[1::2], strict=True):
        offset += len(_raw_token_seq(phrase))
        boundaries.add(offset)
        if punctuation in {";", ":"}:
            hard_boundaries.add(offset)

    def _mass_follow(idx: int) -> bool:
        return (idx == len(stoks) or idx in boundaries or stoks[idx] in mass_follows
                or (stoks[idx] == "even" and idx + 1 < len(stoks)
                    and idx + 1 not in boundaries and stoks[idx + 1] in mass_follows))

    for z, token in enumerate(stoks):
        if token != "zero":
            continue
        np = z + 1
        if np < len(stoks) and stoks[np] == "of":
            np += 1
            if np < len(stoks) and stoks[np] in {"the", "these", "those", "our", "your", "their", "my", "its", "all", "any"}:
                np += 1
        if np < len(stoks) and stoks[np] in _BENIGN_ZERO_MODIFIERS and stoks[np] not in extra:
            np += 1
        if np >= len(stoks) or stoks[np] not in _BENIGN_ZERO_METRICS or stoks[np] in extra:
            return True

        verb = np + 1
        if (stoks[np] in _BENIGN_ZERO_MASS_METRICS and not _mass_follow(verb)
                and stoks[verb] not in auxiliaries and not stoks[verb].endswith("ing")
                and not (stoks[verb].endswith("ed") and _mass_follow(verb + 1))):
            return True

        governed_by_with_or_has = False
        for back in range(z - 1, max(-1, z - 6), -1):
            prev = stoks[back]
            if prev in {"with", "has", "have", "had"}:
                governed_by_with_or_has = True
                break
            if prev in coordinators or prev in extra:
                break
            if prev in containment_finite | _CONTAINMENT_PARTICIPLES:
                return True

        for i in range(verb, len(stoks)):
            word = stoks[i]
            if i in hard_boundaries or (governed_by_with_or_has and word in coordinators | _DISMISSIVE_CONCESSIVES):
                break
            if governed_by_with_or_has and i in boundaries:
                # A relative clause still qualifies the count, even after a quantifier.
                relative = False
                for k in range(i, min(i + 5, len(stoks))):
                    if k > i and (k in boundaries or stoks[k] in coordinators):
                        break
                    if stoks[k] in {"which", "who", "whose", "whom"} and (k == i or stoks[k - 1] == "of"):
                        relative = True
                        break
                if not relative:
                    break
            if word in containment_finite:
                return True
            if word in containment_part:
                left = i - 1
                while left > verb and (stoks[left].endswith("ly") or stoks[left] in {"now", "also", "not"}):
                    left -= 1
                if (word == "supported" and stoks[left] in _ATTRIBUTIVE_LEFT
                        and not (stoks[left] == "that" and left == verb)
                        and i + 1 < len(stoks) and i + 1 not in boundaries
                        and stoks[i + 1] not in _ZERO_METRIC_BOUNDARIES | auxiliaries
                        and stoks[i + 1] not in extra):
                    continue
                return True
    return False


def _fast_claim_tokens(chunk: str, tokens: list[str], endpoints: Sequence[object]) -> list[str]:
    """Reject contested claims while retaining incidental counts unrelated to either endpoint."""
    if not tokens or any(t != "zero" and t in _FAST_STOP_WORDS for t in tokens):
        return []
    if "zero" not in tokens and not any(ch.isdecimal() for ch in chunk):
        return tokens
    endpoint_tokens = {t for name in endpoints for t in _raw_token_seq(name)}
    if _zero_contests(chunk, tokens, endpoint_tokens):
        return []
    if _has_zero_quantifier(chunk) and not any(_has_zero_quantifier(str(name)) for name in endpoints):
        return _raw_token_seq(_NUMBER_TOKEN.sub(lambda m: "0" if _has_zero_quantifier(m[0]) else m[0], chunk))
    return tokens


def _incidental_zero_tail(tail: Sequence[str]) -> bool:
    """Allow a bounded count adjunct only after the full claim has passed the zero check."""
    return (len(tail) in (3, 4) and tail[0] == "with"
            and (tail[1] == "zero" or (bool(tail[1]) and all(unicodedata.decimal(c, -1) == 0 for c in tail[1])))
            and (len(tail) == 3 or tail[2] in _BENIGN_ZERO_MODIFIERS)
            and tail[-1] in _BENIGN_ZERO_METRICS)


def _sentence_is_contested(chunk: str, delim: str) -> bool:
    """True when one sentence carries a quote, question, retraction, or stop word."""
    if _has_framed_quote(chunk) or _is_question_text(delim) or _is_question_text(chunk):
        return True
    clow = _normalize_width_and_fold(chunk).replace("\u2019", "'").strip()
    opener = _retraction_tail(clow)
    if (opener is None or _starts_with_opener(opener, _NON_RETRACT_ELLIPTICAL_OPENERS + _DISCOURSE_OPENERS)
            or clow.strip(_SENT_STRIP_CHARS) in _BARE_FRAGMENT_PHRASES):
        return True
    stoks = _raw_token_seq(chunk)
    if _zero_contests(chunk, stoks):
        return True
    return any(t in _FAST_STOP_WORDS and t != "zero" and not (t == "roadmap" and len(stoks) == 1) for t in stoks)


def _trailing_sentence_is_unsafe(
    sc: str, sd: str, sc_norm: str, stoks: frozenset[str], anchor_norms: Sequence[str],
) -> bool:
    """True when a trailing sentence contests, qualifies, carries tense/cue/anaphor, or lacks an anchor."""
    if _sentence_is_contested(sc, sd):
        return True
    if not any(_contains_anchor_precomputed(sc_norm, an) for an in anchor_norms):
        # Preserve a separate, affirmative quantity statement. Zero, quoted
        # and contested quantities were already vetoed at whole-unit scope.
        return not (stoks & _STRICT_CONTAINMENT_VERBS and any(ch.isdecimal() for ch in sc)
                    and not _sentence_qualifies_or_past_tense(sc, _raw_token_seq(sc), ""))
    if stoks & (_PART_REF_ANAPHORA | {"they"}):
        return True
    return bool(stoks & _TRAILING_TENSE_OR_CUE_WORDS) or _has_entitlement_restriction(stoks, sc)


def _reuse_trailing_sentence_is_unsafe(
    lc: str, ld: str, lt_set: frozenset[str] | set[str], *, endpoint_norms: Sequence[str] = (),
) -> bool:
    """True when a sentence after a reuse claim contests, restricts, shifts tense, names outsiders, or lacks reuse cues."""
    if _sentence_is_contested(lc, ld):
        return True
    if (lt_set & (_CLAUSE_QUALIFIER_WORDS | _REUSE_UNSAFE_TRAILING_WORDS)) or _has_entitlement_restriction(lt_set, lc):
        return True
    return not bool(lt_set & REUSE_CUES)


_SentenceRows = tuple[tuple[str, str, str, frozenset[str]], ...]


def _source_surrounding_sentences(
    chunk: str, delim: str, pt_single: _PreparedTurn | None,
) -> tuple[_SentenceRows, _SentenceRows]:
    """Return ``(before_sents, after_sents)`` relative to the matched claim sentence."""
    if pt_single is None or len(pt_single.sentences) < 2:
        return (), ()
    target_key = _normalize_sentence_key(chunk) + ("?" if _is_question_text(delim) else "")
    if not target_key:
        return pt_single.sentences, pt_single.sentences
    for idx, (sc, sd, _sn, _st) in enumerate(pt_single.sentences):
        sk = _normalize_sentence_key(sc) + ("?" if _is_question_text(sd) else "")
        if sk == target_key:
            return pt_single.sentences[:idx], pt_single.sentences[idx + 1:]
    return pt_single.sentences, pt_single.sentences


_SUBJECT_MODIFIERS = frozenset({
    "now", "also", "still", "currently", "already", "actually", "does", "do", "did", "not", "never", "no", "longer",
    "really", "always", "just", "even", "the", "a", "an",
})


def _is_other_container_exclusion(stoks_seq: Sequence[str], part_name: object, container_name: object) -> bool:
    """True only when a non-pronoun subject OTHER than ``container_name`` excludes ``part_name``."""
    if frozenset(stoks_seq) & _EXCLUSIVITY_WORDS:
        return False
    p_spans = _contiguous_entity_spans(stoks_seq, part_name)
    if not p_spans or _contiguous_entity_spans(stoks_seq, container_name):
        return False
    subj_pronouns = frozenset({"it", "they", "this", "that", "we", "i", "he", "she", "you", "there", "who", "which"})
    for vi, tok in enumerate(stoks_seq):
        is_excl = tok in _NEG_EXCLUSION_VERBS or (
            tok in _FAST_VERB_CUES
            and any(t in {"not", "never", "cannot"} for t in stoks_seq[max(0, vi - 3):vi])
        )
        if not is_excl or any(ps <= vi for ps, _ in p_spans):
            continue
        subj = [t for t in stoks_seq[:vi] if t not in _SUBJECT_MODIFIERS and not t.endswith("ly")]
        if subj and subj_pronouns.isdisjoint(subj):
            return True
    return False


def _preceding_sentence_is_unsafe(
    sc: str, sd: str, sc_norm: str, stoks_seq: Sequence[str], part_name: object, container_norms: Sequence[str],
) -> bool:
    """True when a sentence BEFORE a claim mentions the part or container+anaphor and restricts/contests it."""
    stoks = frozenset(stoks_seq)
    part_norm = _norm_anchor_key(part_name)
    mentions_p = bool(part_norm and _contains_anchor_precomputed(sc_norm, part_norm))
    mentions_c_anaph = bool(stoks & _PART_REF_ANAPHORA) and any(
        _contains_anchor_precomputed(sc_norm, cn) for cn in container_norms
    )
    if not (mentions_p or mentions_c_anaph):
        return False
    return (
        _sentence_is_contested(sc, sd)
        or _sentence_qualifies_or_past_tense(sc, stoks_seq, part_name)
        or bool(stoks & (_REUSE_UNSAFE_TRAILING_WORDS | _EXCLUSIVITY_WORDS | {"exclusive"}))
    )


_REL_CLAUSE_ENTITLEMENT_WORDS: frozenset[str] = frozenset({
    "requires", "require", "required", "costs", "cost", "pays", "pay", "paid", "extra", "fee", "fees", "upgrade",
    "upgraded", "upgrades", "licensed", "license", "licenses", "purchased", "purchase", "subscribe", "subscribes",
    "subscribed", "subscription", "contracted", "contract", "buy", "buys", "bought", "order", "orders", "ordered",
    "enable", "enabled", "activate", "activated", "authorize", "authorized", "permit", "permitted", "charge",
    "charges", "separately", "addon", "add-on", "approved", "approval", "entitled", "eligible", "request",
    "requests", "requested", "applies", "apply", "qualifies", "qualify", "depends", "depend", "needs", "need",
    "activates", "unlocks", "unlock",
})
_REL_CLAUSE_LEAD_ADVERBS: frozenset[str] = frozenset({"also", "currently", "now", "typically", "normally", "still", "often"})


def _valid_descriptive_rel_clause(chunk: str, name_str: str) -> bool:
    """True only for an affirmative descriptive ``, which <verb ...>`` clause."""
    if not name_str:
        return False
    m = re.search(re.escape(name_str) + r"[^\S\n]*,\s*which\s+(.*)$", chunk, flags=re.IGNORECASE)
    if not m:
        return False
    rel_toks = _raw_token_seq(m.group(1))
    if not rel_toks:
        return False
    first_idx = 0
    while first_idx < len(rel_toks) and (
        rel_toks[first_idx] in _REL_CLAUSE_LEAD_ADVERBS or rel_toks[first_idx].endswith("ly")
    ):
        first_idx += 1
    if first_idx >= len(rel_toks) or rel_toks[first_idx] in _REL_CLAUSE_BLOCKED_FIRST:
        return False
    blocked_any = _FAST_STOP_WORDS | (_CLAUSE_QUALIFIER_WORDS - {"when"}) | _REL_CLAUSE_ENTITLEMENT_WORDS
    return not any(t in blocked_any for t in rel_toks)


def _sentence_qualifies_or_past_tense(sc: str, stoks_seq: Sequence[str], part_name: object) -> bool:
    """True when a sentence qualifies containment or uses past tense on a containment/status cue."""
    stoks = frozenset(stoks_seq)
    if _valid_descriptive_rel_clause(sc, str(part_name or "").strip()):
        return False
    if stoks & _CLAUSE_QUALIFIER_WORDS or _has_entitlement_restriction(stoks_seq, sc):
        return True
    return bool(stoks & (_POSSESSIVE_NON_PRESENT_AUX | {"used", "did"})
                and stoks & (_FOLLOWUP_CONTEST_CUES | _FAST_VERB_CUES))


def _possessive_clause_is_contested(chunk: str, delim: str, part_name: object, lead_cand: str) -> bool:
    """True when the sub-clause owning a possessive-scoped entity contests or deprecates it."""
    if _is_question_text(delim) or _is_question_text(chunk) or _has_framed_quote(chunk):
        return True
    sc_low = _normalize_width_and_fold(chunk).replace("\u2019", "'").strip()
    if (_starts_with_opener(sc_low, _CONTINUATION_OPENERS)
            or sc_low.strip(_SENT_STRIP_CHARS) in _BARE_FRAGMENT_PHRASES):
        return True
    skip_after_copula = frozenset({
        "a", "an", "the", "currently", "now", "also", "still", "permanently", "temporarily",
    })
    benign_un_words = frozenset({"unique", "unified", "universal"})
    never_behavior_blocked = _FAST_STOP_WORDS | _FAST_VERB_CUES | {
        "is", "was", "has", "exists", "applies", "belongs", "works",
        "becomes", "gets", "turns", "stays", "remains", "appears", "seems",
        "comes", "come", "goes", "go", "ships", "lands",
    }
    never_state_after = _DELIVERY_CONTAINER_NOUNS | {
        "included", "contained", "available", "supported", "shipped", "released", "enabled",
        "part", "member", "present", "with", "in", "inside", "within", "on", "to",
    }
    for sub_idx, sub in enumerate(chunk.split(":")):
        sub_toks = _raw_token_seq(sub)
        owns_sub = _contains_anchor(sub, part_name) or (lead_cand and _contains_anchor(sub, lead_cand))
        if sub_idx == 0 and not owns_sub:
            continue
        stops = _FAST_STOP_WORDS if owns_sub else _FAST_STOP_WORDS - {"never"}
        if (not (stops | _POSSESSIVE_NON_PRESENT_AUX | _CLAUSE_QUALIFIER_WORDS).isdisjoint(sub_toks)
                or _has_entitlement_restriction(sub_toks, sub)):
            return True
        if not owns_sub:
            for k, tok in enumerate(sub_toks):
                if tok != "never":
                    continue
                if k + 1 >= len(sub_toks):
                    return True
                nxt = sub_toks[k + 1]
                if not nxt.endswith("s") or nxt in never_behavior_blocked:
                    return True
                if any(t in never_state_after for t in sub_toks[k + 1:]):
                    return True
        for idx, tok in enumerate(sub_toks):
            if tok not in {"is", "are", "remains", "stays"}:
                continue
            j = idx + 1
            while j < len(sub_toks) and (
                sub_toks[j] in skip_after_copula or sub_toks[j].endswith("ly")
            ):
                j += 1
            if j < len(sub_toks):
                pred = sub_toks[j]
                if pred.endswith("ed") or pred in _POSSESSIVE_ABSENCE_PREDS:
                    return True
                if pred.startswith("non") or (
                    pred.startswith("un") and len(pred) >= 5 and pred not in benign_un_words
                ):
                    return True
    return False


_TRUTH_CHECK_CUES = frozenset({"true", "right", "correct", "case"})
_CONTAINMENT_PARTICIPLES = frozenset({
    "included", "contained", "bundled", "embedded", "comprised", "shipped", "delivered", "provided", "offered",
})
_FOLLOWUP_CONTEST_CUES: frozenset[str] = (
    _FAST_VERB_CUES | _CONTAINMENT_PARTICIPLES | _TRUTH_CHECK_CUES | _FAST_PREP_SINGLE | _GENERIC_PART_NOUNS
    | frozenset({
        "part", "member", "available", "supported", "longer", "anymore", "mistake", "apply", "applies",
        "exist", "exists", "belongs", "belong",
    })
)
_STRICT_CONCESSIVE_CUES = (_STRICT_CONTAINMENT_VERBS | _CONTAINMENT_PARTICIPLES
                           | {"part", "member", "belongs", "belong"})
_FOLLOWUP_NEGATIONS: frozenset[str] = frozenset({"none", "not", "no", "never", "cannot", "without", "neither", "nor"})
_FOLLOWUP_ELLIPTICAL_ALLOWED: frozenset[str] = frozenset({
    "it", "it's", "its", "that", "that's", "this", "they", "they're", "is", "are", "was", "were", "do", "does",
    "did", "can", "could", "would", "should", "will", "not", "no", "never", "really", "anymore", "longer", "just",
    "also", "still", "yet", "at", "all",
})
_OBJECT_ANAPHORS: frozenset[str] = frozenset({"it", "that", "this", "them", "anything", "nothing", "one"})


def _cue_prefix_match(tok: str, cue: str) -> bool:
    if tok == cue:
        return True
    n = min(len(tok), len(cue), 6)
    return n >= 4 and tok[:n] == cue[:n]


_CLAUSE_SPLIT_RE = re.compile(
    r"(?:,\s*|\s+)(?:and|but|while|whereas|so)\s+|,\s*yet\s+|[,;:\uff1a]|\s*[\u2014\u2013]\s*|\s*--\s*|\(([^()]*)\)",
    re.IGNORECASE,
)
_PASSIVE_AUX: frozenset[str] = frozenset({"is", "are", "was", "were", "be", "been", "being", "get", "gets", "got"})
_CORRECTION_PREFIX_RE = re.compile(r"^(?:correction|update|note)\s*:\s*", re.IGNORECASE)
_TRANSITIVE_CONTEST_VERBS: frozenset[str] = frozenset({
    "canceled", "cancelled", "removed", "dropped", "deleted", "disabled", "deprecated", "discontinued",
    "retired", "excluded", "exclude", "excludes", "rejected", "reject", "rejects", "refuted", "refute", "refutes",
    "denied", "deny", "denies", "retracted", "retract", "disputed", "dispute", "disputes", "forbid", "forbids",
    "prohibit", "prohibits", "withdrew", "lacks", "lack",
}) | _OMISSION_VERBS


_FINITE_AUXILIARIES = frozenset({
    "is", "are", "was", "were", "am", "has", "have", "had", "do", "does", "did",
    "will", "would", "can", "cannot", "could", "shall", "should", "may", "might", "must",
})
_CLITIC_AUX_TOKENS = frozenset({"'s", "'re", "'ll", "'ve", "'d", "'m"})
_FOLLOWUP_AUX = _FINITE_AUXILIARIES | _CLITIC_AUX_TOKENS
_PARENT_EXCLUSIVITY = _EXCLUSIVITY_WORDS | {"exclusive"}
_FOCUS_PREFIX = frozenset({"the", "in", "on", "for", "to"})
_PARENT_FRAGMENT = _FOLLOWUP_ELLIPTICAL_ALLOWED | {"in", "on", "for"}
_ENTITLEMENT_SUBJECTS = _ENTITLEMENT_STANDALONE_WORDS | _ENTITLEMENT_OBJECT_NOUNS | {"separate", "additional"}
_FOLLOWUP_PREDICATES = (
    _FOLLOWUP_AUX | _PASSIVE_AUX | _FAST_VERB_CUES | _CONTAINMENT_PARTICIPLES
    | _TRANSITIVE_CONTEST_VERBS | _ENTITLEMENT_COST_VERBS | (_ENTITLEMENT_REQUIRE_VERBS - {"required"}) | {"used"}
)
_FOLLOWUP_ANAPHORS = _PART_REF_ANAPHORA | {"they", "these", "those", "both"}
_FOLLOWUP_SUBJECT_HEADS = _FOLLOWUP_ANAPHORS | _GENERIC_PART_NOUNS | {"we", "i", "one"}
_FOLLOWUP_SUBJECT_WORDS = (
    _FOLLOWUP_ELLIPTICAL_ALLOWED | _FOLLOWUP_SUBJECT_HEADS | _FOLLOWUP_NEGATIONS | _FOLLOWUP_MODAL_HEDGES
    | _REL_CLAUSE_LEAD_ADVERBS | _SUBJECT_MODIFIERS | {"since", "ever", "once", "there", "any", "only", "of"}
)
_FOLLOWUP_STOPS = _FAST_STOP_WORDS - _FOLLOWUP_NEGATIONS - _FOLLOWUP_MODAL_HEDGES
_ATTRIBUTIVE_ONLY_DETS = frozenset({"the", "an", "my", "our", "your", "its", "their", "his", "her"})
_CONTEXTUAL_FOLLOWUP_STOPS = frozenset({
    "if", "unless", "only", "except", "unlike", "instead", "rather", "roadmap", "unrelated",
    "left", "former", "formerly", "planned", "zero", "rumor", "allegedly",
})
_FOLLOWUP_REMOVAL_STOPS = _FOLLOWUP_STOPS - _FOLLOWUP_RETRACTION_WORDS - _CONTEXTUAL_FOLLOWUP_STOPS
_INVERTED_PREDICATE_STOPS = (
    _FOLLOWUP_PREDICATES | _FOLLOWUP_CONTEST_CUES | _FOLLOWUP_STOPS
    | _ENTITLEMENT_STANDALONE_WORDS | _ENTITLEMENT_OBJECT_NOUNS | {"required"}
)


def _split_clauses_with_tokens(
    chunk: str,
    anchors: frozenset[str] = frozenset(),
) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """Return ``(clause_text, raw_tokens)`` pairs; grouped numbers stay one token."""
    return tuple((clause, tuple(_raw_token_seq(clause))) for clause in _split_clauses(chunk))


def _split_clauses(text: str) -> list[str]:
    """Split a sentence into independent clauses across commas, parens, colons, dashes, semicolons, and coordinators."""
    normalised = _THOUSANDS_GROUP_RE.sub("", str(text or ""))
    return [c.strip() for c in _CLAUSE_SPLIT_RE.split(normalised) if c and c.strip()]


def _subject_tokens(toks: list[str]) -> list[str]:
    """Expose clitic auxiliaries locally, preserving possessives in noun phrases."""
    result = []
    for i, tok in enumerate(toks):
        stem, _, ending = tok.rpartition("'")
        suffix = "'" + ending
        if stem and suffix in _CLITIC_AUX_TOKENS and (
            suffix != "'s" or stem in {"it", "that", "this", "they", "we", "i", "there"}
            or (i + 1 < len(toks) and toks[i + 1] in _PASSIVE_AUX | {"not", "never"})
        ):
            result.extend((stem, suffix))
        else:
            result.append(tok)
    return result


def _without_entities(tokens: Sequence[str], names: Iterable[str]) -> set[str]:
    covered = {i for n in names for a, b in _contiguous_entity_spans(tokens, n) for i in range(a, b)}
    return {t for i, t in enumerate(tokens) if i not in covered}


def _marker_before(tokens: Sequence[str], start: int, alternatives: Collection[str], end: int = 0) -> int:
    """Cross adjacent parent names only when a coordinator identifies a list."""
    prefixes, connectors = {"the", "in", "on", "for"}, {"or", "and", "nor"}
    spans = sorted(span for n in alternatives for span in _contiguous_entity_spans(tokens, n))
    coordinated = False
    pos = end
    while 0 < pos < len(tokens):
        if tokens[pos] in prefixes:
            pos += 1
            continue
        connector = tokens[pos] in connectors
        nxt = pos + int(connector)
        while nxt < len(tokens) and tokens[nxt] in prefixes:
            nxt += 1
        tail = max((b for a, b in spans if a == nxt), default=0)
        if not tail:
            break
        if connector:
            # In "Instead of Pro, Basic and Enterprise include ...", the list is the subject.
            subject = tokens[pos] == "and" and tail < len(tokens) and tokens[tail] in (_FAST_VERB_CUES | _FOLLOWUP_AUX)
            coordinated = not subject or any(b <= i for i, t in enumerate(tokens[:start])
                                             if t in {"instead", "rather", "unlike"} for _, b in spans)
            break
        pos = tail
    while start:
        if tokens[start - 1] in prefixes:
            start -= 1
            continue
        connector = tokens[start - 1] in connectors
        if not (connector or coordinated):
            break
        prior = next((a for a, b in spans if b == start - int(connector)), None)
        if prior is None:
            break
        start, coordinated = prior, True
    return start


def _entity_has_exclusivity(tokens: Sequence[str], names: Collection[str]) -> bool:
    for name in names:
        for a, b in _contiguous_entity_spans(tokens, name):
            while a and tokens[a - 1] in _FOCUS_PREFIX:
                a -= 1
            if (a and tokens[a - 1] in _PARENT_EXCLUSIVITY) or (b < len(tokens) and tokens[b] in _PARENT_EXCLUSIVITY):
                return True
    return False


def _is_parent_substitution(tokens: Sequence[str], alternatives: Collection[str], container: str) -> bool:
    """The displaced parent follows the contrast marker, irrespective of clause order."""
    spans = _contiguous_entity_spans(tokens, container)
    for start, end in spans:
        start = _marker_before(tokens, start, alternatives, end)
        if (start and tokens[start - 1] == "unlike") or tuple(tokens[max(0, start - 2):start]) in {
                ("instead", "of"), ("rather", "than")}:
            return True
    return (not spans and len(alternatives) == 1 and "instead" in tokens
            and ("instead", "of") not in pairwise(tokens))


_PURE_PARENT_WORDS = (_PARENT_FRAGMENT | _PARENT_EXCLUSIVITY | {
    "to", "the", "instead", "of", "rather", "than", "unlike", "nope", "actually", "however", "wait",
    "neither", "nor", "or", "and", "please", "thanks",
}) - _FOLLOWUP_AUX - _CLAUSE_QUALIFIER_WORDS - {"if", "unless", "except"}


_EVAL_DISQUALIFYING_ADVERBS = frozenset({
    "hardly", "barely", "scarcely", "rarely", "unlikely", "improbably", "doubtfully", "questionably", "dubiously",
    "falsely", "incorrectly", "wrongly", "erroneously", "mistakenly", "poorly", "badly", "weakly", "supposedly",
    "allegedly", "purportedly", "ostensibly", "ironically", "sarcastically", "jokingly", "facetiously", "nominally",
    "superficially", "notoriously", "only", "merely", "hypothetically", "theoretically", "speculatively",
    "conditionally", "tentatively", "conceivably", "potentially", "possibly", "arguably", "seemingly",
    "apparently", "partially", "partly",
})


def _exclusive_parent_fragment(tokens: Sequence[str], alternatives: Collection[str], container: str = "") -> bool:
    names = (*alternatives, container)
    rem = _without_entities(tokens, names)
    spans = _contiguous_entity_spans(tokens, container)
    if not rem <= _PURE_PARENT_WORDS:
        if not spans or not _is_parent_substitution(tokens, alternatives, container):
            return False
        end = max(b for name in names for _, b in _contiguous_entity_spans(tokens, name))
        tail = tokens[end:]
        if not _without_entities(tokens[:end], names) <= _PURE_PARENT_WORDS:
            return False
        if tail and tail[-1] in {"please", "thanks"}:
            tail = tail[:-1]
        if len(tail) < 2 or tail[-1] not in {"better", "best", "right", "correct", "accurate", "preferred", "finer"}:
            return False
        if tail[0] in {"would", "should", "could", "might", "may", "will"} and "be" in tail[1:-1]:
            be_idx = tail.index("be", 1, -1)
            modifiers = [*tail[1:be_idx], *tail[be_idx + 1:-1]]
        elif tail[0] in {"is", "are", "was", "were", "works", "fits", "looks", "sounds"}:
            modifiers = tail[1:-1]
        else:
            return False
        return all((t.endswith("ly") and t not in _EVAL_DISQUALIFYING_ADVERBS)
                   or t in {"much", "far", "even", "still", "way", "so", "very", "quite", "almost",
                            "always", "often", "rather", "pretty"} for t in modifiers)
    if rem & _PARENT_EXCLUSIVITY and (not spans or _entity_has_exclusivity(tokens, alternatives)):
        return True
    if _is_parent_substitution(tokens, alternatives, container):
        return True
    if spans:
        return any((i := _marker_before(tokens, a, alternatives, b)) and tokens[i - 1] in {"not", "never", "neither", "nor"}
                   for a, b in spans)
    lead = next((t for t in tokens if t not in _DISCOURSE_OPENERS), "")
    return len(alternatives) == 1 and lead in {"no", "nope"}


def _fronted_affirmation(text: str, alternatives: Collection[str], c: str, p: str) -> bool:
    """A contrast with a different parent can reiterate the current pair."""
    lead, _, claim = _norm_ws_fold(text).partition(",")
    if _is_question_text(text) or _has_framed_quote(text) or _has_quote_char(text):
        return False
    if not any(
        lead == f"{marker} {name}" for name in alternatives for marker in ("instead of", "rather than", "unlike")
    ):
        return False
    words = _raw_token_seq(claim)
    verb = next((i for i, t in enumerate(words) if t in _STRICT_CONTAINMENT_VERBS), None)
    if verb is None or words[verb + 1:] != _raw_token_seq(p):
        return False
    subject = words[:verb]
    affirmed = subject == _raw_token_seq(c) or any(subject == _raw_token_seq(f"{c} and {n}") for n in alternatives)
    return affirmed and not _is_parent_substitution(_raw_token_seq(text), alternatives, c)


def _subject_is_allowed(span: list[str], container: str, extra: frozenset[str] = frozenset()) -> bool:
    # The scope modifier "only" needs explicit admission even though it ends in -ly.
    return all(t in _FOLLOWUP_SUBJECT_WORDS or t in extra or (t != "only" and t.endswith("ly"))
               for t in (_without_entities(span, (container,)) if container else span))


def _has_subject_head(subject: list[str], container: str) -> bool:
    return not _FOLLOWUP_SUBJECT_HEADS.isdisjoint(subject) or bool(
        container and _contiguous_entity_spans(subject, container))


def _has_contextual_followup_stop(toks: Sequence[str]) -> bool:
    return any(t in _CONTEXTUAL_FOLLOWUP_STOPS
               and not (t == "only" and i > 0 and toks[i - 1] in _ATTRIBUTIVE_ONLY_DETS)
               for i, t in enumerate(toks))


def _clause_has_contest_signal(
    clause: str,
    delim: str = "",
    extra_cues: Sequence[str] | frozenset[str] = (),
    *, container: str = "", allow_bare_fragment: bool = True,
) -> bool:
    toks = _raw_token_seq(clause)
    if not toks:
        return False
    words = _subject_tokens(toks) if any("'" in t for t in toks) else toks
    verb = next((i for i, t in enumerate(words) if t in _FOLLOWUP_PREDICATES), None)
    subject = words[:verb]
    has_head = _has_subject_head(subject, container)
    if verb is None and "required" in words and not _subject_is_allowed(
            words[:words.index("required")], container, _ENTITLEMENT_SUBJECTS):
        return False
    if verb is not None:
        extra = _ENTITLEMENT_SUBJECTS if "required" in words[verb + 1:] else frozenset()
        if subject and not _subject_is_allowed(subject, container, extra):
            return False
        # Inversion puts the subject after the auxiliary, even after "never" or "there".
        if not has_head and words[verb] in _FOLLOWUP_AUX:
            rest = words[verb + 1:]
            if rest and rest[0] == "not":
                rest = rest[1:]
            subject = rest[:1]
            if rest and rest[0] not in {"it", "they", "we", "i"}:
                end = next((i for i, t in enumerate(rest) if t in _INVERTED_PREDICATE_STOPS), len(rest))
                subject = rest[:end]
                if end < len(rest) and rest[end] == "only" and _has_subject_head(subject, container):
                    extra |= _ATTRIBUTIVE_ONLY_DETS
                if not _subject_is_allowed(subject, container, extra):
                    return False
            has_head = _has_subject_head(subject, container)
    if ("we" in subject or "i" in subject) and _OBJECT_ANAPHORS.isdisjoint(toks):
        return False
    allowed_after_verb = _OBJECT_ANAPHORS | {"in", "on", "for", "by", "with"}
    if any(tok in _FAST_VERB_CUES and nxt not in allowed_after_verb for tok, nxt in pairwise(toks)):
        return False
    for idx, tok in enumerate(toks):
        if tok not in _TRANSITIVE_CONTEST_VERBS or idx + 1 >= len(toks):
            continue
        if _PASSIVE_AUX.isdisjoint(toks[:idx]) and toks[idx + 1] not in _OBJECT_ANAPHORS:
            return False
    if any(tok in {"wrong", "incorrect", "mistaken"} and toks[i + 1] == "about"
           and toks[i + 2] not in _OBJECT_ANAPHORS for i, tok in enumerate(toks[:-2])):
        return False
    has_question = _is_question_text(delim) or _is_question_text(clause)
    cue = next((i for i, t in enumerate(words)
                if t in _FOLLOWUP_CONTEST_CUES or any(_cue_prefix_match(t, c) for c in extra_cues)), None)
    has_cue = (has_head and "only" in toks) or cue is not None
    contrast = toks[0] == "only" or "instead" in toks or ("rather", "than") in pairwise(toks)
    elliptical = contrast and cue is not None and _subject_is_allowed(
        words[:cue if verb is None else min(verb, cue)], container)
    removal = next((i for i, t in enumerate(words) if t in _FOLLOWUP_REMOVAL_STOPS), None)
    if verb is None and removal is not None and not _subject_is_allowed(
            words[:removal], container, _ENTITLEMENT_STANDALONE_WORDS):
        return False
    has_removal = removal is not None or ((has_head or elliptical) and _has_contextual_followup_stop(toks))
    has_retraction = not _FOLLOWUP_RETRACTION_WORDS.isdisjoint(toks) and "to" not in toks[:-1]
    has_used_to = ("used", "to") in pairwise(toks)
    has_modal = any(t in _FOLLOWUP_MODAL_HEDGES for t in toks)
    has_neg = any(t in _FOLLOWUP_NEGATIONS for t in toks)
    if has_removal or has_retraction or _has_entitlement_restriction(toks, clause):
        return True
    if has_used_to and has_cue:
        return True
    if has_modal and not has_cue:
        return False
    if not (has_question or has_neg or (has_modal and has_cue)):
        return False
    if has_cue:
        return True
    if container:
        rem = _without_entities(toks, (container,))
        return (allow_bare_fragment or has_head) and bool(rem) and rem <= _PARENT_FRAGMENT
    return (allow_bare_fragment or has_head) and all(t in _FOLLOWUP_ELLIPTICAL_ALLOWED for t in toks)


def _followup_has_contest_signal(
    chunk: str, delim: str = "", extra_cues: Sequence[str] | frozenset[str] = (),
    *, allow_bare_fragment: bool = True,
) -> bool:
    """True when ANY clause of a follow-up sentence structurally contests the prior claim."""
    clauses = _split_clauses(chunk)
    return any(_clause_has_contest_signal(cl, delim, extra_cues,
                                          allow_bare_fragment=allow_bare_fragment and len(clauses) == 1)
               for cl in clauses)


_PREFACE_BLOCKERS = (
    _FOLLOWUP_ANAPHORS | {"we", "i", "you", "he", "she", "nope"} | _FOLLOWUP_PREDICATES | _FOLLOWUP_NEGATIONS
    | (_FAST_STOP_WORDS - {"instead"}) | _CLAUSE_QUALIFIER_WORDS | _ENTITLEMENT_STANDALONE_WORDS
    | _ENTITLEMENT_OBJECT_NOUNS | _TRUTH_CHECK_CUES
    | {"only", "unless", "except", "if", "available", "supported", "longer", "anymore"}
)


def _strip_discourse_prefaces(text: str, keys: Collection[str] = ()) -> str:
    """Skip short introductory fragments without consuming an assertion or a named subject."""
    body = text.strip()
    while match := _PREFACE_BREAK.search(body):
        if _starts_with_opener(_norm_ws_fold(body), _ELLIPTICAL_CONTINUATION_OPENERS):
            break
        lead = body[:match.start()]
        words = _raw_token_seq(lead)
        if (not 1 <= len(words) <= 3 or any(_contains_anchor(lead, k) for k in keys)
                or (words not in (["no"], ["nope"]) and not _PREFACE_BLOCKERS.isdisjoint(words))):
            break
        body = body[match.end():].strip()
    return body


def _sentence_qualifies_followup(
    chunk: str, delim: str, extra_cues: Sequence[str] | frozenset[str] = (),
    *, allow_bare_fragment: bool = True,
) -> bool:
    clow = _normalize_width_and_fold(chunk).replace("\u2019", "'").strip()
    clow_body = _retraction_tail(_strip_discourse_prefaces(clow))
    if clow_body is None or _starts_with_opener(clow_body, (*_NON_RETRACT_ELLIPTICAL_OPENERS, "neither")):
        return True
    if _followup_has_contest_signal(clow_body, delim, extra_cues, allow_bare_fragment=allow_bare_fragment):
        return True
    return allow_bare_fragment and (clow_body.strip(_SENT_STRIP_CHARS) in _BARE_FRAGMENT_PHRASES)


def _outsider_owns_sentence(norm: str, owner: str, ours: Collection[str]) -> bool:
    """A jointly scoped denial or an independent endpoint clause ends the outsider section."""
    if not _contains_anchor(norm, owner) or (len(ours) > 1 and all(_contains_anchor(norm, k) for k in ours)):
        return False
    toks = _raw_token_seq(norm)
    owners = _contiguous_entity_spans(toks, owner)
    targets = [span for name in ours for span in _contiguous_entity_spans(toks, name)]
    if not owners or not targets:
        return False
    start, end = owners[0]
    # Reversed or adjacent endpoints leave no governing verb between them.
    first = min(a for a, _ in targets)
    if not {"neither", "either", "both"}.isdisjoint(toks[:start]):
        return False
    between, tail = toks[end:first], toks[min(b for _, b in targets):]
    verbs = _CONTAINMENT_PARTICIPLES | _TRANSITIVE_CONTEST_VERBS | _FAST_VERB_CUES
    if not {"or", "nor"}.isdisjoint(between) or not (_FOLLOWUP_AUX | verbs).isdisjoint(tail):
        return False
    verb = next((i for i, t in enumerate(between) if t in verbs), None)
    if verb is None:
        verb = next((i for i, t in enumerate(between) if t in {"has", "have", "had"}), None)
    if verb is None or not set(between[verb + 1:]) <= {"neither", "either", "no", "any", "the"}:
        return False
    modifiers = _FOLLOWUP_AUX | _FOLLOWUP_NEGATIONS | {"still", "also", "currently", "longer", "ever", "just"}
    if any(t not in modifiers and (t == "only" or not t.endswith("ly")) for t in between[:verb]):
        return False
    for part in _split_clauses(norm):
        for cl in re.split(r"\b(?:although|though|because|whereas|despite)\b", part, flags=re.I):
            if _contains_anchor(cl, owner):
                continue
            words = _raw_token_seq(cl)
            if (any(_contains_anchor(cl, k) for k in ours) or _sentence_is_contested(cl, ".")
                    or not (_FOLLOWUP_NEGATIONS | {"nothing"}).isdisjoint(words)
                    or _has_entitlement_restriction(words, cl)):
                return False
    return True


def _continues_outside_claim(text: str, delim: str, keys: Collection[str]) -> bool:
    """A new heading or registered subject starts its own scope."""
    body = _strip_discourse_prefaces(text, keys)
    words = _raw_token_seq(body)
    if not words or ":" in body or any(_contains_anchor(body, k) for k in keys):
        return False
    if words[0] in {"neither", "none", "nothing", "nor"}:
        return True
    return words[0] in _FOLLOWUP_ANAPHORS and (
        _sentence_is_contested(body, delim) or not _FOLLOWUP_NEGATIONS.isdisjoint(words)
        or _has_entitlement_restriction(words, body)
    )


def _scoped_sentences(
    text: str, others: Iterable[str], *, owned: Collection[str] = (),
) -> Iterable[tuple[str, str, str | None]]:
    """A registered heading owns subsequent clauses and sentences until the next heading."""
    ours = {_norm_anchor_key(n) for n in owned if n}
    keys = {_norm_anchor_key(n) for n in others} | ours
    owner: str | None = None
    sents = _split_sentences(text, initialism_boundaries=True)
    i = 0
    while i < len(sents):
        sc, sd = sents[i]
        i += 1
        norm, start = _normalize_width(sc), 0
        outside = {owner} if owner and owner not in ours else keys - ours
        if outside and any(_contains_anchor(norm, k) for k in ours):
            if any(_contains_anchor(norm, n) for n in outside):
                while i < len(sents) and sd in {";", "；"}:
                    rest, sd = sents[i]
                    i += 1
                    norm += ";" + _normalize_width(rest)
                if i < len(sents):
                    rest, delim = sents[i]
                    rest = _normalize_width(rest).strip()
                    after = i + 1
                    while after < len(sents) and delim in {";", "；"}:
                        more = _normalize_width(sents[after][0]).strip()
                        if ":" in more or any(_contains_anchor(more, k) for k in keys):
                            break
                        rest, delim = rest + "; " + more, sents[after][1]
                        after += 1
                    if _continues_outside_claim(rest, delim, keys):
                        norm, sd, i = norm + "; " + rest, delim, after
            if owner and owner not in ours and not _outsider_owns_sentence(norm, owner, ours):
                owner = None
        for match in re.finditer(r"(?:^|[,;—–])([^:,;—–]+):", norm):
            key = _norm_anchor_key(match[1])
            if key not in keys:
                continue
            if (owner is None or owner in ours) and (segment := norm[start:match.start()].strip()):
                yield segment, sd, owner
            owner, start = key, match.end()
        segment = norm[start:].strip()
        if (start and owner and owner not in ours and _contains_anchor(segment, owner)
                and any(_contains_anchor(segment, k) for k in ours)
                and not _outsider_owns_sentence(segment, owner, ours)):
            owner = None
        if segment and (owner is None or owner in ours):
            yield segment, sd, owner


def _followup_vetoes_fast_path(
    turn: str, other_entities: Sequence[str], extra_cues: Sequence[str] | frozenset[str] = (),
) -> bool:
    """True when an unanchored follow-up turn structurally contests the prior turn."""
    raw = str(turn or "").strip()
    prefix = _CORRECTION_PREFIX_RE.match(raw)
    if prefix:
        sentences = ((sc.strip(), sd) for seg in re.split(r"[:\uff1a]", raw[prefix.end():]) if seg.strip()
                     for sc, sd in _split_sentences(seg.strip(), initialism_boundaries=True) if sc.strip())
    else:
        sentences = ((sc, sd) for sc, sd, _ in _scoped_sentences(raw, other_entities))
    for sc, delim in sentences:
        sc = _strip_discourse_prefaces(sc, other_entities)
        low = _normalize_width_and_fold(sc).replace("\u2019", "'").strip()
        retracted = _retraction_tail(low)
        if retracted is None:
            if not any(_contains_anchor(sc, name) for name in other_entities):
                return True
        elif retracted != low:
            # Keep a relative denial attached to its registered antecedent.
            antecedent = retracted.rsplit(", it ", 1)[0]
            if not any(_contains_anchor(antecedent, name) for name in other_entities):
                sc = retracted
        clauses = _split_clauses(sc)
        for ci, cl in enumerate(clauses):
            if any(name and _contains_anchor(cl, name) for name in other_entities):
                if prefix:
                    break
                continue
            last = ci == len(clauses) - 1
            eff = delim if last else ""
            if not eff and (last if prefix else not last) and _is_question_text(cl):
                eff = "?"
            if _sentence_qualifies_followup(cl, eff, extra_cues, allow_bare_fragment=len(clauses) == 1):
                return True
    return False


def _cand_sentence_relates_to_part(
    sc: str, sd: str, stoks: frozenset[str], extra_cues: Sequence[str] | frozenset[str] = (),
) -> bool:
    """True when a candidate-mentioning sentence anaphorically references/contests the part."""
    if not (stoks & _PART_REF_ANAPHORA):
        return False
    if _followup_has_contest_signal(sc, sd, extra_cues):
        return True
    return bool(stoks & (_FOLLOWUP_CONTEST_CUES | _FOLLOWUP_NEGATIONS | _FAST_STOP_WORDS))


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


def _normalize_width(text: object) -> str:
    """Map only ``<wide>``/``<narrow>`` forms and compose NFC, preserving case."""
    s = str(text or "")
    if s.isascii():
        return s
    if _WIDTH_CHAR_RE.search(s):
        s = s.translate(_WIDTH_TRANSLATE_TABLE)
    return unicodedata.normalize("NFC", s)


def _normalize_width_and_fold(text: object) -> str:
    """Map only ``<wide>``/``<narrow>`` forms, compose NFC, and casefold.

    Unlike NFKC, this normalizes full-width ASCII (``ＡＩ`` -> ``ai``) and
    half-width kana (``ｶﾞ`` -> ``ガ``) without collapsing symbols such as
    circled letters (``ⒶⒾ``) or superscripts (``²``).
    """
    return _normalize_width(text).casefold()


def _norm_ws_fold(text: object) -> str:
    """Width-normalize, NFC-compose, casefold, and collapse whitespace runs."""
    s = str(text or "")
    if (
        s.isascii()
        and "  " not in s
        and "\t" not in s
        and "\n" not in s
        and "\r" not in s
        and "\x0b" not in s
        and "\x0c" not in s
    ):
        return s.casefold()
    return _WS_RE.sub(" ", _normalize_width_and_fold(s))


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
    sentences: _SentenceRows
    is_contested: bool
    has_turn_anaphora: bool


def _prepare_source_turns(source_turns: Sequence[str] | None) -> list[_PreparedTurn]:
    """Pre-normalize and pre-parse non-blank source turns once per dispatch."""
    if not source_turns:
        return []
    prepared: list[_PreparedTurn] = []
    turn_anaphora = _PART_REF_ANAPHORA
    sent_cache: dict[tuple[str, str], tuple[str, frozenset[str], bool, bool, str]] = {}
    for raw in source_turns:
        raw_turn = str(raw or "")
        turn = raw_turn.strip()
        if not turn:
            continue
        collapsed = _SINGLE_NEWLINE_RE.sub(" ", turn) if "\n" in turn else turn
        norm_raw = _normalize_width_and_fold(turn)
        norm_turn = " ".join(norm_raw.split())
        raw_norm_turn = ((" " if raw_turn[0].isspace() else "") + norm_turn
                         + (" " if raw_turn[-1].isspace() else ""))
        encoded_len = len(json.dumps(raw_turn, ensure_ascii=False))
        if encoded_len > _MAX_CHOICE_PASSAGE_CHARS:
            # This unit can veto a question but can never support a write.
            # Index its anchors and potential corrections; avoid building
            # sentence-level proof data that cannot enter a bounded passage.
            prepared.append(_PreparedTurn(
                raw_turn, turn, norm_turn, raw_norm_turn, encoded_len, frozenset(), (),
                False, False))
            continue
        keys: set[str] = set()
        full_key = _normalize_sentence_key(collapsed)
        if full_key:
            keys.add(full_key + ("?" if _is_question_text(collapsed) else ""))
        sents: list[tuple[str, str, str, frozenset[str]]] = []
        contested = False
        has_anaph = False
        for chunk, delim in _split_sentences(collapsed, initialism_boundaries=True):
            if not chunk.strip():
                continue
            cache_key = (chunk, delim)
            cached_sent = sent_cache.get(cache_key)
            if cached_sent is None:
                ck = _normalize_sentence_key(chunk)
                ck_full = (ck + ("?" if _is_question_text(delim) else "")) if ck else ""
                stoks = frozenset(_raw_token_seq(chunk))
                s_anaph = bool(stoks & turn_anaphora)
                s_contested = (_sentence_is_contested(chunk, delim) or "nope" in stoks
                               or bool(stoks & _ENTITLEMENT_REQUIRE_VERBS))
                sc_norm = _norm_ws_fold(chunk)
                cached_sent = (ck_full, stoks, s_contested, s_anaph, sc_norm)
                sent_cache[cache_key] = cached_sent
            ck_full, stoks, s_contested, s_anaph, sc_norm = cached_sent
            if ck_full:
                keys.add(ck_full)
            has_anaph |= s_anaph
            contested |= s_contested
            sents.append((chunk, delim, sc_norm, stoks))
        prepared.append(_PreparedTurn(
            raw_turn, turn, norm_turn, raw_norm_turn, encoded_len, frozenset(keys),
            tuple(sents), contested, has_anaph))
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
_NO_DELIM_FAMILIES: frozenset[str] = frozenset({"han", "hangul", "hiragana", "katakana"})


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


def _choice_passage(
    embed_list: Mapping,
    focus_items: set[int],
    source_turns: Sequence[str] | None,
    *,
    anchors: Sequence[str],
    required_quotes: Sequence[str] = (),
    selected_turns: Sequence[str] | None = None,
    _prepared_raw_turns: Sequence[tuple[str, str]] | None = None,
    _precomputed_norms: Mapping[str, str] | None = None,
) -> str | None:
    """Serialize matching turns in original order without altering source text.

    Return None for missing anchors, evidence or required quotes, or an oversized passage.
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
_SENT_SPLIT_RE = re.compile(
    r"([.!?;\uff01\uff1f\u3002\uff1b\u061f"
    + re.escape("".join(sorted(_QUESTION_CHARS)))
    + r"]+|\n+)"
)

#: Every character that ends a sentence — the SAME set `_SENT_SPLIT_RE` splits on,
#: so a token run and the sentence splitter can never disagree about where a
#: sentence ends. `_split_sentences` protects an abbreviation dot so a cue reader
#: keeps "Acme Corp. shipped" together; the token-run gates below still refuse a
#: NAME assembled across that dot, because the name itself does not carry it.
_SENTENCE_TERMINATORS: frozenset[str] = frozenset(
    ".!?;\n\uff01\uff1f\u3002\uff1b\u061f" + "".join(_QUESTION_CHARS)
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


def _split_sentences(
    text: object, *, initialism_boundaries: bool = False,
    final_abbreviation_boundaries: bool = False,
) -> list[tuple[str, str]]:
    """Split into (chunk, delimiter) pairs, protecting decimals and abbreviations.

    Source keys can end at initialisms. Mention evidence also allows final
    abbreviations like Inc. to end a sentence. Containment keeps them joined.
    """
    _text = str(text or "")
    if "." in _text:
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


def _part_span_ends_np(chunk: str, tokens: Sequence[str], part_end: int, part_name: object) -> bool:
    """True when ``part_name`` cleanly closes its object phrase (no qualifiers or denials)."""
    name_str = str(part_name or "").strip()
    tail = list(tokens[part_end:])
    if not tail:
        if name_str:
            m_exact = re.search(
                re.escape(name_str) + r"([^\S\n]*)(.?)",
                chunk,
                flags=re.IGNORECASE,
            )
            if m_exact:
                next_ch = m_exact.group(2)
                return bool(not next_ch or next_ch in ".;:!?)？。！")
        return True
    if _incidental_zero_tail(tail) or (name_str and _valid_descriptive_rel_clause(chunk, name_str)):
        return True
    if any(t in _CLAUSE_QUALIFIER_WORDS or t in _FAST_STOP_WORDS for t in tail):
        return False
    if "," in chunk:
        if len(tail) == 1 and tail[0] in _GENERIC_PART_NOUNS:
            return _valid_descriptive_rel_clause(chunk, f"{name_str} {tail[0]}")
        return False
    if len(tail) == 1 and tail[0] in _GENERIC_PART_NOUNS:
        return True
    if tail[0] == "as":
        return (
            (len(tail) == 2 and tail[1] in _GENERIC_PART_NOUNS)
            or (
                len(tail) == 3
                and tail[1] in {"a", "an", "the"}
                and tail[2] in _GENERIC_PART_NOUNS
            )
            or (
                len(tail) == 5
                and tail[1:3] == ["part", "of"]
                and tail[3] in {"its", "their", "our", "the"}
                and tail[4] in _DELIVERY_CONTAINER_NOUNS
            )
        )
    if tail[0] == "and" and 1 <= len(tail[1:]) <= 3:
        return all(
            t not in _COORD_BLOCKED_TOKENS and not t.endswith("ing")
            for t in tail[1:]
        )
    return False


def _span_matches_verb_subject(tokens: Sequence[str], c_start: int, c_end: int, verb_pos: int) -> bool:
    """Container sits directly before ``verb_pos`` (at most leading determiner + 1 filler)."""
    if not all(t in {"the", "a", "an", "our", "their"} for t in tokens[:c_start]):
        return False
    between = tokens[c_end:verb_pos]
    return all(t in {"also", "already", "currently"} for t in between) and len(between) <= 1


def _span_matches_verb_object(
    tokens: Sequence[str],
    verb_pos: int,
    p_start: int,
    batch_entity_seqs: frozenset[tuple[str, ...]] = frozenset(),
) -> bool:
    """Part sits directly after ``verb_pos`` (or after ``[a|an|the] <generic> called``)."""
    between = list(tokens[verb_pos + 1:p_start])
    while between and between[0] in {"the", "a", "an", "its", "our", "their", "one"}:
        between.pop(0)
    if not between:
        return True
    if len(between) == 2 and between[0] in _GENERIC_PART_NOUNS and between[1] == "called":
        return True
    if len(between) >= 2 and between[-1] == "and":
        prefix = tuple(between[:-1])
        if any(t in _COORD_BLOCKED_TOKENS or t.endswith("ing") for t in prefix):
            return False
        if prefix in batch_entity_seqs and len(prefix) <= 2:
            return True
        return len(prefix) == 1
    return False


def _states_containment(embed_list: Mapping, part: Mapping,
                        part_name: object,
                        container_name: object, *,
                        require_named_container: bool = False,
                        source_turns: Sequence[str] | None = None,
                        same_kind: bool = False,
                        source_sent_keys: frozenset[str] | None = None,
                        source_turn: _PreparedTurn | None = None) -> str | None:
    """Return the direct containment cue or defer ambiguous statements to semantic verification."""
    if not _raw_token_seq(part_name) or not _raw_token_seq(container_name):
        return None
    verb_cues = (
        _STRICT_CONTAINMENT_VERBS
        if same_kind
        else (_STRICT_CONTAINMENT_VERBS | _CROSS_KIND_DELIVERY_CUES)
    )
    entity_seqs: set[tuple[str, ...]] = set()
    for ent in (embed_list.get("entities") or ()):
        if not isinstance(ent, Mapping):
            continue
        seq = tuple(t.replace("\u2019", "'") for t in _raw_token_seq(ent.get("name")))
        if not seq:
            continue
        entity_seqs.add(seq)
        if len(seq) > 1 and seq[0] == "the":
            entity_seqs.add(seq[1:])
    batch_entity_seqs = frozenset(entity_seqs)
    part_items = set(part.get("items") or ())
    for item_index, item in _batch_items(embed_list):
        text = _positive_item_text(item, source_turns, source_sentences=source_sent_keys)
        if not text:
            continue
        own_item = item_index in part_items
        sentences = _split_sentences(text, initialism_boundaries=True)
        # Multi-sentence items mentioning both endpoints more than once may
        # contradict themselves internally ("Basic includes SSO. Basic prohibits SSO.");
        # abstain from the fast path so the 2-stage semantic model reads both.
        both_mention_sents = 0
        for s_chunk, _s_delim in sentences:
            s_toks = _raw_token_seq(s_chunk)
            if (s_toks
                    and _contiguous_entity_spans(s_toks, part_name)
                    and _contiguous_entity_spans(s_toks, container_name)):
                both_mention_sents += 1
        if both_mention_sents >= 2:
            continue
        anchor_norms = [a for a in (_norm_anchor_key(part_name), _norm_anchor_key(container_name)) if a]
        container_norms = [a for a in (_norm_anchor_key(container_name),) if a]
        non_empty_sents = [(sc, sd) for sc, sd in sentences if sc.strip()]
        for s_idx, (chunk, delim) in enumerate(non_empty_sents):
            before_src, after_src = _source_surrounding_sentences(chunk, delim, source_turn)
            # Sentences before or after the claim invalidate the cue when they
            # contest, qualify, restrict, or shift tense on this pair.
            if any(
                not (require_named_container and _is_other_container_exclusion(_raw_token_seq(lc), part_name, container_name))
                and _preceding_sentence_is_unsafe(
                    lc, ld, _norm_ws_fold(lc), _raw_token_seq(lc), part_name, container_norms,
                )
                for lc, ld in non_empty_sents[:s_idx]
            ) or any(
                not (require_named_container and _is_other_container_exclusion(_raw_token_seq(sc), part_name, container_name))
                and _preceding_sentence_is_unsafe(
                    sc, sd, sc_norm, _raw_token_seq(sc), part_name, container_norms,
                )
                for sc, sd, sc_norm, _st in before_src
            ) or any(
                not (require_named_container and _is_other_container_exclusion(_raw_token_seq(lc), part_name, container_name))
                and _trailing_sentence_is_unsafe(
                    lc, ld, _norm_ws_fold(lc), frozenset(_raw_token_seq(lc)), anchor_norms,
                )
                for lc, ld in non_empty_sents[s_idx + 1:]
            ) or any(
                not (require_named_container and _is_other_container_exclusion(_raw_token_seq(sc), part_name, container_name))
                and _trailing_sentence_is_unsafe(sc, sd, sc_norm, stoks, anchor_norms)
                for sc, sd, sc_norm, stoks in after_src
            ):
                continue
            if (_is_question_text(delim) or _is_question_text(chunk)
                    or _has_framed_quote(chunk) or _MULTICLAUSE_COORD_RE.search(chunk)):
                continue
            tokens = _fast_claim_tokens(chunk, _raw_token_seq(chunk), (part_name, container_name))
            if not tokens:
                continue
            p_spans = _contiguous_entity_spans(tokens, part_name)
            if not p_spans:
                continue
            c_spans = _contiguous_entity_spans(tokens, container_name)
            # 1. Direct verb or possessive: "<container> <verb|has|have> <part>"
            for c_start, c_end in c_spans:
                for v in range(c_end, len(tokens)):
                    tok = tokens[v]
                    if tok not in verb_cues and tok not in CONTAINMENT_POSSESSIVE_CUES:
                        continue
                    if not _span_matches_verb_subject(tokens, c_start, c_end, v):
                        continue
                    for p_start, p_end in p_spans:
                        if p_start <= v:
                            continue
                        if not _span_matches_verb_object(tokens, v, p_start, batch_entity_seqs):
                            continue
                        if tok in CONTAINMENT_POSSESSIVE_CUES and "," in chunk:
                            continue
                        if not _part_span_ends_np(chunk, tokens, p_end, part_name):
                            continue
                        return tok
            # 2. Prepositional form: "<part> ... <prep> ... <container>"
            #    (or "<prep> it" in the part's own item when container need not be named).
            for i, tok in enumerate(tokens):
                cue: str | None = None
                cue_end = i + 1
                if tok in _FAST_PREP_SINGLE:
                    cue = tok
                elif i + 1 < len(tokens) and (tok, tokens[i + 1]) in _FAST_PREP_PAIR:
                    cue = f"{tok} {tokens[i + 1]}"
                    cue_end = i + 2
                if cue is None:
                    continue
                if cue in ("consists of", "consist of", "composed of",
                           "decomposes into", "decompose into"):
                    # "<container> consists of / decomposes into <part>"
                    if (any(
                            _span_matches_verb_subject(tokens, cs, ce, i)
                            or (cue == "composed of"
                                and ce < i
                                and all(t in {"is", "are", "also"}
                                        for t in tokens[ce:i])
                                and all(t in {"the", "a", "an", "our", "their"}
                                        for t in tokens[:cs]))
                            for cs, ce in c_spans)
                            and any(
                                p_start >= cue_end
                                and _span_matches_verb_object(
                                    tokens, cue_end - 1, p_start, batch_entity_seqs)
                                and _part_span_ends_np(chunk, tokens, p_end, part_name)
                                for p_start, p_end in p_spans)):
                        return cue
                    continue
                # "<part> ... <cue> <container>"
                after_cue = list(tokens[cue_end:])
                while after_cue and after_cue[0] in {"the", "a", "an"}:
                    after_cue.pop(0)
                if not after_cue:
                    continue
                direct_part_before = any(
                    all(t in {"the", "a", "an", "our", "their"} for t in tokens[:p_start])
                    and all(
                        t in {"is", "are", "also", "a", "an", "the",
                              "core", "key", "submodule", "part", "member"}
                        for t in tokens[p_end:i]
                    )
                    for p_start, p_end in p_spans
                    if p_end <= i
                )
                generic_part_subject = (
                    tokens[0] in {"the", "a", "an", "our", "their", "one", "each"}
                    and (
                        (i == 2 and tokens[1] in _GENERIC_PART_NOUNS)
                        or (
                            i == 3
                            and tokens[1] in _BENIGN_GENERIC_MODIFIERS
                            and tokens[2] in _GENERIC_PART_NOUNS
                        )
                    )
                )
                if any(c_start >= cue_end
                       and all(t in {"the", "a", "an"} for t in tokens[cue_end:c_start])
                       for c_start, _ in c_spans):
                    if (direct_part_before
                            and not any(t in _CLAUSE_QUALIFIER_WORDS for t in tokens)
                            and any(
                                c_start >= cue_end
                                and all(t in {"the", "a", "an"} for t in tokens[cue_end:c_start])
                                and (
                                    c_end == len(tokens)
                                    or (len(tokens[c_end:]) == 1
                                        and tokens[c_end] in _GENERIC_PART_NOUNS)
                                )
                                for c_start, c_end in c_spans
                            )):
                        return cue
                    part_str = str(part_name or "").strip()
                    rel_clause_after = _valid_descriptive_rel_clause(chunk, part_str)
                    if ((i == 0 or generic_part_subject) and after_cue
                            and not any(t in _CLAUSE_QUALIFIER_WORDS for t in tokens)
                            and any(
                                p_start >= c_end
                                and all(t in {"is", "are", "the", "a", "an"}
                                        for t in tokens[c_end:p_start])
                                and (
                                    p_end == len(tokens)
                                    or rel_clause_after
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
                                )
                                for _, c_end in c_spans
                                for p_start, p_end in p_spans
                            )):
                        return cue
                elif own_item and not require_named_container and after_cue[0] in CONTAINMENT_ANAPHORA:
                    if direct_part_before and len(after_cue) == 1:
                        return cue
                    if (generic_part_subject
                            and len(after_cue) >= 3 and after_cue[1] in {"is", "are"}
                            and any(
                                p_start >= cue_end + 2
                                and all(t in {"the", "a", "an"}
                                        for t in tokens[cue_end + 2:p_start])
                                and _part_span_ends_np(chunk, tokens, p_end, part_name)
                                for p_start, p_end in p_spans
                            )):
                        return cue
    return None

def _canonical_containment_semantics(value: str | None) -> str | None:
    """Mirror _assemble_relations by canonicalizing retired semantics and dropping unknowns.

    Keep the bounded string when the vocabulary cannot be read.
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
    """Match the exact forward kind pair used by plan_hierarchy_edges.

    The writer can turn any predicate on such a pair into containment, so
    the evidence gate must check the pair even for a non-containment verb.
    Reversed and differently namespaced pairs do not qualify here. The
    predicate arm still checks reversed containment predicates. An unreadable
    hierarchy adds no pairs.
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
    """Check the proposed edge in the direction _assemble_relations will write it.

    Membership aliases become hasPart. Hierarchies can re-predicate any verb except
    access aliases (#15642). Return applicability, grounding, oriented endpoints,
    kinds, predicate, cue and reason. Pass non-applicable proposals through.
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

    registered = batch_entities(embed_list)
    by_name = {_fold(e["name"]): e for e in registered}
    part_record = by_name.get(_fold(part), {"name": part, "kind": part_kind})
    parents = part_of_candidates(part_record, registered, decls)
    assessment = _assess_containment_pair(
        _EvidenceIndex(embed_list, registered), part, container,
        same_kind=_kind_matches(container_kind, part_kind), parents=parents)
    cue = assessment.cue
    grounded = assessment.outcome is _Outcome.PROVEN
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


class _Outcome(Enum):
    PROVEN = auto()
    DEFER = auto()
    HOLD = auto()


@dataclass(frozen=True)
class _Assessment:
    outcome: _Outcome
    reason: str
    passage: str | None = None
    cue: str | None = None
    units: tuple[str, ...] = ()
    required: tuple[str, ...] = ()
    spans: tuple[tuple[int, int, int], ...] = ()
    stored_spans: tuple[tuple[int, int, int], ...] = ()


class _EvidenceIndex:
    """Per-document evidence. Cache exact registered-name hits, never model answers."""

    def __init__(self, batch: Mapping, entities: Sequence[Mapping],
                 turns: Sequence[_PreparedTurn] | None = None,
                 cache: dict[str, frozenset[int]] | None = None,
                 keys: frozenset[str] | None = None):
        self.batch = batch
        self.items = dict(_batch_items(batch))
        self.names = {_norm_anchor_key(e.get("name")): e for e in entities if e.get("name")}
        self.turns = turns
        self.cache = {} if cache is None else cache
        self.keys = keys
        self.hits: dict[str, frozenset[str]] = {}
        self.continuations: dict[tuple[str, frozenset[str], tuple[str, ...]], bool] = {}
        self.oversized: dict[str, bool] = {}

    def potential_followup(self, turn: _PreparedTurn) -> bool:
        if turn.encoded_len <= _MAX_CHOICE_PASSAGE_CHARS:
            return turn.is_contested or turn.has_turn_anaphora
        # Only scan oversized, unanchored units when a question could still
        # fit. An anchored oversized unit already vetoed the entire question.
        text = turn.norm_turn
        if text not in self.oversized:
            words = frozenset(_TOKEN_RE.findall(text))
            self.oversized[text] = bool(
                words & (_FAST_STOP_WORDS | _ENTITLEMENT_REQUIRE_VERBS | _PART_REF_ANAPHORA)
                or _is_question_text(text) or _has_zero_quantifier(text))
        return self.oversized[text]

    def mentions(self, text: str) -> frozenset[str]:
        if text not in self.hits:
            norm = _norm_ws_fold(text)
            self.hits[text] = frozenset(
                name for name in self.names if _contains_anchor_precomputed(norm, name))
        return self.hits[text]

    def follows(self, text: str, cues: frozenset[str], other_entities: tuple[str, ...] = ()) -> bool:
        key = (text, cues, other_entities)
        if key not in self.continuations:
            self.continuations[key] = _followup_vetoes_fast_path(text, other_entities, cues)
        return self.continuations[key]


def _endpoint_spans(unit: str, name: str) -> list[tuple[int, int]]:
    """Locate the actual source slice, including width and composition variants."""
    key = _norm_anchor_key(name)
    if not key or not _contains_anchor(unit, key):
        return []
    # Track the original offset of each folded code point. Decomposition
    # keeps composed and decomposed spellings aligned without ever treating
    # folded offsets as indexes into the source.
    folded: list[str] = []
    offsets: list[int] = []
    for pos, char in enumerate(unit):
        if char.isspace():
            if folded and folded[-1] == " ":
                continue
            char = " "
        fragment = unicodedata.normalize("NFD", _normalize_width_and_fold(char))
        folded.extend(fragment)
        offsets.extend([pos] * len(fragment))
    needle = unicodedata.normalize("NFD", key)
    spans = []
    for match in re.finditer(re.escape(needle), "".join(folded)):
        start, end = offsets[match.start()], offsets[match.end() - 1] + 1
        if _norm_anchor_key(unit[start:end]) != key:
            continue
        before = _normalize_width_and_fold(unit[max(0, start - 1):start])
        after = _normalize_width_and_fold(unit[end:end + 1])
        if _anchor_boundary(before + key + after, len(before), len(before) + len(key)):
            spans.append((start, end))
    return spans


def _assess_containment_pair(
    index: _EvidenceIndex, part: str, container: str, *,
    same_kind: bool = False, parents: Sequence[Mapping] = (),
    declared: Sequence[str] = (), store: bool = False,
    stored_partner: str | None = None,
    partner_hits: Mapping[str, tuple[tuple[int, int], ...]] | None = None,
    direct: Callable[[_PreparedTurn | None], bool] | None = None,
) -> _Assessment:
    """Prove directional claims on complete evidence. Tags cannot supply missing endpoints.
    Unsafe corrections veto the whole question, including those in supporting quotes."""
    p, c = _norm_anchor_key(part), _norm_anchor_key(container)
    if not p or not c or p == c or not all(map(_has_word_char, (p, c))):
        return _Assessment(_Outcome.HOLD, "invalid endpoints")
    pair = {p, c}
    parent_names = {_norm_anchor_key(row["name"]) for row in parents}
    cues = frozenset(t for label in declared for t in _raw_token_seq(label))
    endpoint_cues = cues | _raw_tokens(p) | _raw_tokens(c)
    zero_cues = (_FOLLOWUP_CONTEST_CUES | cues | _ENTITLEMENT_OBJECT_NOUNS | _BENIGN_ZERO_MASS_METRICS
                 | {"plans", "tiers", "hosts", "entitlements", "licences", "access"})
    turns = index.turns
    selected: set[int] = set()
    required: list[str] = []
    contested = False
    evidence: list[str] = []
    raw: list[str] = []
    possessive = not declared and not same_kind and p.startswith(c + "'s ")
    # Bound work before inspecting large messages repeatedly for each candidate.
    anchored: set[int] = set()
    if turns is not None:
        for name in pair:
            anchored.update(_turns_matching_anchor(name, turns, index.cache))
        if partner_hits:
            anchored.update(i for i, turn in enumerate(turns) if turn.raw_turn in partner_hits)
        if anchored and not _turns_fit_budget([turns[i].raw_turn for i in sorted(anchored)]):
            return _Assessment(_Outcome.HOLD, "passage budget")

    def classify(text: str, tagged: bool) -> tuple[bool, bool, bool]:
        norm = _norm_ws_fold(text)

        def present(name: str, key: str) -> bool:
            if name == stored_partner:
                return bool(partner_hits and text in partner_hits)
            return _contains_anchor_precomputed(norm, key)

        has_p, has_c = present(part, p), present(container, c)
        others = index.mentions(text) - pair
        if (not (declared or tagged) and has_p and has_c and others and others <= parent_names
                and (evidence or raw) and _fronted_affirmation(text, others, c, p)):
            return False, False, False
        other_tuple = tuple(sorted(others))
        non_parent = tuple(sorted(others - parent_names))
        correction = prior_unanchored_local = False
        for sc, sd, owner in _scoped_sentences(text, others, owned=pair):
            headed = owner is not None
            sc_seq = _raw_token_seq(_CORRECTION_PREFIX_RE.sub("", sc))
            tokens = frozenset(sc_seq)
            anaphoric = bool(tokens & _PART_REF_ANAPHORA)
            sc_others = index.mentions(sc) - pair
            alternatives = sc_others & parent_names
            sc_has_p = owner == p or (has_p and (bool(_endpoint_spans_by_tokens(sc, part))
                                      if part == stored_partner else _contains_anchor(sc, p)))
            sc_has_c = owner == c or (has_c and _contains_anchor(sc, c))
            # Unheaded omissions and object lists need a direct governing outsider.
            if (not (headed or tagged or declared) and sc_has_p and sc_others
                    and (tokens & _OMISSION_VERBS or (tokens & {"or", "nor"} and (
                        _is_other_container_exclusion(sc_seq, p, c) or ("neither" in tokens and tokens & _FAST_VERB_CUES))))
                    and len(_split_clauses(sc)) == 1
                    and any(_outsider_owns_sentence(sc, n, pair) for n in sc_others
                            if any(a == 0 for a, _ in _contiguous_entity_spans(sc_seq, n)))):
                continue
            exclusive = bool(alternatives and tokens & _PARENT_EXCLUSIVITY)
            current_only = (exclusive and sc_has_c and _entity_has_exclusivity(sc_seq, (c,))
                            and not _entity_has_exclusivity(sc_seq, alternatives)
                            and _without_entities(sc_seq, (*alternatives, c)) <= _PURE_PARENT_WORDS)
            parent_contrast = (exclusive and not current_only) or bool(
                alternatives and _is_parent_substitution(sc_seq, alternatives, c))
            follow_others = non_parent if parent_contrast else other_tuple
            # A demonstrative truth check refers to the preceding local statement.
            if (prior_unanchored_local and not (headed or sc_has_p or sc_has_c)
                    and tokens & {"that", "this"} and tokens & _TRUTH_CHECK_CUES
                    and tokens <= _TRUTH_CHECK_CUES | _FOLLOWUP_ELLIPTICAL_ALLOWED | {"the"}):
                continue
            linked = sc_has_p or sc_has_c or (anaphoric and (not sc_others or tagged))
            extra = endpoint_cues if sc_has_p and sc_has_c else cues
            unanchored_zero = not sc_others and not tokens.isdisjoint(zero_cues)
            if (linked or tagged or unanchored_zero) and _zero_contests(sc, sc_seq, extra):
                correction = True
                break
            if (linked and tokens & _CONCESSIVE_SUBORDINATORS
                    and (tokens & (_STRICT_CONCESSIVE_CUES | cues) or (sc_has_p and sc_has_c))):
                correction = True
                break
            if alternatives and ((sc_others <= alternatives and _exclusive_parent_fragment(sc_seq, alternatives, c))
                    or any(_exclusive_parent_fragment(ctoks, alternatives, c)
                           for cl, ctoks in _split_clauses_with_tokens(sc)
                           if index.mentions(cl) & alternatives and index.mentions(cl).isdisjoint(non_parent))):
                correction = True
            elif possessive and has_p:
                correction = _possessive_clause_is_contested(sc, sd, part, container)
            elif has_c and not has_p and not declared:
                if sc_has_c:
                    clauses = _split_clauses(sc)
                    correction = ((headed or parent_contrast) and index.follows(sc + sd, cues, follow_others)) or any(
                        _clause_has_contest_signal(cl, sd, container=c, allow_bare_fragment=len(clauses) == 1)
                        for cl in clauses if not (index.mentions(cl) - pair)
                        and not (current_only and _without_entities(_raw_token_seq(cl), (c,))
                                 <= _PARENT_EXCLUSIVITY | _FOCUS_PREFIX))
                if not headed and not correction:
                    correction = (
                        (not sc_has_c and index.follows(sc + sd, cues, follow_others))
                        or (not current_only and _starts_with_opener(_norm_ws_fold(sc), _ELLIPTICAL_CONTINUATION_OPENERS))
                        or (sc_has_c and tagged and _sentence_is_contested(sc, sd))
                        or (_cand_sentence_relates_to_part(sc, sd, tokens)
                            and (sc_has_c or bool(tokens & _FOLLOWUP_CONTEST_CUES))))
            else:
                signal = _sentence_is_contested(sc, sd) or _has_entitlement_restriction(tokens, sc)
                destination_cue = bool(declared and tokens & (_FOLLOWUP_CONTEST_CUES | _FOLLOWUP_REMOVAL_STOPS | cues))
                correction = index.follows(sc + sd, cues, follow_others) or (
                    signal and (sc_has_p or tagged or (sc_has_c and (anaphoric or destination_cue))))
                # An explicit anaphoric denial can mention an outsider as its object.
                if not correction and sc_others and anaphoric:
                    correction = _followup_has_contest_signal(sc, sd, cues)
            if correction:
                break
            prior_unanchored_local = not (headed or sc_has_p or sc_has_c)
        if possessive and has_p:
            return True, correction, bool(others - parent_names)
        if (others and not correction and not (has_p and has_c)
                and not (has_p and others <= parent_names)):
            # A child mention is not evidence about the child's parent.
            return False, False, False
        if not declared and has_c and not has_p and not correction:
            return False, False, False
        relevant = tagged or has_p or (has_c and declared) or correction
        return bool(relevant), correction, bool(others - parent_names)

    for i, item in index.items.items():
        tags = {_norm_anchor_key(n) for n in _iter_names(item.get("about_entities"))}
        tagged = bool(tags & pair)
        quote = str(item.get("quote") or "")
        fields = tuple(dict.fromkeys(str(item.get(k) or "") for k in ("content", "quote")))
        roles = [classify(t, tagged) for t in fields if t.strip()]
        if not any(role[0] for role in roles):
            if (not declared and not any(index.mentions(t) - pair for t in fields)
                    and any(_contains_anchor(t, c) for t in fields)):
                selected.add(i)
            continue
        # A support quote can omit the child named in its enclosing
        # assertion. It must not reintroduce a child-only assertion into
        # a question about that child's parent and grandparent.
        outsiders = set().union(*(index.mentions(t) for t in fields)) - pair - parent_names
        if outsiders:
            if any(role[1] for role in roles):
                return _Assessment(_Outcome.HOLD, "isolated correction")
            if not any(_contains_anchor(t, p) and _contains_anchor(t, c) for t in fields):
                continue
        selected.add(i)
        if quote.strip():
            required.append(quote)
        if any(role[1] for role in roles):
            contested = True
            if not quote.strip():
                required.extend(t for t in fields if t.strip())
        evidence.extend(t for t in fields if t.strip())

    if turns is not None:
        for q in required:
            anchored.update(_turns_matching_anchor(_norm_anchor_key(q), turns, index.cache))
        for i, turn in enumerate(turns):
            if i not in anchored and not index.potential_followup(turn):
                continue
            relevant, correction, outsider = classify(turn.raw_turn, False)
            if not relevant and i not in anchored:
                continue
            if not relevant and outsider is False and index.mentions(turn.raw_turn) - pair:
                continue
            if correction and outsider:
                return _Assessment(_Outcome.HOLD, "isolated correction")
            contested |= correction
            raw.append(turn.raw_turn)
        # ⛔ An EMPTY selected set is not a budget overflow: `_turns_fit_budget([])`
        # is False, so treating it as one reported "passage budget" instead of the
        # truthful "no complete source passage within budget". Only a NON-EMPTY set
        # can exceed the budget.
        if raw and not _turns_fit_budget(raw):
            return _Assessment(_Outcome.HOLD, "passage budget")
    passage = _choice_passage(index.batch, selected, [] if turns is not None else None,
                              selected_turns=raw, anchors=[part, container], required_quotes=required)
    if passage is None:
        return _Assessment(_Outcome.HOLD, "no complete source passage within budget")
    units = tuple(json.loads(line) for line in passage.split("\n"))

    def locations(name: str) -> tuple[tuple[int, int, int], ...]:
        if name == stored_partner:
            return tuple((i, a, b) for i, unit in enumerate(units)
                         for a, b in (partner_hits or {}).get(unit, ()))
        return tuple((i, a, b) for i, unit in enumerate(units)
                     for a, b in _endpoint_spans(unit, name))

    left, right = locations(part), locations(container)
    spans = left + right
    # Only a store-backed parent question may ask about an unnamed endpoint.
    if not left or (not right and (declared or not store)):
        return _Assessment(_Outcome.HOLD, "missing endpoint")
    single = next((pt for pt in turns or () if pt.raw_turn == units[0]), None) if len(units) == 1 else None
    cue = None
    both = [u for u in units if _contains_anchor(u, p) and _contains_anchor(u, c)]
    if len(both) > 1:
        contested = True
    if not declared and not store and len(units) == 1 and both:
        tokens = _raw_token_seq(both[0])
        if len(tokens) == 3 and tokens[1] in _NEG_EXCLUSION_VERBS:
            return _Assessment(_Outcome.HOLD, "explicit exclusion")
    if not store and not contested:
        if direct is not None:
            if direct(single):
                cue = declared[0]
        elif possessive:
            if any(_contains_anchor(_positive_item_text(index.items[i], source_sentences=index.keys), p)
                   for i in selected):
                cue = "possessive"
        else:
            # Never infer a cue from an omitted item or a sentence verified
            # in an unrelated turn. Positive and negative evidence share scope.
            scoped = {"entities": index.batch.get("entities") or (),
                      "points": [index.items[i] for i in sorted(selected)]}
            record = {"name": part, "items": range(len(selected))}

            def direction(child: str, parent: str) -> str | None:
                return _states_containment(
                    scoped, record, child, parent, same_kind=same_kind,
                    require_named_container=len(parents) > 1, source_sent_keys=index.keys,
                    source_turn=single)
            cue = direction(part, container)
            if not same_kind and len(parents) > 1:
                reuse = {i for i in selected if _raw_tokens(
                    _positive_item_text(index.items[i], source_sentences=index.keys)) & REUSE_CUES}
                matches = _disjoint_reuse_containers(
                    parents, part, selected, index.items, reuse, None, index.keys,
                    source_turn=single, sibling_items=selected)
                if len(matches) >= 2 and c in {_norm_anchor_key(row["name"]) for row in matches}:
                    cue = "reuse"
            reverse = direction(container, part)
            if reverse and not cue:
                return _Assessment(_Outcome.HOLD, "all candidates contradict stated containment direction")
            if reverse:
                cue = None
            if cue in _CROSS_KIND_DELIVERY_CUES and not any(
                not (tags := {_norm_anchor_key(n) for n in _iter_names(index.items[i].get("about_entities"))})
                or pair <= tags for i in selected
            ):
                cue = None
    if cue and not possessive and not any(
        i != j or b <= x or y <= a for i, a, b in left for j, x, y in right
    ):
        cue = None
    if cue:
        return _Assessment(_Outcome.PROVEN, "directional", passage, cue, units, tuple(required), spans)
    if any(index.mentions(unit) - pair - parent_names for unit in units):
        return _Assessment(_Outcome.HOLD, "isolated passage")
    if not declared and not store:
        relevant_tokens = _raw_tokens(" ".join((*units, *evidence)))
        if any(_is_peer_default_pair(row.get("container_kind"), row.get("part_kind"))
               for row in parents) and not contested:
            return _Assessment(_Outcome.HOLD, "same-kind peers")
        # Repetition, punctuation, and reuse modifiers cannot establish relevance.
        # Non-space-delimited containment stems only open verification, never proof.
        if not (possessive or relevant_tokens & _RELATION_CUES
                or any(stem in u for u in units for stem in ("포함", "包含", "含ま"))):
            return _Assessment(_Outcome.HOLD, "no document-context evidence")
    stored_spans = left if part == stored_partner else right if container == stored_partner else ()
    return _Assessment(_Outcome.DEFER, "uncertain", passage, None, units, tuple(required), spans, stored_spans)


def _disjoint_reuse_containers(
    cross_cands: Sequence[Mapping],
    part_name: object,
    shared_set: set[int],
    item_texts: Mapping[int, Mapping],
    reuse_items: set[int],
    source_turns: Sequence[str] | None,
    source_sent_keys: frozenset[str] | None,
    *,
    source_turn: _PreparedTurn | None = None,
    sibling_items: AbstractSet[int] = frozenset(),
) -> list[Mapping]:
    if len(cross_cands) < 2 or not (shared_set & reuse_items):
        return []
    active_verbs = frozenset({
        "use", "uses", "share", "shares",
        "include", "includes", "contain", "contains",
        "comprise", "comprises", "consume", "consumes",
    })
    passive_verbs = frozenset({
        "shared", "reused", "used", "consumed", "included", "contained",
    })
    passive_aux = frozenset({"is", "are"})
    subj_fillers = frozenset({"both", "all", "and", "each", "the", "our", "their"})
    obj_fillers = frozenset({"the", "same", "common", "shared"})
    part_norm = _norm_anchor_key(part_name)
    cand_norms_reuse = [
        na for c in cross_cands if (na := _norm_anchor_key(c.get("name"))) and _has_word_char(na)
    ]
    matched_folds: set[str] = set()
    for idx in sorted(shared_set & reuse_items):
        item_obj = item_texts.get(idx)
        if item_obj is None:
            continue
        text_val = _positive_item_text(item_obj, source_turns, source_sentences=source_sent_keys)
        if not text_val or _has_framed_quote(text_val) or _is_question_text(text_val):
            continue
        sibling_unsafe = False
        for s_item_idx in sibling_items:
            if s_item_idx == idx:
                continue
            sib_it = item_texts.get(s_item_idx)
            if not sib_it:
                continue
            for fn in ("quote", "content"):
                sval = str(sib_it.get(fn) or "")
                if not sval:
                    continue
                for lsc, lsd in _split_sentences(sval, initialism_boundaries=True):
                    if not lsc.strip():
                        continue
                    lsc_norm = _norm_ws_fold(lsc)
                    lstoks = frozenset(_raw_token_seq(lsc))
                    mentions_p = bool(part_norm and _contains_anchor_precomputed(lsc_norm, part_norm))
                    mentions_c_anaph = bool(lstoks & _PART_REF_ANAPHORA) and any(
                        _contains_anchor_precomputed(lsc_norm, cn) for cn in cand_norms_reuse
                    )
                    if (mentions_p or mentions_c_anaph) and _reuse_trailing_sentence_is_unsafe(
                        lsc, lsd, lstoks,
                        endpoint_norms=[part_norm, *cand_norms_reuse],
                    ):
                        sibling_unsafe = True
                        break
                if sibling_unsafe:
                    break
            if sibling_unsafe:
                break
        if sibling_unsafe:
            continue
        item_sents = [
            (sc, sd, _raw_token_seq(sc))
            for sc, sd in _split_sentences(text_val, initialism_boundaries=True)
            if sc.strip()
        ]
        reuse_ep_norms = [part_norm, *cand_norms_reuse]
        item_matched: set[str] = set()
        for s_idx, (chunk, delim, stoks) in enumerate(item_sents):
            if (_is_question_text(delim) or _is_question_text(chunk)
                    or _has_framed_quote(chunk) or _MULTICLAUSE_COORD_RE.search(chunk)):
                continue
            before_src, after_src = _source_surrounding_sentences(chunk, delim, source_turn)
            if any(
                _preceding_sentence_is_unsafe(
                    lc, ld, _norm_ws_fold(lc), lt, part_name, cand_norms_reuse,
                )
                for lc, ld, lt in item_sents[:s_idx]
            ) or any(
                _preceding_sentence_is_unsafe(
                    sc, sd, sc_norm, _raw_token_seq(sc), part_name, cand_norms_reuse,
                )
                for sc, sd, sc_norm, _st in before_src
            ) or any(
                _reuse_trailing_sentence_is_unsafe(
                    lc, ld, set(lt), endpoint_norms=reuse_ep_norms,
                )
                for lc, ld, lt in item_sents[s_idx + 1:]
            ) or any(
                _reuse_trailing_sentence_is_unsafe(
                    sc, sd, lstoks, endpoint_norms=reuse_ep_norms,
                )
                for sc, sd, _sn, lstoks in after_src
            ):
                continue
            stoks = _fast_claim_tokens(chunk, stoks, reuse_ep_norms)
            if not stoks:
                continue
            p_spans = _contiguous_entity_spans(stoks, part_name)
            if not p_spans:
                continue
            cand_rows = [
                (_fold(c["name"]), spans)
                for c in cross_cands
                if (spans := _contiguous_entity_spans(stoks, c["name"]))
            ]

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
                    not tail or _incidental_zero_tail(tail)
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
                    for _sc, _sd, st in item_sents
                    if (st
                        and _contiguous_entity_spans(st, part_name)
                        and _contiguous_entity_spans(st, cand_name_by_fold[cf]))
                ) >= 2
                for cf in item_matched
            ):
                continue
            matched_folds.update(item_matched)
    return [c for c in cross_cands if _fold(c["name"]) in matched_folds][:MAX_CHOICE_CANDIDATES]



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
    """Bind independent parent claims separately. Hold mere co-mentions.
    Stored parents require an answered choice even for a singleton (#15701).
    Skip them when the document already supplies a containment edge."""
    by_name = {_fold(e.get("name")): e for e in entities}
    prepared_turns: Sequence[_PreparedTurn] | None = (
        _prepared_turns
        if _prepared_turns is not None
        else (_prepare_source_turns(source_turns) if source_turns is not None else None)
    )
    source_sent_keys: frozenset[str] | None = (
        _source_sent_keys
        if _source_sent_keys is not None
        else (
            frozenset().union(*(pt.sentence_keys for pt in prepared_turns))
            if prepared_turns is not None else None
        )
    )
    anchor_turn_cache: dict[str, frozenset[int]] = (
        _anchor_turn_cache if _anchor_turn_cache is not None else {}
    )
    out: list[Connection] = []
    emitted = _existing_edges(embed_list)
    preexisting_containment: set[tuple[str, str]] = {
        (edge[0], edge[1])
        if _containment_orientation(edge[2]) == CONTAINER_FIRST
        else (edge[1], edge[0])
        for edge in emitted
        if _containment_orientation(edge[2]) is not None
    }

    index = _EvidenceIndex(embed_list, entities, prepared_turns if source_turns is not None else None, anchor_turn_cache, source_sent_keys)
    pending: list[tuple[Mapping, list[dict], _Assessment, dict]] = []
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
        offered = candidates[:MAX_CHOICE_CANDIDATES]
        name = str(part["name"])
        if any(_fold(c["name"]) == NONE for c in offered):
            stats["held"] += 1
            if store_backed:
                stats["store_parents_held"] = int(stats.get("store_parents_held") or 0) + 1
            out.append(Connection(family=FAMILY_PART_OF, src=name, dst="", predicate="",
                                  band="held", rung="held", candidates=offered,
                                  evidence="conflicting choice label: a candidate name matches `none`"))
            continue
        deferred: list[tuple[dict, _Assessment]] = []
        proven = False
        for candidate in offered:
            same = _kind_matches(candidate["container_kind"], candidate["part_kind"])
            assessment = _assess_containment_pair(
                index, name, str(candidate["name"]), same_kind=same,
                parents=candidates, store=store_backed)
            if assessment.outcome is _Outcome.PROVEN:
                pending.append((part, [candidate], assessment, {}))
                proven = True
            elif assessment.outcome is _Outcome.DEFER:
                deferred.append((candidate, assessment))
        if not deferred and not proven:
            pending.append((part, offered, assessment, {}))
        # Two independent assertions can share a single point or source
        # message. Identify them before combining alternatives into a choice.
        separate = False
        if not store_backed and len(deferred) > 1:
            shared = {frozenset(part.get("items") or ()) &
                      frozenset(by_name[_fold(c["name"])].get("items") or ())
                      for c, _ in deferred if c["shared_items"]}
            # Count distinct supporting parents across the entire passage.
            # Changing the boundary between messages must not turn two
            # assertions into a forced choice between their parents.
            units = tuple(dict.fromkeys(u for _, a in deferred for u in a.units))
            mentions = [(u, len(_endpoint_spans(u, name))) for u in units]
            supported = {
                c["name"] for c, _ in deferred
                if any(n and _contains_anchor(u, c["name"])
                       and (c["shared_items"] or _raw_tokens(u) & _FOLLOWUP_CONTEST_CUES)
                       for u, n in mentions)
            }
            separate = len(shared) > 1 or (len(supported) > 1 and sum(n for _, n in mentions) > 1)
        groups: dict[tuple[str, str], list[dict]] = {}
        for candidate, result in deferred:
            key = (result.passage or "", candidate["name"] if separate else "")
            groups.setdefault(key, []).append(candidate)
        for (passage, _), group in groups.items():
            iid = f"part_of:{name}"
            if len(groups) > 1:
                iid = "part_of:" + json.dumps([name, group[0]["name"]], ensure_ascii=False)
            details = ", ".join(
                f"{_one_line(c['name'])} ({_one_line(c['kind'])})"
                + (f" — {_one_line(c['summary'])}" if c.get("summary") else "")
                for c in group)
            text = (f"Endpoints: {json.dumps([name], ensure_ascii=False)}\n"
                    + (f"Source endpoints: {json.dumps([name], ensure_ascii=False)}\n"
                       if store_backed else "")
                    + f"Element (potential part): {_one_line(name)} ({_one_line(part['kind'])})\n"
                    + f"Source passage:\n{passage}\n"
                    + ("Candidate EXISTING parent(s) already in the graph: " if store_backed else
                       "Candidate parent(s) that might contain or include this element: ")
                    + details)
            question = {"item_id": iid, "text": text, "offered": [c["name"] for c in group] + [NONE]}
            pending.append((part, group, next(a for c, a in deferred if c is group[0]), question))

    answers = iter(_ask_many([q for _, _, _, q in pending if q], decider=decider,
                             escalate=escalate, confirm=confirm))
    for part, group, assessment, question in pending:
        part_name = str(part["name"])
        store_backed = group[0].get("source") == SOURCE_STORE
        cue_used = assessment.cue
        if question:
            answer, rung_name, choice_meta = next(answers)
            band_name = "choice"
        else:
            answer = group[0]["name"] if assessment.outcome is _Outcome.PROVEN else None
            rung_name, choice_meta = "band" if answer else "held", {}
            band_name = "band_reuse" if cue_used == "reuse" else "band"
        cand = next((c for c in group if c["name"] == answer), None)
        if cand is None:
            stats["held"] += 1
            if store_backed:
                stats["store_parents_held"] = int(stats.get("store_parents_held") or 0) + 1
            out.append(Connection(
                family=FAMILY_PART_OF, src=part_name, dst="", predicate="",
                band="held", rung=rung_name, candidates=group, choice=choice_meta,
                evidence=("the closed choice returned none" if answer == NONE else
                          "no document-context evidence: " + assessment.reason)))
            continue
        container = str(cand["name"])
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
                   if cue_used == "reuse" and not store_id else "")),
            candidates=group,
            choice=choice_meta, extra=extra))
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

CONTAINMENT_CUES: frozenset[str] = frozenset({"inside", "within", "contained"})

CONTAINMENT_CUES_ANCHORED: frozenset[str] = frozenset({
    "includes", "include", "included", "comprise", "comprises", "comprised",
    "consists", "consisting", "composed", "comprising", "belongs", "belong",
    "contains", "contain", "haspart", "partof", "part",
})

CONTAINMENT_POSSESSIVE_CUES: frozenset[str] = frozenset({"has", "have"})


_RELATION_CUES = (
    _FAST_VERB_CUES | CONTAINMENT_CUES | CONTAINMENT_CUES_ANCHORED | CONTAINMENT_POSSESSIVE_CUES
    | _ENTITLEMENT_STANDALONE_WORDS | _ENTITLEMENT_REQUIRE_VERBS | _NEG_EXCLUSION_VERBS
    | {"shipping", "without", "use", "uses", "reuse", "reused", "consumed", "shares", "share"}
)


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
    """Use canonical predicates for ordered endpoint kinds sharing an item.
    Require proof even for a singleton. Ambiguity and named stored partners
    require an answered choice over declared labels and NONE (#15701)."""
    if declared is None:
        declared = declared_relation_pairs() or {}
    emitted = _existing_edges(embed_list)
    batch_folds = {_fold(e.get("name")) for e in entities}
    # Compare per-item runs in the same case-sensitive token space, ignoring
    # punctuation but preserving function words. A single word needs evidence
    # of case beyond sentence-initial capitalization (#15701).
    content = {str(item.get("content") or "") for _, item in _batch_items(embed_list)}
    sources = {str(t or "") for t in source_turns or () if store_entities} - content

    folded = {text: _fold_apostrophes(text) for text in content | sources} if store_entities else {}

    @cache
    def tokenized(text: str) -> list[tuple[str, int, int]]:
        return _cased_token_spans(text)

    def mentions(texts: set[str], name: str) -> dict[str, tuple[tuple[int, int], ...]]:
        # Every case-exact run contains its longest token. Reject misses
        # before tokenizing potentially hundreds of unrelated source turns.
        key = max((word for word, _, _ in _cased_token_spans(name)), key=len, default="")
        return {text: tuple(spans) for text in texts if key and key in folded[text]
                and (spans := _endpoint_spans_by_tokens(text, name, tokenized(text)))}

    stored_hits: dict[str, dict[str, tuple[tuple[int, int], ...]]] = {}

    pairs: list[tuple[Mapping, Mapping, bool]] = []
    seen: set[frozenset[str]] = set()
    partners: list[tuple[Mapping, bool]] = [
        (b, False) for b in entities]
    for stored in store_entities or ():
        if not isinstance(stored, Mapping):
            continue
        fold = _fold(stored.get("name"))
        name = str(stored.get("name") or "")
        if not fold or fold in batch_folds:
            continue
        hits = mentions(content, name)
        if not hits:
            continue
        # A model paraphrase can nominate a candidate, but only a source
        # occurrence can license a quote. Keep offsets in the original unit.
        stored_hits[name] = hits | mentions(sources, name)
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
    prepared_turns: Sequence[_PreparedTurn] | None = (
        _prepared_turns
        if _prepared_turns is not None
        else (_prepare_source_turns(source_turns) if source_turns is not None else None)
    )
    source_sent_keys: frozenset[str] | None = (
        _source_sent_keys
        if _source_sent_keys is not None
        else (
            frozenset().union(*(pt.sentence_keys for pt in prepared_turns))
            if prepared_turns is not None else None
        )
    )
    anchor_turn_cache: dict[str, frozenset[int]] = (
        _anchor_turn_cache if _anchor_turn_cache is not None else {}
    )
    index = _EvidenceIndex(embed_list, entities, prepared_turns if source_turns is not None else None, anchor_turn_cache, source_sent_keys)
    def _states_declared_directly(
        src_name: str,
        dst_name: str,
        pred_name: str,
        shared: set[int],
        *,
        source_turn: _PreparedTurn | None = None,
    ) -> bool:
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
            val = _positive_item_text(item_obj, source_turns, source_sentences=source_sent_keys)
            if not val or _has_framed_quote(val) or _is_question_text(val):
                continue
            non_empty_sents = [(sc, sd) for sc, sd in _split_sentences(
                val, initialism_boundaries=True) if sc.strip()]
            decl_norms = [a for a in (_norm_anchor_key(src_name), _norm_anchor_key(dst_name)) if a]
            dst_norms_list = [a for a in (_norm_anchor_key(dst_name),) if a]
            for s_idx, (chunk, delim) in enumerate(non_empty_sents):
                before_src, after_src = _source_surrounding_sentences(chunk, delim, source_turn)
                if any(
                    _preceding_sentence_is_unsafe(
                        lc, ld, _norm_ws_fold(lc), _raw_token_seq(lc), src_name, dst_norms_list,
                    )
                    for lc, ld in non_empty_sents[:s_idx]
                ) or any(
                    _preceding_sentence_is_unsafe(
                        sc, sd, sc_norm, _raw_token_seq(sc), src_name, dst_norms_list,
                    )
                    for sc, sd, sc_norm, _st in before_src
                ) or any(
                    _trailing_sentence_is_unsafe(
                        lc, ld, _norm_ws_fold(lc), frozenset(_raw_token_seq(lc)), decl_norms,
                    )
                    for lc, ld in non_empty_sents[s_idx + 1:]
                ) or any(
                    _trailing_sentence_is_unsafe(sc, sd, sc_norm, stoks, decl_norms)
                    for sc, sd, sc_norm, stoks in after_src
                ):
                    continue
                if (_is_question_text(delim) or _is_question_text(chunk)
                        or _has_framed_quote(chunk) or "," in chunk):
                    continue
                toks = _fast_claim_tokens(chunk, _raw_token_seq(chunk), (src_name, dst_name))
                if not toks or _has_entitlement_restriction(toks, chunk) or not _CLAUSE_QUALIFIER_WORDS.isdisjoint(toks):
                    continue
                s_spans = _contiguous_entity_spans(toks, src_name)
                d_spans = _contiguous_entity_spans(toks, dst_name)
                if not (s_spans and d_spans):
                    continue
                for pv in variants:
                    pv_len = len(pv)
                    for p0 in range(len(toks) - pv_len + 1):
                        if toks[p0:p0 + pv_len] != pv:
                            continue
                        p1 = p0 + pv_len
                        if (any(se == p0 and all(t in {"the", "a", "an", "our"} for t in toks[:ss])
                                for ss, se in s_spans)
                                and any(ds >= p1
                                        and all(t in {"the", "a", "an", "its", "our", "their"}
                                                for t in toks[p1:ds])
                                        and (de == len(toks) or _incidental_zero_tail(toks[de:]))
                                        for ds, de in d_spans)):
                            return True
        return False

    pending: list[tuple] = []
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
        src_kind = a.get("kind") if forward else b.get("kind")
        dst_kind = b.get("kind") if forward else a.get("kind")
        result = _assess_containment_pair(
            index, src, dst, declared=offered, store=from_store,
            stored_partner=b["name"] if from_store else None,
            partner_hits=stored_hits.get(b["name"]) if from_store else None,
            direct=lambda pt, offered=offered, src=src, dst=dst, both_items=both_items: len(offered) == 1 and _states_declared_directly(
                src, dst, offered[0], both_items, source_turn=pt))
        question = {}
        if result.outcome is _Outcome.DEFER:
            endpoints: list[Any] = [src, dst]
            if from_store:
                endpoints[1 if forward else 0] = {
                    "stored": b["name"],
                    "spans": [(unit + 1, start, end) for unit, start, end in result.stored_spans],
                }
            question = {
                "item_id": f"declared:{src}->{dst}",
                "text": (f"Endpoints: {json.dumps(endpoints, ensure_ascii=False)}\n"
                         f"Relation: {_one_line(src)} ({_one_line(src_kind)}) -> {_one_line(dst)} ({_one_line(dst_kind)}) are stated together.\n"
                         f"Source passage:\n{result.passage}\n"
                         f"Which declared relation holds from {_one_line(src)} to {_one_line(dst)}?"),
                "offered": [*offered, NONE],
            }
        pending.append((a, b, src, dst, from_store, offered, result, question))

    answers = iter(_ask_many([row[-1] for row in pending if row[-1]], decider=decider,
                             escalate=escalate, confirm=confirm))
    for a, b, src, dst, from_store, offered, result, question in pending:
        pair_key = (_fold(src), _fold(dst))
        if result.outcome is _Outcome.PROVEN:
            predicate, band, rung, choice = offered[0], "band", "band", {}
        else:
            answer, rung, choice = next(answers) if question else (None, "held", {})
            if answer is None or answer == NONE:
                stats["held"] += 1
                if from_store:
                    stats["store_partners_held"] = int(stats.get("store_partners_held") or 0) + 1
                out.append(Connection(
                    family=FAMILY_DECLARED, src=src, dst=dst, predicate="", band="held",
                    rung=rung, evidence=result.reason if not question else "no declared choice",
                    choice=choice, extra={"declared": offered}))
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
                    *, constraints: Sequence[Any] | None = None) -> list[dict]:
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

    Pairs are deduped on the unordered CONTENT pair, so a pair found by two
    generators is asked once. Order matters: :func:`triage_pairs` bounds its work
    globally, so the strongest generator's pairs are reached first and a truncation
    falls on the weakest — and the truncation is REPORTED (``pairs_truncated``),
    never silent.
    """
    rows = _rows_with_kinds(embed_list, entities)
    if len(rows) < 2:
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
    # A single document can require many pair-level cardinality lookups.
    # Share its catalog across those lookups, never across dispatches.
    @cache
    def pair_relations():
        from .declared_relations import declared_relations

        return declared_relations()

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
                    defer_to=collected, stage1=stage1, pair_relations=pair_relations)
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
                        stage1=stage1, pair_relations=pair_relations)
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
                    precomputed=answer, stage1=stage1, pair_relations=pair_relations)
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
      with it (``no longer``), so the pair's answers reduce to the same set.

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


def _localised_refutation(answer_a: frozenset[str],
                          answer_b: frozenset[str],
                          cue_a: frozenset[str],
                          cue_b: frozenset[str]) -> tuple[bool, frozenset[str]]:
    """Whether two answers are ONE answer with a refutation, and the cue(s) that say so.

    ⛔ This is the ONLY thing a token set can decide about contradiction, and the
    rule is narrow on purpose: remove each side's NEGATION cues
    (:data:`NEGATION_CUES` — the declared refutation set minus the manner/preference
    adverbs) and the REMAINDERS must be EQUAL, with the cue on
    exactly ONE side (a cue on both sides is one statement spelled two ways —
    *"not cheap"* / *"fails to be cheap"* — a restatement, not a rebuttal).
    *"The battery is replaceable"* vs *"The battery is not replaceable"* leaves
    ``{}`` on both sides ⇒ ``contradiction``.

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
    if (answer_a - cues) != (answer_b - cues):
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
    replaceable"* reduces to the SAME remainder on both sides (``{'battery',
    'replaceable'}``) ⇒ ``True``. ⛔ The test is remainder EQUALITY, never emptiness;
    an empty remainder is refused outright below.

    ⛔ What this is NOT, measured twice by review (``#15452``): **not** the seam's
    `answer` comparison. :func:`question_scope` compares `tokens − subject_vocab −
    ANSWER_FILLER`, because a scope already knows the two sides share a subject; this
    takes raw STATEMENTS and has no subject vocabulary, so it is STRICTER. Measured
    divergence: *"Renewal is replaceable"* / *"The Acme renewal is not replaceable"*
    is ``contradiction`` inside a scope and ``False`` here. That is a known recall
    gap (with contractions, one of two named in
    `docs/evidence/15452-write-door-nand/README.md`) — it is not "the same rule"
    and must not be described as such.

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
    # alone (empty text, or `"not"`), `_localised_refutation` sees `∅ == ∅` and
    # fires — announcing a NAND between two statements that say nothing. The seam's
    # own callers cannot reach it (a scope needs two content-bearing assertions);
    # this function is public and takes caller/graph text, so it refuses here.
    if not ((frozenset(seq_a) | frozenset(seq_b)) - cue_a - cue_b):
        return False, frozenset()
    fired, cues = _localised_refutation(
        frozenset(seq_a), frozenset(seq_b), cue_a, cue_b)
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
    pair_relations: Callable[[], Sequence[Any] | None],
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
    if record.get("cardinality") is None:
        # The pack-declared arity of the RELATED EDGE, recorded as a measured signal a
        # reader and the eval can grade. ⛔ It never decides: an edge's arity is not a
        # slot's arity (#14978 review round 4, finding 2 — measured: a genuine Q3-vs-Q4
        # delivery conflict became `neutral` on the wrong reading and the conflict was
        # recorded NOWHERE). The import is defensive because this is additive and must
        # never be able to lose a capture.
        try:
            from .declared_relations import cardinality_for_entities

            _pair_names = frozenset(a.get("names") or ()) | frozenset(b.get("names") or ())
            if _pair_names:
                record["cardinality"] = cardinality_for_entities(
                    _pair_names, (scope.get("_entity_kinds") or {}),
                    pair_relations())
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
            if not _a_src and not _b_src:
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
    if budget.get("exhausted"):
        from .document_budget import DocumentBudgetExhausted
        raise DocumentBudgetExhausted("document verification stopped")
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

    prepared_turns = _prepare_source_turns(source_turns) if source_turns is not None else None
    source_sentences = (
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
            _source_sent_keys=source_sentences,
            _prepared_turns=prepared_turns,
            _anchor_turn_cache=anchor_turn_cache,
            confirm=bounded_confirm)),
        (FAMILY_DECLARED, lambda: _dispatch_declared(
            embed_list, entities, declared, decider=decider,
            escalate=bounded_escalate, stats=stats,
            store_entities=stored, source_turns=source_turns,
            _source_sent_keys=source_sentences,
            _prepared_turns=prepared_turns,
            _anchor_turn_cache=anchor_turn_cache,
            confirm=bounded_confirm)),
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
            # Share the same process-wide catalog as declared_relation_pairs.
            # Rebuilding all packs for each dispatch dominates large captures.
            from .domain_loader import _get_registry

            constraints = _declared_rules(_get_registry())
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
    try:
        scopes = nand_candidates(embed_list, entities, constraints=constraints)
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
            supersede_pairs.append({
                "superseded_content": str(verdict.get("a") or ""),
                "supersedes_by_content": str(verdict.get("b") or ""),
                "reason": str(verdict.get("evidence") or "")})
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
