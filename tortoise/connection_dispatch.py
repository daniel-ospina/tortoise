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
#: negation bar — the member could never fire here. That pair therefore never supersedes
#: (the #15630 harm does not occur for it); what it does do is reach the model rung, and
#: that path is named as a residual rather than silently joined to this set.
CONTINUITY_CUES: frozenset[str] = frozenset({
    "unchanged", "nothing changed", "still", "remains", "remain", "remained",
    "stays", "stay", "stayed", "as before", "unaffected",
})
#: ⚠️ The past-tense members (``remained``, ``stayed``) are here because the first cut
#: matched base forms only, and *"has remained 24 hours … but now also covers
#: enterprise"* superseded (measured in review) — the reported defect one inflection
#: away. ⛔ This is a DECLARED LIST, not a stemmer: an inflection outside these forms is
#: not covered, and growing the list toward one is the widening this constant refuses.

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
    "reported", "reports", "claimed", "claims", "noted", "notes", "wrote",
    "writes", "mentioned", "mentions", "confirmed", "confirms", "indicated",
    "indicates", "recorded", "records", "declared", "declares", "asserted",
    "asserts", "testified", "testifies", "estimated", "estimates", "argued",
    "argues", "warned", "warns", "specified", "specifies", "believed", "believes",
})
#: ⛔ ``added`` / ``adds`` were in the first cut and are OUT (review, measured): they are
#: ordinary verbs — *"the committee added a condition"* added a condition, it reported
#: nothing — and admitting them typed a plain assertion as a report of the committee.

#: ⛔ THE FRAME MUST BE THE MAIN CLAUSE'S VERB, and this is the declared proxy: a copula or
#: an auxiliary BEFORE the reporting predicate means the predicate is SUBORDINATE, so the
#: attribution belongs to a nested clause and says nothing about what the whole statement
#: is about. Measured (review, this reddened a shipped test): *"The target is now 8 hours,
#: as the earlier note said before the update"* was typed as a REPORT of *"the earlier
#: note"* — because `said` sits in a trailing clause — and the state change it carries was
#: then refused. An attribution in a subordinate clause attributes ANOTHER statement's
#: content; it is not this statement's frame.
_MAIN_CLAUSE_GUARD: frozenset[str] = frozenset({
    "is", "are", "was", "were", "am", "be", "been", "being",
    "has", "have", "had", "do", "does", "did", "will", "would", "shall",
    "can", "could", "may", "might", "must", "should",
})

#: The frames in which the source FOLLOWS the frame instead of preceding a verb
#: (``according to the 2024 lease, …``). Matched as consecutive tokens; the source
#: phrase is the run after the frame's own end (``to``).
REPORT_SOURCE_FRAMES: tuple[tuple[str, ...], ...] = (("according", "to"),)

#: The words that END a source phrase — function words, determiners, auxiliaries and
#: pronouns. A source is a NOUN PHRASE, so the scan walks back from the predicate until
#: one of these, and the phrase it collects is the identity carried on the typed claim
#: (``2024 lease`` / ``alice``).
_ATTRIBUTION_BOUNDARY: frozenset[str] = frozenset({
    "a", "an", "the", "of", "by", "in", "on", "at", "to", "and", "or", "but",
    "that", "which", "from", "for", "with", "after", "before", "if", "when",
    "while", "because", "so", "as", "was", "were", "is", "are", "been", "being",
    "has", "have", "had", "will", "would", "can", "could", "may", "might",
    "must", "should", "did", "does", "do", "not", "no", "also", "then", "its",
    "his", "her", "their", "our", "my", "your", "this", "these", "those", "it",
    "he", "she", "they", "we", "you", "i", "who", "whom", "whose", "than",
    "into", "over", "under", "via", "about", "per",
})

#: The determiners a source phrase may begin with once the frame has been read
#: (``according to **the** 2024 lease``): skipped, not collected — the identity is what
#: remains.
_DETERMINERS: frozenset[str] = frozenset({
    "the", "a", "an", "its", "their", "our", "his", "her", "this", "those", "these",
})

#: The source nouns that name an authoritative RECORD — a document that speaks for the
#: fact it records — as opposed to a VOICE (a person, an utterance). ⛔ This is the one
#: distinction the owner ruling needs (two records disagreeing about one fact is a
#: CONFLICT, never a replacement; two voices disagreeing is the sources' disagreement and
#: nothing is recorded), and it is a TYPE, not a suspicion: membership says what KIND of
#: thing the source is, and the graph's own declared kind (``legal:contract`` and friends,
#: :data:`RECORD_KIND_BASES`) is read FIRST — this list is the fallback for a batch that
#: declares no kind for its source. ⛔ A record noun GOVERNED BY A POSSESSIVE OWNER is a
#: VOICE (*"Alice's report"*, *"the manager's statement"*): the authority is the owner's, and
#: reading only the noun typed two people's accounts as records and wrote a NAND between
#: them (measured, #15646 review 3).
RECORD_NOUNS: frozenset[str] = frozenset({
    "lease", "contract", "agreement", "policy", "report", "filing", "invoice",
    "receipt", "deed", "minutes", "memo", "memorandum", "spec",
    "specification", "record", "certificate", "survey", "audit", "ledger",
    "statement", "schedule", "regulation", "rule", "guideline",
    "handbook", "manifest", "registry", "dataset", "spreadsheet",
    "proposal", "statute", "dossier",
    "transcript", "tariff", "catalogue", "catalog",
})
#: ⛔ MEMBERS THAT ARE ALSO ORDINARY NAMES OR WORDS ARE OUT, and the reason is measured
#: (review): ``bill`` / ``log`` / ``act`` / ``order`` / ``notice`` / ``quote`` /
#: ``return`` made *"Bill said the office is in Lisbon"* an AUTHORITATIVE RECORD, which is#: enough for the two-records arm to write a NAND on a person's utterance. The exclusion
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
#: ⚠️ Named residuals of this being a LEXICAL test: the cue is matched ANYWHERE in the
#: statement, REPORTED CONTENT INCLUDED, and that is deliberate — a modal inside a report is
#: the SOURCE's ◇ and ◇P / ◇¬P can both be true, so restricting the read to the claim's own
#: frame wrote a NAND for the differently-framed pair *"the forecast says the fund might
#: return 6%"* / *"according to the forecast, the fund might not return 6%"* (measured,
#: #15646 review 4). The cost of the wide read is a MISS AT THE LEG: a denial spelled with a
#: MODAL abstains — *"the report says the vendor could deliver on Friday"* / *"according to the
#: report, the vendor could not deliver on Friday"* is `neutral` because `could` hedges it, and
#: the SAME pair without a hedge word is a `contradiction` that writes (measured; the pair must
#: differ in FRAME or the band decides it first — see below) — and a MISS is the direction this
#: leg prefers.
#: ⛔ AND THE BAND COMES FIRST: a hedged pair the LOCALISED-REFUTATION band can already decide
#: never reaches this arm, so `rung=scope` still records a contradiction for a same-FRAME
#: modal pair (*"the price might not be 100"* / *"the price might be 100"*) — pre-existing
#: band behaviour, named as a residual, not something this arm can reach.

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


def _content_tokens(text: object) -> list[str]:
    return [t for t in _TOKEN_RE.findall(str(text or "").casefold())
            if t not in _STOPWORDS]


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
    return _TOKEN_RE.findall(str(text or "").casefold())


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

    ⛔ Each token is read through :func:`_bare_word`, because the attribution fold glues a
    closing QUOTATION MARK onto the word: ``＂not＂`` tokenises to ``not'``, which is not a
    :data:`NEGATION_CUES` member, so the cue vanished and a one-sided denial recorded nothing
    — a MISS at the leg, and a false WRITE once an armed rung overruled it (#15646 review 7,
    measured).
    """
    seq = [_bare_word(token) for token in tokens]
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
                  if p in seq}
    return frozenset(found)


def _continuity_cues_in(tokens: Sequence[str]) -> frozenset[str]:
    """The :data:`CONTINUITY_CUES` present in ``tokens`` — the counter-evidence to a
    change marker.

    Same style as :func:`_refutation_cues_in`, and here for the same reason: a cue is
    read off the token SEQUENCE, not a set, because a multi-word cue is ONE cue made of
    ADJACENT tokens (``nothing changed``, ``as before``). ``support is unchanged`` and
    ``nothing here is a change`` are the cue and no cue.

    ⛔ No collocation exceptions are declared, and — corrected after review, measured —
    a hit here is NOT proof of continuity: the cue tokens are HOMONYMS as well as
    assertions (``the distillery's still now runs 500 litres an hour``, ``a stay of
    execution``, ``the remains were reburied``), so a cue can refuse the state leg on a
    pair that really did change. The direction of that error is bounded but NOT free: the
    refusal writes nothing itself, yet `held` joins :func:`held_pairs`, and
    :func:`veto_held_operators` then refuses a model-declared NAND on the same pair (that
    pair was already in the set as a supersession, so the veto is not this refusal's
    doing — the point is that "writes nothing" is not the same as "costs nothing").
    Separating the senses needs the cue's own CLAUSE, which is not built: the match is
    whole-sentence. Filed as residual (iii) on #15630 with the other six, and for a false
    refusal it is not a free outcome: the pair superseded correctly before this change.
    """
    seq = [str(t) for t in tokens]
    found: set[str] = set()
    for cue in CONTINUITY_CUES:
        parts = cue.split()
        width = len(parts)
        if any(seq[i:i + width] == parts for i in range(len(seq) - width + 1)):
            found.add(cue)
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


# ── attribution: the TYPE a claim carries, and the verdict rule (#15646) ───


@dataclass(frozen=True)
class ClaimType:
    """What ONE statement is ABOUT — the typing the verdict rule reads (#15646).

    ``source`` is the identity the claim is about when the statement REPORTS a source's
    content (``alice``, ``2024 lease``), and ``None`` when the statement asserts directly.
    A report's ``core`` is therefore the reported content, not the statement, which is
    what makes it comparable only with another claim about THAT source.

    ``raw_core`` is the SAME tokens in their original spelling, and it exists for one
    question only: whether a substituted token is a typed VALUE (:func:`_value_kind` — a
    quantity, a proper noun, or an identity the graph resolved). Case is the only place
    that evidence lives, and ``core`` is casefolded by design.
    """

    hedged: bool
    source: str | None
    source_class: str
    core: tuple[str, ...]
    raw_core: tuple[str, ...] = ()

    def as_record(self) -> dict:
        return {"hedged": self.hedged, "source": self.source,
                "source_class": self.source_class, "core": list(self.core)}


#: The word pattern attribution reads, CASE-PRESERVING. It is :data:`_TOKEN_RE` one
#: letter-class wider, so the two views tokenise identically and a token index means the
#: same position in both — which is what lets :func:`_value_kind` ask about the spelling
#: of the very token ``core`` holds the fold of.
_RAW_WORD_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9'\-]+")

#: The apostrophes a capture sentence actually arrives with — generated prose and ASR both
#: emit the typographic ones, and a possessor the fold misses is a possessor typed as a
#: RECORD, i.e. a NAND between two people's accounts (#15646 review 3/4, measured: `´`,
#: `‛`, `′`, `‚`, `ʹ` and `＇` all re-created the false write). So the inventory is the
#: repo's OWN: ``extractor_v2._APOSTROPHES``, which learned the same lesson one layer down
#: ("LLM output routinely spells \"don't\" with U+2019"). Duplicated rather than imported
#: because that module is far heavier than this one, and pinned by
#: ``tests/test_14924_nand_constraint.py`` so the two tables cannot drift apart. One glyph is
#: ADDED to that inventory: ASCII `` ` ``. ⚠️ ``extractor_v2``'s negator MODEL already reads
#: it — its clitic rule is codepoint-agnostic, deliberately ("a translate table cannot
#: enumerate the apostrophe inventory") — but its TABLE, which is what is copied here, does
#: not; and the backtick is a common typing of an apostrophe ("don`t") that re-created this
#: false write (measured, #15646 review 4). The pin is therefore a SUPERSET, not an equality.
#: ⛔ ``’`` is ALSO a closing quotation mark, so folding it glues a quote onto the word
#: (`‘2024 lease’` → `lease'`) — which is why the WORD tests strip a trailing mark
#: (:func:`_bare_word`) instead of the fold trying to guess which `’` is which, and why a
#: possessive marker is only read where a governed noun can follow it
#: (:func:`_possessive_owner`).
_WORD_VIEW_APOSTROPHES = frozenset({
    "\u2018", "\u2019", "\u201a", "\u201b",
    "\u02bc", "\u02b9", "\u2032", "\u2035",
    "\uff07", "\u00b4", "\u02be", "\u02bf",
    "\u02c8", "\u055a", "\u05f3", "\uff02",
    "\ua78c", "\u02bb", "\u02bd", "\u02c0",
    "\u02c1", "\u02ca", "\u02cb", "\u02cc",
    "\u02d0", "\u0060",
})
_APOSTROPHE_TABLE = str.maketrans({glyph: "'" for glyph in _WORD_VIEW_APOSTROPHES})

#: Invisible separators a capture can carry where the apostrophe's glue used to be. A
#: zero-width space or a BOM between a name and its clitic is real capture output (the same
#: shape `extractor_v2` documents as *"the format character became a space"*), so it is read
#: as the space it acted as.
_INVISIBLE_SEPARATORS = ("\u200b", "\u200c", "\u200d", "\u2060", "\ufeff")

#: A DETACHED clitic: ``Alice 's``, ``Alice ’ s``, ``Alice\u00a0's`` — one possessive written
#: as two tokens. ⛔ It must be re-glued BEFORE tokenising, because the tokeniser's 2-character
#: floor then drops the bare ``s`` and the noun behind it is typed a RECORD again: measured,
#: this shape wrote a NAND between two people's reports (#15646 review 4).
_DETACHED_CLITIC_RE = re.compile(r"\s*'\s*s\b", re.IGNORECASE)

#: The same clitic with NO apostrophe at all — ``Alice s report``, which is what a dropped
#: glyph leaves behind. The tokeniser's 2-character floor drops the bare ``s``, so without
#: this the noun behind it is a RECORD again (#15646 review 6, measured).
_DETACHED_CLITIC_BARE_RE = re.compile(r"(?<=[A-Za-z0-9])\s+s\b", re.IGNORECASE)


def _fold_apostrophes(text: str) -> str:
    """Fold the apostrophe inventory AND re-glue a clitic that arrived detached."""
    for separator in _INVISIBLE_SEPARATORS:
        text = text.replace(separator, " ")
    text = _DETACHED_CLITIC_RE.sub("'s", text.translate(_APOSTROPHE_TABLE))
    return _DETACHED_CLITIC_BARE_RE.sub("'s", text)


def _bare_word(word: str) -> str:
    """The word without a trailing quotation MARK — ``lease'`` → ``lease``.

    ⛔ The fold above cannot tell a possessive apostrophe from a closing quote, and needs to,
    because the two want opposite things: `_possessive_owner` needs the marker (`tenants'`),
    while every VOCABULARY test needs the WORD (`lease'` is not in :data:`RECORD_NOUNS`,
    `might'` is not in :data:`HEDGE_CUES`, `says'` is not in :data:`REPORT_PREDICATES`, and
    `the'` is not in :data:`_ATTRIBUTION_BOUNDARY` — each of those silently changed a verdict
    before it was stripped: measured, #15646 review 4/6). So every membership test in the
    attribution path strips the trailing mark and the possessive test does not.
    """
    return word.rstrip("'")


def _words(text: object) -> list[str]:
    """The statement's words, in order, casefolded — the view attribution reads.

    ⛔ Not :func:`_content_tokens`: a source phrase is built out of function words
    (``the 2024 lease``) and the boundary that ends it IS a function word, so the
    stopword-stripped view cannot see where the phrase stops.
    ⛔ The apostrophe is folded to the ASCII one first (:func:`_fold_apostrophes`),
    because a tokeniser that splits on the typographic one turns *"Alice’s report"* into
    *"alice s report"* — which is how a possessive owner became a bare ``s`` no reader of
    the phrase could see (#15646 review 3).
    """
    return _TOKEN_RE.findall(_fold_apostrophes(str(text or "")).casefold())


def _raw_words(text: object) -> list[str]:
    """:func:`_words` with its case PRESERVED — see :data:`_RAW_WORD_RE`."""
    return _RAW_WORD_RE.findall(_fold_apostrophes(str(text or "")))


def _run_start(words: Sequence[str], end: int, limit: int | None = None) -> int:
    """Index where the boundary-bounded run ending at ``end`` begins (optionally capped)."""
    start = end
    while start > 0 and _bare_word(words[start - 1]) not in _ATTRIBUTION_BOUNDARY:
        if limit is not None and (end - start) >= limit:
            break
        start -= 1
    return start


#: How many words a VERB-frame source phrase may run to. The boundary set ends a phrase at
#: function words, which is most of the work; this cap bounds the rest, so a run of content
#: words cannot become a whole-clause source IDENTITY.
#: ⛔ It applies to the VERB frame ONLY, and that asymmetry is load-bearing (#15646 review
#: 10, P1). That frame's phrase is a PREFIX ending at the predicate, so the cap can only
#: truncate the OWNER — which :func:`_owner_before` then reads, and which the identity keeps.
#: The prepositional frame walks FORWARDS and its stop index IS the content start, so capping
#: it would read the tail of a long source name as REPORTED CONTENT: measured, that flipped a
#: correct `neutral` into a NAND between two statements that agree.
#: ⚠️ And the phrase cap is not what decides ``record`` vs ``voice`` — the HEAD rule and the
#: OWNER rules do, and both read the whole boundary-bounded run (the owner is recovered into
#: ``owner_context`` at any cap), so the class is cap-independent. Measured both ways before and
#: after the apostrophe-less owner was made head-anchored (#15646 review 10).
_SOURCE_PHRASE_WORDS = 4


def _owner_before(words: Sequence[str], start: int) -> str:
    """The rest of the run BEFORE a source phrase — where a possessive OWNER sits.

    It feeds two things, both in :func:`claim_type`: the possessive test
    (:func:`_source_class`'s ``owner_context``, which decides ``record`` vs ``voice``) and the
    source IDENTITY, which keeps *"alice's very detailed quarterly report"* from truncating
    to the same string as Bob's (#15646 review 4/7).
    ⚠️ It closes THAT shape, not every collision (#15646 review 9, measured): when the owner
    sits outside this run — *"in Alice's case the quarterly report says …"*, or
    *"according to the latest detailed quarterly report from Alice, …"* — the run is empty
    and both sides still share one identity, so a pair about two different reports can read as
    one source contradicting itself. That is the SAME-STRING assumption the same-source arm has
    always made, and it is named in `evals/claim-relations/README.md`, not fixed here.
    """
    return " ".join(words[_run_start(words, start):start])


def _attribution_frame(words: Sequence[str]) -> tuple[str, int, int] | None:
    """``(RAW source phrase, index the reported content starts, index the source starts)``.

    ⛔ The first element is the phrase AS WRITTEN (markers intact), not the identity: the
    IDENTITY is built from stripped words in :func:`claim_type`, and :func:`_source_class`
    needs the markers. Calling it the identity was false for `‘Alice’s report’`, whose phrase
    is `alice's report'` (#15646 review 9).

    Two frames are read, because English has two: the verb frame (*"the 2024 lease
    says …"*, source PRECEDING the reporting predicate) and the prepositional frame
    (*"according to the 2024 lease, …"*, source following it). A predicate with NO
    source before it is not a frame — *"Says a lot about us."* reports nothing — and
    the scan continues rather than typing the sentence on a verb it could not attribute.

    ⛔ Every vocabulary test here goes through :func:`_bare_word`, because the fold glues a
    closing QUOTATION MARK onto the word: ``＂says＂`` tokenises to ``says'``, which is not a
    :data:`REPORT_PREDICATES` member, so the frame was lost and the statement was retyped as
    an assertion about the world — a false WRITE with an armed rung (#15646 review 6).
    """
    for i, word in enumerate(words):
        for frame in REPORT_SOURCE_FRAMES:
            width = len(frame)
            if tuple(_bare_word(w) for w in words[i:i + width]) != frame:
                continue
            j = i + width
            while j < len(words) and _bare_word(words[j]) in _DETERMINERS:
                j += 1
            stop = j
            # ⛔ THE PREPOSITIONAL FRAME IS **NOT** CAPPED (#15646 review 10, P1): this walk
            # runs FORWARDS and `stop` is ALSO the index the reported content starts at, so a
            # cap does not drop the tail of a long source name — it reads that tail as
            # REPORTED CONTENT. Measured: *"according to the audited consolidated financial
            # statements 2024, the fund returned 6%"* / *"… 2025, …"* became a
            # `contradiction` that WROTE, with the "swapped value" being the year inside two
            # DIFFERENT source names, and a one-sided denial after a long source name stopped
            # localising. The verb frame's cap is safe because it truncates a PREFIX (the
            # owner, which `_owner_before` recovers); this one would truncate into the
            # content.
            while stop < len(words) and _bare_word(words[stop]) not in _ATTRIBUTION_BOUNDARY:
                stop += 1
            # ⛔ The phrase is returned RAW, markers and all: :func:`_source_class` needs the
            # apostrophe to see a possessive (`tenants'` vs `tenants`), and it strips the mark
            # itself where a VOCABULARY test needs the word. Stripping here instead made the
            # `s'` branch of :data:`_POSSESSIVE_RE` unreachable from the only caller
            # (#15646 review 8, measured: `the tenants' 2024 report` was a RECORD). The
            # IDENTITY is stripped in :func:`claim_type`, so `‘Alice’s report’` and
            # `Alice's report` still compare equal (#15646 review 7).
            phrase = " ".join(words[j:stop])
            if phrase:
                return phrase, stop, j
        if _bare_word(word) in REPORT_PREDICATES:
            if any(_bare_word(earlier) in _MAIN_CLAUSE_GUARD for earlier in words[:i]):
                # A copula/auxiliary scopes over it ⇒ subordinate clause ⇒ NOT this
                # statement's frame (see `_MAIN_CLAUSE_GUARD`).
                continue
            start = _run_start(words, i, _SOURCE_PHRASE_WORDS)
            phrase = " ".join(words[start:i])
            if phrase:
                return phrase, i + 1, start
    return None


#: A possessive-marked word governs the phrase it sits in — ``Alice's report``, ``the
#: manager's statement``. :func:`_fold_apostrophes` is the ONE normalisation point, so the
#: words reaching this test always carry the ASCII ``'``.
_POSSESSIVE_RE = re.compile(r"(?:'s|s'|')$")


def _possessive_owner(words: Sequence[str], *, governed_after: bool = False) -> bool:
    """Does a possessive owner govern the source — ``alice's report``, ``tenants report``?

    ⛔ THE AUTHORITY OF A POSSESSED RECORD IS ITS OWNER'S (#15646 review 3, P1), and the
    noun list could not see past the noun: ``Alice's report says Lisbon`` / ``Bob's report
    says Porto`` typed BOTH sources ``record``, so two people's accounts took the
    two-records arm and wrote a NAND — a false write, with no model involved, from the
    shipped path (measured). A person is a voice, and *"Alice's report"* is that person's
    account; the arm the eval README states (two voices → nothing) is this sentence with
    one more noun.

    ⚠️ This only ever LOWERS a phrase from ``record`` to ``voice``, i.e. towards a MISS,
    which is the direction this leg prefers over a false NAND — it cannot mint a write of
    its own. The graph's declared kind still wins (:func:`_source_class` reads it first).

    ⛔ A MARKER ON THE LAST WORD GOVERNS NOTHING *inside its own run* (#15646 review 4): a
    possessive's possessed noun FOLLOWS it, so ``tenants' report`` (marker mid-phrase) is a
    possessive while ``‘The 2024 minutes’ say`` (marker last, the next word is the PREDICATE)
    is a QUOTED plural record noun — otherwise the letter `s` decided whether a quoted record
    was a record. ``governed_after=True`` states the opposite case, for the run BEFORE a
    source phrase, where the governed noun sits OUTSIDE this run.

    ⛔ AND THE APOSTROPHE-LESS SHAPES COUNT TOO (#15646 review 6, measured): ASR and hurried
    generation write ``the tenants report`` and ``Alices report``, and a plural-looking word
    directly in front of a record noun is that noun's owner often enough that reading it as a
    RECORD wrote the very NAND this rule exists to remove. It is a MISS when it is not one
    (``the records report``) — the safe direction.
    """
    # ⛔ The apostrophe-less owner is read against the run's HEAD as well as its immediate
    # neighbour, so the rule does not depend on how long the phrase is: at a larger phrase cap
    # *"alices very detailed quarterly report"* keeps its owner INSIDE the run, where an
    # immediate-neighbour test finds `very` and falls through to the head — re-enabling the
    # NAND the owner rule exists to remove (measured, #15646 review 10). A word on the LAST
    # slot is still not an owner (`‘The 2024 minutes’ say` is a quoted plural RECORD noun): an
    # owner has something behind it.
    head_is_record = any(_bare_word(word) in RECORD_NOUNS for word in words[-2:])
    for index, word in enumerate(words):
        if _POSSESSIVE_RE.search(word) and (governed_after or index + 1 < len(words)):
            return True
        bare = _bare_word(word)
        if not (bare.endswith("s") and bare.isalpha()) or index + 1 >= len(words):
            continue
        # ⛔ The head fallback applies to the RUN'S FIRST WORD only: an owner precedes its
        # noun phrase, while a plural word INSIDE one is a modifier
        # (*"the north tower facilities management report"* is ONE record — reading
        # `facilities` as an owner lost a real one-sided denial, measured, #15646 review 10).
        if index == 0 and head_is_record:
            return True
        if _bare_word(words[index + 1]) in RECORD_NOUNS:
            return True
    return False

def _owner_of_record(owner_words: Sequence[str], phrase_words: Sequence[str]) -> bool:
    """Does ``owner_words`` own the record ``phrase_words`` names?

    ⛔ The apostrophe-less branch of :func:`_possessive_owner` needs the noun the owner
    governs, and in the run BEFORE a source phrase that noun is OUTSIDE the run — so the
    owner is tested against the phrase's HEAD here. Without it, a bare plural owner pushed
    out of the phrase by the word cap wrote the NAND again
    (*"Alices very detailed quarterly report"*, #15646 review 8, measured).
    """
    if not owner_words:
        return False
    if not any(_bare_word(word) in RECORD_NOUNS for word in phrase_words[-2:]):
        return False
    last = _bare_word(owner_words[-1])
    return last.endswith("s") and last.isalpha()


def _source_class(source: str | None,
                  kinds_by_name: Mapping[str, str] | None = None,
                  *, owner_context: str | None = None) -> str:
    """``record`` (authoritative) / ``voice`` / ``none`` — what KIND of source it is.

    ⛔ The graph's OWN declared kind is read first (:data:`RECORD_KIND_BASES`), because a
    pack that types ``2024 lease`` as a ``legal:contract`` has stated the answer and a
    noun list can only guess it. :data:`RECORD_NOUNS` is the fallback for the batch that
    declares no kind — which is the shape every capture batch has today — and inside that
    fallback a RECORD NOUN GOVERNED BY A POSSESSIVE OWNER is a VOICE, not a record
    (:func:`_possessive_owner`; the owner is what the noun belongs to). ``owner_context``
    is the rest of the run BEFORE this phrase, where the owner sits when the phrase cap
    truncated it.
    """
    if not source:
        return "none"
    words = source.split()
    if kinds_by_name:
        # ⛔ The DECLARED-KIND lookup reads the STRIPPED words: the fold glues a closing quote
        # on (`‘Alice’` → `alice'`), and a declared name is `alice` — reading the raw span lost
        # the graph's own typing, which is the FIRST arm of this test (#15646 review 7/8).
        bare = [_bare_word(word) for word in words]
        # Longest phrase first: the entity may be named by the whole phrase or by its
        # head noun (``2024 lease`` / ``lease``), and the longer match is the more
        # specific evidence.
        for width in range(len(bare), 0, -1):
            for start in range(len(bare) - width + 1):
                kind = str(kinds_by_name.get(" ".join(bare[start:start + width])) or "")
                if kind and kind.rsplit(":", 1)[-1] in RECORD_KIND_BASES:
                    return "record"
    owner_words = str(owner_context or "").split()
    if (_possessive_owner(words)
            or _possessive_owner(owner_words, governed_after=True)
            or _owner_of_record(owner_words, words)):
        return "voice"
    # ⛔ THE CLASS IS THE HEAD'S, not any word's (#15646 review 5/7, measured both ways):
    # reading a record noun ANYWHERE in the phrase minted a NAND between two people's
    # statements (`the report Alice saw` is a clause fragment whose FIRST word is a record
    # noun), while reading it only at the HEAD misses a long record phrase
    # (`the 2024 lease renewal terms`). The HEAD is the safe side of that trade — a false NAND
    # moves EP, a MISS does not — and the MISS is named in `evals/claim-relations/README.md`.
    if any(_bare_word(word) in RECORD_NOUNS for word in words[-2:]):
        return "record"
    return "voice"


def claim_type(text: object, *,
               kinds_by_name: Mapping[str, str] | None = None) -> ClaimType:
    """The claim's TYPE: a hedge, a report of a source's content, or a direct assertion.

    ⛔ This is typing, not matching. Nothing here decides a verdict: it answers *what is
    the statement about?* (a source's content, or the world) and *does it assert?*, and
    :func:`attribution_decision` decides between two typed claims. A statement with no
    attribution frame carries its own content as its core, and the leg answers ``None`` for a
    pair neither side reports. ⚠️ ONE exception, stated because the sentence above used to
    deny it: :data:`HEDGE_CUES` is read WITHOUT a frame, so a hedged assertion pair gets a
    ``neutral`` verdict rather than ``None`` (#15646 review 7).
    """
    raw = _raw_words(text)
    words = [word.casefold() for word in raw]
    # ⛔ READ ANYWHERE IN THE STATEMENT, REPORTED CONTENT INCLUDED, and that is deliberate
    # (#15646 review 4): a modal inside a report is the SOURCE's ◇, and ◇P and ◇¬P can BOTH
    # be true — reading only the claim's own frame turned the DIFFERENTLY-FRAMED pair
    # *"the forecast says the fund might return 6%"* / *"according to the forecast, the fund
    # might not return 6%"* into a ``contradiction`` that WRITES A NAND, i.e. the false-write
    # direction this leg exists to refuse (measured; the pair must differ in FRAME, because
    # with one frame on both sides the BAND decides it first — see the warning below).
    # ⚠️ This arm's reach is bounded by the BAND, not by this rule: a pair the
    # localised-refutation band already decided never reaches the leg, so a same-FRAME modal
    # pair still writes (``rung=scope``) — pre-existing band behaviour, named as a residual in
    # `evals/claim-relations/README.md` rather than claimed as fixed here.
    hedged = any(_bare_word(word) in HEDGE_CUES for word in words)
    kept = [(index, word) for index, word in enumerate(words)
            if _bare_word(word) not in _STOPWORDS]
    # ⛔ Every CONTENT token is read through :func:`_bare_word` too: the fold glues a closing
    # quotation mark on (`＂not＂` → `not'`), and a core carrying `not'` made the cue search
    # find `not` while the refutation comparison compared `not'` — so the one-sided denial
    # was never localised and the pair recorded nothing (#15646 review 7, measured).
    core = tuple(_bare_word(word) for _index, word in kept)
    raw_core = tuple(raw[index] for index, _word in kept)
    frame = _attribution_frame(words)
    if frame is None:
        return ClaimType(hedged=hedged, source=None, source_class="none",
                         core=core, raw_core=raw_core)
    source, content_start, source_start = frame
    # ⛔ THE OWNER IS PART OF THE IDENTITY (#15646 review 4, measured): the phrase cap can
    # truncate *"alice's very detailed quarterly report"* to `very detailed quarterly report`,
    # and two DIFFERENT people then share one source string — which reads as one source
    # contradicting itself and writes the NAND the possessive rule exists to remove.
    owner = _fold(_owner_before(words, source_start))
    # ⛔ The IDENTITY is built from STRIPPED words (#15646 review 7): `‘Alice’s report’` and
    # `Alice's report` are one source, and `alice's report'` compared unequal to
    # `alice's report` — losing a self-contradiction while the evidence claimed two sources.
    identity = " ".join(_bare_word(word) for word in source.split())
    owner_identity = " ".join(_bare_word(word) for word in owner.split())
    reported = [(index, word) for index, word in enumerate(words)
                if index >= content_start and _bare_word(word) not in _STOPWORDS]
    # ⛔ The reported content, and an EMPTY report is not a claim about anything: an
    # attribution frame with no content behind it (``according to the lease.``) is typed
    # as an assertion of its own frame rather than as a report of nothing.
    return ClaimType(
        hedged=hedged,
        source=_fold(f"{owner_identity} {identity}") if owner_identity else _fold(identity),
        # ⛔ the RAW phrase goes to the class test, so a possessive MARKER survives to
        # :func:`_possessive_owner` (#15646 review 8); the test strips where a vocabulary
        # needs the word.
        source_class=_source_class(
            _fold(source), kinds_by_name, owner_context=owner),
        core=tuple(_bare_word(word) for _index, word in reported) or core,
        raw_core=(tuple(raw[index] for index, _word in reported) or raw_core))


def _value_kind(raw: str, folded: str, known: frozenset[str]) -> str | None:
    """The KIND of value a substituted token can carry — or ``None``, which refuses.

    ⛔ **A token being DIFFERENT does not make it a slot's VALUE**, and treating it as one
    is how a NAND between two compatible statements gets fabricated (measured in review:
    *"the report says the drug is effective"* / *"… is safe"*, *"the lease says the rent
    is 1000"* / *"… the parking is 1000"*). Three routes make a token a typed value, and
    only three:

    * a **quantity** (it carries a digit) — ``1000``, ``5%``, ``20``;
    * an **identity the graph already resolved** (a name the pair's rows are about);
    * a **proper noun**, i.e. capitalised in the statement as written — ``Lisbon``.

    An ordinary lower-case word is NOT typed: ``effective`` / ``safe`` are two attributes
    that can both hold, and reading them as one slot's two values is the false-write
    direction this module refuses. ⚠️ The consequence is stated rather than discovered:
    the same two values in an all-lower-case transcript (ASR output is lower-cased) are
    NOT typed, so that pair abstains — a MISS, which is the direction this rule prefers
    over a false NAND, and it is recorded as a residual on #15646.
    """
    if any(char.isdigit() for char in folded):
        return "quantity"
    if folded in known:
        return "name"
    if raw[:1].isupper():
        return "name"
    return None


def _slot_swap(a: ClaimType, b: ClaimType,
               known: frozenset[str] | None = None) -> tuple[str, str] | None:
    """``(value_a, value_b)`` when the two reports are ONE clause with a VALUE swapped.

    ⛔ Not a threshold and not a similarity, and — corrected after review — **not "one
    token differs" either**: that test fires when the differing token is an ATTRIBUTE or a
    SUBJECT (*"the rent is 1000"* / *"the parking is 1000"*, *"alice signed in lisbon"* /
    *"bob signed in lisbon"*) and minted a NAND between two statements that can both be
    true, with no model. Three conditions together are the slot shape:

    1. **exactly one** content position differs, and everything before and after it is
       IDENTICAL on both sides — so the shared part is the clause, not a coincidence of
       length;
    2. both differing tokens are TYPED values of the SAME kind (:func:`_value_kind`) — a
       quantity for a quantity, a name for a name;
    3. a NAME must be the LAST content token, while a QUANTITY may sit anywhere (a
       quantity carries a trailing unit — *"covers 20 seats"* / *"covers 25 seats"* — and
       refusing it lost a true record disagreement when the rule asked for the tail).

    *"the office is in lisbon"* / *"the office is in porto"* satisfies all three (the
    value is the tail, and both are proper nouns). *"the office is clean"* / *"… is
    dirty"* does not (both lower-case common words ⇒ abstain), and neither does a swapped
    ATTRIBUTE or SUBJECT, because those are lower-case or mid-clause.

    ⚠️ Residuals, in the SAFE direction: a wrong reconstruction of the same fact is
    always a MISS, never a write — a MULTI-token value (``third floor`` / ``second
    floor``) shifts the tail, a lower-case value is not typed, and a value that is a
    common noun (``the office is a rental``) abstains. A false NAND moves EP; a missing
    one is the state this issue improves on rather than a new harm.
    """
    known = known or frozenset()
    if not a.core or len(a.core) != len(b.core) or not a.raw_core or not b.raw_core:
        return None
    if len(a.raw_core) != len(a.core) or len(b.raw_core) != len(b.core):
        return None
    differing = [index for index, (x, y) in enumerate(zip(a.core, b.core, strict=True))
                 if x != y]
    if len(differing) != 1:
        return None
    at = differing[0]
    # ⛔ The shared part must be the whole clause AROUND the value, on both sides: a pair
    # whose prefix or suffix differs is two statements, not one slot.
    if a.core[:at] != b.core[:at] or a.core[at + 1:] != b.core[at + 1:]:
        return None
    kind_a = _value_kind(a.raw_core[at], a.core[at], known)
    kind_b = _value_kind(b.raw_core[at], b.core[at], known)
    if kind_a is None or kind_a != kind_b:
        return None
    # ⛔ A NAME IS A VALUE ONLY AT THE END OF THE CLAUSE; A QUANTITY IS ONE ANYWHERE. This
    # asymmetry is what separates a swapped VALUE from a swapped SUBJECT or ATTRIBUTE
    # (measured in review): *"the office is in Lisbon" … "… in Porto"* is the tail and
    # both are proper nouns, while *"Alice signed in Lisbon" … "Bob signed in Lisbon"*
    # differs in the middle and is two people, not two values — and *"covers 20 seats" /
    # "covers 25 seats"* is a quantity in the middle, which IS one slot.
    if kind_a == "name" and at != len(a.core) - 1:
        return None
    return a.core[at], b.core[at]


def attribution_decision(text_a: object, text_b: object, *,
                         kinds_by_name: Mapping[str, str] | None = None,
                         known_names: frozenset[str] | None = None,
                         ) -> dict | None:
    """The verdict ATTRIBUTION decides, or ``None`` when it has no opinion (#15646).

    The property, in the order it is decided (the issue's own table):

    1. **a hedge asserts nothing**, so a pair with a hedged side cannot be contradicted
       by the other — ``neutral``. ⛔ This arm gates ANY pair that REACHES the leg,
       regardless of framing, and is read FIRST, before the ``None`` test below: a hedged
       pair answers ``neutral``, never *no opinion* (*"the battery could be replaceable"* /
       *"… is not replaceable"*). ⚠️ It is reached AFTER the localised-refutation band, so a
       hedged pair that band can decide keeps the band's verdict (``rung=scope``) — the
       band's authority, not this leg's;
    2. **a report and a direct claim** are about different things — one is about a
       source's content, the other about the world — so ``neutral``. *"Alice said the
       office is in Lisbon"* / *"the office is in Porto"* is the measured failure this
       rule exists to stop the rung writing;
    3. **two reports of the SAME source** that cannot both be true — a one-sided
       refutation inside the reported content, or one value swapped for another — is a
       ``contradiction``: the source contradicts itself;
    4. **two reports of DIFFERENT sources** are ``neutral`` on their own (both can be
       true — they are reports), *except* that two authoritative RECORDS reporting
       different values of one slot, or one denying the other's content, is a
       ``contradiction``: the owner ruling on #14924 is that two sources disagreeing is a
       conflict, never a replacement.

    ⛔ **THE SOURCE IDENTITIES DECIDE FIRST, and that is why this rule is not spelled
    "if a denial is present, write"** (corrected after review): a denial between two
    DIFFERENT voices is still two voices — *"Alice said the office is not in Lisbon"* /
    *"Bob said the office is in Lisbon"* is exactly the pair (4) says records nothing,
    and reading the denial before the identities wrote a NAND for it while printing a
    sentence that claimed both sides named *one* source.

    ⛔ ``None`` — no opinion — for a pair where NEITHER side is a report AND neither side is
    hedged: an ordinary assertion pair reaches the bands and the rung exactly as it did
    before, so the largest possible vocabulary in :data:`REPORT_PREDICATES` cannot gate a
    pair no source frames (and that vocabulary does not decide a hedge on its own).
    """
    typed_a = claim_type(text_a, kinds_by_name=kinds_by_name)
    typed_b = claim_type(text_b, kinds_by_name=kinds_by_name)
    typed = {"a": typed_a.as_record(), "b": typed_b.as_record()}

    def decided(verdict: str, evidence: str) -> dict:
        return {"verdict": verdict, "evidence": evidence, "typed": typed}

    hedged = [side for side, typed_side in (("A", typed_a), ("B", typed_b))
              if typed_side.hedged]
    if hedged:
        return decided(
            NLI_NEUTRAL,
            f"side {'/'.join(hedged)} is HEDGED (a stated belief or possibility), so it "
            "asserts nothing — a hedge cannot be contradicted by the other side, and "
            "nothing is written")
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
    cues_a = _refutation_cues_in(typed_a.core)
    cues_b = _refutation_cues_in(typed_b.core)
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
    change_marker = frozenset(
        marker for marker in CHANGE_MARKERS
        if re.search(r"\b" + re.escape(marker) + r"\b",
                     str(b.get("content") or "").lower()))
    # ⛔ A CONTINUITY ASSERTION ON THE SIDE CARRYING THE MARKER REFUSES THE STATE LEG
    # (#15630), and the read is DIRECTIONAL for the same reason the marker is: a change
    # is evidence about the side that STATES it, and a continuity claim on the EARLIER
    # side describes that value's own persistence up to its own time — it says nothing
    # about whether `b` later replaced it. Measured (review, and this is why the read is
    # not on both sides): with the cue read on both, "Support is still 24 hours" /
    # "Support is now 4 hours" — the canonical #14924 replacement — was refused to
    # `held`. The issue's own wording draws the same line: *"a marker is not a change
    # argument when THE SIDE CARRYING IT also asserts continuity"*.
    continuity = _continuity_cues_in(_raw_token_seq(b.get("content")))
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
    state_leg = bool(change_marker) and not (cue_a or cue_b) and _same_source(a, b, scope)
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
        # ruling). After the state leg, `"the 2024 lease says the office is in Lisbon"` /
        # `"the 2026 lease NOW says the office is in Porto"` became a REPLACEMENT — the one
        # thing the ruling forbids — and `"Alice said X"` / `"the office is now Y"` closed
        # the interval of a statement about an utterance, which never stopped being true.
        pass
    elif state_leg and continuity:
        # ── the STATE leg, REFUSED by a continuity assertion (#15630) ────────
        # ⛔ AFTER the stated-denial band AND gated on NO negation cue. Being after the
        # band is not enough on its own: the band only decides a pair it can LOCALISE,
        # so "the battery is replaceable" / "it has now been sealed, so it is not
        # replaceable" fell through to here and became a supersession — measured. A
        # negation cue on either side means one side DENIES, and a denial is evidence
        # while this leg is an inference.
        #
        # ⛔ THE SAME BAR REFUSES A CONTINUITY CUE, and for the SAME reason: a continuity
        # assertion is also evidence — the statement itself says nothing changed — while
        # this leg is still an inference from the marker. Measured on the pre-fix leg:
        # "The support target is 24 hours for all tiers" / "…is unchanged in substance
        # but now also covers enterprise accounts" superseded the first claim on the
        # token `now` alone, closing its interval and marking the stale value live — a
        # replacement the second statement explicitly denies.
        #
        # ⛔ THE REFUSAL IS DECISIVE, and it does NOT hand the pair to the model rung
        # (review, measured). The caller offers `list(NLI_LABELS)`, whose closed choice has
        # no wall for "this pair asserts no change", so a refused pair was answered
        # `contradiction` there — and a contradiction WRITES A NAND, which moves the older
        # claim's belief, making the outcome strictly worse than the false supersession
        # this refuses. Narrowing `offered` for a refused pair would keep the module's
        # escalation ladder and was the alternative considered; refusing the pair outright
        # is preferred because the evidence in hand already says it is not a conflict.
        # ⚠️ WHAT A REFUSAL COSTS, stated exactly (review 2/3): NOTHING INCREMENTAL on the
        # veto path — the supersession it replaces also made `writes_nand` False, so the
        # pair was already in `held_pairs` and `veto_held_operators` already refused a
        # model-declared NAND on it. What changes is the LABEL and the interval: a false
        # replacement is no longer recorded as one. ⛔ But "writes nothing" is not "costs
        # nothing": for residuals (ii)/(iii) the pair DID supersede correctly before this
        # change, so the refusal drops a true replacement and the earlier claim's interval
        # stays open. Those two are reported, not tidied away.
        #
        # ⛔ RESIDUALS, measured and filed on #15630 (comment 7541806855) — this set is a
        # DETECTOR, not the property:
        #   (i) a marker scoping over an ADDITION in a sentence that mentions no continuity
        #       ("…is 24 hours for all tiers" / "…is 24 hours for all tiers and now
        #       everyone is happy") still supersedes;
        #  (ii) the cue is matched over the whole sentence, so a continuity clause about
        #       ANOTHER subject — or, the commonest instance, about ANOTHER ATTRIBUTE of the
        #       same subject ("Support is now 4 hours and the price stays at $10") — refuses
        #       a real change;
        # (iii) HOMONYMS ("the distillery's still now runs 500 litres an hour") refuse a
        #       real change the same way;
        #  (iv) a declared list, not a stemmer ("has been remaining at 24 hours and now
        #       covers enterprise" still supersedes);
        #   (v) a continuity claim spelled with a SPELLED-OUT negation ("has not changed",
        #       "no different", and `no change`, which is why that member is not in the
        #       set) is excluded by the negation bar above, so it cannot supersede — but it
        #       reaches the model rung, and with a rung configured the measured verdict is
        #       `contradiction`, which WRITES A NAND. That is the rung's pre-existing path
        #       for the whole negation population, unchanged by this refusal;
        #  (vi) a CONTRACTION ("hasn't" / "didn't") is a single token that is neither cue
        #       class, so a marker elsewhere in the sentence still supersedes it into a
        #       replacement: "…hasn't changed in substance but now covers enterprise" →
        #       supersedes;
        # (vii) `no longer` is a CHANGE_MARKERS member that can never reach this leg (it
        #       carries a negation cue), so a change spelled that way is decided elsewhere:
        #       `"…is no longer 24 hours … it is now 8 hours"` is `held` with no label when
        #       no rung is configured and `contradiction` at the `choice` (jev) rung when
        #       one is; a spelling whose answers LOCALISE (`"…is no longer 24 hours for all
        #       tiers."`, remainder equal) is a `scope`-band contradiction either way. The
        #       supersession its declaration exists for never happens.
        # ⚠️ (ii) and (iii) are NOT free: there the pre-fix leg closed the earlier claim's
        # interval CORRECTLY, and the refusal drops a true replacement — the stale value
        # stays current. For those two the product outcome is worse than main's, which is
        # why they are reported here rather than accepted as a safe direction.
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
            # (review). "the statement itself says nothing changed" is FALSE for a homonym
            # or an other-clause cue — what the matcher established is that a continuity
            # cue occurs in the statement carrying the marker, which is the whole of the
            # evidence this leg has.
            "evidence": ("the statement carrying the change marker also carries a "
                         f"CONTINUITY cue ({sorted(continuity)}), so the marker is not "
                         "read as a change argument — held, and nothing is written"),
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
