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

#: The issue's own reproduction (its 2026-12-09 launch comment), plus the other
#: measured pair shapes. The last column is the slot `_value_slot` must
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
    # These four were REFUSED by the first cut of the quantifier guard and are
    # restored here as positives, so re-adding them to `_EXISTENTIAL_SUBJECTS`
    # reds the suite (`#15678` fourth review cycle: the restoration had no row,
    # which is how the broader guard could have shipped green). An EXCLUSIVE
    # proportion or a DEFINITE singular is a real correction, not subset scope.
    ("exclusive proportion", "most tests are passing",
     "most tests are failing", "substitution"),
    ("exclusive proportion", "the majority of nodes are online",
     "the majority of nodes are offline", "substitution"),
    ("exclusive proportion", "the minority of nodes are online",
     "the minority of nodes are offline", "substitution"),
    ("definite singular", "the part is available",
     "the part is unavailable", "substitution"),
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
    ("we deploy to pre-prod", "we deploy to preprod",
     "ONE deploy target in two spellings — `_canon_token` collapses the hyphen "
     "and the deploy IDENTITY map refuses it before the spelling check is "
     "reached, which is why this pair is a plain negative and not that check's "
     "carrier (`#15678` review of this fix, measured)"),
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
    # ⛔ A PRONOUN is not a value, and the DECLARED VOCABULARY is what says so: no
    # pronoun is a member. The checks that used to enumerate this class (the
    # pronoun and `_proper_nouns` tests at `_value_slot`'s tail) were DELETED
    # because the vocabulary made them unreachable — REPORT §5 records that, and
    # measured: with `_one_declared_value` removed this pair reads
    # `('substitution', …)`, i.e. nothing else refuses it.
    ("we shipped it to staging", "we shipped them to staging",
     "a PRONOUN is not a value — the referent is what changed, and the declared "
     "vocabulary carries that (no pronoun is a member)"),
    # ⛔ The carriers that PIN the deploy template itself (`#15678` review of
    # the fix, measured): the ARITY (`content_count == 3`) and the deploy-VERB cue.
    # Adding `is green` makes a three-content-token predication a four-token
    # clause, so only the arity refuses it. `Kestrel appears in staging` passes the
    # arity bound and TWO guards still refuse it — `in` is not a deploy
    # preposition and `appears` is not a deploy verb — so no single mutation
    # admits it (measured at `#15678`'s re-review: admitting `in` alone leaves
    # BOTH `Kestrel appears in staging` and `… to staging` refused). The rows the
    # mutation table used to name
    # (`deploys to staging are green`, `the job runs in staging`) are refused by
    # the INDEX or the subject rule first and do not move.
    ("Kestrel deploys to staging is green",
     "Kestrel deploys to production is green",
     "a four-token clause: the arity bound alone refuses it"),
    ("Kestrel appears to staging", "Kestrel appears to production",
     "`appears` is not a deploy verb, and this pair clears the arity bound and "
     "the `to` requirement, so the deploy-VERB cue alone refuses it"),
    ("Kestrel appears in staging", "Kestrel appears in production",
     "refused by TWO guards — `in` is not a deploy preposition and `appears` is "
     "not a deploy verb — so no single mutation admits it"),
    ("Plover is owned by the Platform team",
     "Plover is owned by the Billing team",
     "a NAMED token is an ENTITY in the slot, not a value — again by the "
     "vocabulary, which has no named member"),
    # ⛔ And the ONE-TOKEN bound behind "one slot": a COUNT of differing tokens
    # admitted this pair while its two differences sit in two separate slots — two
    # facts about one frame, so closing the older claim terminalises a claim that is
    # still true. (There is no separate contiguity check to credit; see `TWO_SLOTS`.)
    ("we shipped the blue box to the east hub",
     "we shipped the red box to the west hub",
     "TWO slots differ — two claims, not one value in two"),
    # ⛔ A clitic swallows the modal that would show the pair is not one claim
    # negated: the body half drops the clitic whole, so "mustn't ship" and "ship"
    # have the SAME body and `_polarity_flip` closed the deontic claim against a
    # descriptive one. The FIRST row below reads `negation` without
    # `_modal_markers` (measured at this head: delete the guard and it flips);
    # the second is now ALSO refused by the frame rule — `the/be` against
    # `the/is` — so it stays a true negative with or without the modal guard
    # (measured; at `0adbe176b` it was the modal guard that refused it).
    ("we mustn't ship the build", "we ship the build",
     "a clitic MODAL negation is not the negation of the bare predicate"),
    ("the token mustn't be logged", "the token is logged",
     "the modal the clitic absorbed is the operator, and it is not negated here"),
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
    # ⛔ ... and the DETERMINER-headed modifier the subject test accepted until
    # `#15678` review P1: `the` is a determiner, so "the <X> deploys" read as a
    # predication with a common-noun subject — but X is an ATTRIBUTIVE modifier
    # here and the two are two SETS of deploys, both true of one environment pair.
    # No POS data separates the two shapes, so the branch fails closed and these
    # rows are its carrier: restoring the determiner check in `_heads_a_subject`
    # reds every one. (The `_DETERMINERS` list that check consulted is gone — it had
    # no other reader — so the carrier is named by the branch, not by a symbol that
    # no longer exists.)
    ("the nightly deploys to staging", "the nightly deploys to production",
     "ATTRIBUTIVE modifier behind a determiner — two sets of deploys"),
    ("the latest deploys to staging", "the latest deploys to production",
     "an attributive modifier with no participle suffix at all"),
    ("the failed deploys to staging", "the failed deploys to production",
     "a participle: attributive, not a subject"),
    ("the team deploys to staging", "the team deploys to production",
     "the stated COST of the fail-closed branch: a genuine subject, refused"),
    # ⛔ ... and the POSSESSIVE-CLITIC determiner, which is a SEPARATE refusal and
    # needs its own carrier (`#15678` review of this fix, measured): restoring
    # only `determiner_raw.endswith(("'s", …)) -> True` left the whole suite green
    # while these two pairs flipped back to `substitution`. They are reachable
    # because `_frame_and_content` classifies by `any(c.isdigit() for c in ident)`
    # — a DIGIT-BEARING token is FRAME, so its surface can carry the clitic.
    ("the 1990's release deploys to staging",
     "the 1990's release deploys to production",
     "a digit-bearing frame token carries the clitic — two SETS of releases"),
    ("1's team deploys to staging", "1's team deploys to production",
     "the same shape with a one-digit token: two SETS of teams"),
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
    # ⛔ ... a POSSESSIVE-HEADED deploy NOUN PHRASE, which the three-token
    # template read as `<subject> <verb> <target>` because the apostrophe strip
    # had already erased the only difference (review cycle 8 P0, measured): each
    # `X's deploys` / `our release` / `all deploys` names WHICH SET, and two
    # sets are both real.
    ("the team's deploys to staging", "the team's deploys to production",
     "two SETS of deploys, both real"),
    ("all deploys to staging", "all deploys to production",
     "a quantifier makes `deploys` the head of a noun phrase"),
    ("our release to staging", "our release to production",
     "a possessive determiner does the same"),
    ("Kestrel's release to staging", "Kestrel's release to production",
     "a possessive clitic does the same"),
    # ⛔ ... and a deploy MODIFIER in the subject slot (review cycle 10 P2,
    # measured): the template cannot tell `Kestrel deploys` from `nightly
    # deploys`, and `a Kestrel release` is two sets of releases.
    ("nightly deploys to staging", "nightly deploys to production",
     "an attributive modifier, not a subject: two sets of deploys"),
    ("canary releases to staging", "canary releases to production",
     "the same shape with another modifier"),
    ("a Kestrel release to staging", "a Kestrel release to production",
     "a DETERMINER + NAME + noun is not `<subject> <verb>`"),
    ("the Kestrel release to staging", "the Kestrel release to production",
     "the same with a definite article"),
    # ⛔ ... and a BARE attributive STATE pole at arity 2, which the
    # second-content-token arm admitted because an adjective and a participle
    # look alike there (review cycle 8 P1, measured): the present members and
    # the absent members are two overlapping subsets.
    ("the students present", "the students absent",
     "two overlapping subsets of one class"),
    ("the members present", "the members absent",
     "the same shape without a proper name in it"),
    # ⛔ ... and the class the SUBJECT guard let through: the subject token is
    # SHARED, but it is an existential or partitive QUANTIFIER, so the predicate
    # is scoped over a SUBSET and both claims hold of one world at once. The
    # guard compares the first content token for EQUALITY, which these pass —
    # the quantifier IS the subject. Each row below was measured as
    # `('substitution', …)` BEFORE its guard existed, and each flips back when
    # that guard alone is deleted (per row: the single-word guard for the block
    # below, the partitive phrase table for the next block, the multiplicative
    # table for `dozen`). Universal quantifiers are NOT here on purpose:
    # `every node is online` / `… offline` cannot both hold, so that pair is a
    # real correction and keeps closing. ⚠️ The sets are FINITE and the residual
    # is stated in `REPORT.md` §6.12: `a number of` / `the bulk of` /
    # `a share of` are partitive too and still close.
    ("some tests are passing", "some tests are failing",
     "a subset can be passing and failing at once"),
    ("several features are enabled", "several features are disabled",
     "a subset can be enabled and disabled at once"),
    ("many replicas are active", "many replicas are inactive",
     "a subset can be active and inactive at once"),
    ("few services are available", "few services are unavailable",
     "a subset can be available and unavailable at once"),
    # ... the PARTITIVE PHRASES (`<quantifier> of|the …`), which are the same
    # scope in two words. The second token is what keeps an ORDINAL a value
    # change: `the third stage is enabled` / `… disabled` still closes.
    ("half the tests are passing", "half the tests are failing",
     "half the tests can be passing and failing at once"),
    ("a third of replicas are active", "a third of replicas are inactive",
     "a third can be active and inactive at once"),
    ("a portion of the fleet is active", "a portion of the fleet is inactive",
     "a portion can be active and inactive at once"),
    ("a fraction of nodes are online", "a fraction of nodes are offline",
     "a fraction can be online and offline at once"),
    # ... and the MULTIPLICATIVE quantifier, which precedes its noun directly.
    ("a dozen services are enabled", "a dozen services are disabled",
     "a dozen services can be enabled and disabled at once"),
    # ⛔ ... ANYWHERE in the claim, not only in its subject (#15678 review at
    # `5b2dceaa81`). The first cut read the subject token only, so a quantifier in
    # the OBJECT, or one behind a multi-word subject head (`at least some …`,
    # whose first content token is `least`) never reached the guard and the pair
    # closed. Deleting the all-content-token scan reds these four AND every row
    # whose only quantifier coverage is that same scan — the single-word
    # `COEXISTING_ATTRIBUTES` rows, the `a dozen services …` row, the quantifier
    # `NEGATION_SCOPE` pair and the `ISOLATING` quantifier row (measured).
    ("Kestrel servers run in some regions",
     "Kestrel servers do not run in some regions",
     "the quantifier is in the OBJECT: some run and some do not"),
    ("at least some tests are passing", "at least some tests are failing",
     "the subject's first content token is `least`, not the quantifier"),
    ("the servers run in some regions",
     "the servers do not run in some regions",
     "a definite plural subject with a quantified object"),
    ("at least some servers are online", "at least some servers are offline",
     "`at least` puts a content word between the subject and its quantifier"),
    # ⛔ ... and the DEPLOY PREPOSITION, which is not a target marker unless it is
    # `to` (#15678 review at `5afd9f2369`). `in` says WHERE the deploys happen and
    # `from` says where they come from, so a pipeline deploying in both
    # environments — or from either — makes BOTH claims true and the older one
    # must not close. Restoring either to `_DEPLOY_PREPOSITIONS` reds its row.
    ("Kestrel deploys in staging", "Kestrel deploys in production",
     "`in` is where the deploys happen, not the one target they have"),
    ("Kestrel deploys from staging", "Kestrel deploys from production",
     "`from` is the deploy's SOURCE; a pipeline can deploy from either"),
    ("we deploy in staging", "we deploy in production",
     "the same shape with a pronoun subject"),
    # ⛔ ... and a PARTITIVE behind a preceding content token (#15678 review at
    # `4225f42a33`). Both partitive branches read `tokens[0]`, so one adjective or
    # ordinal in front hid a DECLARED member: 40% online and 60% offline satisfies
    # "a large part is online" AND "... offline". Restoring the subject-indexed
    # read reds these four.
    ("a large part of the fleet is online", "a large part of the fleet is offline",
     "a subset can be online and offline at once, whatever precedes `part`"),
    ("a small portion of the fleet is online",
     "a small portion of the fleet is offline",
     "the same for `portion` behind an adjective"),
    ("the first half of the fleet is online", "the first half of the fleet is offline",
     "an ORDINAL in front of a declared partitive phrase"),
    ("a large fraction of the fleet is online",
     "a large fraction of the fleet is offline",
     "the same for `fraction`"),
]

#: Two INDEPENDENT changes in two slots is at least two value changes, not one
#: slot with one value. The first two are the shapes the review measured as
#: accepted while the arm bounded only the COUNT of differing tokens; the third
#: is the same shape with both differing tokens drawn from ONE declared pair, so
#: it pins that a pair made entirely of declared values does not escape the bound
#: either. The LAST row is the one-slot bound's CARRIER and the only one: two
#: independent UNIT changes clear the position rules and `_one_declared_value`
#: (both pairs differ inside `_UNIT_WORDS`), so deleting `len(offsets) != 1` reads
#: that pair as `substitution` and reddens this row alone (measured).
#: ⚠️ None of these rows isolates a CONTIGUITY check, because the arm has none —
#: a slot is one token by construction and the bound is the whole of the rule
#: (`#15678` review cycles 7 and 9). The third row is not that bound's carrier:
#: it is refused by the bound AND, independently, by the position-scoped
#: vocabulary rule, so no single deletion flips it (measured).
TWO_SLOTS = [
    ("we ship red parcels on fridays", "we ship blue parcels on mondays",
     "two content offsets with an unchanged token between them"),
    ("the turbine spins fast in winter", "the turbine spins slow in summer",
     "two content offsets, not one slot"),
    ("the cache is enabled and the queue is enabled",
     "the cache is disabled and the queue is disabled",
     "the same declared pair twice — refused by the one-slot bound"),
    ("the window is 30 days and the grace is 2 months",
     "the window is 30 weeks and the grace is 2 years",
     "two UNIT values in two slots — refused by the ONE-TOKEN bound alone"),
]

#: Pairs whose only refusal is ONE structural guard, so each guard has a case it
#: is the sole reason for. ⚠️ These exist because the vocabulary guard now
#: refuses the OLD carriers (`Alice approved the plan`, the modal hedge,
#: `re-sign`/`resign`) first: those rows are still true negatives, but they no
#: longer DISCRIMINATE the guard they were written for (`#15678` review cycle 2,
#: measured — disabling the subject, exchange and spelling guards together left
#: the file green). Each row here flips to `substitution` when its guard alone is
#: deleted, and no OTHER guard's row flips. The rows that guard also protects in
#: `COEXISTING_ATTRIBUTES` do flip with it — which is exactly why they are not
#: carriers here.
#: ⚠️ The `spelling` carrier moved with `#15678`'s second review: `we deploy to
#: pre-prod` / `preprod` is refused by the deploy IDENTITY map before the
#: spelling check is reached, so it no longer discriminated `_canon_token` and is
#: a plain negative now. "the flag is enabled" / "the flag is en-abled" does:
#: measured, deleting the spelling check alone flips it and nothing else.
ISOLATING = [
    ("subject", "30 days is the retention window",
     "30 weeks is the retention window",
     "the first content token IS the value — a changed subject, refused by "
     "the positional guard alone"),
    ("exchange", "the flag is on and the flag is on",
     "the flag is on and the flag is off",
     "a token BOTH sides hold changing where it appears twice — the exclusivity "
     "guard alone refuses it. ⛔ `we ship in 30 days to 30 weeks` / `… reversed` "
     "is NOT its carrier: that pair has two differing offsets, so the ONE-TOKEN "
     "bound refuses it first (`#15678` review of this fix, measured)"),
    ("canon", "the flag is enabled", "the flag is en-abled",
     "one CANON in two spellings, and the only pair the spelling check alone "
     "refuses (measured, `#15678` review of this fix): `we deploy to pre-prod` / "
     "`preprod` moved to the negative list, because the deploy IDENTITY map "
     "refuses it first"),
    # ⛔ THE DEPLOY PREPOSITIONS, which had no carrier at all until this review
    # (measured: `Kestrel deploys at staging` appears nowhere but `REPORT.md`, and
    # deleting `and (self.before or "") in _DEPLOY_PREPOSITIONS` reddened
    # nothing — while the pair DOES flip). `at` is not a declared preposition.
    ("deploy preposition", "Kestrel deploys at staging",
     "Kestrel deploys at production",
     "a preposition outside the declared set is not a deploy predication — "
     "deleting that requirement admits this pair"),
    ("possessive head", "Kestrel's release to staging",
     "Kestrel's release to production",
     "the deploy template cannot see a possessive once the apostrophe is "
     "stripped, so the SURFACE predecessor is the only refusal left — and no "
     "DETERMINER is present here, which is what makes this pair the check's "
     "carrier: `the team's deploys …` used to be it and is now refused by the "
     "determiner branch as well (measured: deleting the surface check leaves "
     "that row green and reds this one and `our release …`)"),
    ("attributive pole", "the students present", "the students absent",
     "`content_index == 1` alone cannot tell an adjective (needs its copula) "
     "from a participle (heads its own predicate)"),
    ("deploy identity", "Kestrel deploys to prod",
     "Kestrel deploys to production",
     "one environment in two spellings — the identity map alone refuses it "
     "(`prod` is a declared target, so the vocabulary guard passes)"),
    ("quantifier", "some tests are passing", "some tests are failing",
     "an existential subject — the quantifier guard alone refuses it "
     "(`passing`/`failing` is a declared pole pair, so the vocabulary guard "
     "passes)"),
    ("deploy subject", "nightly deploys to staging",
     "nightly deploys to production",
     "one token separates a SUBJECT (`Kestrel deploys`) from a MODIFIER of the "
     "deploy noun, so the subject-shape rule is the only refusal left"),
    ("partitive", "half the tests are passing", "half the tests are failing",
     "a partitive PHRASE — the phrase table alone refuses it, and deleting the "
     "branch flips this row and every `COEXISTING_ATTRIBUTES` row whose only "
     "coverage is that branch (`half`, `a third of`, `a fraction of`, and the "
     "adjective/ordinal forms `a large fraction of the fleet`, `the first half "
     "of the fleet`; `a portion of` belongs to the `_PARTITIVE_NOUNS` branch, "
     "measured)"),
    # ── the SUBORDINATE-CLAUSE boundary on the substitution arm (#15678 review
    # cycle 5). One carrier per subordinator shape, each refused by
    # `_first_subordinator_index` ALONE: the pole pair is declared (so the
    # vocabulary guard passes), nothing is exchanged, and the frame and subject
    # agree — without the boundary these close as `UPDATE` and stamp an
    # un-supersedeable `CORRECTS` (`REPORT.md` §6 item 26). Measured on the
    # pre-fix head `3100b54`: each returned `('substitution', …)`.
    ("subordinate/causal",
     "the alert fires because the cache is enabled",
     "the alert fires because the cache is disabled",
     "a CAUSAL subordinate clause — the alert is raised on BOTH transitions"),
    ("subordinate/temporal",
     "we paged since the queue was enabled",
     "we paged since the queue was disabled",
     "a TEMPORAL subordinator (`since`) that is not a condition marker"),
    ("subordinate/concessive",
     "it held although the cache was enabled",
     "it held although the cache was disabled",
     "a CONCESSIVE clause asserts nothing either way"),
    ("subordinate/after",
     "the pipeline promotes after the gate is enabled",
     "the pipeline promotes after the gate is disabled",
     "`after` is a subordinator and NOT a condition marker, so only this "
     "boundary refuses it"),
    # ⛔ THE PROXY'S RESIDUAL, pinned so it cannot widen silently. The boundary is a
    # POSITION, not a parse: in a FRONTED subordinate clause the main clause FOLLOWS
    # the marker, so a value that lives in the main clause sits after the boundary and
    # is refused. That is the FAIL-CLOSED direction (a missed `UPDATE`, the class
    # items 5, 6 and 19 accept), NOT a refusal this arm claims as correct —
    # `REPORT.md` §6 item 26 states it as the cost of the positional read. Pinned here
    # so a future narrowing of the guard has to red this row and argue with it.
    ("fronted subordinate (FAIL-CLOSED residual)",
     "after the deploy the gate is enabled",
     "after the deploy the gate is disabled",
     "a FRONTED subordinate clause puts the main clause AFTER the marker, so the "
     "positional boundary refuses a value that is really in the main clause — a "
     "missed `UPDATE`, never a false close"),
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
    ("some tests are passing", "some tests are not passing",
     "a quantified subject: some are and some are not — both are true"),
    ("many replicas are healthy", "many replicas are not healthy",
     "the same subset scope on the negation arm"),
]

#: The two NEGATION-arm rules that had NO carrier until the review of the fix
#: measured one (`#15678`). ⛔ The two rules are reached differently, and the
#: difference is the point: in the CONTRASTIVE position only a FUSED negator
#: ISOLATES the rule — a spelled `not` there follows `but`, which is neither a
#: modal nor an auxiliary, so rule (a) of `_negates_a_modifier` refuses it too
#: (the branch inside `_negator_scope_ok` refuses it first, and rule (a), which
#: is evaluated later, refuses it again), which is why that pair moves under
#: neither deletion; while the OCCURRENCE rule's carrier spells both negators
#: after an AUXILIARY (`is`), which rule (a) allows. These are the shapes that red
#: when the rule alone is deleted (measured: each becomes `negation`).
NEGATION_ARM_RULES = [
    ("the flag is set but is armed", "the flag is set but isn't armed",
     "the CONTRASTIVE-coordinator rule alone: a fused negator after `but`"),
    ("the flag is set and the cache is armed",
     "the flag is not set and the cache is not armed",
     "the NEGATOR-OCCURRENCE rule alone: two negators, bodies and frames equal"),
]


@pytest.mark.parametrize(("prior", "candidate", "why"), NEGATION_ARM_RULES)
def test_a_negation_arm_rule_that_needs_a_carrier_has_one(prior, candidate, why):
    """One carrier per negation-arm rule, refused by THAT rule alone.

    Deleting the named rule flips its pair to `negation` (measured), which is the
    direction this arm can move in — a polarity question can never become a
    `substitution`, so the rows red on `ADD` and on `_value_slot is None`.

    ⛔ The OCCURRENCE rule now reds TWO rows, not one: deleting it leaves this
    row refused and ALSO un-refuses the exchange pair in
    `test_a_shape_the_slot_read_does_not_explain_stays_two_rivals` (`the cache is
    not the problem, the lock is` / `… the lock is not`), because the redundant
    `bool(neg_a) == bool(neg_b)` check that used to refuse that pair first is
    gone (`2 failed, 236 passed`). The CONTRASTIVE rule still reds exactly its
    own row (`1 failed, 237 passed`).
    """
    from tortoise import extractor_v2 as v2

    assert v2._value_slot(prior, candidate)[0] is None, why
    assert _decide(prior, candidate).decision == "ADD", why


#: The NEGATION arm's own position rules (`#15678` review cycle 9 P0). The arm
#: compares BODIES, and a body is a bag of content tokens in order, so it cannot
#: see that the negated element is a MODIFIER rather than the predication: every
#: row here closed and every one is two claims true at once. The first row is the
#: ISOLATING case for the FIRST rule (a standalone negator after a content noun);
#: the third is the isolating case for the SECOND (a negated pole with a content
#: token after it, which the copula rule cannot catch).
NEGATOR_ON_A_MODIFIER = [
    ("we graded the students present", "we graded the students not present",
     "a negator after a content NOUN scopes a post-nominal modifier"),
    ("the tickets valid for the show were sold",
     "the tickets not valid for the show were sold",
     "the same shape inside a subject noun phrase"),
    ("the students who were present were graded",
     "the students who were not present were graded",
     "the negated POLE has a content token after it — attributive"),
    ("we notified the users on the paid plan",
     "we notified the users not on the paid plan",
     "two disjoint user sets"),
    ("the team's release to staging", "the team's release not to staging",
     "a possessive noun phrase, reached through the negation arm"),
    # ⛔ `on` is a state pole AND a preposition, and the first cut exempted it
    # outright — which reopened the class on that one token (review cycle 10 P0).
    ("the users who were on the paid plan were billed",
     "the users who were not on the paid plan were billed",
     "`on the paid plan` is a POLE plus an adjunct here, not a PP complement"),
    ("the flag is on for admins", "the flag is not on for admins",
     "a pole followed by an adjunct: the parallel of `not enabled for admins`"),
    # ⛔ ... and a SPACED CLOCK used to shift every content position, because the
    # arm mixed the raw and the canonicalised token sequences (review cycle 10 P0).
    ("at 6 pm we graded the students present",
     "at 6 pm we graded the students not present",
     "the rule must survive a token the clock canonicaliser fuses"),
]

#: A negator plus a FRAME change is not one claim negated, and the arm read no
#: frame at all until `_frames_agree_modulo_the_negator` (`#15678` review cycle
#: 10 P0): the body half drops every `_CONTENT_STOPWORDS` token, NINE of the
#: declared prepositions among them, so these shared a body and closed — each
#: pair is two claims that are true at once.
NEGATOR_PLUS_A_FRAME_CHANGE = [
    ("the data is in the table", "the data is not from the table",
     "`in` and `from` are both stopwords, so the body loses the difference"),
    ("the leak is in the cache", "the leak is not from the cache",
     "same shape, a different frame preposition"),
    ("the fee is for the courier", "the fee is not from the courier",
     "`for` against `from` — two attributions, both true"),
]

#: The other half of that guard: do-SUPPORT carries the negator and nothing
#: else, so it is NOT a frame difference. Without these the frame comparison
#: would refuse every ordinary "we do not ship" negation (a missed UPDATE),
#: which is the cost the guard has to not pay.
NEGATION_WITH_DO_SUPPORT = [
    ("we ship to staging", "we do not ship to staging"),
    ("we block the deploy", "we do not block the deploy"),
    ("we deploy at night", "we do not deploy at night"),
]

#: Main-clause negations the arm MUST still flip — the narrowings above are
#: `not`-only and copula-aware, and these are the shapes that measured them
#: wrong when they were not (review cycle 10: `never` was read as a modifier, and
#: a spaced clock disabled the modifier rule's own position read).
NEGATION_STILL_FLIPS = [
    # ⛔ A copula between the subject and `never` keeps these flipping, because
    # rule (a) only fires when the token BEFORE the negator is a CONTENT token and
    # an island's `is` is frame — so these are not the accepted-cost class.
    ("the window is never free on weekdays", "the window is free on weekdays"),
    ("timeout is not on macOS", "timeout is on macOS"),
    ("the light is not on", "the light is on"),
    ("we meet at 6 pm and the flag is not enabled",
     "we meet at 6 pm and the flag is enabled"),
]

#: THE ACCEPTED COST of closing the `never`/`without` spelling gap, pinned so it
#: cannot be mistaken for working behaviour. A `never` that sits directly after a
#: subject noun (no copula between) is read by rule (a) as a noun-phrase modifier
#: and REFUSES — a missed `UPDATE` on a shape a perfected read would close. It is
#: taken deliberately: the same position rule is what stops `we notified the users
#: never verified` from closing a live claim, and the two are not separable with
#: the lexical knowledge this module has (no POS/lemma layer). The module declares
#: the direction — "a missed `UPDATE`, never a false `CORRECTS`" — and a false
#: close is unrecoverable (`apply_supersessions` has no un-supersede). Report §6
#: item 24 states this cost; the POS resolution is a follow-up, not a guard tweak.
NEGATOR_MODIFIER_FAIL_CLOSED = [
    ("the nightly build never fails", "the nightly build fails"),
    ("the cache never expires", "the cache expires"),
    # ⛔ The cost is NOT pole-scoped, and these two rows are the classes that were
    # regressed by the uniform rule and left UNDECLARED until a review measured
    # them: a PRONOUN subject, and `no` as an OBJECT determiner after a verb.
    # Rule (a) refuses whenever a non-fused negator's predecessor is anything but
    # a modal or an auxiliary, so both refuse. ⛔ No corpus count is stated here:
    # the population moves every time a round adds a carrier, and a count of a run
    # that is not in this repo cannot be re-measured by anyone reading it
    # (REPORT.md's own ruling — cite the run, not the table).
    ("we never restarted the node", "we restarted the node"),
    ("we found no errors", "we found errors"),
    ("the audit never fails", "the audit fails"),
    # ⛔ The class rule is a STRICT SUPERSET of what a predicate negator can
    # follow, so a FRAME stopword predecessor refuses too: `then` is neither a
    # modal nor an auxiliary, and no POS layer separates it from a noun. This is
    # a lost `UPDATE` (fail-closed), and it is pinned rather than implied.
    ("we deploy then verify the build", "we deploy then not verify the build"),
    # The DETERMINER / PREPOSITION / CONJUNCTION / NUMERAL predecessors each take
    # this same cost: a negator after one of them refuses even when it IS negating
    # the predication. Each exists because it was a FALSE CLOSE without it
    # (`we billed the not verified users`, the `of not shipping` frame,
    # `sold and not refunded`, `two not verified users`). This row is the
    # conjunction class's loss, recorded so the trade is visible where it is taken.
    ("we ship to staging and to production",
     "we ship to staging and not to production"),
]


@pytest.mark.parametrize(("prior", "candidate"), NEGATOR_MODIFIER_FAIL_CLOSED)
def test_the_stated_cost_refuses_across_the_classes_it_actually_covers(
        prior, candidate):
    """The fail-closed side of the `never` trade, asserted rather than implied.

    The table is the STATED COST of rule (a), and its rows are the classes that
    cost reaches: a subject noun (`the cache never expires`), a PRONOUN subject
    (`we never restarted the node`), `no` as an object determiner (`we found no
    errors`) and a FRAME STOPWORD predecessor (`we deploy then not verify`). It is
    not "a bare subject noun" only — the earlier name said so, and would have told
    a reader that three of its own rows did not belong.

    These are MISSED `UPDATE`s: both spellings of the pair are contradictory and a
    perfected read would close them. They are pinned as refusals so that nobody
    "fixes" them later by re-widening rule (a) without re-opening the false close
    this position rule exists to stop (`we notified the users never verified`).
    """
    from tortoise import extractor_v2 as v2

    assert v2._value_slot(prior, candidate)[0] is None
    assert _decide(prior, candidate).decision == "ADD"
    assert not v2.fold_allowed(prior, candidate)

@pytest.mark.parametrize(("prior", "candidate"), NEGATION_STILL_FLIPS)
def test_an_ordinary_main_clause_negation_still_flips(prior, candidate):
    """The negation arm's narrowings must not eat the ordinary cases.

    Rule (a) is a POSITION rule over EVERY spelling — a predicate negator follows
    a modal, an auxiliary, or nothing — and the rows in
    `NEGATOR_MODIFIER_FAIL_CLOSED` are the stated cost of that width. It is not
    the `not` rule; the claims that said so were measured false (`#15678` review,
    and the same stale sentence sat in `probe.py`). Rule (b) exempts a PREPOSITION
    whose object follows it directly ("not on macOS"), because that is a PP
    complement rather than a pole with an adjunct. Both narrowings were measured
    wrong when they were written the other way (`#15678` review cycle 10).
    """
    from tortoise import extractor_v2 as v2

    assert v2._value_slot(prior, candidate)[0] == "negation"
    assert _decide(prior, candidate).decision == "UPDATE"


#: The negation arm still flips a claim whose SUBJECT happens to be a word that
#: is also a reporting verb: a copula between the word and the next content token
#: makes it the SUBJECT, not a reported clause (`_is_reported`). Before this
#: narrowing every one of these was silently disabled (`#15678` review cycle 9).
NEGATION_WITH_A_NOUN_SUBJECT = [
    ("the list is not empty", "the list is empty"),
    ("the record is not complete", "the record is complete"),
    ("the note is not ready", "the note is ready"),
    ("the document is not signed", "the document is signed"),
    ("the estimate is not final", "the estimate is final"),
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
    """Every measured shape resolves, and none of them can be FUSED.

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

    ⛔ The mutant this reddens: delete the `_one_declared_value` call and MOST of
    these rows become `UPDATE`. The ones that do NOT are named by the guard that
    still refuses them, not by a count: REPORTED SPEECH and quotation (which read
    the claim before any vocabulary does), the QUANTIFIER/PARTITIVE guard (`some`,
    `several`, `many`, `few`, `a dozen`, `a third of`, `a portion of`,
    `a fraction of`, `a large part`, `the first half`, `a large fraction`, and the
    OBJECT-position rows), the first-content-token SUBJECT guard (`the staging
    area is clean`, `the open questions were answered`), and the ONE-TOKEN bound
    (`a plan includes a free trial` / `… a support tier`). ⛔ An earlier cut of
    this docstring named "an attributive pole" and "the fused-modal rule": the
    pole rule lives INSIDE the call being deleted (so `jira tracks the open
    issues` does flip), and `_modal_markers` is empty for all of these rows. A
    count was written here twice and went stale twice; the guards are stable, the
    population is not.
    """
    from tortoise import extractor_v2 as v2

    assert v2._value_slot(prior, candidate)[0] is None, why
    d = _decide(prior, candidate, entity=prior.split()[0].lower())
    assert d.decision == "ADD", (why, d.decision)
    assert not v2.fold_allowed(prior, candidate), why


@pytest.mark.parametrize(("prior", "candidate", "why"), TWO_SLOTS)
def test_two_changes_is_not_one_slot(prior, candidate, why):
    """A contiguous-slot read, not a count of differing tokens.

    The arm's contract is "ONE contiguous slot"; bounding only the NUMBER of
    differing tokens accepted two changes in two slots as a single value swap
    (review P1 — measured, both rows). ⛔ The third row is NOT an isolating case
    for a contiguity check, and this test must not claim one: the arm has no such
    check — a slot is ONE token by construction, and `len(offsets) != 1` is the
    whole of that rule. With the bound neutralised the third row is still refused
    by the position-scoped vocabulary rule (measured), so no single guard's
    deletion flips it; the LAST row is the bound's carrier, and the only one —
    delete the bound and only that row flips, to `substitution` (measured).
    `REPORT.md` §5 carries that mutation row with the same carrier.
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
            content_after=None, index=2, count=3, before_three_raw="kestrel",
            before_three_determiner_raw=None, head_is_name=True):
        """A `_SlotContext` built by hand, for the predicate's own unit tests.

        ``deploy_predication`` (the property the deploy branch reads) is
        ``count == 3 and index == 2`` plus the predecessor chain, so the
        defaults describe the target of `<subject> <verb> <target>`. The
        SURFACE predecessor defaults to a bare NAME (`kestrel`), which is the
        shape a real subject has; a possessive clitic there is what the cycle-8
        P0 guard refuses.
        """
        return v2._SlotContext(
            before=before, before_that=before_that,
            before_three_raw=before_three_raw,
            before_three_determiner_raw=before_three_determiner_raw,
            head_is_name=head_is_name,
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
        "the HELPER is case-sensitive by contract — a capitalised token is not a "
        "member here. It is NOT an end-to-end claim: the pipeline compares "
        "`_guard_token_seq` output, which is lowercased, so `Kestrel deploys to "
        "Staging` / `… Production` DOES read a slot through the real ladder "
        "(measured, `#15678` review cycle 10) — and should, because the two are "
        "different environments, not one word in two spellings")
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
        before="is", before_that=None, before_three_raw=None,
        before_three_determiner_raw=None, head_is_name=False,
        content_index=2, content_count=3,
        followed_by_content=False, content_after=False,
        tail_names_a_time=False, content_before=True,
        tail_has_preposition=False)
    for pair in (v2._STATE_POLES + v2._OUTCOME_POLES):
        a, b = sorted(pair)
        assert v2._one_declared_value(((a, predicated, b, predicated),)), (a, b)
    env = v2._SlotContext(
        before="to", before_that="deploys", before_three_raw="kestrel",
        before_three_determiner_raw=None, head_is_name=True,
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

    Shapes, named rather than numbered (the list grows and ordinals rot): the
    multi-word condition and the bare `when`/`if` rows, where `_condition_markers`
    compares EQUAL on both sides so only the negator's POSITION distinguishes
    them; the TEMPORAL subordinator row; the repeated negator a frozenset
    collapsed into one; the `not` that adds nothing to a `but`; and the
    quantified-subject rows. Every pair here is two claims, or one claim twice,
    and none of them is a correction.
    """
    from tortoise import extractor_v2 as v2

    assert v2._value_slot(prior, candidate)[0] is None, why
    assert _decide(prior, candidate).decision == "ADD", why
    assert not v2.fold_allowed(prior, candidate), why


@pytest.mark.parametrize(("prior", "candidate", "why"), NEGATOR_ON_A_MODIFIER)
def test_a_negator_that_scopes_a_modifier_is_not_a_polarity_flip(
        prior, candidate, why):
    """The negation arm reads POSITION too, not only the bodies (#15678 P0).

    The arm's whole read is "one side negates, the bodies are equal", and the
    bodies are equal for every row here — which is exactly why it closed them.
    Every pair here is two claims that can both be true: two groups of students,
    two sets of tickets, two sets of users, two releases. (No count: the list
    grows, and a number here went stale twice before it was deleted.)
    """
    from tortoise import extractor_v2 as v2

    assert v2._value_slot(prior, candidate)[0] is None, why
    assert v2._negates_a_modifier(candidate), why
    assert not v2._negates_a_modifier(prior), why
    assert _decide(prior, candidate).decision == "ADD", why
    assert not v2.fold_allowed(prior, candidate), why


@pytest.mark.parametrize(("prior", "candidate", "why"),
                         NEGATOR_PLUS_A_FRAME_CHANGE)
def test_a_negator_plus_a_frame_change_is_not_a_polarity_flip(
        prior, candidate, why):
    """The negation arm compares the FRAME too, not only the bodies.

    Both claims here can be true at once, so closing the older one as
    "corrected" terminates a live belief — the class this PR exists to refuse,
    reached through the OTHER arm (`#15678` review cycle 10 P0). The frame
    comparison is named directly, because that is the guard that refuses them
    and a future lane must not widen it on a hunch.
    """
    from tortoise import extractor_v2 as v2

    assert v2._value_slot(prior, candidate)[0] is None, why
    assert not v2._frames_agree_modulo_the_negator(prior, candidate), why
    assert _decide(prior, candidate).decision == "ADD", why
    assert not v2.fold_allowed(prior, candidate), why


@pytest.mark.parametrize(("prior", "candidate"), NEGATION_WITH_DO_SUPPORT)
def test_do_support_is_not_a_frame_change(prior, candidate):
    """`do`/`does` exist to carry a negator and carry no value.

    The frame comparison tolerates exactly one insertion besides the negator:
    a do-SUPPORT auxiliary immediately followed by a standalone negator. Without
    that, the guard refuses every ordinary negated predicate, and the three rows
    below are exactly what pins it: `probe.py`'s negation positives all
    spell the negator without do-support, so NONE of them reddens (measured —
    the tolerance's only carriers are these rows). A copula is NOT tolerated on
    the same terms: `is` against `was` is a tense difference and keeps
    refusing. `did` is NOT tolerated for that same reason — see
    `DO_SUPPORT_IGNORES_TENSE`.

    ⚠️ Every row keeps the verb BARE on both sides (`ship` / `do not ship`), and
    that is the limit rather than a detail: `blocks` against `does not block` is
    a do-support insertion AND a verb-form change, so the bodies differ and the
    pair is refused by the body comparison — measured, that shape reads no slot.
    """
    from tortoise import extractor_v2 as v2

    assert v2._value_slot(prior, candidate)[0] == "negation"
    assert _decide(prior, candidate).decision == "UPDATE"


#: `did` is PAST tense, so it is not do-support for a tenseless/bare affirmative:
#: "we ship to staging" is a standing fact while "we did not ship to staging" is
#: one past event, and both are true at once. Read as support (as it was before
#: `#15678`'s review), the tolerance closed the live claim — the same false close
#: the copula arm (`is` against `was`) already refuses. Fail-closed: no slot, ADD.
DO_SUPPORT_IGNORES_TENSE = [
    ("we ship to staging", "we did not ship to staging"),
    ("they ship to staging", "they did not ship to staging"),
    ("we block the deploy", "we did not block the deploy"),
    ("we deploy at night", "we did not deploy at night"),
]


#: A POSSIBILITY modal is ◇, and ◇p ∧ ◇¬p is consistent — so "the deploy might
#: fail" and "the deploy might not fail" are true at the SAME instant and closing
#: the first terminalises a live belief. Measured at `#15678`'s review: every row
#: below read `negation` + UPDATE at `103d22f6`, because the guard compared the two
#: modal sets for EQUALITY only and therefore refused only a MISMATCH; on the merge
#: base there is no slot read at all, so the false close was introduced here.
#: `must`/`should` are in the positive table beside this one: obligation against
#: prohibition IS a contradiction and must keep closing.
POSSIBILITY_MODAL_NEGATION = [
    ("the deploy might fail", "the deploy might not fail"),
    ("the flag may be set", "the flag may not be set"),
    ("users may reset the password", "users may not reset the password"),
    ("the queue could drain", "the queue could not drain"),
    # `can` is the present of `could`, so it is the same ◇ — and leaving it out
    # split ONE pair by SPELLING: the spaced `can not` closed while `cannot` and
    # `can't` refused (`#15678` review). All three spellings are pinned in this
    # ONE table so the PARITY is what the test asserts, not one spelling.
    ("the flag can be set", "the flag can not be set"),
    ("the flag can be set", "the flag cannot be set"),
    ("the flag can be set", "the flag can't be set"),
    ("users can reset the password", "users can not reset the password"),
]

#: The modals whose negation IS the negation of the claim, kept in the SAME test
#: so the guard is checked in both directions: the possibility fix must not
#: swallow the deontic contradiction it sits beside.
CONTRADICTORY_MODAL_NEGATION = [
    ("the flag must be set", "the flag must not be set"),
    ("the server should restart", "the server should not restart"),
]


@pytest.mark.parametrize(("prior", "candidate"), POSSIBILITY_MODAL_NEGATION)
def test_a_negated_possibility_modal_does_not_close_the_claim(prior, candidate):
    """◇p and ◇¬p hold together, so neither corrects the other.

    This is the same failure the whole feature exists to avoid, reached through
    the modal arm: the older claim was terminalised with no un-supersede, on a
    reading where both claims are still true. The direction is fail-closed — a
    missed `UPDATE` — which is what makes refusing the right trade.
    """
    from tortoise import extractor_v2 as v2

    assert v2._value_slot(prior, candidate)[0] is None
    assert _decide(prior, candidate).decision == "ADD"
    assert not v2.fold_allowed(prior, candidate)


@pytest.mark.parametrize(("prior", "candidate"), CONTRADICTORY_MODAL_NEGATION)
def test_a_negated_obligation_modal_still_closes_the_claim(prior, candidate):
    """The possibility guard must not swallow a real contradiction.

    `must` against `must not` is obligation against prohibition: both cannot
    hold, so the pair genuinely corrects and must keep closing. Pinned beside the
    possibility rows so the guard is asserted in both directions rather than only
    where it refuses.
    """
    from tortoise import extractor_v2 as v2

    assert v2._value_slot(prior, candidate)[0] == "negation"
    assert _decide(prior, candidate).decision == "UPDATE"
    assert not v2.fold_allowed(prior, candidate)


@pytest.mark.parametrize(("prior", "candidate"), DO_SUPPORT_IGNORES_TENSE)
def test_past_tense_do_support_is_a_tense_change_and_keeps_refusing(prior,
                                                                    candidate):
    """A `did` negation must not close a bare present claim.

    Measured at `#15678`'s review: with `did` in `_DO_SUPPORT` all four rows read
    `negation` + `UPDATE`, closing a claim that is still true, and the merge base
    had no slot read at all — so the false close was introduced here. The copula
    arm's own docstring states the rule this row now follows: a tense difference
    is not a support token, and it must keep refusing.

    The honest past-tense flip is unaffected: `we did ship` / `we did not ship`
    carries `did` on BOTH sides, so it cancels out and needs no tolerance.
    """
    from tortoise import extractor_v2 as v2

    assert v2._value_slot(prior, candidate)[0] is None
    assert _decide(prior, candidate).decision == "ADD"
    assert not v2.fold_allowed(prior, candidate)


#: A CLITIC negator fuses its auxiliary INTO the token, and `_frame_and_content`
#: classifies that fused token as CONTENT — so before the stem was restored the
#: auxiliary was compared NOWHERE and the contraction took a different branch from
#: its spelled-out twin: `we didn't ship to staging` closed `we ship to staging`
#: (UPDATE) while `we did not ship to staging` refused (ADD), measured at
#: `#15678`'s review of `ba6fc1aa62`. The two spellings are pinned in ONE table so
#: the PARITY is what the test asserts, not one spelling's behaviour.
CLITIC_NEGATION = [
    ("we ship to staging", "we didn't ship to staging", "ADD",
     "`did` is past tense; the standing claim is still true at the same time"),
    ("we did ship to staging", "we didn't ship to staging", "UPDATE",
     "both past — the auxiliary cancels and the pole is the only change"),
    ("we ship to staging", "we don't ship to staging", "UPDATE",
     "`do` IS do-support: same tense, one claim negated"),
    ("the flag is enabled", "the flag isn't enabled", "UPDATE",
     "a present copula negation is a genuine polarity flip"),
    ("the flag is enabled", "the flag wasn't enabled", "ADD",
     "`was` against `is` is a tense difference, as the copula arm states"),
    ("we should deploy", "we shouldn't deploy", "ADD",
     "a clitic MODAL stays refused by design (REPORT §6 item 10)"),
    ("the students who were present were graded",
     "the students who weren't present were graded", "ADD",
     "a negator inside a RELATIVE CLAUSE scopes the modifier, not the "
     "predication — the spelled `not` twin refuses too"),
    ("the users who were on the paid plan were billed",
     "the users who weren't on the paid plan were billed", "ADD",
     "same modifier scope behind a preposition"),
    ("the flag is on for admins", "the flag isn't on for admins", "ADD",
     "`on` heads a PP here; §6 item 17's documented miss, at parity with its "
     "spelled twin"),
    # ⛔ FAMILY B (`#15678` re-review at `103d22f697`): `did`/`is`/`was` are FRAME
    # words but `have`/`has`/`had` are CONTENT, so carrying every stem back into
    # the FRAME made the contraction's frame DISAGREE with the twin that spells
    # the auxiliary out, while the body had lost it. Each contraction below is
    # paired with its SPELLED-OUT twin, and the contraction used to read `ADD`
    # (no slot) while the twin read `UPDATE`.
    ("we have deployed to staging", "we have not deployed to staging", "UPDATE",
     "the spelled-out twin: one auxiliary, one pole negated"),
    ("we have deployed to staging", "we haven't deployed to staging", "UPDATE",
     "the clitic twin of the row above — `have` is CONTENT, so its stem must "
     "come back into the BODY and the contraction's SPELLING must be explained"),
    ("we had shipped the build", "we had not shipped the build", "UPDATE",
     "the spelled-out twin, past perfect"),
    ("we had shipped the build", "we hadn't shipped the build", "UPDATE",
     "the clitic twin of the row above"),
    ("the flag has been enabled", "the flag has not been enabled", "UPDATE",
     "the spelled-out twin, present perfect"),
    ("the flag has been enabled", "the flag hasn't been enabled", "UPDATE",
     "the clitic twin of the row above"),
]


@pytest.mark.parametrize(("prior", "candidate", "want", "why"),
                         CLITIC_NEGATION)
def test_a_clitic_is_judged_by_the_auxiliary_fused_inside_it(prior, candidate,
                                                             want, why):
    """A contraction must answer exactly as its spelled-out twin does.

    `_polarity_halves` used to drop the fused token whole and the frame never
    held it, so the auxiliary inside a clitic was read by NEITHER reader — the
    tense signal vanished. `_clitic_value_stems` now carries the stem back into
    the half its spelled-out twin keeps it in, and `_DO_SUPPORT` alone still
    decides whether that stem carries a value. Remove the stem restore and the
    first row closes; keep `did` in `_DO_SUPPORT` and it closes too (both
    measured).

    ⛔ THREE mutations red the FAMILY B rows below, each measured by editing one
    rule, running this file, and restoring the module byte-identically (`sha256`
    verified — `#15678` re-review at `103d22f697`): return every stem to the
    FRAME instead of the half its twin uses, drop the BODY carry-back, or drop
    the `_clitic_spelling_dims` explanation — and all three contractions refuse
    again. Every SPELLED-OUT twin stays green under all three, which is what
    makes the pair the carrier of the PARITY rather than of one spelling.
    """
    from tortoise import extractor_v2 as v2

    decision = _decide(prior, candidate).decision
    assert decision == want, f"{why}: got {decision}"
    assert (v2._value_slot(prior, candidate)[0] == "negation") \
        == (want == "UPDATE"), why
    assert not v2.fold_allowed(prior, candidate), why


#: ONE shape, every NEGATOR SPELLING — the answer must not depend on which word
#: carries the negation. `_negates_a_modifier`'s rule (b) finds the word a negator
#: scopes by scanning `content_pos`, and BOTH `not`-in-a-clause and a content-filed
#: `never`/`without` were mis-read: with the negation token included in that scan
#: the rule read the NEGATOR as its own scope, and since no negator is a value pole
#: (`_is_value_pole` over the whole marker set is empty) rule (b) was DEAD for them —
#: so the `never` spelling of a relative-clause negation CLOSED while its `not` and
#: `weren't` twins refused (measured end-to-end: the `never` spelling wrote a
#: supersession and terminalised the older claim; `#15678` review at `79e5269f7b6`).
NEGATOR_SPELLING_PARITY = [
    ("the students who were present were graded",
     "the students who were not present were graded", "ADD",
     "spelled `not` inside a relative clause scopes the modifier"),
    ("the students who were present were graded",
     "the students who weren't present were graded", "ADD",
     "the clitic spelling of the same shape"),
    ("the students who were present were graded",
     "the students who were never present were graded", "ADD",
     "the `never` spelling — a CONTENT token, so it needs the same skip"),
    ("the users who were on the paid plan were billed",
     "the users who were never on the paid plan were billed", "ADD",
     "same shape behind a preposition"),
    # ⛔ THE STATED COST of the skip, kept as a row so it cannot be mistaken for a
    # working case: a PRE-VERBAL `never` scopes the PREDICATE, so these two claims
    # are contradictory and a perfected read would CLOSE them. Rule (b) cannot tell
    # a relative clause from a main clause here, so it refuses — a missed `UPDATE`,
    # the fail-closed direction this module prefers over a false `CORRECTS`
    # (REPORT.md §6 item 24). ⛔ NOT pole-scoped: `the audit never fails on
    # weekends` REFUSES too (this line said it still flipped; measured false).
    ("the store is never open at night", "the store is open at night", "ADD",
     "ACCEPTED COST: a pre-verbal `never` over a declared pole refuses"),
    # The OTHER modifier shape: POST-NOMINAL, where the pole ENDS the claim, so
    # rule (b) cannot see it (it needs content AFTER the pole) and only rule (a)
    # can. Rule (a) was `not`-only, so the other spellings closed — the class the
    # "which word carries the negation" contract is named for.
    ("we reaped the nodes online", "we reaped the nodes never online", "ADD",
     "post-nominal `never` over a pole that ends the claim"),
    ("we quarantined the tests passing", "we quarantined the tests never passing",
     "ADD", "same shape, a different pole"),
    ("the nodes online", "the nodes without online", "ADD",
     "`without`, a third content-filed spelling"),
    # ⛔ The FOURTH gap: a post-nominal modifier whose scoped word is NOT a declared
    # pole. Every other row here uses a pole, so a pole-gated admission passed the
    # whole table while `we notified the users never verified` still CLOSED. The
    # rule now decides by POSITION for every non-fused negator, which is why the
    # pair below refuses; `tests` cannot tell a participle from a predicate, and
    # that is the stated residual (see `NEGATOR_MODIFIER_FAIL_CLOSED`).
    ("we notified the users verified", "we notified the users never verified",
     "ADD", "non-POLE modifier — the shape a pole gate could not reach"),
    ("we briefed the engineers hired", "we briefed the engineers never hired",
     "ADD", "same shape, a different participle"),
    ("we notified the users fully verified",
     "we notified the users never fully verified", "ADD",
     "an intervening adverb before the participle"),
    # ⛔ THE FIFTH gap, and the one that showed the predecessor test was the wrong
    # SHAPE: when the word before the negator is an ARTICLE or a PREPOSITION, both
    # it and the negator are FRAME tokens, so the content-predecessor test never
    # ran and the negator was read as predicative. `we billed the not verified
    # users` CLOSED while its hyphen twin refused. A predicate negator follows a
    # modal, an auxiliary, or nothing — so the test is now that CLASS (one
    # predicate over any non-modal, non-auxiliary predecessor), not a list of its
    # members: the enumerated `_DETERMINERS` + `_PREPOSITIONS` version that first
    # closed this gap still let a CONJUNCTION and then a NUMERAL through, which is
    # why the list shape was deleted rather than extended a third time.
    ("we billed the verified users", "we billed the not verified users", "ADD",
     "an attributive `not` after an ARTICLE"),
    ("we billed the verified users", "we billed the not-verified users", "ADD",
     "the hyphen twin of the same shape — the control that exposed the gap"),
    ("we archived a verified user", "we archived a not verified user", "ADD",
     "an attributive `not` after `a`"),
    ("the cost of shipping is high", "the cost of not shipping is high", "ADD",
     "a PREPOSITION precedes it — here `not` negates a gerund complement rather "
     "than an attributive modifier; it refuses because the predecessor class does"),
    ("we shipped the build with verified dependencies",
     "we shipped the build with not verified dependencies", "ADD",
     "a prepositional phrase whose object is a negated participle"),
    ("we billed the verified users", "we billed the never verified users",
     "ADD", "the content-filed spelling of the frame-predecessor shape"),
    # ⛔ THE EXISTENCE TEST IS THE POSITION, NOT THE CANONICAL FORM. `_canon_token`
    # strips non-word characters, so a SYMBOL predecessor canonicalises to `""`;
    # gating the class on a non-empty token skipped the guard on exactly those
    # positions and ADMITTED a close the enumerated rule refused (measured at the
    # review of this commit: `we billed % not verified users` went back to
    # `UPDATE`). Pinned so the truthiness shortcut cannot return.
    ("we billed % verified users", "we billed % not verified users", "ADD",
     "a SYMBOL predecessor — the position decides, its canonical form does not"),
    # ⛔ THE SIXTH gap, and the last predecessor class: a COORDINATING CONJUNCTION
    # (`and`, `or`, `nor`, `but`, `yet`) is a `_CONTENT_STOPWORDS` member, so it is a
    # FRAME token — not content, a determiner, or a preposition — and rule (b) needs
    # a pole. `sold and not refunded` closed while `valid and not open` refused.
    ("the tickets sold and refunded were counted",
     "the tickets sold and not refunded were counted", "ADD",
     "a coordinate post-nominal modifier after `and`"),
    ("the tickets sold and refunded were counted",
     "the tickets sold and never refunded were counted", "ADD",
     "same coordinate shape, content-filed spelling"),
    ("the tickets valid and open were sold",
     "the tickets valid and not signed were sold", "ADD",
     "coordination whose scoped word is not a pole"),
    # ⛔ THE SEVENTH class, found by sweeping predecessor vocabulary rather than
    # waiting for one example: a NUMERAL quantifies a noun phrase exactly as a
    # determiner does.
    ("we billed two verified users", "we billed two not verified users", "ADD",
     "an attributive `not` after a NUMERAL"),
    ("we billed 3 approved items", "we billed 3 not approved items", "ADD",
     "a digit numeral predecessor"),
]


@pytest.mark.parametrize(("prior", "candidate", "want", "why"),
                         NEGATOR_SPELLING_PARITY)
def test_one_shape_answers_the_same_for_every_negator_spelling(prior, candidate,
                                                              want, why):
    """Which word carries the negation must not change the decision.

    Dropping the negator's own position from `_negates_a_modifier`'s scope scan is
    keyed on `pos in content_pos` — the negator being ITSELF a content token — so
    a FUSED clitic and a content-filed `never`/`without` take one branch while
    `not`/`no` (frame tokens) are untouched. Key it on `fused` alone and the
    `never` spelling closes; keep `>=` and all three spellings close.
    """
    from tortoise import extractor_v2 as v2

    decision = _decide(prior, candidate).decision
    assert decision == want, f"{why}: got {decision}"
    assert (v2._value_slot(prior, candidate)[0] == "negation") \
        == (want == "UPDATE"), why
    assert not v2.fold_allowed(prior, candidate), why


@pytest.mark.parametrize(("prior", "candidate"), NEGATION_WITH_A_NOUN_SUBJECT)
def test_a_noun_subject_that_is_also_a_reporting_verb_still_flips(prior,
                                                                 candidate):
    """`_is_reported` must not read a SUBJECT as a reported clause.

    A reporting verb counts only when it has a clause to report — a COPULA
    between it and the next content token makes it the subject ("the list is
    not empty"), and a reporting predicate has no copula there ("the report says
    the flag is on", still refused). Without this the arm was disabled for a
    whole class of ordinary negations, silently (`#15678` review cycle 9).
    """
    from tortoise import extractor_v2 as v2

    assert v2._value_slot(prior, candidate)[0] == "negation"
    assert _decide(prior, candidate).decision == "UPDATE"


@pytest.mark.parametrize(("rule", "prior", "candidate", "why"), POSITION)
def test_a_value_read_in_the_wrong_position_is_not_a_value(
        rule, prior, candidate, why):
    """The position rules, one carrier each, refused at the PREDICATE too.

    A vocabulary is only evidence of ONE ATTRIBUTE where it is USED as a value.
    The first version scoped only the two OPEN vocabularies and still closed
    `jira tracks the open issues` / `… closed …` and `the bug appears in staging`
    / `… production` — both pairs of claims that are true at the same time
    (`#15678` review cycle 2, P0). The cue's measured carrier is
    the ADMITS direction: deleting it reads `Kestrel appears to staging` / `… to
    production` as `substitution` (it was `None`), and that negative row reds —
    one row, measured. ⛔ Removing a REQUIREMENT can only admit, never refuse: an
    earlier cut of this docstring claimed the same deletion also refuted the
    feature's own positive, and it does not (`Kestrel deploys to staging` / `… to
    production` stays `substitution` — refusing that one takes deleting the whole
    `_DEPLOY_TARGETS` arm, which refuses BOTH pairs), nor does the cue flip any
    `POSITION` row. The predicate-position rule is one rule with several carriers,
    so deleting it flips many `COEXISTING_ATTRIBUTES` rows — but exactly ONE row
    of THIS table (`jira tracks the open issues` / `… closed …`), and only when
    the `predicative` requirement goes WITH the position clauses (dropping the
    clauses alone reds no `POSITION` row; measured, `#15678` re-review).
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
