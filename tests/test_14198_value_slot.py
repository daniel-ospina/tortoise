"""#14198 — negation and noun substitution are ONE CLAIM WITH A DIFFERENT VALUE,
so the older claim's interval is CLOSED instead of left as a rival with no marker.

WHY THIS FILE EXISTS
--------------------
`docs/architecture/SCALING-ROADMAP.md` §6.1 and `PLAN-private-beta-and-scale.md`
D7 record the same measured gap: a numeric or date change mints `REVISES` →
`CORRECTS`, while a negation or a noun substitution leaves **two live claims and
no edge**. `_boundary` reported both as IDENTITY differences
(`negation`+`scope`, `substituted_content`), and `classify_consolidation`'s
UPDATE rung gated on `not identity`, so the ladder could not reach UPDATE for
them at all.

That is what this change reads. `_value_slot` asks the narrower question — *is
this one claim in two values?* — for a POLARITY FLIP (exactly one side carries
one negator; the claims with negators removed are equal) and for a SAME-SLOT
SUBSTITUTION (identical frame and content arity at identical offsets; one
CONTIGUOUS slot; the differing tokens are exclusive to their side and are two
values of one declared vocabulary IN THE POSITION that makes them a value, not
one word in two spellings). The UPDATE rung subtracts ONLY the dimensions the
read explains, so every other identity difference still refuses.

⛔ WHAT IS *NOT* CHANGED, AND THE PROOF IS HERE RATHER THAN IN PROSE. `_boundary`,
`fold_allowed`, `supersede_allowed`, `_identity_differences` and `_near_dup_merge`
are untouched, so every pair below still refuses a FOLD from every site: the
older claim is CLOSED (the `CORRECTS`/`validTo`/`expiredAt` arm #14794 landed),
never FUSED and never deleted. Closure retains both claims — §2.0 — while fusion
destroys one, which is what D12/§16.4 forbids. Each positive case asserts the
fold refusal alongside the closure for exactly this reason.

The negatives are the line the read must not cross: a changed SUBJECT, an
EXCHANGE of two slots' contents, one word in two spellings, a MODAL swap, a
one-sided broadening, a marker whose SCOPE moved, a CONDITION, a LANGUAGE, a
pair sharing no frame, a value used in the WRONG POSITION (an attributive pole
in "jira tracks the open issues", a bare preposition in "the bug appears in
staging"), and — the class the recorded ruling refuses outright — a pair that
differs in one slot of one frame but in a DIFFERENT ATTRIBUTE ("the outage
affected payments" / "the outage affected search": both can be true at once, so
closing one is a false `CORRECTS`). Each is a shape this module already refuses,
and none of them may become a closure.

⚠️ THE NEGATIVE LIST IS NOT THE COVERAGE LIST. A row can be refused by a guard
OTHER than the one it was written for, and the first cut of this suite had four
rows that had stopped exercising the guard they name (the vocabulary guard
refuses them first). `ISOLATING` carries one carrier per structural guard that
reddens when that guard alone is deleted, and `docs/evidence/14198-value-slot/
REPORT.md` §5 records the mutation for each.

Run:  TORTOISE_TEST_CARVE_OUT=1 .venv/bin/python -m pytest tests/test_14198_value_slot.py -v
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tortoise.ids import content_hash

#: The issue's own reproduction (its 2026-12-09 launch comment), plus the three
#: other measured pair shapes. The last column is the slot `_value_slot` must
#: report — `None` for the two shapes the PRE-EXISTING value dimension already
#: resolved (`number`, `date`), which is what the fourth column pins: this change
#: must not be the thing that makes them work, and it must not stop them.
SHAPES = [
    ("numeric", "the retention window is 30 days",
     "the retention window is 90 days", None),
    ("date", "the audit deadline is March 3",
     "the audit deadline is June 30", None),
    ("negation", "the reserve is 30 days",
     "the reserve is not 30 days", "negation"),
    ("substitution", "Kestrel deploys to staging",
     "Kestrel deploys to production", "substitution"),
    ("state", "the Robin index is enabled",
     "the Robin index is disabled", "substitution"),
]

#: Shapes the value-slot read must NOT explain — each one already has a
#: recorded reason to stay two claims. The tuple is (prior, candidate, why).
NOT_A_VALUE_SLOT = [
    ("Alice approved the plan", "Bob approved the plan",
     "a changed SUBJECT is a different claim"),
    ("ColdPath Logistics is our delivery partner",
     "NordicFreight is our delivery partner",
     "the doc-01/doc-05 reversal: no shared frame to be one claim in"),
    ("we shipped 3 crates to 2 stores", "we shipped 3 stores to 2 crates",
     "an EXCHANGE of two slots, not a value in one (#5131)"),
    ("we re-sign the contract", "we resign the contract",
     "one word in two spellings — the hyphen is the meaning"),
    ("we run a co-op", "we run a coop",
     "one word in two spellings"),
    ("we may ship friday", "we can ship friday",
     "a MODAL is an operator over the claim, not a value in a slot"),
    ("The deploy failed for Alice", "The deploy failed",
     "a one-sided difference is a BROADENING (#5080)"),
    ("the cache is not the problem, the lock is",
     "the cache is the problem, the lock is not",
     "the negator SCOPE moved — both sides negate"),
    ("we ship if the build passes", "we ship unless the build passes",
     "a CONDITION is not a value"),
    ("the deploy failed", "der deploy ist fehlgeschlagen",
     "a LANGUAGE difference is not a value"),
    ("the gym is open at 6", "the yoga studio opens at 7",
     "no shared frame at all"),
    # ⛔ Two classes NOTHING witnessed until #15678's review, and ONE guard
    # carries both: `_one_declared_value`. No enumerative CHECK reads a pronoun
    # or a capitalised name on this path — those were deleted once the
    # vocabularies made them dead — but do not read that as "the constants are
    # untouched here": `_ENTITY_PRONOUNS` IS load-bearing ABOVE this point, as
    # `_CONTENT_STOPWORDS = _FRAME_STOPWORDS - _ENTITY_PRONOUNS`, which is *why*
    # a pronoun lands in the CONTENT slot at all ("it" is a frame word only if it
    # were a stopword). The REFUSAL itself is `_one_declared_value` alone:
    # stubbing it to admit everything flips both rows to `substitution`, and that
    # is the mutation these two rows witness.
    ("we shipped it to staging", "we shipped them to staging",
     "a PRONOUN is not a value — the referent is what changed, and no declared "
     "vocabulary carries it"),
    ("Plover is owned by the Platform team",
     "Plover is owned by the Billing team",
     "a NAMED token is an ENTITY in the slot, not a value — refused by "
     "`_one_declared_value`, not by `_proper_nouns` (not on this path)"),
    # ⛔ And the "one slot" half: a COUNT of differing tokens admitted this pair
    # while its two differences sit in two separate slots — two facts about one
    # frame. Refused by the one-slot bound (`len(offsets) != 1`); there is no
    # contiguity check to isolate (`#15678` review cycle 7).
    ("we shipped the blue box to the east hub",
     "we shipped the red box to the west hub",
     "TWO slots differ — two claims, not one value in two"),
]

#: The class `REPORT-14198.md` §"deliberately NOT built" rules out a lexical
#: detector for: ONE unchanged frame, ONE changed slot — and a DIFFERENT
#: ATTRIBUTE, so BOTH claims can be true at once. `ta != tb` accepted every one
#: of these and the ladder wrote `CORRECTS`/`validTo`/`expiredAt` on the older
#: point, which is a false terminalisation with no un-supersede API (#14198
#: review P0, measured at `61c43aca38`). None of the tokens is a value in a
#: DECLARED vocabulary, which is the whole guard.
COEXISTING_ATTRIBUTES = [
    ("the outage affected payments", "the outage affected search",
     "an outage affects any number of things at once"),
    ("the SLA covers latency", "the SLA covers availability",
     "an SLA covers several dimensions at once"),
    ("the report covers revenue", "the report covers churn",
     "a report covers several figures at once"),
    ("the incident involved the router", "the incident involved the database",
     "an incident involves several components at once"),
    ("the policy applies to contractors", "the policy applies to interns",
     "a policy applies to several populations at once"),
    ("the plan includes a free trial", "the plan includes a support tier",
     "a plan includes several features at once"),
    ("the service is owned by team alpha", "the service is owned by team beta",
     "a service can have more than one owner"),
    # ⛔ The class that survived the FIRST vocabulary guard, because its members
    # were declared (review cycle 1, P0): two words in one FLAT state set are
    # not necessarily one attribute's two poles.
    ("the door is open", "the door is unlocked",
     "open and unlocked are independent facts, not one attribute's poles"),
    ("the flag is enabled", "the flag is available",
     "enabled and available are independent facts"),
    ("the test is flaky", "the test is passing",
     "a flaky test passes most runs — flaky has no complement"),
    # ⛔ The class that survived because a NAME was read position-free.
    ("the first stage is green", "the first test is green",
     "two pipeline objects, not one environment value"),
    ("the staging area is clean", "the production area is clean",
     "two areas — the environment cue is absent"),
    # ⛔ ... and because a UNIT was read without its numeral.
    ("the config sets the k value", "the config sets the m value",
     "two distinct keys named by letter, not one magnitude"),
    ("the early days were cold", "the early weeks were cold",
     "a bare noun, not a quantity's unit"),
    # ⛔ The class that survived a POSITION-FREE pole vocabulary (review cycle
    # 2, P0): a pole in attributive position is a CLASS SELECTOR, not a value,
    # and the two claims below are both true at once.
    ("jira tracks the open issues", "jira tracks the closed issues",
     "an attributive pole selects a class; both classes exist at once"),
    ("the open questions were answered", "the closed questions were answered",
     "attributive again"),
    ("we bill active users monthly", "we bill inactive users monthly",
     "active and inactive USERS both exist"),
    ("the dashboard shows passing builds", "the dashboard shows failing builds",
     "a dashboard shows both"),
    ("the archive holds valid rows", "the archive holds invalid rows",
     "an archive holds both"),
    ("the report covers success stories", "the report covers failure stories",
     "a report covers both"),
    # ⛔ ... and the class that survived a bare-preposition deploy cue: a
    # preposition is not a deploy predication.
    ("the bug appears in staging", "the bug appears in production",
     "a bug is reported in several environments"),
    ("the error occurs in test", "the error occurs in prod",
     "an error occurs in several environments"),
    # ⛔ ... and the class that survived a deploy-VERB list with nouns in it, and
    # a deploy cue with no predicate-position test (review cycle 3, P0).
    ("the deployment to staging is green", "the deployment to production is green",
     "two deployments, both green — a NOUN's phrase is not a predication"),
    ("the rollout to staging succeeded", "the rollout to production succeeded",
     "two rollouts"),
    ("the job runs in staging", "the job runs in production",
     "a job runs in every environment"),
    ("the script runs in test mode", "the script runs in production mode",
     "both modes are supported"),
    ("we deploy to test accounts", "we deploy to production accounts",
     "an attributive target, not a value"),
    ("we ship to test customers", "we ship to production customers",
     "attributive again"),
    # ⛔ ... and a pole scoped by a TIME, which is ambiguous between morning and
    # evening. The cost — "the deploy failed at 3pm" no longer closes — is the
    # fail-closed direction and is stated in REPORT.md §6.
    ("the store is open at 6", "the store is closed at 6",
     "\"6\" is ambiguous, so both are true of one store"),
    # ⛔ ... the class that survived because a UNIT had no position rule.
    ("the city's 10 km race starts at 8", "the city's 10 mi race starts at 8",
     "two different races — a unit in a compound modifies a noun"),
    ("the route's 5 km marker is orange", "the route's 5 mi marker is orange",
     "two different markers"),
    # ⛔ ... and the class that survived because a deploy VERB was read as a verb
    # after a determiner: the same word, used as a NOUN.
    ("we ran a deploy to staging", "we ran a deploy to production",
     "a determiner makes `deploy` a noun — two deployments"),
    ("we cut a release to staging", "we cut a release to production",
     "a release is a noun here"),
    ("our release to staging shipped", "our release to production shipped",
     "possessive + noun"),
    # ⛔ ... the class that survived because a QUANTIFIER is not a determiner.
    ("all deploys to staging were green", "all deploys to production were green",
     "a quantifier + plural NOUN — every deploy in both environments"),
    ("most deploys to staging were green",
     "most deploys to production were green",
     "quantifier again"),
    ("we saw 3 deploys to staging", "we saw 3 deploys to production",
     "a NUMERAL quantifier: three deploys in each environment"),
    # ⛔ ... the class that survived because a unit set mixed DIMENSIONS.
    ("the commute is 10 min", "the commute is 10 km",
     "a commute is 10 minutes AND 10 km"),
    ("the timeout is 30 min", "the timeout is 30 minutes",
     "one unit in two spellings, so nothing changed at all"),
    # ⛔ ... and the class that survived because a pole was read in POST-NOMINAL
    # attributive position, which the pre-nominal rule cannot see.
    ("the students present at the lecture were graded",
     "the students absent at the lecture were graded",
     "the present ones and the absent ones were both graded"),
    ("the tickets valid for the show were sold",
     "the tickets invalid for the show were sold",
     "both kinds of ticket were sold"),
    # ⛔ ... the same class one FRAME WORD further out (review cycle 6): the
    # single-index adjacency test could not see a relative clause or a comma.
    ("the students who were present at the lecture were graded",
     "the students who were absent at the lecture were graded",
     "a relative clause still leaves the pole attributive"),
    ("we reviewed all open and assigned tickets",
     "we reviewed all closed and assigned tickets",
     "`and` is frame, so the pole is still attributive"),
    ("we graded the students present, and paid the rest",
     "we graded the students absent, and paid the rest",
     "a comma is frame too"),
    # ⛔ ... and the deploy class one NOUN PHRASE further out (review cycle 6):
    # the quantifier list could not see a bare plural, a possessive or a gerund.
    ("deploys to staging are green", "deploys to production are green",
     "a bare plural subject — no determiner to list"),
    ("shipping to staging is slow", "shipping to production is slow",
     "a gerund subject"),
    ("Kestrel's deploys to staging were green",
     "Kestrel's deploys to production were green",
     "possessive + plural noun"),
    ("the team's deploys to staging were green",
     "the team's deploys to production were green",
     "possessive again"),
    # ⛔ ... and REPORTED SPEECH, which is neither (review cycle 6): the claim is
    # about what a document says, and one document can say both halves.
    ("the report says the flag is on", "the report says the flag is off",
     "the subject is the report, not the flag"),
    ("the docs say the endpoint is enabled",
     "the docs say the endpoint is disabled",
     "one document can state both"),
    ("the report says \"the flag is on\"", "the report says \"the flag is off\"",
     "a quoted value belongs to whoever is quoted"),
    # ⛔ ... one REPORTING verb outside the declared set (review cycle 7), and a
    # quotation in characters the one-character set did not carry.
    ("the note reads the flag is on", "the note reads the flag is off",
     "`reads` is a reporting predicate: the note is the subject"),
    ("the docs explain the flag is on", "the docs explain the flag is off",
     "`explain` is one too"),
    ("'the api is online'", "'the api is offline'",
     "straight single quotes around the whole claim"),
    # ⛔ ... a BARE post-nominal pole, where the prepositional variant the report
    # pinned was refused but the bare one closed (review cycle 7).
    ("we graded the students present", "we graded the students absent",
     "the present group and the absent group were both graded"),
    # ⛔ ... and a TIME-SCOPED deploy target: the verbal form of two deployments.
    ("we deploy to staging at 3pm", "we deploy to production at 3pm",
     "a pipeline deploys to both, at the same timestamp"),
    ("we deploy to staging today", "we deploy to production today",
     "today is not a scope that distinguishes them"),
]

#: Two INDEPENDENT changes in two slots is at least two value changes, not one
#: slot with one value. The first two are the shapes the review measured as
#: accepted while the arm bounded only the COUNT of differing tokens; the third
#: is the same shape with both differing tokens drawn from ONE declared pair, so
#: it pins that a pair made entirely of declared values does not escape the bound
#: either. ⚠️ All three are refused by the ONE-SLOT bound (`len(offsets) != 1`),
#: not by a contiguity check — there is none (`#15678` review cycle 7).
TWO_SLOTS = [
    ("we ship red parcels on fridays", "we ship blue parcels on mondays",
     "two content offsets with an unchanged token between them"),
    ("the turbine spins fast in winter", "the turbine spins slow in summer",
     "two content offsets, not one slot"),
    ("the cache is enabled and the queue is enabled",
     "the cache is disabled and the queue is disabled",
     "the same declared pair twice — refused by the one-slot bound"),
]

#: Pairs whose only refusal is ONE structural guard, so each guard has a case it
#: is the sole reason for. ⚠️ These exist because the vocabulary guard now
#: refuses the OLD carriers (`Alice approved the plan`, the modal hedge,
#: `re-sign`/`resign`) first: those rows are still true negatives, but they no
#: longer DISCRIMINATE the guard they were written for (`#15678` review cycle 2,
#: measured — disabling the subject, exchange and spelling guards together left
#: the file green). Each row here flips to `substitution` when its guard alone is
#: deleted, and no other row does.
ISOLATING = [
    ("subject", "30 days is the retention window",
     "30 weeks is the retention window",
     "the first content token IS the value — a changed subject, refused by "
     "the positional guard alone"),
    ("exchange", "we ship in 30 days to 30 weeks",
     "we ship in 30 weeks to 30 days",
     "two declared values swapped — an EXCHANGE (#5131), refused by the "
     "exclusivity guard alone"),
    ("canon", "we deploy to pre-prod", "we deploy to preprod",
     "one deploy target in two spellings"),
]

#: The negator half has its own position rules (review cycle 4, P0): a negator
#: nested under a CONDITION, a second negator that the frozenset collapsed, and a
#: negator that is REDUNDANT with a contrastive coordinator are all shapes where
#: the pair is two different claims — or none at all.
NEGATION_SCOPE = [
    ("the report says the flag is on", "the report says the flag is not on",
     "reported speech: the report is the subject, and it can say both"),
    ("the alert fires as long as the disk is not full",
     "the alert fires as long as the disk is full",
     "a MULTI-WORD condition: the phrase is the boundary, not a word"),
    ("the alert fires since the disk is not full",
     "the alert fires since the disk is full",
     "a TEMPORAL subordinator the connective slot does not carry"),
    ("although the disk is full the alert fires",
     "although the disk is not full the alert fires",
     "a CONCESSIVE clause is not asserted: the alert fires either way"),
    ("because the cache is warm the query returns fast",
     "because the cache is not warm the query returns fast",
     "the negator is nested in a CAUSAL clause"),
    ("the alert fires when the disk is full",
     "the alert fires when the disk is not full",
     "the negator is nested under `when` — two different conditions"),
    ("the job succeeds if the cache is not warm",
     "the job succeeds if the cache is warm",
     "nested under `if`"),
    ("the cache is required", "the cache is not not required",
     "a repeated negator is still ONE polarity, not a correction"),
    ("we ship to all regions but antarctica",
     "we ship to all regions but not antarctica",
     "the `not` is redundant with `but` — the same claim"),
]

#: A carrier per POSITION rule, which is a different question from the
#: structural guards above: here the value is read IN THE WRONG PLACE.
POSITION = [
    ("deploy verb", "the bug appears in staging",
     "the bug appears in production",
     "a bare preposition is not a deploy predication"),
    ("predicate", "jira tracks the open issues",
     "jira tracks the closed issues",
     "an attributive pole selects a class; both classes exist at once"),
    ("preposition", "we ship via staging", "we ship via production",
     "a preposition outside the declared set is not a deploy predication"),
]


def _decide(prior: str, candidate: str, *, entity: str | None = None,
            date: str = "2026-12-09"):
    from tortoise import extractor_v2 as v2

    mentions = [entity] if entity else []
    return v2.classify_consolidation(
        {"content": candidate, "about_entities": mentions},
        [{"id": "pt_prior", "content": prior, "kind": "statement"}],
        entity_mentions=mentions, current_date=date)


@pytest.mark.parametrize(("shape", "prior", "candidate", "expected_slot"), SHAPES)
def test_a_value_change_in_the_slot_is_an_update_and_still_never_a_fold(
        shape, prior, candidate, expected_slot):
    """All four measured shapes resolve, and none of them can be FUSED.

    One assertion per SHAPE: the decision is the functionality, and the fold
    refusal is the D12 guard the closure must not weaken. The slot column is
    asserted too, because it is the predicate the ladder consulted — deleting
    the arm leaves `negation`/`substitution`/`state` back at `ADD`, and widening
    it would give `numeric`/`date` a second reason to update that the pre-#14198
    ladder never needed.
    """
    from tortoise import extractor_v2 as v2

    d = _decide(prior, candidate, entity=prior.split()[0].lower())
    assert d.decision == "UPDATE", (shape, d.decision, d.near_miss)
    assert d.reason == "value_change", (shape, d.reason)
    slot, explains = v2._value_slot(prior, candidate)
    assert slot == expected_slot, (shape, slot, expected_slot)
    if slot is not None:
        assert v2._boundary(prior, candidate)[1] <= explains, (
            shape, "the read may only explain an identity difference it read")
    # D12/§16.4: closure RETAINS the older claim; a fusion would destroy it.
    assert not v2.fold_allowed(prior, candidate), (shape, "FOLDED a rival")
    if expected_slot is not None:
        # The identity-differing shapes: the published never-across predicate
        # keeps its own D12 answer (it asks the FUSION question, not this one),
        # and the ladder's narrower read is what lets the interval close.
        assert not v2.supersede_allowed(prior, candidate), (
            shape, "the published never-across predicate must keep its answer")


@pytest.mark.parametrize(("prior", "candidate", "why"), NOT_A_VALUE_SLOT)
def test_a_shape_the_slot_read_does_not_explain_stays_two_rivals(
        prior, candidate, why):
    """`ADD` — both claims survive — for every shape with a recorded reason.

    ⚠️ These rows are true negatives, but at THIS head most of them are refused
    by the declared-vocabulary guard before the structural guard they were
    written for is reached — so they do not, by themselves, prove those guards
    are exercised. `ISOLATING` below carries one case per structural guard that
    flips when that guard alone is deleted (measured); the mutation table in
    `docs/evidence/14198-value-slot/REPORT.md` §5 records the observation for
    every row rather than only the flattering ones.
    """
    from tortoise import extractor_v2 as v2

    d = _decide(prior, candidate, entity=prior.split()[0].lower())
    assert d.decision == "ADD", (why, d.decision)
    assert v2._value_slot(prior, candidate)[0] is None, why
    assert not v2.fold_allowed(prior, candidate), why


@pytest.mark.parametrize(("prior", "candidate", "why"), COEXISTING_ATTRIBUTES)
def test_a_different_attribute_in_one_frame_is_not_a_value(
        prior, candidate, why):
    """`ADD` — the recorded ruling's class, refused rather than guessed.

    Both rows are one frame with one changed slot, so every structural guard
    holds: only the declared VALUE vocabulary separates them from "deploys to
    staging / deploys to production". The assertion on `_value_slot` is the
    narrow one — the ladder's `ADD` follows from it — and the fold refusal keeps
    D12 asserted alongside it.

    ⛔ The mutant this reddens: delete the `_one_declared_value` call and all but
    TWO of these rows become `UPDATE`. The two that do NOT are
    `the staging area is clean` and `the open questions were answered`, whose
    FIRST CONTENT TOKEN differs — the positional guard refuses them before the
    vocabulary is read. A count was written here twice and went stale twice as
    the list grew, so the test asserts the behaviour and names the exceptions
    instead of carrying a number.
    """
    from tortoise import extractor_v2 as v2

    assert v2._value_slot(prior, candidate)[0] is None, why
    d = _decide(prior, candidate, entity=prior.split()[0].lower())
    assert d.decision == "ADD", (why, d.decision)
    assert not v2.fold_allowed(prior, candidate), why


@pytest.mark.parametrize(("prior", "candidate", "why"), TWO_SLOTS)
def test_two_changes_is_not_one_slot(prior, candidate, why):
    """Two differing content offsets are two slots, not one value swap.

    The arm's contract is "ONE contiguous slot"; a read that bounded only the
    NUMBER of differing tokens accepted this shape as a single value swap
    (review P1 — measured, both measured rows). ⚠️ All three rows are refused by
    the ONE-SLOT bound (`len(offsets) != 1`); with that bound neutralised they
    are STILL refused, by `_one_declared_value`: the third row's two tokens are
    the same declared pole pair, but its OTHER differing pair sits at content
    index 1 with content still after it, which no vocabulary admits — and
    `_one_declared_value` requires one vocabulary to survive across EVERY pair.
    So the row pins that being declared does not escape the position rules
    either. There is no contiguity check to delete (`#15678` review cycle 7;
    REPORT §5).
    """
    from tortoise import extractor_v2 as v2

    assert v2._value_slot(prior, candidate)[0] is None, why
    assert _decide(prior, candidate).decision == "ADD", why


def test_the_declared_value_vocabularies_are_the_guard_and_nothing_wider():
    """`_one_declared_value` in isolation: one attribute's two values, else no.

    The predicate is what "a substitution is a VALUE, not any differing token"
    reduces to, and it is the one place a future lane would widen on a hunch.

    ⛔ The first version of this guard used FLAT sets and was wrong in the way
    the review measured: `_POLARITY_MEMBERS` is TEN complement PAIRS, so flat
    membership read `open`/`unlocked` and `enabled`/`available` as alternatives
    for one attribute when they are independent facts. The cases below pin the
    paired form: cross-pair refused, cross-vocabulary refused, mixed refused,
    a pair carrying a trailing separator accepted (`_canon_token`, not raw `in`),
    a capitalised token refused, and an EMPTY pairs tuple refused.
    """
    from tortoise import extractor_v2 as v2

    def ctx(before=None, before_that=None, followed=False, tail_time=False,
            content_before=False, tail_prep=False,
            content_after=None, index=2, count=3):
        """A `_SlotContext` built by hand, for the predicate's own unit tests.

        ``deploy_predication`` (the property the deploy branch reads) is
        ``count == 3 and index == 2`` plus the predecessor chain, so the
        defaults describe the target of `<subject> <verb> <target>`.
        """
        return v2._SlotContext(
            before=before, before_that=before_that,
            content_index=index, content_count=count,
            followed_by_content=followed,
            content_after=followed if content_after is None else content_after,
            tail_names_a_time=tail_time,
            content_before=content_before,
            tail_has_preposition=tail_prep)

    # `ctx(<token before>, <token before that>, <followed by a content token>)`
    # is what `_value_classes_in` reads, so each row states the POSITION the
    # value fills — which is half of what the guard decides.
    deployed = ctx("to", "deploys")
    predicated = ctx("is")
    assert v2._one_declared_value(
        (("staging", deployed, "production", deployed),))
    assert v2._one_declared_value(
        (("enabled", predicated, "disabled", predicated),))
    assert v2._one_declared_value(
        (("staging,", deployed, "production", deployed),))
    assert v2._one_declared_value(
        (("enabled", predicated, "disabled", predicated),
         ("staging", deployed, "production", deployed))) is False, (
        "a multi-token slot must stay inside ONE attribute")
    assert v2._one_declared_value(
        (("staging", deployed, "enabled", predicated),)) \
        is False, "two vocabularies is not one attribute's value"
    assert v2._one_declared_value(
        (("payments", ctx("a"), "search", ctx("a")),)) is False
    assert v2._one_declared_value(
        (("Staging", deployed, "Production", deployed),)) is False, (
        "case is not folded here — a capitalised token is not a member")
    assert v2._one_declared_value(()) is False, (
        "nothing compared is not a value")

    # Position scoping, one case per shape the review measured. A bare noun is
    # not an environment; a unit with no numeral beside it is a word; a pole
    # followed by another content token is an attributive class selector.
    assert v2._one_declared_value(
        (("stage", ctx("first"), "test", ctx("first")),)) is False
    assert v2._one_declared_value(
        (("days", ctx("early"), "weeks", ctx("early")),)) is False
    assert v2._one_declared_value(
        (("days", ctx("30"), "weeks", ctx("30")),))
    assert v2._one_declared_value(
        (("staging", ctx("in", "appears"), "production", ctx("in", "appears")),)) \
        is False, "a generic preposition is not a deploy predication"
    assert v2._one_declared_value(
        (("open", ctx("the", None, True), "closed", ctx("the", None, True)),)) \
        is False, "an attributive pole selects a class, not a value"
    assert v2._one_declared_value(
        (("open", ctx("is", None, True), "closed", ctx("is", None, True)),)) \
        is False, "predicate position WITH a following content token is still \
attributive"
    assert v2._one_declared_value(
        (("open", ctx("is", tail_time=True), "closed",
          ctx("is", tail_time=True)),)) is False, (
        "a pole whose tail names a TIME is ambiguous, so it is not a value")
    assert v2._one_declared_value(
        (("staging", ctx("to", "deploy", count=4),
          "production", ctx("to", "deploy", count=4)),)) is False, (
        "a four-token content claim is a NOUN phrase, not a predication")
    assert v2._one_declared_value(
        (("staging", ctx("to", "deploy", index=1),
          "production", ctx("to", "deploy", index=1)),)) is False, (
        "the deploy word in the SUBJECT position is a noun")
    assert v2._one_declared_value(
        (("test", ctx("to", "deploys", followed=True),
          "production", ctx("to", "deploys", followed=True)),)) is False, (
        "an attributive deploy target ('to test accounts') is not a value")
    assert v2._one_declared_value(
        (("open", predicated, "closed", predicated),))


def test_the_state_poles_are_pairs_of_the_declared_state_vocabulary():
    """The pairing must stay the vocabulary, not become a second one.

    `_POLARITY_MEMBERS` (the fusion guard's flat set) and `_STATE_POLES` (this
    arm's paired form) describe the same words, so their union must agree
    member for member and every pole entry must be exactly two members. What
    this catches is a word added to one and not the other — which would let a
    state word be an unpaired alternative on one path and a pole on the other.
    """
    from tortoise import extractor_v2 as v2

    assert set().union(*v2._STATE_POLES) == set(v2._POLARITY_MEMBERS), (
        "the paired state vocabulary drifted from `_POLARITY_MEMBERS`")
    # Behaviour, not shape: every declared pair closes in predicate position,
    # and a cross-pair pair does not.
    predicated = v2._SlotContext(
        before="is", before_that=None,
        content_index=2, content_count=3,
        followed_by_content=False, content_after=False,
        tail_names_a_time=False, content_before=True,
        tail_has_preposition=False)
    for pair in (v2._STATE_POLES + v2._OUTCOME_POLES):
        a, b = sorted(pair)
        assert v2._one_declared_value(((a, predicated, b, predicated),)), (a, b)
    env = v2._SlotContext(
        before="to", before_that="deploys",
        content_index=2, content_count=3,
        followed_by_content=False, content_after=False,
        tail_names_a_time=False, content_before=True,
        tail_has_preposition=False)
    assert v2._one_declared_value((("staging", env, "production", env),))


@pytest.mark.parametrize(("guard", "prior", "candidate", "why"), ISOLATING)
def test_each_structural_guard_has_a_case_it_alone_refuses(
        guard, prior, candidate, why):
    """One negative per structural guard, refused by THAT guard alone.

    These are the rows the mutation table cites, and they exist because the
    vocabulary guard now refuses the older carriers first. A green suite is not
    evidence that a guard is exercised (`#15678` review cycle 2: disabling the
    subject and spelling guards together left the file green).
    """
    from tortoise import extractor_v2 as v2

    assert v2._value_slot(prior, candidate)[0] is None, (guard, why)
    assert _decide(prior, candidate).decision == "ADD", (guard, why)
    assert not v2.fold_allowed(prior, candidate), (guard, why)


@pytest.mark.parametrize(("prior", "candidate", "why"), NEGATION_SCOPE)
def test_a_negator_outside_the_main_clause_is_not_a_polarity_flip(
        prior, candidate, why):
    """`_negator_scope_ok`, one carrier per shape (review cycle 4, P0).

    `_condition_markers` compares EQUAL on the first two rows — both sides carry
    `when`/`if` — so only the negator's POSITION distinguishes them. The third
    row is the double negation a frozenset collapsed into one; the fourth is a
    `not` that adds nothing to a `but`. All four pairs are two claims, or one
    claim twice, and none of them is a correction.
    """
    from tortoise import extractor_v2 as v2

    assert v2._value_slot(prior, candidate)[0] is None, why
    assert _decide(prior, candidate).decision == "ADD", why
    assert not v2.fold_allowed(prior, candidate), why


@pytest.mark.parametrize(("rule", "prior", "candidate", "why"), POSITION)
def test_a_value_read_in_the_wrong_position_is_not_a_value(
        rule, prior, candidate, why):
    """The position rules, one carrier each, refused at the PREDICATE too.

    A vocabulary is only evidence of ONE ATTRIBUTE where it is USED as a value.
    The first version scoped only the two OPEN vocabularies and still closed
    `jira tracks the open issues` / `… closed …` and `the bug appears in staging`
    / `… production` — both pairs of claims that are true at the same time
    (`#15678` review cycle 2, P0). Deleting the deploy-verb cue, or the
    predicate-position rule, flips its row here — and, for those two rules, the
    other rows of the SAME class in `COEXISTING_ATTRIBUTES` (measured; they are
    one rule with several carriers, not a per-row isolate).
    """
    from tortoise import extractor_v2 as v2

    assert v2._value_slot(prior, candidate)[0] is None, (rule, why)
    assert not v2._same_slot_substitution(prior, candidate), (rule, why)
    assert _decide(prior, candidate).decision == "ADD", (rule, why)
    assert not v2.fold_allowed(prior, candidate), (rule, why)


def test_a_fused_negator_is_not_a_polarity_flip_and_both_readers_agree():
    """Pin the token boundary where two marker readers would disagree.

    `_negation_markers` reads each token whole AND by its word-parts, so
    "not!the" carries `{'not'}` for THAT reader, while `_scope_walk` reads whole
    tokens only and tags nothing — the arm's COUNT said "a polarity flip" and
    its BODY comparison saw two different bodies (review P2, measured).
    `_polarity_halves` is now the ONLY reader of both halves, so they cannot
    disagree: no tag, no flip, and the pair stays two rivals.

    The divergence is stated, not assumed away: `_negation_markers` (the
    BOUNDARY's reader, which splits fused tokens) still reads this token as a
    negator, and the arm reads the walk — so the two answers differ by design
    and the arm's is the fail-closed one. The last assertion is the arm still
    working on the unfused form, so the refusal above is the token boundary and
    not a disabled arm.
    """
    from tortoise import extractor_v2 as v2

    fused = "the reserve is not!the 30 days"
    negators, body = v2._polarity_halves(fused)
    assert negators == (), negators
    assert any("not!the" in entry for entry in body), (
        "the fused token stays in the BODY, which is why the count and the "
        "body comparison now agree that this is not a polarity flip")
    assert v2._value_slot(fused, "the reserve is 30 days")[0] is None
    assert _decide(fused, "the reserve is 30 days").decision == "ADD"
    assert v2._value_slot("the reserve is not 30 days",
                          "the reserve is 30 days")[0] == "negation"


# ── END TO END: the decision reaches the closure the write path performs ─────
# A classifier verdict that no producer acts on closes nothing. These two
# captures carry NO declared operator at all — the model says only that the
# reserve's window changed — so the ONLY thing that can close doc-01's claim is
# the ladder reading the content. That is the acceptance the issue asks for
# ("capture → the older claim's interval closed, i.e. CORRECTS present"),
# at the grain this repo can run offline.

RESERVE = "the reserve retention window is 30 days"
RESERVE_REVERSED = "the reserve retention window is not 30 days"
RESERVE_WHEN = "2026-02-03"
REVERSED_WHEN = "2026-03-05"


def _pid(content: str) -> str:
    """The graph id the write path mints for a claim (`pt_` + a 62-char hash)."""
    return f"pt_{content_hash(content)[:62]}"


def _question() -> dict:
    return {
        "question_id": "q14198-slot",
        "haystack_session_ids": ["doc-01", "doc-05"],
        "haystack_dates": [RESERVE_WHEN, REVERSED_WHEN],
        "haystack_sessions": [
            [{"role": "user", "content": f"Record — {RESERVE}",
              "has_answer": True}],
            [{"role": "user", "content": f"Correction — {RESERVE_REVERSED}",
              "has_answer": True}],
        ],
    }


def _model():
    """A model that asserts CONTENT and declares NO operator.

    ⛔ No `NAND`, no `supersedes` ref, no `IMPL`: the only channel that can
    close anything here is `classify_consolidation`.
    """
    def respond(system: str, user: str) -> str:
        if "STORY SUMMARIZER" in system:
            # ⛔ The STORY is what the mapper's prompt carries (the transcript
            # is NOT in it — measured), so the two captures are told apart HERE.
            return (RESERVE_REVERSED if RESERVE_REVERSED in user
                    else RESERVE)
        if "GAP REVIEWER" in system:
            return json.dumps({"entities": [], "events": [], "points": [],
                               "operators": [], "retractions": [],
                               "chain_notes": [], "link_before_create": []})
        if "GRAPH MAPPER" in system:
            # ⛔ Not `"not" in user`: the word also lives inside "Note", so
            # both sessions once emitted the reversed claim and the pair
            # folded as an identical re-assertion instead of the case
            # under test (measured).
            reversed_s = RESERVE_REVERSED in user
            content = RESERVE_REVERSED if reversed_s else RESERVE
            return json.dumps({
                "entities": [{"name": "reserve", "kind": "core:system",
                              "lifecycle": "created", "supersedes": None}],
                "events": [],
                "operators": [],
                "points": [{"content": content, "pointKind": "statement",
                            "about_entities": ["reserve"], "tier": "B",
                            "when": REVERSED_WHEN if reversed_s
                            else RESERVE_WHEN,
                            "quote": content,
                            "search_keys": ["retention window"]}],
            })
        raise AssertionError(f"unexpected system prompt: {system[:60]}")

    class _M:
        def complete(self, *, system: str, user: str) -> str:
            return respond(system, user)

    return _M()


def _fake_search(sdk, embed_list, story, **kw):
    rows = sdk._tortoise_fts_query(query=None, kind="statement",
                                   entity_type="point", limit=20,
                                   include_terminal=False)
    return {"mode": "real", "degraded": False, "reason": None,
            "entities": [], "events": [],
            "points": [{"id": r["id"], "content": r["content"],
                        "kind": "statement",
                        "when": r.get("valid_from") or r.get("when") or ""}
                       for r in rows],
            "queries_run": 1,
            "query_coverage": {"derived": {"points": 20}, "ran": {"points": 20},
                               "failed": {"points": 0}}}


@pytest.fixture
def make_graph(tmp_path, monkeypatch):
    from tools.longmem_eval.ingest_v2 import ingest_haystack_v2
    from tortoise.sdk import TortoiseSDK

    made: list = []

    def _make():
        monkeypatch.setattr("tortoise.extractor_v2.search_graph", _fake_search)
        sdk = TortoiseSDK(str(tmp_path / "t14198-slot.db"))
        made.append(sdk)
        return sdk, ingest_haystack_v2(sdk, _question(), model=_model())

    yield _make
    for sdk in made:
        sdk.close()


def test_a_negation_with_no_declaration_closes_the_older_claim(make_graph):
    """doc-05 restates doc-01's claim with the opposite pole; nothing declares
    it. The older interval is closed, both claims are retained, and "what is
    true now" has one answer.

    REDS BEFORE THIS CHANGE: the ladder read the pair as two different claims
    (`_boundary` identity = {negation, scope}), returned `ADD`, and no
    supersession was written — `supersessions_written == 0` and BOTH points
    live, which is exactly the state the issue measured.
    """
    sdk, stats = make_graph()
    assert stats["supersessions_written"] == 1, (
        "the restated claim closed nothing — the pair is back to two rivals")

    scan = lambda include_terminal=False: sdk._tortoise_fts_query(  # noqa: E731
        query=None, kind="statement", entity_type="point", limit=20,
        include_terminal=include_terminal)

    # (1) the older claim is RETAINED and CLOSED, closed at the newer's start.
    ended = [r for r in scan(include_terminal=True) if r["id"] == _pid(RESERVE)]
    assert ended, "the contradicted claim must still be readable (§2.0)"
    old = ended[0]
    assert old["status"] in ("outdated", "superseded"), old["status"]
    assert old.get("valid_to") == REVERSED_WHEN, (
        "the older world-time interval must end where the newer one starts")
    assert old["expired_at"], "the ingestion-time expiry must be stamped"
    assert old["valid_from"] == RESERVE_WHEN

    # (2) the newer claim keeps its interval OPEN.
    live = [r for r in scan() if r["id"] == _pid(RESERVE_REVERSED)]
    assert live, "the newer claim is the current one and must be retrievable"
    assert live[0].get("valid_to") in (None, ""), "the newer interval stays open"

    # (3) "what is true now" gets ONE answer; "what did we believe before" still
    # returns the old one through the CORRECTS chain — which is also the proof
    # the edge exists.
    current_ids = {r["id"] for r in scan()}
    assert _pid(RESERVE) not in current_ids
    assert _pid(RESERVE_REVERSED) in current_ids
    hist = sdk.get_historical_knowledge(_pid(RESERVE_REVERSED), "2026-02-20")
    assert hist["found"] is True
    assert hist["valid_point"]["id"] == _pid(RESERVE)
    assert [e["id"] for e in hist["chain"]] == [
        _pid(RESERVE_REVERSED), _pid(RESERVE)]
