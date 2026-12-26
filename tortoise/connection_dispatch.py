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
import threading
import unicodedata
from collections.abc import Callable, Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet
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
    "MAX_ESCALATE_CALLS_PER_CAPTURE",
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

#: ``#15701``/``#15635``: the per-capture ceiling on the ESCALATE rung's calls
#: (and, since ``#15834``, on Stage-2 confirmations — see below). ⛔ The default
#: ladder is escalate-only, which is the MAXIMUM-network shape
#: (``llm_choice.as_escalate`` — one call per ambiguous pair), so a batch with many
#: ambiguous pairs would otherwise spend an unbounded number of paid calls on one
#: capture. A refused escalation is ``held`` (writes nothing), never a guessed answer
#: and never a silent drop: ``stats["escalate_budget_exhausted"]`` says the ceiling
#: was reached.
#: ⛔ IT IS SHARED, and the name understates it: `#15834` routes Stage-2 confirmations
#: through :func:`_bounded_confirm` on the SAME budget dict, so this ceiling bounds
#: escalate invocations AND confirm calls TOGETHER. The receipt's
#: ``stats["escalate"]["ceiling"]["attempts"]`` is therefore the combined count and can
#: be non-zero while the escalate rung itself made zero calls — do not read it as
#: "escalate calls". Reporting the two separately is tracked as `#16103`.
#: ⛔ THE ``jev`` / DECIDER RUNG IS **NOT** COUNTED HERE. Only :func:`_bounded_escalate`
#: and :func:`_bounded_confirm` read this budget, so a capture whose ``decider`` is
#: armed pays one call per ambiguous NLI pair with no ceiling from this constant. The
#: order of magnitude: ``evals/claim-relations`` asks 78 pairs over its 83 cases, i.e.
#: ~80 calls for a capture-sized population (each eval case is its own one-pair
#: dispatch, so the figure is a population total, NOT one capture's spend).
#: Do not read this constant as the bound on a capture's paid calls.
MAX_ESCALATE_CALLS_PER_CAPTURE = 16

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

_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9'\-]+")
# _TOKEN_UNICODE_RE is compiled below alongside _CF_TRANS from Unicode category "M".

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


def _fold_for_tokenise(text: object) -> str:
    s = str(text or "")
    if s.isascii():
        return s.casefold()
    return unicodedata.normalize("NFKC", s.translate(_CF_TRANS)).casefold().translate(_APOSTROPHES)


def _tokenise(text: object) -> list[str]:
    """Canonical token sequence — shares folding, regex, and contraction expansion with :func:`_tokenise_with_spans`.

    ⛔ One pipeline, on purpose (#15645): the contraction expansion above is only worth
    having if it reaches EVERY cue consumer, and a second tokeniser is how a fix lands
    in one reader and silently not in the other (the ``#14910`` integrate-not-append
    defect). :func:`_content_tokens` filters this for answers and comparisons;
    :func:`_raw_token_seq` keeps it whole for the declared cue sets and for the
    clause reads below.
    """
    folded = _fold_for_tokenise(text)
    tok_re = _TOKEN_RE if folded.isascii() else _TOKEN_UNICODE_RE
    raw_tokens = tok_re.findall(folded)
    if "'" not in folded:
        return raw_tokens
    out: list[str] = []
    for token in raw_tokens:
        out.extend(_expand_contraction(token))
    return out


_NFKC_MARK_STARTERS: frozenset[int] = frozenset({0x0E33, 0x0EB3, 0xFF9E, 0xFF9F})


def _tokenise_with_spans(text: object) -> tuple[str, list[str], list[int]]:
    """Canonical tokenizer returning ``(raw_text, expanded_tokens, orig_start_offsets)``."""
    s = str(text or "")
    if s.isascii():
        folded = s.casefold()
        toks: list[str] = []
        starts: list[int] = []
        for m in _TOKEN_RE.finditer(folded):
            start = m.start()
            for piece in _expand_contraction(m.group(0)):
                toks.append(piece)
                starts.append(start)
        return s, toks, starts
    clusters: list[tuple[int, str]] = []
    for idx, ch in enumerate(s):
        cp = ord(ch)
        if clusters and (
            unicodedata.category(ch)[0] == "M"
            or cp in _CF_TRANS
            or 0x1160 <= cp <= 0x11FF
            or cp in _NFKC_MARK_STARTERS
        ):
            st, prev = clusters[-1]
            clusters[-1] = (st, prev + ch)
        else:
            clusters.append((idx, ch))
    folded_parts: list[str] = []
    folded_to_orig: list[int] = []
    for orig_idx, cluster in clusters:
        piece = _fold_for_tokenise(cluster)
        if piece:
            folded_parts.append(piece)
            folded_to_orig.extend([orig_idx] * len(piece))
    folded = "".join(folded_parts)
    tok_re = _TOKEN_RE if folded.isascii() else _TOKEN_UNICODE_RE
    toks = []
    starts = []
    for m in tok_re.finditer(folded):
        orig_start = folded_to_orig[m.start()]
        for piece in _expand_contraction(m.group(0)):
            toks.append(piece)
            starts.append(orig_start)
    return s, toks, starts


#: CASE-PRESERVING token pattern — the same character class as :data:`_TOKEN_RE`
#: with case intact. Used ONLY by the cross-document mention test, where the case is
#: the evidence that the word is a PROPER NOUN and therefore a name rather than the
#: ordinary noun it spells (`#15701` review): a lowercased fold made a one-word
#: container name match any use of that word in prose.
_CASED_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9'\-]+")


def _cased_tokens(text: object) -> list[str]:
    """Punctuation-dropping, function-word-keeping, CASE-KEEPING tokens."""
    return _CASED_TOKEN_RE.findall(str(text or ""))


#: Sentence terminators + line breaks — the boundary a capital stops being evidence
#: across. Declared, and deliberately narrow: it splits, it does not parse.
_SENTENCE_SPLIT_RE = re.compile(r"[.!?;]+|\n+")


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
    for chunk in _SENTENCE_SPLIT_RE.split(str(text or "")):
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


def _reuse_item_text(embed_list: Mapping, reuse_items: set[int]) -> str:
    """The batch's reuse-stating text, in :func:`_batch_items`' own index space."""
    return " ".join(
        str(item.get("quote") or item.get("content") or "").strip()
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


def _ask(
    item_id: str,
    text: str,
    offered: Sequence[str],
    *,
    decider: Callable[..., Any] | None,
    escalate: Callable[[str, str, Sequence[str]], str | None] | None,
    confirm: Callable[[str, str, Sequence[str], str], str | None] | None = None,
) -> tuple[str | None, str, dict]:
    """One closed decision, in ``#14398``'s order — ``(answer, rung, stats)``.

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
    from .llm_choice import NLI_MUTATING_LABELS, _canonical_label, is_nli_choice

    shape = str(item_id or "").split(":", 1)[0]
    is_nli = shape not in ("part_of", "declared") and is_nli_choice(offered)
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
            if (is_nli
                    and _canonical_label(answer) in NLI_MUTATING_LABELS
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
                try:
                    confirmed = confirm_fn(item_id, text, offered, answer)
                except Exception as exc:  # noqa: BLE001, RUF100 — never block a capture
                    return None, "held", {
                        **stats,
                        "stage2_confirmed": False,
                        "stage1_proposed": answer,
                        "confirm_held": True,
                        "confirm_error": type(exc).__name__,
                    }
                if confirmed in offered:
                    return confirmed, "jev", {
                        **stats,
                        "stage2_confirmed": True,
                        "stage1_proposed": answer,
                        "stage2_overridden": confirmed != answer,
                    }
                return None, "held", {
                    **stats,
                    "stage2_confirmed": False,
                    "stage1_proposed": answer,
                    "confirm_held": True,
                }
            if (not is_nli
                    and item_id.split(":", 1)[0] in ("part_of", "declared")
                    and _fold(answer) != NONE
                    and not getattr(decider, "confirms_on_write", False)):
                confirm_fn = (
                    confirm if confirm is not None
                    else getattr(escalate, "confirm_write", None)
                )
                if confirm_fn is not None:
                    try:
                        confirmed = confirm_fn(item_id, text, offered, answer)
                    except Exception as exc:  # noqa: BLE001, RUF100 — never block a capture
                        return None, "held", {
                            **stats,
                            "stage2_confirmed": False,
                            "stage1_proposed": answer,
                            "confirm_held": True,
                            "confirm_error": type(exc).__name__,
                        }
                    if confirmed in offered:
                        return confirmed, "jev", {
                            **stats,
                            "stage2_confirmed": True,
                            "stage1_proposed": answer,
                            "stage2_overridden": confirmed != answer,
                        }
                    return None, "held", {
                        **stats,
                        "stage2_confirmed": False,
                        "stage1_proposed": answer,
                        "confirm_held": True,
                    }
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
            return answer, "jev", stats
    else:
        stats = {}
    if escalate is not None:
        try:
            answer = escalate(item_id, text, offered)
        except Exception as exc:  # noqa: BLE001, RUF100 — never block a capture
            stats = {**stats, "escalation_error": type(exc).__name__}
            answer = None
        if answer in offered:
            # ⛔ A slot that EXPLICITLY declares it does not confirm
            # (`as_escalate(confirm_on_write=False)`) is held, not trusted (#15834).
            # TRI-STATE on purpose: only a literal `False` holds. A callable with no
            # marker at all is the documented caller contract (see the rung docstring)
            # and a `True` slot already ran Stage 2 inside `ask` — holding either here
            # would either break a hand-rolled rung or double-confirm a real one.
            mutating = (
                (is_nli and _canonical_label(answer) in NLI_MUTATING_LABELS)
                or (not is_nli
                    and item_id.split(":", 1)[0] in ("part_of", "declared")
                    and _fold(answer) != NONE))
            if mutating and getattr(escalate, "confirms_on_write", None) is False:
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
    "maybe", "perhaps", "probably", "usually",
    "except", "unlike", "instead", "rather",
    "separate", "separately", "optional",
    "error", "wrong", "false", "untrue", "incorrect", "unrelated",
    "denied", "refuted", "refute", "refutes", "withdrawn", "retracted",
    "deny", "denies", "dispute", "disputes", "disputed",
    "reject", "rejects", "rejected", "retract",
    "withdrew", "withdraw", "withdraws",
    "exclusive", "exclusively", "solely",
    "zero",
    "forbid", "forbids", "forbidden", "prohibit", "prohibits", "prohibited",
    "restrict", "restricts", "restricted",
    "formerly", "former", "left", "planned", "roadmap",
    "add-on", "addon", "exclude", "excludes", "excluded", "excluding",
    "lacks", "lack", "missing", "remove", "removes", "removed", "deprecated", "discontinued",
    "unavailable", "unsupported", "absent", "canceled", "cancelled",
    "disabled", "deleted", "drop", "drops", "dropped", "retired", "mistake",
    "omit", "omits", "omitted", "rumor", "allegedly",
})
_POSSESSIVE_NON_PRESENT_AUX: frozenset[str] = frozenset({
    "was", "were", "had", "been", "will", "shall",
})
_q_chars: set[str] = set(
    "?\uff1f\u061f\u00bf\u2047\u2048\u2049\ufe56\u203d\u2e2e\u037e\u2753\u2754\u2e18\U00011143"
)
_sc_chars: list[str] = []
_zero_chars: list[str] = []
_mark_cps: list[int] = []
_cf_cps: list[int] = [
    0x034F,
    *range(0x180B, 0x1810),
    *range(0xFE00, 0xFE10),
    0xE0001,
    *range(0xE0020, 0xE0080),
    *range(0xE0100, 0xE01F0),
]
for _cp in range(0x0020, 0x20000):
    _ch = chr(_cp)
    _cat = unicodedata.category(_ch)
    if _cat == "Sc":
        _sc_chars.append(_ch)
    elif _cat == "Cf":
        _cf_cps.append(_cp)
    elif _cat[0] == "M":
        _mark_cps.append(_cp)
    elif _cat == "Nd" and unicodedata.digit(_ch, -1) == 0:
        _zero_chars.append(_ch)
    elif _cat[0] in ("P", "S"):
        _name = unicodedata.name(_ch, "")
        if "QUESTION" in _name or "INTERROBANG" in _name:
            _q_chars.add(_ch)
_QUESTION_CHARS: frozenset[str] = frozenset(_q_chars)
_ZERO_CHARS_SET: frozenset[str] = frozenset(_zero_chars)
_ZERO_QUANTIFIER_RE = re.compile(
    r"(?<![.\uff0e\u066b\d\w])[" + re.escape("".join(_zero_chars)) + r"](?!(?:[.\uff0e\u066b]\d|\w))"
)
_CF_TRANS: dict[int, None] = dict.fromkeys(_cf_cps, None)
_mark_ranges: list[list[int]] = []
for _cp in _mark_cps:
    if _mark_ranges and _cp == _mark_ranges[-1][1] + 1:
        _mark_ranges[-1][1] = _cp
    else:
        _mark_ranges.append([_cp, _cp])


def _fmt_cp(cp: int) -> str:
    return f"\\u{cp:04x}" if cp < 0x10000 else f"\\U{cp:08x}"


_mark_cls = "".join(
    f"{_fmt_cp(a)}-{_fmt_cp(b)}" if a != b else _fmt_cp(a)
    for a, b in _mark_ranges
)
_TOKEN_UNICODE_RE = re.compile(rf"[^\W_](?:[^\W_]|[{_mark_cls}'\-])+")
_CURRENCY_SYM_CLS: str = re.escape("".join(_sc_chars))
_CURRENCY_SYMBOL_RE = re.compile(f"[{_CURRENCY_SYM_CLS}]")
_ISO_TIER1_CODES: str = (
    r"aed|afn|aoa|aud|awg|azn|bbd|bdt|bgn|bhd|bmd|bnd|brl|bwp|byn|bzd|cad|chf|clp|cny|czk|"
    r"djf|dkk|dzd|egp|etb|eur|fjd|fkp|gbp|ghs|gmd|gnf|gtq|gyd|hkd|hnl|htg|huf|idr|ils|inr|"
    r"iqd|isk|jmd|jod|jpy|kes|khr|kmf|kpw|krw|kwd|kyd|kzt|lkr|lrd|lyd|mga|mkd|mmk|mur|mvr|"
    r"mwk|mxn|myr|mzn|ngn|nok|npr|nzd|omr|pgk|pkr|pln|pyg|qar|rmb|rsd|rwf|sar|sbd|sek|sgd|"
    r"sle|sll|srd|syp|szl|thb|tjs|tmt|tnd|ttd|twd|tzs|uah|ugx|usd|uyu|uzs|ved|ves|vnd|vuv|"
    r"wst|xaf|xcd|xcg|xof|xpf|yer|zar|zmw|zwg|zwl"
)
_ISO_TIER2_CODES: str = (
    r"ALL|AMD|ANG|ARS|BAM|BIF|BOB|BOV|BSD|BTN|CDF|CHE|CHW|CLF|COP|COU|CRC|CUC|CUP|CVE|DOP|"
    r"ERN|GEL|GIP|HRK|IRR|KGS|LAK|LBP|LSL|MAD|MDL|MNT|MOP|MRU|MXV|NAD|NIO|PAB|PEN|RON|RUB|"
    r"SCR|SDG|SHP|SOS|SSP|STN|SVC|TOP|TRY|USN|UYI|UYW|WON|XAD|XAG|XAU|XBA|XBB|XBC|XBD|XDR|"
    r"XPD|XPT|XSU|XTS|XUA"
)
_CURRENCY_WORDS_PAT: str = (
    r"dollars?|euros?|pounds?|cents?|rupees?|yen|yuan|francs?|pesos?|riyals?|dirhams?|"
    r"rubles?|shillings?|dinars?"
)
_SIMPLE_CURRENCY_RE = re.compile(
    rf"(?:(?<![a-zA-Z])|(?<=\d[kKmMbB]))(?:{_ISO_TIER1_CODES}|{_CURRENCY_WORDS_PAT})(?![a-zA-Z])",
    re.IGNORECASE,
)
_CASE_SENSITIVE_ISO_CURRENCY_RE = re.compile(
    rf"(?:(?<![A-Za-z])(?:{_ISO_TIER2_CODES})\s*\d"
    r"|(?<![A-Za-z])PHP\s*(?:\d{2,}|\d,\d{3})"
    rf"|\d[kKmMbB]?\s*(?:{_ISO_TIER2_CODES}|PHP)(?![A-Za-z]))",
)
_ALL_CURRENCY_MATCH_RE = re.compile(
    rf"[{_CURRENCY_SYM_CLS}]"
    rf"|(?i:(?:(?<![a-zA-Z])|(?<=\d[kKmMbB]))(?:{_ISO_TIER1_CODES}|{_CURRENCY_WORDS_PAT})(?![a-zA-Z]))"
    rf"|(?<![A-Za-z])(?:{_ISO_TIER2_CODES})\s*\d"
    r"|(?<![A-Za-z])PHP\s*(?:\d{2,}|\d,\d{3})"
    rf"|\d[kKmMbB]?\s*(?:{_ISO_TIER2_CODES}|PHP)(?![A-Za-z])",
)


def _count_currency_matches(text: str) -> int:
    raw = str(text or "")
    norm = raw if raw.isascii() else unicodedata.normalize("NFKC", raw.translate(_CF_TRANS))
    extra_lost_sc = 0 if raw.isascii() else sum(1 for ch in raw if ch in ("\u20a8", "\ufdfc"))
    return len(_ALL_CURRENCY_MATCH_RE.findall(norm)) + extra_lost_sc
_SENT_STRIP_CHARS: str = (
    " .!;:\"'?\u3002\uff01\uff1b\uff1a\uff1f" + "".join(sorted(_QUESTION_CHARS))
)


_QUESTION_CHARS_RE = re.compile(
    "[" + "".join(re.escape(ch) for ch in sorted(_QUESTION_CHARS)) + "]"
)


def _is_question_text(text: object) -> bool:
    s = str(text or "")
    if s.isascii():
        return "?" in s
    return bool(_QUESTION_CHARS_RE.search(s))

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

_CLAUSE_QUALIFIER_WORDS: frozenset[str] = frozenset({
    "when", "while", "until", "whenever", "provided", "assuming",
    "depending", "subject", "although", "though", "whereas", "but",
})
_ENTITLEMENT_STANDALONE_WORDS: frozenset[str] = frozenset({
    "paid", "upgrade", "upgrades", "separately", "addon", "add-on",
})
_ENTITLEMENT_COST_VERBS: frozenset[str] = frozenset({
    "cost", "costs", "charge", "charges",
})
_ENTITLEMENT_REQUIRE_VERBS: frozenset[str] = frozenset({
    "require", "requires", "required", "need", "needs",
})
_ENTITLEMENT_OBJECT_NOUNS: frozenset[str] = frozenset({
    "extra", "fee", "fees", "payment", "payments", "pay", "paying",
    "purchase", "purchasing", "license", "licensed", "licenses", "licensing",
    "subscription", "subscriptions", "contract", "contracts",
    "plan", "tier", "entitlement", "permission", "approval",
})
_ENTITLEMENT_COST_EXTRA_OBJECTS: frozenset[str] = frozenset({
    "more", "money", "dollar", "dollars", "euro", "euros",
    "cent", "cents", "credit", "credits",
})
_ENTITLEMENT_OBJ_BOUNDARIES: frozenset[str] = frozenset({
    "for", "to", "in", "on", "from", "by", "at", "with",
    "before", "after", "when", "while", "if", "unless",
    "although", "though", "whereas", "because",
    "and", "but", "or", "so", "that", "which", "who",
})


def _has_entitlement_restriction(
    toks: Sequence[str] | AbstractSet[str],
    raw_text: str = "",
) -> bool:
    seq = (
        list(toks)
        if isinstance(toks, Sequence)
        else (_raw_token_seq(raw_text) if raw_text else list(toks))
    )
    if any(t in _ENTITLEMENT_STANDALONE_WORDS for t in seq):
        return True
    cost_objs = _ENTITLEMENT_OBJECT_NOUNS | _ENTITLEMENT_COST_EXTRA_OBJECTS
    has_curr = bool(raw_text and _has_currency(raw_text))
    for idx, tok in enumerate(seq):
        if tok in _ENTITLEMENT_COST_VERBS:
            negated_cost = False
            for p_idx in range(idx - 1, max(-1, idx - 4), -1):
                prev = seq[p_idx]
                if prev in _ENTITLEMENT_OBJ_BOUNDARIES:
                    break
                if prev == "not" and p_idx + 1 < idx and seq[p_idx + 1] == "only":
                    continue
                if prev in ("not", "no", "never"):
                    negated_cost = True
                    break
            if negated_cost:
                continue
            if has_curr:
                return True
            for nxt in seq[idx + 1:idx + 5]:
                if nxt in _ENTITLEMENT_OBJ_BOUNDARIES:
                    break
                if nxt in cost_objs or any(c.isdigit() for c in nxt):
                    return True
        elif tok in _ENTITLEMENT_REQUIRE_VERBS:
            for nxt in seq[idx + 1:idx + 6]:
                if nxt in _ENTITLEMENT_OBJ_BOUNDARIES:
                    break
                if nxt in _ENTITLEMENT_OBJECT_NOUNS or (has_curr and any(c.isdigit() for c in nxt)):
                    return True
            if tok == "required":
                for prev in reversed(seq[max(0, idx - 4):idx]):
                    if prev in _PASSIVE_AUX:
                        continue
                    if prev in _ENTITLEMENT_OBJ_BOUNDARIES:
                        break
                    if prev in _ENTITLEMENT_OBJECT_NOUNS or (has_curr and any(c.isdigit() for c in prev)):
                        return True
    return False


_TRAILING_TENSE_OR_CUE_WORDS: frozenset[str] = (
    frozenset({
        "was", "were", "had", "did", "used", "will", "shall", "would",
        "could", "might", "should", "may", "included", "contained",
        "part", "member", "belongs", "belong", "has", "have",
    })
    | _FAST_VERB_CUES
    | _CLAUSE_QUALIFIER_WORDS
    | _ENTITLEMENT_STANDALONE_WORDS
    | frozenset({"extra", "fee", "fees", "license", "licensed", "subscription"})
    | frozenset({"only", "restricted", "restricts", "restrict", "exclusively", "solely", "exclusive"})
)
_REL_CLAUSE_BLOCKED_FIRST: frozenset[str] = (
    frozenset({
        "i", "we", "you", "they", "he", "she", "it", "this", "that", "there",
        "is", "are", "was", "were", "be", "been", "being",
        "can", "could", "may", "might", "will", "would", "should", "shall",
        "do", "does", "did", "has", "have", "had", "not", "no", "never",
        "applies", "apply", "exists", "exist", "counts", "count",
        "holds", "hold", "qualifies", "qualify", "depends", "depend",
        "requires", "require", "needs", "need", "belongs", "belong",
        "ships", "ship", "activates", "activate", "unlocks", "unlock",
        "becomes", "become",
    })
    | _FAST_STOP_WORDS
)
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
_EXCLUSIVITY_WORDS: frozenset[str] = frozenset({
    "only", "restricted", "restricts", "restrict", "exclusively", "solely",
})
_NEG_EXCLUSION_VERBS: frozenset[str] = frozenset({
    "exclude", "excludes", "excluded", "forbid", "forbids",
    "prohibit", "prohibits", "lack", "lacks", "omit", "omits",
    "drop", "drops", "dropped", "remove", "removes", "removed",
})
_REUSE_UNSAFE_TRAILING_WORDS: frozenset[str] = (
    frozenset({
        "was", "were", "had", "did", "used", "will", "shall", "would",
        "could", "might", "should", "may",
    })
    | _ENTITLEMENT_STANDALONE_WORDS
    | frozenset({"extra", "fee", "fees", "license", "licensed", "subscription"})
)
_COORD_BLOCKED_TOKENS: frozenset[str] = (
    frozenset({
        "to", "of", "for", "about", "from", "with", "by", "in", "on",
        "into", "over", "at", "between", "under", "through", "as", "has", "have",
    })
    | _FAST_STOP_WORDS
    | _FAST_VERB_CUES
    | _CLAUSE_QUALIFIER_WORDS
)
CONTAINMENT_ANAPHORA: frozenset[str] = frozenset({"it", "itself", "its"})
_CAND_PART_ANAPHORA: frozenset[str] = frozenset({"it", "that", "this", "them"})
_CONTRACTED_SUBJECT_ANAPHORS: frozenset[str] = frozenset({"it's", "that's", "they're"})
_PART_REF_ANAPHORA: frozenset[str] = (
    CONTAINMENT_ANAPHORA | _CAND_PART_ANAPHORA | _CONTRACTED_SUBJECT_ANAPHORS
)
_FOLLOWUP_MODAL_HEDGES: frozenset[str] = frozenset({
    "may", "might", "could", "would", "should", "maybe", "perhaps", "probably", "usually",
})
_EVALUATIVE_RETRACTION_WORDS: frozenset[str] = frozenset({
    "mistake", "mistaken", "error", "wrong", "false", "untrue", "incorrect",
})
_FOLLOWUP_RETRACTION_WORDS: frozenset[str] = _EVALUATIVE_RETRACTION_WORDS | frozenset({
    "denied", "refuted", "refute", "refutes", "withdrawn", "retracted",
    "deny", "denies", "disputed", "rejected", "reject", "rejects", "retract",
    "dispute", "disputes",
})
_SUBJECT_LEAD_DETS: frozenset[str] = frozenset({
    "the", "a", "an", "our", "their", "its", "this", "that",
    "my", "your", "his", "her",
})
_EMBEDDED_SUBJECT_AUX: frozenset[str] = frozenset({
    "is", "are", "was", "were", "has", "have", "had", "does", "do", "did",
    "can", "cannot", "could", "will", "would", "shall", "should", "may",
    "might", "remains", "stays", "requires", "require", "costs", "cost",
})
_ENDPOINT_COMPLEMENT_PREPS: frozenset[str] = frozenset({
    "in", "on", "from", "for", "with", "under", "to", "by", "at", "of",
    "into", "within", "across", "among",
})

_FRAMED_QUOTE_RE = re.compile(
    r'(?:^|[\s(\[])["\'\u201c\u2018]|["\'\u201d\u2019](?:$|[\s.,;:!?)])'
)


def _has_framed_quote(text: str) -> bool:
    """True when ``text`` frames quoted speech/claims (e.g. ``"X includes Y" was an error``)."""
    if text.isascii() and '"' not in text and "'" not in text:
        return False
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


_ELLIPTICAL_CONTINUATION_OPENERS: tuple[str, ...] = (
    "only if", "only on", "only when", "only for",
    "unless", "except", "nevermind", "never mind", "scratch that", "disregard",
)
_DISCOURSE_OPENERS: tuple[str, ...] = ("actually", "however", "wait")
_DISCOURSE_STRIP_RE = re.compile(
    r"^(?:actually|however|wait)(?:[\s,;:\u2014-]+|$)", re.IGNORECASE,
)
_CONTINUATION_OPENERS: tuple[str, ...] = (
    _ELLIPTICAL_CONTINUATION_OPENERS + _DISCOURSE_OPENERS
)
_CONTINUATION_OPENERS_BY_FIRST: dict[str, tuple[str, ...]] = {}
for _op in _CONTINUATION_OPENERS:
    _CONTINUATION_OPENERS_BY_FIRST[_op[0]] = (
        *_CONTINUATION_OPENERS_BY_FIRST.get(_op[0], ()),
        _op,
    )
_BARE_NEG_OPENERS: tuple[str, ...] = (
    "not", "never", "no longer", "does not", "do not",
)
_BARE_ANAPHOR_OPENERS: tuple[str, ...] = (
    "it", "it's", "its", "that", "that's", "this is", "they", "they're",
    "no, it", "no, that", "no, it's", "no, that's",
    "is it", "does it", "was it",
    *_BARE_NEG_OPENERS,
)
_SPEAKER_ANAPHOR_OPENERS: tuple[str, ...] = ("we", "i")
_BARE_FRAGMENT_PHRASES: frozenset[str] = frozenset({
    "usually", "maybe", "perhaps", "probably", "possibly", "sometimes",
    "rarely", "no", "nope", "really", "sort of", "nevermind", "never mind",
    "not really", "not anymore", "no longer", "not true", "not included",
    "not supported", "not available", "only if upgraded",
    "if purchased separately", "if you upgrade",
})
_CORRECTION_ANAPHOR_WORDS: frozenset[str] = frozenset({
    "that", "it", "this", "no", "never", "not",
    "scratch", "disregard", "withdrawn", "retracted",
})
_MULTICLAUSE_COORD_RE = re.compile(
    r",\s*(?:and|but|while|whereas|although|though)\b", re.IGNORECASE
)


def _starts_with_opener(text: str, openers: tuple[str, ...]) -> bool:
    for op in openers:
        if text.startswith(op) and (
            len(text) == len(op) or not text[len(op)].isalnum()
        ):
            return True
    return False


_ZERO_CHARS_RE = re.compile(
    "[" + "".join(re.escape(ch) for ch in sorted(_ZERO_CHARS_SET)) + "]"
)
_ASCII_ZERO_QUANTIFIER_RE = re.compile(r"(?<![.\w])0(?!(?:\.\d|\w))", re.ASCII)


def _has_zero_quantifier(text: str, *, _folded: str | None = None) -> bool:
    norm = _normalize_width_and_fold(text) if _folded is None else _folded
    if norm.isascii():
        return "0" in norm and bool(_ASCII_ZERO_QUANTIFIER_RE.search(norm))
    return bool(_ZERO_CHARS_RE.search(norm) and _ZERO_QUANTIFIER_RE.search(norm))


def _sentence_is_contested(
    chunk: str,
    delim: str,
    *,
    stoks_seq: Sequence[str] | None = None,
    stoks_set: frozenset[str] | None = None,
    norm_chunk: str | None = None,
) -> bool:
    """True when one sentence carries a quote, question, retraction, or stop word."""
    if _has_framed_quote(chunk) or _is_question_text(delim) or _is_question_text(chunk):
        return True
    norm = _normalize_width_and_fold(chunk) if norm_chunk is None else norm_chunk
    clow = (norm.replace("\u2019", "'") if "\u2019" in norm else norm).strip()
    if clow:
        ops = _CONTINUATION_OPENERS_BY_FIRST.get(clow[0])
        if ops and _starts_with_opener(clow, ops):
            return True
        if clow.strip(_SENT_STRIP_CHARS) in _BARE_FRAGMENT_PHRASES:
            return True
    if _has_zero_quantifier(chunk, _folded=norm):
        return True
    stoks = stoks_seq if stoks_seq is not None else _raw_token_seq(chunk)
    s_set = stoks_set if stoks_set is not None else frozenset(stoks)
    if "nothing" in s_set and _has_negative_nothing(stoks):
        return True
    if s_set.isdisjoint(_FAST_STOP_WORDS):
        return False
    return not (len(stoks) == 1 and stoks[0] == "roadmap")


def _trailing_sentence_is_unsafe(
    sc: str,
    sd: str,
    sc_norm: str,
    stoks: frozenset[str],
    anchor_norms: Sequence[str],
) -> bool:
    """True when a trailing sentence contests, qualifies, carries tense/cue/anaphor, or lacks an anchor."""
    if _sentence_is_contested(sc, sd):
        return True
    if not any(_contains_anchor_precomputed(sc_norm, an) for an in anchor_norms):
        return True
    if stoks & (_PART_REF_ANAPHORA | {"they"}):
        return True
    return bool(stoks & _TRAILING_TENSE_OR_CUE_WORDS) or _has_entitlement_restriction(stoks, sc)


def _reuse_trailing_sentence_is_unsafe(
    lc: str,
    ld: str,
    lt_set: frozenset[str] | set[str],
    *,
    endpoint_norms: Sequence[str] = (),
) -> bool:
    """True when a sentence after a reuse claim contests, restricts, shifts tense, names outsiders, or lacks reuse cues."""
    if _sentence_is_contested(lc, ld):
        return True
    if (lt_set & (_CLAUSE_QUALIFIER_WORDS | _REUSE_UNSAFE_TRAILING_WORDS)) or _has_entitlement_restriction(lt_set, lc):
        return True
    if endpoint_norms:
        ep_tokens = {t for en in endpoint_norms for t in _raw_token_seq(en)}
        if _has_unrelated_proper_noun(lc, ep_tokens, include_initial=True):
            return True
    return not bool(lt_set & REUSE_CUES)


def _source_surrounding_sentences(
    chunk: str,
    delim: str,
    pt_single: _PreparedTurn | None,
) -> tuple[
    tuple[tuple[str, str, str, frozenset[str]], ...],
    tuple[tuple[str, str, str, frozenset[str]], ...],
]:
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


def _is_other_container_exclusion(
    stoks_seq: Sequence[str],
    part_name: object,
    container_name: object,
) -> bool:
    """True only when a non-pronoun subject OTHER than ``container_name`` excludes ``part_name``."""
    if frozenset(stoks_seq) & _EXCLUSIVITY_WORDS:
        return False
    p_spans = _contiguous_entity_spans(stoks_seq, part_name)
    if not p_spans or _contiguous_entity_spans(stoks_seq, container_name):
        return False
    subj_modifiers = frozenset({
        "now", "also", "still", "currently", "already", "actually",
        "does", "do", "did", "not", "never", "no", "longer",
        "really", "always", "just", "even", "the", "a", "an",
    })
    subj_pronouns = frozenset({
        "it", "they", "this", "that", "we", "i",
        "he", "she", "you", "there", "who", "which",
    })
    for vi, tok in enumerate(stoks_seq):
        is_excl = tok in _NEG_EXCLUSION_VERBS or (
            tok in _FAST_VERB_CUES
            and any(t in {"not", "never", "cannot"} for t in stoks_seq[max(0, vi - 3):vi])
        )
        if not is_excl:
            continue
        if not all(ps > vi for ps, _pe in p_spans):
            continue
        subj = [
            t for t in stoks_seq[:vi]
            if t not in subj_modifiers and not t.endswith("ly")
        ]
        if subj and not any(t in subj_pronouns for t in subj):
            return True
    return False


def _preceding_sentence_is_unsafe(
    sc: str,
    sd: str,
    sc_norm: str,
    stoks_seq: Sequence[str],
    part_name: object,
    container_norms: Sequence[str],
) -> bool:
    """True when a sentence BEFORE a claim mentions the part or container+anaphor and restricts/contests it."""
    stoks = frozenset(stoks_seq)
    part_norm = _norm_anchor_key(part_name)
    mentions_p = bool(part_norm and _contains_anchor_precomputed(sc_norm, part_norm))
    mentions_c_anaph = (
        bool(stoks & _PART_REF_ANAPHORA) or _has_object_anaphor(stoks_seq)
    ) and any(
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
    "requires", "require", "required", "costs", "cost", "pays", "pay", "paid",
    "extra", "fee", "fees", "upgrade", "upgraded", "upgrades",
    "licensed", "license", "licenses", "purchased", "purchase",
    "subscribe", "subscribes", "subscribed", "subscription",
    "contracted", "contract",
    "buy", "buys", "bought", "order", "orders", "ordered",
    "enable", "enabled", "activate", "activated",
    "authorize", "authorized", "permit", "permitted",
    "charge", "charges", "separately", "addon", "add-on",
    "approved", "approval", "entitled", "eligible",
    "request", "requests", "requested",
    "applies", "apply", "qualifies", "qualify", "depends", "depend",
    "needs", "need", "activates", "unlocks", "unlock",
})
_REL_CLAUSE_LEAD_ADVERBS: frozenset[str] = frozenset({
    "also", "currently", "now", "typically", "normally", "still", "often",
})


def _valid_descriptive_rel_clause(chunk: str, name_str: str) -> bool:
    """True only for an affirmative descriptive ``, which <verb ...>`` clause."""
    if not name_str:
        return False
    m = re.search(
        re.escape(name_str) + r"[^\S\n]*,\s*which\s+(.*)$",
        chunk,
        flags=re.IGNORECASE,
    )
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


def _sentence_qualifies_or_past_tense(
    sc: str,
    stoks_seq: Sequence[str],
    part_name: object,
) -> bool:
    """True when a sentence qualifies containment or uses past tense on a containment/status cue."""
    stoks = frozenset(stoks_seq)
    if _valid_descriptive_rel_clause(sc, str(part_name or "").strip()):
        return False
    if stoks & _CLAUSE_QUALIFIER_WORDS:
        return True
    if _has_entitlement_restriction(stoks_seq, sc):
        return True
    return bool(
        (stoks & (_POSSESSIVE_NON_PRESENT_AUX | {"used", "did"}))
        and (stoks & (_FOLLOWUP_CONTEST_CUES | _FAST_VERB_CUES))
    )


def _possessive_clause_is_contested(
    chunk: str, delim: str, part_name: object, lead_cand: str,
) -> bool:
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
    never_state_after = (
        frozenset({
            "included", "contained", "available", "supported", "shipped",
            "released", "enabled", "part", "member", "present",
            "with", "in", "inside", "within", "on", "to",
        })
        | _DELIVERY_CONTAINER_NOUNS
    )
    subs = chunk.split(":")
    for sub_idx, sub in enumerate(subs):
        sub_toks = _raw_token_seq(sub)
        owns_sub = (
            _contains_anchor(sub, part_name)
            or (lead_cand and _contains_anchor(sub, lead_cand))
        )
        if sub_idx == 0 and not owns_sub and (
            len(subs) > 1 or not (set(sub_toks) & _PART_REF_ANAPHORA)
        ):
            continue
        if owns_sub:
            if (
                _has_zero_quantifier(sub)
                or any(
                    t in _FAST_STOP_WORDS or t in _POSSESSIVE_NON_PRESENT_AUX or t in _CLAUSE_QUALIFIER_WORDS
                    for t in sub_toks
                )
                or _has_entitlement_restriction(sub_toks, sub)
            ):
                return True
        else:
            if (
                _has_zero_quantifier(sub)
                or any(
                    t in (_FAST_STOP_WORDS - {"never"})
                    or t in _POSSESSIVE_NON_PRESENT_AUX
                    or t in _CLAUSE_QUALIFIER_WORDS
                    for t in sub_toks
                )
                or _has_entitlement_restriction(sub_toks, sub)
            ):
                return True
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


def _text_is_contested(text: str) -> bool:
    return any(
        _sentence_is_contested(sc, sd)
        for sc, sd in _split_sentences(text)
        if sc.strip()
    )


_FOLLOWUP_CONTEST_CUES: frozenset[str] = (
    _FAST_VERB_CUES
    | _FAST_PREP_SINGLE
    | _GENERIC_PART_NOUNS
    | frozenset({
        "included", "contained", "bundled", "shipped", "offered", "provided",
        "delivered", "embedded", "part", "member",
        "true", "right", "correct", "available", "supported",
        "longer", "anymore", "case", "mistake", "apply", "applies",
        "exist", "exists", "belongs", "belong",
    })
)
_FOLLOWUP_NEGATIONS: frozenset[str] = frozenset({
    "not", "no", "never", "cannot", "without", "neither", "nor",
})
_FOLLOWUP_ELLIPTICAL_ALLOWED: frozenset[str] = frozenset({
    "it", "it's", "its", "that", "that's", "this", "they", "they're",
    "is", "are", "was", "were", "do", "does", "did",
    "can", "could", "would", "should", "will",
    "not", "no", "never", "really", "anymore", "longer",
    "just", "also", "still", "yet", "at", "all",
})
_OBJECT_ANAPHORS: frozenset[str] = frozenset({
    "it", "that", "this", "them", "anything", "nothing", "one",
})


def _cue_prefix_match(tok: str, cue: str) -> bool:
    if tok == cue:
        return True
    n = min(len(tok), len(cue), 6)
    return n >= 4 and tok[:n] == cue[:n]


_CASED_WORD_RE = re.compile(
    r"[A-Za-z\u00c0-\u024f\u0370-\u052f\u1e00-\u1eff][A-Za-z0-9\u00c0-\u024f\u0370-\u052f\u1e00-\u1eff'\u2019\-]*"
)
_SAFE_SENTENCE_STARTERS: frozenset[str] = frozenset({
    "the", "a", "an", "it", "its", "this", "that", "these", "those", "they",
    "we", "i", "you", "there", "only", "no", "not", "never", "yes", "both",
    "all", "each", "if", "unless", "except", "when", "while", "after", "before",
    "however", "actually", "wait", "but", "and", "or", "for", "in", "on", "with",
    "within", "inside", "during", "from", "since", "does", "do", "did", "is",
    "are", "was", "were", "can", "could", "would", "should", "may", "might",
    "maybe", "perhaps", "probably", "possibly", "usually", "sometimes", "rarely",
    "nope", "really", "sort", "scratch", "disregard", "nevermind",
    "product", "roadmap", "overview", "correction", "update", "note",
    "without", "our", "el", "la", "los", "las", "das", "der", "die", "le", "les",
    "as", "assuming", "besides", "compare", "once", "provided", "unlike",
    "whenever", "although", "though", "whereas", "because", "whether", "until",
    "despite",
})
_CLAUSE_SPLIT_RE = re.compile(
    r",(?:(?<!\d,)|(?!\d))"
    r"|[;\uff1b:\uff1a\u2014\u2013]"
    r"|--"
    r"|(?<=\s)[-/\uff0f](?=\s)"
    r"|\(([^()]*)\)"
    r"|(?<=[\s,])(?:and(?!\s+a\s+half(?!-)\b)|but|while|whereas|so|even\s+though|although|though|because|since)(?=\s)",
    re.IGNORECASE,
)
_FRONTED_SUBORDINATOR_RE = re.compile(
    r"^(?:even\s+though|although|though|while|whereas|because|since)\b[\s,]*",
    re.IGNORECASE,
)
_PASSIVE_AUX: frozenset[str] = frozenset({
    "is", "are", "was", "were", "be", "been", "being", "get", "gets", "got",
})
_CORRECTION_PREFIX_RE = re.compile(r"^(?:correction|update|note)\s*:\s*", re.IGNORECASE)
_TRANSITIVE_CONTEST_VERBS: frozenset[str] = (
    frozenset({
        "canceled", "cancelled", "removed", "dropped", "deleted", "disabled",
        "deprecated", "discontinued", "retired", "excluded", "exclude", "excludes",
        "rejected", "reject", "rejects", "refuted", "refute", "refutes",
        "denied", "deny", "denies", "retracted", "retract", "disputed",
        "dispute", "disputes", "forbid", "forbids", "prohibit", "prohibits",
        "withdrew", "lacks", "lack", "omitted",
    })
    | _NEG_EXCLUSION_VERBS
)

_OBJ_ANAPHOR_BLOCKED_PREV: frozenset[str] = (
    _PASSIVE_AUX
    | frozenset({
        "does", "did", "can", "cannot", "could", "will", "would",
        "shall", "should", "may", "might",
    })
)
_OBJ_ANAPHOR_NEG_PREV: frozenset[str] = _OBJ_ANAPHOR_BLOCKED_PREV | (
    _FOLLOWUP_NEGATIONS - {"without"}
)
_NOTHING_ADDITIVE_MODS: frozenset[str] = frozenset({
    "else", "more", "further",
})
_NOTHING_EXC_PREPS: frozenset[str] = frozenset({
    "than", "except", "but", "besides", "beyond",
})
_NOTHING_PRESENT_ACTIVE_VERBS: frozenset[str] = (
    _FAST_VERB_CUES | frozenset({"has", "have", "comes", "come"})
)
_NOTHING_PASSIVE_PARTICIPLES: frozenset[str] = frozenset({
    "included", "contained", "bundled", "shipped",
    "offered", "provided", "delivered", "embedded",
})
_NOTHING_PRESENT_PASSIVE_ADVS: frozenset[str] = frozenset({
    "currently", "now", "also", "still",
})
_NOTHING_TEMPORAL_STOPS: frozenset[str] = frozenset({
    "previously", "once", "formerly", "historically", "originally",
    "earlier", "before", "initially", "temporarily", "briefly",
    "lately", "soon", "eventually", "tomorrow", "yesterday", "came",
    "next", "starting", "beginning", "upcoming", "future",
    "effective", "later", "after", "scheduled",
})
_NOTHING_NON_FACTUAL_MODALS: frozenset[str] = frozenset({
    "must", "can",
})
_NOTHING_SUBJ_PRESENT_VERBS: frozenset[str] = frozenset({
    "comes", "come", "ships", "ship", "belongs", "belong",
    "lives", "live", "sits", "sit",
})
_NOTHING_SUBJ_CONT_PREPS: frozenset[str] = frozenset({
    "in", "within", "inside", "with", "of", "to", "on",
})
_DROPPED_A_RE = re.compile(r"(?:^|\W)a(?:\W|$)", re.IGNORECASE)
_NOTHING_DISQUALIFYING_PUNCT_RE = re.compile(r"[(),;:\uff1a\u2014\u2013]|--")
_BARE_BUT_DELIM_RE = re.compile(r"^but$", re.IGNORECASE)
_CLAUSE_INTRO_WORDS: frozenset[str] = frozenset({
    "when", "while", "if", "unless", "until", "because", "since",
    "before", "after", "although", "though", "whereas", "that",
    "where", "whenever", "whether", "and", "but", "or", "so", "nor",
})
_NP_OBJECT_ONLY_VERBS: frozenset[str] = frozenset({
    "review", "reviews", "reviewed",
    "audit", "audits", "audited",
    "inspect", "inspects", "inspected",
    "examine", "examines", "examined",
    "evaluate", "evaluates", "evaluated",
    "assess", "assesses", "assessed",
    "compare", "compares", "compared",
    "test", "tests", "tested",
    "cite", "cites", "cited",
    "list", "lists", "listed",
    "track", "tracks", "tracked",
    "use", "uses", "used",
    "buy", "buys", "bought",
    "purchase", "purchases", "purchased",
    "adopt", "adopts", "adopted",
    "select", "selects", "selected",
    "pick", "picks", "picked",
    "choose", "chooses", "chose",
    "prefer", "prefers", "preferred",
    "discuss", "discusses", "discussed",
    "describe", "describes", "described",
    "analyze", "analyzes", "analyzed", "analyse", "analyses", "analysed",
    "study", "studies", "studied",
    "summarize", "summarizes", "summarized", "summarise", "summarises", "summarised",
    "reference", "references", "referenced",
    "cover", "covers", "covered",
    "send", "sends", "sent",
    "forward", "forwards", "forwarded",
    "hand", "hands", "handed",
    "give", "gives", "gave",
})
_TEMPORAL_FREQ_CORE: frozenset[str] = frozenset({
    "once", "twice", "today", "yesterday", "tomorrow", "ago",
    "time", "times", "day", "days", "week", "weeks",
    "month", "months", "year", "years", "quarter", "quarters",
})
_TEMPORAL_FREQ_ALL: frozenset[str] = _TEMPORAL_FREQ_CORE | frozenset({
    "every", "each", "this", "next", "past",
    "several", "many", "few", "multiple",
    "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten",
})


def _nothing_exception_complement_start(tok_seq: Sequence[str], ti: int) -> int | None:
    """Return the token index after an exclusive exception marker following ``nothing`` at ``ti``."""
    j = ti + 1
    has_mod = j < len(tok_seq) and tok_seq[j] in _NOTHING_ADDITIVE_MODS
    if has_mod:
        j += 1
    if j >= len(tok_seq):
        return None
    if tok_seq[j] == "other" and j + 1 < len(tok_seq) and tok_seq[j + 1] == "than":
        return j + 2
    if tok_seq[j] in ("apart", "aside") and j + 1 < len(tok_seq) and tok_seq[j + 1] == "from":
        return j + 2
    if tok_seq[j] == "except":
        return j + 2 if (j + 1 < len(tok_seq) and tok_seq[j + 1] == "for") else j + 1
    if tok_seq[j] in _NOTHING_EXC_PREPS and (tok_seq[j] != "than" or has_mod):
        return j + 1
    return None


def _nothing_is_benign(tok_seq: Sequence[str], ti: int) -> bool:
    """True when ``nothing`` is benign pricing, additive (``nothing else/more/further``), or ``nothing to do``."""
    if ti > 0 and tok_seq[ti - 1] in _ENTITLEMENT_COST_VERBS:
        return True
    if ti + 1 < len(tok_seq) and tok_seq[ti + 1] in _NOTHING_ADDITIVE_MODS:
        return _nothing_exception_complement_start(tok_seq, ti) is None
    return ti + 2 < len(tok_seq) and tok_seq[ti + 1] == "to" and tok_seq[ti + 2] == "do"


def _nothing_exception_affirms_part(
    sc: str,
    sd: str,
    stoks_seq: Sequence[str],
    part_name: object,
    *,
    cand_norms: Sequence[str] = (),
) -> bool:
    """True when a clean present-tense sentence's only ``nothing`` denial is a direct sole exception naming ``part_name``.

    Multi-item coordinated exceptions (``nothing but X and SSO``) are intentionally
    not exempted here: distinguishing flat NP coordination from nested descriptions,
    reduced relatives, or parenthetical glosses belongs to semantic review rather
    than token heuristics.
    """
    if "nothing" not in stoks_seq or not _raw_token_seq(part_name):
        return False
    if (
        _has_framed_quote(sc)
        or _is_question_text(sd)
        or _is_question_text(sc)
        or _NOTHING_DISQUALIFYING_PUNCT_RE.search(sc)
        or _has_zero_quantifier(sc)
    ):
        return False
    clow = _normalize_width_and_fold(sc).replace("\u2019", "'").strip()
    if (
        _starts_with_opener(clow, _CONTINUATION_OPENERS)
        or clow.strip(_SENT_STRIP_CHARS) in _BARE_FRAGMENT_PHRASES
    ):
        return False
    stoks = frozenset(stoks_seq)
    if stoks & (
        _NOTHING_TEMPORAL_STOPS
        | _NOTHING_NON_FACTUAL_MODALS
        | _POSSESSIVE_NON_PRESENT_AUX
        | {"used", "did"}
    ):
        return False
    if _has_entitlement_restriction(stoks_seq, sc):
        return False
    part_full_spans = _contiguous_entity_spans(stoks_seq, part_name)

    def _rest_is_clean_container_pp(rest: Sequence[str]) -> bool:
        if not rest:
            return True
        if rest[0] not in _NOTHING_SUBJ_CONT_PREPS:
            return False
        ri = 2 if (len(rest) > 1 and rest[1] == "the") else 1
        if ri >= len(rest) or not cand_norms:
            return False
        for cn in cand_norms:
            for cs, ce in _contiguous_entity_spans(rest[ri:], cn):
                if cs != 0:
                    continue
                end_i = ri + ce
                if end_i == len(rest) or (
                    end_i + 1 == len(rest) and rest[end_i] in _DELIVERY_CONTAINER_NOUNS
                ):
                    return True
        return False

    exc_marker_idxs: set[int] = set()
    found_exc = False
    for ti, tok in enumerate(stoks_seq):
        if tok != "nothing" or _nothing_is_benign(stoks_seq, ti):
            continue
        comp_start = _nothing_exception_complement_start(stoks_seq, ti)
        if comp_start is None:
            return False
        comp = stoks_seq[comp_start:]
        p_spans = _contiguous_entity_spans(comp, part_name)
        affirms_here = False
        for ps, pe in p_spans:
            if not (ps == 0 or (ps == 1 and comp[0] in ("an", "the"))):
                continue
            if ti == 0:
                if pe >= len(comp):
                    continue
                nxt = comp[pe]
                after_pred: int | None = None
                if nxt in _NOTHING_SUBJ_PRESENT_VERBS:
                    after_pred = pe + 1
                elif nxt in ("is", "are"):
                    k = pe + 1
                    if k < len(comp) and comp[k] in _NOTHING_PRESENT_PASSIVE_ADVS:
                        k += 1
                    if k < len(comp) and (
                        comp[k] in _NOTHING_PASSIVE_PARTICIPLES
                        or comp[k] in ("part", "member")
                    ):
                        after_pred = k + 1
                if after_pred is not None and _rest_is_clean_container_pp(comp[after_pred:]):
                    affirms_here = True
                    break
            else:
                if pe != len(comp):
                    continue
                gov_i = (
                    ti - 2
                    if (ti >= 2 and stoks_seq[ti - 1] == "with" and stoks_seq[ti - 2] in ("comes", "come"))
                    else ti - 1
                )
                if (
                    gov_i >= 0
                    and stoks_seq[gov_i] in _NOTHING_PRESENT_ACTIVE_VERBS
                    and not (not stoks_seq[gov_i].endswith("s") and "to" in stoks_seq[:gov_i])
                    and not any(
                        vtok in _NOTHING_PASSIVE_PARTICIPLES
                        and not any(s0 <= vi < e0 for s0, e0 in part_full_spans)
                        for vi, vtok in enumerate(stoks_seq)
                    )
                ):
                    affirms_here = True
                    break
        if not affirms_here:
            return False
        for mk in range(ti + 1, comp_start):
            if stoks_seq[mk] in ("except", "but"):
                exc_marker_idxs.add(mk)
        found_exc = True
    if not found_exc:
        return False
    for idx, tok in enumerate(stoks_seq):
        if tok in _FAST_STOP_WORDS and not (idx in exc_marker_idxs and tok == "except"):
            return False
        if tok in _CLAUSE_QUALIFIER_WORDS and not (idx in exc_marker_idxs and tok == "but"):
            return False
    return True


def _has_negative_nothing(tok_seq: Sequence[str]) -> bool:
    """True when ``nothing`` acts as a denial (object denial or contested subject)."""
    n = len(tok_seq)
    earliest_subj_ti: int | None = None
    for ti in range(n):
        if tok_seq[ti] != "nothing":
            continue
        if _nothing_is_benign(tok_seq, ti):
            continue
        if ti == 0 or tok_seq[ti - 1] in _CLAUSE_INTRO_WORDS:
            if earliest_subj_ti is None:
                earliest_subj_ti = ti
            continue
        return True
    if earliest_subj_ti is None:
        return False
    for j in range(earliest_subj_ti + 1, n):
        tj = tok_seq[j]
        if tj in _FOLLOWUP_CONTEST_CUES:
            return True
        if (
            tj in ("come", "comes", "came")
            and j + 1 < n
            and tok_seq[j + 1] in ("with", "in", "inside")
        ):
            return True
    return False


_SUBJ_AUX_INTERVENERS: frozenset[str] = frozenset({
    "not", "never", "also", "still", "already", "now", "always", "often",
    "even", "just", "almost", "seldom", "perhaps", "maybe",
})


def _is_embedded_subject_pronoun(tok_seq: Sequence[str], ti: int) -> bool:
    """True when ``tok_seq[ti]`` is subject ``it`` before an embedded auxiliary."""
    n = len(tok_seq)
    if ti >= n or tok_seq[ti] != "it":
        return False
    return ti + 1 < n and (
        tok_seq[ti + 1] in _EMBEDDED_SUBJECT_AUX
        or (
            ti + 2 < n
            and tok_seq[ti + 2] in _EMBEDDED_SUBJECT_AUX
            and (
                tok_seq[ti + 1] in _SUBJ_AUX_INTERVENERS
                or tok_seq[ti + 1].endswith("ly")
            )
        )
    )


def _has_object_anaphor(
    tok_seq: Sequence[str],
    *,
    at_index: int | None = None,
) -> bool:
    """True when ``tok_seq`` contains a non-subject object/complement anaphor.

    Fail-closed boundary (Round 60): non-negation-preceded ``this``/``that``/
    ``one`` in object/complement positions conservatively route to Stage-3
    semantic review rather than guessing with an open-class denylist whether
    trailing words form an unrelated nominal NP (``this warranty``) vs a bare
    demonstrative anaphor followed by an arbitrary adverbial, temporal,
    duration, or quantifier adjunct (``this all too often``, ``this most
    nights of the week``, ``this half of every week``, ``this two hours a
    day``, ``this next Monday``). Complementizer ``that`` immediately
    introducing an embedded subject ``it`` (``that it is/also is/really is
    slow``), negation-preceded copular/comparative forms (``is not that
    expensive``, ``is not one of the legacy plans``), and non-demonstrative
    unrelated objects (``the warranty``, ``backups``, ``any warranty``,
    ``our legacy plan``, ``the core part of the warranty``, ``any one of the
    warranties``, ``a guide about this feature``, ``backups after that
    trial``, ``reports that cover ...``) remain kept.
    """
    n = len(tok_seq)
    indices = (at_index,) if at_index is not None else range(1, n)
    for ti in indices:
        if ti <= 0 or ti >= n:
            continue
        tok = tok_seq[ti]
        if tok not in _OBJECT_ANAPHORS:
            continue
        prev = tok_seq[ti - 1]
        if tok in ("it", "them"):
            if prev in _OBJ_ANAPHOR_BLOCKED_PREV or _is_embedded_subject_pronoun(tok_seq, ti):
                continue
            return True
        if tok in ("anything", "nothing"):
            if prev in _OBJ_ANAPHOR_NEG_PREV or prev in _CLAUSE_INTRO_WORDS:
                continue
            if prev in _ENTITLEMENT_COST_VERBS:
                continue
            if tok == "nothing" and _nothing_is_benign(tok_seq, ti):
                continue
            return True
        if prev in _OBJ_ANAPHOR_NEG_PREV and prev not in ("neither", "nor"):
            continue
        if tok == "that" and _is_embedded_subject_pronoun(tok_seq, ti + 1):
            continue
        return True
    return False


_CONTAINMENT_PREP_VERBS: dict[str, tuple[str, ...]] = {
    "come": ("with", "in", "inside"),
    "comes": ("with", "in", "inside"),
    "live": ("in", "inside", "within"),
    "lives": ("in", "inside", "within"),
    "sit": ("in", "inside", "within"),
    "sits": ("in", "inside", "within"),
}
_CONTAINMENT_PREP_STOP: frozenset[str] = (
    _ENDPOINT_COMPLEMENT_PREPS
    | _CLAUSE_INTRO_WORDS
    | _EMBEDDED_SUBJECT_AUX
    | _PASSIVE_AUX
    | _OBJECT_ANAPHORS
    | {"without"}
)


def _has_negated_containment_obj_anaphor(toks: Sequence[str]) -> bool:
    """True when a possession/support/access/without/come-with verb precedes a non-subject object anaphor.

    Fail-closed structural boundary (Round 63): runs in strict O(n) via two
    linear scans with zero cache state; any containment/possession trigger
    before a non-subject object anaphor conservatively routes to Stage-3
    semantic review rather than attempting nested PP/partitive parsing.
    """
    n = len(toks)
    last_target = -1
    for i in range(n - 1, 0, -1):
        if _has_object_anaphor(toks, at_index=i):
            last_target = i
            break
    if last_target < 0:
        return False
    for idx in range(last_target):
        tok = toks[idx]
        if tok in ("have", "has", "had"):
            if toks[idx + 1] != "to":
                return True
        elif tok in ("support", "supports", "without") or (
            tok == "access" and toks[idx + 1] == "to"
        ):
            return True
        elif tok in _CONTAINMENT_PREP_VERBS:
            allowed_preps = _CONTAINMENT_PREP_VERBS[tok]
            for prep_i in range(idx + 1, min(last_target, idx + 4)):
                if toks[prep_i] in allowed_preps:
                    return True
                if toks[prep_i] in _CONTAINMENT_PREP_STOP:
                    break
    return False


def _ends_with_nothing_prep(s: str, pos: int, end: int) -> bool:
    """True in O(1) tail time when ``s[pos:end]`` ends with ``nothing [else|more|further]``."""
    i = end
    while i > pos and s[i - 1].isspace():
        i -= 1
    if i == pos:
        return False
    w2_start = i
    while w2_start > pos and (s[w2_start - 1].isalnum() or s[w2_start - 1] == "_"):
        w2_start -= 1
    if w2_start == i:
        return False
    w2 = s[w2_start:i]
    w2_fold = w2.casefold() if w2.isascii() else _normalize_width_and_fold(w2)
    if w2_fold == "nothing":
        return True
    if w2_fold not in _NOTHING_ADDITIVE_MODS:
        return False
    j = w2_start
    while j > pos and s[j - 1].isspace():
        j -= 1
    if j in (w2_start, pos):
        return False
    w1_start = j
    while w1_start > pos and (s[w1_start - 1].isalnum() or s[w1_start - 1] == "_"):
        w1_start -= 1
    w1 = s[w1_start:j]
    w1_fold = w1.casefold() if w1.isascii() else _normalize_width_and_fold(w1)
    return w1_fold == "nothing"


def _split_clauses(text: str) -> list[str]:
    """Split a sentence into independent clauses across commas, parens, colons, dashes, semicolons, and coordinators."""
    s = str(text or "")
    folded = s.casefold() if s.isascii() else _normalize_width_and_fold(s)
    if "nothing" not in folded:
        return [c.strip() for c in _CLAUSE_SPLIT_RE.split(s) if c and c.strip()]
    out: list[str] = []
    pos = 0
    for m in _CLAUSE_SPLIT_RE.finditer(s):
        if (
            m.group(1) is None
            and _BARE_BUT_DELIM_RE.fullmatch(m.group(0))
            and _ends_with_nothing_prep(s, pos, m.start())
        ):
            continue
        seg = s[pos : m.start()].strip()
        if seg:
            out.append(seg)
        if m.group(1) is not None:
            inner = m.group(1).strip()
            if inner:
                out.append(inner)
        pos = m.end()
    tail = s[pos:].strip()
    if tail:
        out.append(tail)
    return out


def _has_currency(text: str) -> bool:
    raw = str(text or "")
    if _CURRENCY_SYMBOL_RE.search(raw):
        return True
    norm = raw if raw.isascii() else unicodedata.normalize("NFKC", raw.translate(_CF_TRANS))
    if norm is not raw and _CURRENCY_SYMBOL_RE.search(norm):
        return True
    return bool(_SIMPLE_CURRENCY_RE.search(norm) or _CASE_SENSITIVE_ISO_CURRENCY_RE.search(norm))


def _starter_root(word: str) -> str:
    return _normalize_width_and_fold(word).replace("\u2019", "'").split("'", 1)[0]


def _has_unrelated_proper_noun(
    chunk: str,
    ep_tokens: set[str],
    *,
    include_initial: bool = False,
) -> bool:
    """True when a cased-script capitalized word sits outside in-scope endpoint tokens."""
    orig = str(chunk or "").strip()
    body = _CORRECTION_PREFIX_RE.sub("", orig)
    stripped_opener = body != orig
    if _starts_with_opener(_normalize_width_and_fold(body), _DISCOURSE_OPENERS):
        body = _DISCOURSE_STRIP_RE.sub("", body).strip()
        stripped_opener = True
    words = _CASED_WORD_RE.findall(body)
    if not words:
        return False
    check_initial = include_initial or stripped_opener
    start = 0 if check_initial else 1
    for i in range(start, len(words)):
        w = words[i]
        if w == "I" or not w[0].isupper():
            continue
        wf = _normalize_width_and_fold(w)
        root = (
            _normalize_width_and_fold(w[:-2])
            if (w.endswith("'s") or w.endswith("\u2019s"))
            else wf
        )
        first_tok = _starter_root(w)
        if i == 0 and check_initial and first_tok in _SAFE_SENTENCE_STARTERS:
            continue
        if wf not in ep_tokens and root not in ep_tokens:
            return True
    return False


_FOLLOWUP_REMOVAL_STOPS: frozenset[str] = (
    _FAST_STOP_WORDS
    - _FOLLOWUP_NEGATIONS
    - _FOLLOWUP_MODAL_HEDGES
    - _FOLLOWUP_RETRACTION_WORDS
)


def _clause_has_contest_signal(
    clause: str,
    delim: str = "",
    extra_cues: Sequence[str] | frozenset[str] = (),
) -> bool:
    toks = _raw_token_seq(clause)
    if not toks:
        return False
    if _has_zero_quantifier(clause):
        return True
    if _has_entitlement_restriction(toks, clause):
        return True
    has_question = _is_question_text(delim) or _is_question_text(clause)
    has_removal = any(t in _FOLLOWUP_REMOVAL_STOPS for t in toks)
    retraction_idxs = [i for i, t in enumerate(toks) if t in _FOLLOWUP_RETRACTION_WORDS]
    inf_to = (
        next((k for k in range(retraction_idxs[-1] + 1, len(toks) - 2) if toks[k] == "to"), None)
        if (
            retraction_idxs
            and toks[0] == "it"
            and all(toks[i] in _EVALUATIVE_RETRACTION_WORDS for i in retraction_idxs)
        )
        else None
    )
    is_extraposed_inf = (
        inf_to is not None
        and list(toks[inf_to + 1:inf_to + 3]) != ["begin", "with"]
        and not any(t in (_OBJECT_ANAPHORS | {"so"}) for t in toks[inf_to + 2:])
        and not any(
            t in _FOLLOWUP_CONTEST_CUES
            or any(_cue_prefix_match(t, c) for c in extra_cues)
            for t in toks[inf_to + 1:]
        )
    )
    eff_contest_cues = (
        _FOLLOWUP_CONTEST_CUES - _EVALUATIVE_RETRACTION_WORDS
        if is_extraposed_inf
        else _FOLLOWUP_CONTEST_CUES
    )
    has_cue = any(
        t in eff_contest_cues
        or any(_cue_prefix_match(t, c) for c in extra_cues)
        for t in toks
    )
    has_retraction = bool(retraction_idxs) and not is_extraposed_inf
    has_used_to = any(
        toks[k] == "used" and k + 1 < len(toks) and toks[k + 1] == "to"
        for k in range(len(toks))
    )
    has_non_present = any(t in (_POSSESSIVE_NON_PRESENT_AUX | {"did"}) for t in toks)
    has_modal = any(t in _FOLLOWUP_MODAL_HEDGES for t in toks)
    has_neg = any(t in _FOLLOWUP_NEGATIONS for t in toks) or _has_negative_nothing(toks)
    if has_removal or has_retraction:
        return True
    has_eff_cue = has_cue or _has_negated_containment_obj_anaphor(toks)
    if (has_used_to or has_non_present) and has_eff_cue:
        return True
    if has_modal and not has_eff_cue:
        return False
    if not (has_question or has_neg or (has_modal and has_eff_cue)):
        return False
    if has_eff_cue:
        return True
    return all(t in _FOLLOWUP_ELLIPTICAL_ALLOWED for t in toks)


def _followup_has_contest_signal(
    chunk: str,
    delim: str = "",
    extra_cues: Sequence[str] | frozenset[str] = (),
) -> bool:
    """True when ANY clause of a follow-up sentence structurally contests the prior claim."""
    clauses = _split_clauses(chunk)
    if not clauses:
        return False
    return any(_clause_has_contest_signal(cl, delim, extra_cues) for cl in clauses)


_BARE_RETRACTION_ADJECTIVES: frozenset[str] = frozenset({
    "unavailable", "unsupported", "absent", "missing",
    "wrong", "false", "incorrect", "untrue",
})
_BARE_RETRACTION_OPENERS: frozenset[str] = _BARE_RETRACTION_ADJECTIVES | frozenset({
    "removed", "excluded", "discontinued", "deprecated", "disabled",
    "retired", "deleted", "canceled", "cancelled", "dropped", "omitted",
    "withdrawn", "retracted", "rejected", "denied", "refuted", "disputed",
    "forbidden", "prohibited", "restricted",
})
_BARE_RETRACTION_PREFIX_ADVS: frozenset[str] = frozenset({
    "now", "still", "already", "also", "just", "even", "almost",
    "very", "quite", "rather",
})
_BARE_RETRACTION_LY_NON_ADVS: frozenset[str] = frozenset({
    "family", "supply", "assembly", "reply", "ally", "rally",
    "monopoly", "anomaly", "apply", "comply", "rely", "imply", "multiply",
})
_BARE_RETRACTION_PASSIVE_NEXT: frozenset[str] = (
    _ENDPOINT_COMPLEMENT_PREPS
    | frozenset({
        "without", "since", "after", "before", "during", "until", "as", "due",
        "yesterday", "today", "tomorrow", "again", "anymore",
        "lately", "forever", "last", "next", "effective", "over", "about", "around",
    })
)
_DURATION_TIME_UNITS: frozenset[str] = frozenset({
    "second", "seconds", "minute", "minutes", "hour", "hours", "day", "days",
    "week", "weeks", "month", "months", "year", "years",
    "quarter", "quarters", "release", "releases", "version", "versions",
})
_DURATION_QUANT_RE = re.compile(
    r"^(?:\d+|a|an|one|two|three|four|five|six|seven|eight|nine|ten|"
    r"eleven|twelve|[a-z]+teen|(?:twen|thir|for|fif|six|seven|eigh|nine)ty(?:-[a-z]+)?|"
    r"hundred|dozen|dozens|half|few|couple|of|and|several|many|some|more|less|than)$"
)


def _is_bare_retraction_ly_adv(tok: str) -> bool:
    return len(tok) > 3 and tok.endswith("ly") and tok not in _BARE_RETRACTION_LY_NON_ADVS


def _is_duration_ago_adjunct(toks: Sequence[str], start: int) -> bool:
    """True when ``toks[start:]`` begins with a bare duration + ``ago`` adjunct (e.g. ``a year and a half ago``)."""
    end = min(len(toks), start + 8)
    for k in range(start + 1, end):
        if toks[k] != "ago":
            continue
        has_unit = False
        for m in range(start, k):
            tok = toks[m]
            if tok in _DURATION_TIME_UNITS:
                has_unit = True
            elif not _DURATION_QUANT_RE.match(tok):
                return False
        return has_unit
    return False


def _starts_with_bare_retraction(toks: Sequence[str]) -> bool:
    """True when a clause opens with a removal/retraction/absence head after optional adverbs.

    When an open-class ``-ly`` prefix is skipped before a participial verb, requires a
    passive/intransitive continuation (clause end, adverbial/preposition/temporal/duration-ago
    adjunct, or object anaphor) so unrelated active-voice subjects like
    ``Emily removed her tax documents.`` do not match while
    ``Explicitly excluded from Basic.`` / ``Officially removed two months ago.`` do.
    """
    i = 0
    n = len(toks)
    used_ly = False
    while i < n:
        tok = toks[i]
        if tok in _BARE_RETRACTION_PREFIX_ADVS:
            i += 1
        elif _is_bare_retraction_ly_adv(tok):
            used_ly = True
            i += 1
        else:
            break
    if i >= n or toks[i] not in _BARE_RETRACTION_OPENERS:
        return False
    if not used_ly or toks[i] in _BARE_RETRACTION_ADJECTIVES:
        return True
    j = i + 1
    while j < n and (_is_bare_retraction_ly_adv(toks[j]) or toks[j] in _BARE_RETRACTION_PREFIX_ADVS):
        j += 1
    return (
        j >= n
        or toks[j] in _BARE_RETRACTION_PASSIVE_NEXT
        or _is_duration_ago_adjunct(toks, j)
        or any(_has_object_anaphor(toks, at_index=k) for k in range(i + 1, n))
    )


_COND_QUAL_PREFIX_RE = re.compile(
    r"^(?:"
    r"(?:(?:it|that|this|they)\s+(?:is|are|was|were)\s+)?(?:not\s+|never\s+|no\s+longer\s+)?(?:only\s+)?"
    r"(?:included|excluded|available|unavailable|free|supported|unsupported|enabled|disabled|offered|shipped|bundled|provided)"
    r"(?:\s+only)?"
    r"|only"
    r")[\s.!?]*$",
    re.IGNORECASE,
)
_COND_PAYMENT_TAIL_RE = re.compile(
    r"^\s*(?:(?:you|they|we|one|customers?|users?|a\s+customer|a\s+user)\s+)?"
    r"(?:pay|pays|paying|paid|purchase|purchases|purchasing|purchased|buy|buys|buying|bought|"
    r"upgrade|upgrades|upgrading|upgraded|subscribe|subscribes|subscribing|subscribed)\b"
    r"|\b(?:paid\s+(?:plan|tier|upgrade|add-on|addon|subscription|license|feature)"
    r"|add-on|addon|extra\s+fee|license\s+fee|subscription\s+fee|separately)\b",
    re.IGNORECASE,
)
_ENTITLEMENT_PROPER_NOUN_EXEMPT: frozenset[str] = (
    _ENTITLEMENT_OBJECT_NOUNS
    | _ENTITLEMENT_STANDALONE_WORDS
    | _ENTITLEMENT_REQUIRE_VERBS
    | _ENTITLEMENT_COST_VERBS
    | _FOLLOWUP_NEGATIONS
    | _FOLLOWUP_CONTEST_CUES
    | frozenset({
        "it", "its", "this", "that", "they", "their",
        "excluded", "omitted", "unavailable", "unsupported",
        "enabled", "disabled", "free", "sold", "billed", "priced", "access",
    })
)


def _conditional_qualifies_followup(clow_body: str) -> bool:
    """True when a conditional clause genuinely restricts containment/pricing (not unrelated prose)."""
    m_cond = _COND_SPLIT_RE.search(clow_body)
    if m_cond is None:
        return False
    prefix = clow_body[:m_cond.start()].strip()
    tail = clow_body[m_cond.end():].strip()
    if not tail:
        return False
    if _has_currency(prefix) or _COND_QUAL_PREFIX_RE.match(prefix):
        return bool(_has_currency(tail) or _COND_PAYMENT_TAIL_RE.search(tail))
    if not prefix:
        if "," in tail:
            return False
        return bool(
            _COND_PAYMENT_TAIL_RE.match(tail)
            or _PRICE_COND_TAIL_RE.match(_MONEY_EXPR_RE.sub(_MONEY_SENTINEL, tail))
        )
    return False


def _sentence_qualifies_followup(
    chunk: str,
    delim: str,
    extra_cues: Sequence[str] | frozenset[str] = (),
    *,
    allow_bare_fragment: bool = True,
    allow_subject_anaphor: bool = True,
) -> bool:
    clow = _normalize_width_and_fold(chunk).replace("\u2019", "'").strip()
    if not clow:
        return False
    clow_body = (
        _DISCOURSE_STRIP_RE.sub("", clow).strip()
        if _starts_with_opener(clow, _DISCOURSE_OPENERS)
        else clow
    )
    if not clow_body:
        return False
    if _starts_with_opener(clow_body, _ELLIPTICAL_CONTINUATION_OPENERS):
        return True
    cl_toks = _raw_token_seq(clow_body)
    if _starts_with_bare_retraction(cl_toks):
        return True
    openers = _BARE_ANAPHOR_OPENERS if allow_subject_anaphor else _BARE_NEG_OPENERS
    if (_starts_with_opener(clow_body, openers)
            and _followup_has_contest_signal(clow_body, delim, extra_cues)):
        return True
    if (
        allow_subject_anaphor
        and _starts_with_opener(clow_body, _SPEAKER_ANAPHOR_OPENERS)
        and bool(set(cl_toks) & _OBJECT_ANAPHORS)
        and _followup_has_contest_signal(clow_body, delim, extra_cues)
    ):
        return True
    if (
        allow_subject_anaphor
        and (
            _has_entitlement_restriction(cl_toks, clow_body)
            or _conditional_qualifies_followup(clow_body)
        )
        and not _has_unrelated_proper_noun(
            _MONEY_EXPR_RE.sub(" ", _normalize_price_text(chunk)),
            _ENTITLEMENT_PROPER_NOUN_EXEMPT,
            include_initial=True,
        )
    ):
        return True
    return allow_bare_fragment and (clow_body.strip(_SENT_STRIP_CHARS) in _BARE_FRAGMENT_PHRASES)


def _strip_discourse_openers_linear(text: str) -> str:
    """Strip stacked leading discourse openers in strict O(n) time without quadratic copying."""
    s = text.strip()
    pos = 0
    n = len(s)
    while pos < n:
        while pos < n and s[pos].isspace():
            pos += 1
        if pos >= n:
            break
        win = s[pos : pos + 16]
        win_norm = win.casefold() if win.isascii() else _normalize_width_and_fold(win)
        if not _starts_with_opener(win_norm, _DISCOURSE_OPENERS):
            break
        m = _DISCOURSE_STRIP_RE.match(win_norm)
        if not m or m.end() == 0:
            break
        nxt = pos + m.end()
        while nxt < n and (s[nxt].isspace() or s[nxt] in ",;:\u2014-\uff0c\uff1b\uff1a"):
            nxt += 1
        if nxt >= n or nxt == pos:
            break
        pos = nxt
    return s[pos:]


def _scoped_followup_clauses(sc_clean: str) -> tuple[list[str], bool]:
    """Strip stacked discourse openers and any fronted subordinator before clause splitting."""
    body = _strip_discourse_openers_linear(sc_clean)
    sub_match = _FRONTED_SUBORDINATOR_RE.match(body)
    fronted_sub = False
    if sub_match:
        after_sub = body[sub_match.end():].strip()
        if after_sub:
            body = after_sub
            fronted_sub = True
    return _split_clauses(body or sc_clean), fronted_sub


def _analyze_followup_clauses(
    sc: str,
    other_norms: Sequence[str],
    *,
    endpoint_norms: Sequence[str] = (),
) -> tuple[list[tuple[int, str, bool]], int]:
    """Return ``([(clause_idx, clause_text, unlocked_from_ep), ...], total_clauses)`` not owned by another entity subject."""
    clauses, fronted_sub = _scoped_followup_clauses(sc)
    total = len(clauses)
    if not other_norms or not clauses:
        return [(ci, cl, False) for ci, cl in enumerate(clauses)], total
    sc_norm = _norm_ws_fold(sc)
    if not any(_contains_anchor_precomputed(sc_norm, on) for on in other_norms):
        return [(ci, cl, False) for ci, cl in enumerate(clauses)], total

    subj_followers = (
        _EMBEDDED_SUBJECT_AUX
        | _FOLLOWUP_NEGATIONS
        | _TRANSITIVE_CONTEST_VERBS
        | _FAST_VERB_CUES
    )
    non_comp_prev = (
        _TRANSITIVE_CONTEST_VERBS
        | _FAST_VERB_CUES
        | _ENDPOINT_COMPLEMENT_PREPS
        | _NP_OBJECT_ONLY_VERBS
    )
    np_obj_verbs = _NP_OBJECT_ONLY_VERBS | (
        _TRANSITIVE_CONTEST_VERBS - _FOLLOWUP_RETRACTION_WORDS
    )
    rel_pronouns = frozenset({"who", "whom", "whose", "which"})
    pre_verb_advs = frozenset({
        "still", "now", "already", "also", "always", "often", "even",
        "just", "yet", "soon", "again", "instead", "otherwise",
        "furthermore", "moreover", "then", "thus", "therefore",
        "once", "ever",
    })
    lead_subj_advs = (
        pre_verb_advs
        | (_TEMPORAL_FREQ_ALL - _SUBJECT_LEAD_DETS)
        | frozenset(_DISCOURSE_OPENERS)
        | frozenset({"last", "next", "only"})
    )

    pure_aux_modals = frozenset({
        "is", "are", "was", "were", "be", "been", "being",
        "has", "have", "had", "does", "do", "did",
        "can", "cannot", "could", "will", "would", "shall", "should", "may", "might",
    })
    non_np_mod = (
        pure_aux_modals
        | _FOLLOWUP_NEGATIONS
        | _TRANSITIVE_CONTEST_VERBS
        | _FAST_VERB_CUES
        | _ENDPOINT_COMPLEMENT_PREPS
        | _PART_REF_ANAPHORA
        | _SUBJECT_LEAD_DETS
        | _GENERIC_PART_NOUNS
        | frozenset({
            "we", "i", "you", "they", "he", "she", "who", "whom", "whose", "which", "what",
            "when", "where", "why", "how", "if", "unless", "until",
            "before", "after", "while", "since", "than", "as", "about", "like",
        })
    )
    entity_head_nouns = (
        _DELIVERY_CONTAINER_NOUNS
        | _GENERIC_PART_NOUNS
        | frozenset({
            "plans", "tiers", "editions", "packages", "bundles",
            "suites", "platforms", "lineups", "stacks", "cores",
        })
    )
    det_np_followers = (
        entity_head_nouns
        | _EMBEDDED_SUBJECT_AUX
        | _PASSIVE_AUX
        | _FOLLOWUP_NEGATIONS
        | _TRANSITIVE_CONTEST_VERBS
        | _NEG_EXCLUSION_VERBS
        | _FAST_VERB_CUES
    )
    embedded_pred_starters = (
        _EMBEDDED_SUBJECT_AUX
        | _PASSIVE_AUX
        | _FOLLOWUP_NEGATIONS
        | _TRANSITIVE_CONTEST_VERBS
        | _FAST_VERB_CUES
    )

    def _build_pred_ok(toks: Sequence[str]) -> list[bool]:
        n = len(toks)
        ok = [False] * (n + 1)
        for j in range(n - 1, -1, -1):
            t = toks[j]
            if t in embedded_pred_starters:
                ok[j] = True
            elif t in non_np_mod:
                ok[j] = False
            else:
                ok[j] = ok[j + 1]
        return ok

    def _build_prev_det(toks: Sequence[str]) -> list[int]:
        n = len(toks)
        pdet = [-1] * n
        open_det = -1
        for j in range(n):
            pdet[j] = open_det
            t = toks[j]
            if t in _SUBJECT_LEAD_DETS:
                open_det = j
            elif t in non_np_mod:
                open_det = -1
        return pdet

    def _entity_np_spans(
        toks: Sequence[str],
        norms: Sequence[str],
        *,
        pred_ok: Sequence[bool],
        prev_det: Sequence[int],
        last_anaph: int,
    ) -> list[tuple[int, int, int]]:
        spans: list[tuple[int, int, int]] = []
        n_toks = len(toks)
        for n in norms:
            for s, e in _contiguous_entity_spans(toks, n):
                np_s = s
                pred_i = e + 1 if e < n_toks and toks[e] in entity_head_nouns else e
                heads_pred = pred_ok[pred_i]
                if np_s > 0 and toks[np_s - 1] in _SUBJECT_LEAD_DETS:
                    np_s -= 1
                elif np_s > 0:
                    cand_d = prev_det[np_s]
                    if cand_d != -1 and not (
                        heads_pred
                        and cand_d > 0
                        and toks[cand_d - 1] in _ENDPOINT_COMPLEMENT_PREPS
                    ):
                        if toks[cand_d] in ("this", "that"):
                            if e < n_toks and (
                                toks[e] in det_np_followers
                                or last_anaph >= e
                            ):
                                np_s = cand_d
                        else:
                            np_s = cand_d
                if np_s > 0 and toks[np_s - 1] == "that" and toks[np_s] in _SUBJECT_LEAD_DETS:
                    np_s -= 1
                spans.append((np_s, s, e))
        return spans

    def _clause_anaphor_indices(
        toks: Sequence[str],
        np_spans: Sequence[tuple[int, int, int]],
        *,
        after_spans: Sequence[tuple[int, int, int]] = (),
    ) -> list[int]:
        n_toks = len(toks)
        max_after_oe = max((oe for _os, _obs, oe in after_spans), default=-1)
        diff = [0] * (n_toks + 1)
        max_np_ns = -1
        for ns, _bs, ne in np_spans:
            if ns > max_np_ns:
                max_np_ns = ns
            lo = max(0, ns)
            hi = min(n_toks, ne)
            if lo < hi:
                diff[lo] += 1
                diff[hi] -= 1
        in_np = [False] * n_toks
        depth = 0
        last_free_anaph = -1
        for i in range(n_toks):
            depth += diff[i]
            covered = depth > 0
            in_np[i] = covered
            t = toks[i]
            if t in _PART_REF_ANAPHORA and not (t in ("this", "that") and covered):
                last_free_anaph = i
        idxs: list[int] = []
        for i, t in enumerate(toks):
            if t not in _PART_REF_ANAPHORA:
                continue
            if i < max_after_oe:
                continue
            if t in ("this", "that"):
                if in_np[i]:
                    continue
                if (
                    t == "that"
                    and i > 0
                    and i + 1 < n_toks
                    and toks[i - 1] not in non_comp_prev
                    and toks[i + 1] not in subj_followers
                    and (max_np_ns > i or last_free_anaph > i)
                ):
                    continue
            idxs.append(i)
        return idxs

    plural_head_nouns = frozenset({n for n in entity_head_nouns if n.endswith("s")})

    def _has_dropped_a_after(
        tok_idx: int,
        toks: Sequence[str],
        raw: str,
        starts: Sequence[int],
    ) -> bool:
        if tok_idx + 1 >= len(toks):
            return False
        seg_start = starts[tok_idx]
        seg_end = starts[tok_idx + 1]
        if seg_start >= seg_end or seg_end > len(raw):
            return False
        raw_seg = raw[seg_start:seg_end]
        norm_seg = raw_seg.casefold() if raw_seg.isascii() else _normalize_width_and_fold(raw_seg)
        return bool(_DROPPED_A_RE.search(norm_seg))

    def _has_no_gap_tokens(
        tok_idx: int,
        toks: Sequence[str],
        raw: str,
        starts: Sequence[int],
    ) -> bool:
        if tok_idx + 1 >= len(toks):
            return False
        seg_start = starts[tok_idx]
        seg_end = starts[tok_idx + 1]
        if seg_start >= seg_end or seg_end > len(raw):
            return False
        raw_seg = raw[seg_start:seg_end]
        norm_seg = raw_seg.casefold() if raw_seg.isascii() else _normalize_width_and_fold(raw_seg)
        tok = toks[tok_idx]
        return norm_seg.startswith(tok) and not norm_seg[len(tok):].strip()

    def _is_explicit_comp_that(
        np_s: int,
        toks: Sequence[str],
        raw: str,
        starts: Sequence[int],
    ) -> bool:
        return (
            np_s > 0
            and toks[np_s] == "that"
            and (
                (np_s + 1 < len(toks) and toks[np_s + 1] in _SUBJECT_LEAD_DETS)
                or _has_dropped_a_after(np_s, toks, raw, starts)
            )
        )

    ly_non_advs = frozenset({
        "supply", "family", "assembly", "reply", "ally", "rally",
        "monopoly", "anomaly", "apply", "comply", "rely", "imply", "multiply",
    })

    singular_time_units = frozenset({
        "time", "day", "week", "month", "year", "quarter",
    })

    def _is_ly_adverb(t: str) -> bool:
        stem = t.rsplit("-", 1)[-1]
        return len(stem) > 3 and stem.endswith("ly") and stem not in ly_non_advs

    def _is_adjunct_only_tail(
        toks: Sequence[str],
        start_i: int,
        raw: str,
        starts: Sequence[int],
    ) -> bool:
        """True when ``toks[start_i:]`` consists solely of temporal/frequency adjuncts with no predicate verb."""
        tail = toks[start_i:]
        if not tail or not any(t in _TEMPORAL_FREQ_CORE for t in tail):
            return False
        for off, t in enumerate(tail):
            if t in _TEMPORAL_FREQ_ALL or _is_ly_adverb(t):
                continue
            if (
                t == "last"
                and off + 1 < len(tail)
                and tail[off + 1] in singular_time_units
                and _has_no_gap_tokens(start_i + off, toks, raw, starts)
            ):
                continue
            return False
        return True

    contrast_direct_preps = frozenset({"unlike", "outside"})
    contrast_preds_before_prep = frozenset({
        "separate", "separately", "unrelated", "different", "distinct",
        "independent", "independently", "apart", "outside",
    })

    def _has_real_neg(toks: Sequence[str], end: int) -> bool:
        hi = min(len(toks), end)
        for i in range(hi - 1, -1, -1):
            tok = toks[i]
            if tok in _CLAUSE_INTRO_WORDS or tok in ("which", "who", "whom", "whose"):
                break
            if tok in _FOLLOWUP_NEGATIONS and tok != "without":
                return True
        return False

    def _is_contrast_complement_ep(toks: Sequence[str], np_s: int) -> bool:
        """True only for unnegated lexical separation/contrast complements of an endpoint.

        Fail-closed structural boundary: ``part of`` / ``member of`` phrases (even negated,
        such as ``not part of`` or ``not the only part of``) are intentionally NOT exempted
        here because compositional negation scope over membership phrases belongs to Stage-3
        semantic review rather than token heuristics.
        """
        if (
            np_s > 0
            and toks[np_s - 1] in contrast_direct_preps
            and not _has_real_neg(toks, np_s - 1)
        ):
            return True
        return (
            np_s >= 2
            and toks[np_s - 1] in ("from", "to", "of")
            and toks[np_s - 2] in contrast_preds_before_prep
            and not _has_real_neg(toks, np_s - 2)
        )

    def _clause_subject_start(
        toks: Sequence[str],
        blocked_starts: AbstractSet[int] = frozenset(),
    ) -> int:
        i = 0
        while i < len(toks) and i not in blocked_starts and (
            toks[i] in lead_subj_advs or _is_ly_adverb(toks[i])
        ):
            i += 1
        return i

    def _clause_contests_containment(
        cl_toks_sub: Sequence[str],
        cl_raw_sub: str,
    ) -> bool:
        """True when a clause/relative-clause genuinely contests containment (not merely past availability to ``them``)."""
        if not cl_raw_sub:
            return False
        if _has_entitlement_restriction(cl_toks_sub, cl_raw_sub):
            return True
        if not _followup_has_contest_signal(cl_raw_sub):
            return False
        has_direct_denial = (
            any(t in (_FAST_STOP_WORDS - _FOLLOWUP_MODAL_HEDGES) for t in cl_toks_sub)
            or any(t in _FOLLOWUP_NEGATIONS for t in cl_toks_sub)
            or any(t in _TRANSITIVE_CONTEST_VERBS for t in cl_toks_sub)
            or _has_negative_nothing(cl_toks_sub)
            or _has_zero_quantifier(cl_raw_sub)
            or any(t in _GENERIC_PART_NOUNS for t in cl_toks_sub)
        )
        if has_direct_denial:
            return True
        return any(
            cl_toks_sub[i] in _OBJECT_ANAPHORS
            and not (
                cl_toks_sub[i] == "them"
                and i > 0
                and cl_toks_sub[i - 1] in ("to", "for")
            )
            for i in range(1, len(cl_toks_sub))
        )

    def _endpoint_governs_clause(
        toks: Sequence[str],
        ep_np_spans: Sequence[tuple[int, int, int]],
        before_idx: int | None,
        *,
        has_other_subj: bool = False,
        raw: str = "",
        starts: Sequence[int] = (),
    ) -> bool:
        for np_s, _bs, ee in ep_np_spans:
            pred_i = ee + 1 if ee < len(toks) and toks[ee] in entity_head_nouns else ee
            if np_s > 0 and toks[np_s - 1] in _ENDPOINT_COMPLEMENT_PREPS:
                if (
                    pred_i < len(toks)
                    and toks[pred_i] in rel_pronouns
                    and starts
                    and _clause_contests_containment(toks[pred_i:], raw[starts[pred_i]:])
                ):
                    return True
                continue
            if before_idx is not None and ee > before_idx:
                continue
            if (
                has_other_subj
                and np_s > 0
                and toks[np_s - 1] in np_obj_verbs
                and not _is_explicit_comp_that(np_s, toks, raw, starts)
            ):
                if pred_i < len(toks) and toks[pred_i] in rel_pronouns:
                    if starts and _clause_contests_containment(toks[pred_i:], raw[starts[pred_i]:]):
                        return True
                    scan_i = before_idx + 1 if before_idx is not None else len(toks)
                else:
                    scan_i = pred_i
                if not any(t in embedded_pred_starters for t in toks[scan_i:]):
                    continue
            return True
        return False

    anaph_subj_followers = (
        subj_followers | _ENTITLEMENT_COST_VERBS | _ENTITLEMENT_REQUIRE_VERBS
    )

    def _has_following_coordinated_denial(ci: int) -> tuple[bool, bool]:
        """Return ``(has_denial, has_subjless_present_vp)`` before another third-party entity."""
        has_denial = False
        has_subjless_present_vp = False
        for cj in range(ci + 1, len(clauses)):
            nxt_cl = clauses[cj]
            nxt_norm = _norm_ws_fold(nxt_cl)
            if any(_contains_anchor_precomputed(nxt_norm, on) for on in other_norms):
                break
            nxt_toks = _raw_token_seq(nxt_cl)
            if not nxt_toks:
                continue
            vp_i = 0
            while vp_i < len(nxt_toks) and (
                nxt_toks[vp_i] in pre_verb_advs
                or _is_ly_adverb(nxt_toks[vp_i])
            ):
                vp_i += 1
            if vp_i < len(nxt_toks) and nxt_toks[vp_i] in embedded_pred_starters:
                has_denial = True
                vp_head = nxt_toks[vp_i]
                if (
                    not vp_head.endswith("ed")
                    and vp_head not in _POSSESSIVE_NON_PRESENT_AUX
                    and vp_head != "did"
                ):
                    has_subjless_present_vp = True
                continue
            if (
                _has_object_anaphor(nxt_toks)
                and (
                    _followup_has_contest_signal(nxt_cl)
                    or bool(frozenset(nxt_toks) & _FOLLOWUP_NEGATIONS)
                    or _has_negative_nothing(nxt_toks)
                )
            ):
                has_denial = True
                continue
            nxt_subj = (
                _raw_token_seq(_DISCOURSE_STRIP_RE.sub("", nxt_cl).strip())
                if _starts_with_opener(_normalize_width_and_fold(nxt_cl), _DISCOURSE_OPENERS)
                else nxt_toks
            )
            if (
                nxt_subj
                and nxt_subj[0] in _PART_REF_ANAPHORA
                and not (
                    nxt_subj[0] in ("this", "that")
                    and len(nxt_subj) >= 2
                    and nxt_subj[1] not in anaph_subj_followers
                )
                and _followup_has_contest_signal(nxt_cl)
            ):
                has_denial = True
        return has_denial, has_subjless_present_vp

    def _embedded_endpoint_subject_start(
        toks: Sequence[str],
        ep_np_spans: Sequence[tuple[int, int, int]],
        ci: int,
        raw: str,
        starts: Sequence[int],
        *,
        pred_ok: Sequence[bool],
    ) -> int | None:
        """Return the embedded endpoint start when a clause-taking ``that`` clause introduces it.

        Fail-closed structural boundary: clause-taking matrix verbs followed by any
        non-empty, non-adjunct tail conservatively veto rather than attempting to
        distinguish modifier/recipient PPs from irregular or capitalized finite verbs.
        Strict NP-object verbs in ``np_obj_verbs`` remain skipped unless an explicit
        complementizer (``that <det>`` / ``that a``) appears.
        """
        for np_s, bare_s, ee in ep_np_spans:
            if np_s > 0 and toks[np_s - 1] in _ENDPOINT_COMPLEMENT_PREPS:
                continue
            head_is_plural = ee < len(toks) and toks[ee] in plural_head_nouns
            pred_i = ee + 1 if ee < len(toks) and toks[ee] in entity_head_nouns else ee
            if pred_ok[pred_i]:
                return bare_s
            explicit_comp_that = _is_explicit_comp_that(np_s, toks, raw, starts)
            has_comp_that = explicit_comp_that or (
                np_s > 0
                and toks[np_s] == "that"
                and toks[np_s - 1] not in np_obj_verbs
            )
            if not has_comp_that:
                continue
            has_denial, has_subjless_present_vp = _has_following_coordinated_denial(ci)
            if not has_denial:
                continue
            eff_pred_i = ee if (head_is_plural and has_subjless_present_vp) else pred_i
            if eff_pred_i < len(toks) and (
                explicit_comp_that or not _is_adjunct_only_tail(toks, eff_pred_i, raw, starts)
            ):
                return bare_s
        return None

    present_rel_vp_heads = (
        frozenset({
            "is", "are", "has", "have", "does", "do",
            "can", "cannot", "will", "may", "shall",
            "might", "could", "would", "should",
            "remains", "remain", "stays", "stay",
            "requires", "require", "costs", "cost",
            "lacks", "lack", "excludes", "exclude",
            "omits", "omit", "forbids", "forbid",
            "prohibits", "prohibit", "drops", "drop",
            "removes", "remove", "misses", "miss",
        })
        | _FOLLOWUP_NEGATIONS
        | _FAST_VERB_CUES
    )
    plural_only_rel_vp_heads = frozenset({
        "are", "have", "do", "remain", "stay", "require", "cost",
        "lack", "exclude", "omit", "forbid", "prohibit", "drop", "remove", "miss",
        "include", "contain", "bundle", "comprise", "deliver", "embed",
        "offer", "provide", "ship",
    })
    singular_only_rel_vp_heads = frozenset({
        "is", "has", "does", "remains", "stays", "requires", "costs",
        "lacks", "excludes", "omits", "forbids", "prohibits", "drops", "removes", "misses",
        "includes", "contains", "bundles", "comprises", "delivers", "embeds",
        "offers", "provides", "ships",
    })

    def _ep_rel_clause_info(
        toks: Sequence[str],
        ep_np_spans: Sequence[tuple[int, int, int]],
    ) -> tuple[bool, bool]:
        """Return ``(has_rel_clause, ep_is_plural)`` when a topic endpoint NP opens a relative clause."""
        for _np_s, _bs, ee in ep_np_spans:
            ep_plural = ee < len(toks) and toks[ee] in plural_head_nouns
            pred_i = ee + 1 if ee < len(toks) and toks[ee] in entity_head_nouns else ee
            if pred_i < len(toks) and toks[pred_i] in rel_pronouns:
                return True, ep_plural
        return False, False

    def _is_explicit_endpoint_denial(
        cl_text: str,
        cl_toks: Sequence[str],
        *,
        allow_anaph_subj: bool = True,
        allow_rel_vp: bool = False,
        rel_ep_plural: bool = False,
    ) -> bool:
        """True when a subsequent clause explicitly denies containment of a prior endpoint.

        Fail-closed structural boundary: explicit part-noun subjects (``this/that <part>``),
        ``it`` containment denials, and number-agreeing present-tense VPs coordinated with an
        open relative clause on the endpoint conservatively veto rather than attempting
        lexical report-attachment exemptions. Unambiguous third-party matrix actions
        (past-tense VPs, ``they`` subjects, number-mismatched coordinated VPs, and non-relative
        coordinated VPs) remain owned by the third-party subject.
        """
        subj = (
            _raw_token_seq(_DISCOURSE_STRIP_RE.sub("", cl_text).strip())
            if _starts_with_opener(_normalize_width_and_fold(cl_text), _DISCOURSE_OPENERS)
            else cl_toks
        )
        if len(subj) < 2 or not _clause_contests_containment(subj, cl_text):
            return False
        if allow_anaph_subj:
            if subj[0] in ("this", "that") and subj[1] in _GENERIC_PART_NOUNS:
                return True
            if subj[0] in _PART_REF_ANAPHORA:
                if subj[0] in ("this", "that") and subj[1] not in anaph_subj_followers:
                    return False
                tail = subj[1:]
                if any(t in _GENERIC_PART_NOUNS for t in tail):
                    return True
                if subj[0] == "it":
                    return _has_object_anaphor(tail) or _has_entitlement_restriction(tail, cl_text)
                return False
        if not allow_rel_vp:
            return False
        vp_i = 0
        while vp_i < len(subj) and (
            subj[vp_i] in pre_verb_advs or _is_ly_adverb(subj[vp_i])
        ):
            vp_i += 1
        if vp_i >= len(subj) or subj[vp_i] not in present_rel_vp_heads:
            return False
        head_i = vp_i
        if subj[head_i] in ("never", "not"):
            head_i += 1
            while head_i < len(subj) and (
                subj[head_i] in pre_verb_advs or _is_ly_adverb(subj[head_i])
            ):
                head_i += 1
        if head_i < len(subj):
            if not rel_ep_plural and subj[head_i] in plural_only_rel_vp_heads:
                return False
            if rel_ep_plural and subj[head_i] in singular_only_rel_vp_heads:
                return False
        vp_slice = subj[vp_i:]
        vp_tail = subj[vp_i + 1:]
        return (
            any(t in _GENERIC_PART_NOUNS for t in vp_tail)
            or _has_object_anaphor(vp_slice)
            or _has_entitlement_restriction(vp_slice, cl_text)
        )

    eligible: list[tuple[int, str, bool]] = []
    seen_other_subj = False
    seen_other_had_ep = False
    seen_other_rel_ep = False
    seen_other_rel_ep_plural = False
    for ci, cl in enumerate(clauses):
        cl_raw, cl_toks, cl_starts = _tokenise_with_spans(cl)
        if not cl_toks:
            continue
        cl_norm = _norm_ws_fold(cl)
        cl_other_norms = [on for on in other_norms if _contains_anchor_precomputed(cl_norm, on)]
        cl_ep_norms = [en for en in endpoint_norms if _contains_anchor_precomputed(cl_norm, en)]
        cl_pred_ok = _build_pred_ok(cl_toks) if (cl_ep_norms or cl_other_norms) else ()
        cl_prev_det = _build_prev_det(cl_toks) if (cl_ep_norms or cl_other_norms) else ()
        cl_last_anaph = (
            max((k for k, t in enumerate(cl_toks) if t in _PART_REF_ANAPHORA), default=-1)
            if (cl_ep_norms or cl_other_norms)
            else -1
        )
        ep_np_spans = (
            _entity_np_spans(
                cl_toks, cl_ep_norms,
                pred_ok=cl_pred_ok, prev_det=cl_prev_det, last_anaph=cl_last_anaph,
            )
            if cl_ep_norms
            else []
        )
        has_endpoint = bool(cl_ep_norms)
        has_topic_ep = any(
            not _is_contrast_complement_ep(cl_toks, np_s)
            for np_s, _bs, _ee in ep_np_spans
        )
        ep_has_rel, ep_rel_plural = (
            _ep_rel_clause_info(cl_toks, ep_np_spans) if ep_np_spans else (False, False)
        )
        is_fronted = ci == 0 and fronted_sub
        if cl_other_norms:
            other_np_spans = _entity_np_spans(
                cl_toks, cl_other_norms,
                pred_ok=cl_pred_ok, prev_det=cl_prev_det, last_anaph=cl_last_anaph,
            )
            subj_start = _clause_subject_start(
                cl_toks, {ns for ns, _bs, _ne in other_np_spans},
            )
            other_subj_spans = [(ns, bs, ne) for ns, bs, ne in other_np_spans if ns == subj_start]
            all_np_spans = [*ep_np_spans, *other_np_spans]
            anaph_idxs = _clause_anaphor_indices(
                cl_toks, all_np_spans, after_spans=other_subj_spans,
            )
            if anaph_idxs:
                embedded_anaph = next(
                    (
                        ai for ai in anaph_idxs
                        if cl_toks[ai] in _CONTRACTED_SUBJECT_ANAPHORS
                        or (ai + 1 < len(cl_toks) and cl_toks[ai + 1] in _EMBEDDED_SUBJECT_AUX)
                    ),
                    None,
                )
                first_anaph = embedded_anaph if embedded_anaph is not None else anaph_idxs[0]
                ep_governs = has_endpoint and _endpoint_governs_clause(
                    cl_toks, ep_np_spans, first_anaph,
                    has_other_subj=bool(other_subj_spans),
                    raw=cl_raw,
                    starts=cl_starts,
                )
                same_clause_other_owns = (
                    bool(other_subj_spans)
                    and embedded_anaph is None
                    and not ep_governs
                )
                if not same_clause_other_owns and ep_governs:
                    seen_other_subj = False
                    seen_other_had_ep = False
                    seen_other_rel_ep = False
                    seen_other_rel_ep_plural = False
                if seen_other_subj or same_clause_other_owns:
                    if (same_clause_other_owns or (seen_other_subj and other_subj_spans)) and not is_fronted:
                        seen_other_subj = True
                        seen_other_had_ep = has_topic_ep
                        seen_other_rel_ep = ep_has_rel
                        seen_other_rel_ep_plural = ep_rel_plural
                    continue
                out_cl = (
                    cl_raw[cl_starts[embedded_anaph]:]
                    if embedded_anaph is not None and embedded_anaph > 0 and not has_endpoint
                    else cl
                )
                eligible.append((ci, out_cl, False))
                continue
            ep_emb_start = (
                _embedded_endpoint_subject_start(
                    cl_toks, ep_np_spans, ci, cl_raw, cl_starts, pred_ok=cl_pred_ok,
                )
                if has_endpoint else None
            )
            if ep_emb_start is not None:
                seen_other_subj = False
                seen_other_had_ep = False
                seen_other_rel_ep = False
                seen_other_rel_ep_plural = False
                eligible.append((ci, cl_raw[cl_starts[ep_emb_start]:], False))
                continue
            if other_subj_spans and not is_fronted:
                seen_other_subj = True
                seen_other_had_ep = has_topic_ep
                seen_other_rel_ep = ep_has_rel
                seen_other_rel_ep_plural = ep_rel_plural
            continue
        anaph_idxs = _clause_anaphor_indices(cl_toks, ep_np_spans)
        first_a = anaph_idxs[0] if anaph_idxs else None
        ep_unlocked = False
        if has_endpoint and _endpoint_governs_clause(
            cl_toks, ep_np_spans, first_a, raw=cl_raw, starts=cl_starts,
        ):
            seen_other_subj = False
            seen_other_had_ep = False
            seen_other_rel_ep = False
            seen_other_rel_ep_plural = False
        elif (
            seen_other_subj
            and (seen_other_had_ep or seen_other_rel_ep)
            and _is_explicit_endpoint_denial(
                cl, cl_toks,
                allow_anaph_subj=seen_other_had_ep,
                allow_rel_vp=seen_other_rel_ep,
                rel_ep_plural=seen_other_rel_ep_plural,
            )
        ):
            seen_other_subj = False
            seen_other_had_ep = False
            seen_other_rel_ep = False
            seen_other_rel_ep_plural = False
            ep_unlocked = True
        if seen_other_subj:
            continue
        eligible.append((ci, cl, ep_unlocked))
    return eligible, total


def _unowned_followup_clauses(
    sc: str,
    other_norms: Sequence[str],
    *,
    endpoint_norms: Sequence[str] = (),
) -> tuple[list[tuple[int, str]], int]:
    """Return ``([(clause_idx, clause_text), ...], total_clauses)`` not owned by another entity subject."""
    analyzed, total = _analyze_followup_clauses(sc, other_norms, endpoint_norms=endpoint_norms)
    return [(ci, cl) for ci, cl, _unlocked in analyzed], total


def _followup_vetoes_fast_path(
    turn: str,
    other_entities: Sequence[str],
    extra_cues: Sequence[str] | frozenset[str] = (),
    *,
    other_norms: Sequence[str] | None = None,
    endpoint_norms: Sequence[str] = (),
) -> bool:
    """True when an unanchored follow-up turn structurally contests the prior turn."""
    raw = str(turn or "").strip()
    if not raw:
        return False

    eff_other_norms = (
        tuple(other_norms)
        if other_norms is not None
        else tuple(
            na for name in other_entities
            if (na := _norm_anchor_key(name)) and _has_word_char(na)
        )
    )

    raw_has_other = (
        any(_contains_anchor_precomputed(_norm_ws_fold(raw), on) for on in eff_other_norms)
        if eff_other_norms
        else False
    )

    def _sentence_triggers_followup(
        sc_clean: str, delim: str, *, is_correction: bool,
    ) -> bool:
        eligible, total = _unowned_followup_clauses(
            sc_clean,
            eff_other_norms if raw_has_other else (),
            endpoint_norms=endpoint_norms,
        )
        for ci, cl in eligible:
            is_last = ci == total - 1
            if is_correction:
                eff_d = (delim or ("?" if _is_question_text(cl) else "")) if is_last else ""
                cl_low = _normalize_width_and_fold(cl).replace("\u2019", "'").strip()
                words = re.findall(r"[a-z]+", cl_low)
                if (
                    _starts_with_opener(cl_low, _ELLIPTICAL_CONTINUATION_OPENERS)
                    or _sentence_qualifies_followup(
                        cl, eff_d, extra_cues,
                        allow_bare_fragment=(total == 1),
                    )
                    or (
                        words
                        and words[0] in _CORRECTION_ANAPHOR_WORDS
                        and _followup_has_contest_signal(cl, eff_d, extra_cues)
                    )
                ):
                    return True
            else:
                eff_delim = delim if is_last else ("?" if _is_question_text(cl) else "")
                if _sentence_qualifies_followup(
                    cl, eff_delim, extra_cues,
                    allow_bare_fragment=(total == 1),
                ):
                    return True
        return False

    m = _CORRECTION_PREFIX_RE.match(raw)
    if m:
        rest = raw[m.end():].strip()
        if not rest:
            return False
        for seg in (s.strip() for s in re.split(r"[:\uff1a]", rest) if s.strip()):
            for sc, sd in _split_sentences(seg):
                sc_clean = sc.strip()
                if sc_clean and _sentence_triggers_followup(sc_clean, sd, is_correction=True):
                    return True
        return False
    for chunk, delim in _split_sentences(raw):
        sc_clean = chunk.strip()
        if sc_clean and _sentence_triggers_followup(sc_clean, delim, is_correction=False):
            return True
    return False


_MONEY_SENTINEL: str = "\ue000"
_MONEY_NUM_PAT: str = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?[kKmMbB]?"
_MONEY_CADENCE_PAT: str = r"(?i:\s*(?:/\s*|(?:per|a|an)\s+)(?:mo|month|yr|year|user|seat|day|week)\b)*"
_MONEY_EXPR_RE = re.compile(
    rf"(?:"
    rf"[{_CURRENCY_SYM_CLS}]\s*{_MONEY_NUM_PAT}"
    rf"(?:\s*(?:(?i:{_ISO_TIER1_CODES})|(?:{_ISO_TIER2_CODES}|PHP))(?![A-Za-z]))?"
    rf"|(?<![A-Za-z])(?:(?i:{_ISO_TIER1_CODES})|(?:{_ISO_TIER2_CODES}))\s*{_MONEY_NUM_PAT}"
    rf"|(?<![A-Za-z])PHP\s*(?:\d{{2,}}(?:,\d{{3}})*(?:\.\d+)?[kKmMbB]?|\d,\d{{3}}(?:,\d{{3}})*(?:\.\d+)?[kKmMbB]?)"
    rf"|(?<![A-Za-z0-9_]){_MONEY_NUM_PAT}\s*(?:(?i:{_ISO_TIER1_CODES}|{_CURRENCY_WORDS_PAT})|(?:{_ISO_TIER2_CODES}|PHP))(?![A-Za-z])"
    rf"|(?<![A-Za-z])(?i:a|an|one|two|three|four|five|six|seven|eight|nine|ten)\s+(?i:{_CURRENCY_WORDS_PAT})(?![A-Za-z])"
    rf"){_MONEY_CADENCE_PAT}"
)
_PRICE_PROD_NOUN_PAT: str = r"(?:add-on|addon|upgrades?|plan|tier|subscriptions?|licenses?|fees?|features?)"
_PRICE_TAIL_PAT: str = (
    rf"(?:\s+(?:extra|more|total|annually|monthly|yearly|upfront|one-time|"
    rf"paid\s+(?:annually|monthly|yearly|upfront)|(?:paid\s+)?{_PRICE_PROD_NOUN_PAT}))?[\s.!?]*$"
)
_PRICE_COST_REQ_RE = re.compile(
    rf"^(?:"
    rf"(?:(?:it|that|this|they|which)\s+(?:does\s+not\s+|do\s+not\s+|never\s+|not\s+only\s+|also\s+|still\s+)?)?"
    rf"(?:costs?|charges?|requires?)\s+(?:(?:a|an|the|extra)\s+)?(?:paid\s+)?{_MONEY_SENTINEL}{_PRICE_TAIL_PAT}"
    rf"|(?:it|that|this)\s+is\s+the\s+only\s+(?:thing|one|feature)\s+that\s+"
    rf"(?:costs?|charges?|requires?)\s+(?:(?:a|an|the|extra)\s+)?{_MONEY_SENTINEL}{_PRICE_TAIL_PAT}"
    rf"|(?:(?:the|a|an|this|that)\s+)?{_PRICE_PROD_NOUN_PAT}\s+"
    rf"(?:costs?|charges?|requires?)\s+(?:(?:a|an|the|extra)\s+)?{_MONEY_SENTINEL}{_PRICE_TAIL_PAT}"
    rf"|{_MONEY_SENTINEL}\s+is\s+required[\s.!?]*$"
    rf")",
    re.IGNORECASE,
)
_PRICE_PAID_NP_RE = re.compile(
    rf"^(?:(?:it|that|this)\s+is\s+)?(?:(?:a|the)\s+)?(?:"
    rf"paid\s+{_MONEY_SENTINEL}\s+{_PRICE_PROD_NOUN_PAT}"
    rf"|{_MONEY_SENTINEL}\s+paid\s+{_PRICE_PROD_NOUN_PAT}"
    rf"|{_MONEY_SENTINEL}\s+(?:add-on|addon|upgrades?|plan|tier|subscriptions?|licenses?|fees?)"
    rf")[\s.!?]*$",
    re.IGNORECASE,
)
_PRICE_ONLY_FOR_RE = re.compile(
    rf"^only\s+for\s+(?:(?:a|an|the)\s+)?{_MONEY_SENTINEL}(?:\s+(?:extra|more|{_PRICE_PROD_NOUN_PAT}))?[\s.!?]*$",
    re.IGNORECASE,
)
_COND_SPLIT_RE = re.compile(r"\b(?:unless|if|except|only\s+when)\b", re.IGNORECASE)
_COND_SUBJ_PAT: str = r"(?:(?:you|they|we|one|customers?|users?|a\s+customer|a\s+user)\s+)?"
_PRICE_COND_PREFIX_RE = re.compile(
    r"^(?:"
    r"(?:only)?"
    r"|(?:(?:it|that|this|they)\s+(?:is|are|was|were)\s+)?(?:not\s+|never\s+|no\s+longer\s+)?(?:only\s+)?"
    r"(?:included|excluded|available|unavailable|free|supported|unsupported|enabled|disabled|offered|shipped|bundled|provided)"
    r"(?:\s+(?P<prep>in|with|on|for)\s+(?P<prep_ref>[^\s.!?]+(?:\s+(?!only\b)[^\s.!?]+)?))?(?:\s+only)?"
    r"|(?P<subj>[^\s.!?]+(?:\s+[^\s.!?]+)?)\s+"
    r"(?:(?:does\s+not|do\s+not|never)\s+(?:include|contain|ship|offer|provide|bundle|support|cover)"
    r"|excludes?|omits?|includes?|contains?|ships?|offers?|provides?|bundles?|supports?)\s+"
    r"(?P<obj>[^\s.!?]+(?:\s+(?!only\b)[^\s.!?]+)?)(?:\s+only)?"
    r")[\s.!?]*$",
    re.IGNORECASE,
)
_PRICE_COND_TAIL_RE = re.compile(
    rf"^\s*(?:"
    rf"{_COND_SUBJ_PAT}(?:pay|pays|paying|purchase|purchases|purchasing|buy|buys|buying)\s+"
    rf"(?:(?:a|an|the|extra)\s+)?{_MONEY_SENTINEL}(?:\s+(?:extra|more|{_PRICE_PROD_NOUN_PAT}))?[\s.!?]*$"
    rf"|{_COND_SUBJ_PAT}(?:(?:have|has|had|get|gets|got|buy|buys|bought|purchase|purchases|purchased|"
    rf"need|needs|upgrade\s+to|on|with|for)\s+)?(?:a|an|the)\s+(?:paid\s+)?{_MONEY_SENTINEL}\s+"
    rf"(?:paid\s+)?{_PRICE_PROD_NOUN_PAT}[\s.!?]*$"
    rf"|(?:with|for)\s+{_MONEY_SENTINEL}\s+{_PRICE_PROD_NOUN_PAT}[\s.!?]*$"
    rf")",
    re.IGNORECASE,
)
_PRICE_SIBLING_CLAUSE_RE = re.compile(
    r"^(?:"
    r"(?:actually|however|wait|correction|update|note)"
    r"|(?:(?:paid|billed)\s+)?(?:annually|monthly|yearly|upfront)"
    r")[\s.!?]*$",
    re.IGNORECASE,
)
_PRICE_BENIGN_STATUS_RE = re.compile(
    r"^(?P<subj>[^\s.!?]+(?:\s+[^\s.!?]+)?)\s+(?:works|exists|runs|ships|applies)[\s.!?]*$",
    re.IGNORECASE,
)
_PRICE_GENERIC_REF_RE = re.compile(
    rf"^(?:(?:the|a|an|this|that)\s+)?(?:{_PRICE_PROD_NOUN_PAT}|package|bundle|product|edition|suite)$",
    re.IGNORECASE,
)
_PRICE_FALLBACK_NAME_RE = re.compile(r"^[A-Z][A-Za-z]+$")
_PRICE_PRONOUN_REFS: frozenset[str] = frozenset({"it", "this", "that", "them", "they"})
_FIRST_PERSON_CURRENCY_RE = re.compile(
    r"(?<![A-Za-z])(?:i|my|mine|me|i'm|i've|i'd|i'll)(?![A-Za-z])",
    re.IGNORECASE,
)
_PRIVATE_COMPENSATION_WORDS: frozenset[str] = frozenset({
    "salary", "salaries", "compensation", "payroll", "wage", "wages",
    "bonus", "bonuses", "stipend", "stipends",
    "earn", "earns", "earned", "earning", "earnings",
    "income", "paycheck", "paychecks",
})


def _normalize_price_text(text: object) -> str:
    raw = str(text or "").strip()
    if raw.isascii():
        return raw
    return unicodedata.normalize("NFKC", raw.translate(_CF_TRANS)).translate(_APOSTROPHES).strip()


def _is_allowed_price_ref(
    ref: str,
    endpoint_norm_set: AbstractSet[str] = frozenset(),
    *,
    allow_fallback_name: bool = True,
) -> bool:
    cleaned = ref.strip()
    if not cleaned:
        return False
    rf = _norm_ws_fold(cleaned).strip()
    if rf in _PRICE_PRONOUN_REFS or _PRICE_GENERIC_REF_RE.match(rf):
        return True
    if endpoint_norm_set:
        return rf in endpoint_norm_set
    return (
        allow_fallback_name
        and bool(_PRICE_FALLBACK_NAME_RE.fullmatch(cleaned))
        and rf not in _PRIVATE_COMPENSATION_WORDS
    )


def _price_prefix_matches(
    text: str,
    endpoint_norm_set: AbstractSet[str] = frozenset(),
) -> bool:
    m = _PRICE_COND_PREFIX_RE.match(text)
    if not m:
        return False
    prep_ref = m.group("prep_ref")
    if prep_ref is not None:
        prep = m.group("prep") or ""
        return _is_allowed_price_ref(
            prep_ref,
            endpoint_norm_set,
            allow_fallback_name=(prep.lower() != "for"),
        )
    subj = m.group("subj")
    if subj is not None:
        obj = m.group("obj") or ""
        return (
            _is_allowed_price_ref(subj, endpoint_norm_set)
            and _is_allowed_price_ref(obj, endpoint_norm_set)
        )
    return True


def _price_benign_status_matches(
    text: str,
    endpoint_norm_set: AbstractSet[str] = frozenset(),
) -> bool:
    m = _PRICE_BENIGN_STATUS_RE.match(text)
    if not m:
        return False
    return _is_allowed_price_ref(m.group("subj"), endpoint_norm_set)


def _clause_is_disclosable_price(
    cl: str,
    *,
    endpoint_norm_set: AbstractSet[str] = frozenset(),
) -> bool:
    """True only when a currency-bearing clause positively binds one monetary amount to a product price."""
    norm = _normalize_price_text(cl)
    if _MONEY_SENTINEL in norm:
        return False
    body = _strip_discourse_openers_linear(norm)
    replaced, count = _MONEY_EXPR_RE.subn(_MONEY_SENTINEL, body)
    if count != 1 or _has_currency(replaced):
        return False
    if (
        _PRICE_COST_REQ_RE.match(replaced)
        or _PRICE_PAID_NP_RE.match(replaced)
        or _PRICE_ONLY_FOR_RE.match(replaced)
    ):
        return True
    m_cond = _COND_SPLIT_RE.search(replaced)
    if not m_cond:
        return False
    prefix = replaced[:m_cond.start()].strip()
    return bool(
        _price_prefix_matches(prefix, endpoint_norm_set)
        and _PRICE_COND_TAIL_RE.match(replaced[m_cond.end():])
    )


def _anchored_price_refs(
    base_names: Iterable[str],
    primary_texts: Iterable[str] = (),
    other_norms: AbstractSet[str] = frozenset(),
) -> tuple[str, ...]:
    """In-scope endpoints plus already-disclosed capitalized names from non-currency primary text."""
    refs: list[str] = []
    seen: set[str] = set()
    for name in base_names:
        na = _norm_anchor_key(name)
        if na and _has_word_char(na) and na not in seen:
            seen.add(na)
            refs.append(na)
    for txt in primary_texts:
        s = str(txt or "")
        if not s or _has_currency(s):
            continue
        for w in _CASED_WORD_RE.findall(s):
            if not w[0].isupper():
                continue
            wf = _norm_ws_fold(w).strip()
            if (
                wf
                and wf not in seen
                and wf not in other_norms
                and wf not in _SAFE_SENTENCE_STARTERS
                and wf not in _PRIVATE_COMPENSATION_WORDS
            ):
                seen.add(wf)
                refs.append(wf)
    return tuple(refs)


def _lazy_anchored_price_refs(
    base_names: Iterable[str],
    primary_texts: Iterable[str] = (),
    other_norms: AbstractSet[str] = frozenset(),
) -> Callable[[], tuple[str, ...]]:
    cached: tuple[str, ...] | None = None

    def _get() -> tuple[str, ...]:
        nonlocal cached
        if cached is None:
            cached = _anchored_price_refs(base_names, primary_texts, other_norms)
        return cached

    return _get


def _is_private_currency_text(
    text: str,
    *,
    endpoint_norms: Sequence[str] | Callable[[], Sequence[str]] = (),
) -> bool:
    """True when any currency-bearing turn lacks affirmative product-pricing verification across its full context."""
    total_curr = _count_currency_matches(text)
    if total_curr == 0:
        return False
    norm_text = _normalize_price_text(text)
    if _FIRST_PERSON_CURRENCY_RE.search(norm_text):
        return True
    if frozenset(_raw_token_seq(norm_text)) & _PRIVATE_COMPENSATION_WORDS:
        return True
    resolved_eps = endpoint_norms() if callable(endpoint_norms) else endpoint_norms
    ep_set = frozenset(
        _norm_ws_fold(n).strip() for n in resolved_eps if n and str(n).strip()
    )
    verified_curr = 0
    for sc, _sd in _split_sentences(norm_text):
        sc_clean = sc.strip()
        if not sc_clean:
            continue
        sc_curr = _count_currency_matches(sc_clean)
        if sc_curr == 0:
            if not (
                _PRICE_SIBLING_CLAUSE_RE.match(sc_clean)
                or _price_prefix_matches(sc_clean, ep_set)
                or _price_benign_status_matches(sc_clean, ep_set)
            ):
                return True
            continue
        sent_has_price_clause = False
        for cl in _scoped_followup_clauses(sc_clean)[0]:
            cl_curr = _count_currency_matches(cl)
            if cl_curr == 0:
                if not (
                    _PRICE_SIBLING_CLAUSE_RE.match(cl)
                    or _price_prefix_matches(cl, ep_set)
                ):
                    return True
                continue
            if _clause_is_disclosable_price(cl, endpoint_norm_set=ep_set):
                sent_has_price_clause = True
                verified_curr += cl_curr
                continue
            cl_toks = _raw_token_seq(cl)
            if sent_has_price_clause and len(cl_toks) <= 1 and not any(ch.isdigit() for ch in cl):
                verified_curr += cl_curr
                continue
            return True
    return verified_curr != total_curr


def _is_followup_continuation(
    turn: str,
    other_entities: Sequence[str],
    extra_cues: Sequence[str] | frozenset[str] = (),
    *,
    endpoint_norms: Sequence[str] = (),
    price_endpoint_norms: Sequence[str] | Callable[[], Sequence[str]] | None = None,
) -> bool:
    """True when a contesting follow-up turn names no unrelated entity (message-level isolation)."""
    if not _followup_vetoes_fast_path(turn, other_entities, extra_cues, endpoint_norms=endpoint_norms):
        return False
    if any(name and _contains_anchor(turn, name) for name in other_entities):
        return False
    price_ep = endpoint_norms if price_endpoint_norms is None else price_endpoint_norms
    return not _is_private_currency_text(turn, endpoint_norms=price_ep)


def _item_is_contested(
    item: Mapping | None,
    other_names: Sequence[str] = (),
    extra_cues: Sequence[str] | frozenset[str] = (),
) -> bool:
    """True when a batch item is an unanchored contesting follow-up or contested text."""
    if not item:
        return False
    for field_name in ("content", "quote"):
        val = str(item.get(field_name) or "")
        if not val:
            continue
        if not item.get("about_entities") and _followup_vetoes_fast_path(
            val, other_names, extra_cues
        ):
            return True
        if _text_is_contested(val):
            return True
    return False


def _item_vetoes_followup(
    item: Mapping,
    other_entities: Sequence[str],
    extra_cues: Sequence[str] | frozenset[str] = (),
) -> bool:
    if item.get("about_entities"):
        return False
    return any(
        _followup_vetoes_fast_path(str(item.get(fn) or ""), other_entities, extra_cues)
        for fn in ("quote", "content")
    )


def _item_is_followup(
    item: Mapping,
    other_entities: Sequence[str],
    extra_cues: Sequence[str] | frozenset[str] = (),
    *,
    endpoint_names: Sequence[str] = (),
    price_endpoint_norms: Sequence[str] | Callable[[], Sequence[str]] | None = None,
) -> bool:
    """True when an untagged batch item's ``quote`` or ``content`` is an isolated contesting follow-up."""
    if item.get("about_entities"):
        return False
    fields = [str(item.get(fn) or "") for fn in ("quote", "content")]
    ep_norms = tuple(
        na for n in endpoint_names
        if (na := _norm_anchor_key(n)) and _has_word_char(na)
    )
    price_ep = ep_norms if price_endpoint_norms is None else price_endpoint_norms
    if any(
        (fv and any(name and _contains_anchor(fv, name) for name in other_entities))
        or _is_private_currency_text(fv, endpoint_norms=price_ep)
        for fv in fields
    ):
        return False
    return any(
        _is_followup_continuation(
            fv, other_entities, extra_cues,
            endpoint_norms=ep_norms,
            price_endpoint_norms=price_ep,
        )
        for fv in fields
    )


def _decl_item_contests(
    it: Mapping | None,
    src: str,
    src_norm: str,
    dst_norm: str,
    other_names: Sequence[str],
    declared_cue_tokens: Sequence[str] | frozenset[str],
) -> bool:
    if not it:
        return False
    if _item_is_contested(it, other_names, declared_cue_tokens):
        return True
    for fn in ("content", "quote"):
        val = str(it.get(fn) or "")
        if not val:
            continue
        if _followup_vetoes_fast_path(val, other_names, declared_cue_tokens):
            return True
        for sc, _sd in _split_sentences(val):
            if not sc.strip():
                continue
            sc_norm = _norm_ws_fold(sc)
            stoks_seq = _raw_token_seq(sc)
            mentions_ep = bool(
                (src_norm and _contains_anchor_precomputed(sc_norm, src_norm))
                or (dst_norm and _contains_anchor_precomputed(sc_norm, dst_norm))
            )
            mentions_anaph = bool(frozenset(stoks_seq) & _PART_REF_ANAPHORA) and not any(
                _contains_anchor(sc, on) for on in other_names
            )
            if (mentions_ep or mentions_anaph) and _sentence_qualifies_or_past_tense(sc, stoks_seq, src):
                return True
    return False


def _is_benign_cross_sent_the_only(
    clause: str,
    toks: Sequence[str],
    tok_set: frozenset[str],
    extra_cues: Sequence[str] | frozenset[str] = (),
) -> bool:
    """True when a cross-sentence pronoun clause only tripped ``_FOLLOWUP_REMOVAL_STOPS`` via benign ``the only``."""
    if "only" not in tok_set:
        return False
    if _has_currency(clause) or _has_zero_quantifier(clause):
        return False
    if any(
        t in _FOLLOWUP_REMOVAL_STOPS
        and not (t == "only" and i > 0 and toks[i - 1] == "the")
        for i, t in enumerate(toks)
    ):
        return False
    if tok_set & (
        _FOLLOWUP_RETRACTION_WORDS
        | _FOLLOWUP_NEGATIONS
        | _GENERIC_PART_NOUNS
        | _ENTITLEMENT_OBJECT_NOUNS
        | _ENTITLEMENT_STANDALONE_WORDS
        | _ENTITLEMENT_COST_VERBS
        | _ENTITLEMENT_REQUIRE_VERBS
        | _FOLLOWUP_CONTEST_CUES
        | frozenset({"one", "paywall", "reserved"})
    ):
        return False
    return not any(any(_cue_prefix_match(t, c) for c in extra_cues) for t in toks)


def _sentences_match_candidate_clause(
    sentences: Sequence[tuple[str, str]],
    cand_norms: Sequence[str],
    other_norms: Sequence[str],
    extra_cues: Sequence[str] | frozenset[str] = (),
) -> bool:
    cand_norm_set = frozenset(cand_norms)
    saw_prev_cand_sent = False
    for sc, sd in sentences:
        analyzed, total = _analyze_followup_clauses(sc, other_norms, endpoint_norms=cand_norms)
        if not analyzed:
            saw_prev_cand_sent = False
            continue
        saw_cand_header = False
        saw_cand_clause = False
        for ci, cl, unlocked_from_ep in analyzed:
            if unlocked_from_ep:
                return True
            cl_norm = _norm_ws_fold(cl)
            eff_sd = sd if ci == total - 1 else ""
            if cl_norm.strip(_SENT_STRIP_CHARS) in cand_norm_set:
                saw_cand_header = True
                saw_cand_clause = True
                continue
            cl_tok_seq = _raw_token_seq(cl)
            cl_tok_set = frozenset(cl_tok_seq)
            if any(_contains_anchor_precomputed(cl_norm, cn) for cn in cand_norms):
                saw_cand_header = False
                saw_cand_clause = True
                if _cand_sentence_relates_to_part(
                    cl, eff_sd, cl_tok_set, extra_cues, stoks_seq=cl_tok_seq,
                ):
                    return True
            elif (
                (saw_cand_clause or saw_prev_cand_sent)
                and (
                    (
                        (
                            bool(cl_tok_set & _PART_REF_ANAPHORA)
                            or _has_object_anaphor(cl_tok_seq)
                            or _has_negative_nothing(cl_tok_seq)
                        )
                        and _followup_has_contest_signal(cl, eff_sd, extra_cues)
                        and (
                            saw_cand_clause
                            or not _is_benign_cross_sent_the_only(cl, cl_tok_seq, cl_tok_set, extra_cues)
                        )
                    )
                    or (
                        (bool(cl_tok_set & _FOLLOWUP_NEGATIONS) or _has_negative_nothing(cl_tok_seq))
                        and _has_object_anaphor(cl_tok_seq)
                    )
                    or _sentence_qualifies_followup(
                        cl, eff_sd, extra_cues,
                        allow_bare_fragment=False, allow_subject_anaphor=False,
                    )
                )
            ) or (
                saw_cand_header
                and _sentence_qualifies_followup(
                    cl, eff_sd, extra_cues, allow_bare_fragment=False,
                )
            ):
                return True
        saw_prev_cand_sent = saw_cand_clause and (analyzed[-1][0] == total - 1)
    return False


def _cand_sentence_relates_to_part(
    sc: str,
    sd: str,
    stoks: frozenset[str],
    extra_cues: Sequence[str] | frozenset[str] = (),
    *,
    stoks_seq: Sequence[str] | None = None,
) -> bool:
    """True when a candidate-mentioning sentence anaphorically references/contests the part."""
    seq = stoks_seq if stoks_seq is not None else _raw_token_seq(sc)
    if _has_negative_nothing(seq):
        return True
    if _sentence_qualifies_followup(
        sc, sd, extra_cues,
        allow_bare_fragment=False, allow_subject_anaphor=False,
    ):
        return True
    if not (stoks & _PART_REF_ANAPHORA) and not _has_object_anaphor(seq):
        return False
    if _followup_has_contest_signal(sc, sd, extra_cues):
        return True
    return bool(stoks & (_FOLLOWUP_CONTEST_CUES | _FOLLOWUP_NEGATIONS | _FAST_STOP_WORDS))


_APOSTROPHE_RE = re.compile("[\u2019\u2018\u02bc]")
_SINGLE_NEWLINE_RE = re.compile(r"(?<!\n)\n(?!\n)")
_WS_RE = re.compile(r"\s+")
_WIDTH_TRANSLATE_TABLE: dict[int, str] = {
    _cp: "".join(chr(int(_part, 16)) for _part in _decomp.split()[1:])
    for _cp in range(0x0080, 0x10000)
    if (_decomp := unicodedata.decomposition(chr(_cp))).startswith(("<wide> ", "<narrow> "))
}
_WIDTH_CHAR_RE = re.compile(r"[\u3000\uff01-\uffee]")
_AM_VOWEL_TRANSLATE: dict[int, str] = {
    0x0E33: "\u0e4d\u0e32",  # THAI CHARACTER SARA AM
    0x0EB3: "\u0ecd\u0eb2",  # LAO VOWEL SIGN AM
}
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
    if "\u0e33" in s or "\u0eb3" in s:
        s = s.translate(_AM_VOWEL_TRANSLATE)
    return unicodedata.normalize("NFC", s).casefold()


def _collapse_ws(s: str) -> str:
    """Collapse Unicode whitespace runs to single ASCII space, preserving edge presence (exact ``_WS_RE.sub(" ", s)``)."""
    if (
        s.isascii()
        and "  " not in s
        and "\t" not in s
        and "\n" not in s
        and "\r" not in s
        and "\x0b" not in s
        and "\x0c" not in s
        and "\x1c" not in s
        and "\x1d" not in s
        and "\x1e" not in s
        and "\x1f" not in s
    ):
        return s
    core = " ".join(s.split())
    if not core:
        return " " if s else ""
    lead = " " if s[0].isspace() else ""
    trail = " " if s[-1].isspace() else ""
    return f"{lead}{core}{trail}" if (lead or trail) else core


def _norm_ws_fold(text: object) -> str:
    """Width-normalize, NFC-compose, casefold, and collapse whitespace runs."""
    return _collapse_ws(_normalize_width_and_fold(text))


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
) -> list[_PreparedTurn]:
    """Pre-normalize and pre-parse non-blank source turns once per dispatch."""
    if not source_turns:
        return []
    prepared: list[_PreparedTurn] = []
    turn_anaphora = _PART_REF_ANAPHORA | {"one", "anything", "nothing"}
    sent_cache: dict[tuple[str, str], tuple[str, frozenset[str], bool, bool, str]] = {}
    for raw in source_turns:
        raw_turn = str(raw or "")
        turn = raw_turn.strip()
        if not turn:
            continue
        collapsed = _SINGLE_NEWLINE_RE.sub(" ", turn) if "\n" in turn else turn
        norm_raw = _normalize_width_and_fold(turn)
        norm_turn = " ".join(norm_raw.split())
        raw_norm_turn = norm_turn if raw_turn == turn else _norm_ws_fold(raw_turn)
        encoded_len = len(json.dumps(raw_turn, ensure_ascii=False))
        keys: set[str] = set()
        full_key = norm_turn.strip(_SENT_STRIP_CHARS) if collapsed is turn else _normalize_sentence_key(collapsed)
        if full_key:
            keys.add(full_key)
        sents: list[tuple[str, str, str, frozenset[str]]] = []
        contested = False
        has_anaph = False
        for chunk, delim in _split_sentences(collapsed):
            if not chunk.strip():
                continue
            cache_key = (chunk, delim)
            cached_sent = sent_cache.get(cache_key)
            if cached_sent is None:
                chunk_fold = _normalize_width_and_fold(chunk)
                sc_norm = _collapse_ws(chunk_fold)
                ck = sc_norm.strip(_SENT_STRIP_CHARS)
                ck_full = (ck + ("?" if _is_question_text(delim) else "")) if ck else ""
                stoks_seq = _raw_token_seq(chunk)
                stoks = frozenset(stoks_seq)
                s_anaph = bool(stoks & turn_anaphora)
                s_contested = _sentence_is_contested(
                    chunk,
                    delim,
                    stoks_seq=stoks_seq,
                    stoks_set=stoks,
                    norm_chunk=chunk_fold,
                )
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
            raw_turn=raw_turn,
            turn=turn,
            norm_turn=norm_turn,
            raw_norm_turn=raw_norm_turn,
            encoded_len=encoded_len,
            sentence_keys=frozenset(keys),
            sentences=tuple(sents),
            is_contested=contested,
            has_turn_anaphora=has_anaph,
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


def _turn_has_unsafe_trailing_sentence(
    pt: _PreparedTurn,
    anchor_norms: Sequence[str],
) -> bool:
    """True when a multi-sentence source turn has a trailing unanchored, qualified, or anaphoric sentence."""
    if len(pt.sentences) < 2 or not anchor_norms:
        return False
    first_anchor = next(
        (
            idx for idx, (_sc, _sd, sc_norm, _st) in enumerate(pt.sentences)
            if any(_contains_anchor_precomputed(sc_norm, an) for an in anchor_norms)
        ),
        None,
    )
    if first_anchor is None:
        return False
    return any(
        _trailing_sentence_is_unsafe(sc, sd, sc_norm, stoks, anchor_norms)
        for sc, sd, sc_norm, stoks in pt.sentences[first_anchor + 1:]
    )


def _classify_part_evidence_item(
    item: Mapping,
    *,
    part_fold: str,
    part_norm: str,
    part_name: object,
    cand_names: Sequence[str],
    connected_cand_folds: set[str] | frozenset[str],
    connected_cand_names: Sequence[str],
    connected_cand_norms: Sequence[str],
    other_names: Sequence[str],
    other_norms: Sequence[str],
) -> tuple[str | None, bool]:
    """Classify one batch item's role relative to a part-of pair, shared by dispatch and grounding."""
    fields = [
        str(item.get(fn) or "")
        for fn in ("content", "quote")
        if str(item.get(fn) or "").strip()
    ]
    if not fields:
        return None, False
    item_ents = {_fold(raw) for raw in _iter_names(item.get("about_entities"))}
    blob_norm = _norm_ws_fold(" ".join(fields))
    names_other = any(
        _contains_anchor_precomputed(_norm_ws_fold(fv), on)
        for fv in fields for on in other_norms
    )
    ep_norms = tuple(x for x in (part_norm, *connected_cand_norms) if x)
    has_priv_curr = any(_is_private_currency_text(fv, endpoint_norms=ep_norms) for fv in fields)
    if (part_fold and part_fold in item_ents) or (
        part_norm and _contains_anchor_precomputed(blob_norm, part_norm)
    ):
        return "part", names_other
    if any(_contains_anchor_precomputed(blob_norm, cn) for cn in connected_cand_norms):
        sents = [
            (sc, sd)
            for fn in ("quote", "content")
            for sc, sd in _split_sentences(str(item.get(fn) or ""))
            if sc.strip()
        ]
        if _sentences_match_candidate_clause(sents, connected_cand_norms, other_norms):
            if has_priv_curr:
                return "veto_only", True
            return "cand_clause", names_other
        return None, False
    if item_ents & connected_cand_folds:
        if any(_followup_vetoes_fast_path(fv, other_names, other_norms=other_norms) for fv in fields):
            if has_priv_curr:
                return "veto_only", True
            return "cand_followup", names_other
        return None, False
    if _item_is_followup(item, other_names, endpoint_names=[str(part_name or ""), *cand_names]):
        return "followup", False
    if _item_vetoes_followup(item, other_names):
        return "veto_only", True
    return None, False


def _item_contests_part_containment(
    item: Mapping,
    *,
    item_role: str,
    part_name: object,
    part_norm: str,
    cand_norms: Sequence[str],
    other_names: Sequence[str],
    other_norms: Sequence[str],
    container_for_other_excl: object | None = None,
) -> bool:
    """True when an admitted item contests, qualifies, or shifts tense on the part-of relationship."""
    endpoint_norms = ([part_norm] if part_norm else []) + list(cand_norms)
    for field_name in ("content", "quote"):
        val = str(item.get(field_name) or "")
        if not val:
            continue
        if _followup_vetoes_fast_path(
            val, other_names, other_norms=other_norms, endpoint_norms=endpoint_norms,
        ):
            return True
        for sc_idx, (sc, sd) in enumerate(_split_sentences(val)):
            if not sc.strip():
                continue
            sc_norm = _norm_ws_fold(sc)
            stoks_seq = _raw_token_seq(sc)
            if (
                container_for_other_excl is not None
                and _is_other_container_exclusion(stoks_seq, part_name, container_for_other_excl)
            ):
                continue
            if _nothing_exception_affirms_part(
                sc, sd, stoks_seq, part_name, cand_norms=cand_norms,
            ):
                continue
            is_contested = _sentence_is_contested(sc, sd, stoks_seq=stoks_seq)
            is_qual_or_tense = (not is_contested) and _sentence_qualifies_or_past_tense(
                sc, stoks_seq, part_name,
            )
            if not (is_contested or is_qual_or_tense):
                continue
            mentions_p = bool(part_norm and _contains_anchor_precomputed(sc_norm, part_norm))
            mentions_c = any(_contains_anchor_precomputed(sc_norm, cn) for cn in cand_norms)
            mentions_other = any(_contains_anchor_precomputed(sc_norm, on) for on in other_norms)
            analyzed_clauses, _ = _analyze_followup_clauses(
                sc, other_norms, endpoint_norms=endpoint_norms,
            )
            has_unowned_anaph = any(
                unlocked
                or bool(frozenset(ctoks) & _PART_REF_ANAPHORA)
                or _has_object_anaphor(ctoks)
                for _ci, cl, unlocked in analyzed_clauses
                if (ctoks := _raw_token_seq(cl))
            )
            if item_role == "part":
                owns = mentions_p or has_unowned_anaph or (not mentions_other)
            elif item_role == "cand_clause":
                owns = (
                    (has_unowned_anaph and (mentions_c or len(stoks_seq) <= 6))
                    or (
                        mentions_c
                        and _sentences_match_candidate_clause([(sc, sd)], cand_norms, other_norms)
                    )
                )
            else:
                owns = (
                    (
                        sc_idx == 0
                        and _followup_vetoes_fast_path(
                            sc, other_names, other_norms=other_norms, endpoint_norms=endpoint_norms,
                        )
                    )
                    or has_unowned_anaph
                )
            if owns:
                return True
    return False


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


def _relevant_turns_and_veto(
    source_turns: Sequence[str] | None,
    anchors: Sequence[str],
    other_entities: Sequence[str],
    *,
    quote_anchors: Sequence[str] = (),
    exact_anchors: Sequence[str] = (),
    cand_names: Sequence[str] = (),
    extra_cand_names: Sequence[str] = (),
    extra_cues: Sequence[str] | frozenset[str] = (),
    prepared_turns: Sequence[_PreparedTurn] | None = None,
    anchor_turn_cache: dict[str, frozenset[int]] | None = None,
) -> tuple[list[str], list[str], list[str]]:
    """Return ``(relevant_turns, extra_continuation_turns, veto_only_turns)``."""
    if source_turns is None and prepared_turns is None:
        return [], [], []
    pturns = (
        list(prepared_turns)
        if prepared_turns is not None
        else _prepare_source_turns(source_turns)
    )
    valid_anchors = [str(a).strip() for a in anchors if str(a or "").strip()]
    valid_quotes = [str(a).strip() for a in quote_anchors if str(a or "").strip()]
    valid_exact = {
        key for a in exact_anchors
        if (key := _norm_anchor_key(a)) and _has_word_char(key)
    }
    if not pturns or (not valid_anchors and not valid_quotes and not valid_exact):
        return [], [], []
    cache = anchor_turn_cache if anchor_turn_cache is not None else {}
    other_norms = [
        na for on in other_entities
        if (na := _norm_anchor_key(on)) and _has_word_char(na)
    ]
    other_hit_set: set[int] = set()
    for on in other_norms:
        other_hit_set |= _turns_matching_anchor(on, pturns, cache)
    primary_anchored_set: set[int] = set()
    for anchor in valid_anchors:
        primary_anchored_set |= _turns_matching_anchor(_norm_anchor_key(anchor), pturns, cache)
    quote_anchored_set: set[int] = set()
    for qa in valid_quotes:
        quote_anchored_set |= _turns_matching_anchor(_norm_anchor_key(qa), pturns, cache)
    if valid_exact:
        for i, pt in enumerate(pturns):
            if pt.norm_turn.strip() in valid_exact:
                quote_anchored_set.add(i)
    quote_anchored_set -= primary_anchored_set
    anchored_set: set[int] = set(primary_anchored_set)
    veto_only_idx: set[int] = set()
    for i in sorted(quote_anchored_set):
        if i in other_hit_set:
            veto_only_idx.add(i)
        else:
            anchored_set.add(i)
    all_selected_or_veto = anchored_set | veto_only_idx
    cand_norms = [na for cn in cand_names if (na := _norm_anchor_key(cn)) and _has_word_char(na)]
    if extra_cand_names and all_selected_or_veto:
        seen_cn = set(cand_norms)
        for cn in extra_cand_names:
            na = _norm_anchor_key(cn)
            if not na or not _has_word_char(na) or na in seen_cn:
                continue
            if _turns_matching_anchor(na, pturns, cache) & all_selected_or_veto:
                cand_norms.append(na)
                seen_cn.add(na)
    endpoint_norms = [
        na for name in (*valid_anchors, *cand_names)
        if (na := _norm_anchor_key(name)) and _has_word_char(na)
    ]
    other_norm_set = frozenset(other_norms)
    price_ep_norms = _lazy_anchored_price_refs(
        (*valid_anchors, *cand_names),
        [pturns[idx_a].turn for idx_a in anchored_set],
        other_norm_set,
    )
    if cand_norms:
        cand_hit_idxs: set[int] = set()
        for cn in cand_norms:
            cand_hit_idxs |= _turns_matching_anchor(cn, pturns, cache)
        for i in sorted(cand_hit_idxs - all_selected_or_veto):
            pt = pturns[i]
            has_cand_header = (":" in pt.turn or "\uff1a" in pt.turn) and any(
                f"{cn}:" in pt.norm_turn or f"{cn} :" in pt.norm_turn or f"{cn}\uff1a" in pt.norm_turn
                for cn in cand_norms
            )
            if not pt.has_turn_anaphora and not has_cand_header and not pt.is_contested:
                continue
            if _sentences_match_candidate_clause(
                [(sc, sd) for sc, sd, _, _ in pt.sentences],
                cand_norms, other_norms, extra_cues,
            ):
                if i not in other_hit_set and not _is_private_currency_text(
                    pt.raw_turn, endpoint_norms=price_ep_norms,
                ):
                    anchored_set.add(i)
                else:
                    veto_only_idx.add(i)
    anchored_idx = sorted(anchored_set)
    selected_idx = set(anchored_idx)
    extra_idx: set[int] = set()
    price_ep_norms = _lazy_anchored_price_refs(
        (*valid_anchors, *cand_names),
        [pturns[idx_a].turn for idx_a in anchored_idx],
        other_norm_set,
    )
    for i in anchored_idx:
        j = i + 1
        while j < len(pturns) and j not in selected_idx and j not in veto_only_idx:
            raw_next = pturns[j].raw_turn
            if _is_followup_continuation(
                raw_next, other_entities, extra_cues,
                endpoint_norms=endpoint_norms,
                price_endpoint_norms=price_ep_norms,
            ):
                selected_idx.add(j)
                extra_idx.add(j)
                j += 1
            elif _followup_vetoes_fast_path(
                raw_next, other_entities, extra_cues, endpoint_norms=endpoint_norms,
            ):
                veto_only_idx.add(j)
                j += 1
            elif _CORRECTION_PREFIX_RE.fullmatch(pturns[j].turn):
                k = j + 1
                while (
                    k < len(pturns)
                    and k not in selected_idx
                    and k not in veto_only_idx
                    and _CORRECTION_PREFIX_RE.fullmatch(pturns[k].turn)
                ):
                    k += 1
                if k >= len(pturns) or k in selected_idx or k in veto_only_idx:
                    break
                nxt_raw = pturns[k].raw_turn
                prefixed = f"{pturns[k - 1].turn} {nxt_raw}"
                if _is_followup_continuation(
                    prefixed, other_entities, extra_cues,
                    endpoint_norms=endpoint_norms,
                    price_endpoint_norms=price_ep_norms,
                ):
                    for idx_h in range(j, k + 1):
                        selected_idx.add(idx_h)
                        extra_idx.add(idx_h)
                    j = k + 1
                elif _followup_vetoes_fast_path(
                    prefixed, other_entities, extra_cues, endpoint_norms=endpoint_norms,
                ):
                    for idx_h in range(j, k + 1):
                        veto_only_idx.add(idx_h)
                    j = k + 1
                else:
                    break
            else:
                break
    ordered = sorted(selected_idx)
    relevant: list[str] = []
    for i in ordered:
        turn = pturns[i].raw_turn
        if not relevant or relevant[-1] != turn:
            relevant.append(turn)
    extra = [pturns[i].raw_turn for i in sorted(extra_idx)]
    veto_only = [pturns[i].raw_turn for i in sorted(veto_only_idx)]
    return relevant, extra, veto_only


def _relevant_turns_for(
    source_turns: Sequence[str] | None,
    anchors: Sequence[str],
    other_entities: Sequence[str],
    *,
    exact_anchors: Sequence[str] = (),
    cand_names: Sequence[str] = (),
    extra_cand_names: Sequence[str] = (),
    extra_cues: Sequence[str] | frozenset[str] = (),
    prepared_turns: Sequence[_PreparedTurn] | None = None,
    anchor_turn_cache: dict[str, frozenset[int]] | None = None,
) -> tuple[list[str], list[str]]:
    """Return ``(relevant_turns, extra_continuation_turns)`` for an anchored choice."""
    relevant, extra, _veto = _relevant_turns_and_veto(
        source_turns, anchors, other_entities,
        exact_anchors=exact_anchors,
        cand_names=cand_names,
        extra_cand_names=extra_cand_names,
        extra_cues=extra_cues,
        prepared_turns=prepared_turns,
        anchor_turn_cache=anchor_turn_cache,
    )
    return relevant, extra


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
    its particle is still a boundary. Combining marks belong to their
    preceding base character: a mark at ``text[start]`` or ``text[end]``
    splits a grapheme (never a boundary), whereas a mark at ``text[start-1]``
    or ``text[end-1]`` resolves to its base character's script family.
    """
    if start > 0:
        ff = _script_family(text[start])
        if ff == "mark":
            return False
        k = start - 1
        while k >= 0 and _script_family(text[k]) == "mark":
            k -= 1
        lf = _script_family(text[k]) if k >= 0 else "other"
        if lf != "other" and lf == ff and lf not in _NO_DELIM_FAMILIES:
            return False
    if end < len(text):
        rf = _script_family(text[end])
        if rf == "mark":
            return False
        k = end - 1
        while k >= start and _script_family(text[k]) == "mark":
            k -= 1
        ef = _script_family(text[k]) if k >= start else "other"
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


def _select_choice_passage(
    embed_list: Mapping,
    focus_items: set[int],
    source_turns: Sequence[str] | None,
    *,
    anchors: Sequence[str],
    required_quotes: Sequence[str] = (),
    selected_turns: Sequence[str] | None = None,
    _prepared_raw_turns: Sequence[tuple[str, str]] | None = None,
    _precomputed_norms: Mapping[str, str] | None = None,
) -> tuple[str, list[str]] | None:
    """Select the exact distinct strings serialized into a bounded choice passage (#14910)."""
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
        return "\n".join(encoded_selected), selected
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
    return "\n".join(encoded_selected), selected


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
    """Original, bounded source passage for a grounded closed choice (#14910)."""
    res = _select_choice_passage(
        embed_list, focus_items, source_turns,
        anchors=anchors, required_quotes=required_quotes,
        selected_turns=selected_turns,
        _prepared_raw_turns=_prepared_raw_turns,
        _precomputed_norms=_precomputed_norms,
    )
    return res[0] if res is not None else None


_SENT_PROTECT_RE = re.compile(
    r"(?<=\d)\.(?=\d)"
    r"|\b(?:Inc|Ltd|Co|Corp|vs|Dr|Mr|Mrs|Ms|St|etc)\."
    r"|\b[ei]\.g\."
    r"|\b[ei]\.e\.",
    re.IGNORECASE,
)
_SENT_SPLIT_RE = re.compile(
    r"([.!?;\uff01\uff1f\u3002\uff1b\u061f"
    + re.escape("".join(sorted(_QUESTION_CHARS)))
    + r"]+|\n+)"
)


def _replace_protected_dot(match: re.Match[str]) -> str:
    return match.group(0).replace(".", "\u2024")


_SENT_ABBREV_LAST: frozenset[str] = frozenset("cdopsrtCDOPSRT")
_SENT_ABBREV_WORDS: frozenset[str] = frozenset({
    "inc", "ltd", "co", "corp", "vs", "dr", "mr", "mrs", "ms", "st", "etc",
})


def _protect_sentence_dots(text: str) -> str:
    """Exact fast-path equivalent of ``_SENT_PROTECT_RE.sub(_replace_protected_dot, text)``."""
    if "\u0130" in text or "\u0131" in text or "\u017f" in text:
        return _SENT_PROTECT_RE.sub(_replace_protected_dot, text)
    idx = text.find(".")
    if idx == -1:
        return text
    parts: list[str] | None = None
    last = 0
    n = len(text)
    while idx != -1:
        if idx > 0 and idx + 1 < n and text[idx - 1].isdecimal() and text[idx + 1].isdecimal():
            if parts is None:
                parts = []
            parts.append(text[last:idx])
            parts.append("\u2024")
            last = idx + 1
            idx = text.find(".", last)
            continue
        if (
            idx >= 1
            and idx + 2 < n
            and text[idx - 1] in "eiEI"
            and text[idx + 1] in "geGE"
            and text[idx + 2] == "."
            and (idx == 1 or not (text[idx - 2].isalnum() or text[idx - 2] == "_"))
        ):
            if parts is None:
                parts = []
            parts.append(text[last:idx])
            parts.append("\u2024")
            parts.append(text[idx + 1])
            parts.append("\u2024")
            last = idx + 3
            idx = text.find(".", last)
            continue
        if idx >= 2 and text[idx - 1] in _SENT_ABBREV_LAST:
            j = idx - 1
            lo = max(0, idx - 5)
            while j > lo and text[j - 1].isascii() and text[j - 1].isalpha():
                j -= 1
            if (
                (idx - j) <= 4
                and text[j:idx].lower() in _SENT_ABBREV_WORDS
                and (j == 0 or not (text[j - 1].isalnum() or text[j - 1] == "_"))
            ):
                if parts is None:
                    parts = []
                parts.append(text[last:idx])
                parts.append("\u2024")
                last = idx + 1
                idx = text.find(".", last)
                continue
        idx = text.find(".", idx + 1)
    if parts is None:
        return text
    parts.append(text[last:])
    return "".join(parts)


def _split_sentences(text: object) -> list[tuple[str, str]]:
    """Split text into ``(chunk, delimiter)`` pairs preserving decimals/abbreviations."""
    _text = str(text or "")
    if "." in _text:
        _text = _protect_sentence_dots(_text)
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


def _normalize_sentence_key(text: object) -> str:
    """Canonical comparison key for exact sentence-level source grounding."""
    return " ".join(_normalize_width_and_fold(text).split()).strip(_SENT_STRIP_CHARS)


def _source_sentence_keys(source_turns: Sequence[str]) -> frozenset[str]:
    """Exact normalized turn and sentence keys for grounding fast-path evidence."""
    keys: set[str] = set()
    for raw_turn in source_turns:
        turn = str(raw_turn or "").strip()
        if not turn:
            continue
        collapsed = re.sub(r"(?<!\n)\n(?!\n)", " ", turn)
        full_key = _normalize_sentence_key(collapsed)
        if full_key:
            keys.add(full_key + ("?" if _is_question_text(collapsed) else ""))
        for chunk, delim in _split_sentences(collapsed):
            chunk_key = _normalize_sentence_key(chunk)
            if chunk_key:
                keys.add(chunk_key + ("?" if _is_question_text(delim) else ""))
    return frozenset(keys)


def _verified_item_text(
    item: Mapping,
    source_turns: Sequence[str] | None,
    *,
    sent_keys: frozenset[str] | None = None,
) -> str:
    """Return ``quote`` (preferred) or ``content`` when exact-sentence grounded."""
    quote = str(item.get("quote") or "").strip()
    text = quote if quote else str(item.get("content") or "").strip()
    if not text:
        return ""
    collapsed = _SINGLE_NEWLINE_RE.sub(" ", text) if "\n" in text else text
    if source_turns is not None or sent_keys is not None:
        keys = sent_keys if sent_keys is not None else _source_sentence_keys(source_turns or ())
        full_key = _normalize_sentence_key(collapsed)
        if full_key and (
            full_key + ("?" if _is_question_text(collapsed) else "")
        ) in keys:
            return collapsed
        chunks = [
            k + ("?" if _is_question_text(delim) else "")
            for chunk, delim in _split_sentences(collapsed)
            if (k := _normalize_sentence_key(chunk))
        ]
        if not chunks or not all(k in keys for k in chunks):
            return ""
    return collapsed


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
    if name_str and _valid_descriptive_rel_clause(chunk, name_str):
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
                        source_turn: _PreparedTurn | None = None,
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
        text = _verified_item_text(item, source_turns, sent_keys=source_sent_keys)
        if not text:
            continue
        own_item = item_index in part_items
        sentences = _split_sentences(text)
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
            tokens = _raw_token_seq(chunk)
            if not tokens or _has_zero_quantifier(chunk) or any(t in _FAST_STOP_WORDS for t in tokens):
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
        p_norm = _norm_anchor_key(part)
        c_norm = _norm_anchor_key(container)
        other_names = [
            str(e.get("name") or "")
            for e in (embed_list.get("entities") or ())
            if isinstance(e, Mapping)
            and _fold(e.get("name")) not in {_fold(part), _fold(container)}
        ]
        rev_cue = _states_containment(
            embed_list, part_record, container, part,
            require_named_container=True,
            same_kind=_kind_matches(container_kind, part_kind))
        if rev_cue is not None:
            cue = None
        else:
            part_fold_g = _fold(part)
            cont_fold_g = _fold(container)
            cont_norms_g = [c_norm] if c_norm else []
            other_norms_g = [
                na for on in other_names
                if (na := _norm_anchor_key(on)) and _has_word_char(na)
            ]
            for _idx, item in _batch_items(embed_list):
                role, _names_other = _classify_part_evidence_item(
                    item,
                    part_fold=part_fold_g,
                    part_norm=p_norm,
                    part_name=part,
                    cand_names=(container,),
                    connected_cand_folds={cont_fold_g} if cont_fold_g else set(),
                    connected_cand_names=(container,),
                    connected_cand_norms=cont_norms_g,
                    other_names=other_names,
                    other_norms=other_norms_g,
                )
                if role is None:
                    continue
                if role == "veto_only" or _item_contests_part_containment(
                    item,
                    item_role=role,
                    part_name=part,
                    part_norm=p_norm,
                    cand_norms=cont_norms_g,
                    other_names=other_names,
                    other_norms=other_norms_g,
                    container_for_other_excl=container,
                ):
                    cue = None
                    break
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
    prepared_by_raw: dict[str, _PreparedTurn] = {
        pt.raw_turn: pt for pt in (prepared_turns or ())
    }
    precomputed_norms: dict[str, str] = {
        pt.raw_turn: pt.norm_turn for pt in (prepared_turns or ())
    }
    reuse_items = {
        index for index, item in item_texts.items()
        if set(_raw_tokens(_verified_item_text(item, source_turns, sent_keys=source_sent_keys)))
        & REUSE_CUES
    }
    all_entity_names = [str(e.get("name") or "") for e in entities if e.get("name")]
    out: list[Connection] = []
    emitted = _existing_edges(embed_list)
    preexisting_containment: set[tuple[str, str]] = {
        (edge[0], edge[1])
        if _containment_orientation(edge[2]) == CONTAINER_FIRST
        else (edge[1], edge[0])
        for edge in emitted
        if _containment_orientation(edge[2]) is not None
    }

    def _disjoint_reuse_containers(
        cross_cands: Sequence[Mapping],
        part_name: object,
        shared_set: set[int],
        *,
        source_turn: _PreparedTurn | None = None,
        sibling_items: set[int] = frozenset(),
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
            text_val = _verified_item_text(item_obj, source_turns, sent_keys=source_sent_keys)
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
                    for lsc, lsd in _split_sentences(sval):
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
                for sc, sd in _split_sentences(text_val)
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
                if not stoks or _has_zero_quantifier(chunk) or any(t in _FAST_STOP_WORDS for t in stoks):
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
        ) -> tuple[str | None, bool, bool, bool, _PreparedTurn | None, set[int], bool]:
            cand_folds = {_fold(c.get("name")) for c in offered_cands}
            other_names = [
                n for n in all_entity_names
                if _fold(n) != _fold(_part_name) and _fold(n) not in cand_folds
            ]
            cand_names_list = [str(c.get("name") or "") for c in offered_cands if c.get("name")]
            evidence_items = set(_shared)
            for idx, it in item_texts.items():
                if idx in evidence_items:
                    continue
                blob = f"{it.get('content') or ''} {it.get('quote') or ''}"
                if _contains_anchor(blob, _part_name):
                    evidence_items.add(idx)
            part_items_ev = set(evidence_items)
            mentioned_in_part_items = {
                _fold(cn)
                for cn in cand_names_list
                if any(
                    _contains_anchor(
                        f"{item_texts[idx].get('content') or ''} {item_texts[idx].get('quote') or ''}",
                        cn,
                    )
                    for idx in part_items_ev if idx in item_texts
                )
            }
            connected_cand_folds = {
                _fold(c.get("name"))
                for c in offered_cands
                if c.get("name")
                and (
                    len(offered_cands) == 1
                    or int(c.get("shared_items") or 0) > 0
                    or _fold(c.get("name")) in mentioned_in_part_items
                )
            }
            connected_cand_names = [
                cn for cn in cand_names_list if _fold(cn) in connected_cand_folds
            ]
            part_norm = _norm_anchor_key(_part_name)
            cand_norms = [
                na for cn in cand_names_list
                if (na := _norm_anchor_key(cn)) and _has_word_char(na)
            ]
            other_norms = [
                na for on in other_names
                if (na := _norm_anchor_key(on)) and _has_word_char(na)
            ]
            connected_cand_norms = [
                na for cn in connected_cand_names
                if (na := _norm_anchor_key(cn)) and _has_word_char(na)
            ]
            ep_norms_ev = ([part_norm] if part_norm else []) + list(cand_norms)
            item_roles: dict[int, str] = {idx: "part" for idx in evidence_items}
            unanchored_followup_items: set[int] = set()
            veto_only_items: set[int] = set()
            for idx, it in item_texts.items():
                if idx in evidence_items or idx in veto_only_items:
                    continue
                role, names_other = _classify_part_evidence_item(
                    it,
                    part_fold=_fold(_part_name),
                    part_norm=part_norm,
                    part_name=_part_name,
                    cand_names=cand_names_list,
                    connected_cand_folds=connected_cand_folds,
                    connected_cand_names=connected_cand_names,
                    connected_cand_norms=connected_cand_norms,
                    other_names=other_names,
                    other_norms=other_norms,
                )
                if role == "cand_clause":
                    if not names_other:
                        evidence_items.add(idx)
                        item_roles[idx] = "cand_clause"
                    else:
                        veto_only_items.add(idx)
                elif role == "cand_followup":
                    if not names_other:
                        evidence_items.add(idx)
                        unanchored_followup_items.add(idx)
                        item_roles[idx] = "cand_followup"
                    else:
                        veto_only_items.add(idx)
                elif role == "followup":
                    evidence_items.add(idx)
                    unanchored_followup_items.add(idx)
                    item_roles[idx] = "followup"
                elif role == "veto_only":
                    veto_only_items.add(idx)
            downward_children: list[tuple[Mapping, str, str, bool]] = []
            seen_child_folds: set[str] = set()
            part_kind = _part.get("kind")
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
                    downward_children.append((
                        other_ent,
                        cf,
                        cn_norm,
                        _kind_matches(part_kind, other_ent.get("kind")),
                    ))

            def _matched_downward_child_folds(text: str) -> set[str]:
                raw = str(text or "").strip()
                if not raw or not downward_children or _LINE_BREAK_RE.search(raw):
                    return set()
                sents = [(sc, sd) for sc, sd in _split_sentences(raw) if sc.strip()]
                if len(sents) != 1:
                    return set()
                sc, sd = sents[0]
                norm = _norm_ws_fold(raw)
                if any(_contains_anchor_precomputed(norm, cn) for cn in cand_norms):
                    return set()
                if (
                    _sentence_is_contested(sc, sd)
                    or _sentence_qualifies_or_past_tense(sc, _raw_token_seq(sc), _part_name)
                    or _followup_vetoes_fast_path(
                        raw, other_names, other_norms=other_norms, endpoint_norms=ep_norms_ev,
                    )
                ):
                    return set()
                single_embed = {
                    "entities": embed_list.get("entities") or (),
                    "points": [{"content": raw}],
                    "events": [],
                }
                matched_folds: set[str] = set()
                matched_norms: set[str] = set()
                for child_ent, cf, cn_norm, is_same_kind in downward_children:
                    if not _contains_anchor_precomputed(norm, cn_norm):
                        continue
                    child_name = child_ent.get("name")
                    if (
                        _states_containment(
                            single_embed, {"name": child_name, "items": [0]},
                            child_name, _part_name,
                            require_named_container=True, same_kind=is_same_kind,
                        ) is not None
                        and _states_containment(
                            single_embed, {"name": _part_name, "items": [0]},
                            _part_name, child_name,
                            require_named_container=True, same_kind=is_same_kind,
                        ) is None
                    ):
                        matched_folds.add(cf)
                        matched_norms.add(cn_norm)
                if not matched_folds:
                    return set()
                if any(
                    on not in matched_norms and _contains_anchor_precomputed(norm, on)
                    for on in other_norms
                ):
                    return set()
                return matched_folds

            def _is_pure_downward_child_item(idx: int) -> bool:
                if idx not in item_texts:
                    return False
                it = item_texts[idx]
                item_ents = {_fold(raw) for raw in _iter_names(it.get("about_entities"))}
                if item_ents & cand_folds:
                    return False
                c_text = str(it.get("content") or "").strip()
                q_text = str(it.get("quote") or "").strip()
                if not c_text and not q_text:
                    return False
                c_matched = _matched_downward_child_folds(c_text) if c_text else set()
                q_matched = _matched_downward_child_folds(q_text) if q_text else set()
                if c_text and q_text:
                    valid = (
                        bool(c_matched and q_matched)
                        or (
                            bool(c_matched)
                            and not _LINE_BREAK_RE.search(q_text)
                            and _norm_ws_fold(q_text) in _norm_ws_fold(c_text)
                        )
                        or (
                            bool(q_matched)
                            and not _LINE_BREAK_RE.search(c_text)
                            and _norm_ws_fold(c_text) in _norm_ws_fold(q_text)
                        )
                    )
                elif c_text:
                    valid = bool(c_matched)
                else:
                    valid = bool(q_matched)
                if not valid:
                    return False
                allowed_folds = {_fold(_part_name)} | c_matched | q_matched
                return item_ents <= allowed_folds

            def _text_has_contest_or_tense(text: str) -> bool:
                raw = str(text or "").strip()
                if not raw:
                    return False
                if _followup_vetoes_fast_path(raw, ()):
                    return True
                return any(
                    _sentence_is_contested(sc, sd)
                    or _sentence_qualifies_or_past_tense(sc, _raw_token_seq(sc), _part_name)
                    for sc, sd in _split_sentences(raw)
                    if sc.strip()
                )

            filterable_child_folds: set[str] = set()
            if downward_children:
                part_items_clean = (
                    not unanchored_followup_items
                    and not veto_only_items
                    and not any(
                        _text_has_contest_or_tense(str(item_texts[idx].get(fn) or ""))
                        for idx in evidence_items
                        if idx in item_texts
                        for fn in ("content", "quote")
                    )
                )
                if part_items_clean:
                    disqualified_children: set[str] = set()
                    for idx, it in item_texts.items():
                        item_ents = {_fold(raw) for raw in _iter_names(it.get("about_entities"))}
                        blob_norm = _norm_ws_fold(f"{it.get('content') or ''} {it.get('quote') or ''}")
                        touched = {
                            cf for _, cf, cn_norm, _ in downward_children
                            if cf in item_ents or _contains_anchor_precomputed(blob_norm, cn_norm)
                        }
                        if not touched:
                            continue
                        if (idx in part_items_ev and not _is_pure_downward_child_item(idx)) or any(
                            _text_has_contest_or_tense(str(it.get(fn) or ""))
                            for fn in ("content", "quote")
                        ):
                            disqualified_children |= touched
                    if prepared_turns:
                        for _, cf, cn_norm, _ in downward_children:
                            if cf in disqualified_children:
                                continue
                            for ti in _turns_matching_anchor(cn_norm, prepared_turns, anchor_turn_cache):
                                pt_c = prepared_turns[ti]
                                if pt_c.is_contested or _text_has_contest_or_tense(pt_c.raw_turn):
                                    disqualified_children.add(cf)
                                    break
                    filterable_child_folds = {
                        cf for _, cf, _, _ in downward_children
                    } - disqualified_children

            if filterable_child_folds and len(part_items_ev) > 1:
                pure_child_items = {
                    idx for idx in part_items_ev
                    if _is_pure_downward_child_item(idx)
                    and (
                        (
                            _matched_downward_child_folds(str(item_texts[idx].get("content") or ""))
                            | _matched_downward_child_folds(str(item_texts[idx].get("quote") or ""))
                        )
                        <= filterable_child_folds
                    )
                }
                if pure_child_items and (part_items_ev - pure_child_items):
                    evidence_items -= pure_child_items
                    part_items_ev -= pure_child_items
            primary_choice_anchors = [str(_part_name or "")]
            quote_choice_anchors: list[str] = []
            exact_choice_anchors: list[str] = []
            required_quotes: list[str] = []
            for idx in sorted(evidence_items):
                it = item_texts.get(idx)
                if not it:
                    continue
                q_text = str(it.get("quote") or "").strip()
                c_text = str(it.get("content") or "").strip()
                picked_text = q_text if q_text else c_text
                if not picked_text:
                    continue
                if idx in unanchored_followup_items:
                    required_quotes.append(picked_text)
                    continue
                if (q_text and (idx in part_items_ev or _item_is_contested(it, other_names))) or (
                    not q_text and _item_is_contested(it, other_names)
                ):
                    if (_contains_anchor(picked_text, _part_name)
                            or any(_contains_anchor(picked_text, cn) for cn in connected_cand_names)):
                        quote_choice_anchors.append(picked_text)
                    else:
                        exact_choice_anchors.append(picked_text)
                    required_quotes.append(picked_text)
            choice_anchors = [*primary_choice_anchors, *quote_choice_anchors]
            cand_turn_names = connected_cand_names
            extra_cand_names = [
                cn for cn in cand_names_list if _fold(cn) not in connected_cand_folds
            ]
            relevant_turns, extra_turns, veto_only_turns = _relevant_turns_and_veto(
                source_turns, primary_choice_anchors, other_names,
                quote_anchors=quote_choice_anchors,
                exact_anchors=exact_choice_anchors,
                cand_names=cand_turn_names,
                extra_cand_names=extra_cand_names,
                prepared_turns=prepared_turns,
                anchor_turn_cache=anchor_turn_cache)
            if (
                filterable_child_folds
                and not extra_turns
                and not veto_only_turns
                and len(relevant_turns) > 1
                and not any(_text_has_contest_or_tense(rt) for rt in relevant_turns)
            ):
                kept_turns = [
                    rt for rt in relevant_turns
                    if not (
                        (matched_rt := _matched_downward_child_folds(rt))
                        and matched_rt <= filterable_child_folds
                    )
                ]
                if kept_turns:
                    relevant_turns = kept_turns
            # Message-level isolation: veto-only items/turns or over-budget turns
            # disable disclosure and fast-path; structural other-entity disclosure
            # gating hides Stage-3 prompts without blocking clean offline bindings.

            def _item_counts_as_pair_ev(idx: int) -> bool:
                it = item_texts.get(idx)
                if not it:
                    return False
                blob = f"{it.get('content') or ''} {it.get('quote') or ''}"
                if not any(_contains_anchor(blob, cn) for cn in cand_names_list):
                    return False
                if part_norm and _contains_anchor_precomputed(_norm_ws_fold(blob), part_norm):
                    return True
                return any(
                    _contains_anchor_precomputed(_norm_ws_fold(cl), cn)
                    for fn in ("content", "quote")
                    for sc, _sd in _split_sentences(str(it.get(fn) or ""))
                    if sc.strip()
                    for _ci, cl in _unowned_followup_clauses(
                        sc, other_norms, endpoint_norms=ep_norms_ev,
                    )[0]
                    for cn in cand_norms
                )

            pair_items_ev = {idx for idx in part_items_ev if _item_counts_as_pair_ev(idx)}
            has_veto_only = bool(veto_only_items or veto_only_turns)
            turns_fit = True if source_turns is None else _turns_fit_budget(relevant_turns)
            passage_safe = not has_veto_only and turns_fit
            for t in extra_turns:
                required_quotes.append(t)
            if has_veto_only or not turns_fit:
                raw_passage, selected_units = None, []
            else:
                sel = _select_choice_passage(
                    embed_list, evidence_items, source_turns,
                    anchors=choice_anchors, required_quotes=required_quotes,
                    selected_turns=relevant_turns,
                    _precomputed_norms=precomputed_norms)
                raw_passage, selected_units = sel if sel is not None else (None, [])
            part_ep_norms = _lazy_anchored_price_refs(
                (str(_part_name or ""), *cand_names_list),
                selected_units,
                frozenset(other_norms),
            )
            disclosure_ok = (
                raw_passage is not None
                and not any(
                    _is_private_currency_text(u, endpoint_norms=part_ep_norms)
                    for u in selected_units
                )
                and _passage_disclosable_for_other_entities(
                    selected_units,
                    other_norms,
                    ((str(_part_name or ""),), cand_names_list),
                    prepared_by_raw=prepared_by_raw,
                )
            )
            passage = raw_passage if (passage_safe and disclosure_ok) else None
            fast_path_passage_ok = source_turns is None or raw_passage is not None
            # Any contested sentence touching the part OR a candidate with an
            # anaphor ("Basic excludes it.") disables the deterministic fast-path.
            def _item_has_part_or_anaphor_contest(idx: int) -> bool:
                it = item_texts.get(idx)
                if not it:
                    return False
                return _item_contests_part_containment(
                    it,
                    item_role=item_roles.get(idx, "part" if idx in part_items_ev else "followup"),
                    part_name=_part_name,
                    part_norm=part_norm,
                    cand_norms=cand_norms,
                    other_names=other_names,
                    other_norms=other_norms,
                    container_for_other_excl=None,
                )

            contested = any(_item_has_part_or_anaphor_contest(idx) for idx in evidence_items)
            pt_single: _PreparedTurn | None = None
            source_turn_contested = False
            lead_cand = cand_names_list[0] if cand_names_list else ""
            possessive_source_contested = False
            if source_turns is not None and len(relevant_turns) == 1:
                pt_single = prepared_by_raw.get(relevant_turns[0])
                if pt_single is not None:
                    poss_anchors = [part_norm] if part_norm else []
                    unsafe_poss_trailing = _turn_has_unsafe_trailing_sentence(pt_single, poss_anchors)
                    source_turn_contested = (
                        pt_single.is_contested
                        or (
                            bool(part_norm and cand_norms)
                            and sum(
                                1
                                for _sc, _sd, sc_norm, _st in pt_single.sentences
                                if (_contains_anchor_precomputed(sc_norm, part_norm)
                                    and any(_contains_anchor_precomputed(sc_norm, cn)
                                            for cn in cand_norms))
                            ) >= 2
                        )
                    )
                    possessive_source_contested = (
                        unsafe_poss_trailing
                        or any(
                            _possessive_clause_is_contested(sc, sd, _part_name, lead_cand)
                            for sc, sd, _sn, _st in pt_single.sentences
                        )
                    )
                else:
                    source_turn_contested = _text_is_contested(relevant_turns[0])
                    possessive_source_contested = any(
                        _possessive_clause_is_contested(sc, sd, _part_name, lead_cand)
                        for sc, sd in _split_sentences(relevant_turns[0])
                        if sc.strip()
                    )
            multi_turn = (
                has_veto_only
                or (source_turns is not None and len(relevant_turns) > 1)
                or (source_turns is None and len(pair_items_ev) > 1)
                or bool(extra_turns)
                or contested
                or source_turn_contested
            )
            single_turn_ok = (source_turns is None or len(relevant_turns) <= 1) and not extra_turns
            possessive_contested = (not single_turn_ok) or has_veto_only or possessive_source_contested
            if not possessive_contested:
                for idx in evidence_items:
                    it = item_texts.get(idx)
                    if not it:
                        continue
                    blob = f"{it.get('content') or ''} {it.get('quote') or ''}"
                    if (idx not in part_items_ev
                            and not (lead_cand and _contains_anchor(blob, lead_cand))
                            and not (lead_cand and any(_fold(a) == _fold(lead_cand) for a in (it.get("about_entities") or ())))
                            and not _item_vetoes_followup(it, other_names)):
                        continue
                    for field_name in ("content", "quote"):
                        val = str(it.get(field_name) or "")
                        if not val:
                            continue
                        if _followup_vetoes_fast_path(val, other_names):
                            possessive_contested = True
                            break
                        non_empty = [
                            (sc, sd) for sc, sd in _split_sentences(val) if sc.strip()
                        ]
                        if any(
                            _possessive_clause_is_contested(sc, sd, _part_name, lead_cand)
                            for sc, sd in non_empty
                        ):
                            possessive_contested = True
                            break
                        if ((len(non_empty) > 1 or idx not in _shared)
                                and _item_has_part_or_anaphor_contest(idx)):
                            possessive_contested = True
                            break
                    if possessive_contested:
                        break
            return passage, multi_turn, single_turn_ok, possessive_contested, pt_single, evidence_items, fast_path_passage_ok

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
            passage, _, _, _, _, _, _ = _build_part_passage(offered_cands)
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
        passage, multi_turn, single_turn_ok, possessive_contested, pt_single, part_ev_items, fast_path_passage_ok = (
            _build_part_passage(choice_cands)
        )
        cross_cands = [
            c for c in choice_cands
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
                    _verified_item_text(item_texts[i], source_turns, sent_keys=source_sent_keys),
                    part.get("name"),
                )
                for i in shared_items if i in item_texts
            )
            and single_turn_ok
            and not possessive_contested
        )
        if possessive_scoped_lead:
            if not fast_path_passage_ok:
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
                cross_cands, part.get("name"), shared_items,
                source_turn=pt_single, sibling_items=part_ev_items)
            if reused_cands and any(
                _states_containment(
                    embed_list, part, c.get("name"), part.get("name"),
                    source_turns=source_turns,
                    same_kind=_kind_matches(c.get("container_kind"), c.get("part_kind")),
                    source_sent_keys=source_sent_keys,
                    source_turn=pt_single,
                ) is not None
                for c in reused_cands
            ):
                reused_cands = []
            if len(reused_cands) >= 2:
                if not fast_path_passage_ok:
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
                source_sent_keys=source_sent_keys, source_turn=pt_single)
            rev_cue = _states_containment(
                embed_list, part, top.get("name"), part.get("name"),
                source_turns=source_turns, same_kind=top_same_kind,
                source_sent_keys=source_sent_keys, source_turn=pt_single)
            strictly_leads = (
                not single_candidate
                and not top_same_kind
                and int(top["shared_items"]) > int(candidates[1]["shared_items"])
                and fwd_cue is not None
                and rev_cue is None
            )
            if (single_candidate and fwd_cue is not None and rev_cue is None) or strictly_leads:
                if not fast_path_passage_ok:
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
                        source_sent_keys=source_sent_keys, source_turn=pt_single)
                    if fc is not None:
                        rc = _states_containment(
                            embed_list, part, cand.get("name"), part.get("name"),
                            source_turns=source_turns, same_kind=sk,
                            source_sent_keys=source_sent_keys, source_turn=pt_single)
                        fwd_matches.append((cand, fc, rc))
                if len(fwd_matches) == 1 and fwd_matches[0][2] is None:
                    sole, sole_cue, _ = fwd_matches[0]
                    if not fast_path_passage_ok:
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

        # Closed-choice path: peer-default pairs (product bundles) with neither
        # forward nor reverse containment cue are held rather than escalating;
        # uncontested inverse same-kind candidates are filtered on clean single turns.
        filtered_cands: list[dict] = []
        peer_only_without_cue = True
        for c in choice_cands:
            same = _kind_matches(c.get("container_kind"), c.get("part_kind"))
            if same:
                fwd = _states_containment(
                    embed_list, part, part.get("name"), c.get("name"),
                    source_turns=source_turns, same_kind=True,
                    source_sent_keys=source_sent_keys, source_turn=pt_single)
                rev = _states_containment(
                    embed_list, part, c.get("name"), part.get("name"),
                    source_turns=source_turns, same_kind=True,
                    source_sent_keys=source_sent_keys, source_turn=pt_single)
                if (_is_peer_default_pair(c.get("container_kind"), c.get("part_kind"))
                        and fwd is None and rev is None):
                    continue
                if not multi_turn and rev is not None and fwd is None:
                    peer_only_without_cue = False
                    continue
            peer_only_without_cue = False
            filtered_cands.append(c)
        if not filtered_cands:
            stats["held"] += 1
            evidence = (
                "same-kind peers with no stated containment cue — held"
                if peer_only_without_cue
                else "all same-kind candidates contradict stated "
                     "containment direction — held")
            out.append(Connection(
                family=FAMILY_PART_OF, src=str(part["name"]), dst="",
                predicate="", band="held", rung="held",
                evidence=evidence,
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
            if (escalate is None and decider is None
                    and source_turns is None and single_candidate):
                why = ("no document-context evidence: the document mentions this "
                       "part beside its one declared container candidate but "
                       "states no anchored containment")
            else:
                why = ("no complete source passage fits within the choice "
                       "budget — nothing is bound")
            out.append(Connection(
                family=FAMILY_PART_OF, src=str(part["name"]), dst="",
                predicate="", band="held", rung="held",
                evidence=why,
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
    prepared_by_raw: dict[str, _PreparedTurn] = {
        pt.raw_turn: pt for pt in (prepared_turns or ())
    }
    precomputed_norms: dict[str, str] = {
        pt.raw_turn: pt.norm_turn for pt in (prepared_turns or ())
    }
    declared_cue_tokens = frozenset(
        tok for name in (declared or ()) for tok in _raw_token_seq(name)
    )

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
            val = _verified_item_text(item_obj, source_turns, sent_keys=source_sent_keys)
            if not val or _has_framed_quote(val) or _is_question_text(val):
                continue
            non_empty_sents = [(sc, sd) for sc, sd in _split_sentences(val) if sc.strip()]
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
                toks = _raw_token_seq(chunk)
                if not toks or _has_zero_quantifier(chunk) or _has_entitlement_restriction(toks, chunk) or any(
                    t in _FAST_STOP_WORDS or t in _CLAUSE_QUALIFIER_WORDS for t in toks
                ):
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
                                        and de == len(toks)
                                        for ds, de in d_spans)):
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
        unanchored_followup_items: set[int] = set()
        decl_veto_only_items: set[int] = set()
        decl_other_norm_set = frozenset(
            na for n in other_names
            if (na := _norm_anchor_key(n)) and _has_word_char(na)
        )
        decl_primary_texts = [
            f"{item_texts[i].get('content') or ''} {item_texts[i].get('quote') or ''}"
            for i in evidence_items
            if i in item_texts
        ]
        decl_price_refs = _lazy_anchored_price_refs(
            (src, dst), decl_primary_texts, decl_other_norm_set,
        )
        for idx, it in item_texts.items():
            if idx in evidence_items:
                continue
            blob = f"{it.get('content') or ''} {it.get('quote') or ''}"
            if (_contains_anchor(blob, src)
                    or _contains_anchor(blob, dst)):
                evidence_items.add(idx)
            elif _item_is_followup(
                it, other_names, declared_cue_tokens,
                endpoint_names=(src, dst),
                price_endpoint_norms=decl_price_refs,
            ):
                evidence_items.add(idx)
                unanchored_followup_items.add(idx)
            elif _item_vetoes_followup(it, other_names, declared_cue_tokens):
                decl_veto_only_items.add(idx)
        other_norms = [
            na for on in other_names
            if (na := _norm_anchor_key(on)) and _has_word_char(na)
        ]
        primary_decl_anchors = [src, dst]
        quote_decl_anchors: list[str] = []
        exact_decl_anchors: list[str] = []
        decl_required_quotes: list[str] = []
        for idx in sorted(evidence_items):
            it = item_texts.get(idx)
            if not it:
                continue
            q_text = str(it.get("quote") or "").strip()
            c_text = str(it.get("content") or "").strip()
            picked_text = q_text if q_text else c_text
            if not picked_text:
                continue
            if idx in unanchored_followup_items:
                decl_required_quotes.append(picked_text)
                continue
            if q_text or _item_is_contested(it, other_names, declared_cue_tokens):
                if _contains_anchor(picked_text, src) or _contains_anchor(picked_text, dst):
                    quote_decl_anchors.append(picked_text)
                else:
                    exact_decl_anchors.append(picked_text)
                decl_required_quotes.append(picked_text)
        decl_anchors = [*primary_decl_anchors, *quote_decl_anchors]
        relevant_turns, extra_turns, decl_veto_only_turns = _relevant_turns_and_veto(
            source_turns, primary_decl_anchors, other_names,
            quote_anchors=quote_decl_anchors,
            exact_anchors=exact_decl_anchors,
            extra_cues=declared_cue_tokens,
            prepared_turns=prepared_turns,
            anchor_turn_cache=anchor_turn_cache)
        src_norm = _norm_anchor_key(src)
        dst_norm = _norm_anchor_key(dst)
        decl_has_veto_only = bool(decl_veto_only_items or decl_veto_only_turns)
        decl_turns_fit = True if source_turns is None else _turns_fit_budget(relevant_turns)
        decl_passage_safe = not decl_has_veto_only and decl_turns_fit
        for t in extra_turns:
            decl_required_quotes.append(t)
        pt_decl: _PreparedTurn | None = None
        source_turn_contested = False
        if source_turns is not None and len(relevant_turns) == 1:
            pt_decl = prepared_by_raw.get(relevant_turns[0])
            if pt_decl is not None:
                source_turn_contested = (
                    pt_decl.is_contested
                    or (
                        bool(src_norm and dst_norm)
                        and sum(
                            1
                            for _sc, _sd, sc_norm, _st in pt_decl.sentences
                            if (_contains_anchor_precomputed(sc_norm, src_norm)
                                and _contains_anchor_precomputed(sc_norm, dst_norm))
                        ) >= 2
                    )
                )
            else:
                source_turn_contested = _text_is_contested(relevant_turns[0])
        multi_or_contested = (
            decl_has_veto_only
            or (source_turns is not None and len(relevant_turns) > 1)
            or bool(extra_turns)
            or any(
                _decl_item_contests(
                    item_texts.get(idx), src, src_norm, dst_norm, other_names, declared_cue_tokens,
                )
                for idx in evidence_items
            )
            or source_turn_contested
        )
        declared_single_ok = (
            len(offered) == 1
            and not from_store
            and not multi_or_contested
            and _states_declared_directly(src, dst, offered[0], both_items, source_turn=pt_decl)
        )
        raw_passage: str | None = None
        selected_units: list[str] = []
        if decl_has_veto_only or not decl_turns_fit:
            declared_single_ok = False
        elif declared_single_ok and source_turns is not None:
            sel = _select_choice_passage(
                embed_list, evidence_items, source_turns,
                anchors=decl_anchors,
                required_quotes=decl_required_quotes,
                selected_turns=relevant_turns,
                _precomputed_norms=precomputed_norms)
            if sel is None:
                declared_single_ok = False
            else:
                raw_passage, selected_units = sel
        if declared_single_ok:
            predicate, band, rung, choice = offered[0], "band", "band", {}
        else:
            # ⛔ `#15701`: a stored partner's edge is a MODEL's call or nothing. The
            # band arm exists for pairs the document stated TOGETHER (both endpoints
            # in this batch); it must not reach a pair whose other end is a graph
            # node the document merely mentioned.
            if decl_passage_safe and raw_passage is None:
                sel = _select_choice_passage(
                    embed_list, evidence_items, source_turns,
                    anchors=decl_anchors,
                    required_quotes=decl_required_quotes,
                    selected_turns=relevant_turns,
                    _precomputed_norms=precomputed_norms)
                raw_passage, selected_units = sel if sel is not None else (None, [])
            decl_ep_norms = _lazy_anchored_price_refs(
                (src, dst),
                (*decl_primary_texts, *selected_units),
                decl_other_norm_set,
            )
            decl_disclosure_ok = (
                raw_passage is not None
                and not any(
                    _is_private_currency_text(u, endpoint_norms=decl_ep_norms)
                    for u in selected_units
                )
                and _passage_disclosable_for_other_entities(
                    selected_units, other_norms, ((src,), (dst,)),
                    prepared_by_raw=prepared_by_raw,
                )
            )
            passage = raw_passage if (decl_passage_safe and decl_disclosure_ok) else None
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
            answer, rung, choice = _ask(
                # ⛔ The id must identify the QUESTION: `b` is `points[j]`, not
                # `points[i+1]` (the inner loop skips), so the old
                # `f"impl:{i}->{i+1}"` named (0,1) for both (0,1) and (0,2) and a
                # decider answering by id answered both.
                f"impl:{i}->{j}",
                f"A: {a.get('content')}\nB: {b.get('content')}",
                offered, decider=decider, escalate=escalate)
            if answer != "supports":
                stats["held"] += 1
                out.append(Connection(
                    family=FAMILY_IMPL, src=str(a.get("content")),
                    dst=str(b.get("content")), predicate="IMPL", band="held",
                    rung=rung,
                    evidence=("the entailment check returned "
                              f"{answer or 'no answer'} (similarity {sim:.2f})"),
                    choice=choice, extra={"similarity": round(sim, 3)}))
                continue
            out.append(Connection(
                family=FAMILY_IMPL, src=str(a.get("content")),
                dst=str(b.get("content")), predicate="IMPL", band="choice",
                rung=rung,
                evidence=(f"entailment confirmed by the {rung} rung; same "
                          f"subject {sorted(shared_subject)}; similarity "
                          f"{sim:.2f}"),
                choice=choice, extra={"similarity": round(sim, 3),
                                      "op_type": "IMPL"}))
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
                   "pairs_truncated": 0, "cost_usd": 0.0}
    verdicts: list[dict] = []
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
                verdicts.append(_triage_one(
                    scope, a, b, decider=decider, escalate=escalate,
                    stats=stats, constraints=constraints, confirm=confirm))
        # Pairs this scope NEVER REACHED — counted once, from the total. `capped`
        # covers every scope after the one that hit the cap too, because the guard
        # above sets it on the first pair it sees.
        stats["pairs_truncated"] += total_pairs - reached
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

    ⛔ The A/B pair is joined with a newline and :func:`_nli_text` re-splits on it,
    so a statement whose own text contains a line starting ``B: `` makes the
    delimiter ambiguous — the split then lands INSIDE a statement (in A for a
    first-anchor, in B for a last-anchor) and the judge is asked about a wrong
    boundary. Flattening each side at the point the pair is built leaves exactly
    one ``\\nB: `` in the text, which is the delimiter. Both sides are flattened
    for the judge anyway, so nothing is lost.
    """
    return " ".join(str(value or "").split())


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


def _triage_one(
    scope: Mapping, a: Mapping, b: Mapping, *,
    decider: Callable[..., Any] | None,
    escalate: Callable[[str, str, Sequence[str]], str | None] | None,
    stats: dict,
    constraints: Sequence[Any] | None = None,
    confirm: Callable[[str, str, Sequence[str], str], str | None] | None = None,
) -> dict:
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
    if decider is None and escalate is None:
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
    answer, rung, choice = _ask(
        f"nli:{a.get('section')}:{a.get('index')}-"
        f"{b.get('section')}:{b.get('index')}",
        f"A: {_one_line(a.get('content'))}\nB: {_one_line(b.get('content'))}\n\n"
        f"Provenance: {provenance}",
        list(TRIAGE_LABELS), decider=decider, escalate=escalate,
        confirm=confirm)
    record["choice"] = choice
    record["rung"] = rung
    if answer is None:
        if choice.get("unconfirmed_write_held"):
            held_evidence = (
                f"the decider proposed {choice.get('proposed_unconfirmed')!r}, "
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
                f"the decider proposed {choice.get('proposed_unconfirmed')!r}, "
                "which mutates the graph, and the wired escalate slot DECLARED it "
                "does not confirm writes (``confirms_on_write=False``) — held "
                "rather than writing unconfirmed (#14198/#15834)"
            )
        elif choice.get("confirm_held"):
            held_evidence = (
                f"the decider proposed {choice.get('stage1_proposed')!r}, and "
                "Stage-2 confirmation returned no usable label — held rather "
                "than writing unconfirmed (#14198/#15834)"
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
        if choice.get("stage2_confirmed"):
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
        record |= {"verdict": verdict, "label": verdict, "band": "choice",
                   "evidence": evidence}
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


def _bounded_confirm(
    confirm: Callable[[str, str, Sequence[str], str], str | None] | None,
    budget: dict,
) -> Callable[[str, str, Sequence[str], str], str | None] | None:
    """Wrap a Stage-2 confirm callable behind the SAME per-capture ceiling (#15834).

    A refused confirmation answers ``None``, which :func:`_ask` reads as
    fail-closed ``held`` (never falling back to an unconfirmed Stage-1 write),
    and ``budget["exhausted"]`` records the ceiling on the capture receipt.
    """
    if confirm is None:
        return None
    budget_lock = budget.setdefault("_lock", threading.Lock())

    def bounded(item_id: str, text: str, offered: Sequence[str],
                proposed: str) -> str | None:
        with budget_lock:
            used = int(budget.get("calls") or 0)
            if used >= MAX_ESCALATE_CALLS_PER_CAPTURE:
                budget["exhausted"] = True
                return None
            budget["calls"] = used + 1
        from .llm_choice import confirm_budget_gate
        with confirm_budget_gate(None, isolate=True):
            return confirm(item_id, text, offered, proposed)

    return bounded


def _bounded_escalate(
    escalate: Callable[[str, str, Sequence[str]], str | None] | None,
    budget: dict,
) -> Callable[[str, str, Sequence[str]], str | None] | None:
    """The caller's ``escalate`` rung behind the per-capture ceiling (``#15701``).

    ⛔ Wrapping the SLOT — rather than threading a budget through four dispatch
    functions and the triage — is what makes the ceiling hold ACROSS families: the
    ladder is escalate-only by default, so without one shared counter a batch with
    many ambiguous pairs pays one chat-model call per pair with no bound. A refused
    escalation answers ``None``, which every caller already reads as "this rung did
    not answer" → the decision is ``held`` (writes nothing), and
    ``budget["exhausted"]`` says the ceiling — not the model — is why.

    When ``escalate`` carries ``.confirm_write`` (:func:`llm_choice.as_escalate`),
    the wrapper propagates it behind the SAME ``budget`` so Stage-2 confirmations
    of ``decider`` proposals cannot exceed ``MAX_ESCALATE_CALLS_PER_CAPTURE``
    either (``#15834``).
    """
    if escalate is None:
        return None
    budget_lock = budget.setdefault("_lock", threading.Lock())

    def _reserve_confirm_call() -> bool:
        with budget_lock:
            used_now = int(budget.get("calls") or 0)
            if used_now >= MAX_ESCALATE_CALLS_PER_CAPTURE:
                budget["exhausted"] = True
                return False
            budget["calls"] = used_now + 1
            return True

    def bounded(item_id: str, text: str, offered: Sequence[str]) -> str | None:
        with budget_lock:
            used = int(budget.get("calls") or 0)
            if used >= MAX_ESCALATE_CALLS_PER_CAPTURE:
                budget["exhausted"] = True
                return None
            budget["calls"] = used + 1
        from .llm_choice import _InvocationReservation, confirm_budget_gate
        reservation = _InvocationReservation(_reserve_confirm_call)
        direct_call = getattr(escalate, "_call_with_confirm_budget", None)
        if getattr(escalate, "_budget_owner", None) is escalate and callable(direct_call):
            try:
                return direct_call(item_id, text, offered, reservation)
            finally:
                reservation.cancel()
        with confirm_budget_gate(reservation):
            return escalate(item_id, text, offered)

    raw_confirm = getattr(escalate, "confirm_write", None)
    if callable(raw_confirm):
        bounded.confirm_write = _bounded_confirm(raw_confirm, budget)  # type: ignore[attr-defined]
    # ⛔ PROPAGATE THE TRI-STATE MARKER (#15834). Wrapping the slot must not silently
    # erase what it declares: `_ask` holds a mutating answer from a slot that
    # declares ``confirms_on_write is False``, and a wrapper that dropped the
    # attribute would make every bounded slot read as unmarked — i.e. trusted —
    # which is the one case the check exists to catch. Only copied when the slot
    # declares it, so a hand-rolled callable stays unmarked on purpose.
    if hasattr(escalate, "confirms_on_write"):
        bounded.confirms_on_write = escalate.confirms_on_write  # type: ignore[attr-defined]
    return bounded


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
    #: `#15701`/`#15635`: ONE escalation ceiling for the whole capture. The wrapped
    #: rung is what every family and the NAND triage receive, so the bound holds
    #: across them (`_bounded_escalate`).
    escalate_budget: dict = {"calls": 0, "exhausted": False}
    bounded_escalate = _bounded_escalate(escalate, escalate_budget)
    bounded_confirm = _bounded_confirm(confirm, escalate_budget)
    stats: dict = {
        "entities": 0,
        "no_candidate": 0,
        "held": 0,
        "restatement": 0,
        "truncated": 0,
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

    shared_prepared_turns = (
        _prepare_source_turns(source_turns) if source_turns is not None else None
    )
    shared_sent_keys: frozenset[str] | None = (
        frozenset().union(*(pt.sentence_keys for pt in shared_prepared_turns))
        if shared_prepared_turns is not None else None
    )
    shared_anchor_cache: dict[str, frozenset[int]] = {}

    from .llm_choice import confirm_budget_gate

    with confirm_budget_gate(None):
        for family, fn in (
            (FAMILY_PART_OF, lambda: _dispatch_part_of(
                embed_list, entities, containment_declarations(declared),
                decider=decider, escalate=bounded_escalate, stats=stats,
                store_entities=stored, source_turns=source_turns,
                confirm=bounded_confirm,
                _prepared_turns=shared_prepared_turns,
                _source_sent_keys=shared_sent_keys,
                _anchor_turn_cache=shared_anchor_cache)),
            (FAMILY_DECLARED, lambda: _dispatch_declared(
                embed_list, entities, declared, decider=decider,
                escalate=bounded_escalate, stats=stats,
                store_entities=stored, source_turns=source_turns,
                confirm=bounded_confirm,
                _prepared_turns=shared_prepared_turns,
                _source_sent_keys=shared_sent_keys,
                _anchor_turn_cache=shared_anchor_cache)),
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
        try:
            scopes = nand_candidates(embed_list, entities, constraints=constraints)
            nand_verdicts, nand_stats = triage_pairs(
                scopes, decider=decider, escalate=bounded_escalate,
                constraints=constraints,
                confirm=bounded_confirm,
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
                and str(verdict.get("rung") or "") in ("jev", "escalated")):
            stats["bands"][FAMILY_NAND][_band] = (
                stats["bands"][FAMILY_NAND].get(_band, 0) + 1)
    for key in ("held",):
        stats["bands"][FAMILY_NAND][key] = nand_stats.get(key, 0)
    # ⛔ `#15701`: the NAND family's rung counts were accumulated by the TRIAGE into
    # `nand_stats` (`jev` / `escalated`) and never folded into the per-family row, so
    # a capture whose only model-answered decision was a contradiction still reported
    # `nand: {choice: 0, escalated: 0}`. Folded here, and added to the global rung
    # tally, so both readers agree.
    for _from, _to in (("jev", "choice"), ("escalated", "escalated")):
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
                 "input_tokens", "output_tokens"):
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
    # ⛔ THE CEILING LIVES UNDER ITS OWN KEY (`#15701` review round 3). It counts
    # INVOCATIONS of the rung — what a cap bounds — while the rung's own meter counts
    # MODEL CALLS (`calls`, `attempted`), and `ask()` may spend a second call on the
    # stage-2 confirm. Flat in one block the two read as one number (`calls: 5` beside
    # `cap: 16` looks like a breach of a bound that held), so each keeps its own name.
    stats["escalate"] = {
        "ceiling": {
            "attempts": int(escalate_budget.get("calls") or 0),
            "cap": MAX_ESCALATE_CALLS_PER_CAPTURE,
            "exhausted": bool(escalate_budget.get("exhausted")),
        },
    }
    stats["escalate_budget_exhausted"] = bool(
        escalate_budget.get("exhausted"))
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
