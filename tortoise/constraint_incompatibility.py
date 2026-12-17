"""Incompatibility that is COMPUTED, not judged — the arithmetic leg (#14924).

The owner ruling on #14924: a NAND is incompatibility under constraints, and one of
its three sources is **quantitative**. *"Fund A takes 60 % of the budget and fund B
takes 70 %"* is not a lexical conflict — the two sentences do not even disagree in
wording. It is a conflict because one budget cannot be spent at 130 %. No sentence
will ever say so, and a model must not be asked to do the sum it could decline.

⛔ Three rules this module exists to keep:

1. **A model never does arithmetic here.** Every number that decides is computed in
   code from typed quantities; the model's role (elsewhere) is to name what the
   quantities are, never to compare them.
2. **Exact, never float.** Percentages and money are ``Fraction``/minor-unit ints —
   the same discipline ``tortoise/money.py`` records (*"amountMinor int … NEVER a
   float"*), because ``0.1 + 0.2 != 0.3`` is how a resource check becomes a
   coin flip.
3. **Abstain is a result.** A unit mismatch, two different periods, a missing
   bound, an unparseable quantity — each returns ``None``, and ``None`` is never read
   as "compatible". ⚠️ There is no per-guard reason CHANNEL: ``None`` carries no
   payload, so an auditor asking "why did this pair not fire" sees only the triage's
   generic inconclusive label. The guards name themselves in their comments and each
   has a pin; a structured reason is recorded as remaining work on #14924 rather than
   claimed here. Silence is the correct output of a check that cannot decide.

Percentages are deliberately NOT a graph value: ``value_normalizer`` classifies
``12%`` as ``not_money_percent`` and drops it, because §4 of the value design has
no percentage value kind. This module holds a percentage privately as a
``Quantity`` and never persists it, so nothing about the money/value contract
changes (that would be a reopen of a recorded decision, not a bug fix).
"""
from __future__ import annotations

import bisect
import functools
import itertools
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from fractions import Fraction
from typing import Any

__all__ = [
    "SHARE_OF_ONE_WHOLE",
    "ConstraintVerdict",
    "Quantity",
    "check_pair",
    "extract_quantities",
    "period_tokens",
]

#: Words that mark a statement as an ALLOCATION — a percentage TAKEN FROM a
#: resource that is divided up, where the shares compete and cannot exceed 100 %.
#: ⛔ THE OWNER'S CLASS-2 RESOURCES ARE IN HERE (issue #14924): a budget, a
#: HEADCOUNT, HOURS and LICENCE SEATS are all things an allocation is made from, and
#: an earlier cut of this table omitted three of them and so made the leg blind to
#: three fifths of the class it was written for (`#14978` review round 5, finding 4).
_ALLOCATION_NOUNS = frozenset({
    "budget", "budgets", "allocation", "allocations", "allotment", "allotments",
    "spend", "spending", "mandate", "mandates", "quota", "quotas", "pool",
    "pools", "fund", "funds", "envelope", "envelopes", "allowance",
    "allowances", "commitment", "commitments", "reservation", "reservations",
    "headcount", "headcounts", "hour", "hours", "seat", "seats", "slot", "slots",
    "licence", "licences", "license", "licenses", "capacity", "fte", "staff",
})

#: Verbs that put a percentage in the ALLOCATION ROLE — someone TAKES a share.
#: ⛔ A NOUN TEST ALONE IS NOT ENOUGH (#14978 review round 5, finding 5): *"revenue
#: is running at 60 % of the budget"* and *"forecast is 60 % of the budget"* contain
#: `budget` while measuring, not allocating, and two of them are a coherent business
#: situation rather than 130 % of one whole.
_ALLOCATION_VERBS = frozenset({
    "take", "takes", "taken", "taking",
    # ⛔ `spend`/`spending` are in BOTH tables ON PURPOSE, and it is safe only because
    # the role test is POSITIONAL (#14978 review round 8, finding 1): the pool noun
    # sits INSIDE the share phrase, not in the window either side of it, so
    # *"revenue hit 60% of the spend"* still abstains while *"we spend 40% of the
    # budget"* fires. A clause-wide bag-of-words made the pool noun its own verb.
    "spend", "spends", "spending", "spent", "allocate", "allocates", "allocated",
    "assign", "assigns", "assigned", "accounts", "accounted", "use", "uses",
    "used", "using", "consume", "consumes", "consumed", "receive", "receives",
    "received", "devote", "devotes", "devoted", "earmark", "earmarks",
    "earmarked", "reserve", "reserves", "reserved", "distribute", "distributes",
    "distributed", "apportion", "apportions", "apportioned", "absorb",
    "absorbs", "absorbed",
})

#: The implicit constraint id for the tautology of a share: percentages OF THE SAME
#: pool cannot exceed 100. It is not a business rule, so it is not declared.
SHARE_OF_ONE_WHOLE = "implicit:share_of_one_whole"


def _is_allocation_pool(pool: str) -> bool:
    """Whether a pool noun names something DIVIDED UP (see `_ALLOCATION_NOUNS`).

    ⛔ THE CLOSED POOL TABLE IS REQUIRED AND AN EARLIER CUT DROPPED IT (#14978 review
    round 6, finding 2). Replacing it with a statement-level role test alone made EVERY
    noun a share pool: *"the build takes 60% of the time"* beside *"testing takes 70% of
    the time"* minted `130% of one time` with no declaration at all. A pool outside the
    table abstains, which is this module's doctrine.
    """
    words = {w for w in re.split(r"[^A-Za-z]+", (pool or "").lower()) if w}
    return bool(words & _ALLOCATION_NOUNS)


#: ⛔ A POSSIBILITY IS NOT AN ALLOCATION (#14978 review round 18, finding 1).
#: Two statements that each state an OPTION are alternatives, never two drawings on one
#: pool: *"we could take 60 % of the budget for marketing"* beside *"we could take 70 %
#: for sales"* summed to `60 + 70 = 130 % of one budget — more than there is` and
#: `dispatch_connections` WROTE the NAND (measured end to end with the decider forced
#: neutral, so the write came from this leg alone). That is the audit's class (b),
#: "legitimate options, one decision", and it is the fabrication `#14924` exists to
#: remove — it moves EP against two options nobody contested.
#:
#: The design record for this issue states the rule this restores, verbatim: *"**Options
#: never conflict.** Two possibilities (\"we could go with A\" / \"we could go with B\")
#: are not a conflict. A pick-one restriction must be *stated*; it is never inferred from
#: \"could\"."*
#:
#: ⛔ THE GUARD IS PAIR-LEVEL, NOT QUANTITY-LEVEL, and that is deliberate. Refusing a
#: hedged quantity on its own would break `test_a_hedge_is_not_read_as_the_month`, which
#: pins the OPPOSITE direction one hedge against one ASSERTION (*"We may take 60 %"*
#: beside *"Fund B takes 70 %"*) — that pair is a real tension and must still decide;
#: the `94 held / 0 written` recall loss is what made it a pin. Only when BOTH sides sit
#: in a possibility frame is the sum meaningless, because neither side asserts a draw.
_POSSIBILITY = re.compile(
    r"\b(?:could|might|may|possibly|perhaps|maybe|potentially|hypothetical(?:ly)?|"
    r"option(?:s)?|alternativ\w*|scenario|"
    r"in\s+theory|on\s+paper|"
    r"in\s+the\s+(?:base|best|worst|downside|upside|bear|bull)\s+case|"
    r"(?:base|best|worst|downside|upside|bear|bull)\s+case|"
    r"we\s+(?:propose|suggest)|proposal)\b",
    re.IGNORECASE)

#: ⛔ A DATED MONTH IS NOT A MODAL, AND `_POSSIBILITY` USED TO READ IT AS ONE (#14978
#: review round 19, finding 1). `_POSSIBILITY` is `IGNORECASE` over the raw sentence, so
#: `May` — the month — made a pair look like two options, and `check_pair` returned
#: `None` BEFORE `extract_quantities` and before the declared leg: *"In May marketing
#: takes 60% of the budget"* beside *"In May sales takes 70%"* reads as ONE period to
#: `period_tokens` and must fire `60 + 70 = 130 %`, but the triage answered `neutral` and
#: `writes_nand` was False (measured; the same sentences with `March` write the NAND).
#: That is round 18's guard undoing `#14924` review F10 from the opposite direction: F10
#: stopped a modal being read as a MONTH, and this read a month as a MODAL.
#:
#: The fix reuses the module's own date-context rule rather than adding a second one:
#: `_CONTEXTUAL_MONTH` is the ONLY place a month is allowed to be a period (`May 2027`,
#: `in May`), so its spans are blanked before the modal table runs — one definition of
#: "this month is a date", not two that can disagree.
#:
#: ⛔ THE BOUNDARY IS A DECISION, and it is stated here so it stops being a coverage
#: accident: PURE CONDITIONALS ARE DELIBERATELY OUT OF SCOPE — *"if we hire two more
#: people, 60 % goes to salaries"* and *"considering the forecast"* frame ONE plan with a
#: condition, not two alternatives, so they still sum (and the recall this leg exists for
#: is preserved). *"if the forecast holds"* was measured as the residual of that choice;
#: it is a CONDITIONAL reading of a single allocation, and pinning it as a fabrication to
#: remove would require telling "two scenarios" from "one plan under a condition", which
#: the arithmetic cannot do. `test_two_options_are_not_two_shares` pins both sides of the
#: boundary.
_FLOOR_TRAILING = re.compile(
    r"\bat\s+the\s+very\s+(?:least|minimum)\b", re.IGNORECASE)

#: ⛔ THE GREEDY POOL CAPTURE FLATTENS `at the very most|least|outset` TO `at the very`,
#: SO THE TRUNCATED FORM CANNOT DECIDE BY ITSELF (#14978 review round 20). `_SHARE` takes
#: up to four words of pool, so the match ends at `"… at the very"` and what comes NEXT is
#: the only evidence: `most` is a cap, `least`/`minimum` is a floor, anything else
#: (`outset`, `start`, `beginning`) bounds something that is not the share at all and must
#: leave the quantity alone. Making the bare form a cap unconditionally dropped every one
#: of those — measured, *"at the very outset of the year"* silently removed a certain
#: 130 %.
_TRUNCATED_VERY = re.compile(r"at\s+the\s+very\s*$", re.IGNORECASE)
#: ⛔ ONE TABLE FOR THE INTENSIFIED CAP (#14978 review round 35, P1). `at the very <head>`
#: is ONE construction with TWO positions, and it had two hand-written sources — the fronted
#: literal (`most|maximum`) and `_CAP_CONTINUATION` (`most|outside`) — so the positions
#: disagreed member by member. MEASURED at `4570f6112d8c`:
#:   *"Marketing takes 60% of the budget at the very maximum."* + *"Sales takes 70% …"*
#:   → `60% + 70% = 130% of one budget` (a NAND on a satisfiable pair), while
#:   *"At the very maximum, marketing takes 60% …"* + the same → silence;
#: and `top end`, `upper end`, `high end`, `ceiling` minted in BOTH positions. Two caps are
#: compatible, so every one of those is a fabricated contradiction that moves EP.
#: Both patterns are now DERIVED from this tuple, so a member cannot exist in one position
#: and not the other. ⛔ FLOOR heads (`least`, `minimum`) and non-bound nouns (`outset`,
#: `start`, `beginning`) are deliberately ABSENT: they must leave the quantity alone.
_VERY_CAP_HEADS = (
    r"most", r"maximum", r"max\.?", r"outside",
    r"top\s+end", r"upper\s+end", r"high\s+end", r"ceiling",
)
_VERY_CAP = "|".join(_VERY_CAP_HEADS)
_CAP_CONTINUATION = re.compile(rf"(?:{_VERY_CAP})\b", re.IGNORECASE)


def _possibility_frame(text: str) -> bool:
    """Whether this statement frames its number as an OPTION rather than a draw."""
    if not isinstance(text, str):
        return False
    # A month with date context is a PERIOD, never a hedge — see `_FLOOR_TRAILING`'s
    # neighbour above for the measurement. Blanking (not deleting) keeps every other
    # offset in the sentence intact for the callers that use this on raw text.
    masked = _CONTEXTUAL_MONTH.sub(lambda m: " " * len(m.group(0)), text)
    return bool(_POSSIBILITY.search(masked))


#: How many words BEFORE a percentage may govern it. A share-taking verb sits
#: immediately before it (*"marketing TAKES 60 %"*); three leaves room for an article
#: or a determiner and stops a verb in a neighbouring thought from lending its role.
_ROLE_WINDOW_WORDS = 3

_WORD = re.compile(r"[A-Za-z][\w'\-]*")

#: A bounding phrase that sits BETWEEN a verb and its number ("takes no fewer than
#: 60 %"). Stripped from the role window's tail so the floor does not swallow the verb
#: (#14978 review cycle 4, P2).
_BOUND_BEFORE_SHARE = re.compile(
    r"\b(?:no\s+fewer\s+than|no\s+less\s+than|at\s+least|more\s+than|"
    r"no\s+more\s+than|not\s+more\s+than|up\s+to|at\s+most|"
    r"fewer\s+than|less\s+than|max\.?|maximum\s+of)\s*$")

#: Copulas/auxiliaries that introduce a PASSIVE verb ("is taken", "was allocated").
_COPULAS = frozenset({"is", "are", "was", "were", "be", "been", "being", "gets", "get"})
#: The modals/auxiliaries that make an aside a NEGATED PREDICATE rather than a bare
#: `not <noun phrase>` contrast — read by `_strip_asides` (#14978 review round 29, P2).
_MODALS = frozenset({"will", "would", "shall", "should", "can", "cannot", "must", "may",
                     "might", "has", "have", "had", "do", "does", "did"})
#: The words that carry no noun phrase when they follow a negation inside an aside
#: (`no longer`, `not any more`) — read by `_strip_asides`.
#: ⛔ AN ADVERB IS NOT A CONTRASTED NOUN PHRASE (#14978 review round 30, P1). The
#: lexicon rule kept a negation only for a verb/modal/pure spelling, so `(not currently)`,
#: `(not yet)`, `(not really)`, `(not always)` were treated as `not <NP>` contrasts and
#: the negation was deleted — in every delimiter form — while the same adverbs OUTSIDE an
#: aside negate normally.
_NEGATION_FILLER = frozenset({"longer", "any", "more", "at", "all", "ever", "yet", "now",
                              "currently", "presently", "anymore", "already", "actually",
                              "really", "always", "once", "necessarily", "entirely",
                              "fully", "quite", "still", "even", "remotely"})
#: A head that makes `not <X>` a PREPOSITIONAL/ADVERBIAL phrase rather than a contrasted
#: noun phrase — `not as planned`, `not in scope`, `not to plan`.
_PREPOSITIONAL_HEADS = frozenset({"as", "in", "by", "to", "for", "with", "at", "on",
                                 "under", "upon", "from", "within", "without"})


#: ⛔ THE WORDS THAT FOLLOW `not` AND NEGATE NOTHING — ONE SET, THREE CALL SITES (#14978
#: re-review round 44, P2). This started as three inline copies with two different
#: memberships: `{only, surprisingly, unexpectedly}` here and in `_NEGATION_BEFORE_SHARE`,
#: and `{only, just, merely, simply, surprisingly, unexpectedly}` inline in
#: `_DEMAND_DENIED_AFTER`. A set that exists three times with two memberships is not a set,
#: it is three guesses, and the gap was a real conflict recorded nowhere: *"Twenty-five
#: people are not uncommonly required"* was read as a DENIAL and abstained, though litotes
#: asserts. The alternation below is DERIVED from this frozenset, so a fourth call site
#: cannot re-copy it and a new member cannot reach one role and not the others.
#:
#: Three classes, and they are not the same claim:
#: * EMPHATIC AFFIRMATION — `not only required` / `not just needed` / `not merely
#:   requested` / `not simply required` all assert the demand outright.
#: * COMMENT-ADVERBIAL — `not surprisingly` / `not unexpectedly` concede a fact.
#: * LITOTES — `not uncommonly` / `not infrequently` / `not rarely` / `not seldom` /
#:   `not unusually` assert by denying the opposite; `not uncommonly required` means
#:   commonly required. Measured through the shipped path against a capacity of 20 `seat`,
#:   every one of the five silenced a genuine `25 > 20` before this round.
#:
#: ⛔ WHAT IS NOT A MEMBER, deliberately: `quite` / `exactly` / `necessarily` / `really` /
#: `quite` are genuine denials or modal hedges (`not exactly required` does not assert a
#: demand), so they stay outside and the negation stands.
_NON_NEGATING_ADVERBIALS = frozenset({
    "only", "just", "merely", "simply",
    "surprisingly", "unexpectedly",
    "uncommonly", "infrequently", "rarely", "seldom", "unusually",
})

#: The same set as a regex alternation, LONGEST FIRST so no member shadows another. Built,
#: never typed: every role reads this one string.
_NON_NEGATING_ALTERNATION = "|".join(
    re.escape(w) for w in sorted(_NON_NEGATING_ADVERBIALS, key=len, reverse=True))


#: Determiners that do not make a `not <NP>` phrase any less bare.
_DETERMINERS = frozenset({"the", "a", "an", "our", "their", "its", "this", "that",
                          "these", "those", "any", "all", "many", "most"})


def _is_predicate_word(word: str) -> bool:
    """Whether `word` carries predicate force, so a `not` before it NEGATES.

    A verb, a modal, an auxiliary, a contraction stem, or an ADVERB (`-ly`) — the class
    that an allow-list kept missing. A plain noun or adjective does not.
    """
    if word in _NON_NEGATING_ADVERBIALS:
        return False
    return (word in _ALLOCATION_VERBS or word in _COPULAS or word in _MODALS
            or word in _AUX_CONTRACTIONS or word in _NEGATION_FILLER
            or word.endswith("ly"))


#: A contraction as `_WORD` may return it (`hasn't`, `isn’t`).
_CONTRACTION = re.compile(r"\w+n['\u2019]t")
#: Contraction stems: `_WORD` splits `hasn't` into `hasn` + `t`, so the stem is what a
#: lexicon test sees — read by `_strip_asides`.
_AUX_CONTRACTIONS = frozenset({"hasn", "isn", "aren", "wasn", "weren", "don", "doesn",
                               "didn", "won", "wouldn", "couldn", "shouldn", "mustn",
                               "ain", "needn", "shan"})


def _asserted_quantities(text: str) -> list[Quantity]:
    """The text's quantities that are ASSERTED, resolved OCCURRENCE BY OCCURRENCE.

    ⛔ `_quantity_is_asserted` alone resolves by `find(...)` — the FIRST occurrence — so
    one negated occurrence governed every identically spelled quantity on that side
    (#14978 review cycle 5, P2): *"Marketing is not allocated 60 % of the budget. Sales
    is allocated 60 % of the budget."* dropped BOTH 60s, and the certain 110 % against a
    50 % share was recorded nowhere. The cursor below walks the matches in reading order.
    """
    haystack = _digitise(text or "")
    out: list[Quantity] = []
    cursor = 0
    for quantity in extract_quantities(text):
        needle = (quantity.verbatim or "").strip()
        index = haystack.find(needle, cursor) if needle else -1
        if index < 0:
            index = haystack.find(needle) if needle else -1
        if index >= 0:
            cursor = index + len(needle)
        if index < 0 or _quantity_is_asserted(text, quantity, index=index):
            out.append(quantity)
    return out


def _quantity_is_asserted(text: str, quantity: Quantity, *, index: int | None = None) -> bool:
    """Whether this quantity is ASSERTED, rather than negated by the words before it.

    *"Marketing is not allocated 60 % of the budget."* beside *"Sales takes 70 %"* was
    summed to `130 % of one budget` — a fabricated NAND, and ordinary business English.
    Measured through `check_pair` before this guard: FIRE. The window is the same
    digitised haystack the role test uses, so a negated share written in number words is
    read the same way.
    """
    needle = (quantity.verbatim or "").strip()
    haystack = _digitise(text or "")
    if index is None:
        index = haystack.find(needle) if needle else -1
    if index < 0:
        return True
    # The LAST clause segment only: a negation in a previous clause or sentence governs
    # its own predicate, not this number (#14978 review cycles 6 and 7, P0). ⛔ SPLIT
    # BEFORE LOWER-CASING: the boundary test is "a capital or digit starts the new
    # sentence", and lowercasing first made `[A-Z]` unmatchable, so the split never
    # happened and a `not` two sentences earlier still suppressed the share.
    # ⛔ ONE SEGMENT, NOT A SPLIT OF THE WHOLE PREFIX (#14978 review, P2): see
    # `_clause_segments`. `bisect_right` puts us in the segment that reaches `index`, and
    # the slice is then bounded by that segment, so this is O(log n + segment).
    cut = max(index, 0)
    starts = _clause_segments(haystack)
    seg = starts[bisect.bisect_right(starts, cut) - 1]
    pre = haystack[seg:cut].lower()
    # ⛔ `not fewer/less than` IS A FLOOR, NOT A NEGATION (#14978 review cycle 5, P1).
    # `_LOWER_BOUND` deliberately KEEPS that spelling ("for a lower bound the total is at
    # least the sum … the answer must FIRE"), and this filter then discarded it, so
    # `no fewer than 60 %` fired while `not fewer than 60 %` went silent. The bound is
    # read before the negation, exactly as `_imprecise` reads it.
    if re.search(r"\b(?:no|not|never)\s+(?:less|fewer)\s+than\s*$", pre):
        return True
    # ⛔ A PARENTHETICAL COSTS NO WORDS (#14978 review, P1). The window admits six words of
    # filler, so a negation separated from the number by a longer aside was INVISIBLE and
    # the share was read as asserted: *"Marketing is not, under the current annual
    # spending plan, allocated 60 %"* beside *"…spending, allocated 60 %"* — one word
    # apart, opposite answers, and the longer spelling wrote `60 + 70 = 130 %` through
    # `dispatch_connections`. An aside is not part of the predicate, so it is removed
    # BEFORE the window is read. The comma form requires its CLOSING comma, which is what
    # keeps a coordinated predicate (*"did not forecast this, and takes 60 %"*, which has
    # none) firing; a bracket/dash slash form is delimited by its own pair.
    pre = _strip_asides(pre)
    matched = _NEGATION_BEFORE_SHARE.search(pre)
    if matched is None:
        return True
    # The clause that ACTUALLY reaches the number is the last segment of the filler: a
    # coordination starts a new predicate, and it is that predicate's own negation (or
    # absence of one) that decides (#14978 review cycle 7, P0).
    last_clause = _COORDINATION.split(matched.group(0))[-1]
    # An EMPTY tail means the coordination joined OBJECTS inside one negated predicate
    # (*"not allocated 40.5 % and 60 %"*), so the negation still governs this number.
    if not _NEGATION_WORD.sub("", last_clause).strip(" ,;%.-0123456789\t"):
        return _NEGATION_WORD.search(matched.group(0)) is None
    return not _NEGATION_WORD.search(last_clause)


#: The words a business capture uses when a number is the CEILING of a pool, and the
#: words it uses when the number is a DEMAND on one. ⛔ THE ROLE NEEDS POSITIVE EVIDENCE
#: (#14978 review round 34, P1): unit membership alone is not evidence, because
#: `capacity_by_unit` exists so that a DEMAND may be stated in the capacity's own unit —
#: so *"The vendor licence allows 2 seats for auditors."* beside *"The vendor licence must
#: support 5 people."* promoted the DEMAND `2` to the ceiling, discarded the declared
#: `bound` of 20 entirely, and wrote a NAND on `5 > 2` for a state that is really `7 ≤ 20`.
#: The bound is what the pack declares; a text number can only displace it with evidence.
#: ⛔ DEMAND EVIDENCE IS PREFIX *AND* POSTFIX (#14978 review round 39, P1). `_DEMAND_BEFORE`
#: only read backwards, so *"Under the current licence, 8 seats are required."* had `licence`
#: in the window and a DEMAND of 8 became the pool's ceiling — `12 > 8` on a state of
#: 8 + 12 = 20 <= the declared 20. This is the same prefix/postfix split the floor vocabulary
#: already carries, one role over.
#: ⛔ A RE-STATEMENT WRAPS ONE CLAIM IN ATTRIBUTION (#14978 review round 39, P1):
#: *"…and according to the CFO 12 seats are needed"*. The capacity leg's restatement guard
#: is keyed on this rather than on token containment, because the share leg's containment
#: test does not fire on an attribution wrapper.
#: ⛔ ONE DEMAND EVENT IS ONE CLAIM (#14978 review round 41, P1): the predicates that make a
#: second number a SECOND demand rather than the same fact spelled in the other unit.
_DEMAND_PREDICATE = re.compile(
    r"\b(?:need|needs|needed|require|requires|required|demand|demands|demanded|consume"
    r"|consumes|used|uses|expect|expects|expected)\b",
    re.IGNORECASE)
_ATTRIBUTION = re.compile(
    r"\b(?:according\s+to|per\s+the|as\s+(?:the\s+)?\w+\s+(?:said|noted|reported|stated)"
    r"|reports?|states?|confirms?)\b",
    re.IGNORECASE)
_DEMAND_AFTER = re.compile(
    r"^\s*(?:\w+\s+){0,2}(?:are|is|will\s+be|have\s+been|has\s+been|were|was)?\s*"
    r"(?:required|needed|requested|demanded|consumed|used)\b",
    re.IGNORECASE)
_CAPACITY_BEFORE = re.compile(
    r"\b(?:is|are|was|were|has|have|holds?|carries|capacity\s+(?:of|is)|allows?|permits?|provides?"
    r"|covers?|includes?|entitles?|supports?|offers?|grants?|adds?|increases?|extends?"
    r"|upgrades?|additional|extra|more)\s+(?:\w+\s+){0,3}$",
    re.IGNORECASE)
_CAPACITY_AFTER = re.compile(
    r"^\s*(?:\w+\s+){0,2}(?:are|is|was|were)?\s*(?:available|capacity|in\s+total|total)\b",
    re.IGNORECASE)
_DEMAND_BEFORE = re.compile(
    r"\b(?:need|needs|needed|require|requires|required|demand|demands|demanded|consume"
    r"|consumes|uses?|must\s+(?:support|accommodate|seat|fit)|expects?"
    r")\s+(?:\w+\s+){0,3}$",
    re.IGNORECASE)
#: ⛔ *"2 seats FOR AUDITORS"* is an ALLOCATION of the pool, not its ceiling — the same
#: one-fact-two-spellings trap `_quantity_is_allocation` exists for, one role over.
_BENEFICIARY_AFTER = re.compile(
    r"^[\s,;:(\[\"']*(?:\w+\s+){0,2}(?:for|to|per|between|across|among)\s+\w+",
    re.IGNORECASE)
_WHOLE_POOL_AFTER = re.compile(
    r"^[\s,;:(\[\"']*(?:(?:for|to)\s+(?:the\s+)?(?:whole|entire|all|full|total)\b"
    r"|(?:across|among|throughout)\s+(?!each\b|every\b|per\b|any\b)\w+)",
    re.IGNORECASE)
#: ⛔ …and the beneficiary can be the SUBJECT of the sentence, one position over
#: (#14978 review round 35, P1): *"Each auditor is allocated 5 seats."* satisfied the
#: `are` branch of `_CAPACITY_BEFORE` and was promoted to the pool's ceiling, so a per-unit
#: RATE displaced the declared `bound` — the same class as the fix one round earlier.
_BENEFICIARY_BEFORE = re.compile(
    r"\b(?:each|every|per)\s+\w+\s*(?:\w+\s*){0,3}$|\b(?:apiece|one\s+each)\b",
    re.IGNORECASE)
#: ⛔ A FLOOR ON A CEILING IS NOT A CEILING (#14978 review round 35, P1). The share leg
#: keeps a lower-bounded quantity on purpose (`>= 60 + 70` is certainly `>= 130 %`), and
#: that rationale INVERTS for a capacity: *"the licence is at least 20 seats"* is
#: satisfiable at 30, so 25 people is not impossible and the NAND would be fabricated.
#: ⛔ PREFIX *AND* POSTFIX (#14978 review round 36, P1): *"20 seats or more"*, *"or greater"*,
#: *"and up"*, *"upwards"*, *"from 20 seats"* are the same floor as *"at least 20 seats"*, and
#: reading only the prefix minted `25 > 20` on a capacity that is asserted to be >= 20.
#: ⛔ THE TWO POSITIONS HAVE DIFFERENT VOCABULARIES (#14978 review round 38, P2): applying
#: the PREFIX list to the postfix window made `over` — a period word — mark a real ceiling as
#: a floor, so *"20 seats over three years"* abstained on a genuine `25 > 20`. `over`,
#: `more than` and `from` govern the number when they PRECEDE it; after it, only the
#: "or more"-family does.
_LOWER_BOUND_PREFIX = re.compile(
    r"\b(?:at\s+least|minimum\s+of|minimum|more\s+than|greater\s+than|no\s+fewer\s+than"
    r"|over|in\s+excess\s+of|starting\s+at)\b|\bfrom\s*$",
    re.IGNORECASE)
_LOWER_BOUND_POSTFIX = re.compile(
    r"^[\s,;:]*_?(?:or\s+(?:more|greater|above|higher)|and\s+up\b|upwards?\b|or\s+so\b)",
    re.IGNORECASE)
#: ⛔ THE NOUN `floor` IS THE SAME LOWER BOUND AS THE PHRASE `at least` (#14978 round-37
#: review, P1). A POSSESSIVE QUALIFIER states a FLOOR and not the pool's size —
#: *"Twelve seats is the quota's floor."* asserts quota `>= 12`, so a demand of 15 is
#: satisfiable against it. Measured on the head that lacked this table, that sentence wrote
#: `15 person of demand against a capacity of 12 seat` on a `15 <= 20` declared licence…
#: and so did its fronted twin *"The quota's floor is 12 seats."*, i.e. the fabrication was
#: reachable from both positions. `lower bound` and `at minimum` are the same statement
#: spelled out. Without this, a number the sentence says is a FLOOR is read as the ceiling.
#: ⛔ `floor` ALONE IS NOT EVIDENCE IN THIS DOMAIN (#14978 round-38 review, P2-4). The
#: word is a BUILDING STOREY — *"the licence for the fourth floor allows 20 seats"* — and
#: matching it demoted a real `25 > 20` to silence (measured: three architectural
#: spellings, all abstaining at the head that added it, all firing on its parent). Only the
#: POSSESSIVE/QUALIFIED forms are unambiguous: *"the quota's floor"* names a bound, *"the
#: fourth floor"* names a room. So the table takes the qualifier, never the bare noun.
_LOWER_BOUND_NOUN = re.compile(
    r"(?:'s|s')\s+floor\b|\b(?:lower\s+bound|minimum\s+value|floor\s+(?:of|is|value))\b"
    r"|\bat\s+(?:the\s+)?minimum\b",
    re.IGNORECASE)
#: Kept for the callers that only ask "is this a floor somewhere" (the sumBound leg never
#: consults it — a lower bound there is monotone, which is why this is capacity-leg only).
_LOWER_BOUND_MARK = re.compile(
    rf"(?:{_LOWER_BOUND_PREFIX.pattern})|(?:{_LOWER_BOUND_POSTFIX.pattern})",
    re.IGNORECASE)
#: ⛔ A PASSIVE GRANT IS AN ALLOCATION **OF THE POOL'S SUBJECT IS A BENEFICIARY** (#14978
#: review rounds 36 and 37). *"The auditors are allocated 8 seats."* satisfied `are` in
#: `_CAPACITY_BEFORE` and became the ceiling; *"The vendor licence is allocated 20 seats."*
#: is the SAME shape with the POOL as its subject, so the veto cannot be the verb alone —
#: the pre-copula window decides whether the subject is a beneficiary or the pool.
_PASSIVE_GRANT_BEFORE = re.compile(
    r"\b(?:is|are|was|were|has|have|had)\s+(?:been\s+)?(?:allocated|assigned|granted|issued"
    r"|given|provided|supplied|awarded|reserved|booked)\s+(?:\w+\s+){0,3}$",
    re.IGNORECASE)
#: ⛔ A GRANT PARTICIPLE *AFTER* THE NUMBER IS ALSO AN ALLOCATION (#14978 review round 42,
#: P1). `_PASSIVE_GRANT_BEFORE` reads only the text before the figure, so the mirror word
#: order was not vetoed: *"The Acme licence has 8 seats reserved."* and *"For the vendor
#: licence, 8 seats have been reserved."* were promoted to the pool's CEILING by
#: `_CAPACITY_NOUN`, discarding the pack's declared `bound` of 20 because 8 is the pool
#: noun's own unit. Measured through the shipped path against *"Twelve people need access
#: to the Acme licence."*: `8 allocated + 12 needed = 20 <= 20`, yet BOTH minted
#: `NAND` with `12 person of demand against a capacity of 8 seat — 12 > 8`. The amount a
#: sentence RESERVES is an allocation of the pool, never its ceiling, whichever side of
#: the figure the participle sits on.
_PASSIVE_GRANT_AFTER = re.compile(
    # ⛔ CONTIGUOUS TO THE FIGURE, AND THAT IS THE WHOLE GUARD (#14978 re-review round 43,
    # P1). The first cut admitted `(?:\w+\s+){0,2}` of filler, so a grant participle in a
    # FOLLOWING CLAUSE took the ceiling role away from a genuine one and the pair went
    # `held` — the silent recall loss this module exists to remove, and worse than the
    # fabrication it replaced, because `held_pairs` then vetoes the extraction arm's own
    # NAND for that pair, so the conflict is recorded NOWHERE. Measured: six spellings of
    # *"The acme licence permits 20 seats and they are booked centrally"* (`and`, `if`,
    # `that are reserved`, `which are charged`, `5 are reserved`, `are reserved as the
    # ceiling`) all wrote `25 > 20` before this guard existed and all went `held` WITH the
    # filler window. The participle must GOVERN the number, which is the rule
    # `_quantity_is_allocation`'s own docstring records (a verb in a relative clause after
    # the pool lends no role).
    r"^\s*(?:(?:have|has|are|is|were|was|will\s+be)\s+)?(?:been\s+)?"
    r"(?:reserved|allocated|assigned|granted|issued|committed|charged|booked)\b",
    re.IGNORECASE)
#: ⛔ …UNLESS THE SENTENCE SAYS SO ITSELF (#14978 re-review round 43, P1). *"20 seats are
#: reserved as the ceiling"* is a CEILING that happens to use a grant verb, so the pack's
#: arithmetic must still see it. Narrow because an explicit ceiling marker is the opposite
#: claim, and these are the words `_CAPACITY_NOUN_PHRASES` already carries.
#: ⛔ THE MARKER'S NOUN PHRASE MUST END THERE (#14978 re-review round 44, P1). A bare
#: `search` over the same 64-character window accepted the marker as the SUBJECT of a
#: following verb, so a SUBORDINATE adverbial promoted an ALLOCATION to the ceiling and
#: re-opened the very fabrication this exemption was carved out of:
#: *"The Acme licence has 8 seats reserved as the ceiling was set at 20."* beside
#: *"Twelve people need access"* minted `12 > 8` at head and was silent at base — in a
#: sentence that STATES the ceiling is 20, so `8 + 12 = 20 <= 20` is satisfiable and the
#: conflict is fabricated. Seven spellings did it (`… was set at 20`, `… allows`,
#: `, as the ceiling requires`, `as the cap dictates`, `as the ceiling for contractors is
#: separate`, `as the quota stood at 20`, `as the ceiling was quoted`), one of them across a
#: sentence break. This is exactly the rule `_quantity_is_capacity` already applies two
#: rules below — *"the noun has to GOVERN the figure"* — and the exemption did not apply it
#: to itself. The lookahead is what makes the noun phrase TERMINAL, which keeps both
#: intended forms (`as the ceiling.` / `as the cap)`) and refuses all seven. ⛔ Anchoring to
#: the participle instead is NOT sufficient: `reserved as the ceiling was set at 20` passes
#: an `^`-anchored form unchanged.
_EXPLICIT_CEILING_AFTER = re.compile(
    r"\bas\s+the\s+(?:ceiling|cap|maximum|limit|quota)\b", re.IGNORECASE)

#: ⛔ TERMINAL PUNCTUATION IS NOT ATTACHMENT (#15045, P1, from #14978's re-review round 45).
#: The lookahead above required the marker's noun phrase to be followed by `, . ; : )` or
#: end, on the theory that this made the phrase TERMINAL. It does not: punctuation ends a
#: CLAUSE SEGMENT, not a noun phrase, so a following relative clause still leaves the marker
#: as its SUBJECT — and the sentence then states a DIFFERENT ceiling that the guard overrides:
#:
#:     "The Acme licence has 8 seats reserved as the ceiling, which was set at 20."
#:     "The Acme licence has 8 seats reserved as the ceiling; the contract sets it at 20."
#:     beside "Twelve people need access"      (8 + 12 = 20 <= 20 — satisfiable)
#:     -> wrote `12 > 8`, i.e. the declared bound of 20 was replaced by 8.
#:
#: …AND REQUIRING TERMINAL PUNCTUATION ALSO REFUSED A PERFECTLY STATED CEILING (#15045,
#: P1). A stated ceiling legitimately CONTINUES with a postmodifier — a prepositional phrase
#: or a reduced relative — which keeps `as the ceiling` as the HEAD of the noun phrase rather
#: than the subject of a following predicate, and five measured spellings went silent:
#:
#:     "… has 30 seats reserved as the cap on headcount."            (a real 35 > 30)
#:     "… has 30 seats reserved as the ceiling agreed in the contract."
#:     "… has 30 seats reserved as the quota for this year."
#:     "… has 30 seats reserved as the limit for the period."
#:     "… has 30 seats granted as the limit for the period."
#:
#: The question is ATTACHMENT, and the test for it is the ONE word after the marker — which
#: is why this is a function and not a lookahead. `_CEILING_POSTMODIFIER` is what may follow
#: a noun-phrase head; `_CEILING_PREDICATE` is what may not, because it makes the marker a
#: SUBJECT. Everything else — a bare noun (`as the ceiling figure`), a conjunction, a
#: relative pronoun — is also not attachment, and refusing it keeps the round-43 fabrication
#: *"The vendor quotes the pool as the ceiling figure"* suppressed.
_CEILING_POSTMODIFIER = re.compile(
    r"^[\s,)]*(?:"
    # a prepositional postmodifier
    # ⛔ `as` BELONGS HERE (#15045 review, P1): `, as amended` / `, as varied` / `, as agreed …`
    # is the most common qualifier in licensing prose, and omitting it REFUSED a real ceiling
    # that base read — eight spellings measured `base=FIRES / head=silent`, i.e. a silent recall
    # loss on the class this file calls worse than a fabrication (the conflict is then recorded
    # NOWHERE, because `held_pairs` vetoes the extraction arm's own NAND).
    r"(?:on|for|of|in|under|per|at|to|by|with|from|across|within|about|over|between"
    r"|during|through|throughout|as"
    # ⛔ A QUALIFIER INTRODUCED BY AN ADJECTIVE IS STILL A POSTMODIFIER (#15045 re-review, P2).
    # `subject to review` / `net of fees` / `pro rata` name no value and keep the figure as the
    # HEAD of `as the ceiling`, so the figure IS the ceiling — and refusing them LOST a real
    # `35 > 30` that base `de39a8bba55` recorded, which is the fail-closed direction this file
    # calls worse than a fabrication (`held_pairs` then vetoes the extraction arm's own NAND, so
    # the conflict is recorded NOWHERE). Measured on `dae097c1cc`:
    #
    #     "…30 seats reserved as the ceiling, subject to review."      base=FIRES head=silent
    #     "…30 seats reserved as the ceiling, subject to the terms below."           head=silent
    #     "…30 seats reserved as the ceiling, net of fees."                        head=silent
    #
    # These three are NOT the `-ed` finite-verb hole above: none is a verb, and each opens a
    # phrase about the noun. `plus`/`save` are deliberately NOT added — they are CONJUNCTIONS,
    # and the rule stated above refuses a conjunction after the marker on purpose.
    r"|subject|net|pro)\b"
    # …or a reduced relative: a PARTICIPLE FROM A CLOSED LIST (#15045 review, P1). `-ed` was
    # open (`\w+(?:ed|ing)\b`), so it admitted a FINITE PAST-TENSE verb wherever the `as` was
    # TEMPORAL rather than a complement — measured, `as the ceiling increased with the team` /
    # `doubled last year` / `expanded over the period` all granted the exemption and wrote
    # `12 > 8` where base `de39a8bba55` is silent, because from a human's reading the ceiling is
    # now LARGER than 8. A closed list inverts the default to fail-closed for `-ed`: a
    # participle this list does not name loses the ceiling (silence) instead of promoting an
    # allocation. ⚠️ RESIDUAL: a participle outside the list is not read.
    # ⛔ `set` / `put` ARE PARTICIPLES WITH NO `-ed`/`-ing` ENDING (#15045 review round 2,
    # P2). They are among the commonest ways a ceiling is stated as ATTACHED, and leaving
    # them out made *"30 seats reserved as the ceiling set by the contract"* SILENT while its
    # `agreed` / `fixed` siblings fired — so a real `35 > 30` was recorded NOWHERE, measured
    # on this branch at `884cf8fb921`.
    r"|(?:agreed|accepted|set|put|stated|fixed|documented|quoted|written|listed|recorded|described"
    r"|specified|noted|shown|given|contained|provided|applied|imposed|reserved|allocated"
    r"|granted|allowed|permitted|required|signed|dated|issued|established|declared|indicated"
    r"|mentioned|defined|certified|confirmed|approved|authorised|authorized|referenced|cited"
    r"|enumerated|calculated|determined|derived|assessed|estimated|measured)\b"
    # …or a PRESENT participle, which is unambiguously a modifier in this position
    # (`the ceiling growing with the team`), so it stays open.
    r"|\w+(?:ing)\b"
    # …or an ADJECTIVE postmodifier (`as the ceiling applicable to us`), which the two
    # classes above missed — #15045 review. It is admitted because it names no VALUE: the
    # `_CEILING_CARRIES_A_VALUE` test above refuses any marker whose statement carries one.
    # ⛔ THAT ARGUMENT DOES NOT COVER THE BARE-NOUN SHAPE (#15045 review round 2, P1): a NOUN
    # that merely ENDS in one of these suffixes (`total`, `document`, `proposal`) states no
    # value for that test to catch — which is why `_ceiling_marker_governs` requires an
    # adjectival token to GOVERN something before it grants.
    r"|\w+(?:able|ible|al|ive|ous|ary|ant|ent)\b)",
    re.IGNORECASE)

#: A token the adjectival arm above can have matched. Used to tell an ADJECTIVE
#: (`applicable to us`) from a NOUN that merely ends in an adjective suffix
#: (`as the ceiling total`).
_CEILING_ADJECTIVAL = re.compile(
    r"\w+(?:able|ible|al|ive|ous|ary|ant|ent)\b", re.IGNORECASE)

#: ⛔ THE NOUN ADJUNCTS, NAMED — NOT "EVERY ADJECTIVE-SUFFIX WORD THAT IS NOT ONE OF THEM"
#: (#15045 re-review, P1, and this replaces a CLOSED-ADJECTIVE-SET cut that was WORSE).
#:
#: The suffix regex above cannot tell `applicable` (an ADJECTIVE whose complement follows:
#: `applicable to us`) from `total` (a NOUN that merely ends in `-al`: `as the ceiling total`),
#: and the "does anything follow it?" test that tried to separate them was defeated by ANY
#: trailing phrase — including `, as amended`, the very postmodifier this PR added for recall,
#: so every pinned `ADJECTIVE_SUFFIX_NOUN` row fabricated again the moment a qualifier followed.
#:
#: ⛔ THE FIRST FIX FOR THAT WAS A CLOSED SET OF ADMITTED ADJECTIVES, AND IT COST MORE THAN IT
#: BOUGHT. Base `de39a8bba55` granted ANY comma-separated tail, so a real stated ceiling with a
#: comma-separated adjective postmodifier was a conflict it RECORDED. A closed adjective set
#: SILENCED those — measured, all `base=FIRES / this-branch=silent`, i.e. a real 35 > 30 recorded
#: NOWHERE: `, consistent with the master agreement` / `, significant for all staff` /
#: `, relevant …` / `, equivalent …` / `, sufficient …` / `, comparable …` / `, reasonable …` /
#: `, contractual …` / `, nominal …` / `, annual …`. (It also left `valid` inert: `valid` matches
#: no suffix in `_CEILING_ADJECTIVAL`, so its entry was unreachable.)
#:
#: So the set below names only the NOUNS MEASURED to be read as attachment, and every other
#: word keeps the recall base had. ⚠️ RESIDUAL: a noun adjunct this list does not carry is read
#: as an adjective (fabrication direction). That is the direction this file calls worse — but the
#: previous cut traded it for a SILENCED CONFLICT ON TEN MEASURED SPELLINGS, which is the same
#: error on the other side and the larger loss. A POS tagger is the real fix (see the
#: `_CEILING_TAIL_MAX_TOKENS` residual); this is the fail-closed-minimal stopgap.
_CEILING_NOUN_ADJUNCT = frozenset({
    "total", "summary", "objective", "approval", "document", "proposal",
})

#: What turns the marker into the SUBJECT of a following clause, or predicates a DIFFERENT
#: value about it. A closed set on purpose: the structural word after the marker does the
#: work (see `_CEILING_POSTMODIFIER`), and this second test only refuses the case where a
#: postmodifier is followed by a finite verb in the same sentence
#: (`as the ceiling for contractors IS separate`).
#: ⛔ A MARKER THAT IS GIVEN ITS OWN VALUE IS NOT A POSTMODIFIER OF THE FIGURE (#15045
#: review, P1 — and it is the same circle this file closed in round 44, re-opened from the
#: other side). The postmodifier rule bought RECALL and did not ask whether the
#: postmodifier CARRIES the ceiling's value — so `at`/`to`/`per` (the prepositions that
#: introduce one) plus an `-ed` participle admitted fourteen spellings in which the
#: sentence states a DIFFERENT ceiling:
#:
#:     "The Acme licence has 8 seats reserved as the ceiling agreed at 20."
#:     "… as the limit fixed at 20."          "… as the ceiling stated 20."
#:     "… as the ceiling at 20."              "… as the ceiling per the contract's 20."
#:     "… as the ceiling increased to 20 later."     "… as the ceiling including the 20 …"
#:     (all fourteen) beside "Twelve people need access"    (8 + 12 = 20 <= 20)
#:     -> wrote `12 > 8`: the bound of 20 replaced by 8.
#:
#: A POSTMODIFIER OF A FIGURE DOES NOT STATE ITS OWN NUMBER. Any digit after the marker
#: means the marker is being given the value it names, so the figure keeps its ALLOCATION
#: role and the exemption is refused. This also settles the version-number truncation a
#: narrower sentence split would have fixed (`as the ceiling for version 2.0 IS separate`,
#: `as the cap on v2.0 WAS set at 20`) by not depending on the split at all.
#: ⛔ AND IT MUST NOT DEPEND ON AN ABBREVIATION LEXICON (#15045 re-review, P2). The first cut
#: ran the value test on a tail split at the FIRST `[.!?]`, so EVERY ABBREVIATION in contract
#: prose — `Acme Inc.`, `Ltd.`, `per Sched. 2` — truncated the tail BEFORE the digit and the
#: fabrication walked straight back in:
#:
#:     "The Acme licence has 8 seats reserved as the ceiling agreed by Acme Inc. at 20."
#:     -> wrote `12 > 8`, on a sentence that states the ceiling is 20
#:
#: The value test now reads the statement bounded by `_statement_prefix_wide`, which asks the
#: SAME question the clause splitter already answers (`_is_boundary`: is this period an
#: abbreviation, a dotted token, an initial?) plus one rule of its own — a stop ends the
#: statement only before a CAPITALISED word or the end — and then one rule MORE than the narrow
#: bound: a token beginning with a capital is never sentence-final (#15045 re-review, P0),
#: because a title abbreviation must not be able to hide a stated value. ⛔ An earlier cut of this comment claimed the class was closed
#: "without a second abbreviation lexicon"; it was not, and the lexicon it needed was already 700
#: lines below it (`_ABBREVIATIONS`) — `Mr.`, `Dr.`, `St.` before a capitalised name all still
#: wrote `12 > 8` until the seam was made to ask that same question.
#:
#: ⛔ AND A VALUE IS NOT ALWAYS DIGITS (#15045 re-review, P2): `at a hundred seats`, `agreed at a
#: score`, `at a dozen seats`, `at XX seats`, `agreed at half the pool` all state a DIFFERENT
#: ceiling with no digit, and `_digitise` only folds number words 0-99. The quantity determiner
#: and the roman numeral are the two ways a value is written without digits.
#:
#: ⚠️ RESIDUAL, fail-closed, and WIDER than "a year or a version" — the earlier text named a
#: narrower class than the guard refuses, which is how a reader concludes the trade is known when
#: it is not: ANY reference carrying a number loses the ceiling, so `as the ceiling in section 2`,
#: `for the 3 sites`, `for the 2027 contract`, `in Q3 2027`, `for the 12-month term` are all
#: refused. A lost conflict, never a wrong one.
#: ⛔ A VALUE STATED ONE SENTENCE LATER IS STILL A VALUE FOR THE MARKER (#15045 re-review, P1).
#: `_statement_prefix_wide` bounds the marker's statement (wide enough that a title abbreviation
#: cannot cut it), and the value test then reads that statement. A sentence that states a ceiling in one sentence and its FIGURE in
#: the next is ordinary contract prose, and the marker was promoted to a capacity on the smaller
#: figure:
#:
#:     "The Acme licence has 8 seats reserved as the ceiling on headcount.
#:      The contract sets it at 20."        beside "Twelve people need access"
#:     base `de39a8bba55` -> silent (the punctuation lookahead refused any postmodifier)
#:     `dae097c1cc`        -> writes `12 > 8`   (8 + 12 = 20 <= 20 is satisfiable)
#:
#: ⛔ THE LOOKAHEAD IS ANAPHOR-BOUND ON PURPOSE. Extending the value test to "the next sentence"
#: unconditionally would silence every ceiling whose follow-up sentence mentions a number
#: (`… as the ceiling for the UK. The vendor ships in March.`) — a large recall loss to close one
#: fabrication. What makes the next sentence a statement ABOUT this figure is a BACK-REFERENCE
#: (`it`, `this`, `the same`, `the ceiling`, `the cap`, …) carrying a value; an English pronoun
#: and the marker's own noun are both CLOSED classes, which is the difference between this rule
#: and the open-ended verb list `_CEILING_PREDICATE` that this file twice refused to grow.
#: ⚠️ RESIDUAL, fail-closed: an unrelated sentence that happens to back-reference a pronoun and
#: carry a number costs that ceiling (silence, the direction this module prefers).
#: ⛔ THE BACK-REFERENCE IS NOT ALWAYS A PRONOUN (#15045 re-review, P1). The first cut listed
#: the pronouns and the marker's own nouns, and the VALUE noun — the commonest way to write
#: the same fact — walked straight through, so the smaller figure was promoted again:
#:
#:     "…has 8 seats reserved as the ceiling on headcount. The contract sets <X> at 20."
#:       X = it / the same / the ceiling          -> silent   (pinned above)
#:       X = the bound / the level / the amount / the value / the total / the allowance
#:         / the entitlement / the headcount       -> `12 > 8`   base `de39a8bba55` silent
#:
#: Each of those nouns is a NAME FOR THE VALUE, so a sentence that sets one to a number is
#: stating this marker's ceiling. The class is closed because these are the nouns a contract
#: uses for a limit — it is a lexicon, and the residual below is the honest cost of that.
#: ⛔ A VALUE NOUN MUST **END ITS PHRASE AND INTRODUCE THE NUMBER** (#15045 re-review, P1).
#: Listing the nouns as "names for the value" was not enough: the regex matched the noun merely
#: APPEARING, so `the total cost of the rollout`, `the value of the contract` and `the level of
#: support` each read as a back-reference carrying a value, and a real `35 > 30` was recorded
#: NOWHERE — measured, 30 of 120 numeric follow-ups that base `de39a8bba55` recorded went silent,
#: and 12 of 17 realistic rows. The lookahead is what makes the noun the HEAD OF ITS OWN
#: TERMINAL PHRASE: `the total at 20`, `the bound is 20`, `the level was set to 20`.
#: ⛔ IT DOES NOT APPLY TO THE PRONOUN ARM — a pronoun needs no complement (`Its maximum is 20`).
_CEILING_VALUE_ANAPHOR = re.compile(
    # ⛔ THE PRONOUN ARM NEEDS ITS OWN `\b` (#15045 re-review, P1). The boundary used to close
    # the whole alternation and was moved inside the noun branch, so `\bit` matched `Items` and
    # `\bthat` matched `Thatched`: with a digit in the continuation a real `35 > 30` was refused
    # and recorded NOWHERE. Measured, base and parent both recorded those rows.
    r"\b(?:it|its|this|that|these|those)\b"
    # ⛔ THE `the <noun>` ARM HAS TWO TIERS, AND THE ANCHOR IS ON THE ADDED ONE ONLY
    # (#15045 re-review, P0). The first cut anchored the WHOLE arm, which killed real
    # back-references whenever the noun carried its own complement — `the same ceiling at 20`,
    # `the number of licences at 20`, `the maximum permitted by law at 20` — and 18 such spellings
    # FABRICATED `12 > 8` on text stating 20, silent at base and at parent.
    # Tier 1 is the original base vocabulary: an unambiguous NAME for the value, so it needs no
    # anchor (`the ceiling` IS the marker).
    # ⛔ ATTRIBUTIVE WORDS MAY PRECEDE THE NOUN (#15045 re-review handoff, P1). Requiring the noun
    # to follow `the` ADJACENTLY meant one inserted word defeated the back-reference and the
    # smaller figure was promoted: `The contract's ceiling is 20.` / `the licence ceiling` /
    # `The contracted level` / `The agreed total` / `The vendor’s cap` — all silent at base, all
    # minting `12 > 8` on a sentence stating 20.
    # ⛔ THE RUN IS OPEN, NOT CAPPED AT ONE WORD, AND THE EARLIER "ONE WORD" CAP WAS BOTH WRONG
    # AND UNNECESSARY: it left two-word attributives (`The agreed annual total`, `The Acme
    # contract's ceiling`) and the U+2019 possessive fabricating, and it was never what rejected
    # `the total cost of the rollout` — the ANCHOR does that (`total` must lead to `is/at/to`).
    # So `['\u2019]s` and `(?:…\s+)*` are both admitted; the anchor is the real bound.
    # The possessives are deliberately NOT restricted to the marker's own subject: a foreign
    # possessor (`The supplier's cap is 3 shipments per week`) then refuses the ceiling, which
    # costs that conflict — the fail-closed direction, and a documented residual.
    r"|the\s+(?:[\w.()\-]+(?:['\u2019]s)?\s+)*(?:same|ceiling|cap|quota|limit|figure|number|maximum|minimum)\b"
    # Tier 2 is the nouns ADDED for #15045, which are ordinary English words as often as they are
    # value names (`the total cost`, `the value of the contract`), so THEY must END A PHRASE and
    # INTRODUCE the number before the sentence counts as a statement about this marker.
    r"|the\s+(?:[\w.()\-]+(?:['\u2019]s)?\s+)*(?:bound|level|amount|value|total|sum|allowance|entitlement|allocation"
    r"|headcount|count|capacity|share)\b"
    r"(?=\s*,?\s*(?:at|to|is|was|were|are|shall|will|would|must|should|may|might|can"
    r"|equals|amounts|comes|stands|remains|stays|becomes|be)\b)",
    re.IGNORECASE)

_CEILING_CARRIES_A_VALUE = re.compile(
    r"\d"
    # a quantity determiner or a number noun: `a hundred`, `half`, `a dozen`, `a score`.
    # ⛔ `a`/`an` ONLY as the ARTICLE OF A NUMBER NOUN (#15045 review, P2). A bare `a|an`
    # arm matched the indefinite article ANYWHERE in the statement, so `as the cap on
    # headcount for a new team` read "a" as a stated value and refused a real ceiling —
    # an abstention on exactly the recall class this guard exists to admit.
    # ⛔ `gross`/`brace`/`century` ARE QUANTITY NOUNS HERE TOO (#15045 review, P1). They were
    # named only in the COPULAR arm below (`The contract's total is a gross.`), so they counted
    # after `is`/`at`/`to` and not after an ordinary verb — and the SHORT-CUT below then granted
    # the exemption on the word while refusing the digit: `… the vendor states a gross of seats`
    # fired `12 > 8` where `… states 144 seats` was silent, on the same value. One fact, two
    # spellings, two answers is the defect class this file names everywhere; the nouns belong in
    # the ordinary arm, not only behind a copula.
    r"|\b(?:a|an)\s+(?:hundred|thousand|million|dozen|score|half|quarter|third|gross|brace|century)\b"
    r"|\b(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|dozen|score"
    r"|hundred|thousand|million|half|quarter|third)\b"
    # ⛔ A VALUE INTRODUCED BY `at`/`to` IS A VALUE, WHATEVER NOUN IT USES (#15045 review, P1).
    # The closed number-noun lists above are an enumeration, so an amount named by a word they
    # do not carry walked straight through: `as the ceiling agreed at a gross of seats` states
    # 144 and wrote `12 > 8` where base is silent. `at`/`to` are the prepositions that INTRODUCE
    # a ceiling's amount, so an article after them is a value context regardless of the noun.
    # ⛔ …and NOT a bare `a|an` arm (that was the P2 over-refusal this cannot repeat): `for a new
    # team` has no `at`/`to`, so a stated ceiling of 8 is still read.
    r"|\b(?:at|to)\s+(?:a|an)\b"
    # ⛔ THE COPULAR ARM IS GONE ON PURPOSE (#15045 review, P2). It existed because the `a|an`
    # arm listed only some number nouns and the `at|to` arm required a preposition, so a copula
    # spelling (`The contract's total is a gross.`) needed its own branch. The `a|an` arm now
    # carries `gross`/`brace`/`century` too, so it matches after a copula by itself and the
    # branch was DEAD — deleting it left the suite green, which is what a dead branch looks like.
    # One rule, one place: an article plus a number noun states a value whatever verb precedes it.
    # …or a roman numeral (`at XX seats`). ⛔ CASE-SENSITIVE (#15045 review, P2): read
    # case-insensitively, `[IVXLC]{1,6}` matches ordinary words — `civil` is `cIVIL` over
    # that set — so `as the ceiling agreed for civil works` refused a stated ceiling.
    r"|(?-i:\b[IVXLCDM]{2,}\b)"
    # …or the LOWERCASE REDACTION of the same value (#15045 review, P3): `at xx seats` is
    # `at XX seats` typed by someone who did not reach for the shift key, and it was the one
    # spelling of the class that still granted (`12 > 8`, silent on base). Only a run of `x`
    # is matched, so the case-sensitivity that `civil` forced above is untouched.
    r"|\bxx+\b"
    # …or a NON-ASCII numeral (#15045 review, P1). `\d` matches Unicode decimal digits only, so
    # roman numerals (ⅩⅩ), superscripts (²⁰) and circled digits are number characters it does
    # not see — and each states a value exactly as `20` does. Measured: three rows granted and
    # wrote `12 > 8` where base is silent.
    r"|[\u00b2\u00b3\u00b9\u2070-\u2079\u2160-\u2188\u2460-\u24ff\u2776-\u2793]",
    re.IGNORECASE)
#: ⛔ THE ABBREVIATION RULE IS ALREADY IN THIS FILE — DO NOT WRITE A SECOND ONE (#15045
#: review, P1). The seam that bounds the marker's statement needs "where does this sentence
#: end", and the module has answered that for the clause splitter since #14978 round 29:
#: `_ABBREVIATIONS` + `_ABBREV_MAX_CAPITALISED` + `_is_boundary`, `tests/…:4203` pinning
#: `Mr. Smith` as NOT a boundary. The first cut of this seam re-implemented it with a lookbehind
#: on a lone capital, which covered `J. Smith` and `Art. VI` and MISSED every abbreviation that
#: ends in a lowercase letter — `Mr.`, `Dr.`, `Ms.`, `St.`, `Sched.` before a capitalised name:
#:
#:     "…has 8 seats reserved as the ceiling agreed by Mr. Smith, who set it at 20."
#:     "…agreed by Dr. Jones at 20."      "…with St. Albans Council at 20."
#:     (all silent on base `de39a8bba55`, all wrote `12 > 8` at `9deab434c4`)
#:
#: `_statement_prefix_wide` therefore asks the SAME question `_is_boundary` asks — is this period
#: an abbreviation, a dotted token, an initial? — keeps the rule that a stop ends the statement
#: only before a capitalised word or the end of the text (so the OCR spelling
#: `as the ceiling.The team` still ends it), and adds ONE rule more: a token beginning with a
#: capital is never sentence-final. That last rule is what makes a title abbreviation unable to
#: hide a stated value; `_statement_prefix` (the narrow twin below) deliberately does NOT have
#: it, because the structural tests read the tail's length.
def _statement_prefix_wide(text: str) -> str:
    """The statement bound for the VALUE test: a CAPITALISED token is never sentence-final.

    ⛔ THIS BOUND EXISTS FOR ONE QUESTION ONLY — "does the marker's statement state a value?" —
    and it is deliberately LOOSER than `_statement_prefix`. A misjudged cut here HIDES a stated
    ceiling, which promotes an allocation to a capacity: the fabrication direction.
    """
    for match in re.finditer(r"[.!?]", text):
        window = text[max(0, match.start() - 48):match.start()]
        token = _WORD_TOKEN_BEFORE.search(window)
        if token is not None:
            word = token.group(0)
            # A DOTTED token (`U.S.`, `e.g.`) is never a sentence end — `_is_boundary`'s rule.
            if "." in word:
                continue
            bare = word.strip(".")
            # ⛔ THE VOCABULARY DECIDES FIRST, exactly as `_is_boundary` does: `Mr.`, `Dr.`,
            # `Sched.`, `Inc.` are abbreviations whatever follows them.
            if bare.lower() in _ABBREVIATIONS:
                continue
            # ⛔ ANY CAPITALISED TOKEN BEFORE THE STOP IS NOT A SENTENCE END (#15045 re-review,
            # P0). This asked `len(bare) == 1` — a single INITIAL — so THIS BOUND cut the
            # statement at EVERY unlisted title abbreviation and the value test never saw the
            # stated ceiling. Measured on a 34-title × 8-value sweep at `4d3af98a83a`:
            # **192 of 272 rows fabricated** `12 > 8` on a sentence stating 20, and every one is
            # SILENT on base `de39a8bba55`:
            #
            #     "…has 8 seats reserved as the ceiling agreed by Col. Smith at 20."
            #     "… agreed by Hon. Member at a hundred seats."   (and 190 more)
            #
            # ⛔ THE ENUMERATION WAS TRIED AND CANNOT BE COMPLETED: `Assoc.`/`Attys.`/`Trustees.`
            # added, then the next sweep produced `Solic.`/`Trust.`/`Accts.`, and 192 still leaked.
            # A lexicon that must be COMPLETE to be correct is the wrong instrument.
            # ⛔ THIS IS DELIBERATELY STRICTER THAN `_is_boundary`: it calls `Col. Smith` a boundary
            # even when the next word is capitalised, which is harmless for the CLAUSE SPLITTER but
            # destructive here — a short statement read BLINDS the value test, the one guard
            # between an allocation and a fabricated ceiling.
            # ⛔ IT IS **NOT** "ALMOST NO RECALL COST", AND IT IS **NOT** MONOTONE — both were
            # claimed here and both were MEASURED FALSE (#15045 re-review, P1). Applying this
            # bound to the STRUCTURAL tests cost 35 of 84 realistic two-sentence rows their
            # conflict (`… as the ceiling for the UK. The vendor ships in March.` went silent), and it
            # could even turn a refusal into a GRANT through the adjectival continuance arm
            # (`… as the ceiling Federal. The vendor disputes it.` minted, because the longer tail
            # gave `Federal` a word to govern). That is why this bound is used by the VALUE test
            # ONLY and `_statement_prefix` remains the structural bound — see
            # `_ceiling_marker_governs`.
            # ⚠️ RESIDUAL, fail-closed and MEASURED: when a statement genuinely ends on a
            # capitalised word AND the next sentence states a number, the value test sees that
            # number and the ceiling is refused (`… as the ceiling agreed with Contoso. We have
            # five teams.` beside a 35-person demand records nothing). Silence, not a wrong
            # answer — the price of never letting a title abbreviation hide a stated ceiling.
            if bare[:1].isupper():
                continue
        following = text[match.end():].lstrip()
        # A stop ends the statement only before a word that LOOKS like a sentence start — a
        # capital followed by a lowercase letter (`The team`) — or at the end. ⛔ `following[:1]`
        # .isupper() is too loose and was measured wrong: a contract DESIGNATOR (`per Sched. A,`)
        # is a capital too, and admitting it truncated the statement at `per Sched` and
        # fabricated `12 > 8`. The capital+lowercase test is what distinguishes a sentence start
        # from a designator (`A`, `VI`) and it keeps the no-space OCR spelling
        # `as the ceiling.The team` a real stop.
        if not following or re.match(r"[A-Z][a-z]", following):
            return text[:match.start()]
    return text


def _statement_prefix(text: str) -> str:
    """The statement bound for the STRUCTURAL tests: empty-tail, postmodifier, predicate, extent.

    ⛔ NOT THE SAME BOUND AS `_statement_prefix_wide`, AND THE SPLIT IS MEASURED (#15045
    re-review, P1). Using the wide bound for these tests cost 35 of 84 realistic two-sentence
    rows their conflict — e.g. `… as the ceiling for the UK. The vendor ships in March.` beside a
    35-person demand went SILENT, because the second sentence landed inside the extent budget.
    The wide bound is only safe where reading more can only ADD refusals (the value test); these
    tests read the LENGTH and the POSTMODIFIER of the tail, so a longer tail changes their answer
    in the granting direction through the adjectival continuance arm. Hence two bounds.
    """
    for match in re.finditer(r"[.!?]", text):
        window = text[max(0, match.start() - 48):match.start()]
        token = _WORD_TOKEN_BEFORE.search(window)
        if token is not None:
            word = token.group(0)
            # Dotted tokens (`U.S.`, `e.g.`) and the shared abbreviation vocabulary.
            if "." in word:
                continue
            bare = word.strip(".")
            if bare.lower() in _ABBREVIATIONS:
                continue
            # A single capital is an INITIAL (`J. Smith`), not a sentence end.
            if bare[:1].isupper() and len(bare) == 1:
                continue
        following = text[match.end():].lstrip()
        if not following or re.match(r"[A-Z][a-z]", following):
            return text[:match.start()]
    return text

#: How many words the marker's own phrase may run to before the sentence must resolve.
#: ⛔ A POSTMODIFIER IS A PHRASE, NOT A CLAUSE (#15045 review, P1). `_CEILING_PREDICATE` is a
#: CLOSED verb list, so it is a filter and never a bound: every finite verb it omits
#: (`disagrees`, `needs`, `varies`, `depends`, `exceeds`, `includes`) reads as "no predicate"
#: and GRANTS the exemption — fail-open by construction, and measured on this branch after the
#: sentence bound landed:
#:
#:     "… has 8 seats reserved as the ceiling for contractors, and the vendor disagrees."
#:     "… has 8 seats reserved as the ceiling in the contract needs the vendor's signature."
#:     (both silent on base `de39a8bba55`, both wrote `12 > 8` at `935c299f48`)
#:
#: Growing the verb list is the failure mode this module's own docstrings name, so EXTENT is the
#: structural test instead: a marker still naming words five tokens on is introducing a clause
#: about something else, whatever verb that clause uses.
#: ⛔ AND THAT IS A BOUND, NOT A PROOF — AN EARLIER CUT OF THIS COMMENT OVERSTATED IT (#15045
#: re-review, P1). A clause that RESOLVES INSIDE the five-token budget is never seen by the extent
#: bound, and if its finite verb is also outside the closed `_CEILING_PREDICATE` list, the
#: exemption is granted. Measured on `3e9d3e1ef4b`, all SILENT on base `de39a8bba55`, all minting
#: `12 > 8` (8 + 12 = 20 <= 20):
#: `as the ceiling on headcount varies.` · `… for contractors varies by site.` · `… per the
#: contract differs.` · `… on headcount needs approval.` · `… for contractors includes the pool.`
#: ⛔ NOT CLOSED HERE, AND THE REASON IS RECORDED RATHER THAN HIDDEN. Every such row is
#: UNGRAMMATICAL as a continuation of `as the ceiling` — a finite verb cannot directly follow a
#: noun phrase there — so real English always supplies a relative pronoun (`which varies`), a
#: conjunction (`and … varies`), a comma or a semicolon, and each of those IS refused. Closing the
#: last hole needs part-of-speech tagging to know where the noun phrase ENDS; a shape rule
#: (`\w+s`) was tried and refused a pinned real ceiling (`agreed for civil works`). The rows are
#: pinned as `xfail(strict=True)` in `tests/test_14924_nand_constraint.py` so the gap stays
#: VISIBLE and a real fix fails the pin — it is not asserted away in prose.
#: ⚠️ RESIDUAL, fail-closed: a legitimate postmodifier longer than five tokens
#: (`as the ceiling on the total number of named users`) is refused and that ceiling is not
#: read. Silence, not a wrong answer — the module's stated preference.
_CEILING_TAIL_MAX_TOKENS = 5

#: ⛔ NOTHING BUT WHITESPACE, COMMAS AND PARENTHESES MAY SIT BETWEEN THE GRANT AND THE MARKER
#: (#15045 review, P1). See `_ceiling_marker_governs` — this is the LEFT bound the first cut
#: lacked, and it is the same contiguity rule `_PASSIVE_GRANT_AFTER` already states.
#: ⛔ THE PARENTHESES ARE NOT COSMETIC (P2): `8 seats reserved (as the ceiling)` is a real stated
#: ceiling, and refusing it lost a `12 > 8` that base recorded. A bracketed complement is the
#: complement of the grant, not "a marker separated by a real phrase".
_CEILING_MARKER_ADJACENT = re.compile(r"[\s,()]*")

_CEILING_PREDICATE = re.compile(
    r"\b(?:"
    # copulas, auxiliaries, modals — any finite operator
    r"is|are|was|were|am|be|been|being|will|would|shall|should|can|could|may|might|must"
    r"|has|have|had|do|does|did"
    # relative pronouns: a following relative clause takes the marker as its antecedent's
    # subject, so its predicate is about the marker
    r"|which|that|who|whom|whose"
    # the lexical verbs a ceiling statement actually uses. Deliberately NOT `agreed` /
    # `set` (participles in the admitted form above), and not an open `\w+s`.
    r"|sets|stands|stood|says|states|reads|quotes|caps|limits|allows|requires|dictates"
    r"|permits|applies|holds|counts|covers|means|figures"
    r")\b",
    re.IGNORECASE)


#: The clause terminators that END the marker's own noun phrase (`_ceiling_marker_governs`).
#: A `,` is here with `;` and `:` because all three close the phrase; the ONE word a following
#: `, …` may introduce is a postmodifier (`… as the ceiling, as amended`), and that arm is
#: reached only when no terminator closes the phrase first.
#: ⛔ `)` IS A TERMINATOR TOO, AND OMITTING IT WAS A MEASURED RECALL GAP (#15045 review, P2).
#: A bracketed complement is closed by its bracket, so `… as the ceiling), amounts vary` states
#: the same thing as `… as the ceiling, amounts vary` — but only the comma spelling was granted,
#: and base `de39a8bba55` records BOTH. One fact, two spellings, two answers is this module's
#: named class of defect, so the bracket is in the class rather than described in a comment.
_CEILING_CLAUSE_TERMINATOR = re.compile(r"[,;:!?)]")
#: ⛔ A NUMERAL THAT CANNOT BE A CAPACITY (#15045 review, P1). The value test asks "does the
#: clause after the marker state a value", and a CROSS-REFERENCE or a DATE answers a different
#: question — `see schedule 2`, `per clause 12`, `signed 1 March` name a document location or a
#: date, and neither can be a number of seats. Counting them refused a stated ceiling and lost
#: a real `12 > 8` (base `de39a8bba55` fires on all three).
#: ⛔ DELIBERATELY NOT AN ANAPHOR TEST. The first cut of this arm refused a value only when the
#: clause referred BACK to the marker (`which`, `the actual cap`, `it`), and it FABRICATED on
#: every continuation that states a number without one — measured, all SILENT at old head and
#: minting `12 > 8` on text whose ceiling is 20:
#:
#:     "… as the ceiling, the vendor states 20."        "… as the ceiling, the contract says twenty."
#:     "… as the ceiling, the board approved 20 more."  "… as the ceiling, the supplier allows 20 people."
#:
#: ⛔ THE LIST IS DOCUMENT STRUCTURE ONLY — `forms?`, `invoices?`, `orders?`, `tickets?` and a bare
#: `ref` were REMOVED before this shipped. Each is an ordinary business noun that can carry a real
#: quantity (`the order 20 seats`, `the invoice 500 dollars`), so stripping it would let a stated
#: value through and fabricate the smaller ceiling — the fail-open direction this arm exists to
#: close. A cross-reference names a PLACE in a document (`schedule 2`, `clause 12`), never an
#: amount.
#:
#: A stated value does not need a pronoun to be a stated value, so the rule is the OTHER way
#: round: a numeral refuses unless it is one of the two shapes that cannot be a capacity.
_CEILING_NONVALUE_NUMERAL = re.compile(
    # a document CROSS-REFERENCE: `schedule 2`, `section 4.1`, `clause 12`, `annex A`.
    # ⛔ NOT `figure` — that word is also a CEILING noun (`the ceiling figure is 20`).
    r"\b(?:schedules?|sections?|clauses?|articles?|annex(?:es)?|appendi(?:x|ces)|exhibits?"
    r"|pages?|items?|tables?|paras?|paragraphs?|recitals?|steps?|notes?|references?)\s+"
    r"(?:[A-Z]{1,3}\b\.?|\d+(?:\.\d+)*)"
    # ⛔ AND THE REFERENCE MUST READ LIKE ONE (#15045 review, P2). `notes 20` is only a
    # cross-reference when what FOLLOWS is a place-in-document continuation — punctuation, the
    # end of the clause, or a function word (`schedule 2 of the agreement`). Without this
    # lookahead `notes 20 seats` / `schedule 20 seats` were read as references and the numeral
    # was stripped, so a VALUE sitting behind a document noun walked through: the same class as
    # `figure 20`, one noun over. A unit word after the number means it is a quantity, not a
    # location.
    r"(?=\s*$|\s*[.,;:)]|\s+(?:of|in|at|for|to|on|per|and|or|as|which|that|is|was)\b)"
    # a DATE, either spelling: `1 March`, `12 Jan.`, `1/3/2025`, `2025-03-01`.
    # ⛔ THE MONTH MUST BE A MONTH (#15045 review, P1). `[a-z]*` after the three-letter stem
    # matched ANY word starting with a month abbreviation, so `20 separate seats` (`sep`+`arate`),
    # `20 marked units` (`mar`+`ked`), `20 juniors` and `20 decimal` were all DELETED as dates —
    # the numeral was stripped before the value test and the smaller figure became the ceiling.
    # Each of those is a real quantity, and the row minted `12 > 8` where the previous head was
    # silent. The alternation is the month NAMES with a word boundary, not their first three
    # letters with a wildcard.
    r"|\b\d{1,2}\s+(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?"
    r"|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\b\.?"
    r"|\b\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4}\b"
    r"|\b\d{4}-\d{2}-\d{2}\b",
    re.IGNORECASE)
def _ceiling_marker_governs(after: str) -> bool:
    """Whether an `as the <ceiling noun>` in ``after`` is ATTACHED to the figure before it.

    Returns ``False`` when the marker is the SUBJECT of a following predicate — in which
    case the figure keeps its ALLOCATION role and the exemption is refused — and ``True``
    when the marker is a postmodifier of the figure, i.e. the sentence states the figure IS
    the ceiling.

    ⛔ THERE ARE **TWO** STATEMENT BOUNDS, AND WHICH TEST USES WHICH IS LOAD-BEARING (#15045
    re-review, P1):

    * the VALUE test reads `_statement_prefix_wide`, where a token beginning with a capital is
      never sentence-final. Its failure direction is the FABRICATION one — a misjudged short read
      hides a stated ceiling — so it is deliberately loose, and a value in a slightly LATER
      sentence is visible exactly when the first sentence ends on a capitalised word;
    * the STRUCTURAL tests (empty tail, postmodifier/adjectival, predicate, extent) read
      `_statement_prefix`, the pre-existing bound. They read the tail's LENGTH and its
      POSTMODIFIER, so a longer tail can move them in the GRANTING direction; the wide bound
      used here cost 35 of 84 realistic two-sentence rows their conflict and could turn a
      refusal into a grant.

    Neither is bounded by a clause segment: a semicolon or colon introduces a further statement
    ABOUT the same marker, which is exactly the case that wrote `12 > 8` while the text said 20.

    ⛔ THE MARKER MUST BE THE COMPLEMENT OF THE GRANT (#15045 review, P1). The scan below is
    bounded on the RIGHT of the marker, and bounding it only there admitted a marker that
    belongs to a DIFFERENT noun — in a following clause, in a following sentence, or behind an
    agent phrase — so the exemption was handed to a figure the marker never governed, and the
    round-43 fabrication came back through six spellings (`8 + 12 = 20 <= 20` -> wrote
    `12 > 8`), every one of them SILENT on base `de39a8bba55`:

        "… has 8 seats reserved. The vendor quotes the hardware as the ceiling applicable to us."
        "… has 8 seats reserved. The vendor quotes the hardware as the ceiling on headcount."
        "… has 8 seats reserved, and the hardware is booked as the ceiling applicable to us."
        "… has 8 seats reserved, and the hardware is booked as the ceiling on headcount."
        "… has 8 seats reserved by the vendor as the ceiling on headcount."
        "… has 8 seats reserved by the vendor as the ceiling agreed in the contract."

    ⚠️ Note that only ONE of those six needed the adjectival arm to leak: `on headcount` and
    `agreed in the contract` are prepositional/participle postmodifiers, so the class was
    reachable before this PR's adjective arm existed — it was main's punctuation lookahead that
    was accidentally refusing them. That is why the bound belongs here, on the LEFT, and not on
    a list of postmodifier words.

    The bound is the SAME contiguity rule `_PASSIVE_GRANT_AFTER` states (“the participle must
    GOVERN the number”): the marker has to follow the grant with nothing but whitespace and
    commas between. A marker a clause away is not a postmodifier of this figure, whatever word
    happens to follow it.

    ⚠️ STATED RESIDUAL, and it is the fail-closed direction: a marker separated from the grant
    by a real phrase (`… 8 seats reserved by the vendor as the ceiling on headcount`) is now
    refused, so that ceiling is not read. Silence, not a wrong answer — the module's stated
    preference. The peer residual stands too: a sentence that states a real ceiling and then
    predicates something unrelated about a different subject in a coordinated clause
    (`… as the cap on headcount, and we ARE growing`) is refused.
    """
    grant = _PASSIVE_GRANT_AFTER.match(after)
    if grant is None:
        # The caller clears this before calling, so this arm is total rather than reachable —
        # a helper that answers "no" for "there is no grant" cannot grant anything.
        return False
    match = _EXPLICIT_CEILING_AFTER.search(after)
    if match is None:
        return False
    if (match.start() < grant.end()
            or not _CEILING_MARKER_ADJACENT.fullmatch(after[grant.end():match.start()])):
        # The marker is NOT the complement of this grant: a later clause, a later sentence, or
        # an intervening agent phrase. It governs some other noun, so the figure keeps its
        # ALLOCATION role and the exemption is refused.
        return False
    rest = after[match.end():]
    # ⛔ THE VALUE AND PREDICATE TESTS READ THE WHOLE STATEMENT ABOUT THE MARKER — bounded by
    # the SENTENCE, not by a character count (#15045 review, P1). The value test used to read a
    # fixed 120 characters and the caller truncated `after` at 160, so a ceiling stated at
    # offset 146-189 (`… as the ceiling agreed in the master services agreement for the
    # northern region and the southern region and the eastern region, and the vendor's
    # schedule states 250 seats.`) was invisible, the exemption was granted, and the allocation
    # became a capacity of 8 — `12 > 8` on text whose ceiling is 250. That is the fail-open
    # direction the bound was supposed to make impossible, and it is why the bound is the
    # sentence: it cannot cut a statement short, and a value stated late in its own sentence is
    # still its own value.
    # ⛔ TWO BOUNDS, ON PURPOSE, AND THE SPLIT IS MEASURED (#15045 re-review, P1).
    # `wide` is `_statement_prefix_wide`: a CAPITALISED token is never sentence-final, so a title
    # abbreviation cannot cut a stated value out of view.
    # `tail` is `_statement_prefix`: the pre-existing bound, kept for the STRUCTURAL tests.
    # ⛔ Do NOT collapse them into one. The wide bound used for the structural tests cost 35 of
    # 84 realistic two-sentence rows their conflict — `… as the ceiling for the UK. We have five
    # teams.` beside a 35-person demand went SILENT, because the second sentence entered the
    # extent budget. It is safe only where reading MORE can only ADD refusals; the structural
    # tests read the tail's LENGTH and its POSTMODIFIER, so a longer tail can move them in the
    # GRANTING direction (`… as the ceiling Federal. The vendor disputes it.` fired once the
    # widened tail made the adjectival continuance arm see a word after `Federal`).
    wide = _statement_prefix_wide(rest)
    tail = _statement_prefix(rest)
    # ⛔ AND THE STATEMENT DOES NOT ALWAYS END AT ITS FIRST STOP (#15045 re-review, P1): a figure
    # stated in the NEXT sentence is a value FOR THIS MARKER, and reading only the marker's own
    # sentence promoted the smaller figure to a capacity. See `_CEILING_VALUE_ANAPHOR`.
    continuation = _statement_prefix_wide(rest[len(wide):].lstrip(" .!?;:,\t"))
    if (continuation and _CEILING_VALUE_ANAPHOR.search(continuation)
            and _CEILING_CARRIES_A_VALUE.search(continuation)):
        return False
    # The marker is being given its OWN value here, so it is not describing the figure.
    # ⛔ This reads `wide`, NOT `tail`: the question is "does this statement state a value", and
    # the failure direction of a short read is a FABRICATED ceiling. A value in a later sentence
    # IS therefore visible when the first sentence ends on a capitalised token — that is the
    # deliberate fail-closed price, and it is why the structural tests below use `tail`.
    # ⛔ A DIGIT IS NOT AUTOMATICALLY A VALUE FOR THE MARKER (#15045 review, P1 — the OPEN
    # finding two previous handoffs left). This test searched the WHOLE statement for any numeral,
    # so a numeral in a following clause refused the marker, the figure kept NO role at all, and
    # the pair abstained. Three rows are REGRESSIONS against base `de39a8bba55` (base FIRES, old
    # head SILENT) and are what this scoping fixes:
    #
    #     "… has 8 seats reserved as the ceiling; the schedule confirms this."   (no value at all)
    #     "… has 8 seats reserved as the ceiling: see schedule 2."               (a CROSS-REFERENCE)
    #     "… has 8 seats reserved as the ceiling, signed 1 March."               (a DATE)
    #
    # ⛔ THE RULE IS NOT AN ANAPHOR TEST, and the first cut of this arm that tried to be one is
    # recorded in `_CEILING_NONVALUE_NUMERAL` because it FABRICATED: a stated value does not need
    # a pronoun. The shipped rule asks only whether the numeral is one of the two shapes that
    # cannot be a capacity (a document cross-reference, a date); ANY other numeral still refuses,
    # which is why every pinned fabrication row stays refused.
    # ⛔ SCOPED, NOT ABOLISHED. `own` keeps the whole prefix when there is no terminator, so
    # `as the ceiling agreed in the contract at 20` still refuses (the marker's own phrase states
    # 20). ⚠️ REGISTERED RESIDUAL: a numeral belonging to another subject in a FOLLOWING clause
    # (`; the fee is 5000 dollars`) still refuses too, so that conflict is silent — fail-closed,
    # and pinned as `RESIDUAL_SILENT` in the test file rather than asserted away here.
    _terminator = _CEILING_CLAUSE_TERMINATOR.search(wide)
    own = wide if _terminator is None else wide[:_terminator.start()]
    later = "" if _terminator is None else wide[_terminator.start():]
    # ⛔ THE EXEMPTION APPLIES TO THE MARKER'S OWN PHRASE TOO (#15045 review, P2). Filtering
    # only `later` gave ONE FACT TWO ANSWERS: `… as the ceiling, per clause 12` fired while
    # `… as the ceiling per clause 12` — the same reference, one comma apart — refused, and base
    # `de39a8bba55` records BOTH. A cross-reference or a date is not a value wherever it sits, so
    # the same filter runs here. ⛔ THE FABRICATION SIDE IS UNTOUCHED: a real value in the marker's
    # own phrase (`as the ceiling agreed in the contract at 20`) does NOT match
    # `_CEILING_NONVALUE_NUMERAL`, so it still refuses.
    if _CEILING_CARRIES_A_VALUE.search(_CEILING_NONVALUE_NUMERAL.sub(" ", own)):
        return False
    if later and _CEILING_CARRIES_A_VALUE.search(_CEILING_NONVALUE_NUMERAL.sub(" ", later)):
        return False
    # ⛔ A CLAUSE TERMINATOR AFTER THE MARKER ENDS THE MARKER'S NOUN PHRASE (#15045 review, P1).
    # The tests below ask "is the ONE word after the marker a postmodifier", which is the right
    # question only while the phrase CONTINUES. When the phrase is closed by any of
    # `_CEILING_CLAUSE_TERMINATOR` — `,` `;` `:` `!` `?` `)` — the next word belongs to a NEW
    # clause segment and cannot make the marker a subject. That is exactly what the `;`/`:` note
    # in the empty-tail test below already reasons for the case where NOTHING follows; the reach
    # here is the same rule with content after the terminator, and the test is that NOTHING BUT
    # WHITESPACE precedes it in the statement tail (so `… as the ceiling , x` counts and
    # `… agreed in the contract, x` does not).
    # It runs AFTER the value test above, so a following clause that states a value
    # (`; the contract sets it at 20`) has already refused: 8 does not become the ceiling of a
    # licence whose stated ceiling is 20.
    # ⚠️ WHAT THIS DOES NOT CHECK, STATED PRECISELY because the first version of this comment
    # claimed too much (#15045 review, P1). It is a ROLE decision bounded by the statement tail
    # `wide` — NOT a reading of the following clause, and NOT a claim that no competing ceiling
    # exists anywhere. A value in the NEXT SENTENCE is outside `wide`, so this bypass cannot see
    # it:
    #
    #     "… as the ceiling, amounts vary. The vendor states 20."   -> fires `12 > 8`
    #
    # ⛔ AN EARLIER VERSION OF THIS COMMENT CLAIMED "measured at ALL THREE heads … so this is
    # pre-existing", AND THAT WAS FALSE for the spellings the shortcut actually reaches: the
    # `.` spelling is what base fires, while the `,`/`;`/`:`/`)` spellings were SILENT at
    # `733bfb3550aa`. The continuation check above is the fix; the residual that genuinely
    # remains is the DOT spelling, where the marker's own statement ends and the next sentence
    # states the value (`… as the ceiling. The vendor states 20.`) — that row fires at base
    # `de39a8bba55` and at every head, and closing it needs the attachment test applied ACROSS a
    # sentence boundary, which is the POS-tagging work `_CEILING_TAIL_MAX_TOKENS` records.
    if _terminator is not None and not wide[:_terminator.start()].strip():
        # ⛔ AND THE NEXT SENTENCE IS STILL READ, OR THE SHORTCUT FABRICATES (#15045 review, P1).
        # The shortcut's justification is "no numeral survives the value test, so the following
        # clause cannot state a competing ceiling" — but `wide` is a STATEMENT bound, so it never
        # held the next sentence, and a value stated there walked through:
        #
        #     "… as the ceiling, amounts vary. The vendor states 20."   -> minted `12 > 8`
        #
        # ⛔ MEASURED, AND THE BASE COLUMN IS THE OPPOSITE OF WHAT AN EARLIER VERSION SAID: that
        # row is SILENT at the previous head `733bfb3550aa` but base `de39a8bba55` FIRES it, so
        # the comma/semicolon/colon/bracket spellings were a NEW fabricated conflict relative to
        # the head this PR starts from. (Two successive versions of this block carried a wrong
        # base-behaviour claim; both are replaced by this measurement rather than reworded a
        # third time.) The remainder after the marker is now read and refused.
        # ⛔ AND IT READS EVERY REMAINING STATEMENT, NOT ONE (#15045 review, P1). Checking a
        # single `continuation` only moved the hole one statement out: with TWO intervening
        # statements the value was still invisible and the shortcut granted —
        #
        #     "… as the ceiling, amounts vary. Delivery is monthly. The contract sets the cap at 20."
        #     -> minted `12 > 8`; previous head `733bfb3550aa` was SILENT
        #
        # The rule the shortcut needs is "nothing after this marker states a value", and that is
        # the whole remainder, not the next sentence. ⚠️ Fail-closed by construction: a document
        # that states a ceiling value ANYWHERE after the marker now refuses the exemption and the
        # conflict goes unrecorded rather than mis-recorded — this module's stated preference.
        remainder = rest[len(wide):]
        return not (remainder and _CEILING_CARRIES_A_VALUE.search(
            _CEILING_NONVALUE_NUMERAL.sub(" ", remainder)))
    if not tail.replace(")", "").replace(",", "").replace(";", "").replace(":", "").strip():
        # The marker ends the statement, or is closed by punctuation that carries no words:
        # `… as the ceiling.` / `… as the cap)` / `… as the cap,` / `… as the ceiling;`.
        # ⛔ `;` AND `:` BELONG IN THIS SET (#15045 re-review, P2): they are the clause-segment
        # punctuation a stated ceiling is routinely followed by, and omitting them REFUSED a real
        # `35 > 30` that base `de39a8bba55` read (`… as the ceiling;` / `… as the ceiling:`) — a
        # recall loss, the direction this module calls worse than silence, because the conflict
        # is then recorded NOWHERE. The docstring's reason for refusing a semicolon — "a semicolon
        # introduces a further statement about the marker" — does not hold when nothing follows
        # it. When something DOES follow (`; the contract sets it at 20`) the value and predicate
        # tests still run, so that row stays refused.
        return True
    postmodifier = _CEILING_POSTMODIFIER.match(tail)
    if postmodifier is None:
        # A bare noun (`as the ceiling figure`), a conjunction, a relative pronoun, a finite
        # verb — none of them a postmodifier of the figure.
        return False
    # ⛔ A SENTENCE-FINAL ADJECTIVE IS A NOUN ADJUNCT, NOT ATTACHMENT (#15045 review round 2,
    # P1). The adjectival arm bought recall for `as the ceiling applicable to us`, but a NOUN
    # that merely ENDS in an adjective suffix is a NOUN — and `as the ceiling total` is the
    # round-43 bare-noun fabrication with a different spelling, stating no value for
    # `_CEILING_CARRIES_A_VALUE` to catch. Measured on this branch at `884cf8fb921`, every one
    # of them SILENT on base `de39a8bba55` and minting `12 > 8` (8 + 12 = 20 <= 20):
    #
    #     "The Acme licence has 8 seats reserved as the ceiling total."
    #     (and `… summary` / `… objective` / `… approval` / `… document` / `… proposal`)
    #
    # So an adjectival token must GOVERN something: it earns the exemption only where the
    # statement continues past it (`applicable to us`, `effective now`, `current in the
    # contract` — the pinned rows). A preposition or a participle is a postmodifier by
    # construction and needs no such test. ⛔ THIS IS ONE TOKEN PAST THE MARKER, so it is NOT
    # covered by `_CEILING_TAIL_MAX_TOKENS` — a one-word tail is well inside five.
    #: ⛔ A COMMA AFTER THE WORD MEANS THE NOUN PHRASE ENDED THERE (#15045 re-review, P1). The
    #: gate below used to fire only when NOTHING followed the suffix-word, so ANY trailing
    #: phrase — including `, as amended`, the very postmodifier this PR added for recall —
    #: switched it off and the noun adjunct was read as an adjective again. Every pinned
    #: `ADJECTIVE_SUFFIX_NOUN` row fabricates as soon as one qualifier follows it:
    #:
    #:     "…as the ceiling total, as amended."      base silent -> `12 > 8`
    #:     "…as the ceiling summary in the contract." base silent -> `12 > 8`
    #:
    #: ⛔ THE STRUCTURAL RULE IS NOW THE ONE THAT SHIPS (#15045 re-review, P0): an adjective-SUFFIX
    #: word followed by nothing but punctuation (end of statement, `,`, `;`, `:`, `.`, `!`, `?`)
    #: is a HEAD NOUN and the marker is not attachment. Two earlier cuts were LEXICAL guesses at
    #: this question and each traded one direction for the other: a closed ADJECTIVE set closed
    #: the class but silenced ten comma-separated adjective ceilings, and a six-word NOUN list
    #: recovered those but re-opened 285 fabricating rows because every noun outside it was read
    #: as an adjective. Neither could prove its class was closed; the structure can, and the pin
    #: in the test file uses nouns OUTSIDE `_CEILING_NOUN_ADJUNCT` so it is not circular.
    #: ⚠️ Residual: a noun with a PREPOSITIONAL complement and no comma is indistinguishable from
    #: an adjective (`summary in the contract` vs `current in the contract`) — a POS tagger's job.
    word = postmodifier.group(0).strip(" \t,)").lower()
    if word in _CEILING_NOUN_ADJUNCT:
        # The statement says that NOUN is the ceiling, not the figure — refused whatever follows.
        return False
    # ⛔ ADJECTIVE OR HEAD NOUN? THE END OF THE WORD'S OWN PHRASE DECIDES (#15045 re-review, P0).
    # A closed ADJECTIVE set closed this class but silenced ten real comma-separated adjective
    # ceilings; a six-word NOUN list recovered those but re-opened 285 fabricating rows, because
    # every noun adjunct outside the list was read as an adjective. Both were lexical guesses at a
    # STRUCTURAL question, and the structure is visible: an ADJECTIVE takes its complement
    # directly (`applicable to us`, `current in the contract`, `consistent with the agreement`),
    # while a HEAD NOUN ends its noun phrase — at the end of the statement, or at a comma or
    # clause terminator (`… as the ceiling total, as amended.`).
    # So an adjective-SUFFIX word with nothing but punctuation after it is a NOUN: refuse.
    # ⚠️ RESIDUAL, and it is the measured boundary of this rule: a noun adjunct with a
    # PREPOSITIONAL complement and no comma (`… as the ceiling summary in the contract`) still
    # reads as an adjective, because the structure alone cannot separate it from `current in the
    # contract`. That needs a POS tagger; this rule closes the bare, comma and sentence-final
    # spellings, which is where 285 of the measured 365 rows lived.
    if _CEILING_ADJECTIVAL.match(word):
        after_word = tail[postmodifier.end():].lstrip()
        if not after_word or after_word[0] in ",;:.!?":
            return False
    if len(re.findall(r"[\w'’]+", tail)) > _CEILING_TAIL_MAX_TOKENS:
        # ⛔ THE PHRASE MUST RESOLVE (#15045 review, P1). `_CEILING_PREDICATE` is a closed verb
        # list, so it filters the verbs somebody thought of and bounds nothing: `and the vendor
        # disagrees` / `needs the vendor's signature` have no verb in the list and granted the
        # exemption on this branch. Extent needs no lexicon — five tokens past the marker the
        # words are a CLAUSE about something else, not a postmodifier of this figure.
        return False
    return _CEILING_PREDICATE.search(tail) is None
#: ⛔ A DENIED DEMAND IS NOT A DEMAND (#14978 review round 42, P1). The demand role had
#: no negation test at all, while the share role has had one since round 4 — so a pair
#: whose second statement asserts that NO demand exists was summed as demand. Measured
#: through the shipped path against a `capacity` of 20 `seat`: *"The Acme licence permits
#: 20 seats."* beside *"Twenty-five people are not required for the Acme licence."*
#: minted `25 > 20`. The PREFIX spelling (*"the licence does not require 25 people"*) was
#: already silent; this reads the PREDICATE that follows the figure, which is the same
#: mirror the round-41 capacity fix had to close.
#: ⛔ …AND A DENIAL IS ONLY A DENIAL (#14978 re-review round 43, P1). `not only` / `not
#: just` / `not merely` / `not simply` are EMPHATIC AFFIRMATIONS, and reading them as
#: denials silenced a real demand: *"Twenty-five people are not only required but
#: mandatory"* went from firing to `held`, which also feeds `held_pairs` and vetoes the
#: extraction arm — so the conflict was recorded nowhere. The SHARE role has excluded this
#: idiom since review cycle 4 (`_NON_NEGATING_ADVERBIALS`, whose comment says "\`not only\`
#: is the idiom that negates nothing"); this side did not consult it until round 43.
_DEMAND_DENIED_AFTER = re.compile(
    r"^\s*(?:\w+\s+){0,2}(?:are|is|were|was|have|has|had|will\s+be|would\s+be)?\s*"
    r"(?:not|never|no\s+longer)\s+(?!(?:" + _NON_NEGATING_ALTERNATION + r")\b)"
    r"(?:\w+\s+){0,2}"
    r"(?:required|needed|requested|demanded|consumed|used|necessary)\b",
    re.IGNORECASE)
#: ⛔ A CAPACITY NOUN SETTLES THE ROLE WHATEVER THE VERB (#14978 review round 35, P2).
#: `caps at 20 seats` / `capacity: 20 seats` / `licence (20 seats)` were DEMOTED to demand
#: by the round-34 evidence rule and the real `25 > 20` conflict was silently lost, while
#: the same idiom's other tense (`is capped at`) fell through to the declared bound and
#: fired. Growing the VERB list is the failure mode the module's own docstrings name, so
#: the noun closes it instead.
_CAPACITY_NOUN_PHRASES = (
    r"capacity", r"ceiling", r"caps?", r"maximum", r"max", r"headcount",
    r"seat[\s-]?count", r"quota", r"allowance", r"licen[cs]e", r"licences",
)
_CAPACITY_NOUN = re.compile(r"\b(?:" + "|".join(_CAPACITY_NOUN_PHRASES) + r")\b",
                            re.IGNORECASE)
#: ⛔ THE TRAILING NOUN NEEDS ITS OWN ANCHOR, AND ITS BRIDGE IS A COPULA (#14978 round-35
#: review, P2). The reader called `_CAPACITY_NOUN.match(after[:64])`, and `after` is the text
#: that FOLLOWS the quantity's `verbatim` — so it always begins with a separator, where a
#: pattern starting `\b` cannot match (`_CAPACITY_NOUN.match(" seats maximum")` -> False,
#: measured). The arm was therefore DEAD, and the role depended on which side of the number
#: the noun sat: measured with a `capacity` spec of `bound=20`,
#:   *"The ceiling on the Acme licence is 20 seats."*   + *"25 people need access"*  -> MINT
#:   *"20 seats is the ceiling on the Acme licence."*   + the same                    -> abstain
#: — and the same asymmetry for `quota`, `headcount` and `caps at`, i.e. a real `25 > 20`
#: conflict lost to word order.
#: ⛔ THE BRIDGE IS A COPULA, NOT "A FEW WORDS" (round-35 review, P1 — this anchor's first cut
#: admitted a comma and up to three arbitrary words, and that FABRICATED). Measured on that
#: cut, with `bound=20`:
#:   *"Twelve seats, depending on the quota."*  + *"Fifteen people need access"*
#:     -> `15 person of demand against a capacity of 12 seat` — a NAND on a satisfiable pair
#: and identically for *", however the ceiling applies."*, *", and the ceiling applies."*,
#: *"free against the ceiling."* and *"while the ceiling applies."* — the last with NO comma,
#: because the filler counted words rather than structure. A noun that governs a LATER
#: CLAUSE must never lend this number the ceiling role, so the bridge is exactly the copula
#: (`is`/`are`/`was`/`were` + optional determiner) that makes *"20 seats IS the ceiling"* the
#: same statement as its fronted twin. No comma, no subordinator, no unbounded filler.
#: Derived from the same tuple as `_CAPACITY_NOUN`, so one vocabulary decides both sides.
_CAPACITY_NOUN_AFTER = re.compile(
    # ⛔ THE COPULA IS THE GATE, NOT AN OPTION (#14978 round-38 review, P1-1/P1-3 — THIS
    # ARM'S THIRD CORRECTION, and the second one was mine). Everything after the number must
    # be reached THROUGH the copula: `20 seats IS the ceiling`. Making the determiner
    # unconditional re-opened three fabrications at once, measured with `bound=20`:
    #   *"Twelve seats\nthe quota allows more."*   -> MINT  (the newline is eaten by `^\s*`,
    #        no copula needed, `quota` reached — a line break is a clause boundary)
    #   *"Twelve seats is not the quota."*          -> MINT  (`is not` read as `is` plus a
    #        two-word modifier window; a sentence that DENIES the role minted on it)
    #   *"Twelve seats whilst the ceiling allows."* -> MINT  (see the guard note below)
    # So the copula is required, the negation is refused BETWEEN copula and noun, and the
    # modifiers nest INSIDE it where they cannot absorb a line break or a denial.
    # ⛔ `[ \t]` AFTER THE COPULA TOO (round-39 review, P3): `^[ \t]*` before it closed the
    # number→copula break while `\s+` after it still crossed — *"Twelve seats is\nthe quota
    # allows more."* minted `15 > 12` on a `15 <= 20` state. A line break is a clause
    # boundary at EVERY junction this bridge crosses.
    r"^[ \t]*(?:is|are|was|were)[ \t]+"
    r"(?!(?:not|never|no)\b)"
    r"(?:(?:the|a|an|our|its|their|your)\s+)?"
    r"(?:(?!(?:while|whilst|and|but|or|however|although|though|because|if|when|whenever"
    r"|unless|whereas|since|until|after|before|per|against|depending|which|who|whose|where"
    r"|that|as|with|by|from|given|so|yet|once|till|until|whereby|whereupon|provided"
    r"|supposing|such"
    # ⛔ …AND THE NEGATION, ANYWHERE IN THE WINDOW (round-39 review, P1): the denial was
    # tested only IMMEDIATELY after the copula, so one modifier was enough to slip past it —
    # *"Twelve seats is definitely no ceiling."* minted `15 > 12` on a `15 <= 20` state. A
    # denial is refused wherever it sits, because the window cannot consume it and the noun
    # then fails to match.
    r"|not|never|no|nor|hardly|scarcely|barely)\b)\w+[ \t]+){0,2}"
    r"(?:" + "|".join(_CAPACITY_NOUN_PHRASES) + r")\b",
    re.IGNORECASE)
#: ⛔ A FIGURE GOVERNED BY ITS SUBJECT AND NO VERB IS STILL THE CEILING (#14978 review round
#: 35, P2): *"The vendor licence (20 seats)."*, *"A vendor licence of 20 seats."*, *"For the
#: vendor licence, 20 seats."* — an appositive, a `of`-genitive and a fronted topic all state
#: the same 20 seats the verbs above state, and all three were demoted to demand (silent).
#: ⛔ …AND ONLY A POOL NOUN LICENCES IT (#14978 review round 36, P1). A bare `,` / `(` /
#: `of` alternative fires on ANY punctuation-preceded figure, so *"For the audit team, 8
#: seats have been reserved."* became the ceiling and displaced `bound` (8 reserved + 12
#: needed = 20 ≤ 20), while the mirror *"For the audit team, 25 seats are required."* was
#: demoted and a real conflict was lost. The pool noun is what makes the figure the pool's.
_POOL_NOUN = (
    r"licen[cs]es?|contract|plan|tier|allotment|seating|agreement|pool|allowance|quota"
    r"|entitlement|subscription|membership|package|bundle|commitment|reservation")
#: ⛔ A NOUN IN A PREVIOUS CLAUSE CANNOT GOVERN THIS NUMBER (#14978 review round 38, P1).
_CLAUSE_CONNECTIVE = re.compile(
    r"[,;:]\s*(?:and|but|or|so|yet|which|while|because|although|though|after|before|when"
    r"|if|since|as|who|where|that)\b",
    re.IGNORECASE)
_POOL_SUBJECT = re.compile(rf"\b(?:{_POOL_NOUN})\b", re.IGNORECASE)
_SUBJECT_BEFORE = re.compile(
    rf"(?:\b(?:{_POOL_NOUN})\b\s*[\(\-,;:]?\s*$|\b(?:{_POOL_NOUN})\s+of\s*$)",
    re.IGNORECASE)


def _reading_spans(text: str, quantities: list[Quantity]) -> list[int]:
    """The offset of EACH quantity's own occurrence, in reading order.

    ⛔ `find(verbatim)` RESOLVES EVERY COLLISION TO THE FIRST OCCURRENCE (#14978 review
    round 39, P1). *"The auditors need 20 seats; the vendor licence allows 20 seats."* has a
    demand and a ceiling spelled IDENTICALLY, so both resolved at the demand's offset, the
    ceiling fell into the demand role, and the side was summed to `40 seat of demand against
    a capacity of 20 seat` — a false NAND on `20 <= 20`. `_asserted_quantities` already fixed
    exactly this for the negation test with a reading-order cursor; this is the same fix for
    the role and floor tests, which never got it.
    """
    haystack = _digitise(text or "")
    spans: list[int] = []
    cursor = 0
    for quantity in quantities:
        start = haystack.find(quantity.verbatim, cursor)
        if start < 0:
            start = haystack.find(quantity.verbatim)
        if start >= 0:
            cursor = start + len(quantity.verbatim)
        spans.append(start)
    return spans


def _capacity_is_floor_bounded(text: str, quantity: Quantity, *,
                               index: int | None = None) -> bool:
    """Whether a quantity in the CAPACITY's unit is stated as a FLOOR, not a ceiling.

    ⛔ A FLOOR IS NOT A DEMAND EITHER (#14978 review round 36, P1). Demoting *"the licence
    is at least 25 seats"* to `demand` made the declared-bound path write
    `25 seat of demand against a capacity of 20 seat` — the round-35 P1 with the sign
    flipped — because nothing then occupied the ceiling slot. The honest state is that NO
    ceiling is known, so the leg abstains; `bound=None` already abstains on exactly this
    pair, and the branch below keeps that behaviour without a second code path.
    """
    haystack = _digitise(text or "")
    start = index if index is not None and index >= 0 else haystack.find(quantity.verbatim)
    if start < 0:
        return False
    return bool(_LOWER_BOUND_PREFIX.search(haystack[:start][-96:])
                or _LOWER_BOUND_NOUN.search(haystack[:start][-96:])
                or _LOWER_BOUND_POSTFIX.match(
                    haystack[start + len(quantity.verbatim):][:48])
                or _LOWER_BOUND_NOUN.search(
                    haystack[start + len(quantity.verbatim):][:48]))


def _quantity_is_capacity(text: str, quantity: Quantity, *, index: int | None = None,
                          ignore_floor: bool = False) -> bool:
    """Whether THIS quantity is the CEILING of a pool rather than a demand on one.

    ⛔ POSITIVE EVIDENCE, NOT UNIT MEMBERSHIP (#14978 review round 34, P1). The capacity
    leg used to split the roles by UNIT alone (`q.unit == spec.unit`), which is exactly the
    test `capacity_by_unit` makes ambiguous: the mapping exists so a demand may be spelled
    in the capacity's unit, and the split then classed that demand as the ceiling.

    Precedence, because the fillers overlap: a DEMAND verb reaches back from the number
    (*"the team needs 20 seats"*), and a BENEFICIARY ahead of it (*"2 seats for auditors"*)
    makes it an allocation of the pool. Only then does capacity evidence decide, so a
    sentence cannot be read as a ceiling just because a permission verb is somewhere in it.
    """
    # ⛔ IT READS THE DIGITISED TEXT (#14978 review round 35, P2). A `verbatim` is produced
    # from `_digitise(text)`, so a search of the RAW text cannot locate *"twenty seats"* —
    # and the role was then silently lost, one token away from its own digit twin. This is
    # the identical defect `_quantity_is_allocation` records as fixed in round 9.
    haystack = _digitise(text or "")
    start = index if index is not None and index >= 0 else haystack.find(quantity.verbatim)
    if start < 0:
        return False
    before = haystack[:start]
    after = haystack[start + len(quantity.verbatim):]
    # A FLOOR bounds the ceiling from BELOW, so it can never be exceeded by a demand.
    # ⛔ The NOUN `floor` is the same lower bound as the phrase `at least` (#14978
    # round-37 review, P1) — see `_LOWER_BOUND_NOUN`.
    if not ignore_floor and (_LOWER_BOUND_PREFIX.search(before[-96:])
                             or _LOWER_BOUND_POSTFIX.match(after[:48])
                             or _LOWER_BOUND_NOUN.search(before[-96:])
                             or _LOWER_BOUND_NOUN.search(after[:48])):
        return False
    if _DEMAND_BEFORE.search(before[-96:]) or _DEMAND_AFTER.match(after[:64]):
        return False
    # ⛔ A RESERVATION IS NOT A CEILING (#14978 review round 42, P1) — the postfix mirror
    # of the round-36/37 veto. See `_PASSIVE_GRANT_AFTER` for why the window is contiguous,
    # and `_ceiling_marker_governs` for the one exception — which is a FUNCTION and not a
    # lookahead because attachment is not punctuation (#15045).
    if (_PASSIVE_GRANT_AFTER.match(after[:64])
            # ⛔ NO CHARACTER CAP ON THE MARKER'S OWN READING (#15045 review, P1). The 160
            # window this call used to pass was a PROXY for "is this marker about this figure",
            # and it was wrong in both directions: it admitted a foreign marker that happened to
            # land inside it and CUT OFF the value of a real one that did not. The question is
            # answered structurally instead — `_CEILING_MARKER_ADJACENT` requires the marker to
            # be the complement of the grant, and the statement bounds (`_statement_prefix_wide` for
            # the value test, `_statement_prefix` for the structural tests) bound the statement about it —
            # so distance no longer decides anything and the fabrications the window was tuned
            # to trade against are refused by construction.
            and not _ceiling_marker_governs(after)):
        return False
    # ⛔ THE POOL NOUN MUST BE THE PRE-COPULA SUBJECT (#14978 review round 38, P1). A
    # plain `search` over 96 characters found a pool noun in an UNRELATED clause —
    # *"The licence terms say the auditors are allocated 8 seats."* — and skipped this veto,
    # so an ALLOCATION to the auditors (8 + 12 = 20 <= bound 20) became the ceiling and
    # wrote a NAND. The noun has to GOVERN the figure, so it is matched at the END of the
    # head that precedes the grant.
    grant = _PASSIVE_GRANT_BEFORE.search(before[-96:])
    if grant:
        head = before[-96:][:grant.start()]
        # ⛔ A NOUN PHRASE, NOT A WORD BUDGET (#14978 review round 39, P2): `{0,1}` counted
        # filler, so a POSTMODIFIED subject — *"The vendor licence held by the London office
        # is allocated 20 seats."* — fell out of the veto and a real `25 > 20` was lost. The
        # head is matched up to its end instead, which is the same lesson as the peer's
        # copula-anchored trailing-noun fix one arm over.
        _postmodified = (
            rf"\b(?:{_POOL_NOUN})\b(?:\s+(?:held|owned|bought|purchased|licensed|granted"
            rf"|issued|provided|supplied|reserved|allocated|of|with|for|at|in|from|by)\b"
            rf"[\w\s,'\-]{{0,40}})??\s*$"
        )
        if not re.search(_postmodified, head, re.IGNORECASE):
            return False
    # ⛔ *"20 seats FOR THE WHOLE TEAM"* is not a per-beneficiary allocation (#14978 review
    # round 36, P2): the forward test demoted it, losing a real `25 > 20` — the mirror of
    # the rule added one round earlier. A whole-pool quantifier is capacity evidence.
    if _BENEFICIARY_BEFORE.search(before[-96:]):
        return False
    if _BENEFICIARY_AFTER.match(after[:64]) and not _WHOLE_POOL_AFTER.match(after[:64]):
        return False
    # ⛔ AND A NOUN IN A PREVIOUS CLAUSE CANNOT GOVERN THIS ONE (#14978 review round 38, P1):
    # *"The licence review concluded, and 12 seats are required."* became a ceiling of 12
    # because `licence` was somewhere in the window. The window is cut at a coordinating or
    # subordinating boundary, which is a clause boundary — while the `For the vendor
    # licence, 20 seats.` appositive (a comma, no connective) stays inside it.
    governed = before[-96:]
    cut = 0
    for boundary in _CLAUSE_CONNECTIVE.finditer(governed):
        cut = boundary.end()
    governed = governed[cut:]
    # ⛔ ONE QUANTITY CANNOT BE BOTH AN ALLOCATION AND THE POOL'S CEILING (#14978 review
    # round 42, P1). `_quantity_is_allocation` already answers the allocation question for
    # this exact figure, and this function answered the capacity question for it too:
    # *"The Acme licence allocates 8 seats."* came out `allocation=True capacity=True`, so
    # 8 was summed as the CEILING of a 20-seat licence that had merely granted 8 of its
    # seats — `8 + 12 = 20 <= 20` written as a NAND.
    # ⛔ EXCEPT THE POOL-SUBJECT PASSIVE GRANT, which rounds 36/37 measured to be a
    # CEILING: *"The vendor licence is allocated 20 seats."* means the licence HOLDS 20,
    # so `grant` (a pre-copula pool subject) stays a capacity decision.
    if grant is None and _quantity_is_allocation(haystack, quantity):
        return False
    return bool(_CAPACITY_BEFORE.search(governed)
                or _CAPACITY_AFTER.match(after[:64])
                or _CAPACITY_NOUN.search(governed)
                or _CAPACITY_NOUN_AFTER.match(after[:64])
                or _SUBJECT_BEFORE.search(before[-96:]))


def _demand_is_asserted(text: str, quantity: Quantity, *, index: int | None = None) -> bool:
    """Whether this quantity states a demand that is actually MADE.

    ⛔ THE DEMAND ROLE HAD NO NEGATION TEST AT ALL (#14978 review round 42, P1), while the
    SHARE role has had one since review cycle 4 — so a pair whose second statement asserts
    that no demand exists was summed as demand and wrote a fabricated NAND. Measured through
    the shipped path against a `capacity` of 20 `seat` (bound 20, `{seat: person}`):
    *"The Acme licence permits 20 seats."* beside *"Twenty-five people are not required for
    the Acme licence."* minted `25 > 20`; the same held for *"are no longer needed"*,
    *"are not needed"*, *"are not really required"* and *"have never been required"*.

    Two windows, because the two spellings put the negation on opposite sides of the figure:

    * BEFORE — delegated to `_quantity_is_asserted`, which the share role already uses, so
      *"The licence does not require 25 people."* stays silent (it was already silent, and
      this must not regress it);
    * AFTER — `_DEMAND_DENIED_AFTER`, which is the mirror the round-41 capacity fix needed
      and this side never got: *"25 people are not required"* negates the predicate that
      FOLLOWS the number.
    """
    if not _quantity_is_asserted(text, quantity, index=index):
        return False
    needle = (quantity.verbatim or "").strip()
    haystack = _digitise(text or "")
    start = index if index is not None and index >= 0 else (
        haystack.find(needle) if needle else -1)
    if start < 0:
        return True
    after = haystack[start + len(needle):]
    return _DEMAND_DENIED_AFTER.match(after[:64]) is None


def _quantity_is_allocation(text: str, quantity: Quantity) -> bool:
    """Whether THIS quantity is GOVERNED by an allocation verb.

    ⛔ THE ROLE IS POSITIONAL AND ONE-SIDED (#14978 review rounds 8 and 9). Three
    earlier cuts failed, each by growing a list instead of fixing the model:

    * a SENTENCE-level test let any allow-listed token anywhere in the sentence lend the
      role, so `_CLAUSE_SPLIT` grew a connective list — `yet`, `though`, `however` and
      comma splices went straight through it;
    * a CLAUSE-level test still counted a token in a non-share role — the ADJECTIVE in
      *"revenue hit 90 % of the allocated budget"*, the participle in *"using last year
      figures…"*, and the pool noun itself in *"60 % of the spend"*;
    * a TWO-SIDED window counted a verb in the relative clause AFTER the pool —
      *"revenue hit 60 % of the budget that we have allocated to marketing"* — an
      attainment with an allocation verb bolted on.

    So the verb must sit within `_ROLE_WINDOW_WORDS` words BEFORE the percentage, or be
    the `<copula> <verb>` pair INSIDE the captured share phrase. Nothing AFTER the
    phrase can lend a role, and everything else abstains.

    ⛔ AND IT READS THE DIGITISED TEXT, the same text `extract_quantities` matched
    (#14978 review round 9, finding 3): `verbatim` comes from `_digitise(text)`, so
    searching the RAW text missed every share spelled in number words — *"marketing
    takes sixty percent of the budget"* abstained, silently.
    """
    needle = (quantity.verbatim or "").strip()
    haystack = _digitise(text or "")
    index = haystack.find(needle) if needle else -1
    if index < 0:
        return False
    # ⛔ A BOUND PHRASE IS NOT THE SUBJECT OF THE VERB (#14978 review cycle 4, P2).
    # The window is three words, so *"no fewer than 60 %"* put `no`/`fewer`/`than`
    # between the allocation verb and the number and the role was lost — while
    # *"at least 60 %"* and *"more than 60 %"* fired, so ONE FACT decided two ways by
    # its spelling. The bound is stripped from the window's tail before the role test,
    # which is where it sits relative to the number.
    # ⛔ ONE SEGMENT AGAIN (#14978 review, P2): `haystack[:index]` is an O(index) copy
    # per quantity, which is the other half of the row walk. Only the words before the
    # number in ITS OWN clause can carry the role, so the segment bounds it for free.
    _cut = max(index, 0)
    _starts = _clause_segments(haystack)
    _seg = _starts[bisect.bisect_right(_starts, _cut) - 1]
    _prefix = _BOUND_BEFORE_SHARE.sub("", haystack[_seg:_cut].lower())
    before = _WORD.findall(_prefix)[-_ROLE_WINDOW_WORDS:]
    if set(before) & _ALLOCATION_VERBS:
        return True
    # The passive carries its verb INSIDE the phrase; nothing else after it counts.
    phrase = _WORD.findall(needle.lower())[1:]      # drop the number itself
    return any(left in _COPULAS and right in _ALLOCATION_VERBS
               for left, right in itertools.pairwise(phrase))

#: A NEGATION immediately governing a number ("is not allocated 60 %", "will not
#: spend 60 %") states that the share is ABSENT, so it is not a draw to add
#: (#14978 review cycle 4, P1). `not only` is the idiom that negates nothing and is
#: excluded; a bound phrase (`not more than 60 %`) is a CAP and already refused by
#: `_imprecise`, which is why this test runs after it.
#: ⛔ `\b` CANNOT HOLD BEFORE `n't` (#14978 review cycle 5, P0). A contraction always
#: has a LETTER before the apostrophe, and `\b` requires a word boundary there, so the
#: `n't` alternative was DEAD CODE: `"Marketing isn't allocated 60 %"`, `"won't"`,
#: `"can't"`, `"doesn't"` and `"cannot"` all fell through the guard and were summed with
#: a 70 % share into `130 % of one budget`. The alternative is spelled without a boundary
#: now, `cannot` is named because `\bnot\b` cannot match inside it, and the window
#: tolerates the punctuation a sentence carries (`"is not, under the current plan,
#: allocated 60 %"`).
#: A comma-enclosed aside — *"not, under the current plan, allocated"*. Bounded so a
#: pathological row cannot make the substitution quadratic, and it REQUIRES the closing
#: comma, which is what distinguishes an aside from a coordinated second predicate.
#: ⛔ EVERY DELIMITER, NOT ONLY THE COMMA (#14978 review, P1). The first cut stripped
#: `, … ,` and left the PARENTHESISED, BRACKETED, EM-DASHED and slashed spellings of the
#: same aside overrunning the six-word window: *"is not — under the current annual
#: spending plan — allocated 60 %"* and *"is not (under the current annual spending plan)
#: allocated 60 %"* both minted `60 + 70 = 130 %` while the comma version abstained. One
#: fact, four spellings — the class this module exists to decide ONCE.
#: ⛔ AND NO LENGTH BOUND, BECAUSE LENGTH MUST NOT DECIDE (#14978 review, P1). The comma
#: form carried `{1,160}`, so the SAME sentence minted at a 161-character aside and
#: abstained at 160 — a bound that exists for COST was deciding the ANSWER. This
#: substitution runs inside ONE clause segment (already bounded by the row), so the body
#: is unbounded here and the cost is still linear: the segment is scanned once.
#: ⛔ AND THE SUBSTITUTION MUST NOT DELETE THE NEGATION (#14978 review, P1): replacing the
#: aside with a SPACE removed `(not)` itself, so *"Marketing is (not) allocated 60 %"*
#: minted. An aside carrying a negation is replaced by `not`; every other aside by a space.
_ASIDE = re.compile(
    r"\([^()]+\)"                 # ( … )
    r"|\[[^\[\]]+\]"               # [ … ]
    r"|\u2014[^\u2014]+\u2014"       # — … —   (em dash)
    r"|\u2013[^\u2013]+\u2013"       # – … –   (en dash)
    r"|/[^/]+/"                   # / … /
    r"|,\s*[^,;!?]+,\s*")        # , … ,   (the comma form; closing comma required)


def _strip_asides(text: str) -> str:
    """Remove every parenthetical aside, KEEPING any negation the aside carried.

    ⛔ THE DECISION IS A WORD CLASS, NOT AN ALLOW-LIST (#14978 review round 31, P1). The
    previous cut kept the negation only when a token was in a closed set, so an adverb
    that happened not to be listed — `(not exactly)`, `(not usually)`, `(not strictly)` —
    was treated as a CONTRASTED NOUN and the negation was deleted, minting 130 %; the
    docstring three lines above already said an adverb is not a contrasted noun phrase.
    The rule now reads the shape:

      * `no <anything>` — a negation (`no plans` = does not plan, `no chance`);
      * `not` + a bare noun phrase with no verb, no adverb and no auxiliary — a CONTRAST
        (`(not sales)`), which does not deny the predicate;
      * anything else carrying a negation (an adverb, a verb, a modal, a contraction) —
        a negation of the predicate.
    """
    def _repl(match: re.Match[str]) -> str:
        body = match.group(0)
        if _NEGATION_WORD.search(body) is None:
            return " "
        inner = body.strip("([{—–/ ,])")
        words = [w.lower() for w in _WORD.findall(inner)]
        if not words:
            return " not "
        # `no …` is a negation in every shape (a quantifier, not a contrast marker).
        if words[0] == "no":
            return " not "
        # A bare `not <noun phrase>`: no verb, no modal, no adverb, no auxiliary.
        rest = [w for w in words[1:] if w not in _DETERMINERS]
        # ⛔ `not AS PLANNED`, `not IN SCOPE`, `not TO PLAN` (#14978 review round 32, P1):
        # a prepositional/adverbial head is none of the lexicon's classes, so it read as a
        # `not <bare NP>` CONTRAST and the negation was deleted — *"Marketing was, not as
        # planned, allocated 60 %"* wrote `130 %`.
        if rest and rest[0] in _PREPOSITIONAL_HEADS:
            return " not "
        if (words[0] == "not"
                and rest and len(rest) <= 3
                and not any(_is_predicate_word(w) for w in rest)):
            return " "
        return " not "

    return _ASIDE.sub(_repl, text)


_NEGATION_BEFORE_SHARE = re.compile(
    # ⛔ BOTH APOSTROPHES (#14978 review cycle 6, P1): a typographic `\u2019` is what
    # every word processor and CMS produces, and reading only the ASCII one left the
    # commonest spelling of the shape summed (`isn\u2019t allocated 60 %` + 70 % -> 130 %).
    # ⛔ `not only` / `not surprisingly` / `not unexpectedly` negate nothing.
    # ⛔ `never` AND `neither` ARE NEGATIONS TOO (#14978 review, P2): the vocabulary was
    # `not`/`n't`/`cannot`, so *"Marketing NEVER takes 60 % …"* and *"Neither marketing nor
    # sales takes 60 % …"* each minted `60 + 70 = 130 %` while `not` abstained.
    # ⛔ `no` IS A NEGATION (#14978 review, P1) — *"Marketing has no plans to take 60 %"*
    # minted `130 %` while *"does not plan to take 60 %"* abstained: one fact, two
    # spellings, opposite answers. The idioms that only LOOK negative (`no doubt`,
    # `no surprise`, `no wonder`) are excluded, as are the `no more than` / `no fewer
    # than` BOUNDS, which are read as caps and floors elsewhere and must not be swallowed
    # here. ⛔ `question` is NOT exempt wholesale: `no question THAT` asserts, but `no
    # question OF` DENIES (#14978 review, P2) — the preposition decides.
    r"(?:\bnot\b|\bnever\b|\bneither\b|\bno\b"
    r"(?!\s+(?:doubt|surprise|wonder|more|less|fewer|greater|earlier|later|sooner)\b)"
    # ⛔ `no longer` DENIES (#14978 review, P1) — it is "not any more", not a bound, so
    # listing `longer` with the comparatives read *"Marketing no longer takes 60 %"* as an
    # assertion and minted. Only `no longer THAN` is a bound.
    r"(?!\s+longer\s+than\b)"
    r"(?!\s+question\s+(?:that|whether|but)\b)|(?<=\w)n['\u2019]t|\bcannot\b)"
    r"(?!\s+(?:" + _NON_NEGATING_ALTERNATION + r")\b)"
    # ⛔ THE WINDOW IS THE CLAUSE SEGMENT, NOT A WORD COUNT (#14978 review round 29, P1).
    # `{0,6}` was a COST bound that decided the ANSWER: *"Marketing is not permitted under
    # the current policy to take 60 %"* — seven filler words — read as ASSERTED and wrote
    # `60 + 70 = 130 %`, while the same denial with the aside comma-delimited abstained.
    # The segment is already bounded by the clause boundary, so the filler is unbounded
    # here and the cost is one pass over the segment; a coordinated SECOND predicate is
    # still separated by `_COORDINATION`, which runs after this match.
    r"(?:\W*\w[\w'\u2019\-]*)*\W*$")

#: The terminator CANDIDATES of a clause boundary. Whether a candidate IS a boundary is
#: decided by `_is_boundary`, because the answer depends on the TOKEN before it and a
#: lookbehind cannot express that vocabulary.
#: ⛔ A PERIOD AFTER AN ABBREVIATION IS NOT A BOUNDARY (#14978 review cycles 7 and 28,
#: P0 + P1). Splitting on every `[.;:!?]` cut a DECIMAL (`40.5 %`), an ELLIPSIS and an
#: ABBREVIATION (`e.g.`, `U.S.`), discarded the negation that governed the share, and
#: resurrected it as asserted — `60 + 70 = 130 %` through `dispatch_connections`. A
#: "≥3 letters before the terminator" rule fixed `U.S.`/`e.g.` and then MINTED for every
#: four-letter one (`Prof.`, `Corp.`, `Inc.`, `Dept.`, `Univ.` — 18 of 20 tried), because
#: the fix was pinned only in the direction its own threshold covered. The rule is now the
#: abbreviation VOCABULARY plus "capital-initial and short", which is what an abbreviation
#: actually looks like, and `approved. Marketing` still splits.
#: ⛔ A `:` INSIDE AN IDENTIFIER IS NOT A BOUNDARY (#14978 review round 30, P2):
#: `https://…`, `1:1`, `9:30` all bound a negation away from its number. Both `;` and `:`
#: now require the whitespace a clause boundary has.
_TERMINATOR = re.compile(r"[.!?](?=\s)|;|:(?=\s)")
#: The token immediately before a terminator is read against this list.
_ABBREVIATIONS = frozenset({
    "approx", "assn", "bros", "cf", "corp", "dept", "dr", "e.g", "esp", "est", "etc",
    "fig", "gov", "i.e", "inc", "incl", "jr", "ltd", "max", "min", "mr", "mrs", "ms",
    "no", "prof", "pty", "resp", "rev", "sen", "sr", "st", "univ", "us", "vs",
    "v",
    # ⛔⛔ THE CONTRACT DESIGNATORS ARE DELIBERATELY **NOT** IN THIS LEXICON (#15045 re-review,
    # P1). An earlier cut of this PR added `sched`, `ex`, `art`, `para` and then nine more
    # (`exh`, `ch`, `annex`, `app`, `tab`, `vol`, `cl`, `reg`, `co`), on the reasoning that the
    # clause splitter "had the identical hole, so both seams are fixed by one entry".
    # ⛔ THAT REASONING COUNTED ONLY THE BENEFIT, AND THE COST IS A SILENCED REAL CONFLICT.
    # `_is_boundary` refuses to end a clause at ANY token in this lexicon, whatever follows it —
    # so once `annex` is here, a sentence that merely ENDS in the ordinary English word "annex"
    # no longer ends a clause, and a negation in the following sentence reaches the next one's
    # share. Measured for EVERY entry that was added (base `de39a8bba55` fires, both heads `None`):
    #
    #     "Marketing does not take 60% of the budget in the annex. Sales takes 70% of the budget."
    #       beside "Legal takes 40% of the budget."       base -> 70% + 40% = 110% … (real)
    #                                                     head -> None   (recorded NOWHERE)
    #     (_clause_segments base -> (0, 55)   head -> (0,))
    #
    # The same for `in the art.` / `app.` / `tab.` / `vol.` / `co.` / `reg.` / `ch.` / `ex.` /
    # `cl.` / `exh.` / `para.` / `sched.`; the control words `department` / `office` / `annexe`
    # keep firing on both. `annex`/`ch`/etc. are ordinary nouns, which is exactly why they are
    # safe HERE (a sentence may end on them) and unsafe in the SPLITTER.
    # ⛔ AND THE LEXICON IS NO LONGER WHAT THE MARKER SEAM NEEDS: `_statement_prefix_wide` refuses
    # to end a statement at a CAPITALISED token (`636dfe613c`'s rule), so `per Sched. A`,
    # `in Art. VI` and `per Exh. Alpha` are handled without any vocabulary at all.
    # ⛔ IT IS NOT FREE, AND AN EARLIER CUT OF THIS COMMENT CLAIMED IT WAS ("that rule cannot
    # silence a sentence, because a sentence does not end on a capitalised word"). A sentence
    # CAN, and this rule then reads on: when the next sentence states a number, that number is
    # read as the marker's value and the ceiling is REFUSED — `… agreed with Contoso. We have
    # five teams.` records nothing. That is the pinned fail-closed price of never letting a title
    # abbreviation hide a stated value, and it is why only the VALUE test uses the wide bound.
    # The designator rows stay pinned in `test_an_abbreviation_with_an_uppercase_continuation_…`
    # so this removal is guarded in the direction that matters.
})
#: A token at most this long that starts capitalised is an abbreviation (`Dept.`, `Inc.`).
_ABBREV_MAX_CAPITALISED = 4


def _aside_depths(text: str) -> list[int]:
    """How many bracket pairs enclose `position` (0 = plain clause text).

    ⛔ A TERMINATOR INSIDE AN ASIDE IS NOT A CLAUSE BOUNDARY (#14978 review round 29,
    P1). `;`/`:` used to break unconditionally, so *"Marketing is not (under the current
    plan; subject to review) allocated 60 %"* split at the semicolon INSIDE the
    parenthesis, discarded the negation outside it, and wrote `60 + 70 = 130 %` — one
    character away from the pinned aside spelling. The scan is linear and runs once per
    text (it is called from the memoised `_clause_segments` path via `_is_boundary`).
    """
    depths = [0] * (len(text) + 1)
    depth = 0
    for position, char in enumerate(text):
        depths[position] = depth
        if char in "([{":
            depth += 1
        elif char in ")]}" and depth:
            depth -= 1
    depths[len(text)] = depth
    return depths


def _is_boundary(text: str, match: re.Match[str], depths: list[int]) -> bool:
    """Whether the terminator at `match` really ends the clause it sits in."""
    if depths[match.start()]:
        return False
    if match.group(0) in (";", ":"):
        return True
    # An ELLIPSIS is one mark, not three boundaries: the last dot is preceded by another.
    if text[max(0, match.start() - 1):match.start()] in (".", "!", "?"):
        return False
    # The token immediately before, from a bounded window (a full-prefix slice per
    # terminator is O(n^2) over a row; 48 characters is longer than any abbreviation).
    window = text[max(0, match.start() - 48):match.start()]
    token = _WORD_TOKEN_BEFORE.search(window)
    if token is None:
        return True
    word = token.group(0)
    # A DOTTED token (`U.S.`, `e.g.`) is never a boundary.
    if "." in word:
        return False
    bare = word.strip(".")
    # ⛔ THE VOCABULARY DECIDES FIRST (#14978 review round 29, P1): `Prof. Smith`,
    # `Dept.`, `Inc.`, `No. 5` are abbreviations whatever follows them.
    if bare.lower() in _ABBREVIATIONS:
        return False
    # ⛔ AND AN UNLISTED SHORT CAPITALISED TOKEN NEEDS ITS RIGHT-HAND CONTEXT (#14978
    # review round 29, P2). `for Team. Sales` IS a sentence end (the next word is
    # capitalised), while `the team. sales` is not — the left token alone made a
    # one-letter change flip the answer.
    # ⛔ A SINGLE LETTER IS AN INITIAL (#14978 review round 32, P1): `per J. Smith` is
    # ordinary attribution, and the "capitalised and short" rule read `J.` as a sentence
    # end, discarded the negation before it and wrote `60 + 70 = 130 %`.
    if len(bare) == 1:
        return False
    if bare[:1].isupper() and len(bare) <= _ABBREV_MAX_CAPITALISED:
        following = _NEXT_WORD.match(text[match.end():].lstrip())
        return following is not None and following.group(0)[:1].isupper()
    return True


#: The word (letters/dots only) immediately preceding a position.
_WORD_TOKEN_BEFORE = re.compile(r"([A-Za-z][A-Za-z.]*)$")
#: The first word AFTER a position, for the abbreviation right-context test.
_NEXT_WORD = re.compile(r"([A-Za-z][A-Za-z.]*)")
#: A coordinated clause introduces a SECOND predicate, so the `not` no longer governs
#: this number (*"did not forecast this, and takes 60 %"*) — UNLESS the coordinated
#: clause carries its OWN negation (*"does not, and will not, take 60 %"*), which
#: governs it and must still suppress (#14978 review cycle 7, P0: reading every
#: coordination as an assertion wrote a NAND from that sentence).
#: ⛔ `however` IS NOT IN THIS SET (#14978 review, P1). A comma-`however` is a PARENTHETICAL
#: adverb, not a second predicate: *"Marketing does not, however, take 60 % of the budget."*
#: was read as ASSERTED and summed to `60 + 70 = 130 %` while the same sentence without
#: `however` abstained. A genuine second predicate after a contrast is joined by `;`/`.`
#: (which a sentence boundary already splits, see `_is_boundary`) or by `but`.
#: ⛔ A CONNECTIVE FOLLOWED BY AN AUXILIARY IS ELLIPTICAL, NOT A SECOND PREDICATE
#: (#14978 review, P2). *"We do not, but SHOULD, allocate 60 % …"* and *"did not, and HAS
#: never been, allocated 60 % …"* omit the verb — the modal is the SAME predicate restated —
#: so splitting there puts an auxiliary in the last segment and reads the share as
#: asserted: both minted `60 + 70 = 130 %`. *"did not forecast this, and TAKES 60 %"* has a
#: lexical verb after the connective and is still a second predicate.
_COORDINATION = re.compile(
    r"\b(?:and|but|although|while)\b"
    r"(?!\s*,?\s*(?:will|would|shall|should|can|cannot|must|may|might|is|are|was|were|be"
    r"|been|being|has|have|had|do|does|did|not)\b)",
    re.IGNORECASE)
#: The negation vocabulary the last-clause test reads. ⛔ `neither … nor` BELONGS HERE
#: (#14978 review, P2): *"Neither marketing nor sales takes 60 % …"* minted
#: `60 + 70 = 130 %` because the only negative in the sentence was outside this set.
_NEGATION_WORD = re.compile(
    r"(?:\bnot\b|\bnever\b|\bneither\b|\bno\b"
    r"(?!\s+(?:doubt|surprise|wonder|more|less|fewer|greater|earlier|later|sooner)\b)"
    # ⛔ `no longer` DENIES (#14978 review, P1) — it is "not any more", not a bound, so
    # listing `longer` with the comparatives read *"Marketing no longer takes 60 %"* as an
    # assertion and minted. Only `no longer THAN` is a bound.
    r"(?!\s+longer\s+than\b)"
    # ⛔ `no question THAT` asserts; `no question OF` DENIES (#14978 review, P2) — the
    # preposition decides, and exempting the noun wholesale made the denying spelling
    # mint: *"There is no question of marketing taking 60 %"* was summed to 130 %.
    r"(?!\s+question\s+(?:that|whether|but)\b)|n['\u2019]t|\bcannot\b)",
    re.IGNORECASE)

#: A percentage that is stated as a share of a named pool. The pool noun is
#: captured because two shares are only comparable when they are shares of the
#: SAME thing — "60 % of the budget" and "70 % of the headcount" never add up.
_SHARE = re.compile(
    # ⛔ THE DIGIT RUN IS BOUNDED, FOR THE REASON `_COUNT` ALREADY CARRIES (#14978 review
    # round 42, P2). `\d+` here is retried at EVERY start offset of a long digit run and
    # nothing can match without `%|percent` to close it, so `_SHARE.finditer` — called twice
    # per row by `extract_quantities` — was QUADRATIC in the row length on text this module
    # does not own: measured 2.35 s for `_SHARE.finditer` alone on 8 KB of digits, and
    # 261.4 s at 50 KB through `extract_quantities` (0.021 s at 500 digits, 5.14 s at 8 000 —
    # ~n^2). A percentage with more than 19 digits before or after the separator is not a
    # quantity this module should type anyway, so the cap costs no recall and makes the scan
    # linear — the same trade `_COUNT`'s own bound records. ⛔ AND THE RUN MUST NOT BE
    # ENTERED FROM ITS INTERIOR (#14978 re-review round 43, P3): without a lookbehind,
    # `12345678901234567890%` matched the 19 digits starting one character in and typed a
    # DIFFERENT number rather than abstaining — a wrong answer, which is the one outcome this
    # module forbids more strongly than silence. With it, an over-long run yields no
    # quantity at all.
    # ⛔ AND IT MUST REFUSE ONLY THE INTERIOR (#14978 re-review round 44, P2). The first form
    # was `(?<![\d.,])`, which read a comma or a full stop as evidence of a digit run even
    # when no digit preceded it: *"Sales takes,50% of the budget."* went from extracting 50
    # to extracting NOTHING, and the sum leg then read `60 <= 100` while `_mentions_share`
    # still admitted the pair — a certain 110 % of one budget recorded NOWHERE. Base-vs-head
    # measured the same loss for `about.60%`, `x,60%`, `budget.60%`, `budget,60%`. The two
    # fixed-width lookbehinds name the interior exactly: `(?<!\d)` refuses offset 1 of a long
    # run, and `(?<!\d[.,])` refuses `234.5%` inside `1,234.5%` — while `,60%` (two
    # characters back are `s,`) and `.60%` (`t.`) are kept. Python's `re` requires fixed
    # width, and both are.
    # ⛔ …AND A LEADING-DOT DECIMAL IS A DECIMAL (#15045, P1). The interior guard above reads
    # a `.` as part of a number only when a DIGIT precedes it, so `"takes .5% of the budget"`
    # matched `5` and typed **5 %** — ten times the stated share, which is the one outcome
    # this module forbids more strongly than silence:
    #
    #     extract_quantities("Marketing takes .5% of the advertising budget.")
    #         -> Fraction(5, 1)                     # WRONG: .5 % is 1/2
    #     check_pair("Marketing takes .5% …", "Sales takes 99.4% …")
    #         -> FIRES   (5 + 99.4 = 104.4 > 100)   # a fabricated over-allocation of one
    #                                               # budget: 0.5 + 99.4 = 99.9 is satisfiable
    #
    # A full stop IS the decimal point in English, so `.5` is 0.5 and the group is read as
    # `0.5`. ⛔ A LEADING COMMA IS NOT: no convention writes a decimal that way, so `,50%`
    # keeps its separator reading (`50`) and the round-44 recovery of that spelling stands.
    # ⛔ AND A FULL STOP THAT IS ALREADY THE END OF A STOP RUN IS NOT A DECIMAL POINT (#15045
    # re-review, P1). The first cut guarded only the LEFT-INTERIOR case (`\d[.,]`), so the LAST
    # dot of a trailing stop — an ellipsis, or a sentence stop with the space lost to OCR — was
    # read as a decimal point and the share was typed TEN TIMES TOO SMALL:
    #
    #     extract_quantities("Sales takes...5% of the budget.")   # base `de39a8bba55` -> 5
    #         -> Fraction(1, 2)                                  # this branch -> 1/2. WRONG
    #     check_pair("Engineering takes 99.4% of the budget.",
    #                "Sales takes...5% of the budget.")
    #         base -> FIRES (99.4 + 5 = 104.4 > 100, a REAL over-allocation)
    #         this branch -> None            # the real conflict recorded NOWHERE
    #
    # `(?<![.\u2026])` is the fix and it is deliberately NARROW: it refuses a leading dot only
    # where the character before it is another dot, i.e. the LAST dot of a stop run. `_is_boundary`
    # states the same rule in its own words — "An ELLIPSIS is one mark, not three boundaries" —
    # and an ellipsis is certainly not a decimal point. ⛔ THE CLASS IS TWO CODEPOINTS, NOT ONE
    # (#15045 re-review, P2): `…` (U+2026) IS a stop run and is not an ASCII dot, so
    # `"Sales takes….5% of the budget."` still typed **1/2** where base reads `5` — the same
    # wrong-number-plus-silenced-conflict pair the ASCII spellings were fixed for. `…` is the
    # ordinary ellipsis in extracted/OCR text, which is this module's stated input class.
    # ⛔ THE GUARD IS NOT WIDENED TO `[\w.]`, AND THAT IS A RECORDED DECISION OF THIS CHANGE,
    # NOT AN OVERSIGHT. `takes.50%` reads **0.50 %**, because this PR deliberately CORRECTED an
    # #14978 test that had pinned 50 % (see the PR body). Measured: widening the lookbehind to
    # `[\w.]` reverses that and reddens the full suite; that is how this arm was cut back once.
    # ⚠️ STATED RESIDUAL, in the wrong-number direction, recorded so the next lane does not
    # re-derive it: a WORD-ATTACHED dot is read as a decimal point, so a sentence stop whose
    # space was lost after a bare noun types the following whole number as a fraction —
    #   "…30% of the budget.20% of the budget is unallocated."   base `de39a8bba55` -> 20
    #                                                           this branch        -> 1/5
    # That spelling and `takes.50%` are the SAME question, and it is settled in one place: the
    # recorded decision above. Reversing it is a REOPEN of that decision, not a bug fix, and it
    # must be argued in its own home rather than done here by widening a lookbehind.
    r"(?<!\d)(?<!\d[.,])(?P<leaddot>(?<![.\u2026])\.(?=\d))?(?P<num>\d{1,19}(?:[.,]\d{1,19})?)\s*"
    r"(?:%|percent\b|per\s?cent\b)"
    r"(?:\s+of\s+(?:the\s+|our\s+|this\s+|that\s+)?"
    # ⛔ UP TO FOUR WORDS (#14978 review round 8, finding 4): at three, *"the sales and
    # marketing budget"* was captured as `sales and marketing` and the HEAD NOUN — the
    # only word the allocation table can recognise — fell outside the capture.
    r"(?P<pool>[A-Za-z0-9][\w&'\-]*(?:\s+[A-Za-z0-9][\w&'\-]*){0,3}))?",
    re.IGNORECASE)

#: "the whole budget" / "the entire pool" — an EXACT 100 % share, stated in words.
#: A business writes a full draw this way far more often than as "100 %", and the
#: reading is not a guess: "the whole X" is all of X. Anything vaguer ("most of the
#: budget", "a big chunk") is deliberately NOT matched, so the leg abstains.
#: ⛔ `full` is the one ambiguous alternation and it is DETERMINER-BOUND on purpose
#: (#14978 review round 4, finding 1): *"works full time"* is an adverb of effort, not
#: a claim on 100 % of a pool called `time`, and the determiner is what tells them
#: apart. ⛔ `whole`/`entire` HAVE adverbial readings too — *"the whole time"*, *"the
#: entire day"* — which is why NOTHING here is exempt from the allocation-pool test:
#: a whole-claim must still name a pool the closed table knows (`the whole L&D budget`
#: fires; `the whole time` abstains). An earlier cut exempted whole-claims and let
#: duration mint `200 % of one time` (#14978 review round 6, finding 8).
_WHOLE = re.compile(
    r"\b(?:the\s+(?:whole|entire|full)|whole|entire|100\s*%\s+of\s+the)\s+"
    r"(?P<pool>[A-Za-z0-9][\w&'\-]*(?:\s+[A-Za-z0-9][\w&'\-]*){0,2})",
    re.IGNORECASE)


def _fold_whole(folded: str) -> str:
    """Rewrite every "the whole X" speller to its numeric form.

    ⛔ ONE FACT HAS TWO SPELLINGS AND THE RESTATEMENT GUARD SAW THEM AS TWO FACTS
    (#14978 review round 3, finding 1 — P1). `extract_quantities` reads
    *"the whole budget"* and *"100 % of the budget"* as the SAME `100 pct:budget`, but
    `_comparable` folded only number words, percent spellings, numeric tokens and
    punctuation — never this speller. So the restatement key differed ({whole} vs
    {100%, of}), containment failed, and one fact reported twice summed to
    `100 + 100 = 200 % of one budget` and wrote a NAND. Measured before the fix on
    `whole`/`full`/`100 %` in both directions.

    Runs AFTER `_digitise` and the percent fold, so `"100 percent of the"` has already
    become `"100% of the"` and the numeric alternation catches it too — which is what
    makes the two spellings converge on ONE string.
    """
    return _WHOLE.sub(lambda m: "100% of the " + m.group("pool"), folded)

#: Closed period vocabulary. Two claims carrying DIFFERENT periods never compete —
#: the Q1/Q2 defect class, which is the most likely way an arithmetic leg
#: manufactures a new false-positive family if it is not a test.
#: ⛔ MONTH NAMES ARE NOT HERE, and that is the fix for #14924 review F10: bare
#: `may` is a MODAL VERB far more often than a month, and `IGNORECASE` with no
#: context guard read "we may take 60 % of the budget" as a May claim, which
#: `_period_ok`'s one-sided-period branch then turned into an abstention — a recall
#: loss in the exact direction this leg exists to fix (the `94 held / 0 written`
#: failure). Months are read by :data:`_CONTEXTUAL_MONTH` instead, which requires
#: something only a date supplies: a year beside the name, or a date preposition
#: before it. `mar`/`sep`/`jan` had the same shape at lower frequency.
#: ⛔ THE SUB-YEAR SPELLINGS (#14978 review round 19, finding 1). `H1`/`H2` were read
#: and `1H`/`2H` were not, and neither was the prose ordinal — so *"60% of the budget in
#: 1H 2025"* beside *"70% in 2H 2025"* collapsed to the shared YEAR and summed to 130 %,
#: while the `H1`/`H2` spelling abstained. Two halves of a year are different periods for
#: the same reason `{2025}` beside `{q1, 2025}` is (round 18): a finer unit means a
#: different denominator. The ordinals are normalised to the numeric form so one fact
#: spelled two ways is one token.
_PERIOD = re.compile(
    r"\b(q[1-4]|h[12]|[12]h|fy\s?\d{2,4}|20\d\d|19\d\d)\b",
    re.IGNORECASE)

#: A MULTI-YEAR SPAN (#14978 review round 20, finding 4): `2025-2026`, `2025 to 2026`,
#: `2025/26`. A share of one year and a share of a two-year budget have different
#: denominators, so the pair is undecidable — the same rule round 18 applied to
#: `{2025}` vs `{q1, 2025}`. Today `2025-2026` yields the single token `2025`, which
#: INTERSECTS a plain `2025` and sums `60 + 70` across two different wholes.
_YEAR_SPAN = re.compile(
    # ⛔ `(?<!\d)` NOT `\b` (#14978 review round 29, P1): a fiscal prefix abuts the year,
    # and a word boundary does not exist between `Y` and `2`, so `FY2025-2026` produced no
    # span token at all — its SECOND year survived as a bare `2026` and a two-year share
    # was summed with a one-year share (round 21's own defect, one prefix away).
    # ⛔ EVERY WAY ENGLISH WRITES A SPAN (#14978 review round 31, P1): with only
    # `-–—/to`, *"over 2025 through 2026"* and *"across 2025 and 2026"* left BOTH years as
    # standalone tokens, so a two-year denominator was summed with a one-year one — the
    # round-21 defect reached through a different connective. `and` is admitted only in
    # the `between/across/over/from X and Y` framing, because *"in 2025 and 2026"* is a
    # genuine two-year LIST and must still compete with a one-year claim.
    # ⛔ A FISCAL PREFIX ON BOTH ENDS (#14978 review round 32, P1): `FY25-FY26` matched
    # NOTHING, so its two `fy` tokens intersected a one-year `FY26` and a two-year
    # denominator was summed with a one-year one. Each end may now carry its own prefix.
    r"(?<!\d)(?:fy|cy|f\.y\.)?\s?(20\d\d|19\d\d|\d{2})\s*"
    r"(?:-|–|—|/|to|through|thru|across)\s*"
    r"(?:fy|cy|f\.y\.)?\s?(20\d\d|19\d\d|\d{2})\b"
    r"|\b(?:between|across|over|from)\s+(20\d\d|19\d\d)\s+and\s+(20\d\d|19\d\d)\b",
    re.IGNORECASE)

#: Prose ordinals for the sub-year units, folded to the numeric token.
_ORDINAL_PERIOD = re.compile(
    r"\b(?:the\s+)?(first|second|third|fourth|1st|2nd|3rd|4th|last)\s+"
    r"(quarter|half|(?:two|three|four|six|nine|2|3|4|6|9)\s+(?:quarters|months))"
    r"(?:\s+of)?\b",
    re.IGNORECASE)
_ORDINAL_WORD = {"first": "1", "1st": "1", "second": "2", "2nd": "2",
                 "third": "3", "3rd": "3", "fourth": "4", "4th": "4"}

#: A month NAME, spelled out for the two context patterns below.
_MONTH_NAMES = (r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
                r"jul(?:y)?|aug(?:ust)?|sep(?:t|tember)?|oct(?:ober)?|nov(?:ember)?|"
                r"dec(?:ember)?")

#: A month counts as a PERIOD only with date context (#14924 review F10). Two
#: accepted shapes: a year beside the name ("May 2027", "May of 2027") and a date
#: preposition before it ("in May", "during May", "as of May"). "We may allocate
#: 60 %" matches neither, so the hedge cannot become a period mismatch.
_CONTEXTUAL_MONTH = re.compile(
    rf"\b({_MONTH_NAMES})\s+(?:of\s+)?(?:19|20)\d{{2}}\b"
    rf"|\b(?:in|during|throughout|by|for|of)\s+({_MONTH_NAMES})\b",
    re.IGNORECASE)

#: A count unit word → the canonical unit. Closed on purpose: a unit outside this
#: table is not parsed, so "12 widgets of the budget" abstains rather than guesses.
_COUNT_UNITS: dict[str, str] = {
    "seat": "seat", "seats": "seat",
    "hour": "hour", "hours": "hour",
    "fte": "fte", "person": "person", "people": "person",
    "staff": "person", "staff member": "person", "staff members": "person",
    "head": "person", "heads": "person",
    "employee": "person", "employees": "person",
    "engineer": "person", "engineers": "person",
    "day": "day", "days": "day",
    "slot": "slot", "slots": "slot",
}
_COUNT = re.compile(
    # ⛔ THE DIGIT RUN IS BOUNDED (#14978 review, P2). `\d[\d,]*` followed by a unit
    # alternation backtracks at EVERY start position of a long comma-joined number run —
    # the shape a pasted spreadsheet column has — so `extract_quantities` was QUADRATIC
    # in the row length on text this module does not own: measured 4.24 s of a 4.28 s
    # call at 24.5 KB (5.5 KB 249 ms, 11.7 KB 1.08 s, 24.5 KB 4.43 s — 4x the input,
    # ~16x the time), and `_imprecise`/`check_pair` walk this per row and per pair. A
    # count with more than 25 digit/separator characters is not a quantity this module
    # should type anyway (the same exact-in/exact-out rule that makes money abstain), so
    # the cap costs no recall and makes the scan linear.
    r"\b(?P<num>\d[\d,]{0,24})\s*(?P<unit>"
    + "|".join(
        k.replace(" ", r"[\s\-]+") for k in sorted(_COUNT_UNITS, key=len, reverse=True)
    ) + r")\b",
    re.IGNORECASE)

#: Non-person collocations where bare `head` / `heads` denotes a site,
#: comparison, livestock, produce, or document rather than people (#14936).
_NON_PERSON_HEAD_AFTER = re.compile(
    r"^(?:(?:[^\S\r\n]|[\-\u2013\u2014])+to(?:[^\S\r\n]|[\-\u2013\u2014])+head\b"
    r"|[^\S\r\n]+up\b"
    r"|[\-\u2013\u2014](?:up|on)\b"
    # `head on collisions` — keep `heads on site` (people) allowed.
    r"|[^\S\r\n]+on[^\S\r\n]+(?:collisions?|crashes?|crash|impacts?|attacks?|approaches?|views?|competitions?|matches?|tests?|encounters?|races?)\b"
    r"|(?:[^\S\r\n]+|[\-\u2013\u2014])(?:offices?|quarters?|lights?|lines?|sets?|phones?|aches?|winds?|way|starts?|counts?|room|first)\b"
    r"|[^\S\r\n]+of[^\S\r\n]+(?:terms|agreements?|state|households?|cattle|livestock|sheep|poultry|chickens?|pork|beef|fish|grain|corn|wheat|hay|produce|fruit|flowers|trees?|lettuce|garlic|broccoli|cabbage|beer|foam)\b)",
    re.IGNORECASE,
)

#: Non-person nouns and shadowed count units modified attributively by `staff`,
#: `staff member`, `employee`, or `engineer` (`25 staff seats`, `25 engineer hours`,
#: `1 employee laptop`, `25 staff member laptops`).
_NON_PERSON_COUNT_AFTER = re.compile(
    r"^(?:['\u2019]s?)?(?:[^\S\r\n]+|[\-\u2013\u2014])(?:"
    r"seats?|hours?|days?|slots?|ftes?|people|person|"
    r"laptops?|accounts?|badges?|desks?|devices?|passes?|keys?|licen[cs]es?|"
    r"rooms?|offices?|emails?|records?|reports?|profiles?|machines?|workstations?|phones?|"
    r"expenses?|costs?|salar(?:y|ies)|wages?|benefits?|bonus(?:es)?|shifts?|vacations?|meetings?|"
    r"requests?|tickets?|roles?|positions?|titles?|"
    r"cuts?|layoffs?|redundanc(?:y|ies)|reductions?|loss(?:es)?|exits?|departures?|"
    r"turnovers?|attrition|training|courses?|workshops?|certifications?|surveys?|"
    r"appraisals?|reviews?|interviews?|complaints?|grievances?|promotions?|"
    r"projects?|tasks?|incidents?|cases?|claims?|audits?|inspections?|fines?|penalt(?:y|ies)"
    r")\b",
    re.IGNORECASE,
)

#: ⛔ THE UNITS THIS MODULE CAN ACTUALLY TYPE, as one exported set (#14978 review round 42,
#: P1). A declaration naming anything else is a rule that can NEVER fire — the arithmetic
#: only ever produces `pct`, `pct:<pool>` and the `_COUNT_UNITS` values — so
#: `declared_constraints.validate_constraint_rows` refuses it at load instead of reporting
#: a clean pack. Exporting it HERE, rather than re-spelling the closed set in the
#: validator, is what stops the two drifting: measured pre-fix, a `sumBound` with
#: `unit: people` (the natural spelling the template's own prose uses — "20 seats against
#: 25 people") loaded CLEAN and the rule was dead, while `unit: person` fired; the same
#: for `%` / `percent` / `PCT` against `pct`.
EXTRACTABLE_UNITS: frozenset[str] = frozenset({"pct"} | set(_COUNT_UNITS.values()))

#: Words that carry no information about WHICH pool a share belongs to. Stripped
#: from the captured noun so "the 2027 budget" and "the budget" compare equal
#: while "the budget" and "the headcount" do not.
_POOL_FILLER = frozenset({
    "a", "an", "the", "our", "this", "that", "their", "its", "total", "whole",
    "entire", "same", "full", "of", "and",
})
#: Where a pool name ENDS. The capture takes up to FOUR words so a pool called
#: "2027 budget" is not truncated at the digit, and these stopwords cut it before
#: a trailing clause ("... budget IN Q1", "... budget FOR the fund") can ride
#: along and make two mentions of ONE pool compare unequal.
_POOL_STOP = frozenset({
    # ⛔ `and` is NOT a stopword here (#14978 review round 8, finding 4): it broke
    # "the sales and marketing budget" down to "sales", which is in no allocation
    # table, so a true 130 % abstained. The boundary rule above is what keeps it honest.
    # ⛔ `on` IS A BOUNDARY (#14978 review round 10, finding 2): it is the complement
    # of `spend`, so *"we spend 60% of the budget ON marketing"* folded its pool to
    # `budget on marketing` — two "different pools" — and the headline quantitative
    # class silently abstained on the most natural English phrasing of it.
    "in", "at", "on", "for", "from", "during", "over", "by", "with", "to", "of",
    "per", "across", "this", "next", "last", "each", "every",
    # ⛔ COPULAS AND AUXILIARIES END A POOL NAME (#14978 review round 6, finding 7).
    # In the passive — *"60% of the budget is taken by marketing"* — the capture ran on
    # into the verb ("budget is taken"), so the two sides named different pools and a
    # TRUE 130 % of one budget abstained.
    "is", "are", "was", "were", "be", "been", "being", "has", "have", "had", "will",
    "would", "shall", "should", "can", "could", "may", "might", "must", "that",
    "which", "who", "its", "their",
})


#: Number words a sentence actually uses for a capacity or a headcount. Kept small
#: and EXACT: a mis-parsed number is a wrong arithmetic result, which is worse than
#: an abstention, so anything outside this table is simply not a quantity here.
_ONES = {"zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
         "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12,
         "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16,
         "seventeen": 17, "eighteen": 18, "nineteen": 19}
_TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60,
         "seventy": 70, "eighty": 80, "ninety": 90}
_WORD_NUM = re.compile(
    r"\b(?:(?P<tens>" + "|".join(_TENS) + r")(?:[\s-](?P<unit>" + "|".join(_ONES) + r"))?"
    r"|(?P<alone>" + "|".join(_ONES) + r"))\b",
    re.IGNORECASE)


@functools.lru_cache(maxsize=16)
def _clause_segments(text: str) -> tuple[int, ...]:
    """The offsets at which each CLAUSE SEGMENT of `text` begins.

    ⛔ COMPUTED ONCE PER SIDE, NEVER PER QUANTITY (#14978 review, P2). The negation and
    allocation tests each want "the clause that reaches this number", and the first cut
    spelled that `split(text[:index])` — an O(index) copy plus a full split,
    once per quantity, so the row walk was O(quantities x row length): measured on a
    sentence-dense row, 39 KB 0.56 s, 78 KB 2.10 s, 158 KB **8.41 s** (x2 input, ~x4
    time). `_digitise` is memoised on the same string, so this rides the same cache
    boundary and turns the per-quantity cost into a bounded slice inside ONE segment.
    """
    starts = [0]
    depths = _aside_depths(text)
    for match in _TERMINATOR.finditer(text):
        if _is_boundary(text, match, depths):
            starts.append(match.end())
    return tuple(starts)


@functools.lru_cache(maxsize=16)
def _digitise(text: str) -> str:
    """Rewrite the number WORDS this module understands as digits, once.

    ⛔ This is not a general numeral parser and must not become one. A capacity
    statement written "twenty-five people" is as exact as "25 people"; a statement
    written "a couple of dozen" is not, and stays unparsed so the leg ABSTAINS
    instead of inventing a number. Exact in, exact out, silence otherwise.
    """
    def _repl(m: re.Match[str]) -> str:
        if m.group("alone"):
            return str(_ONES[m.group("alone").lower()])
        total = _TENS[m.group("tens").lower()]
        if m.group("unit"):
            total += _ONES[m.group("unit").lower()]
        return str(total)
    return _WORD_NUM.sub(_repl, text)


@dataclass(frozen=True)
class Quantity:
    """A typed quantity: an exact value, a unit, and the words it came from."""

    value: Fraction
    unit: str
    verbatim: str


@dataclass(frozen=True)
class ConstraintVerdict:
    """What the arithmetic leg decided, and everything a reader needs to check it.

    ``expression`` is COMPUTED here — it is the string a NAND names, and it is the
    reason a model is never asked for the sum.
    """

    kind: str
    constraint_id: str
    expression: str
    terms: tuple[Quantity, ...]
    bound: Fraction
    unit: str
    period: tuple[str, ...] = ()
    #: The pack's own one-line justification. #14978 review NEW-7: the shipped
    #: template tells a pack author this "rides the decision record when the rule
    #: fires", and it did not — `as_record()` had no such key, so the audit's
    #: class (d) reader lost the reason exactly where it is most useful.
    description: str = ""

    def as_record(self) -> dict:
        return {
            "kind": self.kind,
            "constraint": self.constraint_id,
            "expression": self.expression,
            "bound": str(self.bound),
            "unit": self.unit,
            "period": list(self.period),
            "terms": [{"value": str(q.value), "unit": q.unit, "verbatim": q.verbatim}
                      for q in self.terms],
            "description": self.description,
        }


#: A thousands-separated integer (optionally with a decimal tail): `1,234`,
#: `1,234,567`, `1,234.5`. A comma here is a GROUP separator, never a decimal point.
_THOUSANDS = re.compile(r"^\d{1,3}(?:,\d{3})+(?:\.\d+)?$")

#: The one shape where a comma IS the decimal point: a bare run of digits with one or
#: two digits after it (`60,5`). Three digits after the comma is a GROUP (`1,234`), so
#: the two cannot be confused.
_DECIMAL_COMMA = re.compile(r"^\d+,\d{1,2}$")


def _share_number(match: re.Match[str]) -> Fraction | None:
    """The exact share a ``_SHARE`` match states, honouring a LEADING-DOT decimal.

    ``.5 %`` is one half of one percent, not five percent — a wrong number is worse than
    silence, so the leading dot is folded into the value as an integer part of ``0`` rather
    than left to `_num`, which has no reason to know that context (#15045).
    """
    if match.group("leaddot"):
        # ⛔ `"0" + num` WOULD TYPE `.5` AS `05` = 5 — the whole bug, reintroduced by the
        # fix for it (#15045 review). The dot has to travel with the digits.
        raw = match.group("num")
        # ⛔ …AND THE PREFIX MUST NOT LAUNDER A TOKEN `_num` REFUSES (#15045 review, P2).
        # `_num` refuses `1,2345` (both a decimal and a grouping are defensible) but ACCEPTS
        # `0.1,2345` = 2469/20000, because a present `.` settles the comma's role — so
        # prepending one turned a deliberate abstention into a typed number:
        #   "The licence takes .1,2345% of the budget." -> 0.12345 %, and with a 99.9 %
        #   partner that sums PAST 100 and writes a NAND out of nothing. A wrong number is
        #   worse than silence, so a leading dot is only a decimal over a BARE DIGIT RUN.
        if not raw.isdigit():
            return None
        return _num("0." + raw)
    return _num(match.group("num"))


def _num(raw: str) -> Fraction | None:
    r"""The exact number a token states, or ``None`` when it is ambiguous.

    ⛔ A THOUSANDS SEPARATOR IS NOT A DECIMAL POINT (#14978 review F2). The first cut
    replaced every ``,`` with ``.``, so ``"1,234 people"`` read as **1.234 people** —
    a silently wrong quantity that moved capacity verdicts in both directions
    (``"2,500 people"`` against a 1,000-seat licence read 2.5 and abstained where it
    should fire). The doctrine two paragraphs up is that a mis-parsed number is worse
    than an abstention, so the ambiguous shapes REFUSE rather than pick a reading:

    * both ``,`` and ``.`` present — the comma can only be a group separator;
    * ``\d{1,3}(,\d{3})+`` — a group separator;
    * ``\d+,\d{1,2}`` — a decimal comma (the European spelling);
    * any other comma (``1,23,4``, ``1,2345``) — ``None``, because both readings are
      defensible and this module does not guess.
    """
    text = raw.strip()
    if ("," in text and "." in text) or _THOUSANDS.match(text):
        # both separators present, or a grouped integer: the comma can only be a
        # GROUP separator (SIM114 combines the two branches; they are one rule).
        text = text.replace(",", "")
    elif _DECIMAL_COMMA.match(text):
        text = text.replace(",", ".")
    elif "," in text:
        return None
    try:
        return Fraction(text)
    except (ValueError, ZeroDivisionError):
        return None


def _fold_pool(raw: str | None) -> str | None:
    """The pool noun, folded to its informative words. ``None`` when unstated."""
    if not raw:
        return None
    words = [w for w in re.split(r"[^A-Za-z0-9&'\-]+", raw.lower()) if w]
    kept: list[str] = []
    for position, word in enumerate(words):
        # ⛔ THE `and` RULE RUNS FIRST (#14978 review round 10, finding 1). `and` is in
        # `_POOL_FILLER`, not `_POOL_STOP`, so an arm inside the stopword branch below
        # could never execute — the previous cut shipped unreachable code and a pin that
        # fired on `budget plan` vs `budget plan`.
        if word == "and":
            if any(w in _ALLOCATION_NOUNS for w in words[position + 1:]):
                continue
            break
        if word in _POOL_STOP:
            break
        if word in _POOL_FILLER or word.isdigit():
            continue
        kept.append(word)
    return " ".join(kept) or None


def extract_quantities(text: str) -> list[Quantity]:
    """Every quantity this module can type EXACTLY, in reading order.

    Money is deliberately absent: ``value_normalizer`` owns that contract and its
    refusals (``not_money_percent``, ``no_minor_unit``, ranges, bare symbols); a
    second money parser here would be a second semantics with its own bug class.
    A caller that needs money calls ``normalize_money`` and converts its
    ``amountMinor``/exponent into a :class:`Quantity` — one owner, no drift.
    """
    out: list[Quantity] = []
    if not isinstance(text, str) or not text.strip():
        return out
    text = _digitise(text)
    for m in _SHARE.finditer(text):
        val = _share_number(m)
        if val is None or _imprecise(text, m):
            continue
        pool = _fold_pool(m.group("pool"))
        unit = f"pct:{pool}" if pool else "pct"
        out.append(Quantity(value=val, unit=unit, verbatim=m.group(0).strip()))
    # ⛔ `_WHOLE`'S NUMERIC ALTERNATION OVERLAPS `_SHARE`, SO ONE FACT CAME BACK TWICE
    # (#14978 review round 4, finding 4). `_WHOLE` matches `100\s*%\s+of\s+the` AND
    # `_SHARE` matches `100% of the budget`, so *"Marketing takes 100% of the budget"*
    # yielded TWO identical `100 pct:budget` quantities while *"…the whole budget"*
    # yielded ONE. `_sum_term` requires exactly one, so the declared leg returned
    # OPPOSITE verdicts for the SAME fact depending on how it was spelled — the
    # numeric spelling silently losing the rule. A `_WHOLE` match whose span a `_SHARE`
    # match already covers is the same quantity, not a second one.
    share_spans = [m.span() for m in _SHARE.finditer(text)]
    for m in _WHOLE.finditer(text):
        if any(start <= m.start() and m.end() <= end for start, end in share_spans):
            continue
        # ⛔ THE SAME REFUSAL AS THE DIGITS (#14978 review round 15, finding 3).
        # `_WHOLE` skipped `_imprecise` entirely, so ONE fact had two behaviours
        # depending on how it was spelled: *"may take up to 100% of the budget"*
        # contributed nothing, while *"may take up to THE ENTIRE budget"* contributed
        # `100 pct:budget` and summed with a 25 % share to `125 %` — measured as a
        # written NAND through `nand_candidates`. Round 4 fixed the opposite asymmetry
        # (`100%` counted twice); this is the same one-fact-two-spellings class.
        if _imprecise(text, m):
            continue
        pool = _fold_pool(m.group("pool"))
        if pool:
            out.append(Quantity(value=Fraction(100), unit=f"pct:{pool}",
                                verbatim=m.group(0).strip()))
    for m in _COUNT.finditer(text):
        val = _num(m.group("num"))
        if val is None or _imprecise(text, m):
            continue
        unit_word = _WHITESPACE_RUN.sub(
            " ", m.group("unit").lower().replace("-", " ")
        )
        if unit_word in ("employee", "engineer", "staff member") and val != 1:
            continue
        tail = text[m.end():m.end() + 48]
        if unit_word in ("head", "heads") and _NON_PERSON_HEAD_AFTER.match(tail):
            continue
        if (unit_word in ("staff", "staff member", "staff members", "employee",
                          "employees", "engineer", "engineers")
                and _NON_PERSON_COUNT_AFTER.match(tail)):
            continue
        out.append(Quantity(value=val, unit=_COUNT_UNITS[unit_word],
                            verbatim=m.group(0).strip()))
    return out


#: A number that is one END of a RANGE is not an exact quantity (#14978 review round
#: 13, finding 1). `_SHARE`/`_COUNT` match the tail of `40-70%` and of `between 15 and
#: 25 people` (the head has no unit word after it), so *"takes 40-70% of the budget"*
#: beside *"sales takes 50%"* was minted as `70 + 50 = 120` — while `40 + 50 = 90` is a
#: consistent reading of the pair. The module's doctrine is exact-in/exact-out, silence
#: otherwise, so a range end contributes NO quantity: the leg abstains.
#: ⛔ THE UNIT MAY BE REPEATED ON EACH END OF THE RANGE (#14978 review round 19, finding
#: 3). Both patterns required the connector to sit directly beside the NUMBER, so
#: *"between 10 PEOPLE and 25 people"* — and *"from 10 people to 25 people"* — was not
#: recognised as a range and both ends were summed: 35 against a 20-seat licence, a NAND.
#: The exact spelling `_RANGE_BEFORE`'s docstring names ("between 10 and 25 people") did
#: abstain, which is why the gap survived. An optional measure word is tolerated on
#: either side of the connector, and BOTH ends are refused.
_RANGE_UNIT = r"(?:%|percent|per\s?cent|people|person|staff(?:[\s\-]+members?)?|heads?|employees?|engineers?|seats?|slots?|hours?|days?|ftes?)?"
#: ⛔ THE LEFT CONTEXT IS BOUNDED, AND THE DIGIT RUN WITH IT (#14978 review, P2). The
#: prefix test ran `_RANGE_BEFORE.search(text[:match.start()])` over an UNBOUNDED slice of
#: the row, and `\d[\d.,]*` followed by an anchored `$` re-scans every start position —
#: QUADRATIC in the length of the text, on capture text this module does not own. Measured
#: on the unbounded form with a comma-joined numeric list (the shape a pasted spreadsheet
#: column has): 5.5 KB 249 ms, 11.7 KB 1.08 s, 24.5 KB 4.43 s — 4x the input, ~16x the
#: time — and `_imprecise` runs once per quantity, with `nand_candidates` -> `check_pair`
#: calling it per row and per pair. Bounding the window makes it constant work per
#: quantity, and the digit cap keeps the scan linear INSIDE the window. The window is far
#: wider than any real left edge: the longest spelling the pattern admits is
#: `between 1,234,567,890 people and ` ≈ 33 characters, so 96 leaves ~3x headroom — and
#: the failure direction if a pathological spelling ever exceeded it is an unrefused
#: range end (a minted sum), which is why the window is generous rather than tight.
_RANGE_LOOKBEHIND = 96
#: ⛔ THE WINDOW COUNTS CONTENT, NOT CHARACTERS (#14978 review, P2). A raw 96-character
#: slice let PADDING push a range's own `between 10 people … and` out of the window:
#: 76 spaces (or tabs, or newlines — a column-padded table dump, a wrapped captured span)
#: re-opened round 19's P1 and both ends were summed, `35 person against a capacity of 20
#: seat`. So the slice is taken RAW-but-generous and WHITESPACE-COLLAPSED before the
#: pattern sees it, which makes the window insensitive to padding up to
#: `_RANGE_LOOKBEHIND_RAW` characters. Beyond that it is a declared limit, pinned: a
#: captured span with more than ~1 KB of pure whitespace between a range's two ends is not
#: a range this leg can prove.
_RANGE_LOOKBEHIND_RAW = 1024
#: How far AFTER a quantity its own modifier phrase is looked for (#14978 review, P2).
#: Bounded for the same reason as `_RANGE_LOOKBEHIND`: the tail was sliced and scanned in
#: full per quantity, which made the walk quadratic in the row length.
_TAIL_LOOKAHEAD = 256
_TAIL_LOOKAHEAD_RAW = 1024
#: A run of whitespace, collapsed before either window is matched (#14978 review, P2).
_WHITESPACE_RUN = re.compile(r"\s+")


def _content_window(text: str, start: int, end: int, *, keep: int) -> str:
    """`text[start:end]` with whitespace collapsed, cut to its last `keep` characters.

    ⛔ PADDING IS NOT CONTENT (#14978 review, P2). Both windows below were sized against
    the LONGEST SPELLING their pattern admits, but a raw slice spends its budget on the
    whitespace between the words: 76 spaces between *"between 10 people"* and *"and 25
    people"* pushed the range's own head out of a 96-character look-behind, both ends were
    summed, and a real range became a fabricated capacity NAND. Collapsing first means the
    budget is spent on the words the pattern actually reads.
    """
    if end <= start:
        return ""
    return _WHITESPACE_RUN.sub(" ", text[start:end])[-keep:]

#: ⛔ A LEADING-DOT DECIMAL IS A DECIMAL HERE TOO (#15045 review round 2, P2). `_SHARE`
#: learned that `.5` is one half — but this guard still required a leading DIGIT, so
#: `between .5% and 2%` did not read as a range while `between 0.5% and 2%` did, and the
#: same fact typed differently through `extract_quantities` (a public entry point) depending
#: on how it was spelled. Measured at `884cf8fb921`: the `.5` spelling leaves its term in the
#: `pct` pool while its partner lands in `pct:budget`, so the two terms never sum.
_RANGE_DIGITS = r"\.?\d[\d.,]{0,40}"
_RANGE_BEFORE = re.compile(
    rf"(?:{_RANGE_DIGITS}\s*{_RANGE_UNIT}\s*(?:-|–|—|to)\s*|"
    rf"\bbetween\s+{_RANGE_DIGITS}\s*{_RANGE_UNIT}\s+and\s*)$",
    re.IGNORECASE)
#: ⛔ THE SAME DIGIT RUN AS `_RANGE_BEFORE`, OR THE TWO ENDS OF ONE RANGE TYPE DIFFERENTLY
#: (#15045 re-review, P2). `_RANGE_BEFORE` was made leading-dot aware and `_RANGE_AFTER` was
#: left spelling its own `\d[\d.,]*`, so the `.5` end of a range was invisible to the AFTER
#: test while the `0.5` end was seen — one fact, two typings, on the same public entry point:
#:
#:     extract_quantities("Marketing takes 3% to .5% of the budget.")   -> [3]  (share kept)
#:     extract_quantities("Marketing takes 3% to 0.5% of the budget.")  -> []   (range refused)
#:
#: The `.5` spelling therefore left `3` as an EXACT share with its partner dropped, which is a
#: wrong reading of a range rather than the abstention the other spelling gives. Sharing
#: `_RANGE_DIGITS` is what makes the two ends one rule instead of two that can drift again.
_RANGE_AFTER = re.compile(
    rf"^\s*(?:-|–|—|to)\s+{_RANGE_DIGITS}\s*{_RANGE_UNIT}", re.IGNORECASE)

#: An UPPER-BOUND or APPROXIMATING modifier makes a number a CAP, not an allocation
#: (#14978 review round 13, finding 2). *"the fund may take up to 60%"* beside *"the
#: co-investor may take up to 70%"* was summed to 130 % — but two caps are compatible
#: (55 % + 60 % satisfies both). Same on the count surface: *"up to 25 people"* against
#: a 20-seat licence is compatible at 10. `"no more than 60%"` abstained only by
#: accident (the role table rejected the verb), which is how the missing rule went
#: unnoticed. Abstaining here costs recall on the rare document that states a cap AND is
#: over it; minting here costs a fabricated NAND, which is the defect #14924 exists to
#: remove.
#:
#: ⛔ ONLY UPPER BOUNDS AND APPROXIMATIONS (#14978 review round 15, finding 4). An
#: earlier cut also refused `at least`/`more than`/`greater than`/`minimum` — and for
#: those the sum bound is CERTAIN, not uncertain: `>= 60` plus `70` is `>= 130 %` of one
#: budget, which is impossible, so the answer must FIRE. Refusing them turned a decidable
#: conflict into silence. A lower bound therefore participates exactly as a plain number
#: does, and the accumulation it produces is a floor on the total, which is the direction
#: that proves a conflict rather than inventing one.
#: ⛔ ONE TABLE, THREE PATTERNS (#14978 review round 32, P1). The prefix table, the
#: postfix table and the count's ahead-test were three hand-written lists of the same
#: concept, so they drifted: `at best`/`at worst`/`at the most`/`at the outside` were
#: postfix-only, and *"At best, marketing takes 60 %"* — the SAME two caps as the
#: sentence-final spelling — was summed to `130 %` on the share, declared-`sumBound` and
#: capacity legs. They are now derived from this tuple, so a member cannot exist in one
#: position and not the other.
_BOUND_PHRASES = (
    r"up\s+to", r"at\s+most", r"at\s+the\s+most", r"at\s+the\s+very",
    r"at\s+best", r"at\s+worst", r"at\s+the\s+outside", r"at\s+the\s+very\s+outside",
    # ⛔ THE SYNONYM FAMILY (#14978 review round 33, P1): *"we expect 60 % at the top end"*
    # is the same cap as `at the outside`, and every one of these minted in BOTH positions.
    r"at\s+the\s+top\s+end", r"at\s+the\s+upper\s+end", r"at\s+the\s+high\s+end",
    r"at\s+the\s+ceiling", r"at\s+its\s+peak",
    r"tops", r"capped\s+at", r"not\s+exceeding", r"maximum(?:\s+of)?", r"max\.?",
    r"ceiling\s+of", r"limited\s+to",
    r"no\s+more\s+than", r"not\s+more\s+than", r"no\s+greater\s+than",
    r"no\s+fewer\s+than", r"fewer\s+than", r"less\s+than", r"below", r"under",
)
#: An APPROXIMATION is not an exact number, whichever side of it the word sits on
#: (#14978 review round 31-32): the prefix list had `roughly` while the postfix list did
#: not, and neither had `give or take` — so *"60 % of the budget, give or take"* was
#: summed with `70 %` as if both were exact draws.
_APPROX_PHRASES = (
    r"or\s+so", r"or\s+less", r"or\s+thereabouts", r"give\s+or\s+take",
    r"more\s+or\s+less", r"plus\s+or\s+minus",
    r"around", r"about", r"roughly", r"approximately", r"approx\.?", r"nearly",
    r"almost", r"circa", r"some", r"estimated", r"ballpark",
)
_BOUND_SYMBOL = re.compile(r"(?:≤|<=|≦|＜|<|~|≈|∼|—)\s*$")

#: ⛔ A LOWER BOUND IS NOT A CAP (#14978 review round 16, finding 4). The cap rationale is
#: about UPPER bounds — two caps are compatible, so a cap must not be summed. For a LOWER
#: bound the total is at least the sum, so `>= 25` against a 20-seat licence IS a conflict.
_LOWER_BOUND = re.compile(r"\b(?:no|not|never)\s+(?:less|fewer)\s+than\s*$", re.IGNORECASE)
#: Whether a matched quantity is spelled as a PERCENTAGE (share) or as a COUNT. The two
#: differ in how far their postfix modifier is looked for — see `_imprecise`.
_PERCENT_SPELLED = re.compile(r"%|\bper\s?cent\b", re.IGNORECASE)

_BOUND_ANY = "|".join(_BOUND_PHRASES)
_APPROX_ANY = "|".join(_APPROX_PHRASES)
#: A bound phrase in fronted adverbial position — it opens the clause segment and a comma
#: closes it (`At best, …`). Anchored at the segment start, so a bound belonging to a
#: LATER clause cannot reach the number.
#: ⛔ DERIVED, NOT HAND-WRITTEN (#14978 review round 33, P1): the first cut matched the
#: bare table, so a fronted phrase needs a preposition the table mostly does not spell
#: (`At MAXIMUM, …`) and the `at the very most` continuation was blocked by the truncated
#: `at the very` member. Both spellings minted while their postfix twins abstained.
#: ⛔ Each member in BOTH spellings: some are bare nouns that a fronted adverbial must
#: take a preposition for (`At maximum, …`), and some are ALREADY adverbial and must not
#: gain one (`Up to, …` — prefixing it produced `at up to`, which matched neither).
_FRONTED_MEMBERS = tuple(rf"(?:{p}|at\s+(?:{p}))" for p in _BOUND_PHRASES)
_FRONTED_BOUND = re.compile(
    rf"\s*(?:at\s+the\s+very\s+(?:{_VERY_CAP})|{'|'.join(_FRONTED_MEMBERS)}"
    rf"|{_APPROX_ANY})\s*,",
    re.IGNORECASE)

#: ⛔ THE TRUNCATED `at the very` IS NOT PART OF THE PREFIX TABLE (#14978 review round
#: 32): it exists in `_BOUND_TRAILING` only so `_TRUNCATED_VERY` + `_CAP_CONTINUATION` can
#: judge what FOLLOWS it. Deriving `_BOUND_WORD` from the whole tuple made
#: *"60 % of the budget at the very least"* — a FLOOR — read as a cap inside the match and
#: dropped the quantity, silencing a lower bound's total.
_BOUND_MID = "|".join(p for p in _BOUND_PHRASES if p != r"at\s+the\s+very")
_BOUND_WORD = re.compile(
    rf"\b(?:{_BOUND_MID}|{_APPROX_ANY})"
    # ⛔ PUNCTUATION BEFORE THE NUMBER (#14978 review round 20, finding 2): the POSTFIX
    # path lstrips `" \t,;"`, the PREFIX path required nothing but whitespace — so
    # *"takes, at most, 60%"* and *"the max. 60%"* escaped the refusal and two compatible
    # caps were summed, on all three legs (implicit, declared `sumBound`, capacity).
    r"[\s,;:()\[\]]*$",
    re.IGNORECASE)

#: `at the very` is its own alternative because the greedy pool capture can cut it BEFORE
#: `most` (`"60% of the budget at the very"`), so requiring the full phrase would leave
#: the truncated form unmatched (#14978 review round 18, finding 1). What follows the
#: truncated form is judged by `_TRUNCATED_VERY` in `_imprecise`, BEFORE this table runs.
_BOUND_TRAILING = re.compile(
    rf"\b(?:{_BOUND_ANY}|at\s+the\s+very|{_APPROX_ANY})\b",
    re.IGNORECASE)
#: A postfix approximator, anchored at the start of the tail (an approximator further
#: away belongs to another phrase). Kept for the count/short forms.
_APPROX_TRAILING = re.compile(rf"(?:{_APPROX_ANY})\b", re.IGNORECASE)
#: The count's clause cut reads the same phrases, so it cannot disagree with the tail test.
_COUNT_BOUND_AHEAD = rf"\s*(?:{_BOUND_ANY}|{_APPROX_ANY})\b"
#: Where a COUNT's postfix-modifier search stops: `, at most` is this number's own phrase,
#: while a comma that opens a NEW CLAUSE (or does not introduce a bound at all) ends it.
_CLAUSE_TERMINATOR = re.compile(
    rf"[.!?]|;(?!{_COUNT_BOUND_AHEAD})|,\s*(?:and|but|while|although)\b|,(?!{_COUNT_BOUND_AHEAD})")


def _is_cap_window(window: str) -> bool:
    """Whether a window of words states an UPPER bound or an approximation."""
    if _LOWER_BOUND.search(window):
        return False
    return bool(_BOUND_WORD.search(window) or _BOUND_SYMBOL.search(window))


def _imprecise(text: str, match: re.Match[str]) -> bool:
    """Whether this match is a RANGE end or carries a bounding modifier.

    Both mean the number is not an exact quantity, and an exact quantity is the only
    thing the arithmetic here is allowed to add.

    ⛔ WHERE THE MODIFIER IS LOOKED FOR (#14978 review rounds 15 and 16). Three windows,
    each chosen from a measurement, because the obvious one was wrong three different
    ways:

      - INSIDE the match. `_SHARE`'s pool capture is greedy, so a postfix modifier is
        already part of `match.group(0)` by the time this runs (`"60% of the budget at
        most"` matched whole). Testing `text[match.end():]` alone saw only a bare
        percentage's tail, i.e. exactly the shape where a cap cannot matter.
      - A SHORT window after the match, for `", at most"`.
      - The 24 characters BEFORE, for `"up to 60%"`.

    ⛔ NOT the whole clause (#14978 review round 16, finding 5). A clause-wide search
    refused *"60% of the budget, and the plan allows a maximum of three tranches"* — the
    modifier bounds TRANCHES, not the share — and turned a real 130 % into silence. A
    modifier belongs to this number only when it is part of the share phrase or
    immediately after it.

    ⛔ AND NOT A SPLIT ON `[.;!?]` (round 16, finding 2): that split cut a DECIMAL
    percentage at its own point (`"60.5% …"` → `"60"`), so the postfix cap stayed
    invisible for every decimal share.
    """
    # ⛔ A FRONTED CAP (#14978 review round 32, P1): *"At best, marketing takes 60 %"* is
    # the SAME two caps as the sentence-final spelling, but the prefix test requires the
    # phrase to sit immediately before the number, so the fronted form was summed to
    # `130 %` on the share, declared-`sumBound` AND capacity legs while its twin
    # abstained. A bound phrase that OPENS the clause segment and is followed by a comma
    # is fronted adverbial position, not a bound on a later clause.
    _cut = max(match.start(), 0)
    _starts = _clause_segments(text)
    _seg = _starts[bisect.bisect_right(_starts, _cut) - 1]
    if _FRONTED_BOUND.match(text[_seg:_cut]):
        return True
    if _RANGE_BEFORE.search(_content_window(
            text, max(0, match.start() - _RANGE_LOOKBEHIND_RAW), match.start(),
            keep=_RANGE_LOOKBEHIND)):
        return True
    # ⛔ EVERY WINDOW IS BOUNDED, AND THE TAIL IS SLICED ONCE (#14978 review, P2). The
    # three lookaheads below each ran over `text[match.end():]` — a copy of the WHOLE
    # remainder, per quantity, so `extract_quantities` was O(quantities x row length):
    # measured 3.4 s on a 154 KB row carrying 4,000 shares, and `check_pair` walks this
    # per row AND per pair. `_TAIL_LOOKAHEAD` is far longer than any modifier phrase the
    # patterns admit (`at the very least` / `at most for the first year`), so no cap, floor
    # or range-end spelling loses its window; a modifier further away than 256 characters
    # is not part of this share's phrase, which is the rule the rounds above settled.
    tail = _content_window(
        text, match.end(), min(len(text), match.end() + _TAIL_LOOKAHEAD_RAW),
        # ⛔ A PARENTHESISED OR QUOTED MODIFIER IS STILL THIS NUMBER'S (#14978 review
        # round 31): the tail was stripped of commas/spaces only, so *"60 % of the budget
        # (at the most) for the first year"* began with `(` and every cap test missed it.
        keep=_TAIL_LOOKAHEAD).lstrip(" \t,;(\"'")
    if _RANGE_AFTER.match(tail):
        return True
    if _is_cap_window(match.group(0)):
        return True
    # ⛔ THE CONTINUATION DECIDES, AND IT IS READ THE SAME WAY THE CAP TEST READS IT
    # (#14978 review round 20). Round 19 tested a RAW 16-character window while the cap
    # path 22 lines below tests `text[match.end():].lstrip(" \t,;")` — so ONE comma or
    # semicolon between the share and the phrase pushed `least` out of the window, the
    # floor test missed, and the bare `at the very` alternative then classified the FLOOR
    # as a CAP and dropped the quantity. Measured: *"Marketing takes 60% of the budget, at
    # the very least"* beside *"Sales takes 70% of the budget, at the very least"* — at
    # least 130 %, certain — was SILENCE, while the comma-less spelling fired. One
    # spelling, two outcomes, and the survivor was the one the cap path's own comment
    # says must be handled.
    if _FLOOR_TRAILING.search(tail):
        return False
    if _TRUNCATED_VERY.search(match.group(0)):
        # A cap only when the next word is a CAP head (see `_VERY_CAP_HEADS`) or the
        # sentence ends there; every other continuation is not a bound on THIS number.
        # ⛔ THE SENTENCE-END ARM WAS UNREACHABLE (#14978 review round 35, P3): the tail
        # always retains the sentence's terminating punctuation, so `tail.strip()` was
        # never empty and *"… 60% of the budget at the very."* fell through to the cap-head
        # test as `"."`, failed it, and was summed as an exact draw. Stripping the
        # punctuation is what makes the arm mean what this comment says.
        return bool(_CAP_CONTINUATION.match(tail)) or not tail.strip(" \t,;:.!?\"'")
    # ⛔ THE TRAILING TABLE MUST ALSO RUN INSIDE THE MATCH (#14978 review round 18,
    # finding 1). Only `_is_cap_window` was consulted there, and it holds
    # `_BOUND_WORD`/`_BOUND_SYMBOL` — none of `_BOUND_TRAILING`'s `or so` / `or less` /
    # `or thereabouts` / `at the very most`. So the very spellings the comment above says
    # are swallowed by the greedy pool capture were invisible in exactly that position:
    # measured, `"60% of the budget or so"` beside `"70% of the budget or so"` wrote
    # `130%` through `nand_candidates`.
    # ⛔ SEARCHED ACROSS THE MATCH/TAIL BOUNDARY (#14978 review round 33, P1): `_SHARE`'s
    # greedy pool capture stops mid-phrase (*"60 % of the budget at the top"* + `end.`), so
    # a search of the MATCH alone never sees the phrase and a cap was summed as an exact
    # draw. The tail is the same bounded window the other postfix tests read.
    # ⛔ …but only the THREE WORDS the capture can have cut (#14978 review round 33): the
    # full tail is a 256-character window, and searching all of it let a NEIGHBOURING
    # object's own modifier (`…, and the plan allows a maximum of three tranches`) silence
    # this quantity — the exact defect `test_a_modifier_bounding_ANOTHER_object_is_not_this_cap`
    # pins. A phrase split by the greedy capture leaves at most its last word or two.
    joined = match.group(0) + " " + " ".join(tail.split()[:3])
    for phrase in _BOUND_TRAILING.finditer(joined):
        # …and the phrase must BEGIN inside the match: a phrase that begins in the TAIL is
        # another object's modifier (`subject at most to board review`) and is the anchored
        # `.match(tail)` test's business, not this one's.
        if phrase.start() < len(match.group(0)):
            return True
    # The window must ALSO fit the longest alternative: `at the very most` is 16
    # characters, so a 16-character window could never contain it after a leading space
    # or comma — an alternative that was unreachable at every input.
    # ⛔ ANCHORED AT THE START OF THE TAIL, NOT THE END (#14978 review round 19, finding
    # 2). With `$` the cap counted only when it was the LAST thing in the window, so a cap
    # followed by any prepositional phrase was invisible: *"60% of the budget at most for
    # the first year"* beside *"70% … at most for the first year"* was summed to 130 %,
    # and *"25 people at most for the new office"* wrote a capacity NAND. The narrowing
    # that a clause-wide search needed (so *"…, and the plan allows a maximum of three
    # tranches"* stays unmatched) is preserved by requiring the modifier IMMEDIATELY after
    # the share phrase, which is what "a cap is part of the phrase or right after it" means.
    # ⛔ A COUNT'S CAP CAN FOLLOW ITS PREDICATE (#14978 review, P1). The anchor above is
    # right for a SHARE — `_SHARE`'s greedy pool capture can swallow intervening words, so
    # only an immediately-following modifier is provably this share's. A COUNT has no pool
    # capture, so its tail always begins with the predicate and the bound sits after it:
    # *"25 people need access at most."* against a 20-seat licence wrote a capacity NAND
    # while *"We need 25 people at most …"* abstained. The search is cut at the first
    # clause terminator, so *"…, and the plan allows a maximum of three tranches"* still
    # cannot reach it — the case the anchor was narrowed for.
    if _APPROX_TRAILING.match(tail):
        return True
    if (_PERCENT_SPELLED.search(match.group(0)) is None
            and _BOUND_TRAILING.search(_CLAUSE_TERMINATOR.split(tail)[0])):
        return True
    if _BOUND_TRAILING.match(tail):
        return True
    return _is_cap_window(text[max(0, match.start() - 24):match.start()])


def _side_total(quantities: Sequence[Quantity], unit: str) -> Quantity:
    """The SUM of one side's quantities in a role — never its first member.

    ⛔ A SIDE IS A POOL, NOT A CHOICE (#14978 review round 16, finding 5). See the
    capacity branch for the two opposite wrong cuts this replaces. The `verbatim` names
    the terms so a verdict can be read back to the sentences it came from.
    """
    total = sum((q.value for q in quantities), Fraction(0))
    return Quantity(value=total, unit=unit,
                    verbatim=" + ".join(q.verbatim for q in quantities))


@functools.lru_cache(maxsize=32)
def period_tokens(text: str) -> frozenset[str]:
    """The periods a statement names, folded. Two DIFFERENT sets never compete."""
    if not isinstance(text, str):
        return frozenset()
    # ⛔ BOTH ENDS OF A SPAN ARE NEUTRALISED, NOT ONLY THE FIRST (#14978 review round
    # 21, finding 1). Only `group(1)` was suppressed, so `2025-2026` still yielded a
    # standalone `2026` token BESIDE its span marker: `{2026, span:2025-2026}` then
    # INTERSECTED a plain `2026` in `_period_ok` and *"60% of the budget in 2026"* was
    # summed with *"70% of the budget in 2025-2026"* to `130% of one budget` — two
    # different denominators, so a fabricated NAND from the product capture path. The
    # reverse direction (`2025` vs `2025-2026`) was already covered, which is why the
    # only pin could not see it: the guard's stated rule held for the FIRST year of a
    # span and failed for the second.
    # ⛔ SUPPRESSED POSITIONALLY, NOT BY VALUE (#14978 review, P2). `span_years` was a
    # SET of the years any span mentions, so a row that merely NAMED a span lost an
    # unrelated standalone year: *"Fund A takes 60 % of the budget in 2026, and the
    # 2025-2026 plan confirms it"* yielded `{span:2025-2026}` and SILENCED the legitimate
    # *"70 % in 2026"* claim. A `_PERIOD` match is dropped only when its OWN span lies
    # OVERLAPS a year span's — not "lies inside" (#14978 review round 30, P1): `_PERIOD`
    # matches the `FY2025` of `FY2025-2026` from the `F`, i.e. it STARTS BEFORE the span,
    # so a containment test left `fy2025` alive beside `span:2025-2026` and a one-year
    # share was summed with a two-year one — the same defect at the span's FIRST year.
    span_ranges = [m.span() for m in _YEAR_SPAN.finditer(text)]
    tokens = {m.group(1).lower().replace(" ", "") for m in _PERIOD.finditer(text)
              if not any(lo < m.end() and m.start() < hi for lo, hi in span_ranges)}
    # A month is dated only by its context (#14924 review F10) — see _CONTEXTUAL_MONTH.
    # Normalised to its THREE-letter form, which is what `_FINE_PERIOD` names, so a
    # full spelling ("January") compares at the same granularity as the bare one.
    for match in _CONTEXTUAL_MONTH.finditer(text):
        name = next(g for g in match.groups() if g)
        tokens.add(name.lower()[:3])
    # ⛔ A RELATIVE PERIOD DATEDS A STATEMENT JUST AS A DATED ONE DOES (#14978 review
    # round 13, finding 6). This pattern was defined and never referenced, so
    # *"having spent 45% of the budget LAST YEAR"* named no period at all and the
    # one-sided rule below could not see it. Every other period spelling already
    # reaches `_period_ok`; leaving the relative ones out made the guard's own period
    # rule depend on how the author spelled the date.
    for match in _RELATIVE_PERIOD.finditer(text):
        tokens.add("rel:" + match.group(1).lower() + match.group(2).lower())
    # ⛔ A SPAN IS NOT ONE YEAR (#14978 review round 20, finding 4). `2025-2026` must not
    # read as `{2025}`, or it intersects a plain `2025` and two shares of two different
    # wholes are summed. The span is folded to a marker that intersects nothing.
    for match in _YEAR_SPAN.finditer(text):
        first = match.group(1) or match.group(3)
        second = match.group(2) or match.group(4)
        # ⛔ NORMALISED TO FOUR DIGITS (#14978 review round 31, P2): the marker carried
        # the RAW spelling, so `2025-26` and `2025-2026` — the same span — never
        # intersected, and two shares of the same two-year budget went silent.
        # `FY25-FY26` gives two two-digit years; expand from the century of the other end
        # (or of `fy26`), which is the only reading a fiscal year has.
        if len(first) == 2 and len(second) == 4:
            first = second[:2] + first
        elif len(first) == 2 and len(second) == 2:
            first, second = "20" + first, "20" + second
        elif len(second) == 2 and len(first) == 4:
            second = first[:2] + second
        tokens.add("span:" + first + "-" + second)
    for match in _ORDINAL_PERIOD.finditer(text):
        ordinal = _ORDINAL_WORD.get(match.group(1).lower(), "1")
        unit = match.group(2).lower()
        # A COUNTED form ("first two quarters", "first six months") names a sub-year
        # block, not a single quarter — fold it to H1/H2 by position, because that is the
        # granularity the other spelling of the same fact (`H1`/`H2`) already carries.
        if unit not in ("quarter", "half") and "quarter" not in unit and "month" not in unit:
            tokens.add("h" + ordinal)
        elif "quarter" in unit:
            tokens.add("q" + ordinal)
        elif "month" in unit:
            tokens.add("h" + ordinal)
        else:
            tokens.add("h" + ordinal)
    return frozenset(tokens)


#: A RELATIVE period — `last year`, `previous quarter`, `prior month`, `this year` — that
#: `_PERIOD` does not name because it carries no digits.
_RELATIVE_PERIOD = re.compile(
    r"\b(last|previous|prior|this|next)\s+(?:fiscal\s+)?(year|quarter|month)s?\b",
    re.IGNORECASE)

#: The FINER period units. A shared year does not reconcile two different quarters:
#: "60 % in Q1" and "70 % in Q2" of 2027 intersect on the year and are still about
#: different periods. Comparing only the finest granularity each side names is what
#: makes that case abstain instead of adding.
_FINE_PERIOD = re.compile(
    r"^(q[1-4]|h[12]|[12]h|jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)$")

#: A calendar year, at its own granularity. `{q1, 2025}` and `{q1, 2026}` share a quarter
#: and are still different periods (#14978 review round 15, finding 2).
_YEAR_TOKEN = re.compile(r"^\d{4}$")


def _period_ok(a: str, b: str) -> tuple[bool, tuple[str, ...]]:
    """Whether two statements can be talking about the SAME period.

    * neither side names a period → yes (an unscoped statement is about the thing
      as such);
    * exactly one side names a period → NO. We do not know that the unscoped claim
      is about that period, and reading it as if it were is how a share gets added
      to a share it was never measured against;
    * both name one, at the same granularity, and they do not intersect → NO (the
      Q1/Q2 case, which must never add);
    * both name one and intersect at the finest granularity present → yes.
    """
    # ⛔ NO `aware` SWITCH (#14978 review round 13, finding 6): every call site passed
    # `aware=True`, so the `aware=False` branch returned "same period" unconditionally
    # and nothing could reach it — a parameter that reads like a live option and never
    # executes. A caller that wants to skip the period rule simply does not call this.
    pa, pb = period_tokens(a), period_tokens(b)
    if not pa and not pb:
        return True, ()
    if bool(pa) != bool(pb):
        return False, tuple(sorted(pa | pb))
    # ⛔ EVERY GRANULARITY BOTH SIDES NAME MUST AGREE (#14978 review round 15, finding
    # 2). This used to return "same period" as soon as the FINEST tokens intersected, so
    # `{q1, 2025}` and `{q1, 2026}` — two different QUARTERS OF DIFFERENT YEARS — were
    # read as one period and summed to `60 + 70 = 130 %`; the same held for
    # `q1 last year` vs `q1 this year` and `January 2025` vs `January 2026`. That is the
    # Q1/Q2 defect class one granularity over, which is exactly the class this rule
    # exists to close: a shared quarter does not reconcile two different years any more
    # than a shared year reconciles two different quarters.
    fine_a = {t for t in pa if _FINE_PERIOD.match(t)}
    fine_b = {t for t in pb if _FINE_PERIOD.match(t)}
    year_a = {t for t in pa if _YEAR_TOKEN.match(t)}
    year_b = {t for t in pb if _YEAR_TOKEN.match(t)}
    rel_a = {t for t in pa if t.startswith("rel:")}
    rel_b = {t for t in pb if t.startswith("rel:")}
    for left_set, right_set in ((fine_a, fine_b), (year_a, year_b), (rel_a, rel_b)):
        if left_set and right_set and not (left_set & right_set):
            return False, tuple(sorted(pa | pb))
    # ⛔ A FINEST-GRANULARITY MISMATCH ABSTAINS (#14978 review round 18, finding 2).
    # `{2025}` beside `{q1, 2025}` passed the loop above (the year sets intersect) and fell
    # through to "same period", so *"60% of the budget in 2025"* was summed with *"70% in
    # Q1 2025"* — but the two shares have DIFFERENT DENOMINATORS (a year and a quarter), so
    # no 130 % of one whole is implied: a $100M annual budget with a $25M Q1 gives
    # marketing 60 % of the year and sales 70 % of the quarter, which are simultaneously
    # true. This is the same relation round 15 fixed from the other side (`{q1,2025}` vs
    # `{q1,2026}`), and `_FINE_PERIOD`'s own comment states the rule: "Comparing only the
    # finest granularity each side names is what makes that case abstain instead of
    # adding." A side that names a finer unit is measured against a different whole.
    if bool(fine_a) != bool(fine_b):
        return False, tuple(sorted(pa | pb))
    if fine_a and fine_b:
        return True, tuple(sorted(fine_a & fine_b))
    if not (pa & pb):
        return False, tuple(sorted(pa | pb))
    return True, tuple(sorted(pa & pb))


def check_pair(a: str, b: str, *,
               constraints: Sequence[Any] | None = None,
               kinds: Iterable[str] | None = None,
               subjects: Iterable[str] | None = None,
               kinds_a: Iterable[str] | None = None,
               kinds_b: Iterable[str] | None = None,
               ) -> ConstraintVerdict | None:
    """``ConstraintVerdict`` when the numbers make ``a`` and ``b`` impossible together.

    ``None`` means this leg cannot decide — and that is a RESULT, not a failure:
    the caller escalates or abstains, and never reads ``None`` as "compatible".

    Two sources are checked, in this order:

    1. **the implicit share rule** — two percentages of the SAME pool, in the same
       period, summing past 100. This needs no declaration because a percentage of
       one whole is arithmetic, not a business rule.
    2. **declared ``sumBound`` / ``capacity`` constraints** — every quantity in the
       constraint's unit, bound to the constraint's kind, summing past its bound. The
       declaration supplies which things pool and what the bound is; the arithmetic
       is here.

    ``kinds`` restricts the answer to verdict kinds the caller cares about. #14924
    review F9: it used to be accepted and never read, so a caller filtering by kind
    silently got every kind — the shape that reads as a working filter and is not
    one. A filtered-out verdict does not end the search: the next source is tried,
    and ``None`` still means "this leg cannot decide".

    ``subjects`` is the pair's shared subject set (the entity names the caller
    resolved). A DECLARED constraint is applied only when its ``on`` names one of
    them — the declaration supplies the subject set, which is the whole point of
    declaring rather than inferring (#14978 review NEW-2). ``None`` means "the caller
    named these constraints deliberately" and applies them as given.

    ``kinds_a`` / ``kinds_b`` are the KINDS each SIDE declares. ``on`` names "the kind
    whose instances are the TERMS" (``declared_constraints``'s own worked example),
    so which side's kinds gate the rule depends on the kind:

    * ``sumBound`` sums the terms of ``on``, so BOTH sides must be instances and the
      gate is the SHARED set (``kinds_a & kinds_b``);
    * ``capacity`` is gated on the kinds of the ROW that STATES THE CAPACITY — the
      pack's ``on`` describes the licence, not the demand. Gating it on the pair's
      union made the rule fire when the ceiling was stated about something else
      entirely (measured: an auditorium's 200 seats against a licence permitting 250
      people, a fabricated NAND), and gating it on "either side" cannot tell which
      side stated it.

      ⚠️ **ROW granularity is the limit, and it is measured rather than assumed.** A
      row's kinds are the union over every entity it mentions, so a sentence that
      states the ceiling about a venue AND mentions the licence supplies the declaring
      kind itself: *"The auditorium at Acme HQ holds 200 seats, and the Acme licence
      covers the venue."* beside *"The Acme licence permits 250 people on site."*
      still writes a NAND when both entities resolve onto that row. Closing it needs
      the capacity quantity bound to the ENTITY it is stated about — per-quantity
      subject attribution, which the resolver does not supply today. It is pinned as a
      limitation (`test_row_level_kind_union_permits_the_multi_entity_fabrication`) and recorded as remaining work on #14924, not claimed as solved.

    Passing the pair's UNION as ``subjects`` was measured letting one instance plus
    one unrelated claim fire a rule, so the per-side evidence is passed separately
    rather than folded into one set.
    """
    if not isinstance(a, str) or not isinstance(b, str):
        return None
    # ⛔ MATERIALISE `subjects` ONCE — A GENERATOR WOULD BE CONSUMED BY THE FIRST
    # CONSTRAINT AND LEAVE THE OTHERS WITH NOTHING (#14978 review cycle 3, P2 — MEASURED).
    # `Iterable[str] | None` is the declared type, so a caller may legally pass a
    # generator; the specs below each re-read it, and a spent generator reads as an
    # empty set — which this gate's own rule treats as "no shared evidence", so the
    # SECOND declared constraint decided against a pair the first had refused. Measured:
    # `subjects=(s for s in ("acme",))` with two capacity specs returned
    # `incompatible_under_constraint` where `subjects=["acme"]` returned `None`. No
    # shipped caller passes a generator today (`connection_dispatch._triage_one` passes a
    # set, the eval passes nothing), so this closes the hole the type opens rather than a
    # live failure — the reason it is fixed here and not argued away as latent.
    if subjects is not None:
        subjects = tuple(subjects)
    # ⛔ A SENTENCE IS NOT INCOMPATIBLE WITH ITSELF (#14978 review F4). Duplicate
    # ingestion is exactly when two rows carry ONE sentence, and the arithmetic leg
    # happily read it as two shares and returned `60% + 60% = 120% of one budget` —
    # a node NAND-ed with itself, which `ranking.py` records as pathological. The
    # gate is here, at the authority, so every caller inherits it; the candidate
    # source skips the pair too, so it does not even reach triage.
    if a == b:
        return None
    # ⛔ TWO OPTIONS ARE NOT TWO DRAWINGS ON ONE POOL (#14978 review round 18, finding
    # 1). See `_POSSIBILITY`. Pair-level on purpose: one hedged side against one
    # asserted side still decides (that is `test_a_hedge_is_not_read_as_the_month`,
    # which exists because refusing it was the `94 held / 0 written` recall loss); it is
    # only when NEITHER side asserts a draw that the arithmetic has nothing to add up.
    if _possibility_frame(a) and _possibility_frame(b):
        return None
    # ⛔ A DISJUNCTION OF SHARES IS NOT TWO DRAWS (#14978 review round 20, finding 1).
    # Pair-level for the same reason `_POSSIBILITY` is: the guard is about what the PAIR
    # asserts. *"Marketing takes 60% of the budget, OR sales takes 70%"* beside *"sales
    # takes 70%"* is SATISFIED by its second branch, and the `either … or` spelling summed
    # the SAME 70 % with itself — `70% + 70% = 140% of one budget`, a node NAND-ed against
    # its own content. The capacity leg has had this guard since round 16; the share leg,
    # the restatement arithmetic and the declared `sumBound` leg had none.
    # ⛔ A DISJUNCTION **OF SHARES** IS NOT TWO DRAWS — and only that disjunction counts.
    # The word appearing anywhere used to refuse the pair, which turned the leg off for
    # *"… for tools or training"* and *"… by cheque or transfer"* (see
    # `_alternatives_joined`). A `merge=union`-style split ACROSS the two rows
    # (*"Either marketing takes 60 %"* / *"or sales takes 70 %"*) is one sentence, so a
    # side that LEADS with the connective is read as joining them too.
    if (_alternatives_joined(a) or _alternatives_joined(b)
            or _leads_with_alternative(a) or _leads_with_alternative(b)
            or _trails_with_alternative(a) or _trails_with_alternative(b)):
        return None
    allowed = None if kinds is None else frozenset(str(k) for k in kinds)
    qa, qb = _asserted_quantities(a), _asserted_quantities(b)
    if not qa and not qb:
        return None
    # ⛔ One side is enough for a DECLARED capacity: "the licence" states no number,
    # the pack declares the ceiling, and "25 people need access" states the demand.
    # The implicit share rule below is the one that needs both sides — a share of one
    # whole needs two shares to add.

    # ── 1. the implicit share rule ─────────────────────────────────────────
    shares_a = [q for q in qa if q.unit.startswith("pct")] if qb else []
    shares_b = [q for q in qb if q.unit.startswith("pct")] if qa else []
    for sa in shares_a:
        for sb in shares_b:
            pool_a = sa.unit.split(":", 1)[1] if ":" in sa.unit else ""
            pool_b = sb.unit.split(":", 1)[1] if ":" in sb.unit else ""
            # ⛔ An UNSTATED pool on both sides is not evidence of the same pool.
            # Two bare percentages can be shares of different wholes, so this leg
            # abstains rather than assume — the assumption is exactly the
            # "60 % in Q1 / 70 % of headcount" false family.
            if not pool_a or pool_a != pool_b:
                continue
            # ⛔ AN ALLOCATION POOL IS REQUIRED, not merely a shared noun (#14978
            # review rounds 4 and 6, findings 1 and 2). A noun outside the closed table
            # is not a whole: *"the build takes 60% of the time"* beside *"testing
            # takes 70% of the time"* is duration, not 130 % of one pool — and an
            # earlier cut of this fix dropped this test while adding the role test,
            # which reintroduced the family for every noun the table does not know.
            if not _is_allocation_pool(pool_a):
                continue
            if not (_quantity_is_allocation(a, sa) and _quantity_is_allocation(b, sb)):
                continue
            # ⛔ A RESTATEMENT IS NOT TWO SHARES (#14978 review round 4, finding 1).
            # Byte-identical sides are refused in `check_pair`, but *"Marketing takes
            # 60 % of the budget"* and *"According to the CFO, marketing takes 60 % of
            # the budget"* are one fact reported twice, and the leg summed them to
            # 120 %. ⚠️ Equal VALUES are not the test on their own — *"the onboarding
            # programme consumes the whole budget"* and *"the certification drive
            # consumes the whole budget"* are two claimants of one whole (100 + 100),
            # and a conflict. The test is CONTAINMENT: a restatement adds attribution
            # around the same sentence.
            if sa.value == sb.value and _is_restatement(a, b, pool_a):
                continue
            ok, period = _period_ok(a, b)
            if not ok:
                continue
            total = sa.value + sb.value
            if total > 100:
                # #14924 review F2: ONE vocabulary for one concept. This rule is a
                # sum bound of 100 over one pool, so it mints `sumBound` — the kind
                # `declared_constraints.CONSTRAINT_KINDS` declares and the declared
                # leg returns. It used to mint the invented `sum_le`, a second
                # spelling nothing declared and `check_pair(kinds=…)` could not match.
                verdict = ConstraintVerdict(
                    kind="sumBound",
                    constraint_id=SHARE_OF_ONE_WHOLE,
                    expression=(f"{_fmt(sa.value)}% + {_fmt(sb.value)}% = "
                                f"{_fmt(total)}% of one {pool_a} — more than there is"),
                    terms=(sa, sb), bound=Fraction(100), unit="pct", period=period)
                if allowed is None or verdict.kind in allowed:
                    return verdict

    # ── 2. declared constraints ────────────────────────────────────────────
    for spec in constraints or ():
        decider = _declared_verdict(spec, a, b, qa, qb, subjects=subjects,
                                    kinds_a=kinds_a, kinds_b=kinds_b)
        if decider is None:
            continue
        if allowed is not None and decider.kind not in allowed:
            continue
        return decider
    return None


#: Every spelling of the percent sign this module reads, folded to ONE form. The
#: extractor already treats them as the same quantity, so a guard that compares text
#: must too, or the same fact written twice in two spellings sums to 120 %.
_PERCENT_SPELLINGS = re.compile(r"\s*(?:%|per\s?cent\b|percent\b)", re.IGNORECASE)


#: A numeric token as a sentence writes one: `60`, `60.0`, `060`, `60,0`, `1,234.5`.
_NUMERIC_TOKEN = re.compile(r"\d[\d.,]*\d|\d")

#: Everything in a comparable text that is NOT part of the claim: punctuation,
#: brackets, quotes. `%` is kept, because it is what distinguishes "60%" from "60".
_PUNCTUATION = re.compile(r"[^0-9a-z%]+")


def _canonical_number(token: str) -> str:
    """One numeric token in its canonical spelling, or the token unchanged.

    ⛔ NUMERIC EQUIVALENCE IS PART OF "THE SAME FACT" (#14978 review round 6, finding
    6). Folding number WORDS and percent spellings still let one fact ingested as
    `60%` beside `60.0%`, `060%` or `60,0%` sum to 120 % — the same duplicate-ingest
    class, one spelling class over. `_num` is the module's own parser, so the guard and
    the extractor now read a number the same way; an unparseable token is left alone.
    """
    value = _num(token)
    if value is None:
        return token
    return _fmt(value) if value.denominator != 1 else str(value.numerator)


@functools.lru_cache(maxsize=64)
def _comparable(text: str) -> str:
    """A text reduced to the form this module COMPARES: canonical numbers, one `%`.

    `_digitise` folds number words; this adds the percent spellings, whitespace and a
    canonical spelling for every numeric token, so `"sixty percent of the budget"`,
    `"60% of the budget"` and `"60.0 % of the budget"` become the same string. Used
    only for the restatement test — never for extraction, which needs the verbatim
    text it quotes.
    """
    folded = _digitise(text or "").lower()
    folded = _PERCENT_SPELLINGS.sub("%", folded)
    folded = _NUMERIC_TOKEN.sub(lambda m: _canonical_number(m.group(0)), folded)
    # ⛔ THE WHOLE-SPELLER IS PART OF THE CLAIM TOO (#14978 review round 3, finding 1).
    # `extract_quantities` already reads `"the whole budget"` and `"100% of the
    # budget"` as one `100 pct:budget`, so a text comparison that does not fold them
    # the same way reads ONE fact as TWO and sums it to `200% of one budget`.
    folded = _fold_whole(folded)
    # ⛔ PUNCTUATION IS NOT PART OF THE CLAIM (#14978 review round 9, finding 1).
    # Canonicalising the numbers while leaving `,` and `.` in place kept the test a
    # CHARACTER containment, so ONE comma of attribution defeated it:
    # `"Marketing takes 60% of the budget."` beside
    # `"Marketing takes 60% of the budget, according to the CFO."` summed to
    # `60 + 60 = 120% of one budget` and wrote a NAND between one fact and itself.
    # Folded AFTER the numeric pass: `60.0`/`60,0` must be canonicalised as numbers
    # first, or splitting on the decimal separator would turn `60.0` into two tokens.
    folded = _PUNCTUATION.sub(" ", folded)
    return " ".join(folded.split())


def _fold_inflection(token: str) -> str:
    """One comparable token with its NUMBER folded away — plural or 3rd person.

    ⛔ THE RESTATEMENT TEST IS ABOUT THE CLAIM, NOT THE SPELLING (#14978 review round
    9, finding 1). Character containment missed the same fact re-verb'd —
    `"Fund A takes 60% of the budget."` beside `"Fund A will take 60% of the
    budget."` — so a restatement was read as two shares and summed to 120 %.

    ⛔ ONLY THE PLURAL/3rd-PERSON `-s`, AND THAT IS DELIBERATE (#14978 review round 10,
    finding 1). A first cut also stripped `-ing`/`-ed`, which COLLIDED REAL WORDS:
    `building`→`build`, `marketing`→`market`, `staffing`→`staff`. Two claimants of one
    whole — `"the building takes 60 %"` beside `"the build takes 60 %"` — then compared
    EQUAL and the real conflict was suppressed into silence. That is the one direction
    this module forbids, and a suffix rewrite cannot tell an inflection from a distinct
    noun.

    ⚠️ RECORDED RESIDUALS, not claimed as fixed — both are suppression-side, which is
    the direction to prefer when only one is avoidable:
      - a PRESENT-PARTICIPLE restatement (`"Fund A takes 60 %"` beside `"Fund A is
        taking 60 %"`) still sums to 120 %. Folding `taking`→`take` needs the `-e`
        restoration rule that makes `building`→`build` collide.
      - `-s` also collides a few INDEPENDENT lemmas (`sale`/`sales`, `premise`/
        `premises`, `corp`/`corps`), so a pair differing only by that trailing `s` at an
        equal value compares as a restatement. Judged not reachable from a plausible
        document pair — the two sentences would have to be token-identical after folding
        — but it is a residual, not a guarantee. (#14978 review round 3, finding 3.)
    """
    if len(token) > 3 and token.endswith("s") and not token.endswith("ss"):
        token = token[:-1]
    return token


def _claim_tokens(comparable_text: str) -> frozenset[str]:
    """The SET of words a comparable text claims, inflection folded — the restatement key.

    Takes an ALREADY-`_comparable` text (the caller folds once and reuses it, so the
    percent count and the token set cannot disagree about which normalisation ran).

    A set, not a sequence: attribution wraps the claim on either side and may be
    interleaved, so no ordered relation holds. Containment either way is the test
    (`_is_restatement`), which keeps the two-claimants case distinct: *"the onboarding
    programme consumes the whole budget"* and *"the certification drive consumes the
    whole budget"* share no containment and stay a conflict.
    """
    return frozenset(_fold_inflection(t) for t in comparable_text.split())


def _pool_of(unit: str) -> str:
    """The POOL string a `pct:<pool>` unit names — the key a claim is counted under.

    ⛔ THE SUM IS PER POOL (#14978 review round 5, finding 1). An early count of
    allocation shares across the WHOLE text meant a
    longer text that restates the claim AND mentions one more share of the same value
    was read as a second claimant — *"Sales takes 80% of the budget, and the remaining
    20% of the budget is allocated to marketing"* summed to `160%`, and *"…, having
    spent 45% of the budget last year"* re-opened round 4's own finding under a
    different verb. Both pairs are simultaneously true; both wrote a NAND. The sum loops
    over pairs whose POOL strings are equal, so the count uses that same equality —
    verbatim, because a head-noun guess here would let the counter and the sum disagree
    about which pool they are talking about.
    """
    return unit.partition(":")[2] if ":" in unit else ""


#: A DISJUNCTION of shares is not two asserted draws (#14978 review round 20, finding 1).
#: *"Marketing takes 60% of the budget, or sales takes 70%"* beside *"Sales takes 70%"* is
#: SATISFIED by its second branch, and the `either … or` spelling summed the same 70 % with
#: ITSELF (`140% of one budget`). The capacity leg has had this guard since round 16; the
#: share leg, the restatement arithmetic and the declared `sumBound` leg had none.
_DISJUNCTIVE = re.compile(r"\b(?:or|either)\b", re.IGNORECASE)

#: A percentage SHARE, as a token, whether or not the arithmetic leg would accept the
#: number (a cap or a range is refused by `_imprecise`, but it is still a share in a
#: disjunction). Used only by `_alternatives_joined`.
_PERCENT_TOKEN = re.compile(
    # ⛔ BOUNDED FOR THE SAME REASON AS `_SHARE` (#14978 review round 42, P2): this pattern
    # is run by `_mentions_share` over every candidate row too, so an unbounded `\d+` gave
    # the quadratic scan a second door into `extract_quantities` that closing only one of
    # them would have left open. ⛔ BOUNDED IS NOT ENOUGH — it needs `_SHARE`'s interior
    # lookbehinds for the same reason `_SHARE` bounds for `_PERCENT_TOKEN`'s (#14978
    # re-review round 44, P2): `_mentions_share` is what ADMITS the pair, so a token pattern
    # that reads `12345678901234567890%` as a share while `_SHARE` correctly types nothing
    # leaves the pair admitted with a zero quantity — the silent half of the same bug.
    r"(?<!\d)(?<!\d[.,])(?:\.(?=\d))?\d{1,19}(?:[.,]\d{1,19})?\s*"
    r"(?:%|percent\b|per\s?cent\b)",
    re.IGNORECASE)


def _mentions_share(text: str) -> bool:
    """Whether ``text`` states a SHARE — an accepted quantity, or a percentage token."""
    return bool(extract_quantities(text or "")) or bool(_PERCENT_TOKEN.search(text or ""))


def _alternatives_joined(text: str) -> bool:
    """Whether `or` / `either` JOINS TWO QUANTITIES, rather than anything else.

    ⛔ THE GUARD IS SCOPED TO THE DISJUNCTION IT IS ABOUT (#14978 review, P1). The
    round-20 guard read `\\b(?:or|either)\\b` over the RAW sentence and refused the
    pair wherever the word appeared — so an `or` joining anything at all turned the
    whole arithmetic leg off for that pair. Measured on the tree before this fix:

      *"Engineering takes 60 % of the budget for tools or training."* + *"Sales takes
      70 % of the budget."*  ->  `None` (a certain 130 % recorded nowhere)
      *"We take 60 % of the budget, by cheque or transfer."* + *"Sales takes 70 %"*
      ->  `None`
      *"… and either figure is provisional."* + a 70 % share  ->  `None`

    All three are a real sum of one pool that the leg computes correctly with the
    disjunction removed — the silent recall loss this module exists to remove. A
    disjunction speaks about the SHARES only when it sits BETWEEN them, so the test
    is whether shares fall on BOTH sides of it.

    ⚠️ **THE TRADE, STATED IN BOTH DIRECTIONS** (#14978 review cycle 5, P2). A share
    that is ONE branch of a disjunction whose other branch states no number
    (*"Marketing takes 60 % of the budget, or we hire an agency instead."*) is still
    treated as asserted and can be summed — a fabrication, and the shape this test
    cannot separate from *"for tools or training"* without a verb-object model of the
    alternative. It predates this test and is pinned as a limitation
    (`test_a_disjunction_with_a_non_share_branch_is_a_stated_limit`), which is the
    recall this test buys priced honestly rather than claimed away.
    """
    if not isinstance(text, str) or not text:
        return False
    for match in _DISJUNCTIVE.finditer(text):
        left, right = text[:match.start()], text[match.end():]
        # ⛔ "HAS A QUANTITY" IS NOT "IS A SHARE" (#14978 review cycle 4, P0).
        # `extract_quantities` deliberately REFUSES a capped, ranged or non-percentage
        # number, so a disjunction whose second branch is bounded read as "no number
        # here" and was summed: *"Marketing takes 60 % of the budget, or sales takes up
        # to 70 % of the budget."* beside *"Sales takes 70 %"* wrote
        # `60% + 70% = 130% of one budget`, and the `40-70%` spelling the same. The
        # question here is whether a SHARE is stated, so a percentage token counts even
        # when the arithmetic leg would refuse it.
        if _mentions_share(left) and _mentions_share(right):
            return True
    return False


def _leads_with_alternative(text: str) -> bool:
    """Whether a SIDE begins with `or` / `either` — one sentence split across two rows.

    *"Either marketing takes 60 % of the budget"* / *"or sales takes 70 % of the
    budget."* states a choice, not two draws, and neither side on its own holds a
    disjunction BETWEEN quantities, so the per-sentence test alone would sum it.
    """
    # ⛔ THE PUNCTUATION A CAPTURED SPAN CARRIES IS NOT EVIDENCE ABOUT THE SENTENCE
    # (#14978 review cycle 3, P2): a leading em dash, an opening quote, a bullet, or a
    # trailing full stop defeated the anchored test, so `"— or sales takes 70 %…"`,
    # `"\"or sales takes 70 %…"` and `"…budget, or."` each summed one disjunctive
    # sentence to 130 %. Strip non-word edges first; the connective is the thing read.
    stripped = _strip_edges(text)
    if re.match(r"\s*or\b", stripped, re.IGNORECASE):
        return True
    # ⛔ A LEADING `either` IS CONNECTIVE WORK ONLY WITH AN `or` TO PAIR WITH (#14978
    # review cycle 5, P1). Read as connective unconditionally, the DETERMINER was
    # vetoed: *"Either figure is provisional; marketing takes 60 % of the budget."* and
    # *"Either way, marketing takes 60 % of the budget."* both went silent while the same
    # phrase MID-sentence fired — one fact, two outcomes by position.
    return bool(re.match(r"\s*either\b", stripped, re.IGNORECASE)
                and re.search(r"\bor\b", stripped, re.IGNORECASE))


#: The MIRROR spelling of the same split sentence (#14978 review cycle 2, P2): a
#: captured span can end on the connective instead of beginning with it, and the
#: leading test cannot see that side. Measured at the head that added
#: `_leads_with_alternative`: *"Marketing takes 60 % of the budget, or"* beside
#: *"sales takes 70 % of the budget."* — ONE disjunctive sentence — was summed to
#: `60% + 70% = 130% of one budget`, i.e. the fabricated NAND the guard exists to
#: prevent, through `nand_candidates` -> `writes_nand`. A sentence that ENDS in the
#: connective is a split disjunction in either spelling, so both are read.
_TRAILING_ALTERNATIVE = re.compile(r"\b(?:or|either)\s*$", re.IGNORECASE)


def _strip_edges(text: str) -> str:
    """A captured span with its leading/trailing punctuation removed.

    The connective is a WORD; the dashes, quotes, bullets and sentence stops around it
    are an artefact of how the span was captured, never a claim about the sentence.
    """
    return re.sub(r"^[^A-Za-z0-9]+|[^A-Za-z0-9]+$", "", text or "")


def _trails_with_alternative(text: str) -> bool:
    """Whether a SIDE ends on `or` / `either` — the mirror of the leading spelling."""
    return bool(_TRAILING_ALTERNATIVE.search(_strip_edges(text)))


def _is_restatement(a: str, b: str, pool: str = "",
                    ceiling: Fraction = Fraction(100), *,
                    strict_ceiling: bool = False) -> bool:
    """Whether two texts are ONE claim, one of them wrapped in attribution.

    ⛔ COMPARED AFTER NORMALISING, not as raw text (#14978 review round 5, finding 3).
    Containment on raw text missed the same fact written twice in different number
    spellings — `"60%"` beside `"60 percent"`, `"60 per cent"`, `"60 %"` or
    `"sixty percent"` — because `extract_quantities` normalises those to one value
    while the guard compared characters. `_comparable` is that same normalisation.

    ⛔ AND THIS IS TOKEN CONTAINMENT, NOT CHARACTER CONTAINMENT (#14978 review round
    9, finding 1). Round 5 normalised the numbers but kept the test on CHARACTERS, so
    punctuation and one inserted word each defeated it: a comma of attribution turned
    one fact into `60 + 60 = 120%`, and `takes` beside `take` did the same. Both are
    the fabricated-conflict class this guard exists to close, so the test is now set
    containment over words with only the plural `-s` folded.

    ⚠️ The `value == value` guard at both call sites is NOT licence to fold more
    aggressively: two claimants of one whole carry EQUAL values (100 + 100), so a fold
    that collapses distinct nouns suppresses a real conflict. See `_fold_inflection`.

    ⛔ AND CONTAINMENT ALONE LETS A SHORT CLAIM SWALLOW A LONGER CONTRADICTORY ONE
    (#14978 review round 3, finding 2). *"Fund A takes 60 % of the budget."* is a
    token-subset of *"Fund A takes 60 % of the budget and Fund B takes 60 % of the
    budget."*, so a COMPOUND sentence naming a second claimant compared as a
    restatement and a real `60 + 60 = 120 %` was suppressed — invisible, because the
    same two claims split across two rows fire correctly.

    ⛔ THE DISCRIMINATOR IS ARITHMETIC, NOT A COUNT OF MENTIONS (round 3 proposed a
    number of percentage mentions, round 5 falsified it, round 12 falsified the pool-blind
    count that replaced it). A count cannot separate these two shapes, and one of them
    must conflict while the other must not: *"Fund A takes 60 % and Fund B takes 60 %"*
    names a second claimant (120 % — impossible), *"Sales takes 80 %, and the remaining
    20 % is allocated"* is a breakdown (100 % — whole). Both add one same-pool mention.
    Under containment the longer side asserts everything the shorter one does, so the
    pair can only conflict if the LONGER SIDE IS ITSELF IMPOSSIBLE — which is what
    `_same_pool_total` measures.
    """
    # ⛔ A DISJUNCTION IS NOT TWO DRAWS (#14978 review round 20, finding 1). The capacity
    # leg has had this guard since round 16; the share leg had none, so *"marketing takes
    # 60% of the budget, OR sales takes 70%"* beside *"sales takes 70%"* — satisfied by its
    # second branch — was written as a NAND, and the `either … or` spelling summed the SAME
    # 70 % with itself (`140% of one budget`).
    if (_alternatives_joined(a) or _alternatives_joined(b)
            or _leads_with_alternative(a) or _leads_with_alternative(b)
            or _trails_with_alternative(a) or _trails_with_alternative(b)):
        return False
    left_text = _comparable(a)
    right_text = _comparable(b)
    left = _claim_tokens(left_text)
    right = _claim_tokens(right_text)
    # ⛔ THE SAME FACT IS A RESTATEMENT WHATEVER ITS VALUE (#14978 review round 21,
    # finding 3's other half). Pricing the possibility test at the DECLARED bound
    # (below) means a share that violates the pack's own ceiling is "impossible" on
    # its own — so two token-identical statements of it would compare as a SECOND
    # CLAIMANT and mint `60 + 60` between one fact and itself. Token equality is the
    # case where there is no second claimant at all, and it is the only case the
    # arithmetic test was getting wrong on the bound's behalf.
    if left == right:
        return True
    if not (left <= right or right <= left):
        return False
    # ⛔ COUNTING CLAIMS WAS THE WRONG TEST — ASK WHETHER THE LONGER SIDE NAMES A
    # SECOND CLAIM (#14978 review round 5, finding 1, and it took a third cut to see
    # why). A count comparison cannot separate these two shapes, which differ only in
    # whether the extra claim is compatible:
    #
    #   "Fund A takes 60% of the budget AND Fund B takes 60%"   -> a second claimant
    #   "Sales takes 80%, and the remaining 20% is allocated"   -> one breakdown
    #
    # Both add one same-pool claim, so a count calls them the same thing; one must
    # conflict and the other must not. The distinguishing fact is ARITHMETIC: under
    # containment the longer side asserts everything the shorter one does, so the pair
    # can only conflict if the LONGER SIDE IS ITSELF IMPOSSIBLE — a second claimant
    # pushes it past one whole (60 + 60 = 120), a breakdown does not (80 + 20 = 100).
    # That needs no vocabulary list and no inflection fold, which is why it is stable.
    longer = b if len(left) <= len(right) else a
    # ⛔ "IMPOSSIBLE" IS PRICED BY THE RULE THAT IS ASKING (#14978 review round 21,
    # finding 3). The declared leg called this with the DEFAULT ceiling of 100, so a
    # pack that declared `sumBound … bound: 50` still had its own conflict suppressed
    # whenever the longer side totalled anywhere up to 100: the restatement test and
    # the verdict then disagreed about what "impossible" means, and the guard silenced
    # exactly the compound sentence it exists to fire on. The caller passes its own
    # ceiling (and its comparator's strictness) so the possibility test mirrors `over`.
    total = _same_pool_total(longer, pool)
    return total < ceiling if strict_ceiling else total <= ceiling


def _same_pool_total(text: str, pool: str) -> Fraction:
    """The total of one text's SUMMABLE allocation shares of `pool`.

    ⛔ THE POOL MATCH IS CONTAINMENT, NOT EQUALITY. `_SHARE`'s pool capture is greedy
    and takes up to four words, so *"60% of the budget and Fund B"* folds to
    `pct:budget fund b` — a plain equality test would not count it and the second
    claimant would disappear from the total (measured: the compound case summed to 60,
    so the conflict was suppressed). Containment counts it under `budget`, which is the
    whole it is a share of.
    """
    total = Fraction(0)
    # ⛔ THE SAME EVIDENCE THE SUM USES (#14978 review cycle 5, P2). Reading the raw
    # quantities here while `check_pair` reads the ASSERTED ones made one text measured
    # two ways: *"Marketing takes 60 % of the budget, and is not allocated a further 45 %
    # of the budget."* counted 105 in the guard and 60 in the sum, so the guard's
    # restatement arithmetic described a number the leg never used.
    for quantity in _asserted_quantities(text):
        if quantity.unit.split(":", 1)[0] != "pct":
            continue
        holder = quantity.unit.partition(":")[2]
        if not holder or not _is_allocation_pool(holder):
            continue
        if pool and pool not in holder:
            continue
        if not _quantity_is_allocation(text, quantity):
            continue
        total += quantity.value
    return total


def _sum_term(quantities: Sequence[Quantity], unit: str) -> Quantity | None:
    """The ONE quantity a side contributes to a ``sumBound`` in ``unit``.

    ⛔ AMBIGUITY ABSTAINS (#14978 review F1). Two quantities of the same unit on one
    side ("60% of the budget and 70% of the budget") could be one claim's two terms
    or two different claims, and the module cannot tell.

    ⛔ AND A BARE PERCENTAGE NAMES NO POOL, so on its own it is not evidence about
    any particular whole — the rule the implicit leg applies, and the declared leg now
    applies it too. There is deliberately NO opt-out argument: two earlier cuts added
    one (`require_pool=False`, waived by a matched kind or a subject spelled like an
    allocation) and BOTH were measured minting a NAND from bare growth rates through
    the capture path, because `_triage_one` puts the pair's KINDS in its subject set
    (`#14978` review round 5, finding 1). The cost is recall on a bare percentage,
    recorded rather than hidden: state the pool, or the leg abstains.
    """
    found = [q for q in quantities if q.unit.split(":", 1)[0] == unit]
    if len(found) != 1:
        return None
    quantity = found[0]
    if unit == "pct":
        pool = quantity.unit.partition(":")[2]
        # ⛔ A BARE PERCENTAGE NAMES NO POOL; AND A POOL OUTSIDE THE CLOSED ALLOCATION
        # TABLE IS NOT READ (see `_is_allocation_pool`). Both legs apply this.
        if not pool or not _is_allocation_pool(pool):
            return None
    return quantity


def _kind_tokens(name: str) -> list[str]:
    """A kind or entity name as comparable words, camelCase split out.

    Manifest kinds are camelCase by convention (`on: myapp:allocationTarget`, the
    shipped template's own worked example) while a graph entity is usually spelled
    with spaces (`"allocation target"`). Folding both to lowercase tokens makes the
    comparison reachable from either spelling — #14978 review round 3, NEW-2b, where
    `_fold_pool("allocationTarget")` collapsed to the single token
    `allocationtarget` and could never equal a spaced name, so the documented example
    could not fire.
    """
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", str(name or ""))
    return [t for t in re.split(r"[^A-Za-z0-9]+", spaced.lower()) if t]


def _on_matches(on: str, subjects: Iterable[str] | None) -> bool:
    """Whether a declaration's `on` (the KIND it ranges over) names a shared subject.

    ⛔ #14978 review NEW-2 — THE FABRICATED-CONTRADICTION FIX. `_declared_verdict`
    used to read `unit`, `bound`, `comparator` and `scope` and NEVER `spec.on`, so a
    rule declaring `on: myapp:allocationTarget, unit: pct` fired on *"we spend 30 %
    on marketing"* + *"growth was 71 % last year"* — two statements about nothing the
    pack declared — and `writes_nand` let it land as a NAND. That is the exact class
    this module exists to remove, re-created by the seam that fixes it: without the
    declaration the same pair is `held`.

    The declaration supplies the SUBJECT SET, as :mod:`tortoise.declared_constraints`
    says it does. Matching is by WORD (`_kind_tokens`), so `"allocationTarget"`
    matches `"allocation target"` and `"allocationTarget"`.

    ``subjects=None`` keeps the caller's explicit choice — the eval names the
    constraint per case, so it is not second-guessed here.
    """
    if subjects is None:
        return True
    wanted = _kind_tokens(str(on or "").rsplit(":", 1)[-1])
    if not wanted:
        return False
    # ⛔ BOTH SPELLINGS, because the subject arrives already case-folded by
    # `connection_dispatch._fold`, which lowercases WITHOUT splitting camelCase —
    # so a kind `allocationTarget` reaches us as `allocationtarget` and the word
    # comparison alone cannot see it (#14978 review round 3, finding 2). The
    # collapsed form is compared as one token; the spaced form token by token.
    collapsed = "".join(wanted)
    for subject in subjects:
        have = _kind_tokens(str(subject))
        if have and (all(token in have for token in wanted) or collapsed in have):
            return True
    return False


def _declared_verdict(spec: Any, a: str, b: str,
                      qa: Sequence[Quantity], qb: Sequence[Quantity],
                      subjects: Iterable[str] | None = None,
                      kinds_a: Iterable[str] | None = None,
                      kinds_b: Iterable[str] | None = None,
                      ) -> ConstraintVerdict | None:
    """One declared constraint, applied to one pair. ``None`` = it does not decide.

    Each kind does exactly one thing, and the kinds are closed in
    :mod:`tortoise.declared_constraints` — this function is the OTHER half of that
    contract: `sumBound` and `capacity` are computed here; the two CARDINALITY kinds
    (`exclusive`, `singleOwner`) are answered by
    :func:`tortoise.declared_constraints.slot_cardinality` and deliberately return
    `None` from here, so a declared cardinality is not a fabricated value
    contradiction. Nothing here reads a manifest.
    """
    kind = str(getattr(spec, "kind", ""))
    scope = tuple(getattr(spec, "scope", ()) or ())
    comparator = str(getattr(spec, "comparator", "<=") or "<=")
    # The declared SUBJECT SET gates every kind (#14978 review NEW-2). Before this,
    # a rule applied to any pair carrying its unit, whatever the pair was about.
    # ⛔ `subjects is None` means the caller supplied NO identity evidence, and
    # `_on_matches` answers True to that by contract — so the two are kept apart
    # here: a MATCHED declaration supplies the pair's shared thing, while an absent
    # one supplies nothing and the arithmetic has to find its own pool.
    #
    # ⛔ AND NOTHING HERE WAIVES THE POOL REQUIREMENT (#14978 review rounds 4 and 5,
    # findings 3 and 1). TWO cuts tried: first on a matched kind, then on a matched
    # kind plus allocation wording. Both were measured minting `sumBound 30 + 71 = 101
    # pct` from two GROWTH RATES through the capture path, because `_triage_one` puts
    # the pair's KINDS into the subject set — a kind spelled `team:budget` satisfies
    # any test that looks for an allocation there. A kind says what a pair is ABOUT;
    # only the sentence says what the number is. `_sum_term` therefore takes no
    # opt-out, and both legs read the same evidence — an allocation STATEMENT and an
    # allocation POOL on each side (the declared leg applies both below, like the
    # implicit one). Verified by running it: two attainment figures with a declared
    # rule whose `on` names the pair's kind now abstain (#14978 review round 6,
    # finding 1).
    #
    # ⛔ WHICH SET GATES, BY KIND — the `on` contract, enforced
    # (`declared_constraints`'s worked example: "the kind whose instances are the
    # TERMS"). `sumBound` sums the terms of `on`, so BOTH sides must be instances and
    # the gate is the SHARED set; gating it on a union let one instance plus one
    # unrelated claim fire — measured: "Marketing allocation takes 25 % of the budget"
    # (kind allocationTarget) beside "Ops allocation takes 30 %" (kind metric) minted
    # `25 + 30 = 55 pct, and the bound is <= 50 pct`, a NAND about a pair the pack never
    # declared.
    # ⛔ `capacity` IS GATED ON THE SIDE THAT STATES THE CAPACITY, NOT ON THE UNION
    # (#14978 review, P0). The union cannot tell WHICH side stated it, so a ceiling
    # stated about something else fired the rule: measured through `nand_candidates` →
    # `triage_pairs` → `writes_nand`, *"The auditorium at Acme HQ has 200 seats."*
    # (kind `venue`) beside *"The Acme HQ licence permits 250 people on site."*
    # (kind `licence`) minted `250 person of demand against a capacity of 200 seat` —
    # a NAND between two statements that do not conflict, and the 200-seat side is not
    # an instance of `on` at all. The demand side is deliberately NOT gated: it states
    # demand in a mapped unit (`capacityByUnit`), which is the documented shape.
    # ⛔ AND A SET THE CALLER DID NOT SUPPLY IS NO VOTE, not a yes: `_on_matches(x,
    # None)` means "the caller named these constraints deliberately", which is right for
    # a direct call, but OR-ing it beside a real set made every gate pass — so only the
    # sets actually provided are consulted.
    on = str(getattr(spec, "on", "") or "")
    # ⛔ THE KIND EVIDENCE DOES NOT OR WITH `subjects` WHEN KINDS ARE PRESENT (#14978
    # review cycle 3, P0). The two were OR-ed, so the WEAKER evidence won: an entity
    # NAME that happens to spell the kind satisfied `on` while the side's kinds said
    # something else, and the per-side refinement was void. Measured: with the pair's
    # shared name `acme licence`, the stating side's kind `venue`, and *"The auditorium
    # at Acme holds 200 seats, and the Acme licence covers the venue."* beside *"The
    # Acme licence permits 250 people on site."*, the declared licence rule fired —
    # exactly the falsified pair this gate exists to refuse. `subjects` is therefore the
    # fallback ONLY when neither side declares any kind (the direct/eval path, where the
    # caller names its constraints and an entity may be named after the kind).
    if not kinds_a and not kinds_b:
        if not _on_matches(on, subjects):
            return None
    elif kind == "capacity":
        cap_unit = str(getattr(spec, "unit", "") or "")
        a_states_cap = any(q.unit == cap_unit for q in qa)
        b_states_cap = any(q.unit == cap_unit for q in qb)
        if a_states_cap and not b_states_cap:
            stating_kinds = kinds_a
        elif b_states_cap and not a_states_cap:
            stating_kinds = kinds_b
        else:
            # Neither side states the capacity (the DECLARATION supplies the ceiling) or
            # both do (the branch below abstains: two capacities are a value conflict,
            # not a capacity question). With no stating side to read, the pair's kinds
            # are the only evidence there is.
            stating_kinds = tuple(kinds_a or ()) + tuple(kinds_b or ())
        if not _on_matches(on, stating_kinds):
            return None
        # ⛔ A SHARED ENTITY IS NOT EVIDENCE THE DEMAND IS AGAINST THIS CEILING (#14978
        # review, P1). The stating side's kinds gate `on` above, and the demand side's
        # KINDS are deliberately not gated (it states demand in another unit, which is
        # the `capacityByUnit` shape). What was missing is a requirement that the pair's
        # OWN identity place both statements in the constrained pool: `nand_candidates`'
        # generator 3 pairs any two rows sharing ONE entity, and in a real capture that
        # entity is the COMPANY, which is on nearly every row.
        #
        # Measured through the shipped path (`nand_candidates` -> `triage_pairs` ->
        # `writes_nand`) with the template's own rule (`capacity` on `dev:licence`, bound
        # 20 `seat`, `capacityByUnit {seat: person}`): *"The Acme Licence permits 20
        # seats."* beside *"Acme hired 25 people in 2025."* — sharing `Acme` and nothing
        # else — minted `incompatible_under_constraint` with
        # `25 person of demand against a capacity of 20 seat — 25 > 20`,
        # `writes_nand: True`; the `constraints=[]` counterfactual wrote none. That is
        # audit class (a), the fabricated conflict this module exists to remove.
        #
        # ⛔ THE GATE IS ON THE PAIR'S SHARED EVIDENCE, NEVER ON THE DEMAND SIDE'S KIND.
        # A capacity and its demand are "two statements about one thing", so the thing
        # must show up in what the pair SHARES — as an entity NAME (`subjects`) or as a
        # KIND both sides carry. A licence whose name never spells `licence` is still
        # gated by its shared kind, which is exactly the arm
        # `test_a_capacity_rule_fires_when_both_statements_share_one_entity` pins.
        #
        # ⛔ THE SENTENCE IS THE LAST RESORT, not the first test: when the shared
        # evidence is silent, the demand row must at least SAY the pool ("The acme
        # licence permits 250 people on site" does; "Acme hired 25 people" does not).
        # This is why an entity-resolved demand that never repeats the noun still fires —
        # the name term above has already matched it — so the shutoff is a pair that
        # shares nothing but the company, not the recall-gap shape this module fought.
        #
        # ⛔ AN EMPTY `subjects` IS NO EVIDENCE, NOT A NO: the direct/eval path
        # (`check_pair(..., subjects=set())`) supplies no identity and keeps its
        # existing contract, including `test_a_capacity_reads_the_stating_sides_kind`.
        # (The gate itself is applied BELOW, once `dem_a`/`dem_b` say WHICH side carries
        # the demand — the first cut of this fix guessed from `a_states_cap` alone and
        # was order-dependent; see the note there.)
    else:
        # `sumBound`: the terms of `on`, so BOTH sides must be instances of it.
        # ⛔ COMPARED THROUGH `_on_matches`, NEVER a raw set intersection (#14978 review
        # cycle 3, P2): `{allocationTarget} & {allocation target}` is EMPTY, so one
        # spelling difference emptied the gate before the (token-folding) matcher ever
        # ran and a genuine declared conflict was recorded nowhere — the silent
        # recall-loss class. Measured: 30 % + 25 % under a bound of 50 decided with both
        # sides spelled `allocationTarget`, and `held` with one side spaced or cased
        # differently.
        if not (_on_matches(on, kinds_a) and _on_matches(on, kinds_b)):
            return None
    if kind == "sumBound":
        unit = getattr(spec, "unit", None)
        bound = getattr(spec, "bound", None)
        if not unit or bound is None:
            return None
        if "period" in scope and not _period_ok(a, b)[0]:
            return None
        # ⛔ THE DECLARED LEG READS THE SAME ROLE EVIDENCE AS THE IMPLICIT ONE (#14978
        # review round 6, finding 1). It did not, so *"revenue is running at 60% of the
        # budget"* beside *"costs are running at 70% of the budget"* — two attainments —
        # was written as `sumBound 60 + 70 = 130 pct` through a declared rule whose `on`
        # named the pair's kind. The docstring below claimed both legs agreed; they did
        # not, and the claim is what made it invisible.
        # ⛔ POOL DISCIPLINE, mirrored from the implicit share leg (#14978 review F1).
        # The first cut matched quantities with `q.unit == unit`, and a percentage
        # carries `pct:<pool>` when a pool is stated — so the DECLARED leg could only
        # ever see UNSTATED-pool percentages, exactly the ones the implicit leg
        # refuses because two bare percentages are not evidence of one whole. Measured
        # at `f4f76e7372`: *"Revenue grew 60%"* beside *"Costs fell 50%"* minted
        # `sumBound 60 + 50 = 110 pct`, a fabricated conflict reachable from the
        # product write path, while two shares of one stated pool never reached the
        # declared rule at all.
        # ⛔ `currency` is NOT a scope any more (#14978 review NEW-4/F3): the branch
        # that used to live here was dead — it tested `unit in units_a and unit in
        # units_b and not (units_a & units_b)`, whose first two conjuncts make the
        # third impossible — and `extract_quantities` never produces a money quantity
        # in the first place (value_model owns money), so the token had no domain.
        # `declared_constraints.validate_constraint_rows` refuses it at load now.
        left = _sum_term(qa, unit)
        right = _sum_term(qb, unit)
        if left is None or right is None:
            return None
        if left.unit != right.unit:
            # two different pools, or a pool on one side only: never one whole
            return None
        # ⛔ THE DECLARED LEG APPLIES THE SAME TWO GUARDS THE IMPLICIT ONE DOES, to
        # the SAME quantities (#14978 review round 7, findings 1 and 3).
        #  - the ROLE, per quantity: the sentence-level test let an allocation verb in
        #    one clause promote an attainment in another;
        #  - the RESTATEMENT test: it was implicit-leg-only, so ONE fact reported twice
        #    was written as `sumBound 60 + 60 = 120 pct` when a declaration applied —
        #    round 4's finding, re-created one leg over.
        if not (_quantity_is_allocation(a, left) and _quantity_is_allocation(b, right)):
            return None
        total = left.value + right.value
        # ⛔ THE RESTATEMENT TEST READS THE DECLARED BOUND, NOT THE IMPLICIT 100 (#14978
        # review round 21, finding 3). Computed here, before the guard, so the caller
        # and the guard cannot price "impossible" differently — and its strictness is
        # the comparator's, mirroring `over` exactly.
        ceiling = Fraction(str(bound))
        if left.value == right.value and _is_restatement(
                a, b, _pool_of(left.unit),
                ceiling=ceiling, strict_ceiling=comparator != "<="):
            return None
        over = total > ceiling if comparator == "<=" else total >= ceiling
        if not over:
            return None
        op = "<=" if comparator == "<=" else "<"
        return ConstraintVerdict(
            kind="sumBound", constraint_id=str(getattr(spec, "id", "")),
            expression=(f"{_fmt(left.value)} + {_fmt(right.value)} = "
                        f"{_fmt(total)} {unit}, and the bound is {op} "
                        f"{_fmt(ceiling)} {unit}"),
            terms=(left, right), bound=ceiling, unit=unit,
            period=_period_ok(a, b)[1],
            description=str(getattr(spec, "description", "") or ""))

    if kind == "capacity":
        unit = getattr(spec, "unit", None)
        if not unit:
            return None
        # ⛔ The PERIOD scope applies to every kind, not only `sumBound` (#14978
        # review NEW-3). It was guarded in the sumBound branch alone while
        # `validate_constraint_rows` accepts `scope` on any kind — so a pack
        # declaring "these are comparable only in the same period" on a capacity got
        # Q1 compared against Q2 and a NAND written across them.
        if "period" in scope and not _period_ok(a, b)[0]:
            return None
        mapped = dict(getattr(spec, "capacity_by_unit", {}) or {})
        # ⛔ KEY is the CAPACITY's unit, VALUE is the demand unit that counts against
        # it — the direction every other place in this tree declares (`packs/_template/
        # manifest.yaml`'s `capacityByUnit: {seat: person}`, this package's own module
        # docstring, and `declared_constraints.validate_constraint_rows`'s error text
        # "must be a mapping of capacity unit → demand unit"). #14924 review F4: this
        # comprehension used to read VALUE == unit, so the documented shape added
        # nothing, `demand_units` stayed `{unit}`, and a pack author who followed the
        # template shipped a rule that validated, loaded and NEVER FIRED — the exact
        # failure `declared_constraints`'s docstring forbids. Pinned by
        # tests/test_14924_nand_constraint.py::test_the_documented_capacity_direction_fires.
        demand_units = {unit} | {str(v) for k, v in mapped.items() if str(k) == unit}
        # ⛔ THE ROLE IS EVIDENCED, NOT INFERRED FROM THE UNIT (#14978 review round 34,
        # P1 — see `_quantity_is_capacity`). A unit-matching quantity with no capacity
        # evidence is a DEMAND spelled in the capacity's unit, which is the shape
        # `capacity_by_unit` documents; promoting it to the ceiling both compared the
        # WRONG number and silently discarded the pack's own `bound`.
        spans_a = _reading_spans(a, qa)
        spans_b = _reading_spans(b, qb)
        cap_a = [q for q, at in zip(qa, spans_a, strict=True)
                 if q.unit == unit and _quantity_is_capacity(a, q, index=at)]
        cap_b = [q for q, at in zip(qb, spans_b, strict=True)
                 if q.unit == unit and _quantity_is_capacity(b, q, index=at)]
        cap_ids = {id(q) for q in cap_a} | {id(q) for q in cap_b}
        dem_a = [q for q, at in zip(qa, spans_a, strict=True)
                 if id(q) not in cap_ids and q.unit in demand_units
                 and _demand_is_asserted(a, q, index=at)]
        dem_b = [q for q, at in zip(qb, spans_b, strict=True)
                 if id(q) not in cap_ids and q.unit in demand_units
                 and _demand_is_asserted(b, q, index=at)]
        # ⛔ THE PAIR'S OWN IDENTITY MUST PLACE BOTH STATEMENTS IN THE CONSTRAINED POOL
        # (#14978 review, P1 — then re-review, P1 and P2; MEASURED). `nand_candidates`'
        # generator 3 pairs any two rows sharing ONE entity, and in a real capture that
        # entity is the COMPANY, on nearly every row. Measured through the shipped path
        # (`nand_candidates` -> `triage_pairs` -> `writes_nand`) with the template's rule
        # (`capacity` on `dev:licence`, bound 20 `seat`, `capacityByUnit {seat: person}`):
        # *"The Acme Licence permits 20 seats."* beside *"Acme hired 25 people in 2025."*
        # — sharing `Acme` and nothing else — minted `incompatible_under_constraint`
        # (`25 person of demand against a capacity of 20 seat — 25 > 20`,
        # `writes_nand: True`) while the `constraints=[]` counterfactual wrote none.
        # That is audit class (a).
        #
        # ⛔ THE DEMAND SIDE IS STILL NOT KIND-GATED. Its kinds are evidence about
        # nothing here (`capacityByUnit` exists precisely because a demand is stated in
        # another unit), so this gate reads the thing the pairing already claims to
        # answer — "two statements about one thing": the constrained kind must show up in
        # what the pair SHARES (an entity NAME via `subjects`, or a kind BOTH sides
        # carry), and only when the shared evidence is silent must the DEMAND-SIDE
        # SENTENCE say the pool.
        #
        # ⛔ WHICH SIDE IS "THE DEMAND" COMES FROM THE QUANTITIES, NOT FROM THE ORDER
        # (re-review, P1 — MEASURED). The first cut of this gate read
        # `b if a_states_cap and not b_states_cap else a`, which collapses to row `a` in
        # the branch below that the module itself documents — "neither side states the
        # capacity, the DECLARATION supplies the ceiling" — so with the licence row first
        # the sentence term matched the LICENCE'S OWN sentence and the gate was vacuous:
        # *"The Acme licence covers our staff."* then *"Acme hired 25 people in 2025."*
        # still wrote a NAND, while the two rows REVERSED wrote none. A verdict that
        # depends on document order is worse than either answer, because the abstention
        # is not inert: it feeds `held_pairs` and the cross-arm veto.
        #
        # ⛔ AND THE KINDS ARE MATCHED THROUGH `_on_matches`, NEVER A RAW SET
        # INTERSECTION (re-review, P2 — the identical defect the `sumBound` branch below
        # records). `{dev:licence} & {licence}` is EMPTY, so a namespace or case
        # difference silently dropped the kind evidence: measured, a genuine 20-seat vs
        # 25-person conflict decided at `dev:licence` abstained at `licence`, `Licence`
        # and `DEV:LICENCE` — the silent recall-loss class.
        if subjects is not None:
            shared_subjects = tuple(subjects)
            if shared_subjects:
                kind_shared = (bool(kinds_a) and bool(kinds_b)
                               and _on_matches(on, kinds_a)
                               and _on_matches(on, kinds_b))
                if not (_on_matches(on, shared_subjects) or kind_shared):
                    # ⛔ ONLY THE DEMAND THE BRANCH BELOW ACTUALLY CONSUMES (#14978 review
                    # cycle 3, P2 — MEASURED). Requiring EVERY demand-carrying side to name
                    # the pool silenced a real conflict: a side that states the ceiling AND
                    # carries its own demand (`dem_a`) is never read when the other side
                    # states the ceiling (`cap_a and not cap_b` consumes `dem_b` alone).
                    # Measured: *"Our enterprise plan holds 20 seats and serves 25
                    # people."* beside *"The Acme licence period starts in 2026 and 30
                    # people are covered."* decided `30 > 20` before this gate and went
                    # `held` after the `all(...)` cut — a genuine conflict recorded nowhere,
                    # feeding `held_pairs` and the cross-arm veto.
                    #
                    # The consumed set is read from the SAME `cap_a`/`cap_b`/`dem_a`/`dem_b`
                    # the arithmetic uses, so the gate cannot drift from it: the side paired
                    # against a stated ceiling, or BOTH sides when the declaration supplies
                    # the bound (that branch sums them).
                    if cap_a and not cap_b:
                        consumed = tuple((text, dem) for text, dem in ((b, dem_b),) if dem)
                    elif cap_b and not cap_a:
                        consumed = tuple((text, dem) for text, dem in ((a, dem_a),) if dem)
                    else:
                        consumed = tuple((text, dem)
                                         for text, dem in ((a, dem_a), (b, dem_b)) if dem)
                    if not consumed or not all(
                            _on_matches(on, (text,)) for text, _ in consumed):
                        return None
        # One side states the capacity, the other the demand. A pair where BOTH state
        # a capacity is not a capacity question — that is an ordinary value conflict.
        # ⛔ CAPACITIES AND DEMANDS ADD; THEY ARE NOT ALTERNATIVES (#14978 review round
        # 16, finding 5). Two wrong cuts led here, in opposite directions, and both were
        # the same mistake — picking ONE number out of a side that is a SUM:
        #
        #   `cap_a[0]` / `dem_b[0]` (rounds 1-13) read the FIRST quantity in reading
        #   order, so *"the base licence is 20 seats, and the contractor licence adds 5
        #   seats"* was compared as `25 > 20` (compatible: 20 + 5 = 25 seats) and
        #   *"10 in London and 15 in Berlin"* was read as `10 > 20` (a real 25 > 20
        #   conflict lost).
        #
        #   "abstain whenever a side carries more than one quantity" (round 14) then lost
        #   *"the team needs 25 people, and the auditors need 3 people"* beside *"we hold
        #   20 seats"*, where 25 ALONE exceeds 20 and the extra 3 can only make it worse.
        #
        # A side's quantities are distinct grants or distinct demands — `capacityByUnit`
        # and the pack's `capacity` row describe a POOL, exactly like the sumBound leg —
        # so the side is the SUM and there is nothing ambiguous to abstain about. That is
        # why the roles are settled by UNIT (capacity unit vs demand unit) and never by
        # position.
        # ⛔ A DISJUNCTION IS NOT A POOL (#14978 review round 16, finding 3). *"Ten
        # people in London OR fifteen people in Berlin need access"* beside a 20-seat
        # licence fits: the sentence offers alternatives, and summing them to 25 wrote a
        # NAND through `nand_candidates`. The dash spelling of the same fact was already
        # refused by `_RANGE_BEFORE`, so this is the one-fact-two-spellings class again.
        def _disjunctive(*texts: str) -> bool:
            # ⛔ THE SAME SCOPED TEST AS THE SHARE LEG (#14978 review cycle 4, P1).
            # A raw `\b(?:or|either)\b` search here vetoed on any `or` anywhere in the
            # sentence, so *"the team needs 25 people and the auditors need 3 people, for
            # support or training"* beside a 20-seat licence went SILENT — a genuine
            # 28 > 20 recorded nowhere. The capacity branch had the blanket guard the
            # cycle-3 fix removed one branch over.
            return any(_alternatives_joined(t) for t in texts)

        # ⛔ NO CEILING IS KNOWN WHEN EITHER SIDE STATES A FLOOR IN THE CAPACITY'S UNIT
        # (#14978 review round 36, P1). Abstaining here is the same answer the declared-bound
        # path gives with `bound=None`; without it the floor was reclassified as demand and
        # compared against the pack's bound, inventing a conflict.
        # …and ONLY when that figure WOULD HAVE BEEN THE CEILING (#14978 review round 37,
        # P2): a floor on a DEMAND in the capacity's unit (*"the team needs at least 25
        # seats"*) makes the conflict more certain, and abstaining on it lost a real
        # `25 > 20` in one spelling while `no less than 25 seats` still fired.
        if any(q.unit == unit and _capacity_is_floor_bounded(a, q, index=at)
               and _quantity_is_capacity(a, q, index=at, ignore_floor=True)
               for q, at in zip(qa, spans_a, strict=True)) or any(
                q.unit == unit and _capacity_is_floor_bounded(b, q, index=at)
                and _quantity_is_capacity(b, q, index=at, ignore_floor=True)
                for q, at in zip(qb, spans_b, strict=True)):
            return None
        # ⛔ ONE DEMAND SPELLED IN BOTH UNITS IS ONE DEMAND (#14978 review round 37, P1) —
        # BUT A SIDE'S GROUPS ARE STILL MONOTONE (#14978 review round 38, P2).
        # `capacity_by_unit` declares the two units the SAME pool, so *"18 seats for 18
        # people"* — which `extract_quantities` reads as `[(18,'seat'), (18,'person')]` —
        # was summed to `36 > 20` and written. Abstaining on the WHOLE side then lost real
        # conflicts: *"25 seats and 30 people"* went silent although 25 alone exceeds 20 and
        # an extra term can only make it worse. So each unit is totalled on its own and the
        # LARGEST group is compared — one fact in two spellings counts once, and a
        # dimension that exceeds the ceiling on its own still decides.
        def _collapse_restatements(quantities: list[Quantity], text: str) -> list[Quantity]:
            """Drop a RE-STATED demand, so one fact counted twice cannot invent a conflict.

            ⛔ THE CAPACITY LEG HAD NO RESTATEMENT GUARD (#14978 review round 39, P1). The
            share leg and the `sumBound` leg both consult `_is_restatement`; this one summed
            a side's same-unit members unconditionally, so *"The team needs 12 seats, and
            according to the CFO 12 seats are needed."* became `24 seat of demand against a
            capacity of 20 seat`. The guard is deliberately narrow — an equal value in the
            same unit, in a side that carries an ATTRIBUTION marker — so two genuinely
            distinct demands that happen to share a number are still summed.
            """
            if len(quantities) < 2:
                return quantities
            haystack = _digitise(text or "")
            spans = _reading_spans(text, quantities)
            kept: list[tuple[Quantity, int]] = []
            for quantity, at in zip(quantities, spans, strict=True):
                merged = False
                for other, other_at in kept:
                    if other.unit != quantity.unit or other.value != quantity.value:
                        continue
                    low, high = sorted((at, other_at))
                    # ⛔ THE MARKER MUST GOVERN THE SECOND OCCURRENCE (#14978 review round
                    # 40, P2): an attribution ANYWHERE on the side armed the guard, so
                    # *"Management reports that the team needs 12 seats, and the auditors
                    # need 12 seats."* collapsed two DISTINCT demands and lost a real
                    # `24 > 20`. Only a marker BETWEEN the two occurrences merges them.
                    between = haystack[low:high]
                    marker = _ATTRIBUTION.search(between)
                    if marker:
                        # ⛔ …AND IT MUST NOT INTRODUCE A NEW CLAIM (#14978 review round 41,
                        # P2). *"…, and per the CFO the BERLIN office needs 12 seats"* has the
                        # marker between the two occurrences and is still a SECOND demand, so
                        # a marker alone collapsed a real `24 > 20`. A marker followed by its
                        # own active demand clause is a restatement only when that clause
                        # repeats the first one's subject.
                        after_marker = between[marker.end():]
                        if _DEMAND_BEFORE.search(after_marker):
                            first_clause = haystack[max(0, low - 60):low]
                            subjects = re.findall(
                                r"\b(?:the|a|an|our|its|their|his|her)\s+\w+",
                                first_clause, re.IGNORECASE)
                            if not subjects or subjects[-1].lower() not in after_marker.lower():
                                break
                    if marker:
                        merged = True
                        break
                if not merged:
                    kept.append((quantity, at))
            return [quantity for quantity, _ in kept]

        def _drop_mapped_duplicates(quantities: list[Quantity], text: str) -> list[Quantity]:
            """Drop the SECOND spelling of one fact written in BOTH mapped units.

            ⛔ ADJACENCY, NOT VALUE EQUALITY (#14978 review round 40, P1). *"12 seats for 12
            people"* is one demand; *"12 seats for 12 people, and the auditors need 3 people"*
            is still that one demand plus three — but an equality test over GROUP TOTALS saw
            `person = 15 != 12` and counted the 12 twice, writing `27 > 20` for a true 15. The
            construction is the one `_BENEFICIARY_AFTER` already recognises: a capacity-unit
            figure followed by a preposition and its mapped-unit twin.
            """
            if len(quantities) < 2:
                return quantities
            haystack = _digitise(text or "")
            spans = _reading_spans(text, quantities)
            # ⛔ THE DEMAND EVENT, NOT THE JOIN WORD (#14978 review round 41, P1). Round 40
            # keyed the drop on five prepositions, so the SAME one demand abstained as
            # *"12 seats for 12 people"* and wrote `24 > 20` as *"Twelve people need twelve
            # seats"* / *"the team of 12 people needs 12 seats"* / *"12 seats and 12 people"*.
            # The construction is "one demand event over one pair of numbers", so the test is
            # whether a SECOND demand predicate governs the later twin: none in between, or a
            # side carrying only one demand, means one event.
            predicates = len(_DEMAND_PREDICATE.findall(haystack))
            dropped: set[int] = set()
            for i, (quantity, at) in enumerate(zip(quantities, spans, strict=True)):
                if at < 0:
                    continue
                for j, (other, other_at) in enumerate(zip(quantities, spans, strict=True)):
                    if (i == j or j in dropped or other_at < 0
                            or other.unit == quantity.unit or other.value != quantity.value):
                        continue
                    if other_at <= at + len(quantity.verbatim):
                        continue  # earlier -> later only; the reverse pair is the same fact
                    between = haystack[at + len(quantity.verbatim):other_at]
                    if _DEMAND_PREDICATE.search(between) and predicates > 1:
                        # a SECOND demand event between them, on a side that states more
                        # than one — the two numbers are two demands, not one fact
                        continue
                    dropped.add(j)
            return [q for k, q in enumerate(quantities) if k not in dropped]

        def _worst_group(quantities: list[Quantity]) -> Quantity | None:
            """The largest SINGLE-UNIT total on a side.

            The mapped units are 1:1 by declaration (`capacity_by_unit` carries unit names
            and no factor), so group totals are comparable and the largest decides.
            """
            if not quantities:
                return None
            groups: dict[str, list[Quantity]] = {}
            for quantity in quantities:
                groups.setdefault(quantity.unit, []).append(quantity)
            totals = [_side_total(group, unit_) for unit_, group in groups.items()]
            if len(totals) > 1:
                # ⛔ DISTINCT GROUPS ADD, AND NO EQUALITY ESCAPE (#14978 review rounds 39
                # and 40). `capacity_by_unit` declares the two units ONE 1:1 pool, so
                # *"the London office needs 12 seats and the Berlin office needs 10 people"*
                # is 22 against a 20-seat licence. Round 39 deduped only when the two group
                # totals were EXACTLY equal, so one further demand perturbed the total and the
                # same fact was counted in BOTH groups (`12 + 15 = 27` for a true 15) — and a
                # compatible demand flipped an abstain into a written NAND. The one-fact case
                # is now deduped PER QUANTITY (`_drop_mapped_duplicates`) before any summing,
                # so this arm can add unconditionally.
                value = sum((total.value for total in totals), Fraction(0))
                return Quantity(value=value, unit=totals[0].unit,
                                verbatim=" + ".join(total.verbatim for total in totals))
            return totals[0]

        if cap_a and not cap_b:
            if len(dem_b) > 1 and _disjunctive(b):
                return None
            cap_q = _side_total(cap_a, unit)
            dem_q = _worst_group(_drop_mapped_duplicates(
                _collapse_restatements(dem_b, b), b))
        elif cap_b and not cap_a:
            if len(dem_a) > 1 and _disjunctive(a):
                return None
            cap_q = _side_total(cap_b, unit)
            dem_q = _worst_group(_drop_mapped_duplicates(
                _collapse_restatements(dem_a, a), a))
        elif not cap_a and not cap_b and (dem_a or dem_b):
            # Neither side states the capacity: the DECLARATION supplies the ceiling,
            # which is exactly why the bound belongs to the pack and not to the text.
            #
            # ⛔ BUT BOTH SIDES STATING DEMAND IS NOT A CAPACITY QUESTION (#14978 review
            # round 10, finding 2). Summing across the pair reads *"the plan covers 25
            # people"* beside *"the plan covers 30 people"* as `55 > 20` and writes a
            # NAND — two statements that are perfectly compatible (a plan covering 30
            # covers 25), i.e. a fabricated contradiction. With demand on both sides
            # there is nothing to compare against. The `both state a capacity` rule one
            # branch up says the same thing from the other side.
            if dem_a and dem_b:
                return None
            if getattr(spec, "bound", None) is None:
                return None
            cap_q = Quantity(value=Fraction(str(spec.bound)), unit=unit,
                             verbatim=f"declared bound {_fmt(Fraction(str(spec.bound)))} {unit}")
            _dem_side = dem_a + dem_b
            if len(_dem_side) > 1 and _disjunctive(a, b):
                return None
            _dem_text = a + " " + b
            dem_q = _worst_group(_drop_mapped_duplicates(
                _collapse_restatements(_dem_side, _dem_text), _dem_text))
        else:
            return None
        if dem_q is None:
            return None
        cap, dem = cap_q, dem_q
        over = dem.value > cap.value if comparator == "<=" else dem.value >= cap.value
        if not over:
            return None
        op = ">" if comparator == "<=" else ">="
        return ConstraintVerdict(
            kind="capacity", constraint_id=str(getattr(spec, "id", "")),
            expression=(f"{_fmt(dem.value)} {dem.unit} of demand against a capacity of "
                        f"{_fmt(cap.value)} {cap.unit} — {_fmt(dem.value)} {op} "
                        f"{_fmt(cap.value)}"),
            terms=(cap_q, dem_q), bound=cap.value, unit=unit,
            period=_period_ok(a, b)[1],
            description=str(getattr(spec, "description", "") or ""))
    return None


def _fmt(value: Fraction) -> str:
    """Exact, human-checkable: ``130`` not ``130.0``, ``12.5`` not ``25/2``.

    ⛔ TOTAL, AND NEVER VIA ``float()`` (#14978 review round 42, P2 — FAIL-OPEN).
    ``f"{float(value):g}"`` raises ``OverflowError`` for a decimal whose magnitude the
    double cannot hold, so ONE capture row carrying a long decimal share
    (*"Marketing takes 999…9.5% of the budget"*, 400 digits) propagated out of
    ``check_pair``; ``dispatch_connections`` catches it around the whole NAND stage and
    sets ``nand_verdicts = []``, which leaves (a) every pair in that capture undecided and
    (b) ``held_pairs([])`` empty, so ``veto_held_operators`` leaves the extraction arm's
    model-declared NANDs UNVETTED. A formatting helper must not be able to disarm a gate.
    The rendering is exact integer arithmetic, so it cannot raise on any ``Fraction``.
    """
    if value.denominator == 1:
        return str(value.numerator)
    sign = "-" if value < 0 else ""
    whole, remainder = divmod(abs(value.numerator), value.denominator)
    digits: list[str] = []
    for _ in range(6):
        remainder *= 10
        digit, remainder = divmod(remainder, value.denominator)
        digits.append(str(digit))
        if remainder == 0:
            break
    return f"{sign}{whole}.{''.join(digits)}"
