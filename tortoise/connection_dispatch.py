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
                        NLI triage over (entailment, contradiction, neutral)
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
   **question-scoped** candidate set, and the deterministic arm decides only the
   one case a token set CAN decide: two assertions whose answers are the SAME
   once each side's negation cues are removed (*"the battery is replaceable"* /
   *"the battery is not replaceable"*, :data:`NEGATION_CUES`). Everything else — including two
   assertions that merely DIFFER, however strongly one side is worded — is
   inconclusive and goes to the model rung, then to ``held``
   (:func:`triage_pairs`, :func:`_localised_refutation`). The cosine number is computed and REPORTED beside every
   pair (:data:`BASELINE_COSINE_TAU`) so the eval's ``T-nand`` tier can compare
   the two mechanisms; it is never an input to the verdict.
3. **⛔ Decisions stay Events; ``option``/``criterion``/``evidence`` stay not
   kinds.** Nothing here mints a kind. The NAND scope is derived from the points
   and entities the capture already produced, and the output rides the EXISTING
   write vocabulary — a relation row (``src``/``dst``/``predicate``/
   ``semantics``) or an operator row (``src``/``dst``/``op_type``), the same
   shapes S5 emits (``#10999``) and ``relation_write.plan_relation_edges``
   consumes. No second write path is created, so nothing here can reach the graph
   by a door the guards do not already grade.

**The decision ladder is ``#14398``'s, reusing the stage-1 rung verbatim.** The
deterministic band answers the easy majority with no model call; the ambiguous
band asks a **closed ``choice``** through the existing seam
(:func:`batch_normalise.closed_choice` → ``s2_decision_seam.classify_tail``);
no self-consistent answer escalates to the caller's ``escalate`` callable (the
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

import logging
import math
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from .relation_guards import (
    REVERSED_PAIR,
    canonical_predicate,
    declared_relation_pairs,
    relation_pair_verdict,
)

logger = logging.getLogger(__name__)

__all__ = [
    "BASELINE_COSINE_TAU",
    "CONTAINER_FIRST",
    "CONTAINMENT_DIRECTION",
    "DECISION_TYPES",
    "FAMILY_DECLARED",
    "FAMILY_IMPL",
    "FAMILY_MITIGATION",
    "FAMILY_NAND",
    "FAMILY_PART_OF",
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
    "admissible_predicates",
    "batch_entities",
    "containment_declarations",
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

#: NLI's three labels — the closed set the triage rung chooses among. These are
#: the standard NLI labels the research names, spelled as data so the seam's
#: ``choice`` can only answer one of them.
NLI_ENTAILMENT = "entailment"
NLI_CONTRADICTION = "contradiction"
NLI_NEUTRAL = "neutral"
NLI_LABELS: tuple[str, ...] = (NLI_ENTAILMENT, NLI_CONTRADICTION, NLI_NEUTRAL)

#: The verdict the ARITHMETIC leg returns — a contradiction, but one the numbers
#: decided rather than a model, and one that must NAME the constraint that makes it
#: true (#14924): *"a correct constraint-derived incompatibility must record WHICH
#: constraint"*. ⛔ It is deliberately NOT a member of :data:`NLI_LABELS`: that tuple
#: is the closed set the choice rung OFFERS a model, and adding a fourth option there
#: would change what every existing rung may answer. This is a verdict the module can
#: produce, never an answer it asks for.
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

#: The change markers a replacement must be ARGUED by. ⛔ Arrival order is never one of
#: them: a later statement does not win by being later, which is the difference between
#: recording a state change and accepting new information as fact.
CHANGE_MARKERS: tuple[str, ...] = (
    "now", "no longer", "moved", "moves", "relocated", "changed", "changes",
    "switched", "switch", "actually", "updated", "replaced",
    "revised", "corrected", "cancelled", "canceled", "has moved", "has relocated",
)

#: Assertions that the value did NOT change — the counter-evidence to a change marker
#: (#15630). *"The support target is unchanged in substance but now also covers
#: enterprise accounts"* carries :data:`CHANGE_MARKERS`' ``now`` and is read as a
#: replacement, yet the statement's own subject is that nothing was replaced: ``now``
#: scopes over an ADDITION beside a continuity assertion, not over a new value.
#:
#: ⛔ Declared, and deliberately tiny — the same discipline as :data:`ANSWER_FILLER` and
#: :data:`REFUTATION_CUES`. A wide "this did not change" list is how the state leg stops
#: being able to see a real change. Multi-word entries (``nothing changed``, ``as before``)
#: are ONE cue matched as consecutive tokens, the way :data:`CHANGE_MARKERS`' multi-word
#: entries act as one literal phrase rather than as their parts.
#:
#: ⛔ ``continues`` / ``continue`` were in the first cut and were REMOVED (measured): they
#: assert persistence of a TREND, which is the opposite of standing still — *"Revenue
#: continues to grow and is now $12M"* superseded before the set existed and must keep
#: superseding. A member that suppresses a real change is the exact failure this set's
#: own size discipline exists to prevent.
#:
#: ⛔ ``no change`` was in the first cut and was REMOVED too (review, measured): ``no`` is a
#: :data:`NEGATION_CUES` token, so the state leg has already refused that pair at the
#: negation bar — the member could never fire here. That left the pair reaching the model
#: rung, which answered ``contradiction`` on it and WROTE A NAND asserting two statements
#: deny each other when one of them says nothing changed (#15645 class (v)).
#:
#: ⛔ SO WHERE DOES ``no change`` BELONG? NOT here, and not in the negation-cue reader — the
#: home is :data:`NEGATED_CHANGE_WORDS` below, i.e. a POSITION rule read by
#: :func:`_continuity_cues_in`. Two reasons, in the order that decides it:
#:   1. The members are COMPOSITIONAL — every negation form (``not``/``no``/``never``) ×
#:      every change word (``change``/``changed``/``different``), times the contraction
#:      spellings :data:`CONTRACTIONS` expands — so a spelling list here needs one entry per
#:      combination and still cannot fire, because ``no``/``not`` is a negation cue and a
#:      declared member that the legacy bar can never reach is a cue declared and dead.
#:   2. The negation-cue reader is the WRONG home: it exists to license a NAND, and the
#:      whole point of class (v) is that *"has not changed"* does not deny anything.
#: Declaring the position (a negation scoping a change word) is what lets the reader see
#: the assertion WITHOUT teaching the NAND arm that a continuity claim is a denial.
CONTINUITY_CUES: frozenset[str] = frozenset({
    "unchanged", "nothing changed", "still", "remains", "remain", "remained",
    "stays", "stay", "stayed", "as before", "unaffected",
})
#: ⚠️ The past-tense members (``remained``, ``stayed``) are here because the first cut
#: matched base forms only, and *"has remained 24 hours … but now also covers
#: enterprise"* superseded (measured in review) — the reported defect one inflection
#: away. ⛔ This is a DECLARED LIST, not a stemmer: an inflection outside these forms and
#: :data:`CONTINUITY_STEMS` below is not covered, and growing the list toward one is the
#: widening this constant refuses.

#: The verb STEMS a continuity assertion may be spelled with (#15645 class (iv)). A token
#: equal to the stem plus one of :data:`_INFLECTION_SUFFIXES` is the same assertion as the
#: declared base form, so *"has been **remaining** at 24 hours and now covers
#: enterprise"* is the continuity claim ``remain`` and not a change.
#:
#: ⛔ THE LIMIT, stated so it is not grown indefinitely: only the two verbs above are
#: stemmed, and only across the suffixes below — a closed, tiny space with no consonant
#: doubling (``stoped``) and no irregular forms (``was``/``were`` are not read as
#: ``be``). A form outside that space is NOT covered: that is what the declared list plus
#: this closed suffix space buys, and it is why the answer is "stem the two verbs" rather
#: than "add a stemmer".
CONTINUITY_STEMS: frozenset[str] = frozenset({"remain", "stay"})
_INFLECTION_SUFFIXES: tuple[str, ...] = ("s", "es", "ed", "d", "ing")

#: The CHANGE words a negation must scope over before the pair reads as a CONTINUITY
#: assertion instead of a denial (#15645 class (v)) — *"has not changed"*, *"is no
#: different"*, *"no change"*. Read as a POSITION (negation cue immediately followed by
#: one of these) by :func:`_continuity_cues_in`; see :data:`CONTINUITY_CUES` for why this
#: is not a member of that list and not part of :data:`NEGATION_CUES`.
#: ⛔ ``longer`` is deliberately absent: ``no longer`` is a genuine reversal
#: (:data:`CUE_PARTNERS`) and a declared :data:`CHANGE_MARKERS` phrase.
NEGATED_CHANGE_WORDS: frozenset[str] = frozenset({
    "change", "changed", "changes", "changing", "different", "difference",
})

#: Where a CLAUSE ends, for the scope reads (:func:`_clause_carries`). A conjunction, a
#: semicolon, a comma or a sentence break starts a new clause, which is what lets the
#: continuity cue and the change marker be read against the clause that carries them
#: instead of against the whole sentence (#15645 classes (i), (ii), (iii)).
_CLAUSE_SPLIT_RE = re.compile(
    r"\.\s+|[;,]\s*|\s+(?:and|but|while|whereas|although|though|yet|plus)\s+",
    re.IGNORECASE)

#: The tokens that put a cue in VERB position rather than NOUN position (#15645 class
#: (iii)). ``still`` is read only after a copula or auxiliary (*"is still 24 hours"*) — a
#: noun takes a determiner or a possessive (*"the distillery's still"*, *"a still"*), so
#: the prefix test separates the senses without a noun blacklist. The verb cues
#: (:data:`CONTINUITY_STEMS` and their declared forms) use :data:`_DETERMINERS` instead,
#: because a verb is not preceded by one (*"a stay of execution"* is the noun).
_COPULA_AUX: frozenset[str] = frozenset({
    "is", "are", "was", "were", "be", "been", "being", "am", "has", "have", "had",
})
_DETERMINERS: frozenset[str] = frozenset({
    "a", "an", "the", "this", "that", "these", "those", "its", "their", "his",
    "her", "our", "your", "my", "any", "some", "no",
})

#: The tokens that stand where a clause's SUBJECT belongs — an anaphor, so the clause
#: CONTINUES the statement it follows (*"Support is 24 hours. Now **it** is 48."*).
#: Used by :func:`_subject_elided`, one of the two conditions the elided arm of
#: :func:`_clause_carries` needs; the other is the VALUE SUBSTITUTION
#: (:func:`_states_a_value`).
#:
#: ⛔ AN ANAPHOR AND A VALUE, NOT "a clause led by a change marker" — and ⛔ NOT the anaphor
#: on its own either. A marker-led clause that names its OWN subject is not a continuation
#: (*"…for all tiers and now everyone is happy"* leads with ``now`` and is about
#: ``everyone``), and an anaphor alone is REFERENCE, not evidence about the answer: measured,
#: accepting it on the anaphor alone closes the earlier claim's interval over an ADDITION
#: (*"… Now **it** also covers Slack."*) — class (i), which #15645 exists to refuse.
#: (A cue over another attribute is NOT reachable this way: the elided arm is only passed to the
#: change-marker reader, never to :func:`_continuity_cues_in`.)
_ANAPHORS: frozenset[str] = frozenset({
    "it", "its", "they", "their", "this", "that", "these", "those",
})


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
    # **in substance**"* says HOW unchanged the value is, not what the value is. Without
    # it a continuity clause looks like it asserts a new thing, and the clause-scope read
    # in :func:`_continuity_cues_in` treated the reported pair's own wording as an
    # out-of-scope clause.
    #
    # ⛔ AND IT BELONGS IN *THIS* SET, NOT IN A CLAUSE-SCOPE ONE (measured, review cycle 3).
    # A clause-scope-only filler looked tidier and cost two things:
    # :func:`_localised_refutation` could no longer localise a one-sided denial whose asserting
    # side hedges — *"the battery is replaceable in substance"* / *"the battery is **not**
    # replaceable"* went from ``contradiction`` (a NAND row) to ``held`` — and a genuine
    # restatement (*"the policy is different in substance"* / *"the policy is different"*) went
    # ``neutral`` -> ``held``. A hedge is not part of the answer ANYWHERE, which is what makes it
    # this set's business; the band's half is pinned by
    # ``test_a_HEDGE_is_not_part_of_the_answer``.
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

# ── attribution: what a claim is ABOUT (#15646) ───────────────────────────
#: ⛔ **A REPORT IS NOT A CLAIM.** *"Alice said the office is in Lisbon"* is a
#: statement about what Alice said; the office being in Porto does not make it false,
#: and the two cannot disagree — one of them is about Alice's utterance. So the
#: question a pair of statements raises is not *"do these words conflict?"* but
#: **"what is each one ABOUT?"**, and the typing below answers that question
#: (subject of the claim = a SOURCE, predicate = REPORTED CONTENT) instead of matching
#: a phrase. A word list is what the issue forbids: *"the guard is not 'ignore anything
#: with said or says'"* — `alice` is the claim's SUBJECT, it is carried as the source's
#: IDENTITY, and the verdict is then decided between two typed claims.
#: :func:`attribution_decision` is the verdict rule; the two declared sets below are
#: the two VOCABULARIES that typing needs (which verbs report, which nouns name a
#: record), and neither of them decides anything on its own.

#: The REPORTING PREDICATES: verbs (and the one prepositional frame) whose SUBJECT is
#: a source and whose complement is REPORTED CONTENT. Membership is about argument
#: structure — the verb takes a source as its subject and a proposition as its
#: complement — not about a word being suspicious.
#: ⛔ The bare forms that are also ordinary NOUNS (``report``, ``record``, ``claim``,
#: ``note``, ``statement``) are deliberately ABSENT: *"the report says …"* is framed by
#: ``says``, and admitting ``report`` would make the noun itself the predicate and
#: leave the source phrase as the article before it. Inflections that are unambiguous
#: verbs (``reports``, ``reported``, ``claims``, ``claimed``, ``notes``, ``noted``) are
#: in, with the plural-noun homonym accepted as the price of a closed set.
REPORT_PREDICATES: frozenset[str] = frozenset({
    "said", "say", "says", "saying", "told", "tells", "stated", "states",
    "reported", "claimed", "wrote", "writes", "mentioned", "confirmed",
    # ⛔ THE OTHER FORMS OF `confirm` (#15652 review 14): `confirmed` was in and
    # `confirm`/`confirms` were NOT, so the auxiliary arm's own comment — *"the manager can
    # confirm …"* is a report of a named source — was false. The predicate set is read on
    # the token after the source, so a statement that fell through here was typed as NO
    # report at all and reached the rung, which an armed decider can answer
    # ``contradiction`` and write: the write direction, in the arm whose comment says it is
    # closed. (`confirming` is the same tense family and unambiguous.)
    "confirm", "confirms", "confirming",
    "indicated", "indicates", "recorded", "declared", "declares", "asserted",
    "asserts", "testified", "testifies", "estimated", "argued",
    "argues", "warned", "warns", "specified", "specifies", "believed", "believes",
})
#: ⛔ THE PLURAL NOUN HOMONYMS ARE OUT TOO, and this one reddened a shipped test
#: (measured): ``reports`` / ``notes`` / ``claims`` / ``records`` / ``estimates`` are
#: attributive nouns far more often than third-person verbs — *"the epic has a reports
#: module"* was typed as a REPORT of *"the epic"*, and the pair then recorded nothing where
#: a decision was due. The -s forms that remain (``says``, ``states``, ``declares``,
#: ``indicates``, ``warns``) are verbs in practice; the cost of the removal is a MISS
#: (a report spelled ``X notes that …`` is not typed, and the rung still decides).
#: ⛔ ``added`` / ``adds`` were in the first cut and are OUT (review, measured): they are
#: ordinary verbs — *"the committee added a condition"* added a condition, it reported
#: nothing — and admitting them typed a plain assertion as a report of the committee.

#: ⛔ THE FRAME MUST NOT SIT IN A TRAILING CLAUSE, and the declared signal is the CLAUSE
#: SEPARATOR: a comma/semicolon/colon/dash immediately before the reporting predicate means
#: the predicate opens (or resumes) a different clause than the statement's main one, so it
#: attributes ANOTHER statement's content rather than framing this one. Measured (review,
#: this reddened a shipped test): *"The target is now 8 hours, as the earlier note said
#: before the update"* was typed as a REPORT of *"the earlier note"* and the state change it
#: carries was then refused.
#: ⛔ An earlier cut used "a copula or auxiliary earlier in the sentence ⇒ subordinate", and
#: that was WRONG in the unsafe direction (review, measured): it suppressed EVERY passive,
#: perfect, future and modal frame — *"Alice has said …"*, *"it was reported that …"*,
#: *"the office is said to be …"*, *"the manager can confirm …"* — so the rung could write
#: the NAND the issue exists to stop. A report must be TYPED where it is one.
_CLAUSE_SEPARATORS: frozenset[str] = frozenset({",", ";", ":", "\u2014", "\u2013", "(", ")"})

#: The single-token members of :data:`CHANGE_MARKERS` (a multi-word marker is matched as a
#: phrase by the state leg, and cannot end a source phrase as one token anyway). A CHANGE
#: MARKER is not part of a source's IDENTITY: *"the lease now says …"* names `the lease`,
#: and reading the marker into the source made one lease's own update look like a
#: disagreement between two documents (review, measured: `'lease'` vs `'lease now'`).
_CHANGE_MARKER_WORDS: frozenset[str] = frozenset({
    "now", "currently", "moved", "moves", "relocated", "changed", "changes",
    "switched", "switch", "actually", "updated", "replaced", "revised",
    "corrected", "cancelled", "canceled", "still",
})

#: The frames in which the source FOLLOWS the frame instead of preceding a verb
#: (``according to the 2024 lease, …``). Matched as consecutive tokens; the source
#: phrase is the run after the frame's own end (``to``).
REPORT_SOURCE_FRAMES: tuple[tuple[str, ...], ...] = (("according", "to"),)

#: The words that END a source phrase in EITHER direction — conjunctions, pronouns,
#: auxiliaries/copulas, negation, and the change markers above. A source is a NOUN PHRASE,
#: so the scan runs until one of these and the phrase it collects is the identity carried on
#: the typed claim (``the 2024 lease`` / ``alice from acme``).
#: ⛔ PREPOSITIONS AND DETERMINERS ARE **NOT** STOPS (review, measured): stopping at ``from``
#: dropped the SPEAKER of *"Alice from Acme said …"*, so the identity became ``acme`` for
#: Alice and for Bob alike — one source where there were two, and a fabricated self-
#: contradiction between two voices. They are part of the phrase; only the words above end
#: it.
_SOURCE_STOP: frozenset[str] = frozenset({
    "and", "or", "but", "that", "which", "who", "whom", "whose", "if", "when",
    "while", "because", "so", "as", "than", "it", "he", "she", "they", "we", "you",
    "i", "this", "these", "those", "there", "here", "not", "no", "also", "then",
    "is", "are", "was", "were", "am", "be", "been", "being", "has", "have", "had",
    "do", "does", "did", "will", "would", "shall", "can", "could", "may", "might",
    "must", "should",
}) | _CHANGE_MARKER_WORDS

#: ⛔ THE PREPOSITIONS THAT LIVE INSIDE A NOUN PHRASE, AND THE ONE ARM THEY MAY NOT STOP
#: (#15652 review 18, measured). This is the ``from`` lesson (:data:`_SOURCE_STOP`'s own
#: comment) applied to the rest of the list: these words were stops too, so a BACKWARD scan
#: cut the source at the preposition and kept only its OBJECT — *"Alice's report about the
#: lease"* reduced to ``the lease``, a RECORD, with the owner — the thing that made it a
#: VOICE — discarded. Alice's and Bob's accounts then normalised to the SAME identity and the
#: same-source arm wrote a NAND between two witnesses, through the production path with NO
#: rung armed. Measured shapes that wrote: ``about`` , ``after`` , ``before`` , ``via`` ,
#: ``per`` , ``with`` , ``into`` , ``over`` , ``under``. They stay in the FORWARD set below,
#: where a determiner already ends the phrase.
_SOURCE_INTERNAL_PREPOSITIONS: frozenset[str] = frozenset({
    "with", "after", "before", "via", "about", "per", "into", "over", "under",
})

#: …plus, for a FORWARD scan only, the determiners a content noun phrase begins with
#: (``according to **the** 2024 lease, the office …``): the source ends where the reported
#: content's own article begins.
#: ⛔ DISTINCT FROM :data:`_DETERMINERS`, WHICH IS `#15645`'s CONTINUITY SET (#15652 review
#: 22, measured). This set was defined under that name on the attribution branch, so at the
#: merge it RE-BOUND the module-level constant the continuity guard reads — and the narrower
#: set (no `that`, `my`, `your`, `any`, `some`, `no`) silently lost replacements:
#: *"The support window is 24 hours."* / *"The support window that remains is now 48 hours."*
#: measured `supersedes` on `main` and `held` after the merge. `ruff` does not flag a re-bound
#: module constant, and no eval number moves (no corpus case carries those tokens), so the
#: name is unique now and the continuity readers keep their own set.
_SOURCE_DETERMINERS: frozenset[str] = frozenset({
    "the", "a", "an", "its", "their", "our", "his", "her", "this", "those", "these",
})
#: ⛔ A POSSESSIVE PRONOUN IS ITSELF AN ATTRIBUTION, NOT AN ARTICLE TO SKIP (#15652 review
#: 19, measured): the forward frame skipped it, so *"According to his lawyer, the rent is
#: 1000."* / *"… her lawyer … 1200."* both typed the source `lawyer` — ONE identity for two
#: different people — and the same-source arm wrote a NAND between two witnesses. Keeping the
#: possessor in the phrase separates them (`his lawyer` / `her lawyer`), which is the identity
#: the sentence actually states.
_POSSESSIVE_DETERMINERS: frozenset[str] = frozenset({
    "its", "their", "our", "his", "her", "my", "your",
})
_SOURCE_FORWARD_STOP: frozenset[str] = (
    _SOURCE_STOP | _SOURCE_INTERNAL_PREPOSITIONS
    | (_SOURCE_DETERMINERS - _POSSESSIVE_DETERMINERS))

#: The source nouns that name an authoritative RECORD — a document that speaks for the
#: fact it records — as opposed to a VOICE (a person, an utterance). ⛔ This is the one
#: distinction the owner ruling needs (two records disagreeing about one fact is a
#: CONFLICT, never a replacement; two voices disagreeing is the sources' disagreement and
#: nothing is recorded), and it is a TYPE, not a suspicion: membership says what KIND of
#: thing the source is, and the graph's own declared kind (``legal:contract`` and friends,
#: :data:`RECORD_KIND_BASES`) is read FIRST — this list is the fallback for a batch that
#: declares no kind for its source.
RECORD_NOUNS: frozenset[str] = frozenset({
    "lease", "contract", "agreement", "policy", "report", "filing", "invoice",
    "receipt", "deed", "minutes", "memo", "memorandum", "spec",
    "specification", "record", "certificate", "survey", "audit", "ledger",
    "statement", "schedule", "regulation", "rule",
    "handbook", "manifest", "registry", "dataset", "spreadsheet",
    "proposal", "statute", "dossier",
    "transcript", "tariff", "catalogue", "catalog",
})
#: ⛔ MEMBERS THAT ARE ALSO ORDINARY NAMES OR WORDS ARE OUT, and the reason is measured
#: (review): ``bill`` / ``log`` / ``act`` / ``order`` / ``notice`` / ``quote`` /
#: ``return`` made *"Bill said the office is in Lisbon"* an AUTHORITATIVE RECORD, which is
#: enough for the two-records arm to write a NAND on a person's utterance. The exclusion
#: is the safe direction — an unrecognised record is typed as a VOICE, and a voice pair
#: records nothing — so the list stays short rather than clever.

#: The KIND names (last ``:`` segment of a declared kind) that make a source a record.
RECORD_KIND_BASES: frozenset[str] = frozenset({
    "document", "contract", "agreement", "policy", "record", "report", "filing",
    "invoice", "receipt", "lease", "spec", "specification", "regulation",
    "statute", "transcript",
})

#: HEDGES — a statement that does not ASSERT, so it cannot be contradicted. The
#: adjacent class on the issue: *"we think vendor A is the better fit" / "vendor B is
#: the better fit"* is not a contradiction because one side asserts nothing.
#: ⛔ ``may`` is deliberately ABSENT: it is also the month, and a tokeniser cannot tell
#: *"the vendor may be cheaper"* from *"the May release"* without a POS tagger. The
#: cost of that gap is a MISS (the pair keeps whatever the rung says), never a write.
HEDGE_CUES: frozenset[str] = frozenset({
    "think", "thinks", "believe", "believes", "probably", "probable",
    "possibly", "possible", "perhaps", "maybe", "might", "could", "likely",
    "unlikely", "roughly", "approximately",
    "tentatively", "arguably", "presumably", "supposedly", "allegedly",
})
#: ⛔ ``thought`` / ``guess`` / ``suspect`` were in the first cut and are OUT (review,
#: measured): each is also a NOUN, so *"a thought experiment shows the limit is 5"* and
#: *"the number of candidates thought to be qualified"* were read as hedges and silenced a
#: real 5-vs-9 contradiction. The cost of the removal is the reverse miss (a hedge spelled
#: only that way is not caught), which writes nothing either way.
#: ⚠️ Named residuals of this being a LEXICAL test: the cue is matched anywhere in the
#: statement, so *"the report says the vendor could not deliver"* is read as hedged and
#: loses its denial; and a hedge sentence against a report is `neutral` even where the
#: report pair would otherwise be a demonstrated self-contradiction.

#: The declared WEAKENING BAND — a mitigation's ``strength``. ``#14910``'s
#: contract spells the legal values (``0.1|0.3|0.5``) and this module chooses
#: among them by a declared rule, never by a score: what the argument ATTACKS is
#: what sets the strength.
#:
#: * ``inference`` — the argument attacks the inference itself (it names the
#:   inferred connection, or attacks its premise), so the bridge is damaged:
#:   ``0.5``. This is the ``undercutting`` case the research names.
#: * ``evidence`` — it narrows the evidence the inference rests on (a sample, a
#:   timeframe, a cohort): ``0.3``.
#: * ``doubt`` — a stated reservation that names neither: ``0.1``.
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

#: Contracted forms expanded at TOKENISATION — before ANY cue reader sees the tokens
#: (#15645 class (vi), the reported harm). *"…hasn't changed in substance but now covers
#: enterprise"* superseded: ``hasn't`` is ONE token, so neither cue class saw it, and a
#: marker elsewhere in the sentence decided the pair on its own.
#:
#: ⛔ The home for this is TOKENISATION, not a cue list. A cue list would need one entry
#: per contraction spelling (and per cue class), and every reader that compares tokens
#: would still see the contraction — so the fix is to hand every reader the SAME
#: uncontracted words. Measured: with the expansion in place ``hasn't changed`` is
#: ``has · not · changed``, which is the ``not changed`` continuity assertion
#: (:data:`NEGATED_CHANGE_WORDS`) and not a change at all.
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
        declared = declared_relation_pairs()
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
    try:
        from .pack_hierarchy import declared_hierarchy

        for h in declared_hierarchy():
            add(h.from_kind, h.to_kind, h.predicate or "hasPart",
                CONTAINER_FIRST, f"hierarchy:{h.pack}:{h.path}")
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
    out: list[dict] = []
    for predicate in declared:
        verdict = relation_pair_verdict(
            predicate, from_kind, to_kind, declared=declared)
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
    out: list[str] = []
    for token in _TOKEN_RE.findall(
            str(text or "").casefold().translate(_APOSTROPHES)):
        out.extend(_expand_contraction(token))
    return out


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

    A multi-word declared cue (:data:`CONTINUITY_CUES`' ``nothing changed`` /
    ``as before``) is ONE cue, and a set cannot see that two tokens are adjacent. ⛔ It is
    also why the continuity read is not fed a row's ``token_seq``: that view is
    :func:`_content_tokens`, which drops function words, and ``as`` is one of them —
    a cue list that silently loses ``as before`` is a cue declared and dead at once.
    """
    return _tokenise(text)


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
        str(item.get("content") or "")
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
) -> tuple[str | None, str, dict]:
    """One closed decision, in ``#14398``'s order — ``(answer, rung, stats)``.

    The rungs, and the reason the order is this one:

    1. **``band``** — the deterministic caller already knows the answer (it is
       handed to this function only when it does NOT: see each dispatch below),
       so the band is decided outside and this function is only reached in the
       ambiguous band;
    2. **``jev``** — the seam's closed ``choice`` through
       :func:`batch_normalise.closed_choice`, which asks
       :data:`~batch_normalise.CHOICE_ROUNDS` times and accepts
       :data:`~batch_normalise.CHOICE_AGREE` agreeing answers. ⛔ The offered set
       INCLUDES :data:`NONE`, so "none of these" is always answerable — without
       it the choice would have to pick a candidate;
    3. **``escalated``** — the caller's LLM rung;
    4. **``held``** — nothing answered. Reported, never guessed.

    A single candidate is never asked about here: a one-element choice is not a
    choice, and the seam 400s on an empty criteria map (``classify_tail``'s own
    guard), so asking it would be a call whose only possible answer we already
    have.
    """
    if len(offered) < 2:
        return None, "unasked", {}
    from .batch_normalise import closed_choice

    if decider is not None:
        answer, stats = closed_choice(item_id, text, offered, decider)
        if answer is not None:
            return answer, "jev", stats
    else:
        stats = {}
    if escalate is not None:
        try:
            answer = escalate(item_id, text, offered)
        except Exception as exc:  # noqa: BLE001, RUF100 — never block a capture
            stats = {**stats, "escalation_error": f"{type(exc).__name__}: {exc}"}
            answer = None
        if answer in offered:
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

    Each candidate carries ``shared_items`` (how many of the batch's points/events
    mention BOTH ends) — the document-context evidence the band reads. A
    candidate with no shared item is still OFFERED (cross-sentence and
    cross-paragraph cases name the parent in an earlier section), it simply
    ranks below one that shares an item.
    """
    out: list[dict] = []
    part_items = set(part.get("items") or ())
    seen_parents: set[str] = set()
    for decl in declarations:
        if not _pair_matches(decl.container_kind, part.get("kind"), decl):
            continue
        for other in entities:
            if other is part or not other.get("kind"):
                continue
            if not _kind_matches(other.get("kind"), decl.container_kind):
                continue
            fold = _fold(other.get("name"))
            if fold == _fold(part.get("name")) or fold in seen_parents:
                continue
            seen_parents.add(fold)
            shared = len(part_items & set(other.get("items") or ()))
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
    # Deterministic order: document context FIRST (shared items desc), then the
    # name, so two runs over one batch produce the same candidate list and the
    # closed choice is reproducible (the producer's half of idempotence).
    out.sort(key=lambda c: (-int(c["shared_items"]), str(c["name"]).casefold()))
    return out


def _dispatch_part_of(
    embed_list: Mapping,
    entities: Sequence[Mapping],
    declarations: Sequence[ContainmentDeclaration],
    *,
    decider: Callable[..., Any] | None,
    escalate: Callable[[str, str, Sequence[str]], str | None] | None,
    stats: dict,
) -> list[Connection]:
    """The ``part_of`` search: for every part-candidate entity, identify its
    parent from DOCUMENT CONTEXT and bind it — or hold it.

    The band, in order, and each arm is a declared rule:

    * **0 candidates** → nothing to connect (not a failure; the pack declares no
      container for this kind, or the document names none).
    * **1 candidate** → ``band`` binds it. There is exactly one declared
      container kind in the document for this part kind, so the answer is not a
      choice; offering it to a model would let the model answer ``none`` for a
      relation the declarations and the document both state.
    * **>1 candidate, one strictly leads on document context** (more shared items
      than every other) → ``band`` binds the leader. "Strictly leads" is
      required: a tie means the document does not distinguish them.
    * **>1 candidate, tied** → the closed choice over names + :data:`NONE`. This
      is the ``login``-under-two-products shape: the document names two
      containers and only the text decides which one this mention is under.
    """
    by_name = {_fold(e.get("name")): e for e in entities}
    # Reuse evidence: a document that says "both X and Y use the same Z" declares
    # Z as shared, so it belongs to BOTH — the ``T-portfolio-reuse`` case, whose
    # inverse is the over-merge guard. Declared cue set, closed.
    #
    # ⛔ The cue match runs on the RAW token set, not ``_content_set``: two of the
    # declared cues (``both``, ``same``) are stopwords, so the filtered set can
    # never contain them — and they are exactly the two that name this shape
    # ("both X and Y", "the same Z"). Measured before the fix:
    # ``sorted(REUSE_CUES & _STOPWORDS) == ['both', 'same']``.
    # ⛔ The same batch-global index space `batch_entities` numbers `items` in —
    # a per-section `enumerate` here restarts at 0, so a point carrying the cue
    # word read as "event 0 shares it too" and the arm bound every candidate.
    reuse_items = {
        index for index, item in _batch_items(embed_list)
        if set(_raw_tokens(item.get("content"))) & REUSE_CUES
    }
    out: list[Connection] = []
    emitted = _existing_edges(embed_list)
    for part in entities:
        if not part.get("kind"):
            continue
        candidates = part_of_candidates(part, entities, declarations)
        if not candidates:
            stats["no_candidate"] += 1
            continue
        shared_items = set(part.get("items") or ())
        reuse = bool(shared_items & reuse_items)
        top = candidates[0]
        chosen: list[dict]
        # ⛔ The REUSE statement outranks the tie: a document that says the part
        # is SHARED ("both Alpha and Beta use the same audit-log module") has
        # already answered the question the closed choice would ask, so binding
        # one parent there would be the over-merge guard's inverse failure — one
        # module split into two fictions (``#14911``'s ``T-portfolio-reuse``,
        # measured 0/1 before this arm existed).
        # ⛔ The reuse arm requires the reuse statement to NAME a second
        # candidate container. A cue word alone is not a statement of sharing —
        # measured: *"Alpha rotated the audit-log key once in March"* carries the
        # cue `once`, and binding every declared container there wrote a
        # composition (`Beta ⊃ audit-log`) the document never states.
        reused_names = {
            _fold(c["name"]) for c in candidates
            if _fold(c["name"]) in _raw_tokens(_reuse_item_text(
                embed_list, reuse_items))
        }
        if reuse and len(reused_names) > 1:
            chosen, band, rung = (
                [c for c in candidates
                 if _fold(c["name"]) in reused_names][:MAX_CHOICE_CANDIDATES],
                "band_reuse", "band")
        # ONE candidate, or one that STRICTLY leads on document context: the
        # band binds it. "Strictly" is required — a tie means the document does
        # not distinguish them, which is the closed choice's question.
        elif len(candidates) == 1 or (
                int(top["shared_items"]) > int(candidates[1]["shared_items"])):
            chosen, band, rung = [top], "band", "band"
        else:
            offered = [str(c["name"]) for c in candidates[:MAX_CHOICE_CANDIDATES]]
            offered.append(NONE)
            answer, rung, choice = _ask(
                f"part_of:{part['name']}",
                f"{part['name']} ({part['kind']}); candidate parents: "
                + ", ".join(f"{c['name']} ({c['kind']})" for c in
                            candidates[:MAX_CHOICE_CANDIDATES]),
                offered, decider=decider, escalate=escalate)
            if answer is None or answer == NONE:
                stats["held"] += 1
                out.append(Connection(
                    family=FAMILY_PART_OF, src=str(part["name"]), dst="",
                    predicate="", band="held", rung=rung,
                    evidence="ambiguous parent: the document names more than "
                             "one declared container and none leads on context"
                             if answer is None else "the decision returned none",
                    candidates=candidates[:MAX_CHOICE_CANDIDATES],
                    choice=choice))
                continue
            picked = next((c for c in candidates
                           if str(c["name"]) == answer), None)
            if picked is None:
                stats["held"] += 1
                continue
            chosen, band = [picked], "choice"
        for cand in chosen:
            container = str(cand["name"])
            part_name = str(part["name"])
            if by_name.get(_fold(container)) is None:
                continue
            if cand["written_as"] == PART_FIRST:
                src, dst = part_name, container
            else:
                src, dst = container, part_name
            identity = (_fold(src), _fold(dst), str(cand["predicate"]))
            if identity in emitted:
                continue
            emitted.add(identity)
            out.append(Connection(
                family=FAMILY_PART_OF, src=src, dst=dst,
                predicate=str(cand["predicate"]), band=band, rung=rung,
                evidence=(
                    f"declared containment {cand['declared_by']}: "
                    f"{cand['container_kind']} ⊃ {cand['part_kind']}; "
                    f"document context: {cand['shared_items']} shared item(s)"
                    + ("; stated as shared between containers" if reuse else "")),
                candidates=candidates[:MAX_CHOICE_CANDIDATES],
                extra={"container": container, "written_as": cand["written_as"]}))
    return out


#: The words a document uses to state that a part serves MORE THAN ONE
#: container. Closed set: ``#14911``'s ``T-portfolio-reuse`` text says *"Both
#: Alpha and Beta use the same audit-log module … consumed by both"*.
REUSE_CUES: frozenset[str] = frozenset({
    "both", "same", "shared", "share", "shares", "common", "reuse", "reused",
    "consumed", "once",
})


# ── 2. declared pack relations — domain/range-constrained closed choice ────


def _dispatch_declared(
    embed_list: Mapping,
    entities: Sequence[Mapping],
    declared: Mapping[str, Sequence[tuple[str, str]]] | None,
    *,
    decider: Callable[..., Any] | None,
    escalate: Callable[[str, str, Sequence[str]], str | None] | None,
    stats: dict,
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

    The emitted predicate is always the DECLARED spelling
    (:func:`relation_guards.canonical_predicate`).
    """
    if declared is None:
        declared = declared_relation_pairs() or {}
    emitted = _existing_edges(embed_list)

    pairs: list[tuple[Mapping, Mapping]] = []
    seen: set[frozenset[str]] = set()
    for a in entities:
        for b in entities:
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
            if not (set(a.get("items") or ()) & set(b.get("items") or ())):
                continue
            admitted = admissible_predicates(a.get("kind"), b.get("kind"),
                                             declared)
            if not admitted:
                continue
            seen.add(pair_fold)
            pairs.append((a, b))
    pairs.sort(key=lambda p: (str(p[0].get("name")).casefold(),
                              str(p[1].get("name")).casefold()))
    if len(pairs) > MAX_PAIRS_PER_FAMILY:
        pairs = pairs[:MAX_PAIRS_PER_FAMILY]
        stats["truncated"] += 1
    out: list[Connection] = []
    for a, b in pairs:
        admitted = admissible_predicates(a.get("kind"), b.get("kind"), declared)
        if not admitted:
            continue
        src, dst = str(a["name"]), str(b["name"])
        # Orientation comes from the DECLARATION, not from the word order: a row
        # declared for the reverse pair is written reverse-first (the same
        # correction the write path's orientation leg makes, #14304).
        # ⛔ Containment is the part_of search's to propose. A pair it owns is
        # not re-offered here: two searches bidding for one edge is how a capture
        # ends up with the composition stated twice (once as `contains`, once as
        # `hasPart`) — which is the same edge saying two different things.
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
        if len(offered) == 1:
            predicate, band, rung, choice = offered[0], "band", "band", {}
        else:
            answer, rung, choice = _ask(
                f"declared:{a['name']}->{b['name']}",
                f"{a['name']} ({a.get('kind')}) and {b['name']} "
                f"({b.get('kind')}) are stated together. Which declared "
                f"relation connects them?",
                [*offered, NONE], decider=decider, escalate=escalate)
            if answer is None or answer == NONE:
                stats["held"] += 1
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
        out.append(Connection(
            family=FAMILY_DECLARED, src=src, dst=dst, predicate=predicate,
            band=band, rung=rung,
            evidence=(f"declared for {a.get('kind')} -> {b.get('kind')}: "
                      f"{', '.join(offered)}; both named in one batch item"),
            choice=choice, extra={"declared": offered}))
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
    for op_index, op in enumerate(operators[:MAX_PAIRS_PER_FAMILY]):
        src = str(op.get("src") or "")
        dst = str(op.get("dst") or "")
        op_type = str(op.get("op_type") or "")
        if op_type == "MITIGATES" or not src or not dst:
            continue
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
                # `_same_source`; an unstated side is not treated as sameness.
                "source_ref": (item.get("doc_id") or item.get("source_id")
                               or item.get("source_ref")),
                "token_seq": tuple(_content_tokens(content))})
    return rows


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
            # ⛔ ONE CAPTURE IS ONE SOURCE — but NOT because the batch carries the
            # identity that proves it. The one production caller (`extractor_v2`'s
            # `dispatch_connections(complete_list)`) hands this batch the OUTPUT_CONTRACT
            # shape, whose `points` / `events` carry no `doc_id`, `source_id` or
            # `source_ref`, so BOTH sides of a pair are unstated here and `_same_source`
            # takes its last line (`return True`). The `source_ref: "session.md"` stamps
            # live on the WRITE payload entries those points become — built later and
            # separately — and never reach this batch. An earlier version of this comment
            # said they did, which gave the right OUTCOME the wrong REASON (#15108 review,
            # P3; asserting reachability the caller does not have is exactly what item 3
            # of this PR is about).
            # ⛔ The guard is real for a caller that SUPPLIES a source: `_same_source`
            # grades the two SIDES, refusing a replacement when they differ and refusing
            # one stated on only ONE side — that is what keeps "two different sources
            # disagreeing is a conflict, never a replacement" true for a multi-document
            # batch, rather than only for a single-document capture. ⚠️ The corollary is
            # named, not hidden: a multi-document caller that labels NONE of its items is
            # indistinguishable from a single capture and still replaces across documents.
            # Threading an episode identity into this batch's items is the fix for that, and
            # it is not done here.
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


def triage_pairs(
    scopes: Sequence[Mapping],
    *,
    decider: Callable[..., Any] | None = None,
    escalate: Callable[[str, str, Sequence[str]], str | None] | None = None,
    constraints: Sequence[Any] | None = None,
) -> tuple[list[dict], dict]:
    """NLI triage over each question scope's pairs — ``(verdicts, stats)``.

    **⛔ NAND is never a cosine threshold.** For each pair of assertions answering
    the same question, the verdict is a DECISION over the NLI labels
    :data:`NLI_LABELS`, taken in this order:

    1. **``scope``** — the mechanical arm, and it is not a similarity measure:
       two assertions that answer one question with the SAME answer are
       ``neutral`` (a restatement is not a contradiction — ``#14911``'s
       high-overlap hard negative), and a pair whose answers are the same ONCE
       EACH SIDE'S NEGATION CUES ARE REMOVED — with the cue one-sided — is
       ``contradiction`` (:func:`_localised_refutation`; :data:`NEGATION_CUES`).
       ⛔ Answers that merely DIFFER are NOT decided here: a bag of tokens cannot
       tell *"a different statement"* from *"a competing one"*, and the measured
       cost of pretending otherwise is recorded on that function.
    2. **``jev``** — when the scope test is inconclusive (answers differ beyond
       the cues, or overlap partially), the closed choice over the three NLI labels.
    3. **``escalated``** — the caller's LLM rung.
    4. **``held``** — nothing answered; reported, never guessed. An inconclusive
       pair is NOT a clean negative and says so (``verdict: "held"``).

    Every verdict carries the **cosine baseline** measured on the same pair
    (``cosine``, ``baseline_would_flag`` at :data:`BASELINE_COSINE_TAU`) so the
    eval's ``T-nand`` tier compares the two mechanisms on identical inputs. The
    baseline's number is read by NOTHING in the verdict path — that is the whole
    point of keeping it.
    """
    stats: dict = {"pairs": 0, "scope": 0, "constraint": 0, "jev": 0,
                   "escalated": 0, "held": 0, "contradiction": 0,
                   "attribution": 0,
                   "baseline_flags": 0, "baseline_misses": 0,
                   "pairs_truncated": 0, "cost_usd": 0.0}
    verdicts: list[dict] = []
    # Content pairs already asked, across EVERY scope (#14978 review NEW-1).
    asked: set[frozenset[str]] = set()
    # Pairs counted as REACHED per scope, so `pairs_truncated` stays the true
    # unexamined count even though a duplicate pair is no longer counted twice.
    for scope in scopes:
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
                    stats=stats, constraints=constraints))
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
    capture, because nothing on the row says otherwise. It is the arm the one production
    caller exercises (`extractor_v2`'s `dispatch_connections(complete_list)` carries the
    OUTPUT_CONTRACT shape, which states no source — see `nand_candidates` above), so it is
    what lets a single-capture replacement land at all. The corollary is named rather than
    hidden: a multi-document caller that labels NONE of its items is indistinguishable
    from a single capture and still replaces across documents; threading an episode
    identity into the batch is what closes that, and it is not done here.
    """
    if scope.get("same_author") is False:
        return False
    src_a, src_b = a.get("source_ref"), b.get("source_ref")
    if src_a or src_b:
        # ⛔ FAIL-SAFE: a source stated on ONE side only is not proof of sameness. A
        # multi-document caller that labels SOME items would otherwise still cross
        # documents — the risky direction — so an unstated side now refuses the
        # replacement rather than assuming it.
        return bool(src_a and src_b and str(src_a) == str(src_b))
    return True


def _source_standing(a: Mapping, b: Mapping) -> str:
    """Which `_same_source` arm ADMITTED this pair — for the record's own reason.

    ⛔ The two shapes are not interchangeable evidence and an auditor reads this string as
    one. `_same_source` admits a pair either because BOTH sides name the SAME source (a
    measurement) or because NEITHER names one (the single-capture ASSUMPTION); a record
    that says "the same source" on the second shape claims a measurement that never
    happened (#15108 review, P3). The refusal arms cannot reach here — they return False —
    but the one-sided shape is named too, so a future caller reading this cannot mistake
    a partial label for a match.
    """
    src_a, src_b = a.get("source_ref"), b.get("source_ref")
    if src_a and src_b:
        return "and both sides name the same source"
    if src_a or src_b:
        # Unreachable from the state leg (`_same_source` refuses it); kept so this
        # function answers for the arm it describes rather than raising.
        return "and only ONE side names a source"
    return ("and no source identity distinguishes the two sides — a single-capture "
            "assumption, not a measurement")


def _slot_source(scope: Mapping) -> str:
    """Which entities the declared slot was resolved from — for the record."""
    subject = ", ".join(str(n) for n in (scope.get("subject") or ())) or "the pair"
    return f"cardinality on {subject}"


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


def _clauses(text: object) -> list[list[str]]:
    """The statement's CLAUSES as token sequences — the unit every scope read uses.

    A cue read over the whole sentence cannot tell *"the housing is still aluminium"*
    from *"the battery is still replaceable"* (#15645 classes (i)-(iii)), so both the
    continuity cue and the change marker are located in a CLAUSE and then asked whether
    that clause is about the pair at all (:func:`_clause_carries`).
    """
    chunks = [c for c in _CLAUSE_SPLIT_RE.split(str(text or "")) if c and c.strip()]
    out = [toks for toks in (_tokenise(chunk) for chunk in chunks) if toks]
    if out:
        return out
    whole = _tokenise(text)
    return [whole] if whole else []


#: ``{clause index: the cue/marker tokens that clause's match is spelled with}``.
#: The unit the negation bar subtracts in (:func:`_unclaimed_denials`) — see
#: :func:`_change_markers_in` for why a statement-wide union was wrong.
_CueClaims = dict[int, frozenset[str]]


def _clause_carries(clause: Sequence[str], *, anchor: frozenset[str],
                    ignore: Iterable[str] = (),
                    statement_carries: bool = False) -> bool:
    """Whether a clause speaks about the answer this PAIR shares.

    ``anchor`` is the pair's shared-answer VOCABULARY — derived in :func:`_triage_one`
    from ``answer_a``/``answer_b``, so it is the same machinery the contradiction band
    reads: the vocabulary both answers were computed AGAINST. A clause is about the pair
    when it carries one of those tokens, when, with the cue/marker tokens removed, it
    asserts nothing else at all (a bare *"with no change"* / *"nothing changed"*
    appendage), or when its subject is ELIDED and it SUBSTITUTES A VALUE
    (:func:`_subject_elided`, :func:`_states_a_value`, ``statement_carries``).

    ⛔ THE DIRECTION OF THIS TEST IS THE FIX, not a tolerance: before it, a cue ANYWHERE
    in the sentence counted, so a continuity clause about another subject or another
    attribute refused a real change (#15645 (ii)/(iii) — pairs that superseded correctly
    before #15630).

    ⛔ AND THE ELIDED ARM IS THE OTHER DIRECTION OF THE SAME RULE (#15645 review P1), not
    a tolerance either: *"Support is 24 hours."* / *"Support is 24 hours. Now **it** is
    48."* states a REAL replacement in a clause that shares none of the pair's vocabulary,
    and refusing it left the earlier claim's interval open with the stale value current.
    ⛔ BUT IT IS TWO CONDITIONS, not one (review cycle 2, measured): the clause must stand on
    an ANAPHOR **and** substitute a VALUE. An anaphor on its own is reference, and accepting
    it alone re-opens CLASS (i): eight of the additive/novel-token rows in
    ``test_the_ELIDED_continuation_INHERITS_the_topic`` supersede (*"… Now **it** also
    covers Slack."* closes the earlier claim's interval over an ADDITION). Classes (ii)/(iii)
    are NOT protected here — they are protected by the elided arm never being passed to
    :func:`_continuity_cues_in`, so an elided clause cannot contribute a CUE at all.

    ⚠️ An EMPTY ``anchor`` falls back to the whole clause. A pair with no shared
    vocabulary has no shared answer to scope against, so refusing to see a marker there
    would lose real changes for no gained precision; the limit is stated rather than
    silently applied.
    """
    if not anchor:
        return True
    if set(clause) & anchor:
        return True
    rest = ({t for t in clause if t not in _STOPWORDS}
            - set(ignore) - anchor - ANSWER_FILLER)
    if not rest:
        return True
    if not (statement_carries and _subject_elided(clause, ignore=ignore)):
        return False
    return len(rest) == 1 and _states_a_value(next(iter(rest)))


def _states_a_value(token: str) -> bool:
    """Whether a LONE novel token is a VALUE the pair could have answered with.

    The second condition of the elided arm of :func:`_clause_carries`: an elided clause
    carries as a change only when, with its cue/marker tokens removed, it says exactly ONE
    thing more than the pair's answer and that thing is a value.

    ⛔ A NUMERAL — ``str(token).isdigit()``, and ⛔ NOT "a token containing a digit"
    (review cycle 2, measured): the looser test accepted ``q3`` / ``3rd`` / ``2x`` / ``eu27``,
    so *"…for all tiers. Now it is Q3."* superseded a claim about hours.

    ⛔ AND A FOUR-DIGIT DATE IS NOT A DURATION (review cycle 4, MEASURED — a two-line
    corpus produced it, so an earlier cut of this docstring was wrong to call it unfalsified):
    *"Support is 24 hours."* / *"… Now it is 2025."* superseded the earlier claim on the year
    alone, closing its interval with no value stated. 1900-2199 is where a YEAR is written, so a
    4-digit token in it is read as a date — which also refuses a real count, price or duration in
    that range (*"the auditorium holds 1500 seats. Now it is 2000."*). That recall loss is
    ACCEPTED and stated: a year read as a duration is the fabrication this arm exists to prevent,
    and the refusal direction is the one this read is allowed to lose.
    The two bounds are stated rather than hidden: a NON-numeric substitution (*"Support is
    standard. Now **it** is premium."*) is still not read as a change, because one novel WORD
    cannot be told from a comment (*"Now **it** is nice."*) without the lexicon this module
    does not have. Both are recall losses in the refusal direction, which is the direction
    this read is allowed to lose.
    """
    text = str(token)
    if not text.isdigit():
        return False
    return not (len(text) == 4 and 1900 <= int(text) <= 2199)


def _cue_clause_states_another_value(text: object, *, claims: _CueClaims,
                                     earlier: frozenset[str]) -> set[str]:
    """The numerals a CONTINUITY cue's own clause states that the EARLIER claim does not.

    ⛔ RECORD-ONLY: this does NOT decide anything (see :func:`_triage_one`). It exists so the
    refusal's evidence sentence can NAME a competing value instead of implying that the pair
    agreed, and it is read for that sentence and nothing else.

    ``claims`` is :func:`_continuity_cues_in`'s per-clause map, so only the clauses a cue
    actually matched in are read — a value anywhere else in the statement is a different
    clause's business.

    ``earlier`` is the EARLIER STATEMENT'S OWN content tokens (``a_tokens``), NOT its
    ``answer`` set. ⛔ THE ANSWER IS SCOPE-RELATIVE, not pair-relative: ``tokens -
    subject_vocab - ANSWER_FILLER``, where ``subject_vocab`` is the intersection over EVERY
    row in the question scope. A numeral therefore leaves ``answer_a`` only when EVERY row
    shares it — with two rows that means `b` repeats it, with three or more it needs all of
    them. Measured, all on *"Support is 24 hours for all tiers."*:

        scope {that statement, "Support is unchanged at 48 hours."}
            answer_a = {'24', 'all', 'tiers'}        (nothing shared, so 24 stays)
        scope {that statement, "Support is unchanged at 24 hours."}
            answer_a = {'all', 'tiers'}              (b repeats 24, so it is subtracted)
        scope {that statement, "Support is unchanged at 24 hours.",
               "Support is 24 hours for everyone."}
            answer_a = {'all', 'tiers'}              (all three share 24)

    ⛔ AND THAT IS THE DIRECTION THAT MATTERS HERE: an ``answer_a`` reference DROPS a numeral
    the earlier statement does state, and this read would then NAME it as another value — a
    false claim in the record, which is the one thing this function must not produce.
    ``a_tokens`` is the statement's own tokens whatever the rest of the scope happens to
    share, and the restatement twin is what pins the difference.

    ⛔ AND THE CLAIM IT SUPPORTS IS SPELLING-LEVEL, WHICH THE EVIDENCE SENTENCE SAYS: this
    compares TOKENS. *"Support is twenty-four hours."* / *"…unchanged at 24 hours."* and
    *"The plan is 1,500 hours."* / *"…unchanged at 1500 hours."* state the SAME value and still
    put their numeral in the list, because a word numeral is not the token `24` and
    `_tokenise("1,500")` is `["500"]` — the standalone `1` is below :data:`_TOKEN_RE`'s
    two-character minimum, so the earlier statement carries `500`, not `1500` (measured; both
    pairs are the reason the sentence says "the earlier claim's TOKENS do not carry" rather
    than "a value the earlier claim does not state"). For the same reason the caller reads this ONLY to choose a sentence, never to
    decide.

    ⛔ WHAT THIS WAS ORIGINALLY FOR, AND WHY IT NO LONGER RELEASES THE REFUSAL (review of
    57565a6d1f and three review cycles of the fix, ALL MEASURED). The finding was that
    *"Support is 24 hours for all tiers."* / *"Support is unchanged at 48 hours."* is refused
    as *"about this pair, so nothing was replaced"*, so two DIFFERENT durations for one
    attribute are recorded as agreement; same shape with *"The policy is 30 days."* /
    *"The policy has not changed from 60 days."* (⛔ and `origin/main` REFUSES both of those
    too — that is the defect, not a difference from it; only the PRE-#15630 base reached the
    rung). The obvious repair — let the pair through to the band and the rung when the cue's
    clause states another value — was implemented, then measured, then WITHDRAWN: every
    spelling-level test of "another value" released a RESTATEMENT, and a released continuity
    pair reaches a `contradiction`-answering rung and the NAND path, which this module records
    as strictly worse than the refusal. The three shapes that broke it, each reproducing as a
    WRITTEN NAND where `origin/main` refuses and writes nothing:

        *"…unchanged at 24 hours in 48 markets."*   — a restatement plus a COUNT (the
            numeral-repeat test did not catch it: no numeral is repeated)
        *"…unchanged in 48 markets."*               — the same, value elided
        *"…unchanged for all 48 tiers."*            — the count's head noun is a token `a`
            carries, so unit ADJACENCY could not tell it from a duration
        and the value-identity ones, which are worse because the two statements AGREE:
        *"Support is twenty-four hours."* / *"…unchanged at 24 hours."* (word numeral),
        *"The plan is 1,500 hours."* / *"…unchanged at 1500 hours."* (digit grouping).

    ⛔ SO THE REFUSAL STAYS DECISIVE — it is the fail-closed side of an asymmetric pair: a
    refusal costs a missed conflict (recall, in the direction this module says it may lose),
    while a release can fabricate a constraint between two claims that agree. What the fix
    delivers instead is that the RECORD tells the truth WHERE IT CAN: the evidence names the
    numeral when the earlier statement's tokens do not already carry it AND the pair shares
    answer vocabulary to scope the cue to — so a NAND-audit reader is not told the pair agreed.

    ⛔ AND THAT IS NOT UNCONDITIONAL — the sentence this docstring used to state without a
    qualifier was over-broad, and the evidence falls back to *"about this pair, so nothing was
    replaced"* (review of 01f6557924, P2, MEASURED). TWO of the reasons are (i) and (ii)
    below; a third is that no numeral SURVIVES this read — the sharp edge stated at the END of
    this docstring is one instance (a ONE-DIGIT value is not a token at all), and
    :func:`_states_a_value` is the other (*"…unchanged at 24 hours in 2000 markets."*): there the
    token DOES arrive and is rejected as a year, which that function already accepts as a recall
    loss above.

    (i) the competing numeral ``a`` states ELSEWHERE in the earlier statement. ``earlier`` is
    the WHOLE earlier statement's content tokens (``a_tokens``, what :func:`_triage_one`
    passes), not the earlier VALUE for the same attribute, so a numeral any clause of ``a``
    carries is not named — the agreement reading this function exists to avoid, over two
    statements that disagree:

        a="Support is 24 hours; we serve 48 markets."  b="Support is unchanged at 48 hours."
        a="Support is 24 hours, priced at 48 EUR."     b="Support is unchanged at 48 hours."
            -> "about this pair, so nothing was replaced" (the 24-vs-48 hours conflict)

    That one is #15672's ATTRIBUTE-ALIGNMENT item ("the reference set is the whole earlier
    STATEMENT"), not repaired here because doing so is the value comparison named below, not
    a token test.

    (ii) the numeral sits in a clause of ``b`` that the CUE did not match in — ``claims`` is
    :func:`_continuity_cues_in`'s per-clause map, so ``a="Support is 24 hours."`` /
    ``b="Support is unchanged. The limit is 48 hours."`` also falls back even though no
    clause of ``a`` carries ``48``. That one is the deliberate PER-CLAUSE read the paragraph
    above defends (a value anywhere else in the statement is a different clause's business),
    not a residual: the refusal is decisive there for the same reason it is everywhere.

    Reconciling the two values needs a VALUE comparison this module does not have (word
    numerals, digit grouping, attribute alignment); it is filed as its own issue rather than
    approximated here.

    ⚠️ AND THE READ HAS A SHARP EDGE THAT IS STATED RATHER THAN HIDDEN: :data:`_TOKEN_RE`
    wants TWO characters, so a ONE-DIGIT value is not a token at all (`_tokenise("3") == []`,
    `_tokenise("8 hours") == ["hours"]`). *"The battery lasts 8 hours."* / *"…is unchanged at
    4 hours."* therefore emits the plain *"so nothing was replaced"* sentence — the record
    defect this function exists to reduce, still live for every single-digit value, and no
    test can see the number. A DECIMAL is split the same way (`99.95` → `['99','95']`), so a
    fragment can be named. Both are consequences of the shared tokeniser (which every cue
    reader depends on, so it is not widened here); #15672 carries them with the rest of the
    value comparison.
    """
    clauses = _clauses(text)
    return {token
            for index in claims
            for token in clauses[index]
            if _states_a_value(token) and token not in earlier}


def _subject_elided(clause: Sequence[str], *, ignore: Iterable[str] = ()) -> bool:
    """Whether the clause stands on an ANAPHOR where a subject belongs.

    ``ignore`` is the clause's own cue/marker tokens, and a LEADING run of them is
    skipped before the head is read — the elided clause the class is measured on leads
    with its marker (*"**Now** it is 48"*). Nothing else is skipped: a token in the
    middle of a clause is not a position where the subject would be.

    ⛔ This is REFERENCE, not evidence, and it is only half of the elided arm: see
    :func:`_states_a_value` for the other half.
    """
    ignored = set(ignore)
    index = 0
    while index < len(clause) and str(clause[index]) in ignored:
        index += 1
    return index < len(clause) and str(clause[index]) in _ANAPHORS


def _statement_carries(clauses: Sequence[Sequence[str]], *,
                       anchor: frozenset[str]) -> bool:
    """Whether ANY clause of the statement is about the pair ON ITS OWN EVIDENCE.

    ⛔ It must be the STATEMENT's, not the clause's: an ELIDED clause inherits the topic
    of the statement it continues, so the antecedent is another clause. ⛔ And the read
    deliberately passes NO ``statement_carries`` of its own — a statement whose clauses
    are ALL elided has no topic to inherit, so two anaphors cannot vouch for each other
    (unless the pair shares NO vocabulary at all, where :func:`_clause_carries`' empty-anchor
    fallback admits every clause and this gate does no work).
    """
    return any(_clause_carries(clause, anchor=anchor) for clause in clauses)


#: :data:`CHANGE_MARKERS` split ONCE by shape — a one-token marker is a set-membership
#: test, a phrase is an adjacency scan (:func:`_change_markers_in`).
_ONE_TOKEN_MARKERS: frozenset[str] = frozenset(
    marker for marker in CHANGE_MARKERS if " " not in marker)
_MULTI_WORD_MARKERS: tuple[str, ...] = tuple(
    marker for marker in CHANGE_MARKERS if " " in marker)


def _phrase_positions(clause: Sequence[str], parts: Sequence[str]) -> list[int]:
    """Every index at which ``parts`` occurs as CONSECUTIVE tokens in ``clause``."""
    wanted = [str(p) for p in parts]
    width = len(wanted)
    if not width or width > len(clause):
        return []
    return [i for i in range(len(clause) - width + 1)
            if [str(t) for t in clause[i:i + width]] == wanted]


def _change_markers_in(text: object, *,
                       anchor: frozenset[str]) -> tuple[frozenset[str], _CueClaims]:
    """The :data:`CHANGE_MARKERS` present in ``text`` AND ATTACHED TO THIS PAIR.

    Returns ``(markers, claims)``. ``claims`` maps the CLAUSE INDEX a marker matched in to
    every token that marker is spelled with. It is per CLAUSE, not a statement-wide union,
    because the state leg subtracts it from the negation cues (:func:`_unclaimed_denials`):
    the ``no`` of ``no longer`` is part of the CHANGE that clause asserts (#15645 class
    (vii)), and subtracting that token from the WHOLE statement let one clause's cue
    consume a denial that belongs to another clause (review P2).

    ⛔ THE MARKER MUST BE ATTACHED TO THE PART OF THE ANSWER THAT CHANGED (#15645 class
    (i)). *"…is 24 hours for all tiers"* / *"…is 24 hours for all tiers and now everyone
    is happy"* carries ``now`` in a clause that says nothing about the pair, and the pair
    superseded on that token alone. A marker is read only from a clause that carries the
    pair's shared-answer vocabulary (:func:`_clause_carries`), so ``now`` scoping over an
    ADDITION is not a change argument — ⚠️ UNLESS the addition names one of the pair's
    anchor tokens: *"Support is 24 hours."* / *"Support **now** covers the EU."* supersedes,
    because the clause carries ``support`` and the anchor branch of :func:`_clause_carries`
    answers before any value test (measured on the PRE-FIX tree too — it is that branch's
    limit, not this read's; the value discipline :func:`_states_a_value` applies exists on the
    elided arm only). Filed as `#15663`, because closing it moves the plain clause read.

    ⛔ AND A SUBJECT-ELIDED clause that SUBSTITUTES A VALUE does carry it (review P1) — the
    residual this docstring used to name. *"Support is 24 hours."* / *"…Now **it** is 48."*
    is a real replacement, and the elided clause is read as one (:func:`_subject_elided`
    plus :func:`_states_a_value`, gated on another clause of the statement carrying), so the
    verdict no longer depends on whether the number happens to survive :data:`_TOKEN_RE`.
    ⚠️ What is still NOT covered: an elided clause whose novel value is not a numeral; a
    lone bare numeral that is not a value for the pair's attribute (a year, a section number)
    — a year and a duration are one token shape to a reader with no unit model; and an
    anaphor in a statement whose other clauses say nothing about the pair either — there is
    then no topic to inherit. The read is vocabulary and value, not reference.
    """
    found: set[str] = set()
    claims: _CueClaims = {}
    clauses = _clauses(text)
    # ⛔ READ ONCE per statement: the elided arm needs "another clause carries", which is
    # a property of the statement and not of the clause being asked about.
    inherits = _statement_carries(clauses, anchor=anchor)
    # ⛔ ONE-TOKEN and MULTI-WORD markers are matched differently on purpose: a one-token
    # marker is a set-membership test per token, and only the phrases need an adjacency
    # scan (measured: 19 markers × clauses of `_phrase_positions` was most of this
    # reader's cost).
    for index, clause in enumerate(clauses):
        here = [marker for marker in _MULTI_WORD_MARKERS
                if _phrase_positions(clause, marker.split())]
        here += [token for token in clause if token in _ONE_TOKEN_MARKERS]
        if not here:
            continue
        marker_tokens = {t for marker in here for t in marker.split()}
        # ⛔ A MARKER MUST NOT PAY FOR ITS OWN CLAUSE'S SCOPE TEST (review cycle 5,
        # MEASURED). `anchor` is derived from the answers, so a marker word the EARLIER
        # statement also used (*"it is **now** 8 hours"*) lands in it — and then the
        # anchor-intersection branch below accepts any clause spelled with that word, before
        # the elided/value conditions are consulted: measured,
        #   a="…no longer 24 hours… it is now 8 hours" /
        #   b="…for all tiers. Now it also covers Slack."
        # superseded (base: held) — class (i) again, one `a` over. `rest` already removes
        # `ignore`, so the *"asserts nothing else"* and elided arms are untouched BY `rest`.
        # ⛔ AND `inherits` DOES SEE THE UNREDUCED ANCHOR — AND WHETHER THAT MOVES A DECISION
        # IS MEASURED ON A PACK, NOT ASSUMED (review of 57565a6d1f, P2; then the note this
        # paragraph used to carry, which called the residual NARROW and priced closing it as a
        # statement-wide pre-pass; then an over-correction that called it inert outright).
        # The elided arm ALSO requires `statement_carries`, and that is read ONCE per statement
        # with the UNREDUCED `anchor` (above the loop), so in principle a continuing clause
        # whose only anchor overlap is a marker's own spelling still sets `inherits`.
        # ⛔ MEASURED ON `evals/claim-relations/cases.json`: computing `inherits` with
        # `anchor - CHANGE_MARKERS tokens` leaves all 83 rows unchanged (78 correct either
        # way, 0 rows differing; independently reproduced). ⛔ BUT NOT INERT IN GENERAL, and
        # the structural argument the "inert" note gave does not hold:
        #   a="Battery lasts 24 hours yet now cheap." /
        #   b="Warranty is 48 months yet now it is 60."
        # is supersedes with the unreduced anchor and held with the reduced one, because
        # `inherits` was set by the marker's OWN spelling (`now`) in the clause being read.
        # The pack count bounds the change ON THAT PACK; it is not "no decision moves".
        # ⛔ The gate mostly does not need the elided arm, and THAT reason is structural but
        # narrower than "every anchor token lives in SOME clause": `anchor` is a subset of
        # `b`'s tokens, and every such token that survives `_CLAUSE_SPLIT_RE` lives in some
        # clause — the six connectives that regex consumes but `_STOPWORDS` does not drop
        # (`while`, `whereas`, `although`, `though`, `yet`, `plus`) are content tokens that
        # live in NO clause, so a pair whose whole shared vocabulary is one of them has
        # `_statement_carries` FALSE (measured: `anchor=['yet']` with clause tokens
        # `[['warranty','is','48','months'], ['sealed']]` → no clause carries → `inherits`
        # False). So the admissions in the shape above have a THIRD source beside the two the
        # old note enumerated (a genuinely non-marker anchor token in another clause, and the
        # empty-anchor fallback named below): the marker's own spelling in the clause being
        # read — which is the one the reduction moves. `_statement_carries` is also NOT the
        # "another clause" read its own docstring describes, because `_clause_carries`'
        # empty-anchor and anchor-intersection branches answer before `statement_carries` is
        # consulted. ⚠️ That gap between
        # `_statement_carries`' docstring and what it measures is OPEN and untracked; the
        # marker SCOPE work is #15663, which is where it belongs. ⚠️ Stated cost: a clause whose ONLY
        # anchor overlap was its own marker/negation tokens no longer carries, so six
        # `a="…is no different"` / `b="…It is no longer 24 hours"` pairs stop superseding.
        # ⚠️ Stated EXCEPTION: when the marker IS the pair's entire shared vocabulary the reduced
        # anchor is EMPTY and `if not anchor: return True` re-admits every clause — measured on
        # BOTH trees, `("It is now available.", "It is now unavailable. Now it also covers
        # Slack.")` supersedes. That is the empty-anchor fallback's limit rather than a hole this
        # subtraction opened, and where the pair's whole shared vocabulary is one connective the
        # two readings are one token shape.
        if not _clause_carries(clause, anchor=anchor - marker_tokens,
                               ignore=marker_tokens, statement_carries=inherits):
            continue
        # `set(here)`, not `found.update(here)`: the residue census counts ordinary-word
        # `.update(` receivers as untyped (`tools/sdk_privatise.py`'s ratchet, which passes when
        # the count falls and reds when it rises). ⛔ The `set()` is LOAD-BEARING —
        # `set.__ior__` accepts only a set, so `found |= here` raises `TypeError` on a list and
        # `extractor_v2`'s capture-path `except Exception` would swallow it, leaving this whole
        # cue layer inert. Beside it, the per-clause CLAIMS this lane added (§P2): the tokens a
        # match is spelled with are recorded against the CLAUSE INDEX so the negation bar can
        # subtract them only where they were asserted.
        found |= set(here)
        claims[index] = frozenset(marker_tokens)
    return frozenset(found), claims


def _continuity_candidates(clause: Sequence[str]) -> list[tuple[str, set[str]]]:
    """``(cue, the tokens it is spelled with)`` for every continuity cue in ONE clause.

    Three arms, and each exists to close a measured class rather than to widen a list:

    * the DECLARED members (:data:`CONTINUITY_CUES`), multi-word ones as consecutive
      tokens;
    * the INFLECTION arm (:data:`CONTINUITY_STEMS` × :data:`_INFLECTION_SUFFIXES`) —
      class (iv), the reported defect one inflection away;
    * the NEGATED-CHANGE arm (:data:`NEGATED_CHANGE_WORDS`) — class (v): *"has not
      changed"*, *"is no different"*, *"no change"*. The negation is CONSUMED by the
      cue, exactly as :data:`CUE_PARTNERS` consumes ``longer``, so the pair's own
      ``not`` is not later read as a denial of the continuity it states.

    ⛔ The VERB-POSITION test (:data:`_COPULA_AUX` / :data:`_DETERMINERS`) is what stops
    a homonym firing: *"the distillery's still now runs 500 litres an hour"* is a NOUN,
    and it refused a real change (#15645 class (iii)). A noun blacklist is the other way
    round and would never be finished.
    """
    out: list[tuple[str, set[str]]] = []
    # ⛔ The MULTI-WORD arm is tested ONCE per clause, not once per token: run inside the
    # token loop it re-scans the clause for every token (measured 12× on a 12-token
    # clause), which is the whole cost of this reader.
    singles: set[str] = set()
    for cue in CONTINUITY_CUES:
        parts = cue.split()
        if len(parts) == 1:
            singles.add(cue)
        elif _phrase_positions(clause, parts):
            out.append((cue, set(parts)))
    for index, token in enumerate(clause):
        previous = clause[index - 1] if index else None
        if token in singles:
            if token == "still":
                if previous in _COPULA_AUX:
                    out.append((token, {token}))
            elif previous not in _DETERMINERS:
                out.append((token, {token}))
        # The INFLECTION arm applies only where the surface form is not already
        # declared — the declared members are their own cues and reporting both would
        # count one word twice.
        if token in CONTINUITY_CUES or previous in _DETERMINERS:
            continue
        for stem in CONTINUITY_STEMS:
            if any(token == stem + suffix for suffix in _INFLECTION_SUFFIXES):
                out.append((stem, {token}))
                break
    for index, token in enumerate(clause):
        if token not in NEGATION_CUES or index + 1 >= len(clause):
            continue
        following = clause[index + 1]
        if following in NEGATED_CHANGE_WORDS:
            out.append((f"{token} {following}", {token, following}))
    return out


def _continuity_cues_in(text: object, *,
                        anchor: frozenset[str] = frozenset(),
                        ) -> tuple[frozenset[str], _CueClaims]:
    """The continuity cues in ``text`` that are ABOUT THIS PAIR, and the tokens they use.

    Returns ``(cues, claims)`` — ``claims`` maps the CLAUSE INDEX a cue matched in to the
    tokens that cue is spelled with, the same per-clause shape as
    :func:`_change_markers_in` and for the same reason: a statement-wide union let one
    clause's cue take a negation token that belongs to a denial in ANOTHER clause (review
    P2). Same style as :func:`_refutation_cues_in`, and here for the same reason: a cue is
    read off the token SEQUENCE, not a set, because a multi-word cue is ONE cue made of
    ADJACENT tokens (``nothing changed``, ``as before``).

    ⛔ A CUE IS READ AGAINST THE ANSWER THE PAIR SHARES (#15645, and the fix for the two
    REGRESSIONS (ii)/(iii)). The read is clause-scoped (:func:`_clause_carries`), so a
    continuity assertion about ANOTHER SUBJECT or ANOTHER ATTRIBUTE of the same subject is
    not seen: *"the battery is now sealed, and the housing is still aluminium"* supersedes,
    as it did before #15630 introduced the guard. ⚠️ A cue read over the whole sentence
    refused those pairs, and the cost was not free: the earlier claim's interval stays open
    with the stale value current.

    ⚠️ THAT SCOPE IS VOCABULARY, NOT REFERENCE — named residual, not fixed here.
    :func:`_clause_carries` admits a clause if it carries ANY of the pair's shared-answer
    tokens, so an other-attribute clause that REPEATS one of them is still read as evidence:

        "Support is 24 hours." / "Support is now 4 hours and Support pricing stays at $10."
            -> the cue `stays` IS read (the second clause repeats `Support`)
        "Support is 24 hours." / "Support is now 4 hours and the price stays at $10."
            -> no cue (the second clause shares no answer token)

    so the exclusion holds when the other-attribute clause OMITS the pair's vocabulary, and
    does not hold when it repeats it. Measured against `origin/main`'s module over a 33-pair
    sweep this is not a regression — 0 pairs are refused that the old code superseded — it
    is a recall loss in the refusal direction, and it is stated here rather than implied by
    the paragraph above.

    ⚠️ Residual, still true of the MATCHER: a cue can be a HOMONYM (class (iii)). The
    verb-position test covers ``still`` after anything but a copula/auxiliary and the verb
    cues after a determiner, which are the shapes the issue measured; a homonym that
    survives both that and the clause scope is not covered here.

    ⛔ THE ELIDED ARM IS NOT PASSED HERE (review cycle 3, measured). It is a recall device for
    the CHANGE MARKER — "…for all tiers" / "…Now **it** is 48" — and feeding it to the cue
    read over-reads in the direction that costs a TRUE replacement: in *"Support is now 48
    hours. **It is still 48.**"* the ``still`` scopes over the NEW value, not over the pair's
    old answer, yet an elided clause carrying it refuses the pair and records "nothing was
    replaced". Measured: that pair and ``It remains 48`` / ``It is unchanged at 48`` / ``It is
    still 400`` supersede on `#15630`'s head and stopped superseding when the arm was passed
    here. A cue in a bare elided clause is still read the way it always was, through the
    *"asserts nothing else at all"* arm (*"It has not changed."*).
    """
    cues: set[str] = set()
    claims: _CueClaims = {}
    for index, clause in enumerate(_clauses(text)):
        claimed: set[str] = set()
        for cue, spelled in _continuity_candidates(clause):
            if not _clause_carries(clause, anchor=anchor, ignore=spelled):
                continue
            cues.add(cue)
            claimed |= spelled
        if claimed:
            claims[index] = frozenset(claimed)
    return frozenset(cues), claims


def _claims_merged(*maps: _CueClaims) -> _CueClaims:
    """Union several ``{clause index: tokens}`` maps that share ONE clause list.

    The two cue readers tokenise the same text, so their clause indices mean the same
    clause; merging is a union per index, never a re-index.
    """
    merged: _CueClaims = {}
    for claims in maps:
        for index, tokens in claims.items():
            merged[index] = merged.get(index, frozenset()) | tokens
    return merged


def _unclaimed_denials(text: object, *, claims: _CueClaims) -> frozenset[str]:
    """The negation cues in ``text`` that NO cue in the SAME CLAUSE has consumed.

    ⛔ PER CLAUSE, not per statement (#15645 review P2). A cue is a STRING, and the two
    kinds of evidence that take their own tokens back — a :data:`CHANGE_MARKERS` phrase
    (:func:`_change_markers_in`) and a continuity cue (:func:`_continuity_cues_in`) — are
    matched in ONE clause. Subtracting their tokens from the statement's whole cue set let
    a continuity assertion in one clause swallow an unrelated denial in another: measured
    on *"The support target has not changed, and it is **not** 24 hours for enterprise"*,
    where the second clause's denial vanished and the pair was refused as "nothing was
    replaced" — a reason the record did not earn.

    ``claims`` is ``{clause index: tokens that clause's marker/continuity match is spelled
    with}``, from the two readers above. Both key by the same clause list (they tokenise
    the same text), so the caller merges them by index (:func:`_claims_merged`) — and it
    passes it for BOTH sides, because a cue owns its tokens wherever it is stated: the
    EARLIER statement's ``no different`` is a continuity assertion there, not a denial of
    the later one (review cycle 2, measured — with `a`'s claims withheld, `a`'s own cue
    tokens read as denials and blocked the state leg on pairs that superseded before this
    change).

    ⚠️ What this does NOT decide: which clause a cue token came from. Two ``not``s in two
    clauses are one string, so the read is "this token is unclaimed SOMEWHERE". A denial
    that no cue in its own clause owns is a denial even when another clause's cue happens to
    be spelled with the same token — which is why `a`'s bare ``There is no support target of
    24 hours`` still blocks a state leg, and should.

    ⛔ A STATEMENT-WIDE CLAIM FOR MATCHED MARKERS WAS TRIED AND REJECTED, measured (a review
    of this branch found it, and the row is recorded here so the next lane does not re-try
    it). Claiming a matched marker's tokens in EVERY clause does fix *"Support is no longer
    24 hours. There is no other tier."* — a true replacement the per-clause rule refuses.
    But a marker can be MIS-SCOPED over another attribute (#15663, open): in *"Support is no
    longer free. There is no 24 hour tier."* the marker matches because the clause carries
    the shared SUBJECT, and the statement-wide claim then swallows the second clause's real
    denial, so the pair SUPERSEDES — a replacement asserted on a statement that denies it,
    against a pair `origin/main` and this branch both refuse. Token-level accounting cannot
    tell the ``no`` of ``no longer free`` from the ``no`` of ``no 24 hour tier``, and a false
    supersession closes the earlier claim's interval, so the per-clause rule stays.

    ⛔ AND THE COST OF KEEPING IT IS STATED HONESTLY, because it is not "a refusal": for the
    marker-spread row the cost is ``held`` with NO model, and on the model rungs — the only
    shape a capture arms — ``contradiction`` with a NAND **WRITTEN** between a claim and its
    own replacement. ⛔ THAT ROW IS NOT #15663's, and a marker-scope fix cannot change it:
    dropping the marker match leaves the other clause's denial standing. Its root is that the
    denial bar has NO ANCHOR SCOPE at all — :func:`_unclaimed_denials` reads the clauses and
    the refutation cues and never :func:`_clause_carries`, so a denial in a clause sharing
    none of the pair's vocabulary still blocks the state leg. Filed as #15665 and left to its
    OWNER; the mis-scoped-marker row is #15663's. Neither is settled by widening this claim.
    """
    out: set[str] = set()
    for index, clause in enumerate(_clauses(text)):
        consumed = claims.get(index, frozenset())
        out |= {t for t in _refutation_cues_in(clause) if t not in consumed}
    return frozenset(out)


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


# ── attribution: the TYPE a claim carries, and the verdict rule (#15646) ───


@dataclass(frozen=True)
class ClaimType:
    """What ONE statement is ABOUT — the typing the verdict rule reads (#15646).

    ``source`` is the identity the claim is about when the statement REPORTS a source's
    content (``alice``, ``the 2024 lease``), and ``None`` when the statement asserts
    directly. A report's ``core`` is therefore the reported content, not the statement,
    which is what makes it comparable only with another claim about THAT source.

    ``raw_core`` / ``raw_prev`` are the SAME content tokens in their original spelling,
    plus the raw token IN FRONT of each one. They exist for one question only: is a
    substituted token a typed VALUE (:func:`_value_kind` — a quantity, a proper noun, a
    resolved identity), and is it a LOCATIVE complement (:func:`_slot_swap`)? Both need
    the spelling and the preposition, and ``core`` drops both by construction.
    """

    hedged: bool
    source: str | None
    source_class: str
    core: tuple[str, ...]
    raw_core: tuple[str, ...] = ()
    raw_prev: tuple[str, ...] = ()
    #: An ANONYMOUS report — one that reports reported content without identifying a source,
    #: so it cannot be contradicted by the world, and with no identity it cannot be compared
    #: with another report either. FOUR causes set it: a PASSIVE with no stated source
    #: (*"the office is said to be in Lisbon"*), a source phrase LONGER than
    #: :data:`_SOURCE_MAX_TOKENS`, which is not typed at all rather than compared from a
    #: truncated identity (#15652 review 12), an UNSTATED subject — a pronoun, or a reporting
    #: participle that heads a clause of its own, so no identity is stated — and a candidate
    #: identity that SPANS
    #: a reporting predicate on the FORWARD frame (#15652 review 19/21).
    anonymous: bool = False
    #: Which arm produced :attr:`anonymous` — :data:`_CAUSE_PASSIVE`, :data:`_CAUSE_TOO_LONG`,
    #: :data:`_CAUSE_UNSTATED` or :data:`_CAUSE_SPANS_VERB` — so the verdict's evidence can
    #: name it (#15652 review 16). Empty on a typed source.
    anonymous_cause: str = ""

    def as_record(self) -> dict:
        return {"hedged": self.hedged, "source": self.source,
                "source_class": self.source_class, "anonymous": self.anonymous,
                "anonymous_cause": self.anonymous_cause,
                "core": list(self.core)}


#: The word pattern attribution reads, CASE-PRESERVING. It is :data:`_TOKEN_RE` one
#: letter-class wider, so a word index means the same position in both views — which is what
#: lets :func:`_value_kind` ask about the spelling of the very token ``core`` holds the fold
#: of. ⚠️ The two do NOT tokenise identically on a non-ASCII ligature (``notiﬁcation`` is one
#: token to :data:`_TOKEN_RE` after casefolding and two here); no index crosses between
#: them — :func:`claim_type` derives BOTH views from this one match list.
_RAW_WORD_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9'\-]+")

#: ⛔ THE TYPOGRAPHIC APOSTROPHE IS FOLDED AT THE BOUNDARY, NOT ENUMERATED (#15652 review 11,
#: measured): :data:`_RAW_WORD_RE` admits only the ASCII mark, so ``Alice’s report`` (U+2019,
#: what every word processor, CMS and chat model emits) tokenised as ``alice`` plus a dropped
#: ``s`` — the possessor VANISHED, two WITNESSES were typed as two RECORDS, and the leg minted
#: the exact NAND it exists to stop. The fold is one character-for-character mapping, so the
#: ``breaks`` indices :func:`_raw_words` derives stay aligned by construction. The same fold
#: already governs state questions (``tortoise.state_intent``'s ``_TYPOGRAPHIC_FOLD``) and
#: negation (``tortoise.constraint_incompatibility``): typography is one boundary's problem,
#: and this is that boundary for attribution. ⛔ ALL SIX SPELLINGS `state_intent` folds (#15652
#: review 12, measured): U+201A/U+201B/U+FF07 kept writing the same NAND while this table held
#: only three of them. The DASH members of that table are deliberately NOT taken — a dash is a
#: clause separator here (:data:`_CLAUSE_SEPARATORS`), not an apostrophe.
_APOSTROPHE_FOLD = str.maketrans({c: "'" for c in "\u2018\u2019\u201a\u201b\u02bc\uff07"})


def _raw_words(text: object) -> tuple[list[str], list[bool]]:
    """``(words, clause_break_before_each)`` — the one tokenisation attribution reads.

    ``clause_break_before_each[i]`` is true when a clause separator
    (:data:`_CLAUSE_SEPARATORS`) sits in the gap before word ``i``, which is the signal
    :func:`_attribution_frame` uses to refuse a predicate that belongs to a trailing
    clause.
    """
    text = str(text or "").translate(_APOSTROPHE_FOLD)
    matches = list(_RAW_WORD_RE.finditer(text))
    words = [match.group(0) for match in matches]
    breaks: list[bool] = []
    previous_end = 0
    for match in matches:
        gap = text[previous_end:match.start()]
        breaks.append(any(char in gap for char in _CLAUSE_SEPARATORS))
        previous_end = match.end()
    return words, breaks


def _source_before(words: Sequence[str], end: int,
                   breaks: Sequence[bool] = ()) -> str | None:
    """The source PHRASE ending just before ``end`` — bounded, never the whole clause.

    ⛔ The bound is a bounded WINDOW (:data:`_SOURCE_MAX_TOKENS`), not a length cap, so the
    work per statement cannot depend on the statement's length. Prepositions and determiners
    are part of the phrase (see :data:`_SOURCE_STOP`), which is what keeps *"Alice from
    Acme"* distinct from *"Bob from Acme"*; CHANGE MARKERS are skipped and EXCLUDED, because
    *"the 2026 lease now says"* names `the 2026 lease` (review, measured: the marker was
    absorbed into the identity, so one lease's own update read as a second document).
    """
    start = end
    while start > 0 and (end - start) < _SOURCE_MAX_TOKENS:
        token = words[start - 1]
        if token in _SOURCE_STOP and token not in _CHANGE_MARKER_WORDS:
            break
        start -= 1
    # ⛔ A TRUNCATED IDENTITY IS NOT AN IDENTITY (#15652 review 11, measured): the window is
    # bounded, so a source LONGER than it keeps only its TAIL — and the tail is the part two
    # owners share, the head (the owner) being exactly what was cut. *"Alice's extremely
    # detailed quarterly internal finance report"* and Bob's both normalised to *"extremely
    # detailed quarterly internal finance report"*, so two people's accounts were typed as the
    # SAME source contradicting itself: a NAND whose own evidence sentence said "the SAME
    # source".
    #
    # ⛔ "WINDOW FILLED" IS NOT "PHRASE CUT" (#15652 review 12, measured): a source exactly the
    # window's width that merely FOLLOWS a clause boundary is complete, and refusing it lost a
    # correct contradiction between two different records (*"Yesterday, the detailed quarterly
    # internal finance report says …"*). The signal is already computed — :func:`_raw_words`
    # marks a clause separator in the gap before a word — so the phrase is cut only when no
    # boundary precedes the window's own start.
    #
    # ⛔ AND THE BOUNDARY MUST BEGIN A NOUN PHRASE (#15652 review 13, measured): a separator can
    # also sit INSIDE a multi-part document name — *"The north tower, annual detailed quarterly
    # internal finance report"* — and then the window's start is the MIDDLE of the name, not the
    # start of a phrase. Trusting the boundary there re-created review 11's false NAND: north
    # and south tower truncated to the same tail and the leg wrote a NAND asserting the SAME
    # source contradicted itself. A determiner at the window's start is what tells the two
    # apart, because a determiner opens a phrase and a name's continuation rarely does.
    boundary = breaks[start] if start < len(breaks) else False
    begins_phrase = boundary and words[start] in _SOURCE_DETERMINERS
    if start > 0 and not begins_phrase \
            and (words[start - 1] not in _SOURCE_STOP
                 or words[start - 1] in _CHANGE_MARKER_WORDS):
        return None
    return " ".join(word for word in words[start:end]
                    if word not in _CHANGE_MARKER_WORDS)


#: The auxiliaries that may sit BETWEEN a source and its reporting predicate. The modal /
#: HAVE / DO forms keep the source (*"Alice has said"*, *"the manager can confirm"*); the
#: BE forms before a non-progressive predicate are the PASSIVE, whose statement names no
#: source at all (see :attr:`ClaimType.anonymous`).
_AUXILIARIES: frozenset[str] = frozenset({
    "has", "have", "had", "do", "does", "did", "will", "would", "shall",
    "can", "could", "may", "might", "must", "should",
}) | frozenset({"is", "are", "was", "were", "am", "been", "being"})
_BE_FORMS: frozenset[str] = frozenset({"is", "are", "was", "were", "am", "been", "being"})

#: How many tokens a source phrase may span, backwards or forwards. Bounded on purpose: the
#: source scan runs inside the capture path, and an unbounded forward run made ``claim_type``
#: super-cubic on a long statement via :func:`_source_class` (review, measured: 13.8 s for a
#: 3.6 KB content field). Nothing real needs a longer identity than this.
_SOURCE_MAX_TOKENS = 6

#: Every preposition the leg knows, used to decide whether a SENTENCE-INITIAL reporting
#: participle heads a clause of its own (*"recorded **by** Alice"*, *"recorded **in** March"*)
#: or modifies the noun that follows it (*"recorded minutes"*).
_PREPOSITIONS: frozenset[str] = frozenset({
    "about", "above", "across", "after", "against", "along", "alongside", "among", "amid",
    "around", "as", "at", "atop", "before", "behind", "below", "beneath", "beside", "between",
    "beyond", "by", "circa", "concerning", "despite", "down", "during", "except", "for",
    "from", "given", "in", "including", "inside", "into", "like", "near", "notwithstanding",
    "of", "off", "on", "onto", "out", "outside", "over", "past", "per", "regarding", "since",
    "than", "through", "throughout", "to", "toward", "towards", "under", "until", "up",
    "upon", "versus", "via", "with", "within", "without",
})

#: WHICH arm produced the ANONYMOUS report — carried so the neutral's evidence names the cause
#: that actually fired instead of listing both (#15652 review 16). Four arms reach it: a PASSIVE
#: with no stated source (:data:`_CAUSE_PASSIVE`), a source phrase LONGER than
#: :data:`_SOURCE_MAX_TOKENS` (whose identity is deliberately not typed rather than compared from
#: a truncation), a statement whose subject is UNSTATED (:data:`_CAUSE_UNSTATED` — a pronoun, or
#: a reporting participle that heads a clause of its own), and a FORWARD identity that spans a
#: reporting predicate (:data:`_CAUSE_SPANS_VERB`).
_CAUSE_PASSIVE = "passive"
_CAUSE_TOO_LONG = "source-too-long"
_CAUSE_UNSTATED = "source-unstated"
_CAUSE_SPANS_VERB = "source-spans-verb"

#: The tokens that OPEN A CLAUSE when they are the FIRST token after a SENTENCE-INITIAL
#: reporting participle — any preposition (the participle then heads a clause of its own:
#: *"recorded **by** Alice"*, *"recorded **in** March"*, *"recorded **per** Alice"*) or an
#: auxiliary — read together with the clause separators. See the empty-phrase arm of
#: :func:`_attribution_frame`.
#:
#: ⛔ ONLY THE FIRST TOKEN, and NOT any preposition in the span: a preposition INSIDE the
#: subject noun phrase is part of what the participle modifies (*"recorded minutes **of the
#: meeting** say …"*, *"recorded statements **from the tenant** say …"*, *"recorded interviews
#: **with staff** say …"*), and treating those as verbal loses a SAME-SOURCE contradiction
#: that main records (#15652 review 24, measured — one source giving one slot two values; note
#: that the `of`/`from`/`with` spellings type as VOICES, so this is the one-source arm, not the
#: two-records arm, and `recorded minutes for the audit` is the one that types `record`).
#:
#: ⚠️ THIS IS NOT THE LANGUAGE'S PREPOSITION SET, and the class it misses is a WRITE, not a
#: curiosity: a preposition the AGENT set deliberately does not carry keeps the
#: identity-absorbing read, so *"Recorded today **regarding** Alice the lease says the rent is
#: 1000."* / *"… concerning Bob … 1200."* types `recorded today regarding alice the lease` /
#: `… bob …` and records a `contradiction` — a NAND between two witnesses — while *"Recorded
#: today regarding Alice the office is in Lisbon."* / *"… concerning Bob … Porto."* answers
#: `None`, which is the rung hole this arm exists to close. Both measured on this tree AND
#: before the arm (`874a93da30`, a commit on `main` predating it — ⛔ NOT today's `origin/main`,
#: which merged an earlier version of this arm as `0916465ecf` and so answers like this head on
#: these spellings), so neither is a regression of this arm; declared in the README's residual
#: 2 and tracked on #15685. Closing them needs a structural read of the participle's own clause,
#: which changes what the typer treats as `core` — the blast radius #15667 was filed for rather
#: than folded in.
#:
#: ⛔ An ADVERB before an agent preposition is NOT in that class: signal (c) reads the agent set
#: (`by`/`through`/`via`/`per`) across the span, so *"recorded verbatim by Alice"* abstains
#: rather than absorbing the clause — pinned by
#: `test_an_adverb_before_the_agent_does_not_write_between_two_witnesses`.
#:
#: ⚠️ The `_AUXILIARIES` half can only fire on a spelling English does not normally produce
#: (*"recorded is …"*), so it is a guard for non-canonical/ASR input rather than for the two
#: shapes above; its only possible effect is a MISS, never a write.
#:
#: ⚠️ AND THIS FIRST TOKEN IS NOT THE WHOLE RULE: on its own it leaves the agent-preposition
#: shapes to the rung, because one interposed word defeats it. *"Recorded today by Alice the
#: office is in Lisbon."* / *"… Bob … Porto."* answers `None` — the same RUNG hole an armed
#: decider can answer with a NAND — and *"Recorded today through Alice the lease says …"* /
#: *"… Bob …"* types two identities (``recorded today through alice the lease`` / ``… bob …``).
#: Both MEASURED on this tree with the first token alone (#15652 review 23/24). See
#: :data:`_AGENT_PREPOSITIONS`.
_CLAUSE_HEADING_TOKENS: frozenset[str] = _PREPOSITIONS | _AUXILIARIES

#: The prepositions that introduce an AGENT often enough to prove a sentence-initial reporting
#: participle heads a clause of its own EVEN WHEN A WORD SITS BETWEEN THEM — *"recorded today
#: **by** Alice"*, *"recorded and filed **by** Alice"*, *"recorded yesterday **through** the
#: clerk"*, *"recorded **via** the agency"*, *"recorded **per** Alice"*.
#:
#: ⛔ WHY THESE FOUR AND NOT THE OTHER ~55 (#15652 review 23-24, measured both ways): the rule
#: has to hold at the same time that *"recorded minutes **of the meeting say …"* is
#: ATTRIBUTIVE. ``of``/``from``/``with``/``for``/``in``/``on``/``after`` cannot join this set —
#: each heads a NOUN's adjunct in the subject-NP spellings review 24 measured (*"statements
#: **from** the tenant"*, *"interviews **with** staff"*, *"minutes **for** the audit"*), so
#: reading them across the span turns a record's own statement back into an unidentified source
#: and loses a SAME-SOURCE contradiction main records. They still govern when they are the FIRST
#: token after the participle (:data:`_CLAUSE_HEADING_TOKENS`), which is where they really do
#: open the clause.
#:
#: ⚠️ THESE FOUR ARE NOT IMMUNE EITHER, and the cost is MEASURED rather than argued away: an
#: agent preposition INSIDE the subject noun phrase is attributive too — *"Recorded minutes **by
#: the auditor** say the rent is 1000."* / *"… 1200."* is one record with two values, and it
#: answers `neutral` once this set is scanned across the span (it typed `recorded minutes by the
#: auditor` before). Same for *"… through the agency"*, *"… via email"*, *"… per the audit"*.
#: That is a declared MISS (eval README residual 6) and the trade is deliberate: with the first
#: token alone, *"recorded today by alice the office is in lisbon"* answers `None` — the RUNG
#: hole an armed decider can answer with a NAND — and *"Recorded today through Alice the lease
#: says …"* / *"… Bob …"* writes. A rung hole can WRITE; this can only miss.
_AGENT_PREPOSITIONS: frozenset[str] = frozenset({
    "by", "through", "via", "per",
})


def _names_a_predicate(tokens: Sequence[str]) -> bool:
    """Does this candidate identity contain a REPORTING PREDICATE?

    ⛔ AN IDENTITY THAT SPANS A VERB IS NOT AN IDENTITY (#15652 review 19, measured):
    *"According to Alice said the lease, the rent is 1000."* typed its source as ``alice
    said`` — the reporting verb carried into the identity — and *"… Bob said the lease …"*
    produced ``bob said``. Two witnesses whose names matched would then compare as ONE
    source and the leg would assert a self-contradiction it invented. A source phrase is a
    NOUN PHRASE, so a predicate inside it means the window ran past the phrase, and the
    report is then an UNIDENTIFIED source rather than a typed one.
    """
    # ⛔ AND A MODIFIER THAT *IS* A PREDICATE HOMONYM IS NOT A SPANNED VERB (#15652 review
    # 21, measured): applying this to the whole candidate refused ``the recorded deed`` and
    # ``the stated terms`` too, turning a genuine two-record conflict into a miss AND vetoing
    # the extraction arm's own NAND on it. A predicate is only a SPANNED VERB when a
    # non-determiner token PRECEDES it inside the candidate — ``alice said the lease`` (the
    # window ran past the phrase) versus ``the recorded deed`` (the participle is the
    # modifier). ⚠️ Residual, stated: a modifier placed BEFORE the participle
    # (``the recently recorded deed``) still abstains — a miss, never a write.
    for index, token in enumerate(tokens):
        if token in REPORT_PREDICATES and any(
                earlier not in _SOURCE_DETERMINERS for earlier in tokens[:index]):
            return True
    return False


def _attribution_frame(words: Sequence[str],
                       breaks: Sequence[bool]) -> tuple[str, int, str] | None:
    """``(source identity, index the reported content starts at, cause)`` — or ``None``.

    ⛔ THE CAUSE IS RETURNED SO THE EVIDENCE CAN NAME THE ARM THAT FIRED (#15652 review 16,
    measured): FOUR different arms produce the ANONYMOUS report — a PASSIVE with no stated
    source (:data:`_CAUSE_PASSIVE`), a source phrase LONGER than the window
    (:data:`_CAUSE_TOO_LONG`), a statement whose subject is UNSTATED (:data:`_CAUSE_UNSTATED`),
    and a forward identity that spans a reporting predicate (:data:`_CAUSE_SPANS_VERB`) — and a
    single message that named them together left an auditor unable to tell which one answered
    (and a test that grepped for `PASSIVE` passed on letter case alone). ``cause`` is `""` when
    a source WAS typed.

    Two frames are read, because English has two: the verb frame (*"the 2024 lease says
    …"*, source PRECEDING the reporting predicate) and the prepositional frame (*"according
    to the 2024 lease, …"*, source following it). A predicate with NO source before it is
    not a frame — *"Says a lot about us."* reports nothing — and the scan continues rather
    than typing the sentence on a verb it could not attribute.
    """
    for i, word in enumerate(words):
        for frame in REPORT_SOURCE_FRAMES:
            width = len(frame)
            if tuple(words[i:i + width]) != frame:
                continue
            start = i + width
            while start < len(words) and words[start] in _SOURCE_DETERMINERS \
                    and words[start] not in _POSSESSIVE_DETERMINERS:
                start += 1
            stop = start
            while stop < len(words) and stop - start < _SOURCE_MAX_TOKENS \
                    and words[stop] not in _SOURCE_FORWARD_STOP:
                stop += 1
            # ⛔ THE FORWARD SCAN IS BOUNDED TOO, AND A CUT IDENTITY IS NOT AN IDENTITY
            # (#15652 review 14, measured): this branch truncated SILENTLY, so
            # *"according to the detailed quarterly internal finance report for January"*
            # typed the source as `… internal finance report for` and compared it. The
            # backward branch's rule applies here unchanged — refuse to the ANONYMOUS frame —
            # so the leg never compares an identity it invented. A clause separator before
            # the token the window stopped on means the phrase was complete.
            if stop - start >= _SOURCE_MAX_TOKENS and stop < len(words) \
                    and words[stop] not in _SOURCE_FORWARD_STOP \
                    and not (breaks[stop] if stop < len(breaks) else False):
                return "", stop, _CAUSE_TOO_LONG
            # ⛔ A SPANNED VERB IS NOT AN IDENTITY — kept on the FORWARD frame only. It is
            # measured there (`according to Alice said the lease` typed the source
            # `alice said`), and it is NOT applied backward: a BACKWARD candidate longer
            # than a bare determiner pair carries the post-modification that IS the source
            # (*"the report, recorded in March says …"*, measured: refusing it turned a
            # record's contradiction into a neutral), while the backward crossing this arm
            # was added for cannot be reached at all — the empty-phrase arm below consumes
            # the statement at the FIRST predicate, so no later one ever scans across it.
            if _names_a_predicate(words[start:stop]):
                return "", stop, _CAUSE_SPANS_VERB
            phrase = " ".join(words[start:stop])
            if phrase:
                return phrase, stop, ""
        if word in REPORT_PREDICATES:
            if breaks[i] if i < len(breaks) else False:
                # A clause separator immediately before the predicate ⇒ it opens another
                # clause ⇒ NOT this statement's frame (see `_CLAUSE_SEPARATORS`).
                continue
            # ⛔ AN AUXILIARY BETWEEN THE SUBJECT AND ITS PREDICATE IS NOT A SOURCE STOP
            # (review, measured): *"Alice has said …"*, *"Alice had said …"*, *"Alice will
            # say …"*, *"the manager can confirm …"* are every one of them reports of a
            # named source, and refusing them let the rung write the NAND this leg exists to
            # stop. A BE-form before a NON-progressive predicate is the PASSIVE — the
            # statement then has no stated source at all, which is `anonymous`.
            subject_end = i
            anonymous = False
            while subject_end > 0 and words[subject_end - 1] in _AUXILIARIES:
                auxiliary = words[subject_end - 1]
                subject_end -= 1
                if auxiliary in _BE_FORMS and not word.endswith("ing"):
                    anonymous = True
                    break
            if anonymous:
                return "", i + 1, _CAUSE_PASSIVE
            phrase = _source_before(words, subject_end, breaks)
            if phrase is None:
                # ⛔ A SOURCE LONGER THAN THE WINDOW IS THE ANONYMOUS FRAME (#15652 review 12,
                # measured): refusing it outright left the pair to the RUNG, and an armed
                # decider then NAND-ed the very two witnesses this leg had declined to type.
                # The anonymous shape is the TESTED one — a report whose source cannot be
                # identified is never contradicted by another claim — so it is reused here
                # rather than leaving a hole behind the rung.
                return "", i + 1, _CAUSE_TOO_LONG
            if not phrase:
                # ⛔ AN UNSTATED SUBJECT IS AN UNIDENTIFIED SOURCE (#15652 review 19, measured):
                # *"He said the lease says the rent is 1000."* / *"She said … 1200."* — the
                # pronoun is in `_SOURCE_STOP`, so the phrase came out EMPTY, the old
                # `if phrase:` guard DROPPED the frame, the scan continued to the SECOND
                # predicate and harvested *"said the lease"* — the earlier verb included —
                # typed it a RECORD and wrote a NAND between two witnesses whose own evidence
                # said "the SAME source". The empty phrase is the ANONYMOUS report (the answer
                # the cut and over-long arms give), so the pair is never handed to a rung that
                # an armed decider can answer with a write.
                # ⛔ A SENTENCE-INITIAL PARTICIPLE MAY BE ATTRIBUTIVE *OR* A REDUCED PASSIVE,
                # and only the ATTRIBUTIVE one may be skipped (#15652 review 22-23, measured):
                # *"Recorded minutes say …"* opens a record's statement (the participle
                # modifies the noun), so consuming it as an unattributable frame turned a
                # RECORD-vs-RECORD contradiction into a neutral. But *"Recorded by Alice; the
                # lease says …"* / *"Reported by Alice, the office is …"* heads a clause of its
                # OWN — skipping it let the backward window run past that clause and collapse
                # two witnesses into one identity (a NAND, no rung armed), or left the pair to
                # the rung.
                # ⛔ THREE SIGNALS, AND THE FIRST TOKEN IS NOT THE WHOLE RULE (#15652 review
                # 23-24, measured).
                # (a) The FIRST token after the participle: a preposition or an auxiliary
                #     there means it heads a clause of its own — *"recorded **by** Alice"*,
                #     *"recorded **in** March"*, *"recorded **per** Alice"* — and no agent is
                #     required for that (`in March` is verbal without one).
                # (b) A CLAUSE SEPARATOR anywhere before the next reporting predicate: the
                #     punctuation-less ASR spelling of the same shape
                #     (*"reported by alice the office is in lisbon"*) is caught by (a), and a
                #     participle closed by a comma (*"Recorded, the lease says …"*) by (b).
                # ⛔ (b) CANNOT TELL A CLAUSE-CLOSING SEPARATOR FROM ONE INSIDE THE SUBJECT NP,
                # and that is a MEASURED, DECLARED miss rather than an oversight (#15679
                # review): *"Recorded (2024) minutes say the rent is 1000."* / *"… 1200."* and
                # *"Recorded minutes, 2024, of the audit say …"* answer `neutral` here while
                # the PRE-ARM tree (`874a93da30`, a commit on `main` before the arm) answers
                # `contradiction` — ⛔ naming that tree,
                # not `origin/main`, which merged an earlier version of this arm as
                # `0916465ecf` and so abstains here too (measured: 0 differences on the
                # 84-pair grid below) — and so does the comma-only spelling
                # (*"Recorded, the very detailed quarterly finance lease says …"*), where that
                # tree types the CORRECT noun phrase. The trade is the one this arm was added
                # for: over an 84-pair sweep (grid stated in the eval README, residual 6),
                # removing (b) reproduces the PRE-ARM tree EXACTLY (0 differences on all 84)
                # and turns 26 of its answers `neutral` — 12 the contradiction that tree
                # records (the cost) and 14 the `None` rung hole an armed decider writes
                # through (the benefit, and the only side of it that can WRITE).
                # (c) An :data:`_AGENT_PREPOSITIONS` member anywhere in that span. ⛔ (a)
                #     ALONE IS NOT ENOUGH: one interposed word leaves the pair to the rung —
                #     *"recorded today by alice the office is in lisbon"* answers `None`
                #     (measured on the first-token rule, which is the row this PR exists to
                #     close) — and *"Recorded today through Alice the lease says …"* /
                #     *"… Bob …"* types two identities and writes on the PRE-ARM tree
                #     (`874a93da30`) — ⛔ NOT on today's `origin/main`, which merged this arm
                #     as `0916465ecf` and answers `neutral` there (measured on both trees;
                #     disabling this signal reproduces the write).
                # ⛔ AUXILIARIES ARE NOT SCANNED ACROSS THE SPAN (review, measured): they
                # open a clause as the FIRST token — `_CLAUSE_HEADING_TOKENS` carries them —
                # but an auxiliary further in is the `record`s own predicate (*"Recorded
                # minutes WILL say …"*, *"recorded statements CAN confirm …"*), which types
                # `recorded minutes` and contradicts, exactly as the `of`/`from` pins above
                # do. Reading them across the span turned three of those into neutrals.
                # ⛔ BUT NOT EVERY PREPOSITION IN THE SPAN: one INSIDE the subject noun phrase
                # belongs to what the participle modifies (*"recorded minutes **of the
                # meeting** say …"*, *"recorded statements **from the tenant** say …"*), and
                # reading the whole span turned those into unidentified sources, losing the
                # SAME-SOURCE contradiction main records (one source, two values — the `of` and
                # `from` spellings type as VOICES, so it is that arm and not the two-records
                # one). That is why (c) reads the agent set, not the table — and the agent set
                # costs its OWN attributive shapes (*"recorded minutes **by the auditor**
                # say …"*), a declared MISS in the eval README: a rung hole can WRITE where
                # this can only miss.
                later = next((index for index in range(i + 1, len(words))
                              if words[index] in REPORT_PREDICATES), len(words))
                headed = (i + 1 < len(words)
                          and words[i + 1] in _CLAUSE_HEADING_TOKENS)
                separated = any(breaks[index] if index < len(breaks) else False
                                for index in range(i + 1, later))
                reached = any(words[index] in _AGENT_PREPOSITIONS
                              for index in range(i + 1, later))
                if not i and not headed and not separated and not reached:
                    continue
                return "", i + 1, _CAUSE_UNSTATED
            return phrase, i + 1, ""
    return None


def _named_by_owner(words: Sequence[str]) -> bool:
    """Does this source phrase name an OWNER's account rather than a document class?

    ⛔ THREE SPELLINGS THE FIRST CUT MISSED, each measured to WRITE a NAND between two
    people's accounts on the shipped path (#15652 review 10):

    * ``Alice' report`` — the clitic lost its ``s`` and kept the apostrophe;
    * ``the tenants report`` / ``Alices report`` / ``Alices very detailed quarterly report``
      — the apostrophe is gone entirely, which is what ASR and hurried generation produce; a
      plural-looking word in front of a record noun is that noun's owner often enough that
      reading it as a RECORD wrote that NAND;
    * a mark on the LAST word of its own run governs nothing — ``‘The 2024 minutes’ say …``
      is a QUOTED plural record noun, not a possessive — unless the mark is the ``'s`` itself.

    ⚠️ One-way, like the marker it extends: every arm only LOWERS ``record`` to ``voice``,
    i.e. towards a MISS, which is the side this leg prefers over a false NAND. A plural word
    INSIDE a phrase is a modifier, not an owner (*"the north tower facilities management
    report"* is ONE record), so the apostrophe-less arm reads the run's FIRST word, the word
    after a leading determiner, or the word immediately before a record noun — never any
    plural word anywhere.

    ⚠️ RESIDUAL, stated rather than discovered later: an apostrophe-less owner whose name does
    NOT end in ``s`` and that a modifier separates from the record noun (*"Alice report says
    …"*) is still read as a record. The apostrophe-less arm keys on the plural ``s`` because
    that is the ASR shape (``Alices``, ``tenants``); dropping it would read a compound noun
    (*"the audit report"*) as an owner — a miss on every capture — so the residual is named
    here instead (#15652 review 14).
    """
    if not words:
        return False
    # ⛔ THE ARTICLE IS PART OF THE PHRASE, THE OWNER IS NOT ITS LAST WORD (#15652 review 14,
    # measured): reading only the token IMMEDIATELY before a record noun missed the owner that
    # a modifier separates from it, and that shape WRITES — *"The tenants 2024 report"* /
    # *"The landlords 2024 report"* were two authoritative records and minted the NAND. With
    # the determiner's position allowed as well, the same pair is two witnesses.
    # ⚠️ The pair the guard below is OBSERVABLE on is the plural RECORD NOUN: *"The minutes
    # 2024 report"* / *"… 2025 …"* is `contradiction` with this predicate and `neutral` without
    # it (#15652 review 16 corrected an earlier note that quoted `the minutes for the board`,
    # which is a voice for the HEAD reason in `_source_class`, not for this arm).
    lead = 1 if words[0] in _SOURCE_DETERMINERS else 0
    for index, word in enumerate(words):
        if word.endswith(("'s", "s'", "'")):
            if index + 1 < len(words) or word.endswith("'s"):
                return True
            continue
        bare = word.rstrip("'")
        if not (bare.endswith("s") and bare.isalpha()) or index + 1 >= len(words):
            continue
        following = words[index + 1].rstrip("'")
        # ⛔ AND A PLURAL WORD THAT *IS* A RECORD NOUN IS THE DOCUMENT, NOT ITS OWNER (#15652
        # review 15, measured): `the minutes for the board` / `… the committee` were demoted to
        # two voices and a genuine two-records contradiction was LOST — the arm's own rationale
        # is `Alice`'s spelling, not `minutes`'. The determiner's position is allowed only for a
        # word that is not itself a record noun.
        if following in RECORD_NOUNS or (index in (0, lead) and bare not in RECORD_NOUNS):
            return True
    return False


def _source_class(source: str | None,
                  kinds_by_name: Mapping[str, str] | None = None) -> str:
    """``record`` (authoritative) / ``voice`` / ``none`` — what KIND of source it is.

    ⛔ The graph's OWN declared kind is read first (:data:`RECORD_KIND_BASES`), because a
    pack that types ``2024 lease`` as a ``legal:contract`` has stated the answer and a noun
    list can only guess it. :data:`RECORD_NOUNS` is the fallback for the batch that declares
    no kind — which is the shape every capture batch has today.
    """
    if not source:
        return "none"
    words = source.split()[:_SOURCE_MAX_TOKENS]
    # ⛔ A POSSESSIVE NAMES ITS OWNER, not a document class (review, measured): *"Alice's
    # statement says …"* / *"Bob's statement says …"* are two WITNESSES, and typing them as
    # "two authoritative records" minted a NAND on exactly the voice pair this leg exists to
    # leave alone. Read ONCE, above the declared-kind block, because the guard there asks it
    # and the arm below answers with it.
    owner = _named_by_owner(words)
    # ⛔ AND SO IS THE SAME RELATION SPELLED WITH A PREPOSITION (review, measured): *"the
    # statement BY Alice"*, *"the report FROM Alice"*, *"the memo OF Alice"* were typed as
    # authoritative RECORDS, so two witnesses became "two records disagreeing" and a NAND was
    # written on the voice pair this leg exists to leave alone.
    # ⚠️ The cost is the reverse miss: *"the minutes of the meeting"* is typed as a voice.
    # ⚠️ SCOPE OF THE PROPERTY, stated rather than implied: an owner is read in THREE
    # spellings — a possessive (`Alice's`), a preposition (`by`/`from`/`of`), or a relative
    # clause (the head-noun test below). A BARE PRE-MODIFIER owner is NOT read: *"the tenant
    # audit"* / *"the landlord audit"* are still typed ``record`` and still WRITE a NAND
    # (measured). That is pre-existing for this spelling and it is the WRITE direction — it
    # is named as a residual in `evals/claim-relations/README.md`, and closing it needs a
    # possessive/agent read on a pre-modifier, not a wider noun list.
    # ⚠️ AND THIS ARM IS NOW SUBSUMED FOR MOST PHRASES, said out loud because a mutation
    # sweep (review 14) found that disabling it alone reds NO assertion: the HEAD test below
    # already types ``the statement by Alice`` a voice. It stays for the cases the head test
    # cannot see — a phrase TRUNCATED at ``_SOURCE_MAX_TOKENS`` that ends on the preposition,
    # and a record noun whose head the qualifier separates — and because deleting an arm whose
    # own docstring records a measured NAND is a bigger claim than a redundancy.
    if any(word in ("by", "from", "of") for word in words):
        return "voice"
    if kinds_by_name:
        # Longest phrase first: the entity may be named by the whole phrase or by its head
        # noun (``2024 lease`` / ``lease``), and the longer match is the more specific
        # evidence. The window is capped, so this is bounded work per source.
        #
        # ⛔ READ BEFORE THE POSSESSIVE, because the paragraph above says so and the code did
        # not (#15652 review 11): the possessive arm ran first, so a pack that DECLARED
        # ``the shareholders agreement`` a ``legal:contract`` — a document, stated — had it
        # demoted to ``voice`` by a suffix test, and the contradiction between two declared
        # records was lost (measured, direction: a miss). A declaration outranks a heuristic.
        # ⛔ A DECLARATION ON THE WHOLE PHRASE OUTRANKS THE OWNER HEURISTIC; one that matches
        # only PART of an owner-named phrase does NOT (#15652 review 12, measured): a pack
        # declaring `report` a record kind raised two OWNERS' reports to two RECORDS through
        # the head noun, and the false NAND came back. A whole-phrase declaration still wins —
        # with OR without the leading determiner (``the tenants agreement`` / ``tenants
        # agreement``), because :func:`_source_before` keeps the determiner in the phrase and a
        # pack's canonical name is often article-less (#15652 review 13, measured: the
        # article-less key was silently skipped while its non-owner analogue ``2024 lease``
        # matched).
        lead = 1 if words[0] in _SOURCE_DETERMINERS else 0
        for width in range(len(words), 0, -1):
            for start in range(len(words) - width + 1):
                if owner and not ((start in (0, lead)) and width == len(words) - start):
                    continue
                kind = str(kinds_by_name.get(" ".join(words[start:start + width])) or "")
                if kind and kind.rsplit(":", 1)[-1] in RECORD_KIND_BASES:
                    return "record"
    # ⛔ A POSSESSIVE NAMES ITS OWNER, not a document class (review, measured): *"Alice's
    # statement says …"* / *"Bob's statement says …"* are two WITNESSES, and typing them as
    # "two authoritative records" minted a NAND on exactly the voice pair this leg exists to
    # leave alone.
    if owner:
        return "voice"
    # ⛔ THE RECORD NOUN MUST BE THE PHRASE'S HEAD, not merely present in it (review,
    # measured): *"The report Alice saw says the rent is 1000"* / *"… Bob saw …"* carries
    # ``report`` inside the phrase, so the any-word membership test typed two WITNESSES as
    # two authoritative records and wrote the NAND this leg exists to stop. ``alice saw``
    # is a relative clause about who holds the report, so the phrase's head is the
    # embedded clause's verb — not a document class — and the source is a VOICE. The
    # direction is the safe one: a record spelled with a trailing noun this list does not
    # carry (*"the lease terms"*) abstains rather than writing.
    # ⛔ THE MARK IS STRIPPED BY :func:`_head_token` (#15652 review 11, measured): the fold
    # keeps a quoted or possessive record noun's trailing ``'``, and ``minutes'`` ∉
    # :data:`RECORD_NOUNS` made ``'The 2024 minutes' say …`` a VOICE while the typographic
    # spelling of the same sentence was a RECORD — one fact, two answers.
    head = _head_token(words)
    if head in RECORD_NOUNS or head.rstrip("'") in RECORD_NOUNS:
        return "record"
    return "voice"


def _head_token(words: Sequence[str]) -> str:
    """The phrase's HEAD — its last token, with a trailing possessive marker removed.

    ⛔ A PLURAL NOUN'S TRAILING QUOTE IS NOT ITS `s` (measured against the pinned
    ``'The 2024 minutes' say …`` case): ``'s`` is the possessive marker and is dropped whole,
    but for ``minutes'`` — a plural noun followed by a quote, possessive or closing — only
    the QUOTE goes, or the head would be ``minute`` and a RECORD would be typed a voice.
    """
    for word in reversed(words):
        stripped = word
        if stripped.endswith("'s"):
            stripped = stripped[:-2]
        elif stripped.endswith("'"):
            stripped = stripped[:-1]
        if stripped:
            return stripped
    return ""


def claim_type(text: object, *,
               kinds_by_name: Mapping[str, str] | None = None) -> ClaimType:
    """The claim's TYPE: a hedge, a report of a source's content, or a direct assertion.

    ⛔ This is typing, not matching. Nothing here decides a verdict: it answers *what is
    the statement about?* (a source's content, or the world) and *does it assert?*, and
    :func:`attribution_decision` decides between two typed claims. A statement with no
    attribution frame is an ASSERTION carrying its own content as its core, which is why
    the biggest possible vocabulary here can never gate a pair that no source frames.
    """
    raw, breaks = _raw_words(text)
    words = [word.casefold() for word in raw]
    hedged = any(word in HEDGE_CUES for word in words)
    kept = [(index, word) for index, word in enumerate(words)
            if word not in _STOPWORDS]
    core = tuple(word for _index, word in kept)
    raw_core = tuple(raw[index] for index, _word in kept)
    raw_prev = tuple(words[index - 1] if index else "" for index, _word in kept)
    frame = _attribution_frame(words, breaks)
    if frame is None:
        return ClaimType(hedged=hedged, source=None, source_class="none",
                         core=core, raw_core=raw_core, raw_prev=raw_prev)
    source, content_start, anonymous_cause = frame
    anonymous = not source
    # ⛔ A FRAME WITH NOTHING BEHIND IT REPORTS NOTHING (review, measured): *"the battery is
    # replaceable, the engineer said"* has `said` at the end, so the "reported content" was the
    # statement BEFORE it and the identity came out as `replaceable the engineer` — a report of
    # nobody, which then silenced a real same-record contradiction. A postposed attribution
    # names no reported clause in this frame, so the statement is an ASSERTION.
    if not any(word not in _STOPWORDS for word in words[content_start:]):
        return ClaimType(hedged=hedged, source=None, source_class="none",
                         core=core, raw_core=raw_core, raw_prev=raw_prev)
    reported = [(index, word) for index, word in enumerate(words)
                if index >= content_start and word not in _STOPWORDS]
    # ⛔ The reported content, and an EMPTY report is not a claim about anything: an
    # attribution frame with no content behind it (``according to the lease.``) is typed
    # as an assertion of its own frame rather than as a report of nothing.
    return ClaimType(
        hedged=hedged,
        # ⛔ An anonymous report carries NO identity — two of them cannot be compared, so the
        # rule below refuses rather than treating a missing identity as a matching one.
        source=None if anonymous else _fold(source),
        source_class="voice" if anonymous else _source_class(_fold(source), kinds_by_name),
        core=tuple(word for _index, word in reported) or core,
        raw_core=tuple(raw[index] for index, _word in reported) or raw_core,
        raw_prev=(tuple(words[index - 1] if index else "" for index, _word in reported)
                  or raw_prev),
        anonymous=anonymous,
        anonymous_cause=anonymous_cause if anonymous else "")


#: The prepositions a LOCATIVE value is introduced by. ⛔ A NAME is a slot value only in an
#: explicit locative frame: *"the office is **in** Lisbon"* / *"**in** Porto"* is one slot
#: with two values, while *"the landlord pays Alice"* / *"… pays Bob"*, *"the victim was
#: Alice"* / *"… was Bob"* and *"the board thanked Alice"* / *"… Bob"* are an object or an
#: identity that can hold TWICE — measured in review, and each of those wrote a NAND with no
#: model before this frame test existed.
#: ⛔ THE values a pair of which does NOT compete: a differing TIME is not a differing value
#: of one slot — `period-001` in this eval's own corpus says *"different periods do not
#: compete"*, and *"the meeting is in Lisbon on Monday"* / *"… on Tuesday"* is the same shape
#: as *"the office is in Lisbon"* / *"… in Porto"* structurally, which is why the locative
#: frame alone could not refuse it (review, measured). A bare number is NOT a time value:
#: *"the limit is 20"* / *"… is 25"* is a real disagreement.
_TIME_WORDS: frozenset[str] = frozenset({
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
    "january", "february", "march", "april", "may", "june", "july", "august",
    "september", "october", "november", "december", "today", "tomorrow", "yesterday",
    "morning", "afternoon", "evening", "night", "week", "fortnight", "month",
    "quarter", "year", "spring", "summer", "autumn", "winter",
})
_TIME_VALUE_RE = re.compile(r"^(?:q[1-4]|h[1-2]|(?:19|20)\d{2})$")


def _is_time_value(folded: str) -> bool:
    """Whether a token names a TIME — a period, a day, a month, a year."""
    return folded in _TIME_WORDS or bool(_TIME_VALUE_RE.match(folded))


#: ⛔ THE NAME ARM'S SLOT MUST BE **EXCLUSIVE**, and that is a SMALLER set (#15646 review 19,
#: measured). The frames above are locative — they say where a value sits — but a RECIPIENT, an
#: ORIGIN or a DIRECTION is not a one-value slot: *"the notice goes to Alice"* / *"… to Bob"*,
#: *"the fee is due from Alice"* / *"… from Bob"* can BOTH be true, and reading them as one
#: slot's two values wrote a NAND between two compatible statements (measured through the
#: production path, and the guard-off counterfactual shows the write is new to this PR).
#: ``in`` / ``at`` / ``on`` are the frames that name the one place something SITS IN.
_EXCLUSIVE_NAME_FRAMES: frozenset[str] = frozenset({"in", "at", "on"})


def _value_kind(raw: str, folded: str, known: frozenset[str]) -> str | None:
    """The KIND of value a substituted token can carry — or ``None``, which refuses.

    ⛔ **A token being DIFFERENT does not make it a slot's VALUE**, and treating it as one
    is how a NAND between two compatible statements gets fabricated (measured in review:
    *"the report says the drug is effective"* / *"… is safe"*, *"the lease says the rent is
    1000"* / *"… the parking is 1000"*). Two routes make a token a typed value, and only
    two:

    * a **quantity** (it carries a digit) — ``1000``, ``5%``, ``20``;
    * an **identity the graph already resolved** (a name the pair's rows are about).

    ⛔ CAPITALISATION IS NOT ONE OF THEM (review, measured): a capital letter says "proper
    noun", not "value of a functional slot", so it admitted every compatible pair —
    *"the office is in Lisbon"* / *"… is in Portugal"* (containment: both can be true),
    *"… in Lisbon"* / *"… in Lisboa"* (one identity, two spellings) — and wrote a NAND
    for each. Whether two names COMPETE is a question about identities, and the only
    evidence of distinct identity this leg can hold is the graph's own resolution
    (:data:`known`), so an unresolved name abstains. A corpus that means two distinct
    identities declares them (``values``), which is the same evidence a capture batch's
    ``about_entities`` supplies.

    An ordinary lower-case word is NOT typed: ``effective`` / ``safe`` are two attributes
    that can both hold. ⚠️ The consequence is stated rather than discovered: the same two
    values in an all-lower-case transcript (ASR output is lower-cased) are NOT typed, so
    that pair abstains — a MISS, which is the direction this rule prefers over a false NAND.
    """
    if any(char.isdigit() for char in folded):
        return "quantity"
    if folded in known:
        return "name"
    return None


def _slot_swap(a: ClaimType, b: ClaimType,
               known: frozenset[str] | None = None) -> tuple[str, str] | None:
    """``(value_a, value_b)`` when the two reports are ONE clause with a VALUE swapped.

    ⛔ Not a threshold, not a similarity, and — corrected twice after review — not "one
    token differs" either, and not "one token differs with a typed value". Three conditions
    together are the slot shape:

    1. **exactly one** content position differs, and everything before and after it is
       IDENTICAL on both sides — so the shared part is the clause, not a coincidence of
       length (this is what refuses a swapped ATTRIBUTE mid-clause: *"the rent is 1000"* /
       *"the parking is 1000"*);
    2. both differing tokens are TYPED values of the SAME kind (:func:`_value_kind`) — a
       quantity for a quantity, a name for a name (this is what refuses *"the report says
       the drug is effective"* / *"… is safe"*: both are untyped lower-case words);
    3. a NAME must be introduced by an EXCLUSIVE locative preposition
       (:data:`_EXCLUSIVE_NAME_FRAMES` — ``in`` / ``at`` / ``on``) — *"in Lisbon"* /
       *"in Porto"* is one slot, while *"pays Alice"* / *"pays Bob"*
       (a missing frame) and *"goes to Alice"* / *"goes to Bob"* (a RECIPIENT, not an
       exclusive slot) are an object or a destination that can hold twice. A QUANTITY
       needs no frame: it is a value wherever it sits — as long as it is the clause's TAIL
       (``"the rent is 1000"`` / ``"… is 1200"``); a quantity followed by a shared unit
       (``"covers 20 seats"`` / ``"… 25 seats"``) is NOT recognised and abstains, which is
       condition 1's tail rule, stated again where the unit case is met.

    ⚠️ Residuals, in the SAFE direction: a MULTI-token value (``third floor`` / ``second
    floor``) shifts the clause and abstains; a lower-case value is not typed; a value that is
    a common noun (``the office is a rental``) abstains. A false NAND moves EP; a missing
    one is the state this issue improves on rather than a new harm.
    """
    known = known or frozenset()
    if not a.core or len(a.core) != len(b.core) or not a.raw_core or not b.raw_core:
        return None
    if len(a.raw_core) != len(a.core) or len(b.raw_core) != len(b.core):
        return None
    # ⛔ THE VALUE MUST BE THE LAST CONTENT TOKEN (review, measured, twice). Asking only for
    # "exactly one differing position, everything else identical" also describes a differing
    # PERIOD, YEAR or IDENTIFIER inside the reported content — *"the report says Q1 revenue
    # was 100"* / *"… Q2 revenue was 100"*, *"the 2024 rent is 1000"* / *"the 2025 rent is
    # 1000"*, *"ticket 12 is closed"* / *"ticket 13 is closed"* — each of which minted a NAND
    # between two statements that can both be true, and the first contradicts
    # `period-001`'s own label (*different periods do not compete*).
    # A TAIL value is the shape a slot substitution actually has: *"the office is in
    # Lisbon"* / *"… in Porto"*, *"the rent is 1000"* / *"… is 1200"*. ⚠️ The cost is stated
    # rather than discovered: a value followed by a shared unit (*"covers 20 seats"* /
    # *"… 25 seats"*) is NOT recognised and that pair abstains — a MISS, the direction this
    # rule prefers over a false NAND.
    if a.core[:-1] != b.core[:-1] or a.core[-1] == b.core[-1]:
        return None
    at = len(a.core) - 1
    if _is_time_value(a.core[at]) or _is_time_value(b.core[at]):
        # ⛔ different TIMES do not compete (`period-001`'s own rule).
        return None
    kind_a = _value_kind(a.raw_core[at], a.core[at], known)
    kind_b = _value_kind(b.raw_core[at], b.core[at], known)
    if kind_a is None or kind_a != kind_b:
        return None
    if kind_a == "name":
        if at >= len(a.raw_prev) or at >= len(b.raw_prev):
            return None
        if (a.raw_prev[at] not in _EXCLUSIVE_NAME_FRAMES
                or b.raw_prev[at] not in _EXCLUSIVE_NAME_FRAMES):
            return None
    return a.core[at], b.core[at]


#: The change markers a STATE CHANGE is argued by, as the REVERSING side states them — the
#: same declared set the state leg reads (:data:`CHANGE_MARKERS`), matched whole-word.
def _identities_distinct(source_a: str, source_b: str) -> bool:
    """Whether two source identities are DEMONSTRABLY different — the deferral's test.

    ⛔ NOT string equality (review, measured): the same document is named many ways — *"the
    lease"* / *"our lease"*, *"the lease"* / *"the lease agreement"*, and the two declared
    frames disagree by construction (*"according to the lease"* is `lease`, *"the lease
    says"* is `the lease`). Treating each spelling as a different source turned an ordinary
    same-document UPDATE into a NAND between "two authoritative records" AND lost the
    supersession — the exact harm the deferral exists to prevent.

    So two identities are distinct only when they share NO token (``alice`` / ``bob``), or
    when what separates them is a NUMBER (``the 2024 lease`` / ``the 2026 lease`` — a
    different document, an updated edition, a different ticket). Everything else is read as
    one source spelled two ways, which DEFERS to the state leg and writes nothing this leg
    decides. The error direction is the safe one: two genuinely different documents that SHARE
    a token and carry no number are treated as one (``the master lease`` / ``the sub lease``
    — measured, and it DEFERS), so their disagreement goes to the state leg / rung rather than
    being announced here. ⚠️ An earlier note quoted ``the lease`` / ``the deed``: those share
    NO token, so they are already distinct and their disagreement IS announced (#15652 review
    16 corrected the example).
    """
    words_a = {w for w in source_a.split() if w not in _STOPWORDS}
    words_b = {w for w in source_b.split() if w not in _STOPWORDS}
    if not words_a & words_b:
        return True
    return any(char.isdigit() for token in words_a.symmetric_difference(words_b)
               for char in token)


def _attribution_change_markers(text: object) -> frozenset[str]:
    """The :data:`CHANGE_MARKERS` present in ``text``, for the ATTRIBUTION leg only.

    ⛔ RENAMED AT THE #15645 MERGE: that change added its own ``_change_markers_in(text, *,
    anchor)`` — which returns ``(markers, claims)`` and is the STATE LEG's read — and this
    leg's simpler statement-wide read was defined under the same name on the other branch.
    Two same-named definitions in one module means the later one wins and the earlier one's
    callers break at RUN time (the merge was textually clean and failed on
    ``unexpected keyword argument 'anchor'``); the name is unique per leg now.
    """
    lowered = str(text or "").lower()
    return frozenset(marker for marker in CHANGE_MARKERS
                     if re.search(r"\b" + re.escape(marker) + r"\b", lowered))


def attribution_decision(text_a: object, text_b: object, *,
                         kinds_by_name: Mapping[str, str] | None = None,
                         known_names: frozenset[str] | None = None,
                         ) -> dict | None:
    """The verdict ATTRIBUTION decides, or ``None`` when it has no opinion (#15646).

    The property, in the order it is decided (the issue's own table):

    0. **a statement that ARGUES A CHANGE is the state leg's**, not this leg's — *"the limit
       is now 4 hours"*, *"the lease now says 1200"*, *"Alice now says Porto"* — unless it
       reports a DIFFERENT source from the other side, because two sources never replace each
       other. This is the ``#14924`` ruling's own division (*logic contradicts, state
       supersedes*) and it is why this leg does not turn a same-source update into a NAND;
    1. **a hedge asserts nothing**, so a pair with a hedged side cannot be contradicted by
       the other — ``neutral``;
    2. **a report and a direct claim** are about different things — one is about a source's
       content, the other about the world — so ``neutral``. *"Alice said the office is in
       Lisbon"* / *"the office is in Porto"* is the measured failure this rule exists to stop
       the rung writing;
    3. **two reports of the SAME source** that cannot both be true — a one-sided refutation
       inside the reported content, or one value swapped for another — is a
       ``contradiction``: the source contradicts itself;
    4. **two reports of DIFFERENT sources** are ``neutral`` on their own (both can be true —
       they are reports), *except* that two authoritative RECORDS reporting different values
       of one slot, or one denying the other's content, is a ``contradiction``: the owner
       ruling on #14924 is that two sources disagreeing is a conflict, never a replacement.

    ⛔ **THE SOURCE IDENTITIES DECIDE FIRST, and that is why this rule is not spelled "if a
    denial is present, write"** (corrected after review): a denial between two DIFFERENT
    voices is still two voices — *"Alice said the office is not in Lisbon"* / *"Bob said the
    office is in Lisbon"* is exactly the pair (4) says records nothing, and reading the
    denial before the identities wrote a NAND for it while printing a sentence that claimed
    both sides named *one* source.

    ⛔ ``None`` — no opinion — for a pair where NEITHER side is a report and no side is
    hedged and no side argues a change: an ordinary assertion pair reaches the bands and the
    rung exactly as it did before, so the largest possible vocabulary in
    :data:`REPORT_PREDICATES` cannot gate a pair no source frames.
    """
    typed_a = claim_type(text_a, kinds_by_name=kinds_by_name)
    typed_b = claim_type(text_b, kinds_by_name=kinds_by_name)
    typed = {"a": typed_a.as_record(), "b": typed_b.as_record()}

    def decided(verdict: str, evidence: str) -> dict:
        return {"verdict": verdict, "evidence": evidence, "typed": typed}

    # 0. a CHANGE ARGUMENT belongs to the state leg (see the docstring). ⛔ BOTH SIDES are
    # read, not only `b` (review, measured): the arguments arrive in document order, so a
    # marker on the EARLIER side made the same-source update a NAND in one order and a
    # replacement in the other. ⛔ AND THE DEFERRAL IS BARRED BY A REFUTATION CUE, which is
    # the state leg's own admission test: where that leg is refused by the negation bar
    # (`"no longer"` carries one), deferring would hand a report/hedge pair to the rung —
    # the thing this leg exists to stop — so the leg answers instead.
    markers_a = _attribution_change_markers(text_a)
    markers_b = _attribution_change_markers(text_b)
    cues_a = _refutation_cues_in(typed_a.core)
    cues_b = _refutation_cues_in(typed_b.core)
    if markers_a or markers_b:
        different_sources = bool(
            typed_a.source and typed_b.source
            and _identities_distinct(typed_a.source, typed_b.source))
        if not different_sources and (cues_a or cues_b):
            if not (typed_a.source or typed_b.source
                    or typed_a.anonymous or typed_b.anonymous):
                # ⛔ NEITHER SIDE REPORTS ANYTHING (#15652 merge with #15645, measured): an
                # ordinary ASSERTION pair that argues a change is the state leg's, and this
                # leg must not answer it just because the reported content of neither side
                # carries a refutation cue. Handing it `neutral` here swallowed the
                # replacement of `continuity-011` (*"Support is 24 hours for all tiers."* /
                # *"Support is no longer 24 hours … it is now 8 hours."*) — measured: 9/10
                # replacements with this arm unconditionally, 10/10 with the deferral.
                return None
            # ⛔ A BARRED CHANGE IS NOT A CONTRADICTION (#15652 review 17, measured). The
            # refutation cue is what refuses this pair to the state leg (that leg's own
            # negation bar), and the first revision let it fall through to the same-source
            # DENIAL arm — which WROTE a NAND between two values that hold at DIFFERENT
            # TIMES: *"The contract says the fee is not capped."* / *"The contract now says
            # the fee is capped."* Both statements can be true, and a NAND moves EP, so the
            # leg answers `NEUTRAL` rather than falling into a write. The residue is a MISS
            # (the change relation is not recorded), which is the safe direction.
            return decided(
                NLI_NEUTRAL,
                "one side argues a CHANGE and the reported content carries a refutation "
                "cue, so the state leg's own negation bar refuses the pair — two values at "
                "different times can both be true, so nothing is written and no rung is asked")
        if not different_sources:
            if markers_b:
                # the state leg's own shape (`b` is the REPLACING side) — defer to it.
                return None
            # ⛔ THE CHANGE ARGUMENT ON THE EARLIER SIDE IS NOT A CONTRADICTION EITHER
            # (review, measured: deferring here handed the pair to the rung, which answered
            # `contradiction` and wrote a NAND for the very same two statements `report-013`
            # supersedes in the other order). The state leg is DIRECTIONAL by design and
            # cannot order this pair, so the leg records NOTHING rather than letting a rung
            # call a temporal update a conflict.
            return decided(
                NLI_NEUTRAL,
                "the CHANGE argument sits on the EARLIER side of the pair, so this is a "
                "temporal update the state leg cannot order (it expects the replacing side "
                "second) — nothing is written, and no rung is asked")
    if typed_a.anonymous or typed_b.anonymous:
        # ⛔ SAY WHICH ARM ANSWERED (#15652 review 16, measured): naming both left an auditor
        # unable to tell a passive from an identity the leg declined to type, and a test that
        # grepped for `PASSIVE` passed on letter case alone.
        causes = {side.anonymous_cause for side in (typed_a, typed_b) if side.anonymous}
        if causes == {_CAUSE_PASSIVE}:
            detail = ('one side is a PASSIVE report with no stated source ("the office is said '
                      'to be in Lisbon")')
        elif causes == {_CAUSE_TOO_LONG}:
            detail = ('one side names its source in a phrase LONGER than the identity window, '
                      'so that identity is not typed at all rather than compared from a '
                      'truncation')
        elif causes == {_CAUSE_SPANS_VERB}:
            detail = ('one side\'s source phrase runs past a reporting predicate ('
                      '"according to Alice said the lease …"), so the noun phrase was cut in '
                      'the wrong place and no identity is typed from it')
        elif causes == {_CAUSE_UNSTATED}:
            detail = ('one side\'s subject is UNSTATED — there is no source identity the '
                      'leg can compare: a pronoun ("he said …"), or a reporting participle '
                      'that heads a clause of its own ("recorded by Alice; the lease says …", '
                      '"recorded in March, the lease says …")')
        else:
            detail = ('one side reports an UNIDENTIFIED source — a passive, a phrase longer '
                      'than the identity window, an unstated subject, or a forward identity '
                      'that spans a reporting predicate')
        return decided(
            NLI_NEUTRAL,
            detail + ": it reports reported content, so the world cannot contradict it, "
                     "and with no source identity there is nothing to compare it with — "
                     "nothing is written")
    hedged = [side for side, typed_side in (("A", typed_a), ("B", typed_b))
              if typed_side.hedged]
    if hedged:
        return decided(
            NLI_NEUTRAL,
            f"side {'/'.join(hedged)} carries a HEDGE cue (a belief, a possibility or a "
            "qualifier), so it asserts nothing — a hedge cannot be contradicted by the "
            "other side, and nothing is written")
    if typed_a.source is None and typed_b.source is None:
        return None
    if typed_a.source is None or typed_b.source is None:
        if typed_a.source:
            side, reporter = "A", typed_a
        else:
            side, reporter = "B", typed_b
        return decided(
            NLI_NEUTRAL,
            f"side {side} is a REPORT of what {reporter.source!r} says and the other "
            "side asserts directly: a report is a claim about that source's CONTENT, "
            "so the world cannot contradict it — nothing is written")
    source_a, source_b = str(typed_a.source), str(typed_b.source)
    denied, cue_tokens = _localised_refutation(
        frozenset(typed_a.core), frozenset(typed_b.core), cues_a, cues_b)
    swapped = _slot_swap(typed_a, typed_b, known_names)
    same = source_a == source_b
    records = {typed_a.source_class, typed_b.source_class} == {"record"}
    if same and (denied or swapped):
        what = (f"is ONE answer with a one-sided refutation ({sorted(cue_tokens)})"
                if denied else
                f"gives the same slot two different values "
                f"({swapped[0]!r} / {swapped[1]!r})")
        return decided(
            NLI_CONTRADICTION,
            f"both sides report the SAME source ({source_a!r}) and the reported "
            f"content {what} — the source contradicts itself")
    if not same and records and (denied or swapped):
        what = (f"one DENIES what the other reports ({sorted(cue_tokens)})"
                if denied else
                f"they give the same slot two different values "
                f"({swapped[0]!r} / {swapped[1]!r})")
        return decided(
            NLI_CONTRADICTION,
            f"two authoritative RECORDS ({source_a!r} / {source_b!r}) disagree: {what} "
            "— the disagreement belongs to the sources and is a conflict, never a "
            "replacement")
    if same:
        return decided(
            NLI_NEUTRAL,
            f"both sides report the same source ({source_a!r}) without a demonstrated "
            "disagreement — nothing is written")
    return decided(
        NLI_NEUTRAL,
        f"two DIFFERENT sources report on the same question ({source_a!r} / "
        f"{source_b!r}); both reports can be true, so the disagreement belongs to the "
        "sources and nothing is written")


def _attribution_decides(record: dict, a: Mapping, b: Mapping,
                         scope: Mapping, stats: dict) -> bool:
    """Fill ``record`` with the attribution verdict — ``True`` when it answered.

    ⛔ ONE line in :func:`_triage_one`'s decision, and this is why: the typing, the
    verdict rule and the record they write must be separable from the rung they replace
    (a peer lane is editing this function's cue layer on #15645), and the decision itself
    reads as a single guard. ``record`` is filled the same way every other band fills it
    (``record |= {...}``), so a reader of the record cannot tell which arm wrote it —
    except that ``rung`` and ``band`` say ``attribution``, which is the point.
    """
    decision = attribution_decision(
        a.get("content"), b.get("content"),
        kinds_by_name=scope.get("_entity_kinds"),
        # ⛔ the pair's OWN resolved names: an identity the graph already holds is a typed
        # value in either spelling, which is the route that does not depend on case.
        known_names=frozenset(a.get("names") or ()) | frozenset(b.get("names") or ()))
    if decision is None:
        return False
    record |= {
        "verdict": decision["verdict"], "label": decision["verdict"],
        "band": "attribution", "rung": "attribution",
        "attribution": decision["typed"],
        "evidence": decision["evidence"],
    }
    stats["attribution"] = stats.get("attribution", 0) + 1
    return True


def _triage_one(
    scope: Mapping, a: Mapping, b: Mapping, *,
    decider: Callable[..., Any] | None,
    escalate: Callable[[str, str, Sequence[str]], str | None] | None,
    stats: dict,
    constraints: Sequence[Any] | None = None,
) -> dict:
    """One pair's NLI verdict + the cosine baseline it is reported against.

    ⛔ The ARITHMETIC leg runs FIRST, before any token comparison (#14924): when the
    numbers make two claims impossible together there is nothing left to judge, and
    the token band cannot see it anyway — *"60 % of the budget"* and *"70 % of the
    budget"* share almost every word they contain, so a lexical arm reports a
    restatement. The leg returns a verdict that NAMES the constraint, which is the
    record class (d) needs.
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
        "verdict": None, "label": None, "band": "scope", "rung": "scope",
        "cardinality": scope.get("cardinality"),
        "evidence": "",
    }
    # ⛔ The arithmetic leg ALWAYS runs, including when the caller declared nothing:
    # the implicit share rule (two percentages of one pool) is a tautology of the
    # unit, not a business rule, so it needs no declaration. The import is defensive
    # because this leg is additive and must never be able to lose a capture.
    if record.get("cardinality") is None:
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
    # ⛔ THE MARKER MUST BE ON **b** — THE REPLACING SIDE. Searching both sides made the
    # DIRECTION positional: with the marker only on `a`, the pair still recorded
    # "b replaces a", the evidence sentence said "the second statement … carries …"
    # (false), and the record closed the interval the wrong way round — the fresh value
    # marked superseded and the stale one left live. A change is only evidence about the
    # side that states it.
    #
    # ⛔ AND IT MUST BE ATTACHED TO THE PART OF THE ANSWER THAT CHANGED (#15645 class (i)):
    # `_change_markers_in` reads a marker only from a CLAUSE that carries the pair's own
    # shared-answer vocabulary, so a `now` scoping over an ADDITION beside a restated answer
    # is not a change argument. The tokens a matched marker is spelled with are what the
    # negation bar below subtracts — `no longer` is a declared change marker whose own `no`
    # must not read as a denial (class (vii)) — and it subtracts them PER CLAUSE, so the
    # subtraction cannot reach a denial in another clause (review P2).
    #
    # ⛔ THE PAIR'S SHARED-ANSWER VOCABULARY IS DERIVED FROM THE ANSWERS THEMSELVES: an
    # answer is `tokens - subject_vocab - ANSWER_FILLER`, so subtracting it back gives the
    # vocabulary each side's answer was computed AGAINST, and the pair's share of it is the
    # anchor every clause read below is scoped to. This is the same machinery the
    # contradiction band reads, not a second notion of "the same question".
    a_tokens = frozenset(a.get("tokens") or _content_tokens(a.get("content")))
    b_tokens = frozenset(b.get("tokens") or _content_tokens(b.get("content")))
    shared_answer_vocab = ((a_tokens - answer_a - ANSWER_FILLER)
                          & (b_tokens - answer_b - ANSWER_FILLER))
    change_marker, marker_claims = _change_markers_in(
        b.get("content"), anchor=shared_answer_vocab)
    # ⛔ A CONTINUITY ASSERTION IS EVIDENCE, AND IT IS READ AGAINST THE SAME ANCHOR (#15645).
    # The read is DIRECTIONAL for the same reason the marker is: a change is evidence about
    # the side that STATES it, and a continuity claim on the EARLIER side describes that
    # value's own persistence up to its own time — it says nothing about whether `b` later
    # replaced it. Measured (review of #15630, and this is why the read is not on both
    # sides): with the cue read on both, "Support is still 24 hours" / "Support is now 4
    # hours" — the canonical #14924 replacement — was refused to `held`.
    #
    # ⛔ IT NOW SEES THE NEGATED SPELLINGS (#15645 class (v)): `no change` / `has not
    # changed` / `is no different` were excluded by the negation bar below, so they reached
    # the model rung, which answered `contradiction` on them and WROTE A NAND — a denial
    # asserted between two statements where one says nothing changed. A continuity
    # assertion is not a denial, and the refusal below is decisive for exactly that reason.
    continuity, continuity_claims = _continuity_cues_in(
        b.get("content"), anchor=shared_answer_vocab)
    # ⛔ THE INITIALIZER IS LOAD-BEARING (#15630 review 2, P1 — a regression this branch
    # introduced and then removed): the only other assignment is inside
    # `if check_pair is not None`, so without this line a box where
    # `tortoise.constraint_incompatibility` cannot be imported raises UnboundLocalError at
    # the check below instead of recording `arithmetic_leg_unavailable` — the exact
    # "a leg that vanishes must say so" failure the arm below was written to end, and at
    # the product seam it takes the whole NAND stage down with it.
    constraint_verdict = None
    try:
        from .constraint_incompatibility import check_pair
    except ImportError:
        # ⛔ A LEG THAT VANISHES MUST SAY SO (#14978 review round 3, finding 4). This
        # arm used to catch `Exception` and set `check_pair = None` with NO warning, NO
        # stat and NO record field — so if the import ever broke, every pair reported
        # `held` and the loss was indistinguishable from "the leg ran and could not
        # decide". That is precisely the `94 held / 0 written` invisibility this PR
        # exists to remove, and the same shape as the F11 bug fixed in
        # `declared_constraints` (an ImportError swallowed into `None`). Narrowed to
        # `ImportError` so a genuine defect in the module surfaces, and the record now
        # carries a field a reader can grep.
        check_pair = None  # type: ignore[assignment]
        stats["arithmetic_leg_unavailable"] = (
            stats.get("arithmetic_leg_unavailable", 0) + 1)
        # ⛔ NO `evidence` WRITE HERE (#14978 review round 4, finding 5). Every band
        # below overwrites `evidence` with its own sentence, so this one was dead text
        # that made the record look self-explaining when it was not. The greppable
        # datum is the boolean; the log line below is where a human reads the reason.
        record |= {"arithmetic_leg_unavailable": True}
        logger.warning(
            "pair %s:%s-%s:%s was decided WITHOUT the arithmetic leg: "
            "tortoise.constraint_incompatibility could not be imported",
            a.get("section"), a.get("index"), b.get("section"), b.get("index"))
    if check_pair is not None:
        # ⛔ `subjects` makes the declaration's `on` gate the rule (#14978 review NEW-2),
        # and it is THE PAIR'S OWN EVIDENCE — its shared entity NAMES plus the KINDS
        # either side declares — never the enclosing scope's `subject` label. Review
        # round 3: two of three generators mint a label that is not an entity
        # (generator 1 uses the synthetic `constraint:<unit>`), and NEW-1's cross-scope
        # dedupe means a pair is asked exactly ONCE, so gating on that label silently
        # suppressed TRUE declared rules. Review round 4: `on` names a KIND, so names
        # alone still missed the documented case (two distinct instances of the
        # declared kind share no entity) — the kinds are attached to each row in
        # `nand_candidates`, where `entities` is in hand.
        names_a = a.get("names") or frozenset()
        names_b = b.get("names") or frozenset()
        # ⛔ `kinds_a` / `kinds_b`, NOT one union folded into `subjects`
        # (#14978 review round 5, finding 1, and the round-21 P0 that followed it). `on`
        # names "the kind whose instances are the TERMS": a `sumBound` needs BOTH sides
        # to be instances, while a `capacity` must read the kinds of the side that STATES
        # THE CAPACITY. A union satisfied either rule from either side — measured: "60 %
        # allocation" + "71 % growth" summed to 131 pct (a fabricated NAND), and an
        # auditorium's 200 seats fired a licence's capacity rule against the licence row's
        # 250 people. The pair's shared entity NAMES remain the `subjects` fallback for a
        # caller that names its constraints directly.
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
    # ⛔ The cue is read through `_refutation_cues_in`, never as a bare set
    # intersection: a cue inside a non-refuting collocation (`rather than`,
    # `not only`) is PRESENT but does not refute, `no longer` is ONE cue rather
    # than two tokens, and the arm subtracts what this returns from the answers.
    cue_a = _refutation_cues_in(
        a.get("token_seq") or _content_tokens(a.get("content")))
    cue_b = _refutation_cues_in(
        b.get("token_seq") or _content_tokens(b.get("content")))
    localised, cue_tokens = _localised_refutation(answer_a, answer_b,
                                                 cue_a, cue_b)
    # ⛔ BOTH EMPTY is a restatement, not a missing comparison: an assertion whose
    # answer set is empty says nothing the subject vocabulary and the connectives
    # have not already said, so two such assertions do not disagree.
    # ⛔ THE STATE LEG'S ADMISSION TEST, COMPUTED ONCE (#15630 review). Both the arm that
    # fires it and the arm that REFUSES it must agree on what "this pair reached the
    # state leg" means, and a refusal recorded under a weaker condition than the one that
    # would have fired is a record naming an unearned reason — measured: a pair with NO
    # change marker recorded "refused by a CONTINUITY assertion", and so did a pair whose
    # refusal was really the two-sources ruling or the denial bar (both of which decide
    # before this test is consulted). `_same_source` is a pure predicate and is still
    # only consulted once the cheap conditions hold.
    #
    # ⛔ `denial` IS WHAT IS LEFT OF THE NEGATION CUES AFTER TWO KINDS OF EVIDENCE TAKE
    # THEIR OWN TOKENS BACK (#15645 classes (v) and (vii)):
    #   * a matched :data:`CHANGE_MARKERS` phrase — the `no` of a matched `no longer` is
    #     part of the CHANGE the statement asserts, not a denial of it, so a change spelled
    #     that way can finally reach the leg it was declared for;
    #   * a continuity cue — the `not` of `not changed` belongs to the continuity assertion,
    #     which the refusal below rules on.
    # Everything else stays the denial bar it always was: a one-sided refutation is the
    # band's evidence, never this leg's inference.
    #
    # ⛔ AND THE SUBTRACTION IS PER CLAUSE (review P2), not over the statement's whole cue
    # set. Both readers return the tokens a match is spelled with KEYED BY CLAUSE, because
    # a cue is a STRING and one continuity assertion used to take that string out of every
    # clause: measured on "The support target has not changed, and it is not 24 hours for
    # enterprise", the second clause's denial disappeared and the pair was refused with
    # `continuity_refused=['not changed']` — "nothing was replaced" — while a stated denial
    # went unrepresented.
    #
    # ⛔ AND IT IS READ FOR BOTH SIDES (review cycle 2, measured). A cue owns its tokens
    # wherever it is stated, and `a`'s `no different` is a continuity assertion on the EARLIER
    # side, not a denial of the later one — with `a`'s claims withheld, its own cue tokens
    # read as denials and blocked the state leg on pairs that superseded before this change.
    # The read on `a` is TOKEN OWNERSHIP ONLY; the DIRECTIONALITY above still holds, and `a`'s
    # markers and cues are never consulted as evidence about `b`.
    #
    # The `& (cue_a | cue_b)` is the bar this leg always had: a token that is a cue in the
    # statement-level read is still a denial, and the per-clause read can only take tokens
    # back that a cue in that clause claims, never add a token the bar did not already have.
    # ⛔ AND IT IS READ ONLY WHEN `a` STATES A REFUTATION CUE (measured cost, review cycle
    # 3): 13 of 108 eval statements carry one, so this skips ~88% of the pairs (per-pair
    # triage measured +21% without the gate; the two calls themselves are 43 µs per pair, and
    # the readers' own `_statement_carries` scan rides with them). ⛔ THE ARGUMENT IS
    # CONSERVATISM, not containment (review cycle 5, measured): with no `a` claims withheld
    # nothing, `denial` can only be LARGER — the gate can only keep more denial tokens, never
    # lose one. It is NOT that `_unclaimed_denials(a, claims={})` is a subset of `cue_a`: the
    # two read different token views (the bar strips stopwords, the clause read does not), so
    # a `not`+`only` collocation reads as a cue in one and not the other, 12 of 4,006 statements
    # measured. That mismatch is why the intersection with `cue_a` is the bar.
    a_claims = (_claims_merged(
        _change_markers_in(a.get("content"), anchor=shared_answer_vocab)[1],
        _continuity_cues_in(a.get("content"), anchor=shared_answer_vocab)[1])
        if cue_a else {})
    b_claims = _claims_merged(marker_claims, continuity_claims)
    denial = ((cue_a | cue_b)
              & (_unclaimed_denials(a.get("content"), claims=a_claims)
                 | _unclaimed_denials(b.get("content"), claims=b_claims)))
    # ⛔ THE CONTINUITY BAR IS “**b** DENIES NOTHING”, NOT “the pair denies nothing”
    # (review cycle 6, MEASURED). The refusal below is a claim about the REPLACING statement
    # ("it carries a continuity cue, so it does not replace anything"), so an unrelated denial
    # in the EARLIER statement must not silence it: with the pair-wide `denial` gating this
    # branch, `a="The battery is not replaceable."` / `b="The battery has not changed."` reached
    # the rung and a decider answering `contradiction` minted a NAND (base wrote nothing) — a
    # fabrication, because `b` never denied anything. `denial` stays PAIR-wide for `state_leg`,
    # where it belongs: a supersession is a claim about both statements.
    denial_in_b = cue_b & _unclaimed_denials(b.get("content"), claims=b_claims)
    # ⛔ THE NUMERALS A CONTINUITY CLAUSE STATES THAT THE EARLIER CLAIM DOES NOT — recorded in
    # the refusal's evidence, NOT used to decide (review of 57565a6d1f, P2; see
    # :func:`_cue_clause_states_another_value` for why releasing the refusal was measured and
    # withdrawn). Read only when a cue matched — a small minority of the pack's statements
    # carry one — so the extra clause read rides on the rare path. ⚠️ NO COUNT IS PINNED HERE:
    # the honest figure depends on the anchor it is measured at (statement-level, the eval
    # pack's own pairs, the production b-side), and a quoted statistic that drifts with the
    # anchor is worse than none.
    another_value_in_b = (_cue_clause_states_another_value(
        b.get("content"), claims=continuity_claims, earlier=a_tokens)
        if continuity else frozenset())
    same_source = (bool(change_marker) or bool(continuity)) and _same_source(a, b, scope)
    state_leg = bool(change_marker) and not denial and same_source
    # ⛔ A CONTINUITY ASSERTION NEEDS NO CHANGE MARKER TO REFUSE (#15645 class (v)): *"the
    # support target is 24 hours with no change"* carries no marker at all, and under the
    # old gate it fell through to the model rung and came back `contradiction`. Continuity
    # is direct evidence that nothing was replaced, so it is decisive on its own — and the
    # `not denial_in_b` term keeps the guard narrow: the REPLACING statement that ALSO denies
    # something (`still 4 hours, not 24`) is decided by the band or the rung, not refused here.
    # ⛔ AND THE REFUSAL IS NOT RELEASED BY A COMPETING VALUE — DELIBERATELY, ON MEASUREMENT
    # (review of 57565a6d1f, P2, and three review cycles of the fix). Releasing it when the
    # cue's clause states another value was implemented and WITHDRAWN: every spelling-level
    # test of "another value" also released a RESTATEMENT, and a released continuity pair
    # reaches a `contradiction`-answering rung and the NAND path — measured, `dispatch_
    # connections` WRITES a NAND where `origin/main` refuses and writes nothing, including
    # over two statements that AGREE ("twenty-four hours" / "unchanged at 24 hours"). The
    # helper docstring lists every shape that broke it. A refusal costs a missed conflict; a
    # release fabricates one, and this module's own record calls the fabricated one strictly
    # worse. What the fix does instead is make the RECORD name the competing value — see the
    # `another_value_in_b` sentence in the evidence below. ⚠️ AND NOT UNCONDITIONALLY: the
    # sentence is chosen only when the numeral is novel against `a_tokens` AND the pair shares
    # answer vocabulary AND the numeral is in the clause the CUE matched; the helper docstring
    # states the fallback shapes. `another_value_in_b` never decides — it only picks a wording.
    continuity_is_evidence = bool(continuity) and not denial_in_b and same_source
    same_answer = answer_a == answer_b
    if same_answer:
        # A RESTATEMENT with high lexical overlap: the pair a similarity
        # threshold flags first, and the one that is NOT a contradiction.
        record |= {
            "verdict": NLI_NEUTRAL, "label": NLI_NEUTRAL,
            "evidence": "the two assertions state the SAME answer to "
                        "this question — a restatement, not a "
                        "contradiction"}
        stats["scope"] += 1
    elif localised:
        record |= {
            "verdict": NLI_CONTRADICTION, "label": NLI_CONTRADICTION,
            "evidence": ("one answer with a one-sided refutation "
                         f"({sorted(cue_tokens)}): the remainders are the "
                         f"same ({sorted(answer_a - cue_tokens)}), so the "
                         "two sides cannot both be true")}
        stats["scope"] += 1
    elif _attribution_decides(record, a, b, scope, stats):
        # ── the ATTRIBUTION leg (#15646): what is each claim ABOUT? ─────────────
        # ⛔ ONE guard, and the reason it is here rather than in the rung: the measured
        # failure was the rung writing a CONTRADICTION for *"Alice said the office is in
        # Lisbon"* / *"the office is in Porto"*, so the property must gate the decision
        # and not only a deterministic band. `_attribution_decides` fills `record`
        # (verdict/band/rung/evidence) and answers False when neither side is a report and
        # no side is hedged — so an ordinary assertion pair still reaches the bands and the
        # rung untouched, and no verdict a band had already decided is overruled.
        # ⛔ AND IT SITS BEFORE THE STATE LEG, not after it (corrected after review). The
        # state leg is an INFERENCE from a change marker on one side; attribution knows the
        # two SOURCES, and two different sources never replace each other (#14924's owner
        # ruling). After the state leg, a pair it decided was out of attribution's reach, so
        # `"the 2024 lease says the office is in Lisbon"` / `"the 2026 lease NOW says the
        # office is in Porto"` was recorded as a REPLACEMENT — the one thing the ruling
        # forbids. ⚠️ Where the reporting side is a DIFFERENT source the leg answers; where
        # the other side is a change argument about ONE source the leg DEFERS
        # (`_identities_distinct`), because *logic contradicts, state supersedes*.
        #
        # ── ORDER against #15645's continuity refusal, and WHY ──────────────────────────
        # ⛔ BOTH guards run; neither replaces the other, and this `elif` chain is the whole
        # of their interaction. The order is
        #     attribution (#15646)  →  continuity refusal (#15645)  →  state leg  →  rung
        # and it is stated here because a pair CAN satisfy both legs, so the order is a
        # decision and not an accident of how the merge happened to fall out.
        #
        # 1. THE TWO LEGS READ DIFFERENT EVIDENCE, so they are not alternatives for one
        #    question. This leg reads SOURCE IDENTITY and CLAIM TYPE (hedge / report /
        #    assertion); the `continuity_is_evidence` arm below reads a CONTINUITY CUE in
        #    `b` scoped to the pair's shared answer vocabulary.
        #
        # 2. ATTRIBUTION DEFERS ON A CHANGE ARGUMENT IN TWO SHAPES, and ONLY THE SECOND is
        #    conditional on framing. ⛔ BOTH ARE GATED ON THE TWO SIDES NOT BEING DEMONSTRABLY
        #    DISTINCT SOURCES: where they are, the identity test decides first and the report
        #    arms below answer — which for two authoritative records can be a `contradiction`,
        #    i.e. a NAND between two REPORTS rather than between two values held at different
        #    times. Otherwise `attribution_decision` returns `None` when:
        #      (i) `b` argues a change, the pair carries NO refutation cue, and the sources are
        #          not demonstrably distinct. This one is UNCONDITIONAL on framing — a FRAMED
        #          pair that argues a change still defers, because the state leg owns it, and
        #          that is deliberate. ⚠️ NAMED RESIDUAL, not covered by 3's safety argument:
        #          it means a FRAMED pair where the later side argues a change
        #          (*"Alice said the office is in Lisbon"* / *"the office is now in Porto"*)
        #          is handed to the state leg and can SUPERSEDE the report. That is the
        #          #14924 division (*logic contradicts, state supersedes*) applied to a
        #          change argument, it writes no NAND, and it is PRE-EXISTING — not a
        #          property this ordering establishes or protects;
        #      (ii) a change is barred by a REFUTATION CUE on either side — read on PRESENCE
        #          from `_refutation_cues_in`, so a cue inside a non-refuting collocation
        #          (`not only`) is already dropped, and NOT as the claim-subtracted denial
        #          the state leg's own bar uses, so a marker's own `no longer` bars here too —
        #          AND the pair is framed by NOTHING: no source on either side and no
        #          anonymous report either. Here framing DOES decide: where a source frames a
        #          barred change — or an anonymous report does, meaning one whose identity is
        #          not TYPED (a passive, an unstated subject, a phrase longer than the identity
        #          window, a phrase that runs past a reporting predicate) — the leg answers
        #          `NEUTRAL` instead of deferring (review 17, measured — deferring there handed
        #          *"the contract says the fee is not capped"* / *"… now says … capped"* to the
        #          rung, which wrote a NAND between two values that hold at different times).
        #    What the deferral buys is stated and measured: without shape (ii)'s unframed arm
        #    the leg answered `neutral` on *"Support is no longer 24 hours … it is now 8
        #    hours"* — 9/10 replacements with the arm unconditional, 10/10 with it.
        #    ⛔ MEASURED, and the reason this ordering is safe: no verdict `origin/main`
        #    reached by WRITING is lost here — not one.
        #
        # 3. WHERE BOTH APPLY, ATTRIBUTION WINS THE VERDICT AND THE LABEL — its evidence is
        #    more specific (who said it, and is it reported speech) where the refusal is an
        #    inference from a cue. ⛔ THE SCOPE OF THAT SAFETY CLAIM IS EXACTLY:
        #    "when this leg ANSWERS, every arm that is not a CONTRADICTION writes nothing"
        #    (`neutral`), which is the same commitment the refusal makes (`held`, nothing
        #    written) — so on the pairs this leg ANSWERS the two legs disagree only about the
        #    RECORDED REASON. It is NOT a claim about the pairs this leg DEFERS (see the
        #    residual in 2(i)), which are the state leg's to decide.
        #
        # 4. THE ONE WRITE-SIDE OVERLAP, stated rather than hidden: this leg can answer
        #    `contradiction` where the continuity arm would have refused, because a
        #    continuity cue in `b` does not by itself bar a NAND between two REPORTED
        #    contents that deny each other — the refusal exists to stop a REPLACEMENT being
        #    inferred, not to silence a denial. ⚠️ MEASURED ON THE MERGED 83-CASE CORPUS AND
        #    IT IS EMPTY: all six pairs this leg turns from `held` to `contradiction`
        #    (`report-002/003/007/009/010/020`) carry ZERO continuity cues in `b`, so no pair
        #    is decided here that the refusal would have taken. The direction is stated so a
        #    future case in that overlap is recognisable as an attribution NAND rather than a
        #    #15645 refusal; what will catch it is the no-model path's `0` false alarms in the
        #    eval (the armed rows' two are the aesthetic `subjective-*` pairs the #14924 ruling
        #    calls correct), and `TestTheTwoGuardsCompose`'s overlap row pins WHICH LEG WINS
        #    a pair both can take (attribution `neutral` where the refusal would have been
        #    `held`, with the counterfactual measured in the same test).
        pass
    elif continuity_is_evidence:
        # ── the STATE leg, REFUSED by a continuity assertion (#15630, widened by #15645)
        # ⛔ AFTER the stated-denial band, and NOT gated on the absence of negation cues any
        # more — because one of the spellings that must be refused carries one (#15645 class
        # (v)). Being after the band is not enough on its own: the band only decides a pair
        # it can LOCALISE, so "the battery is replaceable" / "it has now been sealed, so it
        # is not replaceable" falls through to here. The `denial_in_b` term in
        # `continuity_is_evidence` is what keeps this narrow: a REPLACING statement that denies
        # something AND asserts continuity somewhere is decided by the band or the rung, not
        # refused here — and a denial in the EARLIER statement does not silence the refusal,
        # because the refusal is a claim about `b` (review cycle 6, measured: it did, and a
        # `contradiction`-answering decider then minted a NAND over a pair where `b` denied
        # nothing).
        #
        # ⛔ A CONTINUITY ASSERTION IS EVIDENCE — the statement itself says nothing changed —
        # while this leg is an inference from a marker. Measured on the pre-fix leg: "The
        # support target is 24 hours for all tiers" / "…is unchanged in substance but now
        # also covers enterprise accounts" superseded the first claim on the token `now`
        # alone, closing its interval and marking the stale value live — a replacement the
        # second statement explicitly denies.
        #
        # ⛔ THE REFUSAL IS DECISIVE, and it does NOT hand the pair to the model rung
        # (review, measured). The caller offers `list(NLI_LABELS)`, whose closed choice has
        # no wall for "this pair asserts no change", so a refused pair was answered
        # `contradiction` there — and a contradiction WRITES A NAND, which moves the older
        # claim's belief, making the outcome strictly worse than the false supersession
        # this refuses. ⛔ THAT IS EXACTLY THE HARM #15645 class (v) MEASURED on the
        # SPELLED-OUT negations, which the old negation gate kept out of this branch
        # entirely: `"…has not changed …"`, `"…is no different"` and `"…no change"` were
        # `held` with no decider and `contradiction` (+ a NAND row) with one. Gating the
        # DECISION, not just the band, is what closes it: :data:`NEGATED_CHANGE_WORDS` makes
        # the continuity assertion visible to this branch, the cue consumes its own `not`
        # (`continuity_claims`, per clause), and `test_a_continuity_assertion_never_writes_a_nand`
        # drives a decider that answers `contradiction` to prove it is never asked.
        #
        # ⚠️ WHAT A REFUSAL COSTS, stated exactly: NOTHING INCREMENTAL on the veto path —
        # the supersession it replaces also made `writes_nand` False, so the pair was already
        # in `held_pairs` and `veto_held_operators` already refused a model-declared NAND on
        # it. But "writes nothing" is not "costs nothing": a refusal DROPS a true replacement
        # and leaves the earlier claim's interval open. That is why the cue is now read
        # against the pair's shared answer (#15645 (ii)/(iii)): the three pairs that
        # superseded correctly before #15630 and were refused by it are REACHED again, so
        # this branch no longer fires on a continuity clause about another subject or another
        # attribute.
        #
        # ⛔ THE SEVEN CLASSES ON #15630 (comment 7541806855) AND WHAT CLOSES EACH — stated
        # here so the next reader does not have to re-derive them, and measured in
        # `evals/claim-relations` (cases `continuity-001` … `continuity-013`):
        #   (i) MARKER SCOPE — `_change_markers_in` reads a marker only from a clause that
        #       carries the pair's shared-answer vocabulary, so "…is 24 hours for all tiers
        #       and now everyone is happy" no longer supersedes (`continuity-001`). A
        #       SUBJECT-ELIDED clause that substitutes a VALUE is still read, so "…Now it is
        #       48" supersedes (review P1; pinned by
        #       `test_the_ELIDED_continuation_INHERITS_the_topic`, not by a pack case —
        #       the class is measured here and the pack's thirteen rows are unchanged).
        #  (ii) CLAUSE SCOPE — `_continuity_cues_in` reads the cue through
        #       `_clause_carries` against that same anchor, so "The battery is now sealed,
        #       and the housing is still aluminium" and "Support is now 4 hours and the price
        #       stays at $10" supersede again (`continuity-002/003`).
        # (iii) HOMONYMS — the verb-position test in `_continuity_candidates` (`still` needs a
        #       copula/auxiliary before it; the verb cues refuse a determiner), so "the
        #       distillery's still now runs 500 litres an hour" supersedes again
        #       (`continuity-004`). ⚠️ Residual: a homonym that survives both the position
        #       test and the clause scope is not covered.
        #  (iv) INFLECTION — `CONTINUITY_STEMS` × a closed suffix space, so "has been
        #       remaining at 24 hours" is the continuity claim it is (`continuity-005`).
        #   (v) SPELLED-OUT NEGATION — `NEGATED_CHANGE_WORDS`, and the decisive branch below
        #       (`continuity-006/007/008`).
        #  (vi) CONTRACTIONS — expanded at TOKENISATION (`CONTRACTIONS` + the general `n't`
        #       arm), so "hasn't changed" is "has not changed" for EVERY cue reader
        #       (`continuity-009/010`).
        # (vii) `no longer` — its own tokens are subtracted from the negation bar per clause
        #       (`_unclaimed_denials`), so the marker reaches the leg it was declared for
        #       (`continuity-011`).
        # ⚠️ STILL OPEN, named rather than tidied away: the homonym residual in (iii); an
        # elided clause whose novel value is not a numeral (:func:`_states_a_value`); an
        # anaphor whose STATEMENT has no clause about the pair either — there is then no
        # topic to inherit; and ⚠️ class (i) ITSELF, closed only for an addition that
        # names NO pair vocabulary: *"Support is 24 hours."* / *"Support **now** covers the
        # EU."* still supersedes on BOTH this tree and the pre-fix one, because the anchor
        # branch of `_clause_carries` answers before any value test. The first three are recall
        # losses in the refusal direction; the fourth is a false supersession, filed as its own
        # issue (`#15663`) rather than folded in here — fixing it moves the PLAIN clause read.
        record |= {
            "verdict": "held", "label": None, "band": "held",
            # ⛔ `rung` NAMED EXPLICITLY (review). Without it the record kept the
            # function's initial default (`scope`), which would attribute a refuse-nothing
            # decision to a rung that never answered — the NAND-audit readers in
            # `docs/evidence/14911-nand-audit/` (`enumerate_nand.py`, `classify_nand.py`)
            # carry `rung` onto every row and render it there.
            "rung": "held",
            "continuity_refused": sorted(continuity),
            # ⛔ THE SENTENCE STATES WHAT WAS MEASURED, not the conclusion drawn from it
            # (review of #15630). "the statement itself says nothing changed" is FALSE for a
            # homonym or an other-clause cue — what the matcher established is that a
            # continuity cue occurs in a clause about this pair, which is the whole of the
            # evidence this leg has. ⛔ It also no longer presumes a marker: since #15645 a
            # continuity assertion refuses on its own (`no change` carries none).
            # ⛔ THE SENTENCE NAMES WHAT THE ANCHOR ESTABLISHED (review cycle 3, measured).
            # With an EMPTY anchor there is no shared answer vocabulary, so
            # `_clause_carries` falls back to "any clause" and the cue is NOT shown to be
            # about this pair: *"Support is no longer 24 hours."* / *"The battery is now
            # sealed, and the housing is still aluminium."* is refused, and the record used
            # to assert the cue was "about this pair" — a reason it had not earned. The
            # pair is `held` either way; what changes is whether a NAND-audit reader can
            # trust the sentence. (Gating the REFUSAL on a non-empty anchor instead was
            # measured and rejected: it lets the empty-anchor marker read through and the
            # cross-subject pair SUPERSEDES, which is worse than an unscoped reason.)
            # ⛔ THE SENTENCE IS CHOSEN BY WHAT THE CUE'S CLAUSE ESTABLISHED, in this order:
            # a stated value the earlier claim does not carry (the record must not imply the
            # pair agreed), then a pair-scoped refusal, then the unscoped arm below.
            "evidence": ("the replacing statement carries a CONTINUITY cue "
                         f"({sorted(continuity)}) " + (
                             "about this pair AND STATES A NUMERAL THE EARLIER CLAIM'S "
                             f"TOKENS DO NOT CARRY ({sorted(another_value_in_b)}): held, "
                             "nothing is written, and whether the two CONFLICT is not "
                             "decided here — the cue is decisive, and reconciling values "
                             "needs a comparison this read does not have"
                             if shared_answer_vocab and another_value_in_b else
                             "about this pair, so nothing was replaced — held, and nothing "
                             "is written"
                             if shared_answer_vocab else
                             "and the pair shares no answer vocabulary to scope it to, so "
                             "the refusal is recorded as unscoped — held, and nothing is "
                             "written")),
        }
        stats["held"] += 1
    elif state_leg:
        # ── the STATE leg (#14924) ─────────────────────────────────────────
        record |= {
            "verdict": NLI_SUPERSEDE, "label": NLI_SUPERSEDE,
            "band": "change", "rung": "change",
            # ⛔ THE CLAUSE DESCRIBES THE ARM THAT ACTUALLY FIRED. `_same_source` admits
            # two shapes — both sides naming the SAME source, and NEITHER side naming one
            # (a single-capture ASSUMPTION) — and this string used to assert the first on
            # both, telling an auditor a sameness was MEASURED when the row carried
            # nothing to measure (#15108 review, P3).
            "evidence": (f"the second statement is a STATE CHANGE, not a denial — it "
                         f"carries {sorted(change_marker)} "
                         f"{_source_standing(a, b)}, so it replaces the earlier value "
                         "instead of contradicting it"),
        }
        stats["supersede"] = stats.get("supersede", 0) + 1
    else:
        offered = list(NLI_LABELS)
        answer, rung, choice = _ask(
            # ⛔ Section-qualified: indices restart per section, so a points pair
            # and an events pair both read `nli:0-1` and ONE answer was applied
            # to both questions.
            f"nli:{a.get('section')}:{a.get('index')}-"
            f"{b.get('section')}:{b.get('index')}",
            f"A: {a.get('content')}\nB: {b.get('content')}",
            offered, decider=decider, escalate=escalate)
        record["choice"] = choice
        record["rung"] = rung
        if answer is None:
            record |= {
                "verdict": "held", "label": None, "band": "held",
                "evidence": ("the scope test is inconclusive and the "
                             "triage returned no label — reported as "
                             "unresolved, never as a clean negative")}
            stats["held"] += 1
        elif answer == NLI_CONTRADICTION and record.get("cardinality") == "many":
            # ⛔ A RELATION'S `cardinality` IS NOT A SLOT'S CARDINALITY — RECORDED, NOT
            # DECIDED ON (#14978 review round 4, finding 2 — P1).
            #
            # The declaration this reads (`decomposesInto dev:epic -> dev:issue
            # one_to_many`) describes an EDGE's arity: one epic decomposes into many
            # issues. It says nothing about whether an epic's `deliveryDate` slot can
            # hold two values. The bridge here is the pair's entity KINDS, so the
            # downdgrade fired for EVERY pair whose two rows happened to be about those
            # two kinds. Measured: a genuine Q3-vs-Q4 delivery conflict on epic+issue
            # became `neutral / declared-many`, and because `held_pairs` includes
            # neutrals the extraction arm's NAND was then VETOED — the conflict was
            # recorded NOWHERE, silently.
            #
            # The repo already draws this line in the sibling module: `slot_cardinality`
            # in `declared_constraints` answers the SLOT question from the CONSTRAINT
            # side, and its docstring says so in these words — *"`cardinality` on a
            # **relation** is a different declaration … This function reads the
            # CONSTRAINT side, which is the one that decides whether two values of a
            # slot can coexist."* Reading the relation side as the decision contradicts
            # that, and the measurement above shows the contradiction is not academic.
            #
            # So the resolved value stays on the record as a MEASURED SIGNAL a reader
            # and an eval can grade, and the verdict keeps what the evidence said. A
            # model answer is not overruled on a category error.
            # ⚠️ THIS DOES NOT CLOSE THE SLOT QUESTION, and an earlier cut of this
            # comment wrongly implied it did (#14978 review round 5):
            # `slot_cardinality` (the CONSTRAINT-side reader) has NO caller at all
            # outside the unit tests — `rg` finds it under `tests/` only, not in
            # `evals/claim-relations` as an earlier cut of this comment said (corrected
            # #14978 review round 42) — so a pack declaring a slot `singleOwner`/`exclusive`
            # still does not suppress anything on the capture path. That gap is recorded
            # as remaining work, not claimed as done.
            record |= {
                "verdict": answer, "label": answer, "band": "choice",
                "cardinality_hint": "many",
                "evidence": (f"triage answered {answer} at the {rung} rung; the pack "
                             f"declares the RELATED EDGE many-valued "
                             f"({_slot_source(scope)}), which is recorded as a hint "
                             "and does NOT overrule the answer — an edge's arity is "
                             "not this slot's arity")}
            stats[rung if rung in ("jev", "escalated") else "jev"] += 1
        else:
            record |= {
                "verdict": answer, "label": answer, "band": "choice",
                "evidence": f"triage answered {answer} at the {rung} rung"}
            stats[rung if rung in ("jev", "escalated") else "jev"] += 1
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


def dispatch_connections(
    embed_list: Mapping,
    *,
    decider: Callable[..., Any] | None = None,
    escalate: Callable[[str, str, Sequence[str]], str | None] | None = None,
    declared: Mapping[str, Sequence[tuple[str, str]]] | None = None,
) -> dict:
    """Run all five type-dispatched searches over ONE batch.

    Returns::

        {
          "relations":  [ {src, dst, predicate, semantics?}, … ],   # append to
                        # the capture's relations — the EXISTING row shape
          "operators":  [ {src, dst, op_type, target_edge?, strength?}, … ],
          "decisions":  [ per-connection record: family, band, rung, evidence ],
          "nand":       [ per-pair NLI verdict + cosine baseline ],
          "stats":      { per-family band counts, cost, truncations, … },
          "warnings":   [ … ],
        }

    ⛔ Neither list can contain a predicate the packs do not declare: the relation
    rows come from :func:`admissible_predicates` (declared-only) and the operator
    rows are the fixed operator vocabulary (``IMPL``/``NAND``/``MITIGATES``), which
    is ONTOLOGY §2's own set and not a predicate at all.

    Never raises: a dispatch failure must not lose a capture. A failure is
    reported in ``warnings`` and the caller keeps its un-dispatched capture
    (the pre-stage-3 behaviour — a quality regression, not a correctness one).
    """
    warnings: list[str] = []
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
    }
    if declared is None:
        declared = declared_relation_pairs()
    if declared is None:
        warnings.append(
            "connection dispatch: the packs' declared relations could not be "
            "read, so no connection was proposed — a dispatch must not invent "
            "the vocabulary it is constrained by")
        return {"relations": [], "operators": [], "decisions": [], "nand": [],
                "stats": stats, "warnings": warnings}
    try:
        entities = batch_entities(embed_list)
    except Exception as exc:  # noqa: BLE001, RUF100 — never block a capture
        warnings.append(
            f"connection dispatch: the batch's entity rows could not be read "
            f"({type(exc).__name__}: {exc}) — no connection was proposed for "
            "this capture")
        return {"relations": [], "operators": [], "decisions": [], "nand": [],
                "stats": stats, "warnings": warnings}
    stats["entities"] = len(entities)
    if not entities:
        return {"relations": [], "operators": [], "decisions": [], "nand": [],
                "stats": stats, "warnings": warnings}
    per_family: dict[str, int] = {}
    decisions: list[Connection] = []

    for family, fn in (
        (FAMILY_PART_OF, lambda: _dispatch_part_of(
            embed_list, entities, containment_declarations(declared),
            decider=decider, escalate=escalate, stats=stats)),
        (FAMILY_DECLARED, lambda: _dispatch_declared(
            embed_list, entities, declared, decider=decider,
            escalate=escalate, stats=stats)),
        (FAMILY_IMPL, lambda: _dispatch_impl(
            embed_list, entities, decider=decider, escalate=escalate,
            stats=stats)),
        (FAMILY_MITIGATION, lambda: _dispatch_mitigation(
            embed_list, entities, decider=decider, escalate=escalate,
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
            scopes, decider=decider, escalate=escalate,
            constraints=constraints)
    except Exception as exc:  # noqa: BLE001, RUF100 — never block a capture
        warnings.append(
            f"connection dispatch: nand search failed ({type(exc).__name__}: "
            f"{exc}) — that family contributed no connection to this capture")
        nand_verdicts, nand_stats = [], {}
    stats["nand"] = nand_stats
    stats["cost_usd"] += float(nand_stats.get("cost_usd") or 0.0)

    relations: list[dict] = []
    operators: list[dict] = []
    for conn in decisions:
        if conn.family == FAMILY_NAND:
            continue
        if conn.band == "held" or not conn.predicate:
            stats["bands"][conn.family]["held"] += 0
            continue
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
        stats["bands"][FAMILY_NAND][verdict.get("band") or "scope"] = (
            stats["bands"][FAMILY_NAND].get(verdict.get("band") or "scope", 0)
            + 1)
    for key in ("held",):
        stats["bands"][FAMILY_NAND][key] = nand_stats.get(key, 0)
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
