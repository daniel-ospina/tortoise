"""#14198 — the value-slot read, measured against one prior each.

Run from the repo root:

    TORTOISE_TEST_CARVE_OUT=1 .venv/bin/python docs/evidence/14198-value-slot/probe.py

It prints the ladder's decision, `_value_slot`'s reading and the boundary's
identity set for every pair the issue names, plus the shapes the read must NOT
explain. The "before" column in `REPORT.md` was produced by the same loop on
`08c628fe3b`'s PARENT (`d145f61091`), where `_value_slot` did not exist yet.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from tortoise import extractor_v2 as v2

POSITIVE = [
    # The arm must not be disabled by a SUBJECT that is also a reporting verb
    # (review cycle 9): a copula before the next content token makes it the
    # subject, not a reported clause.
    ("negation", "the list is not empty", "the list is empty"),
    ("numeric", "the retention window is 30 days",
     "the retention window is 90 days"),
    ("date", "the audit deadline is March 3", "the audit deadline is June 30"),
    ("barecount", "The Sable cluster runs 8 shards.",
     "The Sable cluster runs 32 shards."),
    ("negation", "the reserve is 30 days", "the reserve is not 30 days"),
    ("negation", "the cache is required", "the cache is not required"),
    ("negation", "timeout is on macOS", "timeout is not on macOS"),
    ("substitution", "Kestrel deploys to staging",
     "Kestrel deploys to production"),
    ("substitution", "the retention window is 30 days",
     "the retention window is 30 weeks"),
    ("state", "the Robin index is enabled", "the Robin index is disabled"),
    ("state", "the door is open", "the door is closed"),
    ("outcome", "the deploy succeeded", "the deploy failed"),
]

NEGATIVE = [
    ("subject", "Alice approved the plan", "Bob approved the plan"),
    ("subject", "ColdPath Logistics is our delivery partner",
     "NordicFreight is our delivery partner"),
    # The review's P0 class: one frame, one slot, a DIFFERENT ATTRIBUTE.
    ("attribute", "the outage affected payments", "the outage affected search"),
    ("attribute", "the SLA covers latency", "the SLA covers availability"),
    ("attribute", "the report covers revenue", "the report covers churn"),
    ("attribute", "the incident involved the router",
     "the incident involved the database"),
    ("attribute", "the policy applies to contractors",
     "the policy applies to interns"),
    ("attribute", "the plan includes a free trial",
     "the plan includes a support tier"),
    ("attribute", "the service is owned by team alpha",
     "the service is owned by team beta"),
    ("attribute", "Plover is owned by the platform team",
     "Plover is owned by the billing team"),
    # ... and the class that survived a FLAT vocabulary (review cycle 1).
    ("attribute", "the door is open", "the door is unlocked"),
    ("attribute", "the flag is enabled", "the flag is available"),
    ("attribute", "the test is flaky", "the test is passing"),
    ("attribute", "the first stage is green", "the first test is green"),
    ("attribute", "the staging area is clean",
     "the production area is clean"),
    ("attribute", "the config sets the k value",
     "the config sets the m value"),
    ("attribute", "the early days were cold", "the early weeks were cold"),
    # ... and the class that survived a POSITION-FREE pole vocabulary.
    ("attribute", "jira tracks the open issues",
     "jira tracks the closed issues"),
    ("attribute", "the open questions were answered",
     "the closed questions were answered"),
    ("attribute", "we bill active users monthly",
     "we bill inactive users monthly"),
    ("attribute", "the dashboard shows passing builds",
     "the dashboard shows failing builds"),
    ("attribute", "the archive holds valid rows",
     "the archive holds invalid rows"),
    ("attribute", "the report covers success stories",
     "the report covers failure stories"),
    # ... and the class that survived a bare-preposition deploy cue.
    ("attribute", "the bug appears in staging",
     "the bug appears in production"),
    ("attribute", "the error occurs in test", "the error occurs in prod"),
    # ... a NOUN's phrase and a non-deploy verb are not deploy predications.
    ("attribute", "the deployment to staging is green",
     "the deployment to production is green"),
    ("attribute", "the rollout to staging succeeded",
     "the rollout to production succeeded"),
    ("attribute", "the job runs in staging", "the job runs in production"),
    ("attribute", "the script runs in test mode",
     "the script runs in production mode"),
    ("attribute", "we deploy to test accounts",
     "we deploy to production accounts"),
    ("attribute", "we ship to test customers",
     "we ship to production customers"),
    # ⛔ `the staging area is clean` used to stand here AS WELL — the same pair,
    # added a second time in a later cycle, so the census counted one refusal
    # twice and "112 rows" was not 112 distinct refusals. Removed in the review
    # of this fix, and the counts in `REPORT.md` §2/§3/§5 re-measured from the
    # file rather than re-stated from the prose.
    # ... and a pole scoped by a TIME is ambiguous, so it is not closed.
    ("attribute", "the store is open at 6", "the store is closed at 6"),
    # ... a UNIT with a following content token, and a deploy NOUN.
    ("attribute", "the city's 10 km race starts at 8",
     "the city's 10 mi race starts at 8"),
    ("attribute", "the route's 5 km marker is orange",
     "the route's 5 mi marker is orange"),
    ("attribute", "we ran a deploy to staging",
     "we ran a deploy to production"),
    ("attribute", "our release to staging shipped",
     "our release to production shipped"),
    # ... a NEGATOR outside the main clause.
    ("attribute", "the alert fires when the disk is full",
     "the alert fires when the disk is not full"),
    ("attribute", "the cache is required", "the cache is not not required"),
    ("attribute", "we ship to all regions but antarctica",
     "we ship to all regions but not antarctica"),
    # ... a SUBORDINATOR other than a condition marker.
    ("attribute", "although the disk is full the alert fires",
     "although the disk is not full the alert fires"),
    ("attribute", "because the cache is warm the query returns fast",
     "because the cache is not warm the query returns fast"),
    # ... a POST-NOMINAL attributive pole.
    ("attribute", "the students present at the lecture were graded",
     "the students absent at the lecture were graded"),
    ("attribute", "the tickets valid for the show were sold",
     "the tickets invalid for the show were sold"),
    # ... a QUANTIFIER in front of a plural noun.
    ("attribute", "all deploys to staging were green",
     "all deploys to production were green"),
    ("attribute", "we saw 3 deploys to staging",
     "we saw 3 deploys to production"),
    # ... the row that pins the DEPLOY TEMPLATE's ARITY (`#15678` review of the
    # fix, measured): a fourth content token (`is green`) is refused by the arity
    # bound alone. The rows this table used to credit (`deploys to staging are
    # green`, `the job runs in staging`) are refused by the INDEX or the subject
    # rule first.
    ("attribute", "Kestrel deploys to staging is green",
     "Kestrel deploys to production is green"),
    # ... and a true negative refused by TWO guards — `in` is no longer a
    # deploy preposition (#15678 review: it does not assert a single target), and
    # `appears` is not a deploy verb. So neither guard alone flips it; the cue's
    # own carrier is `Kestrel appears to staging` (a suite row).
    ("attribute", "Kestrel appears in staging",
     "Kestrel appears in production"),
    # ... one word in two spellings, where the hyphen is the meaning.
    ("spelling", "the flag is enabled", "the flag is en-abled"),
    # ... and a unit crossing DIMENSIONS, or one unit in two spellings.
    ("attribute", "the commute is 10 min", "the commute is 10 km"),
    ("attribute", "the timeout is 30 min", "the timeout is 30 minutes"),
    # ... the same classes one FRAME WORD or one NOUN PHRASE further out, and
    # REPORTED SPEECH.
    ("attribute", "the students who were present at the lecture were graded",
     "the students who were absent at the lecture were graded"),
    ("attribute", "we reviewed all open and assigned tickets",
     "we reviewed all closed and assigned tickets"),
    ("attribute", "deploys to staging are green",
     "deploys to production are green"),
    ("attribute", "shipping to staging is slow",
     "shipping to production is slow"),
    ("attribute", "the team's deploys to staging were green",
     "the team's deploys to production were green"),
    ("attribute", "the report says the flag is on",
     "the report says the flag is off"),
    ("attribute", "the docs say the endpoint is enabled",
     "the docs say the endpoint is disabled"),
    ("attribute", "the note reads the flag is on",
     "the note reads the flag is off"),
    ("attribute", "we graded the students present",
     "we graded the students absent"),
    ("attribute", "we deploy to staging at 3pm",
     "we deploy to production at 3pm"),
    ("attribute", "the alert fires as long as the disk is not full",
     "the alert fires as long as the disk is full"),
    ("attribute", "the deploy succeeded at 3pm", "the deploy failed at 3pm"),
    # ... a POSSESSIVE-HEADED deploy NOUN PHRASE (review cycle 8, P0): the
    # apostrophe strip made these indistinguishable from `<subject> <verb>`.
    ("attribute", "the team's deploys to staging",
     "the team's deploys to production"),
    ("attribute", "all deploys to staging", "all deploys to production"),
    ("attribute", "our release to staging", "our release to production"),
    ("attribute", "Kestrel's release to staging",
     "Kestrel's release to production"),
    # ... a FUSED MODAL negator (review cycle 8, P1): removing `neednt` removes
    # an operator, not a negation — no necessity, yet we do it.
    ("modal", "we needn't retry the deploy", "we retry the deploy"),
    ("modal", "we mustn't ship the build", "we ship the build"),
    # ... and a BARE attributive STATE pole at arity 2 (review cycle 8, P1): the
    # present members and the absent members are two overlapping subsets.
    ("attribute", "the students present", "the students absent"),
    ("attribute", "the members present", "the members absent"),
    # ... a NEGATOR that scopes a MODIFIER rather than the predication (review
    # cycle 9, P0): the bodies are equal, so only POSITION sees these.
    ("modifier", "we graded the students present",
     "we graded the students not present"),
    ("modifier", "the tickets valid for the show were sold",
     "the tickets not valid for the show were sold"),
    ("modifier", "the students who were present were graded",
     "the students who were not present were graded"),
    ("modifier", "we notified the users on the paid plan",
     "we notified the users not on the paid plan"),
    ("modifier", "the team's release to staging",
     "the team's release not to staging"),
    # ... and a negator that brings a FRAME change with it (review cycle 10,
    # P0): the body half drops every stopword, and nine of the declared
    # prepositions are stopwords, so only the FRAME comparison sees these. Both
    # claims in each row are true at once.
    ("negation+frame", "the data is in the table",
     "the data is not from the table"),
    ("negation+frame", "the leak is in the cache",
     "the leak is not from the cache"),
    ("negation+frame", "the fee is for the courier",
     "the fee is not from the courier"),
    # ⛔ A PRE-VERBAL `never` AFTER A CONTENT NOUN IS REFUSED, and it is the
    # ACCEPTED COST of rule (a) deciding by POSITION for every non-fused negator:
    # `never` files as CONTENT, so `fails` looks like a post-nominal modifier and
    # the pair stays two rivals. It moved here from `POSITIVE` when the rule
    # changed (`#15678` review of the fix) — `the window is never free on
    # weekdays` is the shape that still flips, because the copula precedes it.
    ("negation", "the nightly build never fails", "the nightly build fails"),
    ("negation", "the cache never expires", "the cache expires"),
    # ... a deploy MODIFIER in the subject slot (review cycle 10, P2): one token
    # separates a SUBJECT from an attributive modifier of the deploy noun.
    ("attribute", "nightly deploys to staging", "nightly deploys to production"),
    ("attribute", "canary releases to staging", "canary releases to production"),
    ("attribute", "a Kestrel release to staging", "a Kestrel release to production"),
    ("attribute", "the Kestrel release to staging",
     "the Kestrel release to production"),
    # ... the pole `on` with an ADJUNCT (review cycle 10, P0): the PP-complement
    # exemption must not swallow the pole reading.
    ("attribute", "the flag is on for admins", "the flag is not on for admins"),
    ("attribute", "the users who were on the paid plan were billed",
     "the users who were not on the paid plan were billed"),
    # ... and the same class behind a SPACED CLOCK, which shifts every content
    # position if the two tokenisations are mixed (review cycle 10, P0).
    ("modifier", "at 6 pm we graded the students present",
     "at 6 pm we graded the students not present"),
    # The review's P1 class: two changes in two slots are not one value.
    ("two slots", "we ship red parcels on fridays",
     "we ship blue parcels on mondays"),
    ("two slots", "the turbine spins fast in winter",
     "the turbine spins slow in summer"),
    ("two slots", "the cache is enabled and the queue is enabled",
     "the cache is disabled and the queue is disabled"),
    # One carrier per structural guard, so each guard is exercised (#15678).
    ("subject", "30 days is the retention window",
     "30 weeks is the retention window"),
    # ⛔ The EXCHANGE guard's carrier is the flag pair, NOT the 30-days pair that
    # used to sit here. `we ship in 30 days to 30 weeks` / `… reversed` has TWO
    # differing offsets, so the one-token bound refuses it first. A token BOTH
    # sides hold changing where it appears twice is the shape only the
    # exclusivity guard refuses (`#15678` review of the fix, measured both ways:
    # deleting the guard reads this pair as `substitution`).
    ("exchange", "the flag is on and the flag is on",
     "the flag is on and the flag is off"),
    ("spelling", "we deploy to pre-prod", "we deploy to preprod"),
    # The row that carried the subject guard BEFORE the position rules landed: it
    # is still a true negative, refused by the SUBJECT guard first (its differing
    # token is the first content token) and, behind it, by the pole-position rule.
    ("attribute", "passed builds are promoted", "failed builds are promoted"),
    ("exchange", "we shipped 3 crates to 2 stores",
     "we shipped 3 stores to 2 crates"),
    ("spelling", "we re-sign the contract", "we resign the contract"),
    ("spelling", "we run a co-op", "we run a coop"),
    ("modal", "we may ship friday", "we can ship friday"),
    ("one-sided", "The deploy failed for Alice", "The deploy failed"),
    ("scope", "the cache is not the problem, the lock is",
     "the cache is the problem, the lock is not"),
    ("condition", "we ship if the build passes",
     "we ship unless the build passes"),
    ("language", "the deploy failed", "der deploy ist fehlgeschlagen"),
    ("unrelated", "the gym is open at 6", "the yoga studio opens at 7"),
]


def _row(prior: str, candidate: str) -> str:
    mention = prior.split()[0].lower()
    dec = v2.classify_consolidation(
        {"content": candidate, "about_entities": [mention]},
        [{"id": "pt_prior", "content": prior, "kind": "statement"}],
        entity_mentions=[mention], current_date="2026-12-09")
    slot, _explains = v2._value_slot(prior, candidate)
    identity = ",".join(sorted(v2._boundary(prior, candidate)[1])) or "-"
    return (f"{dec.decision:6s} slot={slot or '-':12s} identity={identity:42s} "
            f"fold={'ALLOWED' if v2.fold_allowed(prior, candidate) else 'refused'}")


def main() -> None:
    print("=== the issue's shapes (must relate) ===")
    for shape, prior, candidate in POSITIVE:
        print(f"{shape:13s} {candidate!r:48.48s} -> {_row(prior, candidate)}")
    print("\n=== shapes the read must NOT explain (must stay two claims) ===")
    for shape, prior, candidate in NEGATIVE:
        print(f"{shape:13s} {candidate!r:48.48s} -> {_row(prior, candidate)}")


if __name__ == "__main__":
    main()
