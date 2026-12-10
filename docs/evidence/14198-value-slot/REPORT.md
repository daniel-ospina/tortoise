# #14198 — the value slot: a negation and a same-slot substitution are ONE claim in two values

**Branch:** `fix/14198-negation-boundary` · **Base:** `d145f61091` · **Probe:**
`docs/evidence/14198-value-slot/probe.py` (deterministic, no model, no graph).

## 1. What was measured before the change (base `d145f61091`)

`classify_consolidation` against ONE prior, `current_date 2026-12-09`:

| pair | shape | decision | why it stopped | overlap |
|---|---|---|---|---|
| "30 days" → "90 days" | numeric | **UPDATE** | — | 0.833 |
| "March 3" → "June 30" | date | **UPDATE** | — | 0.667 |
| "8 shards" → "32 shards" | bare count | **UPDATE** | — | 0.833 |
| "is 30 days" → "is **not** 30 days" | negation | ADD | `_boundary` identity `{negation, scope}` | 0.833 |
| "is required" → "is **not** required" | negation | ADD | identity `{negation, scope}` | 0.800 |
| "to staging" → "to production" | substitution | ADD | identity `{substituted_content}` | 0.750 |
| "the platform team" → "the billing team" | substitution | ADD | identity `{substituted_content}` | 0.857 |
| "is enabled" → "is disabled" | state | ADD | identity `{substituted_content}` | 0.800 |

So the issue's two shapes reproduce at the ladder exactly as its 2026-12-09
comment says, and the numeric/date rows already work.

⚠️ **The 2026-12-06 live MISS does not reproduce here, and it is a different
defect.** "The Sable cluster runs 8 shards." against "The Sable cluster runs 32
shards." is an `UPDATE` **on the base commit** (`identity = {}`, the value
dimensions differ). A live capture that left those two as `live` rivals
therefore lost the pair *before* the ladder — retrieval or extraction — and this
change neither fixes nor regresses that. It is not closed by this PR, and the
issue's launch scope (negation / substitution / value change at the classifier)
is.

## 2. What the change reads

`_value_slot(a, b) -> (slot, explains)`, consulted **only** by
`classify_consolidation`'s UPDATE rung:

* **`negation`** — exactly one side carries exactly one negator, and the two
  claims with their negators removed (`_polarity_halves`' body half, from the
  same `_scope_walk` that `_marker_scope` reads) are **equal**. The
  predicate's pole is the value that changed. Equal bodies are NOT enough on
  their own: the negator has to scope the claim's PREDICATION, so a standalone
  negator that follows a content noun scopes a modifier and is refused, and so
  is a negated declared pole with a content token after it (`_negates_a_modifier`,
  §6 item 17).
* **`substitution`** — `_frame_and_content` is identical (same frame tokens at
  the same offsets, same content arity at the same offsets), the **subject**
  token is unchanged, **exactly ONE content token differs** (`len(offsets) != 1`
  — a slot is one token by construction, so the old `≤ 3 tokens` / contiguity
  scan was deleted; the bound is LOAD-BEARING, not a restatement, see §5), they
  are two values of **one DECLARED vocabulary** —
  `_VALUE_POLES` (state and outcome **complement pairs**, where a STATE pole
  needs its copula because it is an adjective), `_DEPLOY_TARGETS` **as a
  prepositional object of a deploy verb whose own predecessor is not a
  possessive or a determiner**, or `_UNIT_WORDS` **beside a numeral** with no
  content token immediately after it — every differing token is **exclusive to
  its side** (a token both sides carry is an EXCHANGE, #5131), and it is not the
  same word in two spellings (`_canon_token`).
* **one marker reader** — `_polarity_halves` returns the negators AND the body
  from ONE `_scope_walk`, so the count and the body comparison cannot disagree
  about which token is a negator.

The rung subtracts **only** the dimensions the read explains
(`identity - explains`) and forces `value_differs` for a polarity flip (whose
whole difference hides in a stop word). Everything else the boundary found still
blocks.

## 3. What was measured after

`probe.py` prints the two tables below. Its counts at this head are
**12/12 positives `UPDATE`, 103/103 negatives `ADD`, `fold=refused` on all 115
pairs** — 115 rows and 115 DISTINCT pairs, and the positives are TWELVE because
two `never` shapes that stopped closing became negatives when rule (a) learned to
decide by POSITION (the accepted cost §6 item 24 pins). The `the staging area is
clean` row
had been added a second time in an earlier cycle, so the census was counting one
refusal twice and the count it carried was not the number of refusals it
claimed (removed while fixing this review's stale-count P2). Every negative is a
refusal the ladder makes, and every positive is a closure — no row is asserted
only at the predicate.

| pair | decision | slot | identity (unchanged) | fold |
|---|---|---|---|---|
| numeric / date / bare count | UPDATE | — | `{}` | refused |
| negation ("the list is not empty" → "… is empty") | **UPDATE** | `negation` | `{negation, scope}` | refused |
| negation ("reserve is 30 days" → "… is not 30 days") | **UPDATE** | `negation` | `{negation, scope}` | refused |
| negation ("is required" → "is not required") | **UPDATE** | `negation` | `{negation, scope}` | refused |
| negation ("timeout is on macOS" → "is not on macOS") | **UPDATE** | `negation` | `{negation, scope}` | refused |
| substitution ("to staging" → "to production") | **UPDATE** | `substitution` | `{substituted_content}` | refused |
| substitution ("30 days" → "30 weeks") | **UPDATE** | `substitution` | `{substituted_content}` | refused |
| state ("is enabled" → "is disabled") | **UPDATE** | `substitution` | `{substituted_content}` | refused |
| outcome ("the deploy succeeded" → "failed") | **UPDATE** | `substitution` | `{substituted_content}` | refused |
| state ("the door is open" → "is closed") | **UPDATE** | `substitution` | `{substituted_content}` | refused |

And the shapes the read must **not** reach — all `ADD`, all still `fold=refused`:

| shape | pair | why it stays two claims |
|---|---|---|
| subject | "Alice approved the plan" / "Bob approved the plan" | a changed subject is a different claim |
| subject | doc-01 "ColdPath Logistics is our delivery partner" / doc-05 "NordicFreight …" | the issue's residual 1 — no shared frame |
| **attribute** | "the outage affected payments" / "the outage affected search" | **a different ATTRIBUTE — both can be true at once** |
| **attribute** | "the SLA covers latency" / "the SLA covers availability" | a different attribute |
| **attribute** | "the report covers revenue" / "the report covers churn" | a different attribute |
| **attribute** | "the incident involved the router" / "… the database" | a different attribute |
| **attribute** | "the policy applies to contractors" / "… to interns" | a different attribute |
| **attribute** | "the plan includes a free trial" / "… a support tier" | a different attribute |
| **attribute** | "the service is owned by team alpha" / "… team beta" | a different attribute (and a service may have two owners) |
| **attribute** | "Plover is owned by the platform team" / "… the billing team" | a different attribute — **re-classified by the #15678 review**; it was an `UPDATE` before |
| **attribute** | "the door is open" / "the door is unlocked" | **two state words, two different attributes** — the review's cycle-1 P0: a FLAT state set reads them as one attribute's poles |
| **attribute** | "the flag is enabled" / "the flag is available" | two state words, two different attributes |
| **attribute** | "the test is flaky" / "the test is passing" | `flaky` has no complement — a flaky test passes most runs |
| **attribute** | "the first stage is green" / "the first test is green" | two pipeline objects: an environment name is only a value as a prepositional object |
| **attribute** | "the staging area is clean" / "the production area is clean" | two areas, no deploy cue |
| **attribute** | "the config sets the k value" / "… the m value" | two keys named by letter: a unit is only a value beside a numeral |
| **attribute** | "the early days were cold" / "the early weeks were cold" | a bare noun, not a quantity's unit |
| **attribute** | "jira tracks the open issues" / "… the closed issues" | an ATTRIBUTIVE pole selects a class; both classes exist at once |
| **attribute** | "the open questions were answered" / "… the closed …" | attributive again |
| **attribute** | "we bill active users monthly" / "… inactive users …" | both kinds of user exist |
| **attribute** | "the dashboard shows passing builds" / "… failing builds" | a dashboard shows both |
| **attribute** | "the archive holds valid rows" / "… invalid rows" | an archive holds both |
| **attribute** | "the report covers success stories" / "… failure stories" | a report covers both |
| **attribute** | "the bug appears in staging" / "… in production" | a bug is reported in several environments — a bare preposition is not a deploy predication |
| **attribute** | "the error occurs in test" / "… in prod" | same |
| **attribute** | "the deployment to staging is green" / "… to production is green" | two deployments, both green — a NOUN's phrase is not a predication |
| **attribute** | "the rollout to staging succeeded" / "… to production …" | two rollouts |
| **attribute** | "the job runs in staging" / "… in production" | a job runs in every environment |
| **attribute** | "the script runs in test mode" / "… in production mode" | both modes are supported |
| **attribute** | "we deploy to test accounts" / "… to production accounts" | an attributive target is not a value |
| **attribute** | "we ship to test customers" / "… to production customers" | attributive again |
| **attribute** | "the store is open at 6" / "the store is closed at 6" | a TIME scope is ambiguous (6am/6pm), so the pole is a qualifier, not a value |
| **attribute** | "the city's 10 km race starts at 8" / "… 10 mi …" | two different races: a unit followed by a content token modifies a noun |
| **attribute** | "the route's 5 km marker is orange" / "… 5 mi …" | two different markers |
| **attribute** | "we ran a deploy to staging" / "… to production" | a determiner in front of `deploy` reads it as a NOUN — two deployments |
| **attribute** | "our release to staging shipped" / "… to production …" | possessive + noun |
| **attribute** | "the alert fires when the disk is full" / "… is not full" | the negator is nested under `when` — two different conditions (the marker dimensions agree, so only POSITION sees it) |
| **attribute** | "the cache is required" / "the cache is not not required" | a repeated negator is one polarity; the set collapsed it and called it a flip |
| **attribute** | "we ship to all regions but antarctica" / "… but not antarctica" | the `not` is redundant with `but` — the same claim twice |
| **attribute** | "although the disk is full the alert fires" / "… is not full …" | a CONCESSIVE clause is not asserted: the alert fires either way |
| **attribute** | "because the cache is warm the query returns fast" / "… is not warm …" | the negator is nested in a CAUSAL clause |
| **attribute** | "the students present at the lecture were graded" / "… absent …" | a POST-NOMINAL attributive pole — both groups were graded |
| **attribute** | "the tickets valid for the show were sold" / "… invalid …" | both kinds of ticket were sold |
| **attribute** | "all deploys to staging were green" / "… to production …" | a quantifier + plural NOUN, not a predication |
| **attribute** | "we saw 3 deploys to staging" / "… to production" | the same class with a numeral |
| **attribute** | "the commute is 10 min" / "the commute is 10 km" | a unit crossing DIMENSIONS — a commute is both |
| **attribute** | "the timeout is 30 min" / "the timeout is 30 minutes" | ONE unit in two spellings: nothing changed |
| **attribute** | "the students who were present at the lecture" / "… absent …" | a relative clause still leaves the pole attributive — the single-index test could not see it |
| **attribute** | "we reviewed all open and assigned tickets" / "… closed …" | `and` is frame, so the pole is still attributive |
| **attribute** | "deploys to staging are green" / "… to production" | a bare plural SUBJECT: no determiner to list, and not a predication |
| **attribute** | "shipping to staging is slow" / "… to production" | a gerund subject |
| **attribute** | "the team's deploys to staging were green" / "… to production" | possessive + plural noun |
| **attribute** | "the report says the flag is on" / "… is off" | REPORTED SPEECH: the subject is the report, and one report can say both |
| **attribute** | "the docs say the endpoint is enabled" / "… disabled" | reported speech again |
| **attribute** | "the deploy succeeded at 3pm" / "… failed at 3pm" | the same rule's COST, stated: this genuine value change is no longer closed |
| **attribute** | "the team's deploys to staging" / "… to production" | a possessive-headed NOUN PHRASE — two SETS of deploys, both real (cycle 8) |
| **attribute** | "all deploys to staging" / "… to production" | a quantifier makes `deploys` the head of a noun phrase (cycle 8) |
| **attribute** | "our release to staging" / "… to production" | a possessive determiner does the same (cycle 8) |
| **attribute** | "Kestrel's release to staging" / "… to production" | a possessive clitic does the same (cycle 8) |
| **attribute** | "nightly deploys to staging" / "… to production" | an attributive MODIFIER in the subject slot — two sets of deploys (cycle 10) |
| **attribute** | "a Kestrel release to staging" / "… to production" | determiner + NAME + noun is not `subject verb` (cycle 10) |
| **attribute** | "the flag is on for admins" / "… is not on for admins" | the pole `on` with an ADJUNCT — the PP exemption must not swallow it (cycle 10) |
| **attribute** | "the users who were on the paid plan were billed" / "… not on …" | `on the paid plan` is a pole plus an adjunct, not a PP complement (cycle 10) |
| **modifier** | "at 6 pm we graded the students present" / "… not present" | the same class behind a SPACED CLOCK — mixing the raw and canonicalised token sequences shifted every position (cycle 10) |
| **modifier** | "we graded the students present" / "… not present" | a negator after a content NOUN scopes a post-nominal modifier — two groups were graded (cycle 9) |
| **modifier** | "the tickets valid for the show were sold" / "… not valid …" | the same shape inside a subject noun phrase (cycle 9) |
| **modifier** | "the students who were present were graded" / "… who were not present …" | the negated POLE has a content token after it — attributive (cycle 9) |
| **modifier** | "we notified the users on the paid plan" / "… not on the paid plan" | two disjoint user sets (cycle 9) |
| **modifier** | "the team's release to staging" / "… not to staging" | a possessive noun phrase, reached through the NEGATION arm (cycle 9) |
| **modal** | "we needn't retry the deploy" / "we retry the deploy" | removing a FUSED MODAL removes an operator, not a negation — no necessity, yet we do it (cycle 8) |
| **modal** | "we mustn't ship the build" / "we ship the build" | prohibited and done are both true (cycle 8) |
| **attribute** | "the students present" / "the students absent" | a bare attributive STATE pole at arity 2 — two overlapping subsets (cycle 8) |
| **attribute** | "the members present" / "the members absent" | the same shape without a proper noun (cycle 8) |
| **two slots** | "we ship red parcels on fridays" / "… blue parcels on mondays" | two changes in two slots, not one value |
| **two slots** | "the turbine spins fast in winter" / "… slow in summer" | two changes in two slots |
| **two slots** | "the cache is enabled and the queue is enabled" / "… disabled …" | two differing tokens — refused by the one-token rule AND, independently, by the pole-position rule (each pole is followed by content); no isolating carrier (it needs both deleted) |
| exchange | "3 crates to 2 stores" / "3 stores to 2 crates" | a token both sides carry is an exchange (#5131) — refused by the one-token rule first (two differing offsets) |
| exchange | "the flag is on and the flag is on" / "the flag is on and the flag is off" | the exchange guard's own carrier: the pole changes where it appears twice, so `on` is a token BOTH sides still carry (§5) |
| spelling | "re-sign" / "resign", "co-op" / "coop" | one word, two spellings — the hyphen is the meaning (**both** now refused by the vocabulary guard first: neither is a declared member) |
| spelling | "the flag is enabled" / "the flag is en-abled" | the spelling guard's own carrier: `_canon_token` collapses the hyphen. It replaced "we deploy to pre-prod" / "preprod", which the deploy IDENTITY map now refuses first (measured: deleting the spelling check alone flips this row and nothing else) |
| subject | "30 days is the retention window" / "30 weeks is the retention window" | the subject guard's own carrier: the first content token IS the value |
| subject | "passed builds are promoted" / "failed builds are promoted" | the carrier it REPLACED — still a true negative, refused by the SUBJECT guard first (its differing token is the first content token) and, behind it, by the pole-position rule |
| modal | "we may ship friday" / "we can ship friday" | a modal is an operator, not a value — no modal is a declared vocabulary member |
| one-sided | "The deploy failed for Alice" / "The deploy failed" | a broadening (#5080) |
| scope | "the cache is not the problem, the lock is" / its mirror | the negator moved |
| condition | "we ship if …" / "we ship unless …" | a condition is not a value |
| language | "the deploy failed" / "der deploy ist fehlgeschlagen" | a language difference |
| unrelated | "the gym is open at 6" / "the yoga studio opens at 7" | no shared frame |

## 4. End to end: the decision reaches the closure

`tests/test_14198_value_slot.py::test_a_negation_with_no_declaration_closes_the_older_claim`
runs two captures through `tools/longmem_eval/ingest_v2.ingest_haystack_v2` on a
throwaway embedded graph with a model that declares **no operator at all** (no
`NAND`, no `supersedes` ref). doc-01 asserts "the reserve retention window is 30
days", doc-05 asserts "… is **not** 30 days".

```text
supersessions_written == 1
older:  status=outdated  valid_from=2026-02-03  valid_to=2026-03-05  expired_at stamped
newer:  retrievable, valid_to open
"what is true now"  -> only the newer claim
"what did we believe before" -> the older claim, through  CORRECTS (chain [newer, older])
```

Before this change that run wrote `supersessions_written == 0` and left both
claims live — the exact state the issue measures.

## 5. Mutation attribution (acceptance 5)

Each row was applied to `tortoise/extractor_v2.py`, run, and reverted
(`tests/test_14198_value_slot.py`, `-x --tb=no`):

⛔ **The `delete the CONTIGUITY check` row is GONE, because there is no such
check; the ONE-TOKEN bound's row is BACK, because the premise its deletion rested
on was false.** An earlier cut carried the contiguity row; after the redesign
narrowed a slot to one token it became `| delete the ONE-DIFFERING-TOKEN check |`,
and then it was removed on the premise that *"the position rules admit only a
single token, so the check restates a property they already enforce and has no
carrier to name."* **That premise is measurably wrong** (`#15678` review cycle 9):
two independent UNIT changes clear the position rules AND `_one_declared_value` —
`days`→`weeks` and `months`→`years` both differ inside `_UNIT_WORDS`, the one
class the two pairs share — so `the window is 30 days and the grace is 2 months`
against `… 30 weeks … 2 years` reads `substitution` the moment
`len(offsets) != 1` is deleted. The bound is therefore LOAD-BEARING, its carrier
is the last row of `TWO_SLOTS`, and the row is restored below. What the bound
does NOT have is a carrier among the probe rows: deleting it changes none of the
115 probe rows (measured) — a probe-row census is not a carrier search.

⛔ **ROWS IN THIS TABLE NAMED CARRIERS THAT DO NOT FLIP, AND A FRONT-CONTEXT
REVIEW AT `2489121419` MEASURED EVERY ONE** (`#15678` review cycle 10). The
mistake is the same each time — a row written from the rule's INTENT rather than
from a mutation — so the rows are corrected to what the mutation actually does,
and the ones with no carrier at all are deleted rather than re-pointed. The list
below has grown every round; there is no count, for the reason this table gives
about counts:

* `delete the EXCHANGE (only_a/only_b) guard` named `we ship in 30 days to 30
  weeks` / `… reversed`, which is refused by `len(offsets) != 1` FIRST (two
  differing offsets), so deleting the guard changes nothing about that pair.
  ⛔ A LATER REVIEW THEN DELETED THE GUARD ON THAT MEASUREMENT AND ON A SECOND
  CLAIM THAT IT COULD NEVER FIRE — and the second claim is FALSE, measured:
  `only_a` and `only_b` are SETS over the WHOLE claim, not over the one
  differing token, so a token the other side still carries elsewhere makes them
  unequal. The carrier is `the flag is on and the flag is on` / `the flag is on
  and the flag is off`: the one pole changes in the one place it appears twice,
  so `on` is still carried by the other side, and deleting the guard reads that
  pair as `substitution` while keeping it reads `ADD` — in the suite exactly one
  row reddens (the `exchange` ISOLATING row) and in `probe.py` exactly one row
  moves (its own `exchange` carrier, `ADD` → `UPDATE`), with every other probe
  row unchanged (measured at both ends). The guard is therefore KEPT and
  pinned, and only the 30-days row it used to be credited with was wrong.
* `delete the CONTIGUITY check` is DELETED. There is no contiguity check (the
  preamble above says so) and its carrier `the cache is enabled and the queue is
  enabled` / `… disabled` stays refused with the bound removed; the ONE-TOKEN
  row at the end of the table is the real witness for the same bound.
* `delete the PREPOSITION requirement` named `we ship via staging` / `… via
  production`, which no mutation flips. The guard IS load-bearing, on the shape
  the template can reach: `Kestrel deploys at staging` / `… at production`
  (`at` is not a declared deploy preposition, so deleting the requirement admits
  it).
* `delete the TIME-TAIL rule` named `the store is open at 6` / `… closed at 6`,
  which stays refused with the rule removed (a second guard refuses it) — and an
  earlier cut of this bullet stopped there and said "no end-to-end pair reddens",
  which is true of the POLE site and FALSE of the rule: the same condition also
  guards the deploy-target and unit branches (`_value_classes_in`, three sites), and
  deleting all three reds `we deploy to staging at 3pm` / `… to production at
  3pm` and `we deploy to staging today` / `… to production today` end to end
  (measured, `#15678` review of the fix). The pole site's only witness remains the
  hand-built `_SlotContext(tail_names_a_time=True)` case in
  `test_the_declared_value_vocabularies_are_the_guard_and_nothing_wider`.
* `delete the numeral-quantifier test` named `we saw 3 deploys to staging` /
  `… production`, which does NOT flip: `_frame_and_content` reads that claim as
  FOUR content tokens, so the deploy template's arity refuses it first. The row
  is DELETED **and so is the branch** (`_heads_a_noun_phrase`'s `or
  _is_numeral(ident)`, `#15678` review of this fix): a digit-bearing or
  number-WORD token is FRAME by construction, so a numeral in that position
  leaves at most two content tokens and the arity refuses before the test is
  reached — measured, deleting it leaves the suite green (`probe.py` is
  byte-identical). If the determiner rule is ever widened, that is the branch to
  restore, with a carrier this time.

| mutation | the carrier it reddens (measured once, at a named head) | observed |
|---|---|---|
| delete the SUBJECT guard | `30 days is the retention window` / `30 weeks is …` | becomes `substitution` |
| delete the EXCHANGE (`only_a`/`only_b`) guard | `the flag is on and the flag is on` / `the flag is on and the flag is off` — the pole changes where it appears twice, so `on` is a token BOTH sides still carry (the `30 days to 30 weeks` pair is refused by the ONE-TOKEN bound FIRST). ⛔ Measured both ways after a review deleted this guard: the deletion flipped that pair to `substitution`, the restore reads `ADD` | becomes `substitution` |
| delete the `_canon_token` spelling guard | `the flag is enabled` / `the flag is en-abled` | becomes `substitution`. ⛔ The `we deploy to pre-prod` / `preprod` row that used to sit here is DELETED, not re-pointed: that pair is refused by the deploy IDENTITY map first, so deleting the spelling check leaves it refused (`#15678` review of this fix, measured — the pair is now a plain negative) |
| delete the PREPOSITION requirement | `Kestrel deploys at staging` / `… at production` (`at` is not declared, so deleting the requirement admits it) — pinned as an `ISOLATING` row, because the claim was true and had no carrier until the review of this fix measured one | becomes `substitution` |
| delete the CONTRASTIVE-coordinator rule | `the flag is set but is armed` / `the flag is set but isn't armed` — a FUSED negator, which is the only form that ISOLATES this rule (a spelled `not` after `but` is refused by the SAME branch inside `_negator_scope_ok`, which runs BEFORE `_negates_a_modifier`, and then again by that function's rule (a), so that pair moves under neither deletion), measured. ⛔ The pair this row used to name (`… but antarctica` / `… but not antarctica`) does NOT flip: it stays `ADD` with the rule deleted. PINNED in `NEGATION_ARM_RULES`: deleting the rule alone reds that row (measured, 1 failed / 237 passed) | becomes `negation` |
| delete the NEGATOR-OCCURRENCE rule | `the flag is set and the cache is armed` / `the flag is not set and the cache is not armed` — two negators whose bodies and frames agree, measured. ⛔ The pair this row used to name (`the cache is required` / `… is not not required`) does NOT flip, and not because of a LATER guard: it carries TWO negator occurrences, so the rule under mutation is what refuses it, and rule (a) of `_negates_a_modifier` (evaluated later) refuses it again — deleting either alone leaves it `ADD`. PINNED in `NEGATION_ARM_RULES`, and since the redundant `bool` guard was deleted the rule carries a SECOND row: deleting it alone reds its own row AND the exchange row (`the cache is not the problem, the lock is` / `… the lock is not`) — 2 failed / 236 passed | becomes `negation` |
| delete the forced `value_differs` | `negation` positive | back to `ADD` |
| delete the TIME-TAIL rule | the rule has THREE sites (pole, deploy target, unit), and the mutation must delete all three: measured, that reds `we deploy to staging at 3pm` / `… to production at 3pm` (suite + `probe.py`) and `we deploy to staging today` / `… to production today` (suite) **end to end**. ⛔ The POLE site alone has no end-to-end carrier — `the store is open at 6` / `… closed at 6` stays refused with it gone (a second guard refuses it), so its only witness is the hand-built `_SlotContext(tail_names_a_time=True)` case in `test_the_declared_value_vocabularies_are_the_guard_and_nothing_wider` | becomes `substitution` / that unit assertion fails |
| delete the UNIT not-followed rule | `the city's 10 km race` / `… 10 mi …` | becomes `substitution` |
| delete the DEPLOY IDENTITY map (`_DEPLOY_TARGET_EQUIV`) | `Kestrel deploys to prod` / `… production` | becomes `substitution` (measured at the `#15678` delta; `prod` is a declared target, so the vocabulary guard passes) |
| delete the QUANTIFIER guard (single-word set) | `some tests are passing` / `some tests are failing` | becomes `substitution`; EVERY row whose only quantifier coverage is that membership test flips with it — the single-word `COEXISTING_ATTRIBUTES` rows, the OBJECT-position rows, `a dozen services …` and the quantifier `NEGATION_SCOPE` pair (the `dozen` member is in the same test, `_EXISTENTIAL_SUBJECTS` / `_MULTIPLICATIVE_QUANTIFIERS`). The PARTITIVE rows do NOT flip — they are a different branch. No count: this row carried "four", then 9+2, in two rounds |
| delete the PARTITIVE PHRASE branch | `half the tests are passing` / `half the tests are failing` | becomes `substitution`; every row whose only coverage is this branch flips with it (`half`, `a third of`, `a fraction of`, and the adjective/ordinal forms the whole-claim scan added — `a large fraction of the fleet`, `the first half of the fleet`). `a portion of` does NOT flip: it is refused by the `_PARTITIVE_NOUNS` branch, which this mutation leaves intact, and `the third stage is enabled` / `… disabled` KEEPS closing (measured). No count, for the reason this table gives above |
| delete the UNIT-FAMILY check | `the commute is 10 min` / `… 10 km` — measured. ⛔ `30 min` / `30 minutes` is NOT this row's carrier: the same function's OTHER refusal (`if not ca or not cb or ca == cb`) is what refuses one unit in two spellings, and it is untouched by this mutation | becomes `substitution` |
| delete the POLARITY arm | the negation positive, and the end-to-end closure | `ADD` / no supersession |
| drop the `identity - explains` subtraction | the negation, state and substitution positives | become `ADD` |
| delete the DEPLOY template (`content_count == 3`) | `Kestrel deploys to staging is green` / `… to production is green` — a fourth content token, so the ARITY bound alone refuses it (pinned in the suite and in `probe.py`). ⛔ The rows this table used to name (`deploys … are green`, `we ran a deploy …`, `shipping …`, and the possessive forms) do NOT flip with the arity removed: the INDEX (`content_index == 2`) or the surface/subject checks refuse them first, and the four possessive forms already read `substitution` BEFORE the change (`#15678` review of the fix, measured) | becomes `substitution` |
| delete the POSSESSIVE-HEAD surface check | `our release …` and `Kestrel's release …` — the TWO the check ALONE refuses. ⛔ `the team's deploys …` was a third carrier until this PR's determiner branch landed: it carries a determiner (`the`), so it is now refused by `_heads_a_subject` as well and stays green with the surface check deleted (measured, `#15678` review of the fix). `all deploys …` is NOT this row's carrier either: deleting the check leaves it refused by the deploy SUBJECT-shape rule, which reads the same slot | become `substitution` |
| restore the second-content-token arm for state poles | `the students present` / `the students absent`, `the members present` / `… absent` | become `substitution` |
| delete the deploy SUBJECT-shape rule | `nightly deploys to staging` / `… production` and the three other deploy-modifier rows — the template cannot tell a subject from a modifier | become `substitution` |
| restore the blanket preposition exemption | `the flag is on for admins` / `… not on …`, `the users who were on the paid plan were billed` / `… not on …` | become `negation` again |
| mixed tokenisation in the modifier rule | the `at 6 pm … flag is not enabled` flip (measured: it is the only row that reds). ⛔ `at 6 pm we graded the students present` / `… not present` does NOT witness this: rule (a) refuses it on `students` whatever the tokenisation | the rule stops firing, or fires on the wrong token |
| mixed tokenisation in the FRAME guard | `we meet at 6 pm and the flag is not enabled` / `… is enabled` — the walk indexes the clock-canonicalised sequence and the frame read the RAW one, so the skipped position landed on `is` | the genuine flip is refused |
| delete the NEGATION arm's modifier rule | `we graded the students present` / `… not present` and the other `NEGATOR_ON_A_MODIFIER` rows — every body is equal, so nothing else refuses them | become `negation` |
| delete the NEGATION arm's FRAME rule (`_frames_agree_modulo_the_negator`) | `the data is in the table` / `… not from the table` and the two other `NEGATOR_PLUS_A_FRAME_CHANGE` rows — nine declared prepositions are stopwords, so the bodies are equal | become `negation` |
| delete the do-SUPPORT tolerance inside the FRAME rule | `we ship to staging` / `we do not ship to staging` and the two other `NEGATION_WITH_DO_SUPPORT` rows — no `probe.py` row reddens (measured) | stop flipping (`ADD`) |
| restore the over-broad REPORTED-SPEECH rule | `the list is not empty`, `the record is not complete`, `the note is not ready`, `the document is not signed`, `the estimate is not final` — each subject is also a declared reporting verb | stop flipping (`ADD`) |
| delete the DEPLOY-VERB cue | `Kestrel appears to staging` / `Kestrel appears to production` — `appears` is not a deploy verb, and this pair clears the arity bound and the `to` requirement, so deleting the cue admits it (pinned in the suite; measured). ⛔ Two rows this table named before are NOT carriers: `Kestrel appears in staging` is refused by the PREPOSITION requirement as well as the cue (so it stays `ADD` with either deleted), and `the bug appears in staging` / `the job runs in staging` are determiner-headed, so `_heads_a_subject` refuses them first since the fail-closed change (`#15678` review of the fix, measured) | becomes `substitution` |
| delete the NEGATOR-IN-A-SUBORDINATE-CLAUSE rule | `when` / `although` / `because` rows | become `negation` |
| delete the POLE predicate-position rule | `the students who were present at the lecture were graded` / `… absent …` and `the store is open at 6` / `… closed at 6` — the two rows the position gate alone refuses (measured). ⛔ `the open questions were answered` is NOT one: its differing token is the FIRST content token, so the SUBJECT guard refuses it. And deleting only the position clauses (`not content_after` / `not tail_names_a_time` / `not post_nominal`) does not flip `jira tracks the open issues` either — the `predicative` requirement refuses that one, so a faithful mutation drops both | become `substitution` |
| delete the REPORTED-SPEECH / quotation rule | `the report says the flag is on`, `the docs say the endpoint is enabled` | become `substitution` / `negation` |
| delete the `_one_declared_value` check | the attribute rows the DECLARED VOCABULARY alone refuses become `substitution`. ⛔ Not "every attribute row": measured with the check deleted, `the report covers revenue` / `… churn`, `the report covers success stories`, `the dashboard shows passing builds` are still refused by the REPORTED-SPEECH rule, `the plan includes a free trial` / `… a support tier` by the ONE-TOKEN bound, and `passed builds are promoted` / `… failed …` by the SUBJECT guard | become `substitution` |
| delete the ONE-TOKEN bound (`len(offsets) != 1`) | `the window is 30 days and the grace is 2 months` / `… 30 weeks … 2 years` — two unit values in two slots, the two pairs' only shared class | becomes `substitution` |
| drop the CLITIC STEM restore (`stems` in `_frames_agree_modulo_the_negator`, so a fused negator's auxiliary is compared nowhere) | the clitic rows in `CLITIC_NEGATION`, and they move in BOTH directions: `we ship to staging` / `we didn't ship to staging` CLOSES (`ADD` → `UPDATE`/`negation`, the contraction reading like a bare negator while the spelled `did not` twin refuses), while `we did ship to staging` / `we didn't ship to staging` and `the flag is enabled` / `the flag isn't enabled` STOP flipping (`UPDATE` → `ADD`) — and the `have`/`has`/`had` pairs do not move at all. Measured by emptying the restore to DICTS (`stems, _body_stems = {}, {}`); emptying it to TUPLES makes `list(stems.items())` raise, the failure is swallowed and every clitic row reads `ADD`, a mutant artifact (`#15678` review of `c31f219e8f`; direction split measured at its review of `a92d2ee4`) | 3 of the 15 rows move — 1 becomes `negation`, 2 become `ADD` — and the other 12 do not; the `have`/`has`/`had` pairs are inside those 12 |
| keep `did` in `_DO_SUPPORT` | `we ship to staging` / `we did not ship to staging` — a past event closing a standing fact | becomes `negation` |
| read the negator's own position again in `_negates_a_modifier` (drop the `scan_from = pos + 1 if pos in content_pos else pos` skip) | `the students who were present were graded` / `… who weren't present …`, `the users who were on the paid plan were billed` / `… weren't on …`, `the flag is on for admins` / `… isn't on …` — a FUSED negator is itself a CONTENT token, so `>=` reads the negator as the word it scopes and the modifier guard trips NEITHER rule, while the spelled `not` twins refuse | become `negation` (measured at `#15678` review of `c31f219e8f`) |
| carry a clitic's stem ONLY to the FRAME (or drop its BODY carry-back in `_polarity_halves`, or drop `_clitic_spelling_dims`) | `we haven't deployed to staging`, `we hadn't shipped the build`, `the flag hasn't been enabled` against their affirmatives — `have`/`has`/`had` are CONTENT words, so a frame-only restore makes the frames DISAGREE with the twin that spells the auxiliary out; EACH of the three mutants reds exactly those three rows and leaves every spelled-out twin green (measured, `#15678` re-review at `103d22f697`) | refuse again (`ADD`) |

⛔ **THIS TABLE CITED COUNTS FOUR TIMES AND WAS WRONG THREE TIMES.** The counts
were a treadmill: the population moves every time a round adds a carrier, and a
row that two guards refuse cannot isolate either of them (a reviewer measured
three such rows). So the counts are GONE and the column is what the mutation
DOES — which is the property that matters and the only one that does not rot:

> **every rule has at least one carrier that stops being refused when that rule
> alone is removed, and every row of `ISOLATING` is such a carrier for the guard
> it names — reddening when that guard alone is deleted.**
>
> The cycle-8 guards carry several rows each on purpose: each one's carriers are
> a CLASS (a possessive-headed noun phrase, a bare attributive state pole — the
> fused-modal rule is measured the same way, see `not_a_value_slot`'s modal
> rows), and a class is pinned by more than its first member — the review
> measured four and five members of the two classes in one pass.

Each row above was observed by deleting or neutralising that one rule, running
the selection (`pytest -q --tb=no`), and restoring the file byte-identically
(`sha256` verified). A count is not claimed because a count is a fact about a
run, not about the guard — cite the run, not this table, if a number is needed.

⛔ **THESE ROWS HAVE BEEN WRONG TWICE, WHICH IS THE POINT OF KEEPING THEM.**
Cycle 1 of the `#15678` review measured that the ORIGINAL rows
(`Alice approved the plan` for the subject guard, the crates exchange for the
exclusivity guard, `_MODAL_OPERATORS`, `re-sign`/`resign`) reddened nothing: the
declared-vocabulary guard refuses those pairs FIRST, so the structural guard
behind it was never reached. Cycle 2 measured the same rot again in the
replacement rows (`passed builds are promoted`, `the switch is on and off`, …):
scoping the vocabularies to their value POSITION moved the refusal earlier a
second time, and the carriers had to be re-pointed again. Both rounds are
recorded rather than quietly rewritten, because the lesson is the finding:
**a green suite is not evidence that a guard is exercised, and a mutation table
is a MEASUREMENT that goes stale the moment the guards move.**

⛔ **THREE enumerative checks were DELETED from the substitution arm's per-token
loop rather than pinned, because nothing could reach them**: the pronoun check,
the `_proper_nouns` check and the `_MODAL_OPERATORS` check (all three sat behind
the declared vocabulary, and no pronoun, name or modal is a member of one). The
SYMBOL `_MODAL_OPERATORS` is a separate matter and is still LIVE — the NEGATION
arm's `_modal_markers` reads it, and neutralising that reader flips
`we mustn't ship the build` / `we ship the build` from refused to `negation`
(measured at this head). An earlier cut of this paragraph counted "two" and
called the modal check "not one of them"; the code's own docstring says three,

the three checks were removed INSIDE this branch by an earlier lane commit (`5e3e265212`: present at `08c628fe3b`, gone there), and the count is therefore gone. Dead code in
the arm that must be provably right is worse than no code. The rulings they carried are not lost: a
name is not a value and a pronoun is not a value, and the vocabulary IS that
statement (see `_value_classes_in`'s docstring). ⛔ The NEGATION arm is a
different story and the difference is stated rather than generalised: its MODAL
refusal (`_modal_markers`) is reachable and load-bearing (measured at this head:
neutralising it flips `we mustn't ship the build` / `we ship the build` from
refused to `negation`), and it is recorded in §5's PROSE above the mutation
table, not as a table row. The arm has no pronoun or named refusal of its own —
those sit in the BOUNDARY reader (`_identity_differences`) and in the deploy
arm's subject rule.

⛔ **`_DETERMINERS` IS GONE, AND IT LOST ITS READERS TWICE.** The
determiner-headed subject branch was its only reader, and that branch was made
fail-closed (`#15678` review of this fix); a later round needed the same closed
class for a DIFFERENT question (rule (a) of `_negates_a_modifier` refused a
negator whose predecessor was a determiner or a preposition), and the LAST round
deleted that enumeration too — the predecessor test is now a CLASS (`it follows a
modal, an auxiliary, or nothing`), because seven rounds each found one more
member a list had missed (an article, a preposition, a conjunction, a numeral).
With both readers gone the set is deleted rather than kept as a declaration, and
the two refusals it used to carry are stated in `_heads_a_subject`'s docstring and
in `_negates_a_modifier`'s inline comment. ⚠️ Two earlier cuts of this paragraph
were wrong in opposite directions ("was deleted … changes no row" while it still
had a reader; then "gained another" while the enumeration was being removed) —
the paragraph is dated by which readers exist, and none does.

⚠️ **And deleting that last reader on its own was NOT row-neutral** (measured at
the review of the class rewrite): with the enumeration still in place, removing
just its determiner disjunct flips `we billed the not verified users` and
`we archived a not verified user` back to `UPDATE`. The set is safe to delete only
BECAUSE the class replaces the disjunct — not because it had no effect.
(`we deploy then not verify the build` is the mirror: the class is a strict
superset, so a FRAME stopword predecessor now refuses too — a lost `UPDATE` pinned
in `NEGATOR_MODIFIER_FAIL_CLOSED`.)

The P2 of the `#15678` review — two marker readers disagreeing on a fused
negator — is a WIRING defect, not an outcome one, and it is stated that way
rather than dressed as a mutation: both readers were fail-closed on the measured
case ("the reserve is not!the 30 days" returned no slot either way), so no
mutation can redden it. The fix makes `_polarity_halves` the ONE reader of both
halves OF THIS ARM, and
`test_a_fused_negator_is_not_a_polarity_flip_and_both_readers_agree` pins the
token boundary. (`_identity_differences` still reads `_negation_markers`; that
is the BOUNDARY's reader and is deliberately not part of this arm.)

## 6. What this PR does NOT prove, stated rather than implied

1. **No live re-ingest.** Acceptance 3 of the issue asks for the real-entity
   detection rate (5/5) to be re-measured against the deployed build. That needs
   a hosted tenant and a $0.5-2.5-minute-per-pair extraction run; this lane ran
   offline, so **no number is claimed** rather than a stale one reused.
2. **The bare-count MISS is not fixed here** (see §1) — it is not the ladder.
3. **The doc-01/doc-05 decision pair stays two rivals**, by design: a changed
   subject is not a value (asserted in the negatives). That pair needs the
   emitter/prompt side, as the issue's residual 1 says.
4. **A name is not a value, and nothing in this arm reads one as a value.**
   `_one_declared_value` is case-sensitive by contract, and no declared member
   is a proper noun, so "owned by alice" / "owned by bob" (`_proper_nouns` only
   ever read capitalisation) stays two rivals. ⛔ **Case is folded UPSTREAM, and
   an earlier version of this item claimed otherwise** (`#15678` review cycle 10):
   the arm compares `_guard_token_seq` output, which is lowercased, so a
   CAPITALISED declared member IS read as a member — measured, `the flag is On`
   / `the flag is Off` and `Kestrel deploys to Staging` / `… Production` both
   read `substitution`, and both SHOULD, because each pair is a real value
   change. That is also why the enumerative name/pronoun checks INSIDE THE
   SUBSTITUTION ARM were deleted as unreachable: the vocabulary makes them dead,
   and dead code in the one arm that must be provably right is worse than no
   code. ⛔ The MODAL check is NOT one of them — `_MODAL_OPERATORS` is live and
   load-bearing in the NEGATION arm (`_modal_markers` → `_polarity_flip`;
   neutralise the marker reader and `we mustn't ship the build` / `we ship the
   build` flips from refused to `negation`, measured).
5. **A genuine substitution whose words are in NO declared vocabulary stays two
   rivals** — an owner, a product name, a free-text attribute ("the platform
   team" / "the billing team", re-classified by the `#15678` review). This is
   the fail-closed direction for CLOSURE: a missed `UPDATE`, never a false
   `CORRECTS`. Widening the vocabularies is the only way to move it, and it
   moves the false-close surface with it — which is why it is stated here rather
   than done.
6. **A pole scoped by a TIME is not closed, and that is a cost.** "the store is
   open at 6" / "the store is closed at 6" are both true of one store ("6" is
   ambiguous between morning and evening), so a pole whose tail names a time is
   refused. The same rule refuses a GENUINE value change of that shape — "the
   deploy succeeded at 3pm" / "the deploy failed at 3pm" — which is a missed
   `UPDATE`. Stated, not hidden: the fail-closed direction again. A pole
   followed by ANY content token — including a non-temporal adjunct — is a miss
   too: "the flag is enabled for admins" and "the light is on in the hall" no
   longer close, because the guard now requires the pole to be the LAST content
   token of its claim. That is deliberate: the single-index version that tried to
   keep those pairs let a relative clause through (`the students who were present
   at the lecture`) and closed a pair of true-at-once claims, which is the worse
   error. The line is a judgement, and it is recorded here as one.
7. **A value in a NOUN PHRASE is not closed**, and the guards for it are a
   TEMPLATE rather than a list, because a list is the defect: `deploys to
   staging are green`, `shipping to staging is slow` and `we ran a deploy to
   staging` each defeated one more list entry (`#15678` review cycle 6), so the
   deploy arm now requires the claim's content to be exactly `<subject> <deploy
   verb> <target>`.
   ⚠️ **The template alone was not enough, and the reason is a normalisation the
   arm cannot undo** (`#15678` review cycle 8 P0, measured): the apostrophe strip
   reads `the team's deploys` as `teams deploys`, so a POSSESSIVE-HEADED NOUN
   PHRASE was byte-identical to `<subject> <verb>` and closed — `the team's
   deploys to staging` / `… production`, `all deploys …`, `our release …` and
   `Kestrel's release …` are two SETS of deploys, both real. The guard reads the
   SURFACE form of the token before the deploy verb (`before_three_raw`) and
   refuses a possessive clitic or a determiner there — a CLOSED class, which is
   why it is not the noun list the template refuses. **The PLURAL possessive
   residual is CLOSED, with its measurement rather than a claim** (`#15678`
   review of this fix): a PLURAL possessive (`the teams' deploys to staging`) is
   still invisible to THIS guard — `_strip_edges` removes the trailing apostrophe
   before the surface check can see it — but it no longer closes, because the
   determiner in front of it now fails `_heads_a_subject` closed. Measured:
   `the teams' deploys to staging` / `… to production` read `substitution` under
   the old determiner accept and `ADD` now. The one shape that can still close is
   a SENTENCE-INITIAL capitalised one (`Teams' deploys to staging` / `…
   production`), which reads as a NAME — the residual item 20(a) already states,
   not a separate one.
   Units
   need an adjacent numeral with no content token after it, and the two units
   must be one DIMENSION with a different magnitude. The cost of the template is
   the mirror image and is stated: a deploy sentence with any extra content token
   ("our Kestrel service deploys to staging") no longer closes.

8. **A negator outside the main clause is not a polarity flip, and that is a
   third cost.** A negator nested under a subordinator ("the alert fires when /
   although / because the disk is *not* full"), a repeated negator ("not not")
   and a negator redundant with a contrastive coordinator ("but not antarctica")
   are all refused — the first two because the pair is two claims, the third
   because it is one claim twice. **The largest cost is stated rather than
   buried:** every subordinator before the negator blocks the flip, so ordinary
   English with a LEADING subordinate clause — "when the disk is full, we do not
   alert" against "when the disk is full, we alert" — is now two rivals as well,
   even though the negator there is in the main clause. Distinguishing the two
   needs a clause parse this arm does not have, so the guard refuses both. Each
   shape here is pinned as a negative so a later widening has to argue with the
   measurement. ⛔ An earlier cut of this item added "we ship everywhere, but we
   do not ship to antarctica" against "… but we ship to antarctica" to that list
   and it is NOT refused — measured at this head, it reads `UPDATE slot=negation`
   — because the negator's immediate predecessor there is `do`, not `but`, so the
   contrastive-coordinator rule never sees it. It is also a real correction
   (the second claim asserts a shipment the first denies), which is why it was
   deleted from this item rather than pinned.

9. **A coexisting-attribute pair is refused, not guessed** — and this took five
   rounds to get right, which is the reason the residual is written down.
   "the outage affected payments" / "the outage affected search" differs in one
   slot of one frame and is NOT a value change (both are true at once). Cycle 1
   of the `#15678` review closed seven such pairs; the fix was a declared
   vocabulary, and cycle 1 of THAT fix still closed **six** more — because a
   flat set of state words says "a state", not "a state's two poles" (`open` /
   `unlocked`, `enabled` / `available`, `flaky` / `passing`), a bare noun reads
   as an environment (`the first stage` / `the first test`), and a bare letter
   reads as a unit (`the k value` / `the m value`, `the early days` /
   `the early weeks`). Cycle 2 then closed **eight more** for the opposite
   reason: the vocabularies were scoped where they were OPEN (environments,
   units) but not where they were CLOSED, so an ATTRIBUTIVE pole
   (`jira tracks the open issues` / `… closed …`) and a bare preposition
   (`the bug appears in staging` / `… production`) were still read as values.
   Cycle 3 closed **nine more**, each for its own reason: the deploy cue's verb
   list carried the NOUNS `deployment`/`rollout` (`the deployment to staging is
   green` / `… to production is green` — two deployments, both green) and the
   `run`/`host` family (`the job runs in staging` / `… in production`), a
   generic preposition still admitted `via`, an attributive target survived
   (`we deploy to test accounts`), and a pole scoped by a TIME survived
   (`the store is open at 6` / `… closed at 6`).
   Cycle 4 closed **eleven more**: a unit inside a compound (`the city's 10 km
   race` / `… 10 mi race`), a deploy word behind a determiner (`we ran a deploy
   to staging` — a NOUN), a negator nested under a condition (`the alert fires
   when the disk is not full`), a repeated negator (`not not`) and a negator
   redundant with `but`.    Cycle 5 closed **fourteen more**, and it is the round that shows what the
   class of defect really is: a subordinator that is not a `_CONDITION_MARKERS`
   member (`although the disk is full the alert fires` / `… is not full …`), a
   POST-NOMINAL attributive pole (`the students present at the lecture`), a
   QUANTIFIER in front of a plural noun (`all deploys to staging`), a unit
   crossing DIMENSIONS (`the commute is 10 min` / `… 10 km`), and one unit in two
   spellings (`30 min` / `30 minutes`, where nothing changed at all). Cycle 6
   closed **seven more, and made the pattern explicit**: every one of them was a
   guard built from a LIST or a SINGLE INDEX where the language needed a
   STRUCTURE — a relative clause defeated the adjacency test
   (`the students who were present at the lecture`), a bare plural, a possessive
   and a gerund each defeated the determiner list (`deploys to staging are
   green`, `the team's deploys …`, `shipping … is slow`), and reported speech
   defeated every vocabulary at once (`the report says the flag is on` / `… off`
   — the subject is the report, and one report can say both). The guards are now
   structural: a pole must be the LAST content token of its claim, and a deploy
   target must be the third content token of a three-token predication.
   **Cycle 8 closed five more, in two classes** — each a place where a STRUCTURE
   was still standing in for a PART OF SPEECH: a possessive-headed deploy NOUN
   PHRASE (`the team's deploys to staging`, `all deploys …`, `our release …`,
   `Kestrel's release …` — the apostrophe strip made them indistinguishable from
   `<subject> <verb>`, so the surface token before the verb is now read), and a
   bare ATTRIBUTIVE STATE pole at arity 2 (`the students present` / `the students
   absent` — `content_index == 1` admitted it because an adjective and a
   participle look alike there, and a state pole now needs its copula). The same
   round's other class — a FUSED MODAL negator — is item 8's clause, and the
   collider lane's `_modal_markers` rule is the one that carries it.

   Every vocabulary is now scoped to the POSITION that makes it a value —
   LAST-content-token predicate position (no time in its tail, and no
   prepositional tail when a content token precedes it) for a pole, a
   three-content-token `<subject> <deploy verb> <target>` template for a
   target whose verb is not preceded by a possessive or a determiner, an
   adjacent numeral with no following content for a unit OF THE SAME DIMENSION
   and a different magnitude, and a negator in the MAIN clause, outside reported
   speech, hiding no modal the other side lacks. The attribute rows are pinned in
   `tests/test_14198_value_slot.py::test_a_different_attribute_in_one_frame_is_not_a_value`,
   the negator-position class in `NEGATION_SCOPE` and the cue classes in
   `POSITION`.

   ⚠️ **What that does NOT prove:** that the vocabularies are now complete or
   that no other coexisting-attribute pair exists. Cycle 8 was the fourth
   consecutive round AT THAT TIME that found a false close the previous round's structure did
   not reach, and each round's fix was smaller and more grammatical than the
   last — which is the honest trend, not a completion. It proves the measured
   pairs — every row of the three parametrised lists — are refused, and the
   recorded rounds are the evidence for how
   much the unmeasured remainder should be trusted. A further widening is a
   claim that needs its own negative, and the honest residual is that a value
   vocabulary is a finite list deciding a semantic question — which is exactly
   what the recorded ruling says a lexical detector cannot do in general.
10. **A GENUINE negation whose modal is a CLITIC is refused** — not only the three
    irregular contractions, which is what an earlier cut of this item claimed and
    what measurement refutes: the body half drops the clitic token whole, so the
    modal vanishes from the BODY as well as from the token stream, and
    `_polarity_halves` therefore cannot equal the affirmative's. Measured at
    `9ae00b7839`: `_polarity_flip` answers False for "we shouldn't deploy" against
    "we should deploy", "we mustn't ship the build" against "we must ship the
    build", and "we needn't deploy" against "we need deploy" — while the
    NON-clitic forms of the same pairs answer True ("the flag must not be set"
    against "the flag must be set"). `_modal_markers` compares the pair's MODAL
    SET; it neither creates nor repairs this (disabling it leaves both answers
    unchanged), so this is a separate, PRE-EXISTING limit of the body half.
    Direction is fail-closed — a claim that SHOULD have closed stays open — which
    is why it was not repaired here. ⛔ The reason is NOT that a modal has no stem
    to carry back — this module already holds `_MODAL_CLITIC_STEMS`, and adding
    `shouldnt`/`mustnt` to `_CLITIC_AUX_STEMS` was measured to make the clitic
    pairs above read `negation`/UPDATE. The reason is that those pairs are
    DEONTIC-vs-DEONTIC, and the wrong-close this arm refuses is a deontic claim
    collapsing onto a DESCRIPTIVE one — which the stems do not produce: with them
    restored AND without them, `we ship the build` against `we mustn't ship the
    build` and `the token is logged` against `the token mustn't be logged` both
    stay `ADD`. So the omission is a declared COST (a missed `UPDATE`), taken to
    keep that collapse impossible, not an unimplementable step. The auxiliaries
    `_CLITIC_AUX_STEMS` does list are restored from the walk's own
    positions by `_clitic_value_stems`, which changes nothing the walk emits
    (`_marker_scope` is untouched). ⛔ The `_modal_markers`
    witnesses are the CLITIC pairs (`we mustn't ship the build` / `we ship the
    build`, `we needn't retry the deploy` / `we retry the deploy`): what they
    prove is that the wrong-close (removing a fused modal, so a deontic claim
    closes against a descriptive one) is REFUSED — measured, neutralising
    `if _modal_markers(a) != _modal_markers(b)` flips both rows back to
    `negation`. What NOTHING proves is the other direction: that a clitic modal
    negation CLOSES (`we shouldn't …` against `we should …` is still `ADD`, see
    the limit above).

    ⚠️ The AUXILIARY half of that limit is CLOSED and this item used to claim it
    was open: `_polarity_halves` now carries the clitic's stem back into the BODY
    too (`_clitic_value_stems`), so `we have deployed to staging` / `we haven't
    deployed to staging` flips, `CLITIC_NEGATION` pins `haven't`/`hadn't`/`hasn't`
    as `UPDATE`, and item 24 records the three mutants that red those rows. What
    remains open is only the MODAL clitic (`we shouldn't …` against `we should …`
    is still `ADD`), which is the limit stated above.
11. **A STATE pole with no copula at arity 2 is now a missed `UPDATE`, and that
    is the price of cycle 8's second fix.** "the cache enabled" / "the cache
    disabled" — where the tagline drops the copula — no longer closes, because a
    state pole is an ADJECTIVE and the arm can no longer tell it from an
    attributive modifier without the copula that separates them ("the students
    present" / "the students absent" are two overlapping subsets of one class,
    and closing them terminalised a live belief). The failure direction is the
    documented one: two rivals, never a false `CORRECTS`. An OUTCOME pole is
    unaffected — a participle heads its own predicate ("the deploy succeeded").
    Stated here rather than discovered by the next round.

12. **An existential or partitive SUBJECT is refused, and that is a cost paid
    deliberately.** "some tests are passing" / "some tests are failing" share
    their frame, their subject token AND a declared pole pair, so the pair closed
    until the quantifier guard existed — and both claims are true of one suite,
    which is the review's P0 class through a different door. Refused now, in BOTH
    arms (the negation half too: "some tests are not passing" against "some
    tests are passing" is not a correction):
    * the single-word EXISTENTIAL quantifiers `some`, `several`, `many`, `few`,
       `any`, `more`, `fewer`, `less`;
    * the PARTITIVE PHRASES `<half|third|quarter|fifth|tenth|fraction>` followed
       by `of` or a determiner (`half the tests are passing` / `… failing`, which a
       second review cycle measured as still closing) — a PHRASE and not a member
       above because those words are ORDINALS too: `the third stage is enabled` /
       `… disabled` is a real correction and still closes;
    * the PARTITIVE NOUNS `part(s)`, `portion`, `proportion`, `couple`,
       `handful`, `lots`, `plenty` **only before `of`** (`part of the fleet is
       active` / `… inactive`), because `the part the team owns is available` /
       `… unavailable` and `the couple is available` / `… unavailable` are
       DEFINITE singulars — a wide determiner link set refused those and a fourth
       review cycle measured it;
    * the MULTIPLICATIVE quantifier `dozen`, which precedes its noun directly.
    ⛔ **Only SUBSET scope is refused, and two adjacent classes are deliberately
    NOT**: universal/distributive quantifiers (`every node is online` / `…
    offline`, `all nodes`, `each node`) and EXCLUSIVE proportions (`most tests are
    passing` / `… failing`, `the majority of nodes are online` / `… offline`, `the
    minority`) — both poles cannot hold of those, so they are real corrections and
    keep closing. A third review cycle measured that an earlier cut of this guard
    carried `most`/`majority`/`minority`/`part` and refused four genuine
    corrections; those members were removed rather than documented as a cost.
    The cost that REMAINS is a missed `UPDATE` on a genuinely corrected subset
    claim ("some tests were failing" → "some tests are passing" is now two
    rivals), which is the fail-closed direction for closure.
    ⚠️ **The residual this does NOT cover, stated rather than implied:** the
    tables are FINITE, and partitives outside them still close — measured at this
    head: `a number of tests are passing` / `… failing`, `the bulk of replicas
    are active` / `… inactive`, `a share of nodes are online` / `… offline` all
    report `('substitution', …)`, and so does the BARE PLURAL subject
    (`tests are passing` / `tests are failing`), which is the same subset scope
    with the quantifier elided. Closing the bare plural needs to know that a
    lower-case token is a plural noun, which this arm cannot read: a suffix test
    would refuse genuine magnitude changes on any subject ending in `s` ("costs
    grew 10%" / "costs grew 20%"), a false block for a real correction. Stated
    here rather than guessed at, on the same disposition as the subject-head gap
    filed as tortoise#15720. One more residual of the same kind: `dozen` is a
    bare member (it must precede its noun directly, which is the measured
    `a dozen services` pair), so its definite reading `the dozen is available` /
    `… unavailable` is refused too — a missed `UPDATE`. ⛔ A NUMERAL-quantified
    subject is a DIFFERENT carrier this guard does not see (the numeral is FRAME,
    so `three of the servers` holds `the servers` fixed): it is item 15 below, the
    same class, still open. ⚠️ An OBJECT-position partitive WAS the same gap for
    one round — the partitive PHRASES were read in SUBJECT position only, and
    `we ship to part of the region` / `… do not ship to part of the region` read
    `('negation', …)` — until the same review round made both partitive branches
    scan EVERY content token against the merged neighbour sequence (`part of`
    still needs its `of`). Measured at this head: that pair, `we ship to half the
    regions` / `… not …` and `a large part of the fleet is online` / `… offline`
    all report no slot, while `we ship to most regions` / `… not …` still closes
    — and that one is deliberate: `most` is an EXCLUSIVE proportion (this file's
    `SHAPES` list pins "most tests are passing" / "… failing" as a real
    correction), so `¬most` contradicts `most` rather than scoping over a subset.

13. **One environment in two spellings is not a value, and the alias table is
    finite.** `prod` / `production`, `stage` / `staging`, `test` / `testing`,
    `dev` / `development`, `preprod` / `preproduction` name one target, so a pair
    that swaps them restates the same claim and closing the older one would be a
    false `CORRECTS` on a restatement (measured at `0adbe176b4`: all five were
    `('substitution', …)`). `_DEPLOY_TARGET_EQUIV` refuses them, mirroring
    `_is_unit_change`'s "one unit in two spellings is not a change at all". The
    residual is a synonym pair whose TWO spellings are both declared
    `_DEPLOY_TARGETS` members and which is not in the table — none is known
    today, and adding one is a claim that needs its own measurement. (A word that
    is not a declared target at all never reaches this map: `production-eu` /
    `eu-production`, and `prod` / `live`, are refused by the vocabulary guard
    before it — a missed `UPDATE`, not a false close.)
14. **A negator inside a RESTRICTIVE RELATIVE CLAUSE is read as main-clause**,
    and the pair closes although both claims are true of different subsets:
    "accounts that are **not** verified are billed" against "accounts that **are**
    verified are billed" (measured `_polarity_flip(b) is True`; the identity set
    is `negation,scope`, so nothing blocks). Filed as **tortoise#15723 §1**.
    ⛔ **The class is ANY NOMINAL DEPENDENT CLAUSE, not only a relative clause** —
    a `that`-complement or appositive takes the same branch and closes the same
    way: `the requirement that the build is reproducible is waived` against
    `… that the build is NOT reproducible …`, `the fear that the server is
    compromised spread quickly` against `… is not compromised …`, and `the idea
    that the review is necessary was rejected` against `… is not necessary …`
    (all UPDATE, all ADD on the merge base; measured, `#15678` final review). A fix
    that implements the relative-PRONOUN rule alone will believe the class closed.
    ⚠️ **TWO guards miss it, and a fix that names only one leaves the other
    unexercised** (measured, `#15678` review cycle 12). `_negator_scope_ok`
    recognises the clause-relation slots and temporals but carries no relative
    pronoun (`who/which/that/whose`), and its own comment concedes that a
    subordinator in neither list is not seen. `_negates_a_modifier` ALSO returns
    `False` here, although it is the guard named for exactly this shape: its rule
    (a) needs a CONTENT token before the negator and a copula (`who were not
    invited`) is FRAME, and its rule (b) fires only when the negated word is a
    declared POLE — `invited` is not, so the docstring's relative-clause carrier
    (`the students who were not present were graded`) is caught and this one is
    not. Measured at this head: `_negates_a_modifier('accounts that are not
    verified are billed')` -> `False`, while the pole carrier
    `_negates_a_modifier('the students who were not present were graded')` ->
    `True`.
    ⛔ **The relative-pronoun set is NOT the free fix it looks like**, and that is
    measured rather than assumed. Adding `who/which/whom/whose/that` to
    `_SUBORDINATOR_MARKERS` does refuse all seven relative-clause pairs — and also
    FALSE-BLOCKS four genuine corrections, because `that` is a DEMONSTRATIVE far
    more often than a relativiser ("that deploy is **not** enabled", "that flag is
    **not** on", "that cache is **not** required", and "the deploy that failed is
    **not** enabled", whose negator is in the MAIN clause AFTER the relative
    clause has closed) — all four lost, against zero positives gained. The shape that
    separates the two is the CLAUSE BOUNDARY, not a word list: in the false close
    the negator's verb sits inside the relative clause and a finite verb follows
    it (`who were not invited **were** charged`), while in a genuine flip nothing
    finite follows the negated word. A clause-aware rule on that signal refused
    six of the seven at zero measured cost across the positives, the negatives
    and the `that` shapes above; the seventh ("we charge the users
    who were not invited", a restrictor at clause END with no main clause to
    follow) needs the restrictor span tortoise#15720 also needs. Recorded on
    tortoise#15723, not adopted here: it changes what closes.
15. **A pole predicated of a QUANTIFIED subset closes**, and the pole vocabulary's
    premise ("a deploy has exactly ONE target") does not hold across subsets:
    "three of the servers are online" against "three of the servers are offline"
    is two true statements about one fleet, and the older one is terminalised
    (measured `_value_slot(...)[0] == 'substitution'`). A numeral is FRAME, so the
    subject guard holds `the servers` fixed on both sides. **Filed as
    tortoise#15723 §2** — the same filing as item 14, because both are one
    question (*which* subset a pole attaches to) and both need the
    subject/predicate boundary of tortoise#15720. The bare-plural carrier with the
    quantifier elided (`tests are passing` / `… failing`) is item 12's, and is
    stated there rather than repeated here.
16. **The REPORTING-VERB rule over-fires on a SUBJECT noun — narrowed in cycle
    9, with the remainder stated here.** `_REPORTING_VERBS` carries ordinary
    words (`read`, `state`, `note`, `show`, `list`, `document`, `estimate`), and
    the rule used to count one ANYWHERE before the marker, so a plain claim whose
    subject is one of them was refused as reported speech: "the list is not
    empty", "the record is not complete", "the note is not ready", "the document
    is not signed", "the estimate is not final" — all fail-closed misses, and all
    now flip, because a COPULA between the word and the next content token marks
    it as the SUBJECT rather than a reported clause (`_is_reported`). The
    reported-speech rows themselves still refuse (`the report says the flag is
    on`, `the docs say the endpoint is enabled`, `the note reads the flag is on`,
    `the docs explain the flag is on`). **Residual, still undeclared until now:**
    a COMPOUND subject whose head is a reporting verb with no copula after it
    ("the state machine is not ready") still blocks the flip, and so does any
    reporting word outside `_REPORTING_VERBS`. Fail-closed either way.

17. **The NEGATION arm reads POSITION too, and that costs some genuine flips —
    which is the price of review cycle 9's P0.** The arm used to decide on the
    two bodies alone, and a body cannot see that the negated element is a
    MODIFIER: "we graded the students present" / "… not present",
    "the tickets valid for the show were sold" / "… not valid …",
    "we notified the users on the paid plan" / "… not on the paid plan" and
    "the team's release to staging" / "… not to staging" all closed, and all are

    true at once. `_negates_a_modifier` now refuses (a) a non-fused negator whose
    PREDECESSOR is anything other than a modal or an auxiliary — the class a
    predicate negator CANNOT follow, which is deliberately a SUPERSET of the
    grammatical one: no POS layer separates a FRAME stopword (`then`, `if`, `so`,
    `as`, `than`, `now`, `today`, `yes`, `else`) from a noun, so `we deploy then
    not verify the build` refuses too. That is a lost `UPDATE`, never a false
    close, and it is pinned in the accepted-cost table beside the subject-noun
    rows. Enumerating the class's members instead is how four
    review rounds each lost one: a CONTENT noun; an ARTICLE or a PREPOSITION (both
    FRAME tokens, so the content-predecessor test never ran — `we billed the not
    verified users` closed while its hyphen twin refused); a COORDINATING
    CONJUNCTION (`and` is a `_CONTENT_STOPWORDS` member, so neither of the above);
    and a NUMERAL (`we billed two not verified users` closed while `all`/`our`
    predecessors refused) — and (b) a negated declared POLE with a content token
    after it — the substitution arm's own attributive rule, read here too.
    ⛔ **Rule (a) carries NO word test**: an
    earlier cut read "standalone `not`", which split one shape by spelling
    (`never`/`without`/`none` are CONTENT-filed negators with the same position),
    so it decides by POSITION alone and the cost is pinned in item 24. The
    predecessor statement is that position rule's predicate form; a determiner
    list would be a third enumeration of the same class, which is why there is
    none to drift. ⛔ **rule
    (b) needed the complementary fix and
    did not have it until `#15678`'s last review round**: its scope scan included
    the negator's own slot, so it read every CONTENT-filed negator (clitics and
    `never`/`without`/`none`/`nor`/`nothing`) as its own target and never fired for
    them — see item 24; rule (b) exempted every `_PREPOSITIONS`
    member and `on` is BOTH a preposition and a state pole, so the exemption
    reopened the class on that one token ("the users who were on the paid plan",
    "the flag is not on for admins"). The exemption is now the PP-COMPLEMENT
    reading only, where the preposition's object follows it directly
    ("not on macOS"). The costs are the mirror image and are
    the documented direction (a missed `UPDATE`, never a false `CORRECTS`):
    a pole followed by any content token no longer flips even when it is the
    predication ("the flag is not enabled for admins" — the same miss §6 item 6
    already states for the substitution arm). Rule (a) lost three genuine flips in
    its first cut — `never`/`without` are PRE-VERBAL adverbials that negate the
    predicate — which is why it stopped being the "any standalone negator" rule.
    ⛔ **But making it the `not` RULE left the POST-NOMINAL spelling of the same
    shape open, and this item stated the narrowing as if it had none.** `never` is
    a noun-phrase modifier post-nominally (`the nodes never online`, `the tests
    never passing`), and rule (b) cannot see that shape because it requires a
    content token AFTER the pole — the pole ends the claim. So `we reaped the
    nodes never online` CLOSED against `we reaped the nodes online` while the
    `not` twin refused (`#15678` review at `d875b7a3220c8`; `ADD` on the merge
    base). ⛔ **The first repair was itself incomplete, and the next round measured
    it**: admitting the other spellings only when the scoped word was a DECLARED
    POLE left a post-nominal modifier over a NON-pole word closing —
    `we notified the users verified` against `… never verified` (`verified` is a
    participle, not a pole; `#15678` review at `82233b19712`). A pole gate cannot
    reach that shape. So rule (a) now decides by POSITION for EVERY non-fused
    negator, and the COST is taken in the direction this module declares:
    a `never`/`without` sitting directly on a subject noun refuses
    (`the cache never expires`), because separating a post-nominal participle from
    a bare predicate needs POS/lemma knowledge this module does not have. Pinned
    as `NEGATOR_MODIFIER_FAIL_CLOSED`, with the residual stated in item 24.
    **A second, separate narrowing came from the same round:** `_is_reported`
    used to count a reporting verb anywhere before the marker, so a SUBJECT noun
    that happens to be one disabled the arm for the whole claim ("the list is not
    empty", "the record is not complete", "the note is not ready", "the document
    is not signed", "the estimate is not final"). A copula between the word and
    the next content token now marks it as the SUBJECT. **Residual:** a compound
    subject whose head is a reporting verb with no copula after it
    ("the state machine is not ready") still blocks the flip, and so does any
    reporting verb outside `_REPORTING_VERBS` — a declared set, as §6 item 9 says.

18. **The NEGATION arm compares the FRAME as well as the bodies, and that costs
    the negations whose frame genuinely changed — which is the price of review
    cycle 10's P0.** The body half drops every `_CONTENT_STOPWORDS` token and
    NINE of the declared prepositions are stopwords, so a pair that differed in
    a negator AND a preposition shared a body and closed: measured, 70 of the 72
    preposition swaps swept flipped (`the data is in the table` / `… not from the
    table`, `the leak is in the cache` / `… not from the cache`, `the fee is for
    the courier` / `… not from the courier`), each returning `UPDATE
    reason=value_change` on two claims that are true at once.
    `_frames_agree_modulo_the_negator` compares the frame AT ITS OWN OFFSETS, so
    the arm refuses by POSITION exactly as the substitution arm does. Two
    differences are tolerated and only these: the negator itself, and a
    do-SUPPORT auxiliary carrying it (`we ship to staging` / `we do not ship to
    staging` still flips; `blocks` against `does not block` does NOT, because the
    verb form changes too and the bodies differ — measured). Cost: a genuine
    negation whose frame also changed is now a missed `UPDATE` — the documented
    direction (never a false `CORRECTS`) — and no class of it is known beyond
    that shape. The condition check that used to sit beside this is DELETED, not
    kept: every `_condition_markers` member (`if`, `while`, `unless`) is a
    non-negator walk entry, so it is IN the body and a marker difference already
    makes the bodies unequal — the check could never fire (measured: `if False`
    in its place changes no row).

19. **THREE DECLARED DEPLOY PREPOSITIONS ARE UNREACHABLE, AND THAT IS A MISSED
    `UPDATE`.** `deploy_predication` needs exactly three content tokens, and
    `on` / `into` / `onto` are CONTENT tokens under `_frame_and_content`, so a
    claim carrying one has four: measured, `Kestrel deploys into staging`,
    `… onto staging` and `… on staging` all report no slot, while `to` reports
    `substitution` — and `in` / `from` did too until item 22 removed them from
    the set for a different reason (they do not assert a single target). They were
    deleted from
    `_DEPLOY_PREPOSITIONS` rather than left in a set no input can reach (a
    declared member that is unreachable is a claim about coverage, not coverage).
    The fix, if it is ever wanted, is the template's arity, not a wider set — and
    it is a missed `UPDATE`, not a false `CORRECTS`.

20. **A deploy MODIFIER in the subject slot is refused, because it cannot be
    told from a subject — and the cost is a sentence-initial capital AND every
    determiner-headed subject.** The template's content is `[X, deploy, target]`,
    and X is a SUBJECT in `Kestrel deploys` / `we deploy` but a MODIFIER of the
    deploy NOUN in `nightly deploys`, `canary releases`, `a Kestrel release`,
    `the Kestrel release` — all four of the last closed and all are two sets of
    deploys, both real (measured, review cycle 10 P2). The subject-shape rule
    refuses any X that is not one of TWO closed shapes: a pronoun, or a
    CAPITALISED token that opens the claim.
    ⛔ **NO DETERMINER-HEADED SUBJECT IS ACCEPTED, clitic or not** — `the team
    deploys` is a predication and `the nightly deploys` is a noun phrase, and
    nothing here separates them without POS data, so that branch fails CLOSED
    (measured at `0a0d90fddf`: `the nightly` / `the latest` / `the failed`
    deploys all read `substitution` before it did). ⚠️ A first cut of that fix
    kept the POSSESSIVE-CLITIC determiner (`Kestrel's team deploys`) on the
    argument that only a position-4 FRAME token could arrive there and a frame
    ident is apostrophe-free — that argument is FALSE, measured, because
    `_frame_and_content` classifies by `any(c.isdigit() for c in ident)`: a
    DIGIT-BEARING token is frame, so `the 1990's release deploys to staging` /
    `… to production` and `1's team deploys to staging` / `… to production` read
    `substitution` before the clitic branch was removed and `ADD` now (two SETS
    of releases, both real). Both are now part of the same refusal.
    ⚠️ The costs, stated rather than discovered by the next round: (a) a
    SENTENCE-INITIAL capitalised modifier ("Nightly deploys to staging") reads
    as a name and can still close, because position capitalisation and a name
    are one signal without a model; (b) an unusual subject that is neither
    capitalised nor a pronoun ("pipeline deploys to staging") is two rivals — a
    missed `UPDATE`; (c) a determiner-headed COMMON-NOUN subject ("the team
    deploys to staging" / "… to production") is now a missed `UPDATE` too,
    which is the price of refusing `the nightly deploys` in the same slot.
    Capitalisation is read from the RAW content (`_case_token_seq`), the same
    signal `_proper_nouns` uses, because every other token sequence in this
    module is case-folded.

21. **A unit with NO subject ahead of it is a missed `UPDATE`, and it was unstated.**
    `30 days` against `30 weeks` alone reports no slot, because the numeral is FRAME
    and the unit is therefore the claim's FIRST content token — which the subject
    guard refuses (it is a value only when something precedes it:
    `the retention window is 30 days` / `… 30 weeks` closes and is the pinned row).
    Nothing regressed here (the base behaves the same), and the direction is the
    documented one — two rivals, never a false `CORRECTS` — but a bare quantity is a
    plausible capture and the miss was not written down until `#15678` review cycle
    11 measured it.

22. **`in` and `from` are NOT deploy-target prepositions, and refusing them is a
    missed `UPDATE` — not a false `CORRECTS`.** `_DEPLOY_PREPOSITIONS` carried
    `{"to", "in", "from"}`. Only `to` asserts that a deploy has ONE target: `in`
    says where the deploys happen (a pipeline can deploy in both environments)
    and `from` names their source (a pipeline can deploy from either), so both
    claims can be true at once and closing the older one terminalises a live
    belief — the same class the deploy VERB was scoped for (§6 item 9), reached
    through the preposition instead. Measured at `5afd9f2369`:
    `Kestrel deploys in staging` / `… in production` and the `from` twin both read
    `substitution`, and both read `ADD` at the base. The set is now `{"to"}`; the
    cost is that `deploys in staging` / `… in production` is a missed `UPDATE`
    (the fail-closed direction), and it is stated here rather than discovered by
    the next round.

23. **A partitive member behind a preceding content token is refused now, and
    that was a FALSE CLOSE rather than a residual.** §6 item 12 declared
    partitives OUTSIDE the tables (`a number of`, `the bulk of`) as the miss. The
    branch had a second, worse one: both partitive branches read `tokens[0]`, so
    an adjective or an ordinal in front of a DECLARED member hid it —
    `a large part of the fleet is online` / `… offline`, `a small portion …`,
    `the first half …` and `a large fraction …` all read `substitution`/UPDATE,
    although 40 % online and 60 % offline satisfies both claims. Measured at
    `4225f42a33` (all five `ADD` at the base). Both branches now scan every
    content token against the merged neighbour sequence, so `part of` still needs
    its `of` and `the part the team owns` stays a definite singular — that pair
    remains a real correction (measured). The residual that DOES remain is the
    declared one: a partitive form outside the tables still closes.
24. **A `did` negation no longer closes a bare present claim, and that is a
    FALSE CLOSE this PR introduced and its review removed.** `_DO_SUPPORT`
    tolerated `do`/`does`/`did` as tense-neutral carriers, but only `do`/`does`
    are: the affirmative a `did` negates is `we DID ship`, not the tenseless or
    habitual `we ship`. Read as support, `we ship to staging` against `we did not
    ship to staging` closed a claim that is still true — a standing fact against
    one specific past event, both holding at once — which is the same false close
    the copula arm already refuses for `is` against `was`. Measured at the review
    head on four shapes (`ship`, `block`, `deploy`, and a third-person subject),
    and `ADD` everywhere on the merge base, because `_DO_SUPPORT` did not exist
    there. `did` is now out of the set, which costs the mirror case as a MISSED
    `UPDATE` only when the affirmative also drops the auxiliary; a genuine past
    flip carries `did` on BOTH sides (`we did ship` / `we did not ship`), where it
    cancels out and needs no tolerance. Pinned as
    `DO_SUPPORT_IGNORES_TENSE` in `tests/test_14198_value_slot.py`. ⛔ **The
    CONTRACTION was a second door to the same false close, and the review found
    it after the first fix**: `_CLITIC_RE` tags `didn't` whole, `_frame_and_content`
    files that token as CONTENT, and `_polarity_halves` then drops it — so the
    auxiliary inside was compared by NEITHER reader and `we didn't ship to
    staging` still closed `we ship to staging` while `we did not ship to staging`
    refused (measured at `ba6fc1aa62`). `_frames_agree_modulo_the_negator` now
    carries the stem back at the clitic's own offset (`_CLITIC_AUX_STEMS`, which
    deliberately omits MODALS, so no stem is produced for one and §6 item 10's
    body asymmetry is untouched),
    so both spellings take one branch IN THE FRAME. That also CORRECTS a
    fail-closed case it
    exposed: a present-tense clitic copula (`the flag isn't enabled` against `the
    flag is enabled`) used to refuse and now flips, because the `is` the two
    claims share is visible again; a PAST one (`wasn't` against `is`) still
    refuses. Pinned as `CLITIC_NEGATION`.

    ⛔ **Making the frames agree EXPOSED a second blind spot, now fixed.**
    `_negates_a_modifier` scanned `content_pos` with `>= pos` for the word a
    negator scopes. A SPELLED `not` is a FRAME token, so it is never in
    `content_pos` and `>=` is harmless — but a FUSED (clitic) negator IS a content
    token, so `later[0] == pos` and the rule read `didnt`/`wasnt` as the word it
    scopes. Rule (a) is skipped for a fused token by design, so a contraction
    tripped NEITHER rule and `the students who were present were graded` against
    `… who weren't present …` closed while the spelled `not` twin refused — two
    claims true of one class, the false `CORRECTS` the guard exists to refuse.
    That closure was NEWLY REACHABLE (the frame mismatch had refused it by
    accident before this item's fix) and not pre-existing. ⛔ **The first fix was
    FUSED-ONLY and it left the SAME hole open one class over, which the next
    review measured end to end**: a SPELLED negator that `_frame_and_content`
    also files as content (`never`, `without`, `none`, `nor`, `nothing` — `not`
    and `no` are FRAME tokens) sits in `content_pos` exactly like a clitic, so
    rule (b) again read the NEGATOR as its own scope; and because no negator is a
    declared pole (`_is_value_pole` over the whole marker set is empty) rule (b)
    was **dead** for that class, not merely narrowed. `the students who were
    present were graded` against `… who were NEVER present …` therefore wrote a
    real supersession and terminalised the older claim, while the `not` and
    `weren't` spellings of the same shape refused. The skip is now keyed on the
    property that actually matters — the negator being ITSELF a content token —
    `scan_from = pos + 1 if pos in content_pos else pos`, which is inert for
    `not`/`no` and identical for clitics.

    **The COST of that, stated.** Rule (b) cannot tell a relative clause from a
    main clause, so a PRE-VERBAL `never` scoping a declared pole now refuses:
    `the store is never open at night` against `… is open at night` are
    contradictory and a perfected read would CLOSE them. That is a missed
    `UPDATE` — the fail-closed direction this module prefers over a false
    `CORRECTS`, because a false close terminalises a live belief with no

    un-supersede. ⛔ The cost is NOT bounded to a pole: rule (a) refuses every
    non-fused negator whose predecessor is not a modal or an auxiliary, so
    `the audit never fails on weekends` /
    `… fails on weekends` is refused too (measured `ADD`), exactly like the
    `the nightly build never fails` row this item's table pins — and an earlier
    cut of this item claimed the opposite. Pinned in
    `NEGATOR_SPELLING_PARITY`, whose accepted-cost row is labelled as such, and
    in `CLITIC_NEGATION`.

    ⛔ **A THIRD spelling gap, found by the round after that one.** Rule (a) was
    `not`-only, so a POST-NOMINAL content-filed negator whose pole ENDS the claim
    took neither rule (rule (b) needs content after the pole) and closed:
    `we reaped the nodes never online` against `we reaped the nodes online` read
    `negation`/UPDATE while `… not online` refused. Rule (a) now admits a
    non-fused content-filed negator too, gated on the scoped word being a DECLARED
    POLE so the pre-verbal adverbials keep flipping.
    ⛔ **AND THAT GATE WAS STILL TOO NARROW** — see item 17's third paragraph: a
    non-pole participle closed, so the pole gate is gone and rule (a) decides by
    POSITION for every non-fused negator. What follows from that is the accepted
    class in `NEGATOR_MODIFIER_FAIL_CLOSED`: a `never` directly on a subject noun,
    and — since the predecessor test became a CLASS rather than a list — a negator
    after a determiner, a preposition, a coordinating conjunction or a numeral, each
    of which is refused even when it IS negating the predication:
    `we ship to staging and to production` against `… and NOT to production` was a
    genuine correction and is now two rivals. Every one of those classes exists
    because it was a FALSE CLOSE without it (`we billed the not verified users`,
    the `of not shipping` frame, `sold and not refunded`, `two not verified
    users`), so the trade was taken in the module's declared direction, and each
    loss is pinned. And a `never` directly on a subject noun
    refuses. Pinned on both sides.

    ⛔ **FAMILY B — the FRAME-ONLY stem restore left the BODY behind, and that is
    the OTHER half of the parity contract (`#15678` re-review at `103d22f697`).**
    `did`/`is`/`was` are FRAME words, so carrying their stem back into the frame
    made the two spellings agree — but `have`/`has`/`had` are CONTENT words, and
    the affirmative's `have` is CONTENT too, so a frame-only restore put the
    clitic's auxiliary in a half the twin does not use and left the BODY unequal:
    `we have not deployed to staging` read `negation`/`UPDATE` while
    `we haven't deployed to staging` read NO slot (`ADD`), and the same for
    `we had not shipped the build` and `the flag has not been enabled`. Measured
    at the review head; fail-closed (a missed `UPDATE`), but the branch's contract
    is spelling-agnostic. Three changes, each the one the measurement asked for:
    `_frame_word` is now ONE predicate for the frame/content split (so the stem
    restore and `_frame_and_content` cannot disagree); `_clitic_value_stems`
    returns the stem in the half its twin keeps it in, and `_polarity_halves`
    carries the CONTENT half back into the BODY at the negator's own offset;
    and `_clitic_spelling_dims` explains `substituted_content` — and ONLY that —
    when the one-sided content tokens are exactly one clitic token and the
    auxiliary fused inside it, because the boundary's own content reader
    otherwise reports the contraction's spelling as a substituted value and the
    ladder refuses the `UPDATE` its twin gets. `probe.py`'s 115 rows are
    byte-identical before and after (measured); a 63-pair sweep changes 6 slot
    verdicts and 3 decisions, every one a contraction becoming identical to its
    spelled-out twin. Pinned in `CLITIC_NEGATION` as SPELLED-OUT/TWIN row pairs,
    and §5 carries the three mutants that red them.

25. **A HABITUAL subject breaks item 22's premise, and this is a FALSE CLOSE — the
    one direction this section otherwise refuses to accept.** Item 22 removed
    `in`/`from` from `_DEPLOY_PREPOSITIONS` because "only `to` asserts that a
    deploy has ONE target". That premise is true of a SINGLE DEPLOYMENT EVENT and
    false of a HABIT: `Kestrel deploys to staging` and `Kestrel deploys to
    production` are both true of a pipeline that deploys to both, and a
    present-tense verb under `we` or a capitalised name is this template's
    ORDINARY input, not an edge case — `SHAPES` carries that very pair as the
    issue's own positive (`tests/test_14198_value_slot.py`, slot `substitution`).
    Measured at this head: `_value_slot` returns
    `('substitution', {'substituted_content'})` for `Kestrel deploys to staging` /
    `… to production` and for `we ship to staging` / `we ship to production`; the
    only identity dimension `_boundary` reports is the one the arm explains, so
    `blocking_identity` is empty, the rung returns `UPDATE`, and the staging
    claim's interval is closed through `commit_ops.apply_supersessions` →
    `_supersede_point` (`CORRECTS`, `validTo`, `expiredAt`). The `in` twin is
    refused (`_value_slot(...)[0] is None`), so the two spellings of ONE situation
    take opposite branches — which is how item 22's own reasoning reached the arm,
    one preposition short. ⛔ **NOT narrowed here, and the reason is not
    convenience:** telling "one deployment, now retargeted" from "deploys to both,
    as a habit" needs the event/habit distinction this arm has no tense or aspect
    read for — the same boundary item 8 hits for clause scope — and refusing the
    habitual form would refuse the pair the ISSUE measures as its acceptance
    (`"staging"` → `"production"`). So it is stated as a false close (an
    un-supersedeable record, the worst direction) rather than as the fail-closed
    missed `UPDATE` items 5, 6 and 19 accept. Filed as **tortoise#15723 §3**,
    beside that issue's two other wrong-close classes, because all three are one
    question — *what* the predicate attaches to, which a lexical read does not
    recover. The pair stays a POSITIVE in `SHAPES`, so any future narrowing has to
    red it and argue with this item rather than ship quietly.
26. **A value swapped INSIDE a DECLARED subordinate clause no longer closes the main
    claim — the arm REFUSES it, and this is the fix rather than a residual. ⛔ The
    scope is the DECLARED marker set (`_CONDITION_MARKERS`, `_SUBORDINATOR_MARKERS`
    and `_CONDITION_PHRASES`), and the UNDECLARED half is still a false close — see
    the ⛔ paragraph at the end of this item, which is the part a reader must not
    skip.** Measured at
    `3100b540595d` before the guard, each of these returned
    `('substitution', {'substituted_content'})` and closed as `UPDATE`, stamping an
    un-supersedeable `CORRECTS` — item 25's direction, one mechanism wider:
    `because` (*"the alert fires because the cache is enabled"* / *"…because the cache
    is disabled"*), `since` (*"we paged since the queue was enabled"* / *"…disabled"*),
    `although` (*"it held although the cache was enabled"* / *"…disabled"*) and `after`
    (*"the pipeline promotes after the gate is enabled"* / *"…disabled"*). Both halves
    are true of one system at once: an alert is raised on BOTH transitions of the
    cache, a pipeline promotes after each gate result, so the second claim does not
    correct the first. `when`/`while` escaped it only by accident (`_boundary` also
    reports `scope` for a condition marker); `after`/`because`/`since`/`although` are
    `_SUBORDINATOR_MARKERS` and NOT `_CONDITION_MARKERS`, so nothing blocked them.

    ⛔ **A spelling that looks like a carrier and is NOT one.** *"…after the gate is
    **green**"* / *"…**red**"* was never a false close: `green`/`red` is in no
    declared value family, so `_one_declared_value` refuses the pair first and
    `_value_slot` returned `None` on the pre-fix head (measured). It is recorded here
    because an over-stated carrier is a claim with no artifact behind it, and it
    cannot serve as a regression target.

    The guard is the boundary `_negator_scope_ok` already reads, factored out as
    `_first_subordinator_index` and applied to the slot's own position — one walk,
    two readers, so the negation arm and the substitution arm cannot drift. Measured
    after: the four carriers above return `None` while `the flag is enabled` /
    `… disabled`, `we ship in 30 days` / `… 30 weeks` and the issue's own
    `"staging"` → `"production"` still read `substitution`.

    ⛔ **THE PROXY'S RESIDUAL, stated rather than discovered later.** The boundary is a
    POSITION, not a parse. In a FRONTED subordinate clause the main clause FOLLOWS the
    marker, so a value that lives in the main clause sits after the boundary and is
    refused: *"after the deploy the gate is enabled"* / *"… disabled"* reads `None`
    (measured; boundary index 0, the differing token at 6). That is the FAIL-CLOSED
    direction — a missed `UPDATE`, the class items 5, 6 and 19 accept — and it is the
    opposite of the false close this item fixes, which is why it is an accepted cost
    and not a defect. Separately, *"the gate is enabled after the deploy"* is refused
    too, but by the PRE-EXISTING attributive-pole rule (a content token follows the
    pole), not by this boundary — measured, and the distinction matters because that
    row is not coverage for this guard.

    **Pinned, not merely measured.** The four carriers are rows in
    `ISOLATING` (`tests/test_14198_value_slot.py`), each asserted
    `_value_slot(...) is None`, `classify_consolidation(...) == ADD` AND
    `fold_allowed(...) is False` — the same three-way assertion the negation arm's
    carriers carry — and the fronted-clause residual above is an `ISOLATING` row too,
    so a future narrowing of the boundary reds it and has to argue with this item. Measured: deleting the five guard lines leaves the whole suite
    green (929 passed) on the FIRST cut of this fix, which is exactly the
    green-suite-is-not-evidence defect cycle 2 of this PR already recorded; with the
    rows above, the same deletion reds FOUR CARRIERS PLUS THE FRONTED RESIDUAL (five
    `ISOLATING` rows, measured). Nothing in the suite
    depended on the subordinate-clause closure, so it was a FALSE CLOSE that would
    have shipped unopposed — which is why it is fixed here and not recorded as an
    accepted cost.

    ⛔ **THE UNDECLARED HALF IS STILL A FALSE CLOSE, and it is stated here rather
    than left to be discovered.** The boundary is a marker TABLE, so a subordinator
    the table does not list is not seen and the pair still closes. Measured at
    `53fd9017648b` — each of these reads `('substitution', {'substituted_content'})`,
    `_boundary` explains the identity completely, and `classify_consolidation`
    returns `UPDATE`, i.e. an un-supersedeable `CORRECTS` for two claims that are
    true of one system at once:
    `every time`, `each time`, `the moment`, `the minute`, `by the time`,
    `now that`, `in order that`, `whereby`, `lest` — nine of nine measured
    (`"the alert fires <marker> the cache is enabled"` / `"… disabled"`).

    ⛔ **NOT fixed by extending the list, and the reason is not convenience.** A
    phrase table cannot be closed over natural language: the module already records
    this shape of ruling for `_MODAL_OPERATORS` ("a changed vocabulary is the wrong
    lever") and for item 8's clause scope. Extending `_CONDITION_PHRASES` would also
    widen the NEGATION arm, whose carriers item 14 pins, so it is a decision about
    both arms and not a repair to make at the end of a review cycle. The class is
    relayed to **tortoise#15723**, which already carries this arm's wrong-close
    classes (§1 relative clause, §2 quantified subset, §3 habitual deploy), so it is
    tracked in the one place a lane reads rather than in a document comment only.
    Like item 25, nothing here narrows the arm silently: the phrase table is the
    declared surface, and a future narrowing has to red a carrier and argue with
    this item.
