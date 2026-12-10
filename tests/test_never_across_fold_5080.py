"""D12/O4 (#5080) — a near-duplicate fold may never cross a distinguishing
difference.

The owner ruling of 2026-09-24 authorises merging near-duplicate claims and
forbids a merge across a difference in a number/quantity, a named entity, a
language, a negation, a condition, a date/scope, a load-bearing connective
whose role changes across the pair (``#5139``), or a role inversion read from
the pair (``#5131``).  The authoritative predicate is
``extractor_v2._boundary`` — the connective class is enumerated by
``_CONNECTIVE_SLOTS``/``_CONNECTIVE_MEMBERS``, the role-inversion class by
``_frame_and_content``/``_block_exchange``/``_coordination_between`` (whose
exemption is enumerated by ``_COORDINATION_MEMBERS``, the SMALLER set — a
strict subset of the clause-relation slot, which is NOT the enumeration to
follow), and the
labels it can report by ``distinguishing_difference``; the prose below is a
reading aid.  Both
write-path fold sites enforce that boundary from ONE implementation
(``extractor_v2.fold_allowed`` / ``supersede_allowed``):

* ``classify_consolidation`` — the against-store classifier, and
* ``dedup_classify.rephrase_hit`` — the in-capture band, whose seam deletes a
  folded node outright.

A refused fold produces ADD / no hit, so both claims survive.  A differing
NUMBER or DATE is a new value for one attribute and keeps superseding (UPDATE);
a differing NEGATION, CONDITION, marker SCOPE, LANGUAGE, substituted content,
CONNECTIVE OPERATOR or ROLE INVERSION means the two are rival claims, which may
be neither folded nor superseded **by this boundary's verdict**.

⛔ SCOPE (#14198): that is the LEXICAL verdict, not a promise about the whole
pipeline. A rival is still closed when a model EXPLICITLY DECLARES the
contradiction — `execute_embed` records a supersession for a claim an earlier
capture emitted when a `NAND` names it (the arm added for #14198), and it never
consults `_boundary`/`supersede_allowed`. Nothing below changes: the tables here
pin the classifier, and a same-capture pair is untouched by that arm.

Every never-across pair in the tables below carries token overlap at or above
``NOOP_MIN_OVERLAP``, so the assertion is that the boundary refuses a fold the
band would otherwise have taken — not that the pair was too dissimilar to fold.

DECLARED RESIDUAL.  The vocabularies that decide the dimensions above —
``_NEGATION_MARKERS``, ``_CONDITION_MARKERS``/``_CONDITION_PHRASES``,
``_DATE_WORDS``, ``_CLOCK_UNITS``, the frame list, and the
polarity/state vocabulary — are FINITE and hand-written.  A marker the list
does not name reaches no identity dimension, so the pair FOLDS: that is the
lossy direction (one capture order can still drop the claim), not the safe
one.  Closing the class needs a model or an unbounded lexicon, not a longer
list — a longer list only moves where the miss happens.  The residual is
declared and pinned ``so it cannot go silent`` below, and is tracked on
#5329 (marker vocabularies), #7524 (the model/POS/NER-shaped residuals) and
#5325 (the connective-slot residuals); no list is grown here.  Every tracker a
pin names is declared once in ``RESIDUAL_TRACKERS`` below, and
``TestResidualPinsHaveLiveTrackers`` holds the pins to it.

⚠️ ``_SCRIPT_BLOCKS`` is NO LONGER one of the residuals in that list (#5329):
a letter in a block the list does not name is an UNKNOWN script and now
refuses the fold, so the script list's incompleteness costs a refused fold
rather than a deleted claim.  See
``test_an_unlisted_script_refuses_the_fold``.  The marker, date and clock lists
keep their residual: a token there cannot be classified by SHAPE at all, which
is why that half is still pinned rather than closed.
"""
from __future__ import annotations

import ast
import re
import sys
import unicodedata
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tortoise import dedup_classify
from tortoise import extractor_v2 as v2

# ── the residual pins' live trackers ────────────────────────────────────────
# Every pin below is a DECLARED residual, written "so it cannot go silent".  A
# pin whose tracker is CLOSED is precisely the silent case the pins exist to
# prevent: the words stay and the accountability evaporates, so a residual that
# still folds reports as healthy.  That happened over this file — pins cited
# #5139 and #5134 for ten days after BOTH closed — and four pins (the apostrophe
# collapse, the two composing-mark pins, the month-as-name pin) cited no tracker
# at all (#7524).
#
# So the trackers are declared HERE, once, and
# ``test_every_residual_pin_names_a_declared_open_tracker`` reads the pin
# references back out of this file and refuses any reference that is not
# declared OPEN here.  The state is the RECORDED state, not a live query: the
# suite is hermetic (#4387), so the table is the single place a closure is
# recorded, and recording one here (or removing the entry) reddens every pin
# that named it.  Re-verify against GitHub before editing:
#
#     gh issue view <n> --json number,state
#
# Which residual class each live tracker owns.  This is a READER'S AID: the
# guard checks the recorded STATE, not that a pin sits on the tracker whose
# class actually covers its residual — that alignment is a judgement no scan
# here makes, and it must be re-checked by hand when a pin is re-pointed (a
# live-but-wrong-class tracker is the same defect as a closed one):
#   #5325 — the connective-slot residuals the #5139 floor still folds
#   #5329 — the boundary's finite marker vocabularies
#   #7524 — the boundary's NER/POS/syntax-shaped residuals
#
# (all three verified OPEN 2026-10-06).
RESIDUAL_TRACKERS = {
    # issue: recorded state
    5325: "open",
    5329: "open",
    7524: "open",
}

# (prior, candidate, dimension) — one row per dimension of the ruling's
# boundary.  Each pair is a real rival claim, not a rewording of the prior.
NEVER_ACROSS = [
    ("timeout is on macOS", "timeout is not on macOS", "negation"),
    ("the plan doc is approved", "the plan doc is not approved", "negation"),
    ("we ship if the build passes", "we ship unless the build passes",
     "condition"),
    ("gym at 6pm", "gym at 5pm", "number"),
    ("daughter is 7", "daughter is 8", "number"),
    ("shipped in march", "shipped in april", "date"),
    ("the server is running", "the сервер is running", "language"),
    ("the deploy succeeded at 3pm", "the deploy failed at 3pm",
     "substituted_content"),
    ("alice best 5k is 27:12", "bob best 5k is 27:12", "substituted_content"),
    ("gym at 6pm", "yoga at 6pm", "substituted_content"),
    # A differing number BESIDE an equal clock value.  The signature is equal
    # on both sides, so a signature comparison alone returns early and folds
    # these — the value token set is what catches them.
    ("shipped 5 crates at 6pm", "shipped 3 crates at 6pm", "number"),
    ("the team meets at 9am for 3 items",
     "the team meets at 9am for 4 items", "number"),
    # Negation and condition are SCOPE-bearing: the same marker and the same
    # content tokens, attached to different operands, are a different claim.
    # A bag-of-tokens comparison reads both of these as identical.
    ("the cache is not the problem, the lock is",
     "the cache is the problem, the lock is not", "scope"),
    ("we ship if the build passes and rollback if the tests fail",
     "we ship if the tests fail and rollback if the build passes", "scope"),
    # #5139 (closed) — a load-bearing connective is FRAME by its commonest role, so a
    # swap between two operators of ONE slot left the content multiset equal
    # and the pair folded.  `and`/`or` are conjunctions (the role that keeps a
    # coordinating paraphrase foldable) and they are also operators; the same
    # holds for `then`/`else`, `than`/`as` and `to`/`from`, and for the clause
    # relations `but`/`so`/`yet`, which the issue title does not list.
    ("we ship and test", "we ship or test", "substituted_content"),
    ("we ship then test", "we ship else test", "substituted_content"),
    ("he is taller than bob", "he is taller as bob", "substituted_content"),
    ("we ship to the store", "we ship from the store",
     "substituted_content"),
    ("it rained so we stayed", "it rained and we stayed",
     "substituted_content"),
    ("we tried and failed", "we tried but failed", "substituted_content"),
    # `yet` is NOT in the frame set, so it is not dropped from the skeleton —
    # and it still folded, because the one-sided rule reads it as a detail
    # added to the prior rather than a rival operator.
    ("we tried and failed", "we tried yet failed", "substituted_content"),
    ("we shipped as the build passed", "we shipped and the build passed",
     "substituted_content"),
    # `for` is the causal conjunction here, not the preposition — the one slot
    # member whose non-operator use is common, which is why the instrumental
    # `for`/`as` rewording is a pinned residual rather than a reason to prune it.
    ("we paused for the build failed", "we paused and the build failed",
     "substituted_content"),
    # A subordinating connective is not in the frame set, so the content
    # skeleton keeps it — and the pair still folded, because a one-sided token
    # is read as a detail added to the prior (the broadening case).
    ("we paused because the build failed", "we paused and the build failed",
     "substituted_content"),
    # A SHARED slot member must not mask a swap in the same slot: both sides
    # carry `as` AND each owns a differing clause relation, so the content
    # multiset is equal and only the pair-level slot read can refuse it.
    ("we ship as planned and test", "we ship as planned or test",
     "substituted_content"),
    # `as well as` IS `and`, canonicalised to its operator, so it still rivals
    # `or` — deleting the phrase instead would have made it one-sided.
    ("we ship the server as well as the client",
     "we ship the server or the client", "substituted_content"),
    # A member is read from the TOKENS, so a combining mark that does not
    # compose with its neighbour must not hide it: the flattened read turned
    # the mark into a separator and split the member in two before `_deaccent`
    # could drop it, so the slot read empty and the pair folded.
    ("we ship a\u0338nd test", "we ship or test", "substituted_content"),
    # An entity-bearing pronoun or possessive names the subject; changing it
    # re-subjects the claim.
    ("he won the race", "she won the race", "substituted_content"),
    ("my manager approved the plan",
     "your manager approved the plan", "substituted_content"),
    # A re-subjection carried on ONE side only: a pronoun or possessive that
    # appears in just one claim changes what the claim is about, even though
    # every other one-sided token is the documented broadening case.
    ("the manager approved the plan",
     "his manager approved the plan", "substituted_content"),
    ("the plan is approved", "our plan is approved", "substituted_content"),
    # A pair of numbers is BOUND to the nouns beside them: the same two
    # numbers in a different pairing is not the same claim, and comparing the
    # numbers alone reads both pairings as one claim.
    ("we shipped 3 crates to 2 stores",
     "we shipped 2 crates to 3 stores", "number"),
    ("we have 2 cats and 3 dogs", "we have 3 cats and 2 dogs", "number"),
    ("we have 2 cats and 3 dogs", "we have 2 dogs and 3 cats", "number"),
    # ... and the same two nouns swapped with the numbers HELD in place is
    # also a role inversion — `crates` and `stores` change slots around `to`,
    # and `to` is not a coordination, so it does not commute (#5131).  The
    # boundary reports the substitution, because its documented order puts an
    # identity difference ahead of a value one (`_boundary`); the refusal is
    # the same either way.  The rows above pin the number BINDING on its own,
    # and the `and` row above pins a noun swap a coordination folds.
    ("we shipped 3 crates to 2 stores",
     "we shipped 3 stores to 2 crates", "substituted_content"),
    # A clitic the hand-written list cannot enumerate: the rule is "X + n't",
    # not the ~17 verbs someone thought to write down.
    ("we mustn't ship the build", "we ship the build", "negation"),
    ("we needn't retry the deploy", "we retry the deploy", "negation"),
    ("the report is ready", "bob's report is ready",
     "substituted_content"),
    ("bob's report is ready", "alice's report is ready",
     "substituted_content"),
    # A condition the single-word list misses.
    ("we hold the release pending the tests", "we hold the release",
     "condition"),
    ("we ship iff the build passes", "we ship the build passes",
     "condition"),
    # A state pair: one side's "off" must not read as a detail added to "on".
    ("the flag is on", "the flag is off", "substituted_content"),
    ("the feature is on", "the feature is off", "substituted_content"),
    # ... and the state word on ONE side is a state DROP, not a detail added
    # (#5134): the boundary used to read every one-sided token as the
    # documented broadening, so folding "the flag is off" into "the flag"
    # destroyed the state.  The pair decides — a state word that IS the whole
    # distinguishing content of a copula predicate is a rival claim, while a
    # one-sided detail (or a prepositional `on`) stays the broadening case.
    ("the flag is off", "the flag", "substituted_content"),
    ("the feature is disabled", "the feature", "substituted_content"),
    ("the gate is open", "the gate", "substituted_content"),
    # A name on one side only re-subjects the claim, like a pronoun does.  The
    # capital letter is the signal, so a sentence-initial token does not count —
    # "Workout at the gym" is capitalised by position, not by being a name, and
    # counting it would refuse the legitimate fold pinned below.
    ("The deploy failed for Alice", "The deploy failed",
     "substituted_content"),
    ("the release was shipped to Bob", "the release was shipped",
     "substituted_content"),
    # A multi-word relative day: the shared "tomorrow" must not mask the
    # modifier that makes the two different days.
    ("the delivery is tomorrow morning",
     "the delivery is the day after tomorrow morning", "date"),
    ("we ship yesterday", "we ship the day before yesterday", "date"),
    # SCOPE with a value or a date as the marker's operand.  Dropping values
    # and dates from the scope sequence hid a marker attached to the other one.
    ("we ship today, not tomorrow", "we ship tomorrow, not today", "scope"),
    ("we ship at 6pm, not at 5pm", "we ship at 5pm, not at 6pm", "scope"),
    ("we ship today if the build passes",
     "we ship if the build passes today", "scope"),
    # A clock the value dimension can now BIND, and one the scope sequence can
    # now keep: the placeholder carries the meridiem, so 6 pm and 6 am are two
    # operands rather than one hour.  Both fire, and the value binding is what
    # the audit label reports.
    ("we meet at 6 pm, not 6 am", "we meet at 6 am, not 6 pm", "scope"),
    ("we meet at six pm, not six am", "we meet at six am, not six pm",
     "scope"),
    ("we start at 6pm and end at 9pm", "we start at 9pm and end at 6pm",
     "number"),
    ("we start at six pm and end at nine pm",
     "we start at nine pm and end at six pm", "number"),
    # ... and a DATE is bound the same way.
    ("we ship on monday and receive on tuesday",
     "we ship on tuesday and receive on monday", "date"),
    ("we ship in march and receive in april",
     "we ship in april and receive in march", "date"),
    # A clitic with the apostrophe omitted: the shape rule needs a separator,
    # so these are named in the marker list instead.
    ("we mustnt ship the build", "we ship the build", "negation"),
    ("we neednt retry the deploy", "we retry the deploy", "negation"),
    ("we hadnt shipped the build", "we shipped the build", "negation"),
    # A numeric token is its own value, separators included: canonicalising to
    # word characters alone collapsed "1.2", "50%" and "$50" onto "12" and
    # "50" and folded a different quantity into its neighbour.
    ("we shipped 1.2 tons", "we shipped 12 tons", "number"),
    ("the answer is 1.2", "the answer is 12", "number"),
    ("we got 50% of the vote", "we got 50 of the vote", "number"),
    ("we paid $50", "we paid 50", "number"),
    # Multi-word relative days are placed by POSITION, so a swap of two of them
    # is a difference — appending them in the phrase list's own order made the
    # tuple permutation-invariant and put the set back.
    ("we ship next week and receive last month",
     "we ship last month and receive next week", "date"),
    ("we ship monday and receive next week",
     "we ship next week and receive monday", "date"),
    # "may" is read as a month only in a date position, so a month swap is a
    # date difference...
    ("we ship in may and receive in june",
     "we ship in june and receive in may", "date"),
    # ... while the modal is not a date at all, and the hedge change refuses
    # both decisions through the substitution rule.
    ("we may ship friday", "we can ship friday", "substituted_content"),
    # A leading separator that begins a numeral is part of the quantity, and it
    # was being stripped before the value comparison: ".5" folded into "5".
    ("we shipped .5 tons", "we shipped 5 tons", "number"),
    # A meridiem no clock form absorbed ("6 in the am") is still a value.
    ("the meeting is at 6 in the am", "the meeting is at 6 in the pm",
     "number"),
    ("we work am shifts", "we work pm shifts", "number"),
    # An internal separator that changes a word is a content substitution, and
    # canonicalising it away collapsed the two sides onto one token.
    ("we re-sign the contract", "we resign the contract",
     "substituted_content"),
    ("we run a co-op", "we run a coop", "substituted_content"),
    # An argument SWAP (#5131): the content multiset is one claim, but the two
    # noun phrases fill each other's slots, so the two claims are rivals.  The
    # FRAME is unchanged — that is what separates this from the legitimate
    # reorder #4652 pins — and no coordination sits between the two blocks.
    ("the cat chased the dog", "the dog chased the cat",
     "substituted_content"),
    ("alice reports to bob", "bob reports to alice",
     "substituted_content"),
]

# Pairs differing in a VALUE dimension AND an identity dimension at once.  The
# label reports the IDENTITY one (it is matched first), so a caller that asked
# only for a value dimension would miss the rival identity difference; the
# decision consults the full identity set.
MASKED_IDENTITY = [
    ("the deploy succeeded at 3pm", "the deploy failed at 5pm"),
    ("the build succeeded at 3pm", "the build did not succeed at 5pm"),
    ("we retried two times and it passed",
     "we retried 3 times and it did not pass"),
    ("he won the 5k in 27:12", "she won the 5k in 25:03"),
    # A connective swap BESIDE a value difference: the number must not license
    # terminalizing the rival operator swap.
    ("we ship and test at 3pm", "we ship or test at 5pm"),
    # A dropped state word BESIDE a value difference: the number must not
    # license terminalizing the state drop as a value update.
    ("we shipped 3 crates and the flag is off", "we shipped 5 crates and the flag"),
]

# A differing value is a new value for one attribute — UPDATE is what records
# that, and the boundary must not block it.
VALUE_CHANGES = [
    ("gym at 6pm", "gym at 5pm", "number"),
    ("gym 6pm", "gym 5pm", "number"),
    ("shipped in march", "shipped in april", "date"),
]

# Folds that must keep working: a rewording, a broadening, and a notation
# change on a value.  Deleting the value-signature short-circuit to fix the
# false folds would break these.
LEGITIMATE_FOLDS = [
    ("gym at 6pm", "workout at the gym at six pm"),
    ("the team meets weekly in main office", "the team meets weekly"),
    ("gym at 6pm", "gym at six pm"),
]

# Of those, the pairs the token-overlap band actually reaches.  The first row
# folds through the classifier's value-signature path at 0.33 overlap, below
# the band — so it is deliberately absent here rather than asserted as a band
# hit it never was.
LEGITIMATE_BAND_FOLDS = [
    ("the team meets weekly in main office", "the team meets weekly"),
    ("gym at 6pm", "gym at six pm"),
]

# The dimensions where nothing may be destroyed — neither fold nor supersede.
IDENTITY_DIMENSIONS = {
    "negation", "condition", "scope", "language", "substituted_content",
    "unreadable",
}


# `_frame_and_content` reads a token containing a DIGIT as frame (the value
# branch), so a pin built from `f"w{i}"` has an EMPTY content list: the
# exchange scan is never reached and the pin asserts nothing.  These are
# digit-free and prefixed so they collide with no stopword, clock unit or date
# word, which makes them CONTENT.
def _alpha_token(i: int) -> str:
    letters = "abcdefghijklmnopqrstuvwxyz"
    out = ""
    i += 1
    while i:
        i, r = divmod(i - 1, 26)
        out = letters[r] + out
    return "zz" + out


class TestDistinguishingDifference:
    """The boundary predicate itself, dimension by dimension."""

    @pytest.mark.parametrize(("prior", "candidate", "dimension"), NEVER_ACROSS)
    def test_each_dimension_is_named(self, prior, candidate, dimension):
        assert v2.distinguishing_difference(prior, candidate) == dimension
        assert not v2.fold_allowed(prior, candidate)

    @pytest.mark.parametrize(("prior", "candidate", "dimension"), VALUE_CHANGES)
    def test_value_dimensions_still_supersede(self, prior, candidate, dimension):
        assert v2.distinguishing_difference(prior, candidate) == dimension
        assert not v2.fold_allowed(prior, candidate)
        assert v2.supersede_allowed(prior, candidate)

    @pytest.mark.parametrize(("prior", "candidate"), LEGITIMATE_FOLDS)
    def test_a_rewording_has_no_distinguishing_difference(self, prior, candidate):
        assert v2.distinguishing_difference(prior, candidate) is None
        assert v2.fold_allowed(prior, candidate)
        assert v2.supersede_allowed(prior, candidate)

    def test_clitic_negation_is_seen(self):
        """'dont' is a list entry and "don't" is not — both negate."""
        assert v2.distinguishing_difference(
            "i dont like it", "i like it") == "negation"
        assert v2.distinguishing_difference(
            "i don't like it", "i like it") == "negation"

    @pytest.mark.parametrize("apostrophe", [
        "\u2018", "\u2019", "\u201a", "\u201b", "\u00b4", "\u02bc",
        "\u02b9", "\u02bb", "\u02bc", "\u02bd", "\u02be", "\u02bf",
        "\u02c0", "\u02c1", "\u02c8", "\u02ca", "\u02cb", "\u02cc",
        "\u02d0", "\u055a", "\u05f3", "\u2032", "\u2035", "\ua78c",
        "\uff02", "\uff07"])
    def test_a_clitic_in_any_apostrophe_spelling_negates(self, apostrophe):
        """LLM output spells the clitic with every codepoint that looks like an
        apostrophe, and a negator the boundary cannot see is a negator it fails
        to guard.  The list is the whole inventory the translate table carries.
        """
        assert v2.distinguishing_difference(
            f"i don{apostrophe}t like it", "i like it") == "negation"
        assert v2.distinguishing_difference(
            f"the build isn{apostrophe}t green",
            "the build is green") == "negation"
        # ... and the spelling itself is still not a difference.
        assert v2.distinguishing_difference(
            f"i don{apostrophe}t like it", "i dont like it") is None
        # the same codepoint carries the possessive signal
        assert v2.distinguishing_difference(
            "the report is ready", f"bob{apostrophe}s report is ready"
        ) == "substituted_content"

    def test_the_apostrophe_table_is_covered_by_the_test(self):
        """The parametrisation above is the human-readable inventory; the
        translate table is the one that runs.  A codepoint in the table and not
        in the test is an unverified guarantee."""
        assert set(v2._APOSTROPHES) == {
            0x2018, 0x2019, 0x201A, 0x201B, 0x00B4, 0x02BB, 0x02BC, 0x02BD,
            0x02BE, 0x02BF, 0x02C0, 0x02C1, 0x02B9, 0x02C8, 0x02CA, 0x02CB,
            0x02CC, 0x02D0, 0x055A, 0x05F3, 0x2032, 0x2035, 0xA78C, 0xFF02,
            0xFF07,
        }

    @pytest.mark.parametrize("clitic", ["mustn't", "needn't", "shan't",
                                        "mightn't", "couldn't"])
    def test_a_clitic_is_a_negator_whatever_the_verb(self, clitic):
        """The rule is the clitic, not a hand-enumerated verb list: a fixed
        word list cannot hold every verb a negator attaches to."""
        assert v2.distinguishing_difference(
            f"we {clitic} ship the build",
            "we ship the build") == "negation"

    def test_a_notation_change_is_not_a_value_difference(self):
        """'six' and '6' are one value in two spellings."""
        assert v2.distinguishing_difference("gym at six", "gym at 6") is None

    def test_trailing_punctuation_is_not_a_substitution(self):
        """`_norm` keeps punctuation; the guard must not read 'team.' and
        'team' as two different content tokens."""
        assert v2.distinguishing_difference(
            "we ship the web server first.", "we ship the web server first"
        ) is None

    @pytest.mark.parametrize("phrase", ["as long as", "so long as", "in case",
                                        "in the event", "on condition that",
                                        "provided that", "conditional on"])
    def test_a_multi_word_condition_is_a_condition(self, phrase):
        """A condition carried by more than one word is invisible to a
        single-word marker list, and the pair then reads as one claim with a
        detail added rather than two claims with and without a condition."""
        assert v2.distinguishing_difference(
            f"we keep backups {phrase} the deploy fails",
            "we keep backups") == "condition"
        assert not v2.fold_allowed(
            f"we keep backups {phrase} the deploy fails", "we keep backups")

    def test_a_latin_difference_is_decided_by_script_not_by_content(self):
        """A script change is the one language difference decidable without a
        model; a same-script language difference is refused as substituted
        content instead, which is why the `language` label is not asserted
        for a Latin-vs-Latin pair."""
        a, b = "the final result is correct", "le r\u00e9sultat final est correct"
        assert v2.distinguishing_difference(a, b) == "substituted_content"
        assert not v2.fold_allowed(a, b)

    def test_a_one_sided_detail_is_still_a_broadening(self):
        """The allowance the boundary was built with: a token on ONE side that
        carries no entity is a claim broadened, not a rival claim.

        Pinned because the two rules above both tighten it — a rule that
        refused every one-sided token would refuse every real paraphrase.
        """
        assert v2.fold_allowed("the team meets weekly in main office",
                               "the team meets weekly")
        assert v2.fold_allowed("gym at 6pm", "workout at the gym at six pm")

    def test_a_trailing_separator_is_not_part_of_the_quantity(self):
        """A trailing full stop is punctuation, so "5." and "5" stay one value;
        only a LEADING separator can begin a numeral."""
        assert v2.distinguishing_difference("the answer is 5!",
                                            "the answer is 5") is None
        assert v2.distinguishing_difference("the answer is 5.",
                                            "the answer is 5") is None
        for lead in (".", ",", ":"):
            a, b = f"the answer is {lead}5", "the answer is 5"
            assert v2.distinguishing_difference(a, b) == "number"
            assert not v2.fold_allowed(a, b)

    def test_an_entity_fused_to_any_punctuation_is_still_an_entity(self):
        """A name is a name whatever quotes it.

        Edge punctuation is stripped in any script, because LLM output wraps a
        word in the typographic marks too.  With an ASCII-only strip, "Alice"
        inside curly quotes kept the quote, stopped reading as a proper noun,
        and the whole pair folded — the quoting character decided whether a
        named entity was visible.
        """
        for open_, close in (("\u201c", "\u201d"), ("\u00ab", "\u00bb"),
                             ("'", "'"), ("(", ")"), ("[", "]")):
            a = "The deploy failed"
            b = f"The deploy failed for {open_}Alice{close}"
            assert v2.distinguishing_difference(a, b) == "substituted_content", b
            assert not v2.fold_allowed(a, b)
        for punct in ("@", "#", "~", "/", "&", "\u00bf", "\u2026"):
            a = "The deploy failed"
            b = f"The deploy failed for {punct}Alice"
            assert v2.distinguishing_difference(a, b) == "substituted_content", b

    def test_a_pronoun_or_possessive_fused_to_punctuation_is_still_one(self):
        """The entity signal is read from the word, not from the token."""
        assert v2.distinguishing_difference(
            "the manager approved the plan",
            "\u201chis\u201d manager approved the plan") == "substituted_content"
        assert v2.distinguishing_difference(
            "the deploy failed", "bob's\u201d deploy failed") \
            == "substituted_content"
        # A quoted word is not a difference when EVERY side carries the quote.
        assert v2.distinguishing_difference(
            "\u201cthe team meets weekly\u201d", "the team meets weekly") is None
        assert v2.fold_allowed("the answer is 5!", "the answer is 5")

    def test_a_negator_fused_to_punctuation_is_still_a_negator(self):
        """Presence vs absence of a negator, whatever trails the word."""
        for tail in ("\u2026", "~~", "\u201d", "\u00bb", "", ")"):
            negated = [
                f"we do not{tail} ship the build",
                f"we ship the build{tail} not",
                f"we don't{tail} ship the build",
                "\u201cnot\u201d",
            ]
            for b in negated:
                assert v2.distinguishing_difference(
                    "we ship the build", b) == "negation", b
                assert not v2.fold_allowed("we ship the build", b)

    def test_a_condition_marker_fused_to_punctuation_is_still_one(self):
        for tail in ("\u2026", "\u201d", "\u00bb"):
            b = f"we ship the build passes if{tail}"
            assert v2.distinguishing_difference(
                "we ship the build passes", b) == "condition", b
            assert not v2.fold_allowed("we ship the build passes", b)

    def test_a_date_fused_to_punctuation_is_still_a_date(self):
        """A relative day is a date even with an ellipsis against it.

        This is NOT the word-list gap: "tomorrow" IS a date word, so the
        dimension was silenced by the trailing character, not by the list.
        """
        for b in ("we ship the build tomorrow\u2026", "we ship the build \u2026tomorrow"):
            assert v2.distinguishing_difference("we ship the build", b) == "date", b
            assert not v2.fold_allowed("we ship the build", b)

    def test_a_numeric_suffix_still_changes_what_is_counted(self):
        """Widening the strip must not re-collapse a percent or a currency."""
        assert v2.distinguishing_difference(
            "we got 50% of the vote", "we got 50 of the vote") == "number"
        assert v2.distinguishing_difference("we paid $50", "we paid 50") == "number"
        assert v2.distinguishing_difference("we run v1.2", "we run v12") == "number"
        for lead in (".", ",", ":"):
            a, b = f"the answer is {lead}5", "the answer is 5"
            assert v2.distinguishing_difference(a, b) == "number"

    def test_a_compound_number_is_one_value(self):
        """"twenty three" is 23, not the two values 20 and 3.

        Read apart, the bound pairings (boxes, 20) and (boxes, 3) matched
        a genuinely different claim spelling the same digits apart.
        """
        assert v2.distinguishing_difference(
            "we need twenty three boxes", "we need 20 3 boxes") == "number"
        assert not v2.fold_allowed("we need twenty three boxes",
                                   "we need 20 3 boxes")
        assert v2.distinguishing_difference(
            "we need twenty three boxes", "we need 24 boxes") == "number"
        # Both spellings of the SAME value stay one value.
        assert v2.distinguishing_difference(
            "we need twenty three boxes", "we need 23 boxes") is None
        assert v2.distinguishing_difference(
            "we need twenty-three boxes", "we need 23 boxes") is None
        assert v2.fold_allowed("we need forty two crates", "we need 42 crates")

    def test_an_apostrophe_collapse_is_a_known_limit(self):
        """Documented residual, pinned so it cannot go silent (#7524).

        Apostrophes are removed before the content skeleton is compared, so
        that a contraction's spellings agree.  The cost is that a word needing
        its apostrophe to mean something else reaches no dimension: "we'll"
        collapses onto "well".  Distinguishing them needs a model.
        """
        assert v2.fold_allowed("we'll ship the build", "well ship the build")
        assert v2.fold_allowed("she'll ship the build", "shell ship the build")

    def test_an_unlisted_script_refuses_the_fold(self):
        """An unlisted script is CLOSED, not pinned (#5329).

        ``_SCRIPT_BLOCKS`` is finite, so a letter in a block it does not name
        (Armenian \u0568, Georgian, Thai, Ethiopic \u2026) used to contribute
        NOTHING to ``_scripts``: the two claims were never compared for
        language at all, the word read as a one-sided broadening, and the pair
        folded — this issue's silent memory loss, in its script form.

        The direction is now the opposite one, and that is the whole fix: a
        letter in NO known block is an UNKNOWN script, which is an identity
        difference (``language``) and therefore refuses the fold, so both claims
        survive.  The list is still finite — it is not completed here — but its
        incompleteness now costs NOISE (a fold refused, both claims kept)
        instead of a DELETED CLAIM, which is what makes the boundary independent
        of a list being complete.

        The four anti-over-refusal legs below are as load-bearing as the closure
        itself: a sentinel that fires on the wrong character turns a legitimate
        fold into a duplicate stored forever, and each of them caught a real
        over-refusal in review.
        """
        assert v2.distinguishing_difference(
            "we ship the build", "we ship \u0568 the build") == "language"
        assert not v2.fold_allowed("we ship the build",
                                   "we ship \u0568 the build")
        # Both sides in the SAME unlisted script still fold, and with DIFFERENT
        # surfaces — the guard refuses a DIFFERENCE in language, never the fact
        # that a script is unknown.
        assert v2.fold_allowed("we ship the \u0568 build",
                               "we ship \u0568")
        # Letters in a NAMED script are unaffected.  ⚠️ This pair is a JOINT pin,
        # not the Latin supplement's discriminator: an accented letter is `latin`
        # through the NFD-BASE STEP alone (`é` → `e`), so it stays `latin` even
        # with `_LATIN_SUPPLEMENT_BLOCKS` emptied.  The surfaces the table
        # actually carries are the NFD-STABLE ones (`ª` U+00AA, `µ` U+00B5, `ʃ`
        # U+0283) and the compatibility-decomposed ones (`ﬁ`, `ａ`, which NFD does
        # not decompose) — the loop below pins those, and THAT is the leg that
        # reds when the table is emptied.
        assert v2.fold_allowed("we study the caf\u00e9 menu",
                               "we study the cafe menu")
        # A non-letter outside every block (an emoji, a currency symbol) is not
        # a script: it stays a one-sided content token, exactly as before.
        assert v2.fold_allowed("we ship the build \U0001F680",
                               "we ship the build")
        # …and NEITHER is a non-letter that sits INSIDE a block.  U+00D7 (`×`)
        # and U+00F7 (`÷`) are in Latin-1 Supplement but are maths symbols, so
        # they must not read as latin on a claim in another script — that would
        # refuse a fold between two claims that merely lost one.
        assert v2.distinguishing_difference("\u5f97\u308b \u00d7",
                                           "\u5f97\u308b") is None
        # The same claim in two spellings must fold: precomposed polytonic
        # `ἀρχή` against its decomposed spelling (`α` + U+0313).  ⚠️ U+1F00 is
        # in NO block — it reads `greek` only through the NFD-base step — which
        # is both why this pair already folds on BASE and why it is NOT the NFC
        # leg (see the next comment).
        #
        # ⚠️ So this is an INVARIANT pin: it still passes with `_fold_unicode`
        # reverted to the identity, and does not evidence that `_scripts` folds
        # its input.  An earlier revision claimed the raw reading gave
        # "DIFFERENT script sets" here — measured against `origin/main`'s module
        # it does not — and the revision that withdrew it wrongly put U+1F00
        # "inside the greek block"; both are corrected here.
        assert v2.fold_allowed("\u1f00\u03c1\u03c7\u03ae",
                               "\u03b1\u0313\u03c1\u03c7\u03ae")
        # ⚠️ THE DISCRIMINATING NFC LEG, and the Greek pair above is NOT one:
        # polytonic Greek is fixed by the NFD-base step alone, so that assertion
        # passes with the normalisation reverted.  Decomposed HANGUL is the
        # population the normalisation actually carries — its Jamo (U+1100–
        # U+11FF) are in no block, so without NFC one side reads `unlisted` and
        # the other `hangul`, and the same claim refuses to fold with itself.
        assert v2.fold_allowed(
            "\ud55c\uad6d\uc5b4", unicodedata.normalize("NFD", "\ud55c\uad6d\uc5b4"))
        # Latin letters that are NOT in the ASCII range and NOT accented: the
        # `ª` at the RANGE'S LOWER EDGE (0x00AA), a micro sign (`µ`, the unit in
        # "5 µm"), an IPA letter, a PDF ligature and a fullwidth letter are all
        # `latin`, so none of them reads as a LANGUAGE difference.  (They can
        # still be a content substitution — "µm"/"m" differ on both sides —
        # which is a different dimension.)
        for surface in ("\u00aa", "\u00b5", "\u0283", "\ufb01", "\uff41"):
            assert v2._script_of(surface) == "latin", surface
            # DIFFERENT surfaces on the two sides: `fold_allowed(x, x)` is
            # reflexive and would pass whatever the script reading did.
            # The surface on ONE side only, so the leg discriminates the
            # widening: with the surface read as `unlisted` the two script sets
            # differ and the fold is refused.  (`Ａ` uppercase would refuse for
            # an unrelated reason — a capital reads as a name — so the folding
            # leg uses the lowercase fullwidth letter.)
            assert v2.fold_allowed(f"we ship {surface} extra",
                                   "we ship extra"), surface
        # `_scripts`, not just `_script_of`, over the SAME surfaces — and NO
        # ASCII letter anywhere in the string, because `"latin" in …` is
        # satisfied by the `m` of `µm` whatever the supplement did (review
        # round 7: emptying `_LATIN_SUPPLEMENT_BLOCKS` left the old form green).
        assert v2._scripts("5 \u00b5 \u0283 \ufb01 \uff41") == {"latin"}
        assert v2._script_of("\uff21") == "latin"  # FULLWIDTH capital too
        # A MODIFIER letter (category Lm, e.g. `\u02b0`) IN NO BLOCK is not
        # script-bearing on its own, so it contributes nothing — as before this
        # reading.  An Lm INSIDE a listed block does carry its block (`\u30fc`
        # is kana), so the residual is specifically Lm-in-an-unlisted script.
        assert v2._script_of("\u02b0") is None
        assert v2._script_of("\u30fc") == "kana"
        # One side carries the modifier letter and the other does not: THIS is
        # the leg that discriminates the Lm rule.  With Lm read as `unlisted`
        # the two script sets would differ and the fold would be refused —
        # which is why `fold_allowed(x, x)` cannot carry it.
        assert v2.fold_allowed("we ship the \u02b0 build", "we ship the build")
        # A precomposed letter belongs to its BASE letter's script, searched one
        # NFD level deeper: polytonic Greek (U+1F00-U+1FFF) is in no block, but
        # it is GREEK, so dropping its accents still folds.
        assert v2.fold_allowed("\u1f10\u03bd \u1f00\u03c1\u03c7\u1fc7",
                               "\u03b5\u03bd \u03b1\u03c1\u03c7\u03b7")
        # A script-block range carries its NON-letters too, on purpose: Arabic
        # Indic digits are Arabic.  Reading only letters here turned this pair
        # from a refused identity difference into a permitted `number`
        # SUPERSEDE — a destroyed prior claim.
        assert v2.distinguishing_difference(
            "we have \u0661\u0662\u0663 pages", "we have 123 pages") == "language"
        assert not v2.supersede_allowed("we have \u0661\u0662\u0663 pages",
                                        "we have 123 pages")
        assert v2.fold_allowed("\u0441\u0435\u0440\u0432\u0435\u0440 \u00f7",
                               "\u0441\u0435\u0440\u0432\u0435\u0440")
        # A whole-claim language change is still refused, as it always was.
        assert v2.distinguishing_difference(
            "the final result is correct", "le r\u00e9sultat final est correct") \
            == "substituted_content"

    def test_a_word_list_gap_is_a_known_limit(self):
        """Documented residual, pinned so it cannot go silent (#5329).

        The marker lists are finite and a negator, condition or date word they
        do not name reaches no dimension: "hardly", "rarely", "seldom",
        "nobody", "lest", "as soon as", "tonight", "noon" all fold.  Closing
        the class needs a model, not a longer list; a longer list only moves the
        boundary of what is missed.
        """
        assert v2.fold_allowed("we hardly ship", "we ship")
        assert v2.fold_allowed("we ship lest the build fails",
                               "we ship the build fails")

    @pytest.mark.parametrize("marker", sorted(v2._NEGATION_MARKERS))
    def test_every_named_negator_negates(self, marker):
        """Class coverage, not exemplars: every member of the list, spelled the
        way the list spells it."""
        assert v2.distinguishing_difference(
            "we ship the build", f"we {marker} ship the build") == "negation"
        assert not v2.fold_allowed("we ship the build",
                                   f"we {marker} ship the build")

    @pytest.mark.parametrize("marker", sorted(v2._CONDITION_MARKERS))
    def test_every_named_condition_marker_conditions(self, marker):
        assert v2.distinguishing_difference(
            "we ship the build", f"we ship the build {marker}") == "condition"
        assert not v2.fold_allowed("we ship the build",
                                   f"we ship the build {marker}")

    @pytest.mark.parametrize("phrase", sorted(v2._CONDITION_PHRASES))
    def test_every_named_condition_phrase_conditions(self, phrase):
        assert v2.distinguishing_difference(
            "we ship the build", f"we ship the build {phrase}") == "condition"
        assert not v2.fold_allowed("we ship the build",
                                   f"we ship the build {phrase}")

    @pytest.mark.parametrize("day", sorted(v2._DATE_WORDS))
    def test_every_named_date_word_is_a_date(self, day):
        assert v2.distinguishing_difference(
            "we ship the build", f"we ship the build {day}") == "date"
        assert not v2.fold_allowed("we ship the build",
                                   f"we ship the build {day}")

    def test_a_currency_or_a_sign_is_part_of_the_quantity(self):
        """A sign or currency symbol changes what the numeral counts.

        Read from the character category, not a whitelist of ASCII characters:
        ``$``, ``+`` and ``-`` are one spelling each of two Unicode classes, and
        naming only those folded "\u00a350" into "50" and "\u00a350" into "\u20ac50"
        — two different currencies collapsing.
        """
        for symbol in ("\u00a3", "\u20ac", "\u00a5", "\u20b9", "\u20bd", "\u20a9", "\u20bf",
                       "$", "\u20b1", "\u0e3f", "\u00a2"):
            for b in ("we paid 50", f"we paid {symbol}50"):
                a = f"we paid {symbol}50"
                if a == b:
                    continue
                assert v2.distinguishing_difference(a, b) == "number", (a, b)
                assert not v2.fold_allowed(a, b)
        for sign in ("\u2212", "+", "\u00b1", "\uff0b", "\u207b"):
            a, b = f"we paid {sign}50", "we paid 50"
            assert v2.distinguishing_difference(a, b) == "number", sign
            assert not v2.fold_allowed(a, b)
        for suffix in ("\u2030", "\u2031", "\u00b0"):
            a, b = f"we got 50{suffix}", "we got 50"
            assert v2.distinguishing_difference(a, b) == "number", suffix
            assert not v2.fold_allowed(a, b)
        # A TRAILING full stop or comma is still punctuation, not a suffix.
        for tail in (".", ",", "!", "?"):
            a, b = f"the answer is 5{tail}", "the answer is 5"
            assert v2.distinguishing_difference(a, b) is None, tail

    def test_a_negator_fused_on_its_left_is_still_a_negator(self):
        """The separator can belong to the word before the negator.

        "is!not" and "do-not" are each ONE whitespace token, so an edge strip
        cannot reach a separator in the middle; canonicalised whole they read
        as "isnot"/"donot" and the negated claim folded into the positive one.
        """
        for sep in ("!", "-", ",", ":", "\u2026", "/", "~", "@", "*", "_", "+"):
            labeled = [("the build is green", f"the build is{sep}not green"),
                       ("we ship the build", f"we do{sep}not ship the build")]
            for base, b in labeled:
                assert v2.distinguishing_difference(base, b) == "negation", b
                assert not v2.fold_allowed(base, b)

    def test_an_invisible_format_character_is_not_a_word(self):
        """A zero-width character is neither whitespace nor punctuation.

        It fused a word to its neighbour: "for\u200bAlice" was ONE token that
        began lower case, so the name stopped reading as a name at all.  Format
        characters become separators before tokenising, and composition runs
        first so an accent is a spelling variant rather than a difference.
        """
        for invis in ("\u200b", "\u200c", "\u200d", "\u2060", "\ufeff", "\u00ad"):
            for stem in ("for", "to"):
                a, b = "The deploy failed", f"The deploy failed {stem}{invis}Alice"
                assert v2.distinguishing_difference(a, b) == "substituted_content", \
                    (stem, invis)
                assert not v2.fold_allowed(a, b)
            assert v2.distinguishing_difference(
                "we ship the build", f"we do{invis}not ship the build") == "negation"
            assert v2.distinguishing_difference(
                "we ship the build passes",
                f"we ship the build passes if{invis}") == "condition"
            assert v2.distinguishing_difference(
                "we ship the build", f"we ship the build tomorrow{invis}") == "date"
        # A combining mark is a spelling variant of the same word.
        assert v2.distinguishing_difference("we ship the build",
                                            "we ship the build\u0301") is None

    def test_a_name_fused_to_the_word_before_it_is_still_a_name(self):
        """Fusion does not require a space on the LEFT of the separator.

        "for@Alice" is ONE whitespace token beginning lower case, so a
        whole-token capital test saw no name at all; the parts have to be
        tested, and the FUSED spelling registered too, because that is what the
        content skeleton holds and the one-sided test intersects against.
        """
        for sep in ("@", "#", "~", "/", "&", "\u00bf", "\u201c", "\u2026", "\u2014",
                    "|", ";", "_"):
            for stem in ("for", "to", "by"):
                a, b = "The deploy failed", f"The deploy failed {stem}{sep}Alice"
                assert v2.distinguishing_difference(a, b) == "substituted_content", \
                    (stem, sep)
                assert not v2.fold_allowed(a, b)
        # The spaced form is the same difference, and the sentence-initial
        # capital is still excluded from the name rule.
        assert v2.distinguishing_difference(
            "The deploy failed", "The deploy failed for Alice") \
            == "substituted_content"
        assert v2.fold_allowed("Workout at the gym at six pm", "gym at 6pm")

    def test_an_apostrophe_can_be_the_left_separator(self):
        """An apostrophe is a separator here, not only a clitic marker.

        Splitting on apostrophes is what finds the negator in "do'not"; a
        clitic is still caught by the whole-token shape rule, so nothing is
        lost by also reading the parts.
        """
        for sep in ("'", "\u2018", "\u2019", "\u2032", "\u2035", "\u00b4", "\u055a",
                    "\u05f3", "\uff02", "\uff07"):
            for base, b in (("we ship the build", f"we do{sep}not ship the build"),
                            ("the build is green", f"the build is{sep}not green")):
                assert v2.distinguishing_difference(base, b) == "negation", (sep, b)
                assert not v2.fold_allowed(base, b)
        # A real clitic is unaffected.
        for clitic in ("don't", "mustn't", "isn't", "won't"):
            b = f"we {clitic} ship the build"
            assert v2.distinguishing_difference(
                "we ship the build", b) == "negation", clitic

    def test_a_sign_written_apart_from_its_numeral_is_part_of_it(self):
        """The sign is a token of its own when it is written with a space.

        Removed as decoration, the numeral read as a bare value and the amounts
        folded: "we paid \u00a3 50" became "we paid 50".
        """
        for sym in ("\u00a3", "\u20ac", "$", "%", "\u2030", "\u2212", "+", "-"):
            a, b = f"we paid {sym} 50", "we paid 50"
            assert v2.distinguishing_difference(a, b) == "number", (a, b)
            assert not v2.fold_allowed(a, b)
        # A suffix reads as one only where a suffix means something (a percent
        # or a currency after the numeral).
        for sym in ("%", "\u2030", "\u00a3", "\u20ac", "$"):
            a, b = f"we got 50 {sym}", "we got 50"
            assert v2.distinguishing_difference(a, b) == "number", (a, b)
            assert not v2.fold_allowed(a, b)
        # A sentence-final full stop is still punctuation, not a sign.
        assert v2.distinguishing_difference("the answer is 5 .",
                                            "the answer is 5") is None

    def test_a_number_word_with_a_unit_folds_with_its_digits(self):
        """Two spellings of ONE quantity must not read as a value change.

        The unit branch matched digits only, so "2 hours" carried a signature
        and "two hours" carried none — identical claims reported a number
        difference and superseded one another.
        """
        for a, b in (("we wait 2 hours", "we wait two hours"),
                     ("we wait 6 hours", "we wait six hours"),
                     ("we wait 30 minutes", "we wait thirty minutes"),
                     ("we run 10km", "we run ten km"),
                     ("we run 5k", "we run five k")):
            assert v2.distinguishing_difference(a, b) is None, (a, b)
            assert v2.fold_allowed(a, b)
        # ... and a real quantity difference is still one.
        for a, b in (("we wait 2 hours", "we wait 3 hours"),
                     ("we run 5k", "we run 6k"),
                     ("we run 10km", "we run 20km")):
            assert v2.distinguishing_difference(a, b) == "number", (a, b)
            assert not v2.fold_allowed(a, b)

    def test_a_combining_mark_that_composes_is_a_known_limit(self):
        """Documented residual, pinned so it cannot go silent (#5329).

        Superseded by
        ``test_a_composing_mark_where_a_separator_would_be_is_a_known_limit``,
        which names the class and pins it in all three dimensions.
        """
        assert v2.fold_allowed("we ship the build", "we do\u0301not ship the build")

    def test_a_condition_marker_fused_on_either_side_is_still_one(self):
        """A single-word marker is read by its parts, as a negator is.

        "if!the build passes" is one whitespace token whose parts are "if" and
        "the"; matched only whole, the condition was invisible and the
        conditional claim folded into the unconditional one.
        """
        for sep in ("!", "-", ":", ",", ".", "/", "~", "@", "*", "_", "+", "#",
                    "&", "|", ";", "=", "?", "\u2026", "\u2014", "\u00b7", "\u201c",
                    "\u00bf"):
            a = "we ship the build passes"
            for b in (f"we ship if{sep}the build passes",
                      f"we ship the{sep}if build passes"):
                assert v2.distinguishing_difference(a, b) == "condition", (sep, b)
                assert not v2.fold_allowed(a, b)

    def test_a_date_word_fused_to_a_separator_is_still_a_date(self):
        """A relative day is a date word wherever the separator sits.

        The declared shape is a date word fused to a separator at EITHER edge;
        "tomorrow\u2014the launch" is one token, and reading only the whole token
        made the day invisible while the edge form was refused.
        """
        a = "we ship the launch is ready"
        for sep in ("\u2014", "!", "/", "-", "@", "#", "\u00b7", "\u2026"):
            b = f"we ship tomorrow{sep}the launch is ready"
            assert v2.distinguishing_difference(a, b) == "date", (sep, b)
            assert not v2.fold_allowed(a, b)

    def test_a_composing_mark_where_a_separator_would_be_is_a_known_limit(self):
        """Documented residual, pinned so it cannot go silent (#5329).

        A combining mark standing exactly where a separator would be COMPOSES
        with the letter before it under NFC, and the two parts become one word
        with no separator left to split on: "the\u0301if" is "th\u00e9if",
        "do\u0301not" is "d\u00f3not".  A mark that does NOT compose still
        splits, because a combining mark is not a word character.  Recovering
        the two parts needs the mark to carry separator semantics, which would
        split a legitimately accented word as well ("caf\u00e9"); that is a
        modelling choice, and it is filed with the word-list gap (#5329).
        """
        for a, b in (("we ship the build", "we do\u0301not ship the build"),
                     ("we ship the build passes",
                      "we ship the\u0301if build passes"),
                     ("we ship the launch is ready",
                      "we ship tomorrow\u0301the launch is ready")):
            assert v2.fold_allowed(a, b), b
        # A mark that cannot compose keeps the split, so the same shapes are
        # refused when the mark sits against a letter with no precomposed form.
        assert v2.distinguishing_difference(
            "we ship the build passes", "we ship if\u0301the build passes") \
            == "condition"

    def test_a_composing_mark_cannot_hide_a_name_pronoun_or_date(self):
        """A mark that COMPOSES leaves the capital inside the word.

        NFC turns "for\u0301Alice" into the single word "fo\u0155Alice", so a
        capital test at a part's start saw nothing; a mark against a pronoun or
        a day word likewise stopped it matching a list that reads words
        exactly.  Every lookup now reads the de-accented form as well.
        """
        # Every lookup reads the de-accented form, so a mark against a word
        # list entry cannot hide it.
        for a, b in (("the deploy failed for\u0301Alice", "the deploy failed"),
                     ("the deploy failed to\u0301Bob", "the deploy failed"),
                     ("hi\u0301s manager approved the plan",
                      "the manager approved the plan"),
                     ("we ship urgent today\u0308", "we ship urgent")):
            assert v2.distinguishing_difference(a, b) is not None, (a, b)
            assert not v2.fold_allowed(a, b)
        # A detached possessive clitic is still that owner's possessive.
        assert v2.distinguishing_difference(
            "bob\u200b's report is ready", "the report is ready") \
            == "substituted_content"
        assert not v2.fold_allowed("bob\u200b's report is ready",
                                   "the report is ready")

    def test_a_spelled_out_minute_is_a_minute(self):
        """An unrecognised minute word must not default to :00.

        _MINUTE_WORDS names seven spellings; every other minute word defaulted
        to zero, so "six fifty pm" and "six pm" normalised to the SAME value
        and one claim deleted the other.
        """
        for b in ("we meet at six fifty pm", "we meet at six ten pm",
                  "we meet at six twenty pm", "we meet at six forty five pm"):
            a = "we meet at 6:00pm"
            assert v2.distinguishing_difference(a, b) == "number", b
            assert not v2.fold_allowed(a, b)
        # A minute that cannot be read leaves the clock un-normalised rather
        # than agreeing with every other reading of that hour.
        assert v2.distinguishing_difference(
            "we meet at six pm", "we meet at six blort pm") == "number"
        # The listed minutes, and the notation fold, are unaffected.
        assert v2.distinguishing_difference(
            "we meet at 6:00pm", "we meet at six thirty pm") == "number"
        assert v2.fold_allowed("the value is six pm", "the value is 6pm")
        assert v2.fold_allowed("gym at 6pm", "gym at six pm")

    def test_a_chain_of_leading_symbols_is_part_of_the_quantity(self):
        """Each leading symbol counts, not just the one beside the digit.

        Keeping only the innermost symbol discarded the sign, so a negative
        amount folded into a positive one.
        """
        for a, b in (("we paid \u00a350", "we paid -\u00a350"),
                     ("we paid -50", "we paid \u00a3-50"),
                     ("we paid \u00a350", "we paid \u20ac-50"),
                     ("the answer is .5", "the answer is -.5")):
            assert v2.distinguishing_difference(a, b) == "number", (a, b)
            assert not v2.fold_allowed(a, b)
        # A bracket or a quote cannot belong to a numeral, so it still comes
        # off: a parenthesised decimal is the same value.
        for a, b in (("(.5)", ".5"), ("\"50\"", "50"),
                     ("the answer is (5)", "the answer is 5")):
            assert v2.distinguishing_difference(a, b) is None, (a, b)
            assert v2.fold_allowed(a, b)

    def test_a_percent_like_sign_is_read_by_its_unicodes_name(self):
        """The percent family is a family, not a list of ASCII spellings.

        A whitelist held "%" and "\u2030" and missed the fullwidth and small
        forms, so "50\uff05" folded into "50".
        """
        for sign in ("%", "\uff05", "\ufe6a", "\u066a", "\u2030", "\u2031", "\u00b0"):
            for a, b in ((f"we got 50{sign}", "we got 50"),
                         (f"we paid {sign}50", "we paid 50")):
                # U+066A reaches the boundary as a script difference rather
                # than a number one; either way it is a difference.
                assert v2.distinguishing_difference(a, b) is not None, (a, b)
                assert not v2.fold_allowed(a, b)
        assert v2.distinguishing_difference("we got 50%", "we got 50") == "number"

    def test_a_multi_word_marker_survives_an_interior_separator(self):
        """A phrase member is matched separator-insensitively.

        The phrase table is written with plain spaces, so a substring test on
        the raw normalised text missed "as-long-as" and "next\u200bweek" — the
        member was present and the phrase was not found.
        """
        for spelling in ("as-long-as", "as_long_as", "as\u200blong as"):
            a = "we keep backups"
            b = f"we keep backups {spelling}"
            assert v2.distinguishing_difference(a, b) == "condition", spelling
            assert not v2.fold_allowed(a, b)
        for spelling in ("next-week", "last\u200bmonth", "the-day-after-next",
                         "the other-day"):
            a = "we ship"
            b = f"we ship {spelling}"
            assert v2.distinguishing_difference(a, b) == "date", spelling
            assert not v2.fold_allowed(a, b)
        # The plain spellings still refuse...
        assert v2.distinguishing_difference("we ship", "we ship next week") == "date"
        assert v2.distinguishing_difference(
            "we keep backups", "we keep backups as long as") == "condition"

    def test_a_name_fused_by_any_apostrophe_is_still_a_name(self):
        """The registered spelling must match the content skeleton's.

        The skeleton is built from the apostrophe-TRANSLATED text, so it holds
        "foralice"; read raw, the name rule registered "for\u2019alice" and the
        intersection found nothing.
        """
        for apos in ("'", "\u2018", "\u2019", "\u2032", "\u2035", "\u00b4",
                     "\u055a", "\u05f3", "\uff02", "\uff07"):
            b = f"The deploy failed for{apos}Alice"
            assert v2.distinguishing_difference("The deploy failed", b) \
                == "substituted_content", apos
            assert not v2.fold_allowed("The deploy failed", b)

    def test_a_non_composing_mark_in_a_possessive_is_still_a_possessive(self):
        """A mark that does NOT compose keeps the split, and stays in scope."""
        for mark in ("\u0301", "\u0308", "\u0300"):
            b = f"bob{mark}s report is ready"
            assert v2.distinguishing_difference(
                "the report is ready", b) == "substituted_content", mark
            assert not v2.fold_allowed("the report is ready", b)

    def test_a_range_or_a_version_is_a_different_quantity(self):
        """The separators inside a numeric token are part of its value."""
        for a, b in (("we ship 3-4 crates", "we ship 4-3 crates"),
                     ("we ship 3-4 crates", "we ship 3 4 crates"),
                     ("we run v1.2.3", "we run v1.2.4"),
                     ("we run v1.2.3", "we run v123"),
                     ("we ship 1.2 tons", "we ship 12 tons"),
                     ("we ship 1.2 tons", "we ship 1.3 tons")):
            assert v2.distinguishing_difference(a, b) == "number", (a, b)
            assert not v2.fold_allowed(a, b)

    def test_an_ambiguous_month_is_a_date_only_in_a_date_position(self):
        """"may" is a month and the commonest modal, and neither blanket rule is
        safe: as a date word everywhere it made a hedge a DATE change (a value
        dimension, so it terminalised the claim); nowhere it lost a real month
        difference.  It counts after a date preposition only.
        """
        assert v2.distinguishing_difference("we ship in may",
                                            "we ship in june") == "date"
        label = v2.distinguishing_difference("we may ship friday",
                                             "we can ship friday")
        assert label != "date"
        assert not v2.supersede_allowed("we may ship friday",
                                        "we can ship friday")

    def test_a_coordinating_connective_still_folds(self):
        """The FRAME use of a connective is still frame — the PAIR decides.

        The role is read from the pair, not from the token list, so a frame
        connective is refused only where it did OPERATOR work (#5139, closed).  Three
        shapes of legitimate fold must survive:

        * ONE side only — a comma list owns no `and`, so a single side fills
          the slot and the connective did no work;
        * a SYNONYM in one slot — `with`/`by` assert the same relation, so
          they are deliberately not one family and the rewording folds;
        * a DIFFERENT slot — the phase-D seam's own restatement swaps `to`
          (transfer direction) for `and` (clause relation), which is a
          rewording, not a swap of one slot's member.
        """
        for both, comma in (
                ("we ship the server and the client",
                 "we ship the server, the client"),
                ("we ship the server or the client",
                 "we ship the server, the client")):
            assert v2.distinguishing_difference(both, comma) is None, both
            assert v2.fold_allowed(both, comma)
        # `and then` and `, then` are one claim: `and` and `then` sit in
        # DIFFERENT slots, so the `and` side adds a member without rivaling
        # `then` — the reason the two are not one family.
        assert v2.fold_allowed("we ship the build and then test",
                               "we ship the build, then test")
        # A multi-word COORDINATION is canonicalised to its operator: `as well
        # as` is `and`, so it folds against both the `and` and the comma form,
        # and still rivals `or` (pinned in the table above).
        assert v2.fold_allowed("we ship the server as well as the client",
                               "we ship the server and the client")
        assert v2.fold_allowed("we ship the server as well as the client",
                               "we ship the server, the client")
        # ... and a one-sided mate INSIDE a shared slot is the broadening case
        # again, not a swap: both sides carry `for`, only one carries `and`.
        assert v2.fold_allowed("we wait for the build and the tests",
                               "we wait for the build, the tests")
        # ... and a slot member on ONE side only, so the commonest spelling of
        # `for` stays foldable.
        assert v2.fold_allowed("we ship the build for the client",
                               "we ship the build")
        assert v2.fold_allowed("we ship with the courier",
                               "we ship by the courier")
        # A coordination phrase is matched on a phrase EDGE that is "not
        # alphanumeric", so a word that merely ENDS in "as" before " well as"
        # is not rewritten into `and`...
        assert v2.fold_allowed("it was well as expected",
                               "it was as expected")
        assert v2.fold_allowed("the gas well as a fuel is fine",
                               "the gas as a fuel is fine")
        assert not v2.distinguishing_difference("the gas well as a fuel",
                                                "the gas as a fuel")
        # ... and the canonicalisation is spelling-INSENSITIVE, because the
        # member pass below it is: a capital (sentence-initial or mid-sentence)
        # and an underscore emphasis must read as the same phrase, and the
        # comparison slot must be left EMPTY rather than holding a leaked `as`.
        # The underscore miss was the old `\b` edge (`_` is a word character to
        # `re`); the capital miss was the raw-text read.  Both are pinned here,
        # in BOTH directions: the phrase is one operator, so it must fold
        # against `and` AND still rival another operator.
        for spelled in ("We ship the server As well as the client",
                        "We ship the server _as well as_ the client",
                        "As well as the client, we ship the server"):
            assert v2._connective_slots(spelled)[0] == frozenset({"and"}), \
                spelled
            assert v2._connective_slots(spelled)[2] == frozenset(), spelled
            assert v2.fold_allowed(spelled,
                                   "We ship the server and the client.")
            assert not v2.fold_allowed(
                spelled, "We ship the server as well, or the client")
        assert v2.fold_allowed(
            "We ship the server _as well as_ the client",
            "We ship the server, the client")
        assert v2.fold_allowed(
            "We should ship the web server first to unblock the mobile team.",
            "We should ship the web server first and unblock the mobile "
            "team now.")

    def test_a_temporal_order_swap_is_caught_by_the_content_rule(self):
        """`before`/`after` are NOT slot members — and need not be.

        Neither is a frame word, so each side keeps its own ordering token and
        the two-sided content-substitution rule already refuses the swap.  A
        slot entry would be dead weight, which is why the table excludes them.
        """
        assert v2.distinguishing_difference(
            "we ship before the tests pass",
            "we ship after the tests pass") == "substituted_content"
        assert not v2.fold_allowed("we ship before the tests pass",
                                   "we ship after the tests pass")
        assert "before" not in v2._CONNECTIVE_MEMBERS
        assert "after" not in v2._CONNECTIVE_MEMBERS

    def test_a_shared_member_cannot_mask_a_swap_in_the_same_slot(self):
        """Both sides owning a differing member is a swap, shared member or not.

        The one-sided reading is the broadening case; the TWO-sided reading is
        not.  A slot that shares a member (`as` fills two slots, so it can be
        shared) must not hide a differing extra on each side — otherwise the
        guard fails OPEN on exactly the class it exists to close.
        """
        for prior, candidate in (
                ("we ship as planned and test", "we ship as planned or test"),
                ("we ship and test as agreed", "we ship or test as agreed"),
                ("we ship and test but wait", "we ship and test so wait")):
            assert v2._connective_swap(prior, candidate), (prior, candidate)
            assert v2.distinguishing_difference(prior, candidate) \
                == "substituted_content", (prior, candidate)
            assert not v2.fold_allowed(prior, candidate)
            assert not v2.supersede_allowed(prior, candidate)

    def test_a_marked_member_spelling_does_not_hide_the_swap(self):
        """A member carrying a non-composing mark is still that member.

        `_deaccent` exists for exactly this, and it can only run on a token that
        is still ONE token: the flattened read turned the mark into a separator
        and split the member first, so the slot read empty and the pair folded.
        The same reason forbids de-accenting the WHOLE claim, which would glue a
        mark-SEPARATED member to its neighbour — so both spellings are pinned.

        A pin that cannot fail on the old read is not coverage.
        """
        assert v2._connective_slots("we ship a\u0338nd test")[0] == \
            frozenset({"and"})
        assert v2._connective_slots("we ship o\u0338r test")[0] == \
            frozenset({"or"})
        # The mark as a SEPARATOR: the member is glued to the next word, and it
        # must still be read as the member rather than fused into one token.
        assert v2._connective_slots("we ship the server and\u0338the client") \
            == (frozenset({"and"}), frozenset(), frozenset(), frozenset())
        # The mark INSIDE the phrase: still the coordination, not a stray `as`.
        assert v2._connective_slots("we ship as\u0338well as the client") == \
            (frozenset({"and"}), frozenset(), frozenset(), frozenset())
        # A mark or a diacritic inside a phrase WORD, too.  The phrase's `as`
        # is a standalone token here, so left uncanonicalised it fills the
        # clause AND comparison slots and MASKS the operator swap the phrase
        # stands for — `as well as` (an `and`) folds into a bare comparison
        # `as`, which is the fail-open class this boundary exists to close.
        for spelled in ("as we\u0338ll as", "as w\u00e9ll as",
                        # BOTH at once: a mark where the separator is AND a
                        # diacritic in the word.  A pass that only deletes
                        # marks reads these as "aswell as" and finds no
                        # separator; a pass that only keeps them misses the
                        # diacritic.  Only the two read together find them.
                        "as\u0338w\u00e9ll as", "as\u0338we\u0338ll as"):
            phrase = f"we ship the server {spelled} the client"
            assert v2._connective_slots(phrase) == (frozenset({"and"}),
                                                    frozenset(), frozenset(),
                                                    frozenset()), spelled
            assert v2._connective_swap(phrase,
                                       "we ship the server as the client"), \
                spelled
            assert v2.distinguishing_difference(
                phrase, "we ship the server as the client") \
                == "substituted_content", spelled
            assert not v2.fold_allowed(phrase,
                                       "we ship the server as the client"), \
                spelled
        for prior, candidate in (("we ship a\u0338nd test", "we ship or test"),
                                 ("we ship and test", "we ship o\u0338r test"),
                                 ("we ship the server and\u0338the client",
                                  "we ship the server or the client"),
                                 ("we ship as we\u0338ll as the client",
                                  "we ship as the client"),
                                 ("we ship as w\u00e9ll as the client",
                                  "we ship as the client"),
                                 ("we ship as\u0338w\u00e9ll as the client",
                                  "we ship as the client"),
                                 ("we ship as\u0338we\u0338ll as the client",
                                  "we ship as the client")):
            assert v2._connective_swap(prior, candidate), (prior, candidate)
            assert v2.distinguishing_difference(prior, candidate) \
                == "substituted_content", (prior, candidate)
            assert not v2.fold_allowed(prior, candidate)
            assert not v2.supersede_allowed(prior, candidate)

    def test_a_contraction_does_not_spell_a_phrase_word(self):
        """The phrase's inner gap is the one a dropped MARK leaves (#5139, closed).

        A non-word interior would let a real token stand inside a phrase word:
        `we'll` would spell `well`, so `as we'll, as` would canonicalise to
        `and` — DELETING the comparison operators the swap guard needs to see,
        which folds a comparison into a coordination (the claim-loss fail-open
        this boundary exists to close, reached mark-free).  The gap therefore
        admits only the sentinel a dropped mark produces.  Pinned beside the
        mark spellings, because the two must hold at once.
        """
        for contraction in ("we ship the server as we'll, as the plan unfolds",
                            "we ship the server as we'll as it goes"):
            assert v2._connective_slots(contraction)[0] == frozenset({"as"}), \
                contraction
            assert not v2.fold_allowed(
                contraction, "we ship the server and the plan unfolds"), \
                contraction
        for spelled in ("as\u0338w\u00e9ll as", "as\u0338we\u0338ll as"):
            phrase = f"we ship the server {spelled} the client"
            assert v2._connective_slots(phrase)[0] == frozenset({"and"}), \
                spelled
        # The gap's sentinel must ALSO be unproducible from the claim itself: a
        # literal NUL is a character content can contain (a PDF or a JSON
        # escape), and if it reached the phrase's word gap it would spell the
        # same false `and` a contraction does.
        for injected in ("we ship the server as we\x00ll, as the plan unfolds",
                         "we ship the server as we\x00ll as it goes"):
            assert v2._connective_slots(injected)[0] == frozenset({"as"}), \
                injected
            assert not v2.fold_allowed(
                injected, "we ship the server and the plan unfolds"), injected

    def test_a_connective_swap_between_two_slots_is_a_known_limit(self):
        """Documented residual, pinned so it cannot go silent (#5325).

        The slot is the FAMILY, not the POSITION: comparing position in the
        connective sequence would refuse the phase-D restatement above, whose
        `to` and `and` sit in the same position in two different slots.  The
        cost is that a swap BETWEEN slots is invisible — `and` (clause
        relation) against `then` (branch/sequence) asserts a different
        relation and still folds.  Grouping them would refuse `and then` /
        `, then`, which is a real paraphrase.
        """
        assert v2.fold_allowed("we ship and test", "we ship then test")

    def test_a_connective_permutation_is_a_known_limit(self):
        """Documented residual, pinned so it cannot go silent (#5325).

        Within a slot the comparison is a SET, because a set is what keeps the
        documented broadening case folding.  The cost is that a change of
        ATTACHMENT carries one multiset in two groupings and folds — the same
        shape as the role inversion (#5131), which needs syntax.
        """
        assert v2.fold_allowed("we ship and test or we wait",
                               "we ship or test and we wait")

    def test_a_one_sided_extra_operator_in_a_shared_slot_is_a_known_limit(
            self):
        """Documented residual, pinned so it cannot go silent (#5325).

        A slot with a SHARED member and a member on ONE side only is read as
        the documented broadening case — the rule that keeps the comma-list
        coordination folding.  The cost is that a genuinely added operator
        clause ("but we wait") is read as an added detail.  Closing it needs
        syntax, and the shared-member rule cannot be tightened without
        refusing "we wait for the build and the tests" ⇄ "… for the build, the
        tests".
        """
        assert v2.fold_allowed("we ship and test",
                               "we ship and test but we wait")

    def test_a_within_relation_synonym_swap_is_a_known_limit(self):
        """Documented residual, pinned so it cannot go silent (#5325).

        The clause-relation slot is deliberately COARSE: splitting it into
        relation sub-families would make `and` against `but` a cross-slot
        difference and fold it — reopening the class this table exists to
        close.  The cost is that two members that happen to be near-synonyms
        are refused.  A wrong keep is noise; a wrong drop is memory loss.
        """
        for member, mate in (("but", "yet"), ("because", "as")):
            assert not v2.fold_allowed(f"we tried {member} failed",
                                       f"we tried {mate} failed")

    def test_an_instrumental_for_as_rewording_is_a_known_limit(self):
        """Documented residual, pinned so it cannot go silent (#5325).

        `for` is the one slot member whose NON-operator use is common: as a
        causal conjunction it rivals `and`, and as a preposition it does not.
        Reading it as a slot member therefore refuses the instrumental
        `for`/`as` rewording, and the refusal is KEPT deliberately — the
        boundary's own asymmetry is that a wrong keep is noise while a wrong
        drop is memory loss, so pruning `for` out would reopen the class this
        table exists to close.
        """
        assert not v2.fold_allowed("we use the tool for a hammer",
                                   "we use the tool as a hammer")

    # ---- #5325: the residuals above are not closable by a token-list edit ----
    #
    # Each residual in the ⚠️ block on `_CONNECTIVE_SLOTS` has a fix that LOOKS
    # mechanical from the multisets, and each fix below was tried against this
    # module (by monkeypatch) before being recorded.  THREE of the four tests are
    # TRIPWIRES, each verified to redden under the fix it forbids: the union read
    # (test 1), `yet`==`but` (test 3) and `as`==`because` (test 4).  The second is
    # the exception and says so — the per-slot ORDER read does not redden it,
    # because ORDER genuinely closes the pinned exemplar and only the class stays
    # open; a test that cannot fail on the fix it forbids is not a tripwire, so
    # it is labelled a record instead.  None of them is named
    # `*_is_a_known_limit`: they pin a must-keep, not a folded residual, which is
    # the half `TestResidualPinsHaveLiveTrackers` says is out of its scope.

    def test_a_cross_slot_read_would_refuse_a_pinned_paraphrase(self):
        """Residual 1 is NOT closable by comparing slots TOGETHER (#5325).

        The `and`/`then` swap reads as though a union across all four slots
        would catch it: `and` fills the clause-relation slot on one side, `then`
        fills the branch/sequence slot on the other, and neither side fills the
        other's.  A union cannot be read that way, because the phase-D
        restatement below is a pinned must-fold and its two sides fill DISJOINT
        slots too (`to` against `and`).  A cross-slot swap and a cross-slot
        rewording are the same shape at this level of description, so the union
        read has no way to prefer one over the other.
        """
        prior = "We should ship the web server first to unblock the mobile team."
        candidate = ("We should ship the web server first and unblock the "
                     "mobile team now.")
        assert v2.fold_allowed(prior, candidate)
        union_a = frozenset().union(*v2._connective_slots(prior))
        union_b = frozenset().union(*v2._connective_slots(candidate))
        assert union_a == frozenset({"to"}), union_a
        assert union_b == frozenset({"and"}), union_b
        assert union_a.isdisjoint(union_b)  # exactly the swap shape
        # The residual the union read would have closed, for the contrast.
        assert frozenset().union(
            *v2._connective_slots("we ship and test")) == frozenset({"and"})
        assert frozenset().union(
            *v2._connective_slots("we ship then test")) == frozenset({"then"})
        assert v2.fold_allowed("we ship and test", "we ship then test")

    def test_an_ordered_slot_read_closes_the_exemplar_not_the_class(self):
        """Residual 2 is NOT closable by ordering each slot's members (#5325).

        RECORD, not a tripwire: this test passes under the sequence read too, and
        that is the finding.  Comparing a slot as a SEQUENCE instead of a set
        does refuse the pinned `we ship and test or we wait` exemplar — its two
        members appear in opposite order.  But ordering is a proxy for
        ATTACHMENT, and it stops one token short: the pair below keeps
        `[and, or]` in that order, carries the same content tokens, and moves
        only the grouping, so a sequence read folds it exactly as the set read
        does.  Closing the class needs the parse, which is why the exemplar's pin
        stays.
        """
        def clause_relation_seq(text: str) -> list[str]:
            flat = v2._canonicalise_coordinations(v2._norm(text))
            return [t for t in flat.split() if t in v2._CONNECTIVE_SLOTS[0]]

        exemplar_a = "we ship and test or we wait"
        exemplar_b = "we ship or test and we wait"
        # Ordering WOULD separate these two — that is the fix that looks right.
        assert clause_relation_seq(exemplar_a) == ["and", "or"]
        assert clause_relation_seq(exemplar_b) == ["or", "and"]
        assert (frozenset().union(*v2._connective_slots(exemplar_a))
                == frozenset().union(*v2._connective_slots(exemplar_b)))
        # …and here is a member of the same class that ordering cannot see:
        # (we ship) AND (we test or wait)  against  (we ship AND test) OR (we wait)
        reattached_a = "we ship and we test or wait"
        reattached_b = "we ship and test or we wait"
        assert clause_relation_seq(reattached_a) == ["and", "or"]
        assert clause_relation_seq(reattached_b) == ["and", "or"]
        assert v2.fold_allowed(reattached_a, reattached_b)

    def test_a_synonym_equivalence_for_yet_would_fold_opposite_meanings(self):
        """The `but`/`yet` over-block is the PRICE of a refusal, not a defect.

        The over-block is real — "we tried but failed" against "we tried yet
        failed" refuses two near-synonyms — and declaring the two slot members
        equivalent does close it.  It also folds the pair below, which has the
        same slot shape and the OPPOSITE meaning: `have yet to ship` is NOT YET
        SHIPPED, `have but to ship` is ONLY NEED TO SHIP.  The slot read is the
        only thing separating them (one side owns `yet`, the other `but`, in
        that slot and nowhere else), so the over-block is what keeps them
        apart.  A wrong keep is noise; this fold would be memory loss.
        """
        prior = "we have yet to ship the build"
        candidate = "we have but to ship the build"
        assert v2._connective_slots(prior)[0] == frozenset({"yet"})
        assert v2._connective_slots(candidate)[0] == frozenset({"but"})
        # …and the clause-relation slot is the ONLY slot that differs (`to` is
        # in the transfer slot on BOTH sides), so an equivalence inside that
        # slot is the whole of the change and leaves nothing to catch it.
        assert v2._connective_slots(prior)[1:] \
            == v2._connective_slots(candidate)[1:]
        assert v2.distinguishing_difference(prior, candidate) \
            == "substituted_content"
        assert not v2.fold_allowed(prior, candidate)

    def test_a_synonym_equivalence_for_as_would_pick_one_reading(self):
        """The `because`/`as` over-block is the PRICE of an ambiguity (#5325).

        `as` carries its ambiguity INSIDE the clause-relation family: "we halted
        as the tests failed" may mean WHILE (concurrent) as readily as BECAUSE,
        and both are clause relations, so no slot-level signal separates the
        reading an equivalence would pick (BECAUSE) from the one that changes
        the claim (WHILE).  Structurally `as` also fills the comparison slot,
        which is the same polysemy one slot further on.  `yet` (see the sibling
        test) fails for the other reason — its idiom has an opposite meaning —
        so NEITHER member of a within-relation pair can be merged: keeping the
        clause-relation slot coarse is what keeps both refusals correct.
        """
        prior = "we halted as the tests failed"
        candidate = "we halted because the tests failed"
        assert v2._connective_slots(prior)[0] == frozenset({"as"})
        assert v2._connective_slots(prior)[2] == frozenset({"as"})
        assert v2._connective_slots(candidate)[0] == frozenset({"because"})
        assert v2._connective_slots(candidate)[2] == frozenset()
        assert not v2.fold_allowed(prior, candidate)

    def test_the_connective_slots_are_pinned_against_the_sibling_tables(self):
        """One token's role is declared in three sets; the overlaps are pinned.

        `and` is a frame word AND a clause-relation operator, and `nor` is also
        a negator — three answers to three different questions (syntactically
        inert? load-bearing relation operator? negation marker?) which the
        module keeps separate on purpose.  Unpinned, an edit to either sibling
        set silently changes what the boundary can see; `yet` is the worked
        example, in no sibling list at all.
        """
        assert {
            "and", "or", "but", "so", "as", "for", "then", "else",
            "than", "to", "from"} == v2._FRAME_STOPWORDS & v2._CONNECTIVE_MEMBERS
        assert {"nor"} == v2._NEGATION_MARKERS & v2._CONNECTIVE_MEMBERS
        # The condition vocabulary is empty against the slots today; pinned so
        # a next lane adding a temporal/causal word to one and not the other is
        # not silent (`when`/`while`/`once` are condition markers, `since` is
        # neither, and `before`/`after` are ordinary content tokens).
        assert frozenset() == v2._CONDITION_MARKERS & v2._CONNECTIVE_MEMBERS
        assert "yet" not in v2._FRAME_STOPWORDS
        assert "yet" not in v2._NEGATION_MARKERS

    def test_the_slot_partition_is_pinned_literally(self):
        """Which member sits in WHICH slot is pinned, not just the union.

        A behavioural test alone cannot pin the partition, and the per-member
        test below cannot either: it reads the same module constant the code
        reads, so a mis-assignment is invisible to it.  Only a literal pin makes
        the partition checkable.  `as` is the deliberate dual member.
        """
        assert tuple(tuple(sorted(slot))
                     for slot in v2._CONNECTIVE_SLOTS) == (
            ("although", "and", "as", "because", "but", "for", "nor",
             "or", "so", "though", "whereas", "yet"),
            ("else", "then"),
            ("as", "than"),
            ("from", "to"))
        # The union is what the member lookup reads, so a member added to it
        # but to NO slot would be invisible to `_connective_swap` and to the
        # table pin above.
        assert frozenset().union(*v2._CONNECTIVE_SLOTS) == \
            v2._CONNECTIVE_MEMBERS
        assert [i for i, slot in enumerate(v2._CONNECTIVE_SLOTS)
                if "as" in slot] == [0, 2]
        assert v2._COORDINATION_PHRASES == (("as well as", "and"),)

    @pytest.mark.parametrize("slot", v2._CONNECTIVE_SLOTS,
                             ids=lambda s: "+".join(sorted(s)))
    def test_every_slot_member_is_exercised_against_a_slot_mate(self, slot):
        """Class coverage, not exemplars: every member of every slot, spelled
        the way the table spells it, and ATTRIBUTED to the slot predicate.

        The mate is a FRAME-word member of the same slot wherever one OTHER
        than the member exists, so a frame member's pair has no content token on
        either side that the other lacks and no other dimension can refuse it —
        only the slot read can.  The slot read is asserted directly as well as
        through the label, because `nor` is also a negator and refuses the pair
        on that ground whatever the slot read says.  The label is asserted
        POSITIVELY: `unreadable` is the fail-closed sentinel, and an assertion
        that merely admits "some identity dimension" passes when the comparison
        crashes instead of detecting the swap.
        """
        frame = sorted(slot & v2._FRAME_STOPWORDS)
        for member in sorted(slot):
            mates = [f for f in frame if f != member] or sorted(
                slot - {member})
            assert mates, (member, slot)
            mate = mates[0]
            a, b = f"we ship {member} test", f"we ship {mate} test"
            assert v2._connective_swap(a, b), (member, mate)
            label = v2.distinguishing_difference(a, b)
            assert label in {"substituted_content", "negation"}, \
                (member, mate, label)
            assert not v2.fold_allowed(a, b)

    def test_a_sentence_initial_name_is_a_known_limit(self):
        """Documented residual, pinned with the uncapitalised name (#7524).

        A name is caught by its capital, and a sentence-initial capital is
        positional: treating it as name-shaped would refuse `Workout at the gym
        at six pm` / `gym at 6pm`, whose first token is capitalised for the same
        reason.
        """
        assert v2.fold_allowed("the plan was approved", "Alice approved the plan")

    def test_a_lowercase_name_on_one_side_is_a_known_limit(self):
        """Documented residual, pinned so it cannot go silent (#7524).

        A name is caught by its capital letter (see the NEVER_ACROSS rows), and
        a name the caller wrote in lower case looks exactly like a detail
        token.  Reading it as an entity needs NER: no shape rule can separate
        "alice" in "the deploy failed for alice" from "office" in "the team
        meets in main office", and the second is the broadening case that must
        keep folding.
        """
        assert v2.fold_allowed("the deploy failed for alice",
                               "the deploy failed")
        assert v2.fold_allowed("the team meets weekly in main office",
                               "the team meets weekly")

    def test_a_one_sided_state_word_is_a_rival_claim(self):
        """The one-sided state drop is refused — the limit is CLOSED (#5134).

        This replaces `test_a_one_sided_antonym_is_a_known_limit`, which
        pinned the fold.  A state word on one side used to read as the
        documented broadening case, so `the flag is off` folded into `the
        flag` and the in-capture seam then `DETACH DELETE`d the rival.  A
        polarity pass over the PAIR now refuses it: the state term is the
        whole distinguishing content of a copula predicate, so dropping it
        substitutes the claim instead of broadening it.  Both decisions are
        asserted, because the boundary guards fold AND supersede from one
        identity set — a fold that emptied the state out as a value update
        would destroy the same claim.  The final row pins the
        DISTINGUISHING-member read: a state that the two sides SHARE must not
        mask a one-sided extra beside it.
        """
        for prior, candidate in (
                ("the flag is off", "the flag"),
                ("the flag is on", "the flag"),
                ("the feature is disabled", "the feature"),
                ("the feature is enabled", "the feature"),
                ("the gate is open", "the gate"),
                ("the gate is closed", "the gate"),
                ("the account is locked", "the account"),
                ("the service is available", "the service"),
                # `am` is a `_CLOCK_UNITS` member, so the content skeleton
                # drops it and the copula has to be declared in `_COPULAS`;
                # without that this pair folded.
                ("i am offline", "i am"),
                # A one-sided state beside a SHARED state: the gate's `off`
                # also appears on the flag, so subtracting every polarity
                # member from one side would fail the equality and miss it.
                ("the flag is off and the gate is on",
                 "the flag is off and the gate is off")):
            assert v2.distinguishing_difference(prior, candidate) \
                == "substituted_content", (prior, candidate)
            assert not v2.fold_allowed(prior, candidate), (prior, candidate)
            assert not v2.supersede_allowed(prior, candidate), (prior, candidate)
            # The drop reads the same pair either way round.
            assert not v2.fold_allowed(candidate, prior), (candidate, prior)
        # EVERY declared member must act as a one-sided drop, not only the
        # rows above: a member that is also a frame/date stopword would be
        # silently inert in the content skeleton, and the literal pin alone
        # would not catch it.
        for member in sorted(v2._POLARITY_MEMBERS):
            assert not v2.fold_allowed(f"the thing is {member}", "the thing"), \
                member
        # The copulas the predicate read consults are a declared set too: a
        # member dropped from it silently reopens the fold for that spelling.
        # The set is pinned LITERALLY and the loop iterates a LITERAL sequence
        # — iterating `v2._COPULAS` would simply skip a removed member, which
        # is the vacuity this replaced.  `substituted_content` (not merely a
        # refusal) is asserted so an accidental refusal through another
        # dimension cannot mask a broken copula path.
        assert frozenset({
            "am", "is", "are", "was", "were", "be", "been", "being"}) \
            == v2._COPULAS
        for copula in ("am", "is", "are", "was", "were", "be", "been",
                       "being"):
            assert v2.distinguishing_difference(
                f"the thing {copula} off", "the thing") \
                == "substituted_content", copula

    def test_a_one_sided_detail_is_still_the_documented_broadening(self):
        """The one-sided allowance is load-bearing and must keep folding.

        The state pass must not tighten the general rule: a one-sided token
        that does NOT complete a copula predicate is still a detail added to
        the prior, which the boundary deliberately allows.  The `#4652`
        marker-free paraphrase itself is pinned by
        `test_a_one_sided_detail_is_still_a_broadening` and by
        `test_the_legitimate_folds_still_fold`; this test pins the
        PREPOSITIONAL `on` boundary the state pass could plausibly break — an
        `on` whose object is a token the content skeleton drops (`on friday`)
        or keeps (`on quality`), which looks exactly like a one-sided state
        word until the PAIR is read.
        """
        for detail, bare in (
                ("we ship on friday", "we ship friday"),
                ("the focus is on quality", "the focus is quality"),
                # A copula + prepositional `on` whose OBJECT is a date token.
                # The content skeleton drops the date, so the pair looks like a
                # state drop unless the predicate read keeps the date as a
                # blocker (`_TAIL_IGNORABLE`).  `today`/`yesterday` are the
                # load-bearing case: they are ALSO frame stopwords, so only the
                # subtraction keeps them blocking.
                ("the release is on friday", "the release is friday"),
                ("the release is on today", "the release is today"),
                ("the demo is on tomorrow", "the demo is tomorrow"),
                ("timeout is on macOS", "timeout is macOS"),
                # A shared trailing state must not license refusing a dropped
                # PREPOSITIONAL `on`: the qualifying copula here belongs to
                # the trailing clause both sides carry, not to the dropped
                # token.  Pinned because the pre-`targets` read refused it.
                ("we ship on friday and the flag is off",
                 "we ship friday and the flag is off")):
            assert v2.distinguishing_difference(detail, bare) is None, \
                (detail, bare)
            assert v2.fold_allowed(detail, bare), (detail, bare)

    def test_the_polarity_vocabulary_is_pinned_literally(self):
        """The declared state vocabulary is pinned, not just exercised.

        A behavioural test alone cannot pin the vocabulary: a member dropped
        from the set changes recall silently, and a member the table does not
        contain is exactly the residual class.  The pair structure is a flat
        set by design (a DROP has no second side to match a slot against), so
        the set is what is pinned.  `on` is the member with a common NON-state
        use, and it was SUBTRACTED from `_CONTENT_STOPWORDS`: it IS a frame
        stopword by its preposition use, and the STATE use is why it is carved
        out to content (so the state pair is not lopsided).  Both facts are
        pinned here so an edit to either side is not silent.
        """
        assert frozenset({
            "on", "off", "enabled", "disabled", "open", "closed",
            "active", "inactive", "available", "unavailable",
            "locked", "unlocked", "muted", "unmuted", "online",
            "offline", "valid", "invalid", "present", "absent"
        }) == v2._POLARITY_MEMBERS
        # `on` names a STATE, so it is content (the recorded decision the
        # symmetric `on`/`off` row above rests on); `off` was never a frame
        # word.  Either moving silently would make a state pair lopsided.
        assert "on" not in v2._CONTENT_STOPWORDS
        assert "off" not in v2._FRAME_STOPWORDS
        # The vocabulary and the content skeleton are COUPLED: the predicate
        # reads members out of `_content_tokens`, which drops every
        # `_CONTENT_STOPWORDS`/`_DATE_WORDS` token.  A member added to the
        # vocabulary that is ALSO a stopword or a date word would be silently
        # dead — the literal pin would force a set edit, but nothing would
        # exercise it.  `in` is the live trap (a natural state word and a
        # frame stopword), so the invariant is asserted generally, not only
        # for `on`.
        assert not (v2._POLARITY_MEMBERS & v2._CONTENT_STOPWORDS)
        assert not (v2._POLARITY_MEMBERS & v2._DATE_WORDS)
        # The ignorable tail set is where the `on`-preposition distinction
        # lives.  Only the date words that are ALSO frame stopwords are
        # load-bearing there (`today`/`yesterday`): as frame they would be
        # ignored in the tail, so `the release is on today` would read as the
        # state `on` with an empty complement and a legitimate fold would be
        # refused.  A non-frame date (`friday`) blocks the tail on its own, so
        # pinning `friday` would be vacuous — it is pinned as such instead.
        assert "today" not in v2._TAIL_IGNORABLE
        assert "yesterday" not in v2._TAIL_IGNORABLE
        assert "friday" in v2._DATE_WORDS
        assert "friday" not in v2._CONTENT_STOPWORDS
        assert "the" in v2._TAIL_IGNORABLE

    def test_a_state_word_outside_the_polarity_table_is_a_known_limit(self):
        """Documented residual, pinned so it cannot go silent (#7524).

        The vocabulary is finite, so a state word it does not name reaches no
        dimension and the pair is the one-sided broadening case again.  `shut`
        and `down` are the worked examples: both are state words and neither is
        in the vocabulary.  The asymmetry is the point — `closed`/`open` ARE
        named, so `the door is closed` is refused while `the door is shut` is
        not, and adding every English adjective is a lexicon problem rather
        than a boundary rule.  The contrast is asserted beside the pin, so this
        records the boundary and not a predicate that never fires.
        """
        assert not v2.fold_allowed("the door is closed", "the door")
        assert v2.fold_allowed("the door is shut", "the door")
        assert v2.fold_allowed("the server is down", "the server")

    def test_a_non_be_state_predicate_is_a_known_limit(self):
        """Documented residual, pinned so it cannot go silent (#7524).

        The predicate read names the be-copulas.  A non-be linking verb
        (`seems`, `remains`) is a content token, so the two sides stop being
        one claim minus a state and the pair folds.  This is the same
        open-class residual the vocabulary pin above records: folding is the
        FAIL-OPEN direction (one capture order can still drop the state-bearing
        claim), not a wrong keep.  The be-copula contrast is asserted so the
        pin cannot go vacuous.
        """
        assert not v2.fold_allowed("the flag is off", "the flag")
        assert v2.fold_allowed("the flag seems off", "the flag")
        assert v2.fold_allowed("the flag remains off", "the flag")

    def test_a_predicate_with_a_second_content_token_is_a_known_limit(self):
        """Documented residual, pinned so it cannot go silent (#7524).

        The pass reads the state term as the ENTIRE predicate complement of a
        copula.  A second content token in that complement — a passive/particle
        form (`was turned off`), an adverb beside it (`currently off`), or a
        following modifier (`off by default`, `off again`) — makes the state
        no longer the WHOLE of what is dropped, so the pair folds.

        This is the SAME condition that keeps the prepositional `on` folding
        (its object is a second content token), so the cost is deliberate: the
        refusal would otherwise have to fire on any one-sided member, which is
        the over-block the copula condition exists to avoid.  Closing it needs
        syntax.  Both directions are asserted — the bare state drop is still
        refused — so this pin cannot go vacuous by a rule that stops firing.
        """
        assert not v2.fold_allowed("the flag is off", "the flag")
        for a, b in (
                ("the switch was turned off", "the switch"),
                ("the flag is currently off", "the flag"),
                ("the flag is off by default", "the flag"),
                ("the flag is off again", "the flag")):
            assert v2.fold_allowed(a, b), (a, b)

    def test_a_state_drop_beside_another_subject_is_a_known_limit(self):
        """Documented residual, pinned so it cannot go silent (#7524).

        A claim holding a SECOND subject is not the one-sided case in either
        direction: the removed text is a whole clause rather than one state, so
        `content_a - polarity` is not the other side's skeleton.  The boundary's
        one-sided allowance therefore reads it as broadening.  Closing it needs
        to know which clause was dropped, which is syntax.
        """
        for a, b in (
                ("the flag is off and the gate is closed", "the flag is off"),
                # ... and the mirror: the FIRST state is the one dropped here.
                ("the flag is off and the gate is closed",
                 "the gate is closed")):
            assert v2.fold_allowed(a, b), (a, b)
        # The bare one-state drop is refused beside it, so the pin records the
        # boundary rather than a predicate that never fires.
        assert not v2.fold_allowed("the flag is off", "the flag")

    def test_an_inverted_or_fused_state_predicate_is_a_known_limit(self):
        """Documented residual, pinned so it cannot go silent (#7524).

        `_state_predicate` reads a copula and then its complement, in order,
        so two spellings put the state outside that read and the pair folds
        again:

        * a FRONTED copula — `is the flag off` carries the subject between the
          copula and the state, so the complement is not the state alone.
        * a state member FUSED to a separator — `on\u0338off` is one token, and
          `_deaccent` collapses the mark, so no member is read.  That is the
          same fused-token route PR #5320 (which closed #5139) uses for the
          load-bearing connective's own members; here it is not closed because
          `_content_tokens` is a set and splits nothing, so closing it would
          change what the skeleton IS for every dimension, not just this one.

        Both are FAIL-OPEN residuals — the pair folds, so one capture order can
        still drop the state-bearing claim.  Each pin asserts the declarative
        drop is still refused beside it, so the pin records a precise boundary
        rather than a predicate that never fires.
        """
        assert not v2.fold_allowed("the flag is off", "the flag")
        assert v2.fold_allowed("is the flag off", "the flag")
        assert v2.fold_allowed("the flag is on\u0338off", "the flag")

    def test_a_state_drop_in_a_compound_clause_is_a_known_limit(self):
        """Documented residual, pinned so it cannot go silent (#7524).

        `_state_predicate` reads a copula's complement to the END of the token
        sequence, so content in a FOLLOWING clause disqualifies an otherwise
        bare one-sided state:

            "the flag is off and the deploy failed"
              vs "the flag and the deploy failed"       -> the state is dropped

        The mirror puts the state in the final clause and IS refused, so the
        guard is clause-ORDER dependent today.  Closing it means bounding the
        complement at a clause boundary — which the pair-read connective-SLOT
        machinery PR #5320 added for #5139 does NOT do (that pass reads slot
        occupancy and never touches `_state_predicate`), so it would have to be
        extended rather than reused.  The residual itself is a SYNTAX one, so
        it stays on #7524; #5325 owns the connective-SLOT swaps, a different
        shape (its own body enumerates them, and this clause-boundary read is
        not among them).  The refused mirror is asserted beside the pin, so the
        pin cannot go vacuous.
        """
        assert not v2.fold_allowed("the build passed and the flag is off",
                                   "the build passed and the flag")
        for a, b in (
                ("the flag is off and the deploy failed",
                 "the flag and the deploy failed"),
                ("the flag is off because the deploy failed",
                 "the flag because the deploy failed")):
            assert v2.fold_allowed(a, b), (a, b)

    def test_an_attributive_state_member_is_a_known_limit(self):
        """Documented residual, pinned so it cannot go silent (#7524).

        `_state_predicate` reads a copula's predicate complement, so a state
        member in ATTRIBUTIVE (pre-nominal) position is never visited and the
        pair folds:

            "the invalid token was rejected" vs "the token was rejected"
              -> fold_allowed True, and rephrase_hit ('c1', 0.8) is above
                 NOOP_MIN_OVERLAP, so the in-capture seam would delete the
                 rival.

        Telling an attributive adjective ("the invalid token") from a
        preposition with a nominal object ("the focus is on quality") is a
        part-of-speech decision: a rule that fired on "member followed by a
        content token" would refuse the pinned prepositional `on` fold.  It is
        the same POS/syntax root as #5139 and is recorded on #7524, not closed
        here.  The refused copula form is asserted beside it, so the pin
        cannot go vacuous.
        """
        assert not v2.fold_allowed("the token is invalid", "the token")
        for a, b in (
                ("the invalid token was rejected", "the token was rejected"),
                ("the off switch is broken", "the switch is broken"),
                ("the offline node was drained", "the node was drained")):
            assert v2.fold_allowed(a, b), (a, b)

    def test_a_contracted_copula_is_a_known_limit(self):
        """Documented residual, pinned so it cannot go silent (#7524).

        `_apostrophe_free` turns "flag's" into "flags", so a contracted
        be-copula is no `_COPULAS` member and `_state_predicate` sees no
        copula:

            "the flag's off" vs "the flag's"
              -> fold_allowed True, and rephrase_hit ('c1', 0.667) is above
                 NOOP_MIN_OVERLAP, so the seam would delete the rival.

        Unlike `am` — a plain missing set member, closed here — the clitic is
        ambiguous with the possessive ("bob's colour"), so telling the two
        apart is a part-of-speech decision: the same POS root as #5139, recorded
        on #7524.  The uncontracted form is asserted beside it, so the
        pin cannot go vacuous.
        """
        assert not v2.fold_allowed("the flag is off", "the flag")
        for a, b in (("the flag's off", "the flag's"),
                     ("it's offline", "it's")):
            assert v2.fold_allowed(a, b), (a, b)

    def test_a_multi_member_polarity_permutation_is_a_known_limit(self):
        """Documented residual, pinned so it cannot go silent (#7524).

        The skeleton is a SET, so a pair differing only by the ATTACHMENT of
        two polarity members compares equal and no dimension sees a
        difference:

            "the flag is on and the gate is off"
              vs "the flag is off and the gate is on"      -> folds

        On main this folds too — it is the set-level / attachment blind spot
        of the whole boundary, recorded on #7524 with the clause and
        attributive shapes, and closing it needs the same syntax the fold
        predicate lacks.  The one-sided form beside a SHARED member IS refused
        (the `gate` row of `test_a_one_sided_state_word_is_a_rival_claim`), so
        this pin records a boundary and not a predicate that never fires.

        The role-inversion rule (#5131) does not reach it either, and that is
        the recorded exclusion: the two members' exchange STRADDLES the
        coordination `and`, and a coordination's members commute, so
        `_coordination_between` reads the exchange as the coordination
        reordering itself rather than as a re-assignment of slots.
        """
        assert v2.fold_allowed("the flag is on and the gate is off",
                               "the flag is off and the gate is on")
        assert not v2.fold_allowed("the flag is off and the gate is on",
                                   "the flag is off and the gate is off")

    def test_a_role_inversion_is_a_rival_claim(self):
        """The role inversion is refused — the limit is CLOSED (#5131).

        This replaces `test_a_role_inversion_is_a_known_limit`, which pinned
        the fold.  A marker-free pair whose two noun phrases are inverted
        carries ONE content multiset and TWO meanings, and the set comparison
        saw only the multiset, so the pair folded and the in-capture seam then
        `DETACH DELETE`d the second claim.  The boundary now reads the PAIR: an
        unchanged FRAME multiset plus a two-block EXCHANGE around a shared
        middle (a content predicate, a frame relator, or both) is a
        re-assignment of slots, not a rewording.

        The last assertion is the anti-regression the obvious fix breaks:
        refusing every pair whose content ORDER differs refuses #4652's
        legitimate reorder, whose frame CHANGES as its arguments move.
        """
        for prior, rival in (
                ("the cat chased the dog", "the dog chased the cat"),
                ("alice reports to bob", "bob reports to alice"),
                # The middle can be a frame RELATOR and no content token at
                # all: `in`/`of` are frame, so the raw gap between the blocks
                # is what marks the exchange.
                ("the key is in the lock", "the lock is in the key"),
                ("the owner of the house", "the house of the owner"),
                # Both blocks begin with the same token, so a MAXIMAL common
                # prefix would eat one block's leading `server` and hide the
                # exchange; the head/tail search keeps it visible.
                ("the server pings the server pool",
                 "the server pool pings the server"),
                # A fixed tail (`a gift`) must not absorb either argument.
                ("alice gave bob a gift", "bob gave alice a gift"),
                # An adjective inside a noun phrase decides nothing by itself:
                # this is still a genuine inversion (who met whom), and it is
                # refused — while `the red car hit the truck` / `the car hit the
                # red truck`, the same "adjective inside an NP" shape, folds
                # because its decomposition closes the gap on one side.
                ("the tall woman met the man", "the man met the tall woman")):
            assert v2.distinguishing_difference(prior, rival) \
                == "substituted_content", (prior, rival)
            assert not v2.fold_allowed(prior, rival), (prior, rival)
            # A rival may be neither folded NOR superseded: an UPDATE would
            # overwrite one of the two meanings with the other.
            assert not v2.supersede_allowed(prior, rival), (prior, rival)
        # ... and the reorder the obvious fix WOULD have refused must fold:
        # the same multiset in a different order, with a frame that changed as
        # the arguments moved (#4652).
        assert v2.fold_allowed(
            "backpressure control is missing from the ingest queue",
            "the ingest queue is missing backpressure control")

    def test_a_copula_identity_pair_is_refused_not_folded(self):
        """The FAIL-CLOSED cost of reading the relator structurally.

        A copula is a relator, so `the owner is the manager` against `the
        manager is the owner` is read as an exchange and refused — even though
        identity is symmetric and the two really do assert the same thing.
        The direction is fail-closed: both claims are kept, at the cost of one
        dedup.  Telling an identity copula from a DIRECTIONAL preposition
        (`the key is in the lock` against `the lock is in the key`, a genuine
        inversion) would need a semantic list of relators, which the guard
        deliberately does not keep; refusing both is the safe side.
        """
        assert v2.distinguishing_difference(
            "the owner is the manager",
            "the manager is the owner") == "substituted_content"
        assert not v2.fold_allowed("the owner is the manager",
                                   "the manager is the owner")
        assert not v2.supersede_allowed("the owner is the manager",
                                        "the manager is the owner")

    def test_a_role_verdict_is_independent_of_capture_order(self):
        """The verdict must not depend on which claim was captured first.

        The in-capture seam calls ``fold_allowed(prior, candidate)`` with the
        EARLIER capture as the prior, so an order-dependent verdict would
        `DETACH DELETE` a rival in one capture order and keep it in the other.
        The boundary is read from the PAIR and must be symmetric; every pair
        here is checked in BOTH directions.  Two order-dependences are pinned:
        the relator check reading each claim's own span (a one-sided read
        folded ``the build failed silently`` but refused ``silently the build
        failed``), and the coordination read on the FIRST accepted
        decomposition of a pair that admits several.
        """
        for a, b in (
                ("the cat chased the dog", "the dog chased the cat"),
                ("the key is in the lock", "the lock is in the key"),
                ("the server pings the server pool",
                 "the server pool pings the server"),
                ("alice reports to bob", "bob reports to alice"),
                ("the build failed silently", "silently the build failed"),
                ("alice quickly shipped the order",
                 "alice shipped the order quickly"),
                ("we ship the server, the client",
                 "we ship the client, the server"),
                ("the cat the dog chased", "the dog the cat chased"),
                ("the cat and the dog chased the book",
                 "and the book the dog chased the cat"),
                ("cat and dog cat to dog", "dog to cat dog and cat"),
                ("backpressure control is missing from the ingest queue",
                 "the ingest queue is missing backpressure control"),
                ("the cat and the dog", "the dog and the cat"),
                # The reordered-phrase class, in both its shapes: fronted and
                # in situ.  Pinned for order-independence here as well as in
                # `test_the_fail_closed_residuals_keep_both_claims`, because the
                # seam reads the pair in capture order and a one-sided read of
                # either span is what this call-out exists to catch.
                ("in staging the alpha engine processed the delta record",
                 "the alpha engine processed the delta record in staging"),
                ("from the depot the alpha engine processed the delta record",
                 "the alpha engine processed the delta record from the depot"),
                ("we shipped the crate from the depot to the store",
                 "we shipped the crate to the store from the depot")):
            assert (v2.distinguishing_difference(a, b)
                    == v2.distinguishing_difference(b, a)), (a, b)
            assert v2.fold_allowed(a, b) == v2.fold_allowed(b, a), (a, b)

    def test_the_fail_closed_residuals_keep_both_claims(self):
        """The reorderings the guard refuses: what they have in common.

        A shape the token stream cannot tell from a genuine inversion is
        REFUSED, so both claims are kept.  That is the SAFE direction — a
        duplicate costs less than a deleted rival — and each pair is pinned so
        the over-refusal is a recorded boundary, not an accident.  They do NOT
        all have the same status: the comma-list reorder and the reordered
        phrase/adjunct do not differ (an over-refusal, i.e. a lost dedup),
        while the reduced relative DOES differ and must not fold.  A comma-list
        reorder is separated only by the second block's determiner, which is
        the same raw shape a reduced relative has once the comma is gone:
        ``the cat the dog chased`` against ``the dog the cat chased``.
        """
        for a, b in (
                ("we ship the server, the client",
                 "we ship the client, the server"),
                ("the cat the dog chased", "the dog the cat chased"),
                # A reorder that leaves a token strictly between the two
                # content blocks in EACH claim is refused — FAIL-CLOSED, both
                # claims kept, pinned so the class is a recorded boundary
                # rather than a surprise.  The condition is the PAIR's own gap,
                # not the moved phrase: the same shape folds when the gap
                # closes on either side (pinned in
                # `test_a_role_reading_that_is_not_an_exchange_stays_foldable`).
                ("in staging the alpha engine processed the delta record",
                 "the alpha engine processed the delta record in staging"),
                ("the deploy succeeded as the build completed",
                 "as the build completed the deploy succeeded"),
                # The decisive contrast for the adjacency condition: this pair
                # carries the SAME moved phrase and the SAME frame head as
                # `from the depot we shipped the crate` (pinned as FOLDING in
                # `test_a_role_reading_that_is_not_an_exchange_stays_foldable`)
                # and is refused only because the following block's determiner
                # supplies the gap here and not there.
                ("from the depot the alpha engine processed the delta record",
                 "the alpha engine processed the delta record from the depot"),
                ("we shipped the crate from the depot to the store",
                 "we shipped the crate to the store from the depot")):
            assert v2.distinguishing_difference(a, b) == "substituted_content", \
                (a, b)
            assert not v2.fold_allowed(a, b), (a, b)
            assert not v2.supersede_allowed(a, b), (a, b)

    def test_a_role_reading_that_is_not_an_exchange_stays_foldable(self):
        """The reorderings the exchange rule deliberately does NOT reach.

        Closing the inversion must not refuse the legitimate reorderings that
        wear the same content multiset.  Each is pinned so the exclusion is a
        recorded boundary and not a predicate that refuses every reorder:

        * a COORDINATION's two members trading places (`the cat and the dog` /
          `the dog and the cat`) IS read as an exchange, and
          `_coordination_between` folds it — a coordination's members commute,
          so the trade asserts nothing.  The exemption is deliberately BROAD:
          a coordination ANYWHERE inside the straddled span folds, including
          one inside the shared middle (`the cat and the dog chased the
          book` / `the book and the dog chased the cat`) and one joining two
          CLAUSES (`we tested the build and then shipped the release` / `we
          shipped the release and then tested the build`).  Those two are
          FAIL-OPEN residuals in the DELETE direction (both pairs do differ);
          closing them needs the coordination's member spans, which a token
          walk does not recover, and they are pinned here rather than left
          silent;
        * an exchange whose two blocks are ADJACENT in the RAW stream has no
          relator between them and is not an exchange at all — a RE-FLOW (an
          adverb, an object, or a whole clause moving) keeps folding;
        * an exchange whose FRAME changed — active/passive adds the auxiliary
          and `by`, and #4652 drops `from`.
        """
        for prior, candidate in (
                ("the cat and the dog", "the dog and the cat"),
                ("the cat and the dog chased the book",
                 "the book and the dog chased the cat"),
                ("we tested the build and then shipped the release",
                 "we shipped the release and then tested the build"),
                ("the flag is on and the gate is off",
                 "the flag is off and the gate is on"),
                ("the manager approved the plan",
                 "the plan was approved by the manager"),
                ("the dog chased the cat",
                 "the cat was chased by the dog"),
                ("the build silently failed", "the build failed silently"),
                ("the build failed silently", "silently the build failed"),
                ("alice quickly shipped the order",
                 "alice shipped the order quickly"),
                # A reorder whose moved phrase leaves the two content blocks
                # ADJACENT is a RE-FLOW and keeps folding.  This is the other
                # side of the pair pinned in
                # `test_the_fail_closed_residuals_keep_both_claims`: the same
                # moved phrase is refused there and folds here, because the
                # following block supplies a gap in one pair and not the other
                # — the verdict is read from the pair's spans, not from the
                # phrase.
                ("from the depot we shipped the crate",
                 "we shipped the crate from the depot"),
                ("she drove the car to the office on tuesday",
                 "she drove the car on tuesday to the office"),
                ("the server is up and the db is down",
                 "the db is down and the server is up"),
                ("alice and bob and carol shipped",
                 "carol and bob and alice shipped"),
                # A multi-token block whose token-level decomposition leaves the
                # blocks adjacent on ONE side folds by the SAME adjacency rule as
                # the pairs above — this one DOES differ (which car hit which),
                # so the fold is a pinned FAIL-OPEN in the delete direction.  It
                # is NOT folded "because the comparison is over tokens": an
                # adjective inside a noun phrase decides nothing on its own
                # (`the tall woman met the man` / `the man met the tall woman`
                # is refused, pinned as the inversion it is).
                ("the red car hit the truck",
                 "the car hit the red truck"),
                # A conjunction joining two CLAUSES rather than two commuting
                # members is exempt too, and the exemption is deliberately
                # broad — this pair DOES differ (which clause failed), so it is
                # a pinned FAIL-OPEN in the delete direction.
                ("the build failed but the test passed",
                 "the test passed but the build failed")):
            assert v2.distinguishing_difference(prior, candidate) is None, \
                (prior, candidate)
            assert v2.fold_allowed(prior, candidate), (prior, candidate)

    def test_a_symmetric_relation_pair_is_refused_not_folded(self):
        """The FAIL-CLOSED cost beyond the copula, declared and pinned.

        The copula is the shape the exchange rule sees most often, not the
        only one: ANY relator with no structural direction makes an exchanged
        pair look like a re-assignment of slots.  A symmetric relation is the
        clearest case — `alice is married to bob` and `bob is married to alice`
        really do assert one thing, and the boundary refuses them anyway.

        This is the same safe direction as the copula residual (both claims
        kept, at the cost of a dedup), and it is pinned so that the class is a
        recorded boundary rather than an undeclared side effect of the rule.
        Telling a symmetric relator from a directional one needs semantics the
        token walk does not have, so the refusal is the whole honest answer.
        """
        for prior, candidate in (
                ("the addon pairs with the plugin",
                 "the plugin pairs with the addon"),
                ("alice is married to bob", "bob is married to alice"),
                ("the file matches the pattern",
                 "the pattern matches the file")):
            assert v2.distinguishing_difference(prior, candidate) \
                == "substituted_content", (prior, candidate)
            assert not v2.fold_allowed(prior, candidate), (prior, candidate)
            assert not v2.supersede_allowed(prior, candidate), (prior, candidate)

    def test_the_exchange_scan_is_bounded_and_refuses_when_it_gives_up(
            self):
        """The scan cannot run away, and giving up REFUSES rather than folds.

        `_block_exchange` is a nested search whose work grows with the fourth
        power of the content-token count, and it runs on the negative path too.
        The claim text is model output, so without a bound a long pair sharing
        an opening and a close made ONE comparison run for minutes — on the
        capture path, once per retrieved candidate.  The bound is what makes
        that impossible; this pins that BOTH bounds exist, that each is
        reachable on its own, and that reaching either is read as REFUSE (both
        claims kept) rather than as "no exchange" (which would let the seam
        delete the rival).

        The literal value of the ceiling is pinned, because it is a SAFETY
        bound and not a similarity threshold: a change to it silently moves
        which long claims fold, so it must be a deliberate act.

        The last three assertions are the pair that must never be caught by the
        bound: two LONG, byte-equal claims.  Above the ceiling the scan is not
        attempted at all, so without the exact-equality short circuit in
        `_role_inversion` a re-captured claim would read as a rival and be
        duplicated — i.e. the bound would break idempotency.  They are built
        from digit-free tokens so the content list is non-empty and the short
        circuit (not the value branch, and not the `not content_a` early
        return) is what the assertion actually exercises.
        """
        assert v2._BLOCK_EXCHANGE_MAX_TOKENS == 200
        assert v2._BLOCK_EXCHANGE_BUDGET == 5000
        # A pair above the LENGTH CEILING: the scan is not attempted at all.
        n = v2._BLOCK_EXCHANGE_MAX_TOKENS + 40
        seq = tuple((i, f"t{i}") for i in range(n))
        flipped = tuple((i, t) for i, (_, t) in enumerate(reversed(seq)))
        assert v2._block_exchange(seq, flipped) \
            == v2._EXCHANGE_BUDGET_EXCEEDED
        # ...and the BUDGET trips on its own, not only the ceiling: the same
        # sequence against itself is AT the ceiling and has the maximal
        # head/tail search, so only the attempt counter can stop it.
        inside = tuple((i, f"t{i}")
                       for i in range(v2._BLOCK_EXCHANGE_MAX_TOKENS))
        assert v2._block_exchange(inside, inside) \
            == v2._EXCHANGE_BUDGET_EXCEEDED
        assert v2._role_inversion_is_unscannable(
            v2._EXCHANGE_BUDGET_EXCEEDED)
        assert not v2._role_inversion_is_unscannable((0, 2, 0, 2))
        # The end-to-end path on real claim text: content-bearing (digit-free),
        # longer than the ceiling, same frame multiset, same content multiset.
        words = [_alpha_token(i) for i in range(n)]
        long_a = " ".join(words)
        long_b = " ".join(reversed(words))
        _, content_a = v2._frame_and_content(long_a)
        assert len(content_a) > v2._BLOCK_EXCHANGE_MAX_TOKENS, len(content_a)
        assert v2._role_inversion(long_a, long_a) is False
        # Every such long pair is refused, whatever the two claims say...
        assert not v2.fold_allowed(long_a, long_b)
        assert not v2.supersede_allowed(long_a, long_b)
        # ...EXCEPT the pair where nothing changed at all, which must still
        # read as the same claim rather than as a rival.
        assert v2.distinguishing_difference(long_a, long_a) is None
        assert v2.fold_allowed(long_a, long_a)
        assert v2.supersede_allowed(long_a, long_a)

    def test_the_coordination_vocabulary_is_pinned_literally(self):
        """The exemption's members are an enumeration, so pin them.

        The exemption set is deliberately NARROWER than the clause-relation
        slot: `so` is a slot member and is NOT coordinating here.  A reader
        following only `_CONNECTIVE_SLOTS` would conclude the opposite, so the
        literal set is pinned, together with the subset relation the
        import-time check enforces.
        """
        assert frozenset(
            {"and", "or", "nor", "but", "yet"}) == v2._COORDINATION_MEMBERS
        assert "so" in v2._CONNECTIVE_SLOTS[0]
        assert "so" not in v2._COORDINATION_MEMBERS
        assert v2._CONNECTIVE_SLOTS[0] >= v2._COORDINATION_MEMBERS

    def test_a_month_used_as_a_name_is_a_known_limit(self):
        """Documented residual, pinned so it cannot go silent (#7524).

        A month name is dropped from the content skeleton so that a real date
        change stays a supersedable value change; the cost is that a month
        used as a proper name reaches no dimension that could veto the
        update.  Separating the two needs a model, so it is left to one.
        """
        assert v2.distinguishing_difference(
            "june is our contact", "april is our contact") == "date"
        assert not v2.fold_allowed("june is our contact",
                                   "april is our contact")
        assert v2.supersede_allowed("june is our contact",
                                    "april is our contact")

    def test_a_value_difference_does_not_mask_an_identity_one(self):
        """A pair differing in a number AND in its predicate is a rival claim.

        The number must not license superseding the predicate.  Both dimensions
        are present; the label reports the identity one, because that is the
        one that constrains the decision, and the decisions refuse on the set.
        """
        for prior, candidate in MASKED_IDENTITY:
            label = v2.distinguishing_difference(prior, candidate)
            # `unreadable` is the fail-closed sentinel, so admitting it would
            # let a comparison that CRASHED end-to-end pass as "the value
            # difference did not mask an identity one".
            assert label in v2._IDENTITY_DIMENSIONS and label != "unreadable" \
                , (prior, candidate, label)
            # the value difference is genuinely there too
            assert (v2._value_signature(prior) != v2._value_signature(candidate)
                    or v2._value_bindings(prior)
                    != v2._value_bindings(candidate))
            assert not v2.fold_allowed(prior, candidate)
            assert not v2.supersede_allowed(prior, candidate)


#: The rows of `NEVER_ACROSS`/`MASKED_IDENTITY` whose difference IS the value
#: slot — the ONE shape #14198 lets the classifier supersede. A LITERAL set on
#: purpose: deriving the expectation from `_value_slot`'s own answer moves the
#: oracle and the classifier together, so a WIDENING of the read (dropping the
#: named/pronoun/exchange guard, or admitting a second differing slot) would close
#: the older interval on genuinely different claims while this table stayed green —
#: the false PASS the file exists to prevent (#15678 review, measured: the
#: `_value_slot`-derived form stayed green when the read was widened). Every row
#: NOT listed here must be `ADD`, and `_assert_the_set_is_live` keeps the list from
#: decaying into dead entries without a red.
#:
#: ⚠️ `("the deploy succeeded at 3pm", "the deploy failed at 3pm")` was in this set
#: under the enumerative read and is NOT under the structural one: a pole scoped by
#: a TIME is refused, because "succeeded at 3pm" and "failed at 3pm" can both be
#: true of different runs. That is a stated cost of the narrowing, not a silent
#: change — `docs/evidence/14198-value-slot/REPORT.md` §6 item 6 names it as a
#: missed `UPDATE` (the fail-closed direction).
SLOT_EXPLAINED = frozenset({
    ("timeout is on macOS", "timeout is not on macOS"),
    ("the plan doc is approved", "the plan doc is not approved"),
    # ⛔ The four modal-clitic rows that stood here were WRONG, and encoding them
    # made this oracle ratify the close instead of catching it: "we mustn't ship the
    # build" is a PROHIBITION and "we ship the build" is a statement of fact, so the
    # second does not retract the first. They read UPDATE only because the clitic
    # swallowed the modal (the body half drops the token whole), which is the gap
    # `_modal_markers` in `_polarity_flip` now refuses (#15678 review round 3;
    # measured at `0adbe176b`). They stay parametrized rows and are asserted ADD.
    # ⛔ `("we hadnt shipped the build", "we shipped the build")` stood here for the
    # SAME reason and was the same defect one spelling over: the clitic swallowed
    # the auxiliary `had`, so the frame never compared its tense. `hadn't shipped`
    # (past perfect) and `shipped` (simple past) can BOTH be true — the second is
    # not a retraction of the first — so the pair is ADD, and the stem is now
    # carried back (REPORT §6 item 24, `_CLITIC_AUX_STEMS`). Removed rather than
    # re-pointed, because its entry was an encoding of the defect. It remains a
    # `NEVER_ACROSS` row, so the FOLD is still asserted refused.
    ("the flag is on", "the flag is off"),
    ("the feature is on", "the feature is off"),
})


def _assert_the_set_is_live(rows: list[tuple[str, str]]) -> None:
    """Every literal pair must still be a parametrized row.

    A row whose TEXT changes would otherwise leave its entry behind, and a stale
    entry is dead weight that never reds — the silent-decay shape the literal set
    exists to stop.
    """
    assert set(rows) >= SLOT_EXPLAINED, sorted(SLOT_EXPLAINED - set(rows))


class TestClassifierRefusesTheFold:
    """The against-store site: a rival claim is ADD (or a value UPDATE),
    never a NOOP fold."""

    @pytest.mark.parametrize(("prior", "candidate", "dimension"), NEVER_ACROSS)
    def test_rival_claim_is_never_folded(self, prior, candidate, dimension):
        # The entity mention is drawn from the PRIOR, so the entity gate is
        # satisfied and the boundary — not the gate — is what refuses the fold.
        mention = prior.split()[0]
        d = v2.classify_consolidation(
            {"content": candidate, "about_entities": [mention]},
            [{"id": "pt1", "content": prior}],
            entity_mentions=[mention], current_date="2026-06-16")
        assert d.decision != "NOOP"
        assert v2._token_overlap(prior, candidate) >= v2.NOOP_MIN_OVERLAP

    @pytest.mark.parametrize(("prior", "candidate", "dimension"),
                             [c for c in NEVER_ACROSS
                              if c[2] in IDENTITY_DIMENSIONS])
    def test_an_identity_difference_refuses_the_supersede_unless_a_slot_explains_it(
            self, prior, candidate, dimension):
        """A rival claim is ADD — unless the difference IS the value slot.

        #14198 splits two questions that this table used to answer with one
        call: *may these two be FUSED?* (never — D12, asserted below for every
        row) and *is this ONE CLAIM with a different value?* (the newer
        question, read by `_value_slot`).  The clamp is exact and both
        directions are asserted, so the new arm cannot widen silently:

        * a pair the value-slot read does NOT explain is still `ADD` — the
          classifier may not supersede anything the read leaves unexplained;
        * a pair it DOES explain must have its ENTIRE identity difference
          explained (`identity <= explains`), so a pair that differs in a slot
          AND in a language is still refused;
        * and either way `fold_allowed` is False: the old claim is CLOSED, not
          fused — never deleted (§2.0), so D12 is untouched.
        """
        mention = prior.split()[0]
        d = v2.classify_consolidation(
            {"content": candidate, "about_entities": [mention]},
            [{"id": "pt1", "content": prior}],
            entity_mentions=[mention], current_date="2026-06-16")
        slot, explains = v2._value_slot(prior, candidate)
        expected = "UPDATE" if (prior, candidate) in SLOT_EXPLAINED else "ADD"
        _assert_the_set_is_live([(a, b) for a, b, _d in NEVER_ACROSS
                                 if _d in IDENTITY_DIMENSIONS])
        assert d.decision == expected, (prior, candidate, slot, d.decision)
        if expected == "UPDATE":
            # the slot must explain the pair's ENTIRE identity difference, so a
            # pair that differs in a slot AND in a language is still refused
            assert v2._boundary(prior, candidate)[1] <= explains, \
                (prior, candidate, slot)
        assert not v2.fold_allowed(prior, candidate), (prior, candidate)

    @pytest.mark.parametrize(("prior", "candidate"), MASKED_IDENTITY)
    def test_a_masked_identity_difference_is_still_an_add(
            self, prior, candidate):
        """The classifier must not UPDATE a rival just because a number
        differs too."""
        mention = prior.split()[0]
        d = v2.classify_consolidation(
            {"content": candidate, "about_entities": [mention]},
            [{"id": "pt1", "content": prior}],
            entity_mentions=[mention], current_date="2026-06-16")
        assert d.decision == "ADD"

    def test_a_value_change_still_updates(self):
        d = v2.classify_consolidation(
            {"content": "gym at 5pm", "about_entities": ["gym"]},
            [{"id": "pt1", "content": "gym at 6pm"}],
            entity_mentions=["gym"], current_date="2026-06-16")
        assert d.decision == "UPDATE"

    @pytest.mark.parametrize(("prior", "candidate"), LEGITIMATE_FOLDS)
    def test_the_legitimate_folds_still_fold(self, prior, candidate):
        d = v2.classify_consolidation(
            {"content": candidate, "about_entities": ["gym"]},
            [{"id": "pt1", "content": prior}],
            entity_mentions=["gym"], current_date="2026-06-16")
        assert d.decision == "NOOP"
        assert d.reason == "paraphrase"


class TestInCaptureBandRefusesTheFold:
    """The in-capture site: a refused fold is no hit, so the seam keeps its
    own point instead of deleting it."""

    @pytest.mark.parametrize(("prior", "candidate", "dimension"), NEVER_ACROSS)
    def test_rival_claim_is_never_a_rephrase_hit(
            self, prior, candidate, dimension):
        assert dedup_classify.rephrase_hit([("pt_a", prior)], candidate) is None
        # The band would have taken it — only the boundary refuses it.
        assert v2._token_overlap(prior, candidate) >= v2.NOOP_MIN_OVERLAP

    @pytest.mark.parametrize(("prior", "candidate"), LEGITIMATE_BAND_FOLDS)
    def test_a_restatement_still_folds(self, prior, candidate):
        hit = dedup_classify.rephrase_hit([("pt_a", prior)], candidate)
        assert hit is not None and hit[0] == "pt_a"

    def test_a_capture_restatement_is_still_linked(self):
        """The Phase-D seam's own restatement, with no distinguishing
        difference (a differing connective and a trailing adverb)."""
        canon = [("pt_a",
                  "We should ship the web server first to unblock the mobile "
                  "team.")]
        hit = dedup_classify.rephrase_hit(
            canon, "We should ship the web server first and unblock the "
                   "mobile team now.")
        assert hit is not None and hit[0] == "pt_a"


class TestOneSharedBoundary:
    """One implementation, no drift: both sites resolve the boundary from the
    same function object, so a change to one cannot miss the other."""

    def test_both_sites_use_the_canonical_predicate(self):
        assert dedup_classify.fold_allowed is v2.fold_allowed

    def test_the_identity_dimension_set_is_the_modules(self):
        """The table above is the human-readable list; the module's set is the
        one the classifier consults.  A dimension added to one and not the
        other would silently stop guarding."""
        assert set(v2._IDENTITY_DIMENSIONS) == IDENTITY_DIMENSIONS

    @pytest.mark.parametrize(
        ("prior", "candidate"),
        # A STATIC filter on the dimension, never a call to the predicate under
        # test: filtering with `if not v2.supersede_allowed(a, b)` drops a row
        # silently when the predicate flips, so the parametrization could not
        # fail for the rows it exists to check.  Identity dimensions are the
        # rows `supersede_allowed` must refuse.
        [(a, b) for a, b, d in NEVER_ACROSS if d in IDENTITY_DIMENSIONS]
        + MASKED_IDENTITY)
    def test_supersede_allowed_is_the_fold_boundary_and_the_slot_read_is_separate(
            self, prior, candidate):
        """`supersede_allowed` is UNCHANGED, and the classifier's escape is a
        different, narrower question (#14198).

        This row used to assert that the predicate and the classifier's UPDATE
        gate are ONE decision.  #14198 requires the classifier to close the
        interval on a negation or a value substitution, and D12 requires those
        never to be FUSED — two answers that one predicate cannot give.  So the
        predicate keeps the D12 answer for every identity pair (asserted here,
        unchanged), and the classifier's own gate is `_value_slot` (asserted
        row-by-row in
        `TestClassifierRefusesTheFold::test_an_identity_difference_refuses_the_supersede_unless_a_slot_explains_it`).
        """
        assert not v2.supersede_allowed(prior, candidate)
        assert not v2.fold_allowed(prior, candidate)
        # The classifier's answer is CONSTRAINED, never free — and the constraint is
        # the LITERAL row set, not `_value_slot`'s own answer: asking the predicate
        # under test what to expect is how a widening of the read keeps this file
        # green (#15678 review; the `_value_slot`-derived form was measured to stay
        # green under a widened read).
        mention = prior.split()[0]
        d = v2.classify_consolidation(
            {"content": candidate, "about_entities": [mention]},
            [{"id": "pt1", "content": prior}],
            entity_mentions=[mention], current_date="2026-06-16")
        _assert_the_set_is_live([(a, b) for a, b, dim in NEVER_ACROSS
                                 if dim in IDENTITY_DIMENSIONS] + MASKED_IDENTITY)
        assert (d.decision == "UPDATE") == ((prior, candidate) in SLOT_EXPLAINED), \
            (prior, candidate, d.decision)

    @pytest.mark.parametrize(("prior", "candidate", "dimension"), NEVER_ACROSS)
    def test_both_sites_agree_on_every_dimension(
            self, prior, candidate, dimension):
        assert dedup_classify.fold_allowed(prior, candidate) \
            == v2.fold_allowed(prior, candidate) is False


class TestFailClosed:
    """Unreadable input preserves both claims — a wrong keep is noise, a
    wrong drop is memory loss."""

    @pytest.mark.parametrize("a,b", [
        ("", "gym at 6pm"),
        ("gym at 6pm", ""),
        ("   ", "gym at 6pm"),
        (None, "gym at 6pm"),
        ("gym at 6pm", None),
    ])
    def test_unreadable_input_refuses_both_destroying_decisions(self, a, b):
        assert v2.distinguishing_difference(a, b) == "unreadable"
        assert v2.fold_allowed(a, b) is False
        assert v2.supersede_allowed(a, b) is False

    @pytest.mark.parametrize("a,b", [
        (None, {}),
        ({}, None),
        (0, []),
    ])
    def test_malformed_shapes_never_raise(self, a, b):
        # Non-str content must not raise: the classifier coerces with str(),
        # so the guard must not be the one place that blows up on LLM-shaped
        # input.  Both sides empty ⇒ unreadable ⇒ nothing may be destroyed.
        assert v2.fold_allowed(a, b) is False
        assert v2.supersede_allowed(a, b) is False

    @pytest.mark.parametrize("a,b", [
        (1, "1"),
        (1, "gym at 6pm"),
        ([1], "x"),
        (None, None),
        ({"a": 1}, 2.5),
    ])
    def test_the_predicate_itself_is_total(self, a, b):
        # The docstring's totality claim, exercised directly: a pair that
        # normalises to equal tokens reaches every sub-predicate, including
        # the one that walks characters.
        assert isinstance(v2.distinguishing_difference(a, b), (str, type(None)))


class TestResidualPinsHaveLiveTrackers:
    """A residual PIN must name a tracker, and the tracker must be declared open.

    A pin is a test that declares itself one in its own docstring —
    ``Documented residual, pinned ...`` — which is the convention this file
    already used before the guard existed.  Whether such a test also carries the
    ``*_is_a_known_limit`` name is checked, not assumed: the mark and the name
    must agree, so a pin cannot escape by being renamed out of the convention
    and a new residual cannot escape by being added without the mark.

    Both halves were missing over this file, and each was measured:

      * the pins cited ``#5139``/``#5134`` for ten days after BOTH closed — a
        pin whose tracker is closed reports health in the failing case, the
        silent condition the pins exist to prevent (#7524);
      * four pins (the apostrophe collapse, the two composing-mark pins, the
        month-as-name pin) cited NO tracker at all, so they had no home even
        before a tracker closed.

    The guard is offline by construction (the suite is hermetic, #4387), so
    "live" is the state recorded in ``RESIDUAL_TRACKERS``: that table is the
    single place a closure is recorded, and a closure recorded there — or a pin
    re-pointed at anything the table does not declare open — reddens this class.

    Scope, stated so the guard does not overclaim: this holds the tests that
    declare themselves pins.  A test that pins a residual WITHOUT saying so —
    including the FAIL-CLOSED ones (a wrong keep is noise; the pair is refused,
    not folded) — is not reached, and no name-based scan could reach it without
    inventing a registry.  The class each tracker owns is named in the module
    comment, but the guard checks the recorded STATE only: whether a pin sits on
    the tracker whose class actually covers its residual is a judgement the
    reader must make, not something this scans.
    """

    @staticmethod
    def _pin_marked() -> dict[str, list[int]]:
        """{pin test name: tracker numbers named on its first docstring line}.

        The convention the guard enforces: a pin says ``Documented residual,
        pinned ...`` on the FIRST line of its docstring and names its tracker
        there as ``#<issue>``.  Later lines are free prose — they carry
        historical references (#5139, PR #5320) that are provenance, not the
        live tracker — so only the first line is read.  Both function shapes
        are walked: an ``async def`` mark is a pin too.
        """
        tree = ast.parse(Path(__file__).read_text(encoding="utf-8"))
        pins: dict[str, list[int]] = {}
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            lines = (ast.get_docstring(node) or "").splitlines()
            first = lines[0] if lines else ""
            if not re.match(r"\s*Documented residual, pinned\b", first):
                continue
            pins[node.name] = [int(n) for n in re.findall(r"#(\d+)", first)]
        return pins

    @staticmethod
    def _pin_named() -> set[str]:
        """The tests whose NAME declares them a residual pin."""
        tree = ast.parse(Path(__file__).read_text(encoding="utf-8"))
        return {node.name for node in ast.walk(tree)
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and node.name.endswith("_is_a_known_limit")}

    def test_the_pin_mark_and_the_pin_name_agree(self):
        """A pin declares itself twice — in its name and in its docstring.

        Neither half can be used alone: the NAME alone misses a residual added
        without it and a mark whose name was changed (the accountability
        silently removed), and the MARK alone misses a test named like a pin
        whose docstring lost the declaration.  Requiring the two sets to be
        equal closes both, and an empty pair is caught by the next test.
        """
        marked, named = set(self._pin_marked()), self._pin_named()
        assert marked == named, (
            f"a pin must BOTH end `_is_a_known_limit` AND say `Documented "
            f"residual, pinned` on its first docstring line; named only: "
            f"{sorted(named - marked)}; marked only: {sorted(marked - named)}")

    def test_every_residual_pin_names_a_declared_open_tracker(self):
        pins = self._pin_marked()
        assert pins, ("no `Documented residual, pinned` test found — the pin "
                      "convention changed and this guard is now vacuous")
        for name, refs in sorted(pins.items()):
            assert len(refs) == 1, (
                f"{name} must name exactly ONE tracker as #<issue> on the "
                f"first line of its docstring; found {refs}")
            tracker = refs[0]
            assert tracker in RESIDUAL_TRACKERS, (
                f"{name} names #{tracker}, which RESIDUAL_TRACKERS does not "
                f"declare — a pin may not cite an issue that is not recorded "
                f"OPEN (declared: {sorted(RESIDUAL_TRACKERS)}). If the tracker "
                f"is live, declare it there; if it closed, re-point the pin.")
            state = RESIDUAL_TRACKERS[tracker]
            assert state == "open", (
                f"{name} names #{tracker}, recorded {state!r} in "
                f"RESIDUAL_TRACKERS — a closed tracker is a green light with "
                f"no lamp behind it; re-point the pin at a live tracker")

    def test_no_declared_tracker_is_orphaned(self):
        referenced = {n for refs in self._pin_marked().values() for n in refs}
        orphans = sorted(set(RESIDUAL_TRACKERS) - referenced)
        assert not orphans, (
            f"RESIDUAL_TRACKERS declares {orphans} with no pin referencing "
            f"them — a declared tracker nothing points at is a home for a "
            f"residual that has none")
